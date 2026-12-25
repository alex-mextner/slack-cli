"""An import uses an existing channel only when something shows it is this archive's; otherwise it stops and names it."""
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
WORKSPACE = "TTEST01"
MARKER = "Historical Slack workspace " + WORKSPACE + " conversation "
LEGACY_MARKER = "Historical Slack conversation "
CONVERSATIONS = (("CPUB001", "launch", "1700000010.000001"), ("CPUB002", "ops", "1700000011.000001"))
MEMBER = "m" * 26
DIGEST = "0" * 64


def scoped(source):
    return "slack-" + WORKSPACE.lower() + "-" + source.lower()


class Passed(Exception):
    """Raised by a stand-in for the native import once a run has got past every gate."""


class Server(EmptyDestination):
    """glide-vc, whose import job creates the bundle's channels without a recorded creator and then fails."""

    def __init__(self, users, creates=True):
        super().__init__(users)
        self.channel_rows, self.stored, self.creates, self.jobs = [], [], creates, []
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
        if path.startswith("/jobs/type/"):
            self.calls.append((method, path))
            return self.jobs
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

    def create(self, channel):
        if any(row["name"] == channel["name"] for row in self.channel_rows):
            return  # the importer reuses the channel of that name
        return self.add_channel(channel["name"], channel["purpose"], type=channel["type"])

    def add_channel(self, name, purpose, creator="", type="O"):
        """A channel somebody made. An empty creator is what the bulk importer records."""
        self.clock += 1000
        row = {"id": chr(97 + len(self.channel_rows)) * 26, "team_id": TEAM["id"], "name": name, "display_name": name,
               "type": type, "purpose": purpose, "header": "", "creator_id": creator, "create_at": self.clock,
               "delete_at": 0}
        self.channel_rows.append(row)
        return row

    def add_post(self, row, source=None, ts="1700000090.000001"):
        """A post in a channel: one an import wrote for message `ts` of `source`, or an ordinary one without a source."""
        props = {"chatapp_slack_import": {"workspace_id": WORKSPACE, "channel_id": source, "ts": ts, "user_id": "UONE"}}
        self.stored.append({"id": "p" * 26, "channel_id": row["id"], "create_at": timestamp(ts)[1], "user_id": "m1",
                            "message": "plan", "update_at": 0, "props": props if source else {}})

    def genuine_import(self):
        """The real archive's import, later: its channels (no creator, the marker) and the history it posted."""
        for index, (source, name, _) in enumerate(CONVERSATIONS):
            self.add_post(self.add_channel(name, MARKER + source), source, f"17000000{90 + index:02d}.000001")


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

    def stopped(self, server):
        """The preview lists the channels nothing vouches for, and the reviewed plan alone does not run, before any change."""
        calls = len(server.calls)
        preview = self.run_import(server, False)
        with patch.object(importer, "_execute", side_effect=Passed), self.assertRaises(MigrationError) as execution:
            self.run_import(server, True, expected_plan_digest=preview["plan_digest"])
        self.assertEqual(execution.exception.details["channel_ids"],
                         [row["channel_id"] for row in preview["adoption_candidates"]])
        self.assertTrue(all(method == "GET" for method, _ in server.calls[calls:]))
        return execution.exception

    def test_confirmed_leftovers_are_used_and_a_member_posting_meanwhile_changes_nothing(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        preview = self.run_import(server, False)
        ids = [row["id"] for row in server.channel_rows]
        self.assertEqual([row["channel_id"] for row in preview["adoption_candidates"]], ids)
        self.assertEqual(sorted(preview["adoption_activity"]), ids)
        server.channel_rows[0]["total_msg_count"] = 7
        server.add_post(server.channel_rows[0])
        for confirmed in (ids, ["all"]):
            with self.subTest(confirmed=confirmed), patch.object(importer, "_execute", side_effect=Passed), \
                 self.assertRaises(Passed):
                self.run_import(server, True, expected_plan_digest=preview["plan_digest"], confirm_channel_adoption=confirmed)

    def test_one_leftover_is_accepted_and_another_declined_without_touching_mattermost(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        launch, ops = server.channel_rows
        preview = self.run_import(server, False, declined_channels=[ops["id"]])
        self.assertEqual([row["channel_id"] for row in preview["adoption_candidates"]], [launch["id"]])
        plan = self.channel_plans(preview)
        self.assertEqual((plan["CPUB002"]["name"], plan["CPUB002"]["target_id"]), (scoped("CPUB002"), None))
        approved = {"expected_plan_digest": preview["plan_digest"], "confirm_channel_adoption": [launch["id"]]}
        with self.assertRaisesRegex(MigrationError, "import_plan_changed"):
            self.run_import(server, True, **approved)  # the same choice must be made again, never forgotten
        with patch.object(importer, "_execute", side_effect=Passed), self.assertRaises(Passed):
            self.run_import(server, True, declined_channels=[ops["id"]], **approved)

    def channel_plans(self, plan):
        return {row["source_id"]: row for row in plan["channel_plan"]}

    def test_the_leftovers_of_an_interrupted_import_stop_the_rerun_and_are_named(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        launch, ops = server.channel_rows
        error = self.stopped(server)
        self.assertEqual((error.code, error.details["channel_ids"]), ("channel_adoption_unconfirmed", [launch["id"], ops["id"]]))
        for row in (launch, ops):
            self.assertIn("#" + row["name"] + " (" + row["id"] + "): no recorded creator, holds no post of this archive",
                          str(error))
        for way_out in ("--confirm-channel-adoption", "--decline-channel", "checkboxes in the window"):
            self.assertIn(way_out, str(error))
        self.assertEqual([row["name"] for row in server.channel_rows], ["launch", "ops"])  # no second copy was planned

    def test_a_job_still_running_is_named_before_the_channels_it_has_made(self):
        # Mattermost makes every channel before it posts anything, so a running import looks like a leftover,
        # and renaming or deleting one of its channels would break it.
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        server.jobs = [{"id": JOB, "status": "in_progress"}]
        for execute in (False, True):
            with self.subTest(execute=execute), self.assertRaises(MigrationError) as raised:
                self.run_import(server, execute, expected_plan_digest=DIGEST if execute else None)
            self.assertEqual(raised.exception.code, "native_import_in_progress")
            self.assertEqual(raised.exception.details["job_id"], JOB)
        server.jobs = []  # it ended: now the channels are what they look like
        self.assertEqual(self.stopped(server).code, "channel_adoption_unconfirmed")

    def test_a_leftover_archived_in_the_app_is_still_asked_about_and_said_to_be_archived(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        for row in server.channel_rows:
            row["delete_at"] = server.clock + 1  # the app's Delete Channel archives: the name stays taken
        error = self.stopped(server)
        for row in server.channel_rows:
            self.assertIn("#" + row["name"] + " (" + row["id"] + "): archived, no recorded creator, holds no post of this archive",
                          str(error))

    def test_renaming_or_deleting_the_leftovers_lets_the_rerun_start_fresh(self):
        for way in ("rename", "delete"):
            with self.subTest(way):
                server = Server(self.fixture.targets())
                self.interrupted_run(server)
                if way == "rename":
                    for row in server.channel_rows:
                        row["name"] += "-old"
                else:
                    server.channel_rows.clear()  # for good, as mmctl channel delete does
                plan = self.channel_plans(self.run_import(server, False))
                self.assertEqual([(plan[source]["name"], plan[source]["target_id"]) for source, _, _ in CONVERSATIONS],
                                 [("launch", None), ("ops", None)])

    def test_a_forged_archive_cannot_take_the_channels_a_genuine_import_made_later(self):
        server = Server(self.fixture.targets(), creates=False)
        self.interrupted_run(server)  # the forged archive's job ends before it makes any channel
        self.assertEqual(server.channel_rows, [])
        server.genuine_import()
        error = self.stopped(server)
        self.assertEqual(error.details["channel_ids"], [row["id"] for row in server.channel_rows])

    def test_nor_by_renaming_the_channels_its_own_job_made_out_of_the_way(self):
        server = Server(self.fixture.targets())
        self.interrupted_run(server)
        for row in server.channel_rows:
            row["name"] += "-old"  # a member renames them; the genuine import then makes the real ones
        server.genuine_import()
        genuine = [row["id"] for row in server.channel_rows if not row["name"].endswith("-old")]
        self.assertEqual(self.stopped(server).details["channel_ids"], genuine)

    def test_the_scoped_leftover_of_the_older_marker_fallback_stops_the_rerun_and_is_named(self):
        server = Server(self.fixture.targets())
        server.add_channel("launch", LEGACY_MARKER + "CPUB001", creator=MEMBER)  # no post of this archive: not this plan's
        leftover = server.add_channel(scoped("CPUB001"), MARKER + "CPUB001")  # what an interrupted first run made instead
        error = self.stopped(server)
        self.assertEqual((error.code, error.details["channel_ids"]), ("channel_adoption_unconfirmed", [leftover["id"]]))
        server.channel_rows.remove(leftover)  # the way out: delete it, and the fallback makes it again
        row = self.channel_plans(self.run_import(server, False))["CPUB001"]
        self.assertEqual((row["name"], row["target_id"], row["legacy_namespace_fallback"]), (scoped("CPUB001"), None, True))

    def test_channels_that_something_vouches_for_are_used_without_asking(self):
        server = Server(self.fixture.targets())
        by_post = server.add_channel("launch", MARKER + "CPUB001", creator=MEMBER)
        server.add_post(by_post, "CPUB001", "1700000010.000001")  # a post of this archive's own message
        by_administrator = server.add_channel("ops", MARKER + "CPUB002", creator="operator")
        plan = self.channel_plans(self.run_import(server, False))
        self.assertEqual([plan[source]["target_id"] for source in ("CPUB001", "CPUB002")],
                         [by_post["id"], by_administrator["id"]])

    def test_a_marker_a_member_copied_to_another_channel_does_not_hide_the_history_already_imported(self):
        server = Server(self.fixture.targets())
        # The plain name was taken by an ordinary channel, so the first import used the scoped one ...
        history = server.add_channel(scoped("CPUB001"), MARKER + "CPUB001")
        server.add_post(history, "CPUB001", "1700000010.000001")
        # ... and later a member copied that purpose onto the ordinary channel.
        server.add_channel("launch", MARKER + "CPUB001", creator=MEMBER)
        plan = self.run_import(server, False)
        row = self.channel_plans(plan)["CPUB001"]
        self.assertEqual((row["name"], row["target_id"]), (scoped("CPUB001"), history["id"]))
        self.assertEqual(plan["existing_messages"], 1)
        with patch.object(importer, "_execute", side_effect=Passed), self.assertRaises(Passed):
            self.run_import(server, True, expected_plan_digest=plan["plan_digest"])

    def test_a_plain_channel_the_administrator_made_does_not_win_over_the_scoped_one_that_holds_the_history(self):
        server = Server(self.fixture.targets())
        # The administrator once made an ordinary channel, so the first import used the scoped one ...
        plain = server.add_channel("launch", "an ordinary channel", creator="operator")
        history = server.add_channel(scoped("CPUB001"), MARKER + "CPUB001")
        server.add_post(history, "CPUB001", "1700000010.000001")
        plain["purpose"] = MARKER + "CPUB001"  # ... and later a member wrote the marker into its purpose.
        plan = self.run_import(server, False)
        row = self.channel_plans(plan)["CPUB001"]
        self.assertEqual((row["name"], row["target_id"]), (scoped("CPUB001"), history["id"]))
        self.assertEqual(plan["existing_messages"], 1)

    def test_the_plain_channel_the_administrator_made_is_used_when_the_scoped_one_holds_nothing(self):
        server = Server(self.fixture.targets())
        plain = server.add_channel("launch", MARKER + "CPUB001", creator="operator")
        server.add_channel(scoped("CPUB001"), MARKER + "CPUB001")  # an earlier run's leftover: no post of this archive
        row = self.channel_plans(self.run_import(server, False))["CPUB001"]
        self.assertEqual((row["name"], row["target_id"]), ("launch", plain["id"]))

    def test_a_member_posting_in_a_channel_the_import_uses_does_not_change_the_plan_digest(self):
        server = Server(self.fixture.targets())
        channels = [server.add_channel(name, MARKER + source, creator="operator") for source, name, _ in CONVERSATIONS]
        first = self.run_import(server, False)["plan_digest"]
        server.add_post(channels[0])  # between the preview and the maintenance window a member says something
        self.assertEqual(self.run_import(server, False)["plan_digest"], first)


if __name__ == "__main__":
    unittest.main()
