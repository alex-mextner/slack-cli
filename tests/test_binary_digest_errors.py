"""A destination that refuses to serve a file is reported as a migration error, not a raw HTTP one."""
from unittest.mock import Mock
from urllib.error import HTTPError
import unittest

from slack_cli.migration_common import MigrationError
from slack_cli.mm_api import Mattermost


class DownloadFailures(unittest.TestCase):
    def test_a_refused_download_names_the_status(self):
        client = Mattermost("http://127.0.0.1:8065", "synthetic")
        client.opener = Mock(open=Mock(side_effect=HTTPError("http://127.0.0.1:8065", 404, "Not Found", {}, None)))
        with self.assertRaises(MigrationError) as caught:
            client.binary_digest("/files/abc", 10)
        self.assertEqual((caught.exception.code, caught.exception.details["status"]), ("attachment_download_failed", 404))


if __name__ == "__main__":
    unittest.main()
