"""The status an import reports when it has finished: a clean one only when nothing was left out."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from slack_cli import importer

CUT = {"count": 2, "post_limit": 16383, "omitted_characters": 1200, "messages": []}


class FinalStatus(unittest.TestCase):
    def finish(self, export_state="complete", **plan):
        receipt = {"missing_attachments": 0, "conflicts": [], **plan}
        session = SimpleNamespace(verify=lambda: {"messages": 3}, progress=None,
                                  source=SimpleNamespace(export_state=export_state))
        with tempfile.TemporaryDirectory() as directory:
            return importer._finish(session, receipt, {"job": None, "bundle": None}, Path(directory))

    def test_an_import_that_left_nothing_out_is_complete(self):
        self.assertEqual(self.finish()["status"], "complete")

    def test_whatever_was_left_out_makes_it_complete_with_exceptions(self):
        for label, extra in (("a missing attachment", {"missing_attachments": 1}),
                             ("a conflict", {"conflicts": [{"channel_id": "C1", "ts": "1.1"}]}),
                             ("a deferred update", {"deferred_updates": 1}),
                             ("a partial export", {"export_state": "complete_with_exceptions"}),
                             ("a message cut to the post limit", {"truncated_messages": CUT})):
            with self.subTest(label):
                receipt = self.finish(**extra)
                self.assertEqual(receipt["status"], "complete_with_exceptions")

    def test_the_cut_messages_stay_in_the_final_report(self):
        self.assertEqual(self.finish(truncated_messages=CUT)["truncated_messages"], CUT)


if __name__ == "__main__":
    unittest.main()
