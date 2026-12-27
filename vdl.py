#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vdl —— 通用流媒体下载与校验工具

支持形态：
  * 直接文件（mp4 / flv / webm，支持 Range 续传）
  * HLS（m3u8：master/media，ts 与 fMP4，AES-128 加密，BYTERANGE，
          DISCONTINUITY，EXT-X-MAP）
  * DASH（MPD：SegmentTemplate + SegmentTimeline / @duration，
          SegmentList，SegmentBase，音视频分离自动 mux）
  可选引擎：yt-dlp（对签名复杂的站点兜底）

设计原则：
  1. 只做“合法可得”的还原：不破解 DRM（Widevine/FairPlay/PlayReady），
     只处理公开分片与 AES-128 这类链路级加密。
  2. 下载完必须校验：段数、时长、音画同步、解码完整性、首尾帧。
  3. 外部依赖（ffmpeg/ffprobe/yt-dlp）全部做探测，缺失时降级而非崩溃。

用法：  python3 vdl.py -h
"""
from __future__ import annotations

import argparse
import dataclasses
import math
import os
import re
import sys
import time
import urllib.request
from collections.abc import Sequence
from typing import Literal

from vdl_core.batch import normalize_url, read_batch_file, select_batch_lines
from vdl_core.config import (
    CONFIG_PATH, config_path, DEFAULT_CONCURRENCY, DEFAULT_DOWNLOAD_DIR, DEFAULT_QUALITY, DEFAULT_VERIFY,
    init_config, load_config, VERIFY_LEVELS,
)
from vdl_core.discovery import VideoCandidate
from vdl_core.results import VideoOutcome, VideoTotals
from vdl_core.terminal import (
    _C, dbg, elapsed_time, fail, human_size, human_time, info, log, menu, ok, paint, warn,
)
from vdl_core.engine import (
    _float, browser_ready, candidate_duration, candidate_indexes, candidate_label, clear_session,
    DashTrack, DownloadCancelled, DownloadPlan, ExpiredError, ExternalFormat, find_tool, find_ytdlp,
    load_session, MediaProbe, preview_address, quality_limit, run_browser_login, run_cmd, SelectionError,
    session_domain, session_expiry, session_summary, UnsupportedError, Variant, VDLError, verify_output,
    VerifyResult,
)
from vdl_core.task import (
    DownloadRequest, output_is_directory, Preview, preview_formats, preview_size, PreviewEdit, Reviewer,
    run_url, selected_height, TaskOptions,
)


# 保留已有 Python 调用方使用的下载、会话和媒体识别入口。
from vdl_core.discovery import extract_stream_urls
from vdl_core.engine import (
    BrowserClient, ChallengeRequiredError, LoginRequiredError, _select_manual_page, browser_sniff_media,
    filter_hls_renditions, manual_login_cookies, page_in_challenge,
    DirectSource, DiscoveredMedia, Downloader, FetchResponse, HttpClient, OutputError, Segment, TrackJob,
    active_session, build_plan, chrome_major, chrome_ua, detect_chrome_version, finalize, format_expiry,
    is_challenge_title, page_is_login_wall, plan_media, probe_direct, remux, save_session,
    session_cookie_header, session_short_cookies,
)
from vdl_core.task import download_native, get_workdir, process_native, process_ytdlp, resolve_output

__version__ = "1.11.0"


def parse_candidates(value: str) -> int | tuple[int | range, ...]:
    """解析页内视频编号或清单行号，空元组表示显式全选。"""
    if value.strip().lower() in ("a", "all", "全选"):
        return ()
    items = []
    message = "请输入从 1 开始的编号或范围（如 1,3-5），或输入 all 全选"
    for item in value.replace("，", ",").split(","):
        match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", item.strip())
        if not match:
            raise argparse.ArgumentTypeError(message)
        try:
            start = int(match[1])
            end = int(match[2]) if match[2] else start
        except ValueError:
            raise argparse.ArgumentTypeError(message) from None
        if not 1 <= start <= end:
            raise argparse.ArgumentTypeError(message)
        items.append(start if start == end else range(start, end + 1))
    numbers = tuple(dict.fromkeys(items))
    return numbers[0] if len(numbers) == 1 and isinstance(numbers[0], int) else numbers


def report_video_totals(totals: VideoTotals, unknown: int, elapsed: float) -> None:
    overview = []
    if totals.count:
        overview.append(f"视频成功 {totals.succeeded}/{totals.count}")
        if totals.count > totals.succeeded:
            overview.append(f"失败 {totals.count - totals.succeeded}")
    if unknown:
        overview.append(f"{unknown} 个地址的视频数未知")
    overview.extend(f"{scope} {n}" for scope, n in totals.saved.items())
    info(" · ".join(overview))
    details = [f"{state} {n}" for state, n in totals.checks.items()]
    if totals.saved:
        details.append("总大小未知" if totals.size is None else f"共 {human_size(totals.size)}")
    details.append(f"用时 {elapsed_time(elapsed)}")
    info(" · ".join(details))
    if len(totals.folders) == 1:
        info(f"保存位置: {next(iter(totals.folders))}")


def print_summary(path: str, probe: MediaProbe | None, verdict: VerifyResult | None) -> None:
    if probe is None:
        return
    print()
    print(paint("  ────────────────────────────────────────────", _C.DIM))
    print(f"  输出  {path}")
    print(f"  大小  {human_size(probe.size)}")
    print(f"  时长  {human_time(probe.duration)}")
    v = probe.first("video")
    a = probe.first("audio")
    if v:
        print(f"  视频  {v.codec} {v.width}x{v.height}".rstrip())
    if a:
        print(f"  音频  {a.codec} {a.sample_rate}Hz {a.channels}ch".rstrip())
    if verdict is not None:
        tail = f"{verdict.passed} 项通过"
        if verdict.warned:
            tail += paint(f"，{len(verdict.warned)} 项告警", _C.YEL)
        if verdict.failed:
            tail += paint(f"，{len(verdict.failed)} 项失败", _C.RED)
        print(f"  校验  {tail}")
    print(paint("  ────────────────────────────────────────────", _C.DIM))


def preview_input(prompt: str) -> str:
    try:
        choice = input(prompt).strip()
    except EOFError as exc:
        raise DownloadCancelled from exc
    if choice.lower() == "q":
        raise DownloadCancelled
    return choice


def preview_choice(labels: Sequence[str], title: str) -> int | None:
    print(title)
    for index, label in enumerate(labels, 1):
        print(f"  {index}. {label}")
    while True:
        choice = preview_input("编号（回车返回）> ")
        if not choice:
            return None
        if choice.isdecimal() and len(choice) <= len(str(len(labels))):
            index = int(choice)
            if 1 <= index <= len(labels):
                return index - 1
        warn("请输入列表中的编号")


def preview_candidates(candidates: tuple[VideoCandidate, ...]) -> None:
    print(f"正文视频（{len(candidates)} 个）")
    for index, video in enumerate(candidates, 1):
        print(f"  {index}. {candidate_label(video)}")


def choose_videos(candidates: tuple[VideoCandidate, ...]) -> tuple[int, ...]:
    preview_candidates(candidates)
    print("输入编号或范围（如 1,3-5），或输入 a 全选")
    while True:
        choice = preview_input("编号（回车返回）> ")
        if not choice:
            return ()
        try:
            return candidate_indexes(parse_candidates(choice), len(candidates))
        except (argparse.ArgumentTypeError, SelectionError) as exc:
            warn(str(exc))


def preview_quality(video: Variant | DashTrack | ExternalFormat | None) -> str:
    height = selected_height(video)
    if height:
        bitrate = f" · {video.bandwidth / 1000:.0f}kbps" if video.bandwidth else ""
        return f"{height}p{bitrate}"
    if isinstance(video, Variant) and video.name:
        return video.name
    return "未知"


def preview_selected_quality(plan: DownloadPlan, quality: str) -> str:
    label = "原始文件" if plan.kind == "direct" else preview_quality(plan.selected_video)
    limit = quality_limit(quality)
    height = selected_height(plan.selected_video)
    if limit and not height:
        return f"{label}（下载后核对 {limit}p 上限）"
    if 0 < height < limit:
        return f"{label}（{limit}p 不可用）"
    return label


def preview_transfer(preview: Preview) -> PreviewEdit:
    concurrency = rate = None
    if preview.allow_concurrency:
        value = preview_input(f"并发数 1–32（当前 {preview.concurrency}，回车保留）> ")
        if value:
            if value.isascii() and value.isdecimal() and len(value) <= 2 and 1 <= int(value) <= 32:
                concurrency = int(value)
            else:
                warn("并发数应为 1–32，已保留原值")
    if preview.allow_rate:
        value = preview_input(f"限速目标 KiB/s（当前 {preview.rate_limit:g}，0 表示不限，回车保留）> ")
        if value:
            limit = _float(value, -1)
            if math.isfinite(limit * 1024) and limit >= 0:
                rate = limit
            else:
                warn("限速应为有限的非负数，已保留原值")
    return PreviewEdit(concurrency=concurrency, rate_limit=rate)


def preview_strategy(plan: DownloadPlan, engine: str, concurrency: int, concurrent: bool) -> str:
    if engine == "browser":
        return "浏览器串行传输"
    if plan.kind == "direct":
        if concurrent and concurrency > 1:
            return f"直链 Range，最多 {concurrency} 个连接"
        return "直链单连接"
    if plan.kind == "external":
        if concurrent and concurrency > 1:
            return f"yt-dlp 分片，最多 {concurrency} 路"
        return "yt-dlp 传输"
    if concurrent and concurrency > 1:
        return f"分片并发，最多 {concurrency} 路"
    return "分片单连接"


def preview_title(plan: DownloadPlan) -> str:
    if plan.candidates:
        video = plan.candidates[plan.candidate_index - 1]
        address = f"#{plan.candidate_index} {video.title or preview_address(video.url)}"
    else:
        address = preview_address(plan.source_url)
    return f"{plan.title} · {address}" if plan.title else address


class TerminalReviewer(Reviewer):
    def choose_videos(self, candidates):
        return choose_videos(candidates)

    def confirm_batch(self, plans, verify, quality):
        print(f"\n批量下载预览 · {len(plans)} 个视频 · 校验 {verify}")
        for plan in plans:
            label = preview_selected_quality(plan, quality)
            print(f"  #{plan.candidate_index} {plan.kind.upper()} · {label} · 大小 {preview_size(plan)}"
                  f" → {plan.output_path}")
        while preview_input("[回车] 确认下载   [q] 退出\n> "):
            warn("请输入当前菜单中的选项")

    def confirm_single_stream(self):
        print("\n回落需要重新确认：服务端不支持已选的并行 Range，将改为单连接")
        while preview_input("[回车] 继续   [q] 退出\n> "):
            warn("请输入当前菜单中的选项")

    def review(self, preview: Preview) -> PreviewEdit | Literal["confirm"]:
        if preview.error:
            warn(preview.error)
        plan, previous = preview.plan, preview.previous
        path, engine = plan.output_path, preview.engine
        allow_concurrency, allow_rate = preview.allow_concurrency, preview.allow_rate
        use_concurrency, use_rate = preview.concurrency, preview.rate_limit
        if previous is not None and (preview.changed_selection or preview.lost_concurrency or preview.lost_rate):
            print("\n回落需要重新确认")
            if preview.changed_selection:
                print(f"  候选或轨道   {preview_title(previous)} → {preview_title(plan)}")
                print(f"  清晰度       {preview_quality(previous.selected_video)} → {preview_quality(plan.selected_video)}")
            if preview.lost_concurrency:
                print(f"  并发         当前引擎无法兑现已选的 {preview.lost_concurrency} 路")
            if preview.lost_rate:
                print(f"  限速         当前引擎无法兑现已选的 {preview.lost_rate:g} KiB/s")

        videos = preview_formats(plan)
        quality = preview_selected_quality(plan, preview.quality)
        if len(videos) > 1:
            labels = tuple(dict.fromkeys(preview_quality(video) for video in videos))
            displayed = "、".join(labels[:6])
            quality += f"（可选 {displayed}{' 等' if len(labels) > 6 else ''}）"
        existing = "（已有目标，校验通过后更新）" if os.path.lexists(path) else ""
        current = plan.candidates[plan.candidate_index - 1] if plan.candidates else None
        seconds = plan.duration or (candidate_duration(current) if current else 0)
        duration = human_time(seconds) if seconds > 0 else "未知"
        size = preview_size(plan)
        strategy = preview_strategy(plan, engine, use_concurrency, allow_concurrency)
        if allow_rate:
            strategy += f" · 限速目标 {use_rate:g} KiB/s" if use_rate else " · 不限速"
        media_type = plan.kind.upper() if plan.kind != "external" else "媒体"
        print(f"\n下载预览 · {media_type} · {engine}\n"
              f"  视频       {preview_title(plan)}\n"
              f"  清晰度     {quality}\n"
              f"  时长       {duration}    大小 {size}\n"
              f"  下载策略   自动 · {strategy}\n"
              f"  下载校验   {preview.verify}\n"
              f"  保存到     {path}{existing}")
        options = ["[回车] 开始下载"]
        if preview.can_choose:
            preview_candidates(plan.candidates)
            options.append("[v] 选视频（可多选）")
            options.append("[a] 全选")
        if len(videos) > 1:
            options.append("[1] 选清晰度")
        if allow_concurrency or allow_rate:
            options.append("[2] 调整下载策略")
        options.extend(("[3] 改保存位置", "[q] 退出"))
        choice = preview_input(menu(options)).lower()
        if not choice:
            return "confirm"
        if choice == "2" and (allow_concurrency or allow_rate):
            return preview_transfer(preview)
        if choice == "3":
            value = preview_input("文件或目录（回车返回）> ")
            return PreviewEdit(output=os.path.expanduser(value) if value else None)
        if choice in ("v", "a") and preview.can_choose:
            indexes = (candidate_indexes((), len(plan.candidates)) if choice == "a"
                       else choose_videos(plan.candidates))
            return PreviewEdit(candidates=indexes)
        if choice == "1" and len(videos) > 1:
            index = preview_choice(tuple(preview_quality(video) for video in videos), "可用清晰度")
            return PreviewEdit(format_id=index + 1 if index is not None else None)
        warn("请输入当前菜单中的选项")
        return PreviewEdit()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

EPILOG = """\
示例
  1) 在终端输入单个 URL，解析并确认后下载
       python3 vdl.py "https://example.com/video.m3u8"
     在终端跳过确认直接下载
       python3 vdl.py "https://example.com/video.m3u8" --yes

  2) 带上播放所需的请求上下文（最常见的失败原因）
       python3 vdl.py "https://example.com/x/index.m3u8" \\
           --referer "https://example.com/play" \\
           --cookie "sid=abc123; uid=42"

  3) 选清晰度 + 控制并发与限速（KiB/s）+ 输出到目录
       python3 vdl.py "URL" -q 720 -c 4 --rate-limit 2048 -o ./downloads/

  4) 只看看有什么清晰度/轨道，不下载
       python3 vdl.py "URL" --info

  5) 复杂站点交给 yt-dlp 兜底，下载完仍然做本地校验
       python3 vdl.py "URL" --engine yt-dlp

  6) 深度校验（额外抽首尾帧，检测纯色/绿屏）
       python3 vdl.py "URL" --verify deep

退出码
  0 = 成功或取消；1 = 解析、下载或发布目标失败；2 = 校验失败或另存缺段成品；130 = 用户中断
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vdl.py",
        description="通用流媒体下载 + 校验工具（HLS / DASH / 直链，支持 AES-128）",
        epilog=f"用户配置：{CONFIG_PATH}（可用 VDL_CONFIG 指定文件）\n\n" + EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("urls", nargs="*", help="视频地址（m3u8 / mpd / 直链 / 播放页）")
    p.add_argument("-a", "--batch-file", metavar="FILE",
                   help="读取 UTF-8 地址清单，每行一个 URL，- 表示标准输入")
    p.add_argument("--lines", type=parse_candidates, metavar="N[,N-M...]",
                   help="只处理清单指定行，如 2,5-7（从 1 起，空行和注释也计入行号）")
    p.add_argument("-o", "--output",
                   help="输出文件或目录（覆盖 VDL_DOWNLOAD_DIR 及配置，内置目录 ~/Downloads）")
    p.add_argument("-q", "--quality", default=DEFAULT_QUALITY,
                   help="清晰度 best/worst 或高度上限如 1080/720p（默认 %(default)s）")
    p.add_argument("-c", "--concurrency", type=int, default=DEFAULT_CONCURRENCY,
                   help="分片并发数（默认 %(default)s）")
    p.add_argument("--rate-limit", type=float, default=0, metavar="KIBPS",
                   help="全局限速，单位 KiB/s（默认不限）")

    g = p.add_argument_group("请求上下文（403 时优先改这里）")
    g.add_argument("--referer")
    g.add_argument("--origin")
    g.add_argument("--user-agent")
    g.add_argument("-H", "--header", action="append", default=[],
                   metavar="'Name: Value'", help="附加请求头，可重复")
    g.add_argument("--cookie", help="Cookie 字符串: 'a=1; b=2'")
    g.add_argument("--cookie-file", help="Netscape cookies.txt 或 JSON")
    g.add_argument("--insecure", action="store_true", help="跳过 TLS 证书校验")
    g.add_argument(
        "--proxy",
        help="HTTP(S) 代理，如 http://127.0.0.1:7890；auto = 用系统/环境变量里的代理",
    )
    g.add_argument("--timeout", type=float, default=30.0, help="单请求超时秒（默认 30）")
    g.add_argument("--retries", type=int, default=3, help="单请求重试次数（默认 3）")

    g2 = p.add_argument_group("引擎与校验")
    g2.add_argument("--engine", choices=["auto", "native", "yt-dlp", "browser"], default="auto",
                    help="auto=内置解析失败回落 yt-dlp；browser=用本机 Chrome 取流（JS/证书/指纹被拦时用）")
    g2.add_argument("--info", action="store_true", help="只列出清晰度/轨道，不下载")
    g2.add_argument("--yes", action="store_true", help="跳过下载预览和确认")
    g2.add_argument("--no-verify", action="store_true", help="跳过下载后校验")
    g2.add_argument("--verify", choices=VERIFY_LEVELS, default=DEFAULT_VERIFY,
                    help="下载校验级别（默认 %(default)s），独立复验默认 full")
    g2.add_argument("--verify-file", metavar="PATH", nargs="+", action="extend",
                    help="只复验一个或多个已有媒体文件，可配合 --verify 使用")
    g2.add_argument("--ffmpeg", help="ffmpeg 路径（也可用 VDL_FFMPEG 环境变量）")
    g2.add_argument("--ffprobe", help="ffprobe 路径（缺失时回退解析 ffmpeg -i）")

    g3 = p.add_argument_group("下载控制")
    g3.add_argument("--workdir", help="分片临时目录的父目录（默认使用 <输出>.parts 缓存）")
    g3.add_argument("--keep-parts", action="store_true", help="保留下载的分片")
    g3.add_argument("--no-resume", action="store_true", help="不续传，强制重新下载")
    g3.add_argument("--max-failures", type=int, default=8, help="单轨允许失败的分片数")
    g3.add_argument("--allow-partial", action="store_true", help="有失败分片也继续合并")
    g3.add_argument("--max-segments", type=int, default=0, metavar="N",
                    help="只下载每轨前 N 段（连通性/自测用，默认全部）")
    selection = g3.add_mutually_exclusive_group()
    selection.add_argument("--candidate", type=parse_candidates, default=0, metavar="N[,N-M...]",
                           help="按页面编号选择视频，如 1,3-5（从 1 开始）")
    selection.add_argument("--all", dest="candidate", action="store_const", const=(),
                           help="下载本页全部正文视频，多项下载时 -o 须指定目录")
    g4 = p.add_argument_group("浏览器引擎（--engine browser）")
    g4.add_argument("--browser-headful", action="store_true",
                    help="显示 Chrome 窗口（默认无头；被反爬拦截时可试试有头）")
    g4.add_argument("--browser-profile",
                    help="复用本机 Chrome 的用户数据目录（继承 Cookie/扩展/代理设置）")
    g4.add_argument("--browser-cdp", metavar="URL",
                    help="附加到已开调试端口的 Chrome，如 http://127.0.0.1:9222")
    g4.add_argument("--browser-manual", action="store_true",
                    help="打开独立 Chrome 窗口，人工完成 Cloudflare 验证/登录后继续本次任务（自动使用浏览器引擎）")
    g4.add_argument("--browser-relax", action="store_true",
                    help="关闭同源策略限制（跨域取流被 CORS 拦住时用）")
    g4.add_argument("--browser-login", action="store_true",
                    help="打开有头窗口完成登录，保存该站会话后退出")
    g4.add_argument("--browser-logout", action="store_true",
                    help="删除该站会话快照（位置参数传 URL 或域名）")
    g4.add_argument("--no-login", action="store_true",
                    help="需要登录或人机验证时不自动打开浏览器窗口（非 TTY 默认如此）")
    g4.add_argument("--session-status", action="store_true",
                    help="查看该站会话快照（主域、导出时间、最早到期），不下载")
    g3.add_argument("-v", "--verbose", action="store_true", help="打印调试日志")
    g3.add_argument("--version", action="version", version=f"vdl {__version__}")
    setup = p.add_argument_group("本地设置（单独使用，无需 URL）")
    setup.add_argument("--doctor", action="store_true", help="查看实际入口、默认设置和本机依赖")
    setup.add_argument("--init-config", action="store_true", help="创建默认配置模板，保留已有文件")
    return p


def resolve_proxy(raw: str | None) -> str | None:
    """把 --proxy auto/system/env 解析成实际代理地址；普通值原样返回。"""
    if not raw:
        return None
    if raw.strip().lower() not in ("auto", "system", "env"):
        return raw
    try:
        proxies = urllib.request.getproxies()
    except Exception:  # noqa: BLE001
        proxies = {}
    found = proxies.get("https") or proxies.get("http")
    if found:
        info(f"--proxy auto：使用系统/环境代理 {found}")
    else:
        warn("--proxy auto：没有查到系统/环境代理，按直连处理")
    return found


def verify_files(args) -> int:
    try:
        ffmpeg = find_tool("ffmpeg", args.ffmpeg)
        ffprobe = find_tool("ffprobe", args.ffprobe)
    except VDLError as exc:
        fail(str(exc))
        return 1
    info(f"本地复验（{args.verify}）。没有源清单，无法核对分片、期望时长和原始轨道。")
    total = len(args.verify_file)
    failed = incomplete = 0
    for index, name in enumerate(args.verify_file, 1):
        path = os.path.abspath(os.path.expanduser(name))
        info(f"[{index}/{total}] {path}")
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            fail("需要可读取的本地文件")
            incomplete += 1
            continue
        try:
            verdict = verify_output(path, None, ffmpeg, ffprobe, args.verify)
        except (VDLError, OSError) as exc:
            fail(f"复验未完成，{exc}")
            incomplete += 1
            continue
        print(verdict.render())
        print_summary(path, verdict.probe, verdict)
        if verdict.failed:
            failed += 1
        elif verdict.degraded:
            incomplete += 1
    passed = total - incomplete - failed
    info(f"本地复验 {total} 个文件，{passed} 通过，{incomplete} 未完成，{failed} 失败")
    return 2 if failed else 1 if incomplete else 0


def create_user_config() -> int:
    try:
        path = init_config()
    except FileExistsError as exc:
        fail(f"路径已被占用，未覆盖 {os.path.abspath(exc.filename)}")
        return 1
    except OSError as exc:
        fail(f"无法创建配置文件 {os.path.abspath(config_path())}（{exc.strerror}）")
        return 1
    ok(f"已创建 {os.path.abspath(path)}")
    info("可编辑 download_dir、concurrency、quality 和 verify，运行 vdl --doctor 核对设置。")
    return 0


def check_media_tool(name: str) -> bool:
    path = find_tool(name)
    if not path:
        warn(f"未找到 {name}")
        return False
    try:
        rc, out, _ = run_cmd([path, "-version"], timeout=5)
    except (OSError, VDLError):
        rc, out = 1, ""
    match = re.match(rf"{name} version (\S+)", out)
    if rc or not match:
        warn(f"{name} 版本检查失败，路径 {path}")
        return False
    ok(f"{name} {match[1]}  {path}")
    return True


def doctor() -> int:
    info(f"vdl {__version__}  {os.path.realpath(__file__)}")
    info(f"Python {sys.version.split()[0]}  {sys.executable}")
    path = config_path()
    info(f"配置文件 {os.path.abspath(path)}")
    notices: list[str] = []
    settings = load_config(notices.append, warn_missing=False)
    if not notices and not os.path.exists(path):
        info("尚未创建，可用 vdl --init-config 生成模板。")
    for notice in notices:
        warn(notice)
    directory = os.path.abspath(str(settings.get("output", DEFAULT_DOWNLOAD_DIR)))
    source = "配置文件" if "output" in settings else "内置"
    if os.environ.get("VDL_DOWNLOAD_DIR"):
        source = "VDL_DOWNLOAD_DIR"
    info(f"下载目录 {directory}（{source}）")
    invalid_dir = os.path.lexists(directory) and not os.path.isdir(directory)
    if invalid_dir:
        warn("下载目录已被其他文件占用，请修改默认目录。")
    for key, label, default in (("concurrency", "并发", DEFAULT_CONCURRENCY),
                                ("quality", "清晰度", DEFAULT_QUALITY),
                                ("verify", "下载校验", DEFAULT_VERIFY)):
        source = "配置文件" if key in settings else "内置"
        info(f"默认{label} {settings.get(key, default)}（{source}）")

    ffmpeg_ok = check_media_tool("ffmpeg")
    if not ffmpeg_ok:
        warn("封装和解码校验需要 ffmpeg，请检查安装或设置 VDL_FFMPEG。")
    if not check_media_tool("ffprobe") and ffmpeg_ok:
        info("缺少 ffprobe 时可用 ffmpeg 探测媒体。")
    info(f"可选 yt-dlp {'已找到' if find_ytdlp() else '未找到'}")
    info(f"可选 Playwright {'可导入' if browser_ready() else '不可导入'}（未启动浏览器）")
    return 1 if notices or invalid_dir or not ffmpeg_ok else 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    tokens = sys.argv[1:] if argv is None else argv
    if tokens == ["--init-config"]:
        return create_user_config()
    if tokens == ["--doctor"]:
        return doctor()
    notices: list[str] = []
    if not any(token.partition("=")[0] == "--verify-file" for token in tokens):
        parser.set_defaults(**load_config(notices.append))
    args = parser.parse_args(tokens)
    if args.init_config or args.doctor:
        parser.error("--init-config 和 --doctor 需分别单独使用")
    if args.verify_file:
        if any("://" in name for name in args.verify_file):
            parser.error("--verify-file 需要本地文件路径，不能使用 URL")
        allowed = {"verify_file", "verify", "ffmpeg", "ffprobe", "urls"}
        if args.urls or any(value != parser.get_default(key) for key, value in vars(args).items()
                            if key not in allowed):
            parser.error("--verify-file 只可搭配 --verify、--ffmpeg 和 --ffprobe")
        try:
            return verify_files(args)
        except KeyboardInterrupt:
            warn("已中断")
            return 130
    if args.browser_manual:
        if any((args.browser_cdp, args.browser_profile, args.browser_login,
                args.browser_logout, args.session_status)):
            parser.error("--browser-manual 不能与 --browser-cdp、--browser-profile 或会话管理命令同时使用")
        if args.engine in ("native", "yt-dlp"):
            parser.error("--browser-manual 需要浏览器引擎，不能搭配 --engine native/yt-dlp")
        if (args.batch_file is not None or args.lines is not None
                or not args.urls or len(args.urls) != 1):
            parser.error("--browser-manual 仅支持单个 URL，不能用于批量清单")
        args.engine = "browser"
    if args.lines is not None and args.batch_file is None:
        parser.error("--lines 需要配合 -a/--batch-file 使用")
    if args.batch_file is not None:
        if args.urls or args.browser_login or args.browser_logout or args.session_status:
            parser.error("--batch-file 不能与位置 URL 或会话管理命令混用")
        try:
            entries = read_batch_file(args.batch_file)
            if args.lines is not None:
                entries = select_batch_lines(entries, args.lines)
        except ValueError as exc:
            parser.error(str(exc))
    elif args.urls:
        entries = list(enumerate(args.urls, 1))
    else:
        parser.error("请输入视频地址或使用 --batch-file 指定清单")
    total = len(entries)
    batch_mode = args.batch_file is not None or total > 1
    if total > 1 and not args.info and args.output and not output_is_directory(args.output):
        parser.error("多个 URL 的 -o 需要指定目录，新目录请在末尾加 /")
    args.interactive = (not batch_mode and len(tokens) == 1 and not args.yes and not args.info
                        and sys.stdin.isatty() and sys.stdout.isatty())
    if args.max_segments < 0:
        parser.error("--max-segments 必须是非负整数")
    if args.verbose:
        os.environ["VDL_DEBUG"] = "1"
    args.tty = sys.stdin.isatty() and sys.stdout.isatty()

    if args.browser_login:
        run_browser_login(normalize_url(args.urls[0]), args)
        return 0
    if args.browser_logout:
        raw = args.urls[0]
        target = normalize_url(raw) if "://" in raw else raw
        removed = clear_session(target)
        if removed:
            info(f"已删除会话：{removed}")
        else:
            warn(f"没有找到该站会话：{target}")
        return 0
    if args.session_status:
        raw = args.urls[0]
        target = normalize_url(raw) if "://" in raw else raw
        session = load_session(target)
        if not session:
            warn(f"没有 {session_domain(target) or target} 的会话快照")
            return 1
        for line in session_summary(session):
            info(line)
        return 0

    for message in notices:
        print(f"[!] {message}", file=sys.stderr)

    ffmpeg = find_tool("ffmpeg", args.ffmpeg)
    ffprobe = find_tool("ffprobe", args.ffprobe) if not args.ffmpeg or args.ffprobe else None
    if ffprobe is None and args.ffprobe is None:
        ffprobe = find_tool("ffprobe")
    if ffmpeg is None:
        warn("未找到 ffmpeg：分片将无法封装，校验也会降级。可用 --ffmpeg 指定路径。")
    if ffprobe is None:
        warn("未找到 ffprobe：将回退解析 `ffmpeg -i` 的输出。")
    dbg(f"ffmpeg={ffmpeg} ffprobe={ffprobe}")

    if getattr(args, "engine", None) == "browser":
        try:
            import playwright  # noqa: F401
        except ImportError:
            fail("浏览器引擎需要 playwright，先安装：.venv/bin/pip install playwright")
            return 1

    if getattr(args, "proxy", None):
        args.proxy = resolve_proxy(args.proxy)
    if getattr(args, "referer", None):
        args.referer = normalize_url(args.referer)
    options = TaskOptions(**{f.name: getattr(args, f.name) for f in dataclasses.fields(TaskOptions)})
    reviewer = TerminalReviewer() if args.interactive else None
    overall = 0
    started = time.monotonic()
    totals = VideoTotals()
    unknown = 0
    failed_inputs: dict[int, tuple[int, ...]] = {}
    for idx, (source_number, raw_url) in enumerate(entries, 1):
        url = normalize_url(raw_url)
        if url != raw_url:
            warn("检测到 URL 里的 shell 转义符，已自动还原（终端粘贴常见）")
        if batch_mode:
            print()
            try:
                label = f"清单第 {source_number} 行" if args.batch_file is not None else preview_address(url)
            except ValueError:
                fail(f"第 {source_number} 个地址格式无效")
                failed_inputs[source_number] = ()
                unknown += 1
                overall = max(overall, 1)
                continue
            completed = idx - 1 - len(failed_inputs)
            status = f"已完成 {completed} · 失败 {len(failed_inputs)} · 等待 {total - idx}"
            log(paint(f"[{idx}/{total}] {label} · {status}", _C.BOLD + _C.BLU))
        session = load_session(url)
        if session:
            expiry = session_expiry(session)
            if expiry is not None:
                left = expiry - time.time()
                if left <= 0:
                    warn(f"{session.get('host')} 的会话快照已过期，按未登录处理；"
                         "可运行 vdl --browser-login 刷新")
                elif left < 3 * 86400:
                    warn(f"{session.get('host')} 的会话快照将在 "
                         f"{left / 86400:.1f} 天后过期，建议重新登录")
            dbg(f"会话: {session.get('host')}（{len(session.get('cookies') or [])} 个 cookie）")
        request = DownloadRequest(url, reviewer=reviewer)
        failed_candidates = ()
        result = None
        try:
            if not args.info:
                info("解析中…")
            result = run_url(request, options, ffmpeg, ffprobe)
            result.report(None if batch_mode else time.monotonic() - started)
            rc = result.exit_code
            failed_candidates = result.failed_candidates
            if result.videos:
                for video in result.videos:
                    totals.add(video)
            elif batch_mode and not args.info:
                totals.add(result.outcome())
        except DownloadCancelled:
            info("已取消下载")
            rc = 0
        except UnsupportedError as exc:
            fail(str(exc))
            rc = 1
        except ExpiredError as exc:
            fail(str(exc))
            fail("提示: 用 --referer/--cookie 补齐播放上下文，或加 --engine yt-dlp")
            rc = 1
        except VDLError as exc:
            fail(str(exc))
            rc = 1
        except KeyboardInterrupt:
            warn("已中断")
            return 130
        except Exception as exc:  # noqa: BLE001
            fail(f"未预期的错误: {type(exc).__name__}: {exc}")
            if os.environ.get("VDL_DEBUG"):
                import traceback

                traceback.print_exc()
            rc = 1
        if rc != 0:
            if result is None and batch_mode and not args.info:
                if request.plan is None:
                    unknown += 1
                else:
                    totals.add(VideoOutcome())
            failed_inputs[source_number] = failed_candidates
            overall = max(overall, rc)
    if batch_mode:
        action = "查询" if args.info else "下载"
        info(f"{action}结果 {total - len(failed_inputs)}/{total} 个地址成功")
    if not args.info and (batch_mode or totals.count):
        report_video_totals(totals, unknown, time.monotonic() - started)
    if batch_mode and failed_inputs:
        label = "清单失败行号" if args.batch_file is not None else "失败的输入编号"
        warn(f"{label} " + ",".join(map(str, failed_inputs)))
        if args.batch_file is not None:
            info("按原清单和页内顺序重试。顺序有变化时先用 --info 核对编号")
            whole = [str(n) for n, videos in failed_inputs.items() if not videos]
            if whole:
                info("保留原选集，重试整行可用 --lines " + ",".join(whole))
            for number, videos in failed_inputs.items():
                if videos:
                    info(f"重试本行失败项，选择参数改为 --lines {number} --candidate "
                         + ",".join(map(str, videos)))
    return overall


if __name__ == "__main__":
    sys.exit(main())
