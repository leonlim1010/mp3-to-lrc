import gzip
import io
import json
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

from bilibili_metadata import bilibili_video_id, fetch_bilibili_metadata, fetch_bilibili_cover


class BilibiliMetadataTests(unittest.TestCase):
    def test_cover_is_fetched_with_bilibili_referrer(self):
        response = io.BytesIO(b"\xff\xd8\xfftest-image")
        response.headers = Message()
        response.headers["Content-Type"] = "image/jpeg"
        with patch("bilibili_metadata.urllib.request.OpenerDirector.open", return_value=response) as request:
            cover = fetch_bilibili_cover("https://i0.hdslb.com/bfs/archive/cover.jpg")
        self.assertTrue(cover.startswith("data:image/jpeg;base64,/9j/"))
        self.assertEqual(request.call_args.args[0].get_header("Referer"), "https://www.bilibili.com/")

    def test_cover_rejects_untrusted_hosts_and_html(self):
        for url in ["https://localhost/bfs/cover.jpg", "https://i0.hdslb.com.evil.test/bfs/cover.jpg",
                    "https://i0.hdslb.com:8080/bfs/cover.jpg"]:
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                fetch_bilibili_cover(url)
        response = io.BytesIO(b"<html>Denied</html>")
        response.headers = Message()
        response.headers["Content-Type"] = "image/jpeg"
        with patch("bilibili_metadata.urllib.request.OpenerDirector.open", return_value=response):
            with self.assertRaisesRegex(ValueError, "supported cover image"):
                fetch_bilibili_cover("https://i0.hdslb.com/bfs/archive/cover.jpg")

    def test_cover_failure_preserves_metadata_and_returns_warning(self):
        state = {"videoData": {"title": "Title", "pic": "https://i0.hdslb.com/bfs/cover.jpg"}}
        response = io.BytesIO(("window.__INITIAL_STATE__=" + json.dumps(state)).encode())
        response.headers = {}
        with patch("bilibili_metadata.urllib.request.urlopen", return_value=response), \
                patch("bilibili_metadata.fetch_bilibili_cover", side_effect=ValueError("blocked")):
            tags = fetch_bilibili_metadata("BV1LVopBwEDD", include_cover=True)
        self.assertEqual(tags["title"], "Title")
        self.assertIn("cover_warning", tags)
        self.assertNotIn("cover_data", tags)

    def test_video_url_validation(self):
        self.assertEqual(bilibili_video_id(
            "https://www.bilibili.com/video/BV1LVopBwEDD/?spm_id_from=tracking"
        ), "BV1LVopBwEDD")
        self.assertEqual(bilibili_video_id("https://m.bilibili.com/video/av123"), "av123")
        self.assertIsNone(bilibili_video_id("https://bilibili.com.evil.test/video/BV1LVopBwEDD/"))
        self.assertIsNone(bilibili_video_id("https://www.youtube.com/watch?v=test"))

    def test_gzip_page_with_trailing_javascript(self):
        state = {"videoData": {"title": "中文 title }; text", "owner": {"name": "Uploader"},
                               "pic": "http://i0.hdslb.com/cover.jpg"}}
        page = "<script>window.__INITIAL_STATE__ = " + json.dumps(state) + ";(function(){})();</script>"
        response = io.BytesIO(gzip.compress(page.encode()))
        response.headers = {}
        with patch("bilibili_metadata.urllib.request.urlopen", return_value=response) as request:
            tags = fetch_bilibili_metadata("BV1LVopBwEDD")
        self.assertEqual(tags["title"], state["videoData"]["title"])
        self.assertEqual(tags["artist"], "Uploader")
        self.assertEqual(tags["thumbnail"], "https://i0.hdslb.com/cover.jpg")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.args[0].full_url,
                         "https://www.bilibili.com/video/BV1LVopBwEDD/")

    def test_blocked_page_has_actionable_error(self):
        error = urllib.error.HTTPError("https://www.bilibili.com/", 412, "blocked", {}, None)
        with patch("bilibili_metadata.urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(ValueError, "Bilibili blocked"):
                fetch_bilibili_metadata("BV1LVopBwEDD")

    def test_verification_page_is_not_returned_as_tags(self):
        response = io.BytesIO(b"<html>Please verify</html>")
        response.headers = {}
        with patch("bilibili_metadata.urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "did not provide video metadata"):
                fetch_bilibili_metadata("BV1LVopBwEDD")


if __name__ == "__main__":
    unittest.main()
