"""An import that stopped before its posts is continued by the next run, not duplicated and not refused."""
import json
from pathlib import Path
from unittest.mock import patch
import unittest
import zipfile

import test_importer
from test_native_preflight import EmptyDestination
from slack_cli import importer
from slack_cli.migration_common import MigrationError

TEAM = {"id": "t" * 26, "name": "glide-vc"}
JOB = "j" * 26
MAPPING = {"UONE": "one", "UTWO": "two"}
SCOPED = "slack-ttest01-cpub001"
MEMBER_MADE = {"id": "z" * 26, "team_id": TEAM["id"], "name": "launch", "display_name": "launch", "type": "O",
               "purpose": "an ordinary channel", "creator_id": "m" * 26, "create_at": 1, "delete_at": 0}


class Server(EmptyDestination):
    """glide-vc, whose import job creates the bundle's channels without a recorded creator and then fails."""

    def __init__(self, users, existing=()):
        super().__init__(users)
        self.channel_rows = [dict(row) for row in existing]
        self.clock = 1_700_000_000_000

    def channels(self):
        return [dict(row) for row in self.channel_rows]

    def members(self, cid):
        return []

    def posts(self, cid):
        return iter(())

    def request(self, method, path, data=None, raw=False):
        if path == "/teams/name/glide-vc":
            self.calls.append((method, path))
            return TEAM
        if path.startswith("/teams/" + TEAM["id"] + "/members/"):
            self.calls.append((method, path))
            return {"delete_at": 0}
        return super().request(method, path, data, raw)

    def upload(self, path, checkpoint, progress=None, binding=None):
        return str(path)

    def wait_job(self, job_id, progress=None, timeout=None):
        raise MigrationError("native_import_failed", job_id=job_id, status="error")

    def process(self, name):
        """What the server does with a submitted bundle: create its channels, then stop before the posts."""
        self.clock += 60_000
        with zipfile.ZipFile(name) as bundle:
            for line in bundle.read("import.jsonl").decode().split("\n"):
                record = json.loads(line) if line else {}
                if record.get("type") == "channel":
                    self.create(record["channel"])
        return {"id": JOB, "status": "pending", "create_at": self.clock}

    def create(self, channel):
        if any(row["name"] == channel["name"] for row in self.channel_rows):
            return  # the importer reuses the channel of that name
        self.clock += 1000
        self.channel_rows.append({
            "id": chr(97 + len(self.channel_rows)) * 26, "team_id": TEAM["id"], "name": channel["name"],
            "display_name": channel["display_name"], "type": channel["type"], "purpose": channel["purpose"],
            "header": channel["header"], "creator_id": "", "create_at": self.clock, "delete_at": 0})


class Native:
    def __init__(self, server):
        self.server, self.validation_receipt = server, None

    def validate(self, path):
        return None

    def process(self, name, local=False):
        return self.server.process(name)


class InterruptedImport(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.manifest["message_count"] = 3
        self.fixture.conversations.append({"id": "CPUB001", "type": "Public Channel", "name": "launch",
                                           "members": ["UONE", "UTWO"]})
        self.fixture.messages.append({"channel_id": "CPUB001", "ts": "1700000010.000001", "user_id": "UONE",
                                      "text": "launch plan", "files": [], "reactions": []})
        self.fixture.write()
        self.state = self.fixture.root / "state"

    def run_import(self, server, execute, **options):
        with patch.object(importer, "Mattermost", return_value=server), \
             patch.object(importer, "Mmctl", lambda *arguments, **keywords: Native(server)):
            return importer.import_archive(
                self.fixture.source, server.origin, server.token, execute=execute, identity_map=MAPPING,
                state_dir=self.state, mmctl_binary=Path("mmctl"), **options)

    def interrupted_run(self, server):
        digest = self.run_import(server, False)["plan_digest"]
        with self.assertRaisesRegex(MigrationError, "native_import_failed"):
            self.run_import(server, True, expected_plan_digest=digest)

    def planned(self, server):
        plan = self.run_import(server, False)
        row = next(item for item in plan["channel_plan"] if item["source_id"] == "CPUB001")
        return plan, row

    def test_the_channel_the_first_run_created_is_adopted_by_the_second_and_the_third(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        self.assertEqual([row["name"] for row in server.channel_rows], ["launch"])
        for attempt in (2, 3):
            plan, row = self.planned(server)
            self.assertEqual((row["name"], row["target_id"], row["legacy_namespace_fallback"]),
                             ("launch", server.channel_rows[0]["id"], None), "run %d" % attempt)
            if attempt == 2:
                with self.assertRaisesRegex(MigrationError, "native_import_failed"):
                    self.run_import(server, True, expected_plan_digest=plan["plan_digest"])
        self.assertEqual(len(server.channel_rows), 1)

    def test_a_scoped_channel_the_first_run_created_is_found_again_not_refused(self):
        server = Server(self.fixture.targets(), existing=[MEMBER_MADE])
        self.interrupted_run(server)
        scoped = next(row for row in server.channel_rows if row["name"] == SCOPED)
        for _ in (2, 3):
            _, row = self.planned(server)
            self.assertEqual((row["name"], row["target_id"]), (SCOPED, scoped["id"]))
        self.assertEqual(len(server.channel_rows), 2)

    def test_a_channel_that_is_older_than_the_run_is_not_the_runs(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        server.channel_rows[0]["create_at"] = 5  # it was there before the job: somebody else's
        _, row = self.planned(server)
        self.assertIsNone(row["target_id"])
        self.assertEqual(row["name"], SCOPED)

    def test_a_creatorless_channel_that_nothing_recorded_is_not_adopted(self):
        server = Server(self.fixture.targets())
        server.channel_rows.append({**MEMBER_MADE, "creator_id": "", "purpose":
                                    "Historical Slack workspace TTEST01 conversation CPUB001", "create_at": 10})
        _, row = self.planned(server)
        self.assertIsNone(row["target_id"])
        self.assertEqual(row["name"], SCOPED)

    def test_another_archive_does_not_inherit_what_this_one_created(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        self.fixture.messages.append(dict(self.fixture.messages[-1], ts="1700000020.000001", text="another"))
        self.fixture.manifest["message_count"] = 4
        self.fixture.write()
        _, row = self.planned(server)
        self.assertIsNone(row["target_id"])


if __name__ == "__main__":
    unittest.main()
