"""本地写入的空间与路径检查。只读取文件系统，不创建探测文件。"""

from __future__ import annotations

import errno
import math
import os
import shutil
import stat
from dataclasses import dataclass


DISK_FULL = "磁盘空间不足或已达配额，请释放空间后重试"


def write_failure(exc: OSError) -> str | None:
    if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
        return DISK_FULL
    if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOTDIR, errno.EISDIR):
        location = f"（{exc.filename}）" if exc.filename else ""
        return f"保存位置不可写或目录被占用{location}，请检查目录权限或更换保存位置"
    return None


def reports_disk_full(stderr: str) -> bool:
    message = stderr.lower()
    return "no space left on device" in message or "disk quota exceeded" in message


@dataclass(frozen=True)
class Space:
    device: int
    free: int | None


def directory_space(directory: str) -> Space:
    """未创建目录时查最近的现有父目录。空间查询失败不应阻止写入。"""
    path = os.path.abspath(directory)
    while True:
        try:
            current = os.stat(path)
            break
        except FileNotFoundError:
            parent = os.path.dirname(path)
            if parent == path or os.path.islink(path):
                raise NotADirectoryError(errno.ENOTDIR, "目录不存在", path)
            path = parent
    if not stat.S_ISDIR(current.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, "目录被文件占用", path)
    if not os.access(path, os.W_OK | os.X_OK):
        raise PermissionError(errno.EACCES, "目录不可写", path)
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        free = None
    return Space(current.st_dev, free)


def direct_parts(path: str, total: int) -> list[tuple[int, int, str]]:
    """与实际 Range 请求共用同一组分块边界。"""
    part_len = max(4 * 1024 * 1024, math.ceil(total / 64))
    return [(start, min(total, start + part_len) - 1, f"{path}.part.{index}")
            for index, start in enumerate(range(0, total, part_len))]


def file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except FileNotFoundError:
        return 0


def direct_required(path: str, total: int, *, parallel: bool, resume: bool) -> int:
    """只对已确认归属的任务目录计算增量，旧成品不计入可用量。"""
    if not os.path.isdir(os.path.dirname(path)):
        return 2 * total if parallel else total
    if resume and file_size(path) == total:
        return 0
    # 不续传时同名临时文件会以 wb 重新打开，也无需为其已有字节重复留空间。
    if not parallel:
        return max(0, total - file_size(path + ".part"))
    remaining = sum(max(0, end - start + 1 - file_size(part))
                    for start, end, part in direct_parts(path, total))
    return remaining + max(0, total - file_size(path + ".merged"))
