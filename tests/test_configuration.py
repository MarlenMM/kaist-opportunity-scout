"""Offline tests for deployment configuration, prompt rendering and session fallbacks."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import support
from kaist_scout import mailbox, prompts, sessions, settings
from kaist_scout.settings import StudentProfile
from test_kaist_email import OfflineTestCase


class RecipientAndSmtpSettingsTests(OfflineTestCase):
    def test_recipients_are_split_and_deduplicated(self):
        with patch.dict(os.environ, {"TO_EMAIL": " a@example.com, B@example.com; b@example.com ,, "}):
            self.assertEqual(settings.digest_recipients(), ["a@example.com", "B@example.com"])

    def test_no_recipients_without_configuration(self):
        with patch.dict(os.environ, {"TO_EMAIL": ""}):
            self.assertEqual(settings.digest_recipients(), [])

    def test_alert_recipient_falls_back_to_sender(self):
        with patch.dict(os.environ, {"ALERT_EMAIL": "", "SMTP_USER": "sender@example.com"}):
            self.assertEqual(settings.alert_recipient(), "sender@example.com")
        with patch.dict(os.environ, {"ALERT_EMAIL": "ops@example.com", "SMTP_USER": "sender@example.com"}):
            self.assertEqual(settings.alert_recipient(), "ops@example.com")

    def test_smtp_defaults(self):
        with patch.dict(os.environ, {"SMTP_HOST": "", "SMTP_PORT": ""}):
            smtp = settings.smtp_settings()
        self.assertEqual((smtp.host, smtp.port), ("smtp.gmail.com", 587))

    def test_dotenv_does_not_override_existing_values(self):
        with tempfile.TemporaryDirectory() as temp:
            env_file = Path(temp) / ".env"
            env_file.write_text('# comment\nexport SCOUT_TEST_A="from-file"\nSCOUT_TEST_B=from-file\n')
            with patch.dict(os.environ, {"SCOUT_TEST_B": "already-set"}):
                settings.load_dotenv(env_file)
                self.assertEqual(os.environ["SCOUT_TEST_A"], "from-file")
                self.assertEqual(os.environ["SCOUT_TEST_B"], "already-set")
                os.environ.pop("SCOUT_TEST_A")

    def test_dotenv_handles_inline_comments_quotes_and_url_fragments(self):
        with tempfile.TemporaryDirectory() as temp:
            env_file = Path(temp) / ".env"
            env_file.write_text(
                'SCOUT_TEST_INLINE=value   # trailing comment\n'
                'SCOUT_TEST_QUOTED="value # kept" # trailing comment\n'
                'SCOUT_TEST_URL=https://portal.kaist.ac.kr/board/ntc/0#12345\n'
            )
            with patch.dict(os.environ, {}, clear=False):
                for k in ("SCOUT_TEST_INLINE", "SCOUT_TEST_QUOTED", "SCOUT_TEST_URL"):
                    os.environ.pop(k, None)
                settings.load_dotenv(env_file)
                self.assertEqual(os.environ.pop("SCOUT_TEST_INLINE"), "value")
                self.assertEqual(os.environ.pop("SCOUT_TEST_QUOTED"), "value # kept")
                self.assertEqual(
                    os.environ.pop("SCOUT_TEST_URL"),
                    "https://portal.kaist.ac.kr/board/ntc/0#12345",
                )

    def test_env_example_assignments_have_no_inline_comments(self):
        env_example = (settings.PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
        for line in env_example.splitlines():
            stripped = line.strip()
            if stripped.startswith("# ") and "=" in stripped[2:]:
                candidate = stripped[2:].strip()
                key = candidate.split("=", 1)[0]
                if key.isupper() and key.replace("_", "").isalnum():
                    value = candidate.split("=", 1)[1]
                    self.assertNotIn(" #", value, f"Unexpected inline comment in .env.example: {line}")


class StudentProfileTests(OfflineTestCase):
    def test_profile_from_environment(self):
        profile = settings.load_student_profile()
        self.assertEqual(profile.name, support.TEST_OWNER)
        self.assertEqual(profile.majors, ("Computer Science", "Mathematics"))

    def test_profile_from_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "profile.json"
            path.write_text(json.dumps({"nationality": "Examplestan", "majors": "Physics"}))
            with patch.dict(os.environ, {"SCOUT_STUDENT_PROFILE": "", "SCOUT_STUDENT_PROFILE_FILE": str(path)}):
                profile = settings.load_student_profile()
        self.assertEqual(profile.nationality, "Examplestan")
        self.assertEqual(profile.majors, ("Physics",))
        self.assertEqual(profile.academic_standing, "Undergraduate student")

    def test_example_profile_is_valid(self):
        example = settings.PROJECT_ROOT / "profile.example.json"
        StudentProfile.from_mapping(json.loads(example.read_text(encoding="utf-8")))

    def test_invalid_profile_fails_fast(self):
        for raw in ['{"majors": 3}', '["not", "an", "object"]', '{"nickname": "x"}', "{not json"]:
            with self.subTest(raw=raw), patch.dict(os.environ, {"SCOUT_STUDENT_PROFILE": raw}):
                with self.assertRaises(ValueError):
                    settings.load_student_profile()

    def test_greeting_uses_first_name(self):
        self.assertEqual(settings.greeting_name(), "Jane")


class PromptRenderingTests(OfflineTestCase):
    def test_profile_fields_reach_both_stages(self):
        profile = StudentProfile.from_mapping(support.TEST_PROFILE)
        full = prompts.build_opportunity_prompt(profile)
        decision = prompts.build_decision_stage_instructions(profile)
        for text in (full, decision):
            self.assertIn("Undergraduate student in 1st or 2nd year", text)
            self.assertIn("international students from Testland", text)
            self.assertIn("Computer Science, Mathematics", text)
            self.assertIn("a KAIST scholarship covering tuition", text)
        self.assertIn('"decision": true or false', full)
        self.assertNotIn(support.TEST_OWNER, full + decision)

    def test_optional_rules_are_omitted_for_a_minimal_profile(self):
        profile = StudentProfile()
        full = prompts.build_opportunity_prompt(profile)
        decision = prompts.build_decision_stage_instructions(profile)
        self.assertNotIn("Redundant scholarships", full)
        self.assertNotIn("Explicit other-major-only restrictions", full)
        self.assertIn("Possible Majors: Any major", full)
        self.assertIn("an international (non-Korean) student", full)
        self.assertNotIn("duplicate the scholarship", decision)


class PrivateMailPatternTests(OfflineTestCase):
    def test_owner_greeting_and_address_are_private(self):
        pattern = mailbox.private_body_pattern()
        for text in ("Dear Jane, your form", "Hello Jane Doe!", f"sent to {support.TEST_MAILBOX}"):
            with self.subTest(text=text):
                self.assertIsNotNone(pattern.search(text))
        self.assertIsNone(pattern.search("Dear students, applications are open."))

    def test_email_source_needs_a_mailbox_address(self):
        with patch.dict(os.environ, {"KAIST_EMAIL_ADDRESS": "", "KAIST_EMAIL_ENABLED": "true"}):
            self.assertTrue(mailbox.email_requested())
            self.assertFalse(mailbox.email_enabled())
            with self.assertRaises(mailbox.DoorayError):
                mailbox.EmailRegister({}, mailbox._dt("2026-10-25T09:00:00+00:00"))


class SessionFallbackTests(OfflineTestCase):
    def test_cookie_header_parsing(self):
        session = requests.Session()
        sessions.apply_cookie_header(session, 'Cookie: a=1; b=two=2', domain="example.com")
        self.assertEqual(session.cookies.get("a", domain="example.com"), "1")
        self.assertEqual(session.cookies.get("b", domain="example.com"), "two=2")

    def test_bare_session_id(self):
        session = requests.Session()
        sessions.apply_cookie_header(session, "A" * 32, bare_value_name="JSESSIONID")
        self.assertEqual(session.cookies.get("JSESSIONID"), "A" * 32)

    def test_missing_provider_means_cookie_only(self):
        sessions.login_provider.cache_clear()
        self.addCleanup(sessions.login_provider.cache_clear)
        missing = ModuleNotFoundError("absent", name=sessions.LOGIN_PROVIDER_MODULE)
        with patch("importlib.import_module", side_effect=missing):
            self.assertIsNone(sessions.login_provider())
            self.assertFalse(sessions.automated_login_available())
            self.assertFalse(sessions.authenticate_kaist_portal(requests.Session()))
            self.assertFalse(sessions.authenticate_newara(requests.Session()))

    def test_provider_dependency_errors_are_not_hidden(self):
        sessions.login_provider.cache_clear()
        self.addCleanup(sessions.login_provider.cache_clear)
        broken = ModuleNotFoundError("dependency", name="some_dependency")
        with patch("importlib.import_module", side_effect=broken):
            with self.assertRaises(ModuleNotFoundError):
                sessions.login_provider()

    def test_dooray_cookie_login_verifies_the_configured_mailbox(self):
        session = Mock()
        session.cookies = requests.cookies.RequestsCookieJar()
        ok = Mock(status_code=200)
        ok.json.return_value = {
            "header": {"isSuccessful": True},
            "result": {"content": {"emailAddress": support.TEST_MAILBOX.upper()}},
        }
        session.request.return_value = ok
        with (
            patch.object(sessions, "automated_login_available", return_value=False),
            patch.dict(os.environ, {"DOORAY_COOKIE": "SESSION=abc"}),
        ):
            mailbox.DoorayClient(session).login()
        self.assertEqual(session.cookies.get("SESSION", domain="kaist.gov-dooray.com"), "abc")
        session.get.assert_not_called()

    def test_dooray_without_provider_or_cookie_fails_closed(self):
        with (
            patch.object(sessions, "automated_login_available", return_value=False),
            patch.dict(os.environ, {"DOORAY_COOKIE": ""}),
        ):
            with self.assertRaises(mailbox.DoorayError):
                mailbox.DoorayClient(Mock()).login()


if __name__ == "__main__":
    unittest.main()
