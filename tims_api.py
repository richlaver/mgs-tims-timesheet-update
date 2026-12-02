from datetime import date, datetime, timedelta
from html.parser import HTMLParser
import re
from urllib.parse import quote

import pandas as pd
import requests as rq

from data import parameters
from pangolin_auth import PangolinSessionExpiredError, is_pangolin_auth_response

REQUEST_TIMEOUT = 20
TIMS_COLUMNS = [
    "Date",
    "Project Code",
    "Project",
    "Issue Code",
    "Duration",
    "Comment",
    "bug_time_id",
    "comment_id",
]


class TimsAPIError(Exception):
    pass


def referer_for(tims_name: str) -> str:
    return (
        f"{parameters['tims_mgs_url']}/screen-user-timesheet-input.php"
        f"?username={quote(tims_name.strip())}"
    )


def _check_response(response: rq.Response, action: str) -> None:
    if is_pangolin_auth_response(response):
        raise PangolinSessionExpiredError(
            "Your Pangolin session has expired. Please request a new OTP to continue."
        )
    if response.status_code != 200:
        raise TimsAPIError(f"TIMS {action} failed with HTTP {response.status_code}.")


def _monday_of_week(d: date) -> date:
    return d - timedelta(days=d.weekday())


class _ProjectSelectParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_projects_select = False
        self._current_option_val: str | None = None
        self._current_text: list[str] = []
        self.projects: dict[int, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag.lower() == "select" and attr_map.get("id") == "Projects":
            self._in_projects_select = True
        elif self._in_projects_select and tag.lower() == "option":
            self._current_option_val = attr_map.get("value")
            self._current_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "select" and self._in_projects_select:
            self._in_projects_select = False
        elif self._in_projects_select and tag.lower() == "option":
            if self._current_option_val and self._current_option_val.strip().isdigit():
                label = "".join(self._current_text).strip()
                self.projects[int(self._current_option_val.strip())] = label
            self._current_option_val = None
            self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._in_projects_select and self._current_option_val is not None:
            self._current_text.append(data)


class _TimsEntriesParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.entries: list[dict] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "span":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = attr_map.get("class", "").split()
        if "edit_data" not in classes:
            return
        bug_time_id = attr_map.get("bug_time_id", "").strip()
        comment_id = attr_map.get("comment_id", "").strip()
        work_date_str = attr_map.get("work_date", "").strip()
        if not bug_time_id or not work_date_str:
            return
        try:
            entry_date = datetime.strptime(work_date_str, "%d/%m/%Y").date()
            project_id = int(attr_map.get("proj_id", "0"))
            issue_id = int(attr_map.get("bug_id", "0"))
            duration = float(attr_map.get("duration", "0"))
        except ValueError:
            return
        self.entries.append(
            {
                "Date": entry_date,
                "Project Code": project_id,
                "Issue Code": issue_id,
                "Duration": round(duration, 2),
                "Comment": attr_map.get("comment", ""),
                "bug_time_id": bug_time_id,
                "comment_id": comment_id,
            }
        )


def parse_projects_html(html: str) -> dict[int, str]:
    parser = _ProjectSelectParser()
    parser.feed(html)
    return parser.projects


def parse_entries_html(html: str) -> list[dict]:
    parser = _TimsEntriesParser()
    parser.feed(html)
    return parser.entries


def fetch_user_context(
    session: rq.Session,
    tims_name: str,
    fallback_uuid: str = "",
) -> dict:
    cleaned_name = tims_name.strip()
    if not cleaned_name:
        raise TimsAPIError("Please enter your TIMS name.")

    url = referer_for(cleaned_name)
    try:
        resp = session.get(url, allow_redirects=True, timeout=REQUEST_TIMEOUT)
    except rq.RequestException as exc:
        raise TimsAPIError(f"Could not load TIMS timesheet page: {exc}") from exc

    _check_response(resp, "user lookup")
    match = re.search(
        r"id=['\"]user_name['\"][^>]+value=['\"]([0-9A-Fa-f-]{36})['\"]",
        resp.text,
    )
    extracted_uuid = match.group(1) if match else ""
    uuid = fallback_uuid.strip() or extracted_uuid
    if not uuid:
        raise TimsAPIError(
            f"Could not find a TIMS UUID for username '{cleaned_name}'. "
            "Check your TIMS name or enter your UUID manually."
        )

    projects = parse_projects_html(resp.text)
    return {"uuid": uuid, "projects": projects}


def fetch_project_issues(
    session: rq.Session,
    tims_name: str,
    project_id: int,
) -> dict[int, str]:
    url = f"{parameters['tims_mgs_url']}/search_1.php"
    try:
        resp = session.post(
            url,
            headers={"Referer": referer_for(tims_name)},
            data={"id": str(int(project_id))},
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )
    except rq.RequestException as exc:
        raise TimsAPIError(f"Could not fetch issues for project {project_id}: {exc}") from exc

    _check_response(resp, "issue lookup")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise TimsAPIError("TIMS returned invalid JSON when fetching project issues.") from exc

    raw_data = payload.get("data") or {}
    if not isinstance(raw_data, dict):
        return {}

    issues: dict[int, str] = {}
    for key, label in raw_data.items():
        if str(key).strip().isdigit():
            issues[int(str(key).strip())] = str(label).strip()
    return issues


def list_entries_for_week(
    session: rq.Session,
    tims_name: str,
    uuid: str,
    week_monday: date,
) -> list[dict]:
    url = f"{parameters['tims_mgs_url']}/tims_list_1.php"
    # tims_list_1.php ignores start_date when section="C" (Current Week);
    # section="P" (past) and section="N" (current/future) honor start_date verbatim.
    section = "P" if week_monday < _monday_of_week(date.today()) else "N"
    try:
        resp = session.post(
            url,
            headers={"Referer": referer_for(tims_name)},
            data={
                "section": section,
                "start_date": week_monday.strftime("%Y-%m-%d"),
                "user_name": uuid.strip(),
            },
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )
    except rq.RequestException as exc:
        raise TimsAPIError(f"Could not fetch TIMS entries: {exc}") from exc

    _check_response(resp, "list entries")
    return parse_entries_html(resp.text)


def list_entries(
    session: rq.Session,
    tims_name: str,
    uuid: str,
    start_date: date,
    end_date: date,
    projects: dict[int, str] | None = None,
) -> pd.DataFrame:
    if start_date > end_date:
        raise TimsAPIError("Start date must be on or before end date.")

    seen: set[tuple[str, str]] = set()
    rows: list[dict] = []
    project_map = projects or {}

    monday = _monday_of_week(start_date)
    last_monday = _monday_of_week(end_date)
    while monday <= last_monday:
        week_entries = list_entries_for_week(session, tims_name, uuid, monday)
        for entry in week_entries:
            key = (entry["bug_time_id"], entry["comment_id"])
            if key in seen:
                continue
            if start_date <= entry["Date"] <= end_date:
                seen.add(key)
                entry_copy = dict(entry)
                entry_copy["Project"] = project_map.get(
                    entry["Project Code"], str(entry["Project Code"])
                )
                rows.append(entry_copy)
        monday += timedelta(days=7)

    if not rows:
        return pd.DataFrame(columns=TIMS_COLUMNS)

    df = pd.DataFrame(rows)[TIMS_COLUMNS]
    return df.sort_values(by=["Date", "bug_time_id"]).reset_index(drop=True)


def _save_entry(
    session: rq.Session,
    tims_name: str,
    uuid: str,
    project_id: int,
    issue_id: int,
    entry_date: date,
    duration: float,
    comment: str,
    edit_bug_id: str = "",
    edit_comment_id: str = "",
) -> dict:
    if duration <= 0:
        raise TimsAPIError("Duration must be greater than 0.")

    week_monday = _monday_of_week(entry_date)
    prev_monday = week_monday - timedelta(days=7)

    data = {
        "Projects": str(int(project_id)),
        "username": uuid.strip(),
        "edit_bug_id": str(edit_bug_id),
        "edit_comment_id": str(edit_comment_id),
        "bugkeyword": "",
        "SearchedBug": str(int(issue_id)),
        "TimeEntryDate": entry_date.strftime("%d/%m/%Y"),
        "Comments": comment or "",
        "Duration": f"{float(duration):.2f}",
        "current_active_start": week_monday.strftime("%Y-%m-%d"),
        "next_start": prev_monday.strftime("%Y-%m-%d"),
    }

    action = "update entry" if edit_bug_id else "create entry"
    try:
        resp = session.post(
            parameters["url"],
            headers={"Referer": referer_for(tims_name)},
            data=data,
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )
    except rq.RequestException as exc:
        raise TimsAPIError(f"TIMS {action} request failed: {exc}") from exc

    _check_response(resp, action)
    try:
        payload = resp.json()
    except ValueError as exc:
        snippet = resp.text[:200].strip()
        raise TimsAPIError(
            f"TIMS {action} returned an unexpected non-JSON response: {snippet}"
        ) from exc

    if not isinstance(payload, dict) or "start_date" not in payload:
        raise TimsAPIError(f"TIMS {action} returned an unexpected payload: {payload}")
    return payload


def create_entry(
    session: rq.Session,
    tims_name: str,
    uuid: str,
    project_id: int,
    issue_id: int,
    entry_date: date,
    duration: float,
    comment: str,
) -> dict:
    return _save_entry(
        session=session,
        tims_name=tims_name,
        uuid=uuid,
        project_id=project_id,
        issue_id=issue_id,
        entry_date=entry_date,
        duration=duration,
        comment=comment,
    )


def update_entry(
    session: rq.Session,
    tims_name: str,
    uuid: str,
    bug_time_id: str,
    comment_id: str,
    project_id: int,
    issue_id: int,
    entry_date: date,
    duration: float,
    comment: str,
) -> dict:
    if not str(bug_time_id).strip() or not str(comment_id).strip():
        raise TimsAPIError("Both bug_time_id and comment_id are required to update an entry.")
    return _save_entry(
        session=session,
        tims_name=tims_name,
        uuid=uuid,
        project_id=project_id,
        issue_id=issue_id,
        entry_date=entry_date,
        duration=duration,
        comment=comment,
        edit_bug_id=str(bug_time_id).strip(),
        edit_comment_id=str(comment_id).strip(),
    )


def delete_entry(
    session: rq.Session,
    tims_name: str,
    bug_time_id: str,
    comment_id: str,
) -> None:
    if not str(bug_time_id).strip() or not str(comment_id).strip():
        raise TimsAPIError("Both bug_time_id and comment_id are required to delete an entry.")

    url = f"{parameters['tims_mgs_url']}/delete_data_1.php"
    try:
        resp = session.post(
            url,
            headers={"Referer": referer_for(tims_name)},
            data={
                "bug_time_id": str(bug_time_id).strip(),
                "comment_id": str(comment_id).strip(),
            },
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )
    except rq.RequestException as exc:
        raise TimsAPIError(f"TIMS delete entry request failed: {exc}") from exc

    _check_response(resp, "delete entry")
    body = resp.text.strip()
    if any(err in body for err in ("Fatal error", "Parse error", "Warning:", "Notice:")):
        raise TimsAPIError(f"TIMS delete returned a server error: {body[:200]}")
