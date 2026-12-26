"""首次配置和本地自检只使用临时用户目录与本地工具。"""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "vdl.py"


class SetupCLI(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="vdl-setup-")
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.config = self.home / "settings" / "config.json"
        self.env = {"HOME": str(self.home), "VDL_CONFIG": str(self.config), "PATH": str(self.home)}
        self.ffmpeg = self.home / "ffmpeg"
        self.tool("ffmpeg version fixture")

    def tool(self, banner, status=0):
        self.ffmpeg.write_text(
            f'#!/bin/sh\n[ "$1" = "-version" ] || exit 3\necho "{banner}"\nexit {status}\n')
        self.ffmpeg.chmod(0o755)

    def cli(self, *args, expected=0):
        # 禁用 site-packages，配合隔离的 PATH 验证缺少可选依赖也能自检。
        result = subprocess.run(
            [sys.executable, "-BS", SCRIPT, *args], cwd=self.home, env=self.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_doctor_defaults_without_creating_files_or_optional_tools(self):
        self.env["VDL_CONFIG"] = "settings/config.json"
        version = self.cli("--version").stdout.strip()
        out = self.cli("--doctor").stdout
        for value in (version, str(SCRIPT), sys.executable, str(self.config),
                      str(self.home / "Downloads"), "内置", "ffmpeg", "ffprobe", "yt-dlp", "Playwright"):
            self.assertIn(value, out)
        self.assertRegex(out, r"并发.*\b16\b")
        self.assertRegex(out, r"清晰度.*best.*内置")
        self.assertRegex(out, r"校验.*full.*内置")
        self.assertEqual(list(self.home.iterdir()), [self.ffmpeg])

    def test_doctor_effective_directory_and_concurrency_sources(self):
        self.config.parent.mkdir()
        self.config.write_text(json.dumps({"download_dir": "~/My videos", "concurrency": 7,
                                           "quality": "720p", "verify": "quick"}))
        out = self.cli("--doctor").stdout
        self.assertIn(str(self.home / "My videos"), out)
        self.assertRegex(out, r"目录.*配置文件")
        self.assertRegex(out, r"清晰度.*720p.*配置文件")
        self.assertRegex(out, r"校验.*quick.*配置文件")
        self.env["VDL_DOWNLOAD_DIR"] = str(self.home / "override")
        out = self.cli("--doctor").stdout
        self.assertIn(self.env["VDL_DOWNLOAD_DIR"], out)
        self.assertRegex(out, r"目录.*VDL_DOWNLOAD_DIR")
        self.assertRegex(out, r"并发.*\b7\b.*配置文件")
        self.assertFalse((self.home / "override").exists())

    def test_doctor_invalid_config_never_echoes_content(self):
        self.config.parent.mkdir()
        for contents in ('{"private-marker":', '{"concurrency":"private-marker"}'):
            with self.subTest(contents=contents):
                self.config.write_text(contents)
                result = self.cli("--doctor", expected=1)
                self.assertNotIn("private-marker", result.stdout + result.stderr)
                self.assertEqual(self.config.read_text(), contents)

    def test_doctor_requires_working_ffmpeg(self):
        self.ffmpeg.unlink()
        self.cli("--doctor", expected=1)
        self.tool("unrelated program")
        self.cli("--doctor", expected=1)
        self.tool("ffmpeg version fixture", status=1)
        self.cli("--doctor", expected=1)

    def test_doctor_distinguishes_unusable_paths_from_missing_config(self):
        self.config.parent.write_bytes(b"existing file")
        self.cli("--doctor", expected=1)
        self.cli("--init-config", expected=1)
        self.assertEqual(self.config.parent.read_bytes(), b"existing file")
        self.config.parent.unlink()
        self.env["VDL_DOWNLOAD_DIR"] = str(self.ffmpeg)
        self.cli("--doctor", expected=1)

    def test_init_creates_template_once_and_preserves_edits(self):
        self.env["VDL_DOWNLOAD_DIR"] = str(self.home / "override")
        self.cli("--init-config")
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8")),
                         {"download_dir": "~/Downloads", "concurrency": 16,
                          "quality": "best", "verify": "full"})
        self.config.write_text('{"concurrency": 3}')
        self.cli("--init-config", expected=1)
        self.assertEqual(self.config.read_text(), '{"concurrency": 3}')

    def test_setup_commands_must_stand_alone(self):
        for args in (("--doctor", "--init-config"), ("--doctor", "http://127.0.0.1/"),
                     ("--init-config", "-a", "-"), ("--doctor", "--session-status"),
                     ("--init-config", "--yes")):
            with self.subTest(args=args):
                self.cli(*args, expected=2)
                self.assertFalse(self.config.parent.exists())


if __name__ == "__main__":
    unittest.main()
