"""Runtime configuration.

Everything deployment-specific (recipients, SMTP account, mailbox address and the
student profile) comes from environment variables, so no personal data has to
live in the source tree. A local `.env` file is loaded for development without
overriding variables that are already set.
"""

from __future__ import annotations

from dataclasses import dataclass
import functools
import json
import os
from pathlib import Path
import re
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILE_FILE = PROJECT_ROOT / "profile.json"


def load_dotenv(path: Path | None = None) -> None:
    """Loads `KEY=value` pairs from `.env` into `os.environ` without overriding existing values."""
    env_path = path or PROJECT_ROOT / ".env"
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] in ("'", '"'):
            quote = value[0]
            end_quote = value.find(quote, 1)
            if end_quote != -1 and (
                end_quote == len(value) - 1 or value[end_quote + 1 :].lstrip().startswith("#")
            ):
                value = value[1:end_quote]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        if key:
            os.environ.setdefault(key, value)


load_dotenv()


def _split_addresses(raw: str) -> list[str]:
    """Splits a comma/semicolon separated address list, removing case-insensitive duplicates."""
    addresses: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;]", raw or ""):
        address = part.strip()
        if address and address.lower() not in seen:
            seen.add(address.lower())
            addresses.append(address)
    return addresses


def digest_recipients() -> list[str]:
    """Digest recipients from `TO_EMAIL` (comma-separated)."""
    return _split_addresses(os.getenv("TO_EMAIL", ""))


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    port: int
    user: str
    password: str


def smtp_settings() -> SmtpSettings:
    return SmtpSettings(
        host=os.getenv("SMTP_HOST", "").strip() or "smtp.gmail.com",
        port=int(os.getenv("SMTP_PORT", "").strip() or 587),
        user=os.getenv("SMTP_USER", "").strip(),
        password=os.getenv("SMTP_PASS", ""),
    )


def alert_recipient() -> str:
    """Operator address for login-failure alerts: `ALERT_EMAIL`, falling back to `SMTP_USER`."""
    return os.getenv("ALERT_EMAIL", "").strip() or os.getenv("SMTP_USER", "").strip()


def mailbox_address() -> str:
    """The KAIST mailbox the email source reads (`KAIST_EMAIL_ADDRESS`), normalized to lower case."""
    return os.getenv("KAIST_EMAIL_ADDRESS", "").strip().casefold()


@dataclass(frozen=True)
class StudentProfile:
    """Who the scout is looking for. Every field feeds the eligibility rules in `prompts.py`."""

    name: str = ""
    academic_standing: str = "Undergraduate student"
    nationality: str = ""
    majors: tuple[str, ...] = ()
    scholarship: str = ""

    @classmethod
    def from_mapping(cls, data: Any) -> "StudentProfile":
        if not isinstance(data, dict):
            raise ValueError("The student profile must be a JSON object")
        unknown = set(data) - {"name", "academic_standing", "nationality", "majors", "scholarship"}
        if unknown:
            raise ValueError(f"Unknown student profile field(s): {', '.join(sorted(unknown))}")
        majors = data.get("majors") or []
        if isinstance(majors, str):
            majors = [majors]
        if not isinstance(majors, list) or not all(isinstance(m, str) for m in majors):
            raise ValueError("Student profile 'majors' must be a list of strings")
        text = {}
        for key in ("name", "academic_standing", "nationality", "scholarship"):
            value = data.get(key, "")
            if not isinstance(value, str):
                raise ValueError(f"Student profile '{key}' must be a string")
            text[key] = value.strip()
        return cls(
            name=text["name"],
            academic_standing=text["academic_standing"] or cls.academic_standing,
            nationality=text["nationality"],
            majors=tuple(m.strip() for m in majors if m.strip()),
            scholarship=text["scholarship"],
        )


@functools.lru_cache(maxsize=4)
def _parse_profile(raw_json: str, file_path: str) -> StudentProfile:
    if raw_json:
        try:
            return StudentProfile.from_mapping(json.loads(raw_json))
        except json.JSONDecodeError as exc:
            raise ValueError(f"SCOUT_STUDENT_PROFILE is not valid JSON: {exc.msg}") from None
    if file_path:
        path = Path(file_path)
        try:
            return StudentProfile.from_mapping(json.loads(path.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path.name} is not valid JSON: {exc.msg}") from None
    return StudentProfile()


def load_student_profile() -> StudentProfile:
    """Profile from `SCOUT_STUDENT_PROFILE` (JSON), `SCOUT_STUDENT_PROFILE_FILE`, or `./profile.json`.

    Without any of them a neutral default profile is used.
    """
    raw = os.getenv("SCOUT_STUDENT_PROFILE", "").strip()
    file_path = os.getenv("SCOUT_STUDENT_PROFILE_FILE", "").strip()
    if not raw and not file_path and DEFAULT_PROFILE_FILE.is_file():
        file_path = str(DEFAULT_PROFILE_FILE)
    return _parse_profile(raw, file_path)


def owner_name() -> str:
    """The mailbox owner's name, used to recognize personally addressed (private) mail."""
    return load_student_profile().name


def greeting_name() -> str:
    """First name used to greet the operator in alert emails ("" when not configured)."""
    name = owner_name()
    return name.split()[0] if name else ""
