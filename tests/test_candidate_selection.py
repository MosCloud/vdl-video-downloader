#!/usr/bin/env python3
"""播放页候选过滤与瞬时失败重试回归。"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import ssl
import sys
import threading
import unittest
from unittest import mock
import urllib.error


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import vdl  # noqa: E402
from vdl_core import discovery  # noqa: E402


class CandidateSelectionTests(unittest.TestCase):
    def test_ranges_keep_first_occurrence_and_existing_modes(self):
        self.assertEqual(vdl.parse_candidates("全选"), ())
        self.assertEqual(vdl.parse_candidates(" 2-2，2 "), 2)
        self.assertEqual(vdl.parse_candidates("3,1,3"), (3, 1))
        self.assertEqual(vdl.candidate_indexes(0, 2), (1, 2))
        selection = vdl.parse_candidates(" 4，1, 3 - 5, 2-4 ")
        self.assertEqual(vdl.candidate_indexes(selection, 5), (4, 1, 3, 5, 2))

    def test_invalid_ranges_are_rejected(self):
        for choice in ("0", "-1", "0-2", "3-2", "1-", "1--2", "1,,2", ""):
            with self.subTest(choice=choice), self.assertRaises(argparse.ArgumentTypeError):
                vdl.parse_candidates(choice)

    def test_range_checked_before_expansion(self):
        selection = vdl.parse_candidates("2,1-999999999")
        with self.assertRaisesRegex(vdl.SelectionError, "无法选择 #999999999"):
            vdl.candidate_indexes(selection, 3)


class CandidateExtractionTests(unittest.TestCase):
    def test_video_nodes_keep_page_order_and_group_alternative_sources(self):
        page = "https://example.com/archives/ID/"
        html = """<video><source src="/a.mp4?x=1&amp;y=2">
                  <source src="/a.webm"></video><video src="b.m3u8"></video>
                  <video src="/a.webm"></video><iframe src="/embed/second"></iframe>"""
        videos = discovery.extract_video_candidates(html, page)
        self.assertEqual([v.url for v in videos], [
            "https://example.com/a.mp4?x=1&y=2", page + "b.m3u8", "https://example.com/embed/second",
        ])
        self.assertEqual(videos[0].urls[1], "https://example.com/a.webm")

    def test_titles_follow_source_groups_and_exact_json_urls(self):
        page = "https://example.com/"
        html = """<video data-title="构图 / 基础" data-episode="5">
                  <source src="/v.mp4?item=1"><source src="/backup.webm"></video>
                  <video src="/v.mp4?item=2"></video><video src="/v.mp4?item=3"></video>
                  <script type="application/ld+json">[
                    {"@type":"VideoObject","name":"色彩","contentUrl":"/v.mp4?item=3","duration":"PT2M"},
                    {"@type":"VideoObject","name":"光线","contentUrl":"/v.mp4?item=2"}
                  ]</script>"""
        for observed in (None, [page + "v.mp4?item=2"]):
            videos = discovery.extract_video_candidates(html, page, observed=observed)
            self.assertEqual([v.title for v in videos], ["第5集 构图 _ 基础", "光线", "色彩"])
            self.assertEqual(videos[0].urls, (page + "v.mp4?item=1", page + "backup.webm"))
            self.assertIn("02:00", vdl.candidate_label(videos[2]))

    def test_conflicting_or_signed_labels_do_not_name_videos(self):
        html = """<video title="lesson 1" src="/one.mp4"></video>
                  <video title="lesson 2" src="/one.mp4"></video>
                  <video title="/v.mp4?token=private" src="/v.mp4?token=private"></video>"""
        videos = discovery.extract_video_candidates(html, "https://example.com/")
        self.assertEqual([v.title for v in videos], [None, None])
        self.assertEqual(vdl.candidate_label(videos[1]), "example.com/v.mp4")

    def test_script_links_do_not_split_a_video_source_group(self):
        page = "https://example.com/"
        html = """<script>var a="https://example.com/a.webm", b="https://example.com/a.mp4"</script>
            <video src="/b.mp4"></video><video><source src="/a.mp4"><source src="/a.webm"></video>"""
        videos = discovery.extract_video_candidates(html, page)
        self.assertEqual([v.urls for v in videos], [(page + "a.mp4", page + "a.webm"), (page + "b.mp4",)])

    def test_rendered_page_excludes_observed_ad_attributes_and_config(self):
        page = "https://example.com/"
        html = """<div class="ad-slot" data-video="/ad.mp4"></div>
            <script>var player_x={"ad":"/spot.mp4","url":"/unused.mp4"}</script>
            <video src="/body.mp4"></video>"""
        videos = discovery.extract_video_candidates(html, page, observed=[page + "ad.mp4", page + "spot.mp4"])
        self.assertEqual([v.url for v in videos], [page + "body.mp4"])

    def test_open_graph_video_survives_invalid_url_and_keeps_page_order(self):
        page = "https://example.com/"
        html = """<meta property="og:video" content="//[broken/a.mp4">
            <meta property="og:video" content="https://example.com/a.mp4">
            <meta property="og:video:url" content="/a.mp4"><video src="/b.mp4"></video>"""
        self.assertEqual(discovery.extract_stream_urls(html, page), [page + "a.mp4", page + "b.mp4"])

    def test_ad_and_preview_nodes_do_not_reappear_as_runtime_requests(self):
        page = "https://example.com/"
        html = """<div class="ad-slot"><video src="/intro.mp4"></video></div>
            <video src="/one.mp4"></video><video src="/two.mp4"></video>
            <div class="related"><video src="/card.mp4"></video></div>
            <i data-preview="/hover.mp4"></i><video src="https://ads.example.com/banner.mp4"></video>"""
        runtime = [page + path for path in ("intro.mp4", "two.mp4", "one.mp4", "card.mp4", "hover.mp4",
                                             "x_preview.mp4", "seg.ts", "seg.m4s")]
        for captured in (None, runtime):
            videos = discovery.extract_video_candidates(html, page, observed=captured)
            self.assertEqual([v.url for v in videos], [page + "one.mp4", page + "two.mp4"])

    def test_multiple_scripts_skip_next_episode_and_duplicate_streams(self):
        html = """<script>var player_aaaa={"url":"https://example.com/one.m3u8",
                  "url_next":"https://example.com/next.m3u8"}</script>
                  <script>var first="https://example.com/one.m3u8";
                  var second="https://example.com/two.m3u8";</script>"""
        self.assertEqual(vdl.extract_stream_urls(html, "https://example.com/"),
                         ["https://example.com/one.m3u8", "https://example.com/two.m3u8"])

    def test_inline_relative_playlists_match_video_nodes(self):
        page = "https://example.com/watch/"
        html = """<script>const sources = ["/one.m3u8", "./two.m3u8"]</script>
                  <video src="/one.m3u8"></video>"""
        self.assertEqual(vdl.extract_stream_urls(html, page), ["https://example.com/one.m3u8", page + "two.m3u8"])

    def test_extract_keeps_real_stream_and_skips_preview_and_non_media_suffixes(self):
        html = """<!doctype html><html><head>
          <meta property="og:image" content="https://www.example.com/videos_screenshots/course/lesson/preview.m3u8.jpg">
        </head><body>
          <video poster="https://www.example.com/videos_screenshots/course/lesson/preview.m3u8.jpg"></video>
          <script>var stream = 'https://media.example.com/course/lesson.m3u8?quality=high';</script>
          <a href="https://files.example.com/files/lesson.mp4.html">download page</a>
          <img data-preview="https://www.example.com/videos_screenshots/course/bonus/bonus_preview.mp4">
          <img data-preview="https://www.example.com/cards/sample.mp4">
          <source src="https://cdn.example.com/clip_preview.mp4">
        </body></html>"""
        urls = vdl.extract_stream_urls(html, "https://www.example.com/watch/lesson/")
        self.assertEqual(urls, ["https://media.example.com/course/lesson.m3u8?quality=high"])

    def test_preview_detection_only_marks_preview_assets(self):
        preview = "https://www.example.com/videos_screenshots/course/bonus/bonus_preview.mp4"
        self.assertTrue(discovery._is_preview_media(preview))
        self.assertTrue(discovery._is_preview_media("https://cdn.example.com/x/clip_preview.m3u8"))
        self.assertTrue(discovery._is_preview_media("https://cdn.example.com/x/preview.mp4"))
        self.assertFalse(discovery._is_preview_media("https://media.example.com/course/lesson.m3u8"))
        self.assertFalse(discovery._is_preview_media("https://media.example.com/guide/preview-guide.mp4"))

    def test_clean_stream_url_rejects_image_and_html_suffixes(self):
        self.assertIsNone(discovery._clean_stream_url("https://www.example.com/videos_screenshots/course/lesson/preview.m3u8.jpg"))
        self.assertIsNone(discovery._clean_stream_url("https://files.example.com/files/lesson.mp4.html"))
        self.assertEqual(
            discovery._clean_stream_url("https://media.example.com/course/lesson.m3u8?quality=high"),
            "https://media.example.com/course/lesson.m3u8?quality=high",
        )

    def test_ad_paths_are_filtered_without_matching_longer_words(self):
        page = "https://example.com/"
        html = ('<video src="/ads/intro.mp4"></video><iframe src="/advertisement/spot"></iframe>'
                '<video src="/adventure.mp4"></video><video src="/ad.mp4"></video>')
        self.assertEqual(vdl.extract_stream_urls(html, page), [page + "adventure.mp4"])


class PeekRetryTests(unittest.TestCase):
    def test_peek_retries_a_transient_tls_failure(self):
        client = vdl.HttpClient(retries=3)
        calls = 0

        class Response:
            def __init__(self, payload: bytes):
                self.payload = payload

            def read(self, size: int) -> bytes:
                chunk, self.payload = self.payload[:size], self.payload[size:]
                return chunk

            def close(self) -> None:
                pass

        def open_stream(url: str):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise urllib.error.URLError(ssl.SSLEOFError("UNEXPECTED_EOF_WHILE_READING"))
            return Response(b"#EXTM3U\n")

        client.open_stream = open_stream
        with mock.patch.object(vdl.time, "sleep"):
            payload = client.peek("https://media.example.com/course/lesson.m3u8")
        self.assertEqual(payload, b"#EXTM3U\n")
        self.assertEqual(calls, 2)


@contextmanager
def fixture_site(routes: dict[str, tuple[int, bytes]]):
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            status, payload = routes.get(self.path, (404, b"not found"))
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class PlanFallbackTests(unittest.TestCase):
    def test_unreachable_real_stream_never_requests_preview(self):
        preview_path = "/videos_screenshots/course/bonus/bonus_preview.mp4"
        ad_preview_path = "/cards/sample.mp4"
        poster_path = "/videos_screenshots/course/lesson/preview.m3u8.jpg"
        routes: dict[str, tuple[int, bytes]] = {}
        with fixture_site(routes) as (base, requests):
            page_path = "/watch/lesson/"
            page = f"""<!doctype html><html><body>
              <video poster="{base}{poster_path}"></video>
              <script>var stream = '{base}/real.m3u8';</script>
              <img data-preview="{base}{preview_path}">
              <img data-preview="{base}{ad_preview_path}">
            </body></html>""".encode()
            routes[page_path] = (200, page)
            routes[poster_path] = (200, b"jpg")
            routes["/real.m3u8"] = (404, b"gone")
            routes[preview_path] = (200, b"\x00\x00\x00\x18ftypmp42")
            routes[ad_preview_path] = (200, b"\x00\x00\x00\x18ftypmp42")
            client = vdl.HttpClient(retries=1)
            with self.assertRaises(vdl.UnsupportedError):
                vdl.build_plan(client, f"{base}{page_path}")
            self.assertIn("/real.m3u8", requests)
            self.assertNotIn(preview_path, requests)
            self.assertNotIn(ad_preview_path, requests)
            self.assertNotIn(poster_path, requests)


if __name__ == "__main__":
    unittest.main()
