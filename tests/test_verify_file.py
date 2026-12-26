"""用临时媒体文件验证本地复验，不依赖用户配置和下载服务。"""

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FFMPEG = shutil.which("ffmpeg") or next(
    ROOT.glob(".venv/lib/python*/site-packages/static_ffmpeg/bin/*/ffmpeg"), None
)
FFPROBE = shutil.which("ffprobe") or next(
    ROOT.glob(".venv/lib/python*/site-packages/static_ffmpeg/bin/*/ffprobe"), None
)


@unittest.skipUnless(FFMPEG and FFPROBE, "需要 ffmpeg 和 ffprobe 生成并复验本地素材")
class VerifyFileCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix="vdl-verify-")
        cls.addClassCleanup(scratch.cleanup)
        cls.home = Path(scratch.name).resolve()
        cls.video = cls.home / "课程 01.mp4"
        cls.config = cls.home / "config.json"
        cls.config.write_bytes(b"{invalid")
        cls.env = {"HOME": str(cls.home), "TMPDIR": str(cls.home), "PATH": str(cls.home),
                   "VDL_CONFIG": str(cls.config)}
        subprocess.run([
            FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24",
            "-t", "3", "-c:v", "libx264", "-threads", "1", "-movflags", "+faststart", cls.video,
        ], cwd=cls.home, env=cls.env, check=True, timeout=15)
        cls.cut = cls.home / "cut.mp4"
        data = cls.video.read_bytes()
        cls.cut.write_bytes(data[:len(data) // 2])
        cls.empty = cls.home / "empty.mp4"
        cls.empty.touch()

    def cli(self, *args, expected=0, tools=True):
        def snapshot():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.home.iterdir()}

        before = snapshot()
        options = ["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE] if tools else []
        result = subprocess.run(
            [sys.executable, "-B", ROOT / "vdl.py", *args, *options], cwd=self.home, env=self.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
        )
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, expected, out)
        self.assertEqual(snapshot(), before)
        self.assertNotIn("配置文件", out)
        return out

    def test_healthy_quick_full_and_deep(self):
        pillow = importlib.util.find_spec("PIL") is not None
        for level, marker in (("quick", "quick"), ("full", "全量解码"), ("deep", "首帧" if pillow else "Pillow")):
            with self.subTest(level=level):
                out = self.cli("--verify-file", self.video, "--verify", level,
                               expected=1 if level == "deep" and not pillow else 0)
                self.assertIn(self.video.name, out)
                self.assertIn(marker, out)
                self.assertIn("分片", out)
                self.assertIn("轨道", out)

    def test_verification_does_not_open_config(self):
        # 即使入口静默忽略损坏配置，也要能发现它曾读取该文件。
        script = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
import vdl

def check(event, args):
    if event == "open" and str(args[0]) == os.environ["VDL_CONFIG"]:
        raise AssertionError("unexpected config access")

sys.addaudithook(check)
sys.exit(vdl.main())
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", script, ROOT, "--verify-file", self.video,
             "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE],
            cwd=self.home, env=self.env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_truncated_video_passes_probe_but_fails_default_decode(self):
        self.cli("--verify-file", self.cut, "--verify", "quick")
        out = self.cli("--verify-file", self.cut, expected=2)
        self.assertIn("mdat", out)
        self.assertIn("解码完整性", out)

    def video_packets(self):
        return json.loads(subprocess.check_output([
            FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pos",
            "-of", "json", self.video,
        ], env=self.env, timeout=15))["packets"]

    def test_extensionless_media_uses_detected_format_without_ffprobe(self):
        media = self.home / "media"
        data = self.video.read_bytes()
        media.write_bytes(data)
        self.cli("--verify-file", media, "--ffmpeg", FFMPEG, tools=False)
        media.write_bytes(data[:int(self.video_packets()[-1]["pos"])])
        out = self.cli("--verify-file", media, "--ffmpeg", FFMPEG, tools=False, expected=2)
        self.assertIn("mdat", out)

    def test_packet_boundary_and_same_size_damage_need_different_checks(self):
        packets = self.video_packets()
        data = self.video.read_bytes()
        boundary = self.home / "last.mp4"
        boundary.write_bytes(data[:int(packets[-1]["pos"])])
        damaged = self.home / "damaged.mp4"
        mid = int(packets[len(packets) // 2]["pos"])
        damaged.write_bytes(data[:mid] + b"\xff" * 4 + data[mid + 4:])
        out = self.cli("--verify-file", boundary, damaged, expected=2)
        self.assertIn("2 失败", out)
        self.assertEqual(out.count("mdat"), 1)

    def test_missing_file_and_missing_tools(self):
        self.cli("--verify-file", "missing.mp4", expected=1)
        out = self.cli("--verify-file", self.video, tools=False, expected=1)
        self.assertIn("ffmpeg", out.lower())

    def test_mixed_files_continue_and_keep_highest_exit_code(self):
        out = self.cli("--verify-file", self.empty, "missing.mp4", self.video, expected=2)
        for name in (self.empty.name, "missing.mp4", self.video.name, "全量解码"):
            self.assertIn(name, out)
        self.assertRegex(out, r"3\s*个文件.*1\s*通过.*1\s*未完成.*1\s*失败")

    def test_conflicting_arguments(self):
        for options in (("http://127.0.0.1/",), ("-a", "-"), ("--no-verify",), ("-o", "out.mp4"),
                        ("--info",), ("--session-status",)):
            with self.subTest(options=options):
                out = self.cli(*options, "--verify-file", self.video, expected=2)
                self.assertIn("--verify-file", out)
                self.assertNotIn("unrecognized arguments", out)
        out = self.cli("--verify-file", "http://127.0.0.1/private-marker", expected=2)
        self.assertNotIn("private-marker", out)


if __name__ == "__main__":
    unittest.main()
