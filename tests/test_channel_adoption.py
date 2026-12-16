"""A channel that nothing vouches for is never used on a guess: it is listed, and a person confirms it."""
import json
from pathlib import Path
from unittest.mock import patch
import unittest
import zipfile

import test_importer
from test_native_preflight import EmptyDestination
from slack_cli import importer
from slack_cli.migration_common import MigrationError, timestamp

TEAM = {"id": "t" * 26, "name": "glide-vc"}
JOB = "j" * 26
MAPPING = {"UONE": "one", "UTWO": "two"}
MARKER = "Historical Slack workspace TTEST01 conversation "
CONVERSATIONS = (("CPUB001", "launch", "1700000010.000001"), ("CPUB002", "ops", "1700000011.000001"))


class Passed(Exception):
    """Raised by a stand-in for the native import once a run has got past every gate."""


class Server(EmptyDestination):
    """glide-vc, whose import job creates the bundle's channels without a recorded creator and then fails."""

    def __init__(self, users, creates=True):
        super().__init__(users)
        self.channel_rows, self.stored, self.creates = [], [], creates
        self.clock = 1_700_000_000_000

    def channels(self):
        return [dict(row) for row in self.channel_rows]

    def members(self, cid):
        return []

    def posts(self, cid):
        return iter([dict(row) for row in self.stored if row["channel_id"] == cid])

    def request(self, method, path, data=None, raw=False):
        if path == "/teams/name/glide-vc":
            self.calls.append((method, path))
            return TEAM
        if path.startswith("/teams/" + TEAM["id"] + "/members/"):
            self.calls.append((method, path))
            return {"delete_at": 0}
        if path.startswith("/jobs/") and not path.startswith("/jobs/type/"):
            self.calls.append((method, path))
            return {"id": path.rsplit("/", 1)[1], "status": "error"}  # the job an earlier attempt left has failed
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
                if record.get("type") == "channel" and self.creates:
                    self.create(record["channel"])
        return {"id": JOB, "status": "pending", "create_at": self.clock}

    def create(self, channel, history=None):
        if any(row["name"] == channel["name"] for row in self.channel_rows):
            return  # the importer reuses the channel of that name
        self.clock += 1000
        row = {"id": chr(97 + len(self.channel_rows)) * 26, "team_id": TEAM["id"], "name": channel["name"],
               "display_name": channel["display_name"], "type": channel["type"], "purpose": channel["purpose"],
               "header": channel["header"], "creator_id": "", "create_at": self.clock, "delete_at": 0}
        self.channel_rows.append(row)
        return row

    def genuine_import(self):
        """The real archive's import, later: its channels (no creator, the marker) and the history it posted."""
        for source, name, _ in CONVERSATIONS:
            row = self.create({"name": name, "display_name": name, "type": "O", "purpose": MARKER + source, "header": ""})
            ts = "17000000%02d.000001" % (90 + CONVERSATIONS.index((source, name, _)))
            self.stored.append({"id": "p" * 26, "channel_id": row["id"], "create_at": timestamp(ts)[1], "user_id": "m1",
                                "message": "genuine", "update_at": 0, "props": {"chatapp_slack_import": {
                                    "workspace_id": "TTEST01", "channel_id": source, "ts": ts, "user_id": "UONE"}}})


class Native:
    def __init__(self, server):
        self.server, self.validation_receipt = server, None

    def validate(self, path):
        return None

    def process(self, name, local=False):
        return self.server.process(name)


class ChannelAdoption(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.manifest["message_count"] = 4
        for source, name, ts in CONVERSATIONS:
            self.fixture.conversations.append({"id": source, "type": "Public Channel", "name": name,
                                               "members": ["UONE", "UTWO"]})
            self.fixture.messages.append({"channel_id": source, "ts": ts, "user_id": "UONE", "text": "plan " + name,
                                          "files": [], "reactions": []})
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

    def refused_unconfirmed(self, server):
        plan = self.run_import(server, False)
        with patch.object(importer, "_execute", side_effect=Passed):
            with self.assertRaisesRegex(MigrationError, "channel_adoption_unconfirmed"):
                self.run_import(server, True, expected_plan_digest=plan["plan_digest"])
        return plan

    def test_the_leftovers_of_an_interrupted_import_are_listed_for_confirmation_not_duplicated(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        launch, ops = server.channel_rows
        plan = self.run_import(server, False)
        first = plan["adoption_candidates"][0]
        self.assertEqual([row["target_channel_id"] for row in plan["adoption_candidates"]], [launch["id"], ops["id"]])
        self.assertEqual((first["channel_name"], first["team"], first["kind"], first["source_id"], first["creator_id"],
                          first["create_at"], first["post_count"]),
                         ("launch", "glide-vc", "public", "CPUB001", "", launch["create_at"], 0))
        self.assertIn("no recorded creator", first["reason"])
        self.assertIn("no post of this archive", first["reason"])
        with self.assertRaisesRegex(MigrationError, "channel_adoption_unconfirmed") as caught:
            self.run_import(server, True, expected_plan_digest=plan["plan_digest"])
        self.assertEqual(caught.exception.details["channel_ids"], [launch["id"], ops["id"]])
        self.assertEqual(len(server.channel_rows), 2)

    def test_confirming_the_listed_channels_continues_in_them_on_every_rerun(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        ids = [row["id"] for row in server.channel_rows]
        for confirmation in (ids, "all", list(reversed(ids))):
            plan = self.run_import(server, False)
            self.assertEqual(len(plan["adoption_candidates"]), 2)
            with self.assertRaisesRegex(MigrationError, "native_import_failed"):
                self.run_import(server, True, expected_plan_digest=plan["plan_digest"],
                                confirm_channel_adoption=confirmation)
        self.assertEqual([row["name"] for row in server.channel_rows], ["launch", "ops"])

    def test_a_confirmation_that_is_not_the_reviewed_list_fails_closed(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        ids = [row["id"] for row in server.channel_rows]
        plan = self.run_import(server, False)
        for label, given in (("one of two", ids[:1]), ("another channel", ["z" * 26]), ("one too many", ids + ["z" * 26]),
                             ("nothing", []), ("not a list", True)):
            with self.subTest(label):
                with patch.object(importer, "_execute", side_effect=Passed):
                    with self.assertRaisesRegex(MigrationError, "channel_adoption_(mismatch|unconfirmed)"):
                        self.run_import(server, True, expected_plan_digest=plan["plan_digest"],
                                        confirm_channel_adoption=given)

    def test_a_forged_archive_cannot_take_the_channels_a_genuine_import_made_later(self):
        server = Server(self.fixture.targets(), creates=False)
        self.interrupted_run(server)  # the forged archive's job ends before it makes any channel
        self.assertEqual(server.channel_rows, [])
        server.genuine_import()
        plan = self.refused_unconfirmed(server)
        candidates = plan["adoption_candidates"]
        self.assertEqual(sorted(row["target_channel_id"] for row in candidates),
                         sorted(row["id"] for row in server.channel_rows))
        self.assertEqual([row["post_count"] for row in candidates], [1, 1])

    def test_nor_by_renaming_the_channels_its_own_job_made_out_of_the_way(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        for row in server.channel_rows:
            row["name"] += "-old"  # a member renames them; the genuine import then makes the real ones
        server.genuine_import()
        plan = self.refused_unconfirmed(server)
        self.assertEqual(sorted(row["channel_name"] for row in plan["adoption_candidates"]), ["launch", "ops"])

    def test_channels_that_something_vouches_for_are_not_listed(self):
        server = Server(self.fixture.targets())
        server.genuine_import()  # each holds a post, but not one of this archive's messages
        server.stored.clear()
        for row, (source, name, ts) in zip(server.channel_rows, CONVERSATIONS):
            server.stored.append({"id": "p" * 26, "channel_id": row["id"], "create_at": timestamp(ts)[1], "user_id": "m1",
                                  "message": "plan " + name, "update_at": 0, "props": {"chatapp_slack_import": {
                                      "workspace_id": "TTEST01", "channel_id": source, "ts": ts, "user_id": "UONE"}}})
        self.assertEqual(self.run_import(server, False)["adoption_candidates"], [])


if __name__ == "__main__":
    unittest.main()
