#!/usr/bin/env python3
"""会话快照与登录墙判定回归（不联网、不启动浏览器）。

跑法：  .venv/bin/python tests/test_session.py
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import vdl  # noqa: E402
from vdl_core import engine, task  # noqa: E402


class FakePage:
    """替身页面：只实现 page_is_login_wall 用到的两个 evaluate 表达式。"""

    def __init__(self, media_count: int, text: str):
        self.media_count = media_count
        self.text = text

    def evaluate(self, script: str):
        if "querySelectorAll('video,audio,source')" in script:
            return self.media_count
        if "document.body" in script:
            return self.text
        raise AssertionError(f"未预期的脚本: {script[:60]}")


class DomainTests(unittest.TestCase):
    def test_registrable_domain(self):
        self.assertEqual(vdl.session_domain("https://www.example.com/a"), "example.com")
        self.assertEqual(vdl.session_domain("https://example.com/a"), "example.com")
        self.assertEqual(vdl.session_domain("example.com"), "example.com")

    def test_second_level_tld(self):
        self.assertEqual(vdl.session_domain("https://v.example.co.uk/x"), "example.co.uk")

    def test_no_host(self):
        self.assertIsNone(vdl.session_domain(""))
        self.assertIsNone(vdl.session_domain("not a url"))


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vdl-sess-")
        self.old = os.environ.get("VDL_SESSION_DIR")
        os.environ["VDL_SESSION_DIR"] = self.tmp

    def tearDown(self):
        if self.old is None:
            os.environ.pop("VDL_SESSION_DIR", None)
        else:
            os.environ["VDL_SESSION_DIR"] = self.old
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cookies(self):
        return [
            {"name": "sid", "value": "abc", "domain": ".example.com", "path": "/",
             "secure": True, "httpOnly": True, "sameSite": "Lax"},
            {"name": "ga", "value": "1", "domain": "example.com", "path": "/",
             "secure": False, "httpOnly": False, "sameSite": "Lax"},
            {"name": "other", "value": "x", "domain": ".example.org", "path": "/"},
        ]

    def test_save_load_filters_domain(self):
        path = vdl.save_session("https://example.com/x", self._cookies(), "UA")
        self.assertTrue(os.path.isfile(path))
        data = vdl.load_session("https://www.example.com/y")
        self.assertIsNotNone(data)
        self.assertEqual(data["host"], "example.com")
        self.assertEqual(sorted(c["name"] for c in data["cookies"]), ["ga", "sid"])

    def test_file_is_private(self):
        path = vdl.save_session("https://example.com/x", self._cookies())
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_payload_shape(self):
        path = vdl.save_session("https://example.com/x", self._cookies(), "UA-1")
        with open(path, encoding="utf-8") as snapshot:
            payload = json.load(snapshot)
        self.assertEqual(payload["host"], "example.com")
        self.assertEqual(payload["user_agent"], "UA-1")
        self.assertIn("exported_at", payload)

    def test_clear(self):
        vdl.save_session("https://example.com/x", self._cookies())
        self.assertIsNotNone(vdl.clear_session("example.com"))
        self.assertIsNone(vdl.load_session("https://example.com/x"))
        self.assertIsNone(vdl.clear_session("example.com"))

    def test_no_cookies_raises(self):
        with self.assertRaises(vdl.VDLError):
            vdl.save_session("https://example.com/x", [])

    def test_cookie_header(self):
        session = {"cookies": [{"name": "a", "value": "1"}, {"name": "b", "value": "2"}]}
        self.assertEqual(vdl.session_cookie_header(session), "a=1; b=2")
        self.assertIsNone(vdl.session_cookie_header(None))

    def test_manual_login_cookies_filter_waf_and_expired(self):
        now = time.time()
        vdl.save_session("https://example.com/x", [
            {"name": "sid", "value": "x", "domain": ".example.com", "path": "/",
             "expires": now + 1000},
            {"name": "pref", "value": "y", "domain": "example.com", "path": "/"},
            {"name": "cf_clearance", "value": "old", "domain": ".example.com", "path": "/",
             "expires": now + 1000},
            {"name": "__cf_bm", "value": "old", "domain": ".example.com", "path": "/",
             "expires": now + 1000},
            {"name": "expired", "value": "old", "domain": ".example.com", "path": "/",
             "expires": now - 10},
        ], "UA")
        names = sorted(c["name"] for c in engine.manual_login_cookies("https://example.com/x", now=now))
        self.assertEqual(names, ["pref", "sid"])


class LoginWallTests(unittest.TestCase):
    def test_guest_page_is_wall(self):
        page = FakePage(0, "最新视频仅限登录用户观看，请登录或免费注册后观看。游客")
        self.assertTrue(vdl.page_is_login_wall(page))

    def test_english_wall(self):
        page = FakePage(0, "Please log in to watch this video")
        self.assertTrue(vdl.page_is_login_wall(page))

    def test_player_means_not_wall(self):
        page = FakePage(2, "最新视频仅限登录用户观看")  # 有播放器就不算墙
        self.assertFalse(vdl.page_is_login_wall(page))

    def test_plain_page_is_not_wall(self):
        page = FakePage(0, "这是一个普通列表页，没有任何播放器")
        self.assertFalse(vdl.page_is_login_wall(page))


class ExpiryTests(unittest.TestCase):
    def test_earliest_persistent(self):
        session = {"cookies": [
            {"name": "a", "expires": 2000.0},
            {"name": "b", "expires": 1000.0},
            {"name": "c"},  # 会话级，不参与
        ]}
        self.assertEqual(vdl.session_expiry(session), 1000.0)

    def test_no_expiry(self):
        self.assertIsNone(vdl.session_expiry({"cookies": [{"name": "c"}]}))
        self.assertIsNone(vdl.session_expiry(None))

    def test_format_expired(self):
        import time
        self.assertIn("已过期", vdl.format_expiry(time.time() - 60))

    def test_summary_lines(self):
        session = {"host": "example.com", "exported_at": "2026-11-28T16:00:00",
                   "cookies": [{"name": "a", "expires": 9999999999.0}, {"name": "b"}]}
        text = "\n".join(vdl.session_summary(session, "/tmp/x.json"))
        self.assertIn("example.com", text)
        self.assertIn("/tmp/x.json", text)
        self.assertIn("持久 1", text)
        self.assertIn("会话级 1", text)


class ShortCookieTests(unittest.TestCase):
    def _session(self, now):
        return {
            "host": "example.com",
            "exported_at_ts": now,
            "cookies": [
                {"name": "waf_short", "value": "x", "expires": now + 300},      # 5 分钟
                {"name": "sid", "value": "y", "expires": now + 100 * 86400},  # 100 天
            ],
        }

    def test_short_cookie_does_not_expire_session(self):
        import time
        now = time.time()
        session = self._session(now)
        self.assertAlmostEqual(vdl.session_expiry(session), now + 100 * 86400, delta=2)
        self.assertIn("waf_short", vdl.session_short_cookies(session))
        self.assertIsNotNone(vdl.active_session)  # 函数存在

    def test_all_short_has_no_known_expiry(self):
        import time
        now = time.time()
        session = {"exported_at_ts": now,
                   "cookies": [{"name": "a", "expires": now + 60},
                               {"name": "b", "expires": now + 120}]}
        self.assertIsNone(vdl.session_expiry(session))

    def test_summary_mentions_ignored(self):
        import time
        now = time.time()
        lines = vdl.session_summary(self._session(now), "/tmp/x.json")
        text = "\n".join(lines)
        self.assertIn("waf_short", text)
        self.assertIn("不参与到期判断", text)


class FakeProc:
    def __init__(self, returncode=None):
        self.returncode = returncode

    def poll(self):
        return self.returncode


class StubPage:
    def __init__(self, url="", closed=False):
        self.url = url
        self.closed = closed
        self.close_count = 0
        self.goto_count = 0
        self.route_error = None

    def is_closed(self):
        return self.closed

    def route(self, *args, **kwargs):
        if self.route_error is not None:
            raise self.route_error

    def goto(self, *args, **kwargs):
        self.goto_count += 1

    def content(self):
        return ""

    def close(self):
        self.close_count += 1


class StubContext:
    def __init__(self, pages=None, new_pages=None):
        self.pages = list(pages or [])
        self.new_pages = list(new_pages or [])
        self.new_page_count = 0
        self.close_count = 0

    def new_page(self):
        self.new_page_count += 1
        if self.new_pages:
            return self.new_pages.pop(0)
        return StubPage("about:blank")

    def close(self):
        self.close_count += 1


class StubBrowser:
    def __init__(self, contexts):
        self.contexts = contexts

    def new_context(self):
        return StubContext()


class StubPlaywright:
    def __init__(self, browser):
        self._browser = browser
        self.stop_count = 0

    @property
    def chromium(self):
        return self

    def connect_over_cdp(self, cdp):
        return self._browser

    def start(self):
        return self

    def stop(self):
        self.stop_count += 1


class ManualBrowserTests(unittest.TestCase):
    def test_free_local_port_is_valid(self):
        port = engine._free_local_port()
        self.assertIsInstance(port, int)
        self.assertTrue(0 < port < 65536)

    def test_devtools_ready_reports_early_exit(self):
        with self.assertRaises(vdl.VDLError) as ctx:
            engine._wait_devtools_ready("http://127.0.0.1:1", FakeProc(3), timeout=1)
        self.assertIn("退出码 3", str(ctx.exception))

    def _wait_with_pages(self, pages, probe, *, proc=None, **kwargs):
        original = engine._devtools_page_list
        engine._devtools_page_list = lambda cdp_url: list(pages)
        try:
            return engine._wait_for_manual_ready(
                "http://127.0.0.1:1", proc or FakeProc(),
                timeout=kwargs.pop("timeout", 1.0), interval=kwargs.pop("interval", 0.005),
                stable=kwargs.pop("stable", 0.0), probe=probe, **kwargs,
            )
        finally:
            engine._devtools_page_list = original

    def test_manual_wait_does_not_attach_cdp_before_title_clears(self):
        calls = []
        pages = [{"type": "page", "title": "Just a moment...", "url": "https://example.com/watch"}]
        with self.assertRaises(engine.ManualVerificationTimeout) as ctx:
            self._wait_with_pages(pages, lambda url: calls.append(url) or False, timeout=0.05)
        self.assertIn("超时", str(ctx.exception))
        self.assertEqual(calls, [])

    def test_manual_ready_after_title_and_probe_clear(self):
        calls = []
        pages = [{"type": "page", "title": "课程", "url": "https://example.com/watch"}]
        elapsed = self._wait_with_pages(pages, lambda url: calls.append(url) or False, timeout=1.0)
        self.assertGreaterEqual(len(calls), 1)
        self.assertLess(elapsed, 1.0)

    def test_manual_login_wall_keeps_waiting(self):
        prompts = []
        pages = [{"type": "page", "title": "课程", "url": "https://example.com/watch"}]
        with self.assertRaises(engine.ManualVerificationTimeout) as ctx:
            self._wait_with_pages(pages, lambda url: "login", on_wait=prompts.append, timeout=0.05)
        self.assertIn("超时", str(ctx.exception))
        self.assertEqual(prompts, ["login"])

    def test_manual_wait_notifies_only_on_change(self):
        reasons = iter(["login", "login", "verification", None, None])
        prompts = []
        pages = [{"type": "page", "title": "课程", "url": "https://example.com/watch"}]
        self._wait_with_pages(pages, lambda url: next(reasons), on_wait=prompts.append, timeout=6)
        self.assertEqual(prompts, ["login", "verification"])

    def test_manual_closed_window_errors(self):
        with self.assertRaises(engine.ManualWindowClosed) as ctx:
            self._wait_with_pages([], lambda url: False, proc=FakeProc(1), timeout=1)
        self.assertIn("窗口已关闭", str(ctx.exception))

    def test_manual_page_selection_requires_unambiguous_target(self):
        watch = StubPage("https://example.com/watch", closed=False)
        other = StubPage("https://example.com/other", closed=False)
        ctx = StubContext(pages=[other, watch])
        self.assertIs(vdl._select_manual_page(
            ctx, "https://example.com/watch", "https://example.com/watch"), watch)
        ambiguous = StubContext(pages=[StubPage("https://example.com/a"),
                                       StubPage("https://example.com/b")])
        self.assertIsNone(vdl._select_manual_page(ambiguous, "https://example.com/watch"))
        redirected = StubContext(pages=[StubPage("https://www.example.com/watch")])
        self.assertIs(vdl._select_manual_page(redirected, "https://example.com/watch"),
                      redirected.pages[0])

    def test_manual_session_keeps_trusted_target_url_when_other_page_exists(self):
        import playwright.sync_api as pw_api

        class FakeProc:
            returncode = None

            def __init__(self, *args, **kwargs):
                pass

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        class FakeSessionPage(StubPage):
            def title(self):
                return "Just a moment..."

            def evaluate(self, script):
                if "querySelectorAll('video,audio,source')" in script:
                    return 0
                return ""

        watch = FakeSessionPage("https://example.com/watch")
        ctx = StubContext(pages=[watch])
        ctx.add_cookies = lambda *a, **k: None
        browser = StubBrowser([ctx])
        browser.is_connected = lambda: True
        pw = StubPlaywright(browser)
        originals = {
            "sync_playwright": pw_api.sync_playwright,
            "_manual_chrome_binary": engine._manual_chrome_binary,
            "_free_local_port": engine._free_local_port,
            "_wait_devtools_ready": engine._wait_devtools_ready,
            "manual_login_cookies": engine.manual_login_cookies,
            "_wait_for_manual_ready": engine._wait_for_manual_ready,
            "_devtools_page_list": engine._devtools_page_list,
            "sleep": engine.time.sleep,
        }
        pw_api.sync_playwright = lambda: pw
        engine._manual_chrome_binary = lambda: "/fake/chrome"
        engine._free_local_port = lambda: 12345
        engine._wait_devtools_ready = lambda *a, **k: None
        engine.manual_login_cookies = lambda *a, **k: []
        engine._wait_for_manual_ready = lambda *a, **k: 1.0
        engine._devtools_page_list = lambda *a, **k: [
            {"type": "page", "url": "https://example.com/other"},
            {"type": "page", "url": "https://example.com/watch"},
        ]
        engine.time.sleep = lambda seconds: None
        original_popen = engine.subprocess.Popen
        engine.subprocess.Popen = FakeProc
        try:
            session = engine._ManualBrowserSession("https://example.com/watch", timeout=5)
            with session as cdp:
                self.assertEqual(cdp, "http://127.0.0.1:12345")
                self.assertEqual(session.page_url, "https://example.com/watch")
            # 验证结束后即使 /json/list 中另一页排在前面，仍选择原始目标页。
            ctx2 = StubContext(pages=[StubPage("https://example.com/other"),
                                      StubPage("https://example.com/watch")])
            self.assertEqual(vdl._select_manual_page(
                ctx2, session.page_url, session.page_url).url,
                "https://example.com/watch")
        finally:
            engine.subprocess.Popen = original_popen
            pw_api.sync_playwright = originals["sync_playwright"]
            engine._manual_chrome_binary = originals["_manual_chrome_binary"]
            engine._free_local_port = originals["_free_local_port"]
            engine._wait_devtools_ready = originals["_wait_devtools_ready"]
            engine.manual_login_cookies = originals["manual_login_cookies"]
            engine._wait_for_manual_ready = originals["_wait_for_manual_ready"]
            engine._devtools_page_list = originals["_devtools_page_list"]
            engine.time.sleep = originals["sleep"]

    def test_sniff_cleanup_attached_reused_and_own_page(self):
        import playwright.sync_api as pw_api

        original = pw_api.sync_playwright
        # 人工复用页面：异常退出时不能关闭 context 或借用页面。
        borrowed = StubPage("https://example.com/watch")
        borrowed.route_error = RuntimeError("stop-after-route")
        ctx = StubContext(pages=[borrowed])
        pw = StubPlaywright(StubBrowser([ctx]))
        pw_api.sync_playwright = lambda: pw
        try:
            with self.assertRaises(RuntimeError):
                vdl.browser_sniff_media("https://example.com/watch", vdl.build_parser().parse_args(
                    ["https://example.com/watch", "--yes"]),
                    cdp="http://127.0.0.1:1234", reuse_page=True)
        finally:
            pw_api.sync_playwright = original
        self.assertEqual((ctx.close_count, borrowed.close_count, pw.stop_count), (0, 0, 1))

        # 显式 CDP 自建页面：异常退出也要关闭自己的页面，不关闭 context。
        own = StubPage("https://example.com/watch")
        own.route_error = RuntimeError("stop-after-route")
        ctx = StubContext(pages=[], new_pages=[own])
        pw = StubPlaywright(StubBrowser([ctx]))
        pw_api.sync_playwright = lambda: pw
        try:
            with self.assertRaises(RuntimeError):
                vdl.browser_sniff_media("https://example.com/watch", vdl.build_parser().parse_args(
                    ["https://example.com/watch", "--yes"]),
                    cdp="http://127.0.0.1:1234")
        finally:
            pw_api.sync_playwright = original
        self.assertEqual((ctx.close_count, ctx.new_page_count, own.close_count, pw.stop_count),
                         (0, 1, 1, 1))

    def test_hls_reused_page_uses_fetch_for_missed_master(self):
        master = "https://cdn.example.com/master.m3u8"
        child = "https://cdn.example.com/720.m3u8"
        candidates = (vdl.VideoCandidate((master,)), vdl.VideoCandidate((child,)))
        unfiltered = vdl.filter_hls_renditions(candidates, {})
        self.assertEqual(len(unfiltered), 2)
        master_text = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\n720.m3u8\n"
        filtered = vdl.filter_hls_renditions(
            candidates, {}, fetch_text=lambda url: master_text if url == master else "#EXTM3U\n#EXTINF:1,\nseg.ts\n"
        )
        self.assertEqual([video.urls for video in filtered], [(master,)])

    def test_browser_client_reuses_manual_page_without_new_page_or_goto(self):
        import playwright.sync_api as pw_api

        original = pw_api.sync_playwright
        page = StubPage("https://example.com/watch")
        ctx = StubContext(pages=[page])
        ctx.add_init_script = lambda *a, **k: None
        pw = StubPlaywright(StubBrowser([ctx]))
        pw_api.sync_playwright = lambda: pw
        client = vdl.BrowserClient(
            page_url="https://example.com/watch", cdp="http://127.0.0.1:1234",
            reuse_page=True, reuse_target="https://example.com/watch",
        )
        client._ensure()
        client.close()
        self.assertEqual((ctx.new_page_count, page.goto_count, page.close_count, ctx.close_count),
                         (0, 0, 0, 0))
        self.assertGreaterEqual(pw.stop_count, 1)
        pw_api.sync_playwright = original


class ChallengeDetectionTests(unittest.TestCase):
    def _page(self, title, media_count):
        page = FakePage(media_count, "")
        page.title = lambda: title
        page.content = lambda: "<html>content</html>"
        return page

    def test_marker_title_with_player_is_not_challenge(self):
        self.assertFalse(vdl.page_in_challenge(self._page("Just a Moment — 第三讲", 1)))

    def test_marker_title_without_player_is_challenge(self):
        self.assertTrue(vdl.page_in_challenge(self._page("Just a Moment...", 0)))


class ManualCliTests(unittest.TestCase):
    def _run(self, *args):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
               "VDL_CONFIG": os.path.join(tempfile.gettempdir(), "vdl-missing-config.json")}
        return subprocess.run([os.path.join(ROOT, "vdl"), *args],
                              capture_output=True, text=True, timeout=20, env=env)

    def test_help_lists_browser_manual(self):
        result = self._run("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--browser-manual", result.stdout)

    def test_cli_forwards_browser_options_to_task(self):
        with patch.object(vdl, "run_url", side_effect=vdl.DownloadCancelled) as run:
            rc = vdl.main(["https://example.com/watch", "--info", "--browser-manual", "--no-login"])
        self.assertEqual(rc, 0)
        run.assert_called_once()
        request, options = run.call_args.args[:2]
        self.assertFalse(request.interactive)
        self.assertTrue(options.browser_manual)
        self.assertEqual(options.engine, "browser")
        self.assertTrue(options.no_login)
        self.assertTrue(options.info)

    def test_manual_conflicts_with_cdp(self):
        result = self._run("https://example.com/watch", "--browser-manual",
                           "--browser-cdp", "http://127.0.0.1:9222")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--browser-manual", result.stderr)

    def test_manual_rejects_native_engine(self):
        result = self._run("https://example.com/watch", "--browser-manual",
                           "--engine", "native")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--engine native/yt-dlp", result.stderr)


class AutoChallengeTests(unittest.TestCase):
    URL = "https://example.com/watch"

    def _args(self, *extra):
        args = vdl.build_parser().parse_args([self.URL, "--yes", *extra])
        args.tty = True
        args.interactive = False
        args.engine = "browser"
        return args

    def test_tty_auto_escalates_and_reuses_manual_session(self):
        manual = []

        class FakeManualSession:
            def __init__(self, url):
                self.url = url
                self.page_url = url
                self.closed = False
                manual.append(self)

            def __enter__(self):
                return "http://127.0.0.1:5999"

            def __exit__(self, *exc):
                self.closed = True
                return False

        calls = []

        def fake_sniff(url, args, timeout=45.0, *, cdp=None, profile=None, cookies=None,
                       challenge_timeout=30.0, reuse_page=False, reuse_target=None):
            calls.append((cdp, profile, reuse_page, challenge_timeout, reuse_target))
            if cdp is None:
                raise vdl.ChallengeRequiredError("Cloudflare 人机验证未在 30 秒内自动通过")
            raise vdl.OutputError("sentinel-after-retry")

        original_manual, original_sniff = task._ManualBrowserSession, task.browser_sniff_media
        task._ManualBrowserSession, task.browser_sniff_media = FakeManualSession, fake_sniff
        try:
            request = vdl.DownloadRequest(self.URL)
            with self.assertRaises(vdl.VDLError) as ctx:
                task._browser_path(self.URL, self._args(), None, None, request)
        finally:
            task._ManualBrowserSession, task.browser_sniff_media = original_manual, original_sniff
        self.assertEqual(calls, [
            (None, None, False, 8.0, None),
            ("http://127.0.0.1:5999", None, True, 30.0, self.URL),
        ])
        self.assertEqual(len(manual), 1)
        self.assertEqual(manual[0].url, self.URL)
        self.assertTrue(manual[0].closed)
        self.assertIn("sentinel-after-retry", str(ctx.exception))

    def test_non_tty_challenge_fails_without_opening_window(self):
        def fake_sniff(url, args, timeout=45.0, *, cdp=None, profile=None, cookies=None,
                       challenge_timeout=30.0, reuse_page=False, reuse_target=None):
            raise vdl.ChallengeRequiredError("Cloudflare 人机验证未在 30 秒内自动通过")

        original_sniff = task.browser_sniff_media
        task.browser_sniff_media = fake_sniff
        try:
            args = self._args()
            args.tty = False
            request = vdl.DownloadRequest(self.URL)
            with self.assertRaises(vdl.VDLError) as ctx:
                task._browser_path(self.URL, args, None, None, request)
        finally:
            task.browser_sniff_media = original_sniff
        self.assertIn("--browser-manual", str(ctx.exception))
        self.assertIn("不会自动打开浏览器窗口", str(ctx.exception))

    def test_explicit_cdp_challenge_does_not_open_another_window(self):
        def fake_sniff(url, args, timeout=45.0, *, cdp=None, profile=None, cookies=None,
                       challenge_timeout=30.0, reuse_page=False, reuse_target=None):
            raise vdl.ChallengeRequiredError("Cloudflare 人机验证未在 30 秒内自动通过")

        original_sniff = task.browser_sniff_media
        task.browser_sniff_media = fake_sniff
        try:
            args = self._args("--browser-cdp", "http://127.0.0.1:9222")
            request = vdl.DownloadRequest(self.URL)
            with self.assertRaises(vdl.VDLError) as ctx:
                task._browser_path(self.URL, args, None, None, request)
        finally:
            task.browser_sniff_media = original_sniff
        self.assertIn("已连接的 Chrome", str(ctx.exception))

    def test_manual_late_login_wall_does_not_persist_session(self):
        def fake_sniff(url, args, timeout=45.0, *, cdp=None, profile=None, cookies=None,
                       challenge_timeout=30.0, reuse_page=False, reuse_target=None):
            raise vdl.LoginRequiredError("页面要求登录：没有检测到播放器")

        def forbidden_login(*args, **kwargs):
            raise AssertionError("人工模式不应进入持久化登录流程")

        original_sniff, original_login = task.browser_sniff_media, task.run_browser_login
        task.browser_sniff_media, task.run_browser_login = fake_sniff, forbidden_login
        try:
            args = self._args("--browser-cdp", "http://127.0.0.1:5999")
            args.manual_browser_session = True
            request = vdl.DownloadRequest(self.URL)
            with self.assertRaises(vdl.VDLError) as ctx:
                task._browser_path(self.URL, args, None, None, request)
        finally:
            task.browser_sniff_media, task.run_browser_login = original_sniff, original_login
        self.assertIn("未修改会话快照", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
