"""Attachment inspection: media sniffing, image dimensions, PDF hyperlink extraction, and pure-Python
text/image extraction from Office (.docx/.pptx/.xlsx) and Korean HWP/HWPX files.

Everything here operates on bytes already downloaded; nothing performs network I/O.
"""

import io
import mimetypes
import os
import re
import struct
from typing import Any, Dict, List, Optional, Set, Tuple
import xml.etree.ElementTree as ET
import zipfile
import zlib


MAX_ATTACHMENTS_TO_SCAN = 5
MAX_INLINE_IMAGES = 2
MAX_AI_MEDIA_PARTS = 3
MAX_AI_MEDIA_BYTES = 15 * 1024 * 1024  # 15 MB per-file cap for Gemini multimodal & Office extraction


def inspect_media_bytes(data: bytes, fallback_name: str = "") -> Dict[str, Any]:
    """Inspects binary magic bytes to determine the true MIME type, extension, and Gemini compatibility.

    Prevents two major KAIST Portal failure modes:
    1. Inline CKEditor `/wz/api/board/thumb/...` images return `Content-Type: application/json`
       even though the binary payload is genuine JPEG or PNG.
    2. Misnamed attachments (e.g., a `.hwpx` ZIP archive or `.hwp` OLE2 file uploaded with a
       `.png` or `.pdf` filename) would crash Gemini with `400 INVALID_ARGUMENT` if trusted by extension.
    """
    head = data[:512]
    head_stripped_lower = head.lstrip().lower()

    # 1. Genuine image formats verified by magic bytes
    if data.startswith(b"\xff\xd8\xff"):
        return {
            "mime_type": "image/jpeg",
            "ext": ".jpg",
            "is_image": True,
            "is_pdf": False,
            "is_html": False,
        }
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return {
            "mime_type": "image/png",
            "ext": ".png",
            "is_image": True,
            "is_pdf": False,
            "is_html": False,
        }
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return {
            "mime_type": "image/webp",
            "ext": ".webp",
            "is_image": True,
            "is_pdf": False,
            "is_html": False,
        }
    if data.startswith((b"GIF87a", b"GIF89a")):
        return {
            "mime_type": "image/gif",
            "ext": ".gif",
            "is_image": True,
            "is_pdf": False,
            "is_html": False,
        }

    # 2. Genuine PDF verified by `%PDF-` signature within the first 1 KB
    if data.startswith(b"%PDF-") or b"%PDF-" in data[:1024]:
        return {
            "mime_type": "application/pdf",
            "ext": ".pdf",
            "is_image": False,
            "is_pdf": True,
            "is_html": False,
        }

    # 3. HTML login/error pages (e.g. intranet 401/403 pages returned with 200 OK)
    if (
        head_stripped_lower.startswith((b"<!doctype html", b"<html", b"<?xml"))
        or b"<html" in head_stripped_lower
        or b"<body" in head_stripped_lower
    ):
        return {
            "mime_type": "text/html",
            "ext": ".html",
            "is_image": False,
            "is_pdf": False,
            "is_html": True,
        }

    # 4. Non-image, non-PDF office/archive containers (e.g. .hwpx/.docx/.xlsx/.pptx ZIP or .hwp OLE2)
    # Never mark these as is_image=True or is_pdf=True even if fallback_name was misnamed .png/.pdf!
    guessed_mime = mimetypes.guess_type(fallback_name)[0] or "application/octet-stream"
    if guessed_mime.startswith("image/") or guessed_mime == "application/pdf":
        guessed_mime = "application/octet-stream"
    _, ext = os.path.splitext(fallback_name.lower())
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ""}:
        if data.startswith(b"PK\x03\x04"):
            ext = ".zip"
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    names = zf.namelist()
                    if any(n.startswith("Contents/section") or n == "Contents/content.hpf" for n in names):
                        ext = ".hwpx"
                    elif "word/document.xml" in names:
                        ext = ".docx"
                    elif any(n.startswith("ppt/slides/") for n in names):
                        ext = ".pptx"
                    elif any(n.startswith("xl/worksheets/") or n == "xl/sharedStrings.xml" for n in names):
                        ext = ".xlsx"
            except Exception:
                pass
        elif data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            ext = ".hwp"
        else:
            ext = ".bin"

    return {
        "mime_type": guessed_mime,
        "ext": ext,
        "is_image": False,
        "is_pdf": False,
        "is_html": False,
    }


def get_image_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Extracts (width, height) from PNG, GIF, WebP, or JPEG headers in pure Python."""
    try:
        # PNG: IHDR chunk stores width and height at bytes 16..24 (big-endian uint32)
        if len(data) >= 24 and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
            w, h = struct.unpack(">II", data[16:24])
            if w > 0 and h > 0:
                return (w, h)

        # GIF: logical screen descriptor at bytes 6..10 (little-endian uint16)
        if len(data) >= 10 and data.startswith((b"GIF87a", b"GIF89a")):
            w, h = struct.unpack("<HH", data[6:10])
            if w > 0 and h > 0:
                return (w, h)

        # WebP: RIFF....WEBPVP8 / VP8L / VP8X
        if len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            chunk = data[12:16]
            if chunk == b"VP8 " and len(data) >= 30:
                w, h = struct.unpack("<HH", data[26:30])
                return (w & 0x3FFF, h & 0x3FFF)
            if chunk == b"VP8L" and len(data) >= 25:
                b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
                w = 1 + (((b1 & 0x3F) << 8) | b0)
                h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
                return (w, h)
            if chunk == b"VP8X" and len(data) >= 30:
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return (w, h)

        # JPEG: scan markers until SOF0..SOF15 (0xC0..0xCF except 0xC4, 0xC8, 0xCC)
        if len(data) >= 4 and data.startswith(b"\xff\xd8"):
            idx = 2
            n = len(data)
            while idx + 4 < n:
                if data[idx] != 0xFF:
                    idx += 1
                    continue
                while idx < n and data[idx] == 0xFF:
                    idx += 1
                if idx >= n:
                    break
                marker = data[idx]
                idx += 1
                if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
                    continue
                if idx + 2 > n:
                    break
                seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
                if seg_len < 2:
                    break
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    if idx + 7 <= n:
                        h, w = struct.unpack(">HH", data[idx + 3 : idx + 7])
                        if w > 0 and h > 0:
                            return (w, h)
                    break
                idx += seg_len
    except Exception:
        pass
    return None


# Official HWP 5.0 8-WCHAR (16-byte) inline & extended control codes in HWPTAG_PARA_TEXT (tag ID 67)
_HWP5_8WCHAR_CONTROLS = frozenset(
    {1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23}
)


def _open_hwp5_ole_reader(data: bytes) -> Optional[Tuple[bool, List[Tuple[str, int, int, int]], Any]]:
    """Parses an OLE2 Compound Document header/FAT/MiniFAT for HWP 5.0 text and BinData extraction."""
    if len(data) < 512 or data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return None
    sector_shift = struct.unpack_from("<H", data, 30)[0]
    mini_sector_shift = struct.unpack_from("<H", data, 32)[0]
    sector_size = 1 << sector_shift
    mini_sector_size = 1 << mini_sector_shift
    (
        num_fat_sectors,
        first_dir_sector,
        _,
        mini_cutoff,
        first_minifat_sector,
        num_minifat_sectors,
        first_difat_sector,
        num_difat_sectors,
    ) = struct.unpack_from("<IIIIIIII", data, 44)

    def sector_offset(sec_id: int) -> int:
        return (sec_id + 1) * sector_size

    difat = [s for s in struct.unpack_from("<109I", data, 76) if s < 0xFFFFFFFE]
    curr_difat = first_difat_sector
    for _ in range(num_difat_sectors):
        if curr_difat >= 0xFFFFFFFE:
            break
        off = sector_offset(curr_difat)
        if off + sector_size > len(data):
            break
        entries_raw = struct.unpack_from(f"<{sector_size // 4}I", data, off)
        difat.extend(s for s in entries_raw[:-1] if s < 0xFFFFFFFE)
        curr_difat = entries_raw[-1]

    fat: List[int] = []
    for fat_sec in difat[:num_fat_sectors]:
        off = sector_offset(fat_sec)
        if off + sector_size <= len(data):
            fat.extend(struct.unpack_from(f"<{sector_size // 4}I", data, off))

    def read_chain(start_sec: int, max_size: Optional[int] = None) -> bytes:
        chunks = []
        sec = start_sec
        seen: Set[int] = set()
        while sec < 0xFFFFFFFE and sec not in seen and sec < len(fat):
            seen.add(sec)
            off = sector_offset(sec)
            if off + sector_size <= len(data):
                chunks.append(data[off : off + sector_size])
            sec = fat[sec]
        raw_b = b"".join(chunks)
        return raw_b[:max_size] if max_size is not None else raw_b

    dir_bytes = read_chain(first_dir_sector)
    entries: List[Tuple[str, int, int, int]] = []
    for i in range(0, len(dir_bytes), 128):
        entry = dir_bytes[i : i + 128]
        if len(entry) < 128:
            break
        name_len = struct.unpack_from("<H", entry, 64)[0]
        obj_type = entry[66]
        if obj_type == 0 or name_len < 2:
            continue
        name = entry[: name_len - 2].decode("utf-16le", errors="ignore")
        start_sec = struct.unpack_from("<I", entry, 116)[0]
        size = struct.unpack_from("<Q", entry, 120)[0]
        if sector_size == 512:
            size &= 0xFFFFFFFF
        entries.append((name, obj_type, start_sec, size))

    root_entry = next((e for e in entries if e[1] == 5), None)
    mini_stream = read_chain(root_entry[2], root_entry[3]) if root_entry else b""
    minifat: List[int] = []
    if first_minifat_sector < 0xFFFFFFFE and num_minifat_sectors > 0:
        mf_bytes = read_chain(first_minifat_sector)
        minifat.extend(struct.unpack_from(f"<{len(mf_bytes) // 4}I", mf_bytes, 0))

    def read_stream(start_sec: int, size: int) -> bytes:
        if size < mini_cutoff and mini_stream and minifat:
            chunks = []
            sec = start_sec
            seen: Set[int] = set()
            while sec < 0xFFFFFFFE and sec not in seen and sec < len(minifat):
                seen.add(sec)
                off = sec * mini_sector_size
                chunks.append(mini_stream[off : off + mini_sector_size])
                sec = minifat[sec]
            return b"".join(chunks)[:size]
        return read_chain(start_sec, size)

    compressed = True
    for name, _, start_sec, size in entries:
        if name == "FileHeader" and size >= 40:
            fh = read_stream(start_sec, size)
            flags = struct.unpack_from("<I", fh, 36)[0]
            compressed = bool(flags & 1)
            break

    return compressed, entries, read_stream


_HWP5_URL_RE = re.compile(r"https?://[^\s;\"'<>)\x00-\x1f]+", re.IGNORECASE)


def extract_hwp5_text(data: bytes) -> str:
    """Extracts UTF-16LE paragraph text and `%hlk` hyperlink URLs from binary HWP 5.0 (OLE2) files in pure Python."""
    try:
        ole = _open_hwp5_ole_reader(data)
        if ole is None:
            return ""
        compressed, entries, read_stream = ole

        paragraphs: List[str] = []
        section_entries = sorted(
            [e for e in entries if e[0].startswith("Section")],
            key=lambda x: (
                int(m.group(1)) if (m := re.search(r"(\d+)$", x[0])) else 0,
                x[0],
            ),
        )
        for _, _, start_sec, size in section_entries:
            sec_data = read_stream(start_sec, size)
            if compressed:
                try:
                    sec_data = zlib.decompress(sec_data, -15)
                except Exception:
                    continue
            pos, n = 0, len(sec_data)
            while pos + 4 <= n:
                hdr = struct.unpack_from("<I", sec_data, pos)[0]
                pos += 4
                tid = hdr & 0x3FF
                rlen = (hdr >> 20) & 0xFFF
                if rlen == 0xFFF:
                    if pos + 4 > n:
                        break
                    rlen = struct.unpack_from("<I", sec_data, pos)[0]
                    pos += 4
                if pos + rlen > n:
                    break
                if tid == 67:  # HWPTAG_PARA_TEXT
                    rb = sec_data[pos : pos + rlen]
                    chars: List[str] = []
                    idx = 0
                    while idx + 2 <= len(rb):
                        code = struct.unpack_from("<H", rb, idx)[0]
                        idx += 2
                        if code in _HWP5_8WCHAR_CONTROLS:
                            if code == 9:
                                chars.append(" ")
                            idx += 14
                        elif code in (10, 13):
                            chars.append("\n")
                        elif code in (30, 31):
                            chars.append(" ")
                        elif 0xD800 <= code <= 0xDBFF and idx + 2 <= len(rb):
                            low = struct.unpack_from("<H", rb, idx)[0]
                            if 0xDC00 <= low <= 0xDFFF:
                                idx += 2
                                chars.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                        elif code >= 32 and not (0xD800 <= code <= 0xDFFF):
                            chars.append(chr(code))
                    line = "".join(chars).strip()
                    if line:
                        paragraphs.append(line)
                elif tid == 71 and rlen >= 12:  # HWPTAG_CTRL_HEADER (e.g. '%hlk' / b'klh%' hyperlink control)
                    rb = sec_data[pos : pos + rlen]
                    if rb[:4] in (b"klh%", b"%hlk"):
                        ctrl_txt = re.sub(r"\\([:/?=&%#])", r"\1", rb[4:].decode("utf-16le", errors="ignore"))
                        for m_url in _HWP5_URL_RE.finditer(ctrl_txt):
                            h_url = m_url.group(0).rstrip(".,;:)")
                            if not h_url:
                                continue
                            if paragraphs:
                                if h_url.rstrip("/").lower() not in paragraphs[-1].lower():
                                    paragraphs[-1] = f"{paragraphs[-1]} ({h_url})"
                            else:
                                paragraphs.append(f"[Link: {h_url}]")
                pos += rlen

        if paragraphs:
            return "\n".join(paragraphs)

        for name, _, start_sec, size in entries:
            if name == "PrvText":
                return read_stream(start_sec, size).decode("utf-16le", errors="ignore").strip()
    except Exception:
        pass
    return ""


def _natural_xml_sort_key(path_str: str) -> Tuple[int, str]:
    """Sorts XML paths like `ppt/slides/slide2.xml` before `slide10.xml`."""
    m = re.search(r"(\d+)\.xml$", path_str)
    return (int(m.group(1)) if m else 0, path_str)


def extract_embedded_office_images(
    data: bytes,
    max_images: int = 2,
    min_bytes: int = 10_000,
    min_dimension: int = 0,
) -> List[Tuple[bytes, Dict[str, Any]]]:
    """Extracts embedded poster images from `.hwpx` (`BinData/*`), `.docx`/`.pptx`/`.xlsx` (`word/media/*`, `ppt/media/*`, `xl/media/*`),
    or `.hwp` (OLE2 `BinData/BIN*`) when an announcement's poster is pasted inside an Office/HWP document.
    """
    if max_images <= 0:
        return []

    extracted: List[Tuple[bytes, Dict[str, Any]]] = []

    def _passes_poster_filter(raw_b: bytes) -> bool:
        if not (min_bytes <= len(raw_b) <= MAX_AI_MEDIA_BYTES):
            return False
        if min_dimension > 0:
            dims = get_image_dimensions(raw_b)
            if not dims or dims[0] < min_dimension or dims[1] < min_dimension:
                return False
        return True

    # 1. HWP 5.0 OLE2 Compound Document (`BIN*` streams in BinData)
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        try:
            ole = _open_hwp5_ole_reader(data)
            if ole is not None:
                compressed, entries, read_stream = ole
                bin_entries = sorted(
                    (
                        e
                        for e in entries
                        if e[1] == 2
                        and e[0].upper().startswith("BIN")
                        and 5000 <= e[3] <= MAX_AI_MEDIA_BYTES
                    ),
                    key=lambda e: e[3],
                    reverse=True,
                )
                for name, _, start_sec, size in bin_entries:
                    if len(extracted) >= max_images:
                        break
                    raw_s = read_stream(start_sec, size)
                    info = inspect_media_bytes(raw_s, fallback_name=name)
                    if not info["is_image"] and compressed:
                        try:
                            raw_s = zlib.decompress(raw_s, -15)
                            info = inspect_media_bytes(raw_s, fallback_name=name)
                        except Exception:
                            continue
                    if info["is_image"] and _passes_poster_filter(raw_s):
                        extracted.append((raw_s, info))
        except Exception:
            pass
        return extracted

    # 2. ZIP-based Office / HWPX containers (`BinData/*`, `word/media/*`, `ppt/media/*`, `xl/media/*`)
    if data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                media_infos = sorted(
                    (
                        zi
                        for zi in zf.infolist()
                        if not zi.is_dir()
                        and zi.filename.lower().startswith(("bindata/", "word/media/", "ppt/media/", "xl/media/"))
                        and min_bytes <= zi.file_size <= MAX_AI_MEDIA_BYTES
                    ),
                    key=lambda zi: zi.file_size,
                    reverse=True,
                )
                for zi in media_infos:
                    if len(extracted) >= max_images:
                        break
                    raw_img = zf.read(zi.filename)
                    info = inspect_media_bytes(raw_img, fallback_name=zi.filename)
                    if info["is_image"] and _passes_poster_filter(raw_img):
                        extracted.append((raw_img, info))
                if not extracted and "Preview/PrvImage.png" in zf.namelist():
                    raw_prv = zf.read("Preview/PrvImage.png")
                    prv_info = inspect_media_bytes(raw_prv, fallback_name="PrvImage.png")
                    if prv_info["is_image"] and _passes_poster_filter(raw_prv):
                        extracted.append((raw_prv, prv_info))
        except Exception:
            pass
    return extracted


MAX_OFFICE_TEXT_CHARS = 12000  # ~3,500 tokens so multi-page .hwp/.hwpx/.docx guidelines are never cut off before eligibility/stipend sections

_PDF_URI_RE = re.compile(rb"/URI\s*\((https?://(?:\\.|[^)\\])+)\)")
_PDF_URI_HEX_RE = re.compile(rb"/URI\s*<([0-9A-Fa-f\s]+)>")
_PDF_STREAM_RE = re.compile(rb"stream[\r\n]+(.*?)[\r\n]+endstream", re.DOTALL)
_IGNORED_PDF_URI_PREFIXES = (
    "http://www.w3.org",
    "https://www.w3.org",
    "http://ns.adobe.com",
    "https://ns.adobe.com",
    "http://purl.org",
    "https://purl.org",
    "http://schemas.openxmlformats.org",
    "https://schemas.openxmlformats.org",
    "http://schemas.microsoft.com",
    "https://schemas.microsoft.com",
    "http://iptc.org",
    "https://iptc.org",
)


def extract_pdf_uris(data: bytes, max_links: int = 10) -> List[str]:
    """Extracts clickable `/URI (https://...)` hyperlink annotations from PDF files in pure Python."""
    if not data or not (data.startswith(b"%PDF-") or b"%PDF-" in data[:1024]):
        return []

    found: List[str] = []
    seen: Set[str] = set()

    def _add_url(url: str) -> None:
        url = url.strip()
        if not url.lower().startswith(("http://", "https://")):
            return
        if any(url.lower().startswith(p) for p in _IGNORED_PDF_URI_PREFIXES):
            return
        if url not in seen:
            seen.add(url)
            found.append(url)

    def _collect_from_buffer(buf: bytes) -> None:
        for m in _PDF_URI_RE.finditer(buf):
            if len(found) >= max_links:
                return
            raw_u = m.group(1).replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\")
            _add_url(raw_u.decode("utf-8", errors="ignore"))
        for m in _PDF_URI_HEX_RE.finditer(buf):
            if len(found) >= max_links:
                return
            hex_str = re.sub(rb"\s+", b"", m.group(1))
            if len(hex_str) % 2:
                hex_str += b"0"
            try:
                _add_url(bytes.fromhex(hex_str.decode("ascii")).decode("utf-8", errors="ignore"))
            except ValueError:
                continue

    _collect_from_buffer(data)
    if len(found) < max_links:
        for sm in _PDF_STREAM_RE.finditer(data):
            if len(found) >= max_links:
                break
            s_bytes = sm.group(1)
            if len(s_bytes) > 512 * 1024:
                continue
            for wbits in (15, -15):
                try:
                    # decompressobj tolerates a final data byte swallowed by the lazy `endstream` match
                    decomp = zlib.decompressobj(wbits).decompress(s_bytes, 4 * 1024 * 1024)
                except Exception:
                    continue
                if decomp:
                    if b"/URI" in decomp:
                        _collect_from_buffer(decomp)
                    break
    return found


def _extract_xml_paragraphs_and_tables(
    root: ET.Element,
    rels_map: Optional[Dict[str, str]] = None,
    is_hwpx: bool = False,
) -> List[str]:
    """Reconstructs intact paragraphs and pipe-delimited table rows from `.docx` or `.hwpx` XML.

    Prevents `root.itertext()` from splitting inline `<w:r><w:t>` / `<hp:run><hp:t>` runs
    across separate lines and expands external hyperlink targets from `word/_rels/document.xml.rels`,
    Word `<w:fldSimple>` / `<w:instrText>` `HYPERLINK` field codes, or HWPX fields.
    """
    buf: List[str] = []
    instr_buf: List[str] = []
    hwpx_link_buf: List[str] = []

    def _append_extracted_urls(raw_source: str, para_start_idx: int) -> None:
        para_text = "".join(buf[para_start_idx:]).strip()
        for m_url in _HWP5_URL_RE.finditer(raw_source):
            h_url = m_url.group(0).rstrip(".,;:)\"'\\")
            if not h_url or any(h_url.lower().startswith(p) for p in _IGNORED_PDF_URI_PREFIXES):
                continue
            if not para_text:
                buf.append(f"[Link: {h_url}]")
                para_text = f"[Link: {h_url}]"
            elif h_url.rstrip("/").lower() not in para_text.lower():
                buf.append(f" ({h_url})")
                para_text += f" ({h_url})"

    def _flush_paragraph_urls(para_start_idx: int) -> None:
        if not is_hwpx and instr_buf:
            raw_instr = "".join(instr_buf)
            instr_buf.clear()
            if "hyperlink" in raw_instr.lower():
                _append_extracted_urls(raw_instr, para_start_idx)
        if is_hwpx and hwpx_link_buf:
            raw_hwpx = re.sub(r"\\([:/?=&%#])", r"\1", " ".join(hwpx_link_buf))
            hwpx_link_buf.clear()
            _append_extracted_urls(raw_hwpx, para_start_idx)

    def _walk(el: ET.Element, in_tc: bool = False, para_start_idx: int = 0) -> None:
        local = el.tag.rsplit("}", 1)[-1]
        if local == "t":
            if el.text:
                txt = el.text
                if is_hwpx:
                    if txt.strip().startswith(("그림입니다.", "원본 그림의 이름:", "원본 그림의 크기:")):
                        return
                    if "\\:" in txt:
                        txt = re.sub(r"\\([:/?=&%#])", r"\1", txt)
                buf.append(txt)
            return
        if not is_hwpx and local == "instrText":
            if el.text:
                instr_buf.append(el.text)
            return

        if local == "tab":
            buf.append(" ")
        elif local in ("br", "cr", "lineBreak"):
            buf.append("\n")
        elif local in ("tbl", "table"):
            buf.append("\n")
            for ch in el:
                _walk(ch, in_tc=False, para_start_idx=len(buf))
            buf.append("\n")
            return
        elif local == "hyperlink":
            rel_id = ""
            for k, v in el.attrib.items():
                if (k.endswith("}id") or k == "id") and v:
                    rel_id = v
                    break
            start_idx = len(buf)
            for ch in el:
                _walk(ch, in_tc=in_tc, para_start_idx=para_start_idx)
            anchor = "".join(buf[start_idx:]).strip()
            target_url = (rels_map or {}).get(rel_id, "")
            if target_url:
                if not anchor:
                    buf.append(f"[Link: {target_url}]")
                elif target_url.rstrip("/").lower() not in anchor.lower():
                    buf.append(f" ({target_url})")
            return
        elif not is_hwpx and local == "fldSimple":
            instr_val = ""
            for k, v in el.attrib.items():
                if (k.endswith("}instr") or k == "instr") and v:
                    instr_val = v.strip()
                    break
            start_idx = len(buf)
            for ch in el:
                _walk(ch, in_tc=in_tc, para_start_idx=para_start_idx)
            if "hyperlink" in instr_val.lower():
                _append_extracted_urls(instr_val, start_idx)
            return
        elif is_hwpx and local == "stringParam" and el.attrib.get("name") in ("Path", "Command"):
            val = (el.text or "").strip()
            if val:
                hwpx_link_buf.append(val)
            return

        next_in_tc = True if local == "tc" else in_tc
        next_para_start = len(buf) if local == "p" else para_start_idx
        for ch in el:
            _walk(ch, in_tc=next_in_tc, para_start_idx=next_para_start)

        if local == "p":
            if instr_buf or hwpx_link_buf:
                _flush_paragraph_urls(next_para_start)
            buf.append(" " if in_tc else "\n")
        elif local == "tc":
            buf.append(" | ")
        elif local == "tr":
            buf.append("\n")

    _walk(root, in_tc=False, para_start_idx=0)
    if instr_buf or hwpx_link_buf:
        _flush_paragraph_urls(0)
    lines: List[str] = []
    for raw_ln in "".join(buf).splitlines():
        cleaned = re.sub(r"[ \t]+", " ", raw_ln).strip()
        cleaned = re.sub(r"^(?:\|\s*)+|(?:\s*\|)+$", "", cleaned).strip()
        if not cleaned:
            continue
        if is_hwpx and cleaned.startswith(("그림입니다.", "원본 그림의 이름:", "원본 그림의 크기:")):
            continue
        lines.append(cleaned)
    return lines


def extract_office_attachment_text(data: bytes, filename: str = "") -> str:
    """Extracts readable text from `.hwp` (OLE2 HWP 5.0), `.hwpx` (OWPML ZIP), `.docx`, `.pptx`, or `.xlsx` files."""
    # 1. HWP 5.0 OLE2 Compound Document
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return extract_hwp5_text(data)[:MAX_OFFICE_TEXT_CHARS]

    # 2. ZIP-based Office / HWPX containers (.hwpx, .docx, .pptx, .xlsx)
    if data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
                # Check for HWPX (Contents/section*.xml)
                section_xmls = sorted(
                    (n for n in names if n.startswith("Contents/section") and n.endswith(".xml")),
                    key=_natural_xml_sort_key,
                )
                if section_xmls:
                    lines: List[str] = []
                    for sec_name in section_xmls:
                        root = ET.fromstring(zf.read(sec_name))
                        lines.extend(_extract_xml_paragraphs_and_tables(root, is_hwpx=True))
                    if lines:
                        return "\n".join(lines)[:MAX_OFFICE_TEXT_CHARS]
                    if "Preview/PrvText.txt" in names:
                        return zf.read("Preview/PrvText.txt").decode("utf-8", errors="ignore").strip()[:MAX_OFFICE_TEXT_CHARS]

                # Check for DOCX (word/document.xml + optional word/_rels/document.xml.rels)
                if "word/document.xml" in names:
                    rels_map: Dict[str, str] = {}
                    if "word/_rels/document.xml.rels" in names:
                        try:
                            rels_root = ET.fromstring(zf.read("word/_rels/document.xml.rels"))
                            for rel_el in rels_root.iter():
                                if rel_el.tag.endswith("}Relationship") or rel_el.tag == "Relationship":
                                    r_id = (rel_el.attrib.get("Id") or "").strip()
                                    t_url = (rel_el.attrib.get("Target") or "").strip()
                                    if r_id and t_url.startswith(("http://", "https://")):
                                        rels_map[r_id] = t_url
                        except Exception:
                            pass
                    root = ET.fromstring(zf.read("word/document.xml"))
                    lines = _extract_xml_paragraphs_and_tables(root, rels_map=rels_map, is_hwpx=False)
                    return "\n".join(lines)[:MAX_OFFICE_TEXT_CHARS]

                def _extract_rels_urls(rels_path: str) -> List[str]:
                    if rels_path not in names:
                        return []
                    urls: List[str] = []
                    try:
                        r_root = ET.fromstring(zf.read(rels_path))
                        for r_el in r_root.iter():
                            if r_el.tag.endswith("}Relationship") or r_el.tag == "Relationship":
                                t_url = (r_el.attrib.get("Target") or "").strip()
                                if (
                                    t_url.startswith(("http://", "https://"))
                                    and not any(t_url.lower().startswith(p) for p in _IGNORED_PDF_URI_PREFIXES)
                                    and t_url not in urls
                                ):
                                    urls.append(t_url)
                    except Exception:
                        pass
                    return urls

                # Check for PPTX (ppt/slides/slide*.xml + optional ppt/slides/_rels/slide*.xml.rels)
                slide_xmls = sorted(
                    (n for n in names if n.startswith("ppt/slides/slide") and n.endswith(".xml")),
                    key=_natural_xml_sort_key,
                )
                if slide_xmls:
                    slides_out: List[str] = []
                    for idx, s_name in enumerate(slide_xmls, 1):
                        root = ET.fromstring(zf.read(s_name))
                        tokens = [
                            el.text.strip()
                            for el in root.iter()
                            if el.tag.endswith("}t") and (el.text or "").strip()
                        ]
                        s_base = os.path.basename(s_name)
                        s_links = _extract_rels_urls(f"ppt/slides/_rels/{s_base}.rels")
                        slide_txt = " ".join(tokens)
                        for u in s_links:
                            if u.rstrip("/").lower() not in slide_txt.lower():
                                tokens.append(f"({u})")
                        if tokens:
                            slides_out.append(f"[Slide {idx}] " + " ".join(tokens))
                    if slides_out:
                        return "\n".join(slides_out)[:MAX_OFFICE_TEXT_CHARS]

                # Check for XLSX (xl/sharedStrings.xml + xl/worksheets/sheet*.xml + optional _rels)
                sheet_xmls = sorted(
                    (n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
                    key=_natural_xml_sort_key,
                )
                if sheet_xmls or "xl/sharedStrings.xml" in names:
                    shared_strings: List[str] = []
                    if "xl/sharedStrings.xml" in names:
                        ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                        for elem in ss_root.iter():
                            if elem.tag.endswith("}si") or elem.tag == "si":
                                val = "".join(elem.itertext()).strip()
                                shared_strings.append(val)

                    rows_out: List[str] = []
                    sheet_links: List[str] = []
                    for sh_name in sheet_xmls[:5]:
                        sh_base = os.path.basename(sh_name)
                        for u in _extract_rels_urls(f"xl/worksheets/_rels/{sh_base}.rels"):
                            if u not in sheet_links:
                                sheet_links.append(u)
                        sh_root = ET.fromstring(zf.read(sh_name))
                        for row_el in sh_root.iter():
                            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                                continue
                            row_vals: List[str] = []
                            for c_el in row_el:
                                if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                                    continue
                                c_type = c_el.attrib.get("t", "")
                                cell_text = ""
                                if c_type == "inlineStr":
                                    cell_text = "".join(c_el.itertext()).strip()
                                else:
                                    for ch in c_el:
                                        if ch.tag.endswith("}v") or ch.tag == "v":
                                            raw_v = (ch.text or "").strip()
                                            if c_type == "s" and raw_v.isdigit():
                                                s_idx = int(raw_v)
                                                if 0 <= s_idx < len(shared_strings):
                                                    cell_text = shared_strings[s_idx]
                                            else:
                                                cell_text = raw_v
                                            break
                                if cell_text:
                                    row_vals.append(re.sub(r"\s+", " ", cell_text))
                            if row_vals:
                                rows_out.append(" | ".join(row_vals))
                            if sum(len(r) for r in rows_out) >= MAX_OFFICE_TEXT_CHARS:
                                break
                    joined_rows = "\n".join(rows_out)
                    for u in sheet_links:
                        if u.rstrip("/").lower() not in joined_rows.lower():
                            rows_out.append(f"[Link: {u}]")
                    if rows_out:
                        return "\n".join(rows_out)[:MAX_OFFICE_TEXT_CHARS]
                    if shared_strings:
                        return "\n".join(s for s in shared_strings if s)[:MAX_OFFICE_TEXT_CHARS]
        except Exception:
            pass
    return ""
