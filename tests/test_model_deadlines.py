import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import support  # noqa: F401  (test configuration; must precede kaist_scout)
from kaist_scout import scout
from test_kaist_email import OfflineTestCase, detail, verdict
from kaist_scout.mailbox import normalize_email


class ModelDeadlineTests(OfflineTestCase):
    def post(self):
        return normalize_email(detail())

    def evaluate(self, client, **kwargs):
        return scout.evaluate_notice(
            client,
            self.post(),
            [],
            {m["name"]: 0 for m in scout.MODELS_CASCADE},
            set(),
            {},
            **kwargs,
        )

    def test_timeout_and_sdk_retries_are_explicit(self):
        options = scout._ai_http_options()
        self.assertEqual(options.timeout, 120000)
        self.assertEqual(options.retry_options.attempts, 1)

    def test_remaining_run_budget_caps_request_timeout(self):
        with patch("kaist_scout.scout.time.monotonic", return_value=100):
            options = scout._ai_http_options(110)
        self.assertEqual(options.timeout, 10000)

    def test_expired_budget_does_not_call_model(self):
        client = Mock()
        with patch("kaist_scout.scout.time.monotonic", return_value=100):
            result = self.evaluate(client, deadline_monotonic=99)
        self.assertEqual(result, {"_deferred": True, "_defer_reason": "time_budget"})
        client.models.generate_content.assert_not_called()

    def test_timeout_moves_to_next_model_without_nested_retries(self):
        client = Mock()
        client.models.generate_content.side_effect = [
            TimeoutError("test timeout"),
            Mock(text=json.dumps({"decision": True, "opportunities": [verdict()]})),
        ]
        with (
            patch("kaist_scout.scout.time.monotonic", return_value=100),
            patch("kaist_scout.scout.time.sleep") as sleep,
        ):
            result = self.evaluate(client, deadline_monotonic=200)
        self.assertTrue(result["decision"])
        calls = client.models.generate_content.call_args_list
        self.assertEqual(
            [c.kwargs["model"] for c in calls],
            [scout.MODELS_CASCADE[0]["name"], scout.MODELS_CASCADE[1]["name"]],
        )
        self.assertEqual(
            calls[0].kwargs["config"].http_options.retry_options.attempts, 1
        )
        sleep.assert_not_called()

    def test_pacing_cannot_sleep_past_delivery_budget(self):
        client = Mock()
        usage = {m["name"]: 0 for m in scout.MODELS_CASCADE}
        with (
            patch("kaist_scout.scout.time.monotonic", return_value=100),
            patch("kaist_scout.scout.time.sleep") as sleep,
        ):
            result = scout.evaluate_notice(
                client,
                self.post(),
                [],
                usage,
                set(),
                {scout.MODELS_CASCADE[0]["name"]: 99},
                deadline_monotonic=101,
            )
        self.assertEqual(result["_defer_reason"], "time_budget")
        sleep.assert_not_called()
        client.models.generate_content.assert_not_called()

    def test_expired_upload_budget_never_uploads(self):
        client = Mock()
        with patch("kaist_scout.scout.time.monotonic", return_value=100):
            result = scout._upload_visual_via_files_api(client, {"bytes": b"test"}, 99)
        self.assertIsNone(result)
        client.files.upload.assert_not_called()

    def test_failed_temporary_file_is_cleaned_up_with_bounded_timeout(self):
        client = Mock()
        client.files.upload.return_value = Mock(name="file", uri="uri", state="FAILED")
        result = scout._upload_visual_via_files_api(
            client, {"bytes": b"test", "filename": "poster.pdf"}
        )
        self.assertIsNone(result)
        client.files.delete.assert_called_once()
        self.assertEqual(
            client.files.delete.call_args.kwargs["config"].http_options.timeout, 10000
        )


class ServiceFallbackTests(OfflineTestCase):
    def test_latest_lite_is_available_as_outage_backstop(self):
        self.assertEqual(scout.MODELS_CASCADE[-1]["name"], "gemini-3.5-flash-lite")

    def test_lite_continues_past_twenty_calls_with_its_own_pacing(self):
        model = scout.MODELS_CASCADE[-1]
        self.assertEqual(model["daily_budget"], 500)
        client = Mock()
        client.models.generate_content.return_value = Mock(
            text=json.dumps({"decision": False, "opportunities": []})
        )
        usage = {model["name"]: 20}
        with (
            patch.object(scout, "MODELS_CASCADE", [model]),
            patch("kaist_scout.scout.time.monotonic", return_value=100),
            patch("kaist_scout.scout.time.sleep") as sleep,
        ):
            result = scout.evaluate_notice(
                client, normalize_email(detail()), [], usage, set(),
                {model["name"]: 98}, deadline_monotonic=200,
            )
        self.assertFalse(result["decision"])
        self.assertEqual(usage[model["name"]], 21)
        sleep.assert_called_once_with(2.5)

    def test_outage_is_not_approved_on_any_source(self):
        client = Mock()
        client.models.generate_content.side_effect = RuntimeError(
            "503 UNAVAILABLE: high demand"
        )
        usage = {m["name"]: 0 for m in scout.MODELS_CASCADE}
        with patch("kaist_scout.scout.time.monotonic", return_value=100), patch("kaist_scout.scout.time.sleep"):
            result = scout.evaluate_notice(
                client,
                {
                    "pstNo": "123",
                    "boardNo": 1020,
                    "pstTtl": "Announcement",
                    "pstCn": "Public text",
                },
                [],
                usage,
                set(),
                {},
            )
        self.assertTrue(result["_deferred"])
        self.assertEqual(result["_defer_reason"], "service_unavailable")
        self.assertNotIn("decision", result)

    def test_failed_provider_is_skipped_for_later_messages_in_cooldown(self):
        client = Mock()
        response = Mock(text=json.dumps({"decision": False, "opportunities": []}))
        client.models.generate_content.side_effect = [
            RuntimeError("503 UNAVAILABLE"),
            RuntimeError("503 UNAVAILABLE"),
            response,
            response,
        ]
        usage = {m["name"]: 0 for m in scout.MODELS_CASCADE}
        post = normalize_email(detail())
        with patch("kaist_scout.scout.time.monotonic", return_value=100), patch("kaist_scout.scout.time.sleep"):
            scout.evaluate_notice(client, post, [], usage, set(), {})
            scout.evaluate_notice(client, post, [], usage, set(), {})
        names = [
            c.kwargs["model"] for c in client.models.generate_content.call_args_list
        ]
        self.assertEqual(
            names,
            [scout.MODELS_CASCADE[0]["name"]] * 2
            + [scout.MODELS_CASCADE[1]["name"]] * 2,
        )

    def test_preprocessing_can_stop_when_every_provider_is_unavailable(self):
        with patch("kaist_scout.scout.time.monotonic", return_value=100):
            scout._MODEL_OUTAGE_UNTIL.update(
                {m["name"]: 200 for m in scout.MODELS_CASCADE}
            )
            self.assertTrue(scout._all_models_unavailable(set()))


class GeminiDecision1Tests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        scout._DECISION_TPM_WINDOW.clear()

    def _decision_response(
        self,
        noul=0.02,
        confidence=0.98,
        choice="routine_admin_or_passive",
        total_input_tokens=950,
    ):
        return SimpleNamespace(
            answers={
                "has_opportunity": SimpleNamespace(noul=noul, confidence=confidence),
                "reason": SimpleNamespace(
                    choice=choice,
                    confidence=confidence,
                    probabilities={choice: confidence, "eligible_opportunity": noul},
                ),
            },
            usage=SimpleNamespace(
                total_input_tokens=total_input_tokens,
                total_output_tokens=0,
                total_tokens=total_input_tokens,
            ),
            prompt_feedback=None,
        )

    def test_gemini_decision_1_rejects_notice_without_calling_flash(self):
        client = Mock()
        client.decisions.create.return_value = self._decision_response(
            noul=0.01, confidence=0.99, choice="routine_admin_or_passive"
        )
        usage = {scout.DECISION_MODEL_NAME: 0, **{m["name"]: 0 for m in scout.MODELS_CASCADE}}
        post = {
            "pstNo": "999",
            "boardNo": 1020,
            "pstTtl": "Dormitory W6 AC Maintenance",
            "pstCn": "<p>Routine air conditioner cleaning schedule.</p>",
        }
        with patch("kaist_scout.scout.time.monotonic", return_value=100), patch("kaist_scout.scout.time.sleep") as sleep:
            result = scout.evaluate_notice(client, post, [], usage, set(), {})
        self.assertFalse(result["decision"])
        self.assertIn("gemini-decision-1", result["rejection_reason"])
        self.assertEqual(usage[scout.DECISION_MODEL_NAME], 1)
        self.assertEqual(usage["gemini-3.8-flash"], 0)
        client.models.generate_content.assert_not_called()
        sleep.assert_not_called()

    def test_gemini_decision_1_rejects_email_bundle_without_calling_flash(self):
        client = Mock()
        client.decisions.create.return_value = self._decision_response(
            noul=0.02, confidence=0.98, choice="private_or_non_announcement"
        )
        usage = {scout.DECISION_MODEL_NAME: 0, **{m["name"]: 0 for m in scout.MODELS_CASCADE}}
        with patch("kaist_scout.scout.time.monotonic", return_value=100), patch("kaist_scout.scout.time.sleep"):
            result = scout.evaluate_notice(client, normalize_email(detail()), [], usage, set(), {})
        self.assertEqual(result["decision"], False)
        self.assertEqual(result["opportunities"], [])
        self.assertEqual(usage[scout.DECISION_MODEL_NAME], 1)
        self.assertEqual(usage["gemini-3.8-flash"], 0)
        client.models.generate_content.assert_not_called()

    def test_gemini_decision_1_approves_then_gemini_3_8_flash_finalizes_digest(self):
        client = Mock()
        client.decisions.create.return_value = self._decision_response(
            noul=0.97, confidence=0.97, choice="eligible_opportunity"
        )
        client.models.generate_content.return_value = Mock(
            text=json.dumps({"decision": True, "opportunities": [verdict()]})
        )
        usage = {scout.DECISION_MODEL_NAME: 0, **{m["name"]: 0 for m in scout.MODELS_CASCADE}}
        with patch("kaist_scout.scout.time.monotonic", return_value=100), patch("kaist_scout.scout.time.sleep"):
            result = scout.evaluate_notice(client, normalize_email(detail()), [], usage, set(), {})
        self.assertTrue(result["decision"])
        self.assertEqual(len(result["opportunities"]), 1)
        self.assertEqual(usage[scout.DECISION_MODEL_NAME], 1)
        self.assertEqual(usage["gemini-3.8-flash"], 1)
        dec_call = client.decisions.create.call_args.kwargs
        self.assertEqual(dec_call["model"], "gemini-decision-1")
        self.assertEqual(dec_call["api_version"], "v1beta")
        flash_call = client.models.generate_content.call_args.kwargs
        self.assertEqual(flash_call["model"], "gemini-3.8-flash")
        self.assertIn("STAGE 2 DIGEST FINALIZATION", flash_call["config"].system_instruction)

    def test_gemini_decision_1_multimodal_400_retries_text_only_and_rejects(self):
        client = Mock()
        client.decisions.create.side_effect = [
            RuntimeError("Error code: 400 - INVALID_ARGUMENT: bad PDF"),
            self._decision_response(noul=0.03, confidence=0.97, choice="expired_or_closed"),
        ]
        media = [
            {
                "filename": "flyer.png",
                "bytes": b"\x89PNG\r\n\x1a\nfake",
                "mime_type": "image/png",
                "is_image": True,
                "is_pdf": False,
                "extracted_text": "",
            },
            {
                "filename": "scanned_guide.pdf",
                "bytes": b"%PDF-1.4 fake",
                "mime_type": "application/pdf",
                "is_image": False,
                "is_pdf": True,
                "extracted_text": "",
            },
        ]
        usage = {scout.DECISION_MODEL_NAME: 0, **{m["name"]: 0 for m in scout.MODELS_CASCADE}}
        post = {"pstNo": "1001", "boardNo": 1020, "pstTtl": "Past Event", "pstCn": "<p>Body</p>"}
        with patch("kaist_scout.scout.time.monotonic", return_value=100), patch("kaist_scout.scout.time.sleep"):
            result = scout.evaluate_notice(client, post, media, usage, set(), {})
        self.assertFalse(result["decision"])
        self.assertEqual(client.decisions.create.call_count, 2)
        first_input = client.decisions.create.call_args_list[0].kwargs["input"]
        second_input = client.decisions.create.call_args_list[1].kwargs["input"]
        self.assertEqual([b["type"] for b in first_input], ["text", "text", "image", "text", "document"])
        self.assertEqual([b["type"] for b in second_input], ["text"])
        client.models.generate_content.assert_not_called()

    def test_gemini_decision_1_outage_falls_back_seamlessly_to_gemini_3_8_flash(self):
        client = Mock()
        client.decisions.create.side_effect = RuntimeError("Error code: 503 - UNAVAILABLE")
        client.models.generate_content.return_value = Mock(
            text=json.dumps({"decision": True, "opportunities": [verdict()]})
        )
        usage = {scout.DECISION_MODEL_NAME: 0, **{m["name"]: 0 for m in scout.MODELS_CASCADE}}
        with patch("kaist_scout.scout.time.monotonic", return_value=100), patch("kaist_scout.scout.time.sleep"):
            result = scout.evaluate_notice(client, normalize_email(detail()), [], usage, set(), {})
        self.assertTrue(result["decision"])
        self.assertEqual(usage["gemini-3.8-flash"], 1)
        self.assertIn(scout.DECISION_MODEL_NAME, scout._MODEL_OUTAGE_UNTIL)

    def test_decision_1_50k_tpm_sliding_window_sleeps_until_tokens_expire(self):
        client = Mock()
        client.decisions.create.return_value = self._decision_response(
            noul=0.01, confidence=0.99, choice="routine_admin_or_passive", total_input_tokens=1100
        )
        # Seed 44,800 tokens at t=50.0 in the rolling 60s window; at t=100.0 (50s elapsed),
        # ~900+ new tokens would exceed the 45,000 safety budget until t=110.05 (~10.05s wait).
        scout._DECISION_TPM_WINDOW[:] = [(50.0, 44800)]
        clock = {"now": 100.0}

        def fake_monotonic():
            return clock["now"]

        def fake_sleep(seconds):
            clock["now"] += seconds

        usage = {scout.DECISION_MODEL_NAME: 0, **{m["name"]: 0 for m in scout.MODELS_CASCADE}}
        post = {"pstNo": "1002", "boardNo": 1020, "pstTtl": "Notice", "pstCn": "<p>Short notice.</p>"}
        with patch("kaist_scout.scout.time.monotonic", side_effect=fake_monotonic), patch(
            "kaist_scout.scout.time.sleep", side_effect=fake_sleep
        ) as sleep:
            result = scout.evaluate_notice(client, post, [], usage, set(), {}, deadline_monotonic=200.0)
        self.assertFalse(result["decision"])
        self.assertTrue(sleep.called)
        self.assertGreaterEqual(sleep.call_args_list[0].args[0], 10.0)
        self.assertEqual(scout._DECISION_TPM_WINDOW, [(clock["now"], 1100)])

    def test_decision_1_50k_tpm_cannot_sleep_past_notice_deadline(self):
        client = Mock()
        scout._DECISION_TPM_WINDOW[:] = [(95.0, 44900)]
        usage = {scout.DECISION_MODEL_NAME: 0, **{m["name"]: 0 for m in scout.MODELS_CASCADE}}
        post = {"pstNo": "1003", "boardNo": 1020, "pstTtl": "Notice", "pstCn": "<p>Short notice.</p>"}
        with patch("kaist_scout.scout.time.monotonic", return_value=100.0), patch("kaist_scout.scout.time.sleep") as sleep:
            result = scout.evaluate_notice(client, post, [], usage, set(), {}, deadline_monotonic=110.0)
        self.assertEqual(result, {"_deferred": True, "_defer_reason": "time_budget"})
        client.decisions.create.assert_not_called()
        sleep.assert_not_called()

    def test_decision_1_skips_binary_pdf_when_text_already_extracted_to_save_tpm(self):
        client = Mock()
        client.decisions.create.return_value = self._decision_response(
            noul=0.95, confidence=0.96, choice="eligible_opportunity"
        )
        client.models.generate_content.return_value = Mock(
            text=json.dumps(
                {
                    "decision": True,
                    "title": "Global Research Fellowship",
                    "category": "Fellowship",
                    "organizer": "KAIST",
                    "deadline": "2026-12-01",
                    "eligibility": "KAIST students",
                    "summary": "Full fellowship details.",
                    "rejection_reason": None,
                }
            )
        )
        media = [
            {
                "filename": "brochure.pdf",
                "bytes": b"%PDF-1.4 large text pdf",
                "mime_type": "application/pdf",
                "is_image": False,
                "is_pdf": True,
                "extracted_text": "Detailed fellowship guidelines and application steps. " * 10,
            },
            {
                "filename": "poster.png",
                "bytes": b"\x89PNG\r\n\x1a\nposter",
                "mime_type": "image/png",
                "is_image": True,
                "is_pdf": False,
                "extracted_text": "",
            },
        ]
        usage = {scout.DECISION_MODEL_NAME: 0, **{m["name"]: 0 for m in scout.MODELS_CASCADE}}
        post = {"pstNo": "1004", "boardNo": 1020, "pstTtl": "Fellowship", "pstCn": "<p>Apply now</p>"}
        with patch("kaist_scout.scout.time.monotonic", return_value=100.0), patch("kaist_scout.scout.time.sleep"):
            result = scout.evaluate_notice(client, post, media, usage, set(), {})
        self.assertTrue(result["decision"])
        dec_input = client.decisions.create.call_args.kwargs["input"]
        # Stage 1 skips the redundant binary `document` block (since brochure.pdf has >=200 chars extracted text)
        # while keeping the poster `image` block and noting brochure.pdf's extracted text.
        self.assertEqual([b["type"] for b in dec_input], ["text", "text", "image", "text"])
        self.assertIn("brochure.pdf", dec_input[-1]["text"])
        # Stage 2 (`gemini-3.8-flash`) still receives both the PDF and the poster image.
        flash_contents = client.models.generate_content.call_args.kwargs["contents"]
        self.assertEqual(len(flash_contents), 5)

    def test_decision_1_keeps_binary_pdf_when_extracted_text_is_only_uri_links(self):
        client = Mock()
        client.decisions.create.return_value = self._decision_response(
            noul=0.04, confidence=0.96, choice="routine_admin_or_passive"
        )
        links_only = "🔗 Embedded PDF Links:\n" + "\n".join(
            f"https://example.edu/fellowship-program-details-and-application-portal/track-{i}"
            for i in range(5)
        )
        self.assertGreaterEqual(len(links_only), scout.DECISION_PDF_EXTRACTED_TEXT_SKIP_CHARS)
        media = [
            {
                "filename": "guidelines.pdf",
                "bytes": b"%PDF-1.4 brochure with links",
                "mime_type": "application/pdf",
                "is_image": False,
                "is_pdf": True,
                "extracted_text": links_only,
            }
        ]
        usage = {scout.DECISION_MODEL_NAME: 0, **{m["name"]: 0 for m in scout.MODELS_CASCADE}}
        post = {"pstNo": "1005", "boardNo": 1020, "pstTtl": "Guidelines", "pstCn": "<p>See PDF.</p>"}
        with patch("kaist_scout.scout.time.monotonic", return_value=100.0), patch("kaist_scout.scout.time.sleep"):
            result = scout.evaluate_notice(client, post, media, usage, set(), {})
        self.assertFalse(result["decision"])
        dec_input = client.decisions.create.call_args.kwargs["input"]
        self.assertEqual([b["type"] for b in dec_input], ["text", "text", "document"])


