"""Shared offline test configuration. Import before `kaist_scout` in every test module.

Tests use a fictional mailbox and owner so that no real account data is needed.
"""

import json
import os

TEST_MAILBOX = "student@kaist.ac.kr"
TEST_OWNER = "Jane Doe"
TEST_PROFILE = {
    "name": TEST_OWNER,
    "academic_standing": "Undergraduate student in 1st or 2nd year",
    "nationality": "Testland",
    "majors": ["Computer Science", "Mathematics"],
    "scholarship": "a KAIST scholarship covering tuition",
}

os.environ["KAIST_EMAIL_ADDRESS"] = TEST_MAILBOX
os.environ["SCOUT_STUDENT_PROFILE"] = json.dumps(TEST_PROFILE)
os.environ.pop("SCOUT_STUDENT_PROFILE_FILE", None)
os.environ.pop("DOORAY_COOKIE", None)
