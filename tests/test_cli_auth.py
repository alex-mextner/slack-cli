"""The ordinary command-line path always uses the browser/profile integration."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from slack_cli.cli import main, parser


class FriendlyCLI(unittest.TestCase):
    def test_no_arguments_open_wizard(self):
        with patch("slack_cli.wizard.serve",return_value=0) as serve:
            with contextlib.redirect_stderr(io.StringIO()):
                result=main([])
        self.assertEqual(result,0)
        serve.assert_called_once()

    def test_manifest_is_the_public_pkce_application(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["manifest"]),0)
        result=json.loads(out.getvalue())
        self.assertTrue(result["oauth_config"]["pkce_enabled"])
        self.assertIn("http://localhost:53682/oauth/slack/callback",result["oauth_config"]["redirect_urls"])

    def test_export_defaults_are_personal_and_browser_authenticated(self):
        with tempfile.TemporaryDirectory() as folder:
            credential={"user_id":"UOWNER01","workspace_id":"TEXAMPLE1","access_token":"synthetic"}
            with patch("slack_cli.auth.ensure",return_value=credential) as ensure, patch(
                    "slack_cli.exporter.export",return_value={"export_state":"complete","messages":2}) as export:
                with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                    result=main(["export","--workspace","TEXAMPLE1","--output",str(Path(folder)/"source.zip")])
            self.assertEqual(result,0)
            ensure.assert_called_once()
            self.assertEqual(export.call_args.args[1],"dm")
            self.assertTrue(callable(export.call_args.kwargs["token"]))

    def test_server_import_requires_explicit_execution_flag(self):
        parsed=parser().parse_args(["server-import","synthetic.zip"])
        self.assertFalse(parsed.execute)
        parsed=parser().parse_args(["server-import","synthetic.zip","--execute"])
        self.assertTrue(parsed.execute)

if __name__=="__main__":
    unittest.main()
