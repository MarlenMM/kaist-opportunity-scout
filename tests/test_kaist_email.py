"""Offline regressions: incremental coverage, privacy, recovery and unified delivery."""

from datetime import datetime, timedelta, timezone
import copy
import json
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

import requests
import support  # test configuration; must precede kaist_scout
from kaist_scout import digest
from kaist_scout import mailbox as mail
from kaist_scout import scout

NOW = datetime(2026, 10, 25, 9, tzinfo=timezone.utc)


def envelope(ident="123", subject="Research internship applications open", **extra):
    result = {
        "id": ident,
        "subject": subject,
        "createdAt": (NOW - timedelta(days=1)).isoformat(),
        "mailSummary": {
            "previewText": "Paid undergraduate research opportunity. Apply by November 2.",
            "flags": {"read": True},
        },
        "users": {"from": {"emailUser": {"emailAddress": "research@kaist.ac.kr"}}},
        "fileCount": 0,
    }
    result.update(extra)
    return result


def detail(ident="123", subject="Research internship applications open"):
    row = envelope(ident, subject)
    row["mail"] = row.pop("mailSummary")
    row["body"] = {
        "mimeType": "text/html",
        "content": '<p>Paid undergraduate research opportunity. Apply by November 2.</p><a href="https://forms.gle/AbC123">Apply</a>',
    }
    row["fileList"] = []
    return row


def verdict(
    title="Research internship",
    organizer="Research Lab",
    url="https://forms.gle/AbC123",
):
    return dict(
        decision=True,
        shareable=True,
        title=title,
        category="Internship",
        organizer=organizer,
        deadline="November 2, 2026",
        eligibility="KAIST undergraduates",
        summary="Paid research. Apply using the form.",
        application_url=url,
        rejection_reason=None,
    )


class FakeClient:
    def __init__(self, pages=None):
        self.pages = pages or [[]]
        self.calls = []
        self.session = Mock()
        self.detail = Mock(return_value=detail())

    def list_page(self, page):
        self.calls.append(page)
        return self.pages[page] if page < len(self.pages) else []


class OfflineTestCase(unittest.TestCase):
    def setUp(self):
        guard = patch(
            "requests.sessions.Session.request",
            side_effect=AssertionError("Offline test attempted a network request"),
        )
        guard.start()
        self.addCleanup(guard.stop)
        health = patch.object(scout, "_MODEL_OUTAGE_UNTIL", {})
        health.start()
        self.addCleanup(health.stop)


class RegisterTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.state = {}
        self.register = mail.EmailRegister(self.state, NOW)

    def discover(self, rows):
        client = FakeClient([rows])
        self.scan_slices = []
        self.assertTrue(
            self.register.discover(
                client,
                lambda: self.scan_slices.append(copy.deepcopy(self.state.get("scan"))),
            )
        )
        return client

    def test_read_and_unread_have_identical_collection(self):
        read, unread = envelope("1"), envelope("2")
        unread["mailSummary"]["flags"]["read"] = False
        self.discover([read, unread])
        self.assertEqual(
            [r["status"] for r in self.register.messages.values()],
            ["pending", "pending"],
        )

    def test_no_reprocessing_when_user_changes_read_flag(self):
        row = envelope()
        self.discover([row])
        self.register.messages["123"]["status"] = "delivered"
        row["mailSummary"]["flags"]["read"] = False
        self.discover([row])
        self.assertEqual(self.register.candidates(), [])

    def test_downtime_uses_watermark_not_daily_window(self):
        self.state["last_scan_before"] = (NOW - timedelta(days=30)).isoformat()
        self.discover([])
        self.assertEqual(
            mail._dt(self.scan_slices[0]["since"]), NOW - timedelta(days=32)
        )

    def test_rejected_mail_register_contains_no_subject_sender_body(self):
        row = envelope(subject="Your login passcode")
        row["mailSummary"]["previewText"] = "private code 123456"
        self.discover([row])
        encoded = json.dumps(self.state)
        for secret in ["passcode", "private code", "123456", "research@"]:
            self.assertNotIn(secret, encoded)
        self.assertEqual(self.register.messages["123"]["status"], "ignored")

    def test_search_failure_never_advances_watermark(self):
        self.state["last_scan_before"] = (NOW - timedelta(days=3)).isoformat()
        client = FakeClient()
        client.list_page = Mock(side_effect=mail.DoorayError("outage"))
        with self.assertRaises(mail.DoorayError):
            self.register.discover(client, lambda: None)
        self.assertEqual(
            mail._dt(self.state["last_scan_before"]), NOW - timedelta(days=3)
        )
        self.assertIn("scan", self.state)

    def test_checkpoint_after_each_page_and_resume_with_overlap(self):
        rows = [envelope(str(n)) for n in range(mail.PAGE_SIZE)]
        calls = []

        def checkpoint():
            calls.append(copy.deepcopy(self.state))
            if len(calls) == 1:
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.register.discover(FakeClient([rows]), checkpoint)
        self.assertEqual(self.state["scan"]["page"], 1)
        resumed = FakeClient([rows, [envelope("999")]])
        self.assertTrue(self.register.discover(resumed, lambda: None))
        self.assertEqual(len(self.register.messages), mail.PAGE_SIZE + 1)
        self.assertEqual(resumed.calls[0], 0)

    def test_repeated_server_page_is_not_silently_completed(self):
        rows = [envelope(str(n)) for n in range(mail.PAGE_SIZE)]
        with self.assertRaises(mail.DoorayError):
            self.register.discover(FakeClient([rows, rows]), lambda: None)
        self.assertNotIn("last_scan_before", self.state)

    def test_old_sender_date_does_not_hide_a_newly_received_message(self):
        row = envelope()
        row["mailSummary"]["sentAt"] = (NOW - timedelta(days=50)).isoformat()
        self.discover([row])
        self.assertEqual(self.register.messages["123"]["status"], "pending")

    def test_received_cutoff_is_applied_locally(self):
        self.discover([envelope(createdAt=(NOW - timedelta(days=50)).isoformat())])
        self.assertEqual(self.register.messages, {})
        self.assertIn("last_scan_before", self.state)

    def test_invalid_message_id_is_not_used_as_url(self):
        with self.assertRaises(ValueError):
            self.discover([envelope("../private")])

    def test_pending_work_survives_retention_pruning(self):
        self.register.messages["1"] = dict(
            created_at=(NOW - timedelta(days=200)).isoformat(), status="pending"
        )
        self.register.messages["2"] = dict(
            created_at=(NOW - timedelta(days=200)).isoformat(), status="delivered"
        )
        self.register.prune()
        self.assertIn("1", self.register.messages)
        self.assertNotIn("2", self.register.messages)

    def test_account_change_fails_closed(self):
        self.state["account"] = "wrong"
        with self.assertRaises(mail.DoorayError):
            mail.EmailRegister(self.state, NOW)

    def test_quota_does_not_increment_error_attempts(self):
        self.discover([envelope()])
        self.register.defer("123", "ai_quota", False)
        self.assertEqual(self.register.messages["123"]["attempts"], 0)
        self.assertNotIn("retry_at", self.register.messages["123"])

    def test_error_backoff_is_persistent(self):
        self.discover([envelope()])
        self.register.defer("123", "network")
        self.assertEqual(self.register.candidates(), [])
        next_run = mail.EmailRegister(self.state, NOW + timedelta(hours=1))
        self.assertEqual(len(next_run.candidates()), 1)

    def test_ready_mail_survives_smtp_failure_without_reclassification(self):
        client = self.discover([envelope()])
        evaluate = Mock(return_value={"decision": True, "opportunities": [verdict()]})
        self.register.process(
            self.register.candidates()[0],
            client,
            scout.clean_html_for_ai,
            Mock(return_value=[]),
            evaluate,
        )
        self.assertEqual(len(self.register.ready_cards()), 1)
        resumed = mail.EmailRegister(
            json.loads(json.dumps(self.state)), NOW + timedelta(days=1)
        )
        self.assertEqual(resumed.candidates(), [])
        self.assertEqual(len(resumed.ready_cards()), 1)
        self.assertEqual(evaluate.call_count, 1)
        resumed.delivery_succeeded()
        self.assertEqual(resumed.ready_cards(), [])
        self.assertNotIn("cards", resumed.messages["123"])

    def test_private_body_is_never_sent_to_model(self):
        client = self.discover([envelope()])
        d = detail()
        d["body"]["content"] = (
            f"Dear {support.TEST_OWNER}, your internship application decision is attached."
        )
        client.detail.return_value = d
        evaluate, download = Mock(), Mock()
        self.register.process(
            self.register.candidates()[0],
            client,
            scout.clean_html_for_ai,
            download,
            evaluate,
        )
        evaluate.assert_not_called()
        download.assert_not_called()
        self.assertEqual(self.register.messages["123"]["status"], "ignored")

    def test_model_outage_stays_pending(self):
        client = self.discover([envelope()])
        self.register.process(
            self.register.candidates()[0],
            client,
            scout.clean_html_for_ai,
            Mock(return_value=[]),
            Mock(
                return_value={"_deferred": True, "_defer_reason": "service_unavailable"}
            ),
        )
        self.assertEqual(self.register.messages["123"]["status"], "pending")
        self.assertEqual(self.register.ready_cards(), [])


class PrivacyAndNormalizationTests(OfflineTestCase):
    def test_transactional_subjects(self):
        for subject in [
            "Your login passcode",
            "Verify your email address",
            "Security alert for you",
            "RE: research application",
            "인증번호 안내",
            "시설 예약 완료",
        ]:
            with self.subTest(subject=subject):
                self.assertTrue(mail.envelope_filter(envelope(subject=subject)))

    def test_public_opportunities_and_mixed_roundups_survive(self):
        for subject in [
            "Winter internship roundup",
            "Newsletter",
            "Call for presenters",
            "Scholarship applications",
            "학부 인턴 모집",
            "FW: Summer school grant",
        ]:
            with self.subTest(subject=subject):
                self.assertEqual(mail.envelope_filter(envelope(subject=subject)), "")

    def test_sent_and_deleted_excluded(self):
        for flag in ["sent", "deleted", "draft"]:
            row = envelope()
            row["mailSummary"]["flags"][flag] = True
            self.assertEqual(mail.envelope_filter(row), "outgoing_or_deleted")

    def test_sender_self_excluded(self):
        row = envelope()
        row["users"]["from"]["emailUser"]["emailAddress"] = support.TEST_MAILBOX
        self.assertEqual(mail.envelope_filter(row), "self_sent")

    def test_plain_text_is_escaped(self):
        d = detail()
        d["body"] = dict(mimeType="text/plain", content="<script>not markup</script>")
        self.assertIn("&lt;script&gt;", mail.normalize_email(d)["pstCn"])

    def test_inline_cid_uses_authenticated_dooray_origin(self):
        d = detail()
        d["body"]["content"] = (
            '<img src="/mails/123/contents/poster@dooray.com?type=raw">'
        )
        self.assertIn(
            mail.MAIL_BASE + "/mails/123/contents/", mail.normalize_email(d)["pstCn"]
        )

    def test_real_dooray_attachment_contract(self):
        d = detail()
        d["fileList"] = [
            dict(
                id=None,
                partNumber=4,
                messagePartId="8877",
                name="Poster.png",
                size=22000,
                downloadUrl="/mails/123/parts/4?type=raw&t=8877",
            )
        ]
        post = mail.normalize_email(d)
        self.assertEqual(post["boardAtchList"][0]["atchFileNo"], "8877")
        self.assertEqual(post["boardAtchList"][0]["atchFileSz"], 22000)

    def test_attachment_redirect_to_other_host_is_rejected(self):
        d = detail()
        d["fileList"] = [
            dict(name="file.pdf", downloadUrl="https://example.com/private")
        ]
        with self.assertRaises(mail.DoorayError):
            mail.normalize_email(d)

    def test_attachment_schema_drift_is_not_silently_empty(self):
        d = detail()
        d["fileList"] = [dict(unknown="file.pdf")]
        with self.assertRaises(mail.DoorayError):
            mail.normalize_email(d)

    def test_form_ids_preserve_case(self):
        self.assertNotEqual(
            mail.canonical_application_url("https://forms.gle/AbC"),
            mail.canonical_application_url("https://forms.gle/abc"),
        )

    def test_campaign_tracking_removed(self):
        self.assertEqual(
            mail.canonical_application_url("https://forms.gle/AbC?utm_source=mail"),
            "https://forms.gle/AbC",
        )

    def test_unsubscribe_tracking_is_never_an_application_link(self):
        self.assertEqual(
            mail.canonical_application_url(
                "https://example.com/unsubscribe?token=secret"
            ),
            "",
        )

    def test_invented_model_link_not_rendered(self):
        post = mail.normalize_email(detail())
        cards = mail.approved_email_cards(
            post,
            dict(
                decision=True, opportunities=[verdict(url="https://evil.example/fake")]
            ),
            "https://forms.gle/AbC123",
        )
        self.assertEqual(cards[0][0]["_cleaned_body"], "")

    def test_each_bundle_child_has_separate_source_and_links(self):
        post = mail.normalize_email(detail())
        cards = mail.approved_email_cards(
            post,
            dict(
                decision=True,
                opportunities=[
                    verdict("ML Lab internship"),
                    verdict("Vision Lab internship", url="https://forms.gle/DEF"),
                ],
            ),
            "https://forms.gle/AbC123 https://forms.gle/DEF",
        )
        self.assertEqual(len(cards), 2)
        self.assertNotEqual(cards[0][0]["pstNo"], cards[1][0]["pstNo"])
        self.assertNotIn("DEF", cards[0][0]["_cleaned_body"])
        self.assertNotIn("pstCn", cards[0][0])
        self.assertNotIn("users", cards[0][0])

    def test_nonshareable_model_result_is_excluded(self):
        item = verdict()
        item["shareable"] = False
        cards = mail.approved_email_cards(
            mail.normalize_email(detail()),
            dict(decision=True, opportunities=[item]),
            "",
        )
        self.assertEqual(cards, [])

    def test_mixed_rejections_do_not_discard_approved_siblings(self):
        rejected = verdict("Expired call")
        rejected["decision"] = False
        private = verdict("Private decision")
        private["shareable"] = False
        cards = mail.approved_email_cards(
            mail.normalize_email(detail()),
            dict(decision=True, opportunities=[rejected, verdict(), private]),
            "",
        )
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0][1]["title"], "Research internship")

    def test_all_rejected_bundle_is_not_a_processing_error(self):
        rejected = verdict()
        rejected["decision"] = False
        cards = mail.approved_email_cards(
            mail.normalize_email(detail()),
            dict(decision=False, opportunities=[rejected]),
            "",
        )
        self.assertEqual(cards, [])

    def test_inconsistent_bundle_is_not_committed(self):
        with self.assertRaises(mail.DoorayError):
            mail.approved_email_cards(
                mail.normalize_email(detail()),
                dict(decision=True, opportunities=[]),
                "",
            )


class ClientContractTests(OfflineTestCase):
    def response(self, result):
        r = Mock(status_code=200)
        r.json.return_value = {"header": {"isSuccessful": True}, "result": result}
        return r

    def test_receive_ordered_listing_batches_envelopes_without_search(self):
        session = Mock()
        session.request.return_value = self.response({"contents": [envelope()]})
        rows = mail.DoorayClient(session).list_page(0)
        self.assertIn("mailSummary", rows[0])
        call = session.request.call_args
        self.assertEqual(call.args[:2], ("GET", mail.MAIL_BASE + "/v2/wapi/mails"))
        self.assertEqual(call.kwargs["params"]["order"], "-createdAt")
        self.assertEqual(
            call.kwargs["params"]["exceptFolders"], "draft,spam,trash,approvemail"
        )
        self.assertNotIn("unread", json.dumps(call.kwargs))
        self.assertNotIn("since", call.kwargs["params"])

    def test_incomplete_envelope_fails_closed(self):
        session = Mock()
        session.request.return_value = self.response({"contents": [{"id": "123"}]})
        with self.assertRaises(mail.DoorayError):
            mail.DoorayClient(session).list_page(0)

    def test_expected_mailbox_is_verified(self):
        s = Mock()
        s.request.return_value = self.response(
            {"content": {"emailAddress": "someone@example.com"}}
        )
        with self.assertRaises(mail.DoorayError):
            mail.DoorayClient(s).verify_identity()

    def test_only_get_is_used_for_message_detail(self):
        s = Mock()
        s.request.return_value = self.response({"content": detail()})
        mail.DoorayClient(s).detail("mail:123")
        self.assertEqual(
            s.request.call_args.args[:2], ("GET", mail.MAIL_BASE + "/v2/wapi/mails/123")
        )

    def test_5xx_retries_are_bounded(self):
        s = Mock()
        s.request.return_value = Mock(status_code=503, headers={})
        with patch("kaist_scout.mailbox.time.sleep"), self.assertRaises(mail.DoorayError):
            mail.DoorayClient(s).request("GET", "/v2/wapi/members/me")
        self.assertEqual(s.request.call_count, 3)

    def test_auth_redirect_is_not_misread_as_an_empty_mailbox(self):
        s = Mock()
        s.request.return_value = Mock(status_code=302)
        client = mail.DoorayClient(s)
        client.login = Mock(side_effect=mail.DoorayError("auth"))
        with self.assertRaises(mail.DoorayError):
            client.list_page(0)

    def test_saml_response_can_only_go_to_exact_mail_callback(self):
        r = Mock(
            url="https://sso.kaist.ac.kr/auth/kaist/user/saml/login/link/redirect",
            text='<form action="https://evil.example"><input name="SAMLResponse" value="secret"></form>',
        )
        s = Mock()
        with self.assertRaises(mail.DoorayError):
            mail._finish_saml(s, r)
        s.post.assert_not_called()


class SharedPipelineTests(OfflineTestCase):
    def test_cross_run_mail_copies_match_observed_title_and_date_formats(self):
        cases = [
            ("KAIST Fun Run Competition", "KAIST Fun Run 2026",
             "2026-10-28 18:00 KST", "October 28, 2026 at 18:00 KST"),
            ("2026 XR·AI Winter School", "2026 XR·AI Winter School & Undergraduate Hackathon",
             "2026-11-06 (Undergraduate application and idea submission)", "2026-11-06"),
            ("Team Fitness Challenge: United We Win", "Team Fitness Challenge: 'United We Win' – Call for Teams",
             "First-come, first-served (opened October 19, 2026)",
             "First-come, first-served basis (from October 19, 2026)"),
        ]
        for title, prior_title, cutoff, prior_cutoff in cases:
            with self.subTest(title=title):
                item = verdict(title)
                item["deadline"] = cutoff
                cards = mail.approved_email_cards(
                    mail.normalize_email(detail()), dict(decision=True, opportunities=[item]), ""
                )
                prior = {"previous": dict(
                    status="evaluated", decision=True, pst_no="456", writer="opaque_board_writer",
                    en_title=prior_title, deadline=prior_cutoff,
                )}
                self.assertEqual(scout.consolidate_approved_opportunities(cards, [], prior), [])

    def test_same_run_mail_board_copies_merge_with_normalized_cutoffs(self):
        item = verdict("2026 XR·AI Winter School")
        item["deadline"] = "2026-11-06 (application cutoff)"
        cards = mail.approved_email_cards(
            mail.normalize_email(detail()), dict(decision=True, opportunities=[item]), ""
        )
        board = dict(pstNo="456", boardNo=1020, boardNm="Integrated Notice", pstWrtrId="office123")
        previous = verdict("2026 XR·AI Winter School & Undergraduate Hackathon")
        previous["deadline"] = "November 6, 2026"
        result = scout.consolidate_approved_opportunities([(board, previous)] + cards, [])
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result[0][0]["_merged_pst_nos"]), 2)

    def test_normalized_mail_match_preserves_distinct_and_ambiguous_calls(self):
        cases = [
            ("KAIST Work Study Recruitment", "KAIST Work Study Recruitment", "2026-11-06", "November 6, 2026"),
            ("Summer School", "Summer School", "2026-11-06", "November 6, 2026"),
            ("XR AI Winter School Alpha", "XR AI Winter School Beta", "2026-11-06", "November 6, 2026"),
            ("KAIST Fun Run", "KAIST Fun Run", "2026-10-28 18:00", "October 28, 2026 at 23:59"),
            ("KAIST Fun Run", "KAIST Fun Run", "2026-10-28 6:00 AM", "October 28, 2026 at 6:00 PM"),
            ("KAIST Fun Run", "KAIST Fun Run", "2026-10-28 18:00 PST", "October 28, 2026 at 18:00 KST"),
            ("KAIST Fun Run", "KAIST Fun Run", "2026-11-06", "November 7, 2026"),
            ("KAIST Fun Run", "KAIST Fun Run", "2026-11-06", "November 6, 2026 or November 7, 2026"),
            ("KAIST Fun Run", "KAIST Fun Run", "2026-02-30", "February 30, 2026"),
        ]
        for a, b, cutoff_a, cutoff_b in cases:
            with self.subTest(a=a, cutoff=cutoff_b):
                self.assertFalse(scout._is_mail_cross_source_twin(
                    "mail:123:child", a, cutoff_a, "456", b, cutoff_b,
                ))

    def test_mail_normalization_does_not_merge_two_calls_in_one_bundle(self):
        items = [verdict("2026 XR·AI Winter School"), verdict("2026 XR·AI Winter School Hackathon")]
        for item in items:
            item["deadline"] = "November 6, 2026"
        cards = mail.approved_email_cards(
            mail.normalize_email(detail()), dict(decision=True, opportunities=items), ""
        )
        self.assertEqual(len(scout.consolidate_approved_opportunities(cards, [])), 2)

    def test_all_three_source_links_render_in_one_card(self):
        post = dict(
            pstNo="123",
            boardNo=1020,
            boardNm="Integrated Notice",
            pstTtl="Research internship",
            _merged_pst_nos=["123", "ara:456", "mail:789:abc"],
        )
        _, body = digest.build_digest_email(
            [(post, verdict())], scan_date_str="Oct 25, 2026"
        )
        self.assertIn("portal.kaist.ac.kr", body)
        self.assertIn("newara.sparcs.org/post/456", body)
        self.assertIn("kaist.gov-dooray.com/mail/all/789", body)
        self.assertEqual(body.count('class="opportunity-card"'), 1)

    def test_email_card_has_correct_source_label_and_no_private_subject(self):
        cards = mail.approved_email_cards(
            mail.normalize_email(detail()),
            dict(decision=True, opportunities=[verdict()]),
            "https://forms.gle/AbC123",
        )
        _, body = digest.build_digest_email(cards)
        self.assertIn("Open Post on KAIST Email", body)
        self.assertNotIn("research@kaist.ac.kr", body)
        self.assertIn("https://forms.gle/AbC123", body)

    def test_same_deadline_different_calls_in_bundle_are_not_merged(self):
        items = [
            verdict("Machine Learning Lab winter internship"),
            verdict("Machine Learning Lab summer internship"),
        ]
        cards = mail.approved_email_cards(
            mail.normalize_email(detail()), dict(decision=True, opportunities=items), ""
        )
        self.assertEqual(len(scout.consolidate_approved_opportunities(cards, [])), 2)

    def test_email_twins_of_board_opportunities_merge(self):
        cards = mail.approved_email_cards(
            mail.normalize_email(detail()),
            dict(decision=True, opportunities=[verdict()]),
            "",
        )
        board = dict(
            pstNo="456",
            boardNo=1020,
            boardNm="Integrated Notice",
            pstTtl="연구인턴",
            regDt=NOW.isoformat(),
        )
        combined = scout.consolidate_approved_opportunities(
            [(board, verdict())] + cards, []
        )
        self.assertEqual(len(combined), 1)
        self.assertTrue(
            any(i.startswith("mail:") for i in combined[0][0]["_merged_pst_nos"])
        )

    def test_mail_register_roundtrips_without_polluting_board_id_caps(self):
        old_path = scout.SEEN_POSTS_FILE
        old_meta = scout._STATE_META.copy()
        try:
            with tempfile.TemporaryDirectory() as temp:
                scout.SEEN_POSTS_FILE = str(Path(temp) / "seen.json")
                ledger = mail.EmailRegister({}, NOW)
                ledger.discover(FakeClient([[envelope()]]), lambda: None)
                scout._STATE_META = {"kaist_email": ledger.state}
                scout.save_seen_state({"123", "ara:456"}, {}, NOW)
                ids, _ = scout.load_seen_state(NOW)
                self.assertEqual(ids, {"123", "ara:456"})
                self.assertIn("123", scout._STATE_META["kaist_email"]["messages"])
        finally:
            scout.SEEN_POSTS_FILE = old_path
            scout._STATE_META = old_meta

    def test_reauth_uses_existing_newara_signature(self):
        scout._NEWARA_REAUTH_COUNT = 0
        with (
            patch("kaist_scout.scout.authenticate_newara", return_value=True) as auth,
            patch("kaist_scout.scout.verify_newara_session", return_value="unauthorized"),
            patch("kaist_scout.scout.automated_login_available", return_value=True),
        ):
            self.assertEqual(
                scout._recover_from_newara_unauthorized(requests.Session()), "reauthed"
            )
            auth.assert_called_once()
            self.assertNotIn("force_relogin", auth.call_args.kwargs)


class DeliveryRegressionTests(OfflineTestCase):
    def test_missing_smtp_secret_is_a_delivery_failure(self):
        with patch.dict("os.environ", {"SMTP_PASS": ""}):
            self.assertFalse(scout.send_daily_digest_email([], scan_date_str="test"))

    def test_large_digest_keeps_every_opportunity(self):
        cards = []
        for n in range(100):
            post = {
                "pstNo": str(n + 100),
                "boardNo": 1020,
                "boardNm": "Integrated Notice",
                "pstTtl": f"Opportunity {n}",
            }
            ev = verdict(f"Unique opportunity {n}")
            ev["summary"] = "Useful opportunity details. " * 100
            cards.append((post, ev))
        _, body = digest.build_digest_email(cards)
        for n in range(100):
            self.assertIn(f"Unique opportunity {n}", body)
        self.assertLessEqual(len(body.encode()), digest.EMAIL_HTML_BUDGET_BYTES)

    def test_personalized_application_url_is_excluded(self):
        self.assertEqual(
            mail.canonical_application_url(
                "https://example.com/apply?token=personal-secret"
            ),
            "",
        )
        self.assertEqual(
            mail.canonical_application_url(
                "https://docs.google.com/forms/d/ABC?entry.123=student-name"
            ),
            "",
        )

    def test_inconclusive_preview_is_reviewed_from_body(self):
        row = envelope(subject="An announcement")
        row["mailSummary"]["previewText"] = "Dear members, see below for details."
        self.assertEqual(mail.envelope_filter(row), "")
        full = detail(subject="An announcement")
        self.assertEqual(mail.envelope_filter(full), "")

    def test_generic_document_requirements_are_not_private_correspondence(self):
        public = "Scholarship applicants must provide proof of enrollment and a passport copy."
        self.assertIsNone(mail.private_body_pattern().search(public))


class EmailImageTests(OfflineTestCase):
    def test_tracking_image_is_not_requested(self):
        d = detail()
        d["body"]["content"] = '<img src="https://tracking.example/open?id=private">'
        post = mail.normalize_email(d)
        self.assertNotIn("tracking.example", post["pstCn"])
        self.assertEqual(post["_email_skipped_images"], 1)

    def test_static_public_poster_is_retained(self):
        d = detail()
        d["body"]["content"] = '<img src="https://example.edu/poster.png?w=800">'
        self.assertIn("poster.png", mail.normalize_email(d)["pstCn"])

    def test_cid_is_bound_to_its_own_message(self):
        d = detail()
        d["body"]["content"] = '<img src="cid:poster@dooray.com">'
        self.assertIn(
            "/mails/123/contents/poster@dooray.com?type=raw",
            mail.normalize_email(d)["pstCn"],
        )

    def test_image_cannot_read_another_private_message(self):
        d = detail()
        d["body"]["content"] = (
            '<img src="https://kaist.gov-dooray.com/mails/999/contents/image">'
        )
        self.assertNotIn("/mails/999/", mail.normalize_email(d)["pstCn"])

    def test_failed_poster_only_message_stays_pending(self):
        register = mail.EmailRegister({}, NOW)
        client = FakeClient([[envelope()]])
        register.discover(client, lambda: None)
        d = detail()
        d["body"]["content"] = (
            '<img src="/mails/123/contents/poster@dooray.com?type=raw">'
        )
        client.detail.return_value = d
        evaluate = Mock()
        register.process(
            register.candidates()[0],
            client,
            scout.clean_html_for_ai,
            Mock(return_value=[]),
            evaluate,
        )
        evaluate.assert_not_called()
        self.assertEqual(
            register.messages["123"]["reason"], "poster_or_attachment_unavailable"
        )


class StateAndAccessGuardTests(OfflineTestCase):
    def test_saml_navigation_accepts_html(self):
        client = mail.DoorayClient()
        self.assertEqual(client.session.headers["Accept"], "*/*")

    def test_mailbox_write_route_cannot_be_called(self):
        session = Mock()
        client = mail.DoorayClient(session)
        with self.assertRaises(mail.DoorayError):
            client.request("POST", "/v2/wapi/mails/set-read")
        session.request.assert_not_called()

    def test_corrupt_history_is_never_silently_reinitialized(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            path.write_text("{broken")
            with (
                patch.object(scout, "SEEN_POSTS_FILE", str(path)),
                patch.dict("os.environ", {"KAIST_EMAIL_ENABLED": "true"}),
                self.assertRaises(RuntimeError),
            ):
                scout.load_seen_state(NOW)
            self.assertEqual(path.read_text(), "{broken")


class ReceiveCursorTests(OfflineTestCase):
    def test_resume_after_large_deletions_does_not_skip_unseen_mail(self):
        rows = [
            envelope(str(n), createdAt=(NOW - timedelta(minutes=n + 1)).isoformat())
            for n in range(600)
        ]
        ledger = mail.EmailRegister({}, NOW)
        checkpoints = []

        def interrupt():
            checkpoints.append(1)
            if len(checkpoints) == 3:
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            ledger.discover(
                FakeClient([rows[i : i + 100] for i in range(0, 600, 100)]), interrupt
            )
        remaining = rows[170:]
        client = FakeClient(
            [remaining[i : i + 100] for i in range(0, len(remaining), 100)]
        )
        self.assertTrue(ledger.discover(client, lambda: None))
        self.assertEqual(set(ledger.messages), {str(n) for n in range(600)})

    def test_resume_locates_frontier_without_reloading_every_covered_page(self):
        rows = [
            envelope(str(n), createdAt=(NOW - timedelta(minutes=n + 1)).isoformat())
            for n in range(1000)
        ]
        pages = [rows[i : i + 100] for i in range(0, 1000, 100)]
        ledger = mail.EmailRegister({}, NOW)
        checkpoints = []

        def interrupt():
            checkpoints.append(1)
            if len(checkpoints) == 8:
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            ledger.discover(FakeClient(pages), interrupt)
        client = FakeClient(pages)
        self.assertTrue(ledger.discover(client, lambda: None))
        self.assertEqual(len(ledger.messages), 1000)
        self.assertNotIn(1, client.calls)
        self.assertLess(len(client.calls), 10)

    def test_arrivals_after_frozen_upper_bound_are_collected_next_scan(self):
        future = envelope("999", createdAt=(NOW + timedelta(minutes=2)).isoformat())
        ledger = mail.EmailRegister({}, NOW)
        ledger.discover(FakeClient([[future, envelope()]]), lambda: None)
        self.assertNotIn("999", ledger.messages)
        next_run = mail.EmailRegister(ledger.state, NOW + timedelta(minutes=5))
        next_run.discover(FakeClient([[future, envelope()]]), lambda: None)
        self.assertIn("999", next_run.messages)

    def test_server_sort_drift_is_detected(self):
        session = Mock()
        session.request.return_value = ClientContractTests().response(
            {
                "contents": [
                    envelope("1", createdAt=(NOW - timedelta(days=2)).isoformat()),
                    envelope("2"),
                ]
            }
        )
        with self.assertRaises(mail.DoorayError):
            mail.DoorayClient(session).list_page(0)


class PosterRecallTests(OfflineTestCase):
    def test_generic_subject_inline_poster_receives_media_inspection(self):
        row = detail(subject="Important announcement")
        row["mail"]["previewText"] = ""
        row["body"]["content"] = (
            '<img src="/mails/123/contents/poster@dooray.com?type=raw">'
        )
        self.assertEqual(mail.envelope_filter(row), "")

    def test_rule_update_requeues_affected_rejections_only(self):
        ledger = mail.EmailRegister({}, NOW)
        ledger.messages.update(
            {
                "1": dict(
                    status="ignored",
                    reason="no_opportunity_signal",
                    created_at=NOW.isoformat(),
                ),
                "2": dict(
                    status="ignored",
                    reason="private_correspondence",
                    created_at=NOW.isoformat(),
                ),
                "3": dict(status="delivered", reason="", created_at=NOW.isoformat()),
            }
        )
        ledger.state["filter_version"] = 1
        resumed = mail.EmailRegister(ledger.state, NOW)
        self.assertEqual(resumed.messages["1"]["status"], "pending")
        self.assertEqual(resumed.messages["2"]["status"], "ignored")
        self.assertEqual(resumed.messages["3"]["status"], "delivered")
        resumed.messages["1"].update(status="ignored", reason="no_opportunity_signal")
        again = mail.EmailRegister(resumed.state, NOW)
        self.assertEqual(again.messages["1"]["status"], "ignored")


class RepeatedFailureTests(OfflineTestCase):
    def ledger(self):
        ledger = mail.EmailRegister({}, NOW)
        ledger.discover(FakeClient([[envelope()]]), lambda: None)
        return ledger

    def test_repeated_failure_surfaces_once_without_private_content(self):
        ledger = self.ledger()
        for _ in range(mail.MAX_PROCESSING_FAILURES):
            ledger.defer("123", "unreadable")
        self.assertEqual(ledger.messages["123"]["status"], "needs_review")
        self.assertEqual(ledger.candidates(), [])
        items = ledger.review_items()
        self.assertEqual(len(items), 1)
        self.assertNotIn("Research internship", json.dumps(items))
        subject, body = digest.build_digest_email([], unprocessed_items=items)
        self.assertIn("1 To Review", subject)
        self.assertIn("kaist.gov-dooray.com/mail/all/123", body)
        self.assertTrue(ledger.has_pending())
        ledger.delivery_succeeded()
        self.assertEqual(ledger.review_items(), [])
        self.assertFalse(ledger.has_pending())
        self.assertIn("123", ledger.messages)

    def test_failed_review_notification_remains_in_outbox(self):
        ledger = self.ledger()
        for _ in range(mail.MAX_PROCESSING_FAILURES):
            ledger.defer("123", "unreadable")
        resumed = mail.EmailRegister(
            json.loads(json.dumps(ledger.state)), NOW + timedelta(days=1)
        )
        self.assertEqual(len(resumed.review_items()), 1)
        self.assertEqual(resumed.candidates(), [])

    def test_quota_deferrals_never_trigger_manual_review(self):
        ledger = self.ledger()
        for _ in range(20):
            ledger.defer("123", "ai_quota", False)
        self.assertEqual(ledger.messages["123"]["attempts"], 0)
        self.assertEqual(ledger.messages["123"]["status"], "pending")
        self.assertEqual(ledger.review_items(), [])


if __name__ == "__main__":
    unittest.main()
