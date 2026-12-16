"""Public deployment defaults never carry credentials or override local choices."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from slack_cli.auth_discovery import discover, load_public_defaults, validate_public_settings
from slack_cli.auth_http import AuthError


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="slack-cli-discovery-test-")
        self.root=Path(self.tmp.name)/"profile"
        self.settings={"schema_version":1,"mattermost":{
            "client_id":"abcdefghijklmnopqrstuv0123","origin":"https://chat.glide.vc"}}

    def tearDown(self):
        self.tmp.cleanup()

    def test_partial_public_configuration_is_valid_before_slack_registration(self):
        data=validate_public_settings(self.settings)
        self.assertEqual(data["mattermost"]["client_id"],self.settings["mattermost"]["client_id"])
        self.assertNotIn("slack",data)

    def test_client_secret_in_deployment_document_is_rejected(self):
        self.settings["mattermost"]["client_secret"]="synthetic-forbidden"
        with self.assertRaises(AuthError):validate_public_settings(self.settings)

    def test_different_destination_origin_cannot_supply_glide_defaults(self):
        self.settings["mattermost"]["origin"]="https://other.example.invalid"
        with self.assertRaises(AuthError):validate_public_settings(self.settings)

    def test_success_is_cached_and_uses_no_provider_credentials(self):
        calls=[]
        def fetch(url,**kwargs):
            calls.append((url,kwargs))
            return self.settings
        result=discover(root=self.root,fetch=fetch)
        self.assertEqual(result["status"],"updated")
        self.assertEqual(load_public_defaults(self.root)["mattermost"]["client_id"],
                         self.settings["mattermost"]["client_id"])
        self.assertNotIn("token",calls[0][1])
        self.assertEqual(calls[0][1]["max_bytes"],32768)
        self.assertEqual(discover(root=self.root,fetch=fetch)["status"],"cached")
        self.assertEqual(len(calls),1)

    def test_failed_refresh_keeps_previous_public_defaults(self):
        discover(root=self.root,fetch=lambda *a,**kw:self.settings)
        def offline(*args,**kwargs):raise AuthError("offline")
        result=discover(root=self.root,force=True,fetch=offline)
        self.assertEqual(result["status"],"unavailable")
        self.assertEqual(load_public_defaults(self.root)["mattermost"]["client_id"],
                         self.settings["mattermost"]["client_id"])

if __name__=="__main__":
    unittest.main()
