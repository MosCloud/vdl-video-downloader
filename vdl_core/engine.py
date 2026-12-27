"""媒体发现、解析与传输引擎，以及封装、校验所需的底层能力。"""
from __future__ import annotations

import base64
import concurrent.futures as futures
import dataclasses
import hashlib
import http.client
import http.cookiejar
import io
import json
import math
import os
import queue
import random
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from contextlib import ExitStack

from vdl_core import storage
from vdl_core.config import DEFAULT_CONCURRENCY
from vdl_core.discovery import (
    _is_ad_host, _is_preview_media, _looks_like_media_url, extract_video_candidates, VideoCandidate,
)
from vdl_core.metadata import disposition_filename_stem, guess_ext_from_url, playback_page_title
from vdl_core.results import TransferProgress
from vdl_core.terminal import (
    _C, ByteProgress, dbg, human_size, human_time, info, paint, TrackProgress, warn,
)
from vdl_core.verification import truncated_mdat


class VDLError(Exception):
    """可预期的失败：给出人话，不打印 traceback。"""


class UnsupportedError(VDLError):
    """当前实现不支持的形态（如 DRM）。"""


class NoMediaFound(UnsupportedError):
    """静态网页没有可识别的媒体地址，允许入口询问是否使用浏览器。"""


class ExternalAudioError(UnsupportedError):
    """HLS 的选定变体声明了独立音频清单。"""


class DownloadCancelled(Exception):
    """用户在下载确认时退出。"""


class SelectionError(VDLError):
    """已知候选无法满足用户的选择。"""


class OutputError(VDLError):
    """本地封装或发布失败，引擎回落不会解决。"""


class InsufficientSpace(OutputError):
    """需要释放空间或选择其他卷。"""


class SampleUnsupportedError(VDLError):
    """当前来源无法兑现已请求的按段抽样。"""


class _RangeIgnored(Exception):
    """服务端在分块请求中忽略了 Range 头，需要回退单连接。"""


class ExpiredError(VDLError):
    """URL 签名/Cookie 过期，需要刷新清单。"""

    # 仅在探测阶段记录重定向前的地址，供入口区分播放页与后续媒体请求。
    probe_url: str | None = None


class TransientError(VDLError):
    """可重试的网络错误。"""


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def sanitize_filename(name: str, max_len: int = 120) -> str:
    name = urllib.parse.unquote(name)
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    name = re.sub(r"\s+", " ", name)
    if len(name) > max_len:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 5:
            name = stem[: max_len - len(ext) - 1] + "." + ext
        else:
            name = name[:max_len]
    return name or "video"


def find_tool(name: str, explicit: str | None = None) -> str | None:
    """在 PATH、VDL_<NAME> 环境变量、常见位置中定位可执行文件。"""
    if explicit:
        if os.path.isfile(explicit) and os.access(explicit, os.X_OK):
            return explicit
        raise VDLError(f"--{name} 指定的路径不可执行: {explicit}")
    env = os.environ.get("VDL_" + name.upper().replace("-", "_"))
    if env and os.path.isfile(env) and os.access(env, os.X_OK):
        return env
    found = shutil.which(name)
    if found:
        return found
    # Windows 上 ffmpeg.exe 之类
    for cand in (name + ".exe",):
        found = shutil.which(cand)
        if found:
            return found
    # macOS 应用内自带的 ffmpeg（只读探测，不写死）
    for base in (
        os.path.expanduser("~/Library/Application Support"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
    ):
        if not os.path.isdir(base):
            continue
        try:
            for entry in os.listdir(base):
                p = os.path.join(base, entry, "ffmpeg", name)
                if os.path.isfile(p) and os.access(p, os.X_OK):
                    return p
        except OSError:
            pass
    return None


def run_cmd(
    argv: list[str],
    timeout: float = 3600,
    stdin_data: bytes | None = None,
    *, show_stdout: bool = False,
) -> tuple[int, str, str]:
    """执行外部命令，返回 (rc, stdout, stderr)。永不因为 rc != 0 抛异常。"""
    dbg(f"exec: {os.path.basename(argv[0])}")
    try:
        proc = subprocess.run(
            argv,
            input=stdin_data,
            stdout=None if show_stdout else subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise VDLError(f"找不到可执行文件: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise VDLError(f"命令超时: {argv[0]}") from exc
    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    return proc.returncode, out, err


# ---------------------------------------------------------------------------
# AES-128-CBC 解密（多后端，逐级降级）
# ---------------------------------------------------------------------------
#
# HLS 的 AES-128 是链路级加密：密钥通过同一条会话可取，属于“客户端本来就能
# 解密”的范畴，不是 DRM。这里按性能从高到低挑后端，最终有一个纯 Python 实现
# 保证零依赖可跑。

_AES_BACKEND: str | None = None


def _gmul(a: int, b: int) -> int:
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return r


def _build_aes_tables():
    inv = [0] * 256
    for a in range(1, 256):
        for x in range(1, 256):
            if _gmul(a, x) == 1:
                inv[a] = x
                break

    def affine(x: int) -> int:
        r = 0
        for i in range(5):
            r ^= ((x << i) | (x >> (8 - i))) & 0xFF
        return r ^ 0x63

    sbox = [affine(inv[a]) for a in range(256)]
    isbox = [0] * 256
    for a in range(256):
        isbox[sbox[a]] = a
    return sbox, isbox


_SBOX, _ISBOX = _build_aes_tables()
_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)
_M9 = [_gmul(x, 9) for x in range(256)]
_M11 = [_gmul(x, 11) for x in range(256)]
_M13 = [_gmul(x, 13) for x in range(256)]
_M14 = [_gmul(x, 14) for x in range(256)]


def _aes_expand_key(key: bytes) -> list[list[int]]:
    if len(key) != 16:
        raise VDLError(f"AES-128 要求 16 字节密钥，实际 {len(key)} 字节")
    w = [list(key[i * 4 : i * 4 + 4]) for i in range(4)]
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[b] for b in t]
            t[0] ^= _RCON[i // 4]
        w.append([w[i - 4][j] ^ t[j] for j in range(4)])
    return w


def _aes_ark(s, w, rnd: int) -> None:
    for c in range(4):
        for r in range(4):
            s[c][r] ^= w[rnd * 4 + c][r]


def _aes_inv_shift_rows(s) -> None:
    for r in range(1, 4):
        col = [s[c][r] for c in range(4)]
        col = col[-r:] + col[:-r]
        for c in range(4):
            s[c][r] = col[c]


def _aes_inv_mix_columns(s) -> None:
    for c in range(4):
        a0, a1, a2, a3 = s[c]
        s[c] = [
            _M14[a0] ^ _M11[a1] ^ _M13[a2] ^ _M9[a3],
            _M9[a0] ^ _M14[a1] ^ _M11[a2] ^ _M13[a3],
            _M13[a0] ^ _M9[a1] ^ _M14[a2] ^ _M11[a3],
            _M11[a0] ^ _M13[a1] ^ _M9[a2] ^ _M14[a3],
        ]


def _aes_decrypt_block(block: bytes, w) -> bytes:
    s = [list(block[i * 4 : i * 4 + 4]) for i in range(4)]
    _aes_ark(s, w, 10)
    for rnd in range(9, 0, -1):
        _aes_inv_shift_rows(s)
        for c in range(4):
            for r in range(4):
                s[c][r] = _ISBOX[s[c][r]]
        _aes_ark(s, w, rnd)
        _aes_inv_mix_columns(s)
    _aes_inv_shift_rows(s)
    for c in range(4):
        for r in range(4):
            s[c][r] = _ISBOX[s[c][r]]
    _aes_ark(s, w, 0)
    return bytes(b for col in s for b in col)


def _py_aes_cbc_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    w = _aes_expand_key(key)
    out = bytearray()
    prev = iv
    n = len(data) - (len(data) % 16)
    for i in range(0, n, 16):
        blk = data[i : i + 16]
        dec = _aes_decrypt_block(blk, w)
        out += bytes(a ^ b for a, b in zip(dec, prev))
        prev = blk
    return bytes(out)


class _BackendUnavailable(Exception):
    pass


def _aes_via_cryptography(data: bytes, key: bytes, iv: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:
        raise _BackendUnavailable(str(exc)) from exc
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return dec.update(data) + dec.finalize()


def _aes_via_pycryptodome(data: bytes, key: bytes, iv: bytes) -> bytes:
    try:
        from Cryptodome.Cipher import AES as _AES  # noqa: N814
    except ImportError:
        try:
            from Crypto.Cipher import AES as _AES  # type: ignore[no-redef]  # noqa: N814
        except ImportError as exc:
            raise _BackendUnavailable(str(exc)) from exc
    return _AES.new(key, _AES.MODE_CBC, iv).decrypt(data)


def _aes_via_openssl(data: bytes, key: bytes, iv: bytes) -> bytes:
    openssl = shutil.which("openssl")
    if not openssl:
        raise _BackendUnavailable("openssl 不在 PATH")
    cmd = [openssl, "enc", "-d", "-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex()]
    try:
        proc = subprocess.run(
            cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _BackendUnavailable(str(exc)) from exc
    if proc.returncode != 0:
        raise _BackendUnavailable(proc.stderr.decode("utf-8", "replace")[:200])
    # 注意：必须拿原始 bytes，不能走 run_cmd（它按 utf-8 解码会破坏二进制）
    return proc.stdout


def _aes_via_python(data: bytes, key: bytes, iv: bytes) -> bytes:
    return _py_aes_cbc_decrypt(data, key, iv)


_AES_IMPL = {
    "cryptography": _aes_via_cryptography,
    "pycryptodome": _aes_via_pycryptodome,
    "openssl": _aes_via_openssl,
    "python": _aes_via_python,
}


def aes_cbc_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """AES-128-CBC 解密并去掉 PKCS#7 填充。

    后端按 cryptography > pycryptodome > openssl CLI > 纯 Python 依次尝试，
    命中一次后记住，后续分片直接走最快的路径。
    """
    global _AES_BACKEND
    if len(key) != 16:
        raise VDLError(f"AES-128 密钥长度异常: {len(key)}")
    if len(iv) != 16:
        raise VDLError(f"AES IV 长度异常: {len(iv)}")
    if len(data) % 16 != 0:
        # 有些站点会截断最后一个分片；能解多少解多少
        data = data[: len(data) - (len(data) % 16)]
    if not data:
        return b""

    order = ([_AES_BACKEND] if _AES_BACKEND else []) + [
        b for b in ("cryptography", "pycryptodome", "openssl", "python")
        if b != _AES_BACKEND
    ]
    last_err = ""
    for name in order:
        try:
            plain = _AES_IMPL[name](data, key, iv)
        except _BackendUnavailable as exc:
            last_err = f"{name}: {exc}"
            continue
        _AES_BACKEND = name
        return _unpad_pkcs7(plain)
    raise VDLError(f"没有可用的 AES 解密后端（{last_err}）")


def _unpad_pkcs7(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and len(data) >= pad and data[-pad:] == bytes([pad]) * pad:
        return data[:-pad]
    return data


# ---------------------------------------------------------------------------
# HTTP 客户端：Cookie / 请求头 / 重试 / 限速
# ---------------------------------------------------------------------------

# 浏览器 UA 必须与本机 Chrome 版本一致：写死一个旧版本号会与真实的
# sec-ch-ua、TLS/JS 指纹冲突，Cloudflare 会判定为伪装、挑战永不通过。
# 这里只保留 macOS 平台串（本项目当前仅支持 macOS），版本号一律运行时探测；
# 探测失败时由调用方决定报错还是告警（浏览器引擎必须报错，原生可降级）。
_CHROME_UA_TEMPLATE = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
)
_CHROME_INFO_PLIST = "/Applications/Google Chrome.app/Contents/Info.plist"
_CHROME_BINARY = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
_CHROME_VERSION: str | None = None
_CHROME_VERSION_DONE = False


def chrome_major(version: str | None) -> str | None:
    """从 "158.0.8127.89" 取出主版本号；非法输入返回 None。"""
    if not version:
        return None
    match = re.match(r"\s*(\d+)\.", str(version))
    return match.group(1) if match else None


def chrome_ua(version: str | None) -> str | None:
    """按版本号生成与真实 Chrome 一致的 UA；无法解析版本时返回 None。"""
    major = chrome_major(version)
    return _CHROME_UA_TEMPLATE.format(major=major) if major else None


def _probe_chrome_version() -> str | None:
    """探测本机 Chrome 版本（仅 macOS）：Info.plist 优先，其次 --version。"""
    if sys.platform != "darwin":
        return None
    if os.path.isfile(_CHROME_INFO_PLIST):
        try:
            rc, out, _ = run_cmd(
                ["/usr/bin/plutil", "-extract", "CFBundleShortVersionString",
                 "raw", _CHROME_INFO_PLIST],
                timeout=10,
            )
        except VDLError:
            rc, out = 1, ""
        if rc == 0 and chrome_major(out):
            return out.strip()
    if os.path.isfile(_CHROME_BINARY):
        try:
            rc, out, _ = run_cmd([_CHROME_BINARY, "--version"], timeout=15)
        except VDLError:
            rc, out = 1, ""
        match = re.search(r"(\d+\.\d+\.\d+\.\d+)", out)
        if rc == 0 and match:
            return match.group(1)
    return None


def detect_chrome_version() -> str | None:
    """带缓存的版本探测；探测不到返回 None（只探测一次）。"""
    global _CHROME_VERSION, _CHROME_VERSION_DONE
    if not _CHROME_VERSION_DONE:
        _CHROME_VERSION = _probe_chrome_version()
        _CHROME_VERSION_DONE = True
    return _CHROME_VERSION


class RateLimiter:
    """全局令牌桶：按字节速率平滑限速，避免把对端打爆。"""

    def __init__(self, bytes_per_sec: float | None):
        self.rate = float(bytes_per_sec) if bytes_per_sec else 0.0
        self._lock = threading.Lock()
        self._sent = 0
        self._t0 = time.monotonic()

    def consume(self, n: int) -> None:
        if self.rate <= 0:
            return
        with self._lock:
            self._sent += n
            target = self._sent / self.rate
            elapsed = time.monotonic() - self._t0
        delay = target - elapsed
        if delay > 0:
            time.sleep(min(delay, 5.0))


# ---------------------------------------------------------------------------
# 站点会话快照：登录一次，之后注入
# ---------------------------------------------------------------------------
#
# 需要登录的站点，凭据往往是一组 cookie（含会话 cookie）。profile 复制或浏览器
# 重启都会让会话失效，只能在浏览器进程存活时导出、再注入到新的上下文。快照仅
# 保存在本机，文件权限 0600，只包含目标主域的 cookie。

_SESSION_DEFAULT_HOME = os.path.join(
    os.path.expanduser("~"), "Library", "Application Support", "vdl", "sessions"
)
_SECOND_LEVEL = {"co", "com", "net", "org", "gov", "edu", "ac", "or", "ne"}


def session_home() -> str:
    """会话目录；VDL_SESSION_DIR 可覆盖（便于测试或放到加密卷）。"""
    return os.environ.get("VDL_SESSION_DIR") or _SESSION_DEFAULT_HOME


class LoginRequiredError(VDLError):
    """页面需要登录态，但当前没有可用会话。"""


class ChallengeRequiredError(VDLError):
    """页面停在 Cloudflare 等挑战页，需要人工完成验证。"""


class ManualWindowClosed(VDLError):
    """用户在验证完成前关闭了临时浏览器。"""


class ManualVerificationTimeout(VDLError):
    """等待用户完成网站验证超时。"""


def session_domain(url: str | None) -> str | None:
    """会话归并用的主域：www.example.com → example.com；也接受裸域名。"""
    raw = (url or "").strip()
    if raw and "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urllib.parse.urlsplit(raw).hostname or "").lower().strip(".")
    except ValueError:
        return None
    if not host or " " in host or not re.fullmatch(r"[a-z0-9.-]+", host):
        return None
    if host.replace(".", "").isdigit() or ":" in host:
        return host
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    if len(parts[-2]) <= 3 and parts[-2] in _SECOND_LEVEL:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def session_path(domain: str) -> str:
    safe = re.sub(r"[^a-z0-9.-]", "_", domain.lower())
    return os.path.join(session_home(), f"{safe}.json")


def _cookie_matches_domain(cookie: dict, domain: str) -> bool:
    host = str(cookie.get("domain") or "").lstrip(".").lower()
    return bool(host) and (host == domain or host.endswith("." + domain))


def load_session(url: str | None) -> dict | None:
    domain = session_domain(url)
    if not domain:
        return None
    try:
        with open(session_path(domain), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    cookies = [
        cookie for cookie in data.get("cookies") or []
        if isinstance(cookie, dict) and cookie.get("name")
        and _cookie_matches_domain(cookie, domain)
    ]
    if not cookies:
        return None
    data["cookies"] = cookies
    if not data.get("exported_at_ts"):
        try:
            data["exported_at_ts"] = os.path.getmtime(session_path(domain))
        except OSError:
            pass
    return data


def save_session(url: str, cookies, user_agent: str | None = None) -> str:
    domain = session_domain(url)
    if not domain:
        raise VDLError("无法从 URL 解析主域，不能保存会话")
    keep = []
    for cookie in cookies or []:
        if not isinstance(cookie, dict) or not cookie.get("name"):
            continue
        if not _cookie_matches_domain(cookie, domain):
            continue
        item = {
            "name": cookie["name"],
            "value": cookie.get("value", ""),
            "domain": cookie.get("domain", ""),
            "path": cookie.get("path", "/") or "/",
            "secure": bool(cookie.get("secure")),
            "httpOnly": bool(cookie.get("httpOnly")),
            "sameSite": cookie.get("sameSite") or "Lax",
        }
        if cookie.get("expires") and float(cookie["expires"]) > 0:
            item["expires"] = float(cookie["expires"])
        keep.append(item)
    if not keep:
        raise VDLError(f"没有拿到 {domain} 的 cookie，登录可能没有成功")
    os.makedirs(session_home(), mode=0o700, exist_ok=True)
    path = session_path(domain)
    tmp = path + ".tmp"
    payload = {
        "host": domain,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "exported_at_ts": time.time(),
        "user_agent": user_agent or "",
        "cookies": keep,
    }
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                   "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


def clear_session(target: str) -> str | None:
    domain = session_domain(target) or target
    path = session_path(domain)
    try:
        os.unlink(path)
    except OSError:
        return None
    return path


def session_cookie_header(session: dict | None) -> str | None:
    if not session:
        return None
    pairs = [f"{c['name']}={c.get('value', '')}" for c in session.get("cookies") or []]
    return "; ".join(pairs) if pairs else None


def active_session(url: str | None) -> dict | None:
    """只返回仍然有效的会话：最早的持久 cookie 已过期就当作未登录。"""
    session = load_session(url)
    if not session:
        return None
    expiry = session_expiry(session)
    if expiry is not None and expiry <= time.time():
        return None
    return session


_SHORT_COOKIE_LIFETIME = 86400.0  # 一天以内算短寿命（反爬/WAF），不参与会话到期判断


def _cookie_lifetime(cookie: dict, exported_at: float) -> float | None:
    expires = cookie.get("expires")
    if not expires or not exported_at:
        return None
    return float(expires) - float(exported_at)


def session_short_cookies(session: dict | None) -> list[str]:
    """寿命不足一天的 cookie（如反爬系统下发的短票），只做展示，不决定会话是否过期。"""
    if not session:
        return []
    base = float(session.get("exported_at_ts") or 0)
    if not base:
        return []
    names = []
    for cookie in session.get("cookies") or []:
        lifetime = _cookie_lifetime(cookie, base)
        if lifetime is not None and lifetime < _SHORT_COOKIE_LIFETIME:
            names.append(str(cookie.get("name") or ""))
    return sorted(name for name in names if name)


def session_expiry(session: dict | None) -> float | None:
    """登录相关 cookie 的最早到期时间。

    只统计「签发后寿命 >= 1 天」的 cookie；反爬系统几分钟就换的短票
    不参与，否则会把有效会话误判成已过期。
    """
    if not session:
        return None
    base = float(session.get("exported_at_ts") or 0)
    long_lived: list[float] = []
    every: list[float] = []
    for cookie in session.get("cookies") or []:
        expires = cookie.get("expires")
        if not expires:
            continue
        expires = float(expires)
        every.append(expires)
        lifetime = _cookie_lifetime(cookie, base)
        if lifetime is None or lifetime >= _SHORT_COOKIE_LIFETIME:
            long_lived.append(expires)
    # 只剩短寿命 cookie（或全是会话级）时无法判断登录有效期：返回 None，
    # 由运行时的登录墙检测兜底，避免把有效会话误判成过期。
    return min(long_lived) if long_lived else None


def format_expiry(epoch: float | None) -> str:
    if not epoch:
        return "无持久 cookie（仅会话级）"
    left = epoch - time.time()
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))
    if left <= 0:
        return f"{when}（已过期）"
    return f"{when}（剩 {left / 86400:.1f} 天）"


def session_summary(session: dict, path: str | None = None) -> list[str]:
    cookies = session.get("cookies") or []
    persistent = sum(1 for cookie in cookies if cookie.get("expires"))
    lines = [
        f"主域        {session.get('host')}",
        f"文件        {path or session_path(str(session.get('host') or ''))}",
        f"导出时间    {session.get('exported_at') or '未知'}",
        f"cookie      {len(cookies)} 个（持久 {persistent}，会话级 {len(cookies) - persistent}）",
        f"会话到期    {format_expiry(session_expiry(session))}",
    ]
    short = session_short_cookies(session)
    if short:
        lines.append(f"忽略          {len(short)} 个短寿命 cookie：{'、'.join(short[:6])}"
                     f"{' 等' if len(short) > 6 else ''}（不参与到期判断）")
    return lines


def load_cookies(
    url: str | None, raw_headers=(), cookie_file: str | None = None,
) -> http.cookiejar.MozillaCookieJar:
    policy = http.cookiejar.DefaultCookiePolicy(
        strict_ns_domain=http.cookiejar.DefaultCookiePolicy.DomainStrictNonDomain
    )
    jar = http.cookiejar.MozillaCookieJar(policy=policy)
    origin = urllib.parse.urlsplit(url or "")
    origin_host = http.cookiejar.eff_request_host(urllib.request.Request(url))[1] if origin.hostname else ""

    def add(name, value, domain="", path="/", *, subdomains=False, secure=False, expires=None):
        domain = (domain or origin_host).lower()
        value = str(value)
        if not name or not domain or any(c in f"{domain}{path}{name}{value}" for c in "\r\n\t"):
            return
        domain = "." + domain.lstrip(".") if subdomains else domain.lstrip(".")
        if not subdomains and "." not in domain:
            domain += ".local"  # CookieJar 的单标签主机规范化。
        jar.set_cookie(http.cookiejar.Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain=domain, domain_specified=subdomains, domain_initial_dot=subdomains,
            path=path or "/", path_specified=True, secure=secure,
            expires=expires, discard=expires is None, comment=None,
            comment_url=None, rest={}, rfc2109=False,
        ))

    def add_raw(text):
        if text.lower().startswith("cookie:"):
            text = text.partition(":")[2]
        for entry in text.split(";"):
            name, separator, value = entry.partition("=")
            if separator and origin_host:
                add(name.strip(), value.strip(), secure=origin.scheme == "https")

    def expiry(value, empty_values):
        if value in empty_values:
            return None
        try:
            return int(float(value))
        except (OverflowError, ValueError, TypeError) as exc:
            raise VDLError("Cookie 文件包含无效的过期时间") from exc

    if cookie_file:
        if not os.path.isfile(cookie_file):
            raise VDLError(f"Cookie 文件不存在: {cookie_file}")
        with open(cookie_file, encoding="utf-8-sig") as fh:
            if cookie_file.lower().endswith(".json"):
                try:
                    data = json.load(fh)
                except (UnicodeError, json.JSONDecodeError) as exc:
                    raise VDLError("Cookie JSON 无法解析") from exc
                if isinstance(data, dict) and isinstance(data.get("cookies"), list):
                    data = data["cookies"]
                if isinstance(data, dict):
                    for name, value in data.items():
                        add_raw(f"{name}={value}")
                if isinstance(data, list):
                    for item in data:
                        if not isinstance(item, dict):
                            continue
                        domain = item.get("domain") or ""
                        add(
                            item.get("name", ""), item.get("value", ""), domain, item.get("path", "/") or "/",
                            subdomains=bool(domain) and not item.get("hostOnly", not domain.startswith(".")),
                            secure=item.get("secure", not domain and origin.scheme == "https") is True,
                            expires=expiry(item.get("expirationDate", item.get("expires")), (None, "", -1)),
                        )
            else:
                for line in fh:
                    line = line.rstrip("\r\n").removeprefix("#HttpOnly_")
                    if not line or line.startswith("#"):
                        continue
                    columns = line.split("\t")
                    if len(columns) == 7:
                        domain, include, path, secure, expires, name, value = columns
                        add(
                            name, value, domain, path,
                            subdomains=bool(domain) and include.upper() == "TRUE",
                            secure=secure.upper() == "TRUE",
                            expires=expiry(expires, ("", "0")),
                        )
                    elif len(columns) == 1:
                        add_raw(line)
    for raw in raw_headers:
        if raw:
            add_raw(raw)
    return jar


def _make_ssl_context(insecure: bool = False) -> ssl.SSLContext:
    """构造 TLS 上下文：优先 certifi 的 CA 包，其次系统证书。

    macOS 上 python.org/Homebrew 的 Python 默认 cafile 常缺失或不完整，
    会出现 "unable to get local issuer certificate" —— 浏览器能开、脚本打不开。
    """
    if insecure:
        return ssl._create_unverified_context()
    cafile = os.environ.get("SSL_CERT_FILE")
    if not cafile:
        try:
            import certifi  # noqa: PLC0415

            cafile = certifi.where()
        except ImportError:
            cafile = None
    if not cafile:
        for cand in (
            "/etc/ssl/cert.pem",
            "/opt/homebrew/etc/openssl@4/cert.pem",
            "/opt/homebrew/etc/openssl@3/cert.pem",
            "/usr/local/etc/openssl/cert.pem",
        ):
            if os.path.exists(cand):
                cafile = cand
                break
    try:
        return ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


class _MeteredStream:
    """包一层响应对象：读的时候计数并走全局限速，其余属性透传。"""

    def __init__(self, resp, client: "HttpClient"):
        self._resp = resp
        self._client = client

    def read(self, n: int = -1) -> bytes:
        data = self._resp.read(n)
        if data:
            self._client._note_download(len(data))
        return data

    def close(self) -> None:
        self._resp.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def __getattr__(self, name):
        return getattr(self._resp, name)


@dataclasses.dataclass
class FetchResponse:
    body: bytes
    status: int
    headers: http.client.HTTPMessage | dict[str, str]
    url: str


def _encoded_http_url(url: str) -> str:
    """保留已有百分号转义及查询分隔符，只转换路径和参数中的非 ASCII 字符。"""
    if url.isascii():
        return url

    def encode(text: str) -> str:
        return re.sub(r"[^\x00-\x7f]+", lambda m: urllib.parse.quote(m[0]), text)

    parts = urllib.parse.urlsplit(url)
    return parts._replace(path=encode(parts.path), query=encode(parts.query),
                          fragment=encode(parts.fragment)).geturl()


class HttpClient:
    def __init__(
        self,
        headers: dict[str, str] | None = None,
        cookie_header: str | None = None,
        cookie_file: str | None = None,
        cookie_origin: str | None = None,
        timeout: float = 30.0,
        retries: int = 3,
        rate_limit: float | None = None,
        insecure: bool = False,
        proxy: str | None = None,
    ):
        self.base_headers = {
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            # 关键：禁用压缩，省掉解压逻辑，也避免 Range 与压缩冲突
            "Accept-Encoding": "identity",
            "Connection": "keep-alive",
        }
        raw_cookies = [cookie_header]
        for name, value in (headers or {}).items():
            if name.lower() == "cookie":
                raw_cookies.append(value)
            else:
                self.base_headers[name] = value
        self.timeout = timeout
        self.retries = max(1, retries)
        self.insecure = insecure
        self.proxy = proxy
        self.limiter = RateLimiter(rate_limit)
        self._local = threading.local()
        self.cookiejar = load_cookies(cookie_origin, raw_cookies, cookie_file)
        self._stats_lock = threading.Lock()
        self.bytes_downloaded = 0
        self.requests_made = 0

    def describe_route(self) -> str:
        """说明这次请求实际走的是直连还是代理（系统代理会被 urllib 自动采用）。"""
        if self.proxy:
            return f"经代理 {self.proxy}"
        try:
            proxies = urllib.request.getproxies()
        except Exception:  # noqa: BLE001
            proxies = {}
        eff = proxies.get("https") or proxies.get("http")
        if eff:
            return f"经系统/环境代理 {eff}（未显式指定 --proxy）"
        return "直连（未指定 --proxy；若开着 TUN/透明代理，流量会走隧道）"

    # -- opener -----------------------------------------------------------
    def _opener(self):
        op = getattr(self._local, "opener", None)
        if op is None:
            handlers = [urllib.request.HTTPCookieProcessor(self.cookiejar)]
            ctx = _make_ssl_context(self.insecure)
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
            if self.proxy:
                handlers.append(urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy}))
            op = urllib.request.build_opener(*handlers)
            self._local.opener = op
        return op

    # -- 请求 -------------------------------------------------------------
    def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        retries: int | None = None,
        method: str = "GET",
    ) -> bytes:
        return self.get_response(url, headers, retries, method).body

    def get_response(
        self, url: str, headers: dict[str, str] | None = None,
        retries: int | None = None, method: str = "GET",
    ) -> FetchResponse:
        retries = self.retries if retries is None else max(1, retries)
        last_exc: Exception | None = None
        for attempt in range(retries):
            try:
                return self._get_once(url, headers, method)
            except ExpiredError:
                raise
            except UnsupportedError:
                raise
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                if code in (401, 403, 410):
                    raise ExpiredError(
                        f"HTTP {code} 鉴权失败（URL 可能已过期或需要更新 Cookie）: {preview_address(url)[:160]}"
                    ) from exc
                if code == 404:
                    raise TransientError(f"HTTP 404: {preview_address(url)[:160]}") from exc
                if code in (429, 500, 502, 503, 504, 522, 524):
                    last_exc = TransientError(f"HTTP {code}: {preview_address(url)[:160]}")
                else:
                    raise VDLError(f"HTTP {code} 请求失败: {preview_address(url)[:160]}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError,
                    http.client.IncompleteRead) as exc:
                last_exc = TransientError(f"网络错误 {exc}: {preview_address(url)[:160]}")
            if attempt + 1 < retries:
                backoff = min(8.0, 0.8 * (2 ** attempt)) * (0.7 + random.random() * 0.6)
                dbg(f"重试 {attempt + 1}/{retries} {backoff:.1f}s 后: {preview_address(url)[:120]} ({last_exc})")
                time.sleep(backoff)
        raise last_exc or VDLError(f"请求失败: {preview_address(url)[:160]}")

    def _note_download(self, n: int) -> None:
        with self._stats_lock:
            self.bytes_downloaded += n
            self.requests_made += 0
        self.limiter.consume(n)

    def _get_once(self, url: str, headers: dict[str, str] | None, method: str) -> FetchResponse:
        req = urllib.request.Request(_encoded_http_url(url), headers=self._compose_headers(headers), method=method)
        with self._opener().open(req, timeout=self.timeout) as resp:
            data = resp.read()
            result = FetchResponse(data, resp.status, resp.headers, resp.geturl())
        with self._stats_lock:
            self.bytes_downloaded += len(data)
            self.requests_made += 1
        self.limiter.consume(len(data))
        return result

    def get_range(self, url: str, start: int, length: int) -> bytes:
        return self.get(url, headers={"Range": f"bytes={start}-{start + length - 1}"})

    def _compose_headers(self, extra: dict[str, str] | None) -> dict[str, str]:
        headers = {**self.base_headers, **(extra or {})}
        if headers.get("Referer"):
            headers["Referer"] = _encoded_http_url(headers["Referer"])
        return headers

    def open_stream(self, url: str, headers: dict[str, str] | None = None):
        """流式打开（大文件直链下载用，避免整文件进内存）。"""
        req = urllib.request.Request(_encoded_http_url(url), headers=self._compose_headers(headers))
        resp = self._opener().open(req, timeout=self.timeout)
        return _MeteredStream(resp, self)

    def peek(self, url: str, limit: int = 65536) -> bytes:
        """只取响应开头少量字节做类型嗅探，避免把整个大文件读进内存。"""
        last_exc: Exception | None = None
        for attempt in range(self.retries):
            try:
                buf = bytearray()
                resp = self.open_stream(url)
                try:
                    while len(buf) < limit:
                        chunk = resp.read(min(65536, limit - len(buf)))
                        if not chunk:
                            break
                        buf += chunk
                finally:
                    try:
                        resp.close()
                    except Exception:  # noqa: BLE001
                        pass
                return bytes(buf)
            except urllib.error.HTTPError as exc:
                code = exc.code
                try:
                    exc.read(300)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    exc.close()
                if code in (401, 403, 410):
                    error = ExpiredError(
                        f"HTTP {code} 鉴权失败（URL 可能已过期或需要更新 Cookie）: {preview_address(url)[:160]}"
                    )
                    error.probe_url = url
                    raise error from exc
                if code in (429, 500, 502, 503, 504, 522, 524):
                    last_exc = TransientError(f"HTTP {code}: {preview_address(url)[:160]}")
                else:
                    raise VDLError(f"HTTP {code} 请求失败: {preview_address(url)[:160]}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError,
                    http.client.IncompleteRead) as exc:
                last_exc = TransientError(f"网络错误 {exc}: {preview_address(url)[:160]}")
            if attempt + 1 < self.retries:
                backoff = min(8.0, 0.8 * (2 ** attempt)) * (0.7 + random.random() * 0.6)
                dbg(f"重试 {attempt + 1}/{self.retries} {backoff:.1f}s 后: {preview_address(url)[:120]} ({last_exc})")
                time.sleep(backoff)
        raise last_exc or VDLError(f"请求失败: {preview_address(url)[:160]}")


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class KeyInfo:
    method: str = "NONE"
    uri: str | None = None
    iv: bytes | None = None
    keyformat: str = "identity"


@dataclasses.dataclass
class Segment:
    index: int
    url: str
    duration: float = 0.0
    key: KeyInfo | None = None
    byterange: tuple[int, int] | None = None  # (offset, length)
    discontinuity: bool = False
    ext: str = "ts"


@dataclasses.dataclass
class Variant:
    url: str
    bandwidth: int = 0
    resolution: str = ""
    codecs: str = ""
    name: str = ""
    external_audio: bool = False

    def label(self) -> str:
        bits = []
        if self.resolution:
            bits.append(self.resolution)
        elif self.name:
            bits.append(self.name)
        if self.bandwidth:
            bits.append(f"{self.bandwidth / 1000:.0f}kbps")
        if self.codecs:
            bits.append(self.codecs)
        return " ".join(bits) or preview_address(self.url)[-40:]


@dataclasses.dataclass
class MediaPlaylist:
    url: str
    segments: list[Segment]
    init_url: str | None
    init_byterange: tuple[int, int] | None
    target_duration: float
    media_sequence: int
    is_live: bool
    total_duration: float
    variant: Variant | None = None


@dataclasses.dataclass
class DashTrack:
    kind: str  # video / audio / text
    rep_id: str
    bandwidth: int
    codecs: str
    width: int = 0
    height: int = 0
    lang: str = ""
    init_url: str | None = None
    segment_urls: list[str] = dataclasses.field(default_factory=list)
    segment_times: list[float] = dataclasses.field(default_factory=list)
    duration: float = 0.0

    def label(self) -> str:
        if self.kind == "video" and self.height:
            return f"{self.width}x{self.height} {self.bandwidth // 1000}kbps {self.codecs}"
        if self.kind == "audio":
            return f"{self.lang or 'und'} {self.bandwidth // 1000}kbps {self.codecs}"
        return f"{self.rep_id} {self.bandwidth // 1000}kbps"


# ---------------------------------------------------------------------------
# HLS 解析
# ---------------------------------------------------------------------------

_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)=("[^"]*"|[^,]*)')
_DRM_KEYFORMATS = (
    "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",  # Widevine
    "com.apple.streamingkeydelivery",                   # FairPlay
    "urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95",    # PlayReady
    "com.microsoft.playready",
)


def parse_attrs(line: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(line):
        key, val = m.group(1), m.group(2)
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        out.setdefault(key, val)
    return out


def _uri_key(base: str, uri: str) -> KeyInfo | None:
    if not uri:
        return None
    return KeyInfo(method="AES-128", uri=urllib.parse.urljoin(base, uri))


def is_hls(text: str) -> bool:
    return text.lstrip("\ufeff \t\r\n").startswith("#EXTM3U")


def parse_hls(url: str, text: str) -> tuple[str, object]:
    """返回 ("master", [Variant]) 或 ("media", MediaPlaylist)。"""
    lines = text.lstrip("\ufeff").splitlines()
    if not any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines):
        return "media", parse_hls_media(url, lines)

    audio_groups = set()
    for raw in lines:
        line = raw.strip()
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = parse_attrs(line)
            if attrs.get("TYPE") == "AUDIO" and attrs.get("GROUP-ID") and attrs.get("URI"):
                audio_groups.add(attrs["GROUP-ID"])

    variants: list[Variant] = []
    pending: dict[str, str] | None = None
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF"):
            pending = parse_attrs(line)
            continue
        if line.startswith("#"):
            continue
        if pending is not None:
            variants.append(
                Variant(
                    url=urllib.parse.urljoin(url, line),
                    bandwidth=_int(pending.get("BANDWIDTH")),
                    resolution=pending.get("RESOLUTION", ""),
                    codecs=pending.get("CODECS", ""),
                    name=pending.get("NAME", ""),
                    external_audio=pending.get("AUDIO") in audio_groups,
                )
            )
            pending = None
    if not variants:
        raise VDLError("m3u8 是 master 播放列表，但没有解析出任何清晰度变体")
    return "master", variants


def _int(v, default: int = 0) -> int:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


def _float(v, default: float = 0.0) -> float:
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return default


def parse_hls_media(url: str, lines: list[str]) -> MediaPlaylist:
    segments: list[Segment] = []
    media_seq = 0
    target_dur = 0.0
    endlist = False
    version = 0
    pending_inf: float | None = None
    pending_br: tuple[int, int] | None = None
    pending_disc = False
    current_key: KeyInfo | None = None
    init_url: str | None = None
    init_br: tuple[int, int] | None = None
    prev_br_end = 0

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if not line.startswith("#"):
            if pending_inf is None:
                # 极少数播放列表省略 EXTINF，视为未知时长
                pending_inf = 0.0
            idx = len(segments)
            key = current_key
            if key is not None and key.method == "AES-128" and key.iv is None:
                key = dataclasses.replace(
                    key, iv=(media_seq + idx).to_bytes(16, "big")
                )
            path = urllib.parse.urlparse(line).path
            ext = "m4s" if path.endswith((".m4s", ".mp4", ".cmfv")) else "ts"
            seg = Segment(
                index=idx,
                url=urllib.parse.urljoin(url, line),
                duration=pending_inf,
                key=key,
                byterange=pending_br,
                discontinuity=pending_disc,
                ext=ext,
            )
            segments.append(seg)
            if pending_br is not None:
                prev_br_end = pending_br[0] + pending_br[1]
            pending_inf = None
            pending_br = None
            pending_disc = False
            continue

        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            media_seq = _int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            target_dur = _float(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-VERSION:"):
            version = _int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-ENDLIST"):
            endlist = True
        elif line.startswith("#EXTINF:"):
            val = line.split(":", 1)[1].split(",", 1)[0]
            pending_inf = _float(val)
        elif line.startswith("#EXT-X-BYTERANGE:"):
            spec = line.split(":", 1)[1].strip()
            if "@" in spec:
                length, _, offset = spec.partition("@")
                pending_br = (int(offset), int(length))
            else:
                pending_br = (prev_br_end, int(spec))
        elif line.startswith("#EXT-X-DISCONTINUITY"):
            pending_disc = True
        elif line.startswith("#EXT-X-KEY:"):
            attrs = parse_attrs(line)
            method = (attrs.get("METHOD") or "NONE").upper()
            keyformat = attrs.get("KEYFORMAT", "identity")
            if any(keyformat.startswith(k) for k in _DRM_KEYFORMATS) or method in (
                "SAMPLE-AES",
                "SAMPLE-AES-CTR",
            ):
                raise UnsupportedError(
                    "该流使用 DRM 保护（Widevine/FairPlay/PlayReady 或 SAMPLE-AES），"
                    "本工具不处理 DRM，请使用官方客户端。"
                )
            if method == "NONE":
                current_key = None
            elif method == "AES-128":
                key = _uri_key(url, attrs.get("URI", ""))
                if key is None:
                    raise VDLError(f"#EXT-X-KEY 缺少 URI: {line[:120]}")
                iv_hex = attrs.get("IV")
                if iv_hex:
                    key.iv = _parse_hex_iv(iv_hex)
                current_key = key
            else:
                raise UnsupportedError(f"不支持的加密方式 METHOD={method}")
        elif line.startswith("#EXT-X-MAP:"):
            attrs = parse_attrs(line)
            if attrs.get("URI"):
                init_url = urllib.parse.urljoin(url, attrs["URI"])
            br = attrs.get("BYTERANGE")
            if br:
                if "@" in br:
                    length, _, offset = br.partition("@")
                    init_br = (int(offset), int(length))
                else:
                    init_br = (0, int(br))

    total = sum(s.duration for s in segments)
    return MediaPlaylist(
        url=url,
        segments=segments,
        init_url=init_url,
        init_byterange=init_br,
        target_duration=target_dur,
        media_sequence=media_seq,
        is_live=not endlist,
        total_duration=total,
    )


def _parse_hex_iv(text: str) -> bytes:
    h = text.strip()
    if h.lower().startswith("0x"):
        h = h[2:]
    h = h.replace("-", "")
    if len(h) % 2:
        h = "0" + h
    h = h.rjust(32, "0")
    try:
        return bytes.fromhex(h)[:16].rjust(16, b"\x00")
    except ValueError as exc:
        raise VDLError(f"IV 解析失败: {text!r}") from exc


def quality_limit(quality: str) -> int:
    return _int(re.sub(r"[^0-9]", "", quality or ""), 0)


def select_variant(variants: Sequence[Variant], quality: str) -> Variant:
    if quality in ("best", "", None):
        return max(variants, key=lambda v: (v.bandwidth, _height(v.resolution)))
    if quality == "worst":
        return min(variants, key=lambda v: (v.bandwidth, _height(v.resolution)))
    want = quality_limit(quality)
    if want <= 0:
        return max(variants, key=lambda v: (v.bandwidth, _height(v.resolution)))
    with_h = [v for v in variants if _height(v.resolution) > 0]
    if not with_h:
        return max(variants, key=lambda v: v.bandwidth)
    below = [v for v in with_h if _height(v.resolution) <= want]
    if not below:
        raise SelectionError(f"HLS 没有不超过 {want}p 的清晰度")
    return max(below, key=lambda v: (_height(v.resolution), v.bandwidth))


def _height(res: str) -> int:
    m = re.match(r"(\d+)\s*[xX]\s*(\d+)", res or "")
    return int(m.group(2)) if m else 0


# ---------------------------------------------------------------------------
# DASH 解析
# ---------------------------------------------------------------------------


def is_dash(data: bytes) -> bool:
    return re.search(rb"<(?:[A-Za-z_][\w.-]*:)?MPD(?=[\s/>])", data[:8192]) is not None


def _tag(el) -> str:
    return el.tag.split("}")[-1] if isinstance(el.tag, str) else ""


def _kids(el, name: str) -> list:
    return [c for c in el if _tag(c) == name]


def _kid(el, name: str):
    for c in el:
        if _tag(c) == name:
            return c
    return None


def _attr(el, name: str, default=None):
    for k, v in el.attrib.items():
        if k.split("}")[-1] == name:
            return v
    return default


def parse_iso8601_duration(text: str | None) -> float:
    if not text:
        return 0.0
    m = re.match(
        r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?$", text.strip()
    )
    if not m:
        return 0.0
    d, h, mi, s = m.groups()
    return (
        _float(d) * 86400 + _float(h) * 3600 + _float(mi) * 60 + _float(s)
    )


def _expand_template(
    tpl: str, rep_id: str, bandwidth: int, number: int | None = None, t: int | None = None
) -> str:
    def _num(m):
        width = int(m.group(1)) if m.group(1) else 0
        return f"{number:0{width}d}" if width else str(number)

    def _tm(m):
        width = int(m.group(1)) if m.group(1) else 0
        return f"{t:0{width}d}" if width else str(t)

    s = tpl.replace("$$", "\x00")
    s = s.replace("$RepresentationID$", rep_id).replace("$Bandwidth$", str(bandwidth))
    if number is not None:
        s = re.sub(r"\$Number(?:%0(\d+)d)?\$", _num, s)
    if t is not None:
        s = re.sub(r"\$Time(?:%0(\d+)d)?\$", _tm, s)
    return s.replace("\x00", "$")


def parse_dash(url: str, data: bytes) -> list[DashTrack]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise VDLError(f"MPD XML 解析失败: {exc}") from exc
    if _tag(root) != "MPD":
        raise VDLError("不是合法的 MPD 文档")

    mpd_base = url
    mpd_el_base = _kid(root, "BaseURL")
    if mpd_el_base is not None and (mpd_el_base.text or "").strip():
        mpd_base = urllib.parse.urljoin(url, mpd_el_base.text.strip())

    total_dur = parse_iso8601_duration(_attr(root, "mediaPresentationDuration"))

    periods = _kids(root, "Period")
    if not periods:
        raise VDLError("MPD 中没有 Period")
    period = periods[0]
    period_dur = parse_iso8601_duration(_attr(period, "duration")) or total_dur
    p_base = mpd_base
    pb = _kid(period, "BaseURL")
    if pb is not None and (pb.text or "").strip():
        p_base = urllib.parse.urljoin(p_base, pb.text.strip())

    tracks: list[DashTrack] = []
    for aset in _kids(period, "AdaptationSet"):
        mime = _attr(aset, "mimeType", "") or ""
        ctype = _attr(aset, "contentType", "")
        if not ctype:
            if mime.startswith("video"):
                ctype = "video"
            elif mime.startswith("audio"):
                ctype = "audio"
            elif mime.startswith("text"):
                ctype = "text"
        a_base = p_base
        ab = _kid(aset, "BaseURL")
        if ab is not None and (ab.text or "").strip():
            a_base = urllib.parse.urljoin(a_base, ab.text.strip())

        as_tpl = _kid(aset, "SegmentTemplate")
        as_list = _kid(aset, "SegmentList")
        as_segbase = _kid(aset, "SegmentBase")
        lang = _attr(aset, "lang", "")

        for rep in _kids(aset, "Representation"):
            rep_id = _attr(rep, "id", "0") or "0"
            bw = _int(_attr(rep, "bandwidth", "0"))
            codecs = _attr(rep, "codecs", "") or _attr(aset, "codecs", "")
            width = _int(_attr(rep, "width", "0") or _attr(aset, "width", "0"))
            height = _int(_attr(rep, "height", "0") or _attr(aset, "height", "0"))
            r_base = a_base
            rb = _kid(rep, "BaseURL")
            if rb is not None and (rb.text or "").strip():
                r_base = urllib.parse.urljoin(r_base, rb.text.strip())

            track = DashTrack(
                kind=ctype or "video",
                rep_id=rep_id,
                bandwidth=bw,
                codecs=codecs,
                width=width,
                height=height,
                lang=lang,
                duration=period_dur,
            )
            tpl = _kid(rep, "SegmentTemplate") or as_tpl
            slist = _kid(rep, "SegmentList") or as_list
            sbase = _kid(rep, "SegmentBase") or as_segbase

            if tpl is not None:
                _fill_from_template(track, tpl, r_base, rep_id, bw, period_dur)
            elif slist is not None:
                _fill_from_list(track, slist, r_base)
            elif sbase is not None or _kid(rep, "BaseURL") is not None:
                track.segment_urls = [r_base]
                track.segment_times = [0.0]
            else:
                continue

            if not track.segment_urls:
                continue
            tracks.append(track)

    video = [t for t in tracks if t.kind == "video"]
    audio = [t for t in tracks if t.kind == "audio"]
    if not video and not audio:
        raise VDLError("MPD 中没有可下载的音视频轨")
    return tracks


def _fill_from_template(
    track: DashTrack, tpl, base: str, rep_id: str, bw: int, period_dur: float
) -> None:
    timescale = _int(_attr(tpl, "timescale", "1"), 1) or 1
    media = _attr(tpl, "media", "")
    init = _attr(tpl, "initialization", "")
    start_number = _int(_attr(tpl, "startNumber", "1"), 1)
    pto = _int(_attr(tpl, "presentationTimeOffset", "0"), 0)

    if init:
        track.init_url = urllib.parse.urljoin(
            base, _expand_template(init, rep_id, bw)
        )
    if not media:
        return

    timeline = _kid(tpl, "SegmentTimeline")
    if timeline is not None:
        entries: list[tuple[int, int]] = []
        cur = 0
        for s in _kids(timeline, "S"):
            t = _attr(s, "t")
            if t is not None:
                cur = int(t)
            d = _int(_attr(s, "d", "0"))
            r = _int(_attr(s, "r", "0"))
            repeat = r + 1 if r >= 0 else _estimate_repeats(period_dur, cur, d, timescale, entries)
            for _ in range(max(1, repeat)):
                entries.append((cur, d))
                cur += d
        for n, (t, d) in enumerate(entries):
            track.segment_urls.append(
                urllib.parse.urljoin(
                    base, _expand_template(media, rep_id, bw, number=start_number + n, t=t - pto if pto else t)
                )
            )
            track.segment_times.append(t / timescale)
        if entries and track.duration <= 0:
            track.duration = (entries[-1][0] + entries[-1][1]) / timescale
        return

    seg_dur = _int(_attr(tpl, "duration", "0"))
    if seg_dur > 0 and period_dur > 0:
        count = int(math.ceil(period_dur * timescale / seg_dur))
        for n in range(count):
            track.segment_urls.append(
                urllib.parse.urljoin(
                    base,
                    _expand_template(
                        media, rep_id, bw, number=start_number + n, t=n * seg_dur
                    ),
                )
            )
            track.segment_times.append(n * seg_dur / timescale)
    elif track.duration > 0:
        track.segment_urls.append(
            urllib.parse.urljoin(base, _expand_template(media, rep_id, bw, number=start_number))
        )
        track.segment_times.append(0.0)


def _estimate_repeats(period_dur, cur, d, timescale, entries) -> int:
    """r=-1 表示重复到 Period 结束。"""
    if period_dur <= 0 or d <= 0:
        return 0
    remaining = period_dur * timescale - cur
    return max(0, int(remaining // d) - 1)


def _fill_from_list(track: DashTrack, slist, base: str) -> None:
    init = _kid(slist, "Initialization")
    if init is not None:
        src = _attr(init, "sourceURL")
        if src:
            track.init_url = urllib.parse.urljoin(base, src)
    t = 0.0
    dur = _float(_attr(slist, "duration", "0"))
    ts = _int(_attr(slist, "timescale", "1"), 1) or 1
    for seg in _kids(slist, "SegmentURL"):
        m = _attr(seg, "media")
        if not m:
            continue
        track.segment_urls.append(urllib.parse.urljoin(base, m))
        track.segment_times.append(t)
        t += dur / ts


# ---------------------------------------------------------------------------
# 媒体探测：优先 ffprobe，缺失时回退解析 `ffmpeg -i` 的输出
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class StreamInfo:
    index: int
    kind: str
    codec: str = ""
    width: int = 0
    height: int = 0
    duration: float = 0.0
    frames: int = 0
    sample_rate: int = 0
    channels: int = 0


@dataclasses.dataclass
class MediaProbe:
    path: str
    size: int
    duration: float = 0.0
    bitrate: int = 0
    format_name: str = ""
    streams: list[StreamInfo] = dataclasses.field(default_factory=list)
    backend: str = "none"

    def first(self, kind: str) -> StreamInfo | None:
        for s in self.streams:
            if s.kind == kind:
                return s
        return None


# 成品检查只读本地文件，避免工具把伪装成成品的播放清单当作远程输入。
_LOCAL_INPUT = ("-protocol_whitelist", "file")


def probe_media(path: str, ffmpeg: str | None, ffprobe: str | None) -> MediaProbe:
    size = os.path.getsize(path) if os.path.exists(path) else 0
    if ffprobe:
        rc, out, err = run_cmd(
            [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", *_LOCAL_INPUT, path],
            timeout=300,
        )
        if rc == 0 and out.strip():
            try:
                return _probe_from_json(path, size, json.loads(out))
            except (json.JSONDecodeError, KeyError, ValueError) as exc:
                dbg(f"ffprobe JSON 解析失败: {exc}")
        else:
            dbg(f"ffprobe 失败 rc={rc}: {err.strip()[:200]}")
    if ffmpeg:
        return _probe_from_ffmpeg(path, size, ffmpeg)
    raise VDLError("既没有 ffprobe 也没有 ffmpeg，无法探测/校验媒体文件")


def _probe_from_json(path: str, size: int, data: dict) -> MediaProbe:
    fmt = data.get("format") or {}
    streams = []
    for st in data.get("streams") or []:
        streams.append(
            StreamInfo(
                index=_int(st.get("index")),
                kind=st.get("codec_type", "unknown"),
                codec=st.get("codec_name", ""),
                width=_int(st.get("width")),
                height=_int(st.get("height")),
                duration=_float(st.get("duration")),
                frames=_int(st.get("nb_frames")),
                sample_rate=_int(st.get("sample_rate")),
                channels=_int(st.get("channels")),
            )
        )
    duration = _float(fmt.get("duration"))
    if duration <= 0:
        duration = max((s.duration for s in streams), default=0.0)
    return MediaProbe(
        path=path,
        size=size,
        duration=duration,
        bitrate=_int(fmt.get("bit_rate")),
        format_name=(fmt.get("format_name") or ""),
        streams=streams,
        backend="ffprobe",
    )


_INPUT_FORMAT_RE = re.compile(r"^Input #0, ([\w,]+), from ", re.MULTILINE)
_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_STREAM_RE = re.compile(
    r"Stream #\d+:\d+(?:\[[^\]]*\])?(?:\(([^)]*)\))?:\s*"
    r"(Video|Audio|Subtitle|Data|Attachment):\s*([^,\s]+)"
)
_RES_RE = re.compile(r"(?<![\d.])(\d{2,5})x(\d{2,5})(?![\d.])")
_SR_RE = re.compile(r"(\d+)\s*Hz")
_CH_RE = re.compile(r"\b(mono|stereo|quad|5\.1|7\.1|downmix)\b")


def _probe_from_ffmpeg(path: str, size: int, ffmpeg: str) -> MediaProbe:
    rc, out, err = run_cmd(
        [ffmpeg, "-hide_banner", "-nostdin", *_LOCAL_INPUT, "-i", path], timeout=300
    )
    text = (err or "") + (out or "")
    # 直链临时成品没有扩展名，必须根据工具识别的容器选择完整性检查。
    container = _INPUT_FORMAT_RE.search(text)
    m = _DUR_RE.search(text)
    duration = 0.0
    if m:
        duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    streams: list[StreamInfo] = []
    for idx, sm in enumerate(_STREAM_RE.finditer(text)):
        rest = text[sm.end() : text.find("\n", sm.end()) if "\n" in text[sm.end():] else len(text)]
        kind = {"Video": "video", "Audio": "audio", "Subtitle": "subtitle"}.get(
            sm.group(2), sm.group(2).lower()
        )
        si = StreamInfo(index=idx, kind=kind, codec=sm.group(3))
        r = _RES_RE.search(rest)
        if r and kind == "video":
            si.width, si.height = int(r.group(1)), int(r.group(2))
        sr = _SR_RE.search(rest)
        if sr:
            si.sample_rate = int(sr.group(1))
        ch = _CH_RE.search(rest)
        if ch:
            si.channels = {"mono": 1, "stereo": 2}.get(ch.group(1), 6)
        si.duration = duration
        streams.append(si)
    if duration <= 0 and not streams:
        raise VDLError(f"ffmpeg 无法识别该文件: {path}")
    return MediaProbe(
        path=path,
        size=size,
        duration=duration,
        bitrate=_int((size * 8 / duration) if duration > 0 else 0),
        format_name=container[1] if container else os.path.splitext(path)[1].lstrip("."),
        streams=streams,
        backend="ffmpeg",
    )


# ---------------------------------------------------------------------------
# 下载计划：把各种 manifest 归一成“若干条轨道 + 段列表”
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class TrackJob:
    kind: str  # muxed / video / audio
    segments: list[Segment]
    init_url: str | None = None
    init_byterange: tuple[int, int] | None = None
    duration: float = 0.0
    label: str = ""
    ext: str = "ts"
    media_sequence: int | None = None


@dataclasses.dataclass(frozen=True)
class ExternalFormat:
    format_id: str
    audio_id: str | None
    height: int
    bandwidth: int
    protocol: str
    total: int | None
    estimated: bool = False

    @property
    def selector(self) -> str:
        ids = (self.format_id, self.audio_id) if self.audio_id else (self.format_id,)
        return "+".join(f"all[format_id={json.dumps(value)}]" for value in ids)


@dataclasses.dataclass
class DiscoveredMedia:
    kind: str
    url: str
    variants: tuple[Variant, ...] = ()
    playlist: MediaPlaylist | None = None
    dash_tracks: tuple[DashTrack, ...] = ()

    def describe(self) -> str:
        if self.variants:
            return _variants_report(self.variants)
        if self.playlist is not None:
            return _hls_report(self.playlist)
        if self.kind == "dash":
            return _dash_report(self.dash_tracks)
        return "识别为直接文件（非分片流），按字节流下载"


_SIGNATURE_PARAMS = frozenset((
    "token", "signature", "sig", "expires", "exp", "policy", "key-pair-id",
    "hdnea", "hdnts", "auth_token",
))


def resource_identity(url: str | None) -> str | None:
    if url is None:
        return None
    address = urllib.parse.urlsplit(url)
    kept = []
    for part in address.query.split("&"):
        name = urllib.parse.unquote_plus(part.partition("=")[0]).lower()
        if name not in _SIGNATURE_PARAMS and not name.startswith(("x-amz-", "x-goog-")):
            kept.append(part)
    return address._replace(query="&".join(kept), fragment="").geturl()


def segment_identity(segment: Segment) -> tuple:
    key = segment.key
    return (
        segment.index, resource_identity(segment.url), segment.byterange, segment.duration,
        segment.discontinuity, segment.ext,
        (key.method, resource_identity(key.uri), key.iv, key.keyformat) if key else None,
    )


def track_identity(track: TrackJob) -> tuple:
    return (
        track.kind, track.label, track.duration, track.ext, track.media_sequence,
        resource_identity(track.init_url), track.init_byterange,
        [segment_identity(segment) for segment in track.segments],
    )


def representation_identity(video: Variant | DashTrack | ExternalFormat | None) -> tuple | None:
    if isinstance(video, Variant):
        return resource_identity(video.url), video.resolution, video.bandwidth, video.codecs
    if isinstance(video, DashTrack):
        return video.rep_id, video.kind, video.width, video.height, video.bandwidth, video.codecs
    if isinstance(video, ExternalFormat):
        return video.format_id, video.audio_id, video.height, video.bandwidth, video.protocol
    return None


@dataclasses.dataclass
class DownloadPlan:
    kind: str  # hls / dash / direct
    tracks: list[TrackJob]
    duration: float
    source_url: str
    refresher: object | None = None
    note: str = ""
    discovered: DiscoveredMedia | None = None
    candidates: tuple[VideoCandidate, ...] = ()
    candidate_index: int = 0
    selected_video: Variant | DashTrack | ExternalFormat | None = None
    output_path: str | None = None
    max_segments: int = 0
    direct_source: DirectSource | None = None
    external_formats: tuple[ExternalFormat, ...] = ()
    title: str | None = None
    create_output_only: bool = False
    needs_format: bool = False  # 只有候选和档位，尚无可确认的传输计划。
    require_audio: bool = False  # 混合 HLS 清单改选内嵌音轨时，发布前须确认音视频齐全。
    renamed: bool = False  # 预览时已有同名文件，实际分配了另一个名称。

    def describe(self) -> str:
        details = self.discovered.describe() if self.discovered is not None else ""
        title = f"标题: {self.title}" if self.title else ""
        return "\n".join(part for part in (title, details, self.note) if part)


@dataclasses.dataclass(frozen=True)
class VideoBatch:
    candidates: tuple[VideoCandidate, ...]
    indexes: tuple[int, ...]
    title: str | None
    current: DownloadPlan | None = None
    reviewed: tuple[DownloadPlan, ...] = ()


def _looks_like_html(data: bytes) -> bool:
    head = data[:2048].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        return True
    if head.startswith(b"<?xml"):
        return False
    return any(tag in head[:1024] for tag in (b"<head", b"<body", b"<script", b"<video", b"<iframe"))


_PEEK_LIMIT = 64 * 1024  # 类型嗅探只读开头这么多字节


def candidate_indexes(selection: int | tuple[int | range, ...], count: int) -> tuple[int, ...]:
    if not selection:
        return tuple(range(1, count + 1))
    items = (selection,) if isinstance(selection, int) else selection
    # 先校验所有上界，避免提前展开超出页面候选数的长区间。
    for item in items:
        end = item.stop - 1 if isinstance(item, range) else item
        if not 1 <= end <= count:
            raise SelectionError(f"页面只有 {count} 个媒体候选，无法选择 #{end}")
    indexes = {}
    for item in items:
        indexes.update(dict.fromkeys(item if isinstance(item, range) else (item,)))
    return tuple(indexes)


def candidate_duration(video: VideoCandidate) -> float:
    if re.fullmatch(r"\d{1,3}(?::[0-5]\d){1,2}", video.duration):
        seconds = 0
        for part in video.duration.split(":"):
            seconds = seconds * 60 + int(part)
        return seconds
    duration = _float(video.duration) or parse_iso8601_duration(video.duration)
    return duration if duration > 0 and math.isfinite(duration) else 0


def candidate_label(video: VideoCandidate) -> str:
    parts = [video.title or preview_address(video.url)]
    if duration := candidate_duration(video):
        parts.append(human_time(duration))
    if video.height:
        parts.append(f"{video.height}p")
    if video.size:
        parts.append(human_size(video.size))
    return " · ".join(parts)


def describe_candidates(candidates: tuple[VideoCandidate, ...]) -> None:
    for index, video in enumerate(candidates, 1):
        info(f"  #{index} {candidate_label(video)}")


def resolve_video(client, video: VideoCandidate, quality: str, *, want_info=False,
                  preview=False, depth=1) -> DownloadPlan:
    for index, address in enumerate(video.urls):
        try:
            return build_plan(client, address, quality, want_info, preview=preview, _depth=depth)
        except ExternalAudioError:
            raise
        except VDLError:
            if index + 1 == len(video.urls):
                raise
            warn("当前来源不可用，尝试同一视频的备用来源")


def build_plan(
    client: HttpClient,
    url: str,
    quality: str = "best",
    want_info: bool = False,
    *,
    candidate: int | tuple[int | range, ...] = 0,
    preview: bool = False,
    check_candidates: Callable[[tuple[VideoCandidate, ...]], None] | None = None,
    _depth: int = 0,
) -> DownloadPlan | VideoBatch:
    head = client.peek(url, _PEEK_LIMIT)
    if candidate and not _looks_like_html(head):
        candidate_indexes(candidate, 1)
    sniff = head.lstrip().removeprefix(b"\xef\xbb\xbf").lstrip()
    if sniff and sniff[:1] not in (b"#", b"<"):
        # 直链只读取头部，整文件在执行计划时读取。
        return plan_media(client, DiscoveredMedia("direct", url), quality, want_info)

    data = head if len(head) < _PEEK_LIMIT else client.get(url)
    if _looks_like_html(data):
        if _depth >= 3:
            raise UnsupportedError("播放页嵌套层级过深，无法确认媒体地址")
        html = data.decode("utf-8", "replace")
        candidates = extract_video_candidates(html, url)
        if not candidates:
            raise NoMediaFound("网页中未找到媒体地址")
        if check_candidates:
            check_candidates(candidates)
        title = playback_page_title(html)
        indexes = candidate_indexes(candidate, len(candidates))
        if not client.base_headers.get("Referer"):
            client.base_headers["Referer"] = url
        if not _depth:
            info(f"页面中找到 {len(candidates)} 个正文视频")
            if (want_info and not preview) or os.environ.get("VDL_DEBUG"):
                describe_candidates(candidates)
        if isinstance(candidate, tuple) and len(indexes) > 1 and not want_info:
            return VideoBatch(candidates, indexes, title)
        errors = []
        for pos in indexes:
            video = candidates[pos - 1]
            try:
                result = resolve_video(client, video, quality, want_info=want_info,
                                       preview=preview, depth=_depth + 1)
            except ExternalAudioError:
                raise
            except VDLError as exc:
                warn(f"候选 #{pos}/{len(candidates)} 不可用: {exc}")
                errors.append(f"#{pos} {candidate_label(video)} -> {exc}")
                continue
            note = f"来源页面: {preview_address(url)}，候选 #{pos}"
            return dataclasses.replace(
                result, candidates=candidates, candidate_index=pos,
                note=" | ".join(part for part in (result.note, note) if part),
                title=title or (result.title if len(candidates) == 1 else None),
            )
        message = "候选地址均无法解析：\n  " + "\n  ".join(errors[:6])
        if candidate != 0:
            raise SelectionError(message)
        raise UnsupportedError(message)

    text = data.decode("utf-8", "replace")
    if is_hls(text):
        kind, payload = parse_hls(url, text)
        discovery = DiscoveredMedia(
            "hls", url, variants=tuple(payload) if kind == "master" else (),
            playlist=payload if kind == "media" else None,
        )
    elif is_dash(data):
        discovery = DiscoveredMedia("dash", url, dash_tracks=tuple(parse_dash(url, data)))
    else:
        discovery = DiscoveredMedia("direct", url)
    return plan_media(client, discovery, quality, want_info)


def plan_media(
    client: HttpClient, discovery: DiscoveredMedia, quality: str, want_info: bool = False,
    *, selected_video: Variant | DashTrack | None = None,
) -> DownloadPlan:
    url = discovery.url
    plan = DownloadPlan(discovery.kind, [], 0.0, url, discovered=discovery)
    if want_info:
        return plan

    if discovery.kind == "hls":
        variant = selected_video
        if variant is None and discovery.variants:
            variant = select_variant(discovery.variants, quality)
        if variant is not None and variant.external_audio:
            raise ExternalAudioError("选定的 HLS 变体使用外置音轨，内置引擎无法合并；请安装并使用 --engine yt-dlp")
        media_url = variant.url if variant is not None else url
        playlist = discovery.playlist if variant is None else _load_hls_media(client, media_url)
        if playlist is None or not playlist.segments:
            raise VDLError("m3u8 中没有分片")
        if variant is not None:
            info(f"选中清晰度: {variant.label()}")
        if playlist.is_live:
            warn("该 m3u8 没有 #EXT-X-ENDLIST，只能下载当前直播窗口")
        if any(s.key and s.key.method == "AES-128" for s in playlist.segments):
            info("检测到 AES-128 加密分片，将在下载后逐段解密")

        def layout(playlist: MediaPlaylist):
            return (
                playlist.media_sequence, resource_identity(playlist.init_url),
                playlist.init_byterange, [segment_identity(seg) for seg in playlist.segments],
            )

        original_layout = layout(playlist)

        def refresher() -> tuple[list[Segment], str | None]:
            fresh = _load_hls_media(client, media_url)
            if layout(fresh) != original_layout:
                raise VDLError("刷新后的清单结构已变化，已保留原分片，请重跑")
            return fresh.segments, fresh.init_url

        plan.tracks = [TrackJob(
            kind="muxed", segments=list(playlist.segments), init_url=playlist.init_url,
            init_byterange=playlist.init_byterange, duration=playlist.total_duration,
            label="main", ext="m4s" if playlist.init_url else "ts",
            media_sequence=playlist.media_sequence,
        )]
        plan.duration = playlist.total_duration
        plan.refresher = refresher
        plan.selected_video = variant
        return plan

    if discovery.kind == "dash":
        video = selected_video or _pick_dash_video(discovery.dash_tracks, quality)
        audio = _pick_dash_audio(discovery.dash_tracks)
        for track, kind in ((video, "video"), (audio, "audio")):
            if track is not None:
                info(f"选中{kind}轨: {track.label()}")
                plan.tracks.append(_dash_track_to_job(track, kind))
        plan.duration = max((track.duration for track in plan.tracks), default=0.0)
        plan.selected_video = video
        return plan

    ext = guess_ext_from_url(url)
    plan.tracks = [TrackJob(kind="muxed", segments=[Segment(0, url, ext=ext)], duration=0.0,
                            label="main", ext=ext)]
    plan.note = discovery.describe()
    return plan


def _load_hls_media(client: HttpClient, url: str) -> MediaPlaylist:
    data = client.get(url)
    text = data.decode("utf-8", "replace")
    kind, payload = parse_hls(url, text)
    if kind == "master":
        raise VDLError("期望媒体播放列表，却拿到 master 列表（嵌套层级异常）")
    return payload  # type: ignore[return-value]


def _pick_dash_video(tracks: Sequence[DashTrack], quality: str) -> DashTrack | None:
    vids = [t for t in tracks if t.kind == "video"]
    if not vids:
        return None
    if quality in ("best", "", None):
        return max(vids, key=lambda t: (t.height, t.bandwidth))
    if quality == "worst":
        return min(vids, key=lambda t: (t.height or 10**9, t.bandwidth))
    want = quality_limit(quality)
    if want <= 0:
        return max(vids, key=lambda t: (t.height, t.bandwidth))
    below = [t for t in vids if 0 < t.height <= want]
    if not below and any(t.height > 0 for t in vids):
        raise SelectionError(f"DASH 没有不超过 {want}p 的清晰度")
    return max(below or vids, key=lambda t: (t.height, t.bandwidth))


def _pick_dash_audio(tracks: Sequence[DashTrack]) -> DashTrack | None:
    auds = [t for t in tracks if t.kind == "audio"]
    if not auds:
        return None
    return max(auds, key=lambda t: t.bandwidth)


def _dash_track_to_job(track: DashTrack, kind: str) -> TrackJob:
    segs = [
        Segment(index=i, url=u, duration=(track.segment_times[i + 1] - track.segment_times[i]) if i + 1 < len(track.segment_times) else 0.0, ext="m4s")
        for i, u in enumerate(track.segment_urls)
    ]
    return TrackJob(
        kind=kind,
        segments=segs,
        init_url=track.init_url,
        duration=track.duration,
        label=kind,
        ext="m4s",
    )


def _variants_report(variants: Sequence[Variant]) -> str:
    lines = ["可用清晰度："]
    for i, v in enumerate(
        sorted(variants, key=lambda x: x.bandwidth, reverse=True), 1
    ):
        audio = "（外置音轨，需 yt-dlp）" if v.external_audio else ""
        lines.append(f"  {i:>2}. {v.label()}{audio}")
    return "\n".join(lines)


def _hls_report(pl: MediaPlaylist) -> str:
    enc = sum(1 for s in pl.segments if s.key and s.key.method == "AES-128")
    return "\n".join(
        [
            f"类型      : HLS media playlist{'（直播）' if pl.is_live else ''}",
            f"分片数    : {len(pl.segments)}",
            f"总时长    : {human_time(pl.total_duration)}",
            f"目标分片长: {pl.target_duration:.1f}s",
            f"初始化段  : {preview_address(pl.init_url) if pl.init_url else '无（TS 流）'}",
            f"加密分片  : {enc} / {len(pl.segments)}",
        ]
    )


def _dash_report(tracks: Sequence[DashTrack]) -> str:
    lines = ["可用轨道："]
    for t in tracks:
        lines.append(
            f"  [{t.kind}] {t.label()}  段数={len(t.segment_urls)} "
            f"时长={human_time(t.duration)}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 下载器
# ---------------------------------------------------------------------------


class KeyCache:
    """AES 密钥按 URI 缓存：只取一次，既省请求也避免签名一次性失效。"""

    def __init__(self, client: HttpClient):
        self._client = client
        self._cache: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def get(self, uri: str) -> bytes:
        with self._lock:
            hit = self._cache.get(uri)
        if hit is not None:
            return hit
        data = self._client.get(uri)
        if len(data) < 16:
            raise VDLError(f"密钥长度不足 16 字节（{len(data)}）: {preview_address(uri)[:120]}")
        key = data[:16]
        with self._lock:
            self._cache[uri] = key
        dbg("已获取分片解密密钥")
        return key


_DIRECT_PARALLEL_MIN = 8 * 1024 * 1024   # 小于 8MB 不值得开多连接


def _write_atomic(path: str, data: bytes) -> None:
    tmp = path + ".part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def segment_path(dirpath: str, seg: Segment) -> str:
    return os.path.join(dirpath, f"seg_{seg.index:06d}.{seg.ext}")


@dataclasses.dataclass(frozen=True)
class DirectSource:
    total: int | None
    supports_range: bool
    etag: str | None
    filename_stem: str | None = None

    @property
    def can_parallel(self) -> bool:
        return self.supports_range and (self.total or 0) >= _DIRECT_PARALLEL_MIN


def content_range(headers) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", headers.get("Content-Range", "").strip())
    if match:
        start, end, total = map(int, match.groups())
        length = headers.get("Content-Length")
        if start <= end < total and (length is None or length == str(end - start + 1)):
            return start, end, total
    return None


def strong_etag(headers) -> str | None:
    value = headers.get("ETag", "").strip()
    return value if len(value) >= 2 and value.startswith('"') and value.endswith('"') else None


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while data := handle.read(128 * 1024):
            digest.update(data)
    return digest.hexdigest()


def url_digest(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


def open_direct_stream(client, url: str, headers=None):
    try:
        return client.open_stream(url, headers)
    except urllib.error.HTTPError as exc:
        if exc.code == 416:
            return exc
        exc.close()
        if exc.code in (401, 403, 410):
            raise ExpiredError(f"HTTP {exc.code}：直链鉴权失败") from exc
        raise VDLError(f"直链请求失败，HTTP {exc.code}") from exc


def probe_direct(client, url: str, *, include_filename: bool = False) -> DirectSource:
    with open_direct_stream(client, url, {"Range": "bytes=0-0"}) as resp:
        etag = strong_etag(resp.headers)
        filename = None
        if include_filename and resp.status in (200, 206):
            filename = disposition_filename_stem(resp.headers.get("Content-Disposition"))
        if resp.status == 206:
            span = content_range(resp.headers)
            if span is not None and span[:2] == (0, 0):
                return DirectSource(span[2], True, etag, filename)
        length = resp.headers.get("Content-Length", "")
        total = int(length) if resp.status == 200 and length.isdigit() else None
        return DirectSource(total, False, etag, filename)


def check_space(space: storage.Space, label: str, required: int, peak: int = 0) -> None:
    if space.free is None:
        return
    if required > space.free:
        raise InsufficientSpace(f"{label}空间不足，至少还缺 {human_size(required - space.free)}"
                                f"（可用 {human_size(space.free)}），请释放空间或更换目录后重试")
    if peak > space.free:
        warn(f"{label}空间可能不足，预计还需约 {human_size(peak)}，可用 {human_size(space.free)}")


def segment_failure_reason(error: Exception) -> str:
    """只显示错误类别或 HTTP 状态，不复制地址及服务端响应。"""
    if isinstance(error, ExpiredError):
        return "链接已过期或需要登录"
    status = re.search(r"\bHTTP \d{3}\b", str(error))
    if status:
        return status.group()
    if isinstance(error, (TransientError, TimeoutError, ConnectionError)):
        return "网络或来源暂时不可用"
    return "无法获取分片"


class Downloader:
    def __init__(
        self,
        client: HttpClient,
        workdir: str,
        concurrency: int = DEFAULT_CONCURRENCY,
        resume: bool = True,
        max_failures: int = 8,
        quiet: bool = False,
        allow_partial: bool = False,
        on_progress: Callable[[TransferProgress], None] | None = None,
    ):
        self.client = client
        self.workdir = workdir
        self.concurrency = max(1, concurrency)
        self.resume = resume
        self.max_failures = max_failures
        self.quiet = quiet
        self.allow_partial = allow_partial
        self.on_progress = on_progress
        self.keys = KeyCache(client)
        self._retained_lock = threading.Lock()
        self._retained_dir: str | None = None

    def _cached_part_matches(self, path: str, url: str, key) -> bool:
        if not self.resume or not os.path.isfile(path) or os.path.getsize(path) == 0:
            return False
        try:
            with open(path + ".vdl", "rb") as handle:
                proof = json.loads(handle.read(4096))
            if not isinstance(proof, dict) or proof.get("size") != os.path.getsize(path):
                return False
            tag_hash = proof.get("etag")
            if not tag_hash:
                return False
            checked = self.client.get_response(url, retries=1, method="HEAD")
            actual_tag = strong_etag(checked.headers)
            if (checked.status != 200 or not actual_tag or tag_hash != url_digest(actual_tag)
                    or proof.get("resource") != url_digest(resource_identity(checked.url))):
                return False
            if key is not None and proof.get("key") != self._key_digest(key):
                return False
            return proof.get("sha256") == file_sha256(path)
        except (OSError, ValueError, VDLError):
            return False

    def _key_digest(self, key: KeyInfo) -> str:
        return hashlib.sha256(self.keys.get(key.uri)).hexdigest()

    def _retain_part(self, path: str) -> None:
        if not self.resume or not os.path.isfile(path):
            return
        with self._retained_lock:
            if self._retained_dir is None:
                self._retained_dir = tempfile.mkdtemp(prefix="retained-", dir=self.workdir)
                warn(f"已有分片无法验证，已保留原数据并重新下载：{self._retained_dir}")
            name = f"{os.path.basename(os.path.dirname(path))}-{os.path.basename(path)}"
            saved = os.path.join(self._retained_dir, name)
            index = 1
            while os.path.lexists(saved):
                saved = os.path.join(self._retained_dir, f"{index}-{name}")
                index += 1
            os.replace(path, saved)
            if os.path.isfile(path + ".vdl"):
                os.replace(path + ".vdl", saved + ".vdl")

    def _fetch_part(self, url: str, path: str, byterange=None, key=None) -> int:
        if self._cached_part_matches(path, url, key):
            return 0
        headers = None
        if byterange is not None:
            start, length = byterange
            headers = {"Range": f"bytes={start}-{start + length - 1}"}
        last: Exception | None = None
        for attempt in range(5):
            try:
                response = self.client.get_response(url, headers=headers)
                data = response.body
                if not data:
                    raise TransientError("分片返回空响应")
                if byterange is not None:
                    span = content_range(response.headers)
                    if (response.status != 206 or span is None
                            or span[:2] != (start, start + length - 1) or len(data) != length):
                        raise VDLError("分片 BYTERANGE 响应与请求范围不一致")
                elif response.status != 200:
                    raise VDLError(f"分片返回意外状态：HTTP {response.status}")
                key_digest = None
                if key is not None:
                    if not key.uri or key.iv is None:
                        raise VDLError("加密分片缺少密钥 URI 或 IV")
                    key_data = self.keys.get(key.uri)
                    key_digest = hashlib.sha256(key_data).hexdigest()
                    data = aes_cbc_decrypt(data, key_data, key.iv)
                etag = strong_etag(response.headers)
                proof = {
                    "resource": url_digest(resource_identity(response.url)),
                    "etag": url_digest(etag) if etag else None,
                    "key": key_digest, "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
                self._retain_part(path)
                _write_atomic(path, data)
                _write_atomic(path + ".vdl", json.dumps(proof, separators=(",", ":")).encode())
                return len(data)
            except TransientError as exc:
                last = exc
                if attempt < 4:
                    time.sleep(min(8.0, 0.6 * (2 ** attempt)) * (0.7 + random.random() * 0.6))
        raise last or VDLError("分片下载失败")

    def download_track(self, track: TrackJob, refresher=None) -> list[str]:
        if not track.segments:
            raise VDLError(f"轨道 {track.label or track.kind} 没有分片")
        dirpath = os.path.join(self.workdir, track.label or track.kind)
        os.makedirs(dirpath, exist_ok=True)
        for attempt in range(3):
            try:
                return self._download_track_pass(track, dirpath, can_refresh=refresher is not None and attempt < 2)
            except ExpiredError:
                if refresher is None or attempt == 2:
                    raise
                segments, init_url = refresher()
                if len(segments) < len(track.segments):
                    raise VDLError("刷新后的清单无法满足原下载计划")
                track.segments = segments[:len(track.segments)]
                track.init_url = init_url
                self.keys = KeyCache(self.client)
                info("播放列表已刷新，按新签名核验已下载分片")
        raise AssertionError("轨道重试超出预期")

    def _download_track_pass(self, track: TrackJob, dirpath: str, can_refresh: bool) -> list[str]:
        init_path = None
        if track.init_url:
            init_path = os.path.join(dirpath, f"init.{track.ext}")
            self._fetch_part(track.init_url, init_path, track.init_byterange)

        segments = track.segments
        prog = TrackProgress(track.label or track.kind, len(segments), self.quiet, self.on_progress)
        paths: list[str | None] = [None] * len(segments)
        failures: list[tuple[int, Exception]] = []
        reused = 0

        def work(segment):
            path = segment_path(dirpath, segment)
            key = segment.key
            if key is not None and key.method == "AES-128" and key.iv is None:
                key = dataclasses.replace(key, iv=segment.index.to_bytes(16, "big"))
            fetched = self._fetch_part(segment.url, path, segment.byterange, key)
            prog.tick(fetched)
            return path, fetched

        with prog, futures.ThreadPoolExecutor(max_workers=self.concurrency) as executor:
            pending = {executor.submit(work, seg): i for i, seg in enumerate(segments)}
            for future in futures.as_completed(pending):
                i = pending[future]
                try:
                    paths[i], fetched = future.result()
                    reused += not fetched
                except Exception as exc:  # noqa: BLE001
                    failures.append((i, exc))
                    disk_error = isinstance(exc, OSError) and storage.write_failure(exc)
                    refresh = can_refresh and isinstance(exc, ExpiredError)
                    if disk_error or refresh or len(failures) > self.max_failures:
                        for remaining in pending:
                            remaining.cancel()
                        if disk_error:
                            prog.finish()
                            raise
                        break
        if reused:
            info(f"轨道 {track.label}: 已核验并续用 {reused} 个分片")
        if failures:
            if can_refresh:
                expired = next((exc for _, exc in failures if isinstance(exc, ExpiredError)), None)
                if expired is not None:
                    raise expired
            detail = ", ".join(f"#{i + 1}({segment_failure_reason(e)})" for i, e in failures[:10])
            msg = f"轨道 {track.label} 有 {len(failures)} 个分片失败: {detail}"
            if not self.allow_partial:
                raise VDLError(msg + "；可加 --allow-partial 保留不完整结果")
            warn(msg + "（已按 --allow-partial 继续）")

        result = [path for path in paths if path is not None]
        if len(result) < len(segments):
            warn(f"轨道 {track.label} 实际只有 {len(result)}/{len(segments)} 个分片")
        return ([init_path] if init_path else []) + result

    # -- 直链下载 ---------------------------------------------------------
    @staticmethod
    def _reject_html_payload(path: str) -> None:
        with open(path, "rb") as fh:
            head = fh.read(512).lstrip().lower()
        if head.startswith((b"<!doctype html", b"<html", b"<?xml")):
            os.unlink(path)
            raise VDLError("直链返回的是网页，已丢弃本次响应")

    @staticmethod
    def _range_headers(source: DirectSource, start: int, end: str = "") -> dict[str, str]:
        headers = {"Range": f"bytes={start}-{end}"}
        if source.etag:
            headers["If-Range"] = source.etag
        return headers

    @staticmethod
    def _check_representation(source: DirectSource, resp) -> None:
        received = resp.headers.get("ETag")
        if source.etag and received != source.etag and (received is not None or resp.status == 200):
            raise VDLError("直链的 ETag 已变化，请重跑以获取新的下载计划")

    def download_direct(self, url: str, path: str, source: DirectSource, *,
                        before_single_stream: Callable[[], None] | None = None,
                        before_merge: Callable[[], None] | None = None) -> None:
        resume = self.resume and source.etag is not None
        if resume and os.path.isfile(path) and os.path.getsize(path) == source.total:
            self._reject_html_payload(path)
            return
        total = source.total
        if source.can_parallel and self.concurrency > 1:
            info(f"直链 {human_size(total)}，使用 {self.concurrency} 连接分块下载")
            try:
                self._download_direct_parallel(url, path, source, resume, before_merge)
            except _RangeIgnored:
                if before_single_stream is not None:
                    before_single_stream()
                warn("服务端未返回所请求的字节范围，回退为单连接下载")
                self._download_direct_stream(url, path, source, resume=False)
        else:
            self._download_direct_stream(url, path, source, resume=resume)
        self._reject_html_payload(path)

    def _download_direct_parallel(
        self, url: str, out_path: str, source: DirectSource, resume: bool,
        before_merge: Callable[[], None] | None,
    ) -> None:
        total = source.total
        parts = storage.direct_parts(out_path, total)
        prog = ByteProgress("direct", total, self.quiet, self.on_progress)

        def fetch_part(start: int, end: int, path: str) -> None:
            need = end - start + 1
            have = os.path.getsize(path) if resume and os.path.isfile(path) else 0
            if have > need:
                have = 0
            if not have:
                # 即使这次 Range 请求失败，也不要留下上一次任务的内容。
                with open(path, "wb"):
                    pass
            prog.advance(have, reused=True)
            for attempt in range(5):
                if have == need:
                    return
                request_start = start + have
                try:
                    with open_direct_stream(self.client, url, self._range_headers(source, request_start, str(end))) as resp:
                        if resp.status != 206 or content_range(resp.headers) != (request_start, end, total):
                            raise _RangeIgnored()
                        self._check_representation(source, resp)
                        with open(path, "ab") as fh:
                            while chunk := resp.read(128 * 1024):
                                if have + len(chunk) > need:
                                    raise _RangeIgnored()
                                fh.write(chunk)
                                have += len(chunk)
                                prog.advance(len(chunk))
                except (TimeoutError, ConnectionError, urllib.error.URLError, http.client.IncompleteRead):
                    if attempt < 4:
                        time.sleep(min(6.0, 0.5 * (2 ** attempt)))
                if have == need:
                    return
            raise VDLError(f"直链分块未下载完整：{start}-{end}，已收到 {have}/{need} 字节")

        with prog, futures.ThreadPoolExecutor(max_workers=self.concurrency) as ex:
            tasks = [ex.submit(fetch_part, *part) for part in parts]
            for task in futures.as_completed(tasks):
                try:
                    task.result()
                except BaseException:
                    for pending in tasks:
                        pending.cancel()
                    raise

        # 合并的中间文件单独命名，以免中断时与流式下载的断点混用。
        if before_merge is not None:
            before_merge()
        if not self.quiet:
            info("合并直链分块…")
        merged = out_path + ".merged"
        concat_files([path for _, _, path in parts], merged)
        if os.path.getsize(merged) != total:
            raise VDLError(f"直链合并后大小不符：期望 {total} 字节")
        os.replace(merged, out_path)

    def _download_direct_stream(
        self, url: str, out_path: str, source: DirectSource, *, resume: bool
    ) -> None:
        tmp = out_path + ".part"
        have = os.path.getsize(tmp) if resume and os.path.isfile(tmp) else 0
        headers = self._range_headers(source, have) if have else None
        resp = open_direct_stream(self.client, url, headers)
        if resp.status == 416 and have:
            resp.close()
            have = 0
            resp = open_direct_stream(self.client, url)
        with resp:
            if resp.status == 200:
                # 对端忽略 Range 时，本次响应已包含完整内容。
                have = 0
                raw_len = resp.headers.get("Content-Length", "")
                total = int(raw_len) if raw_len.isdigit() else source.total
                if source.total is not None and total != source.total:
                    raise VDLError("直链大小在探测后发生变化，请重跑")
            elif resp.status == 206 and have:
                span = content_range(resp.headers)
                if (span is None or span[0] != have or span[1] + 1 != span[2]
                        or (source.total is not None and span[2] != source.total)):
                    raise VDLError("直链续传响应的 Content-Range 与断点不一致")
                total = span[2]
            else:
                raise VDLError(f"直链返回了意外状态：HTTP {resp.status}")
            self._check_representation(source, resp)

            if source.total is None and total is not None:
                # 探测时长度未知，实际响应头有时会提供完整长度。
                space = storage.directory_space(os.path.dirname(out_path))
                check_space(space, "下载目录", max(0, total - storage.file_size(tmp)))
            written = have
            prog = ByteProgress("direct", total, self.quiet, self.on_progress)
            with prog, open(tmp, "ab" if have else "wb") as fh:
                prog.advance(have, reused=True)
                while True:
                    read_size = 256 * 1024
                    if self.on_progress is not None:
                        # 起步与慢速时及时落盘。快连接恢复大块，减少浏览器往返。
                        elapsed = max(1.0, time.monotonic() - prog.started)
                        if written - have < read_size * elapsed:
                            read_size = 64 * 1024
                    try:
                        chunk = resp.read(read_size)
                    except (TimeoutError, ConnectionError, http.client.IncompleteRead) as exc:
                        raise TransientError("直链连接中断，请检查网络后重试") from exc
                    if not chunk:
                        break
                    if total is not None and written + len(chunk) > total:
                        raise VDLError("直链返回了超出声明长度的数据")
                    fh.write(chunk)
                    if self.on_progress is not None:
                        # App 快速停止可能直接退出进程，先送出 Python 缓冲区再上报。
                        fh.flush()
                    written += len(chunk)
                    prog.advance(len(chunk))
        if total is not None and written != total:
            raise VDLError(f"直链下载不完整：期望 {total} 字节，实际 {written} 字节")
        os.replace(tmp, out_path)


# ---------------------------------------------------------------------------
# 合并与封装
# ---------------------------------------------------------------------------


def concat_files(paths: list[str], out_path: str) -> None:
    with open(out_path, "wb") as out:
        for p in paths:
            with open(p, "rb") as fh:
                shutil.copyfileobj(fh, out, 1 << 20)


def remux(ffmpeg: str, inputs: list[str], out_path: str) -> None:
    ext = os.path.splitext(out_path)[1].lower().lstrip(".")
    base = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y"]
    for p in inputs:
        base += ["-i", p]
    if len(inputs) == 1:
        maps = ["-map", "0"]
    else:
        maps = ["-map", "0:v:0?", "-map", "1:a:0?"]
        for i in range(2, len(inputs)):
            maps += ["-map", f"{i}:a:0?"]
    faststart = ["-movflags", "+faststart"] if ext in ("mp4", "m4v", "mov") else []

    attempts = [
        base + maps + ["-c", "copy"] + faststart + [out_path],
        base + maps + ["-c", "copy"] + [out_path],
    ]
    last_err = ""
    for cmd in attempts:
        rc, _out, err = run_cmd(cmd, timeout=3600)
        if storage.reports_disk_full(err):
            raise InsufficientSpace(storage.DISK_FULL)
        if rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            return
        last_err = err.strip()
        dbg(f"remux 失败 rc={rc}: {last_err[:300]}")
    raise VDLError(
        "封装失败（ffmpeg -c copy 无法处理该流组合）：\n  "
        + "\n  ".join(last_err.splitlines()[-6:])
    )


def finalize(
    ffmpeg: str | None,
    plan: DownloadPlan,
    downloaded: dict[str, list[str]],
    out_path: str,
) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    tracks = [t for t in plan.tracks if downloaded.get(t.label or t.kind)]
    if not tracks:
        raise VDLError("没有可合并的轨道数据")

    if len(tracks) == 1:
        files = downloaded[tracks[0].label or tracks[0].kind]
        merged = out_path + ".merged.tmp"
        concat_files(files, merged)
        ext_out = os.path.splitext(out_path)[1].lower().lstrip(".")
        if ext_out == "ts" and tracks[0].ext == "ts":
            os.replace(merged, out_path)
            return out_path
        if ffmpeg is None:
            raise VDLError(
                "需要 ffmpeg 才能把分片封装成 " + ext_out + "；请安装 ffmpeg 或 --ffmpeg 指定路径"
            )
        try:
            remux(ffmpeg, [merged], out_path)
        finally:
            try:
                os.remove(merged)
            except OSError:
                pass
        return out_path

    # 多轨（DASH 音视频分离）
    if ffmpeg is None:
        raise VDLError("需要 ffmpeg 才能合并音视频轨")
    merged_paths = []
    for tr in tracks:
        files = downloaded[tr.label or tr.kind]
        mp = os.path.join(os.path.dirname(os.path.abspath(out_path)), f".{tr.label}.merged.tmp")
        concat_files(files, mp)
        merged_paths.append(mp)
    try:
        remux(ffmpeg, merged_paths, out_path)
    finally:
        for mp in merged_paths:
            try:
                os.remove(mp)
            except OSError:
                pass
    return out_path


# ---------------------------------------------------------------------------
# 校验器
# ---------------------------------------------------------------------------

_MARK = {"ok": "✓", "warn": "!", "fail": "✗", "skip": "·"}
_DECODE_HARD = (
    "invalid data found when processing input",
    "could not find codec parameters",
    "moov atom not found",
    "error while decoding",
    "no such file or directory",
)


@dataclasses.dataclass
class Check:
    name: str
    status: str
    detail: str = ""


@dataclasses.dataclass
class VerifyResult:
    path: str
    checks: list[Check] = dataclasses.field(default_factory=list)
    probe: MediaProbe | None = None
    degraded: bool = False
    level: str = "full"

    @property
    def status(self) -> str:
        if self.failed:
            return "校验失败"
        if self.degraded:
            return "校验降级"
        if self.warned:
            return "校验告警"
        return {"quick": "快速校验通过", "deep": "深度校验通过"}.get(self.level, "校验通过")

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.checks.append(Check(name, status, detail))

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if c.status == "fail"]

    @property
    def warned(self) -> list[Check]:
        return [c for c in self.checks if c.status == "warn"]

    @property
    def passed(self) -> int:
        return sum(1 for c in self.checks if c.status == "ok")

    def render(self, *, compact: bool = False) -> str:
        lines = []
        if compact and self.passed:
            passed = [f"{self.passed} 项通过"]
            for check in self.checks:
                if check.status != "ok":
                    continue
                if check.name in ("轨道齐全", "分片完整"):
                    passed.append(check.name if sys.stdout.isatty() else f"{check.name} {check.detail}")
                elif check.name == "解码完整性":
                    passed.append(check.detail.split("，")[0] if sys.stdout.isatty() else check.detail)
            lines.append("  " + paint(_MARK["ok"], _C.GRN) + " " + " · ".join(passed))
        for c in self.checks:
            if compact and c.status == "ok":
                continue
            mark = _MARK.get(c.status, "?")
            color = {
                "ok": _C.GRN, "warn": _C.YEL, "fail": _C.RED, "skip": _C.DIM
            }.get(c.status, _C.RESET)
            lines.append(
                f"  {paint(mark, color)} {c.name}"
                + (f"  {paint(c.detail, _C.DIM)}" if c.detail else "")
            )
        return "\n".join(lines)


def verify_output(
    path: str,
    plan: DownloadPlan | None,
    ffmpeg: str | None,
    ffprobe: str | None,
    level: str = "full",
    seg_stats: dict[str, tuple[int, int]] | None = None,
    tmpdir: str | None = None,
) -> VerifyResult:
    res = VerifyResult(path, level=level)

    # 1. 文件存在且非空
    if not os.path.exists(path):
        res.add("文件存在", "fail", path)
        return res
    size = os.path.getsize(path)
    if size <= 0:
        res.add("文件非空", "fail", "0 字节")
        return res
    res.add("文件非空", "ok", human_size(size))

    # 2. 容器与流
    if ffprobe is None and ffmpeg is None:
        res.add("媒体校验", "skip", "缺少 ffprobe 和 ffmpeg，仅检查文件非空")
        res.degraded = True
        return res
    try:
        probe = probe_media(path, ffmpeg, ffprobe)
    except VDLError as exc:
        res.add("容器可解析", "fail", str(exc))
        return res
    res.probe = probe
    if not probe.streams:
        res.add("包含媒体流", "fail", "没有解出任何流")
        return res
    kinds = [s.kind for s in probe.streams]
    res.add(
        "包含媒体流",
        "ok",
        f"{probe.format_name or '?'} / " + ", ".join(
            f"{s.kind}:{s.codec}" for s in probe.streams if s.kind in ("video", "audio")
        ),
    )

    # 3. 轨道齐全度
    if plan is not None and plan.kind in ("hls", "dash"):
        want_video = any(t.kind in ("video", "muxed") for t in plan.tracks)
        want_audio = any(t.kind in ("audio", "muxed") for t in plan.tracks)
        have_v, have_a = "video" in kinds, "audio" in kinds
        if want_video and not have_v:
            res.add("视频轨", "fail", "清单有视频轨，成品没有")
        elif want_audio and not have_a and plan.kind == "dash":
            res.add("音频轨", "fail", "清单有音频轨，成品没有")
        else:
            res.add("轨道齐全", "ok", f"video={have_v} audio={have_a}")

    # 4. 时长一致性
    expected = plan.duration if plan is not None else 0.0
    if expected > 0 and probe.duration > 0:
        diff = abs(probe.duration - expected)
        tol = max(1.5, expected * 0.02)
        if diff <= tol:
            res.add(
                "时长一致",
                "ok",
                f"{human_time(probe.duration)} ≈ 期望 {human_time(expected)}",
            )
        else:
            res.add(
                "时长一致",
                "fail",
                f"实际 {human_time(probe.duration)} vs 期望 {human_time(expected)}，"
                f"差 {diff:.1f}s（可能有漏段或多段）",
            )
    elif probe.duration <= 0:
        res.add("时长一致", "warn", "容器未报告时长")
    else:
        res.add("时长一致", "skip", "未知期望时长（直链/代理下载）")

    # 5. 音画等长
    v = probe.first("video")
    a = probe.first("audio")
    if v and a and v.duration > 0 and a.duration > 0:
        d = abs(v.duration - a.duration)
        if d <= 0.5:
            res.add("音画同步", "ok", f"差 {d * 1000:.0f}ms")
        elif d <= 2.0:
            res.add("音画同步", "warn", f"音视频时长差 {d:.2f}s，末段可能不同步")
        else:
            res.add("音画同步", "fail", f"音视频时长差 {d:.2f}s")
    elif v or a:
        res.add("音画同步", "skip", "单轨文件")

    # 6. 分片完整性
    if seg_stats:
        bad = []
        for label, (got, want) in seg_stats.items():
            if got < want:
                bad.append(f"{label} {got}/{want}")
        if bad:
            res.add("分片完整", "fail", "缺段: " + ", ".join(bad))
        else:
            res.add(
                "分片完整",
                "ok",
                ", ".join(f"{k} {g}/{w}" for k, (g, w) in seg_stats.items()),
            )

    if level == "quick":
        res.add("解码完整性", "skip", "--verify quick")
        return res

    # 恰好在包边界截断时，解码器可能正常结束，仍需核对容器声明的数据末端。
    if ({"mov", "mp4", "m4v", "m4a"}.intersection(probe.format_name.lower().split(","))
            and truncated_mdat(path, size)):
        res.add("媒体数据长度", "fail", "MP4/MOV 的 mdat 超出文件末尾，文件已截断")
        res.add("解码完整性", "skip", "已确认数据缺失")
        return res

    # 7. 全量解码（最强的“有没有坏数据”检查）
    if ffmpeg is None:
        res.add("解码完整性", "skip", "缺少 ffmpeg")
        res.degraded = True
        return res
    _check_decode(res, ffmpeg, path, probe)

    if level == "deep" and v is not None and not res.failed:
        with tempfile.TemporaryDirectory(prefix="vdl_frame_", dir=tmpdir) as workdir:
            _check_frames(res, ffmpeg, path, workdir)

    return res


def _check_decode(res: VerifyResult, ffmpeg: str, path: str, probe: MediaProbe) -> None:
    # 默认模式可能在读到截断包后仍返回 0，不能据此发布并替换旧成品。
    cmd = [
        ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror",
        "-progress", "pipe:1", "-nostats", *_LOCAL_INPUT, "-i", path, "-f", "null", "-",
    ]
    try:
        rc, out, err = run_cmd(cmd, timeout=7200)
    except VDLError as exc:
        res.add("解码完整性", "fail", str(exc))
        return
    frames = 0
    out_us = 0
    for line in out.splitlines():
        if line.startswith("frame="):
            frames = max(frames, _int(line.split("=", 1)[1]))
        elif line.startswith("out_time_us="):
            out_us = max(out_us, _int(line.split("=", 1)[1]))
    decoded = out_us / 1e6 if out_us else 0.0

    err_lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    hard = [
        ln for ln in err_lines
        if any(p in ln.lower() for p in _DECODE_HARD)
    ]
    if rc != 0 and hard:
        res.add("解码完整性", "fail", hard[0][:160])
        return
    if rc != 0:
        res.add("解码完整性", "fail", (err_lines[-1] if err_lines else f"ffmpeg rc={rc}")[:160])
        return

    if probe.duration > 2 and decoded > 0 and decoded < probe.duration - 2.5:
        res.add(
            "解码完整性",
            "warn",
            f"只解出 {human_time(decoded)} / {human_time(probe.duration)}，末尾可能损坏",
        )
    elif err_lines:
        res.add("解码完整性", "warn", f"{len(err_lines)} 条解码告警: {err_lines[0][:120]}")
    else:
        res.add(
            "解码完整性",
            "ok",
            f"全量解码无错误，{frames} 帧 / {human_time(decoded)}",
        )


def _check_frames(res: VerifyResult, ffmpeg: str, path: str, workdir: str) -> None:
    try:
        from PIL import Image, ImageStat  # noqa: PLC0415
    except ImportError:
        res.add("首尾帧", "skip", "未安装 Pillow")
        res.degraded = True
        return
    for where, label in (("first", "首帧"), ("last", "尾帧")):
        png = os.path.join(workdir, f"{where}.png")
        args = (
            ["-i", path, "-frames:v", "1"]
            if where == "first"
            else ["-sseof", "-1", "-i", path, "-frames:v", "1"]
        )
        rc, _o, _e = run_cmd(
            [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", *_LOCAL_INPUT, *args, png],
            timeout=600,
        )
        if rc != 0 or not os.path.exists(png) or os.path.getsize(png) == 0:
            res.add(f"{label}提取", "warn", "ffmpeg 抽取失败（可能是纯音频/尾部极短）")
            continue
        try:
            im = Image.open(png).convert("RGB")
            st = ImageStat.Stat(im)
            r, g, b = st.mean
            spread = sum(st.stddev) / 3.0
            if spread < 2.0:
                res.add(f"{label}非纯色", "warn", f"画面接近纯色 (σ={spread:.1f})")
            elif g > r + 40 and g > b + 40:
                res.add(f"{label}非纯色", "warn", "画面偏绿，疑似缺解码参数")
            else:
                res.add(f"{label}非纯色", "ok", f"σ={spread:.0f} RGB=({r:.0f},{g:.0f},{b:.0f})")
        except Exception as exc:  # noqa: BLE001
            res.add(f"{label}非纯色", "skip", f"帧分析失败: {exc}")


# ---------------------------------------------------------------------------
# yt-dlp 兜底引擎
# ---------------------------------------------------------------------------


def find_ytdlp() -> list[str] | None:
    exe = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    if exe:
        return [exe]
    try:
        import yt_dlp  # noqa: F401,PLC0415

        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        return None


def run_ytdlp(
    url: str,
    workdir: str,
    quality: str,
    referer: str | None,
    ua: str | None,
    headers: list[str],
    cookie_file: str | None,
    info_only: bool = False,
    concurrency: int = DEFAULT_CONCURRENCY,
    *,
    metadata_only: bool = False,
    metadata: dict | None = None,
    selected_format: ExternalFormat | None = None,
) -> str | dict:
    base = find_ytdlp()
    if base is None:
        raise VDLError(
            "未找到 yt-dlp。安装方式: pip install yt-dlp（或 brew install yt-dlp）"
        )
    cmd = base + ["--no-playlist", "--no-warnings"]
    show_progress = not (metadata_only or info_only) and sys.stdout.isatty()
    if metadata_only or metadata is not None:
        cmd += ["--ignore-config", "--no-check-formats"]
    # 元数据预览与非交互下载采用同一档位规则，用户确认的具体格式优先。
    fmt = "bv*+ba/b"
    if selected_format is not None:
        fmt = selected_format.selector
    elif quality == "worst":
        fmt = "wv*+wa/w"
    elif h := quality_limit(quality):
        fmt = f"bv*[height<={h}]+ba/b[height<={h}]"
    if metadata_only:
        cmd += ["--skip-download", "--dump-single-json", "--playlist-items", "1", "-f", fmt]
    elif info_only:
        cmd += ["-F"]
    else:
        cmd += [
            "--no-simulate",
            "-N", str(max(1, concurrency)),
            "-f", fmt, "--merge-output-format", "mp4",
            "-o", os.path.join(workdir.replace("%", "%%"), "media.%(ext)s"),
        ]
        if not show_progress:
            cmd += ["--no-progress", "--newline", "--print", "after_move:%(filepath)j"]
    if referer:
        cmd += ["--referer", referer]
    if ua:
        cmd += ["--user-agent", ua]
    for hh in headers:
        if hh.partition(":")[0].strip().lower() != "cookie":
            cmd += ["--add-header", hh]
    with ExitStack() as stack:
        if show_progress:
            # 外部引擎按轨计数。只显示已收字节与速度，不把单轨百分比当作总进度。
            folder = stack.enter_context(tempfile.TemporaryDirectory(prefix="vdl-yt-result-"))
            report = os.path.join(folder, "paths")
            cmd += ["--quiet", "--progress", "--progress-delta", "0.25",
                    "--progress-template",
                    "download:下载中 %(progress.downloaded_bytes,progress.total_bytes)#.1DB  %(progress.speed|—)#.1DB/s",
                    "--print-to-file", "after_move:%(filepath)j", report.replace("%", "%%")]
        if cookie_file:
            # yt-dlp 会回写 Cookie 文件，始终给它一份临时副本。
            local = stack.enter_context(tempfile.TemporaryDirectory(prefix="vdl-cookies-"))
            copy = os.path.join(local, "cookies.txt")
            jar = load_cookies(url, cookie_file=cookie_file)
            jar.save(copy, ignore_discard=True)
            cmd += ["--cookies", copy]
        if metadata is not None:
            local = stack.enter_context(tempfile.TemporaryDirectory(prefix="vdl-yt-info-"))
            record = os.path.join(local, "media.json")
            with open(record, "w", encoding="utf-8") as handle:
                json.dump(metadata, handle)
            cmd += ["--load-info-json", record]
        else:
            cmd += ["--", url]
        rc, out, err = run_cmd(cmd, timeout=120 if metadata_only else 7200, show_stdout=show_progress)
        if show_progress and rc == 0 and os.path.isfile(report):
            with open(report, encoding="utf-8") as stream:
                out = stream.read()
    if rc != 0:
        if storage.reports_disk_full(err or out):
            raise InsufficientSpace(storage.DISK_FULL)
        action = "解析" if metadata_only else "列出格式" if info_only else "下载"
        raise VDLError(
            f"yt-dlp {action}失败（退出码 {rc}）:\n  "
            + "\n  ".join((err or out).strip().splitlines()[-8:])
        )
    if metadata_only:
        try:
            result = json.loads(out)
        except json.JSONDecodeError as exc:
            raise VDLError("yt-dlp 未返回有效的媒体信息") from exc
        if not isinstance(result, dict) or "entries" in result:
            raise UnsupportedError("yt-dlp 未返回可单独确认的视频")
        return result
    if info_only:
        print(out or err)
        return ""
    paths = set()
    for line in out.splitlines():
        try:
            path = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(path, str):
            paths.add(os.path.abspath(path))
    if len(paths) == 1:
        path = paths.pop()
        if (os.path.realpath(os.path.dirname(path)) == os.path.realpath(workdir)
                and os.path.isfile(path) and not os.path.islink(path)
                and not path.endswith((".part", ".ytdl"))):
            return path
    raise VDLError("yt-dlp 未报告本次任务唯一的有效成品")


# ---------------------------------------------------------------------------
# 浏览器传输层（--engine browser）
# 浏览器能打开的页面，它就能取到：TLS/代理/HTTP2 协商、Cookie、JS 执行
# 全部交给本机 Chrome，命令行客户端被拦（证书、指纹、协议）时用这条路。
# ---------------------------------------------------------------------------

class _CaseDict(dict):
    """大小写不敏感的响应头字典（fetch() 返回的键是小写）。"""

    def __init__(self, data=()):
        super().__init__((str(k).lower(), v) for k, v in dict(data).items())

    def get(self, key, default=None):  # type: ignore[override]
        return super().get(str(key).lower(), default)

    def __getitem__(self, key):
        return super().__getitem__(str(key).lower())

    def __contains__(self, key):
        return super().__contains__(str(key).lower())


_BROWSER_TRANSFER_CHUNK = 256 * 1024


class _BrowserResponse:
    """HTTP 响应头即时返回，响应体按调用方读取的字节数拉取。"""

    def __init__(self, client, result, url):
        self._client = client
        self._stream = result.get("stream")
        self.status = int(result.get("status") or 0)
        self.headers = _CaseDict(result.get("headers") or {})
        self.url = result.get("url") or url

    def read(self, n: int = -1) -> bytes:
        data = bytearray()
        while self._stream is not None and (n < 0 or len(data) < n):
            count = _BROWSER_TRANSFER_CHUNK if n < 0 else min(_BROWSER_TRANSFER_CHUNK, n - len(data))
            response = self._client._stream_operation("read", stream=self._stream, count=count)
            try:
                chunk = base64.b64decode(response.get("b64") or "", validate=True)
            except ValueError as exc:
                raise TransientError("浏览器返回了无效的分块数据") from exc
            data.extend(chunk)
            if response.get("eof"):
                self._stream = None
            elif not chunk:
                raise TransientError("浏览器响应流没有返回数据")
        return bytes(data)

    def close(self) -> None:
        if self._stream is not None:
            self._client._discard_stream(self._stream)
            self._stream = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


_JS_STREAM = r"""
async (args) => {
  const state = globalThis.__vdlMediaStreams ??= {id: 0, streams: new Map()};
  if (args.operation === 'open') {
    let failure;
    for (const credentials of ['include', 'omit']) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), args.timeout);
      try {
        const response = await fetch(args.url, {
          headers: args.headers, credentials, cache: 'no-store',
          method: args.method, signal: controller.signal
        });
        const headers = Object.fromEntries(response.headers);
        let stream = null;
        if (response.ok && response.body) {
          stream = ++state.id;
          state.streams.set(stream, {controller, reader: response.body.getReader(), pending: null});
        } else {
          controller.abort();
        }
        return {ok: true, status: response.status, headers, url: response.url, stream};
      } catch (error) {
        controller.abort();
        failure = String(error);
      } finally {
        clearTimeout(timer);
      }
    }
    return {ok: false, error: failure};
  }
  const current = state.streams.get(args.stream);
  if (args.operation === 'close') {
    if (current) {
      state.streams.delete(args.stream);
      current.controller.abort();
    }
    return {ok: true};
  }
  if (!current) return {ok: false, error: 'response stream no longer exists'};
  const timer = setTimeout(() => current.controller.abort(), args.timeout);
  try {
    const chunk = new Uint8Array(args.count);
    let used = 0, eof = false;
    while (used < chunk.length) {
      if (!current.pending) {
        const next = await current.reader.read();
        if (next.done) {
          state.streams.delete(args.stream);
          eof = true;
          break;
        }
        current.pending = next.value;
      }
      const take = Math.min(current.pending.length, chunk.length - used);
      chunk.set(current.pending.subarray(0, take), used);
      used += take;
      current.pending = take === current.pending.length ? null : current.pending.subarray(take);
    }
    let binary = '';
    for (let offset = 0; offset < used; offset += 0x8000) {
      binary += String.fromCharCode.apply(null, chunk.subarray(offset, Math.min(used, offset + 0x8000)));
    }
    return {ok: true, eof, b64: btoa(binary)};
  } catch (error) {
    state.streams.delete(args.stream);
    current.controller.abort();
    return {ok: false, error: String(error)};
  } finally {
    clearTimeout(timer);
  }
}
"""


class BrowserClient:
    """用本机 Chrome 当传输层的 "HttpClient"。

    接口与 HttpClient 对齐（get / peek / open_stream / base_headers），
    因此 build_plan / Downloader / finalize / verify 全部原样复用。

    注意：playwright 的同步 API 不能跨线程调用，所以所有浏览器操作都由一个
    专用线程执行；其它线程的取数请求排队交给它（并发会退化为串行，但安全）。
    """

    def __init__(
        self,
        page_url: str,
        headless: bool = True,
        profile: str | None = None,
        cdp: str | None = None,
        relax_cors: bool = False,
        user_agent: str | None = None,
        timeout: float = 60.0,
        headers: dict[str, str] | None = None,
        preflight: bool = False,
        cookies: list[dict] | None = None,
        reuse_page: bool = False,
        reuse_target: str | None = None,
    ) -> None:
        self.preflight = preflight
        self.page_url = page_url
        self._page_url_norm = page_url
        self.headless = headless
        self.profile = os.path.expanduser(profile) if profile else None
        self.cdp = cdp
        self.relax_cors = relax_cors
        self.user_agent = user_agent
        self.cookies = cookies or []
        self.timeout = timeout
        self.reuse_page = reuse_page
        self.reuse_target = reuse_target or page_url
        self._owns_page = True
        self.base_headers: dict[str, str] = dict(headers or {})
        self._pw = None
        self._browser = None
        self._ctx = None
        self._page = None
        self._page_html: str | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._jobs: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None

    # -- 生命周期 ---------------------------------------------------------
    def _launch(self, args: list[str]):
        """优先用系统 Chrome，没有就退回 playwright 自带 chromium。"""
        last: BaseException | None = None
        for channel in ("chrome", None):
            kwargs: dict = {"headless": self.headless, "args": args}
            if channel:
                kwargs["channel"] = channel
            try:
                return self._pw.chromium.launch(**kwargs)
            except Exception as exc:  # noqa: BLE001
                last = exc
                dbg(f"启动 chrome({channel or 'bundled'}) 失败: {exc}")
        raise VDLError(f"启动 Chrome 失败：{last}") from last

    def _ensure(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._startup_error = None
            self._ready.clear()
            self._worker = threading.Thread(
                target=self._worker_main, name="vdl-browser", daemon=True
            )
            self._worker.start()
        if not self._ready.wait(timeout=max(90.0, self.timeout * 3)):
            raise VDLError("浏览器启动超时")
        if self._startup_error is not None:
            err = self._startup_error
            raise err if isinstance(err, VDLError) else VDLError(f"浏览器初始化失败：{err}")

    def _worker_main(self) -> None:
        """浏览器专用线程：启动 Chrome、打开播放页，然后逐个执行取数任务。"""
        try:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:  # pragma: no cover
                raise VDLError(
                    "浏览器引擎需要 playwright：\n"
                    "  .venv/bin/pip install playwright\n"
                    "  .venv/bin/python -m playwright install chromium"
                ) from exc

            self._pw = sync_playwright().start()
            args = [
                "--disable-blink-features=AutomationControlled",
                "--mute-audio",
                "--no-first-run",
                "--no-default-browser-check",
            ]
            if self.relax_cors:
                args += [
                    "--disable-web-security",
                    "--disable-features=IsolateOrigins,site-per-process",
                ]
            if self.cdp:
                try:
                    self._browser = self._pw.chromium.connect_over_cdp(self.cdp)
                except Exception as exc:  # noqa: BLE001
                    raise VDLError(
                        f"连接 CDP 失败（{self.cdp}）：{exc}\n"
                        "提示：Chrome 需用 --remote-debugging-port 启动，并显式指定 "
                        "--user-data-dir（Chrome 136 起默认 profile 会禁用远程调试）"
                    ) from exc
                contexts = self._browser.contexts
                self._ctx = contexts[0] if contexts else self._browser.new_context()
                if self.reuse_page:
                    self._page = _select_manual_page(self._ctx, self.page_url, self.reuse_target)
                    if self._page is None:
                        raise VDLError("找不到要继续使用的人工验证页面，已停止")
                    self._owns_page = False
                    dbg("浏览器传输复用人工验证页面，不重新打开")
                else:
                    self._page = self._ctx.new_page()
                    self._owns_page = True
            elif self.profile:
                # 持久上下文的 UA 只能在创建时给定，所以先探测本机 Chrome 版本。
                profile_ua = self.user_agent or chrome_ua(detect_chrome_version())
                if not profile_ua:
                    raise VDLError(
                        "无法确定本机 Chrome 版本，请用 --user-agent 指定与浏览器一致的 UA"
                    )
                dbg(f"浏览器上下文 UA: {profile_ua}")
                self._ctx = self._pw.chromium.launch_persistent_context(
                    self.profile,
                    channel="chrome",
                    headless=self.headless,
                    args=args,
                    locale="en-US",
                    viewport={"width": 1280, "height": 800},
                    user_agent=profile_ua,
                )
                self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            else:
                self._browser = self._launch(args)
                # 以已启动浏览器的版本为准：headless 下 Playwright 默认 UA 是
                # "HeadlessChrome"，必须显式覆盖成与版本一致的普通 Chrome UA。
                context_ua = self.user_agent or chrome_ua(self._browser.version)
                if not context_ua:
                    raise VDLError(
                        "无法确定本机 Chrome 版本，请用 --user-agent 指定与浏览器一致的 UA"
                    )
                dbg(f"浏览器上下文 UA: {context_ua}")
                self._ctx = self._browser.new_context(
                    locale="en-US",
                    viewport={"width": 1280, "height": 800},
                    user_agent=context_ua,
                    service_workers="block" if self.preflight else "allow",
                )
                self._page = self._ctx.new_page()
            if self.cookies and not self.cdp:
                try:
                    self._ctx.add_cookies(self.cookies)
                    dbg(f"注入会话 cookie：{len(self.cookies)} 个")
                except Exception as exc:  # noqa: BLE001
                    warn(f"注入会话 cookie 失败：{exc}")
            media_page = self.preflight and _looks_like_media_url(self.page_url)
            origin_page = urllib.parse.urldefrag(self.page_url).url
            if self.preflight:
                def preview_route(route):
                    if not self.preflight:
                        route.continue_()
                    elif (media_page and route.request.is_navigation_request()
                          and route.request.url == origin_page):
                        # Give bounded fetch probes a same-origin context without playing the URL.
                        route.fulfill(content_type="text/html", body="<!doctype html>")
                    else:
                        route_preview_media(route)
                self._page.route("**/*", preview_route)
            try:
                self._ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                )
            except Exception:  # noqa: BLE001
                pass
            if self.cdp and self.reuse_page:
                if not media_page:
                    try:
                        self._page_html = self._page.content()
                    except Exception:  # noqa: BLE001
                        self._page_html = None
            else:
                info(f"浏览器引擎：打开播放页 {preview_address(self.page_url)[:110]}")
                try:
                    self._page.goto(
                        self.page_url,
                        wait_until="domcontentloaded",
                        timeout=int(max(10.0, self.timeout) * 1000),
                    )
                    self._page.wait_for_timeout(1500)
                    # 等 Cloudflare 之类的 JS 挑战自动通过（真 Chrome 通常几秒内就能过）
                    challenge_started = time.monotonic()
                    deadline = time.monotonic() + 25
                    while time.monotonic() < deadline:
                        if not page_in_challenge(self._page):
                            break
                        try:
                            dbg(f"等待人机验证通过… title={(self._page.title() or '')[:40]!r}")
                        except Exception:  # noqa: BLE001
                            pass
                        self._page.wait_for_timeout(1200)
                    try:
                        has_cf = any(c.get("name") == "cf_clearance" for c in self._ctx.cookies())
                    except Exception:  # noqa: BLE001
                        has_cf = False
                    dbg(f"人机验证等待 {time.monotonic() - challenge_started:.1f}s"
                        f"（cf_clearance: {'已获得' if has_cf else '未获得'}）")
                    if not media_page:
                        try:
                            self._page_html = self._page.content()
                        except Exception:  # noqa: BLE001
                            self._page_html = None
                except Exception as exc:  # noqa: BLE001
                    warn(f"打开播放页失败（继续尝试直接取流）：{exc}")
        except BaseException as exc:  # noqa: BLE001
            self._startup_error = exc
            self._ready.set()
            self._shutdown_browser()
            return

        self._ready.set()

        while True:
            job = self._jobs.get()
            if job is None:
                break
            payload, box, done = job
            try:
                box["result"] = self._page.evaluate(_JS_STREAM, payload)
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc
            finally:
                done.set()
        self._shutdown_browser()

    def _shutdown_browser(self) -> None:
        if self.cdp:
            # 通过 CDP 接管的浏览器不属于 vdl：只关掉自己开的标签页，
            # 绝不 close 用户的 context（那会关掉他所有标签页）。
            try:
                if self._page is not None and self._owns_page:
                    self._page.close()
            except Exception:  # noqa: BLE001
                pass
        else:
            for obj in (self._browser, self._ctx):
                try:
                    if obj is not None:
                        obj.close()
                except Exception:  # noqa: BLE001
                    pass
        self._browser = None
        self._ctx = None
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self._pw = None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._worker is not None and self._worker.is_alive():
            self._jobs.put(None)
            self._worker.join(timeout=20)

    def _stream_operation(self, operation, **payload):
        self._ensure()
        box: dict = {}
        done = threading.Event()
        self._jobs.put(({"operation": operation, "timeout": round(self.timeout * 1000), **payload}, box, done))
        if not done.wait(timeout=max(30.0, self.timeout * 4)):
            raise TransientError(f"浏览器取数超时（{operation}）")
        if "error" in box:
            raise TransientError(f"浏览器取数失败（{operation}）：{box['error']}")
        result = box.get("result") or {}
        if not result.get("ok"):
            raise TransientError(f"浏览器取数失败（{operation}）：{result.get('error') or '未知错误'}")
        return result

    def _discard_stream(self, stream: int) -> None:
        if not self._closed:
            self._jobs.put(({"operation": "close", "stream": stream}, {}, threading.Event()))

    @staticmethod
    def _raise_status(url: str, status: int, headers, data: bytes) -> None:
        if status in (401, 403, 410):
            raise ExpiredError(
                f"HTTP {status} 鉴权失败（URL 可能已过期或需要更新 Cookie）: {preview_address(url)[:160]}"
            )
        raise urllib.error.HTTPError(
            url, status or 599, f"HTTP {status}", _CaseDict(headers), io.BytesIO(data[:300])
        )

    def _same_page(self, url: str) -> bool:
        try:
            fetch_url = urllib.parse.urlsplit(url)._replace(fragment="")
            page_url = urllib.parse.urlsplit(self._page_url_norm)._replace(fragment="")
        except ValueError:
            return False
        return fetch_url == page_url

    def get(self, url, headers=None, retries=None, method="GET") -> bytes:
        if method == "GET" and self._same_page(url) and self._page_html:
            dbg(f"使用已加载页面 DOM（跳过重复请求）: {preview_address(url)[:100]}")
            return self._page_html.encode("utf-8", "replace")
        return self.get_response(url, headers, retries, method).body

    def get_response(self, url, headers=None, retries=None, method="GET") -> FetchResponse:
        with self.open_stream(url, headers, method=method) as response:
            return FetchResponse(response.read(), response.status, response.headers, response.url)

    def get_range(self, url: str, start: int, length: int) -> bytes:
        return self.get(url, headers={"Range": f"bytes={start}-{start + length - 1}"})

    def open_stream(self, url: str, headers: dict[str, str] | None = None, *, method="GET"):
        result = self._stream_operation(
            "open", url=url, headers={**self.base_headers, **(headers or {})}, method=method,
        )
        response = _BrowserResponse(self, result, url)
        if response.status == 0 or response.status >= 400:
            response.close()
            self._raise_status(url, response.status, response.headers, b"")
        return response

    def peek(self, url: str, limit: int = 65536) -> bytes:
        if self._same_page(url) and self._page_html:
            dbg(f"使用已加载页面 DOM 做嗅探: {preview_address(url)[:100]}")
            return self._page_html.encode("utf-8", "replace")[:limit]
        with self.open_stream(url, {"Range": f"bytes=0-{max(0, limit - 1)}"}) as response:
            return response.read(limit)


def make_client(args, url: str | None = None) -> HttpClient:
    # 有该主域的会话快照就带上：浏览器上下文注入 cookie，原生请求拼 Cookie 头。
    session = active_session(url)
    if session and getattr(args, "filter_waf_cookies", False):
        session = {**session, "cookies": _filter_manual_cookies(session.get("cookies"))}
    session_cookies = (session or {}).get("cookies")
    if getattr(args, "engine", None) == "browser":
        headers: dict[str, str] = {}
        if args.referer:
            headers["Referer"] = args.referer
        for raw in args.header or []:
            if ":" in raw:
                key, _, val = raw.partition(":")
                if key.strip().lower() != "cookie":
                    headers[key.strip()] = val.strip()
        return BrowserClient(  # type: ignore[return-value]
            page_url=url or "",
            headless=not getattr(args, "browser_headful", False),
            profile=getattr(args, "browser_profile", None),
            cdp=getattr(args, "browser_cdp", None),
            relax_cors=getattr(args, "browser_relax", False),
            user_agent=args.user_agent,
            timeout=max(20.0, args.timeout * 2),
            headers=headers, preflight=getattr(args, "interactive", False) or getattr(args, "info", False),
            cookies=session_cookies,
            reuse_page=bool(getattr(args, "manual_browser_session", False)
                            and getattr(args, "browser_cdp", None)),
            reuse_target=getattr(args, "manual_page_url", None),
        )

    headers: dict[str, str] = {}
    if args.referer:
        headers["Referer"] = args.referer
    if args.user_agent:
        headers["User-Agent"] = args.user_agent
    else:
        default_ua = chrome_ua(detect_chrome_version())
        if default_ua:
            headers["User-Agent"] = default_ua
        else:
            warn("未探测到本机 Chrome 版本，原生请求不设置 User-Agent；可用 --user-agent 指定")
    if args.origin:
        headers["Origin"] = args.origin
    for raw in args.header or []:
        if ":" not in raw:
            raise VDLError(f"--header 格式应为 'Name: Value'，收到: {raw!r}")
        key, _, val = raw.partition(":")
        headers[key.strip()] = val.strip()
    cookie_header = args.cookie
    session_header = session_cookie_header(session)
    if session_header:
        cookie_header = f"{cookie_header}; {session_header}" if cookie_header else session_header
    return HttpClient(
        headers=headers,
        cookie_header=cookie_header,
        cookie_file=args.cookie_file,
        cookie_origin=getattr(args, "cookie_origin", None) or url,
        timeout=args.timeout,
        retries=args.retries,
        rate_limit=(args.rate_limit * 1024.0 if args.rate_limit else None),
        insecure=args.insecure,
        proxy=args.proxy,
    )


def preview_address(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return re.sub(r"[\x00-\x1f\x7f]", "", (parts.hostname or "") + parts.path)


def browser_ready() -> bool:
    try:
        import playwright  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


# -- 运行时嗅探：从播放页里挖出播放器 JS 拼出来的真实地址 -------------------

_SNIFF_JS = r"""(() => {
  const urls = [];
  const add = (u) => { if (u && typeof u === 'string' && urls.indexOf(u) < 0) urls.push(u); };
  try { document.querySelectorAll('video').forEach(e => { add(e.currentSrc); add(e.src); }); } catch (e) {}
  try { document.querySelectorAll('source').forEach(e => add(e.src)); } catch (e) {}
  try {
    performance.getEntriesByType('resource').forEach(e => {
      if (/\.(mp4|m3u8|flv|webm|mkv|m4v|mpd)(\?|$)/i.test(e.name)) add(e.name);
    });
  } catch (e) {}
  // video.js / hls.js 之类的播放器把真实地址挂在实例上，静态 DOM 里看不到
  try {
    if (window.player) {
      if (typeof window.player.currentSrc === 'function') add(window.player.currentSrc());
      if (typeof window.player.src === 'function') { const v = window.player.src(); if (typeof v === 'string') add(v); }
      try {
        const tech = typeof window.player.tech === 'function' ? window.player.tech(true) : null;
        const vhs = tech && (tech.vhs || tech.hls);
        if (vhs && vhs.playlists && vhs.playlists.master) {
          const master = vhs.playlists.master;
          const uri = master.uri || master.playlists?.[0]?.uri;
          if (uri) add(new URL(uri, location.href).href);
        }
      } catch (e) {}
    }
  } catch (e) {}
  return JSON.stringify(urls);
})()"""

_CLICK_SELECTORS = (
    ".vjs-big-play-button",
    ".dplayer-play-icon",
    ".play-button",
    ".player-play",
    "#player_one",
    "video",
)


_CLICK_PLAY_JS = r"""(() => {
  const sels = ['.vjs-big-play-button', '.dplayer-play-icon', '.play-button',
                '.player-play', '#player_one', 'video'];
  for (const s of sels) {
    const el = document.querySelector(s);
    if (!el) continue;
    try { el.click(); } catch (e) {}
    try { if (el.tagName === 'VIDEO') { el.muted = true; el.play(); } } catch (e) {}
    return s;
  }
  return '';
})()"""

_PLAY_JS = r"""(() => {
  document.querySelectorAll('video').forEach(v => { try { v.muted = true; v.play(); } catch (e) {} });
  return true;
})()"""

_MEDIA_PAYLOAD_RE = re.compile(r"\.(?:mp4|m4[sva]|ts|aac|flv|webm|mkv|mov|mp3|mpg|mpeg|fmp4|cmf[av])$", re.I)
_PREVIEW_RANGES = frozenset(("bytes=0-0", f"bytes=0-{_PEEK_LIMIT - 1}"))


def route_preview_media(route) -> None:
    request = route.request
    path = urllib.parse.urlsplit(request.url).path
    if ((request.resource_type == "media" or _MEDIA_PAYLOAD_RE.search(path))
            and request.headers.get("range") not in _PREVIEW_RANGES
            and request.method != "HEAD"):
        route.abort()
    else:
        route.continue_()


_CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "checking your browser",
    "verifying you are human",
    "ddos-guard",
    "请稍候",
    "请稍後",
    "正在验证",
)


def is_challenge_title(title: str | None) -> bool:
    """判断标题是否仍是人机验证页（Cloudflare 会按页面语言给不同标题）。"""
    low = (title or "").lower()
    return any(marker in low for marker in _CHALLENGE_TITLE_MARKERS)


def page_in_challenge(page) -> bool:
    """综合标题与页面内容判断是否仍停在人机验证页。

    没有 <title> 的普通页面不能因为标题为空就一直等；只有页面里真的出现
    Cloudflare 挑战特征时才算未通过。
    """
    try:
        title = page.title() or ""
    except Exception:  # noqa: BLE001
        # 挑战页会 meta refresh 跳转，读标题瞬间可能拿不到，按"仍在挑战"处理。
        return True
    if title:
        if not is_challenge_title(title):
            return False
        # 普通影片标题可能恰好包含挑战词；有播放器时不能只凭标题判为挑战页。
        try:
            if page.evaluate("document.querySelectorAll('video,audio,source').length"):
                return False
        except Exception:  # noqa: BLE001
            pass
        return True
    try:
        head = page.content()[:4096].lower()
    except Exception:  # noqa: BLE001
        return True
    return (
        any(marker in head for marker in _CHALLENGE_TITLE_MARKERS)
        or "__cf_chl" in head
        or "challenge-platform" in head
    )


_LOGIN_WALL_MARKERS = (
    "仅限登录用户",
    "仅限登录",
    "请登录",
    "登录后观看",
    "登录或免费注册",
    "log in to watch",
    "login to watch",
    "sign in to watch",
    "please log in",
)


def page_is_login_wall(page) -> bool:
    """页面是否明确要求登录（没有播放器，且正文命中登录提示）。"""
    try:
        if page.evaluate("document.querySelectorAll('video,audio,source').length"):
            return False
    except Exception:  # noqa: BLE001
        return False
    try:
        text = (page.evaluate(
            "document.body ? document.body.innerText.slice(0, 4000) : ''"
        ) or "").lower()
    except Exception:  # noqa: BLE001
        return False
    return any(marker.lower() in text for marker in _LOGIN_WALL_MARKERS)


def _same_site_url(first: str | None, second: str | None) -> bool:
    a, b = session_domain(first), session_domain(second)
    return bool(a and b and a == b)


def _select_manual_page(ctx, page_url: str, target_url: str | None = None):
    """人工会话只复用明确的目标页面，不随意挑另一个标签页。"""
    try:
        pages = [page for page in ctx.pages
                 if not page.is_closed() and page.url not in ("", "about:blank")]
    except Exception:  # noqa: BLE001
        return None
    if not pages:
        return None
    for reference in (target_url, page_url):
        if not reference:
            continue
        matched = [page for page in pages if page.url == reference]
        if len(matched) == 1:
            return matched[0]
    if len(pages) == 1 and _same_site_url(pages[0].url, target_url or page_url):
        return pages[0]
    return None


def filter_hls_renditions(candidates: tuple[VideoCandidate, ...], completed: dict,
                          *, fetch_text=None) -> tuple[VideoCandidate, ...]:
    """用主清单识别子清单；复用页面时允许补读已错过的清单内容。"""
    playlists = {url for video in candidates for url in video.urls
                 if urllib.parse.urlsplit(url).path.lower().endswith(".m3u8")}
    if len(playlists) < 2:
        return candidates
    children = set()
    for url in playlists:
        text = None
        try:
            if url in completed:
                response = completed[url].response()
                if not response or not response.ok:
                    continue
                text = response.body().decode("utf-8", "replace")
            elif fetch_text is not None:
                text = fetch_text(url)
            if not text or not is_hls(text):
                continue
            if "#EXT-X-STREAM-INF" not in text and "#EXT-X-MEDIA:" not in text:
                continue
            _, variants = parse_hls(url, text)
            children.update(variant.url for variant in variants if variant.url != url)
            for line in text.splitlines():
                if line.startswith("#EXT-X-MEDIA:") and (uri := parse_attrs(line).get("URI")):
                    children.add(urllib.parse.urljoin(url, uri))
        except Exception as exc:  # 浏览器可能已释放响应体，保留无法确认关系的候选。
            dbg(f"无法核对 HLS 子清单：{exc}")
    return tuple(dataclasses.replace(video, urls=urls) for video in candidates
                 if (urls := tuple(url for url in video.urls if url not in children)))


def browser_sniff_media(page_url: str, args, timeout: float = 45.0, *,
                        cdp: str | None = None,
                        profile: str | None = None,
                        cookies: list[dict] | None = None,
                        challenge_timeout: float = 30.0,
                        reuse_page: bool = False,
                        reuse_target: str | None = None) -> tuple[tuple[VideoCandidate, ...], str | None]:
    """用本机 Chrome 打开播放页并触发播放，抓取运行时真实媒体地址。

    很多站点的 <source> 只是诱饵，真实地址由播放器 JS 在运行时拼出来（带签名、
    有时限），静态解析页面 HTML 根本拿不到 —— 只能让 JS 跑起来再看
    video.currentSrc / <source> / performance 资源列表。

    登录态页面必须复用已有会话：传 cdp 就接管正在运行的 Chrome（继承登录态与
    cf_clearance），传 profile 就用持久化 profile（同样可带登录态）；两者都不传
    才退回匿名的临时上下文。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise VDLError(
            "浏览器嗅探需要 playwright：\n  .venv/bin/pip install playwright"
        ) from exc

    headless = not getattr(args, "browser_headful", False)
    proxy = getattr(args, "proxy", None)
    ua = getattr(args, "user_agent", None)
    launch_args = [
        "--autoplay-policy=no-user-gesture-required",
        "--disable-blink-features=AutomationControlled",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if getattr(args, "browser_relax", False):
        launch_args += [
            "--disable-web-security",
            "--disable-features=IsolateOrigins,site-per-process",
        ]

    found: list[str] = []
    title = None
    pw = sync_playwright().start()
    browser = None
    ctx = None
    page = None
    owns_page = False
    attached = False  # CDP：复用用户正在用的浏览器，结束时只关自己开的标签页
    try:
        if cdp:
            try:
                browser = pw.chromium.connect_over_cdp(cdp)
            except Exception as exc:  # noqa: BLE001
                raise VDLError(
                    f"连接 CDP 失败（{cdp}）：{exc}\n"
                    "提示：Chrome 需用 --remote-debugging-port 启动，并显式指定 "
                    "--user-data-dir（Chrome 136 起默认 profile 会禁用远程调试）"
                ) from exc
            contexts = browser.contexts
            ctx = contexts[0] if contexts else browser.new_context()
            attached = True
            dbg(f"嗅探复用 CDP 会话：{cdp}")
        elif profile:
            profile_ua = ua or chrome_ua(detect_chrome_version())
            if not profile_ua:
                raise VDLError(
                    "无法确定本机 Chrome 版本，请用 --user-agent 指定与浏览器一致的 UA"
                )
            dbg(f"嗅探复用持久 profile：{profile}（UA {profile_ua}）")
            ctx = pw.chromium.launch_persistent_context(
                os.path.expanduser(profile),
                channel="chrome",
                headless=headless,
                args=launch_args,
                locale="en-US",
                viewport={"width": 1280, "height": 800},
                user_agent=profile_ua,
            )
            browser = ctx.browser
        else:
            for channel in ("chrome", None):
                kwargs: dict = {"headless": headless, "args": launch_args}
                if channel:
                    kwargs["channel"] = channel
                try:
                    browser = pw.chromium.launch(**kwargs)
                    break
                except Exception as exc:  # noqa: BLE001
                    dbg(f"启动 chrome({channel or 'bundled'}) 失败: {exc}")
            if browser is None:
                raise VDLError("启动 Chrome 失败（浏览器嗅探）")

            ctx_kwargs: dict = {"locale": "en-US", "viewport": {"width": 1280, "height": 800}}
            # Playwright 默认 UA 带 "HeadlessChrome"；写死版本又会与本机 Chrome 的
            # sec-ch-ua/指纹冲突。这里以已启动浏览器的版本为准派生 UA。
            context_ua = ua or chrome_ua(browser.version)
            if not context_ua:
                raise VDLError(
                    "无法确定浏览器版本，请用 --user-agent 指定与浏览器一致的 UA"
                )
            ctx_kwargs["user_agent"] = context_ua
            dbg(f"浏览器上下文 UA: {context_ua}")
            if proxy:
                ctx_kwargs["proxy"] = {"server": proxy}
            ctx_kwargs["service_workers"] = "block"
            ctx = browser.new_context(**ctx_kwargs)
        if not attached:
            try:
                ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                )
            except Exception:  # noqa: BLE001
                pass
        if reuse_page and attached:
            page = _select_manual_page(ctx, page_url, reuse_target)
            if page is None:
                if not any(not candidate.is_closed() for candidate in ctx.pages):
                    raise ManualWindowClosed("人工验证页面已关闭，未开始嗅探")
                raise VDLError("无法确定要继续使用的人工验证页面，已停止")
            owns_page = False
            dbg("复用已通过人工验证的页面，不重新打开播放页")
        else:
            page = ctx.new_page()
            owns_page = True
        if cookies and not attached:
            try:
                ctx.add_cookies(cookies)
                dbg(f"注入会话 cookie：{len(cookies)} 个")
            except Exception as exc:  # noqa: BLE001
                warn(f"注入会话 cookie 失败：{exc}")
        page.route("**/*", route_preview_media)
        captured: list[str] = []
        completed = {}

        def _on_finished(req):
            if req.url.lower().split("?")[0].endswith(".m3u8"):
                completed[req.url] = req

        def _on_request(req):
            u = req.url
            if u in captured:
                return
            low = u.lower().split("?")[0]
            if (low.endswith((".m3u8", ".mpd", ".mp4", ".flv", ".webm", ".mkv", ".m4v"))
                    and not _is_preview_media(u)):
                captured.append(u)
                dbg(f"网络层嗅探到媒体请求: {preview_address(u)[:110]}")

        try:
            page.on("request", _on_request)
            page.on("requestfinished", _on_finished)
        except Exception:  # noqa: BLE001
            pass

        if owns_page:
            info(f"浏览器嗅探：打开播放页 {preview_address(page_url)[:110]}")
            try:
                page.goto(
                    page_url,
                    wait_until="domcontentloaded",
                    timeout=int(max(10.0, timeout) * 1000),
                )
            except Exception as exc:  # noqa: BLE001
                warn(f"打开播放页失败（继续尝试嗅探）：{exc}")
        else:
            info(f"浏览器嗅探：复用已打开的播放页 {preview_address(page_url)[:110]}")

        # 先等人机验证（Cloudflare "Just a moment..." / 中文"请稍候…"）自动通过
        challenge_started = time.monotonic()
        challenge_deadline = challenge_started + max(0.5, float(challenge_timeout))
        cleared = False
        try:
            while time.monotonic() < challenge_deadline:
                try:
                    current_title = page.title() or ""
                except Exception:  # noqa: BLE001
                    current_title = ""
                if not page_in_challenge(page):
                    cleared = True
                    dbg(f"挑战页判定：已通过（标题 {current_title[:40]!r}）")
                    break
                remaining_ms = int((challenge_deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    break
                page.wait_for_timeout(min(1000, remaining_ms))
        except Exception as exc:  # noqa: BLE001
            raise ChallengeRequiredError("浏览器页面已关闭，未通过人机验证") from exc
        try:
            has_cf = any(c.get("name") == "cf_clearance" for c in ctx.cookies())
        except Exception:  # noqa: BLE001
            has_cf = False
        dbg(f"人机验证等待 {time.monotonic() - challenge_started:.1f}s"
            f"（通过={'是' if cleared else '否'}，cf_clearance: {'已获得' if has_cf else '未获得'}）")
        if not cleared:
            raise ChallengeRequiredError(
                f"Cloudflare 人机验证未在 {challenge_timeout:g} 秒内自动通过"
            )

        # 通过挑战后如果连播放器都没有、正文明确要求登录，就没必要再空跑 45 秒。
        page.wait_for_timeout(1000)
        if page_is_login_wall(page):
            raise LoginRequiredError(
                "页面要求登录：没有检测到播放器，正文提示“仅限登录用户观看”之类"
            )

        deadline = time.monotonic() + timeout
        clicked = False
        while time.monotonic() < deadline:
            page.wait_for_timeout(1000)
            if not clicked:
                # 必须用"可信点击"（真鼠标事件）：播放器普遍忽略 el.click() 这种
                # isTrusted=false 的合成事件，点了也不生成真实地址。
                for sel in _CLICK_SELECTORS:
                    try:
                        loc = page.locator(sel).first
                        if loc.count() == 0:
                            continue
                        loc.click(timeout=1500, force=True)
                        clicked = True
                        dbg(f"已点击播放控件: {sel}")
                        break
                    except Exception:  # noqa: BLE001
                        continue
                if not clicked:
                    try:
                        if page.evaluate(_CLICK_PLAY_JS):
                            clicked = True
                    except Exception:  # noqa: BLE001
                        pass
            else:
                try:
                    page.evaluate(_PLAY_JS)
                except Exception:  # noqa: BLE001
                    pass
            try:
                raw = page.evaluate(_SNIFF_JS)
                urls = json.loads(raw) if isinstance(raw, str) else (raw or [])
            except Exception:  # noqa: BLE001
                urls = []
            fresh = 0
            for u in list(captured) + list(urls):
                if isinstance(u, str) and u not in found and not _is_preview_media(u):
                    found.append(u)
                    fresh += 1
            if fresh:
                dbg(f"嗅探新增 {fresh} 个地址（累计 {len(found)}）")
            if any(
                not _is_ad_host(u) and (".m3u8" in u or ".mpd" in u) for u in found
            ):
                break
            if any(not _is_ad_host(u) and _looks_like_media_url(u) for u in found):
                break
        try:
            html = page.content()
        except Exception:  # noqa: BLE001
            html = ""
        candidates = extract_video_candidates(html, page.url, observed=found)

        def fetch_playlist_text(playlist_url: str) -> str:
            try:
                response = ctx.request.get(
                    playlist_url, timeout=int(min(max(timeout, 5.0), 15.0) * 1000)
                )
                try:
                    if not response.ok:
                        return ""
                    body = response.body()
                finally:
                    try:
                        response.dispose()
                    except Exception:  # noqa: BLE001
                        pass
                if len(body) > 1_000_000:
                    return ""
                return body.decode("utf-8", "replace")
            except Exception as exc:  # noqa: BLE001
                dbg(f"无法补读 HLS 清单：{exc}")
                return ""

        candidates = filter_hls_renditions(
            candidates, completed,
            fetch_text=fetch_playlist_text if (reuse_page and attached) else None,
        )
        title = playback_page_title(html)
    finally:
        if attached:
            if owns_page and page is not None:
                try:
                    page.close()
                except Exception:  # noqa: BLE001
                    pass
        else:
            try:
                if ctx is not None:
                    ctx.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                if browser is not None:
                    browser.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass
    info(f"浏览器嗅探完成：共 {len(candidates)} 个正文视频")
    return candidates, title


def run_browser_login(url: str, args, timeout: float = 300.0) -> dict:
    """打开有头 Chrome 让用户登录，检测成功后导出该主域会话并关闭窗口。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise VDLError("登录需要 playwright：\n  .venv/bin/pip install playwright") from exc

    info("需要登录：正在打开浏览器窗口，完成登录后会自动继续（最长等待 5 分钟）…")
    pw = sync_playwright().start()
    browser = None
    try:
        browser = pw.chromium.launch(
            channel="chrome",
            headless=False,
            args=[
                "--autoplay-policy=no-user-gesture-required",
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        )
        user_agent = chrome_ua(browser.version) or ""
        ctx = browser.new_context(
            locale="en-US",
            viewport={"width": 1280, "height": 800},
            user_agent=user_agent or None,
        )
        page = ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            dbg(f"登录页打开异常（继续等待）：{exc}")
        deadline = time.monotonic() + timeout
        logged = False
        while time.monotonic() < deadline:
            if not browser.is_connected():
                break
            page.wait_for_timeout(2000)
            try:
                if page_is_login_wall(page):
                    continue
                if page.evaluate("document.querySelectorAll('video,audio').length"):
                    logged = True
                    break
                text = page.evaluate(
                    "document.body ? document.body.innerText.slice(0, 2000) : ''"
                ) or ""
                if any(marker in text for marker in ("退出", "Log Out", "Sign Out")):
                    logged = True
                    break
            except Exception:  # noqa: BLE001
                continue
        if not logged:
            raise VDLError("登录等待超时（或窗口被关闭），未保存会话")
        path = save_session(url, ctx.cookies(), user_agent)
        try:
            ctx.close()
        except Exception:  # noqa: BLE001
            pass
        saved = load_session(url) or {}
        info(f"会话已保存：{path}")
        info(f"有效期：{format_expiry(session_expiry(saved))}")
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass
    return load_session(url) or {}


_MANUAL_VERIFY_TIMEOUT = 300.0
_MANUAL_WAF_COOKIES = frozenset({"cf_clearance", "__cf_bm", "cf_chl_2", "cf_chl_prog"})


def _filter_manual_cookies(cookies, *, now: float | None = None) -> list[dict]:
    current = time.time() if now is None else now
    kept = []
    for cookie in cookies or []:
        if not isinstance(cookie, dict) or not cookie.get("name"):
            continue
        if cookie["name"] in _MANUAL_WAF_COOKIES:
            continue
        expires = cookie.get("expires")
        if expires:
            try:
                if float(expires) <= current:
                    continue
            except (TypeError, ValueError):
                continue
        kept.append(cookie)
    return kept


def manual_login_cookies(url: str, *, now: float | None = None) -> list[dict]:
    """人工验证窗口只带仍有效的登录 cookie，不注入旧 Cloudflare 票或过期项。"""
    session = active_session(url)
    if not session:
        return []
    return _filter_manual_cookies(session.get("cookies"), now=now)


def _manual_chrome_binary() -> str:
    if os.path.isfile(_CHROME_BINARY):
        return _CHROME_BINARY
    raise VDLError("人工验证模式需要本机 Google Chrome，未找到 Chrome 可执行文件")


def _wait_devtools_ready(cdp_url: str, proc, timeout: float = 20.0) -> None:
    """等待 Chrome 调试端口就绪（不建立 CDP WebSocket）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise VDLError(f"人工验证浏览器启动失败（退出码 {proc.returncode}）")
        try:
            with opener.open(cdp_url.rstrip("/") + "/json/version", timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(max(0.01, min(0.2, deadline - time.monotonic())))
    raise VDLError("人工验证浏览器启动超时：调试端口未就绪")


def _devtools_page_list(cdp_url: str, timeout: float = 2.0) -> list[dict]:
    """读取本机 Chrome 的 /json/list（不建立 CDP WebSocket 连接）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(cdp_url.rstrip("/") + "/json/list", timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _manual_wait_reason(page) -> str | None:
    if page_in_challenge(page):
        return "verification"
    return "login" if page_is_login_wall(page) else None


def _manual_cdp_wait_reason(cdp_url: str) -> str | None:
    """短暂连接 CDP 检查登录墙/挑战残留，检查完立即断开，避免人工验证时挂着自动化连接。"""
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        pages = [page for ctx in browser.contexts for page in ctx.pages if not page.is_closed()]
        if not pages:
            raise ManualWindowClosed("人工验证窗口已关闭，任务未开始")
        page = next((p for p in pages if p.url not in ("", "about:blank")), pages[0])
        return _manual_wait_reason(page)
    except VDLError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise VDLError("无法检查人工验证页面状态") from exc
    finally:
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass


def _wait_for_manual_ready(cdp_url: str, proc, timeout: float = _MANUAL_VERIFY_TIMEOUT,
                           *, interval: float = 0.25, stable: float = 0.25,
                           probe=None, on_wait: Callable[[str], None] | None = None) -> float:
    """断开 CDP 后按页面元数据等待人工完成验证/登录；返回等待秒数。"""
    started = time.monotonic()
    deadline = started + timeout
    ready_since: float | None = None
    probe_fn = probe or _manual_cdp_wait_reason
    shown = "verification"
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise ManualWindowClosed("人工验证窗口已关闭，任务未开始")
        try:
            pages = _devtools_page_list(cdp_url)
        except Exception as exc:  # noqa: BLE001
            if proc is not None and proc.poll() is not None:
                raise ManualWindowClosed("人工验证窗口已关闭，任务未开始") from exc
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            continue
        page = next((item for item in pages
                     if item.get("type") == "page"
                     and str(item.get("url") or "") not in ("", "about:blank")), None)
        probe_blocked = False
        reason = None
        if page is None:
            if not any(item.get("type") == "page" for item in pages):
                raise ManualWindowClosed("人工验证窗口已关闭，任务未开始")
            blocked = True
        else:
            title = str(page.get("title") or "")
            if not title.strip() or is_challenge_title(title):
                blocked = True
                if title.strip():
                    reason = "verification"
            else:
                try:
                    reason = probe_fn(cdp_url)
                    probe_blocked = bool(reason)
                except VDLError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if proc is not None and proc.poll() is not None:
                        raise ManualWindowClosed("人工验证窗口已关闭，任务未开始") from exc
                    probe_blocked = True
                blocked = probe_blocked
        # 仅复用本轮判断结果。空标题或页面切换时保留原提示，不额外连接浏览器。
        if on_wait and reason and reason != shown:
            on_wait(reason)
            shown = reason
        if not blocked:
            current = time.monotonic()
            if ready_since is None:
                ready_since = current
            elif current - ready_since >= stable:
                return current - started
        else:
            ready_since = None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        delay = max(interval, 1.0) if probe_blocked else interval
        time.sleep(min(delay, remaining))
    raise ManualVerificationTimeout(f"等待人工完成 Cloudflare 验证/登录超时（{int(timeout)} 秒），已关闭窗口")


class _ManualBrowserSession:
    """由 vdl 启动独立 Chrome，等待人工通过验证后复用其 CDP 会话。"""

    def __init__(self, url: str, timeout: float = _MANUAL_VERIFY_TIMEOUT, *,
                 on_wait: Callable[[str], None] | None = None):
        self.url = url
        self.page_url = url
        self.timeout = timeout
        self.on_wait = on_wait
        self.profile: str | None = None
        self.proc = None
        self.cdp_url: str | None = None

    def __enter__(self) -> str:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise VDLError(
                "人工验证模式需要 playwright：\n  .venv/bin/pip install playwright"
            ) from exc
        chrome = _manual_chrome_binary()
        self.profile = tempfile.mkdtemp(prefix="vdl-manual-")
        try:
            port = _free_local_port()
            self.cdp_url = f"http://127.0.0.1:{port}"
            self.proc = subprocess.Popen(
                [
                    chrome,
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={self.profile}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "about:blank",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _wait_devtools_ready(self.cdp_url, self.proc)
            pw = sync_playwright().start()
            blocked = True
            try:
                browser = pw.chromium.connect_over_cdp(self.cdp_url)
                contexts = browser.contexts
                ctx = contexts[0] if contexts else browser.new_context()
                cookies = manual_login_cookies(self.url)
                if cookies:
                    try:
                        ctx.add_cookies(cookies)
                        dbg(f"人工验证窗口注入登录 cookie：{len(cookies)} 个")
                    except Exception as exc:  # noqa: BLE001
                        warn(f"人工验证窗口注入 cookie 失败：{exc}")
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                try:
                    page.goto(
                        self.url,
                        wait_until="domcontentloaded",
                        timeout=int(max(10.0, min(self.timeout, 45.0)) * 1000),
                    )
                except Exception as exc:  # noqa: BLE001
                    if not browser.is_connected() or page.is_closed():
                        raise ManualWindowClosed("人工验证窗口在打开页面时已关闭") from exc
                    dbg(f"人工验证页打开异常（继续等待）：{exc}")
                time.sleep(2.0)
                try:
                    blocked = _manual_wait_reason(page) is not None
                except Exception as exc:  # noqa: BLE001
                    if not browser.is_connected() or page.is_closed():
                        raise ManualWindowClosed("人工验证窗口在打开页面时已关闭") from exc
                    blocked = True
                self.page_url = page.url or self.url
            finally:
                try:
                    pw.stop()
                except Exception:  # noqa: BLE001
                    pass
            if not blocked:
                dbg("人工验证无需等待，继续解析…")
                return self.cdp_url
            info(
                "已打开独立 Chrome 窗口：如出现 Cloudflare 验证或登录提示，"
                f"请在窗口中完成，完成后会自动继续（最长等待 {int(self.timeout)} 秒）…"
            )
            elapsed = _wait_for_manual_ready(self.cdp_url, self.proc, self.timeout, on_wait=self.on_wait)
            dbg(f"人工验证等待 {elapsed:.1f}s（已通过）")
            info("人工验证已完成，继续解析…")
            return self.cdp_url
        except BaseException:
            self.close()
            raise

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                pass
        profile, self.profile = self.profile, None
        if profile:
            shutil.rmtree(profile, ignore_errors=True)
