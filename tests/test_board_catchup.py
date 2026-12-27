from datetime import timedelta
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch

import support  # noqa: F401  (test configuration; must precede kaist_scout)
from kaist_scout import scout
from test_kaist_email import NOW, OfflineTestCase


class BoardCheckpointTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        context = patch.object(scout, "_STATE_META", {})
        context.start()
        self.addCleanup(context.stop)

    def test_recent_checkpoint_keeps_normal_48_hour_window(self):
        scout._STATE_META["board_scan_watermarks"] = {"portal": (NOW - timedelta(days=1)).isoformat()}
        self.assertEqual(scout.board_scan_cutoff("portal", NOW), NOW - timedelta(hours=48))

    def test_sources_catch_up_independently_after_long_outage(self):
        scout._STATE_META["board_scan_watermarks"] = {
            "portal": (NOW - timedelta(days=5)).isoformat(),
            "newara": (NOW - timedelta(days=1)).isoformat(),
        }
        self.assertEqual(scout.board_scan_cutoff("portal", NOW), NOW - timedelta(days=5, hours=2))
        self.assertEqual(scout.board_scan_cutoff("newara", NOW), NOW - timedelta(hours=48))

    def test_legacy_state_bootstraps_from_last_completed_scan(self):
        scout._STATE_META["last_completed_run_kst"] = (NOW - timedelta(days=4)).isoformat()
        self.assertEqual(scout.board_scan_cutoff("portal", NOW), NOW - timedelta(days=4, hours=2))

    def test_invalid_and_future_markers_do_not_create_bad_cutoffs(self):
        for value in ("invalid", (NOW + timedelta(days=1)).isoformat()):
            scout._STATE_META["board_scan_watermarks"] = {"portal": value}
            self.assertEqual(scout.board_scan_cutoff("portal", NOW), NOW - timedelta(hours=48))

    def test_scan_metadata_roundtrips(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(scout, "SEEN_POSTS_FILE", str(Path(temp) / "state.json")):
            scout._STATE_META.update(board_scan_watermarks={"portal": NOW.isoformat()}, board_scan_incomplete=["newara"])
            scout.save_seen_state(set(), {}, NOW)
            scout.load_seen_state(NOW)
            self.assertEqual(scout._STATE_META["board_scan_watermarks"], {"portal": NOW.isoformat()})
            self.assertEqual(scout._STATE_META["board_scan_incomplete"], ["newara"])
            self.assertEqual(json.loads(Path(scout.SEEN_POSTS_FILE).read_text())["board_scan_incomplete"], ["newara"])


class ListingCoverageTests(OfflineTestCase):
    def response(self, data):
        response = Mock(status_code=200)
        response.json.return_value = data
        return response

    def portal(self, when):
        return {"pstNo": "123", "regDt": when.isoformat(), "pstGroupLvl": 0}

    def ara(self, when):
        return {"id": 123, "created_at": when.isoformat(), "title": "Research call", "parent_board": 2}

    def test_empty_and_old_portal_pages_prove_coverage(self):
        for data in ([], [self.portal(NOW - timedelta(days=3))]):
            session = Mock()
            session.get.return_value = self.response({"data": data})
            result = scout.fetch_recent_notices(session, cutoff_dt=NOW - timedelta(days=2))
            self.assertTrue(result.complete)
            session.get.assert_called_once()

    def test_portal_page_cap_keeps_partial_records_without_claiming_completion(self):
        session = Mock()
        session.get.return_value = self.response({"data": [self.portal(NOW)]})
        result = scout.fetch_recent_notices(session, cutoff_dt=NOW - timedelta(days=5), max_pages=1)
        self.assertEqual(len(result), 1)
        self.assertFalse(result.complete)

    def test_portal_time_limit_keeps_checkpoint_incomplete(self):
        session = Mock()
        with patch("kaist_scout.scout.time.monotonic", return_value=100):
            result = scout.fetch_recent_notices(session, cutoff_dt=NOW, deadline_monotonic=99)
        self.assertFalse(result.complete)
        session.get.assert_not_called()

    def test_ara_exhausted_and_old_pages_prove_coverage(self):
        for data in (
            {"results": [], "next": None},
            {"results": [self.ara(NOW)], "next": None},
            {"results": [self.ara(NOW - timedelta(days=3))], "next": "next"},
        ):
            session = Mock()
            session.get.return_value = self.response(data)
            result = scout.fetch_recent_newara_notices(session, cutoff_dt=NOW - timedelta(days=2))
            self.assertTrue(result.complete)
            session.get.assert_called_once()

    def test_ara_page_cap_keeps_partial_records_without_claiming_completion(self):
        session = Mock()
        session.get.return_value = self.response({"results": [self.ara(NOW)], "next": "next"})
        result = scout.fetch_recent_newara_notices(session, cutoff_dt=NOW - timedelta(days=5), max_pages_per_board=1)
        self.assertEqual(len(result), 1)
        self.assertFalse(result.complete)

    def test_ara_time_limit_keeps_checkpoint_incomplete(self):
        session = Mock()
        with patch("kaist_scout.scout.time.monotonic", return_value=100):
            result = scout.fetch_recent_newara_notices(session, cutoff_dt=NOW, deadline_monotonic=99)
        self.assertFalse(result.complete)
        session.get.assert_not_called()
