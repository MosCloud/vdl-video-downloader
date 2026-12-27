"""终端输出和单行进度。重定向时只输出普通日志，不使用后台刷新线程。"""
from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from collections.abc import Callable

from vdl_core.results import TransferProgress


class _C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GRN = "\033[32m"
    YEL = "\033[33m"
    BLU = "\033[34m"
    MAG = "\033[35m"
    CYA = "\033[36m"
    GRAY = "\033[90m"


_USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def paint(text: str, *codes: str) -> str:
    if not _USE_COLOR or not codes or not text:
        return text
    return "".join(codes) + text + _C.RESET


_LOG_LOCK = threading.Lock()
_row_width = 0


def log(msg: str) -> None:
    global _row_width
    with _LOG_LOCK:
        if _row_width:
            # 先结束进度行，下一次刷新不能盖住这条消息。
            print()
            _row_width = 0
        print(msg, flush=True)


def info(msg: str) -> None:
    log(f"{paint('[i]', _C.CYA)} {msg}")


def ok(msg: str) -> None:
    log(f"{paint('[✓]', _C.GRN)} {msg}")


def warn(msg: str) -> None:
    log(f"{paint('[!]', _C.YEL)} {msg}")


def fail(msg: str) -> None:
    log(f"{paint('[✗]', _C.RED)} {msg}")


def dbg(msg: str) -> None:
    if os.environ.get("VDL_DEBUG"):
        log(f"{paint('[d]', _C.DIM)} {msg}")


def human_size(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0 or unit == "TiB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024.0
    return f"{n:.1f}TiB"


def human_time(sec: float) -> str:
    if sec is None or sec != sec or sec < 0 or sec == float("inf"):
        return "--:--"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def elapsed_time(seconds: float) -> str:
    if seconds < 0.1:
        return "不足 0.1 秒"
    return f"{seconds:.1f} 秒" if seconds < 10 else human_time(seconds)


def cells(text: str) -> int:
    """终端颜色控制符不占显示列。"""
    if "\x1b" in text:
        text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def menu(options: list[str]) -> str:
    width = shutil.get_terminal_size().columns
    lines = []
    current = ""
    for option in options:
        line = f"{current}   {option}" if current else option
        if current and cells(line) >= width:
            lines.append(current)
            current = option
        else:
            current = line
    return "\n".join([*lines, current]) + "\n> "


def progress_line(done: int, total: int | None, speed: float, eta: float | None, *,
                  segments: bool, columns: int) -> str:
    """优先给出阶段与进度，按可用列宽补充速度、剩余时间和计数。"""
    width = max(1, columns - 1)
    prefix = "下载中  "
    amount = f"{done}/{total} 段" if segments else human_size(done)
    if not segments and total:
        amount += "/" + human_size(total)
    value = amount
    if total:
        color = _C.GRN if done >= total else _C.CYA
        percent = "100.0%" if done >= total else f"{min(99.9, done / total * 100):.1f}%"
        value = paint(percent, _C.BOLD, color)
    if cells(prefix + value) > width:
        return value if cells(value) <= width else "下载中"[:width // 2]
    details = value
    for part in (f"{human_size(speed)}/s" if speed else "",
                 "ETA " + human_time(eta) if eta is not None else "",
                 amount if total and columns >= 72 else ""):
        if part and cells(prefix + details + "  " + part) <= width:
            details += "  " + part
    room = min(20, width - cells(prefix + details) - 2)
    if total and columns >= 52 and room >= 8:
        # 按八分之一格向下取整，最后一格只在传输完成时填满。
        filled, fraction = divmod(min(done, total) * room * 8 // total, 8)
        bar = "█" * filled + ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")[fraction]
        prefix += paint(bar, color) + paint("░" * (room - len(bar)), _C.GRAY) + "  "
    return prefix + details


def _draw(line: str, final: bool) -> None:
    global _row_width
    with _LOG_LOCK:
        width = cells(line)
        if _row_width:
            sys.stdout.write("\r")
        sys.stdout.write(line + " " * max(0, _row_width - width))
        if final:
            sys.stdout.write("\n")
        sys.stdout.flush()
        _row_width = 0 if final else width


class _Progress:
    """按单调时钟限频，续传的旧数据只计入完成量。"""
    segments = False
    interval = 0.2

    def __init__(self, label: str, total: int | None, quiet: bool = False,
                 on_progress: Callable[[TransferProgress], None] | None = None):
        self.label = label
        self.total = total
        self.done = self.nbytes = self.reused = 0
        self.on_progress = on_progress
        self.active = not quiet and (on_progress is not None or sys.stdout.isatty())
        self.started = self.last = time.monotonic()
        self.lock = threading.Lock()
        self._reporter: threading.Thread | None = None
        self.hinted = False

    def _advance(self, units: int, received: int) -> None:
        with self.lock:
            self.done += units
            self.nbytes += received
            if not received:
                self.reused += units
            if self.active and self._reporter is None and self.done != self.total:
                self._render(final=False)

    def _render(self, final: bool) -> None:
        now = time.monotonic()
        if not final and self._reporter is None and now - self.last < self.interval:
            return
        self.last = now
        elapsed = now - self.started
        measured = self.done - self.reused
        speed = self.nbytes / elapsed if elapsed >= 0.2 else 0
        eta = None
        if speed and self.total and self.done < self.total and measured:
            eta = (self.total - self.done) * elapsed / measured
        if self.on_progress is not None:
            self.on_progress(TransferProgress("segment" if self.segments else "byte",
                                              self.done, self.total, self.nbytes, speed, eta))
            return
        line = progress_line(self.done, self.total, speed, eta, segments=self.segments,
                             columns=shutil.get_terminal_size().columns)
        _draw(line, final)
        if (not self.segments and not final and not self.hinted
                and elapsed >= 8 and 0 < speed < 200 * 1024):
            self.hinted = True
            warn("速度偏低，请检查网络或尝试调整并发数")

    def finish(self) -> None:
        if self.active:
            with self.lock:
                self._render(final=True)
                self.active = False

    def __enter__(self):
        # 下一次读取或分片完成可能要等很久。App 定时读取最新计数，终端仍随写入刷新。
        if self.active and self.on_progress is not None:
            self._stop = threading.Event()
            self._reporter = threading.Thread(target=self._report, daemon=True)
            self._reporter.start()
        return self

    def _report(self) -> None:
        last = 0
        while not self._stop.wait(self.interval):
            with self.lock:
                # 轨道终值只由 finish 发送一次，避免多轨累计时重复计数。
                if self.active and self.done not in (last, self.total):
                    self._render(final=False)
                    last = self.done

    def __exit__(self, exc_type, exc, tb):
        if self._reporter is not None:
            self._stop.set()
            self._reporter.join()
        if exc_type is None:
            self.finish()


class ByteProgress(_Progress):
    def advance(self, n: int, *, reused: bool = False) -> None:
        self._advance(n, 0 if reused else n)


class TrackProgress(_Progress):
    segments = True

    def tick(self, nbytes: int) -> None:
        self._advance(1, nbytes)
