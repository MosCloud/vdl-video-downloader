#!/usr/bin/env python3
"""会话快照与登录墙判定回归（不联网、不启动浏览器）。

跑法：  .venv/bin/python tests/test_session.py
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import vdl  # noqa: E402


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
        payload = json.load(open(path, encoding="utf-8"))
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
