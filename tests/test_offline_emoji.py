"""Offline conversion names custom emoji exactly as the live importer does."""
import hashlib
import io
import json
import unittest
import zipfile

from PIL import Image
import test_importer
from slack_cli.archive_input import Archive
from slack_cli.import_bundle import write_bundle
from slack_cli.import_emoji_target import prepare_emoji, scoped_catalog
from slack_cli.import_identity import resolve_identities
from slack_cli.migration_common import MigrationError


class AbsentEmoji:
    """A destination with no custom emoji at all."""

    def request(self, method, path, *_arguments):
        raise MigrationError("mattermost_api_error", status=404)


class OfflineEmoji(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        picture = io.BytesIO()
        Image.new("RGBA", (2, 2), "red").save(picture, format="PNG")
        self.data = picture.getvalue()
        self.fixture.messages[0]["text"] = "party :party: and :thumbsup:"
        self.fixture.binary = {
            "slack-archive/emoji.json": json.dumps({"emoji": [
                {"name": "party", "available": True, "path": "slack-archive/emoji/party.png",
                 "bytes": len(self.data), "sha256": hashlib.sha256(self.data).hexdigest()}]}),
            "slack-archive/emoji/party.png": self.data,
        }
        self.fixture.write()

    def convert(self):
        with Archive(self.fixture.source) as source:
            result = write_bundle(source, self.fixture.root / "native.zip",
                                  resolve_identities(source, self.fixture.targets()))
            names = {asset["source_name"]: asset["name"] for asset in scoped_catalog(source)[0]}
        with zipfile.ZipFile(result["path"]) as bundle:
            rows = [json.loads(line) for line in bundle.read("import.jsonl").splitlines()]
            images = {name for name in bundle.namelist() if name.startswith("data/emoji/")}
        return rows, images, names

    def test_the_bundle_never_writes_the_raw_slack_name(self):
        rows, images, names = self.convert()
        scoped = names["party"]
        self.assertTrue(scoped.startswith("slack_ttest01_party_"))
        self.assertEqual([row["emoji"]["name"] for row in rows if row["type"] == "emoji"], [scoped])
        self.assertEqual(images, {"data/emoji/" + scoped + "/party.png"})

    def test_text_tokens_follow_the_scoped_name_and_other_emoji_are_left_alone(self):
        rows, _, names = self.convert()
        post = next(row["direct_post"] for row in rows if row["type"] == "direct_post")
        self.assertIn(":" + names["party"] + ":", post["message"])
        self.assertNotIn(":party:", post["message"])
        self.assertIn(":thumbsup:", post["message"])

    def test_the_live_importer_names_the_same_emoji_the_same_way(self):
        with Archive(self.fixture.source) as source:
            live = prepare_emoji(AbsentEmoji(), source)
            offline = {asset["source_name"]: asset["name"] for asset in scoped_catalog(source)[0]}
        self.assertEqual(live["mapping"]["party"], offline["party"])


if __name__ == "__main__":
    unittest.main()
