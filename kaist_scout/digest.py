"""Digest rendering (one compact HTML email) and SMTP delivery."""

from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import html
import re
import smtplib
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

from . import settings
from .boards import (
    BOARD_NAMES,
    BOARD_PORTAL_PATHS,
    MENU_NO_TO_CATEGORY_ZERO_PATH,
    NEWARA_POST_VIEW_URL_TMPL,
    _BOARD_EN_BY_KO_NAME,
    _raw_ara_article_id,
    is_newara_post,
)
from .mailbox import is_email_post, mail_url
from .sessions import NEWARA_BASE, PORTAL_BASE
from .text import _HANGUL_CHAR_RE, _line_language


def get_digest_recipients() -> List[str]:
    """Returns the deduplicated digest recipients configured in `TO_EMAIL`."""
    return settings.digest_recipients()


def build_post_portal_url(post_data: Dict[str, Any]) -> str:
    """Constructs an exact deep-link for any KAIST Portal or KAIST NewAra announcement.

    - For KAIST NewAra posts (`pstNo` starting with `ara:` or `boardNo` starting with `ara_`):
      routes to `https://newara.sparcs.org/post/{articleId}`.
    - For KAIST Portal posts:
      1. Exact Board Route (`BOARD_PORTAL_PATHS`): Routes each `boardNo` directly to its dedicated
         board view (e.g., `/kaist/portal/board/acd/28#{pstNo}`, `/kaist/portal/board/adm/safty/92#{pstNo}`,
         `/kaist/portal/board/res/88#{pstNo}`, `/kaist/portal/board/gnr/11#{pstNo}`, and for
         legacy Board 35 `/kaist/portal/board/res/0?boardNos=35#{pstNo}`). Verified 25/25 across
         both `lang=ko` and `lang=en` portal sessions.
      2. Dynamic Future-Board Fallback: If KAIST creates a new `boardNo` not yet in `BOARD_PORTAL_PATHS`,
         inspects `menuNo`/`menuNm` to pick the matching category `/0` page (`ntc/0`, `acd/0`, `adm/0`,
         `res/0`, `gnr/0`) and appends `?boardNos={boardNo}#{pstNo}`, which binds `<input id="boardNos">`
         on the server so `/wz/api/board/recents/{pstNo}` resolves the post regardless of category.
    """
    if is_email_post(post_data):
        return mail_url(post_data.get("pstNo") or post_data.get("pst_no"))
    if is_newara_post(post_data):
        raw_id = _raw_ara_article_id(
            post_data.get("araArticleId") or post_data.get("pstNo") or post_data.get("pst_no")
        )
        return NEWARA_POST_VIEW_URL_TMPL.format(articleId=raw_id) if raw_id else NEWARA_BASE

    pst_no = str(post_data.get("pstNo") or "").strip()
    board_no = str(post_data.get("boardNo") or "").strip()

    if board_no in BOARD_PORTAL_PATHS:
        board_path = BOARD_PORTAL_PATHS[board_no]
        return f"{PORTAL_BASE}{board_path}#{pst_no}" if pst_no else f"{PORTAL_BASE}{board_path}"

    board_meta = post_data.get("board") if isinstance(post_data.get("board"), dict) else {}
    menu_no = str(post_data.get("menuNo") or board_meta.get("menuNo") or "").strip()
    menu_nm = str(post_data.get("menuNm") or board_meta.get("menuNm") or "").strip().lower()

    cat_zero_path = MENU_NO_TO_CATEGORY_ZERO_PATH.get(menu_no, "")
    if not cat_zero_path:
        if "학사" in menu_nm or "academic" in menu_nm:
            cat_zero_path = "/kaist/portal/board/acd/0"
        elif "행정" in menu_nm or "admin" in menu_nm:
            cat_zero_path = "/kaist/portal/board/adm/0"
        elif "연구" in menu_nm or "research" in menu_nm:
            cat_zero_path = "/kaist/portal/board/res/0"
        elif "일반" in menu_nm or "general" in menu_nm or "커뮤니티" in menu_nm:
            cat_zero_path = "/kaist/portal/board/gnr/0"
        else:
            cat_zero_path = "/kaist/portal/board/ntc/0"

    if board_no:
        return f"{PORTAL_BASE}{cat_zero_path}?boardNos={board_no}#{pst_no}"
    return f"{PORTAL_BASE}{cat_zero_path}#{pst_no}"


# Linkify on RAW text (escaping the pieces in between) so entities like `&quot;`/`&gt;` are never
# swallowed into hrefs; trailing sentence punctuation is excluded from the URL.
_URL_LINKIFY_RE = re.compile(r"https?://[^\s<>\"'\]\)]*[^\s<>\"'\]\).,;:!?]")
EMAIL_HTML_BUDGET_BYTES = 90_000  # Gmail clips messages whose HTML exceeds ~102 KB
MAX_CARD_LINKS = 6
_LINK_STYLE = "color: #004191; text-decoration: underline;"


def _linkify_html(text: str) -> str:
    """HTML-escapes text and turns bare URLs into safe, clickable links."""
    out: List[str] = []
    pos = 0
    for m in _URL_LINKIFY_RE.finditer(text or ""):
        url = m.group(0)
        out.append(html.escape(text[pos : m.start()]))
        out.append(
            f'<a href="{html.escape(url, quote=True)}" target="_blank" style="{_LINK_STYLE}">{html.escape(url)}</a>'
        )
        pos = m.end()
    out.append(html.escape((text or "")[pos:]))
    return "".join(out)


def _display_board_name(board_nm: Any, board_no: Any = None) -> str:
    """English board label for the digest (Korean board names are never shown)."""
    bno = str(board_no or "").strip()
    if bno == "email":
        return "KAIST Email"
    if bno in BOARD_NAMES:
        return BOARD_NAMES[bno][1]
    nm = str(board_nm or "").strip()
    if nm in _BOARD_EN_BY_KO_NAME:
        return _BOARD_EN_BY_KO_NAME[nm]
    if nm and not _HANGUL_CHAR_RE.search(nm):
        return nm
    if bno.startswith("ara_"):
        return f"KAIST Ara ({bno})"
    return f"Board {bno}" if bno else "KAIST Portal"


def _english_or(value: Any, fallback: str) -> str:
    txt = " ".join(str(value or "").split())
    return txt if txt and _line_language(txt) != "ko" else fallback


def _collect_card_links(post_data: Dict[str, Any], post_media: List[Dict[str, Any]]) -> List[str]:
    """Collects external links (application forms, guidelines) from the body and attachments."""
    sources = [
        str(post_data.get("_cleaned_body") or ""),
        str(post_data.get("_cleaned_body_en") or ""),
    ] + [str(m.get("extracted_text") or "") for m in post_media]
    links: List[str] = []
    seen_norm: Set[str] = set()
    for src in sources:
        for m in _URL_LINKIFY_RE.finditer(src):
            url = m.group(0)
            low = url.lower()
            if "/wz/api/board/thumb" in low or ("/wz/api/board/" in low and "/download/" in low):
                continue
            if "newara.cdn.sparcs.org/files/" in low and low.rsplit("?", 1)[0].endswith(
                (".png", ".jpg", ".jpeg", ".webp", ".gif")
            ):
                continue
            norm = low.rstrip("/")
            if norm in seen_norm:
                continue
            seen_norm.add(norm)
            # Percent-encode non-ASCII (e.g. Hangul path segments): same destination, no Korean text in the email
            links.append(urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~-._"))
            if len(links) >= MAX_CARD_LINKS:
                return links
    return links


def _extract_title_dates(title: str) -> List[str]:
    """Language-neutral dates mentioned in a (possibly Korean) title, e.g. `~10/25`, `12/31`."""
    found: List[str] = []
    for m in re.finditer(
        r"(~\s*)?(?:(\d{4})[./-])?(\d{1,2})\s*(?:[./]|월\s*)(\d{1,2})(?:\s*일)?",
        title or "",
    ):
        month, day = int(m.group(3)), int(m.group(4))
        if not (1 <= month <= 12 and 1 <= day <= 31):
            continue
        token = f"{'~' if m.group(1) else ''}{m.group(2) + '/' if m.group(2) else ''}{month}/{day}"
        if token not in found:
            found.append(token)
    return found[:3]


def build_digest_email(
    approved_items: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    all_media: Optional[List[Dict[str, Any]]] = None,
    scan_date_str: str = "",
    update_items: Optional[List[Dict[str, Any]]] = None,
    unprocessed_items: Optional[List[Dict[str, Any]]] = None,
    deferred_count: int = 0,
) -> Tuple[str, str]:
    """Builds `(subject, html)` for the daily digest (KAIST Portal + KAIST NewAra).

    Gmail-safe layout: lists every opportunity card (summary, deadline, eligibility, attached files,
    key links, KAIST Portal or KAIST Ara deep-link), then updates, then unprocessed notices. Full
    announcement copies are omitted to keep the briefing concise and lightweight; open each post link
    to read the full notice text and view attachments.
    The whole HTML is kept under `EMAIL_HTML_BUDGET_BYTES` (~90 KB).
    """
    update_items = update_items or []
    unprocessed_items = unprocessed_items or []
    media_by_post_id: Dict[str, List[Dict[str, Any]]] = {}
    for media in (all_media or []):
        media_by_post_id.setdefault(str(media.get("post_id") or ""), []).append(media)

    count = len(approved_items)
    subject_parts = [f"{count} New Opportunit{'y' if count == 1 else 'ies'}"]
    if update_items:
        subject_parts.append(f"{len(update_items)} Update{'' if len(update_items) == 1 else 's'}")
    if unprocessed_items:
        subject_parts.append(f"{len(unprocessed_items)} To Review")
    subject = f"[KAIST Daily Briefing] {' + '.join(subject_parts)} ({scan_date_str})"

    card_blocks: List[str] = []
    for card_no, (post_data, evaluation) in enumerate(approved_items, 1):
        pst_no = str(post_data.get("pstNo") or "")
        is_ara = is_newara_post(post_data)
        is_mail = is_email_post(post_data)
        shown_pst_no = _raw_ara_article_id(pst_no) if is_ara else pst_no
        platform_name = "KAIST Email" if is_mail else "KAIST Ara" if is_ara else "KAIST Portal"
        post_media = media_by_post_id.get(pst_no, [])
        post_link = html.escape(build_post_portal_url(post_data), quote=True)
        category = html.escape(_english_or(evaluation.get("category"), "Opportunity"))
        title_txt = _english_or(
            evaluation.get("title"),
            _english_or(post_data.get("pstTtl_en"), f"Opportunity (see {platform_name} post)"),
        )
        title = html.escape(title_txt)
        summary = html.escape(str(evaluation.get("summary") or ""))
        deadline = html.escape(str(evaluation.get("deadline") or "Not stated"))
        eligibility = html.escape(str(evaluation.get("eligibility") or "General"))
        organizer = html.escape(
            _english_or(evaluation.get("organizer"), _english_or(post_data.get("pstWrtrDeptNm"), "KAIST"))
        )
        board_label = _display_board_name(post_data.get("boardNm"), post_data.get("boardNo"))
        also_boards: List[str] = []
        for b in post_data.get("crossposted_boards", []) or []:
            b_label = _display_board_name(b)
            if b_label not in also_boards and b_label != board_label and b_label != "KAIST Portal":
                also_boards.append(b_label)
        also_str = f" • Also posted on: {html.escape(', '.join(also_boards))}" if also_boards else ""

        rows: List[str] = [
            f'<tr><td class="meta-label">⏰ Deadline / Dates:</td><td><b>{deadline}</b></td></tr>',
            f'<tr><td class="meta-label">🎓 Eligibility:</td><td>{eligibility}</td></tr>',
        ]
        orig_en_title = _english_or(post_data.get("pstTtl_en"), _english_or(post_data.get("pstTtl"), ""))
        if orig_en_title:
            title_row_lbl = "📌 Opportunity:" if is_mail else "📌 Ara Title:" if is_ara else "📌 Portal Title:"
            rows.append(f'<tr><td class="meta-label">{title_row_lbl}</td><td>{html.escape(orig_en_title)}</td></tr>')
        atch_names = [
            html.escape(str(a.get("atchFileNm")).strip())
            for a in (post_data.get("boardAtchList") or [])
            if isinstance(a, dict) and a.get("atchFileNm")
        ]
        if atch_names:
            files_row_lbl = "📎 Email Files:" if is_mail else "📎 Ara Files:" if is_ara else "📎 Portal Files:"
            rows.append(f'<tr><td class="meta-label">{files_row_lbl}</td><td>{", ".join(atch_names)}</td></tr>')
        links = _collect_card_links(post_data, post_media)
        if links:
            rows.append(
                '<tr><td class="meta-label">🔗 Links:</td><td>'
                + "<br>".join(_linkify_html(u) for u in links)
                + "</td></tr>"
            )

        secondary_btn_html = ""
        linked_platforms = {platform_name}
        for m_id in (post_data.get("_merged_pst_nos") or []):
            m_str = str(m_id or "").strip()
            if not m_str or m_str == pst_no:
                continue
            sec_platform = "KAIST Email" if m_str.startswith("mail:") else "KAIST Ara" if m_str.startswith("ara:") else "KAIST Portal"
            if sec_platform not in linked_platforms:
                linked_platforms.add(sec_platform)
                sec_url = html.escape(build_post_portal_url({"pstNo": m_str}), quote=True)
                secondary_btn_html += (
                    f' <a href="{sec_url}" class="btn" '
                    f'style="background: #4b5563; margin-left: 8px;" target="_blank">'
                    f"🔗 Also on {sec_platform}</a>"
                )

        card_blocks.append(f"""
    <div class="opportunity-card">
      <div class="card-header">
        <span class="badge">🎯 {category}</span>
        <h2 class="card-title">#{card_no} {title}</h2>
        <div class="card-sub">{organizer} • {html.escape(board_label)} (Post #{html.escape(shown_pst_no)}){also_str}</div>
      </div>
      <div class="card-body">
        <div class="summary-box"><b>AI Pitch:</b> {summary}</div>
        <table class="meta-table">{''.join(rows)}</table>
        <div style="text-align: left; margin: 12px 0 0 0;">
          <a href="{post_link}" class="btn" target="_blank">🔗 Open Post on {platform_name}</a>{secondary_btn_html}
        </div>
      </div>
    </div>""")

    updates_html = ""
    if update_items:
        rows_html = ""
        for upd in update_items:
            raw_title = str(upd.get("raw_title") or "")
            shown = raw_title if _line_language(raw_title) == "en" else _english_or(
                upd.get("prev_en_title"), "Previously sent opportunity"
            )
            dates = upd.get("dates") or []
            date_txt = f" • Dates in new title: {html.escape(', '.join(dates))}" if dates else ""
            prev_dl = _english_or(upd.get("prev_deadline"), "")
            prev_txt = f" • Previous deadline: {html.escape(prev_dl)}" if prev_dl and prev_dl.lower() != "not stated" else ""
            link = html.escape(
                build_post_portal_url({"pstNo": upd.get("pst_no"), "boardNo": upd.get("board_no")}), quote=True
            )
            rows_html += f"""
      <div class="list-row">
        <span class="badge badge-amber">⏰ {html.escape(str(upd.get('label') or 'Update'))}</span>
        <div class="row-title">{html.escape(shown)}</div>
        <div class="card-sub">{html.escape(_display_board_name(upd.get('board_nm'), upd.get('board_no')))}{date_txt}{prev_txt}</div>
        <div style="margin-top: 6px;"><a href="{link}" target="_blank" style="{_LINK_STYLE}">Open the updated post</a></div>
      </div>"""
        updates_html = f"""
    <h2 class="section-title">⏰ Updates to Previously Sent Opportunities</h2>{rows_html}"""

    unprocessed_html = ""
    if unprocessed_items:
        rows_html = ""
        for item in unprocessed_items:
            raw_title = str(item.get("title") or "")
            shown = raw_title if raw_title and _line_language(raw_title) == "en" else "Notice with a Korean title"
            u_post_ref = {"pstNo": item.get("pst_no"), "boardNo": item.get("board_no")}
            u_platform = "KAIST Email" if is_email_post(u_post_ref) else "KAIST Ara" if is_newara_post(u_post_ref) else "KAIST Portal"
            link = html.escape(build_post_portal_url(u_post_ref), quote=True)
            reason = html.escape(str(item.get("reason") or "repeated processing failures"))
            rows_html += f"""
      <div class="list-row">
        <div class="row-title">{html.escape(shown)}</div>
        <div class="card-sub">{html.escape(_display_board_name(item.get('board_nm'), item.get('board_no')))} • Posted {html.escape(str(item.get('reg_dt') or 'unknown'))} • Last error: {reason}</div>
        <div style="margin-top: 6px;"><a href="{link}" target="_blank" style="{_LINK_STYLE}">Check it on {u_platform}</a></div>
      </div>"""
        unprocessed_html = f"""
    <h2 class="section-title">⚠️ Notices the Scout Could Not Evaluate</h2>
    <p class="note">These source items failed repeatedly and need manual review. Private email links can be opened only by the mailbox owner.</p>{rows_html}"""

    footer_extra = ""
    if deferred_count:
        footer_extra = (
            f"<br>{deferred_count} source item{'s' if deferred_count != 1 else ''} remain queued for a later run."
        )

    def _render(cards_chunk: str) -> str:
        return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f6f8fa; margin: 0; padding: 20px; }}
  .container {{ max-width: 720px; margin: 0 auto; background: #ffffff; border-radius: 12px; overflow: hidden; border: 1px solid #e1e4e8; }}
  .header {{ background: #004191; color: #ffffff; padding: 28px 24px; text-align: left; }}
  .header h1 {{ margin: 0; font-size: 22px; font-weight: 700; }}
  .header p {{ margin: 6px 0 0 0; font-size: 14px; opacity: 0.9; }}
  .content {{ padding: 24px; color: #24292e; }}
  .opportunity-card {{ border: 1px solid #d0d7de; border-radius: 8px; margin-bottom: 24px; overflow: hidden; }}
  .card-header {{ background: #f0f7ff; padding: 16px 20px; border-bottom: 1px solid #e1e4e8; }}
  .badge {{ display: inline-block; background: #004191; color: #ffffff; font-size: 11px; font-weight: 700; padding: 3px 8px; border-radius: 12px; text-transform: uppercase; margin-bottom: 6px; }}
  .badge-amber {{ background: #9a6700; }}
  .card-title {{ margin: 4px 0; font-size: 17px; font-weight: 600; color: #002b66; }}
  .card-sub {{ font-size: 12px; color: #57606a; }}
  .card-body {{ padding: 20px; }}
  .summary-box {{ background: #fff8c5; border-left: 4px solid #d4a72c; padding: 12px 16px; border-radius: 4px; margin-bottom: 16px; font-size: 14px; color: #4d3800; }}
  .meta-table {{ width: 100%; border-collapse: collapse; margin-bottom: 4px; }}
  .meta-table td {{ padding: 6px 8px; border-bottom: 1px solid #eaecef; font-size: 13px; vertical-align: top; word-break: break-word; }}
  .meta-label {{ font-weight: 600; color: #57606a; width: 140px; }}
  .btn {{ display: inline-block; background: #004191; color: #ffffff !important; padding: 8px 16px; text-decoration: none; border-radius: 6px; font-weight: 600; font-size: 13px; }}
  .section-title {{ font-size: 18px; color: #002b66; margin: 28px 0 12px 0; padding-top: 12px; border-top: 2px solid #e1e4e8; }}
  .list-row {{ border: 1px solid #d0d7de; border-radius: 8px; padding: 12px 16px; margin-bottom: 12px; }}
  .row-title {{ font-size: 15px; font-weight: 600; color: #24292e; margin: 2px 0; }}
  .note {{ font-size: 13px; color: #57606a; }}
  .footer {{ background: #f6f8fa; padding: 16px 24px; text-align: center; font-size: 12px; color: #8c959f; border-top: 1px solid #eaecef; }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>☀️ KAIST Daily Opportunity Briefing</h1>
    <p>New opportunities from KAIST Portal, KAIST Ara and KAIST Email, evaluated together in one briefing.</p>
  </div>
  <div class="content">{cards_chunk}{updates_html}{unprocessed_html}
  </div>
  <div class="footer">
    Evaluated multimodally (text, posters, PDFs &amp; HWP/Office docs) • No files are attached — open the post link to view the original attachments • KAIST Opportunity Scout{footer_extra}
  </div>
</div>
</body>
</html>
"""

    rendered_cards = "".join(card_blocks)
    html_body = _render(rendered_cards)
    if len(html_body.encode("utf-8")) > EMAIL_HTML_BUDGET_BYTES and card_blocks:
        # Over budget: switch to compact cards so that every opportunity is kept.
        compact = []
        for index, (post, ev) in enumerate(approved_items, 1):
            url = html.escape(build_post_portal_url(post), quote=True)
            title = html.escape(str(ev.get("title") or "Opportunity")[:160])
            deadline = html.escape(str(ev.get("deadline") or "Not stated")[:140])
            summary = html.escape(str(ev.get("summary") or "")[:300])
            eligibility = html.escape(str(ev.get("eligibility") or "")[:200])
            compact.append(f'<div class="list-row"><a href="{url}">#{index} {title}</a><br>Deadline: {deadline}<br>{eligibility}<br>{summary}</div>')
        html_body = _render(''.join(compact))
        if len(html_body.encode("utf-8")) > EMAIL_HTML_BUDGET_BYTES:
            compact = [f'<p><a href="{html.escape(build_post_portal_url(p), quote=True)}">#{i} {html.escape(str(e.get("title") or "Opportunity")[:80])}</a> · {html.escape(str(e.get("deadline") or "Not stated")[:60])}</p>'
                       for i, (p, e) in enumerate(approved_items, 1)]
            html_body = _render(''.join(compact))

    return subject, html_body


def send_daily_digest_email(
    approved_items: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    all_media: Optional[List[Dict[str, Any]]] = None,
    scan_date_str: str = "",
    update_items: Optional[List[Dict[str, Any]]] = None,
    unprocessed_items: Optional[List[Dict[str, Any]]] = None,
    deferred_count: int = 0,
) -> bool:
    """Sends ONE lightweight morning briefing email containing all approved opportunities.

    Attachments (posters, PDFs, Office/HWP files) are evaluated multimodally by Gemini and their
    filenames are listed, but raw binary files are NOT attached to the email (HTML-only
    `MIMEMultipart("alternative")`), keeping the email fast, lightweight, and immune to SMTP size limits
    while providing 1-click KAIST Portal deep-links to view the original post and files.
    """
    smtp = settings.smtp_settings()
    smtp_user, smtp_pass = smtp.user, smtp.password
    recipients = get_digest_recipients()
    recipients_str = ", ".join(recipients)
    smtp_host, smtp_port = smtp.host, smtp.port

    if not smtp_pass or not smtp_user:
        print("[ERROR] SMTP_USER/SMTP_PASS not set. Keeping the digest queued instead of marking it delivered.")
        return False
    if not recipients:
        print("[ERROR] TO_EMAIL not set. Keeping the digest queued instead of marking it delivered.")
        return False

    subject, html_body = build_digest_email(
        approved_items,
        all_media,
        scan_date_str,
        update_items=update_items,
        unprocessed_items=unprocessed_items,
        deferred_count=deferred_count,
    )
    print(f"[DIGEST] Built digest HTML ({len(html_body.encode('utf-8')) / 1024:.1f} KB).")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = smtp_user
    msg["To"] = recipients_str
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    for attempt in range(1, 3):
        try:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=35) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg, from_addr=smtp_user, to_addrs=recipients)
            print(f"[DIGEST SENT] Sent the daily briefing with {len(approved_items)} opportunities to {len(recipients)} recipient(s).")
            return True
        except Exception as e:
            print(f"[WARN] SMTP attempt {attempt}/2 failed: {e}")
            if attempt == 1:
                time.sleep(5)

    print("[ERROR] Failed to send email via SMTP after 2 attempts.")
    return False


def send_cookie_expired_alert(failed_service: str = "KAIST Portal") -> None:
    """Sends an operator alert (`ALERT_EMAIL`, default `SMTP_USER`) if KAIST Portal or NewAra auth expires."""
    smtp = settings.smtp_settings()
    smtp_user, smtp_pass = smtp.user, smtp.password
    to_email = settings.alert_recipient()
    smtp_host, smtp_port = smtp.host, smtp.port

    if not smtp_pass or not smtp_user or not to_email:
        return

    greeting = settings.greeting_name()
    subject = f"[Action Required] KAIST Opportunity Scout - {failed_service} Login Failed"
    body = f"""Hello{' ' + greeting if greeting else ''},

Your daily KAIST Opportunity Scout could not authenticate to {failed_service} today (HTTP 401/403 / login page returned).

What to check:
1. Automated Kaikey sign-in (`KAIKEY_STATE`): if configured, the enrolled device credentials may have
   expired or been revoked. Re-enroll the device and update the `KAIKEY_STATE` secret.
2. Fallback session cookies (`KAIST_COOKIE` / `NEWARA_COOKIE`): replace them with fresh browser cookies
   if static cookie authentication is in use.

No notices from {failed_service} were marked as seen, so the next successful run automatically catches up from the last completed scan.
"""
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = smtp_user
    msg["To"] = to_email

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=25) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg, from_addr=smtp_user, to_addrs=[to_email])
        print(f"[ALERT SENT] Sent the {failed_service} login alert to the operator address.")
    except Exception as e:
        print(f"[WARN] Failed to send cookie expiration alert: {e}")
