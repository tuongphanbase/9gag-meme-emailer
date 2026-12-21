"""Run: python -m unittest discover tests

The bot's feed reader, run against a saved copy of the real 9gag hot feed
(tests/fixtures/sources/). See tests/source_samples.py.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import source_samples  # noqa: E402
from test_settings import load  # noqa: E402

emailer = load()


def hot_feed(m):
    return list(m.fetch_hot_pages(max_pages=3))


# Name -> what to fetch. tools/capture_sources.py runs these live.
CHECKS = {"9gag hot feed": hot_feed}


class SavedSources(source_samples.SampleTestCase):
    module = emailer
    checks = CHECKS

    def test_hot_feed(self):
        pages = self.run_check("9gag hot feed")
        posts = [p for page in pages for p in page]
        self.assertGreaterEqual(len(posts), 10, "the hot feed gave almost no posts")
        for post in posts:
            self.assertTrue(post.get("id"), post)
            self.assertIn("type", post)
            self.assertIsInstance(post.get("images"), dict)
        kinds = [emailer.classify_post(p) for p in posts]
        photos = [p for p, k in zip(posts, kinds) if k == "photo"]
        self.assertGreaterEqual(len(photos), 3, "no photo posts recognised")
        for post in photos:
            images = post["images"]
            thumb = (images.get("image700") or images.get("image460") or {}).get("url")
            self.assertTrue(thumb and thumb.startswith("https://"), post["id"])
            self.assertIsInstance(post.get("upVoteCount", 0), int)
        titled = [p for p in posts if emailer.clean_title(p.get("title")) != "Untitled meme"]
        self.assertGreater(len(titled), len(posts) // 2, "most posts lost their titles")
        for post, kind in zip(posts, kinds):
            if kind in ("video", "gif"):
                self.assertTrue(post["images"]["image460sv"]["url"].startswith("https://"))


if __name__ == "__main__":
    import unittest
    unittest.main()
