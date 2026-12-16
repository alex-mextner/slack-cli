"""Offline conversion rejects plans that need live membership reconciliation."""
import json
import unittest
import zipfile

import test_cli
from slack_cli.direct import convert
from slack_cli.migration_common import MigrationError


class OfflineBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_cli.TestCLI("test_convert")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def group(self, size):
        fixture = self.fixture
        users = ["UOWNER01", "UMEMBER1"] + ["UEXTRA" + str(i) for i in range(size - 2)]
        fixture.c[0].update(type="Group Direct Message", members=users)
        fixture.plan["users"].update({uid: "person" + str(i) for i, uid in enumerate(users[2:])})
        fixture.map.write_text(json.dumps(fixture.plan))
        fixture.write()

    def test_nine_member_offline_group_requires_live_operator_path(self):
        self.group(9)
        fixture = self.fixture
        with self.assertRaisesRegex(MigrationError, "offline_group_requires_server") as raised:
            convert(fixture.source, fixture.map, fixture.output)
        self.assertIn("server-import", str(raised.exception))
        self.assertFalse(fixture.output.exists())

    def test_eight_member_offline_group_stays_native_group_with_all_members(self):
        self.group(8)
        fixture = self.fixture
        convert(fixture.source, fixture.map, fixture.output)
        with zipfile.ZipFile(fixture.output) as archive:
            rows = [json.loads(row) for row in archive.read("import.jsonl").splitlines()]
        group = next(row["direct_channel"] for row in rows if row["type"] == "direct_channel")
        self.assertEqual(len(set(group["members"])), 8)
        self.assertFalse(any(row["type"] in ("user", "channel", "team") for row in rows))

    def test_malformed_mapping_rows_fail_before_output(self):
        fixture = self.fixture
        for row in (None, 1, [], {"username": []}):
            with self.subTest(row=row):
                fixture.plan["users"]["UMEMBER1"] = row
                fixture.map.write_text(json.dumps(fixture.plan))
                with self.assertRaises(MigrationError):
                    convert(fixture.source, fixture.map, fixture.output)
                self.assertFalse(fixture.output.exists())


if __name__ == "__main__":
    unittest.main()
