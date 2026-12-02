import json
import re
from urllib.parse import urlparse

import requests as rq

from data import parameters

# Cloudflare Browser Integrity Check rejects default Python/urllib user agents (error 1010).
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PANGOLIN_CSRF_HEADER = {"X-CSRF-Token": "x-csrf-protection"}
REQUEST_TIMEOUT = 20


class PangolinAuthError(Exception):
    pass


class PangolinSessionExpiredError(PangolinAuthError):
    pass


def create_session() -> rq.Session:
    session = rq.Session()
    session.headers.update({"User-Agent": BROWSER_USER_AGENT})
    return session


def has_pangolin_cookie(session: rq.Session | None) -> bool:
    if session is None:
        return False
    return any(cookie.name.startswith("p_session_token") for cookie in session.cookies)


def is_pangolin_auth_response(response: rq.Response) -> bool:
    if response.status_code == 401:
        return True
    location = response.headers.get("Location", "")
    if response.status_code in (301, 302, 303, 307, 308) and "/auth/resource/" in location:
        return True
    if "/auth/resource/" in (response.url or ""):
        return True
    return False


def _extract_resource_metadata(auth_page_html: str) -> dict:
    # Pangolin embeds resource metadata inside the Next.js RSC payload.
    patterns = [
        r'\\"resource\\":(\{[^}]+\})',
        r'"resource":(\{[^}]+\})',
    ]
    for pattern in patterns:
        match = re.search(pattern, auth_page_html)
        if match:
            raw = match.group(1).replace('\\"', '"')
            try:
                resource = json.loads(raw)
                if "id" in resource:
                    return resource
            except json.JSONDecodeError:
                continue
    raise PangolinAuthError(
        "Could not determine Pangolin resource ID from the authentication page."
    )


def discover_resource(
    session: rq.Session,
    target_url: str | None = None,
) -> dict:
    target = (target_url or parameters["base_url"]).rstrip("/") + "/"
    try:
        resp = session.get(
            target,
            headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )
    except rq.RequestException as exc:
        raise PangolinAuthError(f"Could not reach {target}: {exc}") from exc

    if resp.status_code == 200 and has_pangolin_cookie(session):
        return {"already_authenticated": True}

    location = resp.headers.get("Location", "")
    if resp.status_code not in (301, 302, 303, 307, 308) or "/auth/resource/" not in location:
        raise PangolinAuthError(
            f"Unexpected response from {target} (HTTP {resp.status_code}); "
            "expected a Pangolin authentication redirect."
        )

    parsed = urlparse(location)
    idp_base = f"{parsed.scheme}://{parsed.netloc}"

    try:
        auth_resp = session.get(
            location,
            headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
            timeout=REQUEST_TIMEOUT,
        )
        auth_resp.raise_for_status()
    except rq.RequestException as exc:
        raise PangolinAuthError(f"Could not load Pangolin auth page ({location}): {exc}") from exc

    resource = _extract_resource_metadata(auth_resp.text)
    return {
        "already_authenticated": False,
        "idp_base": idp_base,
        "resource_id": resource["id"],
        "resource_name": resource.get("name", ""),
        "auth_url": location,
    }


def _parse_api_json(response: rq.Response) -> dict:
    try:
        return response.json()
    except ValueError as exc:
        snippet = response.text[:200].strip()
        raise PangolinAuthError(
            f"Pangolin returned a non-JSON response (HTTP {response.status_code}): {snippet}"
        ) from exc


def request_email_otp(
    session: rq.Session,
    email: str,
    target_url: str | None = None,
) -> dict:
    cleaned_email = email.strip()
    if not cleaned_email:
        raise PangolinAuthError("Please enter your Pangolin email address.")

    meta = discover_resource(session, target_url=target_url)
    if meta.get("already_authenticated"):
        return {"already_authenticated": True, "email": cleaned_email}

    idp_base = meta["idp_base"]
    resource_id = meta["resource_id"]
    endpoint = f"{idp_base}/api/v1/auth/resource/{resource_id}/whitelist"

    try:
        resp = session.post(
            endpoint,
            json={"email": cleaned_email},
            headers=PANGOLIN_CSRF_HEADER,
            timeout=REQUEST_TIMEOUT,
        )
    except rq.RequestException as exc:
        raise PangolinAuthError(f"Failed to request Pangolin OTP: {exc}") from exc

    body = _parse_api_json(resp)
    if resp.status_code not in (200, 202) or not body.get("success"):
        message = body.get("message") or f"HTTP {resp.status_code}"
        raise PangolinAuthError(f"Pangolin rejected OTP request: {message}")

    data = body.get("data") or {}
    if not data.get("otpSent"):
        raise PangolinAuthError("Pangolin did not confirm that an OTP email was sent.")

    return {
        "already_authenticated": False,
        "idp_base": idp_base,
        "resource_id": resource_id,
        "resource_name": meta.get("resource_name", ""),
        "email": cleaned_email,
    }


def verify_email_otp(
    session: rq.Session,
    idp_base: str,
    resource_id: int,
    email: str,
    otp: str,
    target_url: str | None = None,
) -> rq.Session:
    cleaned_email = email.strip()
    cleaned_otp = otp.strip()
    if not cleaned_otp:
        raise PangolinAuthError("Please enter the OTP code from your email.")

    endpoint = f"{idp_base.rstrip('/')}/api/v1/auth/resource/{resource_id}/whitelist"
    try:
        resp = session.post(
            endpoint,
            json={"email": cleaned_email, "otp": cleaned_otp},
            headers=PANGOLIN_CSRF_HEADER,
            timeout=REQUEST_TIMEOUT,
        )
    except rq.RequestException as exc:
        raise PangolinAuthError(f"Failed to verify Pangolin OTP: {exc}") from exc

    body = _parse_api_json(resp)
    if resp.status_code != 200 or not body.get("success"):
        message = body.get("message") or f"HTTP {resp.status_code}"
        raise PangolinAuthError(f"Pangolin OTP verification failed: {message}")

    token = (body.get("data") or {}).get("session")
    if not token:
        raise PangolinAuthError("Pangolin did not return a session exchange token.")

    target = (target_url or parameters["base_url"]).rstrip("/") + "/"
    try:
        exchange_resp = session.get(
            target,
            params={"resource_session_request_param": token},
            headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT,
        )
    except rq.RequestException as exc:
        raise PangolinAuthError(f"Failed to exchange Pangolin session token: {exc}") from exc

    if is_pangolin_auth_response(exchange_resp) or not has_pangolin_cookie(session):
        raise PangolinAuthError(
            "Pangolin token exchange did not establish a session cookie."
        )

    return session
