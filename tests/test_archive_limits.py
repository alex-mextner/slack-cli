"""An archive too large to plan in memory is refused before its messages are read."""
import tracemalloc
import unittest
from unittest.mock import patch

from slack_cli import archive_input
from slack_cli.migration_common import MigrationError
import test_importer


class ArchiveLimits(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def test_too_many_messages_are_refused_from_the_manifest_alone(self):
        self.fixture.manifest["message_count"] = archive_input.MESSAGE_COUNT_LIMIT + 1
        self.fixture.write()
        with patch.object(archive_input.Archive, "_messages", side_effect=AssertionError("messages were read")), \
             self.assertRaises(MigrationError) as raised:
            archive_input.Archive(self.fixture.source).__enter__()
        self.assertEqual(raised.exception.code, "archive_messages_too_large")
        self.assertEqual(raised.exception.details["limit"], archive_input.MESSAGE_COUNT_LIMIT)
        self.assertIn("--channel", str(raised.exception))

    def test_reading_messages_stays_within_the_documented_memory_for_each_byte(self):
        self.fixture.conversations.append({"id": "CBIG001", "type": "Public Channel", "name": "big", "members": ["UONE"]})
        text = "A sentence of an ordinary message that says something useful. " * 5
        for number in range(5000):
            ts = f"1700{number:06d}.000001"
            self.fixture.messages.append({"channel_id": "CBIG001", "ts": ts, "user_id": "UONE", "text": text, "files": [],
                                          "reactions": [], "slack_raw": {"type": "message", "ts": ts, "text": text}})
        self.fixture.manifest["message_count"] = len(self.fixture.messages)
        self.fixture.write()
        size = sum(len(row["text"]) * 2 + 200 for row in self.fixture.messages)
        self.fixture.messages.clear()
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        with archive_input.Archive(self.fixture.source) as source:
            self.assertGreater(len(source.messages), 5000 - 1)
            peak = tracemalloc.get_traced_memory()[1]
        self.assertLess(peak, size * 5.5)


if __name__ == "__main__":
    unittest.main()
