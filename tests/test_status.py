"""Run: python -m unittest discover tests

Notes for the emailer dashboard: an empty hot feed leaves an error, while a
feed with only already-sent posts stays quiet ("no new memes").
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_settings import load  # noqa: E402

emailer = load()


class StatusNotes(unittest.TestCase):
    def generate(self, pages, sent_ids):
        cwd = os.getcwd()
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                with mock.patch.object(emailer, "fetch_hot_pages", return_value=iter(pages)), \
                        mock.patch.object(emailer, "load_sent_ids", return_value=sent_ids), \
                        contextlib.redirect_stdout(out):
                    emailer.cmd_generate()
                with open(emailer.LATEST_FILE) as f:
                    latest = json.load(f)
            finally:
                os.chdir(cwd)
        return out.getvalue(), latest

    def test_empty_feed_is_an_error(self):
        out, latest = self.generate([], set())
        self.assertIn("::error title=bot-status::9GAG trả về 0 bài", out)
        self.assertEqual(latest["status"], "9GAG feed returned 0 posts")

    def test_nothing_new_is_quiet(self):
        out, latest = self.generate([[{"id": "a1"}]], {"a1"})
        self.assertNotIn("bot-status", out)
        self.assertEqual(latest["status"], "no new memes")


if __name__ == "__main__":
    unittest.main()
