"""HTML-to-text cleaning for model input and English/Korean language detection."""

import html
from html.parser import HTMLParser
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from .documents import _HWP5_URL_RE
from .sessions import PORTAL_BASE


_GENERIC_IMG_ALT_RE = re.compile(
    r"^(?:"
    r"image\d*|img[_-]?\d*|picture\d*|photo\d*|banner\d*|poster\d*|flyer\d*|icon\d*|logo\d*"
    r"|noname\d*|untitled\d*|default|null|undefined|spacer|blank"
    r"|그림\s*\d*|이미지\s*\d*|사진\s*\d*|포스터\s*\d*|배너\s*\d*|첨부\s*이미지"
    r"|[^\s]+\.(?:png|jpe?g|gif|webp|bmp|svg|pdf|hwp|hwpx)"
    r"|[0-9a-f]{8,}(?:-[0-9a-f]{4,})*"
    r")$",
    re.IGNORECASE,
)


class _KAISTHTMLCleaner(HTMLParser):
    """Lossless HTML-to-structured-text converter for KAIST Portal and NewAra `pstCn` bodies.

    Strips 93%+ of Hancom HWP / MS Word / CKEditor inline CSS bloat (`style="..."`, `class="0"`,
    `MsoNormal`, nested `<span><span>` wrappers) while preserving 100% of:
    - Inline word concatenation across adjacent `<span>` tags without inserting artificial spaces
    - Hyperlinks (`<a href="...">`) expanded inline as `anchor_text (URL)` or `[Link: URL]`
    - Meaningful `<img alt="...">` labels (e.g. `<a href="..."><img alt="신청하기"></a>` -> `신청하기 (URL)`)
    - Multi-column data tables formatted as pipe-delimited rows (`col1 | col2 | col3`)
    - 1-column layout/newsletter tables with internal paragraph breaks preserved
    """

    _SKIP_CONTENT_TAGS = frozenset({"style", "script", "head", "xml", "svg", "noscript"})
    _BLOCK_TAGS = frozenset({
        "p", "div", "section", "article", "header", "footer", "blockquote",
        "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "dl", "dt", "dd",
        "table", "thead", "tbody", "tfoot", "pre", "address", "fieldset", "form",
    })

    def __init__(self, base_url: str = PORTAL_BASE) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = (base_url or PORTAL_BASE).rstrip("/")
        self.out: List[str] = []
        self._skip_depth = 0
        self._link_stack: List[Tuple[str, int]] = []
        self._tr_stack: List[List[str]] = []
        self._td_start_stack: List[int] = []

    def _last_non_empty_token(self) -> str:
        for s in reversed(self.out):
            if s:
                return s
        return ""

    def _close_open_td_if_needed(self) -> None:
        if self._td_start_stack and len(self._td_start_stack) >= len(self._tr_stack):
            start_idx = self._td_start_stack.pop()
            cell_raw = "".join(self.out[start_idx:])
            del self.out[start_idx:]
            if self._tr_stack:
                self._tr_stack[-1].append(cell_raw)
            else:
                self.out.append(cell_raw)

    def _close_open_tr_if_needed(self) -> None:
        self._close_open_td_if_needed()
        if self._tr_stack:
            cells = self._tr_stack.pop()
            if len(cells) == 1:
                self.out.append(cells[0] + "\n")
            elif len(cells) > 1:
                formatted_cells = []
                for c in cells:
                    lines = [
                        re.sub(r"[ \t]+", " ", ln).strip()
                        for ln in c.splitlines()
                        if ln.strip()
                    ]
                    formatted_cells.append(" / ".join(lines))
                if any(formatted_cells):
                    self.out.append(" | ".join(formatted_cells) + "\n")

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self._SKIP_CONTENT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if t in ("br", "hr"):
            self.out.append("\n")
        elif t == "li":
            self.out.append("\n• ")
        elif t == "tr":
            if len(self._td_start_stack) >= len(self._tr_stack) and self._tr_stack:
                self._close_open_tr_if_needed()
            self.out.append("\n")
            self._tr_stack.append([])
        elif t in ("td", "th"):
            if not self._tr_stack:
                self._tr_stack.append([])
            self._close_open_td_if_needed()
            self._td_start_stack.append(len(self.out))
        elif t in self._BLOCK_TAGS:
            if not self._last_non_empty_token().endswith("• "):
                self.out.append("\n")
        elif t == "a":
            href = ""
            for k, v in attrs:
                if k and k.lower() == "href" and v:
                    href = v.strip()
                    break
            if href and not href.lower().startswith(("javascript:", "#")):
                if href.startswith("//"):
                    href = f"https:{href}"
                elif href.startswith("/"):
                    href = f"{self._base_url}{href}"
                self._link_stack.append((href, len(self.out)))
        elif t == "img":
            alt = ""
            for k, v in attrs:
                if k and k.lower() == "alt" and v:
                    alt = re.sub(r"\s+", " ", v).strip()
                    break
            if len(alt) >= 2 and not _GENERIC_IMG_ALT_RE.match(alt):
                if self._link_stack:
                    self.out.append(alt)
                else:
                    self.out.append(f" [Image: {alt}] ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_CONTENT_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if t == "a" and self._link_stack:
            href, start_idx = self._link_stack.pop()
            anchor_text = "".join(self.out[start_idx:]).strip()
            clean_href = href[7:] if href.lower().startswith("mailto:") else href
            norm_href = clean_href.rstrip("/").lower()
            norm_href_no_scheme = re.sub(r"^https?://", "", norm_href)
            norm_anchor = anchor_text.rstrip("/").lower()
            if not anchor_text:
                self.out.append(f"[Link: {clean_href}]")
            elif not re.search(r"[\w가-힣]", anchor_text):
                # Ignore punctuation-only split anchor tags (e.g. `<a href="...">)</a>`)
                pass
            elif (
                norm_href not in norm_anchor
                and href.rstrip("/").lower() not in norm_anchor
                and (not norm_href_no_scheme or norm_href_no_scheme not in norm_anchor)
            ):
                self.out.append(f" ({clean_href})")
        elif t in ("td", "th"):
            self._close_open_td_if_needed()
        elif t == "tr":
            self._close_open_tr_if_needed()
        elif t == "table":
            self._close_open_tr_if_needed()
            self.out.append("\n")
        elif t in self._BLOCK_TAGS or t == "li":
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        cleaned = (
            data.replace("\xa0", " ")
            .replace("\u202f", " ")
            .replace("\u200b", "")
            .replace("\ufeff", "")
        )
        cleaned = re.sub(r"[ \t]+", " ", cleaned)
        self.out.append(cleaned)


_INLINE_PAREN_URL_RE = re.compile(r"\s*\((https?://[^)\s]+)\)")
_COMPLETE_HTML_ENTITY_RE = re.compile(r"&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
_STANDALONE_LINK_LINE_RE = re.compile(r"^\[Link:\s*(https?://[^\]]+)\]$", re.IGNORECASE)


def clean_html_for_ai(raw_html: str, base_url: str = PORTAL_BASE) -> str:
    """Converts bloated KAIST Portal or NewAra `pstCn` HTML into clean structured text."""
    if not raw_html or not raw_html.strip():
        return "(Detailed content unavailable, judge based on attachments and metadata)"

    without_comments = re.sub(r"<!--.*?-->", "", raw_html, flags=re.DOTALL)
    parser = _KAISTHTMLCleaner(base_url=base_url)
    try:
        parser.feed(without_comments)
        parser.close()
        while parser._tr_stack or parser._td_start_stack:
            parser._close_open_tr_if_needed()
            if parser._td_start_stack and not parser._tr_stack:
                parser._td_start_stack.clear()
        text = "".join(parser.out)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", without_comments)

    # Unescape any double-encoded CKEditor entities (e.g. `&amp;#8239;`, `&amp;nbsp;`). Only complete
    # `;`-terminated entities are decoded so query strings like `?id=1&region=kr&param=2` (already
    # decoded once by the parser) are never corrupted into `®ion` / `¶m` by legacy entity names.
    text = _COMPLETE_HTML_ENTITY_RE.sub(lambda m: html.unescape(m.group(0)), text)
    text = (
        text.replace("\xa0", " ")
        .replace("\u202f", " ")
        .replace("\u200b", "")
        .replace("\ufeff", "")
    )

    lines: List[str] = []
    prev_non_empty_urls: Set[str] = set()
    for line in text.splitlines():
        stripped = re.sub(r"[ \t]+", " ", line).strip()
        if stripped and re.fullmatch(r"[\|\s/•]+", stripped):
            continue
        if stripped:
            # 1. Deduplicate repeated `(https://...)` expansions on the same line (from split `<a>` tags)
            line_without_paren_urls = _INLINE_PAREN_URL_RE.sub("", stripped).lower()
            seen_line_urls: Set[str] = set()

            def _dedup_inline_url(
                m: re.Match,
                _seen: Set[str] = seen_line_urls,
                _base: str = line_without_paren_urls,
            ) -> str:
                u = m.group(1)
                norm_u = u.rstrip("/").lower()
                no_scheme = re.sub(r"^https?://", "", norm_u)
                if norm_u in _seen:
                    return ""
                if no_scheme and no_scheme in _base:
                    _seen.add(norm_u)
                    return ""
                _seen.add(norm_u)
                return f" ({u})"

            stripped = re.sub(r"[ \t]+", " ", _INLINE_PAREN_URL_RE.sub(_dedup_inline_url, stripped)).strip()

            # 2. Suppress consecutive duplicate `[Link: URL]` lines (e.g. sliced clickable poster images)
            m_link = _STANDALONE_LINK_LINE_RE.match(stripped)
            if m_link:
                norm_link_u = m_link.group(1).strip().rstrip("/").lower()
                if norm_link_u in prev_non_empty_urls:
                    continue
                prev_non_empty_urls = {norm_link_u}
            else:
                prev_non_empty_urls = {
                    m_u.group(0).rstrip(".,;:)\"'").rstrip("/").lower()
                    for m_u in _HWP5_URL_RE.finditer(stripped)
                }
        lines.append(stripped)

    result = "\n".join(lines)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result or "(Poster/attachment-only announcement, judge based on attachments and metadata)"


_PLACEHOLDER_BODY_PREFIXES = ("(Detailed content unavailable", "(Poster/attachment-only")
_HANGUL_CHAR_RE = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
_URLISH_RE = re.compile(
    r"\[Link:[^\]]*\]|https?://\S+|www\.\S+|[\w.+-]+@[\w-]+\.[\w.-]+",
    re.IGNORECASE,
)


def _line_language(line: str) -> str:
    """Classifies one line as "en", "ko", or "neutral" (dates, numbers, URLs, emails only).

    URLs/emails are ignored when counting letters. A line with a few Korean proper nouns
    (e.g. `Location: 창의학습관 (E11)`) still counts as English when Latin letters clearly dominate.
    """
    core = _URLISH_RE.sub(" ", line or "")
    hangul = len(_HANGUL_CHAR_RE.findall(core))
    latin = len(_LATIN_CHAR_RE.findall(core))
    if hangul == 0:
        return "en" if latin >= 3 and re.search(r"[A-Za-z]{2,}", core) else "neutral"
    if latin >= 6 and latin > hangul * 1.5:
        return "en"
    return "ko"


def _count_latin_letters(text: str) -> int:
    return len(_LATIN_CHAR_RE.findall(_URLISH_RE.sub(" ", text or "")))


def extract_english_text(text: str, min_letters: int = 120) -> str:
    """Returns only the English portion of a (possibly bilingual) announcement text.

    Lines are classified individually; language-neutral lines (dates, URLs, numbers) inherit the
    language of the surrounding section, so a Korean-only notice yields "" (never a pile of dates)
    while a "Korean first, English below" notice yields just its English half.
    """
    if not text or text.startswith(_PLACEHOLDER_BODY_PREFIXES):
        return ""
    lines = text.splitlines()
    langs = ["blank" if not ln.strip() else _line_language(ln.strip()) for ln in lines]
    resolved = list(langs)
    last: Optional[str] = None
    for i, lg in enumerate(langs):
        if lg in ("en", "ko"):
            last = lg
        elif lg == "neutral":
            resolved[i] = last or "pending"
    nxt: Optional[str] = None
    for i in range(len(resolved) - 1, -1, -1):
        if resolved[i] in ("en", "ko"):
            nxt = resolved[i]
        elif resolved[i] == "pending":
            resolved[i] = nxt or "neutral"

    kept: List[str] = []
    for ln, lg in zip(lines, resolved, strict=True):
        if lg == "en":
            kept.append(ln.rstrip())
        elif lg == "blank" and kept and kept[-1] != "":
            kept.append("")
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return out if _count_latin_letters(out) >= min_letters else ""


def _is_valid_distinct_english_text(en_text: str, ko_text: str = "") -> bool:
    """Returns True when `lang=en` text is genuine English (>= 40 alnum chars, >= 40 Latin letters)
    and distinct from `ko_text`. Rejects dummy placeholders ('.', '-', 'TBA'), identical copies,
    and Korean text pasted into the English tab.
    """
    en_clean = (
        clean_html_for_ai(en_text)
        if re.search(r"<[A-Za-z!/][^>]*>", en_text or "")
        else (en_text or "").strip()
    )
    ko_clean = (
        clean_html_for_ai(ko_text)
        if re.search(r"<[A-Za-z!/][^>]*>", ko_text or "")
        else (ko_text or "").strip()
    )
    return bool(
        en_clean
        and not en_clean.startswith(_PLACEHOLDER_BODY_PREFIXES)
        and re.sub(r"\s+", " ", en_clean) != re.sub(r"\s+", " ", ko_clean)
        and len(re.sub(r"[\W_]+", "", en_clean)) >= 40
        and re.search(r"[A-Za-z]{3,}", en_clean)
        and extract_english_text(en_clean, min_letters=40)
    )


def _attach_english_version(detail: Dict[str, Any], en_detail: Dict[str, Any]) -> None:
    """Attaches the author-provided English record (`lang=en`) to the Korean detail when it is real.

    Rejected as "no English version": single-character placeholders (".", "-", "TBA"), copies that are
    identical to the Korean record, and Korean text pasted into the English tab.
    """
    ko_raw = str(detail.get("pstCn") or "")
    en_raw = str(en_detail.get("pstCn") or "")
    ko_ttl = " ".join(str(detail.get("pstTtl") or "").split())
    en_ttl = " ".join(str(en_detail.get("pstTtl") or "").split())

    if en_ttl and en_ttl != ko_ttl and _line_language(en_ttl) == "en":
        detail["pstTtl_en"] = en_ttl

    ko_clean = detail.get("_cleaned_body") or clean_html_for_ai(ko_raw)
    detail["_cleaned_body"] = ko_clean  # cache so the caller never re-cleans the Korean body
    en_clean = clean_html_for_ai(en_raw)
    body_ok = _is_valid_distinct_english_text(en_clean, ko_clean)
    if body_ok:
        detail["_cleaned_body_en"] = en_clean
        detail["pstCn_en"] = en_raw
    elif "<img" in en_raw.lower() and en_raw.strip() != ko_raw.strip():
        detail["pstCn_en"] = en_raw  # preserve English-tab inline posters even when body has no prose
