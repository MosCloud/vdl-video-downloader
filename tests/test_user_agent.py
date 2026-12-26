#!/usr/bin/env python3
"""浏览器 UA 派生逻辑回归（不联网、不启动浏览器）。

跑法：  .venv/bin/python tests/test_user_agent.py
"""

from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import vdl  # noqa: E402


class ChromeMajorTests(unittest.TestCase):
    def test_full_version(self):
        self.assertEqual(vdl.chrome_major("158.0.8127.89"), "158")

    def test_short_version(self):
        self.assertEqual(vdl.chrome_major("158.0.0.0"), "158")

    def test_whitespace_tolerated(self):
        self.assertEqual(vdl.chrome_major(" 158.0.8127.89\n"), "158")

    def test_invalid_inputs(self):
        for bad in (None, "", "   ", "chrome", "abc.1", "v158"):
            self.assertIsNone(vdl.chrome_major(bad), msg=repr(bad))


class ChromeUATests(unittest.TestCase):
    def test_ua_matches_real_chrome_shape(self):
        self.assertEqual(
            vdl.chrome_ua("158.0.8127.89"),
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
        )

    def test_ua_uses_major_only(self):
        # Chrome 的真实 UA 只带主版本号，补丁号留在 sec-ch-ua 里。
        self.assertIn("Chrome/158.0.0.0", vdl.chrome_ua("158.0.8127.89"))
        self.assertNotIn("8127", vdl.chrome_ua("158.0.8127.89"))

    def test_ua_rejects_invalid(self):
        for bad in (None, "", "chrome", "abc.1"):
            self.assertIsNone(vdl.chrome_ua(bad), msg=repr(bad))

    def test_no_legacy_version_in_output(self):
        self.assertNotIn("124", vdl.chrome_ua("158.0.8127.89"))


class DetectTests(unittest.TestCase):
    def test_detect_returns_version_or_none(self):
        version = vdl.detect_chrome_version()
        self.assertTrue(version is None or vdl.chrome_major(version), msg=repr(version))

    def test_detect_is_cached(self):
        first = vdl.detect_chrome_version()
        second = vdl.detect_chrome_version()
        self.assertEqual(first, second)


class ChallengeTitleTests(unittest.TestCase):
    def test_english_challenge_titles(self):
        for title in ("Just a moment...", "Attention Required! | Cloudflare",
                      "Checking your browser before accessing"):
            self.assertTrue(vdl.is_challenge_title(title), msg=title)

    def test_chinese_challenge_titles(self):
        for title in ("请稍候…", "正在验证您是否是真人"):
            self.assertTrue(vdl.is_challenge_title(title), msg=title)

    def test_real_page_titles(self):
        for title in ("Example Site", "Loading https://example.com/watch", "", None):
            self.assertFalse(vdl.is_challenge_title(title), msg=repr(title))


if __name__ == "__main__":
    unittest.main(verbosity=2)
