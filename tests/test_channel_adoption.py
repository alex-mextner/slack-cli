"""An import uses an existing channel only when something shows it is this archive's."""
from pathlib import Path
from unittest.mock import patch
import unittest

import test_importer
from test_native_preflight import EmptyDestination
from slack_cli import importer
from slack_cli.migration_common import timestamp

TEAM = {"id": "t" * 26, "name": "glide-vc"}
MAPPING = {"UONE": "one", "UTWO": "two"}
WORKSPACE = "TTEST01"
MARKER = "Historical Slack workspace " + WORKSPACE + " conversation "
CONVERSATIONS = (("CPUB001", "launch", "1700000010.000001"), ("CPUB002", "ops", "1700000011.000001"))
MEMBER = "m" * 26


def scoped(source):
    return "slack-" + WORKSPACE.lower() + "-" + source.lower()


class Passed(Exception):
    """Raised by a stand-in for the native import once a run has got past every gate."""


class Server(EmptyDestination):
    """glide-vc with the channels and posts a test puts in it."""

    def __init__(self, users):
        super().__init__(users)
        self.channel_rows, self.stored = [], []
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
        return super().request(method, path, data, raw)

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
        with patch.object(importer, "Mattermost", return_value=server):
            return importer.import_archive(
                self.fixture.source, server.origin, server.token, execute=execute, identity_map=MAPPING,
                state_dir=self.state, mmctl_binary=Path("mmctl"), **options)

    def channel_plans(self, plan):
        return {row["source_id"]: row for row in plan["channel_plan"]}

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

    def test_a_member_posting_in_a_channel_the_import_uses_does_not_change_the_plan_digest(self):
        server = Server(self.fixture.targets())
        channels = [server.add_channel(name, MARKER + source, creator="operator") for source, name, _ in CONVERSATIONS]
        first = self.run_import(server, False)["plan_digest"]
        server.add_post(channels[0])  # between the preview and the maintenance window a member says something
        self.assertEqual(self.run_import(server, False)["plan_digest"], first)


if __name__ == "__main__":
    unittest.main()
