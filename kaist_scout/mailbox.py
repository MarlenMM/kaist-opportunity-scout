"""Incremental, read-only KAIST Dooray ingestion. No unread flags or mailbox writes.

The only POSTs are KAIST sign-in. All mailbox operations are GET requests. The
register stores IDs/checkpoints and approved digest cards, never raw mail bodies.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import functools
import hashlib
import html
from html.parser import HTMLParser
import os
import re
import time
from typing import Any, Callable
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import requests

from . import sessions, settings

MAIL_BASE = "https://kaist.gov-dooray.com"
UTC = timezone.utc
REGISTER_VERSION = 1
FILTER_VERSION = 2
PAGE_SIZE = 100
OVERLAP_HOURS = 48
REGISTER_RETENTION_DAYS = 180
MAX_PROCESSING_FAILURES = 5


def email_requested() -> bool:
    """`KAIST_EMAIL_ENABLED` (default true) has not switched the email source off."""
    return os.getenv("KAIST_EMAIL_ENABLED", "true").strip().lower() not in {
        "false",
        "0",
        "no",
    }


def email_enabled() -> bool:
    """The email source runs when it is requested and a mailbox address is configured."""
    return email_requested() and bool(settings.mailbox_address())


def is_email_post(post: dict[str, Any]) -> bool:
    return post.get("_source") == "email" or str(
        post.get("pstNo") or post.get("pst_no") or ""
    ).startswith("mail:")


def message_id(value: Any) -> str:
    raw = str(value or "").removeprefix("mail:").split(":", 1)[0]
    if not re.fullmatch(r"\d{1,32}", raw):
        raise ValueError("Invalid Dooray message ID")
    return raw


def mail_url(value: Any) -> str:
    return f"{MAIL_BASE}/mail/all/{message_id(value)}"


def _dt(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Dooray timestamp has no timezone")
    return parsed.astimezone(UTC)


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


class DoorayError(RuntimeError):
    """A deliberately content-free error, safe to persist or write to Actions logs."""


class _SAMLForm(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []
        self.current: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        data = dict(attrs)
        if tag == "form":
            self.current = {"action": data.get("action") or "", "fields": {}}
            self.forms.append(self.current)
        if tag == "input" and self.current is not None and data.get("name"):
            self.current["fields"][data["name"]] = data.get("value") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.current = None


def _finish_saml(session: requests.Session, response: Any) -> None:
    for _ in range(4):
        forms = _SAMLForm()
        forms.feed(response.text)
        form = next((f for f in forms.forms if "SAMLResponse" in f["fields"]), None)
        if form is None:
            return
        target = urljoin(response.url, form["action"])
        parsed = urlsplit(target)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "kaist.gov-dooray.com"
            or parsed.path != "/idp/login/saml/process"
        ):
            raise DoorayError("Unexpected KAIST mail SAML destination")
        response = session.post(target, data=form["fields"], timeout=25)
        response.raise_for_status()
    raise DoorayError("KAIST mail SAML redirect limit")


class DoorayClient:
    """Small adapter for the observed Dooray web-client contract (not a public API)."""

    def __init__(
        self,
        session: requests.Session | None = None,
    ) -> None:
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (compatible; KAIST-Opportunity-Scout/1.0)",
                "Accept": "*/*",
            }
        )
        self.reauthenticated = False

    def login(self) -> None:
        """Sign in with the SSO login provider (independent SAML session) or `DOORAY_COOKIE`.

        The provider shares credentials with the board collectors but never their cookies:
        Dooray rejects a session that reuses Portal SSO cookies.
        """
        try:
            if not sessions.automated_login_available():
                cookie = os.getenv("DOORAY_COOKIE", "").strip()
                if not cookie:
                    raise DoorayError(
                        "KAIST mail needs an SSO login provider or the DOORAY_COOKIE secret"
                    )
                sessions.apply_cookie_header(
                    self.session, cookie, domain="kaist.gov-dooray.com"
                )
                self.verify_identity()
                return
            response = self.session.get("https://mail.kaist.ac.kr", timeout=25)
            response.raise_for_status()
            forms = _SAMLForm()
            forms.feed(response.text)
            if (
                not any("SAMLResponse" in f["fields"] for f in forms.forms)
                and urlsplit(response.url).hostname == "sso.kaist.ac.kr"
            ):
                response = sessions.authenticate_dooray(self.session)
            _finish_saml(self.session, response)
            self.verify_identity()
        except DoorayError:
            raise
        except Exception as exc:
            # Request exceptions can contain SAML/cookie URLs. Never propagate their text.
            raise DoorayError(
                f"KAIST mail sign-in failed ({type(exc).__name__})"
            ) from None

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if method != "GET" or not (
            path in {"/v2/wapi/members/me", "/v2/wapi/mails"}
            or re.fullmatch(r"/v2/wapi/mails/\d{1,32}", path)
        ):
            raise DoorayError("Only read-only Dooray operations are allowed")
        for attempt in range(3):
            try:
                response = self.session.request(
                    method,
                    MAIL_BASE + path,
                    timeout=25,
                    allow_redirects=False,
                    **kwargs,
                )
                if response.status_code in {401, 403, 302, 303}:
                    if not self.reauthenticated:
                        self.reauthenticated = True
                        self.login()
                        continue
                    raise DoorayError("KAIST mail session rejected")
                if response.status_code == 404:
                    raise DoorayError("KAIST mail message unavailable (404)")
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        try:
                            delay = min(
                                10,
                                max(1, int(response.headers.get("Retry-After", "2"))),
                            )
                        except ValueError:
                            delay = 2
                        time.sleep(delay)
                        continue
                if response.status_code != 200:
                    raise DoorayError(f"KAIST mail HTTP {response.status_code}")
                payload = response.json()
                if (
                    not isinstance(payload, dict)
                    or payload.get("header", {}).get("isSuccessful") is not True
                    or not isinstance(payload.get("result"), dict)
                ):
                    raise DoorayError(
                        "KAIST mail API contract changed or session expired"
                    )
                return payload["result"]
            except (requests.RequestException, ValueError) as exc:
                if attempt == 2:
                    raise DoorayError(
                        f"KAIST mail request failed ({type(exc).__name__})"
                    ) from None
                time.sleep(1)
        raise DoorayError("KAIST mail request retries exhausted")

    def verify_identity(self) -> None:
        result = self.request("GET", "/v2/wapi/members/me")
        content = result.get("content") or {}
        expected = settings.mailbox_address()
        if not expected or str(content.get("emailAddress") or "").casefold() != expected:
            raise DoorayError(
                "Authenticated KAIST mailbox does not match configured account"
            )

    def list_page(self, page: int) -> list[dict[str, Any]]:
        # Dooray search's since/before filters use the sender's Date header, even
        # with order=-createdAt. It can miss delayed mail. The listing is ordered
        # by actual receipt/createdAt and needs no per-message metadata request.
        result = self.request(
            "GET",
            "/v2/wapi/mails",
            params={
                "exceptFolders": "draft,spam,trash,approvemail",
                "preview": "true",
                "size": PAGE_SIZE,
                "page": page,
                "order": "-createdAt",
                "view": "timeline",
                "excludeTotalCount": "true",
            },
        )
        rows = result.get("contents")
        if not isinstance(rows, list) or any(
            not isinstance(row, dict)
            or not row.get("createdAt")
            or not isinstance(row.get("mailSummary"), dict)
            for row in rows
        ):
            raise DoorayError("KAIST mail listing envelope contract changed")
        dates = [_dt(row["createdAt"]) for row in rows]
        if dates != sorted(dates, reverse=True):
            raise DoorayError("KAIST mail listing is not ordered by receipt time")
        return rows

    def detail(self, ident: str) -> dict[str, Any]:
        result = self.request(
            "GET", f"/v2/wapi/mails/{message_id(ident)}", params={"render": "html"}
        )
        content = result.get("content")
        if (
            not isinstance(content, dict)
            or str(content.get("id")) != message_id(ident)
            or not isinstance(content.get("body"), dict)
        ):
            raise DoorayError("KAIST mail detail contract changed")
        return content


# These rules reject only unambiguous non-announcements. Newsletters and forwarded
# calls can contain opportunities and deliberately are not blanket exclusions.
_PRIVATE_SUBJECT = re.compile(
    r"^(?:re\s*:|답장\s*:)|\b(?:verification code|login passcode|one.time (?:code|password)|"
    r"verify your (?:email|account)|security alert|password reset|reset your password|"
    r"payment (?:receipt|confirmation)|resubmission and additional information|"
    r"reservation (?:confirmed|completed)|in.person class|assignment (?:due|grade)|exam results?)\b|"
    r"인증\s*(?:번호|코드)|비밀번호|시설\s*예약\s*완료|성적\s*(?:확인|정정)|과제\s*(?:제출|마감)",
    re.I,
)
_OPPORTUNITY_SIGNAL = re.compile(
    r"intern|scholar|fellow|grant|recruit|apply|application|call for|competition|contest|hackathon|"
    r"award|stipend|funding|exchange|summer school|winter school|winter program|research assistant|"
    r"paid|compensation|reimbursement|waiver|free (?:access|premium|software)|student benefit|"
    r"accelerator|entrepreneur|startup|presenter|ambassador|participant|cohort|newsletter|opportunit|"
    r"인턴|장학|모집|지원|신청|공모|경진|대회|창업|연구참여|피험자|참가|국제교류|해외|"
    r"보상|사례비|무료|환급|면제|뉴스레터|윈터스쿨|겨울학교|여름학교",
    re.I,
)
_PRIVATE_BODY_GENERIC = (
    r"\b(?:your (?:verification code|login passcode|medical results?|bank account|grade)|"
    r"your submitted proof of payment|resident registration number)\b"
)


@functools.lru_cache(maxsize=8)
def _private_body_pattern(owner_name: str, address: str) -> re.Pattern[str]:
    """Generic private-mail phrases plus greetings/addresses that identify the mailbox owner."""
    parts = [_PRIVATE_BODY_GENERIC]
    names = owner_name.split()
    if names:
        rest = "".join(rf"(?:\s+{re.escape(n)})?" for n in names[1:])
        parts.append(rf"(?:dear|hello|hi)\s+{re.escape(names[0])}{rest}\b")
    if address:
        parts.append(re.escape(address))
    return re.compile("|".join(parts), re.I)


def private_body_pattern() -> re.Pattern[str]:
    return _private_body_pattern(settings.owner_name(), settings.mailbox_address())
_ROUTINE_SUBJECT = re.compile(
    r"power outage|planned outage|facility maintenance|midterm exam snack|간식\s*이벤트|계획\s*정전|시설\s*예약",
    re.I,
)
_PASSIVE_SUBJECT = re.compile(
    r"\bseminar\b|\bcolloquium\b|콜로퀴움|노벨.*강연|초청\s*강연", re.I
)
_ACTIVE_ROLE = re.compile(
    r"call for|presenter|intern|scholar|funding|competition|hackathon|paid|stipend|"
    r"prize|research participant|인턴|장학|공모|경진|대회|피험자|사례비|발표자\s*모집",
    re.I,
)


def _address(user: Any) -> str:
    if not isinstance(user, dict):
        return ""
    person = user.get("emailUser") or user.get("member") or user
    return str(person.get("emailAddress") or "").strip().lower()


def envelope_filter(row: dict[str, Any]) -> str:
    summary = row.get("mailSummary") or row.get("mail") or {}
    flags = summary.get("flags") or {}
    if flags.get("sent") or flags.get("draft") or flags.get("deleted"):
        return "outgoing_or_deleted"
    if _address((row.get("users") or {}).get("from")) == settings.mailbox_address():
        return "self_sent"
    title = str(row.get("subject") or "")
    if _PRIVATE_SUBJECT.search(title):
        return "private_or_transactional"
    if _ROUTINE_SUBJECT.search(title):
        return "routine_administration"
    preview = str(
        summary.get("previewText") or (row.get("body") or {}).get("content") or ""
    )
    if private_body_pattern().search(preview):
        return "private_correspondence"
    if not _OPPORTUNITY_SIGNAL.search(f"{title}\n{preview}"):
        # Poster-only notices with meaningful attachments still receive inspection.
        if (
            "body" in row
            and not row.get("fileCount")
            and not row.get("fileList")
            and not re.search(r"<img\b", preview, re.I)
        ):
            return "no_opportunity_signal"
    if (
        "body" in row
        and _PASSIVE_SUBJECT.search(title)
        and not _ACTIVE_ROLE.search(f"{title}\n{preview}")
    ):
        return "audience_only_event"
    return ""


def normalize_email(detail: dict[str, Any]) -> dict[str, Any]:
    ident = message_id(detail.get("id"))
    sender = _address((detail.get("users") or {}).get("from"))
    body = detail["body"]
    raw = str(body.get("content") or "")
    if body.get("mimeType") == "text/plain":
        raw = "<pre>" + html.escape(raw) + "</pre>"
    elif body.get("mimeType") != "text/html":
        raise DoorayError("Unsupported KAIST mail body type")
    # Rendered Dooray HTML already resolves CID images to authenticated /mails/ paths.
    raw = re.sub(r"(src=[\"'])/mails/", rf"\g<1>{MAIL_BASE}/mails/", raw, flags=re.I)
    skipped_images = 0

    def prepare_image(match: re.Match[str]) -> str:
        nonlocal skipped_images
        tag = match.group(0)
        found = re.search(r"\bsrc=[\"']([^\"']+)[\"']", tag, re.I)
        if not found:
            return tag
        src = html.unescape(found.group(1))
        if src.lower().startswith("data:image/"):
            return tag
        if src.lower().startswith("cid:"):
            url = f"{MAIL_BASE}/mails/{ident}/contents/{quote(src[4:], safe='@.')}?type=raw"
            return tag.replace(found.group(1), html.escape(url, quote=True))
        parsed = urlsplit(urljoin(MAIL_BASE, src))
        if parsed.netloc == "kaist.gov-dooray.com" and parsed.path.startswith(
            f"/mails/{ident}/"
        ):
            return tag
        # Keep static posters, but never request tracking/open/personalized routes.
        query_keys = {key.casefold() for key, _ in parse_qsl(parsed.query)}
        if (
            parsed.scheme == "https"
            and parsed.hostname
            and "." in parsed.hostname
            and re.search(r"\.(?:png|jpe?g|webp|gif)$", parsed.path, re.I)
            and not re.search(r"track|pixel|beacon|/open[/.]", src, re.I)
            and query_keys <= {"w", "h", "width", "height", "size", "quality", "format"}
        ):
            return tag
        skipped_images += 1
        return ""

    raw = re.sub(r"<img\b[^>]*>", prepare_image, raw, flags=re.I)
    attachments: list[dict[str, Any]] = []
    for item in detail.get("fileList") or []:
        if not isinstance(item, dict):
            continue
        # The observed contract is pinned in tests and checked on the live preflight.
        if item.get("deleted") or item.get("forbiddenExtensionFlag"):
            continue
        file_id = str(
            item.get("id") or item.get("messagePartId") or item.get("partNumber") or ""
        )
        name = str(item.get("name") or item.get("fileName") or "")
        url = item.get("downloadUrl") or item.get("downloadLink")
        if not name or not url:
            raise DoorayError("KAIST mail attachment contract changed")
        url = urljoin(MAIL_BASE, str(url))
        if urlsplit(url).netloc != "kaist.gov-dooray.com" or not urlsplit(
            url
        ).path.startswith(f"/mails/{ident}/"):
            raise DoorayError("Unexpected KAIST mail attachment location")
        attachments.append(
            {
                "atchFileNo": file_id,
                "atchFileNm": name,
                "atchFileSz": item.get("size") or item.get("fileSize") or 0,
                "downloadUrl": url,
            }
        )
    return {
        "_source": "email",
        "_email_bundle": True,
        "pstNo": f"mail:{ident}",
        "boardNo": "email",
        "boardNm": "KAIST Email",
        "pstTtl": str(detail.get("subject") or "KAIST announcement"),
        "pstCn": raw,
        "regDt": str(detail.get("createdAt") or ""),
        "pstWrtrId": sender,
        "pstWrtrNm": sender,
        "pstWrtrDeptNm": "KAIST Email",
        "boardAtchList": attachments,
        "atchFileCnt": len(attachments),
        "_email_skipped_images": skipped_images,
    }


def canonical_application_url(raw: str) -> str:
    """Keep case-sensitive form IDs; discard campaign tracking, not application keys."""
    try:
        parsed = urlsplit(html.unescape(raw).strip().rstrip(".,;"))
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        return ""
    if re.search(r"unsubscribe|tracking|/pixel|/open(?:[./?]|$)", raw, re.I):
        return ""
    query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
        and k.lower() not in {"fbclid", "gclid", "mc_cid", "mc_eid"}
    ]
    if any(
        k.lower()
        in {
            "token",
            "access_token",
            "auth",
            "password",
            "email",
            "recipient",
            "signature",
            "ticket",
        }
        or k.lower().startswith("entry.")
        for k, _ in query
    ):
        return ""
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc.lower(),
            parsed.path.rstrip("/"),
            urlencode(query),
            "",
        )
    )


def approved_email_cards(
    post: dict[str, Any], evaluation: dict[str, Any], evidence: str
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Split a bundle after evaluation; each child has its own dedup identity/evidence."""
    opportunities = evaluation.get("opportunities")
    if not isinstance(opportunities, list) or not isinstance(
        evaluation.get("decision"), bool
    ):
        raise DoorayError("Invalid email evaluation schema")
    if evaluation["decision"] is True and not opportunities:
        raise DoorayError("Inconsistent email evaluation decision")
    cards = []
    seen = set()
    evidence_urls = {
        canonical_application_url(u)
        for u in re.findall(r"https?://[^\s<>\"'\]\)]+", html.unescape(evidence))
    }
    for item in opportunities:
        if not isinstance(item, dict) or not isinstance(item.get("decision"), bool):
            raise DoorayError("Email evaluation is not a shareable opportunity")
        if item["decision"] is False or item.get("shareable") is False:
            continue  # Explicit rejections/private items must not discard public siblings.
        if item.get("shareable") is not True or evaluation["decision"] is not True:
            raise DoorayError("Email evaluation is not a shareable opportunity")
        required = (
            "title",
            "category",
            "organizer",
            "deadline",
            "eligibility",
            "summary",
        )
        if any(
            not isinstance(item.get(key), str) or not item[key].strip()
            for key in required
        ):
            raise DoorayError("Email evaluation missing required fields")
        clean = {key: item[key].strip()[:2500] for key in required}
        if private_body_pattern().search(" ".join(clean.values())):
            raise DoorayError("Email output contains private correspondence")
        url = canonical_application_url(str(item.get("application_url") or ""))
        if url not in evidence_urls:
            url = ""  # Never render a model-invented or personal tracking URL.
        identity = "|".join(
            [
                clean["title"].casefold(),
                clean["organizer"].casefold(),
                clean["deadline"].casefold(),
            ]
        )
        key = hashlib.sha256(identity.encode()).hexdigest()[:16]
        if key in seen:
            continue
        seen.add(key)
        child = {
            "_source": "email",
            "pstNo": f"{post['pstNo']}:{key}",
            "boardNo": "email",
            "boardNm": "KAIST Email",
            "pstTtl": clean["title"],
            "pstWrtrId": clean["organizer"].casefold(),
            "pstWrtrDeptNm": clean["organizer"],
            "regDt": post["regDt"],
            "atchFileCnt": 0,
            # Do not copy the whole bundle, recipient headers, source subject, or other children's links.
            "_cleaned_body": url,
            "_detail_sigs": [],
            "_email_parent": post["pstNo"],
        }
        clean.update(decision=True, rejection_reason=None)
        cards.append((child, clean))
    return cards


class EmailRegister:
    def __init__(self, state: dict[str, Any], now: datetime) -> None:
        self.state = state
        self.now = now.astimezone(UTC)
        address = settings.mailbox_address()
        if not address:
            raise DoorayError("KAIST_EMAIL_ADDRESS is not configured")
        expected = hashlib.sha256(address.encode()).hexdigest()
        if state and (
            state.get("version") != REGISTER_VERSION or state.get("account") != expected
        ):
            raise DoorayError("KAIST email register version/account mismatch")
        state.setdefault("version", REGISTER_VERSION)
        state.setdefault("account", expected)
        state.setdefault("messages", {})
        if not isinstance(state["messages"], dict):
            raise DoorayError("Invalid KAIST email register")
        if state.get("filter_version", 1) < FILTER_VERSION:
            # Revisit only messages affected by an improved deterministic rule;
            # never reset the register or repeat already-delivered AI work.
            for record in self.messages.values():
                if (
                    record.get("status") == "ignored"
                    and record.get("reason") == "no_opportunity_signal"
                ):
                    record.update(status="pending", reason="filter_rules_updated")
            state["filter_version"] = FILTER_VERSION

    @property
    def messages(self) -> dict[str, Any]:
        return self.state["messages"]

    def has_pending(self) -> bool:
        return bool(self.state.get("scan")) or any(
            r.get("status") in {"pending", "ready"}
            or (r.get("status") == "needs_review" and not r.get("review_notified"))
            for r in self.messages.values()
        )

    def discover(
        self,
        client: DoorayClient,
        checkpoint: Callable[[], None],
        budget_seconds: float = 45,
    ) -> bool:
        """Freeze a received-time window; persist each page before advancing its cursor.

        An interrupted scan resumes at its oldest fully enumerated received
        timestamp (with overlap). Folder moves/deletions cannot shift an offset
        past unseen messages. The watermark advances only after full enumeration.
        """
        started = time.monotonic()
        if not self.state.get("scan"):
            previous = self.state.get("last_scan_before")
            days = max(1, min(365, int(os.getenv("KAIST_EMAIL_INITIAL_DAYS", "7"))))
            since = (
                _dt(previous) - timedelta(hours=OVERLAP_HOURS)
                if previous
                else self.now - timedelta(days=days)
            )
            self.state["scan"] = {
                "since": _stamp(since),
                "before": _stamp(self.now),
                "page": 0,
            }
        scan = self.state["scan"]
        page = 0
        page_cache = {}

        def fetch(index):
            if index not in page_cache:
                page_cache[index] = client.list_page(index)
            return page_cache[index]

        if scan.get("resume_before"):
            # Locate the received-time frontier, rather than trusting a stale
            # offset after new arrivals or arbitrary deletions. Binary search
            # makes catch-up cost logarithmic in already covered pages.
            frontier = _dt(scan["resume_before"])

            def crosses(index):
                rows = fetch(index)
                return not rows or _dt(rows[-1]["createdAt"]) <= frontier

            if not crosses(0):
                lower, upper = 0, max(1, int(scan.get("page", 1)))
                while not crosses(upper):
                    lower, upper = upper, upper * 2
                    if time.monotonic() - started >= budget_seconds:
                        return False
                while lower + 1 < upper:
                    middle = (lower + upper) // 2
                    if crosses(middle):
                        upper = middle
                    else:
                        lower = middle
                page = max(
                    0, upper - 1
                )  # Revisit a boundary page, including timestamp ties.

        previous_page_ids: set[str] = set()
        cutoff, upper_time = _dt(scan["since"]), _dt(scan["before"])
        while time.monotonic() - started < budget_seconds:
            rows = fetch(page)
            page_ids = {message_id(row.get("id")) for row in rows}
            if page_ids and page_ids == previous_page_ids:
                raise DoorayError("KAIST email pagination repeated a page")
            previous_page_ids = page_ids
            reached_cutoff = False
            for row in rows:
                ident = message_id(row.get("id"))
                created = _dt(row.get("createdAt"))
                if created < cutoff:
                    reached_cutoff = True
                    continue
                if created > upper_time:
                    continue  # Arrivals after this frozen scan are collected in the next scan.
                if ident in self.messages:
                    continue
                reason = envelope_filter(row)
                self.messages[ident] = {
                    "created_at": _stamp(created),
                    "first_seen": _stamp(self.now),
                    "status": "ignored" if reason else "pending",
                    "reason": reason,
                    "attempts": 0,
                }
            scan["page"] = page + 1
            if rows:
                scan["resume_before"] = _stamp(
                    min(_dt(row["createdAt"]) for row in rows)
                )
            checkpoint()
            if reached_cutoff or len(rows) < PAGE_SIZE:
                self.state["last_scan_before"] = scan["before"]
                self.state.pop("scan", None)
                self.state.pop("last_error", None)
                self.prune()
                checkpoint()
                return True
            page += 1
        return False

    def prune(self) -> None:
        cutoff = self.now - timedelta(days=REGISTER_RETENTION_DAYS)
        for ident, record in list(self.messages.items()):
            if (
                record.get("status") in {"delivered", "ignored"}
                and _dt(record["created_at"]) < cutoff
            ):
                self.messages.pop(ident)

    def candidates(self) -> list[dict[str, Any]]:
        return [
            {
                "_source": "email",
                "pstNo": f"mail:{ident}",
                "boardNo": "email",
                "boardNm": "KAIST Email",
                "pstTtl": "KAIST email message",
                "regDt": record["created_at"],
            }
            for ident, record in sorted(
                self.messages.items(), key=lambda pair: pair[1]["created_at"]
            )
            if record.get("status") == "pending"
            and (not record.get("retry_at") or _dt(record["retry_at"]) <= self.now)
        ]

    def defer(self, ident: str, reason: str, count_attempt: bool = True) -> None:
        record = self.messages[message_id(ident)]
        if record.get("status") == "ready":
            return
        record["status"] = "pending"
        record["reason"] = reason
        if count_attempt:
            record["attempts"] = int(record.get("attempts", 0)) + 1
            if record["attempts"] >= MAX_PROCESSING_FAILURES:
                record["status"] = "needs_review"
                record.pop("retry_at", None)
                return
            record["retry_at"] = _stamp(
                self.now
                + timedelta(minutes=min(360, 15 * 2 ** min(record["attempts"] - 1, 5)))
            )

    def process(
        self,
        reference: dict[str, Any],
        client: DoorayClient,
        clean_html: Callable[..., str],
        download: Callable[..., list[dict[str, Any]]],
        evaluate: Callable[..., dict[str, Any]],
    ) -> None:
        ident = message_id(reference["pstNo"])
        record = self.messages[ident]
        try:
            detail = client.detail(ident)
            reason = envelope_filter(detail)
            if reason:
                record.update(status="ignored", reason=reason)
                return
            post = normalize_email(detail)
            post["_cleaned_body"] = clean_html(post["pstCn"], base_url=MAIL_BASE)
            if private_body_pattern().search(post["_cleaned_body"]):
                record.update(status="ignored", reason="private_correspondence")
                return
            media = download(client.session, post)
            try:
                prose = re.sub(r"https?://\S+", "", post["_cleaned_body"])
                if (
                    not media
                    and (
                        post["boardAtchList"]
                        or "<img" in post["pstCn"]
                        or post.get("_email_skipped_images")
                    )
                    and len(prose.strip()) < 180
                ):
                    self.defer(ident, "poster_or_attachment_unavailable")
                    return
                result = evaluate(post, media)
                if result.get("_deferred"):
                    self.defer(
                        ident,
                        "ai_" + str(result.get("_defer_reason") or "deferred"),
                        result.get("_defer_reason") not in {"quota", "time_budget"},
                    )
                    return
                evidence = (
                    post["_cleaned_body"]
                    + "\n"
                    + "\n".join(str(m.get("extracted_text") or "") for m in media)
                )
                cards = approved_email_cards(post, result, evidence)
                if cards:
                    record.update(status="ready", cards=cards, reason="")
                    record.pop("retry_at", None)
                else:
                    record.update(status="ignored", reason="no_eligible_opportunity")
            finally:
                media.clear()
        except Exception as exc:
            self.defer(ident, "processing_" + type(exc).__name__)
            print(
                f"[EMAIL] Message {ident} deferred ({type(exc).__name__}); content omitted from logs."
            )

    def ready_cards(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        return [
            (dict(post), dict(evaluation))
            for record in self.messages.values()
            if record.get("status") == "ready"
            for post, evaluation in record.get("cards", [])
        ]

    def review_items(self) -> list[dict[str, Any]]:
        # Even the subject is withheld: a failed detail fetch may concern private
        # mail. Only the mailbox owner can open the authenticated message link.
        return [
            {
                "pst_no": f"mail:{ident}",
                "board_no": "email",
                "board_nm": "KAIST Email",
                "title": "Email message requiring the mailbox owner's review",
                "reg_dt": record["created_at"],
                "reason": "Repeated processing failures; the mailbox owner should inspect the original.",
            }
            for ident, record in self.messages.items()
            if record.get("status") == "needs_review"
            and not record.get("review_notified")
        ]

    def delivery_succeeded(self) -> None:
        for record in self.messages.values():
            if record.get("status") == "ready":
                record.update(status="delivered", delivered_at=_stamp(self.now))
                record.pop("cards", None)
            elif record.get("status") == "needs_review":
                record["review_notified"] = True
