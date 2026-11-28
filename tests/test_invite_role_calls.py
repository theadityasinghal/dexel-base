"""Every call of InviteTracker.evaluate_invite_roles passes only keyword names the method accepts.

A wrong name raises TypeError, which the callers swallow (fire-and-forget tasks, a try/except in the hourly audit),
so the bug is silent at runtime. This was the case for the hourly invite-role audit until 2026-11-22.
"""

import inspect
import re
import unittest
from pathlib import Path

from utils.invite_tracker import InviteTracker

ROOT = Path(__file__).resolve().parent.parent


class InviteRoleCallTests(unittest.TestCase):
    def test_keyword_names_match_signature(self):
        accepted = set(inspect.signature(InviteTracker.evaluate_invite_roles).parameters)
        calls = 0
        for path in list((ROOT / "cogs").rglob("*.py")) + list((ROOT / "utils").rglob("*.py")) + \
                list((ROOT / "api").rglob("*.py")):
            text = path.read_text()
            for m in re.finditer(r"evaluate_invite_roles\(([^)]*)\)", text):
                if "def evaluate_invite_roles" in text[max(0, m.start() - 10):m.start() + 30]:
                    continue
                calls += 1
                for name in re.findall(r"\b(\w+)\s*=(?!=)", m.group(1)):
                    self.assertIn(name, accepted, f"{path.relative_to(ROOT)}: unknown keyword {name}=")
        self.assertGreater(calls, 0)


if __name__ == "__main__":
    unittest.main()
