"""Offline tests for the Kaikey SSO login provider (`kaist_scout.login_provider`)."""

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

import support  # noqa: F401  (test configuration; must precede kaist_scout)
from kaist_scout import login_provider
from test_kaist_email import OfflineTestCase


def _sample_kaikey_state(**overrides):
    state = {
        "device_id": "device-uuid-0001",
        "device_cd": "AABBCCDDEEFF0011",
        "site": {
            "display_nm": "student.example@kaist.ac.kr",
            "sln_uu_id": "site-uuid-0001",
            "ecc_private_key": "11" * 32,
            "ecc_public_key": "22" * 64,
            "server_pubkey": "010001^" + ("33" * 128),
        },
    }
    state.update(overrides)
    return state


class KaikeyLoginProviderTests(OfflineTestCase):
    def test_is_configured_tracks_env(self):
        with patch.dict(os.environ, {"KAIKEY_STATE": ""}):
            self.assertFalse(login_provider.is_configured())
        with patch.dict(os.environ, {"KAIKEY_STATE": "{}"}):
            self.assertTrue(login_provider.is_configured())

    def test_load_kaikey_state_handles_unset_malformed_and_non_dict(self):
        with patch.dict(os.environ, {"KAIKEY_STATE": ""}):
            self.assertIsNone(login_provider._load_kaikey_state())
        for bad in ("{broken", "[]", '"string"'):
            with self.subTest(bad=bad), patch.dict(os.environ, {"KAIKEY_STATE": bad}):
                with self.assertRaises(RuntimeError):
                    login_provider._load_kaikey_state()

    def test_extract_kaikey_identity_reads_state_and_strips_email_domain(self):
        state = _sample_kaikey_state()
        site, login_id, device_cd = login_provider._extract_kaikey_identity(state)
        self.assertEqual(site["sln_uu_id"], "site-uuid-0001")
        self.assertEqual(login_id, "student.example")
        self.assertEqual(device_cd, "AABBCCDDEEFF0011")

    def test_extract_kaikey_identity_supports_env_overrides(self):
        state = _sample_kaikey_state()
        state.pop("device_cd")
        state["site"].pop("display_nm")
        with patch.dict(
            os.environ,
            {"KAIST_SSO_USER_ID": "alt.user@kaist.ac.kr", "KAIST_DEVICE_CD": "0011223344556677"},
        ):
            _, login_id, device_cd = login_provider._extract_kaikey_identity(state)
        self.assertEqual(login_id, "alt.user")
        self.assertEqual(device_cd, "0011223344556677")

    def test_extract_kaikey_identity_fails_without_hardcoded_defaults(self):
        state = _sample_kaikey_state()
        state.pop("device_cd")
        state["site"].pop("display_nm")
        with patch.dict(os.environ, {"KAIST_SSO_USER_ID": "", "KAIST_DEVICE_CD": ""}):
            with self.assertRaises(RuntimeError):
                login_provider._extract_kaikey_identity(state)

        missing_key = _sample_kaikey_state()
        missing_key["site"].pop("ecc_private_key")
        with self.assertRaises(RuntimeError) as ctx:
            login_provider._extract_kaikey_identity(missing_key)
        self.assertIn("ecc_private_key", str(ctx.exception))

    def test_run_node_sanitizes_errors_and_never_leaks_secrets(self):
        secret = "SUPER_SECRET_PRIVATE_KEY_HEX_999"
        failed = Mock(returncode=1, stdout=b"", stderr=secret.encode())
        with patch("kaist_scout.login_provider.subprocess.run", return_value=failed):
            with self.assertRaises(RuntimeError) as ctx:
                login_provider._run_node("console.log(1)", {"KK_ECC_PRIV": secret}, "MFA signing")
        self.assertIn("exit 1", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

        with patch(
            "kaist_scout.login_provider.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["node", "-"], timeout=15),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                login_provider._run_node("console.log(1)", {"KK_ECC_PRIV": secret}, "MFA signing")
        self.assertIn("timed out", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

    def test_newara_cookie_cache_saves_with_0600_and_loads_verified_session(self):
        with tempfile.TemporaryDirectory() as temp:
            cache_file = str(Path(temp) / "cookies.json")
            src = requests.Session()
            src.cookies.set("sessionid", "abc123", domain="newara.sparcs.org", path="/")
            src.cookies.set("ignored", "xyz", domain="example.com", path="/")
            login_provider._save_cached_newara_cookies(src, cache_path=cache_file)

            mode = stat.S_IMODE(os.stat(cache_file).st_mode)
            self.assertEqual(mode, 0o600)
            saved = json.loads(Path(cache_file).read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["name"], "sessionid")

            dst = requests.Session()
            with patch("kaist_scout.login_provider.verify_newara_session", return_value="ok"):
                self.assertTrue(login_provider._load_cached_newara_cookies(dst, cache_path=cache_file))
            self.assertEqual(dst.cookies.get("sessionid", domain="newara.sparcs.org"), "abc123")

    def test_authenticate_portal_and_dooray_handle_missing_or_invalid_state(self):
        session = requests.Session()
        with patch.dict(os.environ, {"KAIKEY_STATE": ""}):
            self.assertFalse(login_provider.authenticate_kaist_portal(session))
            self.assertFalse(login_provider.authenticate_newara(session, use_cookie_cache=False))
            with self.assertRaises(RuntimeError):
                login_provider.authenticate_dooray(session)

        with patch.dict(os.environ, {"KAIKEY_STATE": "{not-json"}):
            self.assertFalse(login_provider.authenticate_kaist_portal(session))
            self.assertFalse(login_provider.authenticate_newara(session, use_cookie_cache=False))
            with self.assertRaises(RuntimeError):
                login_provider.authenticate_dooray(session)


if __name__ == "__main__":
    unittest.main()
