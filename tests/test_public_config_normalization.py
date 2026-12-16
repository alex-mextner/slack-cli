"""Only validated public OAuth fields are persisted or included in releases."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from slack_cli.auth_discovery import discover


class PublicConfigurationNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="slack-cli-public-normalization-")
        self.root = Path(self.tmp.name)
        self.valid = {"schema_version": 1, "mattermost": {
            "client_id": "abcdefghijklmnopqrstuv0123", "origin": "https://chat.glide.vc"}}
        self.raw = dict(self.valid, slack={"client_id": "", "workspace_id": "synthetic-unvalidated-value"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_discovery_cache_contains_only_canonical_validated_settings(self):
        result = discover(root=self.root, fetch=lambda *_args, **_kwargs: self.raw)
        self.assertEqual(result["status"], "updated")
        cache = json.loads((self.root / "public-apps-cache.json").read_text())
        self.assertEqual(cache["settings"], self.valid)

    def test_release_snapshot_contains_only_canonical_validated_settings(self):
        script = Path(__file__).resolve().parents[1] / "scripts/build_release.py"
        spec = importlib.util.spec_from_file_location("test_release_normalization_builder", script)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        repository = self.root / "repository"
        assets = repository / "src/slack_cli/assets"
        assets.mkdir(parents=True)
        (repository / "pyproject.toml").write_text("synthetic metadata")
        (repository / "README.md").write_text("synthetic documentation")
        config = self.root / "public.json"
        config.write_text(json.dumps(self.raw))
        snapshot = self.root / "snapshot"
        builder.snapshot_source(repository, snapshot, config)
        actual = json.loads((snapshot / "src/slack_cli/assets/public-apps.json").read_text())
        self.assertEqual(actual, self.valid)


if __name__ == "__main__":
    unittest.main()
