"""A successful server-import cleans its run directory; a failed one keeps everything."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from contextlib import nullcontext

from identity_drop import in_process
from slack_cli import server_import
from slack_cli.migration_common import MigrationError


class RunDirectory(unittest.TestCase):
    def run_import(self, outcome):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.json"
            config.write_text("{}")
            account = SimpleNamespace(pw_uid=os.geteuid(), pw_gid=os.getegid())

            def window(source, team, progress, identity_map, upstream, workspace, *rest, **_options):
                (workspace / "native-client/12.1.1/linux").mkdir(parents=True)
                (workspace / "native-client/12.1.1/linux/mmctl").write_bytes(b"client")
                run = workspace / "import/abc"
                (run / "reports").mkdir(parents=True)
                (run / "mattermost-import.zip").write_bytes(b"b" * 4096)
                for name in ("receipt.json", "plan.json", "reports/mmctl.json"):
                    (run / name).write_text("{}")
                (workspace / "server.log").write_text("log")
                if isinstance(outcome, Exception):
                    raise outcome
                return dict(outcome)

            with patch.multiple(server_import, CONFIG=config, _as_user=lambda account: nullcontext(),
                                isolated=in_process, _native_client=lambda *arguments: root / "mmctl",
                                _import_in_maintenance=window, _active=lambda name: True):
                try:
                    receipt = server_import._run(root / "a.zip", "glide-vc", None, None, root, root / "runs", account, False)
                except MigrationError:
                    receipt = None
            workspace = next((root / "runs").glob("run-*"))
            files = sorted(str(path.relative_to(workspace)) for path in workspace.rglob("*") if path.is_file())
            saved = json.loads((workspace / "operator-receipt.json").read_text())
        return receipt, files, saved

    def test_a_successful_run_keeps_its_receipts_and_drops_the_bundle_and_the_client(self):
        receipt, files, saved = self.run_import({"status": "complete"})
        self.assertEqual(files, ["import/abc/plan.json", "import/abc/receipt.json", "import/abc/reports/mmctl.json",
                                 "operator-receipt.json", "server.log"])
        self.assertEqual(sorted(receipt["workspace_pruned"]), ["import/abc/mattermost-import.zip", "native-client"])
        self.assertEqual((saved["status"], saved["workspace_pruned"]), ("complete", receipt["workspace_pruned"]))

    def test_a_failed_run_keeps_everything_for_diagnosis(self):
        receipt, files, saved = self.run_import(MigrationError("native_import_failed", job_id="job"))
        self.assertIsNone(receipt)
        self.assertIn("import/abc/mattermost-import.zip", files)
        self.assertIn("native-client/12.1.1/linux/mmctl", files)
        self.assertEqual(saved["status"], "failed")


if __name__ == "__main__":
    unittest.main()
