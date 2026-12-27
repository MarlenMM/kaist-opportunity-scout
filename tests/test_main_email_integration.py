from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import requests
import support  # noqa: F401  (test configuration; must precede kaist_scout)
from kaist_scout import scout
from test_kaist_email import NOW, FakeClient, OfflineTestCase, envelope, verdict


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


class MainIntegrationTests(OfflineTestCase):
    def run_main(self, path, sender, email_client=None, eval_calls=None, email_verdict=None,
                 published_at=None, portal_complete=True, portal_error=False, run_kind="manual"):
        client = email_client or FakeClient([[envelope()]])
        client.login = Mock()
        board = {
            "pstNo": "456",
            "boardNo": 1020,
            "boardNm": "Integrated Notice",
            "pstTtl": "Technology travel grant applications",
            "regDt": (published_at or NOW).isoformat(),
            "atchFileCnt": 0,
        }
        ara = {
            "_source": "newara", "pstNo": "ara:789", "boardNo": "ara_2",
            "boardNm": "Ara • Students Group", "pstTtl": "Robotics contest applications",
            "regDt": (published_at or NOW).isoformat(), "atchFileCnt": 0,
        }
        portal_listing = scout.NoticeListing([board])
        portal_listing.complete = portal_complete

        def evaluate(**kw):
            if eval_calls is not None:
                eval_calls.append(kw["notice_info"].get("_source", "portal"))
            if kw["notice_info"].get("_source") == "email":
                return dict(decision=True, opportunities=[email_verdict or verdict()])
            if kw["notice_info"].get("_source") == "newara":
                return verdict("Robotics contest", organizer="Robotics Society")
            return verdict("Technology travel grant", organizer="Travel Office")

        with (
            patch.dict(
                "os.environ",
                {
                    "GEMINI_API_KEY": "test",
                    "KAIST_EMAIL_ENABLED": "true",
                    "SCOUT_RUN_KIND": run_kind,
                },
            ),
            patch.object(scout, "datetime", FrozenDateTime),
            patch.object(scout, "SEEN_POSTS_FILE", str(path)),
            patch.object(scout.genai, "Client", return_value=Mock()),
            patch.object(scout, "get_portal_session", return_value=requests.Session()),
            patch.object(scout, "get_newara_session", return_value=requests.Session()),
            patch.object(scout, "verify_portal_session", return_value="ok"),
            patch.object(scout, "verify_newara_session", return_value="ok"),
            patch.object(scout, "fetch_recent_notices", return_value=portal_listing,
                         side_effect=RuntimeError("offline") if portal_error else None) as portal_fetch,
            patch.object(scout, "fetch_recent_newara_notices", return_value=[ara]),
            patch.object(scout, "fetch_newara_article_detail", return_value={
                "pstCn": "Build a robot, compete with a team, and win a research prize."
            }),
            patch.object(
                scout,
                "fetch_notice_detail",
                return_value={"pstCn": "Paid study travel opportunity. Apply to join."},
            ),
            patch.object(scout, "DoorayClient", return_value=client) as mail_factory,
            patch.object(scout, "download_media_and_attachments", return_value=[]),
            patch.object(scout, "evaluate_notice", side_effect=evaluate),
            patch.object(scout, "send_daily_digest_email", sender),
        ):
            scout.main()
            mail_factory.assert_called_once_with()
            if published_at and published_at < NOW - timedelta(hours=48):
                self.assertIsNone(portal_fetch.call_args.kwargs["seen_posts"])
                self.assertLess(portal_fetch.call_args.kwargs["cutoff_dt"], published_at)
        return client

    def prior_checkpoint(self, path):
        previous = (NOW - timedelta(days=5)).isoformat()
        path.write_text(json.dumps({
            "post_ids": [], "canonical_titles": {},
            "board_scan_watermarks": {"portal": previous, "newara": previous},
            "last_completed_run_kst": previous,
        }))
        return previous

    def test_outage_posts_older_than_48_hours_are_processed_and_checkpointed(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            self.prior_checkpoint(path)
            calls = []
            sender = Mock(return_value=True)
            self.run_main(path, sender, eval_calls=calls, published_at=NOW - timedelta(days=3))
            self.assertEqual(set(calls), {"portal", "newara", "email"})
            self.assertEqual(len(sender.call_args.args[0]), 3)
            state = json.loads(path.read_text())
            self.assertEqual(set(state["board_scan_watermarks"]), {"portal", "newara"})
            self.assertEqual(state["board_scan_incomplete"], [])
            self.assertTrue(all(scout.parse_post_datetime(t) == NOW for t in state["board_scan_watermarks"].values()))

    def test_source_failure_advances_only_the_other_source(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            previous = self.prior_checkpoint(path)
            self.run_main(path, Mock(return_value=True), portal_error=True)
            state = json.loads(path.read_text())
            self.assertEqual(state["board_scan_watermarks"]["portal"], previous)
            self.assertEqual(scout.parse_post_datetime(state["board_scan_watermarks"]["newara"]), NOW)
            self.assertEqual(state["board_scan_incomplete"], ["portal"])
            self.assertEqual(state["last_completed_run_kst"], previous)

    def test_incomplete_scan_does_not_advance_or_skip_the_backup(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            previous = self.prior_checkpoint(path)
            self.run_main(path, Mock(return_value=True), portal_complete=False)
            state = json.loads(path.read_text())
            self.assertEqual(state["board_scan_watermarks"]["portal"], previous)
            self.assertEqual(state["board_scan_incomplete"], ["portal"])
            state["last_completed_run_kst"] = (NOW - timedelta(hours=1)).isoformat()
            path.write_text(json.dumps(state))
            sender = Mock(return_value=True)
            self.run_main(path, sender, run_kind="backup")
            sender.assert_not_called()
            state = json.loads(path.read_text())
            self.assertEqual(state["board_scan_incomplete"], [])
            self.assertEqual(scout.parse_post_datetime(state["board_scan_watermarks"]["portal"]), NOW)

    def test_smtp_failure_retains_previous_collection_watermarks(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            previous = self.prior_checkpoint(path)
            with self.assertRaises(SystemExit):
                self.run_main(path, Mock(return_value=False))
            state = json.loads(path.read_text())
            self.assertEqual(set(state["board_scan_watermarks"].values()), {previous})
            self.assertTrue(state["pending_retry_ids"])

    def test_three_source_flow_sends_exactly_one_combined_email(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            sender = Mock(return_value=True)
            self.run_main(path, sender)
            sender.assert_called_once()
            cards = sender.call_args.args[0]
            self.assertEqual(len(cards), 3)
            self.assertEqual(
                {p.get("_source", "portal") for p, _ in cards}, {"portal", "newara", "email"}
            )
            state = json.loads(path.read_text())
            self.assertEqual(
                state["kaist_email"]["messages"]["123"]["status"], "delivered"
            )
            self.assertIn("last_completed_run_kst", state)
            self.assertNotIn("research@kaist.ac.kr", path.read_text())

    def test_repeat_run_uses_no_models_or_digest_for_processed_messages(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            calls = []
            self.run_main(path, Mock(return_value=True), eval_calls=calls)
            self.assertEqual(set(calls), {"portal", "newara", "email"})
            calls.clear()
            sender = Mock(return_value=True)
            client = self.run_main(path, sender, eval_calls=calls)
            client.detail.assert_not_called()
            sender.assert_not_called()
            self.assertEqual(calls, [])

    def test_mail_already_delivered_by_board_is_acknowledged_without_smtp(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            path.write_text(json.dumps({
                "post_ids": ["456", "ara:789"],
                "canonical_titles": {"prior": {
                    "ts": NOW.isoformat(), "pst_no": "987", "writer": "office123",
                    "status": "evaluated", "decision": True,
                    "en_title": "2026 XR·AI Winter School & Undergraduate Hackathon",
                    "deadline": "2026-11-06",
                }},
            }))
            item = verdict("2026 XR·AI Winter School")
            item["deadline"] = "November 6, 2026 (application deadline)"
            sender = Mock(return_value=True)
            self.run_main(path, sender, email_verdict=item)
            sender.assert_not_called()
            state = json.loads(path.read_text())
            self.assertEqual(state["kaist_email"]["messages"]["123"]["status"], "delivered")

    def test_failed_delivery_retries_cached_email_and_finishes(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            calls = []
            with self.assertRaises(SystemExit):
                self.run_main(path, Mock(return_value=False), eval_calls=calls)
            state = json.loads(path.read_text())
            self.assertEqual(state["kaist_email"]["messages"]["123"]["status"], "ready")
            self.assertTrue(state["pending_retry_ids"])
            sender = Mock(return_value=True)
            second = self.run_main(path, sender, eval_calls=calls)
            self.assertEqual(calls.count("email"), 1)
            second.detail.assert_not_called()
            sender.assert_called_once()
            self.assertEqual(
                json.loads(path.read_text())["kaist_email"]["messages"]["123"][
                    "status"
                ],
                "delivered",
            )

    def test_mail_outage_does_not_block_board_digest_or_claim_completion(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            client = FakeClient()
            client.list_page = Mock(side_effect=RuntimeError("offline"))
            sender = Mock(return_value=True)
            self.run_main(path, sender, client)
            sender.assert_called_once()
            self.assertEqual(len(sender.call_args.args[0]), 2)
            state = json.loads(path.read_text())
            self.assertNotIn("last_completed_run_kst", state)
            self.assertIn("scan", state["kaist_email"])

    def test_time_budget_keeps_email_pending_for_later(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            calls = []
            output = io.StringIO()
            with (
                patch.object(scout, "RUN_TIME_BUDGET_SECONDS", -1),
                patch("sys.stdout", output),
            ):
                self.run_main(path, Mock(return_value=True), eval_calls=calls)
            self.assertIn("pending=1", output.getvalue())
            self.assertIn("1 email pending", output.getvalue())
            state = json.loads(path.read_text())
            self.assertEqual(calls, [])
            self.assertEqual(
                state["kaist_email"]["messages"]["123"]["status"], "pending"
            )
            self.assertNotIn("mail:123", state.get("pending_retry_ids", {}))

    def test_cancellation_after_mail_checkpoint_keeps_boards_uncommitted(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            with (
                patch.object(
                    scout,
                    "consolidate_approved_opportunities",
                    side_effect=KeyboardInterrupt,
                ),
                self.assertRaises(KeyboardInterrupt),
            ):
                self.run_main(path, Mock(return_value=True))
            state = json.loads(path.read_text())
            self.assertEqual(state["kaist_email"]["messages"]["123"]["status"], "ready")
            self.assertNotIn("456", state["post_ids"])


if __name__ == "__main__":
    unittest.main()
