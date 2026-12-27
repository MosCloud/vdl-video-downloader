#!/usr/bin/env python3
"""本地 CLI 回归，覆盖下载、续传、校验和终端交互。"""

from __future__ import annotations

import errno
from functools import partial
import hashlib
import importlib.util
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import json
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET

try:
    import pty
except ImportError:
    pty = None


ROOT = Path(__file__).resolve().parents[1]
FFMPEG = shutil.which("ffmpeg") or next(
    ROOT.glob(".venv/lib/python*/site-packages/static_ffmpeg/bin/*/ffmpeg"), None
)


class MediaHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        route = urlsplit(self.path).path
        if (self.server.browser_only and route.endswith((".m3u8", ".ts", "/clip.mp4"))
                and not self.headers.get("Sec-Fetch-Mode")):
            self.send_error(403)
            return
        if self.server.expire_signed and self.path == "/index2.ts?token=old":
            fixture = self.server.site / "index.m3u8"
            fixture.write_text(fixture.read_text().replace("token=old", "token=new"))
            self.server.expire_signed = False
            self.send_error(410)
            return
        if (self.server.single_manifest_request and self.path == "/index.m3u8"
                and self.server.requests.count(self.path) > 1):
            self.send_error(410)
            return
        self.server.received_cookies.append((self.headers.get("Host"), self.path, self.headers.get("Cookie", "")))
        if self.path == "/jump":
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/index.m3u8")
            self.end_headers()
            return
        if self.path.startswith("/real.mp4?lesson=3&"):
            self.path = "/short.mp4"
        if self.path == "/clip.mp4":
            self.serve_direct()
            return
        if self.headers.get("Sec-Fetch-Mode"):
            self.server.browser_requests.append(self.path)
            if self.server.browser_master is not None and route == "/master.m3u8":
                payload = self.server.browser_master.encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
        elif route == self.server.reject_native_segment:
            self.send_error(400)
            return
        if route == "/index2.ts" and self.server.reject_segment:
            self.send_error(400)
            return
        if self.path == "/index2.ts" and self.server.slide_playlist:
            fixture = self.server.site / "index.m3u8"
            original = fixture.read_text()
            shutil.copyfile(self.server.site / "index2.ts", self.server.site / "new2.ts")
            fixture.write_text(original.replace("MEDIA-SEQUENCE:0", "MEDIA-SEQUENCE:1")
                               .replace("index2.ts", "new2.ts"))
            self.send_error(410)
            return
        super().do_GET()

    def end_headers(self):
        if self.server.segment_etags and urlsplit(self.path).path.endswith((".ts", ".m4s")):
            resource = Path(self.translate_path(self.path))
            if resource.is_file():
                digest = hashlib.sha256(resource.read_bytes()).hexdigest()
                self.send_header("ETag", f'"{digest}"')
        super().end_headers()

    def serve_direct(self):
        payload = self.server.direct_bytes
        range_header = self.headers.get("Range")
        self.server.ranges.append(range_header)
        status, body, content_range = 200, payload, None
        if range_header == "bytes=0-0":
            self.server.direct_probed = True
            status, body = 206, payload[:1]
            content_range = f"bytes 0-0/{len(payload)}"
        elif range_header and self.server.direct_mode == "416":
            status, body = 416, b""
            content_range = f"bytes */{len(payload)}"
        elif range_header and self.server.direct_mode != "ignore":
            start, last = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header).groups()
            start, end = int(start), int(last) if last else len(payload) - 1
            body = payload[start:end + 1]
            if self.server.direct_mode == "bad-range":
                start, end = 0, len(body) - 1
            status, content_range = 206, f"bytes {start}-{end}/{len(payload)}"
        self.send_response(status)
        if not range_header and self.server.direct_probed and self.server.direct_mode == "cut-chunk":
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("ETag", self.server.etag)
            self.end_headers()
            self.wfile.write(b"1000\r\n" + body[:1024])
            return
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", self.server.etag)
        if self.server.content_disposition:
            self.send_header("Content-Disposition", self.server.content_disposition)
        if content_range:
            self.send_header("Content-Range", content_range)
        self.end_headers()
        if not range_header and self.server.direct_probed and self.server.direct_mode == "cut":
            body = body[:280 * 1024]
        try:
            if not range_header and self.server.direct_probed and self.server.direct_mode == "stall":
                self.wfile.write(body[:self.server.stall_offset])
                self.server.direct_stalled.set()
                self.server.release_direct.wait(10)
                body = body[self.server.stall_offset:]
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):
        pass


class LocalMedia(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not FFMPEG:
            raise unittest.SkipTest("需要 ffmpeg 生成 HLS 测试素材")
        fixture = tempfile.TemporaryDirectory(prefix="vdl-hls-fixture-")
        cls.addClassCleanup(fixture.cleanup)
        cls.fixture = Path(fixture.name)
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-t", "6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-threads", "1", "-g", "48", "-sc_threshold", "0", "-c:a", "aac",
            "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
            cls.fixture / "index.m3u8",
        ], check=True, timeout=30)
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", cls.fixture / "index.m3u8", "-c", "copy", cls.fixture / "real.mp4",
        ], check=True, timeout=15)
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", cls.fixture / "real.mp4", "-c", "copy", "-seg_duration", "2",
            "-f", "dash", cls.fixture / "manifest.mpd",
        ], check=True, timeout=15)

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="vdl-cli-")
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.config = self.directory / "config.json"
        self.config.write_text("{}", encoding="utf-8")
        self.site = self.directory / "site"
        shutil.copytree(self.fixture, self.site)
        self.output = self.directory / "video.mp4"
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(MediaHandler, directory=self.site)
        )
        self.server.requests = []
        self.server.single_manifest_request = False
        self.server.reject_segment = False
        self.server.segment_etags = True
        self.server.expire_signed = False
        self.server.slide_playlist = False
        self.server.site = self.site
        self.server.direct_bytes = bytes(range(256)) * 4096
        self.server.content_disposition = None
        self.server.direct_mode = "valid"
        self.server.direct_probed = False
        self.server.stall_offset = 512 * 1024
        self.server.direct_stalled = threading.Event()
        self.server.release_direct = threading.Event()
        self.server.etag = '"fixture-a"'
        self.server.ranges = []
        self.server.received_cookies = []
        self.server.browser_only = False
        self.server.browser_requests = []
        self.server.browser_master = None
        self.server.reject_native_segment = None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def cli(self, path, *options, engine="native", env=None):
        return subprocess.run(
            self.command(path, *options, engine=engine),
            capture_output=True, text=True, timeout=30,
            env={**self.environment(), **(env or {})},
        )

    def command(self, path, *options, engine="native"):
        return [ROOT / "vdl", self.url + "/" + path, "--engine", engine,
                "-o", self.output, *options]

    def environment(self):
        return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "no_proxy": "127.0.0.1,localhost",
                "VDL_CONFIG": str(self.config), "VDL_DOWNLOAD_DIR": ""}

    def script(self, name, python):
        script = self.directory / name
        script.write_text(f"#!/usr/bin/env python3\n{python}\n")
        script.chmod(0o755)
        return script

    def check_exit(self, result, expected):
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)


class LocalCLI(LocalMedia):
    def cli_with_fault(self, path, script):
        return subprocess.run(
            [sys.executable, "-B", "-c", script + f"""
sys.argv = [{str(ROOT / 'vdl.py')!r}, *sys.argv[1:]]
runpy.run_path(sys.argv[0], run_name="__main__")
""", *self.command(path)[1:]],
            capture_output=True, text=True, timeout=30,
            env={**self.environment(), "VDL_FFMPEG": str(FFMPEG)},
        )

    def open_terminal(self, path, *options, download_dir=None, tty_input=True, tty_output=True):
        if pty is None:
            self.skipTest("此环境不提供伪终端")
        master, slave = pty.openpty()
        try:
            process = subprocess.Popen(
                [ROOT / "vdl", self.url + "/" + path, *options],
                stdin=slave if tty_input else subprocess.DEVNULL,
                stdout=slave if tty_output else subprocess.PIPE,
                stderr=slave,
                env={**self.environment(), "VDL_DOWNLOAD_DIR": str(self.directory if download_dir is None else download_dir)},
            )
        except Exception:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(self.stop_terminal, process)
        return process, master

    @staticmethod
    def stop_terminal(process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)

    def read_terminal(self, master, marker=None, timeout=15):
        transcript = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                break
            try:
                data = os.read(master, 65536)
            except OSError as exc:
                if exc.errno != errno.EIO:  # A PTY can report EIO after its last slave closes.
                    raise
                break
            if not data:
                break
            transcript.extend(data)
            if marker and marker.encode() in transcript:
                return transcript.decode(errors="replace")
        output = transcript.decode(errors="replace")
        if marker:
            self.fail(f"终端没有出现 {marker!r}: {output}")
        return output

    def test_terminal_config_defaults_and_environment_override(self):
        target = self.directory / "My lessons.1"
        self.config.write_text(json.dumps({"download_dir": str(target), "concurrency": 2}))
        for directory in ("", self.directory / "env"):
            folder = directory or target
            process, terminal = self.open_terminal("index.m3u8", download_dir=directory)
            preview = self.read_terminal(terminal, "[回车] 开始下载")
            self.assertIn(str(folder) + os.sep, preview)
            self.assertIn("最多 2 路", preview)
            self.assertFalse(folder.exists())
            os.write(terminal, b"\n")
            log = self.read_terminal(terminal)
            self.assertEqual(process.wait(timeout=10), 0, log)
            self.assertIn("全量解码无错误", log)
            self.assertEqual(len(list(folder.glob("*.mp4"))), 1)

    def test_automatic_output_numbers_same_basename_without_replacing_files(self):
        original = self.site / "real.mp4"
        second = self.site / "short"
        second.mkdir()
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", original, "-t", "2", "-c", "copy", second / "real.mp4",
        ], check=True, timeout=15)
        for folder in (self.site, second):
            (folder / "real.html").write_text('<html><video src="real.mp4"></video></html>')
        for source in ("real.mp4", "real.html"):
            with self.subTest(source=source):
                target = self.directory / source
                target.mkdir()
                previous = target / "real.mp4"
                previous.write_bytes(b"existing output")
                result = subprocess.run(
                    [ROOT / "vdl", f"{self.url}/{source}", f"{self.url}/short/{source}",
                     "--engine", "native", "-o", target],
                    capture_output=True, text=True, timeout=30, env=self.environment(),
                )
                self.check_exit(result, 0)
                self.assertEqual(previous.read_bytes(), b"existing output")
                self.assertEqual((target / "real (2).mp4").read_bytes(), original.read_bytes())
                self.assertEqual((target / "real (3).mp4").read_bytes(), (second / "real.mp4").read_bytes())
                self.assertEqual(len(list(target.iterdir())), 3)

    def test_automatic_output_rejects_shared_file_before_requests(self):
        self.server.direct_bytes = (self.site / "real.mp4").read_bytes()
        self.output.write_bytes(b"existing output")
        result = subprocess.run(
            [ROOT / "vdl", self.url + "/real.mp4", self.url + "/clip.mp4",
             "--engine", "native", "-o", self.output],
            capture_output=True, text=True, timeout=30, env=self.environment(),
        )
        self.check_exit(result, 2)
        self.assertFalse(self.server.requests)
        self.assertEqual(self.output.read_bytes(), b"existing output")

    def test_automatic_output_explicit_single_file_still_replaces_after_verification(self):
        self.output.write_bytes(b"existing output")
        result = self.cli("real.mp4")
        self.check_exit(result, 0)
        self.assertIn("下载完成，校验通过", result.stdout)
        self.assertEqual(self.output.read_bytes(), (self.site / "real.mp4").read_bytes())

    def test_automatic_output_untitled_direct_keeps_file_created_after_preview(self):
        target = self.directory / "real.mp4"
        process, terminal = self.open_terminal("real.mp4")
        self.assertIn(str(target), self.read_terminal(terminal, "[回车] 开始下载"))
        target.write_bytes(b"published by another process")
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 1, transcript)
        self.assertIn("确认后目标已被占用", transcript)
        self.assertEqual(target.read_bytes(), b"published by another process")

    def test_config_invalid_file_does_not_block_explicit_output(self):
        self.config.write_text('{"download_dir": "private",')
        result = self.cli("index.m3u8", "-c", "1")
        self.check_exit(result, 0)
        self.assertTrue(self.output.is_file())
        self.assertIn("配置文件", result.stderr)
        self.assertNotIn("private", result.stderr)

    def test_config_concurrency_and_explicit_overrides_reach_server(self):
        folder = self.directory / "defaults"
        self.config.write_text(json.dumps({"download_dir": str(folder), "concurrency": 2}))
        samples = []
        lock = threading.Lock()
        active = 0

        class Observed(MediaHandler):
            def do_GET(self):
                nonlocal active
                if self.path.endswith(".ts"):
                    with lock:
                        active += 1
                        samples.append(active)
                    time.sleep(0.15)
                    with lock:
                        active -= 1
                super().do_GET()

        self.server.RequestHandlerClass = partial(Observed, directory=self.site)
        # 启动器与直接运行脚本可能找到不同版本的 FFmpeg。逐字节比较前统一封装工具。
        tool = {"VDL_FFMPEG": str(FFMPEG)}
        self.check_exit(self.cli("index.m3u8", "-c", "1", env=tool), 0)
        self.assertEqual(samples, [1, 1, 1])
        self.assertFalse(folder.exists())
        samples.clear()
        result = subprocess.run(
            [sys.executable, ROOT / "vdl.py", self.url + "/index.m3u8"],
            env={**self.environment(), **tool}, capture_output=True, text=True, timeout=15,
        )
        self.check_exit(result, 0)
        self.assertEqual(max(samples), 2)
        saved, = folder.glob("*.mp4")
        self.assertEqual(saved.read_bytes(), self.output.read_bytes())

    def test_config_quality_and_verify_apply_to_downloads_only(self):
        self.make_hls_quality("high", 720)
        (self.site / "master.m3u8").write_text(
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=450000,RESOLUTION=320x180\nindex.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720\nhigh.m3u8\n"
        )
        self.config.write_text('{"quality": 180, "verify": "quick"}')
        target = self.directory / "configured"
        process, terminal = self.open_terminal("master.m3u8", download_dir=target)
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertRegex(preview, r"清晰度\s+180p")
        self.assertRegex(preview, r"校验.*quick")
        self.assertFalse(target.exists())
        self.assertFalse(any(p.endswith(".ts") for p in self.server.requests))
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertIn("--verify quick", transcript)
        self.assertNotIn("/high.m3u8", self.server.requests)
        saved, = target.glob("*.mp4")
        self.server.requests.clear()
        result = self.cli("master.m3u8", "-q", "best", "--verify", "full")
        self.check_exit(result, 0)
        self.assertIn("全量解码无错误", result.stdout)
        self.assertNotIn("/index.m3u8", self.server.requests)
        for path, height in ((saved, "180"), (self.output, "720")):
            actual = subprocess.check_output([
                str(Path(FFMPEG).with_name("ffprobe")), "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=height", "-of", "csv=p=0", path,
            ], text=True, timeout=15)
            self.assertEqual(actual.strip(), height)
        result = self.cli("real.mp4", "--no-verify", "-o", self.directory / "skip.mp4")
        self.check_exit(result, 0)
        self.assertIn("--no-verify", result.stdout)
        self.assertNotIn("--verify quick", result.stdout)
        result = subprocess.run([ROOT / "vdl", "--verify-file", saved], env=self.environment(),
                                text=True, capture_output=True, timeout=15)
        self.check_exit(result, 0)
        self.assertIn("全量解码无错误", result.stdout)

        self.config.write_text('{"quality": "worst"}')
        process, terminal = self.open_terminal("master.m3u8")
        self.assertRegex(self.read_terminal(terminal, "[回车] 开始下载"), r"清晰度\s+180p")
        os.write(terminal, b"1\n")
        self.read_terminal(terminal, "编号（回车返回）")
        os.write(terminal, b"2\n")
        self.assertRegex(self.read_terminal(terminal, "[回车] 开始下载"), r"清晰度\s+720p")
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertIn("已确认实际清晰度: 720p", transcript)

    def test_terminal_preview_cancel_starts_no_media_or_output(self):
        target = self.directory / "uncreated"
        process, terminal = self.open_terminal("index.m3u8", download_dir=target)

        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn(str(target), preview)
        self.assertIn("/index.m3u8", self.server.requests)
        self.assertFalse(any(".ts" in path for path in self.server.requests))
        self.assertFalse(target.exists())

        os.write(terminal, b"q\n")
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertFalse(any(".ts" in path for path in self.server.requests))
        self.assertFalse(target.exists())

    def test_terminal_names_download_from_playback_page_title(self):
        (self.site / "watch.html").write_text(
            '<html><head><title>播放器</title>'
            '<meta content="课程\uFF1A入门 &amp; 实战" property="og:title"></head>'
            f'<body><video src="{self.url}/index.m3u8"></video></body></html>',
            encoding="utf-8",
        )
        target = self.directory / "uncreated"
        expected = target / "课程：入门 & 实战.mp4"
        process, terminal = self.open_terminal("watch.html", download_dir=target)
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn(str(expected), preview)
        self.assertFalse(target.exists())
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertTrue(expected.is_file())

    def test_terminal_body_title_wins_and_avoids_existing_output(self):
        self.server.direct_bytes = (self.site / "real.mp4").read_bytes()
        self.server.content_disposition = 'attachment; filename="asset123.mp4"'
        (self.site / "lesson.html").write_text(
            '<html><title>在线播放</title><meta property="og:title" content="示例站">'
            '<h1>微积分 <span>第 3 课</span>: 1/2</h1>'
            f'<video src="{self.url}/clip.mp4"></video></html>', encoding="utf-8")
        previous = self.directory / "微积分 第 3 课_ 1_2.mp4"
        previous.write_bytes(b"previous")
        expected = self.directory / "微积分 第 3 课_ 1_2 (2).mp4"
        process, terminal = self.open_terminal("lesson.html")
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn(str(expected), preview)
        self.assertFalse(expected.exists())
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertEqual(previous.read_bytes(), b"previous")
        self.assertEqual(expected.read_bytes(), self.server.direct_bytes)

    def test_structured_title_info_directory_and_explicit_output(self):
        (self.site / "lesson.html").write_text(
            '<html><title>在线播放</title><script type="application/ld+json">'
            '{"@type":"VideoObject","name":"向量的长度"}</script>'
            f'<video src="{self.url}/index.m3u8"></video></html>', encoding="utf-8")
        query = self.cli("lesson.html", "--info")
        self.check_exit(query, 0)
        self.assertIn("向量的长度", query.stdout)
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        existing = self.directory / "向量的长度.mp4"
        existing.write_bytes(b"previous")
        self.check_exit(self.cli("lesson.html", "--yes", "-o", self.directory), 0)
        self.assertTrue((self.directory / "向量的长度 (2).mp4").is_file())
        self.assertEqual(existing.read_bytes(), b"previous")
        self.check_exit(self.cli("lesson.html"), 0)
        self.assertTrue(self.output.is_file())

    def test_auto_browser_title_after_ytdlp_failure(self):
        if importlib.util.find_spec("playwright") is None:
            self.skipTest("此环境未安装 Playwright")
        self.script("yt-dlp", "raise SystemExit('unsupported fixture')")
        (self.site / "lesson.html").write_text(
            '<html><body><h1></h1><video muted></video><script>'
            'document.querySelector("h1").textContent = "Browser lesson";'
            'document.querySelector("video").src = "/real." + "mp4";'
            '</script></body></html>')
        legacy = self.directory / "lesson.mp4"
        legacy.write_bytes(b"previous")
        result = self.cli("lesson.html", "--yes", "-o", self.directory, engine="auto",
                          env={"PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}"})
        self.check_exit(result, 0)
        self.assertIn("unsupported fixture", result.stdout + result.stderr)
        self.assertEqual(legacy.read_bytes(), b"previous")
        self.assertEqual((self.directory / "Browser lesson.mp4").read_bytes(),
                         (self.site / "real.mp4").read_bytes())

    def test_body_title_keeps_resumable_page_path(self):
        (self.site / "lesson.html").write_text(
            f'<html><h1>完整课程</h1><video src="{self.url}/clip.mp4"></video></html>')
        original = (self.site / "real.mp4").read_bytes()
        padding = 512 * 1024
        self.server.direct_bytes = original + (padding + 8).to_bytes(4, "big") + b"free" + bytes(padding)
        self.server.direct_mode = "cut"
        legacy = self.directory / "lesson.mp4"
        self.check_exit(self.cli("lesson.html", "-c", "1", "-o", legacy), 1)
        offset = (self.directory / "lesson.mp4.parts" / "media.part").stat().st_size
        self.assertGreater(offset, 0)
        self.server.direct_mode = "valid"
        self.check_exit(self.cli("lesson.html", "-c", "1", "-o", self.directory), 0)
        self.assertIn(f"bytes={offset}-", self.server.ranges)
        self.assertEqual(legacy.read_bytes(), self.server.direct_bytes)
        self.assertFalse((self.directory / "完整课程.mp4").exists())

    def test_terminal_direct_uses_server_filename_and_keeps_existing_file(self):
        self.server.direct_bytes = (self.site / "real.mp4").read_bytes()
        encoded = quote("../../示范影片.mp4", safe="")
        self.server.content_disposition = f"attachment; filename=generic.mp4; filename*=UTF-8''{encoded}"
        previous = self.directory / "示范影片.mp4"
        previous.write_bytes(b"existing output")
        target = self.directory / "示范影片 (2).mp4"

        process, terminal = self.open_terminal("clip.mp4")
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn(str(target), preview)
        self.assertEqual(self.server.ranges, [None, "bytes=0-0"])
        self.assertFalse(target.exists())
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertEqual(previous.read_bytes(), b"existing output")
        self.assertEqual(target.read_bytes(), self.server.direct_bytes)

    def test_terminal_name_does_not_replace_a_file_created_after_preview(self):
        self.server.direct_bytes = (self.site / "real.mp4").read_bytes()
        self.server.content_disposition = 'attachment; filename="Descriptive video.mp4"'
        target = self.directory / "Descriptive video.mp4"
        process, terminal = self.open_terminal("clip.mp4")
        self.assertIn(str(target), self.read_terminal(terminal, "[回车] 开始下载"))
        target.write_bytes(b"published by another process")
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 1, transcript)
        self.assertIn("确认后目标已被占用", transcript)
        self.assertEqual(target.read_bytes(), b"published by another process")

    def test_terminal_prefers_the_legacy_path_for_a_resumable_direct_download(self):
        original = (self.site / "real.mp4").read_bytes()
        padding = 512 * 1024
        self.server.direct_bytes = original + (padding + 8).to_bytes(4, "big") + b"free" + bytes(padding)
        path = self.directory / "clip.mp4"
        self.server.direct_mode = "cut"
        self.check_exit(self.cli("clip.mp4", "-c", "1", "-o", path), 1)
        partial = self.directory / "clip.mp4.parts" / "media.part"
        offset = partial.stat().st_size
        self.assertGreater(offset, 0)

        self.server.direct_mode = "valid"
        self.server.content_disposition = 'attachment; filename="Better title.mp4"'
        process, terminal = self.open_terminal("clip.mp4")
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn(str(path), preview)
        self.assertNotIn("Better title.mp4", preview)
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertIn(f"bytes={offset}-", self.server.ranges)
        self.assertEqual(path.read_bytes(), self.server.direct_bytes)

    def make_hls_quality(self, name, height):
        width = {720: 1280, 1080: 1920}[height]
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", self.site / "real.mp4", "-vf", f"scale={width}:{height}",
            "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2",
            "-g", "48", "-sc_threshold", "0", "-c:a", "copy",
            "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", self.site / f"{name}.m3u8",
        ], check=True, timeout=25)

    def test_terminal_preview_downloads_confirmed_hls_quality_and_path(self):
        self.make_hls_quality("medium", 720)
        self.make_hls_quality("high", 1080)
        (self.site / "master.m3u8").write_text(
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720\nmedium.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1920x1080\nhigh.m3u8\n"
        )
        target = self.directory / "new" / "chosen.mp4"
        process, terminal = self.open_terminal("master.m3u8")
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("1080p", preview)
        self.assertIn("720p", preview)
        os.write(terminal, b"1\n")
        self.read_terminal(terminal, "编号（回车返回）")
        os.write(terminal, b"1\n")
        self.assertIn("720p", self.read_terminal(terminal, "[回车] 开始下载"))
        os.write(terminal, b"3\n")
        self.read_terminal(terminal, "文件或目录")
        os.write(terminal, os.fsencode(target) + b"\n")
        self.assertIn(str(target), self.read_terminal(terminal, "[回车] 开始下载"))
        self.assertFalse(target.parent.exists())
        self.assertFalse(any(".ts" in path for path in self.server.requests))
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertIn("已确认实际清晰度: 720p", transcript)
        self.assertEqual(self.server.requests.count("/master.m3u8"), 1)
        self.assertEqual(self.server.requests.count("/medium.m3u8"), 1)
        segments = [path for path in self.server.requests if path.endswith(".ts")]
        expected = {"/" + line for line in (self.site / "medium.m3u8").read_text().splitlines()
                    if line.endswith(".ts")}
        self.assertTrue(expected)
        self.assertEqual(set(segments), expected)
        ffprobe = str(Path(FFMPEG).with_name("ffprobe"))
        height = subprocess.check_output([
            ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=height", "-of", "csv=p=0", target,
        ], text=True, timeout=15)
        self.assertEqual(height.strip(), "720")
        self.assertFalse(target.with_suffix(".mp4.parts").exists())

    def quality_page(self, *masters):
        self.make_hls_quality("medium", 720)
        self.make_hls_quality("high", 1080)
        levels = {
            180: "#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=320x180\nindex.m3u8\n",
            720: "#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720\nmedium.m3u8\n",
            1080: "#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1920x1080\nhigh.m3u8\n",
        }
        videos = []
        for index, heights in enumerate(masters, 1):
            name = f"master-{index}.m3u8"
            (self.site / name).write_text("#EXTM3U\n" + "".join(levels[h] for h in heights))
            videos.append(f'<video src="/{name}"></video>')
        (self.site / "quality.html").write_text("<html><h1>画面实验</h1>" + "".join(videos) + "</html>")

    def test_config_first_item_above_limit_leaves_other_videos_selectable(self):
        self.quality_page((1080,), (720, 1080))
        self.config.write_text('{"quality": "720p"}')
        target = self.directory / "chosen"
        for action in (b"q\n", b"2\n"):
            process, terminal = self.open_terminal("quality.html", download_dir=target)
            choices = self.read_terminal(terminal, "编号（回车返回）")
            self.assertIn("视频 #1", choices)
            self.assertIn("没有不超过 720p", choices)
            self.assertNotIn("/master-2.m3u8", self.server.requests)
            self.assertFalse(target.exists())
            os.write(terminal, action)
            if action == b"q\n":
                self.assertEqual(process.wait(timeout=10), 0)
                continue
            preview = self.read_terminal(terminal, "[回车] 开始下载")
            self.assertIn("画面实验 - 02.mp4", preview)
            self.assertRegex(preview, r"清晰度\s+720p")
            self.assertFalse(any(p.endswith(".ts") for p in self.server.requests))
            os.write(terminal, b"\n")
            log = self.read_terminal(terminal)
            self.assertEqual(process.wait(timeout=10), 0, log)
            self.assertIn("已确认实际清晰度: 720p", log)
            self.assertNotIn("/high.m3u8", self.server.requests)
            self.assertEqual([p.name for p in target.iterdir()], ["画面实验 - 02.mp4"])

    def test_config_manual_quality_applies_to_titled_subset(self):
        self.quality_page((180, 720, 1080), (180, 1080), (720, 1080))
        page = self.site / "quality.html"
        html = re.sub(r'<video src="/master-(\d+)', r'<video title="课程\1" src="/master-\1',
                      page.read_text())
        page.write_text(html)
        self.config.write_text('{"quality": "180p", "verify": "quick"}')
        target = self.directory / "chosen"
        process, terminal = self.open_terminal("quality.html", download_dir=target)
        first = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertRegex(first, r"清晰度\s+180p")
        os.write(terminal, b"1\n2\nv\n3,1\n")
        batch = self.read_terminal(terminal, "确认下载")
        self.assertIn("校验 quick", batch)
        self.assertRegex(batch, r"#3 [^\n]*720p[^\n]*03 - 课程3\.mp4")
        self.assertRegex(batch, r"#1 [^\n]*720p[^\n]*01 - 课程1\.mp4")
        self.assertFalse(target.exists())
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        os.write(terminal, b"\n")
        log = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=12), 0, log)
        self.assertIn("快速校验通过 2", log)
        self.assertEqual(log.count("已确认实际清晰度: 720p"), 2)
        self.assertNotIn("/master-2.m3u8", self.server.requests)
        segments = [path for path in self.server.requests if path.endswith(".ts")]
        self.assertTrue(segments and all(path.startswith("/medium") for path in segments))
        self.assertEqual({p.name for p in target.iterdir()}, {"03 - 课程3.mp4", "01 - 课程1.mp4"})

    def test_terminal_all_carries_manual_quality_to_each_download(self):
        self.quality_page((720, 1080), (720, 1080))
        target = self.directory / "new"
        process, terminal = self.open_terminal("quality.html", download_dir=target)
        self.read_terminal(terminal, "[回车] 开始下载")
        os.write(terminal, b"1\n1\na\n")
        batch = self.read_terminal(terminal, "确认下载")
        self.assertFalse(target.exists())
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertRegex(batch, r"#1 [^\n]*720p")
        self.assertRegex(batch, r"#2 [^\n]*720p")
        segments = [path for path in self.server.requests if path.endswith(".ts")]
        self.assertTrue(segments)
        self.assertTrue(all(path.startswith("/medium") for path in segments), segments)
        outputs = list(target.glob("*.mp4"))
        self.assertEqual(len(outputs), 2)
        for path in outputs:
            height = subprocess.check_output([
                Path(FFMPEG).with_name("ffprobe"), "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=height", "-of", "csv=p=0", path,
            ], text=True, timeout=15)
            self.assertEqual(height.strip(), "720")

    def test_terminal_switch_and_subset_distinguish_explicit_from_automatic_quality(self):
        self.quality_page((180, 720), (720, 1080), (1080,), (180,))
        process, terminal = self.open_terminal("quality.html")
        self.read_terminal(terminal, "[回车] 开始下载")
        os.write(terminal, b"1\n\na\n")
        batch = self.read_terminal(terminal, "确认下载")
        self.assertRegex(batch, r"#1 [^\n]*720p")
        self.assertRegex(batch, r"#2 [^\n]*1080p")
        os.write(terminal, b"q\n")
        self.assertEqual(process.wait(timeout=10), 0)

        self.server.requests.clear()
        process, terminal = self.open_terminal("quality.html")
        self.read_terminal(terminal, "[回车] 开始下载")
        os.write(terminal, b"1\n2\nv\n2\nv\n2-4\n")
        batch = self.read_terminal(terminal, "确认下载")
        self.assertNotIn("/high.m3u8", self.server.requests)
        self.assertRegex(batch, r"#2 [^\n]*720p")
        self.assertIn("视频 #3 解析失败", batch)
        self.assertIn("没有不超过 720p 的清晰度", batch)
        self.assertRegex(batch, r"#4 [^\n]*180p[^\n]*720p 不可用")
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 1, transcript)
        self.assertIn("批量下载成功 2/3", transcript)
        self.assertIn("--candidate 3", transcript)
        self.assertEqual(sorted(path.name for path in self.directory.glob("*.mp4")),
                         ["画面实验 - 02.mp4", "画面实验 - 04.mp4"])

    def test_terminal_preview_eof_and_interrupt_create_no_output(self):
        for action, status in (("eof", 0), ("interrupt", 130)):
            with self.subTest(action=action):
                self.server.requests.clear()
                target = self.directory / action
                process, terminal = self.open_terminal("index.m3u8", download_dir=target)
                self.read_terminal(terminal, "[回车] 开始下载")
                if action == "eof":
                    os.write(terminal, b"\x04")
                else:
                    process.send_signal(signal.SIGINT)
                transcript = self.read_terminal(terminal)
                self.assertEqual(process.wait(timeout=10), status, transcript)
                self.assertFalse(target.exists())
                self.assertEqual(self.server.requests, ["/index.m3u8"])

    def test_terminal_yes_info_explicit_parameters_and_batch_keep_behavior(self):
        for name, options, download in (
            ("yes", ("--yes",), True),
            ("info", ("--info", "--yes"), False),
            ("explicit", ("-q", "best"), True),
            ("batch", (self.url + "/real.mp4",), True),
        ):
            with self.subTest(name=name):
                self.server.requests.clear()
                target = self.directory / name
                process, terminal = self.open_terminal("index.m3u8", *options, download_dir=target)
                transcript = self.read_terminal(terminal)
                self.assertEqual(process.wait(timeout=10), 0, transcript)
                self.assertNotIn("下载预览", transcript)
                self.assertEqual(target.exists(), download)
                self.assertEqual(any(".ts" in path for path in self.server.requests), download)

    def test_terminal_with_piped_input_or_redirected_output_downloads_directly(self):
        for name, tty_input, tty_output in (("pipe", False, True), ("redirect", True, False)):
            with self.subTest(name=name):
                target = self.directory / name
                process, terminal = self.open_terminal(
                    "index.m3u8", download_dir=target, tty_input=tty_input, tty_output=tty_output,
                )
                if tty_output:
                    transcript = self.read_terminal(terminal)
                    status = process.wait(timeout=10)
                else:
                    stdout, _ = process.communicate(timeout=10)
                    transcript = stdout.decode()
                    status = process.returncode
                self.assertEqual(status, 0, transcript)
                self.assertNotIn("下载预览", transcript)
                self.assertEqual(len(list(target.glob("*.mp4"))), 1)

    def test_progress_respects_terminal_width_and_plain_logs(self):
        for width in (80, 36):
            with self.subTest(columns=width):
                from unittest.mock import patch
                with patch.dict(os.environ, COLUMNS=str(width), NO_COLOR="1"):
                    process, terminal = self.open_terminal(
                        "index.m3u8", "--yes", download_dir=self.directory / f"tty-{width}")
                output = self.read_terminal(terminal)
                self.assertEqual(process.wait(timeout=10), 0, output)
                self.assertNotIn("下载预览", output)
                self.assertNotIn("\x1b", output)
                self.assertEqual("█" * 20 in output, width == 80)
                self.assertLess(output.index("100.0%"), output.index("合并分片并封装"))
                self.assertLess(output.index("合并分片并封装"), output.index("校验中"))
                self.assertLess(output.index("校验中"), output.index("下载完成，校验通过"))

        for source in ("index.m3u8", "real.mp4"):
            with self.subTest(source=source):
                destination = self.directory / (source + ".mp4")
                result = subprocess.run(self.command(source, "-o", destination), stdin=subprocess.DEVNULL,
                                        capture_output=True, env=self.environment(), timeout=15)
                self.check_exit(result, 0)
                self.assertNotIn(b"\r", result.stdout)
                self.assertNotIn(b"\x1b", result.stdout)
                log = result.stdout.decode()
                self.assertNotIn("下载预览", log)
                self.assertIn("解析中", log)
                self.assertIn("下载中", log)
                self.assertIn("全量解码无错误", log)
                self.assertIn("用时", log)
                self.assertEqual(log.count(str(destination)), 1)
                self.assertTrue(destination.is_file())

    def test_batch_file_preserves_line_numbers_and_continues(self):
        listing = self.directory / "下载清单.txt"
        listing.write_text(
            f"\ufeff# 课程\n{self.url}/real.mp4\n\n{self.url}/missing.mp4\n"
            f"  # 重复行也保留\n{self.url}/real.mp4\n", encoding="utf-8")
        target = self.directory / "成品"
        result = subprocess.run(
            [ROOT / "vdl", "--batch-file", listing, "-o", str(target) + "/", "--engine", "native",
             "--retries", "1"], capture_output=True, text=True, timeout=30, env=self.environment())
        self.check_exit(result, 1)
        self.assertIn("下载结果 2/3 个地址成功", result.stdout)
        self.assertIn("清单失败行号 4", result.stdout + result.stderr)
        self.assertIn("--lines 4", result.stdout + result.stderr)
        self.assertIn("清单第 6 行", result.stdout)
        for name in ("real.mp4", "real (2).mp4"):
            self.assertEqual((target / name).read_bytes(), (self.site / "real.mp4").read_bytes())

    def test_batch_file_stdin_and_info(self):
        target = self.directory / "not-created"
        cmd = [ROOT / "vdl", "-a", "-", "-o", str(target) + "/", "--engine", "native"]
        listing = f'# 清单\n"{self.url}/index.m3u8\\?v\\=1\\&n\\=2"\n'
        result = subprocess.run([*cmd, "--info"], input=listing, capture_output=True, text=True,
                                timeout=15, env=self.environment())
        self.check_exit(result, 0)
        self.assertIn("查询结果 1/1 个地址成功", result.stdout)
        self.assertNotIn("视频成功", result.stdout)
        self.assertEqual(self.server.requests, ["/index.m3u8?v=1&n=2"])
        self.assertFalse(target.exists())
        result = subprocess.run(cmd, input=listing, capture_output=True, text=True,
                                timeout=20, env=self.environment())
        self.check_exit(result, 0)
        self.assertNotIn("下载预览", result.stdout)
        self.assertEqual(len(list(target.glob("*.mp4"))), 1)

    def test_batch_file_rejects_entire_bad_list_before_download(self):
        first = self.url + "/real.mp4"
        for text, options, reason in (
            (first + "\n# comment\nprivate value", (), "第 3 行"),
            ("# nothing", (), "没有可下载的地址"),
            (first, (first,), "不能与位置 URL"),
            (first, ("--session-status",), "会话管理"),
            (first + "\n" + first, ("-o", self.output), "需要指定目录"),
        ):
            with self.subTest(reason=reason):
                result = subprocess.run([ROOT / "vdl", "-a", "-", "--engine", "native", *options],
                                        input=text, capture_output=True, text=True, timeout=10, env=self.environment())
                self.check_exit(result, 2)
                self.assertIn(reason, result.stderr)
                self.assertNotIn("private value", result.stderr)
        self.assertFalse(self.server.requests)
        self.assertFalse(self.output.exists())

    def test_batch_lines_reject_invalid_selection_before_requests(self):
        first = self.url + "/real.mp4"
        listing = first + "\n# comment\n\n"
        for text, options, reason in (
            (listing, ("-a", "-", "--lines", "1,2"), "第 2 行"),
            (listing, ("-a", "-", "--lines", "1,3"), "第 3 行"),
            (listing, ("-a", "-", "--lines", "1,4"), "第 4 行"),
            (listing + "invalid", ("-a", "-", "--lines", "1"), "第 4 行"),
            ("", (first, "--lines", "1"), "--lines 需要配合"),
        ):
            with self.subTest(options=options):
                result = subprocess.run(
                    [ROOT / "vdl", "--engine", "native", "--info", *options],
                    input=text, capture_output=True, text=True, timeout=10, env=self.environment())
                self.check_exit(result, 2)
                self.assertIn(reason, result.stderr)
                self.assertFalse(self.server.requests)

    def test_batch_lines_stdin_info_requests_only_selected_line(self):
        result = subprocess.run(
            [ROOT / "vdl", "-a", "-", "--lines", "4", "--info", "--engine", "native"],
            input=f"# list\n{self.url}/real.mp4\n\n{self.url}/index.m3u8\n",
            capture_output=True, text=True, timeout=10, env=self.environment())
        self.check_exit(result, 0)
        self.assertIn("清单第 4 行", result.stdout)
        self.assertEqual(self.server.requests, ["/index.m3u8"])

    def test_batch_two_pages_counts_videos_and_retries_only_missing(self):
        for page, pair in (("one", "ab"), ("two", "cd")):
            (self.site / f"{page}.html").write_text(
                f"<h1>{page}</h1>" + "".join(f'<video src="/{n}.mp4"></video>' for n in pair))
        for name in "abc":
            shutil.copyfile(self.site / "real.mp4", self.site / f"{name}.mp4")
        listing = self.directory / "list.txt"
        listing.write_text(f"{self.url}/one.html\n# lesson\n{self.url}/two.html\n")
        target = self.directory / "out"
        command = [ROOT / "vdl", "-a", listing, "--engine", "native", "-o", str(target) + "/",
                   "--retries", "1"]
        result = subprocess.run([*command, "--all"], capture_output=True, text=True,
                                timeout=30, env=self.environment())
        self.check_exit(result, 1)
        self.assertIn("下载结果 1/2 个地址成功", result.stdout)
        self.assertIn("视频成功 3/4", result.stdout)
        self.assertIn("已完成 1 · 失败 0 · 等待 0", result.stdout)
        self.assertIn("已完成 0 · 失败 1 · 等待 0", result.stdout)
        self.assertIn("校验通过 3", result.stdout)
        self.assertIn("失败 1", result.stdout)
        self.assertIn("用时", result.stdout)
        self.assertIn("--lines 3 --candidate 2", result.stdout)
        self.assertIn("顺序", result.stdout)
        saved = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in target.glob("*.mp4")}
        self.assertEqual(len(saved), 3)
        shutil.copyfile(self.site / "real.mp4", self.site / "d.mp4")
        self.server.requests.clear()
        result = subprocess.run([*command, "--lines", "3", "--candidate", "2"],
                                capture_output=True, text=True, timeout=15, env=self.environment())
        self.check_exit(result, 0)
        self.assertEqual(set(self.server.requests), {"/two.html", "/d.mp4"})
        self.assertEqual(saved, {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in saved})
        self.assertEqual(len(list(target.glob("*.mp4"))), 4)

    def test_batch_failed_single_transfer_counts_as_a_known_video(self):
        for title, source in (("one", "real.mp4"), ("two", "index.m3u8")):
            (self.site / f"{title}.html").write_text(
                f'<html><h1>{title}</h1><video src="/{source}"></video></html>')
        self.server.reject_segment = True
        target = self.directory / "out"
        listing = self.directory / "list.txt"
        listing.write_text(f"{self.url}/one.html\n{self.url}/two.html\n")
        command = [ROOT / "vdl", "-a", listing, "--all", "--engine", "native",
                   "--retries", "1", "-o", str(target) + "/"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=20,
                                env=self.environment())
        self.check_exit(result, 1)
        self.assertIn("下载结果 1/2 个地址成功", result.stdout)
        self.assertIn("视频成功 1/2 · 失败 1", result.stdout)
        self.assertNotIn("视频数未知", result.stdout)
        self.assertIn("已保留 2 个分片", result.stdout)
        self.assertIn("--lines 2", result.stdout)
        first, = target.glob("*.mp4")
        before = first.read_bytes(), first.stat().st_mtime_ns
        self.server.requests.clear()
        self.server.reject_segment = False
        retried = subprocess.run([*command, "--lines", "2"], capture_output=True, text=True,
                                 timeout=20, env=self.environment())
        self.check_exit(retried, 0)
        self.assertEqual(set(self.server.requests), {"/two.html", "/index.m3u8", "/index2.ts"})
        self.assertEqual(before, (first.read_bytes(), first.stat().st_mtime_ns))
        self.assertEqual(len(list(target.glob("*.mp4"))), 2)

    def test_batch_summary_distinguishes_sample_and_verification(self):
        listing = f"{self.url}/index.m3u8\n" * 2
        for option, status in ((["--no-verify"], "未校验 2"),
                               (["--verify", "quick"], "快速校验通过 2")):
            with self.subTest(option=option):
                result = subprocess.run(
                    [ROOT / "vdl", "-a", "-", "--engine", "native", "-o", self.directory,
                     "--max-segments", "1", *option], input=listing, capture_output=True,
                    text=True, timeout=20, env=self.environment())
                self.check_exit(result, 0)
                self.assertIn("样本 2", result.stdout)
                self.assertIn(status, result.stdout)
                self.assertNotIn("全量 2", result.stdout)

    def test_batch_lines_retry_failed_video_only(self):
        self.multi_page('<video src="/missing.mp4"></video>')
        listing = self.directory / "list.txt"
        listing.write_text(f"# list\n{self.url}/collection.html\n{self.url}/real.mp4\n")
        target = self.directory / "output"
        target.mkdir()
        command = [ROOT / "vdl", "-a", listing, "--engine", "native", "-o", target, "--retries", "1"]
        result = subprocess.run([*command, "--all"], capture_output=True, text=True,
                                timeout=30, env=self.environment())
        self.check_exit(result, 1)
        retry = "--lines 2 --candidate 3"
        self.assertIn(retry, result.stdout + result.stderr)
        previous = {p: p.stat().st_mtime_ns for p in target.glob("*.mp4")}
        self.assertEqual({p.name for p in previous}, {"画面实验 - 01.mp4", "画面实验 - 02.mp4", "real.mp4"})

        shutil.copyfile(self.site / "real.mp4", self.site / "missing.mp4")
        self.server.requests.clear()
        result = subprocess.run([*command, *retry.split()], capture_output=True, text=True,
                                timeout=30, env=self.environment())
        self.check_exit(result, 0)
        self.assertEqual(set(self.server.requests), {"/collection.html", "/missing.mp4"})
        self.assertEqual((target / "画面实验 - 03.mp4").read_bytes(), self.server.direct_bytes)
        self.assertEqual({p: p.stat().st_mtime_ns for p in previous}, previous)
        self.assertEqual(len(list(target.glob("*.mp4"))), 4)

    def test_batch_invalid_positional_url_continues(self):
        result = subprocess.run(
            [ROOT / "vdl", "http://" + "[broken/media.mp4", self.url + "/real.mp4",
             "--engine", "native", "-o", self.directory],
            capture_output=True, text=True, timeout=20, env=self.environment())
        self.check_exit(result, 1)
        self.assertIn("失败的输入编号 1", result.stdout + result.stderr)
        self.assertIn("视频数未知", result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual((self.directory / "real.mp4").read_bytes(), (self.site / "real.mp4").read_bytes())

    def test_batch_file_unicode_media_and_page_urls(self):
        (self.site / "课堂.html").write_text(
            '<html><h1>示例一</h1><video src="/片段%201.mp4?课程=甲&amp;n=2"></video></html>',
            encoding="utf-8")
        shutil.copyfile(self.site / "real.mp4", self.site / "片段 1.mp4")
        result = subprocess.run(
            [ROOT / "vdl", "-a", "-", "--engine", "native", "-o", self.directory],
            input=f"{self.url}/课堂.html\n", capture_output=True, text=True,
            timeout=20, env=self.environment())
        self.check_exit(result, 0)
        self.assertIn("/" + quote("课堂.html"), self.server.requests)
        expected = "/" + quote("片段 1.mp4?课程=甲&n=2", safe="?=&")
        self.assertIn(expected, self.server.requests)
        self.assertEqual((self.directory / "示例一.mp4").read_bytes(), (self.site / "real.mp4").read_bytes())

    def multi_page(self, extra=""):
        self.server.direct_bytes = (self.site / "real.mp4").read_bytes()
        (self.site / "collection.html").write_text(
            '<html><h1>画面实验</h1><div class="ad"><video src="/ad.mp4"></video></div>'
            '<video><source src="/index.m3u8"><source src="/other.mp4"></video>'
            '<video src="/clip.mp4"></video><video src="/clip.mp4"></video>'
            f'<img data-preview="{self.url}/hover.mp4">{extra}</html>', encoding="utf-8")

    def test_multi_info_and_numbered_download(self):
        self.multi_page()
        result = self.cli("collection.html", "--info")
        self.check_exit(result, 0)
        self.assertIn("2 个正文视频", result.stdout)
        self.assertRegex(result.stdout, r"#1 [^\n]*/index\.m3u8")
        self.assertRegex(result.stdout, r"#2 [^\n]*/clip\.mp4")
        self.assertFalse(self.output.exists())
        self.assertFalse(any(path.endswith((".ts", ".mp4")) for path in self.server.requests))
        self.server.requests.clear()
        self.check_exit(self.cli("collection.html", "--candidate", "2", "-o", self.directory), 0)
        self.assertEqual((self.directory / "画面实验 - 02.mp4").read_bytes(), self.server.direct_bytes)
        self.assertNotIn("/index.m3u8", self.server.requests)

    def test_multi_distinct_titles_hide_query_and_match_selected_files(self):
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", self.site / "real.mp4", "-t", "2", "-c", "copy", self.site / "short.mp4",
        ], check=True, timeout=15)
        (self.site / "course.html").write_text(
            '<html><h1>摄影课</h1><video title="构图" src="/real.mp4?lesson=1&amp;token=fixture-secret"></video>'
            '<video aria-label="光线" data-duration="84" data-height="720" data-size="4096" '
            'src="/real.mp4?lesson=2&amp;token=fixture-secret"></video>'
            '<video data-title="色彩" src="/real.mp4?lesson=3&amp;token=fixture-secret"></video></html>')
        query = self.cli("course.html?token=fixture-secret", "--info")
        self.check_exit(query, 0)
        self.assertIn("#1 构图", query.stdout)
        self.assertIn("#2 光线 · 01:24 · 720p · 4.0KiB", query.stdout)
        self.assertIn("#3 色彩", query.stdout)
        self.assertNotIn("fixture-secret", query.stdout + query.stderr)
        self.assertEqual(self.server.requests, [
            "/course.html?token=fixture-secret", "/real.mp4?lesson=1&token=fixture-secret",
        ])
        self.assertFalse(self.output.exists())

        target = self.directory / "new"
        process, terminal = self.open_terminal("course.html", download_dir=target)
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("2. 光线 · 01:24 · 720p", preview)
        self.assertFalse(target.exists())
        os.write(terminal, b"v\n")
        self.read_terminal(terminal, "编号（回车返回）")
        os.write(terminal, b"3,1\n")
        batch = self.read_terminal(terminal, "确认下载")
        self.assertLess(batch.index("03 - 色彩.mp4"), batch.index("01 - 构图.mp4"))
        self.assertFalse(target.exists())
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertNotIn("fixture-secret", preview + batch + transcript)
        self.assertNotIn("/real.mp4?lesson=2&token=fixture-secret", self.server.requests)
        self.assertIn("/real.mp4?lesson=3&token=fixture-secret", self.server.requests)
        self.assertEqual({p.name for p in target.iterdir()}, {"01 - 构图.mp4", "03 - 色彩.mp4"})
        self.assertEqual((target / "01 - 构图.mp4").read_bytes(), (self.site / "real.mp4").read_bytes())
        self.assertEqual((target / "03 - 色彩.mp4").read_bytes(), (self.site / "short.mp4").read_bytes())

    def test_multi_title_keeps_old_numbered_resume_path(self):
        self.multi_page()
        original = self.server.direct_bytes
        padding = 512 * 1024
        self.server.direct_bytes = original + (padding + 8).to_bytes(4, "big") + b"free" + bytes(padding)
        self.server.direct_mode = "cut"
        options = ("--candidate", "2", "-c", "1", "-o", self.directory)
        self.check_exit(self.cli("collection.html", *options), 1)
        legacy = self.directory / "画面实验 - 02.mp4"
        offset = (self.directory / "画面实验 - 02.mp4.parts" / "media.part").stat().st_size
        self.assertGreater(offset, 0)
        page = self.site / "collection.html"
        page.write_text(page.read_text().replace('<video src="/clip', '<video title="光线" src="/clip'))
        self.server.direct_mode = "valid"
        self.check_exit(self.cli("collection.html", *options), 0)
        self.assertIn(f"bytes={offset}-", self.server.ranges)
        self.assertEqual(legacy.read_bytes(), self.server.direct_bytes)
        self.assertFalse((self.directory / "02 - 光线.mp4").exists())

    def test_terminal_multi_all_previews_then_verifies_each_video(self):
        self.multi_page()
        self.server.single_manifest_request = True
        target = self.directory / "new"
        process, terminal = self.open_terminal("collection.html", download_dir=target)
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("/clip.mp4", preview)
        self.assertNotIn("ad.mp4", preview)
        os.write(terminal, b"v\n")
        self.assertIn("全选", self.read_terminal(terminal, "编号（回车返回）"))
        os.write(terminal, b"a\n")
        batch = self.read_terminal(terminal, "确认下载")
        self.assertIn("画面实验 - 01.mp4", batch)
        self.assertIn("画面实验 - 02.mp4", batch)
        self.assertFalse(target.exists())
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertEqual(transcript.count("下载完成，校验通过"), 2, transcript)
        self.assertEqual((target / "画面实验 - 02.mp4").read_bytes(), self.server.direct_bytes)
        self.assertGreater((target / "画面实验 - 01.mp4").stat().st_size, 0)
        self.assertEqual(len(list(target.iterdir())), 2)
        self.assertEqual(self.server.requests.count("/index.m3u8"), 1)
        self.assertFalse(set(self.server.requests) & {"/ad.mp4", "/hover.mp4", "/other.mp4"})

    def test_terminal_multi_subset_ignores_duplicates_and_unselected_video(self):
        self.multi_page('<video src="/real.mp4"></video>')
        process, terminal = self.open_terminal("collection.html")
        self.read_terminal(terminal, "[回车] 开始下载")
        os.write(terminal, b"v\n")
        self.read_terminal(terminal, "编号（回车返回）")
        os.write(terminal, b"1,4\n")
        self.assertIn("无法选择 #4", self.read_terminal(terminal, "编号（回车返回）"))
        os.write(terminal, b"3,1,3\n")
        batch = self.read_terminal(terminal, "确认下载")
        self.assertLess(batch.index(" - 03.mp4"), batch.index(" - 01.mp4"))
        self.assertNotIn(" - 02.mp4", batch)
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertIn("批量下载成功 2/2", transcript)
        self.assertNotIn("/clip.mp4", self.server.requests)
        self.assertEqual((self.directory / "画面实验 - 03.mp4").read_bytes(), self.server.direct_bytes)
        self.assertTrue((self.directory / "画面实验 - 01.mp4").exists())
        self.assertEqual(len(list(self.directory.glob("*.mp4"))), 2)

    def test_terminal_multi_ranges_and_cli_share_numbering(self):
        self.multi_page('<video src="/real.mp4"></video>')
        process, terminal = self.open_terminal("collection.html")
        self.read_terminal(terminal, "[回车] 开始下载")
        os.write(terminal, b"v\n")
        self.assertIn("1,3-5", self.read_terminal(terminal, "编号（回车返回）"))
        os.write(terminal, b"3-2\n")
        self.assertIn("请输入", self.read_terminal(terminal, "编号（回车返回）"))
        os.write(terminal, b"3,2-3\n")
        batch = self.read_terminal(terminal, "确认下载")
        self.assertLess(batch.index(" - 03.mp4"), batch.index(" - 02.mp4"))
        self.assertNotIn(" - 01.mp4", batch)
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertIn("批量下载成功 2/2", transcript)
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))

        self.server.requests.clear()
        target = self.directory / "script"
        result = self.cli("collection.html", "--candidate", "2-3,2", "-o", str(target) + "/")
        self.check_exit(result, 0)
        self.assertNotIn("/index.m3u8", self.server.requests)
        self.assertEqual(len(list(target.glob("*.mp4"))), 2)
        for path in target.glob("*.mp4"):
            self.assertEqual(path.read_bytes(), (self.directory / path.name).read_bytes())

    def test_terminal_multi_cancel_leaves_no_output(self):
        self.multi_page()
        folder = self.directory / "new"
        process, terminal = self.open_terminal("collection.html", download_dir=folder)
        self.read_terminal(terminal, "[回车] 开始下载")
        os.write(terminal, b"a\n")
        self.assertIn("2 个视频", self.read_terminal(terminal, "确认下载"))
        os.write(terminal, b"q\n")
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertFalse(folder.exists())
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        self.assertEqual(self.server.ranges, [None])

    def test_multi_cli_bad_selection_or_single_output_writes_nothing(self):
        self.multi_page()
        for options in (("--all",), ("--candidate", "1,3"), ("--candidate", "0,2"),
                        ("--candidate", "2", "--all")):
            with self.subTest(options=options):
                result = self.cli("collection.html", *options)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(self.output.exists())
        self.assertEqual(set(self.server.requests), {"/collection.html"})

    def test_multi_backup_source_keeps_original_number(self):
        (self.site / "players.html").write_text(
            '<video><source src="/missing.mp4"><source src="/real.mp4"></video>'
            '<video src="/index.m3u8"></video>')
        result = self.cli("players.html", "--candidate", "1", "-o", self.directory, "--retries", "1")
        self.check_exit(result, 0)
        self.assertIn("/missing.mp4", self.server.requests)
        self.assertNotIn("/index.m3u8", self.server.requests)
        self.assertEqual((self.directory / "players - 01.mp4").read_bytes(), (self.site / "real.mp4").read_bytes())

    def test_terminal_multi_does_not_replace_late_output(self):
        self.multi_page()
        process, terminal = self.open_terminal("collection.html")
        self.read_terminal(terminal, "[回车] 开始下载")
        os.write(terminal, b"a\n")
        self.read_terminal(terminal, "确认下载")
        occupied = self.directory / "画面实验 - 01.mp4"
        occupied.write_bytes(b"saved elsewhere")
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 1, transcript)
        self.assertIn("确认后目标已被占用", transcript)
        self.assertIn("批量下载成功 1/2", transcript)
        self.assertEqual(occupied.read_bytes(), b"saved elsewhere")
        self.assertEqual((self.directory / "画面实验 - 02.mp4").read_bytes(), self.server.direct_bytes)

    def test_multi_cli_preserves_existing_file_and_continues_after_failure(self):
        self.multi_page('<video src="/missing.mp4?token=fixture-secret"></video>')
        old = self.directory / "画面实验 - 02.mp4"
        old.write_bytes(b"previous")
        result = self.cli("collection.html", "--candidate", "1,3,2", "-o", self.directory,
                          "--retries", "1", engine="auto")
        self.check_exit(result, 1)
        self.assertIn("视频 #3 解析失败", result.stdout + result.stderr)
        self.assertNotIn("fixture-secret", result.stdout + result.stderr)
        self.assertIn("批量下载成功 2/3", result.stdout + result.stderr)
        self.assertIn("重试本页失败项可用 --candidate 3", result.stdout + result.stderr)
        self.assertEqual(old.read_bytes(), b"previous")
        self.assertEqual((self.directory / "画面实验 - 02 (2).mp4").read_bytes(), self.server.direct_bytes)
        self.assertTrue((self.directory / "画面实验 - 01.mp4").is_file())
        self.assertEqual(self.server.requests.count("/collection.html"), 1)
        self.assertEqual(self.server.requests.count("/index.m3u8"), 1)

    def test_multi_interrupted_chunked_direct_continues_with_next_video(self):
        self.multi_page()
        self.server.direct_mode = "cut-chunk"
        result = self.cli("collection.html", "--candidate", "2,1", "-o", self.directory)
        self.check_exit(result, 1)
        self.assertIn("直链连接中断", result.stdout)
        self.assertIn("批量下载成功 1/2", result.stdout)
        self.assertIn("重试本页失败项可用 --candidate 2", result.stdout)
        self.assertFalse((self.directory / "画面实验 - 02.mp4").exists())
        self.assertTrue((self.directory / "画面实验 - 01.mp4").is_file())

    def test_multi_browser_runtime_info_and_all(self):
        if importlib.util.find_spec("playwright") is None:
            self.skipTest("此环境未安装 Playwright")
        self.server.direct_bytes = (self.site / "real.mp4").read_bytes()
        (self.site / "master.m3u8").write_text(
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=320x180\nindex.m3u8\n")
        (self.site / "dynamic.html").write_text(
            '<html><meta charset="utf-8"><h1>动态页面</h1>'
            '<video preload="none"></video><video preload="none"></video>'
            '<video preload="none" class="ad-slot"></video><script>'
            'const videos = document.querySelectorAll("video");'
            'videos[0].src = "/cl" + "ip.mp4"; videos[1].src = "/ma" + "ster.m3u8";'
            'videos[1].title = "光线";'
            'fetch(videos[1].src).then(r => r.text()).then(t => fetch(t.trim().split("\\n").pop()));'
            'videos[2].src = "/ad" + ".mp4";</script></html>', encoding="utf-8")
        query = self.cli("dynamic.html", "--info", engine="browser")
        self.check_exit(query, 0)
        self.assertIn("2 个正文视频", query.stdout)
        self.assertRegex(query.stdout, r"#1 [^\n]+/clip\.mp4")
        self.assertIn("#2 光线", query.stdout)
        self.assertIn("/index.m3u8", self.server.browser_requests)
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        self.assertFalse(self.output.exists())
        batch = self.cli("dynamic.html", "--all", "-o", self.directory, engine="browser")
        self.check_exit(batch, 0)
        self.assertIn("批量下载成功 2/2", batch.stdout)
        self.assertEqual((self.directory / "动态页面 - 01.mp4").read_bytes(), self.server.direct_bytes)
        self.assertTrue((self.directory / "02 - 光线.mp4").is_file())
        self.assertNotIn("/ad.mp4", self.server.requests)

    def test_multi_browser_rejects_out_of_range_on_direct_input(self):
        if importlib.util.find_spec("playwright") is None:
            self.skipTest("此环境未安装 Playwright")
        result = self.cli("real.mp4", "--candidate", "3,1", engine="browser")
        self.check_exit(result, 1)
        self.assertIn("无法选择 #3", result.stdout + result.stderr)
        self.assertFalse(self.output.exists())

    def test_terminal_preview_switches_video_to_original_direct_file(self):
        (self.site / "watch.html").write_text(
            f'<html><body><video src="{self.url}/index.m3u8"></video>'
            f'<video src="{self.url}/clip.mp4"></video></body></html>'
        )
        self.server.direct_bytes = (self.site / "real.mp4").read_bytes()
        process, terminal = self.open_terminal("watch.html")
        initial = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("[v] 选视频", initial)
        os.write(terminal, b"v\n")
        choices = self.read_terminal(terminal, "编号（回车返回）")
        clip = re.search(r"(\d+)\. [^\r\n]+/clip\.mp4", choices)
        self.assertIsNotNone(clip, choices)
        os.write(terminal, clip[1].encode() + b"\n")
        direct = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("原始文件", direct)
        self.assertIn("直链单连接", direct)
        self.assertNotIn("大小 未知", direct)
        self.assertNotIn("[1] 选清晰度", direct)
        self.assertEqual(self.server.ranges, [None, "bytes=0-0"])
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertEqual(self.server.ranges, [None, "bytes=0-0", None])
        outputs = list(self.directory.glob("*.mp4"))
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0].read_bytes(), self.server.direct_bytes)

    def test_terminal_preview_dash_transfer_settings_and_publish(self):
        process, terminal = self.open_terminal("manifest.mpd")
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("DASH", preview)
        self.assertIn("180p", preview)
        self.assertEqual(self.server.requests, ["/manifest.mpd"])
        os.write(terminal, b"2\n")
        self.read_terminal(terminal, "并发数")
        os.write(terminal, b"2\n")
        self.read_terminal(terminal, "限速目标")
        os.write(terminal, b"4096\n")
        updated = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("最多 2 路", updated)
        self.assertIn("4096 KiB/s", updated)
        self.assertEqual(self.server.requests, ["/manifest.mpd"])
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertIn("轨道齐全", transcript)
        self.assertIn("已确认实际清晰度: 180p", transcript)
        self.assertEqual(len(list(self.directory.glob("*.mp4"))), 1)

    def test_failed_validation_preserves_old_output_and_workdir(self):
        self.output.write_bytes(b"existing output")
        workdir = self.directory / "user-workdir"
        workdir.mkdir()
        unrelated = workdir / "notes.txt"
        unrelated.write_text("keep me")
        manifest = self.site / "index.m3u8"
        manifest.write_text(manifest.read_text().replace("#EXTINF:2.000000", "#EXTINF:60.000000", 1))

        result = self.cli("index.m3u8", "--workdir", workdir)

        self.check_exit(result, 2)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertEqual(unrelated.read_text(), "keep me")
        self.assertIn("核对来源和校验失败项", result.stdout)
        self.assertNotIn("尝试续传", result.stdout)
        self.assertEqual(len(list(workdir.rglob("seg_*.ts"))), 3)

    def test_refresh_does_not_publish_a_changed_playlist_as_old_plan(self):
        self.output.write_bytes(b"existing output")
        self.server.slide_playlist = True
        result = self.cli("index.m3u8", "-c", "1")
        self.check_exit(result, 1)
        self.assertIn("刷新后的清单结构已变化", result.stdout + result.stderr)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertNotIn("/new2.ts", self.server.requests)

    def signed_playlist(self):
        playlist = self.site / "index.m3u8"
        playlist.write_text(playlist.read_text().replace(".ts\n", ".ts?token=old\n"))
        return playlist

    def test_signed_resume_reuses_only_segments_with_matching_content(self):
        playlist = self.signed_playlist()
        self.server.segment_etags = True
        self.server.reject_segment = True
        self.check_exit(self.cli("index.m3u8", "-c", "1"), 1)
        playlist.write_text(playlist.read_text().replace("token=old", "token=new"))
        # Same media resource and timestamps, with a new representation ETag.
        with (self.site / "index1.ts").open("ab") as segment:
            segment.write(b"\x47\x1f\xff\x10" + b"\xff" * 184)
        self.server.reject_segment = False
        self.server.requests.clear()

        result = self.cli("index.m3u8", "-c", "1")
        self.check_exit(result, 0)
        self.assertNotIn("/index0.ts?token=new", self.server.requests)
        self.assertIn("/index1.ts?token=new", self.server.requests)
        self.assertIn("/index2.ts?token=new", self.server.requests)
        self.assertIn("video=True audio=True", result.stdout)

    def test_expired_segment_refreshes_the_selected_playlist_and_revalidates_parts(self):
        self.signed_playlist()
        self.server.segment_etags = True
        self.server.expire_signed = True
        result = self.cli("index.m3u8", "-c", "1")
        self.check_exit(result, 0)
        self.assertIn("/index2.ts?token=old", self.server.requests)
        self.assertIn("/index2.ts?token=new", self.server.requests)
        self.assertNotIn("/index0.ts?token=new", self.server.requests)
        self.assertNotIn("/index1.ts?token=new", self.server.requests)

    def test_resume_replaces_zero_parts_and_keeps_unverifiable_bytes(self):
        self.signed_playlist()
        self.server.segment_etags = False
        self.server.reject_segment = True
        self.check_exit(self.cli("index.m3u8", "-c", "1"), 1)
        parts = self.directory / "video.mp4.parts"
        (parts / "main" / "seg_000000.ts").write_bytes(b"")
        kept = (parts / "main" / "seg_000001.ts").read_bytes()
        self.server.reject_segment = False
        self.server.requests.clear()

        # No server proof exists, even for the unchanged original URL.
        self.check_exit(self.cli("index.m3u8", "-c", "1"), 0)
        self.assertIn("/index0.ts?token=old", self.server.requests)
        self.assertIn("/index1.ts?token=old", self.server.requests)
        self.assertEqual(
            next(parts.glob("retained-*/main-seg_000001.ts")).read_bytes(), kept,
        )
        proof = next(parts.glob("retained-*/main-seg_000001.ts.vdl"))
        self.assertNotIn("token=old", proof.read_text())

    def test_resume_does_not_treat_an_asset_query_change_as_a_signature_change(self):
        playlist = self.signed_playlist()
        playlist.write_text(playlist.read_text().replace("token=old", "asset=one&token=old"))
        self.server.reject_segment = True
        self.check_exit(self.cli("index.m3u8", "-c", "1"), 1)
        playlist.write_text(playlist.read_text().replace("asset=one&token=old", "asset=two&token=new"))
        self.server.reject_segment = False
        self.server.requests.clear()
        self.check_exit(self.cli("index.m3u8", "-c", "1"), 0)
        self.assertIn("/index0.ts?asset=two&token=new", self.server.requests)
        self.assertTrue((self.directory / "video.mp4.parts/main/seg_000000.ts").exists())

    def test_resume_does_not_reuse_a_previous_live_sequence(self):
        playlist = self.site / "index.m3u8"
        self.server.reject_segment = True
        self.check_exit(self.cli("index.m3u8", "-c", "1"), 1)
        first_window = self.directory / "video.mp4.parts/main/seg_000000.ts"
        cached = first_window.read_bytes()
        playlist.write_text(playlist.read_text().replace("MEDIA-SEQUENCE:0", "MEDIA-SEQUENCE:1"))
        self.server.reject_segment = False
        self.server.requests.clear()
        self.check_exit(self.cli("index.m3u8", "-c", "1"), 0)
        self.assertIn("/index0.ts", self.server.requests)
        self.assertEqual(first_window.read_bytes(), cached)

    def test_success_keeps_legacy_parts_and_workdir_contents(self):
        old = self.directory / "video.mp4.parts"
        old.mkdir()
        sentinel = old / "notes.txt"
        sentinel.write_text("keep legacy")
        (old / "main").mkdir()
        legacy = old / "main" / "seg_000000.ts"
        legacy.write_bytes(b"unidentified fragment")
        result = self.cli("index.m3u8")
        self.check_exit(result, 0)
        self.assertEqual(sentinel.read_text(), "keep legacy")
        self.assertEqual(legacy.read_bytes(), b"unidentified fragment")
        self.assertEqual(len([p for p in self.server.requests if p.endswith(".ts")]), 3)
        self.assertTrue(self.output.is_file())
        self.assertEqual(list(self.directory.glob(".vdl-*.parts")), [])

        workdir = self.directory / "custom"
        workdir.mkdir()
        other = workdir / "untouched.txt"
        other.write_text("other")
        self.check_exit(self.cli("index.m3u8", "--workdir", workdir), 0)
        self.assertEqual(list(workdir.iterdir()), [other])

    def test_unverified_candidate_cannot_replace_existing_output(self):
        self.check_exit(self.cli("index.m3u8", "--no-verify"), 0)
        self.output.write_bytes(b"existing output")
        result = self.cli("index.m3u8", "--no-verify")
        self.check_exit(result, 1)
        candidate = self.directory / "video.unverified.mp4"
        self.assertTrue(candidate.stat().st_size > 0)
        self.assertIn(str(candidate), result.stdout + result.stderr)
        self.assertEqual(self.output.read_bytes(), b"existing output")

    def test_sample_has_separate_path_on_collision(self):
        self.output.write_bytes(b"existing output")
        sentinel = self.directory / "video.sample.mp4"
        sentinel.write_bytes(b"older sample")
        result = self.cli("index.m3u8", "--max-segments", "2")
        self.check_exit(result, 0)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertEqual(sentinel.read_bytes(), b"older sample")
        sample = self.directory / "video.sample.1.mp4"
        self.assertTrue(sample.stat().st_size > 0)
        self.assertIn(str(sample), result.stdout)

    def test_sample_uses_requested_path_when_unoccupied(self):
        result = self.cli("index.m3u8", "--max-segments", "2")
        self.check_exit(result, 0)
        self.assertTrue(self.output.is_file())
        self.assertEqual(
            sorted(path for path in self.server.requests if path.endswith(".ts")),
            ["/index0.ts", "/index1.ts"],
        )

    def test_known_partial_is_published_separately_even_without_verification(self):
        self.output.write_bytes(b"existing output")
        self.server.reject_segment = True
        result = self.cli("index.m3u8", "--allow-partial", "--no-verify", "--retries", "1")
        self.check_exit(result, 2)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertTrue((self.directory / "video.partial.mp4").stat().st_size > 0)
        self.assertIn("缺段", result.stdout)
        self.assertIn("尝试续传", result.stdout)
        self.assertNotIn("TransientError", result.stdout)
        self.assertEqual(len(list((self.directory / "video.mp4.parts").rglob("seg_*.ts"))), 2)

    def test_recovery_advice_requires_real_data_and_respects_no_resume(self):
        self.server.reject_segment = True
        manifest = self.site / "index.m3u8"
        original = manifest.read_text()
        manifest.write_text(original.replace("index0.ts", "index2.ts").replace("index1.ts", "index2.ts"))
        result = self.cli("index.m3u8", "--retries", "1")
        self.check_exit(result, 1)
        self.assertIn("HTTP 400", result.stdout)
        self.assertIn("没有可用的断点", result.stdout)
        self.assertNotIn("尝试续传", result.stdout)
        manifest.write_text(original)
        result = self.cli("index.m3u8", "--retries", "1", "--no-resume")
        self.check_exit(result, 1)
        self.assertIn("已保留 2 个分片", result.stdout)
        self.assertIn("已禁用续传", result.stdout)
        self.server.direct_mode = "cut"
        self.server.etag = 'W/"weak"'
        result = self.cli("clip.mp4", "-c", "1")
        self.check_exit(result, 1)
        self.assertIn("重试将重新下载", result.stdout)
        self.assertNotIn("尝试续传", result.stdout)

    def test_batch_distinguishes_verification_warning_and_failure(self):
        # 在真实封装中制造一秒音画差，另一项使用无效文件。
        subprocess.run([FFMPEG, "-v", "error", "-i", self.site / "real.mp4",
                        "-t", "5", "-i", self.site / "real.mp4", "-map", "0:v",
                        "-map", "1:a", "-c", "copy", self.site / "offset.mp4"],
                       check=True, timeout=15)
        (self.site / "broken.mp4").write_bytes(b"not a video")
        result = subprocess.run(
            [ROOT / "vdl", self.url + "/offset.mp4", self.url + "/broken.mp4",
             "--engine", "native", "-o", self.directory], capture_output=True,
            text=True, timeout=20, env=self.environment())
        self.check_exit(result, 2)
        self.assertIn("视频成功 1/2", result.stdout)
        self.assertIn("校验告警 1", result.stdout)
        self.assertIn("校验失败 1", result.stdout)
        self.assertTrue((self.directory / "offset.mp4").exists())
        self.assertFalse((self.directory / "broken.mp4").exists())

    def test_failed_remux_then_resume_reuses_completed_segments(self):
        self.output.write_bytes(b"existing output")
        broken = self.script("ffmpeg-fail", "raise SystemExit(1)")
        result = self.cli("index.m3u8", "--ffmpeg", broken)
        self.check_exit(result, 1)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertIn("已保留 3 个分片", result.stdout)
        self.assertIn("尝试续传", result.stdout)
        self.server.requests.clear()
        result = self.cli("index.m3u8")
        self.check_exit(result, 0)
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        self.assertNotEqual(self.output.read_bytes(), b"existing output")
        self.assertFalse((self.directory / "video.mp4.parts").exists())

    @unittest.skipUnless(os.name == "posix", "使用 POSIX 进程组信号")
    def test_interrupt_and_concurrent_output_conflict(self):
        self.output.write_bytes(b"existing output")
        sample = self.directory / "sample.mp4"
        check = self.cli("index.m3u8", "--max-segments", "2", "-o", sample)
        self.check_exit(check, 0)
        self.assertTrue(sample.is_file())
        self.assertIn("任务: 样本", check.stdout)
        ready = self.directory / "ffmpeg-started"
        slow = self.script(
            "ffmpeg-wait",
            f"from pathlib import Path\nimport time\nPath({str(ready)!r}).touch()\ntime.sleep(60)",
        )
        with subprocess.Popen(
            self.command("index.m3u8", "--ffmpeg", slow),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True, env=self.environment(),
        ) as first:
            try:
                for _ in range(100):
                    if ready.exists() or first.poll() is not None:
                        break
                    threading.Event().wait(0.03)
                self.assertTrue(ready.exists())
                self.check_exit(self.cli("index.m3u8"), 1)
                os.killpg(first.pid, signal.SIGINT)
                log, _ = first.communicate(timeout=10)
                self.assertEqual(first.returncode, 130, log)
                self.assertIn("已保留 3 个分片", log)
                self.assertIn("尝试续传", log)
            finally:
                if first.poll() is None:
                    os.killpg(first.pid, signal.SIGKILL)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertEqual(len(list((self.directory / "video.mp4.parts").rglob("seg_*.ts"))), 3)
        self.server.requests.clear()
        resumed = self.cli("index.m3u8")
        self.check_exit(resumed, 0)
        self.assertFalse(any(urlsplit(path).path.endswith(".ts") for path in self.server.requests))
        self.assertIn("已核验并续用 3 个分片", resumed.stdout)
        self.assertIn("任务: 全量", resumed.stdout)
        self.assertIn("下载完成，校验通过", resumed.stdout)
        self.assertNotEqual(self.output.read_bytes(), b"existing output")

    def test_direct_resume_when_server_ignores_range(self):
        self.server.direct_mode = "cut"
        cut = self.cli("clip.mp4", "-c", "1", "--no-verify")
        self.check_exit(cut, 1)
        self.assertIn("直链", cut.stdout)
        self.assertIn("尝试续传", cut.stdout)
        self.assertFalse(self.output.exists())
        self.server.direct_mode = "ignore"
        self.server.ranges.clear()
        result = self.cli("clip.mp4", "-c", "1", "--no-verify")
        self.check_exit(result, 0)
        self.assertIn("bytes=286720-", self.server.ranges)
        self.assertTrue(self.output.read_bytes() == self.server.direct_bytes,
                        "完整响应被错误地追加到已有前缀")

    def test_invalid_ranges_and_416_preserve_or_restart_safely(self):
        self.server.direct_mode = "cut"
        self.check_exit(self.cli("clip.mp4", "-c", "1", "--no-verify"), 1)
        self.server.direct_mode = "bad-range"
        self.check_exit(self.cli("clip.mp4", "-c", "1", "--no-verify"), 1)
        self.assertFalse(self.output.exists())
        self.server.direct_mode = "416"
        self.server.ranges.clear()
        self.check_exit(self.cli("clip.mp4", "-c", "1", "--no-verify"), 0)
        self.assertIn("bytes=286720-", self.server.ranges)
        self.assertIsNone(self.server.ranges[-1])
        self.assertTrue(self.output.read_bytes() == self.server.direct_bytes)

    def test_direct_resume_accepts_the_correct_206(self):
        self.server.direct_mode = "cut"
        self.check_exit(self.cli("clip.mp4", "-c", "1", "--no-verify"), 1)
        self.server.direct_mode = "valid"
        self.server.ranges.clear()
        self.check_exit(self.cli("clip.mp4", "-c", "1", "--no-verify"), 0)
        self.assertEqual(self.server.ranges[-1], "bytes=286720-")
        self.assertTrue(self.output.read_bytes() == self.server.direct_bytes)

    def test_changed_etag_redownloads_even_if_the_size_matches(self):
        self.server.direct_mode = "cut"
        self.check_exit(self.cli("clip.mp4", "-c", "1", "--no-verify"), 1)
        self.server.direct_mode = "valid"
        self.server.etag = '"fixture-b"'
        self.server.direct_bytes = self.server.direct_bytes[::-1]
        self.server.ranges.clear()
        self.check_exit(self.cli("clip.mp4", "-c", "1", "--no-verify"), 0)
        self.assertIsNone(self.server.ranges[-1])
        self.assertTrue(self.output.read_bytes() == self.server.direct_bytes)

    def test_parallel_range_falls_back_to_a_full_single_response(self):
        self.server.direct_bytes *= 9
        self.server.direct_mode = "ignore"
        result = self.cli("clip.mp4", "-c", "2", "--no-verify")
        self.check_exit(result, 0)
        self.assertIn("回退为单连接", result.stdout)
        self.assertIn("bytes=0-4194303", self.server.ranges)
        self.assertIsNone(self.server.ranges[-1])
        self.assertTrue(self.output.read_bytes() == self.server.direct_bytes)

    def test_parallel_no_resume_refetches_every_chunk(self):
        self.server.direct_bytes *= 9
        self.output.write_bytes(b"existing output")
        self.check_exit(self.cli("clip.mp4", "-c", "2", "--no-verify"), 1)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.output.unlink()
        self.server.ranges.clear()
        result = self.cli("clip.mp4", "-c", "2", "--no-verify", "--no-resume")
        self.check_exit(result, 0)
        self.assertTrue(
            {"bytes=0-4194303", "bytes=4194304-8388607", "bytes=8388608-9437183"}.issubset(self.server.ranges)
        )
        self.assertTrue(self.output.read_bytes() == self.server.direct_bytes)

    def test_ytdlp_info_propagates_failure(self):
        self.script("yt-dlp", "import sys\nprint('format listing failed', file=sys.stderr)\nraise SystemExit(17)")
        result = self.cli("index.m3u8", "--info", engine="yt-dlp",
                          env={"PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}"})
        self.check_exit(result, 1)
        self.assertIn("format listing failed", result.stdout + result.stderr)

    def test_ytdlp_verifies_only_the_reported_current_output(self):
        self.output.write_bytes(b"outdated output")
        self.script("yt-dlp", f"""
import json
from pathlib import Path
import shutil
import sys
args = sys.argv
assert args[args.index('--print') + 1] == 'after_move:%(filepath)j'
target = Path(args[args.index('-o') + 1].replace('%(ext)s', 'mp4'))
shutil.copyfile({str(self.fixture / 'real.mp4')!r}, target)
target.with_suffix('.decoy').write_bytes(b'x' * (target.stat().st_size + 1))
print(json.dumps(str(target)))
""")
        result = self.cli("index.m3u8", engine="yt-dlp",
                          env={"PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}"})
        self.check_exit(result, 0)
        self.assertEqual(self.output.read_bytes(), (self.fixture / "real.mp4").read_bytes())
        result = self.cli("index.m3u8", "-q", "100", engine="yt-dlp",
                          env={"PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}"})
        self.check_exit(result, 2)
        self.assertIn("清晰度不符合要求", result.stdout)
        self.assertEqual(self.output.read_bytes(), (self.fixture / "real.mp4").read_bytes())

    def test_ytdlp_and_direct_refuse_unbounded_sample(self):
        self.script("yt-dlp", f"from pathlib import Path\nPath({str(self.directory / 'yt-dlp-called')!r}).touch()")
        (self.site / "player.html").write_text("<html><body>no manifest</body></html>")
        env = {"PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}"}
        for engine in ("auto", "yt-dlp"):
            result = self.cli("player.html", "--max-segments", "3", engine=engine, env=env)
            self.check_exit(result, 1)
            self.assertIn("无法保证按段抽样", result.stdout + result.stderr)
        result = self.cli("real.mp4", "--max-segments", "3")
        self.check_exit(result, 1)
        self.assertIn("无法按段抽样", result.stdout + result.stderr)
        self.assertFalse((self.directory / "yt-dlp-called").exists())
        self.assertFalse(self.output.exists())

    def test_cookie_is_bound_to_original_host_even_across_redirects(self):
        result = self.cli("jump", "--cookie", "session=test-token", "-H", "Cookie: extra=test-extra",
                          "--no-verify")
        self.check_exit(result, 0)
        initial = [cookie for host, path, cookie in self.server.received_cookies if path == "/jump"]
        redirected = [cookie for host, _, cookie in self.server.received_cookies if host.startswith("localhost:")]
        self.assertTrue(initial)
        self.assertTrue(all("session=test-token" in cookie and "extra=test-extra" in cookie for cookie in initial))
        self.assertTrue(redirected)
        self.assertEqual(set(redirected), {""})

    def test_cookie_file_enforces_path_secure_and_expiry(self):
        cookies = self.directory / "cookies.txt"
        cookies.write_text(
            "# Netscape HTTP Cookie File\n"
            "#HttpOnly_127.0.0.1\tFALSE\t/index.m3u8\tFALSE\t4102444800\tmanifest\tonly\n"
            "127.0.0.1\tFALSE\t/\tTRUE\t4102444800\tsecure\thidden\n"
            "127.0.0.1\tFALSE\t/\tFALSE\t1\texpired\thidden\n"
            "localhost\tFALSE\t/\tFALSE\t0\tother\thidden\n"
        )
        self.check_exit(self.cli("index.m3u8", "--cookie-file", cookies, "--no-verify"), 0)
        for _, path, cookie in self.server.received_cookies:
            self.assertEqual(cookie, "manifest=only" if path == "/index.m3u8" else "", path)

    def test_json_cookie_has_same_scope_rules(self):
        cookies = self.directory / "cookies.json"
        cookies.write_text(json.dumps([
            {"domain": "127.0.0.1", "hostOnly": True, "path": "/index0.ts", "name": "one", "value": "segment"},
            {"domain": "127.0.0.1", "secure": True, "name": "secure", "value": "hidden"},
            {"domain": "127.0.0.1", "expirationDate": 1, "name": "expired", "value": "hidden"},
        ]))
        self.check_exit(self.cli("index.m3u8", "--cookie-file", cookies), 0)
        for _, path, cookie in self.server.received_cookies:
            self.assertEqual(cookie, "one=segment" if path == "/index0.ts" else "", path)

    def test_cleartext_key_is_absent_from_verbose_logs(self):
        key = bytes.fromhex("3abcc0e10f245567aabbccddf0ff1122")
        (self.site / "key.bin").write_bytes(key)
        key_info = self.directory / "key.info"
        key_info.write_text(f"key.bin\n{self.site / 'key.bin'}\n")
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", self.site / "real.mp4", "-c", "copy", "-f", "hls", "-hls_time", "2",
            "-hls_key_info_file", key_info, self.site / "encrypted.m3u8",
        ], check=True, timeout=15)
        result = self.cli("encrypted.m3u8", "-v")
        self.check_exit(result, 0)
        self.assertIn("已获取分片解密密钥", result.stdout)
        self.assertNotIn(key.hex(), result.stdout + result.stderr)

    def test_local_verification_does_not_fetch_playlist_references(self):
        self.output.write_text(
            f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{self.url}/index0.ts\n#EXT-X-ENDLIST\n")
        original = self.output.read_bytes()
        result = subprocess.run([ROOT / "vdl", "--verify-file", self.output],
                                capture_output=True, text=True, timeout=15, env=self.environment())
        self.check_exit(result, 2)
        self.assertEqual(self.output.read_bytes(), original)
        self.assertFalse(self.server.requests)

    def serve_truncated_mp4(self, percent):
        # 保留完整片头，HTTP 按截断后的真实字节数返回，排除网络短读。
        faststart = self.site / "faststart.mp4"
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", self.site / "real.mp4", "-c", "copy", "-movflags", "+faststart", faststart,
        ], check=True, timeout=15)
        data = faststart.read_bytes()
        self.server.direct_bytes = data[:len(data) * percent // 100]

    def test_truncated_mp4_full_keeps_previous_output(self):
        self.serve_truncated_mp4(90)
        self.output.write_bytes(b"existing output")
        result = self.cli("clip.mp4", env={"HOME": str(self.directory)})
        self.check_exit(result, 2)
        self.assertIn("解码完整性", result.stdout)
        self.assertEqual(self.output.read_bytes(), b"existing output")

    def test_truncated_mp4_full_does_not_publish(self):
        self.serve_truncated_mp4(50)
        result = self.cli("clip.mp4", env={"HOME": str(self.directory)})
        self.check_exit(result, 2)
        self.assertFalse(list(self.directory.glob("*.mp4")))

    def test_truncated_mp4_quick_skips_decode(self):
        self.serve_truncated_mp4(90)
        result = self.cli("clip.mp4", "--verify", "quick", env={"HOME": str(self.directory)})
        self.check_exit(result, 0)
        self.assertRegex(result.stdout, r"解码完整性.*--verify quick")
        self.assertEqual(self.output.read_bytes(), self.server.direct_bytes)

    def test_degraded_deep_validation_does_not_overwrite(self):
        self.output.write_bytes(b"existing output")
        command = self.command("index.m3u8", "--verify", "deep")
        result = subprocess.run(
            [sys.executable, "-B", "-S", ROOT / "vdl.py", *command[1:]],
            capture_output=True, text=True, timeout=30,
            env={**self.environment(), "PYTHONPATH": "", "VDL_FFMPEG": str(FFMPEG)},
        )
        self.check_exit(result, 1)
        self.assertIn("未安装 Pillow", result.stdout)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertTrue((self.directory / "video.unverified.mp4").is_file())
        self.check_exit(self.cli("index.m3u8", "--verify", "quick"), 0)
        self.assertNotEqual(self.output.read_bytes(), b"existing output")

    def test_local_dash_mux_and_validation(self):
        self.output.write_bytes(b"existing output")
        result = self.cli("manifest.mpd")
        self.check_exit(result, 0)
        video = len(list(self.fixture.glob("chunk-stream0-*.m4s")))
        audio = len(list(self.fixture.glob("chunk-stream1-*.m4s")))
        self.assertIn(f"video {video}/{video}, audio {audio}/{audio}", result.stdout)
        self.assertIn("video=True audio=True", result.stdout)
        self.assertNotEqual(self.output.read_bytes(), b"existing output")

    def test_dash_video_only_is_not_required_to_have_audio(self):
        manifest = ET.parse(self.site / "manifest.mpd")
        period = manifest.getroot().find("./{*}Period")
        for tracks in list(period.findall("./{*}AdaptationSet")):
            if tracks.get("contentType") == "audio":
                period.remove(tracks)
        manifest.write(self.site / "video-only.mpd", encoding="utf-8", xml_declaration=True)
        result = self.cli("video-only.mpd")
        self.check_exit(result, 0)
        self.assertIn("video=True audio=False", result.stdout)

    def make_external_hls_audio(self):
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", self.site / "real.mp4", "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
            "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
            "-var_stream_map", "a:0,agroup:aud,default:yes v:0,agroup:aud",
            "-master_pl_name", "external.m3u8", self.site / "external-%v.m3u8",
        ], check=True, timeout=15)

    def test_hls_external_audio_native_stops_before_silent_publish(self):
        self.make_external_hls_audio()
        self.output.write_bytes(b"existing output")
        result = self.cli("external.m3u8")
        self.check_exit(result, 1)
        self.assertIn("外置音轨", result.stdout + result.stderr)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))

        result = self.cli("external.m3u8", "--info")
        self.check_exit(result, 0)
        self.assertIn("外置音轨", result.stdout)
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))

    def test_hls_external_audio_auto_downloads_both_tracks(self):
        if not shutil.which("yt-dlp"):
            self.skipTest("此环境未安装 yt-dlp")
        self.make_external_hls_audio()
        result = self.cli("external.m3u8", engine="auto")
        self.check_exit(result, 0)
        self.assertIn("实际引擎: yt-dlp", result.stdout)
        ffprobe = str(Path(FFMPEG).with_name("ffprobe"))
        tracks = subprocess.check_output([
            ffprobe, "-v", "error", "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", self.output,
        ], text=True, timeout=15)
        self.assertEqual(set(tracks.split()), {"video", "audio"})

    def test_terminal_hls_external_audio_confirms_before_fetch(self):
        if not shutil.which("yt-dlp"):
            self.skipTest("此环境未安装 yt-dlp")
        self.make_external_hls_audio()
        target = self.directory / "external-output"
        process, terminal = self.open_terminal("external.m3u8", download_dir=target)
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("yt-dlp", preview)
        self.assertFalse(target.exists())
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertIn("实际引擎: yt-dlp", transcript)
        source = next(target.glob("*.mp4"))
        ffprobe = str(Path(FFMPEG).with_name("ffprobe"))
        tracks = subprocess.check_output([
            ffprobe, "-v", "error", "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", source,
        ], text=True, timeout=15)
        self.assertEqual(set(tracks.split()), {"video", "audio"})

    def test_hls_external_audio_fallback_cannot_replace_output_with_video_only(self):
        self.make_external_hls_audio()
        media = next(self.site.glob("external-10.ts"))
        self.output.write_bytes(b"existing output")
        fake = self.script("yt-dlp", f"""
import json, shutil, sys
target = sys.argv[sys.argv.index("-o") + 1].replace("%(ext)s", "mp4")
shutil.copyfile({str(media)!r}, target)
print(json.dumps(target))
""")
        result = self.cli("external.m3u8", engine="auto", env={
            "PATH": str(fake.parent) + os.pathsep + os.environ["PATH"],
        })
        self.check_exit(result, 2)
        self.assertIn("无法确认外置音轨", result.stdout + result.stderr)
        self.assertEqual(self.output.read_bytes(), b"existing output")

    def test_hls_download_uses_the_already_parsed_manifest(self):
        self.server.single_manifest_request = True
        result = self.cli("index.m3u8")
        self.check_exit(result, 0)
        self.assertEqual(self.server.requests.count("/index.m3u8"), 1)
        self.assertEqual(
            sorted(path for path in self.server.requests if path.endswith(".ts")),
            ["/index0.ts", "/index1.ts", "/index2.ts"],
        )

    def test_candidate_option_selects_the_outer_player_only(self):
        (self.site / "watch.html").write_text(
            '<html><body><iframe src="missing.html"></iframe>'
            '<iframe src="player.html"></iframe></body></html>'
        )
        (self.site / "player.html").write_text(
            '<html><body><iframe src="index.m3u8"></iframe></body></html>'
        )
        self.check_exit(self.cli("watch.html", "--candidate", "2"), 0)
        self.assertTrue(self.output.is_file())
        self.assertNotIn("/missing.html", self.server.requests)

    def test_hls_info_lists_choices_without_download_and_selected_height_is_real(self):
        subprocess.run([
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-i", self.site / "real.mp4", "-vf", "scale=1280:720",
            "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2",
            "-g", "48", "-sc_threshold", "0", "-c:a", "copy",
            "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", self.site / "high.m3u8",
        ], check=True, timeout=20)
        (self.site / "master.m3u8").write_text(
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=450000,RESOLUTION=320x180\nindex.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720\nhigh.m3u8\n"
        )
        info = self.cli("master.m3u8", "--info")
        self.check_exit(info, 0)
        self.assertIn("1280x720", info.stdout)
        self.assertIn("320x180", info.stdout)
        self.assertEqual(self.server.requests, ["/master.m3u8"])
        self.assertFalse(self.output.exists())
        self.assertFalse((self.directory / "video.mp4.parts").exists())
        result = self.cli("master.m3u8", "-q", "720", "--keep-parts")
        self.check_exit(result, 0)
        self.assertNotIn("/index.m3u8", self.server.requests)
        ffprobe = str(Path(FFMPEG).with_name("ffprobe"))
        height = subprocess.check_output([
            ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=height", "-of", "csv=p=0", self.output,
        ], text=True, timeout=15)
        self.assertEqual(height.strip(), "720")
        old = self.directory / "video.mp4.parts/main/seg_000000.ts"
        cached = old.read_bytes()
        self.server.requests.clear()
        self.check_exit(self.cli("master.m3u8", "-q", "180"), 0)
        self.assertIn("/index0.ts", self.server.requests)
        self.assertEqual(old.read_bytes(), cached)

    def test_terminal_ytdlp_previews_then_uses_actual_metadata(self):
        if not shutil.which("yt-dlp"):
            self.skipTest("此环境未安装 yt-dlp")
        # 原生已识别相对媒体路径。用仅靠 MIME 指明类型的无后缀来源验证回落。
        shutil.copyfile(self.site / "real.mp4", self.site / "asset")
        (self.site / "yt.html").write_text(
            '<html><head><title>Fixture</title></head>'
            '<body><video><source src="/asset" type="video/mp4"></video></body></html>'
        )
        target = self.directory / "ytdlp"
        process, terminal = self.open_terminal("yt.html", download_dir=target)
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("yt-dlp", preview)
        self.assertRegex(preview, re.escape(str(target / "Fixture")) + r"(?: \(\d+\))?\.mp4")
        self.assertFalse(target.exists())
        self.assertNotIn("/asset", self.server.requests)
        metadata_requests = self.server.requests.count("/yt.html")
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertRegex(transcript, r"下载中 [0-9.]+(?:Ki|Mi)?B ")
        self.assertNotIn("vdl-yt-result-", transcript)
        self.assertIn("实际引擎: yt-dlp", transcript)
        self.assertEqual(self.server.requests.count("/yt.html"), metadata_requests)
        outputs = list(target.glob("*.mp4"))
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0].read_bytes(), (self.fixture / "real.mp4").read_bytes())

    def test_terminal_yt_dlp_hls_uses_the_selected_format(self):
        if not shutil.which("yt-dlp"):
            self.skipTest("此环境未安装 yt-dlp")
        self.make_hls_quality("medium", 720)
        self.make_hls_quality("high", 1080)
        (self.site / "master.m3u8").write_text(
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720\nmedium.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1920x1080\nhigh.m3u8\n"
        )
        shutil.copyfile(self.site / "master.m3u8", self.site / "playlist")
        (self.site / "yt.html").write_text(
            '<html><head><title>Fixture</title></head><body>'
            '<video><source src="/playlist" type="application/x-mpegURL"></video></body></html>'
        )
        self.config.write_text('{"quality": "720p"}')
        process, terminal = self.open_terminal("yt.html")
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("yt-dlp", preview)
        self.assertRegex(preview, r"清晰度\s+720p")
        os.write(terminal, b"q\n")
        self.assertEqual(process.wait(timeout=10), 0)
        self.config.write_text("{}")
        process, terminal = self.open_terminal("yt.html")
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("yt-dlp", preview)
        self.assertIn("720p", preview)
        self.assertIn("1080p", preview)
        os.write(terminal, b"1\n")
        choices = self.read_terminal(terminal, "编号（回车返回）")
        medium = re.search(r"(\d+)\. 720p", choices)
        self.assertIsNotNone(medium, choices)
        os.write(terminal, medium[1].encode() + b"\n")
        self.read_terminal(terminal, "[回车] 开始下载")
        self.assertFalse(any(path.endswith(".ts") for path in self.server.requests))
        os.write(terminal, b"\n")
        transcript = self.read_terminal(terminal, timeout=25)
        self.assertEqual(process.wait(timeout=10), 0, transcript)
        self.assertIn("已确认实际清晰度: 720p", transcript)
        self.assertTrue(any(path.startswith("/medium") and path.endswith(".ts") for path in self.server.requests))
        self.assertFalse(any(path.startswith("/high") and path.endswith(".ts") for path in self.server.requests))

    def test_terminal_browser_discovery_blocks_playback_before_confirmation(self):
        if importlib.util.find_spec("playwright") is None:
            self.skipTest("此环境未安装 Playwright")
        self.server.browser_only = True
        self.server.direct_bytes = (self.site / "real.mp4").read_bytes()
        (self.site / "player.html").write_text(
            '<html><head><title>在线播放</title></head><body><h1></h1>'
            '<svg><title>Play button</title></svg><video autoplay muted></video><script>'
            'document.querySelector("h1").textContent = "Browser lesson";'
            'document.querySelector("video").src = "/cl" + "ip.mp4";'
            '</script></body></html>'
        )
        target = self.directory / "preview-only"
        process, terminal = self.open_terminal("player.html", download_dir=target)
        preview = self.read_terminal(terminal, "[回车] 开始下载", timeout=25)
        self.assertIn("browser", preview)
        self.assertIn(str(target / "Browser lesson.mp4"), preview)
        self.assertIn("原始文件", preview)
        self.assertEqual(self.server.ranges, ["bytes=0-65535", "bytes=0-0"])
        self.assertFalse(target.exists())
        os.write(terminal, b"q\n")
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertEqual(self.server.ranges, ["bytes=0-65535", "bytes=0-0"])
        self.assertFalse(target.exists())

    def test_terminal_equivalent_browser_fallback_and_quality_reconfirmation(self):
        if importlib.util.find_spec("playwright") is None:
            self.skipTest("此环境未安装 Playwright")
        self.make_hls_quality("medium", 720)
        self.make_hls_quality("high", 1080)
        lower = "#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720\nmedium.m3u8\n"
        higher = "#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1920x1080\nhigh.m3u8\n"
        (self.site / "master.m3u8").write_text("#EXTM3U\n" + lower + higher)
        self.server.reject_native_segment = "/medium1.ts"

        shutil.copyfile(self.site / "medium.m3u8", self.site / "renamed.m3u8")
        for action in ("equivalent", "renamed", "cancel", "accept"):
            with self.subTest(action=action):
                self.server.browser_master = None if action == "equivalent" else "#EXTM3U\n" + higher
                if action == "renamed":
                    self.server.browser_master = "#EXTM3U\n" + lower.replace("medium", "renamed") + higher
                height = 720 if action in ("equivalent", "renamed") else 1080
                self.server.browser_requests.clear()
                work = self.directory / action
                work.mkdir()
                final = work / "chosen.mp4"
                before = b"existing output"
                final.write_bytes(before)
                process, terminal = self.open_terminal("master.m3u8", download_dir=work)
                self.read_terminal(terminal, "[回车] 开始下载")
                os.write(terminal, b"1\n")
                self.read_terminal(terminal, "编号（回车返回）")
                os.write(terminal, b"1\n")
                self.read_terminal(terminal, "[回车] 开始下载")
                os.write(terminal, b"3\n")
                self.read_terminal(terminal, "文件或目录")
                os.write(terminal, os.fsencode(final) + b"\n")
                self.assertIn("已有目标", self.read_terminal(terminal, "[回车] 开始下载"))
                os.write(terminal, b"\n")

                if action != "equivalent":
                    pending = self.read_terminal(terminal, "[回车] 开始下载", timeout=30)
                    self.assertIn("回落需要重新确认", pending)
                    self.assertRegex(pending, rf"720p[^\r\n]*→ {height}p")
                    self.assertFalse(any(path.endswith(".ts") for path in self.server.browser_requests))
                    self.assertEqual(final.read_bytes(), before)
                    self.assertTrue(list(work.rglob("seg_*.ts")))
                    os.write(terminal, b"q\n" if action == "cancel" else b"\n")
                transcript = self.read_terminal(terminal, timeout=30)
                self.assertEqual(process.wait(timeout=10), 0, transcript)
                if action == "cancel":
                    self.assertIn("已取消下载", transcript)
                    self.assertEqual(final.read_bytes(), before)
                    self.assertTrue(list(work.rglob("seg_*.ts")))
                    self.assertFalse(any(path.endswith(".ts") for path in self.server.browser_requests))
                else:
                    self.assertIn(f"已确认实际清晰度: {height}p", transcript)
                    self.assertIn("实际引擎: browser", transcript)
                    self.assertNotIn("回落需要重新确认", transcript)
                    self.assertNotEqual(final.read_bytes(), before)

    def test_terminal_direct_lost_range_waits_for_new_confirmation(self):
        self.server.direct_bytes *= 12
        self.server.direct_mode = "ignore"
        process, terminal = self.open_terminal("clip.mp4")
        preview = self.read_terminal(terminal, "[回车] 开始下载")
        self.assertIn("直链 Range", preview)
        os.write(terminal, b"2\n")
        self.read_terminal(terminal, "并发数")
        os.write(terminal, b"2\n")
        self.read_terminal(terminal, "限速目标")
        os.write(terminal, b"\n")
        self.read_terminal(terminal, "[回车] 开始下载")
        os.write(terminal, b"\n")
        reconfirm = self.read_terminal(terminal, "[回车] 继续")
        self.assertIn("回落需要重新确认", reconfirm)
        self.assertEqual(self.server.ranges.count(None), 1)
        os.write(terminal, b"q\n")
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertEqual(self.server.ranges.count(None), 1)
        self.assertFalse(list(self.directory.glob("*.mp4")))

    def test_local_installed_ytdlp_download(self):
        result = self.cli("real.mp4", engine="yt-dlp")
        if result.returncode == 1 and "未找到 yt-dlp" in result.stdout + result.stderr:
            self.skipTest("此环境未安装 yt-dlp")
        self.check_exit(result, 0)
        self.assertIn("实际引擎: yt-dlp", result.stdout)
        self.assertIn("未知期望时长", result.stdout)
        self.assertEqual(self.output.read_bytes(), (self.fixture / "real.mp4").read_bytes())

    def test_local_browser_transport_with_restricted_native_access(self):
        self.server.browser_only = True
        (self.site / "browser.html").write_text(
            '<html><body><script>window.player = {currentSrc: () => '
            'location.origin + "/index.m3u8"};</script></body></html>'
        )
        result = self.cli("browser.html", engine="browser")
        if any(reason in result.stdout + result.stderr for reason in
               ("需要 playwright", "启动 Chrome 失败")):
            self.skipTest("此环境未安装 Playwright 或 Chrome")
        self.check_exit(result, 0)
        self.assertIn("改用浏览器传输层重试", result.stdout)
        self.assertIn("实际引擎: browser", result.stdout)
        self.assertIn("video=True audio=True", result.stdout)

    def test_browser_second_candidate_keeps_the_requested_output(self):
        (self.site / "browser.html").write_text(
            '<html><script>window.player = {currentSrc: () => location.origin + "/missing.m3u8", '
            'src: () => location.origin + "/index.m3u8"};</script></html>'
        )
        result = self.cli("browser.html", engine="browser",
                          env={"VDL_DOWNLOAD_DIR": str(self.directory / "defaults")})
        self.check_exit(result, 0)
        self.assertTrue(self.output.is_file(), result.stdout)
        self.assertFalse((self.directory / "defaults").exists())
        self.assertIn("实际引擎: native", result.stdout)

        self.output.unlink()
        self.server.requests.clear()
        result = self.cli("browser.html", "--candidate", "2", engine="browser",
                          env={"VDL_DOWNLOAD_DIR": str(self.directory / "defaults")})
        self.check_exit(result, 0)
        self.assertTrue(self.output.is_file(), result.stdout)
        self.assertNotIn("/missing.m3u8", self.server.requests)

    def test_browser_validation_failure_preserves_exit_two_and_stops_retry(self):
        manifest = self.site / "index.m3u8"
        manifest.write_text(manifest.read_text().replace("#EXTINF:2.000000", "#EXTINF:60.000000", 1))
        (self.site / "browser.html").write_text(
            '<html><script>window.player = {currentSrc: () => '
            'location.origin + "/index.m3u8"};</script></html>'
        )
        self.output.write_bytes(b"existing output")
        result = self.cli("browser.html", engine="browser")
        self.check_exit(result, 2)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertEqual(self.server.requests.count("/index0.ts"), 1)
        self.assertIn("校验未通过", result.stdout)

    def test_browser_fallback_does_not_swap_an_already_selected_source(self):
        shutil.copyfile(self.site / "index.m3u8", self.site / "alternative.m3u8")
        (self.site / "browser.html").write_text(
            '<html><script>window.player = {currentSrc: () => location.origin + "/index.m3u8", '
            'src: () => location.origin + "/alternative.m3u8"};</script></html>'
        )
        self.server.reject_segment = True
        self.output.write_bytes(b"existing output")
        result = self.cli("browser.html", engine="browser")
        self.check_exit(result, 1)
        self.assertIn("候选 #1 浏览器", result.stdout)
        self.assertNotIn("/alternative.m3u8", self.server.requests)
        self.assertEqual(self.output.read_bytes(), b"existing output")

    def test_browser_direct_stream_keeps_ranges_byte_exact(self):
        (self.site / "browser.html").write_text(
            '<html><script>window.player = {currentSrc: () => '
            'location.origin + "/clip.mp4"};</script></html>'
        )
        self.server.direct_bytes *= 9
        self.server.browser_only = True
        result = self.cli("browser.html", "--no-verify", "-c", "2", engine="browser")
        self.check_exit(result, 0)
        self.assertIn("实际引擎: browser", result.stdout)
        self.assertTrue(self.output.read_bytes() == self.server.direct_bytes)
        self.assertTrue(
            {"bytes=0-4194303", "bytes=4194304-8388607", "bytes=8388608-9437183"}.issubset(self.server.ranges)
        )

    @unittest.skipUnless(os.name == "posix", "使用 POSIX 信号")
    def test_browser_direct_interrupt_then_resume_is_byte_exact(self):
        (self.site / "browser.html").write_text(
            '<html><script>window.player = {currentSrc: () => '
            'location.origin + "/clip.mp4"};</script></html>'
        )
        self.server.browser_only = True
        self.server.direct_mode = "stall"
        with subprocess.Popen(
            self.command("browser.html", "--no-verify", "-c", "1", engine="browser"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True, env=self.environment(),
        ) as process:
            try:
                self.assertTrue(self.server.direct_stalled.wait(12))
                partial = self.directory / "video.mp4.parts" / "media.part"
                for _ in range(80):
                    if partial.exists() and partial.stat().st_size > 0:
                        break
                    threading.Event().wait(0.025)
                self.assertTrue(partial.exists() and partial.stat().st_size > 0)
                process.send_signal(signal.SIGINT)
                threading.Event().wait(0.15)
                self.server.release_direct.set()
                log, _ = process.communicate(timeout=12)
                self.assertEqual(process.returncode, 130, log)
            finally:
                self.server.release_direct.set()
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
        offset = partial.stat().st_size
        self.assertLess(offset, len(self.server.direct_bytes))
        self.assertFalse(self.output.exists())
        self.server.direct_mode = "valid"
        self.server.ranges.clear()
        result = self.cli("browser.html", "--no-verify", "-c", "1", engine="browser")
        self.check_exit(result, 0)
        self.assertIn(f"bytes={offset}-", self.server.ranges)
        self.assertTrue(self.output.read_bytes() == self.server.direct_bytes)

    def test_direct_does_not_publish_media_above_requested_height(self):
        self.output.write_bytes(b"existing output")
        result = self.cli("real.mp4", "-q", "100", "--no-verify")
        self.check_exit(result, 2)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertIn("清晰度", result.stdout + result.stderr)

    def test_failed_publish_preserves_existing_output_and_parts(self):
        self.output.write_bytes(b"existing output")
        result = self.cli_with_fault("index.m3u8", f"""
import errno, os, runpy, sys
real_replace = os.replace
def replace(source, target):
    if os.fspath(target) == {str(self.output)!r}:
        raise OSError(errno.ENOSPC, "simulated publish failure")
    return real_replace(source, target)
os.replace = replace
""")
        self.check_exit(result, 1)
        self.assertIn("磁盘空间不足", result.stdout)
        self.assertIn("释放空间", result.stdout)
        self.assertNotIn("未预期的错误", result.stdout)
        self.assertEqual(self.output.read_bytes(), b"existing output")
        self.assertEqual(len(list((self.directory / "video.mp4.parts").rglob("seg_*.ts"))), 3)

    def test_cleanup_failure_reports_files_without_failing_download(self):
        result = self.cli_with_fault("index.m3u8", """
import errno, os, runpy, sys
real_unlink = os.unlink
def unlink(path, *args, **kwargs):
    if os.path.basename(path) == "seg_000001.ts":
        raise PermissionError(errno.EACCES, "simulated cleanup failure")
    return real_unlink(path, *args, **kwargs)
os.unlink = unlink
""")
        self.check_exit(result, 0)
        self.assertTrue(self.output.is_file())
        self.assertIn("部分临时文件仍保留", result.stdout)
        self.assertTrue((self.directory / "video.mp4.parts/main/seg_000001.ts").is_file())


if __name__ == "__main__":
    unittest.main()
