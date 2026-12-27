"""KAIST Portal and NewAra endpoints, board routes and English board names."""

from typing import Any, Dict, Tuple

from .prefilter import ARA_BOARD_DISPLAY_NAMES
from .sessions import NEWARA_BASE, PORTAL_BASE


# Configuration & Endpoints
RECENTS_API = f"{PORTAL_BASE}/wz/api/board/recents"
RECENTS_DETAIL_API_TMPL = f"{PORTAL_BASE}/wz/api/board/recents/{{pstNo}}"
BOARD_DETAIL_API_TMPL = f"{PORTAL_BASE}/wz/api/board/{{boardNo}}/{{pstNo}}"
DOWNLOAD_API_TMPL = f"{PORTAL_BASE}/wz/api/board/{{boardNo}}/{{pstNo}}/download/{{atchFileNo}}"

NEWARA_ARTICLES_API = f"{NEWARA_BASE}/api/articles/"
NEWARA_ARTICLE_DETAIL_API_TMPL = f"{NEWARA_BASE}/api/articles/{{articleId}}/"
NEWARA_POST_VIEW_URL_TMPL = f"{NEWARA_BASE}/post/{{articleId}}"

# Exact KAIST Portal frontend routes for all 64 portal boards across all 5 categories:
# - Notice (ntc): /kaist/portal/board/ntc/{boardNo}
# - Academic (acd): /kaist/portal/board/acd/{boardNo}
# - Administration (adm & adm/safty): /kaist/portal/board/adm/[safty/]{boardNo}
# - Research (res, res/rule, res/menu): /kaist/portal/board/res/[rule/|menu/]{boardNo}
#   (Note: Legacy Board 35 '연구개발사업 공지사항' was unlinked from the sidebar in Feb 2025,
#    so it routes via /kaist/portal/board/res/0?boardNos=35#{pstNo} which binds #boardNos=35.)
# - General (gnr) & etc: /kaist/portal/board/gnr/{boardNo}
BOARD_PORTAL_PATHS: Dict[str, str] = {
    # Notice (ntc)
    "23": "/kaist/portal/board/ntc/23",
    "26": "/kaist/portal/board/ntc/26",
    "29": "/kaist/portal/board/ntc/29",
    "30": "/kaist/portal/board/ntc/30",
    "32": "/kaist/portal/board/ntc/32",
    "33": "/kaist/portal/board/ntc/33",
    "36": "/kaist/portal/board/ntc/36",
    "40": "/kaist/portal/board/ntc/40",
    "42": "/kaist/portal/board/ntc/42",
    "44": "/kaist/portal/board/ntc/44",
    "48": "/kaist/portal/board/ntc/48",
    "50": "/kaist/portal/board/ntc/50",
    "51": "/kaist/portal/board/ntc/51",
    "55": "/kaist/portal/board/ntc/55",
    "56": "/kaist/portal/board/ntc/56",
    "58": "/kaist/portal/board/ntc/58",
    "1020": "/kaist/portal/board/ntc/1020",
    "1021": "/kaist/portal/board/ntc/1021",
    # Academic (acd)
    "28": "/kaist/portal/board/acd/28",
    "31": "/kaist/portal/board/acd/31",
    "34": "/kaist/portal/board/acd/34",
    "45": "/kaist/portal/board/acd/45",
    "47": "/kaist/portal/board/acd/47",
    "54": "/kaist/portal/board/acd/54",
    "1018": "/kaist/portal/board/acd/1018",
    "1019": "/kaist/portal/board/acd/1019",
    # Administration (adm & adm/safty)
    "65": "/kaist/portal/board/adm/65",
    "82": "/kaist/portal/board/adm/82",
    "83": "/kaist/portal/board/adm/83",
    "84": "/kaist/portal/board/adm/84",
    "92": "/kaist/portal/board/adm/safty/92",
    "96": "/kaist/portal/board/adm/96",
    "105": "/kaist/portal/board/adm/105",
    "107": "/kaist/portal/board/adm/107",
    "148": "/kaist/portal/board/adm/safty/148",
    "149": "/kaist/portal/board/adm/safty/149",
    "1015": "/kaist/portal/board/adm/1015",
    "1016": "/kaist/portal/board/adm/1016",
    "1017": "/kaist/portal/board/adm/1017",
    "1035": "/kaist/portal/board/adm/1035",
    "1036": "/kaist/portal/board/adm/safty/1036",
    "202512050435": "/kaist/portal/board/adm/202512050435",
    # Research (res, res/rule, res/menu, and legacy board 35)
    "35": "/kaist/portal/board/res/0?boardNos=35",
    "85": "/kaist/portal/board/res/85",
    "88": "/kaist/portal/board/res/88",
    "93": "/kaist/portal/board/res/93",
    "94": "/kaist/portal/board/res/94",
    "118": "/kaist/portal/board/res/118",
    "131": "/kaist/portal/board/res/131",
    "1002": "/kaist/portal/board/res/rule/1002",
    "1003": "/kaist/portal/board/res/rule/1003",
    "1004": "/kaist/portal/board/res/rule/1004",
    "1005": "/kaist/portal/board/res/menu/1005",
    "1006": "/kaist/portal/board/res/menu/1006",
    # General (gnr) & etc
    "10": "/kaist/portal/board/gnr/10",
    "11": "/kaist/portal/board/gnr/11",
    "16": "/kaist/portal/board/gnr/16",
    "17": "/kaist/portal/board/gnr/17",
    "19": "/kaist/portal/board/gnr/19",
    "20": "/kaist/portal/board/gnr/20",
    "24": "/kaist/portal/board/gnr/24",
    "25": "/kaist/portal/board/gnr/25",
    "49": "/kaist/portal/board/gnr/49",
    "202412200327": "/kaist/portal/board/etc/202412200327",
}

MENU_NO_TO_CATEGORY_ZERO_PATH: Dict[str, str] = {
    "21": "/kaist/portal/board/ntc/0",
    "22": "/kaist/portal/board/acd/0",
    "23": "/kaist/portal/board/adm/0",
    "24": "/kaist/portal/board/res/0",
    "28": "/kaist/portal/board/gnr/0",
}


# English display names for KAIST Portal and KAIST NewAra boards (the digest never shows Korean board names).
BOARD_NAMES: Dict[str, Tuple[str, str]] = {
    "1020": ("통합공지사항", "Integrated Notice"),
    "33": ("취업", "Recruiting / Jobs"),
    "23": ("세미나/행사공지", "Seminars / Events"),
    "26": ("International Community", "International Community"),
    "28": ("장학/복지", "Scholarship / Welfare"),
    "50": ("근로장학생", "Work-Study"),
    "48": ("International Opportunities/Collaboration", "International Opportunities"),
    "56": ("창업", "Startup"),
    "47": ("리더십/인턴/상담", "Leadership / Intern / Counseling"),
    "36": ("학생동아리소개", "Student Clubs"),
    "31": ("수강/학적/논문", "Courses / Academic Records / Thesis"),
    "30": ("체육/건강관리/클리닉", "Sports / Health / Clinic"),
    "1018": ("도서관", "Library"),
    "29": ("원총/총학공지", "GSC / USC Student Union"),
    "11": ("자유게시판", "Free Board"),
    "82": ("인사", "HR Archive"),
    "107": ("시설", "Facilities"),
    "92": ("안전공지", "Safety Notice"),
    "88": ("연구자료실", "Research Data Room"),
    "51": ("제휴업체", "Affiliate Companies"),
    "45": ("생활관", "Dormitory"),
    "105": ("교무", "Academic Affairs"),
    "131": ("연구보안", "Research Security"),
    "35": ("연구개발사업 공지사항", "R&D Program Notice"),
    "85": ("특허", "Patents"),
    # KAIST NewAra boards (prefixed with `ara_`)
    **ARA_BOARD_DISPLAY_NAMES,
}
_BOARD_EN_BY_KO_NAME: Dict[str, str] = {
    ko: en for bno, (ko, en) in BOARD_NAMES.items() if not str(bno).startswith("ara_")
}


def is_newara_post(post_data: Dict[str, Any]) -> bool:
    """Returns True if `post_data` originates from KAIST NewAra (`newara.sparcs.org`)."""
    if not isinstance(post_data, dict):
        return False
    if post_data.get("_source") == "newara":
        return True
    pst_no = str(post_data.get("pstNo") or post_data.get("pst_no") or "").strip().lower()
    if pst_no.startswith("ara:"):
        return True
    board_no = str(post_data.get("boardNo") or post_data.get("board_no") or "").strip().lower()
    return board_no.startswith("ara_")


def _raw_ara_article_id(pst_no: Any) -> str:
    """Strips the `ara:` namespace prefix from a NewAra post ID (`'ara:442138' -> '442138'`)."""
    s = str(pst_no or "").strip()
    return s[4:].strip() if s.lower().startswith("ara:") else s
