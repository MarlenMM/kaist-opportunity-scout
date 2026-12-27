"""Authenticated HTTP sessions: probes, cookie fallbacks, and the Kaikey SSO login provider hook.

When `KAIKEY_STATE` is configured, `kaist_scout.login_provider` performs automated passwordless
KAIST SSO sign-in for Portal, NewAra, and Dooray mail. Portal and NewAra fall back to static browser
session cookies (`KAIST_COOKIE`, `NEWARA_COOKIE`) when it is unset or fails; Dooray mail uses
`DOORAY_COOKIE` only when it is unset.

Any custom `kaist_scout.login_provider` implementation must expose:

    is_configured() -> bool
    authenticate_kaist_portal(session) -> bool
    authenticate_newara(session, use_cookie_cache: bool = True) -> bool
    authenticate_dooray(session) -> requests.Response   # the response carrying the SAML form

Provider errors must be content-free: they are written to workflow logs.
"""

from __future__ import annotations

import functools
import importlib
from types import ModuleType
from typing import Optional

import requests

PORTAL_BASE = "https://portal.kaist.ac.kr"
PORTAL_PROBE_URL = f"{PORTAL_BASE}/wz/api/board/recents"
NEWARA_BASE = "https://newara.sparcs.org"
NEWARA_PROBE_URL = f"{NEWARA_BASE}/api/articles/"
LOGIN_PROVIDER_MODULE = "kaist_scout.login_provider"


def verify_portal_session(session: requests.Session) -> str:
    """Probes an authenticated KAIST Portal API endpoint.

    Returns:
        "ok"            -> HTTP 200 JSON listing returned for a logged-in user
        "unauthorized"  -> HTTP 401/403, an HTML SSO/login page, or an anonymous listing
        "error"         -> network failure or 5xx (portal unavailable, auth state unknown)
    """
    try:
        resp = session.get(
            PORTAL_PROBE_URL,
            params={"pageIndex": "1", "recordCountPerPage": "1"},
            headers={"Accept": "*/*"},
            timeout=15,
        )
    except requests.exceptions.RequestException:
        return "error"
    if resp.status_code in (401, 403):
        return "unauthorized"
    if resp.status_code != 200:
        return "error"
    try:
        js = resp.json()
    except ValueError:
        return "unauthorized"
    if not isinstance(js, dict) or not isinstance(js.get("data"), list):
        return "unauthorized"
    items = js["data"]
    if items and isinstance(items[0], dict) and "loginId" in items[0] and not items[0].get("loginId"):
        return "unauthorized"
    return "ok"


def verify_newara_session(session: requests.Session) -> str:
    """Probes an authenticated KAIST NewAra API endpoint.

    Returns:
        "ok"            -> HTTP 200 JSON listing with `results` list returned for a logged-in user
        "unauthorized"  -> HTTP 401/403 or non-JSON login page
        "error"         -> network failure or 5xx (NewAra unavailable, auth state unknown)
    """
    try:
        resp = session.get(
            NEWARA_PROBE_URL,
            params={"page": "1", "page_size": "1"},
            headers={"Accept": "application/json"},
            timeout=15,
        )
    except requests.exceptions.RequestException:
        return "error"
    if resp.status_code in (401, 403):
        return "unauthorized"
    if resp.status_code != 200:
        return "error"
    try:
        js = resp.json()
    except ValueError:
        return "unauthorized"
    if not isinstance(js, dict) or not isinstance(js.get("results"), list):
        return "unauthorized"
    return "ok"


def apply_cookie_header(
    session: requests.Session,
    raw: str,
    domain: Optional[str] = None,
    bare_value_name: Optional[str] = None,
) -> None:
    """Loads a browser `Cookie:` header (or `name=value; ...` string) into the session.

    A bare value without `=` is stored under `bare_value_name` when one is given (for example a
    copied JSESSIONID).
    """
    clean = (raw or "").strip().strip('"').strip("'")
    if clean.lower().startswith("cookie:"):
        clean = clean[7:].strip()
    if bare_value_name and "=" not in clean and len(clean) >= 20:
        session.cookies.set(bare_value_name, clean)
        return
    for part in clean.split(";"):
        if "=" in part:
            name, value = part.strip().split("=", 1)
            if domain:
                session.cookies.set(name.strip(), value.strip(), domain=domain)
            else:
                session.cookies.set(name.strip(), value.strip())


@functools.lru_cache(maxsize=1)
def login_provider() -> Optional[ModuleType]:
    """Imports the optional SSO login provider, or returns None when it is not installed."""
    try:
        return importlib.import_module(LOGIN_PROVIDER_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name == LOGIN_PROVIDER_MODULE:
            return None
        raise


def automated_login_available() -> bool:
    """True when an SSO login provider is installed and has credentials configured."""
    provider = login_provider()
    return bool(provider is not None and provider.is_configured())


def authenticate_kaist_portal(session: requests.Session) -> bool:
    """Signs the session in to KAIST Portal through the login provider (False if unavailable)."""
    if not automated_login_available():
        return False
    return bool(login_provider().authenticate_kaist_portal(session))


def authenticate_newara(session: requests.Session, use_cookie_cache: bool = True) -> bool:
    """Signs the session in to KAIST NewAra through the login provider (False if unavailable)."""
    if not automated_login_available():
        return False
    return bool(login_provider().authenticate_newara(session, use_cookie_cache=use_cookie_cache))


def authenticate_dooray(session: requests.Session) -> requests.Response:
    """Completes KAIST SSO for Dooray mail; returns the response that carries the SAML form."""
    if not automated_login_available():
        raise RuntimeError("No SSO login provider is configured")
    return login_provider().authenticate_dooray(session)
