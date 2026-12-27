"""Core run loop: board collectors, persistent state, two-stage AI evaluation and `main()`.

Supporting modules: `boards` (catalogue), `sessions` (authentication), `prefilter` (deterministic
filters), `documents` / `text` (attachment and HTML extraction), `prompts` (eligibility rules),
`mailbox` (KAIST email source) and `digest` (rendering and SMTP delivery).

Each run (scheduled daily by GitHub Actions, with a backup run that exits early when the primary
run already completed):
1. Gathers all notices since each source's last completed scan (48-hour overlap) across KAIST
   Portal and KAIST NewAra (plus any persisted pending retries), applying the 4-stage
   deterministic pre-filter.
2. Fetches full content for each surviving candidate (both Korean `lang=ko` and author-provided
   English `lang=en` on KAIST Portal; TipTap ProseMirror JSON AST / HTML + author self-comment
   updates/closures on KAIST NewAra) and inspects it individually 1-by-1 (cleaned text +
   extracted Office/HWP text + attached posters/flyers/PDFs up to 15 MB multimodally).
3. Evaluates in two stages:
   - Stage 1 (Decision Gatekeeper): `gemini-decision-1` (200 RPM, 10,000 RPD) decides whether
     the announcement or email contains an eligible opportunity or high-value perk. Rejections
     finish immediately in ~0.35s without consuming any generative Flash quota.
   - Stage 2 (Digest Finalization): For items approved by `gemini-decision-1` (or if the
     decision endpoint is unavailable), `gemini-3.8-flash` (cascading to 3.6/3.5-lite)
     extracts and finalizes the structured English digest card fields.
4. If opportunities are found, compiles them into ONE lightweight, attachment-free morning
   briefing email (KAIST Portal & KAIST Ara deep-links, concise opportunity cards, Gmail-size budget).
5. If no opportunities are found, sends zero emails (keeps inbox clean).
"""

import base64
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import html
import io
import json
import os
import re
import sys
import time
import traceback
import unicodedata
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple
import requests
from google import genai
from google.genai import types

try:
    from zoneinfo import ZoneInfo

    _PACIFIC_TZ: Any = ZoneInfo("America/Los_Angeles")
except Exception:  # pragma: no cover - tzdata missing
    _PACIFIC_TZ = timezone(timedelta(hours=-8))

from .sessions import (
    NEWARA_BASE,
    PORTAL_BASE,
    apply_cookie_header,
    authenticate_kaist_portal,
    authenticate_newara,
    automated_login_available,
    verify_newara_session,
    verify_portal_session,
)
from .prefilter import (
    ALLOWED_ARA_BOARD_IDS as ALLOWED_ARA_BOARD_IDS,
    canonicalize_title,
    is_ara_closed_by_author_comment,
    is_ara_deleted,
    select_best_duplicate_candidate_key,
    should_process_announcement,
    strip_stage2_closed_markers,
)
from .prompts import (
    DECISION_CRITERIA,
    DECISION_REASON_CRITERIA,
    DECISION_REASON_LABELS,
    DECISION_STAGE_INSTRUCTIONS,
    EMAIL_DECISION_STAGE_INSTRUCTIONS,
    EMAIL_OPPORTUNITY_INSTRUCTIONS,
    OPPORTUNITY_PROMPT,
    STAGE_B_DIGEST_FINALIZATION_NOTE,
)
from .boards import (
    BOARD_DETAIL_API_TMPL,
    BOARD_NAMES,
    DOWNLOAD_API_TMPL,
    NEWARA_ARTICLE_DETAIL_API_TMPL,
    NEWARA_ARTICLES_API,
    RECENTS_API,
    RECENTS_DETAIL_API_TMPL,
    _raw_ara_article_id,
    is_newara_post,
)
from .digest import (
    _display_board_name,
    _extract_title_dates,
    get_digest_recipients,
    send_cookie_expired_alert,
    send_daily_digest_email,
)
from .documents import (
    MAX_AI_MEDIA_BYTES,
    MAX_AI_MEDIA_PARTS,
    MAX_ATTACHMENTS_TO_SCAN,
    MAX_INLINE_IMAGES,
    extract_embedded_office_images,
    extract_office_attachment_text,
    extract_pdf_uris,
    get_image_dimensions,
    inspect_media_bytes,
)
from .text import (
    _PLACEHOLDER_BODY_PREFIXES,
    _attach_english_version,
    _line_language,
    clean_html_for_ai,
)
from .mailbox import (
    MAIL_BASE, DoorayClient, DoorayError, EmailRegister, email_enabled, email_requested, is_email_post,
)

SEEN_POSTS_FILE = os.getenv("SCOUT_STATE_FILE", "").strip() or "seen_posts.json"
KST = timezone(timedelta(hours=9))
DEDUP_TITLE_WINDOW_DAYS = 14  # Rolling 14-day window for cross-board & [재안내] repost deduplication
LOOKBACK_HOURS = 48  # Self-healing listing window against delayed/dropped GitHub cron runs
MAX_PENDING_RETRY_ATTEMPTS = 5  # Failed processing attempts before a pending notice is surfaced as unprocessed
MAX_PENDING_RETRY_AGE_DAYS = 7  # Pending notices older than this are surfaced as unprocessed
RUN_TIME_BUDGET_SECONDS = int(os.getenv("SCOUT_RUN_BUDGET_SECONDS", "1500") or 1500)
MAX_REAUTH_PER_RUN = 2

# Stage 1 Gatekeeper: Gemini Decision 1 (200 RPM, 50,000 Peak Input TPM, 10,000 RPD on free tier).
DECISION_MODEL_NAME = "gemini-decision-1"
DECISION_PEAK_TPM_LIMIT = 50000
DECISION_TPM_SAFETY_BUDGET = 45000  # 90% of 50K peak input TPM to absorb tokenizer estimation variance
DECISION_TPM_WINDOW_SECONDS = 60.0
DECISION_MAX_SINGLE_CALL_TOKENS = 16000  # Max estimated input tokens for a single Stage-1 request
DECISION_MAX_TEXT_CHARS = 12000  # Stage-1 text cap (~3.5K-4.5K tokens); Stage 2 receives full text
DECISION_MAX_VISUAL_PARTS = 4  # Stage-1 visual cap (posters + scanned PDFs without extracted text)
DECISION_PDF_EXTRACTED_TEXT_SKIP_CHARS = 200  # Skip redundant binary PDF in Stage 1 when text is already extracted
DECISION_MODEL_CONFIG: Dict[str, Any] = {
    "name": DECISION_MODEL_NAME,
    "api_version": "v1beta",
    "daily_budget": 10000,
    "peak_tpm_limit": DECISION_PEAK_TPM_LIMIT,
    "tpm_safety_budget": DECISION_TPM_SAFETY_BUDGET,
    "pacing_seconds": 0.35,  # 200 RPM = 0.30s/req; 0.35s leaves safe headroom
    "approve_threshold": 0.35,  # Fail-open lenient threshold: >= 0.35 advances to Gemini 3.8 Flash
}
DECISION_REQUEST_TIMEOUT_SECONDS = float(
    max(5, int(os.getenv("SCOUT_DECISION_TIMEOUT_SECONDS", "45")))
)
_DECISION_TPM_WINDOW: List[Tuple[float, int]] = []

# Stage 2 Digest & Finalization Cascade: Project limits verified in AI Studio; 429 responses remain authoritative.
MODELS_CASCADE = [
    {"name": "gemini-3.8-flash", "has_thinking": True, "daily_budget": 20},
    {"name": "gemini-3.6-flash", "has_thinking": True, "daily_budget": 20},
    {"name": "gemini-3.5-flash-lite", "has_thinking": True, "daily_budget": 500,
     "pacing_seconds": 4.5},  # below this project's 15 RPM limit
]
_MODEL_OUTAGE_UNTIL: Dict[str, float] = {}
MODEL_OUTAGE_COOLDOWN_SECONDS = 300


def _all_models_unavailable(daily_exhausted: Set[str]) -> bool:
    return all(m["name"] in daily_exhausted or _MODEL_OUTAGE_UNTIL.get(m["name"], 0) > time.monotonic()
               for m in MODELS_CASCADE)
REQUEST_PACING_SECONDS = 12.5  # Default for the preferred models' 5 RPM limit
# Gemini 3 guidance: keep the default temperature (1.0) and steer reasoning with `thinking_level`.
GEMINI_THINKING_LEVEL = (os.getenv("GEMINI_THINKING_LEVEL", "medium") or "medium").strip().upper()


def parse_post_datetime(dt_str: str) -> datetime:
    """Parses 'YYYY.MM.DD HH:MM:SS' (or ISO-8601) into a timezone-aware KST datetime."""
    if not dt_str:
        return datetime.min.replace(tzinfo=KST)
    s = str(dt_str).strip()
    try:
        dt = datetime.strptime(s, "%Y.%m.%d %H:%M:%S")
        return dt.replace(tzinfo=KST)
    except Exception:
        pass
    try:
        iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso_s)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=KST)
        return dt.astimezone(KST)
    except Exception:
        return datetime.min.replace(tzinfo=KST)


_PENDING_RETRIES: Dict[str, Dict[str, Any]] = {}
# Extra persisted run metadata: Gemini usage per Pacific-time quota day + last completed run timestamp.
_STATE_META: Dict[str, Any] = {}


def _format_kst(dt: datetime) -> str:
    return dt.astimezone(KST).strftime("%Y.%m.%d %H:%M:%S")


def _normalize_pending_retries(raw: Any, now_kst: datetime) -> Dict[str, Dict[str, Any]]:
    """Accepts the legacy list format (`["pstNo", ...]`) or the structured dict format
    (`{pstNo: {"first_seen", "attempts", "reason", "board_no", "board_nm", "title", "reg_dt", ...}}`).
    """
    now_str = _format_kst(now_kst)
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, list):
        for x in raw:
            pid = str(x).strip()
            if pid:
                out[pid] = {"first_seen": now_str, "attempts": 1, "reason": "legacy pending retry"}
    elif isinstance(raw, dict):
        for k, v in raw.items():
            pid = str(k).strip()
            if not pid:
                continue
            rec = dict(v) if isinstance(v, dict) else {}
            try:
                rec["attempts"] = max(0, int(rec.get("attempts") or 0))
            except (ValueError, TypeError):
                rec["attempts"] = 1
            if parse_post_datetime(str(rec.get("first_seen") or "")) == datetime.min.replace(tzinfo=KST):
                rec["first_seen"] = now_str
            out[pid] = rec
    return out


def load_seen_state(now_kst: datetime) -> Tuple[Set[str], Dict[str, Dict[str, Any]]]:
    """Loads previously processed post IDs and 14-day rolling canonical title fingerprints.

    Backward-compatible with both legacy list format (`["pstNo", ...]`) and the structured
    dict format (`{"post_ids": [...], "canonical_titles": {...}, "pending_retry_ids": {...}}`).
    Ignores any Stage 1 board-only pre-filter entries so a Tier D board exclusion can never
    poison a cross-posted sibling copy on an allowed Tier A/B/C board. Pending retries
    (`_PENDING_RETRIES`) and run metadata (`_STATE_META`) are loaded into module globals.
    """
    global _PENDING_RETRIES, _STATE_META
    seen_ids: Set[str] = set()
    seen_titles: Dict[str, Dict[str, Any]] = {}
    _PENDING_RETRIES = {}
    _STATE_META = {}
    title_cutoff = now_kst - timedelta(days=DEDUP_TITLE_WINDOW_DAYS)

    if os.path.exists(SEEN_POSTS_FILE):
        try:
            with open(SEEN_POSTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                seen_ids = set(str(x) for x in data)
            elif isinstance(data, dict):
                seen_ids = set(str(x) for x in data.get("post_ids", []))
                raw_pending = (
                    data.get("pending_retry_ids")
                    if "pending_retry_ids" in data
                    else data.get("pending_retries")
                )
                _PENDING_RETRIES = {
                    pid: rec
                    for pid, rec in _normalize_pending_retries(raw_pending, now_kst).items()
                    if pid not in seen_ids
                }
                if isinstance(data.get("gemini_usage"), dict):
                    _STATE_META["gemini_usage"] = data["gemini_usage"]
                if isinstance(data.get("kaist_email"), dict):
                    _STATE_META["kaist_email"] = data["kaist_email"]
                if isinstance(data.get("board_scan_watermarks"), dict):
                    _STATE_META["board_scan_watermarks"] = data["board_scan_watermarks"]
                if isinstance(data.get("board_scan_incomplete"), list):
                    _STATE_META["board_scan_incomplete"] = data["board_scan_incomplete"]
                last_run_val = data.get("last_completed_run_kst") or data.get("last_completed_run")
                if last_run_val:
                    if isinstance(last_run_val, dict):
                        last_str = str(
                            last_run_val.get("kst")
                            or last_run_val.get("ts")
                            or last_run_val.get("date")
                            or ""
                        )
                        _STATE_META["last_completed_run"] = last_run_val
                    else:
                        last_str = str(last_run_val)
                    if last_str:
                        _STATE_META["last_completed_run_kst"] = last_str
                raw_titles = data.get("canonical_titles", {})
                if isinstance(raw_titles, dict):
                    for ct, meta in raw_titles.items():
                        if not isinstance(meta, dict):
                            continue
                        if meta.get("status") == "prefiltered" and str(meta.get("reason", "")).startswith("Stage 1"):
                            continue
                        ts_dt = parse_post_datetime(str(meta.get("ts", "")))
                        if ts_dt >= title_cutoff:
                            seen_titles[str(ct)] = meta
        except Exception as e:
            print(f"[WARN] Could not read {SEEN_POSTS_FILE}: {e}")
            if email_enabled():
                raise RuntimeError("Cannot load scout state; refusing to reset email processing history") from None

    return seen_ids, seen_titles


def _is_today_completed_kst(meta: Dict[str, Any], now_kst: datetime) -> Tuple[bool, str]:
    """Checks whether `last_completed_run_kst` / `last_completed_run` matches today's KST date."""
    raw = meta.get("last_completed_run_kst") or meta.get("last_completed_run") or ""
    if isinstance(raw, dict):
        if raw.get("status") and str(raw.get("status")).lower() not in ("ok", "completed", "success", "true"):
            return False, ""
        raw_str = str(raw.get("kst") or raw.get("ts") or raw.get("date") or "")
    else:
        raw_str = str(raw)
    norm_prefix = raw_str.strip()[:10].replace("-", ".")
    return (norm_prefix == now_kst.strftime("%Y.%m.%d"), raw_str.strip())


def board_scan_cutoff(source: str, now_kst: datetime) -> datetime:
    """Keep the usual overlap, expanding back to the last durable collection after downtime."""
    default = now_kst - timedelta(hours=LOOKBACK_HOURS)
    previous = (_STATE_META.get("board_scan_watermarks") or {}).get(source)
    if not previous:
        previous = _STATE_META.get("last_completed_run_kst")
    stamp = parse_post_datetime(str(previous or ""))
    if datetime.min.replace(tzinfo=KST) < stamp <= now_kst:
        return min(default, stamp - timedelta(hours=2))
    return default


class NoticeListing(list):
    """Collected records plus proof that the requested time window was fully traversed."""
    complete = False


MAX_SAVED_POST_IDS = 1000
MAX_SAVED_ARA_POST_IDS = 1000
MAX_SAVED_TITLES = 800


def _pst_sort_key(x: str) -> Tuple[int, int, str]:
    s = str(x).strip()
    if s.isdigit():
        return (1, int(s), s)
    if s.lower().startswith("ara:") and s[4:].strip().isdigit():
        return (0, int(s[4:].strip()), s)
    return (-1, -1, s)


def save_seen_state(
    seen_ids: Set[str],
    seen_titles: Dict[str, Dict[str, Any]],
    now_kst: datetime,
    pending_retry_ids: Optional[Any] = None,
) -> None:
    """Saves active post IDs (up to 1,000 Portal IDs + 1,000 NewAra `ara:` IDs in separate namespaces),
    14-day rolling canonical title fingerprints, persistent pending retries (`{pstNo: {first_seen,
    attempts, reason, ...}}` carried forward until recovered or surfaced), and run metadata
    (Gemini usage per quota day, last completed run).
    """
    global _PENDING_RETRIES
    clean_seen = [str(x).strip() for x in seen_ids if str(x).strip()]
    portal_recent = sorted(
        (x for x in clean_seen if not x.lower().startswith("ara:")),
        key=_pst_sort_key,
        reverse=True,
    )[:MAX_SAVED_POST_IDS]
    ara_recent = sorted(
        (x for x in clean_seen if x.lower().startswith("ara:")),
        key=_pst_sort_key,
        reverse=True,
    )[:MAX_SAVED_ARA_POST_IDS]
    recent_ids = portal_recent + ara_recent
    title_cutoff = now_kst - timedelta(days=DEDUP_TITLE_WINDOW_DAYS)

    pruned_titles: List[Tuple[str, Dict[str, Any]]] = []
    for ct, meta in seen_titles.items():
        if not ct or not isinstance(meta, dict):
            continue
        ts_dt = parse_post_datetime(str(meta.get("ts", "")))
        if ts_dt >= title_cutoff:
            pruned_titles.append((ct, meta))

    # Sort newest first and cap at MAX_SAVED_TITLES canonical title entries (~2 weeks of portal + Ara volume)
    pruned_titles.sort(key=lambda item: str(item[1].get("ts", "")), reverse=True)
    titles_dict = {ct: meta for ct, meta in pruned_titles[:MAX_SAVED_TITLES]}

    recent_id_set = set(recent_ids)
    if isinstance(pending_retry_ids, dict):
        normalized = _normalize_pending_retries(pending_retry_ids, now_kst)
    elif pending_retry_ids:
        normalized = _normalize_pending_retries(list(pending_retry_ids), now_kst)
    else:
        normalized = {}
    active_retries = {pid: rec for pid, rec in normalized.items() if pid not in recent_id_set}
    _PENDING_RETRIES = active_retries

    payload: Dict[str, Any] = {
        "post_ids": recent_ids,
        "canonical_titles": titles_dict,
    }
    if active_retries:
        payload["pending_retry_ids"] = {
            pid: active_retries[pid]
            for pid in sorted(active_retries, key=_pst_sort_key, reverse=True)
        }
    if _STATE_META.get("gemini_usage"):
        payload["gemini_usage"] = _STATE_META["gemini_usage"]
    if _STATE_META.get("kaist_email"):
        payload["kaist_email"] = _STATE_META["kaist_email"]
    if _STATE_META.get("last_completed_run_kst"):
        payload["last_completed_run_kst"] = _STATE_META["last_completed_run_kst"]
    for key in ("board_scan_watermarks", "board_scan_incomplete"):
        if key in _STATE_META:
            payload[key] = _STATE_META[key]
    tmp_path = f"{SEEN_POSTS_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, SEEN_POSTS_FILE)


def _is_same_writer_prefix_match(
    ct_a: str,
    writer_a: str,
    bno_a: Any,
    dt_a: datetime,
    ct_b: str,
    writer_b: str,
    bno_b: Any,
    dt_b: datetime,
) -> bool:
    """Returns True when two notices are posted by the same writer on different boards
    within 24 hours and one canonical title (>= 12 chars) is a prefix of the other.
    """
    if len(ct_a) < 12 or len(ct_b) < 12 or not writer_a or writer_a != writer_b:
        return False
    if str(bno_a or "").strip() == str(bno_b or "").strip():
        return False
    if abs((dt_a - dt_b).total_seconds()) > 86400:
        return False
    return ct_a.startswith(ct_b) or ct_b.startswith(ct_a)


def find_matching_seen_title(
    ct: str,
    writer: str,
    board_no: Any,
    reg_dt_str: str,
    seen_titles: Dict[str, Dict[str, Any]],
) -> Tuple[str, Dict[str, Any]]:
    """Finds a matching entry in seen_titles via exact 14-day canonical title or 24-hour
    same-writer cross-board prefix match.
    """
    if not ct:
        return "", {}
    if ct in seen_titles:
        return ct, seen_titles[ct]

    # Secondary check: same writer posting across different boards within 24 hours where
    # one canonical title is a prefix of the other (min length >= 12 chars, e.g.
    # 'TOEFL iBT 온라인 설명회' on Board 23 vs 'TOEFL iBT 온라인 설명회(11/6)' on Board 48).
    if len(ct) >= 12 and writer:
        cur_dt = parse_post_datetime(reg_dt_str)
        for prev_ct, meta in seen_titles.items():
            prev_dt = parse_post_datetime(str(meta.get("ts", "")))
            if _is_same_writer_prefix_match(
                ct,
                writer,
                board_no,
                cur_dt,
                prev_ct,
                str(meta.get("writer") or "").strip(),
                meta.get("board_no"),
                prev_dt,
            ):
                return prev_ct, meta

    return "", {}


def get_portal_session() -> requests.Session:
    """Configures a requests session: SSO login provider first, then the `KAIST_COOKIE` fallback."""
    session = requests.Session()
    cookie_str = os.getenv("KAIST_COOKIE", "").strip()

    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Referer": f"{PORTAL_BASE}/kaist/portal/board/ntc/0",
    })

    # Prefer the automated SSO login provider (fresh JSESSIONID) when one is installed
    if automated_login_available():
        try:
            if authenticate_kaist_portal(session):
                return session
        except Exception as e:
            # Login providers raise sanitized errors (no key material / tokens in messages)
            print(f"[WARN] Automated SSO login failed ({e.__class__.__name__}: {e}), falling back to KAIST_COOKIE...")

    if cookie_str:
        apply_cookie_header(session, cookie_str, bare_value_name="JSESSIONID")
        try:
            session.get(f"{PORTAL_BASE}/?lang=ko", timeout=15)
        except Exception:
            pass

    return session


_REAUTH_COUNT = 0


def _recover_from_unauthorized(session: requests.Session) -> str:
    """Handles a 401 / login-page response without triggering a re-auth storm.

    1. Probes the authenticated listing API first: if the session is still healthy, the 401 was a
       per-post permission restriction (e.g. a staff-only board post) and no SSO login is attempted.
    2. Otherwise re-runs the SSO login provider, at most `MAX_REAUTH_PER_RUN` times per run.

    Returns "session_ok", "reauthed", or "failed".
    """
    global _REAUTH_COUNT
    if verify_portal_session(session) == "ok":
        return "session_ok"
    if not automated_login_available():
        return "failed"
    if _REAUTH_COUNT >= MAX_REAUTH_PER_RUN:
        print(f"  [AUTH-WARN] Re-auth budget exhausted ({MAX_REAUTH_PER_RUN} logins this run); not retrying.")
        return "failed"
    _REAUTH_COUNT += 1
    print(f"  [AUTH] Session expired; re-running SSO login ({_REAUTH_COUNT}/{MAX_REAUTH_PER_RUN})...")
    try:
        if authenticate_kaist_portal(session):
            return "reauthed"
    except Exception as auth_err:
        print(f"  [AUTH-WARN] SSO re-login failed: {auth_err.__class__.__name__}: {auth_err}")
    return "failed"


def fetch_recent_notices(
    session: requests.Session,
    cutoff_dt: Optional[datetime] = None,
    seen_posts: Optional[Set[str]] = None,
    total_needed: Optional[int] = None,
    per_page: int = 60,
    max_pages: int = 100,
    pending_retry_ids: Optional[Set[str]] = None,
    deadline_monotonic: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Fetches recent notices across all 64 KAIST Portal boards with adaptive early-stop pagination.

    Key guarantees:
    1. Top-level posts (`pstGroupLvl == 0`) in `/wz/api/board/recents` are strictly monotonic descending
       by `regDt` (`ORDER BY pstGroupNo DESC, pstGroupOrdr ASC`), whereas threaded Q&A replies (`pstGroupLvl > 0`)
       sit under their parent thread. Inspecting `pstGroupLvl == 0` timestamps prevents reply threads from
       skewing the page boundary check.
    2. Early-stops (saving 50%+ of listing API calls on normal days) as soon as the oldest top-level
       post on the page crosses past `cutoff_dt - 2h` (or the page tail is already recorded in
       `seen_posts` and all in-window pending retries have been seen on a page).
    3. A page/time safety limit returns partial coverage explicitly; callers must retain the old
       collection watermark instead of claiming an unvisited interval was completed.
    4. Deduplicates `pstNo` across page boundaries in case a new notice is published mid-pagination.
    5. A 401 or a non-JSON (HTML SSO/login page) response triggers one guarded re-authentication.
    """
    all_notices = NoticeListing()
    seen_page_pst_nos: Set[str] = set()
    page = 1
    safety_margin_cutoff = (cutoff_dt - timedelta(hours=2)) if cutoff_dt is not None else None
    active_pending_retries = (
        pending_retry_ids if pending_retry_ids is not None else set(_PENDING_RETRIES)
    )
    auth_recovery_used = False

    while page <= max_pages:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            break
        if total_needed is not None and len(all_notices) >= total_needed:
            break

        params = {
            "pageIndex": str(page),
            "recordCountPerPage": str(per_page),
        }

        # Retry up to 3 times on transient 5xx/network errors; recover auth once on 401/HTML.
        resp: Optional[requests.Response] = None
        data: Any = None
        last_failure = "No response"
        for attempt in range(1, 4):
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return all_notices
            try:
                resp = session.get(RECENTS_API, params=params, timeout=20)
            except requests.exceptions.RequestException as e:
                last_failure = e.__class__.__name__
                if attempt == 3:
                    raise
                print(f"  [WARN] Request failed on attempt {attempt}/3 ({e}). Retrying in 5s...")
                time.sleep(5)
                continue

            data = None
            needs_auth = resp.status_code == 401
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError:
                    data = None
                if not isinstance(data, dict):
                    needs_auth = True  # HTML SSO/login page served with 200 OK
            if needs_auth:
                if not auth_recovery_used:
                    auth_recovery_used = True
                    if _recover_from_unauthorized(session) in ("reauthed", "session_ok"):
                        continue
                raise PermissionError(
                    "KAIST Portal session expired or login failed (HTTP 401 / login page). "
                    "Please check the SSO login provider credentials or the KAIST_COOKIE secret."
                )
            if resp.status_code >= 500:
                last_failure = f"HTTP {resp.status_code}"
                if attempt < 3:
                    print(
                        f"  [WARN] KAIST Portal returned HTTP {resp.status_code} on attempt {attempt}/3. Retrying in 5s..."
                    )
                    time.sleep(5)
                continue
            resp.raise_for_status()
            break

        if resp is None or resp.status_code >= 500 or not isinstance(data, dict):
            raise requests.exceptions.HTTPError(
                f"KAIST Portal API unavailable after 3 attempts ({last_failure})."
            )

        items = data.get("data") or []
        if not items:
            all_notices.complete = True
            break

        for item in items:
            pst_no_str = str(item.get("pstNo", "")).strip()
            if pst_no_str and pst_no_str in seen_page_pst_nos:
                continue
            if pst_no_str:
                seen_page_pst_nos.add(pst_no_str)
            all_notices.append(item)

        if cutoff_dt is not None and safety_margin_cutoff is not None:
            top_level_items = [
                it for it in items if int(it.get("pstGroupLvl") or 0) == 0
            ] or items
            min_valid_dt = datetime.min.replace(tzinfo=KST)
            top_level_dts = [
                dt
                for dt in (parse_post_datetime(it.get("regDt", "")) for it in top_level_items)
                if dt > min_valid_dt
            ]
            oldest_top_dt = min(top_level_dts) if top_level_dts else cutoff_dt

            has_unrecovered_retries = bool(
                active_pending_retries
                and any(pid not in seen_page_pst_nos for pid in active_pending_retries)
            )
            tail_items = top_level_items[-5:]
            tail_all_seen = bool(
                not has_unrecovered_retries
                and seen_posts
                and len(tail_items) >= 3
                and all(
                    str(it.get("pstNo", "")).strip() in seen_posts
                    for it in tail_items
                )
            )

            if oldest_top_dt < safety_margin_cutoff or tail_all_seen:
                all_notices.complete = True
                stop_reason = (
                    f"reached {oldest_top_dt.strftime('%Y-%m-%d %H:%M:%S KST')} "
                    f"(< cutoff {cutoff_dt.strftime('%Y-%m-%d %H:%M:%S KST')})"
                    if oldest_top_dt < safety_margin_cutoff
                    else f"page tail ({len(tail_items)} top-level posts) already recorded in seen_posts"
                )
                print(
                    f"[PAGINATION] Page {page} {stop_reason}; "
                    f"early-stopping after {page} page(s) ({len(all_notices)} unique notices)."
                )
                break
        elif total_needed is None and page >= 2:
            # Default cap when neither cutoff_dt nor total_needed was explicitly provided
            break

        page += 1

    if not all_notices.complete and cutoff_dt is not None:
        print("[WARN] Portal listing coverage incomplete; retaining its previous scan checkpoint.")
    return all_notices


def _get_detail_payload(
    session: requests.Session, url: str, lang: str
) -> Tuple[Dict[str, Any], str]:
    """GETs one detail endpoint for one language record.

    Returns `(payload, status)` with status in {"ok", "empty", "denied", "unauthorized", "error"}.
    Passing `?lang=` mutates the server-side session locale, so callers must finish with `lang=ko`.
    """
    for attempt in (1, 2):
        try:
            resp = session.get(url, params={"lang": lang}, timeout=15)
        except requests.exceptions.RequestException as e:
            if attempt == 1:
                time.sleep(2)
                continue
            print(f"  [WARN] Failed to fetch detail from {url} (lang={lang}): {e}")
            return {}, "error"

        if resp.status_code in (401, 403):
            outcome = _recover_from_unauthorized(session)
            if outcome == "session_ok":
                return {}, "denied"  # Healthy session: the post itself is permission-restricted
            if outcome == "reauthed" and attempt == 1:
                continue
            return {}, "unauthorized"
        if resp.status_code >= 500:
            if attempt == 1:
                time.sleep(2)
                continue
            return {}, "error"
        if resp.status_code != 200 or not (resp.text or "").strip():
            return {}, "empty"
        try:
            js = resp.json()
        except ValueError:
            # HTML login page served with 200 OK -> treat like an expired session once
            outcome = _recover_from_unauthorized(session)
            if outcome == "reauthed" and attempt == 1:
                continue
            return {}, "error" if outcome == "session_ok" else "unauthorized"
        if isinstance(js, dict) and (js.get("pstCn") or js.get("boardAtchList") or js.get("pstNo")):
            return js, "ok"
        return {}, "empty"
    return {}, "error"


def _reset_session_locale_ko(session: requests.Session) -> None:
    try:
        session.get(f"{PORTAL_BASE}/?lang=ko", timeout=15)
    except requests.exceptions.RequestException as e:
        print(f"  [WARN] Could not reset portal session locale to 'ko': {e}")


def fetch_notice_detail(
    session: requests.Session,
    board_no: Any,
    pst_no: Any,
    fetch_english: bool = True,
) -> Dict[str, Any]:
    """Fetches the full Korean record of an announcement plus its author-provided English record.

    - Queries `/wz/api/board/recents/{pstNo}` first (HTTP 200 + full JSON on 100% of tested boards),
      falling back to `/wz/api/board/{boardNo}/{pstNo}` (which returns 0 bytes on syndicated boards
      such as 1020, 23, 88, and 1018).
    - Requests `?lang=en` FIRST and `?lang=ko` SECOND so the server-side session locale always ends in
      `ko`; if the Korean record does not confirm `langCl == "ko"`, the locale is reset explicitly.
    - Validates the English record (rejects "." placeholders, identical copies, and Korean pasted into
      the English tab) and attaches `pstTtl_en`, `pstCn_en`, and `_cleaned_body_en` when valid.
    - Returns `{}` on failure (caller defers the post) or `{"_access_denied": True}` when a healthy
      session gets 401/403 for this specific post (permission-restricted board).
    """
    bno_str = str(board_no or "").strip()
    endpoints = [RECENTS_DETAIL_API_TMPL.format(pstNo=pst_no)]
    if bno_str:
        endpoints.append(BOARD_DETAIL_API_TMPL.format(boardNo=bno_str, pstNo=pst_no))

    en_detail: Dict[str, Any] = {}
    en_status = "empty"
    if fetch_english:
        for url in endpoints:
            en_detail, en_status = _get_detail_payload(session, url, "en")
            if en_status == "ok" or en_status in ("denied", "unauthorized"):
                break
        if en_status == "denied":
            _reset_session_locale_ko(session)
            return {"_access_denied": True}
        if en_status == "unauthorized":
            return {}

    detail: Dict[str, Any] = {}
    statuses: List[str] = []
    for url in endpoints:
        detail, status = _get_detail_payload(session, url, "ko")
        statuses.append(status)
        if status == "ok" or status in ("denied", "unauthorized"):
            break

    if fetch_english and (
        not detail or str(detail.get("langCl") or "").strip().lower() == "en"
    ):
        # The `lang=en` request may have left the server session in English if `lang=ko` failed: force it back to `ko`.
        _reset_session_locale_ko(session)
        if detail and str(detail.get("langCl") or "").strip().lower() == "en":
            detail, status = _get_detail_payload(session, endpoints[0], "ko")
            statuses.append(status)

    if not detail:
        if statuses and all(st == "denied" for st in statuses if st != "empty") and "denied" in statuses:
            return {"_access_denied": True}
        return {}

    if en_detail and str(en_detail.get("langCl") or "en").strip().lower() == "en":
        _attach_english_version(detail, en_detail)
    return detail


def get_newara_session() -> requests.Session:
    """Configures a requests session and authenticates to KAIST NewAra (`newara.sparcs.org`)."""
    session = requests.Session()
    cookie_str = os.getenv("NEWARA_COOKIE", "").strip()

    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{NEWARA_BASE}/",
    })

    try:
        if authenticate_newara(session):
            return session
    except Exception as e:
        print(f"[WARN] NewAra auto-login failed ({e.__class__.__name__}: {e}), checking NEWARA_COOKIE fallback...")

    if cookie_str:
        apply_cookie_header(session, cookie_str, domain="newara.sparcs.org")

    return session


_NEWARA_REAUTH_COUNT = 0


def _recover_from_newara_unauthorized(session: requests.Session) -> str:
    """Handles a 401/403 from NewAra without triggering a re-auth storm.

    Returns "session_ok", "reauthed", or "failed".
    """
    global _NEWARA_REAUTH_COUNT
    if verify_newara_session(session) == "ok":
        return "session_ok"
    if not automated_login_available():
        return "failed"
    if _NEWARA_REAUTH_COUNT >= MAX_REAUTH_PER_RUN:
        print(f"  [AUTH-WARN] NewAra re-auth budget exhausted ({MAX_REAUTH_PER_RUN} logins this run); not retrying.")
        return "failed"
    _NEWARA_REAUTH_COUNT += 1
    print(
        f"  [AUTH] NewAra session expired; re-running SSO login "
        f"({_NEWARA_REAUTH_COUNT}/{MAX_REAUTH_PER_RUN})..."
    )
    try:
        if authenticate_newara(session, use_cookie_cache=False):
            return "reauthed"
    except Exception as auth_err:
        print(f"  [AUTH-WARN] NewAra re-login failed: {auth_err.__class__.__name__}: {auth_err}")
    return "failed"


_BLEACH_LINKIFY_ANCHOR_RE = re.compile(r'<a\s+href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL | re.IGNORECASE)


def _tiptap_json_to_html(
    raw_content: Any,
    attachments_by_id: Optional[Dict[str, str]] = None,
) -> str:
    """Converts NewAra's TipTap / ProseMirror JSON AST (or legacy HTML) into clean semantic HTML.

    Handles NewAra's backend `bleach.linkify` quirk where unescaped `<a href="..." rel="nofollow">...</a>`
    tags are injected directly inside the JSON-serialized AST string before serving over `/api/articles/`.
    """
    if not raw_content:
        return ""
    attachments_by_id = attachments_by_id or {}

    parsed_ast: Any = None
    if isinstance(raw_content, (dict, list)):
        parsed_ast = raw_content
    elif isinstance(raw_content, str):
        s = raw_content.strip()
        if not s:
            return ""
        if s.startswith("{") and '"type"' in s[:120]:
            try:
                parsed_ast = json.loads(s)
            except ValueError:
                # Repair NewAra's backend bleach.linkify `<a href="...">...</a>` injection inside JSON strings
                repaired = _BLEACH_LINKIFY_ANCHOR_RE.sub(
                    lambda m: json.dumps(html.unescape(m.group(1)))[1:-1],
                    s,
                )
                try:
                    parsed_ast = json.loads(repaired)
                except ValueError:
                    parsed_ast = None
        if parsed_ast is None:
            # Already HTML (e.g. `<p>...</p>` on legacy/admin posts) or plain text
            return s

    out: List[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return

        ntype = str(node.get("type") or "")
        attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
        children = node.get("content") if isinstance(node.get("content"), list) else []

        if ntype == "text":
            txt = html.escape(str(node.get("text") or ""))
            marks = node.get("marks") if isinstance(node.get("marks"), list) else []
            link_href = ""
            for mk in marks:
                if isinstance(mk, dict) and mk.get("type") == "link":
                    mk_attrs = mk.get("attrs") if isinstance(mk.get("attrs"), dict) else {}
                    href_val = str(mk_attrs.get("href") or "").strip()
                    if href_val:
                        link_href = href_val
                        break
            if link_href:
                safe_href = html.escape(html.unescape(link_href), quote=True)
                out.append(f'<a href="{safe_href}">{txt}</a>')
            else:
                out.append(txt)
            return

        if ntype == "hardBreak":
            out.append("<br/>")
            return
        if ntype == "horizontalRule":
            out.append("<hr/>")
            return

        if ntype in ("attachmentImage", "image"):
            src = str(attrs.get("src") or "").strip()
            if not src:
                att_id = str(
                    attrs.get("attachmentId")
                    or attrs.get("attachment_id")
                    or attrs.get("id")
                    or ""
                ).strip()
                if att_id and att_id in attachments_by_id:
                    src = attachments_by_id[att_id]
            if src:
                if src.startswith("//"):
                    src = f"https:{src}"
                elif src.startswith("/"):
                    src = f"{NEWARA_BASE}{src}"
                alt = html.escape(str(attrs.get("alt") or attrs.get("title") or "").strip(), quote=True)
                out.append(f'<p><img src="{html.escape(src, quote=True)}" alt="{alt}"/></p>')
            return

        tag_map = {
            "paragraph": "p",
            "heading": "h3",
            "blockquote": "blockquote",
            "codeBlock": "pre",
            "bulletList": "ul",
            "orderedList": "ol",
            "listItem": "li",
        }
        html_tag = tag_map.get(ntype)
        if html_tag:
            out.append(f"<{html_tag}>")
            for ch in children:
                _walk(ch)
            out.append(f"</{html_tag}>\n")
        else:
            for ch in children:
                _walk(ch)

    _walk(parsed_ast)
    return "".join(out).strip()


_DJANGO_SUFFIX_RE = re.compile(r"_[A-Za-z0-9]{7}(?=\.[A-Za-z0-9]{1,8}$)")


def _clean_ara_filename(raw_name: str) -> str:
    """Normalizes macOS NFD Hangul to NFC and strips Django FileField's `_7char` collision suffix."""
    nfc = unicodedata.normalize("NFC", (raw_name or "").strip())
    return _DJANGO_SUFFIX_RE.sub("", nfc)


def normalize_newara_article(
    art: Dict[str, Any],
    fallback_board_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Converts a KAIST NewAra `/api/articles/` JSON object into the unified Scout notice dictionary."""
    raw_id = str(art.get("id") or "").strip()
    pst_no = f"ara:{raw_id}" if raw_id else ""

    raw_p_board = art.get("parent_board")
    p_board = raw_p_board if isinstance(raw_p_board, dict) else {}
    board_id = p_board.get("id") if isinstance(raw_p_board, dict) else (
        raw_p_board if isinstance(raw_p_board, int) else fallback_board_id
    )
    if board_id is None and fallback_board_id is not None:
        board_id = fallback_board_id
    board_no = f"ara_{board_id}" if board_id is not None else "ara_0"
    ko_board_nm = str(p_board.get("ko_name") or "").strip()
    board_nm = BOARD_NAMES.get(board_no, (ko_board_nm, f"Ara • {ko_board_nm or board_no}"))[1]

    p_topic = art.get("parent_topic") if isinstance(art.get("parent_topic"), dict) else {}
    topic_ko = str(p_topic.get("ko_name") or "").strip()
    topic_en = str(p_topic.get("en_name") or "").strip()

    raw_title = unicodedata.normalize("NFC", str(art.get("title") or "").strip())
    if topic_ko and raw_title and not raw_title.startswith(f"[{topic_ko}]"):
        full_title = f"[{topic_ko}] {raw_title}"
    else:
        full_title = raw_title

    created_dt = parse_post_datetime(str(art.get("created_at") or ""))
    reg_dt_str = _format_kst(created_dt) if created_dt > datetime.min.replace(tzinfo=KST) else ""

    cb = art.get("created_by") if isinstance(art.get("created_by"), dict) else {}
    cb_id = str(cb.get("id") or "").strip()
    profile = cb.get("profile") if isinstance(cb.get("profile"), dict) else {}
    cb_nick = str(profile.get("nickname") or cb.get("nickname") or cb.get("username") or "").strip()
    writer_id = f"ara_user:{cb_id}" if cb_id else (f"ara_nick:{cb_nick}" if cb_nick else "")
    writer_nm = cb_nick or "NewAra User"
    topic_label = topic_en or topic_ko
    dept_nm = f"KAIST Ara ({board_nm}{f' / {topic_label}' if topic_label else ''})"

    attachments_by_id: Dict[str, str] = {}
    board_atch_list: List[Dict[str, Any]] = []
    seen_intra_atch: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for a in (art.get("attachments") or []):
        if not isinstance(a, dict) or is_ara_deleted(a):
            continue
        a_id = str(a.get("id") or "").strip()
        file_url = str(a.get("file") or "").strip()
        if not file_url:
            continue
        if file_url.startswith("//"):
            file_url = f"https:{file_url}"
        elif file_url.startswith("/"):
            file_url = f"{NEWARA_BASE}{file_url}"
        if a_id:
            attachments_by_id[a_id] = file_url
        alias_name = _clean_ara_filename(str(a.get("alias") or ""))
        parsed_path = urllib.parse.unquote(urllib.parse.urlparse(file_url).path)
        url_fname = _clean_ara_filename(os.path.basename(parsed_path))
        fname = alias_name or url_fname or f"ara_attachment_{a_id}.bin"
        try:
            fsize = int(a.get("size") or 0)
        except (ValueError, TypeError):
            fsize = 0
        dedup_key = (fname.lower(), fsize)
        if fsize > 0 and dedup_key in seen_intra_atch:
            alt_urls = seen_intra_atch[dedup_key].setdefault("alternateUrls", [])
            if file_url not in alt_urls:
                alt_urls.append(file_url)
            continue
        entry: Dict[str, Any] = {
            "atchFileNo": a_id or fname,
            "atchFileNm": fname,
            "atchFileSrvrNm": f"ara_file_{a_id}_{fname}" if a_id else fname,
            "atchFileSize": fsize,
            "downloadUrl": file_url,
            "alternateUrls": [file_url],
            "mimetype": str(a.get("mimetype") or ""),
        }
        if fsize > 0:
            seen_intra_atch[dedup_key] = entry
        board_atch_list.append(entry)

    pst_cn_html = _tiptap_json_to_html(art.get("content"), attachments_by_id=attachments_by_id)
    cleaned_body = clean_html_for_ai(pst_cn_html, base_url=NEWARA_BASE) if pst_cn_html else ""

    normalized: Dict[str, Any] = {
        "_source": "newara",
        "pstNo": pst_no,
        "araArticleId": raw_id,
        "boardNo": board_no,
        "araBoardId": board_id,
        "boardNm": board_nm,
        "araTopicKo": topic_ko,
        "araTopicEn": topic_en,
        "pstTtl": full_title,
        "regDt": reg_dt_str,
        "pstWrtrId": writer_id,
        "pstWrtrNm": writer_nm,
        "pstWrtrDeptNm": dept_nm,
        "araCreatedById": cb_id,
        "araCommentCount": int(art.get("comment_count") or 0),
        "boardAtchList": board_atch_list,
        "atchFileCnt": len(board_atch_list),
        "pstCn": pst_cn_html,
    }
    if cleaned_body:
        normalized["_cleaned_body"] = cleaned_body
    if raw_title and _line_language(raw_title) == "en":
        normalized["pstTtl_en"] = raw_title
    return normalized


def fetch_recent_newara_notices(
    session: requests.Session,
    cutoff_dt: Optional[datetime] = None,
    seen_posts: Optional[Set[str]] = None,
    board_ids: Optional[Tuple[int, ...]] = None,
    per_page: int = 30,
    max_pages_per_board: int = 100,
    pending_retry_ids: Optional[Set[str]] = None,
    deadline_monotonic: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Fetches recent notices across KAIST NewAra (`/api/articles/`).

    Because NewAra's global `/api/articles/?page=1&page_size=30&override_hidden=true` feed returns
    articles across all NewAra boards in strict reverse-chronological order — including full
    `parent_board`, `parent_topic`, `content`, and `attachments` directly in the listing payload —
    a normal 48-hour daily run needs only **1 single HTTP request (~0.9s)** and 0 detail requests
    for posts with `comment_count == 0`.
    """
    all_notices = NoticeListing()
    all_scopes_complete = True
    seen_pst_nos: Set[str] = set()
    safety_margin_cutoff = (cutoff_dt - timedelta(hours=2)) if cutoff_dt is not None else None
    active_pending_retries = {
        pid
        for pid in (pending_retry_ids if pending_retry_ids is not None else set(_PENDING_RETRIES))
        if str(pid).lower().startswith("ara:")
    }
    auth_recovery_used = False
    min_valid_dt = datetime.min.replace(tzinfo=KST)

    target_scopes: Tuple[Optional[int], ...] = board_ids if board_ids is not None else (None,)
    for bid in target_scopes:
        page = 1
        scope_complete = False
        while page <= max_pages_per_board:
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                break
            params: Dict[str, str] = {
                "page": str(page),
                "page_size": str(per_page),
                "override_hidden": "true",
            }
            if bid is not None:
                params["parent_board"] = str(bid)
            resp: Optional[requests.Response] = None
            data: Any = None
            last_failure = "No response"
            for attempt in range(1, 4):
                if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                    return all_notices
                try:
                    resp = session.get(NEWARA_ARTICLES_API, params=params, timeout=20)
                except requests.exceptions.RequestException as e:
                    last_failure = e.__class__.__name__
                    if attempt == 3:
                        raise
                    print(f"  [WARN] NewAra listing request failed ({attempt}/3: {e}). Retrying in 4s...")
                    time.sleep(4)
                    continue

                needs_auth = resp.status_code in (401, 403)
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError:
                        data = None
                    if not isinstance(data, dict) or "results" not in data:
                        needs_auth = True
                if needs_auth:
                    if not auth_recovery_used:
                        auth_recovery_used = True
                        if _recover_from_newara_unauthorized(session) in ("reauthed", "session_ok"):
                            continue
                    raise PermissionError(
                        "KAIST NewAra session expired or login failed (HTTP 401/403). "
                        "Please check the SSO login provider credentials or NEWARA_COOKIE."
                    )
                if resp.status_code >= 500:
                    last_failure = f"HTTP {resp.status_code}"
                    if attempt < 3:
                        print(f"  [WARN] NewAra returned HTTP {resp.status_code} ({attempt}/3). Retrying in 4s...")
                        time.sleep(4)
                    continue
                resp.raise_for_status()
                break

            if resp is None or resp.status_code >= 500 or not isinstance(data, dict):
                raise requests.exceptions.HTTPError(
                    f"KAIST NewAra API unavailable after 3 attempts ({last_failure})."
                )

            results = data.get("results") or []
            if not results:
                scope_complete = True
                break

            page_dts: List[datetime] = []
            for raw_art in results:
                if not isinstance(raw_art, dict) or not raw_art.get("id"):
                    continue
                if is_ara_deleted(raw_art) or (
                    raw_art.get("is_hidden")
                    and not raw_art.get("title")
                    and not raw_art.get("content")
                ):
                    continue
                norm = normalize_newara_article(raw_art, fallback_board_id=bid)
                pst_no_str = str(norm.get("pstNo") or "").strip()
                if not pst_no_str or pst_no_str in seen_pst_nos:
                    continue
                seen_pst_nos.add(pst_no_str)
                all_notices.append(norm)
                dt = parse_post_datetime(norm.get("regDt", ""))
                if dt > min_valid_dt:
                    page_dts.append(dt)

            if cutoff_dt is not None and safety_margin_cutoff is not None:
                # Inspect the tail of the page (last 3 posts) rather than `min(page_dts)` so a pinned/topped
                # older post at the top of page 1 can never stop pagination prematurely.
                tail_dts = page_dts[-3:]
                tail_oldest_dt = (
                    max(tail_dts)
                    if len(tail_dts) >= 3
                    else (min(page_dts) if page_dts else cutoff_dt)
                )
                has_unrecovered = bool(
                    active_pending_retries
                    and any(pid not in seen_pst_nos for pid in active_pending_retries)
                )
                tail_results = [
                    f"ara:{r.get('id')}"
                    for r in results[-5:]
                    if isinstance(r, dict) and r.get("id")
                ]
                tail_all_seen = bool(
                    not has_unrecovered
                    and seen_posts
                    and len(tail_results) >= 3
                    and all(pid in seen_posts for pid in tail_results)
                )
                if tail_oldest_dt < safety_margin_cutoff or tail_all_seen:
                    scope_complete = True
                    break
            elif page >= 1:
                break

            if not data.get("next"):
                scope_complete = True
                break
            page += 1
        all_scopes_complete = all_scopes_complete and scope_complete

    all_notices.complete = all_scopes_complete
    if not all_notices.complete and cutoff_dt is not None:
        print("[WARN] NewAra listing coverage incomplete; retaining its previous scan checkpoint.")
    return all_notices


def fetch_newara_article_detail(
    session: requests.Session,
    post_info: Dict[str, Any],
) -> Dict[str, Any]:
    """Ensures full content and inspects author self-comments on a NewAra candidate.

    - If `araCommentCount == 0`, the post already has `pstCn` from the listing API, and it is not a
      synthesized pending retry, returns `post_info` immediately (0 HTTP requests).
    - Otherwise fetches `/api/articles/{id}/?override_hidden=true` to:
      1. Check `is_ara_closed_by_author_comment(detail_json)` (Stage 2b author self-comment closure).
      2. Extract any non-closure author self-comments (clarifications, updated links, FAQ answers)
         and append them to `_cleaned_body` so Gemini has the full author context.
    """
    raw_id = _raw_ara_article_id(post_info.get("araArticleId") or post_info.get("pstNo"))
    if not raw_id:
        return {}

    comment_cnt = int(post_info.get("araCommentCount") or 0)
    needs_detail_http = bool(
        comment_cnt > 0
        or post_info.get("_synthesized_from_pending")
        or not (post_info.get("pstCn") or post_info.get("boardAtchList"))
    )
    if not needs_detail_http:
        return dict(post_info)

    url = NEWARA_ARTICLE_DETAIL_API_TMPL.format(articleId=raw_id)
    for attempt in (1, 2):
        try:
            resp = session.get(url, params={"override_hidden": "true"}, timeout=15)
        except requests.exceptions.RequestException as e:
            if attempt == 1:
                time.sleep(2)
                continue
            print(f"  [WARN] Failed to fetch NewAra detail {url}: {e}")
            return dict(post_info) if post_info.get("pstCn") else {}

        if resp.status_code in (401, 403):
            outcome = _recover_from_newara_unauthorized(session)
            if outcome == "session_ok":
                return {"_access_denied": True}
            if outcome == "reauthed" and attempt == 1:
                continue
            return dict(post_info) if post_info.get("pstCn") else {}
        if resp.status_code == 404 or resp.status_code == 410:
            return {"_access_denied": True}
        if resp.status_code >= 500:
            if attempt == 1:
                time.sleep(2)
                continue
            return dict(post_info) if post_info.get("pstCn") else {}
        try:
            art_json = resp.json()
        except ValueError:
            return dict(post_info) if post_info.get("pstCn") else {}
        if not isinstance(art_json, dict) or not art_json.get("id"):
            return dict(post_info) if post_info.get("pstCn") else {}
        if is_ara_deleted(art_json) or (
            art_json.get("is_hidden")
            and not art_json.get("title")
            and not art_json.get("content")
        ):
            return {"_access_denied": True}

        # Stage 2b: Check if the post author posted a self-comment closing recruitment
        closed_by_comment, closed_reason = is_ara_closed_by_author_comment(art_json)
        if closed_by_comment:
            return {
                "_closed_by_author_comment": True,
                "_closed_reason": closed_reason,
            }

        fallback_bid = post_info.get("araBoardId")
        if not isinstance(fallback_bid, int):
            bno_str = str(post_info.get("boardNo") or "").strip().lower()
            if bno_str.startswith("ara_") and bno_str[4:].isdigit():
                fallback_bid = int(bno_str[4:])
        normalized = normalize_newara_article(art_json, fallback_board_id=fallback_bid)
        # Collect any helpful author self-comments (e.g. link fixes, deadline extensions, Q&A)
        art_cb_id = str(
            (art_json.get("created_by") or {}).get("id")
            if isinstance(art_json.get("created_by"), dict)
            else ""
        ).strip()
        author_notes: List[str] = []
        if art_cb_id:
            for item in (art_json.get("comments") or []):
                if not isinstance(item, dict):
                    continue
                candidates_c = [item] + [c for c in (item.get("comments") or []) if isinstance(c, dict)]
                for c_obj in candidates_c:
                    if c_obj.get("is_hidden") or is_ara_deleted(c_obj):
                        continue
                    c_cb = c_obj.get("created_by") if isinstance(c_obj.get("created_by"), dict) else {}
                    if str(c_cb.get("id") or "").strip() == art_cb_id:
                        c_html = _tiptap_json_to_html(c_obj.get("content"))
                        c_txt = clean_html_for_ai(c_html, base_url=NEWARA_BASE) if c_html else ""
                        if c_txt and not c_txt.startswith(_PLACEHOLDER_BODY_PREFIXES):
                            author_notes.append(c_txt)
        if author_notes:
            base_body = normalized.get("_cleaned_body") or clean_html_for_ai(
                normalized.get("pstCn", ""), base_url=NEWARA_BASE
            )
            notes_joined = "\n".join(f"- {n}" for n in author_notes)
            normalized["_cleaned_body"] = (
                f"{base_body}\n\n--- [Author Comment Update(s) on KAIST Ara] ---\n{notes_joined}"
            )
        return normalized

    return dict(post_info) if post_info.get("pstCn") else {}


def _get_attachment_priority(atch: Dict[str, Any], original_idx: int) -> Tuple[int, int]:
    """Ranks `boardAtchList` items so Gemini-readable PDFs and posters are never hidden behind `.hwp`/`.xlsx` forms."""
    name = (atch.get("atchFileNm") or "").strip().lower()
    _, ext = os.path.splitext(name)
    if ext == ".pdf":
        return (0, original_idx)
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return (1, original_idx)
    return (2, original_idx)


def _download_bounded_bytes(
    session: requests.Session,
    url: str,
    max_bytes: int = MAX_AI_MEDIA_BYTES,
    timeout: int = 20,
) -> Optional[bytes]:
    """Downloads a URL with streaming size enforcement so >15 MB videos/archives are aborted before buffering."""
    with session.get(url, timeout=timeout, stream=True) as r:
        if r.status_code != 200:
            return None
        cl_header = r.headers.get("Content-Length") or r.headers.get("content-length")
        if cl_header:
            try:
                if int(cl_header) > max_bytes:
                    return None
            except ValueError:
                pass
        chunks: List[bytes] = []
        total = 0
        for chunk in r.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        return b"".join(chunks)


def _log_label(post_info: Dict[str, Any], text: str) -> str:
    """Returns `text` for board notices and a content-free placeholder for mailbox messages."""
    return "(mail content omitted)" if is_email_post(post_info) else text


def download_media_and_attachments(
    session: requests.Session, post_info: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Downloads attached PDFs, flyers, Office documents, and inline posters for Gemini evaluation.

    Key guarantees:
    1. Official `boardAtchList` files are prioritized (`.pdf` -> images -> `.hwp`/`.hwpx`/office forms)
       and up to `MAX_ATTACHMENTS_TO_SCAN` (5) files are actually downloaded; visuals skipped because all
       3 Gemini visual slots are full never consume a scan slot, so a `공고문.hwpx` at index 5 is still read.
    2. Caps binary visual downloads (`is_pdf` / `is_image`) at `MAX_AI_MEDIA_PARTS` (3) so no bandwidth
       is wasted downloading extra binary files that Gemini won't inspect, while still extracting text
       from `.hwp`/`.hwpx`/`.docx`/`.pptx`/`.xlsx` attachments.
    3. Pre-checks `atchFileSz` and streams responses with a strict `MAX_AI_MEDIA_BYTES` (15 MB) ceiling
       so huge video/archive attachments are skipped immediately without buffering into RAM.
    4. Every downloaded payload is verified via binary magic bytes (`inspect_media_bytes`), fixing
       KAIST Portal's `/wz/api/board/thumb/...` `application/json` header bug and blocking misnamed
       `.hwpx`/`.hwp` files (e.g. `MITA 포스터.png`) from being sent to Gemini as images.
    5. Extracts readable text from `.hwp` (OLE2 HWP 5.0), `.hwpx` (OWPML XML), `.docx`, `.pptx`, and
       `.xlsx` attachments in pure Python—and when an `.hwp`/`.hwpx`/`.docx` attachment contains a
       pasted poster image (either sparse text `< 300` chars, or a 1-page 공문 cover memo `< 1,500` chars
       with a large `>= 350x350 px` embedded poster), extracts the embedded poster image for Gemini Vision.
    6. Inline `<img>` posters are collected from BOTH the Korean (`pstCn`) and English (`pstCn_en`)
       bodies, because authors sometimes paste a poster into only one language tab.
    """
    media_list: List[Dict[str, Any]] = []
    board_no = post_info.get("boardNo")
    pst_no = post_info.get("pstNo")
    pst_cn = post_info.get("pstCn", "") or ""
    precleaned = post_info.get("_cleaned_body") or ""
    if precleaned and not precleaned.startswith(("(Detailed content unavailable", "(Poster/attachment-only")):
        portal_body_len = len(precleaned.strip())
    else:
        portal_body_len = len(re.sub(r"<[^>]+>", " ", pst_cn).strip())

    seen_sha256_to_media: Dict[str, Dict[str, Any]] = {}
    seen_server_uuids: Set[str] = set()
    official_image_dims: List[Tuple[int, int]] = []
    visual_media_count = 0

    # 1. Download official attached files FIRST, prioritized so PDFs and images come before .hwp/.xlsx forms
    raw_attachments = [a for a in (post_info.get("boardAtchList") or []) if isinstance(a, dict)]
    prioritized_attachments = [
        atch
        for _, atch in sorted(
            enumerate(raw_attachments),
            key=lambda pair: _get_attachment_priority(pair[1], pair[0]),
        )
    ]

    scanned_attachments = 0
    for atch in prioritized_attachments:
        if scanned_attachments >= MAX_ATTACHMENTS_TO_SCAN:
            break
        file_no = atch.get("atchFileNo")
        orig_name = (atch.get("atchFileNm") or f"attachment_{file_no}").strip()
        _, orig_ext = os.path.splitext(orig_name.lower())
        srvr_name = (atch.get("atchFileSrvrNm") or "").strip()
        if srvr_name:
            uuid_stem = os.path.splitext(os.path.basename(srvr_name))[0]
            if len(uuid_stem) >= 8:
                seen_server_uuids.add(uuid_stem)

        # If all 3 Gemini visual slots are already filled by earlier PDFs/posters, skip downloading
        # additional PDF/image files while still downloading .hwp/.hwpx/.docx/.pptx/.xlsx for text extraction
        if (
            visual_media_count >= MAX_AI_MEDIA_PARTS
            and orig_ext in {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
        ):
            continue

        try:
            meta_sz = int(
                atch.get("atchFileSize") or atch.get("atchFileSz") or atch.get("fileSize") or 0
            )
        except (ValueError, TypeError):
            meta_sz = 0
        if meta_sz > MAX_AI_MEDIA_BYTES:
            print(
                f"  [SKIP-LARGE] Skipping attachment {_log_label(post_info, orig_name)} "
                f"({meta_sz / (1024 * 1024):.1f} MB > 15 MB limit)."
            )
            continue

        dl_url = str(atch.get("downloadUrl") or "").strip() or DOWNLOAD_API_TMPL.format(
            boardNo=board_no, pstNo=pst_no, atchFileNo=file_no
        )
        if atch.get("downloadUrl"):
            seen_server_uuids.add(str(atch.get("downloadUrl")))
        for alt_u in (atch.get("alternateUrls") or []):
            if alt_u:
                seen_server_uuids.add(str(alt_u))
        scanned_attachments += 1
        try:
            raw_content = _download_bounded_bytes(session, dl_url, max_bytes=MAX_AI_MEDIA_BYTES, timeout=20)
            if not raw_content or len(raw_content) <= 500:
                continue

            info = inspect_media_bytes(raw_content, fallback_name=orig_name)
            if info["is_html"]:
                continue

            digest = hashlib.sha256(raw_content).hexdigest()

            # Check if this exact binary payload was already downloaded in this notice
            if digest in seen_sha256_to_media:
                existing = seen_sha256_to_media[digest]
                if not existing["is_image"] and not existing["is_pdf"]:
                    if orig_ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ""}:
                        existing["filename"] = f"[{pst_no}] {orig_name}"
                continue

            if (info["is_pdf"] or info["is_image"]) and visual_media_count >= MAX_AI_MEDIA_PARTS:
                continue

            # If a non-image/non-PDF file was misnamed with an image/PDF extension, append its real container ext
            display_name = orig_name
            if not info["is_image"] and not info["is_pdf"] and orig_ext in {
                ".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf"
            }:
                display_name = f"{orig_name}{info['ext']}"

            dims = get_image_dimensions(raw_content) if info["is_image"] else None
            if dims:
                official_image_dims.append(dims)

            extracted_text = ""
            if info["is_pdf"]:
                pdf_uris = extract_pdf_uris(raw_content)
                if pdf_uris:
                    extracted_text = "🔗 Embedded PDF Links:\n" + "\n".join(pdf_uris)
            elif not info["is_image"]:
                extracted_text = extract_office_attachment_text(raw_content, display_name)

            media_item = {
                "filename": f"[{pst_no}] {display_name}",
                "bytes": raw_content if (info["is_image"] or info["is_pdf"]) else b"",
                "mime_type": info["mime_type"],
                "is_image": info["is_image"],
                "is_pdf": info["is_pdf"],
                "post_id": pst_no,
                "sha256": digest,
                "dimensions": dims,
                "extracted_text": extracted_text,
            }
            media_list.append(media_item)
            seen_sha256_to_media[digest] = media_item
            if info["is_image"] or info["is_pdf"]:
                visual_media_count += 1
            else:
                text_len = len(extracted_text.strip())
                should_extract_sparse = text_len < 300 and visual_media_count < MAX_AI_MEDIA_PARTS
                should_extract_gongmun_poster = (
                    visual_media_count == 0
                    and text_len >= 300
                    and (text_len < 1500 or portal_body_len < 300)
                )
                if should_extract_sparse or should_extract_gongmun_poster:
                    # Extract embedded poster(s) from .hwpx / .hwp / .docx / .pptx / .xlsx:
                    # - Sparse text (< 300 chars): up to remaining_slots embedded images >= 10 KB
                    # - 공문 cover memo (< 1,500 chars) or sparse portal HTML body (< 300 chars) with 0 existing visuals:
                    #   up to 1 high-res poster image (>= 40 KB & >= 350x350 px), ignoring stamps (직인) and logos.
                    remaining_slots = (
                        MAX_AI_MEDIA_PARTS - visual_media_count
                        if should_extract_sparse
                        else min(1, MAX_AI_MEDIA_PARTS - visual_media_count)
                    )
                    min_b = 10_000 if should_extract_sparse else 40_000
                    min_dim = 0 if should_extract_sparse else 350
                    for emb_idx, (emb_bytes, emb_info) in enumerate(
                        extract_embedded_office_images(
                            raw_content,
                            max_images=remaining_slots,
                            min_bytes=min_b,
                            min_dimension=min_dim,
                        ),
                        1,
                    ):
                        emb_digest = hashlib.sha256(emb_bytes).hexdigest()
                        if emb_digest in seen_sha256_to_media:
                            continue
                        emb_dims = get_image_dimensions(emb_bytes)
                        if emb_dims:
                            official_image_dims.append(emb_dims)
                        emb_item = {
                            "filename": f"[{pst_no}] {display_name} (embedded_poster_{emb_idx}{emb_info['ext']})",
                            "bytes": emb_bytes,
                            "mime_type": emb_info["mime_type"],
                            "is_image": True,
                            "is_pdf": False,
                            "post_id": pst_no,
                            "sha256": emb_digest,
                            "dimensions": emb_dims,
                            "extracted_text": "",
                        }
                        media_list.append(emb_item)
                        seen_sha256_to_media[emb_digest] = emb_item
                        visual_media_count += 1
        except Exception as e:
            print(f"  [WARN] Failed to download attachment {_log_label(post_info, f'{orig_name}: {e}')} ({type(e).__name__})")

    # 2. Download inline poster images from `pstCn` (deduplicated against official attachments)
    # Pre-filter unfetchable private Dooray webmail URLs (always HTTP 401), Dooray emoji icons,
    # recurring newsletter footer signature logos, and tiny `<img width/height < 190>` icons before HTTP GET.
    _skip_inline_substrings = (
        "kaist.gov-dooray.com/mails/",
        "kaist.gov-dooray.com/mail-drafts/",
        "kaist.gov-dooray.com/static_images/emoji/",
        "dooray.com/mail",
        "34113_3246650_1772022139025828907.png",
    )
    unique_img_srcs: List[str] = []
    pst_cn_en = post_info.get("pstCn_en", "") or ""
    for m_img in re.finditer(r"<img\b([^>]+)>", f"{pst_cn}\n{pst_cn_en}", re.IGNORECASE):
        attrs_str = m_img.group(1)
        m_src = re.search(r'src=["\']([^"\']+)["\']', attrs_str, re.IGNORECASE)
        if not m_src:
            continue
        src_clean = html.unescape(m_src.group(1).strip())
        if not src_clean:
            continue
        src_lower = src_clean.lower()
        if any(skip_s in src_lower for skip_s in _skip_inline_substrings) and not (
            is_email_post(post_info) and src_lower.startswith(f"{MAIL_BASE}/mails/")
        ):
            continue
        if src_clean.startswith("//"):
            src_clean = f"https:{src_clean}"
        # Percentage sizes (width="100%") are layout hints, not pixel dimensions: never treat as icons.
        px_widths = [
            int(m.group(1))
            for m in re.finditer(
                r'(?:^|[\s;:"\'])width\s*(?:=|:)\s*["\']?(\d+(?:\.\d+)?)\s*(%|px)?',
                attrs_str,
                re.IGNORECASE,
            )
            if m.group(2) != "%" and "." not in m.group(1)
        ]
        px_heights = [
            int(m.group(1))
            for m in re.finditer(
                r'(?:^|[\s;:"\'])height\s*(?:=|:)\s*["\']?(\d+(?:\.\d+)?)\s*(%|px)?',
                attrs_str,
                re.IGNORECASE,
            )
            if m.group(2) != "%" and "." not in m.group(1)
        ]
        attr_w = min(px_widths) if px_widths else None
        attr_h = min(px_heights) if px_heights else None
        if attr_w is not None and attr_w < 190 and (attr_h is None or attr_h < 190):
            continue
        if attr_h is not None and attr_h < 100 and (attr_w is None or attr_w < 300):
            continue
        if src_clean not in unique_img_srcs:
            unique_img_srcs.append(src_clean)

    inline_added = 0
    base_for_img = MAIL_BASE if is_email_post(post_info) else NEWARA_BASE if is_newara_post(post_info) else PORTAL_BASE
    for src in unique_img_srcs[:8]:
        if inline_added >= MAX_INLINE_IMAGES or visual_media_count >= MAX_AI_MEDIA_PARTS:
            break
        if any(uuid_stem in src for uuid_stem in seen_server_uuids):
            continue

        try:
            if src.lower().startswith("data:image/"):
                if ";base64," not in src:
                    continue
                b64_payload = src.split(";base64,", 1)[1]
                if len(b64_payload) > (MAX_AI_MEDIA_BYTES * 4) // 3:
                    continue
                raw_bytes = base64.b64decode(b64_payload)
                if len(raw_bytes) < 5000 or len(raw_bytes) > MAX_AI_MEDIA_BYTES:
                    continue
            else:
                img_url = src if src.startswith("http") else f"{base_for_img}{src}"
                fetched = _download_bounded_bytes(session, img_url, max_bytes=MAX_AI_MEDIA_BYTES, timeout=15)
                # Require at least 5 KB to ignore tiny UI bullets/icons and short HTML error pages
                if not fetched or len(fetched) < 5000:
                    continue
                raw_bytes = fetched

            info = inspect_media_bytes(raw_bytes, fallback_name=src[:64])
            if not info["is_image"]:
                continue

            digest = hashlib.sha256(raw_bytes).hexdigest()
            if digest in seen_sha256_to_media:
                continue

            dims = get_image_dimensions(raw_bytes)
            # Skip CKEditor resized/re-encoded thumbnail duplicates when an official poster with the
            # same aspect ratio and >= resolution was already downloaded from `boardAtchList`
            if dims and official_image_dims:
                w, h = dims
                aspect = w / h
                is_resized_duplicate = False
                for ow, oh in official_image_dims:
                    o_aspect = ow / oh
                    if abs(aspect - o_aspect) <= 0.015 and (ow * oh) >= (w * h * 0.9):
                        is_resized_duplicate = True
                        break
                if is_resized_duplicate:
                    continue

            inline_added += 1
            visual_media_count += 1
            filename = f"poster_{pst_no}_{inline_added}{info['ext']}"
            media_item = {
                "filename": filename,
                "bytes": raw_bytes,
                "mime_type": info["mime_type"],
                "is_image": True,
                "is_pdf": False,
                "post_id": pst_no,
                "sha256": digest,
                "dimensions": dims,
                "extracted_text": "",
            }
            media_list.append(media_item)
            seen_sha256_to_media[digest] = media_item
        except Exception as e:
            print(f"  [WARN] Failed to download poster {_log_label(post_info, f'{src[:80]}: {e}')} ({type(e).__name__})")

    return media_list


EVALUATION_RESPONSE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "decision": types.Schema(type=types.Type.BOOLEAN),
        "title": types.Schema(type=types.Type.STRING),
        "category": types.Schema(type=types.Type.STRING),
        "organizer": types.Schema(type=types.Type.STRING),
        "deadline": types.Schema(type=types.Type.STRING),
        "eligibility": types.Schema(type=types.Type.STRING),
        "summary": types.Schema(type=types.Type.STRING),
        "rejection_reason": types.Schema(type=types.Type.STRING, nullable=True),
    },
    required=[
        "decision",
        "title",
        "category",
        "organizer",
        "deadline",
        "eligibility",
        "summary",
    ],
)

_MODEL_LAST_REQ_MONOTONIC: Dict[str, float] = {}

_EMAIL_CARD_PROPERTIES = dict(EVALUATION_RESPONSE_SCHEMA.properties)
_EMAIL_CARD_PROPERTIES.update({
    "shareable": types.Schema(type=types.Type.BOOLEAN),
    "application_url": types.Schema(type=types.Type.STRING),
})
EMAIL_EVALUATION_RESPONSE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "decision": types.Schema(type=types.Type.BOOLEAN),
        "opportunities": types.Schema(type=types.Type.ARRAY, items=types.Schema(
            type=types.Type.OBJECT, properties=_EMAIL_CARD_PROPERTIES,
            required=list(EVALUATION_RESPONSE_SCHEMA.required) + ["shareable", "application_url"],
        )),
    },
    required=["decision", "opportunities"],
)


def _safe_atch_count(post: Dict[str, Any]) -> int:
    """Returns non-negative attachment count from listing or detail metadata."""
    atch_list = post.get("boardAtchList")
    list_len = len(atch_list) if isinstance(atch_list, list) else 0
    try:
        cnt = int(post.get("atchFileCnt") or post.get("fileCnt") or post.get("atchCnt") or 0)
    except (ValueError, TypeError):
        cnt = 0
    return max(0, cnt, list_len)


MAX_INLINE_REQUEST_BYTES = 14 * 1024 * 1024  # raw bytes; base64 (~4/3) + text stays under the 20 MB inline request limit
MAX_EN_BODY_FOR_AI_CHARS = 12000
AI_REQUEST_TIMEOUT_MS = max(1000, int(os.getenv("SCOUT_AI_REQUEST_TIMEOUT_SECONDS", "120")) * 1000)
AI_NOTICE_BUDGET_SECONDS = max(1, int(os.getenv("SCOUT_AI_NOTICE_BUDGET_SECONDS", "360")))


def _ai_http_options(deadline_monotonic: Optional[float] = None) -> types.HttpOptions:
    timeout = AI_REQUEST_TIMEOUT_MS
    if deadline_monotonic is not None:
        timeout = max(1, min(timeout, int((deadline_monotonic - time.monotonic()) * 1000)))
    return types.HttpOptions(timeout=timeout, retry_options=types.HttpRetryOptions(attempts=1))


def _genai_error_info(err: Exception) -> Tuple[Optional[int], str, str]:
    """Returns `(http_code, status, message)` for google-genai, `_gaos` decisions, and generic exceptions."""
    msg = str(err)
    body = getattr(err, "body", None)
    if body and str(body) not in msg:
        msg = f"{msg} {body}"
    code = getattr(err, "code", None)
    if not isinstance(code, int):
        code = getattr(err, "status_code", None)
    if not isinstance(code, int):
        m = re.search(r"(?:^\s*|Error code:\s*|Status\s+)(\d{3})\b", msg, re.IGNORECASE)
        code = int(m.group(1)) if m else None
    status = str(getattr(err, "status", "") or "")
    if not status:
        m = re.search(
            r"\b(RESOURCE_EXHAUSTED|INVALID_ARGUMENT|FAILED_PRECONDITION|UNAVAILABLE|INTERNAL|DEADLINE_EXCEEDED|NOT_FOUND)\b",
            msg,
        )
        status = m.group(1) if m else ""
    return code, status.upper(), msg


def _is_daily_quota_error(msg: str) -> bool:
    """Only a 429 that explicitly names a per-day quota (e.g. `GenerateRequestsPerDayPerProjectPerModel`)
    is treated as daily exhaustion; RPM/TPM/capacity 429s are transient and never lock a model."""
    return bool(re.search(r"per[\s_-]*day", msg, re.IGNORECASE))


def _extract_retry_delay_seconds(err: Exception) -> Optional[float]:
    m = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", str(err))
    if not m:
        m = re.search(r"retry in (\d+(?:\.\d+)?)\s*s", str(err), re.IGNORECASE)
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None


def _upload_visual_via_files_api(client: genai.Client, item: Dict[str, Any], deadline_monotonic: Optional[float] = None) -> Optional[Any]:
    """Uploads an oversized visual through the (free) Gemini Files API instead of inline bytes."""
    uploaded = None
    succeeded = False
    try:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return None
        uploaded = client.files.upload(
            file=io.BytesIO(item["bytes"]),
            config=types.UploadFileConfig(
                mime_type=item.get("mime_type") or "application/octet-stream",
                display_name=re.sub(r"[^\w.\- ]+", "_", str(item.get("filename") or "attachment"))[:120],
                http_options=_ai_http_options(deadline_monotonic),
            ),
        )
        for _ in range(15):
            state = str(getattr(getattr(uploaded, "state", None), "name", "") or getattr(uploaded, "state", "") or "")
            if "PROCESSING" not in state.upper():
                break
            if deadline_monotonic is not None and time.monotonic() + 2 >= deadline_monotonic:
                return None
            time.sleep(2)
            uploaded = client.files.get(name=uploaded.name, config=types.GetFileConfig(http_options=_ai_http_options(deadline_monotonic)))
        state = str(getattr(getattr(uploaded, "state", None), "name", "") or getattr(uploaded, "state", "") or "")
        if "FAILED" in state.upper() or not getattr(uploaded, "uri", None):
            return None
        succeeded = True
        return uploaded
    except Exception as e:
        print(f"  [WARN] Files API upload failed ({type(e).__name__}).")
        return None
    finally:
        if uploaded is not None and not succeeded:
            try:
                client.files.delete(name=uploaded.name, config=types.DeleteFileConfig(http_options=types.HttpOptions(timeout=10000, retry_options=types.HttpRetryOptions(attempts=1))))
            except Exception:
                pass


def _compact_text_for_decision_1(text: str, max_chars: int = DECISION_MAX_TEXT_CHARS) -> str:
    """Compacts announcement/attachment text for Stage 1 (`gemini-decision-1`) to respect the 50K peak input TPM limit."""
    s = str(text or "")
    if len(s) <= max_chars:
        return s
    head_len = max(1, int(max_chars * 0.78))
    tail_len = max(1, max_chars - head_len)
    return (
        s[:head_len]
        + "\n\n...[Stage-1 middle text compacted for 50K TPM budget; full text preserved for Stage 2]...\n\n"
        + s[-tail_len:]
    )


def _estimate_text_tokens(text: str) -> int:
    """Conservatively estimates Gemini input tokens for English + Korean/CJK text."""
    s = str(text or "")
    if not s:
        return 0
    ascii_chars = sum(1 for ch in s if ord(ch) < 128)
    non_ascii_chars = len(s) - ascii_chars
    return int(ascii_chars * 0.30 + non_ascii_chars * 0.72) + 8


def _estimate_decision_input_tokens(
    input_blocks: List[Dict[str, Any]],
    questions_payload: Dict[str, Any],
) -> int:
    """Estimates total input tokens for a `client.decisions.create` call (text + images + PDFs + questions)."""
    total = 32  # Base framing overhead
    for q_spec in (questions_payload or {}).values():
        if not isinstance(q_spec, dict):
            continue
        total += _estimate_text_tokens(str(q_spec.get("instructions") or ""))
        criteria = q_spec.get("criteria")
        if isinstance(criteria, dict):
            for k, v in criteria.items():
                total += _estimate_text_tokens(f"{k}: {v}")
    for blk in input_blocks or []:
        if not isinstance(blk, dict):
            continue
        btype = str(blk.get("type") or "").lower()
        if btype == "text":
            total += _estimate_text_tokens(str(blk.get("text") or ""))
        elif btype == "image":
            total += 320  # Gemini standard 258 tokens/image + block framing
        elif btype == "document":
            b64_data = blk.get("data")
            if isinstance(b64_data, str) and b64_data:
                raw_bytes = (len(b64_data) * 3) // 4
                est_pages = max(1, min(45, raw_bytes // 35000))
                total += est_pages * 280
            else:
                total += 1800
    return max(64, total)


def _extract_decision_input_tokens(resp: Any, fallback_tokens: int) -> int:
    """Extracts actual billed input tokens from `Decision.usage` (`total_input_tokens`), falling back to estimate."""
    usage = getattr(resp, "usage", None)
    if usage is not None:
        for attr in ("total_input_tokens", "input_tokens", "total_tokens"):
            val = getattr(usage, attr, None)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                return int(val)
    return max(1, int(fallback_tokens))


def _prune_decision_tpm_window(
    now_monotonic: float,
    tpm_window: List[Tuple[float, int]],
) -> int:
    """Prunes entries older than 60s from the rolling TPM window and returns current 60s token sum."""
    cutoff = now_monotonic - DECISION_TPM_WINDOW_SECONDS
    tpm_window[:] = [
        (ts, int(tok))
        for ts, tok in tpm_window
        if cutoff < ts <= now_monotonic + 1.0 and int(tok) > 0
    ]
    return sum(tok for _, tok in tpm_window)


def _wait_for_decision_tpm_budget(
    est_tokens: int,
    notice_deadline: float,
    tpm_window: Optional[List[Tuple[float, int]]] = None,
) -> bool:
    """Enforces the 50,000 peak input tokens per minute (50K TPM) limit using a rolling 60s sliding window.

    Returns True once sufficient token budget is available, or False if waiting would exceed `notice_deadline`.
    """
    active_window = tpm_window if tpm_window is not None else _DECISION_TPM_WINDOW
    safety_budget = int(DECISION_MODEL_CONFIG.get("tpm_safety_budget", DECISION_TPM_SAFETY_BUDGET))
    peak_limit = int(DECISION_MODEL_CONFIG.get("peak_tpm_limit", DECISION_PEAK_TPM_LIMIT))
    required_tokens = min(max(1, int(est_tokens)), safety_budget)

    while True:
        now = time.monotonic()
        if now >= notice_deadline:
            return False
        window_tokens = _prune_decision_tpm_window(now, active_window)
        if not active_window or window_tokens + required_tokens <= safety_budget:
            return True

        needed_to_free = (window_tokens + required_tokens) - safety_budget
        freed = 0
        release_ts = active_window[0][0]
        for ts, tok in active_window:
            freed += tok
            release_ts = ts
            if freed >= needed_to_free:
                break

        wait_s = max(0.05, (release_ts + DECISION_TPM_WINDOW_SECONDS) - now + 0.05)
        if now + wait_s >= notice_deadline:
            return False
        print(
            f"  [TPM-PACING] {DECISION_MODEL_NAME} rolling 60s input tokens "
            f"({window_tokens}/{peak_limit} TPM) + ~{est_tokens} est tokens; "
            f"waiting {wait_s:.1f}s to respect 50K TPM limit..."
        )
        time.sleep(wait_s)


def _pdf_has_extracted_prose(extracted_text: str) -> bool:
    """Returns True only when a PDF carries real extracted prose (>= 200 chars), not just extracted `/URI` links."""
    stripped = (extracted_text or "").strip()
    if not stripped:
        return False
    prose_lines = [
        ln.strip()
        for ln in stripped.splitlines()
        if ln.strip()
        and not ln.strip().startswith("🔗 Embedded PDF Links:")
        and not re.fullmatch(r"https?://\S+", ln.strip(), re.IGNORECASE)
    ]
    return len(" ".join(prose_lines)) >= DECISION_PDF_EXTRACTED_TEXT_SKIP_CHARS


def _build_decision_input_blocks(
    post_text: str,
    selected_visuals: List[Dict[str, Any]],
    inline_ids: Set[int],
    uploaded_by_id: Dict[int, Any],
    omitted_visuals: List[str],
) -> List[Dict[str, Any]]:
    """Builds multimodal `DecisionInputContentParam` blocks for `client.decisions.create` (`gemini-decision-1`).

    Optimizes for the 50K peak input tokens per minute (TPM) limit:
    1. Compacts `post_text` to `DECISION_MAX_TEXT_CHARS`.
    2. Skips redundant binary PDF attachments only when real non-URL prose (`>= 200` chars) was already
       extracted into `post_text` (links-only `/URI` extractions keep the binary PDF attached).
    3. Prioritizes poster images (`~258` tokens each) + PDFs, capped at `DECISION_MAX_VISUAL_PARTS`.
    (Stage 2 `gemini-3.8-flash` still receives the full uncompacted text and all `selected_visuals`.)
    """
    compacted_text = _compact_text_for_decision_1(post_text, DECISION_MAX_TEXT_CHARS)
    blocks: List[Dict[str, Any]] = [{"type": "text", "text": compacted_text}]

    skipped_extracted_pdfs: List[str] = []
    stage1_candidates: List[Dict[str, Any]] = []
    for item in selected_visuals:
        mime = str(item.get("mime_type") or "").strip().lower()
        is_pdf = bool(item.get("is_pdf") or mime == "application/pdf")
        if is_pdf and _pdf_has_extracted_prose(str(item.get("extracted_text") or "")):
            skipped_extracted_pdfs.append(str(item.get("filename") or "document.pdf"))
            continue
        stage1_candidates.append(item)

    # Prioritize poster images first (low token cost, high visual signal), then scanned PDFs
    stage1_candidates.sort(
        key=lambda it: 0
        if not (it.get("is_pdf") or str(it.get("mime_type") or "").strip().lower() == "application/pdf")
        else 1
    )
    stage1_visuals = stage1_candidates[:DECISION_MAX_VISUAL_PARTS]

    for idx, item in enumerate(stage1_visuals, 1):
        mime = str(item.get("mime_type") or "").strip().lower()
        block_type = "document" if item.get("is_pdf") or mime == "application/pdf" else "image"
        default_mime = "application/pdf" if block_type == "document" else "image/png"
        effective_mime = mime or default_mime
        label = (
            f"[Attached Visual {idx}/{len(stage1_visuals)}: "
            f"{item.get('filename', 'attachment')} ({effective_mime})]"
        )
        if id(item) in inline_ids:
            b64_str = base64.b64encode(item["bytes"]).decode("ascii")
            blocks.append({"type": "text", "text": label})
            blocks.append({"type": block_type, "data": b64_str, "mime_type": effective_mime})
        elif id(item) in uploaded_by_id:
            uploaded = uploaded_by_id[id(item)]
            blocks.append({"type": "text", "text": label})
            blocks.append({"type": block_type, "uri": uploaded.uri, "mime_type": effective_mime})
    if skipped_extracted_pdfs:
        blocks.append(
            {
                "type": "text",
                "text": (
                    "[Note: full extracted text for these PDFs is already included above: "
                    + ", ".join(skipped_extracted_pdfs)
                    + ".]"
                ),
            }
        )
    if omitted_visuals:
        blocks.append(
            {
                "type": "text",
                "text": (
                    "[Note: these visual attachments could not be sent because of request size limits: "
                    + ", ".join(omitted_visuals)
                    + ". Judge them from their filenames and the text above.]"
                ),
            }
        )
    return blocks


def _build_decision_rejection_payload(
    notice_info: Dict[str, Any],
    reason_text: str,
) -> Dict[str, Any]:
    """Constructs a schema-compliant rejection dict when Stage 1 (`gemini-decision-1`) rejects an item."""
    if is_email_post(notice_info):
        return {
            "decision": False,
            "opportunities": [],
            "rejection_reason": reason_text,
        }
    return {
        "decision": False,
        "title": str(notice_info.get("pstTtl_en") or notice_info.get("pstTtl") or "").strip() or "Rejected Notice",
        "category": "Rejected",
        "organizer": str(notice_info.get("pstWrtrDeptNm") or notice_info.get("pstWrtrNm") or "").strip() or "KAIST",
        "deadline": "Not stated",
        "eligibility": "Not applicable",
        "summary": "",
        "rejection_reason": reason_text,
    }


def evaluate_decision_with_gemini_decision_1(
    client: genai.Client,
    notice_info: Dict[str, Any],
    decision_input: List[Dict[str, Any]],
    text_only_decision_input: List[Dict[str, Any]],
    daily_usage: Dict[str, int],
    daily_exhausted: Set[str],
    active_last_ts: Dict[str, float],
    notice_deadline: float,
    decision_tpm_window: Optional[List[Tuple[float, int]]] = None,
) -> Dict[str, Any]:
    """Stage 1 Gatekeeper using `gemini-decision-1` (`client.decisions.create` on `v1beta`).

    Enforces both 200 RPM (`pacing_seconds = 0.35`), 50,000 Peak Input Tokens Per Minute (`50K TPM`),
    and 10,000 RPD limits.
    - Returns `{"_status": "rejected", "payload": ...}` when `gemini-decision-1` rejects (0 Flash calls needed).
    - Returns `{"_status": "approved", "noul": ..., "confidence": ..., "choice": ...}` when approved for Stage 2.
    - Returns `{"_status": "time_budget"}` when `notice_deadline` is reached.
    - Returns `{"_status": "fallback", "reason": ...}` if `gemini-decision-1` is unavailable/exhausted/mocked,
      allowing Stage 2 (`gemini-3.8-flash` cascade) to seamlessly take over.
    """
    decisions_sdk = getattr(client, "decisions", None)
    if decisions_sdk is None or not callable(getattr(decisions_sdk, "create", None)):
        return {"_status": "fallback", "reason": "decisions_sdk_unavailable"}

    model_name = DECISION_MODEL_NAME
    daily_budget = int(DECISION_MODEL_CONFIG.get("daily_budget", 10000))
    peak_tpm_limit = int(DECISION_MODEL_CONFIG.get("peak_tpm_limit", DECISION_PEAK_TPM_LIMIT))
    pacing_seconds = float(DECISION_MODEL_CONFIG.get("pacing_seconds", 0.35))
    approve_threshold = float(DECISION_MODEL_CONFIG.get("approve_threshold", 0.35))
    active_tpm_window = decision_tpm_window if decision_tpm_window is not None else _DECISION_TPM_WINDOW

    if _MODEL_OUTAGE_UNTIL.get(model_name, 0) > time.monotonic():
        return {"_status": "fallback", "reason": "outage_cooldown"}
    if model_name in daily_exhausted or daily_usage.get(model_name, 0) >= daily_budget:
        daily_exhausted.add(model_name)
        return {"_status": "fallback", "reason": "quota"}

    decision_instructions = DECISION_STAGE_INSTRUCTIONS + (
        EMAIL_DECISION_STAGE_INSTRUCTIONS if is_email_post(notice_info) else ""
    )
    questions_payload: Dict[str, Any] = {
        "has_opportunity": {
            "type": "noul",
            "instructions": decision_instructions,
            "criteria": dict(DECISION_CRITERIA),
        },
        "reason": {
            "type": "choice",
            "instructions": (
                "Select the single most accurate decision classification for this announcement "
                "under the Opportunity Scout rules."
            ),
            "criteria": dict(DECISION_REASON_CRITERIA),
        },
    }

    use_input = decision_input
    has_multimodal_blocks = any(
        isinstance(b, dict) and b.get("type") in ("image", "document")
        for b in use_input
    )
    text_only_tried = not has_multimodal_blocks

    # Guard against single-request token spikes exceeding DECISION_MAX_SINGLE_CALL_TOKENS (16K tokens)
    est_initial_tokens = _estimate_decision_input_tokens(use_input, questions_payload)
    if est_initial_tokens > DECISION_MAX_SINGLE_CALL_TOKENS and not text_only_tried:
        image_only_input = [
            b for b in use_input if isinstance(b, dict) and b.get("type") in ("text", "image")
        ]
        if (
            any(b.get("type") == "image" for b in image_only_input)
            and _estimate_decision_input_tokens(image_only_input, questions_payload) <= DECISION_MAX_SINGLE_CALL_TOKENS
        ):
            print(
                f"  [TPM-GUARD] {model_name} estimated input (~{est_initial_tokens} tokens) exceeds "
                f"{DECISION_MAX_SINGLE_CALL_TOKENS}; dropping heavy PDF binary in favor of text + poster images."
            )
            use_input = image_only_input
        else:
            print(
                f"  [TPM-GUARD] {model_name} estimated input (~{est_initial_tokens} tokens) exceeds "
                f"{DECISION_MAX_SINGLE_CALL_TOKENS}; switching Stage 1 to compact text-only input."
            )
            use_input = text_only_decision_input
            text_only_tried = True

    api_ver = str(DECISION_MODEL_CONFIG.get("api_version") or "v1beta")
    api_ver_flipped = False
    transient_429_retries = 0
    server_errors = 0

    for attempt in range(1, 5):
        if time.monotonic() >= notice_deadline:
            return {"_status": "time_budget"}

        est_tokens = _estimate_decision_input_tokens(use_input, questions_payload)
        if not _wait_for_decision_tpm_budget(est_tokens, notice_deadline, active_tpm_window):
            return {"_status": "time_budget"}

        prev_ts = active_last_ts.get(model_name)
        if prev_ts is not None:
            elapsed = time.monotonic() - prev_ts
            wait_s = pacing_seconds - elapsed
            if wait_s > 0:
                if time.monotonic() + wait_s >= notice_deadline:
                    return {"_status": "time_budget"}
                time.sleep(wait_s)

        req_timeout_s = max(1.0, min(DECISION_REQUEST_TIMEOUT_SECONDS, notice_deadline - time.monotonic()))
        call_started = time.monotonic()
        try:
            resp = decisions_sdk.create(
                model=model_name,
                api_version=api_ver,
                input=use_input,
                questions=questions_payload,
                timeout=req_timeout_s,
            )
        except Exception as e:
            active_last_ts[model_name] = call_started
            code, status, err_msg = _genai_error_info(e)
            short = err_msg[:160].replace("\n", " ")
            err_cls = e.__class__.__name__.lower()
            if (code == 404 or status == "NOT_FOUND" or "notfound" in err_cls) and not api_ver_flipped:
                api_ver_flipped = True
                api_ver = "v1" if api_ver == "v1beta" else "v1beta"
                print(f"  [DECISION-API] {model_name} returned 404 on endpoint; retrying with api_version={api_ver}...")
                continue
            if code == 429 or status == "RESOURCE_EXHAUSTED" or "ratelimit" in err_cls:
                if _is_daily_quota_error(err_msg):
                    print(f"  [QUOTA-EXCEEDED] {model_name} hit its daily request quota: {short}")
                    daily_exhausted.add(model_name)
                    return {"_status": "fallback", "reason": "quota"}
                active_tpm_window.append((call_started, est_tokens))
                if transient_429_retries < 2:
                    transient_429_retries += 1
                    is_tpm_429 = any(k in err_msg.lower() for k in ("token", "tpm", "input_token"))
                    default_delay = 8.0 if is_tpm_429 else 3.0
                    delay = _extract_retry_delay_seconds(e) or default_delay
                    delay = min(max(delay, 1.0), 30.0)
                    if time.monotonic() + delay >= notice_deadline:
                        return {"_status": "time_budget"}
                    print(
                        f"  [{'TPM' if is_tpm_429 else 'RPM'}-COOLDOWN] {model_name} hit a transient rate limit ({short}). "
                        f"Waiting {delay:.1f}s before retrying..."
                    )
                    time.sleep(delay)
                    active_last_ts[model_name] = time.monotonic() - pacing_seconds
                    continue
                print(f"  [RATE-LIMITED] {model_name} still rate-limited; falling back to Gemini 3.8 Flash.")
                _MODEL_OUTAGE_UNTIL[model_name] = time.monotonic() + MODEL_OUTAGE_COOLDOWN_SECONDS
                return {"_status": "fallback", "reason": "rate_limited"}
            if (
                code == 400
                or status in ("INVALID_ARGUMENT", "FAILED_PRECONDITION")
                or "badrequest" in err_cls
                or "validationerror" in err_cls
            ):
                if not text_only_tried:
                    text_only_tried = True
                    use_input = text_only_decision_input
                    print(
                        f"  [DECISION-INVALID-MEDIA] {model_name} rejected multimodal attachment ({short}). "
                        "Retrying once with text-only input..."
                    )
                    continue
                print(f"  [DECISION-FALLBACK] {model_name} rejected request ({short}); falling back to Gemini 3.8 Flash.")
                return {"_status": "fallback", "reason": "invalid_request"}
            if "timeout" in err_cls or code in (408, 504) or status == "DEADLINE_EXCEEDED":
                print(f"  [DECISION-TIMEOUT] {model_name} timed out; falling back to Gemini 3.8 Flash.")
                _MODEL_OUTAGE_UNTIL[model_name] = time.monotonic() + MODEL_OUTAGE_COOLDOWN_SECONDS
                return {"_status": "fallback", "reason": "timeout"}

            server_errors += 1
            print(f"  [DECISION-ERROR] {model_name} hit error on attempt {attempt}: {short}")
            if server_errors < 2:
                continue
            print(f"  [DECISION-FALLBACK] {model_name} failed twice; falling back to Gemini 3.8 Flash.")
            _MODEL_OUTAGE_UNTIL[model_name] = time.monotonic() + MODEL_OUTAGE_COOLDOWN_SECONDS
            return {"_status": "fallback", "reason": "outage"}

        answers = getattr(resp, "answers", None)
        feedback = getattr(resp, "prompt_feedback", None)
        block_reason = getattr(feedback, "block_reason", None) if feedback is not None else None
        # A response without an answers mapping or a block reason carries no decision: go to Stage 2.
        if not isinstance(answers, dict) and not isinstance(block_reason, str):
            return {"_status": "fallback", "reason": "no_answers"}

        actual_tokens = _extract_decision_input_tokens(resp, est_tokens)
        active_tpm_window.append((call_started, actual_tokens))
        window_tokens = _prune_decision_tpm_window(time.monotonic(), active_tpm_window)

        active_last_ts[model_name] = call_started
        req_num = daily_usage.get(model_name, 0) + 1
        daily_usage[model_name] = req_num
        if req_num >= daily_budget:
            print(f"  [DAILY-LIMIT] {model_name} reached its daily quota ({daily_budget}).")
            daily_exhausted.add(model_name)

        if block_reason:
            if not text_only_tried:
                text_only_tried = True
                use_input = text_only_decision_input
                print(
                    f"  [DECISION-BLOCKED] {model_name} blocked multimodal input ({block_reason}); "
                    "retrying once with text-only input..."
                )
                continue
            print(f"  [DECISION-BLOCKED] {model_name} blocked input ({block_reason}); falling back to Gemini 3.8 Flash.")
            return {"_status": "fallback", "reason": "prompt_blocked"}

        has_opp_ans = answers.get("has_opportunity") if isinstance(answers, dict) else None
        reason_ans = answers.get("reason") if isinstance(answers, dict) else None
        noul_val = getattr(has_opp_ans, "noul", None)
        noul_conf = getattr(has_opp_ans, "confidence", None)
        if not isinstance(noul_val, (int, float)) or isinstance(noul_val, bool):
            server_errors += 1
            print(f"  [DECISION-MALFORMED] {model_name} returned missing/non-numeric noul answer on attempt {attempt}.")
            if server_errors < 2 and model_name not in daily_exhausted:
                continue
            return {"_status": "fallback", "reason": "malformed_response"}

        p_true = float(noul_val)
        conf_val = float(noul_conf) if isinstance(noul_conf, (int, float)) and not isinstance(noul_conf, bool) else 0.0
        choice_key = str(getattr(reason_ans, "choice", "") or "").strip()
        choice_probs = getattr(reason_ans, "probabilities", None)
        p_choice_opp = (
            float(choice_probs.get("eligible_opportunity", 0.0))
            if isinstance(choice_probs, dict)
            and isinstance(choice_probs.get("eligible_opportunity"), (int, float))
            else 0.0
        )

        is_approved = (
            p_true >= approve_threshold
            or choice_key == "eligible_opportunity"
            or p_choice_opp >= approve_threshold
        )
        print(
            f"  [DECISION-1] {model_name} (Req #{req_num}/{daily_budget}, "
            f"in_tok={actual_tokens}, 60s_tpm={window_tokens}/{peak_tpm_limit}): "
            f"{'APPROVED -> Stage 2 Flash' if is_approved else 'REJECTED'} "
            f"(p={p_true:.3f}, conf={conf_val:.3f}, class={choice_key or 'n/a'})"
        )
        if is_approved:
            return {
                "_status": "approved",
                "noul": p_true,
                "confidence": conf_val,
                "choice": choice_key,
                "input_tokens": actual_tokens,
            }

        base_reason = DECISION_REASON_LABELS.get(
            choice_key,
            "Rejected by Gemini Decision 1: does not contain an eligible opportunity or perk.",
        )
        full_reason = f"{base_reason} [gemini-decision-1: p={p_true:.2f}, conf={conf_val:.2f}]"
        return {
            "_status": "rejected",
            "payload": _build_decision_rejection_payload(notice_info, full_reason),
            "input_tokens": actual_tokens,
        }

    return {"_status": "fallback", "reason": "exhausted_attempts"}


def evaluate_notice(
    client: genai.Client,
    notice_info: Dict[str, Any],
    media_files: List[Dict[str, Any]],
    daily_usage: Dict[str, int],
    daily_exhausted: Set[str],
    last_request_ts: Optional[Dict[str, float]] = None,
    deadline_monotonic: Optional[float] = None,
) -> Dict[str, Any]:
    """Two-stage evaluation: Stage 1 `gemini-decision-1` gatekeeper -> Stage 2 `gemini-3.8-flash` digest finalizer.

    Behavior:
    1. Stage 1 (`gemini-decision-1`, 200 RPM / 10,000 RPD): Evaluates whether the announcement or email
       contains an eligible opportunity or high-value perk.
       - If rejected (`p < 0.35` and `choice != 'eligible_opportunity'`), immediately returns a schema-compliant
         rejection dict in ~0.35s without consuming any `gemini-3.8-flash` quota.
       - If approved (or if `gemini-decision-1` is unavailable), proceeds to Stage 2 (`MODELS_CASCADE`).
    2. Stage 2 (`gemini-3.8-flash` -> `gemini-3.6-flash` -> `gemini-3.5-flash-lite`):
       Extracts and finalizes the structured English digest card fields (`EVALUATION_RESPONSE_SCHEMA` /
       `EMAIL_EVALUATION_RESPONSE_SCHEMA`).
    3. Uses monotonic delta pacing per model so each call sleeps only the remaining fraction of
       the model's pacing interval not already spent in network/extraction/evaluation.
    4. Only a 429 that names a per-day quota locks a model for the run; RPM/TPM/capacity 429s honor the
       server's `retryDelay` and retry without locking.
    5. A 400 INVALID_ARGUMENT (corrupt/encrypted PDF, unsupported image, oversized request) is retried once
       on the same model with text-only contents (extracted text kept, binary visuals dropped).
    6. Visual bytes are capped per request (`MAX_INLINE_REQUEST_BYTES`); the largest overflow visuals are sent
       through the free Gemini Files API (deleted right after evaluation) instead of being dropped.
    7. Outcomes when no model returns a verdict:
       - every model out of daily quota -> `{"_deferred": True, "_defer_reason": "quota"}` (never fail-open)
       - requests rejected as invalid    -> `{"_deferred": True, "_defer_reason": "invalid_request"}`
       - service outage (5xx / network)  -> defer; never turn an outage into an approval.
    """
    notice_deadline = time.monotonic() + AI_NOTICE_BUDGET_SECONDS
    if deadline_monotonic is not None:
        notice_deadline = min(notice_deadline, deadline_monotonic)
    active_last_ts = last_request_ts if last_request_ts is not None else _MODEL_LAST_REQ_MONOTONIC

    office_text_sections = [
        f"--- [{item['filename']}] ---\n{item['extracted_text']}"
        for item in media_files
        if item.get("extracted_text")
    ]
    office_text_block = (
        "\n\nEXTRACTED ATTACHMENT TEXT & EMBEDDED LINKS (.hwp / .hwpx / .docx / .pptx / .xlsx / .pdf):\n"
        + "\n\n".join(office_text_sections)
        if office_text_sections
        else ""
    )

    cleaned_body = notice_info.get("_cleaned_body") or clean_html_for_ai(
        notice_info.get("pstCn", ""),
        base_url=NEWARA_BASE if is_newara_post(notice_info) else PORTAL_BASE,
    )
    notice_info["_cleaned_body"] = cleaned_body
    now_kst_str = datetime.now(KST).strftime("%Y.%m.%d %H:%M:%S KST")

    en_title = str(notice_info.get("pstTtl_en") or "").strip()
    en_body = str(notice_info.get("_cleaned_body_en") or "").strip()
    if en_title or en_body:
        english_block = (
            "\n\nOFFICIAL ENGLISH VERSION (author-provided; use the original "
            "above to verify dates/eligibility if the two disagree):\n"
            f"English Title: {en_title or '(not provided)'}\n"
            f"English Body:\n{en_body[:MAX_EN_BODY_FOR_AI_CHARS] if en_body else '(not provided)'}"
        )
    elif is_email_post(notice_info):
        english_block = "\n\nEMAIL SOURCE: inspect English and Korean sections together; this message has no separate language tab."
    elif is_newara_post(notice_info):
        english_block = (
            "\n\nOFFICIAL ENGLISH VERSION: KAIST NewAra is a single-body board without a separate English tab; "
            "evaluate any English text or bilingual sections directly in the text and attachments above."
        )
    else:
        english_block = (
            "\n\nOFFICIAL ENGLISH VERSION: none separate from the text above (the KAIST Portal English tab "
            "is empty, a placeholder, or an identical copy)."
        )

    atch_names_listed = [
        a.get("atchFileNm")
        for a in (notice_info.get("boardAtchList") or [])
        if isinstance(a, dict)
    ]
    post_text = f"""
ANNOUNCEMENT DATA:
Post ID: {notice_info.get('pstNo')}
Board: {notice_info.get('boardNm')}
Title: {notice_info.get('pstTtl')}
Writer: {notice_info.get('pstWrtrNm')} ({notice_info.get('pstWrtrDeptNm')})
Date Posted: {notice_info.get('regDt')}
Current Briefing Time (KST): {now_kst_str}
Attachments Listed: {atch_names_listed}

FULL TEXT CONTENT (CLEANED):
{cleaned_body}{office_text_block}{english_block}
"""

    ai_compatible_media = [
        item
        for item in media_files
        if (item.get("is_pdf") or item.get("is_image"))
        and item.get("bytes")
        and len(item.get("bytes", b"")) <= MAX_AI_MEDIA_BYTES
    ]
    # Ensure PDFs are always included first in the multimodal context, followed by posters, capped at MAX_AI_MEDIA_PARTS
    ai_compatible_media.sort(key=lambda item: 0 if item.get("is_pdf") else 1)
    selected_visuals = ai_compatible_media[:MAX_AI_MEDIA_PARTS]

    # Keep the inline request under the size limit: move the largest visuals to the Files API.
    inline_ids = {id(item) for item in selected_visuals}
    inline_total = sum(len(item["bytes"]) for item in selected_visuals)
    for item in sorted(selected_visuals, key=lambda it: len(it["bytes"]), reverse=True):
        if inline_total <= MAX_INLINE_REQUEST_BYTES:
            break
        inline_ids.discard(id(item))
        inline_total -= len(item["bytes"])

    uploaded_files: List[Any] = []
    uploaded_by_id: Dict[int, Any] = {}
    contents: List[Any] = [post_text]
    omitted_visuals: List[str] = []
    attached_visuals = 0
    for idx, item in enumerate(selected_visuals, 1):
        label = (
            f"[Attached Visual {idx}/{len(selected_visuals)}: "
            f"{item.get('filename', 'attachment')} ({item.get('mime_type', 'application/octet-stream')})]"
        )
        if id(item) in inline_ids:
            contents.append(label)
            contents.append(types.Part.from_bytes(data=item["bytes"], mime_type=item["mime_type"]))
            attached_visuals += 1
            continue
        uploaded = _upload_visual_via_files_api(client, item, notice_deadline)
        if uploaded is not None:
            uploaded_files.append(uploaded)
            uploaded_by_id[id(item)] = uploaded
            contents.append(label)
            contents.append(types.Part.from_uri(file_uri=uploaded.uri, mime_type=item["mime_type"]))
            attached_visuals += 1
        else:
            omitted_visuals.append(str(item.get("filename") or "attachment"))
    if omitted_visuals:
        contents.append(
            "[Note: these visual attachments could not be sent because of request size limits: "
            + ", ".join(omitted_visuals)
            + ". Judge them from their filenames and the text above.]"
        )
    text_only_contents: List[Any] = [
        post_text
        + "\n\n[Note: the attached visual files (posters/PDFs) could not be processed by the AI service; "
        "evaluate using the text, extracted attachment text, and attachment filenames above.]"
    ]
    decision_input = _build_decision_input_blocks(
        post_text, selected_visuals, inline_ids, uploaded_by_id, omitted_visuals
    )
    text_only_decision_input: List[Dict[str, Any]] = [
        {"type": "text", "text": _compact_text_for_decision_1(text_only_contents[0], DECISION_MAX_TEXT_CHARS)}
    ]

    outcomes: List[str] = []
    try:
        # Stage 1: Fast, high-quota binary/categorical decision via `gemini-decision-1` (200 RPM, 10,000 RPD)
        decision_stage = evaluate_decision_with_gemini_decision_1(
            client=client,
            notice_info=notice_info,
            decision_input=decision_input,
            text_only_decision_input=text_only_decision_input,
            daily_usage=daily_usage,
            daily_exhausted=daily_exhausted,
            active_last_ts=active_last_ts,
            notice_deadline=notice_deadline,
        )
        if decision_stage.get("_status") == "time_budget":
            return {"_deferred": True, "_defer_reason": "time_budget"}
        if decision_stage.get("_status") == "rejected":
            return decision_stage["payload"]
        stage1_approved = decision_stage.get("_status") == "approved"

        # Stage 2: Structured English digest card generation & finalization via `gemini-3.8-flash` cascade
        for model_cfg in MODELS_CASCADE:
            model_name = model_cfg["name"]
            daily_budget = model_cfg["daily_budget"]
            pacing_seconds = float(model_cfg.get("pacing_seconds", REQUEST_PACING_SECONDS))
            if _MODEL_OUTAGE_UNTIL.get(model_name, 0) > time.monotonic():
                outcomes.append("outage")
                continue

            # Respect the model-specific daily cap and server-reported exhaustion.
            if model_name in daily_exhausted or daily_usage.get(model_name, 0) >= daily_budget:
                daily_exhausted.add(model_name)
                outcomes.append("quota")
                continue

            use_contents = contents
            thinking_enabled = bool(model_cfg.get("has_thinking"))
            text_only_tried = attached_visuals == 0
            transient_429_retries = 0
            server_errors = 0
            model_outcome = "outage"

            for attempt in range(1, 6):
                if time.monotonic() >= notice_deadline:
                    return {"_deferred": True, "_defer_reason": "time_budget"}
                sys_instruction = (
                    OPPORTUNITY_PROMPT
                    + (EMAIL_OPPORTUNITY_INSTRUCTIONS if is_email_post(notice_info) else "")
                    + (STAGE_B_DIGEST_FINALIZATION_NOTE if stage1_approved else "")
                )
                config_params: Dict[str, Any] = {
                    "system_instruction": sys_instruction,
                    "response_mime_type": "application/json",
                    "response_schema": EMAIL_EVALUATION_RESPONSE_SCHEMA if is_email_post(notice_info) else EVALUATION_RESPONSE_SCHEMA,
                    "http_options": _ai_http_options(notice_deadline),
                }
                if thinking_enabled:
                    config_params["thinking_config"] = types.ThinkingConfig(
                        thinking_level=GEMINI_THINKING_LEVEL
                    )

                prev_ts = active_last_ts.get(model_name)
                if prev_ts is not None:
                    elapsed = time.monotonic() - prev_ts
                    wait_s = pacing_seconds - elapsed
                    if wait_s > 0:
                        if time.monotonic() + wait_s >= notice_deadline:
                            return {"_deferred": True, "_defer_reason": "time_budget"}
                        print(
                            f"  [PACING] {elapsed:.1f}s elapsed since last {model_name} call; "
                            f"waiting {wait_s:.1f}s to respect its request rate limit..."
                        )
                        time.sleep(wait_s)

                req_num = daily_usage.get(model_name, 0) + 1
                print(f"  [AI] Evaluating with {model_name} (Req #{req_num}/{daily_budget}, Attempt {attempt})...")
                active_last_ts[model_name] = time.monotonic()
                config_params["http_options"] = _ai_http_options(notice_deadline)
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=use_contents,
                        config=types.GenerateContentConfig(**config_params),
                    )
                except Exception as e:
                    code, status, err_msg = _genai_error_info(e)
                    short = err_msg[:160].replace("\n", " ")
                    if code == 429 or status == "RESOURCE_EXHAUSTED":
                        if _is_daily_quota_error(err_msg):
                            print(f"  [QUOTA-EXCEEDED] {model_name} hit its daily request quota: {short}")
                            daily_exhausted.add(model_name)
                            model_outcome = "quota"
                            break
                        if transient_429_retries < 2:
                            transient_429_retries += 1
                            delay = _extract_retry_delay_seconds(e) or 15.0
                            delay = min(max(delay, 5.0), 60.0)
                            if time.monotonic() + delay >= notice_deadline:
                                return {"_deferred": True, "_defer_reason": "time_budget"}
                            print(
                                f"  [RPM-COOLDOWN] {model_name} hit a transient rate limit ({short}). "
                                f"Waiting {delay:.0f}s before retrying (model not locked)..."
                            )
                            time.sleep(delay)
                            active_last_ts[model_name] = time.monotonic() - pacing_seconds
                            continue
                        print(f"  [RATE-LIMITED] {model_name} still rate-limited; trying next model for this notice.")
                        model_outcome = "outage"
                        break
                    if code == 400 or status in ("INVALID_ARGUMENT", "FAILED_PRECONDITION"):
                        if thinking_enabled and "thinking" in err_msg.lower():
                            print(f"  [CONFIG] {model_name} rejected the thinking config; retrying without it.")
                            thinking_enabled = False
                            active_last_ts[model_name] = time.monotonic() - pacing_seconds
                            continue
                        if not text_only_tried:
                            text_only_tried = True
                            use_contents = text_only_contents
                            print(
                                f"  [INVALID-REQUEST] {model_name} rejected the multimodal request ({short}). "
                                f"Retrying once with text-only contents..."
                            )
                            continue
                        print(f"  [INVALID-REQUEST] {model_name} rejected the request: {short}")
                        model_outcome = "invalid"
                        break
                    if "timeout" in e.__class__.__name__.lower() or code in (408, 504) or status == "DEADLINE_EXCEEDED":
                        print(f"  [TIMEOUT] {model_name} exceeded its request deadline; trying the next model.")
                        model_outcome = "outage"
                        break
                    # Transient server error (503 high demand, 500, network, etc.)
                    server_errors += 1
                    print(f"  [SERVER-ERROR] {model_name} hit error on attempt {attempt}: {short}")
                    if server_errors < 2:
                        print(f"  [RETRY] Retrying {model_name} on next paced slot...")
                        continue
                    print(f"  [RECURRING-ERROR] {model_name} failed twice. Falling back to next model for this announcement...")
                    model_outcome = "outage"
                    break

                # The request was processed by the API, so it counts against the daily quota
                daily_usage[model_name] = daily_usage.get(model_name, 0) + 1
                if daily_usage[model_name] >= daily_budget:
                    print(f"  [DAILY-LIMIT] {model_name} reached its daily quota ({daily_budget}). Moving to next model for future notices.")
                    daily_exhausted.add(model_name)
                try:
                    parsed = json.loads(response.text or "")
                    if isinstance(parsed, list) and parsed:
                        parsed = parsed[0]
                    if not isinstance(parsed, dict) or not isinstance(parsed.get("decision"), bool):
                        raise ValueError("response is not a JSON object with a boolean 'decision'")
                    return parsed
                except Exception as parse_err:
                    server_errors += 1
                    print(f"  [MALFORMED-RESPONSE] {model_name} returned unusable output: {str(parse_err)[:100]}")
                    if server_errors < 2 and model_name not in daily_exhausted:
                        continue
                    model_outcome = "outage"
                    break
            outcomes.append(model_outcome)
            if model_outcome == "outage":
                _MODEL_OUTAGE_UNTIL[model_name] = time.monotonic() + MODEL_OUTAGE_COOLDOWN_SECONDS
    finally:
        for f_obj in uploaded_files:
            try:
                client.files.delete(name=f_obj.name, config=types.DeleteFileConfig(http_options=types.HttpOptions(timeout=10000, retry_options=types.HttpRetryOptions(attempts=1))))
            except Exception:
                pass

    if outcomes and all(o == "quota" for o in outcomes):
        print("  ⏸️ [DEFERRED] Every Gemini model is out of daily quota; deferring this notice to the next run.")
        return {"_deferred": True, "_defer_reason": "quota"}
    if "outage" not in outcomes and "invalid" in outcomes:
        return {"_deferred": True, "_defer_reason": "invalid_request"}
    # An API outage is not evidence of an opportunity. Keep all sources queued
    # until a model can evaluate them; repeated failures surface for review.
    return {"_deferred": True, "_defer_reason": "service_unavailable"}


_EN_TITLE_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "into", "kaist", "2025", "2026", "2027",
    "student", "students", "undergraduate", "graduate", "program", "programme",
    "application", "applications", "apply", "recruitment", "recruiting", "guide",
    "guidelines", "announcement", "notice", "call", "open", "participant",
    "participants", "registration",
})
_EN_GENERIC_TRAILING_RE = re.compile(
    r"(?:\s+(?:application|applications|recruitment|recruiting|registration|participant|participants|guide|guidelines|announcement|notice|program|programme|call|information))+\s*$",
    re.IGNORECASE,
)


_GENERIC_BLANK_FORM_FILENAME_RE = re.compile(
    r"(?:application|form|template|지원서|신청서|동의서|양식|서식|이력서|자기소개서|서약서|checklist)",
    re.IGNORECASE,
)
_PORTAL_THUMB_UUID_RE = re.compile(
    r"/wz/api/board/thumb/\d+/\d{8}/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def _compute_post_detail_signatures(
    post_info: Dict[str, Any], cleaned_body: str = ""
) -> Set[str]:
    """Computes deterministic content, attachment, and CKEditor poster UUID signatures.

    Can be called both on listing items (before `fetch_notice_detail`, using `boardAtchList`
    and `thumbnail` returned by `/wz/api/board/recents`, or full `_cleaned_body` returned by
    NewAra's `/api/articles/`) and on full post details (including `pstCn` inline
    `<img src="/wz/api/board/thumb/...">` UUIDs and `>= 150`-char non-URL prose body hashes
    scoped by normalized attachment filenames when attachments are present).
    Excludes generic reusable blank form templates (`application`, `form`, `지원서`, `동의서`, etc.)
    from `writer_atch:` so multi-course/multi-position job postings sharing a blank form are never conflated.
    """
    sigs: Set[str] = set()
    writer = str(post_info.get("pstWrtrId") or post_info.get("pstWrtrNm") or "").strip().lower()
    atch_names: List[str] = []
    atch_set_items: List[str] = []
    has_substantive_atch = False

    for atch in (post_info.get("boardAtchList") or []):
        if not isinstance(atch, dict):
            continue
        srvr = (atch.get("atchFileSrvrNm") or "").strip()
        if srvr:
            uuid_stem = os.path.splitext(os.path.basename(srvr))[0].strip().lower()
            if len(uuid_stem) >= 8:
                sigs.add(f"srvr:{uuid_stem}")
        fname = _clean_ara_filename(atch.get("atchFileNm") or "").lower()
        if fname:
            atch_names.append(re.sub(r"\s+", " ", fname))
        try:
            fsize = int(
                atch.get("atchFileSize") or atch.get("atchFileSz") or atch.get("fileSize") or 0
            )
        except (ValueError, TypeError):
            fsize = 0
        if fname and fsize > 0:
            atch_set_items.append(f"{fname}:{fsize}")
            if fsize >= 50_000 and not _GENERIC_BLANK_FORM_FILENAME_RE.search(fname):
                has_substantive_atch = True
        if (
            writer
            and fname
            and fsize >= 30_000
            and not _GENERIC_BLANK_FORM_FILENAME_RE.search(fname)
        ):
            sigs.add(f"writer_atch:{writer}:{fname}:{fsize}")

    if has_substantive_atch and atch_set_items:
        sigs.add("atch_set:" + "|".join(sorted(set(atch_set_items))))

    for raw_src in (
        post_info.get("thumbnail") or "",
        post_info.get("pstCn") or "",
        post_info.get("pstCn_en") or "",
    ):
        if raw_src:
            for m_thumb in _PORTAL_THUMB_UUID_RE.finditer(str(raw_src)):
                sigs.add(f"thumb:{m_thumb.group(1).lower()}")

    # Body hashes of the Korean record AND the author-provided English record, so a separate
    # English-only twin post whose text equals this post's English tab is recognized as a duplicate.
    effective_body = cleaned_body or str(post_info.get("_cleaned_body") or "")
    for body_text in (effective_body, str(post_info.get("_cleaned_body_en") or "")):
        if (
            body_text
            and len(body_text) >= 150
            and not body_text.startswith(_PLACEHOLDER_BODY_PREFIXES)
        ):
            prose_only = re.sub(r"\[Link:\s*https?://[^\]]+\]", " ", body_text, flags=re.IGNORECASE)
            prose_only = re.sub(r"https?://\S+", " ", prose_only, flags=re.IGNORECASE)
            prose_only = re.sub(r"\s+", " ", prose_only).strip().lower()
            if len(prose_only) >= 150:
                norm_body = re.sub(r"\s+", " ", body_text).strip().lower()
                if atch_names:
                    norm_body = f"{norm_body}||atch:{'|'.join(sorted(set(atch_names)))}"
                sigs.add("body:" + hashlib.sha256(norm_body.encode("utf-8")).hexdigest())

    return sigs


def _normalize_en_eval_title(title: str) -> Tuple[str, Set[str]]:
    """Normalizes a Gemini English opportunity title and extracts significant content tokens."""
    ct = canonicalize_title(title)
    ct = re.sub(r"[^\w\s]", " ", ct)
    ct = re.sub(r"\s+", " ", ct).strip().lower()
    ct_stripped = _EN_GENERIC_TRAILING_RE.sub("", ct).strip()
    if len(ct_stripped) >= 12:
        ct = ct_stripped
    tokens = {
        tok
        for tok in ct.split()
        if len(tok) >= 3 and not tok.isdigit() and tok not in _EN_TITLE_STOPWORDS
    }
    return ct, tokens


def _is_bilingual_twin_match(
    norm_a: str,
    tokens_a: Set[str],
    writer_a: str,
    deadline_a: str,
    norm_b: str,
    tokens_b: Set[str],
    writer_b: str,
    deadline_b: str,
    sigs_a: Optional[Set[str]] = None,
    sigs_b: Optional[Set[str]] = None,
) -> bool:
    """Returns True if two evaluated opportunities represent the same bilingual twin opportunity.

    Both the exact-English-title match and the >= 70% token-Jaccard match require shared context
    (same writer, same explicit deadline, or a shared attachment/poster/body signature), so two
    different offices posting a generic title such as "Work-Study Student Recruitment" within 14 days
    are never merged or suppressed.
    """
    same_context = bool(
        (writer_a and writer_a == writer_b)
        or (
            deadline_a
            and deadline_a not in ("not stated", "see original notice")
            and deadline_a == deadline_b
        )
        or (sigs_a and sigs_b and (sigs_a & sigs_b))
    )
    if not same_context:
        return False
    if norm_a and norm_b and len(norm_a) >= 12 and norm_a == norm_b:
        return True
    if len(tokens_a) >= 3 and len(tokens_b) >= 3:
        inter = len(tokens_a & tokens_b)
        union = len(tokens_a | tokens_b)
        jaccard = inter / union if union else 0.0
        if inter >= 3 and jaccard >= 0.70:
            return True
    return False


def _mail_deadline_key(value: str) -> Optional[Tuple[str, Optional[str], bool]]:
    """Normalize one explicit cutoff; ambiguous ranges/timezones stay unmatched."""
    if re.search(r"\b(?:utc|gmt|pst|pdt|est|edt|cet|cest|sgt|hkt|ist)\b", value, re.I):
        return None
    dates = set()
    try:
        for year, month, day in re.findall(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b", value):
            dates.add(datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d"))
        months = {name: index for index, name in enumerate(
            ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
        )}
        for month, day, year in re.findall(
            r"\b(jan\w*|feb\w*|mar\w*|apr\w*|may|jun\w*|jul\w*|aug\w*|sep\w*|oct\w*|nov\w*|dec\w*)"
            r"\s+(\d{1,2})(?:st|nd|rd|th)?\s*,?\s+(20\d{2})\b", value, re.I
        ):
            dates.add(datetime(int(year), months[month[:3].lower()], int(day)).strftime("%Y-%m-%d"))
    except ValueError:
        return None
    if len(dates) != 1:
        return None
    times = set()
    for hour, minute, meridiem in re.findall(r"\b(\d{1,2}):(\d{2})\b(?:\s*([ap])\.?m\.?)?", value, re.I):
        if int(hour) > 23 or int(minute) > 59:
            return None
        clock_hour = int(hour)
        if meridiem:
            if not 1 <= clock_hour <= 12:
                return None
            clock_hour = clock_hour % 12 + (12 if meridiem.lower() == "p" else 0)
        times.add(f"{clock_hour:02d}:{minute}")
    if len(times) > 1:
        return None
    rolling = bool(re.search(r"first[\s-]*come[\s,-]*first[\s-]*served", value, re.I))
    return dates.pop(), next(iter(times), None), rolling


def _is_mail_cross_source_twin(
    id_a: str, title_a: str, deadline_a: str, id_b: str, title_b: str, deadline_b: str,
) -> bool:
    """Match mail/board copies using identical title cores and a compatible full date.

    Mail organizer names differ from board writer IDs. Keep the existing board
    matcher intact; this fallback requires a source boundary and stronger title
    identity so a generic job/school title cannot suppress a different call.
    """
    if id_a.startswith("mail:") == id_b.startswith("mail:"):
        return False
    cutoff_a, cutoff_b = _mail_deadline_key(deadline_a), _mail_deadline_key(deadline_b)
    if not cutoff_a or not cutoff_b or cutoff_a[0] != cutoff_b[0] or cutoff_a[2] != cutoff_b[2]:
        return False
    if cutoff_a[1] and cutoff_b[1] and cutoff_a[1] != cutoff_b[1]:
        return False
    descriptors = _EN_TITLE_STOPWORDS | {"competition", "contest", "hackathon", "workshop", "presenters", "teams"}

    def core(title: str) -> Set[str]:
        return {token for token in re.findall(r"\w+", title.lower())
                if (len(token) >= 3 or token in {"ai", "xr", "ar", "vr", "ui", "ux"})
                and not token.isdigit() and token not in descriptors}

    a, b = core(title_a), core(title_b)
    generic = {"work", "study", "research", "internship", "scholarship", "fellowship", "grant",
               "job", "assistant", "summer", "winter", "school", "travel", "team"}
    return a == b and len(a - generic) >= 2


def consolidate_approved_opportunities(
    approved_items: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    extracted_media_metadata: List[Dict[str, Any]],
    seen_titles: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Merges bilingual twin cards (e.g. Korean notice on Board 1020 + English notice on Board 26)
    that were separately evaluated by Gemini and translated into the same English opportunity,
    promotes the richer copy (higher attachment count / primary board) to primary so the
    1-click portal deep-link opens the attachment-bearing post, and suppresses cross-run
    bilingual twins already delivered in a prior day's briefing.
    """
    if not approved_items:
        return approved_items

    current_run_pst_nos: Set[str] = set()
    for p_data, _ in approved_items:
        p_id = str(p_data.get("pstNo") or "")
        if p_id:
            current_run_pst_nos.add(p_id)
        for m_id in (p_data.get("_merged_pst_nos") or []):
            if m_id:
                current_run_pst_nos.add(str(m_id))

    prior_run_delivered: List[Tuple[str, Set[str], str, str, str, str, Set[str]]] = []
    for meta in (seen_titles or {}).values():
        if not isinstance(meta, dict):
            continue
        if meta.get("status") != "evaluated" or meta.get("decision") is not True:
            continue
        prev_pst_no = str(meta.get("pst_no") or "")
        if not prev_pst_no or prev_pst_no in current_run_pst_nos:
            continue
        prev_en_title = str(meta.get("en_title") or "").strip()
        if not prev_en_title:
            continue
        p_norm, p_tokens = _normalize_en_eval_title(prev_en_title)
        p_writer = str(meta.get("writer") or "").strip().lower()
        p_deadline = re.sub(r"\s+", " ", str(meta.get("deadline") or "")).strip().lower()
        p_sigs = {str(x) for x in (meta.get("detail_sigs") or []) if x}
        prior_run_delivered.append(
            (p_norm, p_tokens, p_writer, p_deadline, prev_pst_no, str(meta.get("board_nm") or ""), p_sigs)
        )

    consolidated: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    consolidated_norms: List[Tuple[str, Set[str], str, str, Set[str]]] = []

    for post_data, evaluation in approved_items:
        en_title = str(evaluation.get("title") or post_data.get("pstTtl") or "")
        norm_title, tokens = _normalize_en_eval_title(en_title)
        writer = str(post_data.get("pstWrtrId") or post_data.get("pstWrtrNm") or "").strip().lower()
        deadline = re.sub(r"\s+", " ", str(evaluation.get("deadline") or "")).strip().lower()
        pst_no = str(post_data.get("pstNo") or "")
        sigs = {str(x) for x in (post_data.get("_detail_sigs") or []) if x}

        # 1. Check if this opportunity is a cross-run bilingual twin of an opportunity already delivered on an earlier day
        prior_match: Optional[Tuple[str, str]] = None
        for p_norm, p_tokens, p_writer, p_deadline, prev_pst_no, prev_board_nm, p_sigs in prior_run_delivered:
            if _is_bilingual_twin_match(
                norm_title, tokens, writer, deadline, p_norm, p_tokens, p_writer, p_deadline, sigs, p_sigs
            ) or _is_mail_cross_source_twin(
                pst_no, norm_title, deadline, prev_pst_no, p_norm, p_deadline,
            ):
                prior_match = (prev_pst_no, prev_board_nm)
                break
        if prior_match is not None:
            print(
                f"  🔗 [CROSS-RUN BILINGUAL TWIN SKIPPED] Post #{pst_no} ({post_data.get('boardNm')}) "
                f"matches already-delivered Post #{prior_match[0]} ({prior_match[1]}): {_log_label(post_data, repr(en_title))}"
            )
            continue

        # 2. Check if this opportunity is a same-run bilingual twin of an earlier card in `consolidated`
        matched_idx: Optional[int] = None
        for idx, (prev_norm, prev_tokens, prev_writer, prev_deadline, prev_sigs) in enumerate(consolidated_norms):
            other_post = consolidated[idx][0]
            if (post_data.get("_email_parent") and post_data.get("_email_parent") == other_post.get("_email_parent")
                    and norm_title != prev_norm):
                continue  # Independent calls in one newsletter must stay independent.
            if _is_bilingual_twin_match(
                norm_title, tokens, writer, deadline, prev_norm, prev_tokens, prev_writer, prev_deadline,
                sigs, prev_sigs,
            ) or _is_mail_cross_source_twin(
                pst_no, norm_title, deadline, str(other_post.get("pstNo") or ""), prev_norm, prev_deadline,
            ):
                matched_idx = idx
                break

        if matched_idx is None:
            post_data.setdefault("_merged_pst_nos", [pst_no])
            consolidated.append((post_data, evaluation))
            consolidated_norms.append((norm_title, tokens, writer, deadline, set(sigs)))
        else:
            prim_post, prim_eval = consolidated[matched_idx]
            sec_post, sec_eval = post_data, evaluation
            if select_best_duplicate_candidate_key(sec_post) > select_best_duplicate_candidate_key(prim_post):
                prim_post, prim_eval, sec_post, sec_eval = sec_post, sec_eval, prim_post, prim_eval
                consolidated[matched_idx] = (prim_post, prim_eval)

            prim_pst_no = str(prim_post.get("pstNo") or "")
            sec_pst_no = str(sec_post.get("pstNo") or "")
            print(
                f"  🔗 [BILINGUAL TWIN MERGED] Consolidating Post #{sec_pst_no} ({sec_post.get('boardNm')}) "
                f"into Post #{prim_pst_no} ({prim_post.get('boardNm')}): {_log_label(post_data, repr(en_title))}"
            )
            m_list = prim_post.setdefault("_merged_pst_nos", [prim_pst_no])
            for m_id in [prim_pst_no, sec_pst_no] + list(sec_post.get("_merged_pst_nos") or []):
                if m_id and m_id not in m_list:
                    m_list.append(str(m_id))

            c_boards = prim_post.setdefault("crossposted_boards", [])
            for b in (
                [prim_post.get("boardNm", ""), sec_post.get("boardNm", "")]
                + list(sec_post.get("crossposted_boards") or [])
            ):
                if b and b not in c_boards:
                    c_boards.append(b)

            prim_atch = list(prim_post.get("boardAtchList") or [])
            existing_names = {str(a.get("atchFileNm") or "").strip() for a in prim_atch if isinstance(a, dict)}
            for a in (sec_post.get("boardAtchList") or []):
                if isinstance(a, dict):
                    nm = str(a.get("atchFileNm") or "").strip()
                    if nm and nm not in existing_names:
                        prim_atch.append(a)
                        existing_names.add(nm)
            prim_post["boardAtchList"] = prim_atch
            prim_post["atchFileCnt"] = max(_safe_atch_count(prim_post), len(prim_atch))

            prim_dl = re.sub(r"\s+", " ", str(prim_eval.get("deadline") or "")).strip().lower()
            sec_dl = str(sec_eval.get("deadline") or "").strip()
            if (
                prim_dl in ("", "not stated", "see original notice")
                and sec_dl
                and sec_dl.lower() not in ("not stated", "see original notice")
            ):
                prim_eval["deadline"] = sec_dl

            sec_board = _display_board_name(sec_post.get("boardNm"), sec_post.get("boardNo"))
            for body_key in ("_cleaned_body", "_cleaned_body_en"):
                prim_body = str(prim_post.get(body_key) or "").strip()
                sec_body = str(sec_post.get(body_key) or "").strip()
                if (
                    sec_body
                    and not sec_body.startswith(_PLACEHOLDER_BODY_PREFIXES)
                    and sec_body not in prim_body
                ):
                    if not prim_body or prim_body.startswith(_PLACEHOLDER_BODY_PREFIXES):
                        prim_post[body_key] = sec_body
                    else:
                        prim_post[body_key] = (
                            f"{prim_body}\n\n--- [Additional details from the {sec_board} copy] ---\n{sec_body}"
                        )
            if not prim_post.get("pstTtl_en") and sec_post.get("pstTtl_en"):
                prim_post["pstTtl_en"] = sec_post["pstTtl_en"]
            prim_sigs = set(prim_post.get("_detail_sigs") or []) | set(sec_post.get("_detail_sigs") or [])
            prim_post["_detail_sigs"] = sorted(prim_sigs)
            consolidated_norms[matched_idx] = (
                consolidated_norms[matched_idx][0],
                consolidated_norms[matched_idx][1],
                consolidated_norms[matched_idx][2],
                consolidated_norms[matched_idx][3],
                prim_sigs,
            )

            merged_ids = set(m_list)
            for m_meta in extracted_media_metadata:
                if str(m_meta.get("post_id") or "") in merged_ids:
                    m_meta["post_id"] = prim_pst_no

    return consolidated


_UPDATE_MARKER_RE = re.compile(
    r"(?P<ext>연장|extended|extension)"
    r"|(?P<add>추가\s*모집|추가\s*접수|재모집|additional\s+(?:recruitment|round|call|application))"
    r"|(?P<re>재공고|re-?open(?:ed)?|re-?announce(?:d|ment)?)",
    re.IGNORECASE,
)


def _update_label_for_title(raw_title: str) -> str:
    """Maps deadline-extension / additional-round / re-announcement title markers to an English label."""
    m = _UPDATE_MARKER_RE.search(raw_title or "")
    if not m:
        return ""
    if m.group("ext"):
        return "Deadline extended"
    if m.group("add"):
        return "Additional recruitment round"
    return "Re-announced"


def _srvr_sigs(sigs: Any) -> Set[str]:
    return {str(x) for x in (sigs or []) if str(x).startswith("srvr:")}


def main() -> None:
    run_started = time.monotonic()
    _MODEL_OUTAGE_UNTIL.clear()
    gemini_api_key = os.getenv("GEMINI_API_KEY")

    if not gemini_api_key:
        print("[FATAL] GEMINI_API_KEY environment variable is missing.")
        sys.exit(1)

    now_kst = datetime.now(KST)
    scan_date_str = now_kst.strftime("%b %d, %Y")

    seen_posts, seen_titles = load_seen_state(now_kst)
    board_cutoffs = {source: board_scan_cutoff(source, now_kst) for source in ("portal", "newara")}
    recovering = {
        source: cutoff < now_kst - timedelta(hours=LOOKBACK_HOURS)
        or source in _STATE_META.get("board_scan_incomplete", [])
        for source, cutoff in board_cutoffs.items()
    }

    def cutoff_for_post(post: Dict[str, Any]) -> datetime:
        return board_cutoffs["newara" if is_newara_post(post) else "portal"]

    initial_seen_posts, initial_seen_titles = set(seen_posts), dict(seen_titles)
    initial_pending = dict(_PENDING_RETRIES)
    if email_requested() and not email_enabled():
        print("[WARN] KAIST_EMAIL_ADDRESS is not set; the KAIST email source is disabled for this run.")
    mail_register = EmailRegister(_STATE_META.setdefault("kaist_email", {}), now_kst) if email_enabled() else None

    def email_checkpoint() -> None:
        # Until SMTP succeeds, only checkpoint the email outbox and quota. Board
        # decisions in this run remain uncommitted, so cancellation cannot lose them.
        save_seen_state(initial_seen_posts, initial_seen_titles, now_kst, pending_retry_ids=initial_pending)

    # The 06:43 KST backup cron only skips when today's primary run completed with no pending retries
    run_kind = os.getenv("SCOUT_RUN_KIND", "").strip().lower()
    completed_today, last_completed = _is_today_completed_kst(_STATE_META, now_kst)
    if (run_kind == "backup" and completed_today and not _PENDING_RETRIES
            and not _STATE_META.get("board_scan_incomplete")
            and (mail_register is None or (not mail_register.has_pending() and not mail_register.state.get("last_error")
                 and parse_post_datetime(mail_register.state.get("last_scan_before", "")).date() == now_kst.date()))):
        print(f"[SKIP] Backup run: today's primary run already completed at {last_completed} KST. Nothing to do.")
        return

    print(
        f"[INFO] Running Daily Opportunity Scout (KAIST Portal + KAIST NewAra + KAIST Email) at "
        f"{now_kst.strftime('%Y-%m-%d %H:%M:%S KST')} (run kind: {run_kind or 'manual'})..."
    )
    gemini_client = genai.Client(api_key=gemini_api_key, http_options=_ai_http_options())

    # 1. Authenticate KAIST Portal & KAIST NewAra with independent fault isolation
    session = get_portal_session()
    portal_probe = verify_portal_session(session)
    if portal_probe == "unauthorized":
        print("[ERROR] KAIST Portal authentication failed (authenticated API probe was rejected).")
        send_cookie_expired_alert("KAIST Portal")
    elif portal_probe == "error":
        print("[WARN] KAIST Portal probe failed (network/5xx); continuing — the listing fetch retries on its own.")

    newara_session = get_newara_session()
    newara_probe = verify_newara_session(newara_session)
    if newara_probe == "unauthorized":
        print("[ERROR] KAIST NewAra authentication failed (authenticated API probe was rejected).")
        send_cookie_expired_alert("KAIST NewAra")
    elif newara_probe == "error":
        print("[WARN] KAIST NewAra probe failed (network/5xx); continuing — the listing fetch retries on its own.")

    prior_pending: Dict[str, Dict[str, Any]] = dict(_PENDING_RETRIES)
    pending_window_ids = {
        pid
        for pid, rec in prior_pending.items()
        if not rec.get("reg_dt") or parse_post_datetime(str(rec.get("reg_dt"))) >= board_cutoffs[
            "newara" if str(pid).startswith("ara:") else "portal"
        ]
    }
    for source, cutoff in board_cutoffs.items():
        print(f"[INFO] Scanning {source} notices after {cutoff.strftime('%Y-%m-%d %H:%M:%S KST')}...")

    portal_notices: List[Dict[str, Any]] = []
    portal_fetch_ok = False
    portal_scan_complete = False
    if portal_probe != "unauthorized":
        try:
            portal_notices = fetch_recent_notices(
                session,
                cutoff_dt=board_cutoffs["portal"],
                seen_posts=None if recovering["portal"] else seen_posts,
                pending_retry_ids={pid for pid in pending_window_ids if not str(pid).lower().startswith("ara:")},
                deadline_monotonic=min(run_started + RUN_TIME_BUDGET_SECONDS - 60, time.monotonic() + 120),
            )
            portal_fetch_ok = True
            portal_scan_complete = bool(getattr(portal_notices, "complete", True))
        except PermissionError as e:
            print(f"[ERROR] {e}")
            send_cookie_expired_alert("KAIST Portal")
        except Exception as e:
            print(f"[ERROR] Failed to fetch KAIST Portal notices: {e}")

    newara_notices: List[Dict[str, Any]] = []
    newara_fetch_ok = False
    newara_scan_complete = False
    if newara_probe != "unauthorized":
        try:
            newara_notices = fetch_recent_newara_notices(
                newara_session,
                cutoff_dt=board_cutoffs["newara"],
                seen_posts=None if recovering["newara"] else seen_posts,
                pending_retry_ids={pid for pid in pending_window_ids if str(pid).lower().startswith("ara:")},
                deadline_monotonic=min(run_started + RUN_TIME_BUDGET_SECONDS - 60, time.monotonic() + 120),
            )
            newara_fetch_ok = True
            newara_scan_complete = bool(getattr(newara_notices, "complete", True))
        except PermissionError as e:
            print(f"[ERROR] {e}")
            send_cookie_expired_alert("KAIST NewAra")
        except Exception as e:
            print(f"[ERROR] Failed to fetch KAIST NewAra notices: {e}")

    board_coverage = {"portal": portal_scan_complete, "newara": newara_scan_complete}
    _STATE_META["board_scan_incomplete"] = [source for source, complete in board_coverage.items() if not complete]
    if _STATE_META["board_scan_incomplete"]:
        print(f"[WARN] Incomplete board scans: {', '.join(_STATE_META['board_scan_incomplete'])}; checkpoints retained.")

    mail_client = None
    mail_fetch_ok = mail_register is None
    if mail_register is not None:
        try:
            mail_client = DoorayClient()
            mail_client.login()
            mail_fetch_ok = mail_register.discover(mail_client, email_checkpoint)
            print(f"[EMAIL] Register: {len(mail_register.messages)} messages; scan {'complete' if mail_fetch_ok else 'checkpointed for continuation'}.")
        except Exception as exc:
            mail_register.state["last_error"] = type(exc).__name__
            mail_client = None
            email_checkpoint()
            diagnostic = str(exc) if isinstance(exc, DoorayError) else type(exc).__name__
            print(f"[EMAIL] Source unavailable ({diagnostic}); other sources continue.")

    if (not portal_fetch_ok and not newara_fetch_ok and not (mail_client and mail_fetch_ok)
            and not (mail_register and (mail_register.ready_cards() or mail_register.review_items()))):
        print("[FATAL] All enabled source listings failed. Preserved email checkpoint and pending work.")
        sys.exit(1)

    notices: List[Dict[str, Any]] = portal_notices + newara_notices

    # Persistent pending retries: surface (never silently drop) notices that keep failing,
    # but only for platforms that are reachable in this run.
    unprocessed_items: List[Dict[str, Any]] = []
    expired_pending: Dict[str, Dict[str, Any]] = {}
    for pid, rec in list(prior_pending.items()):
        is_ara_pid = str(pid).lower().startswith("ara:") or str(rec.get("board_no") or "").lower().startswith("ara_")
        if (is_ara_pid and not newara_fetch_ok) or (not is_ara_pid and not portal_fetch_ok):
            continue
        first_seen = parse_post_datetime(str(rec.get("first_seen") or ""))
        age_days = (now_kst - first_seen).total_seconds() / 86400.0
        if int(rec.get("attempts") or 0) >= MAX_PENDING_RETRY_ATTEMPTS or age_days > MAX_PENDING_RETRY_AGE_DAYS:
            print(
                f"[PENDING-EXPIRED] Post #{pid} still failing after {rec.get('attempts')} attempt(s) since "
                f"{rec.get('first_seen')} ({rec.get('reason')}); listing it in the digest instead of retrying."
            )
            unprocessed_items.append({"pst_no": pid, **rec})
            expired_pending[pid] = rec
            prior_pending.pop(pid, None)
            seen_posts.add(pid)

    print(
        f"[INFO] Retrieved {len(portal_notices)} KAIST Portal notices + {len(newara_notices)} KAIST NewAra notices "
        f"({len(notices)} total). Loaded {len(seen_posts)} previous post IDs, {len(seen_titles)} active 14-day title "
        f"fingerprints, and {len(prior_pending)} pending retr{'y' if len(prior_pending) == 1 else 'ies'}."
    )

    # Pass 1: Build cross-board map, propagate deterministic title-level pre-filter rejections
    # (Stages 2 & 3 only — never Stage 1 board-only exclusions) across sibling boards, and
    # backfill canonical titles for already-seen posts without overwriting evaluated entries.
    cross_boards_by_ct: Dict[str, List[str]] = {}
    for n in notices:
        n_pst_no = str(n.get("pstNo"))
        n_bno = n.get("boardNo")
        n_bnm = n.get("boardNm", "")
        n_ttl = n.get("pstTtl", "")
        n_topic_ko = str(n.get("araTopicKo") or "")
        n_writer = str(n.get("pstWrtrId") or n.get("pstWrtrNm") or "").strip()
        n_ct = canonicalize_title(n_ttl)
        n_atch_cnt = _safe_atch_count(n)

        if n_ct and n_bnm:
            boards_list = cross_boards_by_ct.setdefault(n_ct, [])
            if n_bnm not in boards_list:
                boards_list.append(n_bnm)

        ok, rsn = should_process_announcement(n_bno, n_ttl, n_bnm, topic_ko=n_topic_ko)
        if not ok:
            # Only propagate Stage 2 (closed tag) & Stage 3 (deterministic title pattern on an allowed board).
            # Never record Stage 1 (excluded board) in seen_titles so a Tier D cross-post cannot block an allowed board!
            if (
                n_ct
                and not rsn.startswith("Stage 1")
                and seen_titles.get(n_ct, {}).get("status") != "evaluated"
            ):
                seen_titles[n_ct] = {
                    "ts": n.get("regDt", ""),
                    "pst_no": n_pst_no,
                    "board_no": str(n_bno),
                    "board_nm": n_bnm,
                    "writer": n_writer,
                    "status": "prefiltered",
                    "reason": rsn,
                    "atch_cnt": n_atch_cnt,
                }
        elif n_pst_no in seen_posts and n_ct:
            if n_ct not in seen_titles:
                seen_titles[n_ct] = {
                    "ts": n.get("regDt", ""),
                    "pst_no": n_pst_no,
                    "board_no": str(n_bno),
                    "board_nm": n_bnm,
                    "writer": n_writer,
                    "status": "evaluated",
                    "decision": None,
                    "atch_cnt": n_atch_cnt,
                }
            else:
                seen_titles[n_ct].setdefault("atch_cnt", n_atch_cnt)
                if seen_titles[n_ct].get("status") == "evaluated":
                    seen_titles[n_ct].setdefault("decision", None)

    # Pass 2: Unseen notices in each source's catch-up window, plus durable retries of any age.
    candidates: List[Dict[str, Any]] = []
    candidate_ids: Set[str] = set()
    for n in notices:
        pst_no = str(n.get("pstNo"))
        if pst_no in seen_posts or pst_no in candidate_ids:
            continue
        reg_dt = parse_post_datetime(n.get("regDt", ""))
        if reg_dt < cutoff_for_post(n) and pst_no not in prior_pending:
            continue
        candidates.append(n)
        candidate_ids.add(pst_no)
    for pid, rec in prior_pending.items():
        if pid in candidate_ids or pid in seen_posts:
            continue
        is_ara_pid = str(pid).lower().startswith("ara:") or str(rec.get("board_no") or "").lower().startswith("ara_")
        if (is_ara_pid and not newara_fetch_ok) or (not is_ara_pid and not portal_fetch_ok):
            continue
        if not rec.get("board_no") or not rec.get("title"):
            continue  # legacy entry without metadata: wait for it to appear on a listing page
        print(f"[PENDING-RETRY] Re-queuing Post #{pid} (attempt {int(rec.get('attempts') or 0) + 1}, last error: {rec.get('reason')}).")
        candidates.append({
            "_source": "newara" if is_ara_pid else "portal",
            "pstNo": pid,
            "araArticleId": _raw_ara_article_id(pid) if is_ara_pid else "",
            "boardNo": rec.get("board_no"),
            "boardNm": rec.get("board_nm", ""),
            "araTopicKo": rec.get("topic_ko", ""),
            "pstTtl": rec.get("title", ""),
            "regDt": rec.get("reg_dt", ""),
            "pstWrtrId": rec.get("writer", ""),
            "atchFileCnt": int(rec.get("atch_cnt") or 0),
            "araCommentCount": int(rec.get("comment_cnt") or 0),
            "_synthesized_from_pending": True,
        })
        candidate_ids.add(pid)

    # Pass 3: Within any intra-batch duplicate cluster in candidates (matching exact
    # canonical title, 24-hour same-writer cross-board prefix, OR shared listing-level
    # attachment / CKEditor poster UUID signature), place the richest copy (highest
    # atchFileCnt, then primary board, then newest regDt) first and propagate
    # crossposted_boards across the cluster so an attachment-less copy is never evaluated first.
    clusters: List[List[int]] = []
    cand_meta: List[Tuple[str, str, Any, datetime, str, Set[str]]] = [
        (
            canonicalize_title(c.get("pstTtl", "")),
            str(c.get("pstWrtrId") or c.get("pstWrtrNm") or "").strip(),
            c.get("boardNo"),
            parse_post_datetime(c.get("regDt", "")),
            c.get("boardNm", ""),
            _compute_post_detail_signatures(c),
        )
        for c in candidates
    ]
    for idx, (c_ct, c_writer, c_bno, c_dt, _, c_sigs) in enumerate(cand_meta):
        if not c_ct and not c_sigs:
            continue
        matched_cluster: Optional[List[int]] = None
        for cl in clusters:
            for m_idx in cl:
                m_ct, m_writer, m_bno, m_dt, _, m_sigs = cand_meta[m_idx]
                if (
                    (c_ct and c_ct == m_ct)
                    or _is_same_writer_prefix_match(
                        c_ct, c_writer, c_bno, c_dt, m_ct, m_writer, m_bno, m_dt
                    )
                    or bool(c_sigs and m_sigs and (c_sigs & m_sigs))
                ):
                    matched_cluster = cl
                    break
            if matched_cluster is not None:
                break
        if matched_cluster is not None:
            matched_cluster.append(idx)
        else:
            clusters.append([idx])

    for indices in clusters:
        if len(indices) > 1:
            cluster_boards: List[str] = []
            for i in indices:
                bnm = cand_meta[i][4]
                if bnm and bnm not in cluster_boards:
                    cluster_boards.append(bnm)
            for i in indices:
                c_ct = cand_meta[i][0]
                if c_ct:
                    b_list = cross_boards_by_ct.setdefault(c_ct, [])
                    for bnm in cluster_boards:
                        if bnm not in b_list:
                            b_list.append(bnm)
            ranked_copies = sorted(
                (candidates[i] for i in indices),
                key=select_best_duplicate_candidate_key,
                reverse=True,
            )
            for i, best_copy in zip(indices, ranked_copies, strict=True):
                candidates[i] = best_copy

    # Interleave sources so a busy board day cannot consume every model slot
    # before email gets a turn. Email retains its own persistent retry register.
    email_candidates = mail_register.candidates() if mail_register and mail_client else []
    board_candidates = sorted(candidates, key=lambda p: should_process_announcement(
        p.get("boardNo"), p.get("pstTtl", ""), p.get("boardNm", ""), topic_ko=str(p.get("araTopicKo") or "")
    )[0], reverse=True)
    candidates = []
    for idx in range(max(len(board_candidates), len(email_candidates))):
        if idx < len(board_candidates):
            candidates.append(board_candidates[idx])
        if idx < len(email_candidates):
            candidates.append(email_candidates[idx])
    print(f"[INFO] Found {len(candidates)} unanalyzed notices, including {len(email_candidates)} KAIST email messages.")
    candidate_by_id: Dict[str, Dict[str, Any]] = {str(c.get("pstNo")): c for c in candidates}

    # Gemini usage is persisted per Pacific-time quota day, so a backup/manual run on the same quota
    # day starts from the real remaining budget instead of assuming a fresh per-model request budget.
    pt_date = datetime.now(_PACIFIC_TZ).strftime("%Y-%m-%d")
    daily_usage: Dict[str, int] = {
        DECISION_MODEL_NAME: 0,
        **{m["name"]: 0 for m in MODELS_CASCADE},
    }
    usage_meta = _STATE_META.get("gemini_usage") or {}
    if isinstance(usage_meta, dict) and usage_meta.get("pt_date") == pt_date:
        for name, cnt in (usage_meta.get("counts") or {}).items():
            if name in daily_usage:
                try:
                    daily_usage[name] = max(0, int(cnt))
                except (ValueError, TypeError):
                    pass
        print(f"[QUOTA] Resuming Gemini usage for quota day {pt_date} (PT): {daily_usage}")
    daily_exhausted: Set[str] = {
        m["name"] for m in MODELS_CASCADE if daily_usage.get(m["name"], 0) >= m["daily_budget"]
    }
    if daily_usage.get(DECISION_MODEL_NAME, 0) >= int(DECISION_MODEL_CONFIG["daily_budget"]):
        daily_exhausted.add(DECISION_MODEL_NAME)
    last_request_ts: Dict[str, float] = {}
    approved_items: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    extracted_media_metadata: List[Dict[str, Any]] = []
    update_items: List[Dict[str, Any]] = []
    update_keys: Set[str] = set()
    seen_detail_sigs: Dict[str, Dict[str, Any]] = {}
    for meta in seen_titles.values():
        if isinstance(meta, dict) and meta.get("status") == "evaluated":
            meta_sigs = [sig for sig in (meta.get("detail_sigs") or []) if isinstance(sig, str) and sig]
            for sig in meta_sigs:
                seen_detail_sigs[sig] = {
                    "pst_no": str(meta.get("pst_no") or ""),
                    "board_nm": str(meta.get("board_nm") or ""),
                    "decision": meta.get("decision"),
                    "atch_cnt": int(meta.get("atch_cnt") or 0),
                    "en_title": str(meta.get("en_title") or ""),
                    "deadline": str(meta.get("deadline") or ""),
                    "ts": str(meta.get("ts") or ""),
                    "srvr_sigs": _srvr_sigs(meta_sigs),
                    "combined_info": None,
                }
    evaluated_posts_by_pst_no: Dict[str, Dict[str, Any]] = {}
    current_run_evaluated: Set[str] = set()
    pending_next: Dict[str, Dict[str, Any]] = {}
    handled_ids: Set[str] = set()
    restricted_pst_nos: Set[str] = set()
    stats: Dict[str, int] = {
        "prefiltered": 0,
        "dedup_skipped": 0,
        "ai_evaluated": 0,
        "restricted": 0,
        "deferred": 0,
        "deferred_quota": 0,
        "deferred_budget": 0,
    }

    def defer(post: Dict[str, Any], reason: str, count_attempt: bool = True) -> None:
        """Keeps a notice out of seen_posts and persists it as a pending retry (carried across runs)."""
        pid = str(post.get("pstNo"))
        prev_rec = prior_pending.get(pid) or pending_next.get(pid) or {}
        pending_next[pid] = {
            "first_seen": prev_rec.get("first_seen") or _format_kst(now_kst),
            "attempts": int(prev_rec.get("attempts") or 0) + (1 if count_attempt else 0),
            "reason": reason,
            "board_no": str(post.get("boardNo") or prev_rec.get("board_no") or ""),
            "board_nm": str(post.get("boardNm") or prev_rec.get("board_nm") or ""),
            "topic_ko": str(post.get("araTopicKo") or prev_rec.get("topic_ko") or ""),
            "title": str(post.get("pstTtl") or prev_rec.get("title") or ""),
            "reg_dt": str(post.get("regDt") or prev_rec.get("reg_dt") or ""),
            "writer": str(post.get("pstWrtrId") or post.get("pstWrtrNm") or prev_rec.get("writer") or ""),
            "atch_cnt": _safe_atch_count(post),
            "comment_cnt": int(post.get("araCommentCount") or prev_rec.get("comment_cnt") or 0),
        }
        seen_posts.discard(pid)
        stats["deferred"] += 1

    def maybe_record_update(
        post: Dict[str, Any],
        prev_pst_no: str,
        prev_decision: Any,
        prev_en_title: Any,
        prev_deadline: Any,
        prev_ts: Any,
        cur_srvr: Set[str],
        prev_srvr: Set[str],
        prev_srvr_known: bool,
    ) -> None:
        """Turns a deadline-extension / additional-round / re-announcement repost of an opportunity that
        was already delivered on an earlier day into a compact update row (no Gemini quota)."""
        if prev_decision is not True or not prev_pst_no or prev_pst_no in current_run_evaluated:
            return
        raw_title = str(post.get("pstTtl") or "")
        label = _update_label_for_title(raw_title)
        if not label and prev_srvr_known and cur_srvr and cur_srvr.isdisjoint(prev_srvr):
            label = "Reposted with new attachments"
        if not label or prev_pst_no in update_keys:
            return
        update_keys.add(prev_pst_no)
        update_items.append({
            "pst_no": str(post.get("pstNo") or ""),
            "board_no": str(post.get("boardNo") or ""),
            "board_nm": str(post.get("boardNm") or ""),
            "raw_title": raw_title,
            "label": label,
            "dates": _extract_title_dates(raw_title),
            "prev_pst_no": prev_pst_no,
            "prev_en_title": str(prev_en_title or ""),
            "prev_deadline": str(prev_deadline or ""),
            "prev_ts": str(prev_ts or ""),
        })
        print(f"  ⏰ [UPDATE] {label}: repost of previously delivered Post #{prev_pst_no} will be listed as an update row.")

    def merge_into_primary(prim_info: Any, board_nm: str, pst_no: str) -> None:
        if isinstance(prim_info, dict):
            if board_nm:
                c_boards = prim_info.setdefault("crossposted_boards", [])
                if board_nm not in c_boards:
                    c_boards.append(board_nm)
            m_list = prim_info.setdefault("_merged_pst_nos", [str(prim_info.get("pstNo"))])
            if pst_no not in m_list:
                m_list.append(pst_no)
            evaluated_posts_by_pst_no[pst_no] = prim_info

    def process_candidate(post: Dict[str, Any]) -> None:
        if is_email_post(post):
            if all(m["name"] in daily_exhausted for m in MODELS_CASCADE):
                mail_register.defer(post["pstNo"], "ai_quota", count_attempt=False)
                stats["deferred_quota"] += 1
                return
            if _all_models_unavailable(daily_exhausted):
                mail_register.defer(post["pstNo"], "ai_temporarily_unavailable", count_attempt=False)
                return
            before_usage = sum(daily_usage.values())
            mail_register.process(
                post, mail_client, clean_html_for_ai, download_media_and_attachments,
                lambda notice, media: evaluate_notice(
                    client=gemini_client, notice_info=notice, media_files=media,
                    daily_usage=daily_usage, daily_exhausted=daily_exhausted,
                    last_request_ts=last_request_ts,
                    deadline_monotonic=run_started + RUN_TIME_BUDGET_SECONDS,
                ),
            )
            stats["ai_evaluated"] += int(sum(daily_usage.values()) > before_usage)
            _STATE_META["gemini_usage"] = {"pt_date": pt_date, "counts": dict(daily_usage)}
            email_checkpoint()
            return
        pst_no = str(post.get("pstNo"))
        board_no = post.get("boardNo")
        board_nm = post.get("boardNm", "")
        raw_title = post.get("pstTtl", "")
        topic_ko = str(post.get("araTopicKo") or "")
        reg_dt_str = str(post.get("regDt", ""))
        writer = str(post.get("pstWrtrId") or post.get("pstWrtrNm") or "").strip()
        ct = canonicalize_title(raw_title)
        cur_atch_cnt = _safe_atch_count(post)
        is_ara = is_newara_post(post)

        print(f"\n[EVALUATING] Post {pst_no} [Board {board_no}: {board_nm}]: {raw_title}")

        # 3-Stage Deterministic Pre-Filter (Board Whitelist + Global Closed Tags + Board-Specific Exclusions)
        should_process, filter_reason = should_process_announcement(
            board_no, raw_title, board_nm, topic_ko=topic_ko
        )
        if not should_process:
            print(f"  ⚡ [PRE-FILTER REJECTED] {filter_reason} — skipped locally (0 API calls, 0s sleep).")
            stats["prefiltered"] += 1
            seen_posts.add(pst_no)
            if not filter_reason.startswith("Stage 1"):
                pf_record = {
                    "ts": reg_dt_str,
                    "pst_no": pst_no,
                    "board_no": str(board_no),
                    "board_nm": board_nm,
                    "writer": writer,
                    "status": "prefiltered",
                    "reason": filter_reason,
                    "atch_cnt": cur_atch_cnt,
                }
                if ct and seen_titles.get(ct, {}).get("status") != "evaluated":
                    seen_titles[ct] = dict(pf_record)
                if filter_reason.startswith("Stage 2"):
                    stripped_ct = canonicalize_title(strip_stage2_closed_markers(raw_title))
                    if (
                        stripped_ct
                        and len(stripped_ct) >= 10
                        and stripped_ct != ct
                        and seen_titles.get(stripped_ct, {}).get("status") != "evaluated"
                    ):
                        seen_titles[stripped_ct] = dict(pf_record)
            return

        listing_sigs = _compute_post_detail_signatures(post)
        cur_srvr = _srvr_sigs(listing_sigs)

        # Stage 4: Cross-Board & 14-Day [재안내] Repost Deduplication (Title + Pre-Detail Listing Signatures)
        matched_ct, prev = find_matching_seen_title(ct, writer, board_no, reg_dt_str, seen_titles)
        if matched_ct and prev:
            prev_reason = str(prev.get("reason", ""))
            is_stage2_reopened = bool(
                prev_reason.startswith("Stage 2")
                and (
                    _update_label_for_title(raw_title)
                    or (
                        parse_post_datetime(reg_dt_str) > datetime.min.replace(tzinfo=KST)
                        and parse_post_datetime(str(prev.get("ts") or "")) > datetime.min.replace(tzinfo=KST)
                        and parse_post_datetime(reg_dt_str)
                        > parse_post_datetime(str(prev.get("ts") or "")) + timedelta(hours=2)
                    )
                )
            )
            if (
                prev.get("status") == "prefiltered"
                and prev.get("pst_no") != pst_no
                and not prev_reason.startswith("Stage 1")
                and not is_stage2_reopened
            ):
                print(
                    f"  ⚡ [CROSS-BOARD PRE-FILTER REJECTED] Sibling Post #{prev.get('pst_no')} "
                    f"on Board {prev.get('board_no')} ({prev.get('board_nm')}) matched: "
                    f"{prev_reason} — skipped locally (0 API calls, 0s sleep)."
                )
                stats["prefiltered"] += 1
                seen_posts.add(pst_no)
                return
            if prev.get("status") == "evaluated" and prev.get("pst_no") != pst_no:
                prev_decision = prev.get("decision")
                prev_atch_cnt = int(prev.get("atch_cnt") or 0)
                prev_sig_list = prev.get("detail_sigs") or []
                prev_srvr = _srvr_sigs(prev_sig_list)
                prev_srvr_known = bool(prev_srvr) or (prev_atch_cnt == 0 and bool(prev_sig_list))
                has_new_atch_set = bool(prev_srvr_known and cur_srvr and (cur_srvr - prev_srvr))
                if prev_decision is not True and (cur_atch_cnt > prev_atch_cnt or has_new_atch_set):
                    print(
                        f"  🔍 [RE-EVALUATING RICHER REPOST] Previous Post #{prev.get('pst_no')} had "
                        f"decision={prev_decision} with {prev_atch_cnt} attachment(s); this copy has "
                        f"{cur_atch_cnt} attachment(s){' including a new attachment set' if has_new_atch_set else ''}."
                    )
                else:
                    maybe_record_update(
                        post,
                        str(prev.get("pst_no") or ""),
                        prev_decision,
                        prev.get("en_title"),
                        prev.get("deadline"),
                        prev.get("ts"),
                        cur_srvr,
                        prev_srvr,
                        prev_srvr_known,
                    )
                    merge_into_primary(evaluated_posts_by_pst_no.get(str(prev.get("pst_no") or "")), board_nm, pst_no)
                    print(
                        f"  🔁 [DEDUP SKIPPED] Cross-board duplicate / repost of Post #{prev.get('pst_no')} "
                        f"[Board {prev.get('board_no')}: {prev.get('board_nm')}, {prev.get('ts')}] "
                        f"— skipped locally (0 API calls, 0s sleep)."
                    )
                    stats["dedup_skipped"] += 1
                    seen_posts.add(pst_no)
                    if ct and ct not in seen_titles:
                        seen_titles[ct] = {
                            "ts": reg_dt_str,
                            "pst_no": pst_no,
                            "board_no": str(board_no),
                            "board_nm": board_nm,
                            "writer": writer,
                            "status": "evaluated",
                            "decision": prev_decision,
                            "atch_cnt": max(prev_atch_cnt, cur_atch_cnt),
                            "en_title": str(prev.get("en_title") or ""),
                            "deadline": str(prev.get("deadline") or ""),
                            "detail_sigs": sorted(set(prev_sig_list) | listing_sigs),
                        }
                    return

        matched_listing_sig: Optional[Dict[str, Any]] = None
        for l_sig in listing_sigs:
            if l_sig in seen_detail_sigs and seen_detail_sigs[l_sig].get("pst_no") != pst_no:
                matched_listing_sig = seen_detail_sigs[l_sig]
                break
        if matched_listing_sig is not None:
            l_prev_decision = matched_listing_sig.get("decision")
            l_prev_atch_cnt = int(matched_listing_sig.get("atch_cnt") or 0)
            if l_prev_decision is not True and cur_atch_cnt > l_prev_atch_cnt:
                print(
                    f"  🔍 [RE-EVALUATING RICHER REPOST (LISTING SIGNATURE)] Previous Post #{matched_listing_sig.get('pst_no')} "
                    f"had {l_prev_atch_cnt} attachment(s), but this copy has {cur_atch_cnt} attachment(s)."
                )
            else:
                l_srvr = set(matched_listing_sig.get("srvr_sigs") or set())
                maybe_record_update(
                    post,
                    str(matched_listing_sig.get("pst_no") or ""),
                    l_prev_decision,
                    matched_listing_sig.get("en_title"),
                    matched_listing_sig.get("deadline"),
                    matched_listing_sig.get("ts"),
                    cur_srvr,
                    l_srvr,
                    bool(l_srvr),
                )
                merge_into_primary(
                    matched_listing_sig.get("combined_info")
                    or evaluated_posts_by_pst_no.get(str(matched_listing_sig.get("pst_no") or "")),
                    board_nm,
                    pst_no,
                )
                print(
                    f"  🔁 [LISTING SIGNATURE DEDUP SKIPPED] Shares attachment/poster signature with "
                    f"Post #{matched_listing_sig.get('pst_no')} ({matched_listing_sig.get('board_nm')}) "
                    f"— skipped before detail fetch (0 HTTP calls, 0 API calls, 0s sleep)."
                )
                stats["dedup_skipped"] += 1
                seen_posts.add(pst_no)
                if ct and ct not in seen_titles:
                    seen_titles[ct] = {
                        "ts": reg_dt_str,
                        "pst_no": pst_no,
                        "board_no": str(board_no),
                        "board_nm": board_nm,
                        "writer": writer,
                        "status": "evaluated",
                        "decision": bool(l_prev_decision),
                        "atch_cnt": max(l_prev_atch_cnt, cur_atch_cnt),
                        "en_title": str(matched_listing_sig.get("en_title") or ""),
                        "deadline": str(matched_listing_sig.get("deadline") or ""),
                        "detail_sigs": sorted(listing_sigs),
                    }
                return

        # Once every model is out of daily quota, defer the rest without any detail/media download
        if all(m["name"] in daily_exhausted for m in MODELS_CASCADE):
            print("  ⏸️ [DEFERRED] Every Gemini model is out of daily quota; deferring to the next run (no fetch).")
            defer(post, "Gemini daily quota exhausted", count_attempt=False)
            stats["deferred_quota"] += 1
            return

        if _all_models_unavailable(daily_exhausted):
            defer(post, "AI models temporarily unavailable", count_attempt=False)
            return

        if is_ara:
            detail = fetch_newara_article_detail(newara_session, post)
            if detail.get("_closed_by_author_comment"):
                closed_rsn = str(detail.get("_closed_reason") or "Stage 2b (Ara author comment closed)")
                print(
                    f"  ⚡ [PRE-FILTER REJECTED (AUTHOR COMMENT)] {closed_rsn} "
                    f"— skipped locally (0 Gemini calls, 0s sleep)."
                )
                stats["prefiltered"] += 1
                seen_posts.add(pst_no)
                if (
                    ct
                    and seen_titles.get(ct, {}).get("status") != "evaluated"
                ):
                    seen_titles[ct] = {
                        "ts": reg_dt_str,
                        "pst_no": pst_no,
                        "board_no": str(board_no),
                        "board_nm": board_nm,
                        "writer": writer,
                        "status": "prefiltered",
                        "reason": closed_rsn,
                        "atch_cnt": cur_atch_cnt,
                    }
                return
        else:
            detail = fetch_notice_detail(session, board_no, pst_no)

        if detail.get("_access_denied"):
            print("  🔒 [RESTRICTED] Post is denied/deleted for student accounts (session is healthy); skipping.")
            stats["restricted"] += 1
            restricted_pst_nos.add(pst_no)
            seen_posts.add(pst_no)
            return
        if not detail:
            print(f"  [WARN] Detail fetch failed for Post #{pst_no}; deferring to a later run without marking as seen.")
            defer(post, "detail fetch failed")
            return

        combined_info = {
            **post,
            **detail,
            "crossposted_boards": list(cross_boards_by_ct.get(ct, [])),
        }
        combined_info.pop("_synthesized_from_pending", None)
        cleaned_body = combined_info.get("_cleaned_body") or clean_html_for_ai(
            combined_info.get("pstCn", ""),
            base_url=NEWARA_BASE if is_ara else PORTAL_BASE,
        )
        combined_info["_cleaned_body"] = cleaned_body
        if combined_info.get("_cleaned_body_en") or combined_info.get("pstTtl_en"):
            print(
                f"  🌐 [EN] Author-provided English version attached "
                f"(title: {'yes' if combined_info.get('pstTtl_en') else 'no'}, "
                f"body: {len(str(combined_info.get('_cleaned_body_en') or ''))} chars)."
            )
        cur_detail_atch_cnt = _safe_atch_count(combined_info)

        # Stage 4b: Post-detail attachment-UUID & body-hash deduplication (catches renamed/bilingual cross-posts)
        detail_sigs = _compute_post_detail_signatures(combined_info, cleaned_body)
        matched_sig_entry: Optional[Dict[str, Any]] = None
        for sig in detail_sigs:
            if sig in seen_detail_sigs and seen_detail_sigs[sig].get("pst_no") != pst_no:
                matched_sig_entry = seen_detail_sigs[sig]
                break

        if matched_sig_entry is not None:
            sig_prev_decision = matched_sig_entry.get("decision")
            sig_prev_atch_cnt = int(matched_sig_entry.get("atch_cnt") or 0)
            if sig_prev_decision is not True and cur_detail_atch_cnt > sig_prev_atch_cnt:
                print(
                    f"  🔍 [RE-EVALUATING RICHER REPOST (SIGNATURE)] Previous Post #{matched_sig_entry.get('pst_no')} "
                    f"had {sig_prev_atch_cnt} attachment(s), but this copy has {cur_detail_atch_cnt} attachment(s)."
                )
            else:
                s_srvr = set(matched_sig_entry.get("srvr_sigs") or set())
                maybe_record_update(
                    post,
                    str(matched_sig_entry.get("pst_no") or ""),
                    sig_prev_decision,
                    matched_sig_entry.get("en_title"),
                    matched_sig_entry.get("deadline"),
                    matched_sig_entry.get("ts"),
                    _srvr_sigs(detail_sigs),
                    s_srvr,
                    bool(s_srvr),
                )
                merge_into_primary(
                    matched_sig_entry.get("combined_info")
                    or evaluated_posts_by_pst_no.get(str(matched_sig_entry.get("pst_no") or "")),
                    board_nm,
                    pst_no,
                )
                print(
                    f"  🔁 [POST-DETAIL DEDUP SKIPPED] Shares identical attachment/body signature with "
                    f"Post #{matched_sig_entry.get('pst_no')} ({matched_sig_entry.get('board_nm')}) "
                    f"— skipped locally (0 API calls, 0s sleep)."
                )
                stats["dedup_skipped"] += 1
                seen_posts.add(pst_no)
                if ct:
                    seen_titles[ct] = {
                        "ts": reg_dt_str,
                        "pst_no": pst_no,
                        "board_no": str(board_no),
                        "board_nm": board_nm,
                        "writer": writer,
                        "status": "evaluated",
                        "decision": bool(sig_prev_decision),
                        "atch_cnt": max(sig_prev_atch_cnt, cur_detail_atch_cnt),
                        "en_title": str(matched_sig_entry.get("en_title") or ""),
                        "deadline": str(matched_sig_entry.get("deadline") or ""),
                        "detail_sigs": sorted(detail_sigs),
                    }
                return

        # Download attached posters, PDFs, and Office docs (<= 15 MB) for multimodal Gemini analysis
        dl_session = newara_session if is_ara else session
        media_files = download_media_and_attachments(dl_session, combined_info)
        try:
            # Evaluate 1-by-1 via Stage 1 (gemini-decision-1) + Stage 2 Flash cascade (3.8 -> 3.6 -> 3.5-lite)
            evaluation = evaluate_notice(
                client=gemini_client,
                notice_info=combined_info,
                media_files=media_files,
                daily_usage=daily_usage,
                daily_exhausted=daily_exhausted,
                last_request_ts=last_request_ts,
                deadline_monotonic=run_started + RUN_TIME_BUDGET_SECONDS,
            )
            if evaluation.get("_deferred"):
                defer_reason = str(evaluation.get("_defer_reason") or "deferred")
                if defer_reason == "quota":
                    stats["deferred_quota"] += 1
                    defer(post, "Gemini daily quota exhausted", count_attempt=False)
                elif defer_reason == "time_budget":
                    stats["deferred_budget"] += 1
                    defer(post, "Gemini processing time budget reached", count_attempt=False)
                else:
                    defer(post, f"Gemini {defer_reason.replace('_', ' ')}")
                return

            stats["ai_evaluated"] += 1
            current_run_evaluated.add(pst_no)
            decision = bool(evaluation.get("decision", False))
            en_eval_title = str(evaluation.get("title") or "")
            en_eval_deadline = str(evaluation.get("deadline") or "")
            combined_info["_detail_sigs"] = sorted(detail_sigs)
            evaluated_posts_by_pst_no[pst_no] = combined_info

            for sig in detail_sigs:
                seen_detail_sigs[sig] = {
                    "pst_no": pst_no,
                    "board_nm": board_nm,
                    "decision": decision,
                    "atch_cnt": cur_detail_atch_cnt,
                    "en_title": en_eval_title,
                    "deadline": en_eval_deadline,
                    "ts": reg_dt_str,
                    "srvr_sigs": _srvr_sigs(detail_sigs),
                    "combined_info": combined_info,
                }
            seen_posts.add(pst_no)
            if ct:
                seen_titles[ct] = {
                    "ts": reg_dt_str,
                    "pst_no": pst_no,
                    "board_no": str(board_no),
                    "board_nm": board_nm,
                    "writer": writer,
                    "status": "evaluated",
                    "decision": decision,
                    "atch_cnt": cur_detail_atch_cnt,
                    "en_title": en_eval_title,
                    "deadline": en_eval_deadline,
                    "detail_sigs": sorted(detail_sigs),
                }

            if decision:
                print(f"  👉 [APPROVED] Opportunity detected: {evaluation.get('title')}")
                # Retain only lightweight extracted Office text metadata for the email;
                # discard raw binary `bytes` immediately since files are not attached to the email.
                for m in media_files:
                    if m.get("extracted_text"):
                        extracted_media_metadata.append({
                            "post_id": m.get("post_id"),
                            "filename": m.get("filename"),
                            "extracted_text": m.get("extracted_text"),
                        })
                approved_items.append((combined_info, evaluation))
            else:
                print(f"  ❌ [REJECTED] Reason: {evaluation.get('rejection_reason')}")
        finally:
            media_files.clear()

    # Isolate every candidate so one unexpected crash defers that notice instead of losing the run
    loop_interrupt: Optional[BaseException] = None
    try:
        for post in candidates:
            pid = str(post.get("pstNo"))
            if time.monotonic() - run_started > RUN_TIME_BUDGET_SECONDS:
                print(f"\n[TIME-BUDGET] Run budget ({RUN_TIME_BUDGET_SECONDS}s) reached; deferring Post #{pid} to the next run.")
                if is_email_post(post):
                    mail_register.defer(pid, "time_budget", count_attempt=False)
                else:
                    defer(post, "run time budget reached", count_attempt=False)
                stats["deferred_budget"] += 1
                handled_ids.add(pid)
                continue
            try:
                process_candidate(post)
            except Exception as e:
                print(f"  [ERROR] Unexpected failure while processing Post #{pid}: {e.__class__.__name__}: {e}")
                traceback.print_exc()
                approved_items[:] = [(p, ev) for p, ev in approved_items if str(p.get("pstNo")) != pid]
                if is_email_post(post):
                    mail_register.defer(pid, "processing_error")
                else:
                    defer(post, f"unexpected error: {e.__class__.__name__}")
            handled_ids.add(pid)
    except BaseException as e:  # KeyboardInterrupt / runner cancellation: still deliver collected results
        loop_interrupt = e
        print(f"\n[ERROR] Run interrupted ({e.__class__.__name__}); delivering collected results and saving state...")

    # Candidates never reached (interrupt) are deferred, never silently marked as seen
    for post in candidates:
        pid = str(post.get("pstNo"))
        if pid not in handled_ids and pid not in pending_next:
            if is_email_post(post):
                continue  # Already queued durably in the independent email register.
            seen_posts.discard(pid)
            defer(post, "run interrupted", count_attempt=False)
    # Carry forward pending retries this run did not touch (e.g. legacy entries or unreachable platform)
    for pid, rec in prior_pending.items():
        if pid not in pending_next and pid not in seen_posts and pid not in handled_ids:
            pending_next[pid] = rec

    if mail_register:
        approved_items.extend(mail_register.ready_cards())
        unprocessed_items.extend(mail_register.review_items())

    # Consolidate same-run bilingual twin cards and filter cross-run bilingual twins already delivered
    if approved_items:
        try:
            approved_items = consolidate_approved_opportunities(
                approved_items,
                extracted_media_metadata,
                seen_titles=seen_titles,
            )
        except Exception as e:
            print(f"[WARN] Bilingual consolidation failed ({e.__class__.__name__}: {e}); sending unconsolidated cards.")
            traceback.print_exc()

    # Dispatch Consolidated Briefing Email
    deferred_for_later = len(pending_next) + (
        sum(record.get("status") == "pending" for record in mail_register.messages.values()) if mail_register else 0
    )
    email_dispatched_ok = True
    if approved_items or update_items or unprocessed_items:
        print(
            f"\n[DISPATCH] Sending consolidated briefing with {len(approved_items)} opportunities, "
            f"{len(update_items)} update(s), and {len(unprocessed_items)} unprocessed notice(s) to "
            f"{len(get_digest_recipients())} recipient(s)..."
        )
        try:
            email_dispatched_ok = send_daily_digest_email(
                approved_items,
                extracted_media_metadata,
                scan_date_str,
                update_items=update_items,
                unprocessed_items=unprocessed_items,
                deferred_count=deferred_for_later,
            )
        except Exception as e:
            print(f"[ERROR] Failed to build/send the digest ({e.__class__.__name__}: {e}).")
            traceback.print_exc()
            email_dispatched_ok = False
    else:
        print("\n[INFO] No new opportunities found. Zero emails sent (keeping inbox clean).")

    # Merge seen_posts with current_cycle_ids so Page-1 early-stopping never evicts
    # valid 24-48h post IDs that were on Page 2+ (save_seen_state caps at top 1,000 IDs per platform),
    # excluding any deferred posts so they are retried on the next run.
    current_cycle_ids = {
        str(n.get("pstNo"))
        for n in notices
        if parse_post_datetime(n.get("regDt", "")) >= cutoff_for_post(n)
    } - set(pending_next)
    updated_seen_ids = (seen_posts | current_cycle_ids) - set(pending_next)
    _STATE_META["gemini_usage"] = {"pt_date": pt_date, "counts": dict(daily_usage)}

    if not email_dispatched_ok:
        # Never mark unsent opportunities (or their merged twin IDs / update rows) as seen if SMTP failed!
        unsent_pst_nos: Set[str] = set()
        for p, _ in approved_items:
            unsent_pst_nos.add(str(p.get("pstNo")))
            for m_id in (p.get("_merged_pst_nos") or []):
                unsent_pst_nos.add(str(m_id))
        for upd in update_items:
            unsent_pst_nos.add(str(upd.get("pst_no")))
        unsent_cts = {canonicalize_title(p.get("pstTtl", "")) for p, _ in approved_items}
        updated_seen_ids -= unsent_pst_nos
        for u_ct, meta in list(seen_titles.items()):
            if u_ct in unsent_cts or str(meta.get("pst_no") or "") in unsent_pst_nos:
                seen_titles.pop(u_ct, None)
        for u_id in unsent_pst_nos:
            if u_id.startswith("mail:"):
                continue  # Cached approved email cards remain ready; no repeat AI request.
            src_post = candidate_by_id.get(u_id) or evaluated_posts_by_pst_no.get(u_id) or {"pstNo": u_id}
            defer(src_post, "digest email failed to send", count_attempt=False)
        for pid, rec in expired_pending.items():
            pending_next[pid] = rec  # surface them again next time
            updated_seen_ids.discard(pid)
        save_seen_state(updated_seen_ids, seen_titles, now_kst, pending_retry_ids=pending_next)
        print(
            f"[FATAL] Briefing email failed to send. Preserved {len(unsent_pst_nos)} notice(s) "
            f"as pending retries so the next run automatically re-evaluates and delivers them."
        )
        sys.exit(1)

    if mail_register:
        # Only approved public facts enter shared title state, after successful
        # dispatch. Raw subjects, recipients and private/rejected bodies never do.
        for email_post, email_eval in mail_register.ready_cards():
            ct = canonicalize_title(email_eval["title"])
            seen_titles[ct] = {
                "ts": email_post["regDt"], "pst_no": email_post["pstNo"], "board_no": "email",
                "board_nm": "KAIST Email", "writer": email_post["pstWrtrId"],
                "status": "evaluated", "decision": True, "atch_cnt": 0,
                "en_title": email_eval["title"], "deadline": email_eval["deadline"], "detail_sigs": [],
            }
        mail_register.delivery_succeeded()
        mail_outcomes = Counter(record.get("status") for record in mail_register.messages.values())
        print("[EMAIL] Outcomes: " + ", ".join(
            f"{status}={mail_outcomes[status]}"
            for status in ("delivered", "ignored", "pending", "ready", "needs_review")
        ) + ".")
    if loop_interrupt is None:
        watermarks = _STATE_META.setdefault("board_scan_watermarks", {})
        for source, complete in board_coverage.items():
            if complete:
                watermarks[source] = _format_kst(now_kst)
    if loop_interrupt is None and portal_scan_complete and newara_scan_complete and mail_fetch_ok:
        _STATE_META["last_completed_run_kst"] = _format_kst(datetime.now(KST))
    save_seen_state(updated_seen_ids, seen_titles, now_kst, pending_retry_ids=pending_next)
    saved_portal_cnt = min(
        sum(1 for x in updated_seen_ids if not str(x).lower().startswith("ara:")),
        MAX_SAVED_POST_IDS,
    )
    saved_ara_cnt = min(
        sum(1 for x in updated_seen_ids if str(x).lower().startswith("ara:")),
        MAX_SAVED_ARA_POST_IDS,
    )
    print(
        f"[DONE] Daily Scout complete: {len(candidates)} candidates "
        f"({stats['prefiltered']} pre-filtered locally, "
        f"{stats['dedup_skipped']} cross-board/repost duplicates skipped, "
        f"{stats['ai_evaluated']} AI-evaluated, {stats['restricted']} restricted, "
        f"{len(pending_next)} board pending retr{'y' if len(pending_next) == 1 else 'ies'}, "
        f"{mail_outcomes['pending'] if mail_register else 0} email pending "
        f"[{stats['deferred_quota']} quota, {stats['deferred_budget']} time budget], "
        f"{len(approved_items)} opportunities approved, {len(update_items)} update(s)). "
        f"Gemini usage today (PT {pt_date}): {daily_usage}. "
        f"Saved {saved_portal_cnt} Portal IDs + {saved_ara_cnt} NewAra IDs and {len(seen_titles)} title fingerprints."
    )
    if loop_interrupt is not None and not isinstance(loop_interrupt, Exception):
        raise loop_interrupt


if __name__ == "__main__":
    main()
