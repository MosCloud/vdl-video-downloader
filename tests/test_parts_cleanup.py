#!/usr/bin/env python3
"""分片临时目录清理逻辑的回归测试（不联网、不下载）。

覆盖四个分支：
  1. 下载+封装成功          → 删除 <输出>.parts
  2. 下载/封装失败          → 保留 <输出>.parts（否则续传无从谈起）
  3. 成功 + --keep-parts    → 保留
  4. 成功 + --no-resume     → 删除（--no-resume 只表示"不续传"，不该留垃圾）

跑法：  .venv/bin/python tests/test_parts_cleanup.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from vdl_core import task  # noqa: E402
from vdl_core.engine import DownloadPlan, Segment, TrackJob, VDLError  # noqa: E402


class DummyClient:
    """替代真实 HttpClient：清理逻辑与网络无关。"""

    def describe_route(self) -> str:
        return "直连（测试桩）"


def run_case(name: str, *, fail: bool, keep: bool = False, no_resume: bool = False) -> bool:
    """跑一个分支，返回"临时目录是否仍然存在"。"""
    tmp = tempfile.mkdtemp(prefix="vdlt_")
    out_path = os.path.join(tmp, "video.mp4")
    parts = out_path + ".parts"

    saved = {
        k: getattr(task, k, None)
        for k in ("make_client", "build_plan", "Downloader", "finalize")
    }
    try:
        task.make_client = lambda args, url=None: DummyClient()
        task.build_plan = lambda client, url, q, want_info=False, candidate=0: DownloadPlan(
            "hls",
            [
                TrackJob(
                    kind="muxed",
                    segments=[Segment(index=0, url="https://example.invalid/seg0.ts")],
                    duration=4.0,
                    label="main",
                )
            ],
            4.0,
            url,
        )
        class FakeDownloader:
            def __init__(self, client, workdir, **kwargs):
                self.workdir = workdir

            def download_track(self, track, refresher=None):
                d = os.path.join(self.workdir, "main")
                os.makedirs(d, exist_ok=True)
                seg = os.path.join(d, "seg_000000.ts")
                with open(seg, "wb") as fh:
                    fh.write(b"x" * 100)
                if fail:
                    raise VDLError("测试桩：模拟分片下载失败")
                return [seg]

        def fake_finalize(ffmpeg, plan, downloaded, out_path):
            with open(out_path, "wb") as fh:
                fh.write(b"y" * 200)
            return out_path

        task.Downloader = FakeDownloader
        task.finalize = fake_finalize

        try:
            args = task.TaskOptions(output=out_path, engine="native", concurrency=6, verify="quick",
                                    no_verify=True, keep_parts=keep, no_resume=no_resume)
            task.process_native("https://example.invalid/x.m3u8", args, None, None)
            exc = None
        except BaseException as e:  # noqa: BLE001
            exc = e

        left = os.path.isdir(parts)
        print(
            f"{name:<32} parts_left={left!s:<5} "
            f"output={os.path.exists(out_path)!s:<5} exc={type(exc).__name__ if exc else None}"
        )
        return left
    finally:
        for k, v in saved.items():
            if v is not None:
                setattr(task, k, v)
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    print("=== 分片清理逻辑回归 ===")
    checks = [
        ("成功 → 应删除 parts", run_case("成功", fail=False) is False),
        ("失败 → 应保留 parts（可续传）", run_case("失败", fail=True) is True),
        ("成功+--keep-parts → 应保留", run_case("成功+keep", fail=False, keep=True) is True),
        ("成功+--no-resume → 应删除", run_case("成功+no-resume", fail=False, no_resume=True) is False),
    ]
    print()
    for name, ok in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    failed = [n for n, ok in checks if not ok]
    print()
    print("全部通过" if not failed else f"{len(failed)} 项失败")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
