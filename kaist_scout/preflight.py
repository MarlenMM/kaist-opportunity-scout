"""Live mailbox preflight: verifies the Dooray contracts without model calls, SMTP or state writes.

Run with `python -m kaist_scout.preflight`.
"""

import json
from datetime import datetime, timezone

from . import settings
from .mailbox import MAIL_BASE, DoorayClient, EmailRegister, envelope_filter, normalize_email
from .scout import clean_html_for_ai, download_media_and_attachments


def main() -> None:
    if not settings.mailbox_address():
        raise SystemExit("[EMAIL-PREFLIGHT] Set KAIST_EMAIL_ADDRESS to the mailbox you want to check.")
    client = DoorayClient()
    client.login()
    register = EmailRegister({}, datetime.now(timezone.utc))
    if not register.discover(client, lambda: None, budget_seconds=90):
        raise RuntimeError("Preflight scan incomplete; increase the inspection budget")
    counts = {
        "messages": len(register.messages),
        "envelope_excluded": 0,
        "details_checked": 0,
        "body_excluded": 0,
        "media_checked": 0,
    }
    counts["envelope_excluded"] = sum(
        r["status"] == "ignored" for r in register.messages.values()
    )
    # All metadata is scanned; a bounded sample verifies the detail/media contracts.
    for reference in register.candidates()[:12]:
        detail = client.detail(reference["pstNo"])
        counts["details_checked"] += 1
        if envelope_filter(detail):
            counts["body_excluded"] += 1
            continue
        post = normalize_email(detail)
        post["_cleaned_body"] = clean_html_for_ai(
            post["pstCn"], base_url=MAIL_BASE
        )
        if counts["media_checked"] < 2 and (
            post["boardAtchList"] or "<img" in post["pstCn"]
        ):
            media = download_media_and_attachments(client.session, post)
            counts["media_checked"] += len(media)
            media.clear()
    print("[EMAIL-PREFLIGHT] " + json.dumps(counts, sort_keys=True))
    print(
        "[EMAIL-PREFLIGHT] Identity, receive-ordered listing and detail contracts verified. No AI, SMTP or production state writes."
    )


if __name__ == "__main__":
    main()
