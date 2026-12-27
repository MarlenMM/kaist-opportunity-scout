"""Automated KAIST SSO sign-in (Portal, NewAra, and Dooray mail) using an enrolled Kaikey device.

Implements the login-provider interface defined in `kaist_scout/sessions.py`. Activated whenever
`KAIKEY_STATE` is configured; otherwise the scout falls back to static browser session cookies
(`KAIST_COOKIE`, `NEWARA_COOKIE`, `DOORAY_COOKIE`).

Requires Node.js (no npm packages). SEED-CBC payload encryption runs the SSO server's own `seed.js`;
Kaikey challenge signing uses the built-in `crypto` module for ECDSA P-256 and RSA-OAEP-256 and the
LEA-128-CBC implementation below.

Unofficial client, intended only for the account holder's own enrolled device.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, Optional
import requests

from .sessions import NEWARA_BASE, PORTAL_BASE, verify_newara_session, verify_portal_session

SSO_BASE = "https://sso.kaist.ac.kr"
SPARCS_SSO_BASE = "https://sparcssso.kaist.ac.kr"
_UID_TAG = str(os.getuid()) if hasattr(os, "getuid") else "user"
_SEED_PAD_CACHE_PATH = os.path.join(tempfile.gettempdir(), f"kaist_sso_seed_pad_cache_{_UID_TAG}.js")
_NEWARA_COOKIE_CACHE_PATH = os.path.join(tempfile.gettempdir(), f"kaist_newara_session_cookies_{_UID_TAG}.json")
_CACHED_SEED_PAD_JS: str = ""


def _load_kaikey_state() -> Optional[Dict[str, Any]]:
    """Loads and validates the `KAIKEY_STATE` JSON object from the environment.

    Returns None when `KAIKEY_STATE` is unset. Raises a sanitized `RuntimeError` if malformed.
    """
    raw_state = os.getenv("KAIKEY_STATE", "").strip()
    if not raw_state:
        return None
    try:
        parsed = json.loads(raw_state)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"KAIKEY_STATE is not valid JSON ({exc.msg})") from None
    if not isinstance(parsed, dict):
        raise RuntimeError("KAIKEY_STATE must be a JSON object")
    return parsed


def _extract_kaikey_identity(auth_state: Dict[str, Any]) -> tuple[Dict[str, Any], str, str]:
    """Extracts `(site, login_id, device_cd)` from `KAIKEY_STATE` without hardcoded personal defaults."""
    sites = auth_state.get("sites")
    raw_site = auth_state.get("site") or (sites[0] if isinstance(sites, list) and sites else {})
    site = raw_site if isinstance(raw_site, dict) else {}

    login_id = str(
        site.get("display_nm")
        or site.get("user_id")
        or auth_state.get("login_id")
        or os.getenv("KAIST_SSO_USER_ID", "")
    ).strip()
    if "@" in login_id:
        login_id = login_id.split("@", 1)[0].strip()

    device_cd = str(
        auth_state.get("device_cd")
        or site.get("device_cd")
        or os.getenv("KAIST_DEVICE_CD", "")
    ).strip()

    if not login_id or not device_cd:
        raise RuntimeError(
            "KAIKEY_STATE is missing required identity fields ('site.display_nm' or 'device_cd')."
        )
    missing_crypto = [
        name
        for name, val in (
            ("device_id", auth_state.get("device_id")),
            ("site.sln_uu_id", site.get("sln_uu_id")),
            ("site.ecc_private_key", site.get("ecc_private_key")),
            ("site.ecc_public_key", site.get("ecc_public_key")),
            ("site.server_pubkey", site.get("server_pubkey")),
        )
        if not str(val or "").strip()
    ]
    if missing_crypto:
        raise RuntimeError(
            f"KAIKEY_STATE is missing required Kaikey field(s): {', '.join(missing_crypto)}."
        )
    return site, login_id, device_cd


def _complete_device_registration(session: requests.Session) -> requests.Response:
    """Completes KAIST SSO's `SS0099` new-device registration step and returns the final login response."""
    session.post(f"{SSO_BASE}/auth/kaist/user/device/view", timeout=20).raise_for_status()
    session.post(
        f"{SSO_BASE}/auth/kaist/user/device/ajaxRegist",
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{SSO_BASE}/auth/kaist/user/device/view",
        },
        timeout=20,
    ).raise_for_status()
    return session.get(f"{SSO_BASE}/auth/kaist/user/device/login", timeout=20)


def is_configured() -> bool:
    """True when the enrolled Kaikey device state (`KAIKEY_STATE`) is available."""
    return bool(os.getenv("KAIKEY_STATE", "").strip())


def _resolve_node_binary() -> str:
    """Finds the `node` executable even in stripped non-interactive shells (e.g. macOS cron / Homebrew)."""
    found = shutil.which("node")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "node"


def _get_seed_pad_js(session: requests.Session, force_refresh: bool = False) -> str:
    """Returns combined KAIST SSO `seed.js` + `pad-ansix923-min.js`, using memory/disk cache to avoid redundant HTTP GETs."""
    global _CACHED_SEED_PAD_JS
    if not force_refresh:
        if _CACHED_SEED_PAD_JS:
            return _CACHED_SEED_PAD_JS
        if os.path.exists(_SEED_PAD_CACHE_PATH):
            try:
                st = os.lstat(_SEED_PAD_CACHE_PATH)
                owned_by_user = not hasattr(os, "getuid") or st.st_uid == os.getuid()
                if owned_by_user and not os.path.islink(_SEED_PAD_CACHE_PATH):
                    with open(_SEED_PAD_CACHE_PATH, "r", encoding="utf-8") as f:
                        cached = f.read()
                    # The minified seed.js defines the cipher as `C.SEED` (no literal `CryptoJS.SEED`)
                    if "SEED" in cached and "AnsiX923" in cached and "<html" not in cached[:200].lower():
                        _CACHED_SEED_PAD_JS = cached
                        return cached
            except Exception:
                pass

    seed_resp = session.get(f"{SSO_BASE}/auth/resources/user/js/crypto/seed.js", timeout=20)
    seed_resp.raise_for_status()
    pad_resp = session.get(f"{SSO_BASE}/auth/resources/user/js/crypto/pad-ansix923-min.js", timeout=20)
    pad_resp.raise_for_status()
    combined = seed_resp.text + "\n" + pad_resp.text
    _CACHED_SEED_PAD_JS = combined
    try:
        fd = os.open(_SEED_PAD_CACHE_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(combined)
    except Exception:
        pass
    return combined


def _run_node(script: str, secret_env: Dict[str, str], label: str, timeout: int = 15) -> str:
    """Runs a Node.js script fed through stdin, passing secrets only via environment variables.

    Secrets never appear in argv (`node -e <script>`), so a failing or timed-out `node` call cannot
    expose them in logs. Raised errors are sanitized (label + exit code only).
    """
    # The SEED step runs JavaScript served by the SSO host, so only the values it needs are exposed.
    inherited = ("PATH", "HOME", "TMPDIR", "SYSTEMROOT", "TEMP", "TMP")
    env = {**{name: os.environ[name] for name in inherited if name in os.environ}, **secret_env}
    cur_path = env.get("PATH", "")
    for extra_dir in ("/opt/homebrew/bin", "/usr/local/bin"):
        if extra_dir not in cur_path.split(os.pathsep):
            cur_path = f"{extra_dir}{os.pathsep}{cur_path}" if cur_path else extra_dir
    env["PATH"] = cur_path
    node_bin = _resolve_node_binary()
    try:
        proc = subprocess.run(
            [node_bin, "-"],
            input=script.encode("utf-8"),
            env=env,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"node {label} timed out after {timeout}s") from None
    except OSError as e:
        raise RuntimeError(f"node {label} could not be started ({e.__class__.__name__})") from None
    if proc.returncode != 0:
        raise RuntimeError(f"node {label} failed (exit {proc.returncode})")
    return proc.stdout.decode("utf-8", errors="replace").strip()


_APPROVE_NODE_SCRIPT = r"""
const crypto = require('crypto');
const device_id = process.env.KK_DEVICE_ID || '';
const id_token = process.env.KK_ID_TOKEN || '';
const privHex = process.env.KK_ECC_PRIV || '';
const pubHex = process.env.KK_ECC_PUB || '';
const serverPub = process.env.KK_SERVER_PUB || '';
function hexToBytes(hex) { return Buffer.from(hex, 'hex'); }
function bytesToHex(buf) { return Buffer.from(buf).toString('hex').toUpperCase(); }
function bytesToBase64Url(buf) { return Buffer.from(buf).toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''); }
const dBuf = hexToBytes(privHex), pubBuf = hexToBytes(pubHex);
const privKey = crypto.createPrivateKey({ key: { kty: 'EC', crv: 'P-256', d: bytesToBase64Url(dBuf), x: bytesToBase64Url(pubBuf.slice(0, 32)), y: bytesToBase64Url(pubBuf.slice(32, 64)), ext: true }, format: 'jwk' });
const sig = crypto.sign('sha256', Buffer.from(device_id + id_token, 'utf8'), { key: privKey, dsaEncoding: 'ieee-p1363' });
const inner = { device_id, id_token, authtype: 'finger', device_nm: 'Chrome Extension', os_ver: 'Android 15', sign: bytesToHex(sig) };
const DELTA = new Uint32Array([3287280091,1147300610,2044886154,2027892972,1902027934,3347438090,3763270186,3854829911]);
const u32 = e => e >>> 0, rol = (e, t) => u32((e << (t &= 31)) | (e >>> (32 - t))), ror = (e, t) => u32((e >>> (t &= 31)) | (e << (32 - t)));
const toWords = e => { let t = []; for (let r = 0; r < e.length; r += 4) t.push(u32(e[r] | (e[r+1]<<8) | (e[r+2]<<16) | (e[r+3]<<24))); return t; };
const fromWords = e => { let t = new Uint8Array(4 * e.length); for (let r = 0; r < e.length; r++) { let n = u32(e[r]); t[4*r] = 255 & n; t[4*r+1] = (n>>>8)&255; t[4*r+2] = (n>>>16)&255; t[4*r+3] = (n>>>24)&255; } return t; };
function leaKeySchedule(e) { let t = toWords(e), r = []; for (let i = 0; i < 24; i++) { let n = rol(DELTA[3 & i], i); t[0] = rol(u32(rol(n, 0) + t[0]), 1); t[1] = rol(u32(rol(n, 1) + t[1]), 3); t[2] = rol(u32(rol(n, 2) + t[2]), 6); t[3] = rol(u32(rol(n, 3) + t[3]), 11); r.push([t[0], t[1], t[2], t[1], t[3], t[1]]); } return r; }
function leaEncryptBlock(rk, block) { let t = toWords(block); for (let e = 0; e < 24; e += 4) { let r = rk[e]; t[3] = ror(u32((t[2]^r[4])+(r[5]^t[3])),3); t[2] = ror(u32((t[1]^r[2])+(r[3]^t[2])),5); t[1] = rol(u32((t[0]^r[0])+(r[1]^t[1])),9); r = rk[e+1]; t[0] = ror(u32((t[3]^r[4])+(t[0]^r[5])),3); t[3] = ror(u32((t[2]^r[2])+(t[3]^r[3])),5); t[2] = rol(u32((t[1]^r[0])+(r[1]^t[2])),9); r = rk[e+2]; t[1] = ror(u32((t[0]^r[4])+(t[1]^r[5])),3); t[0] = ror(u32((t[3]^r[2])+(t[0]^r[3])),5); t[3] = rol(u32((t[2]^r[0])+(r[1]^t[3])),9); r = rk[e+3]; t[2] = ror(u32((t[1]^r[4])+(t[2]^r[5])),3); t[1] = ror(u32((t[0]^r[2])+(t[1]^r[3])),5); t[0] = rol(u32((t[3]^r[0])+(r[1]^t[0])),9); } return fromWords(t); }
function leaCbcEncrypt(data, key, iv) { const rk = leaKeySchedule(key); let prev = iv, out = new Uint8Array(data.length); for (let i = 0; i < data.length; i += 16) { let blk = new Uint8Array(16); for (let j = 0; j < 16; j++) blk[j] = data[i+j] ^ prev[j]; let enc = leaEncryptBlock(rk, blk); out.set(enc, i); prev = enc; } return out; }
const rand68 = crypto.randomBytes(68), jsonBytes = Buffer.from(JSON.stringify(inner), 'utf8'), rand10 = crypto.randomBytes(10);
const padLen = 16 - ((jsonBytes.length + 10) % 16), padBuf = Buffer.alloc(padLen); padBuf[padLen - 1] = padLen;
const E1 = bytesToHex(leaCbcEncrypt(Buffer.concat([rand10, jsonBytes, padBuf]), rand68.slice(0, 16), rand68.slice(32, 48)));
const [expHex, modHex] = serverPub.split('^');
const rsaPubKey = crypto.createPublicKey({ key: { kty: 'RSA', n: bytesToBase64Url(hexToBytes(modHex)), e: bytesToBase64Url(hexToBytes(expHex.length % 2 ? '0' + expHex : expHex)), alg: 'RSA-OAEP-256', ext: true }, format: 'jwk' });
const E2 = bytesToHex(crypto.publicEncrypt({ key: rsaPubKey, padding: crypto.constants.RSA_PKCS1_OAEP_PADDING, oaepHash: 'sha256' }, rand68));
console.log(JSON.stringify({ E1, E2 }));
"""


def _perform_kaist_sso_mfa_handshake(
    session: requests.Session,
    auth_state: Dict[str, Any],
    site: Dict[str, Any],
    login_id: str,
    device_cd: str,
    agt_id: str,
    link_url: str,
) -> Dict[str, Any]:
    """Executes the shared KAIST SSO SEED encryption + PassNi Kaikey 2FA signing + policy check.

    Returns the parsed JSON dictionary from `/auth/kaist/user/login/check/policy`.
    """
    init_resp = session.post(f"{SSO_BASE}/auth/user/login/init", timeout=20)
    init_resp.raise_for_status()
    login_key = init_resp.json()["result_data"]

    payload_str = json.dumps({"login_id": login_id, "agt_id": agt_id})
    seed_tail = """
var login_key = process.env.KK_LOGIN_KEY || "";
var _passni_key = CryptoJS.enc.Hex.parse(login_key.substring(0, 64));
var _passni_iv = CryptoJS.enc.Hex.parse(login_key.substring(64, 96));
var byte_data = CryptoJS.SEED.encrypt(process.env.KK_LOGIN_PAYLOAD || "", _passni_key, {
    iv: _passni_iv, mode: CryptoJS.mode.CBC, padding: CryptoJS.pad.AnsiX923
});
console.log(byte_data.ciphertext.toString());
"""
    seed_env = {"KK_LOGIN_KEY": str(login_key), "KK_LOGIN_PAYLOAD": payload_str}
    try:
        seed_pad_js = _get_seed_pad_js(session, force_refresh=False)
        enc_hex = _run_node(seed_pad_js + "\n" + seed_tail, seed_env, "SEED login encryption")
        if not re.fullmatch(r"[0-9a-fA-F]+", enc_hex or ""):
            raise RuntimeError("node SEED login encryption returned no ciphertext")
    except RuntimeError:
        # Cached seed.js may be stale/corrupt: refresh it from the SSO server once and retry.
        seed_pad_js = _get_seed_pad_js(session, force_refresh=True)
        enc_hex = _run_node(seed_pad_js + "\n" + seed_tail, seed_env, "SEED login encryption")
        if not re.fullmatch(r"[0-9a-fA-F]+", enc_hex or ""):
            raise RuntimeError("node SEED login encryption returned no ciphertext") from None

    mfa_init_resp = session.post(
        f"{SSO_BASE}/auth/twofactor/mfa/init",
        data={"user_data": enc_hex},
        timeout=20,
    )
    mfa_init_resp.raise_for_status()
    session.post(
        f"{SSO_BASE}/auth/twofactor/mfa/login2Factor",
        data={"linkUrl": link_url},
        timeout=20,
    ).raise_for_status()

    chk_resp = session.post(
        f"{SSO_BASE}/mfa/api/app/auth/check",
        json={
            "sln_uu_id": site["sln_uu_id"],
            "device_id": auth_state["device_id"],
            "device_nm": auth_state.get("device_nm", "Chrome Extension"),
            "os_ver": auth_state.get("os_ver", "Android 15"),
        },
        timeout=20,
    )
    chk_resp.raise_for_status()
    chk_data = chk_resp.json()
    if not isinstance(chk_data, dict) or not chk_data.get("result") or not chk_data.get("id_token"):
        # Never echo the raw payload (it may carry tokens); report only non-sensitive status fields.
        code = chk_data.get("code") if isinstance(chk_data, dict) else None
        raise RuntimeError(f"Kaikey MFA check failed (result=False, code={code!r})")

    id_token = chk_data["id_token"]
    approve_env = {
        "KK_DEVICE_ID": str(auth_state["device_id"]),
        "KK_ID_TOKEN": str(id_token),
        "KK_ECC_PRIV": str(site["ecc_private_key"]),
        "KK_ECC_PUB": str(site["ecc_public_key"]),
        "KK_SERVER_PUB": str(site["server_pubkey"]),
    }
    try:
        e1_e2 = json.loads(_run_node(_APPROVE_NODE_SCRIPT, approve_env, "Kaikey MFA signing"))
    except ValueError:
        raise RuntimeError("node Kaikey MFA signing returned malformed output") from None
    app_resp = session.post(f"{SSO_BASE}/mfa/api/app/auth", json=e1_e2, timeout=20)
    app_resp.raise_for_status()

    mfa_verified = False
    for _ in range(5):
        mfa_resp = session.post(f"{SSO_BASE}/auth/twofactor/mfa/auth", timeout=20)
        mfa_resp.raise_for_status()
        mfa_auth = mfa_resp.json()
        if mfa_auth.get("result"):
            mfa_verified = True
            break
        time.sleep(1)
    if not mfa_verified:
        raise RuntimeError("Kaikey MFA verification timed out after 5 attempts.")

    pol_http = session.post(
        f"{SSO_BASE}/auth/kaist/user/login/check/policy",
        data={"device[]": device_cd},
        timeout=20,
    )
    pol_http.raise_for_status()
    try:
        pol_resp = pol_http.json()
    except ValueError:
        raise RuntimeError("KAIST SSO login policy check returned a non-JSON response.") from None
    return pol_resp if isinstance(pol_resp, dict) else {}


def authenticate_kaist_portal(session: requests.Session) -> bool:
    """Authenticates the requests.Session against KAIST Portal via Kaikey Easy Login.

    Reads `KAIKEY_STATE` from environment variables, executes the KAIST SSO + MFA
    cryptographic handshake, and populates the session with a fresh JSESSIONID.
    """
    try:
        auth_state = _load_kaikey_state()
    except RuntimeError as e:
        print(f"[AUTH-ERROR] {e}")
        return False
    if auth_state is None:
        print("[AUTH] KAIKEY_STATE not set; falling back to static KAIST_COOKIE.")
        return False

    site, login_id, device_cd = _extract_kaikey_identity(auth_state)

    print("[AUTH] Initiating automatic Kaikey Easy Login for KAIST Portal...")

    # 1. Initialize portal session
    session.get(f"{PORTAL_BASE}/common/login/login.do", timeout=20).raise_for_status()

    # 2. Enter SSO login view
    session.post(
        f"{SSO_BASE}/auth/user/login/link",
        data={
            "user_id": "",
            "agt_id": "kaist-prod-portal",
            "agt_url": PORTAL_BASE,
            "lang": "ko",
            "form_type": "IDPW",
            "add_param": "add_param_value",
        },
        timeout=20,
    ).raise_for_status()

    # 3–6. Execute SEED encryption + Kaikey MFA challenge signing + policy check
    pol_resp = _perform_kaist_sso_mfa_handshake(
        session=session,
        auth_state=auth_state,
        site=site,
        login_id=login_id,
        device_cd=device_cd,
        agt_id="kaist-prod-portal",
        link_url="/user/login/link",
    )

    if pol_resp.get("code") == "SS0099":
        link_resp = _complete_device_registration(session)
    else:
        link_resp = session.post(f"{SSO_BASE}/auth/user/login/link", timeout=20)
    link_resp.raise_for_status()

    match = re.search(r'name="sso_code"\s+value="([^"]+)"', link_resp.text)
    if not match:
        raise RuntimeError("Could not extract sso_code from KAIST SSO response.")
    sso_code = match.group(1)

    # 7. Exchange sso_code for authenticated Portal JSESSIONID
    proc_resp = session.post(
        f"{PORTAL_BASE}/passni5/login_proc.jsp",
        data={
            "sso_code": sso_code,
            "user_id": "",
            "add_param": "add_param_value",
            "form_type": "IDPW",
            "lang": "ko",
            "locale": "ko",
        },
        timeout=20,
    )
    proc_resp.raise_for_status()
    session.get(f"{PORTAL_BASE}/common/login/login.do?returnUrl=/", timeout=20).raise_for_status()
    # Switch session locale to 'ko' so /wz/api/board/recents returns all boards
    # (including Academic, Administration, Research, and General, plus International boards)
    lang_resp = session.get(f"{PORTAL_BASE}/?lang=ko", timeout=20)
    lang_resp.raise_for_status()
    # A non-empty cookie jar proves nothing (JSESSIONID is set before SSO even starts), so
    # verify the login with a real authenticated API call instead.
    probe = verify_portal_session(session)
    if probe != "ok":
        raise RuntimeError(f"KAIST Portal login could not be verified (authenticated probe: {probe}).")
    print("[AUTH] Successfully logged in to KAIST Portal via Kaikey Easy Login (lang=ko, all boards enabled).")
    return True


def _load_cached_newara_cookies(session: requests.Session, cache_path: Optional[str] = None) -> bool:
    """Loads cached NewAra session cookies from disk and verifies them against the live API."""
    path = cache_path or _NEWARA_COOKIE_CACHE_PATH
    if not os.path.exists(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            cookies = json.load(f)
        if not isinstance(cookies, list):
            return False
        for c in cookies:
            if isinstance(c, dict) and c.get("name") and c.get("value") is not None:
                session.cookies.set(
                    str(c["name"]),
                    str(c["value"]),
                    domain=str(c.get("domain") or ""),
                    path=str(c.get("path") or "/"),
                )
        return verify_newara_session(session) == "ok"
    except Exception:
        return False


def _save_cached_newara_cookies(session: requests.Session, cache_path: Optional[str] = None) -> None:
    """Saves authenticated NewAra cookies to a private (`0o600`) temp file for reuse across runs."""
    path = cache_path or _NEWARA_COOKIE_CACHE_PATH
    try:
        cookies_out = [
            {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
            for c in session.cookies
            if "sparcs.org" in (c.domain or "")
        ]
        if not cookies_out:
            return
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cookies_out, f)
    except Exception:
        pass


def authenticate_newara(session: requests.Session, use_cookie_cache: bool = True) -> bool:
    """Authenticates a requests.Session against KAIST NewAra (`https://newara.sparcs.org`) via Kaikey Easy Login.

    1. Reuses cached NewAra session cookies if still valid (`verify_newara_session == "ok"`).
    2. Otherwise performs the SPARCS SSO -> KAIST SSO (`agt_id="kaist-sparcs"`) -> Kaikey 2FA flow.
    """
    if use_cookie_cache and _load_cached_newara_cookies(session):
        print("[NEWARA-AUTH] Reused valid cached NewAra session.")
        return True

    try:
        auth_state = _load_kaikey_state()
    except RuntimeError as e:
        print(f"[NEWARA-AUTH-ERROR] {e}")
        return False
    if auth_state is None:
        print("[NEWARA-AUTH] KAIKEY_STATE not set; falling back to static NEWARA_COOKIE if provided.")
        return False

    site, login_id, device_cd = _extract_kaikey_identity(auth_state)

    print("[NEWARA-AUTH] Initiating automatic Kaikey Easy Login for KAIST NewAra...")

    # 1. Start NewAra SSO login -> redirects to sparcssso.kaist.ac.kr
    r1 = session.get(f"{NEWARA_BASE}/api/users/sso_login/", timeout=20)
    r1.raise_for_status()
    if r1.url.startswith(NEWARA_BASE) and verify_newara_session(session) == "ok":
        _save_cached_newara_cookies(session)
        return True

    csrf_m = re.search(r'csrfmiddlewaretoken:\s*"([^"]+)"', r1.text) or re.search(
        r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', r1.text
    )
    if not csrf_m:
        raise RuntimeError("Could not find csrfmiddlewaretoken on SPARCS SSO page.")
    csrf = csrf_m.group(1)

    # 2. Initialize SPARCS kaistv2 flow
    r2 = session.post(
        f"{SPARCS_SSO_BASE}/account/login/kaistv2/",
        data={"csrfmiddlewaretoken": csrf},
        headers={"Referer": r1.url},
        timeout=20,
    )
    r2.raise_for_status()
    js = r2.json()
    if not isinstance(js, dict) or not js.get("action") or not isinstance(js.get("body"), dict):
        raise RuntimeError("SPARCS SSO kaistv2 endpoint returned an unexpected payload.")

    # 3. Enter KAIST SSO single login authorize
    r3 = session.post(js["action"], data=js["body"], timeout=20)
    r3.raise_for_status()

    # Check if KAIST SSO already returned code/state directly without requiring a fresh MFA challenge
    code_m = re.search(r'name="code"\s+value="([^"]+)"', r3.text)
    state_m = re.search(r'name="state"\s+value="([^"]+)"', r3.text)
    if not (code_m and state_m):
        # 4–6. Execute SEED encryption + Kaikey MFA challenge signing + policy check for `kaist-sparcs`
        pol_resp = _perform_kaist_sso_mfa_handshake(
            session=session,
            auth_state=auth_state,
            site=site,
            login_id=login_id,
            device_cd=device_cd,
            agt_id="kaist-sparcs",
            link_url="/user/single/login/authorize",
        )
        if pol_resp.get("code") == "SS0099":
            auth_resp = _complete_device_registration(session)
        else:
            auth_resp = session.get(f"{SSO_BASE}/auth/user/single/login/authorize", timeout=20)
        auth_resp.raise_for_status()
        code_m = re.search(r'name="code"\s+value="([^"]+)"', auth_resp.text)
        state_m = re.search(r'name="state"\s+value="([^"]+)"', auth_resp.text)

    if not code_m or not state_m:
        raise RuntimeError("Could not extract code/state from KAIST SSO authorize response for NewAra.")

    # 7. Complete SPARCS SSO callback to obtain NewAra `sessionid` cookie
    cb_resp = session.post(
        f"{SPARCS_SSO_BASE}/api/idp/kaist/callback/",
        data={"code": code_m.group(1), "state": state_m.group(1)},
        timeout=20,
    )
    cb_resp.raise_for_status()

    probe = verify_newara_session(session)
    if probe != "ok":
        raise RuntimeError(f"KAIST NewAra login could not be verified (authenticated probe: {probe}).")
    _save_cached_newara_cookies(session)
    print("[NEWARA-AUTH] Successfully logged into KAIST NewAra via Kaikey Easy Login.")
    return True


def authenticate_dooray(session: requests.Session) -> requests.Response:
    """Runs the Kaikey MFA step for KAIST mail (service `kaist-prod-dooray`).

    Called once the mail entry page has redirected to KAIST SSO. Returns the response carrying the
    SAML form; the caller posts it to the fixed Dooray destination and verifies the mailbox.
    """
    state = _load_kaikey_state()
    if state is None:
        raise RuntimeError("KAIKEY_STATE is not configured for automated KAIST mail sign-in.")
    site, login_id, device_cd = _extract_kaikey_identity(state)
    policy = _perform_kaist_sso_mfa_handshake(
        session,
        state,
        site,
        login_id,
        device_cd,
        "kaist-prod-dooray",
        "/kaist/user/saml/login/link/redirect",
    )
    if policy.get("code") == "SS0099":
        response = _complete_device_registration(session)
    else:
        response = session.get(f"{SSO_BASE}/auth/kaist/user/saml/login/link/redirect", timeout=20)
    response.raise_for_status()
    return response
