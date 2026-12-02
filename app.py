from datetime import date

import pandas as pd
import streamlit as st

import clockify_api
from data import parameters
import pangolin_auth
import process
import tims_api
import upload


def _resolve_api_key() -> str | None:
    try:
        key = st.secrets["clockify"]["api_key"]
        if key and key != "replace-with-your-clockify-api-key":
            return key
    except (KeyError, FileNotFoundError, AttributeError):
        pass
    return st.session_state.get("clockify_api_key") or None


def _get_date_range(period_mode: str, key_prefix: str) -> tuple[date, date]:
    if period_mode == "Month":
        month_options = clockify_api.recent_month_options()
        labels = [label for label, _ in month_options]
        selected_label = st.selectbox(
            "Month",
            labels,
            index=0,
            key=f"{key_prefix}_month",
        )
        year, month = dict(month_options)[selected_label]
        return clockify_api.month_bounds(year, month)

    today = date.today()
    default_start = today.replace(day=1)
    selected = st.date_input(
        "Date range",
        value=(default_start, today),
        key=f"{key_prefix}_date_range",
    )
    if isinstance(selected, tuple) and len(selected) == 2:
        return selected[0], selected[1]
    if isinstance(selected, date):
        return selected, selected
    return default_start, today


def _init_state() -> None:
    defaults = {
        "entries": None,
        "tims_entries": None,
        "tims_range": None,
        "logged_in": False,
        "http_session": None,
        "otp_pending": None,
        "name": "",
        "uuid": "",
        "pangolin_email": "",
        "tims_projects": {},
        "tims_issues_cache": {},
        "auth_notice": None,
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def _reset_auth(notice: str | None = None) -> None:
    st.session_state.logged_in = False
    st.session_state.http_session = None
    st.session_state.otp_pending = None
    st.session_state.uuid = ""
    st.session_state.tims_entries = None
    st.session_state.tims_projects = {}
    st.session_state.tims_issues_cache = {}
    st.session_state.auth_notice = notice


def _handle_session_expired(exc: pangolin_auth.PangolinSessionExpiredError) -> None:
    _reset_auth(notice=str(exc))
    st.rerun()


def _get_project_issues(project_id: int) -> dict[int, str]:
    cache = st.session_state.tims_issues_cache
    if project_id not in cache:
        cache[project_id] = tims_api.fetch_project_issues(
            st.session_state.http_session,
            st.session_state.name,
            project_id,
        )
    return cache[project_id]


def _refresh_tims_entries() -> None:
    date_range = st.session_state.tims_range
    if not date_range:
        return
    start_date, end_date = date_range
    st.session_state.tims_entries = tims_api.list_entries(
        session=st.session_state.http_session,
        tims_name=st.session_state.name,
        uuid=st.session_state.uuid,
        start_date=start_date,
        end_date=end_date,
        projects=st.session_state.tims_projects,
    )


def _render_login() -> None:
    if st.session_state.auth_notice:
        st.warning(st.session_state.auth_notice)

    st.subheader("Sign in via Pangolin Email OTP")
    st.caption(
        f"Authenticates against `{parameters['base_url']}` in-app and keeps "
        "the Pangolin session cookie in memory for this session only."
    )

    name = st.text_input(
        "TIMS name",
        value=st.session_state.name,
        placeholder="e.g. Rich",
    )
    email = st.text_input(
        "Pangolin whitelisted email",
        value=st.session_state.pangolin_email,
        placeholder="name@maxwellgeosystems.com",
    )
    manual_uuid = st.text_input(
        "TIMS UUID (optional — auto-detected from TIMS name)",
        value="",
    )

    col_send, col_reset = st.columns([2, 1])
    with col_send:
        send_otp = st.button("Send OTP to email", type="primary")
    with col_reset:
        if st.session_state.otp_pending and st.button("Start over"):
            st.session_state.otp_pending = None
            st.session_state.http_session = None
            st.rerun()

    if send_otp:
        if not name.strip() or not email.strip():
            st.error("Please enter both your TIMS name and Pangolin email.")
        else:
            st.session_state.name = name.strip()
            st.session_state.pangolin_email = email.strip()
            st.session_state.auth_notice = None
            session = pangolin_auth.create_session()
            try:
                result = pangolin_auth.request_email_otp(session, email.strip())
                st.session_state.http_session = session
                st.session_state.otp_pending = result
                st.success(f"OTP sent to {result['email']}. Check your inbox and enter it below.")
            except pangolin_auth.PangolinAuthError as exc:
                st.error(str(exc))

    pending = st.session_state.otp_pending
    if pending:
        st.divider()
        otp_code = st.text_input(
            "One-Time Password (OTP) from email",
            type="password",
            key="pangolin_otp_input",
        )
        if st.button("Verify OTP & Sign In", type="primary"):
            if not name.strip():
                st.error("Please enter your TIMS name.")
            elif not pending.get("already_authenticated") and not otp_code.strip():
                st.error("Please enter the OTP code from your email.")
            else:
                try:
                    session = st.session_state.http_session or pangolin_auth.create_session()
                    if not pending.get("already_authenticated"):
                        session = pangolin_auth.verify_email_otp(
                            session=session,
                            idp_base=pending["idp_base"],
                            resource_id=pending["resource_id"],
                            email=pending["email"],
                            otp=otp_code.strip(),
                        )

                    st.session_state.http_session = session
                    st.session_state.otp_pending = {**pending, "already_authenticated": True}
                    st.session_state.name = name.strip()
                    st.session_state.pangolin_email = pending["email"]

                    ctx = tims_api.fetch_user_context(
                        session,
                        name.strip(),
                        fallback_uuid=manual_uuid.strip(),
                    )
                    st.session_state.uuid = ctx["uuid"]
                    st.session_state.tims_projects = ctx["projects"]
                    st.session_state.otp_pending = None
                    st.session_state.logged_in = True
                    st.session_state.auth_notice = None
                    st.rerun()
                except (pangolin_auth.PangolinAuthError, tims_api.TimsAPIError) as exc:
                    st.error(str(exc))


def _render_clockify_tab() -> None:
    st.subheader("Import from Clockify")

    secrets_key = None
    try:
        secrets_key = st.secrets["clockify"]["api_key"]
        if secrets_key == "replace-with-your-clockify-api-key":
            secrets_key = None
    except (KeyError, FileNotFoundError, AttributeError):
        secrets_key = None

    if not secrets_key:
        st.text_input(
            "Clockify API key",
            type="password",
            key="clockify_api_key",
            help="Create an API key in Clockify Profile settings. "
            "For local use, you can also set it in .streamlit/secrets.toml.",
        )

    period_mode = st.radio(
        "Select period",
        ["Month", "Date range"],
        horizontal=True,
        key="clockify_period_mode",
    )
    start_date, end_date = _get_date_range(period_mode, key_prefix="clockify")

    fetch_record = st.button(label="Fetch Clockify entries")

    if fetch_record:
        api_key = _resolve_api_key()
        if not api_key:
            st.error("Enter your Clockify API key to fetch entries.")
        else:
            try:
                entries, skipped = clockify_api.fetch_time_entries(
                    api_key, start_date, end_date
                )
                if entries.empty:
                    st.warning(
                        f"No completed time entries found between "
                        f"{start_date.strftime('%d/%m/%Y')} and "
                        f"{end_date.strftime('%d/%m/%Y')}."
                    )
                    st.session_state.entries = None
                else:
                    entries = process.remove_duplicates(entries)
                    entries = process.map_codes(entries)
                    entries = entries.sort_values(by="Date")
                    st.session_state.entries = entries
                    if skipped:
                        st.info(
                            f"Skipped {skipped} in-progress time "
                            f"{'entry' if skipped == 1 else 'entries'}."
                        )
                    st.dataframe(st.session_state.entries, use_container_width=True)
            except clockify_api.ClockifyAPIError as exc:
                st.error(str(exc))
            except Exception as exc:
                st.error(f"Failed to fetch Clockify entries: {exc}")

    if st.session_state.entries is not None and not fetch_record:
        st.dataframe(st.session_state.entries, use_container_width=True)

    if st.session_state.entries is not None:
        confirm = st.checkbox("Confirm data is correct before upload")
        upload_record = st.button(
            label="Upload record",
            disabled=not confirm,
            type="primary",
        )

        if upload_record:
            try:
                failed_df, session_expired = upload.upload_record(
                    st.session_state.entries,
                    st.session_state.uuid,
                    st.session_state.name,
                    st.session_state.http_session,
                )
                st.session_state.entries = None if failed_df.empty else failed_df
                if session_expired:
                    raise pangolin_auth.PangolinSessionExpiredError(
                        "Your Pangolin session expired during upload. "
                        "Re-authenticate with a new OTP to retry only the remaining entries."
                    )
                if failed_df.empty:
                    _refresh_tims_entries()
            except pangolin_auth.PangolinSessionExpiredError as exc:
                _handle_session_expired(exc)
            except Exception as exc:
                st.error(f"Upload failed: {exc}")


def _project_and_issue_selectors(
    key_prefix: str,
    default_project_id: int,
    default_issue_id: int,
    preserve_unlisted: bool = False,
) -> tuple[int, int]:
    projects: dict[int, str] = st.session_state.tims_projects
    if projects:
        project_options = dict(projects)
        if preserve_unlisted and default_project_id not in project_options:
            project_options = {
                default_project_id: "(Current / unlisted project)",
                **project_options,
            }
        project_ids = list(project_options.keys())
        default_idx = (
            project_ids.index(default_project_id)
            if default_project_id in project_ids
            else 0
        )
        project_id = st.selectbox(
            "Project",
            options=project_ids,
            index=default_idx,
            format_func=lambda pid: f"{pid} | {project_options[pid]}",
            key=f"{key_prefix}_project",
        )
        try:
            issues = _get_project_issues(project_id)
        except pangolin_auth.PangolinSessionExpiredError as exc:
            _handle_session_expired(exc)
        except tims_api.TimsAPIError as exc:
            st.warning(str(exc))
            issues = {}

        if issues:
            issue_options = dict(issues)
            if (
                preserve_unlisted
                and project_id == default_project_id
                and default_issue_id not in issue_options
            ):
                issue_options = {
                    default_issue_id: "(Current / unlisted issue)",
                    **issue_options,
                }
            issue_ids = list(issue_options.keys())
            issue_idx = (
                issue_ids.index(default_issue_id)
                if default_issue_id in issue_ids
                else 0
            )
            issue_id = st.selectbox(
                "Issue",
                options=issue_ids,
                index=issue_idx,
                format_func=lambda iid: f"{iid} | {issue_options[iid]}",
                key=f"{key_prefix}_issue",
            )
        else:
            issue_id = int(
                st.number_input(
                    "Issue Code",
                    min_value=1,
                    value=int(default_issue_id),
                    step=1,
                    key=f"{key_prefix}_issue_num",
                )
            )
        return int(project_id), int(issue_id)

    project_id = int(
        st.number_input(
            "Project Code",
            min_value=1,
            value=int(default_project_id),
            step=1,
            key=f"{key_prefix}_project_num",
        )
    )
    issue_id = int(
        st.number_input(
            "Issue Code",
            min_value=1,
            value=int(default_issue_id),
            step=1,
            key=f"{key_prefix}_issue_num",
        )
    )
    return project_id, issue_id


def _render_tims_crud_tab() -> None:
    st.subheader("Manage TIMS Entries")

    period_mode = st.radio(
        "Select period",
        ["Month", "Date range"],
        horizontal=True,
        key="tims_period_mode",
    )
    start_date, end_date = _get_date_range(period_mode, key_prefix="tims")

    if st.button("Fetch TIMS entries", type="primary"):
        try:
            st.session_state.tims_range = (start_date, end_date)
            _refresh_tims_entries()
        except pangolin_auth.PangolinSessionExpiredError as exc:
            _handle_session_expired(exc)
        except tims_api.TimsAPIError as exc:
            st.error(str(exc))

    tims_df: pd.DataFrame | None = st.session_state.tims_entries
    if tims_df is not None:
        if tims_df.empty:
            st.info("No TIMS entries found in the selected period.")
        else:
            total_hours = tims_df["Duration"].sum()
            st.caption(
                f"Showing {len(tims_df)} {'entry' if len(tims_df) == 1 else 'entries'} "
                f"(total {total_hours:.2f} hrs)."
            )
            st.dataframe(tims_df, use_container_width=True)

            entry_rows = {}
            entry_labels = {}
            for _, row in tims_df.iterrows():
                entry_key = f"{row['bug_time_id']}:{row['comment_id']}"
                entry_rows[entry_key] = row
                entry_labels[entry_key] = (
                    f"{row['Date'].strftime('%d/%m/%Y')} | {row['Duration']:.2f}h | "
                    f"Proj {row['Project Code']} / Issue {row['Issue Code']} | "
                    f"{row['Comment'] or '(no comment)'} "
                    f"[id={row['bug_time_id']}]"
                )

            st.divider()
            with st.expander("Update an existing entry"):
                selected_key = st.selectbox(
                    "Select entry to edit",
                    options=list(entry_labels.keys()),
                    format_func=lambda k: entry_labels[k],
                    key="tims_edit_select",
                )
                selected_row = entry_rows[selected_key]
                edit_key = f"edit_{selected_row['bug_time_id']}"

                edit_project_id, edit_issue_id = _project_and_issue_selectors(
                    key_prefix=edit_key,
                    default_project_id=int(selected_row["Project Code"]),
                    default_issue_id=int(selected_row["Issue Code"]),
                    preserve_unlisted=True,
                )
                edit_date = st.date_input(
                    "Date",
                    value=selected_row["Date"],
                    key=f"{edit_key}_date",
                )
                edit_duration = st.number_input(
                    "Duration (hours)",
                    min_value=0.01,
                    max_value=24.0,
                    value=max(0.01, float(selected_row["Duration"])),
                    step=0.05,
                    format="%.2f",
                    key=f"{edit_key}_duration",
                )
                edit_comment = st.text_input(
                    "Comment",
                    value=str(selected_row["Comment"] or ""),
                    key=f"{edit_key}_comment",
                )
                confirm_update = st.checkbox(
                    f"Confirm updating entry id={selected_row['bug_time_id']}",
                    key=f"{edit_key}_confirm",
                )
                if st.button(
                    "Save changes",
                    disabled=not confirm_update,
                    key=f"{edit_key}_submit",
                ):
                    try:
                        tims_api.update_entry(
                            session=st.session_state.http_session,
                            tims_name=st.session_state.name,
                            uuid=st.session_state.uuid,
                            bug_time_id=str(selected_row["bug_time_id"]),
                            comment_id=str(selected_row["comment_id"]),
                            project_id=edit_project_id,
                            issue_id=edit_issue_id,
                            entry_date=edit_date,
                            duration=float(edit_duration),
                            comment=edit_comment,
                        )
                        _refresh_tims_entries()
                        st.success(f"Updated entry id={selected_row['bug_time_id']}.")
                        st.rerun()
                    except pangolin_auth.PangolinSessionExpiredError as exc:
                        _handle_session_expired(exc)
                    except tims_api.TimsAPIError as exc:
                        st.error(str(exc))

            with st.expander("Delete entries"):
                selected_delete_keys = st.multiselect(
                    "Select entries to delete",
                    options=list(entry_labels.keys()),
                    format_func=lambda k: entry_labels[k],
                    key="tims_delete_select",
                )
                if selected_delete_keys:
                    to_delete = pd.DataFrame([entry_rows[k] for k in selected_delete_keys])
                    st.warning("The following entries will be permanently deleted from TIMS:")
                    st.dataframe(to_delete, use_container_width=True)
                    delete_confirm_key = (
                        "tims_delete_confirm_" + "_".join(sorted(selected_delete_keys))
                    )
                    confirm_delete = st.checkbox(
                        f"Confirm permanent deletion of {len(to_delete)} "
                        f"{'entry' if len(to_delete) == 1 else 'entries'}",
                        key=delete_confirm_key,
                    )
                    if st.button(
                        "Delete selected entries",
                        disabled=not confirm_delete,
                        type="primary",
                        key="tims_delete_submit",
                    ):
                        deleted_count = 0
                        errors = []
                        for _, row in to_delete.iterrows():
                            try:
                                tims_api.delete_entry(
                                    session=st.session_state.http_session,
                                    tims_name=st.session_state.name,
                                    bug_time_id=str(row["bug_time_id"]),
                                    comment_id=str(row["comment_id"]),
                                )
                                deleted_count += 1
                            except pangolin_auth.PangolinSessionExpiredError as exc:
                                _handle_session_expired(exc)
                            except tims_api.TimsAPIError as exc:
                                errors.append(f"id={row['bug_time_id']}: {exc}")

                        try:
                            _refresh_tims_entries()
                        except pangolin_auth.PangolinSessionExpiredError as exc:
                            _handle_session_expired(exc)

                        if errors:
                            st.error(
                                f"Deleted {deleted_count} of {len(to_delete)} entries. "
                                f"Errors: {'; '.join(errors)}"
                            )
                        else:
                            st.success(
                                f"Deleted {deleted_count} "
                                f"{'entry' if deleted_count == 1 else 'entries'}."
                            )
                            st.rerun()

    st.divider()
    with st.expander("Create a single TIMS entry"):
        create_project_id, create_issue_id = _project_and_issue_selectors(
            key_prefix="create_single",
            default_project_id=parameters["default_project_code"],
            default_issue_id=parameters["default_issue_code"],
        )
        create_date = st.date_input(
            "Date",
            value=date.today(),
            key="create_single_date",
        )
        create_duration = st.number_input(
            "Duration (hours)",
            min_value=0.01,
            max_value=24.0,
            value=0.50,
            step=0.05,
            format="%.2f",
            key="create_single_duration",
        )
        create_comment = st.text_input(
            "Comment",
            value="",
            key="create_single_comment",
        )
        if st.button("Create TIMS entry", key="create_single_submit"):
            try:
                tims_api.create_entry(
                    session=st.session_state.http_session,
                    tims_name=st.session_state.name,
                    uuid=st.session_state.uuid,
                    project_id=create_project_id,
                    issue_id=create_issue_id,
                    entry_date=create_date,
                    duration=float(create_duration),
                    comment=create_comment,
                )
                if st.session_state.tims_range:
                    _refresh_tims_entries()
                st.success("TIMS entry created.")
            except pangolin_auth.PangolinSessionExpiredError as exc:
                _handle_session_expired(exc)
            except tims_api.TimsAPIError as exc:
                st.error(str(exc))


_init_state()
st.title("Clockify :arrow_right: TIMS")

if not st.session_state.logged_in or not pangolin_auth.has_pangolin_cookie(
    st.session_state.http_session
):
    _render_login()
else:
    with st.sidebar:
        st.subheader("Session")
        st.write(f"**TIMS user:** {st.session_state.name}")
        st.caption(f"UUID: `{st.session_state.uuid}`")
        st.caption(f"Pangolin: `{st.session_state.pangolin_email}`")
        if st.button("Log out / Re-authenticate"):
            _reset_auth()
            st.rerun()

    tab_clockify, tab_tims = st.tabs(["Import from Clockify", "Manage TIMS Entries"])
    with tab_clockify:
        _render_clockify_tab()
    with tab_tims:
        _render_tims_crud_tab()
