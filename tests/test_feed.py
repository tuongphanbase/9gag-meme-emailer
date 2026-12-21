"""Run: python -m unittest discover tests

Feed titles are readable and never blank, and a failing feed request is
retried before the run gives up.
"""
import os
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_settings import load  # noqa: E402

emailer = load()


def response(status, payload=b'{"data": {"posts": []}}'):
    resp = requests.Response()
    resp.status_code = status
    resp._content = payload
    return resp


class Titles(unittest.TestCase):
    def test_unescapes_and_falls_back(self):
        self.assertEqual(emailer.clean_title("Tom &amp; Jerry&#039;s"), "Tom & Jerry's")
        self.assertEqual(emailer.clean_title("   "), "Untitled meme")
        self.assertEqual(emailer.clean_title(None), "Untitled meme")


class FeedRetry(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(emailer.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_retries_timeouts_and_server_errors(self):
        side = [requests.exceptions.Timeout("slow"), response(503), response(200)]
        with mock.patch.object(emailer.requests, "get", side_effect=side) as get:
            self.assertEqual(emailer.get_feed_page("https://example.invalid/").status_code, 200)
        self.assertEqual(get.call_count, 3)

    def test_client_error_is_not_retried(self):
        with mock.patch.object(emailer.requests, "get", return_value=response(403)) as get:
            with self.assertRaises(requests.exceptions.HTTPError):
                emailer.get_feed_page("https://example.invalid/")
        self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
