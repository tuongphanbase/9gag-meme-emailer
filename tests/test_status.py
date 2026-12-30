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


class Digest(unittest.TestCase):
    def run_digest(self, meta):
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                os.makedirs(emailer.EMAIL_DIR)
                with open(os.path.join(emailer.EMAIL_DIR, "meta.json"), "w") as f:
                    json.dump(meta, f)
                with mock.patch.object(emailer.botkit, "mark_daily_done") as done, \
                        mock.patch.object(emailer, "save_sent_ids") as sent, \
                        contextlib.redirect_stdout(io.StringIO()):
                    emailer.cmd_digest()
                saved = emailer.botkit.load_json(emailer.botkit.DIGEST_FILE)
            finally:
                os.chdir(cwd)
        return saved, done.called, sent.called

    def test_memes_go_to_the_morning_summary(self):
        meme = {"id": "a1", "title": "T", "url": "https://9gag.com/gag/a1", "image": "https://raw/x.jpg", "meta": "9 upvotes"}
        saved, done, sent = self.run_digest({"total": 1, "ids": ["a1"], "memes": [meme]})
        self.assertEqual(saved["items"], [meme])
        self.assertTrue(done and sent)

    def test_failed_feed_saves_nothing(self):
        saved, done, sent = self.run_digest({"total": 0})
        self.assertIsNone(saved)
        self.assertFalse(done or sent)
        saved, done, _ = self.run_digest({"total": 0, "status": "no new memes"})
        self.assertEqual(saved["items"], [])
        self.assertTrue(done)


if __name__ == "__main__":
    unittest.main()
