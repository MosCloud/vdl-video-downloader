"""CLI 与桌面 App 共用的下载任务。由调用方提供确认方式。"""
from __future__ import annotations

import copy
import dataclasses
import errno
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.parse
from collections.abc import Callable
from contextlib import contextmanager, ExitStack
from typing import Literal

from vdl_core import storage
from vdl_core.config import (
    DEFAULT_CONCURRENCY, DEFAULT_DOWNLOAD_DIR, DEFAULT_QUALITY, DEFAULT_VERIFY,
)
from vdl_core.discovery import _looks_like_media_url, VideoCandidate
from vdl_core.metadata import media_filename_stem
from vdl_core.results import TransferProgress, VideoOutcome
from vdl_core.terminal import dbg, elapsed_time, fail, human_size, human_time, info, log, ok, warn
from vdl_core.engine import (
    _float, _height, _int, _pick_dash_audio, active_session, browser_ready, browser_sniff_media,
    _ManualBrowserSession, ChallengeRequiredError,
    BrowserClient, build_plan, candidate_indexes, check_space, DashTrack, describe_candidates,
    DirectSource, DownloadCancelled, Downloader, DownloadPlan, ExternalAudioError, ExternalFormat,
    finalize, find_ytdlp, InsufficientSpace, LoginRequiredError, make_client, MediaProbe, OutputError, plan_media,
    preview_address, probe_direct, probe_media, quality_limit, RateLimiter, representation_identity,
    resolve_video, resource_identity, run_browser_login, run_ytdlp, SampleUnsupportedError,
    sanitize_filename, segment_path, select_variant, SelectionError, track_identity, TrackJob, UnsupportedError, Variant,
    VDLError, verify_output, VerifyResult, VideoBatch,
)


@dataclasses.dataclass
class TaskOptions:
    """入口提供的一次下载设置。引擎回落和交互调整只修改本次任务的副本。"""

    output: str | None = None
    quality: str = DEFAULT_QUALITY
    concurrency: int = DEFAULT_CONCURRENCY
    verify: str = DEFAULT_VERIFY
    engine: str = "auto"
    max_segments: int = 0
    rate_limit: float = 0
    max_failures: int = 8
    timeout: float = 30
    retries: int = 3
    candidate: int | tuple[int | range, ...] = 0
    workdir: str | None = None
    batch_file: str | None = None
    info: bool = False
    no_resume: bool = False
    keep_parts: bool = False
    allow_partial: bool = False
    no_verify: bool = False
    referer: str | None = None
    origin: str | None = None
    header: list[str] | None = None
    cookie: str | None = None
    cookie_file: str | None = None
    user_agent: str | None = None
    proxy: str | None = None
    insecure: bool = False
    browser_headful: bool = False
    browser_manual: bool = False
    browser_profile: str | None = None
    browser_cdp: str | None = None
    browser_relax: bool = False
    no_login: bool = True
    tty: bool = False
    interactive: bool = False


@dataclasses.dataclass(frozen=True)
class Preview:
    plan: DownloadPlan
    engine: str
    quality: str
    verify: str
    concurrency: int
    rate_limit: float
    allow_concurrency: bool
    allow_rate: bool
    can_choose: bool
    previous: DownloadPlan | None
    changed_selection: bool
    lost_concurrency: int | None
    lost_rate: float | None
    error: str = ""
    items: dict[int, DownloadPlan | str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class PreviewEdit:
    """编号从 1 开始，引用当前预览的候选或具体档位。"""

    candidates: tuple[int, ...] = ()
    format_id: int | None = None
    output: str | None = None
    max_segments: int | None = None
    concurrency: int | None = None
    rate_limit: float | None = None
    inline_batch: bool = False
    batch_quality: str | None = None


@dataclasses.dataclass(frozen=True)
class ConfirmDownload:
    """确认当前路径和档位，同时指定本次传输的并发上限。"""

    concurrency: int


class Reviewer:
    """只有明确确认才可下载。入口不支持的决策必须停止。"""

    can_review_unmatched_quality = False
    supports_external_audio = True

    def check_candidates(self, candidates: tuple[VideoCandidate, ...]) -> None:
        """重试前核对页内编号，避免在页面换序后探测另一个视频。"""

    def restore_format(self, index: int, plan: DownloadPlan) -> Variant | DashTrack | None:
        """首次读取子清单前，可按本次重试的选择恢复具体档位。"""
        return None

    def review(self, preview: Preview) -> PreviewEdit | ConfirmDownload | Literal["confirm"]:
        raise NotImplementedError

    def choose_videos(self, candidates: tuple[VideoCandidate, ...]) -> tuple[int, ...]:
        raise SelectionError("当前视频不满足画质要求")

    def confirm_batch(self, plans: list[DownloadPlan], verify: str, quality: str) -> None:
        raise SelectionError("当前入口不支持批量确认")

    def confirm_single_stream(self) -> None:
        raise SelectionError("当前入口不能重新确认单连接传输")


@dataclasses.dataclass
class DownloadRequest:
    source_url: str
    output_path: str | None = None
    plan: DownloadPlan | None = None
    reviewer: Reviewer | None = None
    concurrency: int | None = None
    rate_limit: float | None = None
    require_audio: bool = False
    quality: str | None = None
    on_stage: Callable[[str], None] | None = None
    on_progress: Callable[[TransferProgress], None] | None = None
    isolated_parts: bool = False
    on_item: Callable[[DownloadPlan, DownloadResult | None], None] | None = None
    # App 在传输阶段支持快速停止，届时需要显式关闭本次临时窗口。
    on_manual_ready: Callable[[Callable[[], None]], None] | None = None
    on_manual_wait: Callable[[str], None] | None = None

    def stage(self, name: str) -> None:
        if self.on_stage is not None:
            self.on_stage(name)

    @property
    def interactive(self) -> bool:
        return self.reviewer is not None

    def same_selection(self, plan: DownloadPlan) -> bool:
        selected = self.plan
        return selected is None or (
            resource_identity(selected.source_url) == resource_identity(plan.source_url)
            and selected.kind == plan.kind
            and representation_identity(selected.selected_video) == representation_identity(plan.selected_video)
            and [(t.label, t.kind) for t in selected.tracks] == [(t.label, t.kind) for t in plan.tracks]
        )

    def accept(self, plan: DownloadPlan, *, reconfirmed: bool = False) -> None:
        if not reconfirmed and not self.same_selection(plan):
            raise SelectionError("回落引擎无法确认原候选、清晰度或轨道，已停止")
        self.plan = plan
        self.output_path = plan.output_path


# ---------------------------------------------------------------------------
# 输出路径与单任务流程
# ---------------------------------------------------------------------------


def default_output_name(url: str) -> str:
    pu = urllib.parse.urlparse(url)
    stem = os.path.splitext(os.path.basename(pu.path))[0]
    if not stem or stem.lower() in (
        "index", "playlist", "master", "manifest", "video", "watch", "default",
    ):
        stem = (pu.hostname or "video") + "-" + hashlib.md5(url.encode()).hexdigest()[:8]
    return sanitize_filename(stem)


def output_is_directory(path: str) -> bool:
    return os.path.isdir(path) or path.endswith(("/", os.sep))


def resolve_output(out_arg: str | None, url: str, ext: str) -> str:
    name = default_output_name(url)
    if not out_arg:
        return os.path.abspath(os.path.join(DEFAULT_DOWNLOAD_DIR, f"{name}.{ext}"))
    if output_is_directory(out_arg):
        return os.path.abspath(os.path.join(out_arg, f"{name}.{ext}"))
    if os.path.splitext(out_arg)[1]:
        return os.path.abspath(out_arg)
    return os.path.abspath(f"{out_arg}.{ext}")


def prepare_download_plan(plan: DownloadPlan, request: DownloadRequest, args, *,
                          output: str | None = None) -> DownloadPlan:
    limit = args.max_segments
    tracks = plan.tracks
    duration = plan.duration
    if limit:
        if plan.kind == "direct":
            raise SampleUnsupportedError("直链文件无法按段抽样，已停止")
        tracks = [
            dataclasses.replace(track, segments=track.segments[:limit],
                                duration=sum(seg.duration for seg in track.segments[:limit]))
            if len(track.segments) > limit else track
            for track in tracks
        ]
        duration = max((track.duration for track in tracks), default=duration)
        warn(f"仅下载每轨前 {limit} 段（--max-segments 自测模式）")
    ext = tracks[0].ext if plan.kind == "direct" else "mp4"
    path, create_only, renamed = preview_output(plan, request, output or request.output_path or args.output, ext)
    return dataclasses.replace(
        plan, tracks=tracks, duration=duration, max_segments=limit,
        output_path=path, create_output_only=create_only, renamed=renamed,
    )


@dataclasses.dataclass(frozen=True)
class DownloadResult:
    exit_code: int
    engine: str
    scope: str
    path: str | None = None
    verdict: VerifyResult | None = None
    probe: MediaProbe | None = None
    message: str = ""
    failed_candidates: tuple[int, ...] = ()
    videos: tuple[VideoOutcome, ...] = ()
    reason: str | None = None

    def outcome(self) -> VideoOutcome:
        status = ""
        if self.path:
            status = self.verdict.status if self.verdict else "未校验"
        elif self.verdict and self.verdict.failed:
            status = self.verdict.status
        return VideoOutcome(self.exit_code == 0, self.path, self.scope, status)

    def report(self, elapsed: float | None = None) -> None:
        if self.scope != "批量":
            details = [f"实际引擎: {self.engine}", f"任务: {self.scope}"]
            if self.path and self.probe:
                video = self.probe.first("video")
                if video and video.height:
                    details.append(f"{video.height}p")
                if self.probe.duration:
                    details.append(human_time(self.probe.duration))
                details.append(human_size(self.probe.size))
            elif self.path:
                try:
                    details.append(human_size(os.path.getsize(self.path)))
                except OSError:
                    pass
            if elapsed is not None and self.scope != "查询":
                details.append(f"用时 {elapsed_time(elapsed)}")
            info(" · ".join(details))
        if self.message:
            render = fail if self.exit_code else ok
            if not self.exit_code and self.path and (
                    self.verdict is None or self.verdict.degraded or self.verdict.warned):
                render = warn
            render(self.message)


class OutputBusy(OutputError):
    """同名成品正由另一个任务写入。"""


@contextmanager
def lock_output(path: str):
    # 锁文件在临时目录中保留，避免删除后两个进程锁住不同的文件。
    name = os.path.normcase(os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path)))
    key = hashlib.sha256(os.fsencode(name)).hexdigest()
    lock_path = os.path.join(tempfile.gettempdir(), f"vdl-{key}.lock")
    with open(lock_path, "a+b") as lock, ExitStack() as locks:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                # 保留旧锁兼容已有 CLI。Finder 和终端可以使用不同 TMPDIR。
                shared = f"/tmp/vdl-{os.getuid()}-{key}.lock"
                fd = os.open(shared, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                locks.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            # 本地输出冲突应直接结束，不能触发网络引擎回落。
            raise OutputBusy(f"无法锁定输出路径，可能有其他任务正在写入：{path}") from exc
        yield


@contextmanager
def writing_output(path: str):
    """锁定确认后的目标，将本地写入错误与可换引擎重试的传输错误区分开。"""
    try:
        if os.path.isdir(path):
            raise OutputError(f"保存位置已被目录占用，请更换文件名：{path}")
        with lock_output(path):
            yield
    except OSError as exc:
        message = storage.write_failure(exc)
        if message == storage.DISK_FULL:
            raise InsufficientSpace(message) from exc
        if message:
            raise OutputError(message) from exc
        raise


def download_size(plan: DownloadPlan) -> tuple[int | None, bool]:
    """返回选中媒体的字节数及是否为估算，不为展示额外请求元数据。"""
    video = plan.selected_video
    if plan.direct_source:
        return plan.direct_source.total, False
    if isinstance(video, ExternalFormat):
        return video.total, video.estimated
    if plan.kind == "hls" and plan.tracks:
        track = plan.tracks[0]
        if (not track.init_url or track.init_byterange) and all(s.byterange for s in track.segments):
            total = track.init_byterange[1] if track.init_byterange else 0
            total += sum(s.byterange[1] for s in track.segments)
            # 加密分片去掉填充后落盘量会变化。
            return total, any(s.key is not None for s in track.segments)

    if plan.kind == "dash" and plan.discovered:
        audio = _pick_dash_audio(plan.discovered.dash_tracks)
        rates = [(audio if t.kind == "audio" else video, t.duration) for t in plan.tracks]
    else:
        rates = [(video, plan.duration)]
    if not rates or any(not v or v.bandwidth <= 0 or d <= 0 or not math.isfinite(d) for v, d in rates):
        return None, False
    size = sum(v.bandwidth * d for v, d in rates) / 8
    return (round(size), True) if math.isfinite(size) else (None, False)


def preview_size(plan: DownloadPlan) -> str:
    size, estimated = download_size(plan)
    if size is None:
        # 页面标注只用于辨认，不能据此拒绝下载。
        if plan.candidates and (declared := plan.candidates[plan.candidate_index - 1].size):
            return f"约 {human_size(declared)}（页面标注）"
        return "未知"
    return ("约 " if estimated else "") + human_size(size)


def merge_peak(plan: DownloadPlan, out_path: str, size: int) -> int:
    # 单轨 TS 拼接后直接改名，其余格式还需容纳封装文件，体积只能估算。
    plain_ts = len(plan.tracks) == 1 and plan.tracks[0].ext == "ts" and out_path.lower().endswith(".ts")
    return size if plain_ts else 2 * size


def check_download_space(out_path: str, plan: DownloadPlan, workdir: str, args,
                         direct: DirectSource | None) -> None:
    output = storage.directory_space(os.path.dirname(out_path))
    parts = storage.directory_space(workdir)
    if direct:
        if direct.total:
            parallel = direct.can_parallel and args.concurrency > 1
            needed = storage.direct_required(
                os.path.join(workdir, "media"), direct.total, parallel=parallel,
                resume=not args.no_resume and direct.etag is not None,
            )
            check_space(parts, "分块下载与拼接目录" if parallel else "下载目录", needed)
        return

    size, estimated = download_size(plan)
    if not size:
        return
    same_device = parts.device == output.device
    peak = merge_peak(plan, out_path, size)
    # 仅当断点可能影响判断时统计本任务已占空间，能否复用仍由下载器核验。
    cached = 0
    part_peak = size + (peak if same_device else 0)
    if parts.free is not None and parts.free < part_peak and os.path.isdir(workdir):
        cached = sum(storage.file_size(path) for track in plan.tracks
                     for path in track_files(workdir, track)
                     if args.no_resume or os.path.isfile(path + ".vdl"))
    remaining = max(0, size - cached)
    if same_device:
        required = size + remaining
        check_space(output, "下载与合并目录", 0 if estimated else required, peak + remaining)
    else:
        check_space(parts, "分片目录", 0 if estimated else remaining, remaining)
        check_space(output, "合并目录", 0 if estimated else size, peak)


_JOB_MARKER = ".vdl-job"


def track_files(workdir: str, track: TrackJob) -> list[str]:
    folder = os.path.join(workdir, track.label or track.kind)
    files = [segment_path(folder, seg) for seg in track.segments]
    if track.init_url:
        files.append(os.path.join(folder, f"init.{track.ext}"))
    return files


def part_files(workdir: str, track: TrackJob) -> list[str]:
    return [path + suffix for path in track_files(workdir, track)
            for suffix in ("", ".part", ".vdl", ".vdl.part")]


_DIRECT_TEMP = re.compile(r"media(?:\.merged|\.part(?:\.\d+)?)?")


def find_workdir(out_path: str, plan: DownloadPlan, args, direct: DirectSource | None,
                 isolated: bool) -> tuple[str, str, bool]:
    # 任务身份用于隔离来源和轨道，分片复用还要验证独立内容证据。
    target = os.path.join(os.path.realpath(os.path.dirname(out_path)), os.path.basename(out_path))
    context = [getattr(args, name, None) for name in ("cookie", "referer", "origin", "header")]
    cookie_file = getattr(args, "cookie_file", None)
    if cookie_file:
        with open(cookie_file, "rb") as cookies:
            context.append(hashlib.sha256(cookies.read()).hexdigest())
    if direct is not None:
        source_identity = {"total": direct.total, "supports_range": direct.supports_range,
                           "etag": direct.etag}
        fields = [target, plan.kind, plan.source_url, [dataclasses.asdict(t) for t in plan.tracks],
                  context, source_identity]
    else:
        fields = [
            "segment-v2", target, plan.kind, resource_identity(plan.source_url),
            representation_identity(plan.selected_video), [track_identity(t) for t in plan.tracks],
            context,
        ]
    identity = json.dumps(fields, default=bytes.hex, sort_keys=True)
    key = hashlib.sha256(identity.encode()).hexdigest()
    custom = args.workdir if direct is None else None
    parent = os.path.abspath(custom) if custom else os.path.dirname(out_path)
    suffix = 0
    while True:
        if suffix == 0 and not custom and not isolated:
            path = out_path + ".parts"
        else:
            index = f"-{suffix}" if suffix else ""
            prefix = ".vdl-app" if isolated else ".vdl"
            path = os.path.join(parent, f"{prefix}-{key[:24]}{index}.parts")
        marker = os.path.join(path, _JOB_MARKER)
        existing = os.path.lexists(path)
        if not existing:
            break
        if not os.path.islink(path) and not os.path.islink(marker) and os.path.isfile(marker):
            with open(marker, encoding="ascii", errors="replace") as current:
                matches = current.read(65).strip() == key
            if matches and cache_paths_are_safe(path, plan, direct):
                break
        warn(f"已有目录的分片归属无法确认，已保留：{path}")
        suffix += 1
    return path, key, existing


def has_app_parts(plan: DownloadPlan, args) -> bool:
    """预览只报告有本任务的数据，真正复用前还要逐段或按 ETag 核验。"""
    try:
        direct = plan.direct_source
        path, _, exists = find_workdir(plan.output_path, plan, args, direct, True)
        if not exists:
            return False
        if direct:
            with os.scandir(path) as entries:
                return bool(direct.etag) and any(_DIRECT_TEMP.fullmatch(e.name) and e.stat().st_size
                                                 for e in entries)
        return any(os.path.isfile(file + ".vdl") and storage.file_size(file)
                   for track in plan.tracks for file in track_files(path, track))
    except OSError:
        return False


def app_retained_bytes(plan: DownloadPlan, args, concurrency: int) -> int:
    """只统计本任务有归属依据的断点文件，不把合并副本或进度事件重复计入。"""
    direct = plan.direct_source
    path, _, exists = find_workdir(plan.output_path, plan, args, direct, True)
    if not exists:
        return 0
    if direct is None:
        return sum(storage.file_size(file) for track in plan.tracks for file in track_files(path, track)
                   if os.path.isfile(file + ".vdl"))
    if not direct.etag:
        return 0
    media = os.path.join(path, "media")
    if direct.total and storage.file_size(media) == direct.total:
        return direct.total
    if direct.can_parallel and concurrency > 1:
        return sum(storage.file_size(part) for _, _, part in storage.direct_parts(media, direct.total))
    return storage.file_size(media + ".part")


def get_workdir(out_path: str, plan: DownloadPlan, args, direct: DirectSource | None = None,
                *, isolated: bool = False) -> str:
    path, key, existing = find_workdir(out_path, plan, args, direct, isolated)
    check_download_space(out_path, plan, path, args, direct)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    if not existing:
        os.makedirs(path, mode=0o700)
        with open(os.path.join(path, _JOB_MARKER), "x", encoding="ascii") as new:
            new.write(key)
    return path


def cache_paths_are_safe(workdir: str, plan: DownloadPlan, direct: DirectSource | None) -> bool:
    if direct is not None:
        with os.scandir(workdir) as entries:
            return all(entry.is_file(follow_symlinks=False) for entry in entries
                       if _DIRECT_TEMP.fullmatch(entry.name))
    for track in plan.tracks:
        folder = os.path.join(workdir, track.label or track.kind)
        if os.path.lexists(folder) and (os.path.islink(folder) or not os.path.isdir(folder)):
            return False
        for path in part_files(workdir, track):
            if os.path.lexists(path) and (os.path.islink(path) or not os.path.isfile(path)):
                return False
    return True


def clean_parts(workdir: str, plan: DownloadPlan) -> None:
    try:
        if plan.kind == "direct":
            for name in os.listdir(workdir):
                if _DIRECT_TEMP.fullmatch(name):
                    os.unlink(os.path.join(workdir, name))
        for track in plan.tracks if plan.kind != "direct" else ():
            for path in part_files(workdir, track):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            folder = os.path.join(workdir, track.label or track.kind)
            try:
                os.rmdir(folder)
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    raise
        os.unlink(os.path.join(workdir, _JOB_MARKER))
        os.rmdir(workdir)
    except OSError as exc:
        warn(f"部分临时文件仍保留在 {workdir}：{exc}")


def publish_unique(candidate: str, out_path: str, label: str) -> str:
    stem, ext = os.path.splitext(out_path)
    counter = 0
    while True:
        tail = f".{counter}" if counter else ""
        path = f"{stem}.{label}{tail}{ext}"
        try:
            os.link(candidate, path)
        except FileExistsError:
            counter += 1
        else:
            return path


def finish_output(
    candidate: str, out_path: str, plan: DownloadPlan | None,
    ffmpeg: str | None, ffprobe: str | None, args,
    seg_stats: dict[str, tuple[int, int]] | None = None, *, engine: str,
    request: DownloadRequest, require_audio: bool = False,
) -> DownloadResult:
    counts = seg_stats or {}
    partial = any(got < want for got, want in counts.values())
    sample = bool(plan and plan.max_segments)
    scope = "缺段" if partial else "样本" if sample else "全量"
    if os.path.getsize(candidate) == 0:
        raise OutputError(f"本次任务生成了空文件：{out_path}")
    verdict = None
    if args.no_verify:
        warn("本次产物未校验（--no-verify）")
        probe = None
    else:
        request.stage("verify")
        decode = " · 全量解码" if ffmpeg and args.verify != "quick" else ""
        info(f"校验中 · {args.verify}{decode}…")
        verdict = verify_output(candidate, plan, ffmpeg, ffprobe, args.verify, seg_stats)
        probe = verdict.probe
        log(verdict.render(compact=not os.environ.get("VDL_DEBUG")))

    expected = selected_height(plan.selected_video) if plan is not None else 0
    limit = quality_limit(getattr(args, "quality", "best"))
    check_height = limit or (expected and getattr(args, "interactive", False))
    if (require_audio or check_height) and probe is None:
        try:
            probe = probe_media(candidate, ffmpeg, ffprobe)
        except VDLError:
            pass
    if require_audio and (probe is None or not probe.first("audio") or not probe.first("video")):
        return DownloadResult(2, engine, scope, verdict=verdict, probe=probe,
                              message="无法确认外置音轨 HLS 的音视频轨道齐全，目标文件未替换", reason="missing_track")
    if check_height:
        video = probe.first("video") if probe else None
        if (not video or video.height <= 0 or (limit and video.height > limit)
                or (expected and video.height != expected)):
            actual = f"{video.height}p" if video and video.height else "未知"
            condition = f"选定 {expected}p" if expected else f"上限 {limit}p"
            return DownloadResult(
                2, engine, scope, verdict=verdict, probe=probe,
                message=f"清晰度不符合要求（{condition}，实际 {actual}），目标文件未替换",
                reason="quality_mismatch",
            )
        info(f"已确认实际清晰度: {video.height}p")

    if partial:
        path = publish_unique(candidate, out_path, "partial")
        missing = ", ".join(f"{kind} {got}/{want}" for kind, (got, want) in counts.items() if got < want)
        return DownloadResult(2, engine, scope, path, verdict, probe,
                              f"分片不完整（{missing}），缺段成品另存为：{path}")
    if verdict is not None and verdict.failed:
        return DownloadResult(2, engine, scope, verdict=verdict, probe=probe,
                              message=f"校验未通过：{len(verdict.failed)} 项失败，目标文件未替换",
                              reason="verification_failed")

    unverified = verdict is None or verdict.degraded
    if verdict is not None and verdict.degraded:
        warn("缺少依赖，所选校验未全部执行")
    path = out_path
    if unverified or sample:
        try:
            os.link(candidate, out_path)
        except FileExistsError:
            path = publish_unique(candidate, out_path, "unverified" if unverified else "sample")
            if unverified:
                return DownloadResult(1, engine, scope, path, verdict, probe,
                                      f"已有目标受保护，本次产物另存为：{path}")
    elif plan is not None and plan.create_output_only:
        try:
            os.link(candidate, out_path)
        except FileExistsError:
            return DownloadResult(1, engine, scope, verdict=verdict, probe=probe,
                                  message=f"确认后目标已被占用：{out_path}，请重新选择保存位置",
                                  reason="output_conflict")
    else:
        os.replace(candidate, out_path)

    if unverified or sample:
        saved = "样本已保存" if sample else "已保存"
        check = verdict.status if verdict else "未校验"
        message = f"{saved}（{check}）：{path}"
    elif verdict.warned:
        message = f"下载完成（有校验告警）：{path}"
    else:
        message = f"下载完成，{verdict.status}：{path}"
    return DownloadResult(0, engine, scope, path, verdict, probe, message)


def report_recovery(workdir: str, plan: DownloadPlan, args, *,
                    source: DirectSource | None = None, result: DownloadResult | None = None) -> None:
    """失败后按当前任务的文件说明恢复条件。只观察，不改变重试或清理范围。"""
    try:
        if source is None:
            files = (segment_path(os.path.join(workdir, tr.label or tr.kind), seg)
                     for tr in plan.tracks for seg in tr.segments)
            count = sum(os.path.isfile(p) and os.path.getsize(p) > 0 for p in files)
            retained = f"{count} 个分片" if count else ""
        else:
            with os.scandir(workdir) as entries:
                size = sum(e.stat().st_size for e in entries if _DIRECT_TEMP.fullmatch(e.name)
                           and e.is_file(follow_symlinks=False))
            retained = f"直链临时数据 {human_size(size)}" if size else ""
    except OSError:
        warn(f"无法确认临时文件状态，请检查 {workdir}")
        return

    if not retained:
        warn("没有可用的断点数据，解决问题后请重新下载此项")
        return
    warn(f"已保留 {retained}：{workdir}")
    if result and result.scope != "缺段":
        if result.verdict and result.verdict.failed:
            warn("请先核对来源和校验失败项。若需重新获取，使用 --no-resume 跳过旧断点")
        return
    if source and not source.etag:
        warn("来源缺少稳定的文件标识，重试将重新下载")
    elif args.no_resume:
        warn("当前已禁用续传。移除 --no-resume 后可尝试续传")
    else:
        warn("按原选项和保存位置重试此项可尝试续传，只复用能核实的内容")


def process_segments(args, ffmpeg, ffprobe, client, plan, out_path, engine, request) -> DownloadResult:
    parent = os.path.dirname(out_path)
    with writing_output(out_path):
        workdir = get_workdir(out_path, plan, args, isolated=request.isolated_parts)
        dl = Downloader(
            client, workdir, concurrency=args.concurrency, resume=not args.no_resume,
            max_failures=args.max_failures, quiet=False, allow_partial=args.allow_partial,
            on_progress=request.on_progress,
        )
        try:
            downloaded = {}
            seg_stats = {}
            request.stage("transfer")
            for tr in plan.tracks:
                label = tr.label or tr.kind
                kind = {"video": "视频", "audio": "音频", "muxed": "音视频"}.get(tr.kind, tr.kind)
                duration = " · " + human_time(tr.duration) if tr.duration > 0 else ""
                info(f"下载中 · {plan.kind.upper()} {kind} · {len(tr.segments)} 段{duration}")
                files = dl.download_track(tr, plan.refresher)
                downloaded[label] = files
                seg_stats[label] = (max(0, len(files) - bool(tr.init_url)), len(tr.segments))
            merged_size = sum(os.path.getsize(path) for files in downloaded.values() for path in files)
            check_space(storage.directory_space(parent), "合并目录", merged_size,
                        merge_peak(plan, out_path, merged_size))
            with tempfile.TemporaryDirectory(prefix=".vdl-stage-", dir=parent) as stage:
                candidate = os.path.join(stage, os.path.basename(out_path))
                request.stage("merge")
                info("合并分片并封装…")
                try:
                    finalize(ffmpeg, plan, downloaded, candidate)
                except OutputError:
                    raise
                except VDLError as exc:
                    raise OutputError(str(exc)) from exc
                result = finish_output(candidate, out_path, plan, ffmpeg, ffprobe, args,
                                       seg_stats, engine=engine, request=request, require_audio=plan.require_audio)
        except (Exception, KeyboardInterrupt):
            report_recovery(workdir, plan, args)
            raise
        if result.exit_code:
            report_recovery(workdir, plan, args, result=result)
        elif args.keep_parts:
            info(f"按要求保留分片目录：{workdir}（--keep-parts）")
        else:
            clean_parts(workdir, plan)
        return result


def selected_height(video: Variant | DashTrack | ExternalFormat | None) -> int:
    if isinstance(video, Variant):
        return _height(video.resolution)
    return video.height if isinstance(video, (DashTrack, ExternalFormat)) else 0


def preview_formats(plan: DownloadPlan) -> tuple[Variant | DashTrack | ExternalFormat, ...]:
    media = plan.discovered
    if media is None:
        return plan.external_formats
    if media.variants:
        return tuple(variant for variant in media.variants if not variant.external_audio)
    return tuple(track for track in media.dash_tracks if track.kind == "video")


def preview_capabilities(plan: DownloadPlan, engine: str) -> tuple[bool, bool]:
    if engine == "browser":
        return False, False
    if isinstance(plan.selected_video, ExternalFormat):
        protocol = plan.selected_video.protocol
        return protocol in ("m3u8_native", "http_dash_segments", "ism", "mhtml"), False
    concurrent = (plan.direct_source.can_parallel if plan.direct_source else
                  any(len(track.segments) > 1 for track in plan.tracks))
    return concurrent, True


def preview_selection_changed(request: DownloadRequest, plan: DownloadPlan) -> bool:
    previous = request.plan
    if previous is None:
        return False
    return (
        not request.same_selection(plan)
        or [track_identity(track) for track in previous.tracks] !=
           [track_identity(track) for track in plan.tracks]
        or (previous.direct_source is not None and plan.direct_source is not None
            and (previous.direct_source.total, previous.direct_source.etag) !=
                (plan.direct_source.total, plan.direct_source.etag))
    )


def available_output(stem: str, extension: str) -> str:
    path = f"{stem}.{extension}"
    index = 2
    while os.path.lexists(path):
        path = f"{stem} ({index}).{extension}"
        index += 1
    return path


def preview_output(plan: DownloadPlan, request: DownloadRequest, output: str | None,
                   extension: str) -> tuple[str, bool, bool]:
    if request.output_path is not None and output == request.output_path:
        return (request.output_path, bool(request.plan and request.plan.create_output_only),
                bool(request.plan and request.plan.renamed))

    legacy = resolve_output(output, request.source_url, extension)
    if output and not output_is_directory(output):
        return legacy, False, False
    if len(plan.candidates) > 1:
        # 使用页面上的原编号，单选、子集和全选共用同一路径。
        base = plan.title or media_filename_stem(default_output_name(request.source_url)) or "video"
        name = f"{base} - {plan.candidate_index:02d}"
        title = plan.candidates[plan.candidate_index - 1].title
        if title:
            # 老版本只使用页面标题和原编号。沿用旧断点路径，归属仍由 get_workdir 核验。
            stem = os.path.join(os.path.dirname(legacy), name)
            numbered = available_output(stem, extension)
            if not request.isolated_parts and os.path.isfile(os.path.join(numbered + ".parts", _JOB_MARKER)):
                return numbered, True, numbered != f"{stem}.{extension}"
            name = f"{plan.candidate_index:02d} - {title}"
    else:
        if (not request.isolated_parts and not os.path.lexists(legacy)
                and os.path.isfile(os.path.join(legacy + ".parts", _JOB_MARKER))):
            return legacy, True, False
        name = plan.title or (plan.direct_source.filename_stem if plan.direct_source else None)
    if not name and request.interactive and plan.source_url != request.source_url:
        basename = os.path.basename(urllib.parse.urlsplit(plan.source_url).path)
        name = media_filename_stem(urllib.parse.unquote(basename))

    stem = os.path.join(os.path.dirname(legacy), name) if name else os.path.splitext(legacy)[0]
    path = available_output(stem, extension)
    return path, True, path != f"{stem}.{extension}"


def confirm_preview(
    plan: DownloadPlan, args, request: DownloadRequest, engine: str, *,
    choose_video: Callable[[DownloadPlan, Variant | DashTrack | ExternalFormat], DownloadPlan],
    choose_candidate: Callable[[int, tuple[DownloadPlan, ...]], DownloadPlan] | None = None,
    unavailable: dict[int, str] | None = None,
) -> DownloadPlan | VideoBatch:
    reviewer = request.reviewer
    assert reviewer is not None
    previous = request.plan
    output = request.output_path or args.output
    concurrency, rate = request.concurrency, request.rate_limit
    show = previous is None
    error = ""
    selection = tuple(unavailable or ())
    resolved: dict[int, dict[str, DownloadPlan]] = {}

    def resolve(index: int) -> DownloadPlan:
        assert choose_candidate is not None
        choices = resolved.setdefault(index, {})
        if args.quality not in choices:
            choices[args.quality] = choose_candidate(index - 1, tuple(choices.values()))
        return choices[args.quality]

    if previous is not None:
        args.max_segments = previous.max_segments
    while True:
        if args.max_segments and plan.kind == "external":
            raise SampleUnsupportedError("yt-dlp 无法保证按段抽样，已停止")
        # 单窗口勾选时逐项更新，改目录或抽样范围无需重新获取清单。
        items = {}
        focus = None
        for index in selection:
            if unavailable and index in unavailable:
                items[index] = unavailable[index]
                continue
            try:
                source = resolve(index)
                if source.needs_format and len(selection) > 1:
                    items[index] = "SelectionError"
                    continue
                items[index] = prepare_download_plan(source, request, args, output=output)
                if focus is None or index == plan.candidate_index:
                    focus = source
            except (VDLError, OSError) as exc:
                items[index] = type(exc).__name__
        if focus:
            plan = focus
            prepared = items[plan.candidate_index]
            if len(selection) == 1:
                selection = ()
                items = {}
        else:
            prepared = prepare_download_plan(plan, request, args, output=output)
        allow_concurrency, allow_rate = preview_capabilities(prepared, engine)
        if items and not allow_concurrency:
            # 混合批次中，首项可能是只支持单连接的小文件。
            allow_concurrency = any(preview_capabilities(item, engine)[0] for item in items.values()
                                    if not isinstance(item, str))
        lost_concurrency = concurrency if concurrency and concurrency > 1 and not allow_concurrency else None
        lost_rate = rate if rate and not allow_rate else None
        use_concurrency = (concurrency or args.concurrency) if allow_concurrency else 1
        use_rate = (args.rate_limit if rate is None else rate) if allow_rate else 0
        changed = preview_selection_changed(request, prepared)
        if changed or lost_concurrency or lost_rate:
            show = True

        if show:
            choice = reviewer.review(Preview(
                plan=prepared, engine=engine, quality=args.quality, verify=args.verify,
                concurrency=use_concurrency, rate_limit=use_rate,
                allow_concurrency=allow_concurrency, allow_rate=allow_rate,
                can_choose=bool(choose_candidate and len(plan.candidates) > 1),
                previous=previous, changed_selection=changed, lost_concurrency=lost_concurrency,
                lost_rate=lost_rate, error=error, items=items,
            ))
        else:
            choice = "confirm"

        if isinstance(choice, ConfirmDownload):
            # 不重新生成下载计划，否则确认前出现同名文件时可能悄悄更名。
            use_concurrency = choice.concurrency
            choice = "confirm"
        if choice == "confirm":
            if plan.needs_format:
                raise SelectionError("没有符合上限的画质，请重新选择")
            if selection:
                if any(isinstance(item, str) for item in items.values()):
                    raise SelectionError("所选视频包含不可用项，请重新核对")
                args.output = output
                args.concurrency = use_concurrency
                return VideoBatch(plan.candidates, selection, plan.title, reviewed=tuple(items.values()))
            args.concurrency = use_concurrency
            args.rate_limit = use_rate
            request.concurrency = None if lost_concurrency else concurrency
            request.rate_limit = None if lost_rate else rate
            request.accept(prepared, reconfirmed=show)
            request.quality = args.quality
            return prepared

        error = ""
        if choice.output is not None:
            output = choice.output
        if choice.max_segments is not None:
            args.max_segments = choice.max_segments
        if choice.concurrency is not None:
            concurrency = choice.concurrency
        if choice.rate_limit is not None:
            rate = choice.rate_limit
        if choice.batch_quality is not None:
            if not selection:
                raise SelectionError("只有多选预览可调整批量画质")
            args.quality = choice.batch_quality
            continue
        indexes = choice.candidates
        if indexes:
            if not choose_candidate or choice.format_id is not None:
                raise SelectionError("无法同时切换视频和档位")
            indexes = candidate_indexes(indexes, len(plan.candidates))
            if choice.inline_batch:
                if not selection:
                    resolved.setdefault(plan.candidate_index, {})[args.quality] = plan
                selection = indexes
                continue
            if len(indexes) > 1:
                if output and not output_is_directory(output):
                    error = "多视频需要保存到目录，请先用 3 修改保存位置"
                    continue
                args.output = output
                args.concurrency = concurrency or args.concurrency
                args.rate_limit = args.rate_limit if rate is None else rate
                return VideoBatch(plan.candidates, indexes, plan.title, plan)
            if indexes[0] != plan.candidate_index:
                try:
                    plan = choose_candidate(indexes[0] - 1, ())
                except VDLError as exc:
                    error = f"无法选择该视频：{exc}"
        if choice.format_id is not None:
            videos = preview_formats(plan)
            if not 1 <= choice.format_id <= len(videos):
                raise SelectionError("无效的清晰度编号")
            video = videos[choice.format_id - 1]
            try:
                if video != plan.selected_video:
                    plan = choose_video(plan, video)
            except VDLError as exc:
                error = f"无法选择该清晰度：{exc}"
                continue
            # 当前视频保留具体档位，切换或多选时只沿用用户主动选择的高度上限。
            height = selected_height(plan.selected_video)
            if height:
                args.quality = str(height)


def preview_native(client, url: str, args, request: DownloadRequest, engine: str, *,
                   candidates: tuple[VideoCandidate, ...] = (), candidate_index: int = 0,
                   page_title: str | None = None) -> DownloadPlan | VideoBatch:
    reviewer = request.reviewer
    assert reviewer is not None
    found = build_plan(client, url, args.quality, want_info=True, preview=True, candidate=args.candidate,
                       check_candidates=None if candidates else reviewer.check_candidates)
    previous = request.plan
    candidates = candidates or found.candidates
    page_title = page_title or found.title
    candidate_index = candidate_index or found.candidate_index
    if previous and not candidates and resource_identity(previous.source_url) == resource_identity(found.source_url):
        candidates, candidate_index = previous.candidates, previous.candidate_index

    def native_plan(discovery: DownloadPlan, index: int, video=None, *,
                    known: tuple[DownloadPlan, ...] = ()) -> DownloadPlan:
        media = discovery.discovered
        assert media is not None
        if media.variants and not reviewer.supports_external_audio:
            # 自动选择与手选使用同一组可用档位。CLI 仍可把独立音轨交给外部引擎。
            supported = preview_formats(discovery)
            if not supported:
                raise ExternalAudioError("该视频仅提供独立音轨")
            if len(supported) != len(media.variants):
                media = dataclasses.replace(media, variants=supported)
                discovery = dataclasses.replace(discovery, discovered=media, require_audio=True)
        if video is None and not known:
            video = reviewer.restore_format(index, discovery)
        try:
            if known and media.variants:
                # 不同上限可能选中同一档。按完整变体复用，不能只比较高度。
                video = select_variant(media.variants, args.quality)
                for previous_plan in known:
                    if previous_plan.selected_video == video:
                        return previous_plan
            plan = plan_media(client, media, args.quality, selected_video=video)
        except SelectionError:
            # 保留原上限及已发现的档位，不为展示超限项而请求其子清单。
            if (previous is not None or video is not None or not reviewer.can_review_unmatched_quality
                    or not quality_limit(args.quality) or not preview_formats(discovery)):
                raise
            plan = plan_media(client, media, args.quality, want_info=True)
            plan.needs_format = True
        direct = probe_direct(client, plan.source_url, include_filename=True) if plan.kind == "direct" else None
        return dataclasses.replace(plan, candidates=candidates, candidate_index=index,
                                   direct_source=direct, title=page_title, require_audio=discovery.require_audio)

    def choose_candidate(index: int, known: tuple[DownloadPlan, ...] = ()) -> DownloadPlan:
        if known:
            # 同次预览内更改批量上限，不重新请求已读的清单或探测直链。
            if not preview_formats(known[0]):
                return known[0]
            return native_plan(known[0], index + 1, known=known)
        choice = resolve_video(client, candidates[index], args.quality, want_info=True, preview=True)
        return native_plan(choice, index + 1)

    pinned = previous.selected_video if previous else None
    match = next((video for video in preview_formats(found)
                  if representation_identity(video) == representation_identity(pinned)), None)
    if request.quality:
        args.quality = request.quality
    unavailable = {}
    try:
        plan = native_plan(found, candidate_index, match)
    except ExternalAudioError:
        # 仅当前项无法处理时，复用多选的不可用行。不能自动改选另一条视频。
        if previous is not None or reviewer.supports_external_audio or len(candidates) <= 1:
            raise
        unavailable[candidate_index] = "ExternalAudioError"
        plan = dataclasses.replace(found, candidates=candidates, candidate_index=candidate_index, title=page_title)
    except SelectionError as exc:
        if match is not None or not quality_limit(args.quality):
            raise
        if previous is not None:
            # 回落后只剩超限档位，交给 confirm_preview 展示差异并重新确认。
            args.quality = "best"
            plan = native_plan(found, candidate_index)
        elif len(candidates) > 1:
            # 只让用户决定是否换视频，不探测整页或放宽上限。
            warn(f"视频 #{candidate_index} 无法按当前画质下载，{exc}。可选择其他视频或按 q 退出")
            indexes = reviewer.choose_videos(candidates)
            if not indexes:
                raise DownloadCancelled
            if len(indexes) > 1:
                return VideoBatch(candidates, indexes, page_title)
            plan = choose_candidate(indexes[0] - 1)
        else:
            raise SelectionError(f"{exc}。如需取消上限，请用 -q best 重试") from exc

    return confirm_preview(plan, args, request, engine,
                           choose_video=lambda choice, video: native_plan(choice, choice.candidate_index, video),
                           choose_candidate=choose_candidate, unavailable=unavailable)


def process_native(
    url: str, args, ffmpeg: str | None, ffprobe: str | None, client=None, *,
    request: DownloadRequest | None = None, candidates: tuple[VideoCandidate, ...] = (), candidate_index: int = 0,
    page_title: str | None = None,
) -> DownloadResult:
    client = client or make_client(args, url)
    request = request or DownloadRequest(url)
    engine = "browser" if isinstance(client, BrowserClient) else "native"
    if isinstance(client, BrowserClient):
        global _ACTIVE_CLIENT
        _ACTIVE_CLIENT = client
    elif not getattr(args, "quiet", False):
        dbg(f"网络：{client.describe_route()}")

    if request.interactive:
        args = copy.copy(args)
        plan = preview_native(client, url, args, request, engine,
                              candidates=candidates, candidate_index=candidate_index, page_title=page_title)
        if engine != "browser" and args.rate_limit:
            client.limiter = RateLimiter(args.rate_limit * 1024)
    else:
        plan = build_plan(client, url, args.quality, want_info=args.info,
                          candidate=getattr(args, "candidate", 0))
        if candidates:
            plan = dataclasses.replace(plan, candidates=candidates, candidate_index=candidate_index,
                                       title=page_title or plan.title)
        if args.info:
            print()
            print(plan.describe() or "（无更多信息）")
            print()
            return DownloadResult(0, engine, "查询")
    if isinstance(plan, VideoBatch):
        return process_batch(plan, request, args, ffmpeg, ffprobe, client, engine)
    if not request.interactive:
        plan = prepare_download_plan(plan, request, args)
        request.accept(plan)
    elif engine == "browser":
        client.preflight = False
    return download_native(plan, request, args, ffmpeg, ffprobe, client, engine)


def process_batch(batch: VideoBatch, request: DownloadRequest, args, ffmpeg, ffprobe,
                  client, engine: str) -> DownloadResult:
    if args.output and not output_is_directory(args.output):
        raise SelectionError("多视频下载的 -o 需要目录，新目录请在末尾加 /")

    # 先确定每个目标。保留预览过的清单、画质和探测结果，避免再次解析或换源。
    prepared = []
    outcomes = dict.fromkeys(batch.indexes, VideoOutcome())
    status = 0
    reviewed = {plan.candidate_index: plan for plan in batch.reviewed}
    for index in batch.indexes:
        item = DownloadRequest(request.source_url, on_stage=request.on_stage, on_progress=request.on_progress,
                               isolated_parts=request.isolated_parts)
        try:
            if index in reviewed:
                plan = reviewed[index]
            elif batch.current and index == batch.current.candidate_index:
                plan = batch.current
            else:
                plan = resolve_video(client, batch.candidates[index - 1], args.quality)
                plan = dataclasses.replace(plan, candidates=batch.candidates, candidate_index=index,
                                           title=batch.title)
            if index not in reviewed:
                plan = prepare_download_plan(plan, item, args)
            item.accept(plan)
            prepared.append((plan, item))
        except (VDLError, OSError) as exc:
            fail(f"视频 #{index} 解析失败：{exc}")
            status = 1

    if request.reviewer and prepared and not reviewed:
        request.reviewer.confirm_batch([plan for plan, _ in prepared], args.verify, args.quality)
    if engine == "browser":
        client.preflight = False

    # 单项失败继续下一项，不让外层引擎把整个页面换源或重新下载。
    succeeded = 0
    for position, (plan, item) in enumerate(prepared, 1):
        title = plan.candidates[plan.candidate_index - 1].title
        waiting = len(prepared) - position
        failed = len(batch.indexes) - waiting - succeeded - 1
        label = f"下载视频 #{plan.candidate_index}" + (f" {title}" if title else "")
        info(f"{label} · 已完成 {succeeded} · 失败 {failed} · 等待 {waiting}")
        if request.on_item:
            request.on_item(plan, None)
        try:
            result = download_native(plan, item, args, ffmpeg, ffprobe, client, engine)
            result.report()
            outcomes[plan.candidate_index] = result.outcome()
            succeeded += result.exit_code == 0
            status = max(status, result.exit_code)
        except (VDLError, OSError) as exc:
            fail(f"视频 #{plan.candidate_index} 下载失败：{exc}")
            result = DownloadResult(1, engine, "失败", reason=type(exc).__name__)
            status = max(status, 1)
        if request.on_item:
            request.on_item(plan, result)
    total = len(batch.indexes)
    failed_candidates = tuple(i for i, video in outcomes.items() if not video.success)
    summary = f"批量下载成功 {total - len(failed_candidates)}/{total}"
    if failed_candidates and args.batch_file is None:
        summary += "。重试本页失败项可用 --candidate " + ",".join(map(str, failed_candidates))
        summary += "。若顺序有变化，请先用 --info 核对编号"
    return DownloadResult(status, engine, "批量", message=summary, failed_candidates=failed_candidates,
                          videos=tuple(outcomes.values()))


def download_native(plan: DownloadPlan, request: DownloadRequest, args, ffmpeg, ffprobe,
                    client, engine: str) -> DownloadResult:
    if plan.note:
        dbg(plan.note)

    out_path = plan.output_path
    assert out_path is not None
    dbg(f"输出: {out_path}")

    if plan.kind == "direct":
        dl = Downloader(
            client,
            os.path.dirname(out_path) or ".",
            concurrency=max(1, args.concurrency),
            resume=not args.no_resume,
            quiet=False, on_progress=request.on_progress,
        )
        media_url = plan.source_url or plan.tracks[0].segments[0].url or request.source_url
        if media_url != request.source_url:
            dbg(f"实际下载地址: {preview_address(media_url)[:120]}")
        with writing_output(out_path):
            source = plan.direct_source or probe_direct(client, media_url)
            workdir = get_workdir(out_path, plan, args, source, isolated=request.isolated_parts)
            candidate = os.path.join(workdir, "media")
            try:
                def confirm_single_stream():
                    if request.concurrency and request.concurrency > 1:
                        request.reviewer.confirm_single_stream()
                        request.concurrency = 1
                request.stage("transfer")
                info("下载中 · 直链")
                dl.download_direct(
                    media_url, candidate, source,
                    before_single_stream=confirm_single_stream if request.interactive else None,
                    before_merge=lambda: request.stage("merge"),
                )
                result = finish_output(candidate, out_path, plan, ffmpeg, ffprobe, args,
                                       engine=engine, request=request)
            except (Exception, KeyboardInterrupt):
                report_recovery(workdir, plan, args, source=source)
                raise
            if result.exit_code:
                if request.isolated_parts and result.verdict and result.verdict.failed:
                    # 只撤销 App 的任务标记。原文件和分块留在原处，重试时另建目录。
                    os.unlink(os.path.join(workdir, _JOB_MARKER))
                report_recovery(workdir, plan, args, source=source, result=result)
            else:
                clean_parts(workdir, plan)
            return result
    return process_segments(args, ffmpeg, ffprobe, client, plan, out_path, engine, request)


def preview_external(url: str, args, request: DownloadRequest, metadata: dict) -> DownloadPlan:
    entries = metadata.get("formats") or [metadata]
    if request.require_audio:
        # Use yt-dlp's selected pair for HLS with alternate audio groups.
        entries = metadata.get("requested_formats") or [metadata]
    entries = [entry for entry in entries
               if isinstance(entry, dict) and isinstance(entry.get("format_id"), str)
               and isinstance(entry.get("url"), str) and not entry.get("has_drm")]
    audio = next((entry for entry in reversed(entries)
                  if entry.get("vcodec") == "none"
                  and (entry.get("acodec") not in (None, "none")
                       or (entry.get("acodec") is None and entry.get("resolution") == "audio only"))), None)
    options = []
    for entry in entries:
        if entry.get("vcodec") == "none":
            continue
        separate_audio = audio if entry.get("acodec") == "none" else None
        if request.require_audio and not separate_audio and entry.get("acodec") in (None, "none"):
            continue
        streams = [entry, separate_audio] if separate_audio else [entry]
        sizes = [_int(stream.get("filesize")) for stream in streams]
        estimated = not all(size > 0 for size in sizes)
        if estimated:
            sizes = [size or _int(stream.get("filesize_approx")) for size, stream in zip(sizes, streams)]
        total = sum(sizes) if all(size > 0 for size in sizes) else None
        options.append(ExternalFormat(
            entry["format_id"], separate_audio["format_id"] if separate_audio else None,
            _int(entry.get("height")), _int(_float(entry.get("tbr")) * 1000),
            str(entry.get("protocol") or ""), total, estimated,
        ))
    if not options:
        raise UnsupportedError("yt-dlp 未返回可确认的视频格式")
    default = metadata.get("format_id")
    selected = next((option for option in options
                     if default in (option.format_id, f"{option.format_id}+{option.audio_id}")), options[-1])
    duration = _float(metadata.get("duration"))
    plan = DownloadPlan("external", [], duration if math.isfinite(duration) else 0.0,
                        url, selected_video=selected, external_formats=tuple(options),
                        title=media_filename_stem(metadata.get("title")))
    return confirm_preview(plan, args, request, "yt-dlp",
                           choose_video=lambda current, video: dataclasses.replace(current, selected_video=video))


def process_ytdlp(url: str, args, ffmpeg: str | None, ffprobe: str | None,
                  request: DownloadRequest) -> DownloadResult:
    if args.candidate != 0:
        raise SelectionError("yt-dlp 无法识别 vdl 的页面候选编号，已停止")
    if args.info:
        run_ytdlp(url, "", args.quality, args.referer, args.user_agent,
                  args.header or [], args.cookie_file, info_only=True)
        return DownloadResult(0, "yt-dlp", "查询")
    if args.max_segments:
        raise SampleUnsupportedError("yt-dlp 无法保证按段抽样，已停止")
    metadata = None
    selected_format = None
    if request.interactive:
        args = copy.copy(args)
        metadata = run_ytdlp(url, "", args.quality, args.referer, args.user_agent,
                             args.header or [], args.cookie_file, metadata_only=True)
        plan = preview_external(url, args, request, metadata)
        out_path = plan.output_path
        selected_format = plan.selected_video
    else:
        plan = DownloadPlan("external", [], 0.0, url)
        out_path, plan.create_output_only, plan.renamed = preview_output(
            plan, request, request.output_path or args.output, "mp4")
    assert out_path is not None
    dbg(f"输出: {out_path}（yt-dlp 引擎）")
    parent = os.path.dirname(out_path)
    with writing_output(out_path):
        size, estimated = download_size(plan)
        merging = selected_format and selected_format.audio_id
        check_space(storage.directory_space(parent), "下载目录", 0 if estimated else size or 0,
                    (size or 0) * (2 if merging else 1))
        os.makedirs(parent, exist_ok=True)
        workdir = tempfile.mkdtemp(prefix=".vdl-ytdlp-", suffix=".parts", dir=parent)
        try:
            request.stage("transfer")
            info("下载中 · yt-dlp 传输与封装")
            candidate = run_ytdlp(
                url, workdir, args.quality, args.referer, args.user_agent,
                args.header or [], args.cookie_file, concurrency=args.concurrency,
                metadata=metadata, selected_format=selected_format,
            )
            result = finish_output(candidate, out_path, plan, ffmpeg, ffprobe, args,
                                   engine="yt-dlp", request=request, require_audio=request.require_audio)
        except (Exception, KeyboardInterrupt):
            if os.listdir(workdir):
                warn(f"已保留 yt-dlp 临时文件：{workdir}。重试将使用新目录，不会自动续传")
            else:
                os.rmdir(workdir)
            raise
        shutil.rmtree(workdir, ignore_errors=True)
        return result


_ACTIVE_CLIENT = None


def close_active_client() -> None:
    global _ACTIVE_CLIENT
    client, _ACTIVE_CLIENT = _ACTIVE_CLIENT, None
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def _browser_path(url: str, args, ffmpeg: str | None, ffprobe: str | None,
                  request: DownloadRequest) -> DownloadResult:
    browser_args = copy.copy(args)
    browser_args.engine = "browser"
    browser_args.candidate = 0
    page_title = None

    def browser_download(address: str, candidates=(), index=0) -> DownloadResult:
        close_active_client()
        page_client = make_client(browser_args, url)
        return process_native(address, browser_args, ffmpeg, ffprobe, client=page_client,
                              request=request, candidates=candidates, candidate_index=index,
                              page_title=page_title)

    errors = []
    tried_address = None
    if request.plan is not None and request.plan.kind != "external":
        tried_address = request.plan.source_url
        try:
            return browser_download(tried_address)
        except (OutputError, SelectionError, ExternalAudioError, SampleUnsupportedError, LoginRequiredError):
            raise
        except VDLError as exc:
            if not request.interactive or _looks_like_media_url(url):
                raise
            errors.append(f"原候选: {exc}")
            warn(errors[-1])
            close_active_client()
    if _looks_like_media_url(url):
        candidate_indexes(args.candidate, 1)
        return browser_download(url)

    def sniff_once():
        current = active_session(url)
        can_auto_manual = (
            getattr(args, "tty", False)
            and not getattr(args, "no_login", False)
            and not getattr(browser_args, "browser_cdp", None)
            and not getattr(browser_args, "browser_profile", None)
        )
        return browser_sniff_media(
            url, browser_args,
            cdp=getattr(browser_args, "browser_cdp", None),
            profile=getattr(browser_args, "browser_profile", None),
            cookies=(current or {}).get("cookies"),
            challenge_timeout=8.0 if can_auto_manual or request.on_manual_ready else 30.0,
            reuse_page=bool(getattr(browser_args, "manual_browser_session", False)
                            and getattr(browser_args, "browser_cdp", None)),
            reuse_target=getattr(browser_args, "manual_page_url", None),
        )

    try:
        try:
            candidates, page_title = sniff_once()
        except LoginRequiredError as exc:
            if getattr(args, "manual_browser_session", False):
                raise VDLError(
                    f"{exc}\n"
                    "人工验证窗口仍要求登录，已停止且未修改会话快照。"
                    "请重新运行，并在打开的 Chrome 窗口中完成登录。"
                ) from exc
            if not getattr(args, "tty", False) or getattr(args, "no_login", False):
                raise LoginRequiredError(
                    f"需要登录：{exc}\n"
                    "请在终端运行以下命令，将 URL 换成原播放页地址：\n  vdl --browser-login 'URL'\n"
                    "（当前是非交互环境，vdl 不会自动打开登录窗口）"
                ) from exc
            warn(f"{exc}；打开登录窗口…")
            run_browser_login(url, args)
            candidates, page_title = sniff_once()
    except ChallengeRequiredError as exc:
        if getattr(args, "browser_cdp", None) or getattr(args, "browser_profile", None):
            raise VDLError(
                f"{exc}\n"
                "请在已连接的 Chrome 中完成人机验证，或改用 --browser-manual 打开独立窗口"
            ) from exc
        if not getattr(args, "tty", False) or getattr(args, "no_login", False):
            raise VDLError(
                f"{exc}\n"
                "需要人工完成人机验证，但当前不会自动打开浏览器窗口。\n"
                "请在终端运行：vdl --browser-manual 'URL'（或去掉 --no-login），"
                "也可先用 vdl --browser-login 'URL' 刷新会话"
            ) from exc
        warn(f"{exc}；正在打开独立 Chrome 窗口等待人工完成验证…")
        session = _ManualBrowserSession(url)
        with session as cdp:
            auto_args = copy.copy(args)
            auto_args.browser_cdp = cdp
            auto_args.browser_profile = None
            auto_args.filter_waf_cookies = True
            auto_args.manual_browser_session = True
            auto_args.manual_page_url = session.page_url
            return _browser_path(url, auto_args, ffmpeg, ffprobe, request)
    except LoginRequiredError:
        raise
    except VDLError as exc:
        raise VDLError(f"浏览器嗅探失败：{exc}") from exc

    if request.reviewer:
        request.reviewer.check_candidates(candidates)
    if args.info:
        describe_candidates(candidates)
    indexes = candidate_indexes(args.candidate, len(candidates))
    if isinstance(args.candidate, tuple) and len(indexes) > 1 and not args.info:
        batch = VideoBatch(candidates, indexes, page_title)
        client = make_client(browser_args, url)
        client.preflight = True
        try:
            return process_batch(batch, request, browser_args, ffmpeg, ffprobe, client, "browser")
        finally:
            client.close()
    indexed = [(i, address) for i in indexes for address in candidates[i - 1].urls
               if args.candidate != 0 or address != tried_address]
    if not indexed:
        if args.info or args.candidate != 0:
            raise VDLError("浏览器也没有嗅探到可用的媒体地址")
        warn("浏览器没有嗅探到可用地址，改用浏览器直接取流")
        return browser_download(url)

    native_args = copy.copy(args)
    native_args.engine = "native"
    native_args.candidate = 0
    native_args.referer = args.referer or url
    native_args.cookie_origin = url
    for index, address in indexed:
        if not args.info:
            info(f"候选 #{index}: {preview_address(address)[:140]}")
        before = request.plan
        try:
            return process_native(address, native_args, ffmpeg, ffprobe, request=request,
                                  candidates=candidates, candidate_index=index, page_title=page_title)
        except (OutputError, SelectionError, ExternalAudioError, LoginRequiredError):
            raise
        except SampleUnsupportedError as exc:
            if args.candidate != 0:
                raise
            errors.append(f"候选 #{index}: {exc}")
            continue
        except VDLError as exc:
            errors.append(f"候选 #{index} 原生: {exc}")
            warn(errors[-1])

        warn(f"候选 #{index} 改用浏览器传输层重试")
        latest = request.plan
        if latest is not None and latest is not before and latest.kind != "external":
            address, candidates_for_plan, selected = latest.source_url, latest.candidates, latest.candidate_index
        else:
            candidates_for_plan, selected = candidates, index
        try:
            return browser_download(address, candidates_for_plan, selected)
        except (OutputError, SelectionError, ExternalAudioError, LoginRequiredError):
            raise
        except (VDLError, urllib.error.HTTPError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            errors.append(f"候选 #{index} 浏览器: {exc}")
            warn(errors[-1])
            close_active_client()
            if request.plan is not None and not request.interactive:
                break  # 非交互任务只能以原计划回落。
    raise VDLError("浏览器候选失败：\n  " + "\n  ".join(errors[-6:]))


def run_url(request: DownloadRequest, args: TaskOptions, ffmpeg: str | None,
            ffprobe: str | None) -> DownloadResult:
    """运行一次任务。交互中使用同一个客户端与计划，任务结束后释放浏览器。"""
    args = dataclasses.replace(args, interactive=request.interactive)
    try:
        return _run_url(request, args, ffmpeg, ffprobe)
    finally:
        close_active_client()


def _run_url(request: DownloadRequest, args: TaskOptions, ffmpeg: str | None,
             ffprobe: str | None) -> DownloadResult:
    url = request.source_url
    if getattr(args, "browser_manual", False):
        if not browser_ready():
            raise VDLError("人工验证模式需要 playwright：.venv/bin/pip install playwright")
        session = _ManualBrowserSession(url, on_wait=request.on_manual_wait)
        with session as cdp:
            if request.on_manual_ready:
                request.on_manual_ready(session.close)
            manual_args = copy.copy(args)
            manual_args.engine = "browser"
            manual_args.browser_cdp = cdp
            manual_args.browser_manual = False
            manual_args.filter_waf_cookies = True
            manual_args.manual_browser_session = True
            manual_args.manual_page_url = session.page_url
            return _browser_path(url, manual_args, ffmpeg, ffprobe, request)
    engine = args.engine
    if engine == "yt-dlp":
        return process_ytdlp(url, args, ffmpeg, ffprobe, request)
    if engine == "native":
        return process_native(url, args, ffmpeg, ffprobe, request=request)
    if engine == "browser":
        if not browser_ready():
            raise VDLError("浏览器引擎需要 playwright：.venv/bin/pip install playwright")
        return _browser_path(url, args, ffmpeg, ffprobe, request)
    try:
        return process_native(url, args, ffmpeg, ffprobe, request=request)
    except (OutputError, SelectionError, SampleUnsupportedError, LoginRequiredError):
        raise
    except VDLError as exc:
        errors = [f"原生: {exc}"]
        request.require_audio = isinstance(exc, ExternalAudioError)
        warn(f"内置引擎失败：{exc}")
        if isinstance(exc, UnsupportedError) and request.plan is None and not args.info and args.candidate == 0:
            if find_ytdlp() is not None:
                if args.max_segments:
                    raise SampleUnsupportedError("yt-dlp 无法保证按段抽样，已停止") from exc
                warn("改用 yt-dlp 引擎重试")
                try:
                    return process_ytdlp(url, args, ffmpeg, ffprobe, request)
                except (OutputError, SelectionError, SampleUnsupportedError, LoginRequiredError):
                    raise
                except VDLError as fallback_error:
                    errors.append(f"yt-dlp: {fallback_error}")
                    warn(errors[-1])
        if request.require_audio or not browser_ready():
            raise VDLError("下载失败：\n  " + "\n  ".join(errors)) from exc
        warn("改用浏览器引擎重试")
        close_active_client()
        try:
            return _browser_path(url, args, ffmpeg, ffprobe, request)
        except (OutputError, SelectionError, SampleUnsupportedError, LoginRequiredError):
            raise
        except VDLError as browser_error:
            errors.append(f"浏览器: {browser_error}")
            raise VDLError("引擎回落失败：\n  " + "\n  ".join(errors)) from browser_error
