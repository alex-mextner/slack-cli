"""The tool's own record of the channels its earlier runs created on a destination."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from slack_cli.import_ledger import Ledger

SOURCE = SimpleNamespace(workspace="TTEST01", sha256="a" * 64)
CHANNEL = {"source_id": "C1", "team": "glide-vc", "name": "launch", "type": "O"}


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "state"
        self.ledger = Ledger(self.root, "https://chat.example.test")

    def test_every_run_is_kept_with_its_channels_and_when_its_job_began(self):
        self.ledger.record(SOURCE, "glide-vc", "j1", 1000, [CHANNEL])
        self.ledger.record(SOURCE, "glide-vc", "j2", 2000, [{**CHANNEL, "name": "other"}])
        rows = self.ledger.created(SOURCE, "glide-vc")
        self.assertEqual([(row["name"], row["job_created_at"]) for row in rows], [("launch", 1000), ("other", 2000)])

    def test_a_record_belongs_to_one_destination_team_workspace_and_archive(self):
        self.ledger.record(SOURCE, "glide-vc", "j1", 1000, [CHANNEL])
        for label, ledger, source, team in (
                ("destination", Ledger(self.root, "https://other.example.test"), SOURCE, "glide-vc"),
                ("team", self.ledger, SOURCE, "other-team"),
                ("workspace", self.ledger, SimpleNamespace(workspace="TOTHER01", sha256="a" * 64), "glide-vc"),
                ("archive", self.ledger, SimpleNamespace(workspace="TTEST01", sha256="b" * 64), "glide-vc")):
            with self.subTest(label):
                self.assertEqual(ledger.created(source, team), [])
        self.assertEqual(len(self.ledger.created(SOURCE, "glide-vc")), 1)

    def test_asking_creates_nothing_and_a_damaged_record_vouches_for_nothing(self):
        self.assertEqual(self.ledger.created(SOURCE, "glide-vc"), [])
        self.assertFalse(self.root.exists())
        self.ledger.record(SOURCE, "glide-vc", "j1", 1000, [CHANNEL])
        path = next(self.root.glob("created-*.json"))
        for damage in ("not json", '{"runs": 5}', '{"runs": [{"job_created_at": "soon", "channels": []}]}',
                       '{"runs": [{"job_created_at": 5, "channels": [1]}]}'):
            with self.subTest(damage):
                path.write_text(damage)
                self.assertEqual(self.ledger.created(SOURCE, "glide-vc"), [])


if __name__ == "__main__":
    unittest.main()
