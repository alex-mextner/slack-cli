"""A group conversation its authorizing user is not in fails every run, not only the first."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from slack_cli import exporter
from test_export import FixtureAPI


class OwnerMissingFromGroup(FixtureAPI):
    def call(self, method, **params):
        if method == "conversations.members" and params["channel"] == "DGROUP01":
            self.calls.append((method, params))
            return {"ok": True, "members": ["UMEMBER1"]}
        return super().call(method, **params)


class InterruptedGroup(FixtureAPI):
    """The export stops in the group conversation's history, after its members were saved as done."""

    def history_page(self, params):
        if params["channel"] == "DGROUP01" and self.fail_next_history:
            self.fail_next_history = False
            raise RuntimeError("simulated interruption")
        return super().history_page(params)

    def __init__(self):
        super().__init__()
        self.fail_next_history = True


class GroupMembershipResume(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.output = Path(self.temporary.name) / "archive.zip"
        self.api = OwnerMissingFromGroup()

    def export(self):
        with patch.object(exporter, "Slack", return_value=self.api):
            return exporter.export("TEXAMPLE1", "all", self.output, token="xoxp-synthetic")

    def test_the_failed_check_is_made_again_when_the_export_resumes(self):
        with self.assertRaisesRegex(RuntimeError, "owner is not in"):
            self.export()
        with self.assertRaisesRegex(RuntimeError, "owner is not in"):
            self.export()
        self.assertFalse(self.output.exists())

    def test_a_group_that_contains_the_owner_resumes_normally(self):
        self.api = InterruptedGroup()
        with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
            self.export()
        self.export()
        self.assertTrue(self.output.exists())
        asked = [params for method, params in self.api.calls
                 if method == "conversations.members" and params["channel"] == "DGROUP01"]
        self.assertEqual(len(asked), 1)


if __name__ == "__main__":
    unittest.main()
