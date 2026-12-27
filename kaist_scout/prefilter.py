"""KAIST Portal & NewAra 4-Stage Deterministic Pre-Filter.

Stages 1–3 (board whitelist, global closed tags, immutable eligibility & board/topic exclusions)
run in `should_process_announcement` (and `should_process_ara_announcement` /
`is_ara_closed_by_author_comment`); Stage 4 (cross-board / cross-platform / repost title
canonicalization and duplicate ranking) is provided by `canonicalize_title` and
`select_best_duplicate_candidate_key`.

The rules were derived from and checked against historical campus-internal posts, which are not
included in this repository:
- 8,947 KAIST Portal announcements (all 64 Portal boards, 2024.09.01–2026.10.11)
- 8,641 KAIST NewAra announcements (all 17 NewAra boards, 2024.10.01–2026.10.21)

They run locally in under 1 ms per title, before any attachment download or Gemini quota consumption.
"""

import re
from typing import Any, Dict, List, Set, Tuple, Union


# ==============================================================================
# STAGE 1A: Whitelisted KAIST Portal Opportunity-Bearing Boards (25 Boards)
# All 39 Tier D boards (IT서비스, 경조사, 연구관리 Q&A, 유실물게시판, 작업 공지, etc.)
# showed no student opportunities in the 2024–2026 sample and are excluded at Stage 1.
# ==============================================================================
ALLOWED_BOARD_NOS: Set[str] = {
    # Tier A: Core Opportunity Boards (10 boards)
    "1020",  # 통합공지사항 (Integrated Notice)
    "33",    # 취업 (Recruiting / Job)
    "23",    # 세미나/행사공지 (Seminar / Events)
    "26",    # International Community
    "28",    # 장학/복지 (Scholarship / Welfare)
    "50",    # 근로장학생 (Part-time Work-Study)
    "48",    # International Opportunities/Collaboration
    "56",    # 창업 (StartUp)
    "47",    # 리더십/인턴/상담 (Leadership / Intern / Counseling)
    "36",    # 학생동아리소개 (Student Club)

    # Tier B: Secondary / Campus-Life Opportunity Boards (5 boards)
    "31",    # 수강/학적/논문 (Lecture / Academic / Paper)
    "30",    # 체육/건강관리/클리닉 (Sports & Health / Clinic)
    "1018",  # 도서관 (Library)
    "29",    # 원총/총학공지 (GSC / USC Student Union Notice)
    "11",    # 자유게시판 (Discussions / Free Board)

    # Tier C: Low-Rate / Niche Opportunity Boards (10 boards)
    "82",    # 인사 (H.R Archive — hosts external literature/R&D/invention contests)
    "107",   # 시설 (Facility — hosts annual SCHOOL FARM 무료분양 신청안내)
    "92",    # 안전공지 (Safety Notice — hosts Safety Design Contests & Lab Safety Talk)
    "88",    # 연구자료실 (Research Data Room — hosts AI Co-Scientist Challenge, WISET, etc.)
    "51",    # 제휴업체 (Affiliate Companies — hosts Jeju Retreat, Workation, discounts)
    "45",    # 생활관 (Dormitory — hosts paid move-in/out student assistant jobs)
    "105",   # 교무 (Academic Faculty Affairs — hosts Brain Pool+ & Research Upscaling)
    "131",   # 연구보안 (Research Security — hosts Security Idea Contests)
    "35",    # 연구개발사업 공지사항 (R&D Project Notice — hosts Physician-Scientist grants)
    "85",    # 특허 (Patent — historical Campus Patent Universiade contests)
}


# ==============================================================================
# STAGE 1B: Whitelisted KAIST NewAra Opportunity-Bearing Boards (9 Boards)
# Excluded at Stage 1 (7 zero-opportunity boards + 1 dead mirror):
# - ara_1  (portal-notice): dead since 2026-06-09 and 100% redundant with KAIST Portal
# - ara_4  (market): 0/500 opportunities (100% P2P secondhand item buying/selling)
# - ara_5  (facility-feedback): 0/5 opportunities (100% cafeteria complaints)
# - ara_10 (newara-feedback): 0/8 opportunities (100% Ara/OTL bug reports)
# - ara_13 (real-estate): 0/500 opportunities (100% off-campus room sublets/leases)
# - ara_14 (with-school): 0/19 opportunities (100% facility petitions)
# - ara_20 (course-articles-internal): 0/2 opportunities (anonymous course chat)
# - ara_21 (major-articles-internal): 0/2 opportunities (anonymous major chat)
# ==============================================================================
ARA_BOARD_ID_TO_SLUG: Dict[int, str] = {
    1: "portal-notice",
    2: "students-group",
    3: "wanted",
    4: "market",
    5: "facility-feedback",
    7: "talk",
    8: "ara-notice",
    10: "newara-feedback",
    11: "facility-notice",
    12: "club",
    13: "real-estate",
    14: "with-school",
    17: "kaist-news",
    18: "external-company-advertisement",
    19: "poster",
    20: "course-articles-internal",
    21: "major-articles-internal",
}
ARA_SLUG_TO_BOARD_ID: Dict[str, int] = {slug: bid for bid, slug in ARA_BOARD_ID_TO_SLUG.items()}

ARA_BOARD_DISPLAY_NAMES: Dict[str, Tuple[str, str]] = {
    "ara_1": ("포탈공지", "Ara • Portal Notice"),
    "ara_2": ("학생 단체", "Ara • Students Group"),
    "ara_3": ("구인구직", "Ara • Wanted / Recruitment"),
    "ara_4": ("장터", "Ara • Market"),
    "ara_5": ("입주 업체 피드백", "Ara • Facility Feedback"),
    "ara_7": ("자유게시판", "Ara • Free Talk"),
    "ara_8": ("운영진 공지", "Ara • Staff Notice"),
    "ara_10": ("아라 피드백", "Ara • Ara Feedback"),
    "ara_11": ("입주 업체 공지", "Ara • Facility Notice"),
    "ara_12": ("동아리", "Ara • Club"),
    "ara_13": ("부동산", "Ara • Real Estate"),
    "ara_14": ("학교에게 전합니다", "Ara • Messages to the School"),
    "ara_17": ("카이스트 뉴스", "Ara • KAIST News"),
    "ara_18": ("외부 업체 홍보", "Ara • External Promotions"),
    "ara_19": ("포스터", "Ara • Poster"),
    "ara_20": ("과목 게시판", "Ara • Course Board"),
    "ara_21": ("전공 게시판", "Ara • Major Board"),
}

ALLOWED_ARA_BOARD_IDS: Tuple[int, ...] = (2, 3, 7, 8, 11, 12, 17, 18, 19)
ALLOWED_ARA_BOARD_NOS: Set[str] = {f"ara_{bid}" for bid in ALLOWED_ARA_BOARD_IDS}


# ==============================================================================
# STAGE 2: Global Closed / Expired Recruitment Patterns (Portal & NewAra)
# Matches explicit closed/filled markers prepended or appended by authors.
# NEVER matches active deadline reminders like "(~9/16 마감)" or "(오늘 마감!)".
# ==============================================================================
GLOBAL_CLOSED_PATTERNS: List[str] = [
    "[마감]",
    "(마감)",
    "[모집마감]",
    "(모집마감)",
    "[지원마감]",
    "[신청마감]",
    "(신청마감)",
    "[모집완료]",
    "[구인완료]",
    "[마감-도서관]",
    "[도서관-마감]",
    "(마감 완료)",
    "[조기마감]",
    "[마감되었습니다]",
    "(마감되었습니다)",
    "마감되었습니다.",
    "[ISSS]마감",
    "[ISSS] 마감-",
    "[Closed]",
    "(Closed)",
    "[CLOSED]",
    "(END)",
]

# Bare delimiter-followed closed prefixes (`마감_`, `마감/`, `마감 /`, `마감-`, `Closed-`)
# Must be anchored at the start of the title (or immediately after leading `[...]`/`(...)` tags)
# so they never false-positive on mid-title deadline notes (`신청마감-10/25`) or English
# technical phrases (`Closed-Loop`, `Closed-Beta`, `Closed-Form`, `Closed-Source`, etc.).
GLOBAL_CLOSED_PREFIX_RE = re.compile(
    r"^(?:\s*[\[\(【<][^\]\)】>]+[\]\)】>]\s*)*"
    r"(?P<tag>(?:모집|신청|지원|접수)?\s*마감\s*[_/\-]|Closed\s*-(?!\s*(?:Loop|Form|Beta|Source|System|Captioned|End|Circuit|Set|World|Mind|Door)\b))",
    re.IGNORECASE,
)

# NewAra Stage 2 Closed/Completed Title Regex (derived from 8,641 NewAra posts)
ARA_STAGE2_CLOSED_TITLE_RE = re.compile(
    r"("
    # 1. Explicit polite completion phrases anywhere in title:
    r"(?:마감|종료)\s*되었습니다|"
    # 2. Leading closed/completed marker at start of title:
    r"^\s*[\[\(\<\{]?\s*(?:모집\s*|신청\s*|접수\s*|구인\s*|실험\s*|참가자\s*|피험자\s*|신규\s*모집\s*|조기\s*|임시\s*|선착순\s*)?(?:마감|종료|완료)(?:됨|되었습니다|됐습니다|합니다|!!)?\s*(?:[\]\)\>\}_\-:/]|\[)|"
    r"^\s*마감\s*[\]\)\>\}\-:/\[]|"
    # 3. Bracketed/parenthesized standalone closed tag anywhere in title:
    r"[\[\(\<\{]\s*(?:모집\s*|신청\s*|접수\s*|구인\s*|실험\s*|실험\s*구인\s*|참가자\s*|피험자\s*|피험자\s*모집\s*|신규\s*모집\s*|조기\s*|임시\s*|선착순\s*|판매\s*|거래\s*|예약\s*|무료\s*나눔\s*|나눔\s*|계약\s*|마감\s*)?(?:마감|종료|완료|중단)(?:됨|되었습니다|됐습니다|합니다|!!)?\s*[\]\)\>\}]|"
    # 4. Slash-separated closed tag inside brackets: e.g. [마감/1시간], [실험 참가자 모집/마감]
    r"[\[\(]\s*마감\s*/|/\s*마감\s*[\]\)]|"
    # 5. Unbracketed "모집 완료", "모집 종료", "구인 완료", "판매 완료", "거래 완료" (not preceded by date/time):
    r"(?<![0-9시분일월])\b(?:모집|구인|판매|거래|계약|나눔)\s*(?:종료|완료|중단)(?:되었습니다|됐습니다|_|\b)|"
    # 6. Trailing closed marker at end of title: e.g. "- 마감", "//마감//", "_마감", "모집합니다. 마감"
    r"(?:[\-_/\s]|//)마감(?://)?\s*$|"
    # 7. English closed/sold tags in brackets/parens:
    r"[\[\(\<\{]\s*(?:sold\s*out|sold|closed)\s*[\]\)\>\}]"
    r")",
    re.IGNORECASE,
)

# NewAra Stage 2 Author Self-Comment Closure Regex (checked when comment_count > 0 and comment author == article author)
ARA_AUTHOR_COMMENT_CLOSED_RE = re.compile(
    r"(마감\s*되었습니다|마감\s*됐습니다|모집(?:이)?\s*(?:마감|완료|종료|중단)\s*되었습니다|모집\s*마감합니다|구인\s*완료되었습니다|모든\s*피험자\s*모집이\s*완료)",
    re.IGNORECASE,
)

# Guard against partial closures ("1차 마감되었습니다, 2차 진행 중") or reopenings ("취소자 발생으로 추가 모집합니다")
ARA_AUTHOR_COMMENT_REOPEN_OR_PARTIAL_RE = re.compile(
    r"(?:1차|얼리버드|사전\s*신청|추가\s*모집|추가모집|재모집|진행\s*중|신청\s*가능|지원\s*가능|여석|취소자|연장)",
    re.IGNORECASE,
)


def is_ara_deleted(obj: Any) -> bool:
    """Returns True if a NewAra article, comment, or attachment is genuinely soft-deleted.

    NewAra's Django `SoftDeleteModel` uses `'0001-01-01T08:27:52+08:27:52'` (`datetime.min` in Asia/Seoul LMT)
    as the sentinel for *non-deleted* rows so MySQL composite unique indexes include active rows.
    """
    if not isinstance(obj, dict):
        return True
    del_at = str(obj.get("deleted_at") or "").strip()
    if del_at and not del_at.startswith("0001-"):
        return True
    why = obj.get("why_hidden")
    if isinstance(why, list) and "DELETED_CONTENT" in why:
        return True
    return False


def strip_stage2_closed_markers(title: str) -> str:
    """Strips Stage 2 closed/completed markers from a title so a closed copy on one board can still
    match its unedited sibling cross-post on another board."""
    s = " ".join((title or "").split())
    if not s:
        return ""
    for pat in GLOBAL_CLOSED_PATTERNS:
        s = s.replace(pat, " ")
    s = ARA_STAGE2_CLOSED_TITLE_RE.sub(" ", s)
    s = GLOBAL_CLOSED_PREFIX_RE.sub(" ", s)
    return " ".join(s.split())


def is_ara_closed_by_author_comment(article_detail: Dict[str, Any]) -> Tuple[bool, str]:
    """Checks whether the author of a NewAra article posted a closure comment on their own article.

    Compares `comment.created_by.id == article.created_by.id` (which works for both real-name/nickname
    posts and anonymous `name_type == 2` posts where NewAra assigns a per-article SHA-224 author hash,
    while never matching a third-party anonymous commenter). Ignores deleted/hidden comments, partial
    closures ("1차 마감되었습니다, 2차 진행 중"), and closures superseded by a later reopening comment.
    """
    if not isinstance(article_detail, dict):
        return False, ""
    art_cb = article_detail.get("created_by")
    if not isinstance(art_cb, dict):
        return False, ""
    art_author_id = str(art_cb.get("id") or "").strip()
    if not art_author_id:
        return False, ""

    def _iter_comments(comments_list: Any) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        if not isinstance(comments_list, list):
            return out
        for c in comments_list:
            if isinstance(c, dict):
                out.append(c)
                nested = c.get("comments")
                if isinstance(nested, list):
                    out.extend(_iter_comments(nested))
        return out

    closed_reason = ""
    for c in _iter_comments(article_detail.get("comments")):
        if c.get("is_hidden") or is_ara_deleted(c):
            continue
        c_cb = c.get("created_by")
        if not isinstance(c_cb, dict):
            continue
        if str(c_cb.get("id") or "").strip() != art_author_id:
            continue
        content = " ".join(str(c.get("content") or "").split())
        if not content:
            continue
        if ARA_AUTHOR_COMMENT_REOPEN_OR_PARTIAL_RE.search(content):
            closed_reason = ""
            continue
        m = ARA_AUTHOR_COMMENT_CLOSED_RE.search(content)
        if m:
            closed_reason = f"Stage 2 — Closed by author self-comment ({m.group(0)!r})"
    return (True, closed_reason) if closed_reason else (False, "")


# ==============================================================================
# STAGE 3A: KAIST Portal Board-Specific Deterministic Exclusion Substrings
# Derived from and checked against 8,947 posts (2024.09.01–2026.10.11).
# ==============================================================================
BOARD_EXCLUSION_PATTERNS: Dict[str, List[str]] = {
    # Tier A Boards
    "1020": [
        # 1. Condolences & Obituaries
        "[부고]", "부고 :", "별세하셨기에", "[obituary]",
        # 2. IT / Network / Wi-Fi / System Maintenance
        "작업 안내]", "중단 안내]", "점검 안내]", "일시 중단 안내", "서비스 일시 중단", "시스템 점검",
        "네트워크 작업", "서비스 중단", "무선랜(Wi-Fi)",
        # 3. Campus Construction, Tree Pruning, Asbestos, Cranes, Traffic/Elevator Control
        "공사 안내", "공사안내", "보수공사", "수목 전정", "해체.제거", "해체·제거", "크레인 작업",
        "통제 안내", "불가 안내", "승강기 교체",
        # 4. Power, Water, Heating, Cooling, Gas Outages & Trial Runs
        "정전 안내", "단수 안내", "중단안내", "공급중단", "난방 가동", "냉방 가동", "시험가동",
        "실내 적정온도", "순환버스 노선",
        # 5. Pest Control, Disinfection & Facility Cleaning
        "소독 안내", "소독안내", "소독 일정", "소독 작업", "소독 실시", "방제 안내", "유충구제", "대청소",
        # 6. Mandatory Health Checkups & Reserve Forces / Civil Defense
        "건강검진", "예비군", "민방위", "헌혈버스",
        # 7. Lost & Found / Abandoned Bikes
        "습득물", "분실물", "방치자전거",
        # 8. Pure Store/Cafeteria/Facility Closures & Operating Hours
        "휴무 안내", "휴무안내", "휴점 안내", "휴관 안내", "휴관일", "단축운영", "운영시간 변경",
        "영업시간", "요일제 시행", "고객만족도 조사", "버스 운행 안내",
        # 9. Mandatory Compliance, Audits, Regulations & Year-End Tax
        "폭력예방교육", "개인정보 보호교육", "보안점검의 날", "특정감사",
        "제·개정", "개정(안) 공고", "연말정산", "강의평가", "[녹화본 안내]", "KAIST 교수 대상",
        "전동킥보드", "학점 인정을 위한", "인성/리더십 프로그램 개설 안내", "추가 개설 안내",
        # 10. Faculty-Only / Staff-Only HR Notices
        "교원 정년", "교원 승진", "전임직", "신규임용 교원", "근속 후보자",
    ],
    "33": [
        "시스템 점검 안내", "서비스 일시 중단",
    ],
    "23": [
        "투표 결과 공고", "당선 공고",
    ],
    "26": [
        "Alien Registration", "외국인등록", "Biometrics Registration",
        "Shuttle Bus Operation", "버스 운행 안내",
        "Health Check-up", "Medical Check-up", "건강검진",
        "폭력예방교육", "Violence Prevention", "Sexual Harassment and Sexual Violence",
        "Narcotics Prevention", "보이스피싱 범죄 예방",
        "Early Parcel Reception", "택배 사전 수령",
        "자리 비움 안내", "Office Closed", "Selected Countries for",
    ],
    "28": [
        "지급 안내", "지급안내", "지급 지연 안내", "학사학자금 지급_",
        "학과우등장학생 선발 및 장학금 지급 안내", "학사학자금 지급을 위한 계좌등록 안내",
        "학자금대출 신청", "학자금 대출 신청", "학자금대출 실행", "학자금대출 금리", "대출 안내",
        "상환 안내", "상환제도", "의무상환",
        "건강보험", "학생건강보험조합", "진료비 청구", "탈퇴 신청",
        "예비군", "폭력예방교육",
    ],
    "50": [],
    "48": [
        "수기 공모전 수상작", "최종 선발 결과", "선발 결과 공고",
        "대학 실무자", "대학 국제화 업무 맞춤형",
    ],
    "56": [
        '바이오 스퀘어" 입주기업 모집', "창업보육센터 입주기업", "지식산업센터 입주기업",
    ],
    "47": [
        "미진행 안내", "학점 인정을 위한", "석사리더십강좌", "인성/리더십 프로그램 개설 안내",
        "센터 이전 안내", "상담실 이전", "휴무 안내",
    ],
    "36": [],

    # Tier B Boards
    "31": [
        "수강신청 안내", "수강신청 일정", "수강신청 변경기간", "수강신청 관련 사항", "수강신청 추첨결과",
        "수강취소", "원격수강 안내", "재수강 관련 안내", "수강변경",
        "성적 이관 완료", "성적관련 일정", "성적표 제출 안내", "성적처리", "성적 입력", "성적공시", "성적 열람",
        "휴학 및 복학", "휴·복학", "복학 안내", "휴학 안내", "재입학 신청",
        "전과 신청 안내", "전일제/시간제 변경", "포기신청 안내", "부전공 신청/취소", "학제전공 신청/취소",
        "전공 이수 신청 및 취소", "학과신청 안내",
        "학점인정시험", "학점인정 및 면제", "기이수 학점 신청", "기초필수 과목 배정", "추가 개설 안내",
        "졸업확정 시점", "조기졸업 신청", "국/영문성명 확인", "수료증 발급", "학위논문 심사위원회",
        "졸업신청", "학위수여식", "학위청구논문", "논문 제출",
        "등록금 납부", "등록금 수납", "분할납부",
        "학적변동", "자퇴", "제적", "연락처(휴대전화번호/이메일) 확인",
        "예비군", "폭력예방교육", "강의평가", "계절학기 개설", "수업일수",
    ],
    "30": [
        "휴관 안내", "휴관일", "휴무 안내", "휴장 안내",
        "보수공사", "공사 안내", "임시휴관", "샤워장 이용 제한", "단축운영", "운영시간 안내",
        "국민건강보험", "건강검진 안내", "생활관 입사용 건강검진", "헌혈버스",
        "검역 안내", "감염병 위기경보", "건강 뉴스레터",
    ],
    "1018": [
        "휴관 안내", "휴관일", "단축운영", "이용 제한 안내", "열람실 운영",
        "시스템 점검", "서비스 중단", "일시 중단 안내", "일시중지 안내", "이용 장애 안내",
        "[조치완료]", "[완료]", "[당첨자 발표]", "[녹화본 안내]",
        "사서추천도서", "Top 10 Reads", "KAIST 교수 대상",
        "연체 해지", "장서점검", "대출 반납", "사물함 신청", "사물함 배정",
    ],
    "29": [
        "입후보자", "투표 안내", "개표 결과", "당선 공고",
        "정기감사", "예산안", "결산안", "학생회비 납부", "대의원회", "전체학생대표자회의",
        "활동 보고서 공유", "소음 안내", "졸업 앨범 촬영 일정", "소개 자료 배포", "공식 출범 안내",
        "예비군 버스", "귀향버스",
    ],
    "11": [
        "분실", "습득", "찾습니다", "주인을 찾습니다",
        "양도", "판매", "팝니다", "삽니다", "원룸", "월세방", "임대", "하숙", "중고",
        "이용 제한",
    ],

    # Tier C Boards
    "82": [
        "규정 개정", "요령 개정", "지침 개정", "인사발령",
        "노동조합", "교섭요구", "단협", "단체협약",
        "연차유급휴가", "유급휴일", "연말정산", "원천징수", "근로계약", "근태관리자",
        "신규임용 시", "직원 겸무", "포상(수상)이력 등록", "퇴직 신고", "임용예정증명서",
        "체류자격(비자)", "계좌 개설 절차", "후견 등기사항",
        "임금피크", "명예퇴직", "정년퇴직", "유족보상", "징계",
        "신원조사", "채용신체검사", "고용보험", "산재보험",
        "유공 포상", "장관 표창", "장관표창", "부총리표창", "유공자 표창", "유공 표창",
        "유공 후보자", "유공자 포상", "정부포상", "우수직원 표창", "대학직원 대상", "모범공직자",
    ],
    "107": [
        "[공사안내]", "공사 안내", "공사안내", "보수공사", "도장공사", "방수공사", "포장공사",
        "설치공사", "교체공사", "신축공사", "증축공사", "리모델링 공사", "보완공사",
        "정전 안내", "단수 안내", "중단 안내", "공급 중단", "사용 제한", "통행 불편",
        "소독 안내", "소독 작업", "소독 일정", "소독 실시", "방제", "수목 전정", "제초작업",
        "승강기", "엘리베이터", "주차장 통제", "주차장 일부 통제", "차량 통제", "도로 통제",
        "시설 안전점검", "작동 시험", "자전거보관소 이전", "전자교탁 설치",
        "난방", "냉방", "폐기물", "분리수거", "청소 안내", "크레인",
    ],
    "92": [
        "정기검사", "정밀안전진단", "정기점검 결과", "안전점검", "소방훈련", "소방시설",
        "법정교육", "안전교육 안내", "안전교육 시행", "안전교육 메뉴", "안전보건교육", "연구실안전교육",
        "폐기물 처리", "폐시약", "의료폐기물", "가스용기", "가스사용시설",
        "폭염", "한파", "태풍", "호우", "대설", "미세먼지", "풍수해", "화재사고 사례",
        "개인형 이동장치", "전동킥보드", "불법주정차", "교통안전 관리지침",
        "물질안전보건자료", "MSDS", "작업환경측정", "특수건강진단", "비상대응",
        "착용 점검 결과", "착용점검 결과", "산업안전보건위원회", "안전보건경영방침",
        "통합매뉴얼", "사고사례 전파", "일상점검", "불법촬영 카메라", "보이스피싱 예방",
        "공모전 결과발표",
    ],
    "88": [
        "매뉴얼 안내", "매뉴얼 배포", "사용매뉴얼", "사용자 매뉴얼", "지급신청 매뉴얼",
        "이지바로", "RCMS", "범부처통합연구지원시스템", "IRIS",
        "간접비 고시", "학생인건비", "연구비 관리", "연구수당", "연구개발비 사용", "연구비 집행", "연구비 정산",
        "보안등급", "인정기준", "제도 안내", "제도개선", "제·개정", "정산 안내", "감사 사례",
        "표준지침", "참여연구원 변경", "연구실적개요", "연구시스템 활용 교육 자료", "기관경영 현황",
        "박사후연구원 지원 표준지침",
    ],
    "51": [
        "장례식장", "상조", "부의금",
    ],
    "45": [
        "신청 및 배정 안내", "학사생활관 운영 안내", "입사를 위한 건강검진",
        "이사기간 차량 지원", "이사기간 이사박스 대여", "인구주택총조사",
        "입사 신청", "입사 안내", "퇴사 안내", "퇴사 신청", "거주 신청",
        "호실 배정", "방배정", "납부 안내", "환불 안내", "생활관비",
        "소독 안내", "청소 안내", "점검 안내", "수리 안내", "보수공사",
        "정전", "단수", "난방", "냉방", "폐기물", "택배", "외박", "벌점",
    ],
    "105": [
        "신임교원정착연구비", "신임교원 FAQ", "교원인사 권한", "[석좌연구비 관련]", "학회 주소지 사용 가이드라인",
        "교원 인사", "전임교원", "겸임교원", "초빙교수", "정년보장", "승진임용", "연구년", "안식년",
    ],
    "131": [
        "연구보안교육 안내", "연구보안 길잡이", "보안점검", "보안교육", "연구보안 안내",
    ],
    "35": [],
    "85": [
        "직무발명", "출원 안내", "등록 안내", "특허법", "전담특허사무소",
    ],
}


# ==============================================================================
# STAGE 3B: KAIST NewAra Immutable Eligibility & Board/Topic Exclusions
# Derived from and checked against 8,641 NewAra articles (2024.10.01–2026.10.21).
# ==============================================================================
ARA_IMMUTABLE_MILITARY_ONLY_RE = re.compile(
    r"("
    r"^\s*\[(?:병역특례|전문연구요원|산업기능요원)\]|"
    r"(?:전문연구요원|산업기능요원|병역특례)(?:\s*\([^)]*\))?\s*(?:채용|모집|선발|신규\s*편입)|"
    r"사회복무요원\(공익근무요원\)의\s*군복무"
    r")",
    re.IGNORECASE,
)

ARA_IMMUTABLE_KOREAN_CITIZEN_ONLY_RE = re.compile(
    r"(내국인\s*학생\s*모집|내국인\s*한정|대한민국\s*국적자\s*한정|한국\s*국적자\s*한정)",
    re.IGNORECASE,
)

ARA_IMMUTABLE_DEMOGRAPHIC_ONLY_RE = re.compile(
    r"("
    r"6[05]세\s*이상|중장년층|조부모님\s*돌보시는\s*부모님|부모님/조부모님\(60세\s*이상\)|"
    r"만\s*\d+[\-~]\d+세\s*아동.*실험\s*가정|"
    r"초등학생\s*(?:실험\s*)?참가자|초등학생\s*참가자를\s*구인"
    r")",
    re.IGNORECASE,
)

_ARA_GRAD_ONLY_PATTERNS: Tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"(?:석사|박사|석·박사|석박사)\s*과정(?:생)?\s*(?:신입생\s*)?모집",
        r"(?:석·박사|석박사)\s*(?:신입생\s*)?모집",
        r"(?:석·박사|석박사)\s*(?:입학\s*설명회|오프라인\s*입학설명회|채용\s*관련|리서치\s*파트너\s*모집)",
        r"MBA/Master\s*신입생\s*모집",
        r"정보경영프로그램\s*신입생\s*모집",
        r"포스텍\s*대학원\s*(?:일반전형|입학전형)",
        r"대학원\s*(?:신입생\s*)?입시설명회",
        r"문화기술대학원\s*\d{4}학년도\s*(?:봄|가을)학기\s*입시설명회",
        r"김재철\s*AI\s*대학원.*에서\s*\d{4}년\s*(?:봄|가을)학기\s*신입생을\s*모집",
        r"CHA의학전문대학원.*참가\s*신청",
        r"창업융합전문석사.*찾습니다",
        r"창업융합전문석사\(재/휴학.*구합니다",
        r"\[박사과정\]\s*중/고등학생.*멘토\s*모집",
        r"Multiple\s+Fully-Funded\s+CS\s+PhD\s+Openings",
        r"Recruiting\s+MS\s+students",
        r"설문조사_포스닥과정",
        r"머크\s*국제\s*대학원생\s*장학금",
        r"대학원생\(연구원,\s*교수\s*포함\)\s*유저\s*인터뷰",
        r"대학원\s*(?:배드민턴|테니스)\s*(?:정규\s*)?동아리",
        r"대학원생\s*(?:배드민턴\s*동아리|독서\s*모임|캠핑\s*소모임|전용\s*소개팅|협동\s*조합\s*보컬\s*레슨)",
        r"근로장학생\s*\(\s*(?:대학원생|대학원\s*과정)\s*\)\s*모집",
        r"근로학생\s*\(\s*(?:대학원생|석사,\s*박사)\s*\)\s*모집",
        r"대학원과정\s*근로장학생\s*모집",
        r"신진연구자\s*대상",
    )
)
_ARA_UNDERGRAD_MENTION_RE = re.compile(r"(학부|학사|대학생|undergraduate|학석사|학·석사)", re.IGNORECASE)


def is_ara_grad_or_postdoc_only_title(title: str) -> bool:
    """Returns True if a title is deterministically restricted to MS/PhD/postdoc/graduate admissions."""
    t = title or ""
    if _ARA_UNDERGRAD_MENTION_RE.search(t):
        return False
    return any(p.search(t) for p in _ARA_GRAD_ONLY_PATTERNS)


ARA_STUDENTS_GROUP_EXCLUSION_RE = re.compile(
    r"("
    # 1. Council / committee meeting summons, results, schedules, minutes, and delegate rosters:
    r"(?:중앙운영위원회|전체학생대표자회의|새내기학생대표자회의|새내기대표자회의|운영위원회|대표자회의).*(?:소집\s*공고|결과\s*공고|결과\s*보고|개최\s*공고|일정\s*공고|회의록\s*공고)|"
    r"(?:대의원|중앙운영위원)\s*명단\s*공고|"
    r"회의록\s*공고|Announcement\s+of\s+the\s+Minutes\s+of\s+the|"
    r"인수인계\s*보고서\s*공고|해산\s*공고|사임\s*공고|사퇴문$|입장문$|반상회\s*개회\s*공고|"
    r"임기\s*종료\s*및\s*성과\s*보고|"
    # 2. Bylaws / constitutions / rules promulgation & amendments (excluding committee recruitment "위원회 모집"):
    r"(?:학생회칙|자치회칙|시행세칙|시행규칙|운영규칙|평가규칙|회의진행규칙|자율\s*홍보\s*세칙)(?!.*모집).*(?:개정|제정|공포|발의|의결|안내|공고)|"
    # 3. Election administration, candidate notices, voting rates, disciplinary notices, apologies (excluding "위원 모집"/"후보자 모집"/"후보 모집"):
    r"(?!.*(?:위원\s*(?:추가\s*)?모집|위원회\s*모집|후보자?\s*모집))(?:"
    r"선거\s*(?:개표\s*결과|당선|본후보자|예비후보|후보\s*등록|후보\s*공고|후보\s*주의사항|시행\s*공고|일정\s*(?:변경\s*)?공고|투표소\s*위치|선거권자\s*수|선거운동\s*매뉴얼|선거위탁단체|무산)|"
    r"당선\s*(?:확정\s*)?공고|투표방법\s*안내|투표\s*일정\s*안내|최종\s*투표율\s*공고|개표\s*장소\s*및\s*시간\s*공지|선거기간\s*연장안내|"
    r"선거\s*관리\s*위원회\s*구성\s*공고|선거관리위원회\s*구성\s*공고|비상대책위원회\s*(?:구성|해산).*공고|"
    r"(?:동장\s*권한대행|비상대책위원)\s*인준\s*공고|"
    r"후보등록.*(?:매뉴얼|심의규정)\s*공고|예비후보등록\s*(?:공고|매뉴얼\s*공고)|"
    r"징계\s*공고|징계에\s*(?:대한|따른)\s*사과|징계사항\s*공고|공개\s*사과문|사과문$|"
    r"이의제기\s*심의\s*결과\s*공고|유권해석(?:안)?\s*공고|선거운동본부\s*감사\s*결과\s*공고|"
    r"정책투표\s*(?:결과|시행|안내)"
    r")|"
    # 4. Routine fee/fund notices, dorm printer/aircon/poster rules, co-op monthly webzines, group-purchase/bus/bookmarket:
    r"과비\s*변동\s*공고|학생회비\s*특별\s*추가납부|문화자치기금\s*현황\s*공고|동아리\s*등록\s*절차\s*및\s*현황|"
    r"홍보물\s*부착\s*금지\s*안내|홍보물\s*관리\s*현황|복합기\s*(?:운영|시범\s*운영)|에어컨\s*가동\s*관련\s*안내|큐브\s*운영\s*긴급\s*공지|"
    r"\[카이스트\s*협동조합\]\s*\d+월\s*웹진|"
    r"(?:야구잠바|롱패딩)\s*공동\s*구매|롱패딩\s*디자인\s*학생투표|추석귀향버스|정기\s*북마켓|"
    r"\[한빛아파트\s*구함\]|배달\s*실수"
    r")",
    re.IGNORECASE,
)

ARA_WANTED_EXCLUSION_RE = re.compile(
    r"(개인\s*레슨\s*선생님\s*구합니다|과외\s*선생님\s*찾습니다)",
    re.IGNORECASE,
)

ARA_TALK_EXCLUSION_RE = re.compile(
    r"("
    r"\[분실물\]|습득하신\s*분|가져가신\s*분\s*찾습니다|발견하신\s*분\s*있으실까요|분실한\s*적\s*있으신\s*분|"
    r"기숙사\s*맞교환|\[원룸\s*임대\]|\[원룸\]|원룸\s*양도|구매/WTB|Size\s*Exchange|"
    r"전시\s*후원기업.*소개합니다|"
    r"운영위원회\s*결과\s*공고|새내기학생대표자회의\s*결과\s*공고"
    r")",
    re.IGNORECASE,
)

ARA_NOTICE_EXCLUSION_RE = re.compile(
    r"("
    r"서비스\s*(?:장애|일시\s*중단|일시중단|재개|다운\s*공지)|점검\s*안내|복구\s*공지|"
    r"배포\s*완료|오픈\s*공지|출시\s*안내|출시!!!|게시판\s*추가\s*안내|동기화\s*완료|수강신청\s*대비\s*관련\s*안내|수강신청\s*추첨\s*결과\s*반영|"
    r"결과\s*발표\s*및\s*상품\s*수령\s*안내|당첨자\s*발표|"
    r"명예훼손\s*관련\s*글\s*제재|관리자\s*사칭건|포탈\s*공지글이\s*보이지\s*않는\s*문제|익명\s*게시판\s*론칭\s*연기|기존\s*아라\s*게시물\s*이전|뉴아라에\s*오신\s*여러분\s*환영합니다|무작위\s*댓글\s*작성\s*공지"
    r")",
    re.IGNORECASE,
)

ARA_FACILITY_NOTICE_EXCLUSION_RE = re.compile(
    r"("
    r"(?!.*이벤트)(?:운영\s*안내|휴무\s*(?:안내|공지)|단축\s*운영|영업\s*종료|운영\s*종료|가격\s*조정|식단가\s*인상|메뉴\s*인상|브레이크\s*타임|정상\s*영업|마감\s*시간\s*(?:변경\s*)?안내|조기\s*마감\s*안내)|"
    r"이벤트\s*결과|정답\s*공개|기프티콘\s*사용\s*가능합니다|일회용\s*드레싱\s*용기"
    r")",
    re.IGNORECASE,
)

ARA_CLUB_EXCLUSION_RE = re.compile(
    r"(보궐선거\s*재투표|축구\s*동아리\s*구합니다)",
    re.IGNORECASE,
)

ARA_KAIST_NEWS_EXCLUSION_RE = re.compile(
    r"^(?!.*(?:설문조사|모집|공모|신청|이벤트)).*$",
    re.IGNORECASE,
)


def _resolve_ara_board(board_no: Union[str, int, None], board_slug: str = "") -> Tuple[str, str]:
    """Resolves a NewAra board identifier (`'ara_3'`, `3`, or `'wanted'`) to `('ara_3', 'wanted')`."""
    raw = str(board_no or "").strip().lower()
    slug = (board_slug or "").strip().lower()
    bid: int = -1
    if raw.startswith("ara_"):
        tail = raw[4:]
        if tail.isdigit():
            bid = int(tail)
        elif tail in ARA_SLUG_TO_BOARD_ID:
            bid = ARA_SLUG_TO_BOARD_ID[tail]
            slug = tail
    elif raw.isdigit():
        bid = int(raw)
    elif raw in ARA_SLUG_TO_BOARD_ID:
        bid = ARA_SLUG_TO_BOARD_ID[raw]
        slug = raw
    if bid < 0 and slug in ARA_SLUG_TO_BOARD_ID:
        bid = ARA_SLUG_TO_BOARD_ID[slug]
    if bid >= 0 and not slug:
        slug = ARA_BOARD_ID_TO_SLUG.get(bid, "")
    norm_bno = f"ara_{bid}" if bid >= 0 else (raw or f"ara_{slug}")
    return norm_bno, slug


def should_process_ara_announcement(
    board_no: Union[str, int, None],
    title: str,
    board_name: str = "",
    topic_ko: str = "",
    board_slug: str = "",
) -> Tuple[bool, str]:
    """Evaluates a KAIST NewAra article against Stages 1–3 of the NewAra pre-filter."""
    norm_bno, slug = _resolve_ara_board(board_no, board_slug=board_slug)

    # Stage 1: NewAra Board Whitelist
    if norm_bno not in ALLOWED_ARA_BOARD_NOS:
        label = f"{norm_bno} ({board_name or slug})" if (board_name or slug) else norm_bno
        return False, f"Stage 1 — Excluded zero-opportunity NewAra board [{label}]"

    normalized_title = " ".join((title or "").split())
    tko = (topic_ko or "").strip()
    if not tko:
        m_lead_topic = re.match(
            r"^\[(카풀|구인|구직|분실물|스빵스|연애|게임|잡담|피험자\s*모집|설문|기타)\]\s*",
            normalized_title,
        )
        if m_lead_topic:
            tko = " ".join(m_lead_topic.group(1).split())
    bare_title = normalized_title
    if tko and bare_title.startswith(f"[{tko}]"):
        bare_title = bare_title[len(tko) + 2 :].strip()

    # Stage 2: Closed / Completed Title Pattern
    for closed_pat in GLOBAL_CLOSED_PATTERNS:
        if closed_pat in normalized_title:
            return False, f"Stage 2 — Closed/expired recruitment tag matched ({closed_pat!r})"
    for cand_t in (normalized_title, bare_title) if bare_title != normalized_title else (normalized_title,):
        prefix_match = GLOBAL_CLOSED_PREFIX_RE.search(cand_t)
        if prefix_match:
            return False, f"Stage 2 — Closed/expired recruitment tag matched ({prefix_match.group('tag').strip()!r})"
        ara_closed_m = ARA_STAGE2_CLOSED_TITLE_RE.search(cand_t)
        if ara_closed_m:
            return False, f"Stage 2 — Closed/expired recruitment tag matched ({ara_closed_m.group(0).strip()!r})"

    # Stage 3A: Global Immutable Eligibility Exclusions (Military-only, Korean-citizen-only, Elderly/Child, Grad-only)
    mil_m = ARA_IMMUTABLE_MILITARY_ONLY_RE.search(bare_title) or ARA_IMMUTABLE_MILITARY_ONLY_RE.search(normalized_title)
    if mil_m:
        return False, f"Stage 3A — Military service alternative only ({mil_m.group(0).strip()!r})"
    kor_m = ARA_IMMUTABLE_KOREAN_CITIZEN_ONLY_RE.search(normalized_title)
    if kor_m:
        return False, f"Stage 3A — Korean citizens only ({kor_m.group(0).strip()!r})"
    demo_m = ARA_IMMUTABLE_DEMOGRAPHIC_ONLY_RE.search(normalized_title)
    if demo_m:
        return False, f"Stage 3A — Non-undergraduate demographic only ({demo_m.group(0).strip()!r})"
    if is_ara_grad_or_postdoc_only_title(normalized_title):
        return False, "Stage 3A — Graduate/MS/PhD/postdoc-only recruitment"

    # Stage 3B: Board/Topic-Specific Exclusions
    if slug == "students-group":
        m = ARA_STUDENTS_GROUP_EXCLUSION_RE.search(normalized_title)
        if m:
            return False, f"Stage 3B — students-group routine council/election/bylaw notice ({m.group(0).strip()!r})"
    elif slug == "wanted":
        if tko == "카풀":
            return False, "Stage 3B — wanted carpool topic ('카풀')"
        m = ARA_WANTED_EXCLUSION_RE.search(normalized_title)
        if m:
            return False, f"Stage 3B — wanted personal tutor request ({m.group(0).strip()!r})"
    elif slug == "talk":
        if tko in ("분실물", "스빵스", "연애", "게임"):
            return False, f"Stage 3B — talk excluded topic ({tko!r})"
        m = ARA_TALK_EXCLUSION_RE.search(normalized_title)
        if m:
            return False, f"Stage 3B — talk non-opportunity notice ({m.group(0).strip()!r})"
    elif slug == "ara-notice":
        m = ARA_NOTICE_EXCLUSION_RE.search(normalized_title)
        if m:
            return False, f"Stage 3B — ara-notice routine outage/release/winner notice ({m.group(0).strip()!r})"
    elif slug == "facility-notice":
        m = ARA_FACILITY_NOTICE_EXCLUSION_RE.search(normalized_title)
        if m:
            return False, f"Stage 3B — facility-notice routine operating hours/price notice ({m.group(0).strip()!r})"
    elif slug == "club":
        m = ARA_CLUB_EXCLUSION_RE.search(normalized_title)
        if m:
            return False, f"Stage 3B — club non-opportunity notice ({m.group(0).strip()!r})"
    elif slug == "kaist-news":
        if ARA_KAIST_NEWS_EXCLUSION_RE.search(normalized_title):
            return False, "Stage 3B — kaist-news pure newspaper article"

    return True, "Passed 3-stage NewAra pre-filter"


def should_process_announcement(
    board_no: Union[str, int, None],
    title: str,
    board_name: str = "",
    topic_ko: str = "",
) -> Tuple[bool, str]:
    """Evaluates an announcement (KAIST Portal or KAIST NewAra) against pre-filter Stages 1–3.

    Returns:
        (should_process, reason):
        - If should_process is False, the notice matched an exclusion rule and is skipped locally.
        - If should_process is True, the notice passes pre-filtering and proceeds
          to multimodal Gemini evaluation.
    """
    bno = str(board_no or "").strip()
    if bno.lower().startswith("ara_") or bno.lower() in ARA_SLUG_TO_BOARD_ID:
        return should_process_ara_announcement(bno, title, board_name=board_name, topic_ko=topic_ko)

    # Stage 1: KAIST Portal Board Whitelist Check (Excludes all 39 Tier D 0%-opportunity boards)
    if bno not in ALLOWED_BOARD_NOS:
        label = f"{bno} ({board_name})" if board_name else bno
        return False, f"Stage 1 — Excluded zero-opportunity board [{label}]"

    # Normalize whitespace in title
    normalized_title = " ".join((title or "").split())

    # Stage 2: Global Closed / Expired Recruitment Tag Check
    for closed_pat in GLOBAL_CLOSED_PATTERNS:
        if closed_pat in normalized_title:
            return False, f"Stage 2 — Closed/expired recruitment tag matched ({closed_pat!r})"
    prefix_match = GLOBAL_CLOSED_PREFIX_RE.search(normalized_title)
    if prefix_match:
        matched_tag = prefix_match.group("tag").strip()
        return False, f"Stage 2 — Closed/expired recruitment tag matched ({matched_tag!r})"

    # Stage 3: Board-Specific Deterministic Title Exclusion Check
    for excl_pat in BOARD_EXCLUSION_PATTERNS.get(bno, ()):
        if excl_pat in normalized_title:
            return False, f"Stage 3 — Board {bno} deterministic exclusion matched ({excl_pat!r})"

    return True, "Passed 3-stage pre-filter"


# ==============================================================================
# STAGE 4: Cross-Board, Cross-Platform & [재안내] Repost Canonical Title Deduplication
# Matches titles within a 14-day rolling window. Checked against 8,947 KAIST Portal announcements
# and 8,641 NewAra articles.
# ==============================================================================
LEADING_DECORATION_RE = re.compile(r"^[^\w가-힣\[\(【<]+")
TRAILING_DECORATION_RE = re.compile(r"[^\w가-힣\]\)】>]+$")

# Simplifies compound repost/change bracket tags such as:
# - [안전팀/재안내] -> [안전팀]
# - [장소변경/AI컴퓨팅학과] -> [AI컴퓨팅학과]
# - [International Kitchen/Additional Recruitment] -> [International Kitchen]
# - [온라인 마이크로디그리 접수 연장 ~9/22까지] -> [온라인 마이크로디그리]
COMPOUND_REPOST_TAG_RE = re.compile(
    r"([\[\(【<])(?:"
    r"(?:재안내|재공지|재공고|재접수|추가\s*모집|추가\s*접수|추가\s*안내|장소\s*변경|일정\s*변경|시간\s*변경|리마인드|리마인더|remind|reminder)[/·_\-\s]+([^\]\)】>]{1,24}?)"
    r"|([^\]\)】>]{1,24}?)[/·_\-\s]+(?:재안내|재공지|재공고|재접수|추가\s*모집|추가\s*접수|추가\s*안내|접수\s*연장|모집\s*기간\s*연장|모집\s*연장|기간\s*연장|기한\s*연장|리마인드|리마인더|remind|reminder|additional\s+recruitment)(?:\s*~[^\]\)】>]*)?"
    r")([\]\)】>])",
    re.IGNORECASE,
)

# Leading repost, reminder, extension, and D-day countdown markers
REPOST_PREFIX_RE = re.compile(
    r"^(?:\s*(?:"
    r"[\[\(【<][^\]\)】>]{0,28}?(?:재안내|재공지|재공고|재접수|추가\s*모집|추가\s*접수|추가\s*안내|모집\s*기간\s*연장|모집\s*연장|접수\s*연장|기간\s*연장|기한\s*연장|연장\s*안내|연장|마감\s*임박|리마인드|리마인더|remind|reminder|additional\s+recruitment|d-\d+|오늘\s*(?:지원\s*)?마감!?|내일\s*마감!?|금일\s*(?:접수\s*)?마감|금주\s*마감\s*안내|오늘\s*\d*시?|금일\s*\d*시?|today|정정)[^\]\)】>]*[\]\)】>]"
    r"|(?:★\s*)?(?:재안내|재공지|재공고|리마인드|리마인더|re-announcement|remind|reminder)(?:\s*[-/:)\]]\s*|\s+|(?=[가-힣\[\(【<0-9]))"
    r"|(?:오늘!|today❤️?|금일\s*\d+시~,?)\s*"
    r"))+",
    re.IGNORECASE,
)

# Trailing repost or revision markers
REPOST_SUFFIX_RE = re.compile(
    r"(?:\s*(?:"
    r"[\[\(【<](?:재안내|재공지|재공고|리마인드|remind|reminder|revision)[\]\)】>]"
    r"|[_/-]\s*(?:재안내|재공지|재공고)"
    r"|-\s*접수\s*마감\s*임박!?"
    r"|\*\s*[월화수목금토일]요일까지\s*연장!?"
    r"))+\s*$",
    re.IGNORECASE,
)

# Department / board / generic category tags commonly prepended when cross-posting across Portal & NewAra
CROSSPOST_DEPT_PREFIX_RE = re.compile(
    r"^\s*[\[\(【<]\s*(?:"
    r"도서관|교육|DB|안전팀|학생증|학사|장학|취업|창업원|KAIST\s*창업원|원총|총학|어학센터|상담센터|카이스트\s*상담센터|보건진료소|체육|국제|연수|교무|인사|시설|KAIST\s*명상과학연구소|KCCS"
    r"|홍보|공지|안내|모집\s*공고|모집\s*안내|모집|구인|채용|실험|설문조사|설문|피험자\s*모집|실험\s*참가자\s*모집|실험\s*참여\s*모집|참가자\s*모집"
    r")\s*[\]\)】>]\s*",
    re.IGNORECASE,
)

# Strictly deadline, date-range, or language-note parentheticals at the very end of the title
TRAILING_DEADLINE_PAREN_RE = re.compile(
    r"(?:\s*[\(\[【<]\s*(?:~[^)\]】>]{1,28}|[^),\]】>]{1,20}(?:까지|마감)|\d{1,2}\s*[월./-]\s*\d{1,2}[일\s월화수목금토요일]*~[\d\s월일화수목금토요일오전후.:/-]{1,20}|기한\s*연장[^)\]】>]*|모집\s*기간[^)\]】>]*|\d+차(?:\s*모집)?|추가\s*모집|오늘|금일|today|한국어진행[^)\]】>]*)\s*[\)\]】>])+\s*$",
    re.IGNORECASE,
)

# Generic administrative suffixes often added/omitted across cross-posted boards
TRAILING_GENERIC_SUFFIX_RE = re.compile(
    r"(?:_학부생|\s*·\s*선발\s*공고|\s+및\s+홍보\s+요청|\s+공고\s+안내|\s+신청\s+안내|\s+안내|\s*[-–—]\s*추가\s*모집)\s*$"
)
TRAILING_ADDITIONAL_RECRUIT_RE = re.compile(r"\s*추가\s*모집\s*$")


def canonicalize_title(title: str) -> str:
    """Produces a deterministic canonical fingerprint for cross-board, cross-platform & repost deduplication.

    Strips leading/trailing decorative emojis, repost/reminder markers ([재안내], [Remind],
    (D-1), (추가모집~9/6), (연장), Re-announcement, etc.), cross-post department/category tags
    ([도서관], [안전팀], [구인], [피험자 모집], etc. when remaining title >= 12 chars), and trailing
    deadline/generic/additional-recruitment suffixes (when remaining title >= 15 chars).
    """
    s = " ".join((title or "").split())
    if not s:
        return ""
    s = COMPOUND_REPOST_TAG_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2) or m.group(3)}{m.group(4)}", s
    )
    for _ in range(4):
        s_new = LEADING_DECORATION_RE.sub("", s).strip()
        s_new = TRAILING_DECORATION_RE.sub("", s_new).strip()
        s_new = REPOST_PREFIX_RE.sub("", s_new).strip()
        s_new = REPOST_SUFFIX_RE.sub("", s_new).strip()
        s_dept = CROSSPOST_DEPT_PREFIX_RE.sub("", s_new).strip()
        if len(s_dept) >= 12:
            s_new = s_dept
        if s_new == s:
            break
        s = s_new

    for _ in range(3):
        s_prev = s
        s_meta = TRAILING_DEADLINE_PAREN_RE.sub("", s).strip()
        if len(s_meta) >= 15:
            s = s_meta
        s_gen = TRAILING_GENERIC_SUFFIX_RE.sub("", s).strip()
        if len(s_gen) >= 15:
            s = s_gen
        s_add = TRAILING_ADDITIONAL_RECRUIT_RE.sub(" 모집", s).strip()
        if len(s_add) >= 15:
            s = s_add
        if s == s_prev:
            break

    s = LEADING_DECORATION_RE.sub("", s).strip()
    s = TRAILING_DECORATION_RE.sub("", s).strip()
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def select_best_duplicate_candidate_key(post: Dict[str, Any]) -> Tuple[int, int, str]:
    """Ranks cross-posted duplicate copies (across KAIST Portal & NewAra) so the richest copy is evaluated first.

    Priority order (descending):
    1. Attachment count (`atchFileCnt` / `fileCnt` / `boardAtchList`): ensures an
       attachment-less copy is never selected when a sibling cross-post on another board has the PDF/poster attached.
    2. Board tier preference:
       - 3: Official KAIST Portal primary boards (`1020` 통합공지사항, `26` International Community)
       - 2: Official KAIST Portal department/category boards (all Portal boards except `11` 자유게시판)
       - 1: Structured KAIST NewAra boards (`ara_2`, `ara_3`, `ara_8`, `ara_11`, `ara_12`, `ara_17`, `ara_18`, `ara_19`)
       - 0: General discussion / free boards (`11` on Portal, `ara_7` on NewAra)
    3. Timestamp (`regDt`): prefers the most recent copy on tie.
    """
    atch_list = post.get("boardAtchList")
    list_len = len(atch_list) if isinstance(atch_list, list) else 0
    try:
        raw_cnt = int(post.get("atchFileCnt") or post.get("fileCnt") or post.get("atchCnt") or 0)
    except (ValueError, TypeError):
        raw_cnt = 0
    atch_cnt = max(0, raw_cnt, list_len)

    bno = str(post.get("boardNo") or "").strip().lower()
    if bno in {"1020", "26"}:
        board_prio = 3
    elif bno == "email":
        board_prio = 0  # Prefer a board link that all digest recipients can open.
    elif bno.startswith("ara_"):
        board_prio = 0 if bno == "ara_7" else 1
    elif bno != "11":
        board_prio = 2
    else:
        board_prio = 0

    reg_dt = str(post.get("regDt") or "")
    return (atch_cnt, board_prio, reg_dt)
