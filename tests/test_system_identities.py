"""Slack's own system users are exported and imported as system, never as people.

Slack serves Slackbot (USLACKBOT) and the "Slack" notification user (USLACK)
through the ordinary user APIs with is_bot=false and no email, and their
messages appear in direct conversations they are not members of. A person who
is not a member of a direct conversation must still be rejected.
"""

import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import test_cli
from slack_cli.archive_input import Archive
from slack_cli.direct import convert
from slack_cli.export_api import Progress, SlackAPIError
from slack_cli.export_history import collect_profiles
from slack_cli.export_state import State
from slack_cli.import_bundle import write_bundle
from slack_cli.import_identity import resolve_identities
from slack_cli.migration_common import MigrationError

OWNER = "UOWNER001"
PEER = "UPEER0001"
STRANGER = "USTRANGER1"
CHANNEL = "DDIRECT01"
SYSTEM_USERS = ("USLACKBOT", "USLACK")
TARGETS = [
    {"id": "target-owner", "username": "owner", "email": "owner@example.test"},
    {"id": "target-peer", "username": "peer", "email": "peer@example.test"},
]


def person(uid, name):
    return {
        "id": uid,
        "name": name,
        "email": name + "@example.test",
        "is_bot": False,
        "kind": "human",
    }


def system_user(uid, name, stored_kind):
    return {
        "id": uid,
        "name": name,
        "real_name": name.title(),
        "email": "",
        "is_bot": False,
        "kind": stored_kind,
    }


def write_archive(path, authors, stored_kind):
    manifest = {
        "format": "slack-connector-text-archive",
        "format_version": 2,
        "workspace": {"id": "TSYSTEM01"},
        "self": {"id": OWNER},
        "message_count": len(authors),
        "export_state": "complete",
        "binary_attachments_downloaded": True,
    }
    users = [
        person(OWNER, "owner"),
        person(PEER, "peer"),
        person(STRANGER, "stranger"),
        system_user("USLACKBOT", "slackbot", stored_kind),
        system_user("USLACK", "slack", stored_kind),
    ]
    conversations = [
        {
            "id": CHANNEL,
            "type": "Direct Message",
            "user_id": PEER,
            "members": [OWNER, PEER],
        }
    ]
    messages = [
        {
            "channel_id": CHANNEL,
            "ts": f"17000000{index:02d}.000001",
            "user_id": author,
            "text": "message " + str(index),
            "files": [],
            "reactions": [],
        }
        for index, author in enumerate(authors)
    ]
    members = (
        ("manifest.json", manifest),
        ("users.json", users),
        ("conversations.json", conversations),
        ("attachments.json", {"schema_version": 1, "files": []}),
    )
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in members:
            archive.writestr("slack-archive/" + name, json.dumps(value))
        archive.writestr(
            "slack-archive/messages.jsonl",
            "".join(json.dumps(row) + "\n" for row in messages),
        )


def direct_posts(bundle_path):
    with zipfile.ZipFile(bundle_path) as bundle:
        rows = [json.loads(line) for line in bundle.read("import.jsonl").splitlines()]
    return [row["direct_post"] for row in rows if row["type"] == "direct_post"]


class NativeImportOfSystemAuthors(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runs = 0

    def build(self, authors, stored_kind="human"):
        """Run the production import path over a synthetic one-conversation archive."""
        self.runs += 1
        source = self.root / f"source-{self.runs}.zip"
        write_archive(source, authors, stored_kind)
        with Archive(source) as archive:
            users = resolve_identities(archive, TARGETS)
            result = write_bundle(archive, self.root / f"native-{self.runs}.zip", users)
        return users, direct_posts(result["path"])

    def test_system_users_may_post_in_a_direct_message_they_do_not_belong_to(self):
        # "human" is what exporters wrote before these users were classified.
        for stored_kind in ("human", "system"):
            for uid in SYSTEM_USERS:
                with self.subTest(stored_kind=stored_kind, author=uid):
                    users, posts = self.build([OWNER, uid], stored_kind)
                    self.assertEqual(users[uid]["kind"], "system")
                    self.assertEqual(
                        [(post["user"], post["channel_members"]) for post in posts],
                        [
                            ("owner", ["owner", "peer"]),
                            ("slack-" + uid.lower(), ["owner", "peer"]),
                        ],
                    )

    def test_a_person_outside_the_direct_message_is_still_rejected(self):
        for authors in ([OWNER, STRANGER], [OWNER, "USLACKBOT", STRANGER]):
            with self.subTest(authors=authors):
                with self.assertRaises(MigrationError) as raised:
                    self.build(authors)
                self.assertEqual(
                    raised.exception.code, "author_outside_direct_conversation"
                )


class OfflineConversionOfSystemAuthors(unittest.TestCase):
    def setUp(self):
        self.fixture = test_cli.TestCLI("test_convert")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def add_author(self, uid, username):
        fixture = self.fixture
        fixture.plan["users"][uid] = username
        fixture.map.write_text(json.dumps(fixture.plan))
        fixture.rows.append(
            {
                "channel_id": "DPAIR001",
                "ts": "1700000002.000001",
                "user_id": uid,
                "text": "notice",
                "is_thread_reply": False,
                "thread_ts": None,
                "files": [],
                "reactions": [],
            }
        )
        fixture.m["message_count"] = len(fixture.rows)
        fixture.write()

    def test_mapped_system_user_may_post_in_the_pair(self):
        self.add_author("USLACKBOT", "slackbot")
        convert(self.fixture.source, self.fixture.map, self.fixture.output)
        posts = direct_posts(self.fixture.output)
        self.assertEqual([post["user"] for post in posts], ["owner", "slackbot"])

    def test_mapped_person_outside_the_pair_is_rejected(self):
        self.add_author("UEXTRA001", "extra")
        with self.assertRaises(MigrationError) as raised:
            convert(self.fixture.source, self.fixture.map, self.fixture.output)
        self.assertEqual(raised.exception.code, "author_outside_direct_conversation")
        self.assertFalse(self.fixture.output.exists())


def listed(uid, name, is_bot=False):
    return {"id": uid, "name": name, "is_bot": is_bot, "profile": {}}


class SlackUserEndpoints:
    """Slackbot is listed, the "Slack" user is unknown, and an app is a bot."""

    def call(self, method, **params):
        if method == "users.list":
            return {
                "ok": True,
                "members": [
                    listed("USLACKBOT", "slackbot"),
                    listed("UPERSON01", "person"),
                    listed("UAPP00001", "app", is_bot=True),
                ],
            }
        if method == "users.info":
            raise SlackAPIError(method, "user_not_found")
        raise AssertionError(method)


class ExportedUserKinds(unittest.TestCase):
    def test_slack_system_users_are_not_exported_as_people(self):
        with tempfile.TemporaryDirectory() as root, State(
            Path(root), {"workspace": "TSYSTEM01", "owner": OWNER}
        ) as state:
            with state.transaction():
                for uid in ("USLACKBOT", "USLACK", "UPERSON01", "UAPP00001"):
                    state.actor(uid)
            collect_profiles(SlackUserEndpoints(), state, Progress())
            kinds = {row["id"]: row["kind"] for row in state.json_rows("actors")}
            exceptions = sorted(
                (row["kind"], row["source_key"]) for row in state.json_rows("issues")
            )
        self.assertEqual(
            kinds,
            {
                "UAPP00001": "bot",
                "UPERSON01": "human",
                "USLACK": "system",
                "USLACKBOT": "system",
            },
        )
        # Only the person lacks an email worth reporting; the system users have none.
        self.assertEqual(exceptions, [("user_email_unavailable", "UPERSON01")])


if __name__ == "__main__":
    unittest.main()
