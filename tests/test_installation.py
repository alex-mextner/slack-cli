"""Installer failure boundaries and the one supported legacy command upgrade."""
import contextlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT=Path(__file__).resolve().parents[1]/"scripts/bootstrap_install.py"
SPEC=importlib.util.spec_from_file_location("bootstrap_install_under_test",SCRIPT)
INSTALL=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALL)


class InstallerBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="slack-cli-install-test-")
        self.root=Path(self.tmp.name)
        self.home=self.root/"home";self.home.mkdir()
        self.launcher=self.root/"application/bin/slack-cli"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("# managed fixture")
        self.target=self.home/".local/bin/slack-cli"
        self.target.parent.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def legacy_tool(self,name="glide-slack-cli"):
        environment=self.home/".local/share/uv/tools"/name
        entry=environment/"bin/slack-cli";entry.parent.mkdir(parents=True)
        entry.write_text("from slack_cli.cli import main\n")
        metadata=environment/"lib/python3.12/site-packages/glide_slack_cli-0.1.0.dist-info"
        metadata.mkdir(parents=True)
        (metadata/"METADATA").write_text("Metadata-Version: 2.3\nName: "+name+"\nVersion: 0.1.0\n")
        (metadata/"entry_points.txt").write_text("[console_scripts]\nslack-cli = slack_cli.cli:main\n")
        self.target.symlink_to(entry)
        return entry

    def test_verified_uv_tool_symlink_is_upgraded_without_removing_old_environment(self):
        old=self.legacy_tool()
        with patch.object(Path,"home",return_value=self.home),patch.dict(
                os.environ,{"UV_TOOL_DIR":str(self.home/".local/share/uv/tools")}):
            INSTALL.user_command(self.launcher)
        self.assertFalse(self.target.is_symlink())
        self.assertIn(INSTALL.MARKER,self.target.read_text())
        self.assertTrue(old.exists())

    def test_unrelated_symlink_is_preserved(self):
        old=self.legacy_tool("other-tool")
        with patch.object(Path,"home",return_value=self.home),patch.dict(
                os.environ,{"UV_TOOL_DIR":str(self.home/".local/share/uv/tools")}),contextlib.redirect_stdout(io.StringIO()):
            INSTALL.user_command(self.launcher)
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(self.target.resolve(),old)

    def test_unrelated_plain_command_is_preserved(self):
        self.target.write_text("existing unrelated command")
        with patch.object(Path,"home",return_value=self.home),contextlib.redirect_stdout(io.StringIO()):
            INSTALL.user_command(self.launcher)
        self.assertEqual(self.target.read_text(),"existing unrelated command")

    def test_invalid_current_preflight_leaves_previous_user_command_unchanged(self):
        old=self.legacy_tool()
        app=self.root/"application"
        (app/"current").mkdir()
        bundle=self.root/"bundle";bundle.mkdir()
        (bundle/"release.json").write_text(json.dumps({"version":"0.2.0","pillow_version":"13.0.0",
            "python_version":".".join(map(str,sys.version_info[:3])),"wheel_sha256":"0"*64}))
        environment=app/"versions"/"verified";environment.mkdir(parents=True)
        previous=self.launcher.read_text()
        versions=lambda name:"0.2.0" if name=="glide-slack-cli" else "13.0.0"
        with patch.object(INSTALL,"verify_bundle"),patch.object(INSTALL,"version",side_effect=versions),patch.object(
                Path,"home",return_value=self.home),patch.dict(os.environ,{"UV_TOOL_DIR":str(self.home/".local/share/uv/tools")}):
            with self.assertRaises(ValueError):INSTALL.finish(bundle,app,environment,True)
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(self.target.resolve(),old)
        self.assertEqual(self.launcher.read_text(),previous)

    def test_pending_switch_is_not_overwritten(self):
        app=self.root/"application"
        pending=app/(".current-"+str(os.getpid()))
        pending.write_text("preserve")
        with self.assertRaises(ValueError):INSTALL.validate_current(app)
        self.assertEqual(pending.read_text(),"preserve")

    def test_bundle_mutation_fails_checksum_before_installation(self):
        bundle=self.root/"bundle";bundle.mkdir()
        payload=bundle/"payload.whl";payload.write_bytes(b"verified")
        (bundle/"SHA256SUMS").write_text(INSTALL.digest(payload)+"  payload.whl\n")
        payload.write_bytes(b"changed")
        with self.assertRaises(ValueError):INSTALL.verify_bundle(bundle)

    def test_bundle_paths_cannot_escape_the_release_directory(self):
        bundle=self.root/"bundle";bundle.mkdir()
        (bundle/"SHA256SUMS").write_text("0"*64+"  ../outside\n")
        with self.assertRaises(ValueError):INSTALL.verify_bundle(bundle)

if __name__=="__main__":
    unittest.main()
