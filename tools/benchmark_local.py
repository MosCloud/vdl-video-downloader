#!/usr/bin/env python3
"""Compare vdl revisions on synthetic media with the same loopback server."""

from __future__ import annotations

import argparse
from functools import partial, wraps
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time


MIB = 1024 * 1024
RESULT = "VDL_BENCHMARK "


def worker(root, url, engine, destination):
    sys.path.insert(0, root)
    import vdl
    if (Path(root) / "vdl_core/task.py").is_file():
        from vdl_core import task
    else:
        task = vdl  # 仍可测量拆分前的版本。

    stages = {stage: 0.0 for stage in ("plan", "download", "mux", "verify")}
    active = set()

    def measure(owner, name, stage):
        original = getattr(owner, name)

        @wraps(original)
        def timed(*args, **kwargs):
            if stage in active:
                return original(*args, **kwargs)
            active.add(stage)
            start = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                stages[stage] += time.perf_counter() - start
                active.remove(stage)

        setattr(owner, name, timed)

    measure(task, "build_plan", "plan")
    probe_owner = task if hasattr(task, "probe_direct") else task.Downloader
    measure(probe_owner, "probe_direct", "download")
    measure(task.Downloader, "download_direct", "download")
    measure(task.Downloader, "download_track", "download")
    measure(task, "finalize", "mux")
    measure(task, "verify_output", "verify")
    start = time.perf_counter()
    code = vdl.main([url, "--engine", engine, "--verify", "full", "-o", destination])
    print(RESULT + json.dumps({
        "vdl_version": vdl.__version__, "wall_seconds": time.perf_counter() - start,
        "stages_seconds": stages,
    }))
    return code


class FixtureHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/chrome-") and not self.headers.get("Sec-Fetch-Mode"):
            self.send_error(403)
            return
        try:
            # Direct fixtures deliberately ignore Range to measure the full-response path.
            super().do_GET()
        except (ConnectionResetError, BrokenPipeError):
            pass

    def log_message(self, format, *args):
        pass


def make_fixtures(root, ffmpeg, mib, seconds, segment_seconds):
    source = root / "basic.mp4"
    subprocess.run([
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
        "-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "2",
        *(["-preset", "veryfast"] if seconds > 12 else []),
        "-g", "48", "-sc_threshold", "0", "-c:a", "aac", source,
    ], check=True)
    subprocess.run([
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-i", source, "-c", "copy",
        "-hls_time", str(segment_seconds), "-hls_list_size", "0", "-f", "hls", root / "index.m3u8",
    ], check=True)
    (root / "chrome-index.m3u8").write_bytes((root / "index.m3u8").read_bytes())
    direct = root / "padded.mp4"
    shutil.copyfile(source, direct)
    with direct.open("ab") as output:
        # A valid ISO BMFF free box sets payload size while keeping decode work constant.
        output.write(struct.pack(">I4s", mib * MIB, b"free"))
        output.truncate(output.tell() + mib * MIB - 8)
    os.link(direct, root / "chrome-padded.mp4")
    for name, resource in (("hls", "chrome-index.m3u8"), ("direct", "chrome-padded.mp4")):
        (root / f"{name}.html").write_text(
            f'<html><body><script>window.player = {{currentSrc: () => '
            f'location.origin + "/{resource}"}};</script></body></html>',
            encoding="utf-8",
        )


def tree_rss(pid):
    output = subprocess.check_output(["ps", "-axo", "pid=,ppid=,rss="], text=True)
    rows = [tuple(map(int, line.split())) for line in output.splitlines() if line.strip()]
    descendants = {pid}
    while True:
        expanded = descendants | {child for child, parent, _ in rows if parent in descendants}
        if expanded == descendants:
            return sum(rss for child, _, rss in rows if child in descendants)
        descendants = expanded


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as content:
        while block := content.read(MIB):
            digest.update(block)
    return digest.hexdigest()


def measure_case(repo, url, engine, directory, name, timeout, ffprobe, seconds):
    destination = directory / f"{name}.mp4"
    log_path = directory / f"{name}.log"
    command = [sys.executable, "-B", __file__, "--worker", repo, url, engine, destination]
    peak = 0
    with log_path.open("wb") as log:
        with subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                              env={**os.environ, "no_proxy": "127.0.0.1,localhost"}) as process:
            deadline = time.monotonic() + timeout
            while process.poll() is None:
                peak = max(peak, tree_rss(process.pid))
                if time.monotonic() > deadline:
                    process.terminate()
                    raise TimeoutError(name)
                time.sleep(0.05)
    log = log_path.read_text(encoding="utf-8", errors="replace")
    if process.returncode:
        raise RuntimeError(f"{name} failed ({process.returncode})\n{log}")
    timing = next(json.loads(line[len(RESULT):]) for line in log.splitlines() if line.startswith(RESULT))
    if f"实际引擎: {engine}" not in log or "全量解码无错误" not in log:
        raise RuntimeError(f"{name} did not use {engine} and finish full decode")
    duration = None
    if ffprobe:
        probe = json.loads(subprocess.check_output([
            ffprobe, "-v", "error", "-show_entries", "stream=codec_type:format=duration",
            "-of", "json", destination,
        ], text=True))
        tracks = {stream["codec_type"] for stream in probe["streams"]}
        duration = float(probe["format"]["duration"])
        if {"video", "audio"} - tracks or abs(duration - seconds) > 1.5:
            raise RuntimeError(f"{name} has tracks {tracks} and duration {duration}")
    return {
        **timing, "peak_tree_rss_kib": peak, "output_bytes": destination.stat().st_size,
        "output_sha256": sha256(destination), "exit_code": process.returncode,
        "actual_engine": engine, "decoded": True, "output_duration_seconds": duration,
    }


def benchmark(args):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg must be on PATH")
    cases = [
        ("native_hls", "native", "index.m3u8", False),
        ("native_direct", "native", "padded.mp4", True),
        ("chrome_hls", "browser", "hls.html", False),
        ("chrome_direct", "browser", "direct.html", True),
    ]
    with tempfile.TemporaryDirectory(prefix="vdl-perf-") as temporary:
        scratch = Path(temporary)
        fixtures = scratch / "fixtures"
        fixtures.mkdir()
        make_fixtures(fixtures, ffmpeg, args.mib, args.seconds, args.segment_seconds)
        input_segments = list(fixtures.glob("index*.ts"))
        direct = fixtures / "padded.mp4"
        known_hash = sha256(direct)
        runs = {}
        with ThreadingHTTPServer(("127.0.0.1", 0), partial(FixtureHandler, directory=fixtures)) as server:
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            try:
                for name, engine, route, byte_exact in cases:
                    runs[name] = []
                    for attempt in range(args.repeats):
                        url = f"http://127.0.0.1:{server.server_port}/{route}"
                        run = measure_case(args.source, url, engine, scratch, f"{name}-{attempt}",
                                           args.timeout, shutil.which("ffprobe"), args.seconds)
                        if byte_exact and run["output_sha256"] != known_hash:
                            raise RuntimeError(f"{name} did not deliver source bytes")
                        runs[name].append(run)
            finally:
                server.shutdown()
                server_thread.join()
        return {
            "host": platform.platform(), "python": platform.python_version(),
            "ffmpeg": subprocess.check_output([ffmpeg, "-version"], text=True).splitlines()[0],
            "source_vdl_sha256": sha256(Path(args.source) / "vdl.py"),
            "fixture_seconds": args.seconds, "hls_segments": len(input_segments),
            "hls_source_bytes": sum(segment.stat().st_size for segment in input_segments),
            "direct_source_bytes": direct.stat().st_size, "direct_source_sha256": known_hash,
            "repeats": args.repeats, "runs": runs,
        }


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        return worker(*sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=lambda path: str(Path(path).resolve()), default=os.getcwd())
    parser.add_argument("--mib", type=int, default=32, help="padding to append for direct transfer")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--seconds", type=int, default=12, help="duration of the decoded media")
    parser.add_argument("--segment-seconds", type=int, default=2, help="HLS target segment duration")
    parser.add_argument("--timeout", type=int, default=120, help="seconds allowed for each run")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if min(args.repeats, args.seconds, args.segment_seconds, args.timeout) < 1 or not 1 <= args.mib < 4096:
        parser.error("require positive durations and repeats, and 1 <= mib < 4096")
    report = json.dumps(benchmark(args), indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
    else:
        print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
