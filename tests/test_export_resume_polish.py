"""A recovered emoji, equally normalised emoji names, a repeatable output name and a cached token."""
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from slack_cli import auth, export_files, wizard_jobs
from slack_cli.export_api import FileUnavailable
from slack_cli.export_state import State


class Progress:
    def check(self):
        return None

    def emit(self, *_args, **_kwargs):
        return None


class EmojiAssets(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = State(Path(self.tmp.name) / "archive.zip.partial", {"workspace_id": "TEXAMPLE1"})
        self.addCleanup(self.state.close)

    def collect(self, catalog, transfer):
        with self.state.transaction():
            self.state.set_meta("emoji", catalog)
        with patch.object(export_files, "transfer", side_effect=transfer), patch.object(
                export_files, "validate_emoji_url"):
            export_files.collect_emoji_assets(self.state, Progress())
        return self.state.get_meta("emoji_assets")

    def test_an_emoji_that_downloads_on_resume_clears_its_exception(self):
        catalog = {"party": "https://emoji.slack-edge.com/T/party/1.png"}
        self.collect(catalog, FileUnavailable("http_404"))
        self.assertEqual(self.state.count("issues"), 1)
        saved = self.collect(catalog, lambda *_args: (4, "a" * 64))
        self.assertTrue(saved["party"]["available"])
        self.assertEqual(self.state.count("issues"), 0)

    def test_names_that_normalise_equally_and_share_an_image_get_their_own_files(self):
        catalog = {"a+b": "https://emoji.slack-edge.com/T/x/1.png", "a_b": "https://emoji.slack-edge.com/T/y/1.png"}
        saved = self.collect(catalog, lambda *_args: (4, "a" * 64))
        self.assertNotEqual(saved["a+b"]["path"], saved["a_b"]["path"])


class DefaultOutput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        folder = patch.object(wizard_jobs, "_downloads", return_value=Path(self.tmp.name))
        folder.start()
        self.addCleanup(folder.stop)

    def test_the_same_command_names_the_same_file_until_it_is_finished(self):
        first = wizard_jobs.resumable_output("TEXAMPLE1", "dm")
        self.assertEqual(first, wizard_jobs.resumable_output("TEXAMPLE1", "dm"))
        self.assertNotEqual(first, wizard_jobs.resumable_output("TEXAMPLE1", "all"))
        self.assertNotEqual(first, wizard_jobs.resumable_output("TEXAMPLE1", "dm", ["C1"]))
        self.assertEqual(wizard_jobs.resumable_output("TEXAMPLE1", "dm", ["C1", "C2"]),
                         wizard_jobs.resumable_output("TEXAMPLE1", "dm", ["C2", "C1"]))
        first.write_bytes(b"finished")
        second = wizard_jobs.resumable_output("TEXAMPLE1", "dm")
        self.assertNotEqual(first, second)
        self.assertEqual(second, wizard_jobs.resumable_output("TEXAMPLE1", "dm"))


class CachedToken(unittest.TestCase):
    def test_the_saved_account_is_read_again_only_near_its_expiry(self):
        expiry = time.time() + 3600
        with patch.object(auth, "ensure", side_effect=lambda *_a, **_k: {"access_token": "synthetic", "expires_at": expiry}) as read:
            token = auth.TokenSource("slack", workspace="TEXAMPLE1")
            self.assertEqual({token() for _ in range(500)}, {"synthetic"})
            self.assertEqual(read.call_count, 1)
            token._credential["expires_at"] = time.time() + 5
            token()
            token()
        self.assertEqual(read.call_count, 2)


if __name__ == "__main__":
    unittest.main()
