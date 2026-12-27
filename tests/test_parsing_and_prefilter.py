"""Offline tests for deterministic pre-filtering, document/media inspection, and HTML/text cleaning."""

import io
import struct
import unittest
import zipfile

import support  # noqa: F401  (test configuration; must precede kaist_scout)
from kaist_scout import documents, prefilter, text
from test_kaist_email import OfflineTestCase


def _make_zip(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


class PrefilterTests(OfflineTestCase):
    def test_stage1_board_allowlists_portal_and_newara(self):
        ok, _ = prefilter.should_process_announcement("1020", "2026 Global AI Hackathon Recruitment")
        self.assertTrue(ok)
        ok, reason = prefilter.should_process_announcement("99999", "2026 Global AI Hackathon Recruitment")
        self.assertFalse(ok)
        self.assertIn("Stage 1", reason)

        ok, _ = prefilter.should_process_announcement("ara_2", "Undergraduate Research Intern Call")
        self.assertTrue(ok)
        ok, reason = prefilter.should_process_announcement("ara_4", "Selling monitor")
        self.assertFalse(ok)
        self.assertIn("Stage 1", reason)

    def test_stage2_closed_tags_without_false_positive_on_technical_phrases(self):
        ok, reason = prefilter.should_process_announcement("1020", "[마감] 2026 AI Summer Camp")
        self.assertFalse(ok)
        self.assertIn("Stage 2", reason)

        ok, _ = prefilter.should_process_announcement("1020", "Closed-Loop Robotics Fellowship Recruitment")
        self.assertTrue(ok)

        ok, _ = prefilter.should_process_announcement("1020", "AI Challenge (~11/20 마감)")
        self.assertTrue(ok)

    def test_stage2_newara_author_self_comment_closure_and_reopen(self):
        closed_article = {
            "created_by": {"id": 42},
            "comments": [
                {"created_by": {"id": 99}, "content": "마감되었습니다", "deleted_at": "0001-01-01T08:27:52+08:27:52"},
                {"created_by": {"id": 42}, "content": "모집 마감되었습니다. 감사합니다!", "deleted_at": "0001-01-01T08:27:52+08:27:52"},
            ],
        }
        closed, _ = prefilter.is_ara_closed_by_author_comment(closed_article)
        self.assertTrue(closed)

        reopened_article = {
            "created_by": {"id": 42},
            "comments": [
                {"created_by": {"id": 42}, "content": "1차 마감되었습니다. 취소자 발생으로 추가 모집합니다!", "deleted_at": "0001-01-01T08:27:52+08:27:52"},
            ],
        }
        closed, _ = prefilter.is_ara_closed_by_author_comment(reopened_article)
        self.assertFalse(closed)

    def test_stage3_exclusions_and_undergrad_override(self):
        ok, reason = prefilter.should_process_announcement("1020", "[부고] 안내")
        self.assertFalse(ok)
        self.assertIn("Stage 3", reason)

        ok, reason = prefilter.should_process_announcement("ara_3", "[전문연구요원] 병역특례 채용")
        self.assertFalse(ok)
        self.assertIn("Stage 3A", reason)

        ok, _ = prefilter.should_process_announcement("ara_3", "학부/석사 과정 연구 인턴 모집")
        self.assertTrue(ok)

    def test_stage4_canonicalize_title_and_best_copy_ranking(self):
        a = prefilter.canonicalize_title("[재안내] [창업원] 2026 Global Startup Challenge (~11/15까지)")
        b = prefilter.canonicalize_title("★ 2026 Global Startup Challenge 안내")
        self.assertEqual(a, b)

        portal_with_files = {"boardNo": "1020", "atchFileCnt": 2, "regDt": "2026.11.01 09:00:00"}
        ara_no_files = {"boardNo": "ara_2", "atchFileCnt": 0, "regDt": "2026.11.02 09:00:00"}
        email_copy = {"boardNo": "email", "atchFileCnt": 0, "regDt": "2026.11.03 09:00:00"}
        self.assertGreater(
            prefilter.select_best_duplicate_candidate_key(portal_with_files),
            prefilter.select_best_duplicate_candidate_key(ara_no_files),
        )
        self.assertGreater(
            prefilter.select_best_duplicate_candidate_key(ara_no_files),
            prefilter.select_best_duplicate_candidate_key(email_copy),
        )


class DocumentsTests(OfflineTestCase):
    def test_inspect_media_bytes_detects_real_types_and_blocks_misnamed_containers(self):
        png_hdr = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 800, 600) + b"\x00" * 16
        info = documents.inspect_media_bytes(png_hdr, fallback_name="thumb.json")
        self.assertTrue(info["is_image"])
        self.assertEqual(info["mime_type"], "image/png")
        self.assertEqual(documents.get_image_dimensions(png_hdr), (800, 600))

        pdf_info = documents.inspect_media_bytes(b"%PDF-1.7\n1 0 obj", fallback_name="guide.bin")
        self.assertTrue(pdf_info["is_pdf"])
        self.assertEqual(pdf_info["mime_type"], "application/pdf")

        html_info = documents.inspect_media_bytes(b"<!DOCTYPE html><html><body>Login</body></html>", fallback_name="f.pdf")
        self.assertTrue(html_info["is_html"])
        self.assertFalse(html_info["is_pdf"])

        hwpx_bytes = _make_zip({"Contents/section0.xml": "<sec><p><t>Hello</t></p></sec>"})
        misnamed = documents.inspect_media_bytes(hwpx_bytes, fallback_name="poster.png")
        self.assertFalse(misnamed["is_image"])
        self.assertEqual(misnamed["ext"], ".hwpx")

        ole_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512
        misnamed_hwp = documents.inspect_media_bytes(ole_bytes, fallback_name="guide.pdf")
        self.assertFalse(misnamed_hwp["is_pdf"])
        self.assertEqual(misnamed_hwp["ext"], ".hwp")

    def test_extract_pdf_uris_filters_namespace_links(self):
        pdf = (
            b"%PDF-1.4\n"
            b"<< /URI (http://www.w3.org/1999/02/22-rdf-syntax-ns#) >>\n"
            b"<< /URI (https://apply.example.edu/fellowship) >>\n"
        )
        self.assertEqual(documents.extract_pdf_uris(pdf), ["https://apply.example.edu/fellowship"])

    def test_extract_office_attachment_text_for_docx_hwpx_pptx_xlsx(self):
        docx = _make_zip(
            {
                "word/_rels/document.xml.rels": (
                    '<Relationships><Relationship Id="rId1" Target="https://apply.example.edu/form"/></Relationships>'
                ),
                "word/document.xml": (
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                    "<w:body>"
                    '<w:p><w:r><w:t>Summer Fellowship </w:t></w:r>'
                    '<w:hyperlink r:id="rId1"><w:r><w:t>Apply Here</w:t></w:r></w:hyperlink></w:p>'
                    "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Deadline</w:t></w:r></w:p></w:tc>"
                    "<w:tc><w:p><w:r><w:t>2026-11-30</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
                    "</w:body></w:document>"
                ),
            }
        )
        docx_text = documents.extract_office_attachment_text(docx, "guide.docx")
        self.assertIn("Summer Fellowship Apply Here (https://apply.example.edu/form)", docx_text)
        self.assertIn("Deadline | 2026-11-30", docx_text)

        hwpx = _make_zip(
            {
                "Contents/section0.xml": (
                    "<hs:sec xmlns:hs='http://www.hancom.co.kr/hwpml/2011/section' "
                    "xmlns:hp='http://www.hancom.co.kr/hwpml/2011/paragraph'>"
                    "<hp:p><hp:run><hp:t>장학금 신청 안내</hp:t></hp:run></hp:p>"
                    "</hs:sec>"
                )
            }
        )
        self.assertIn("장학금 신청 안내", documents.extract_office_attachment_text(hwpx, "notice.hwpx"))

        pptx = _make_zip(
            {
                "ppt/slides/slide1.xml": "<p:sld xmlns:p='urn:p' xmlns:a='urn:a'><a:t>Hackathon Overview</a:t></p:sld>",
                "ppt/slides/_rels/slide1.xml.rels": (
                    '<Relationships><Relationship Id="rId1" Target="https://hack.example.edu"/></Relationships>'
                ),
            }
        )
        pptx_text = documents.extract_office_attachment_text(pptx, "deck.pptx")
        self.assertIn("[Slide 1] Hackathon Overview (https://hack.example.edu)", pptx_text)

        xlsx = _make_zip(
            {
                "xl/sharedStrings.xml": "<sst><si><t>Program</t></si><si><t>Stipend</t></si></sst>",
                "xl/worksheets/sheet1.xml": (
                    '<worksheet><sheetData><row><c t="s"><v>0</v></c><c t="s"><v>1</v></c></row></sheetData></worksheet>'
                ),
            }
        )
        self.assertIn("Program | Stipend", documents.extract_office_attachment_text(xlsx, "table.xlsx"))


class TextCleaningTests(OfflineTestCase):
    def test_clean_html_preserves_links_tables_and_query_params(self):
        raw = (
            "<style>.x { color: red; }</style>"
            '<p>Apply at <a href="https://example.edu/apply?id=1&amp;region=kr">Portal Form</a>.</p>'
            "<table><tr><td>Track</td><td>Deadline</td></tr><tr><td>AI</td><td>Nov 30</td></tr></table>"
        )
        cleaned = text.clean_html_for_ai(raw)
        self.assertNotIn("color: red", cleaned)
        self.assertIn("Portal Form (https://example.edu/apply?id=1&region=kr)", cleaned)
        self.assertIn("Track | Deadline", cleaned)
        self.assertIn("AI | Nov 30", cleaned)

    def test_bilingual_english_extraction_and_placeholder_rejection(self):
        mixed = (
            "2026년 학부 연구 인턴 모집 공고입니다.\n"
            "지원 기간: 2026-11-01 ~ 2026-11-30\n\n"
            "Call for Undergraduate Research Interns (Winter 2026).\n"
            "Open to international undergraduate students across computer science and engineering.\n"
            "Monthly stipend and travel support are provided to selected participants.\n"
        )
        en = text.extract_english_text(mixed, min_letters=80)
        self.assertIn("Call for Undergraduate Research Interns", en)
        self.assertNotIn("학부 연구 인턴", en)

        ko_detail = {"pstTtl": "연구 인턴 모집", "pstCn": "<p>한국어 본문 내용입니다.</p>"}
        text._attach_english_version(ko_detail, {"pstTtl": ".", "pstCn": "<p>.</p>"})
        self.assertNotIn("_cleaned_body_en", ko_detail)


if __name__ == "__main__":
    unittest.main()
