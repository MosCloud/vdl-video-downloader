#!/usr/bin/env python3
"""隐私扫描：阻止真实站点、签名地址、凭据和个人路径进入版本库。

用法：
    python3 tools/check_privacy.py             # 扫描全部被 Git 跟踪的文本文件
    python3 tools/check_privacy.py FILE ...    # 只扫描指定文件（自查用）

退出码 0 = 无命中；1 = 有命中，逐条打印 ``文件:行号: 原因``。

示例网址使用 example.com。必要的公开文档链接可在行末加
``privacy: allow`` 注解放行。
"""

from __future__ import annotations

import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

# 允许出现的第三方主机：保留域名、本机地址、以及排障要引用的公共文档站。
ALLOWED_HOSTS = {
    "example.com", "example.org", "example.net", "example.invalid",
    "localhost", "127.0.0.1", "0.0.0.0", "::1",
    "speed.cloudflare.com",       # 公共测速端点
    "developer.chrome.com",       # 远程调试限制的官方说明
    "example.co.uk",              # 占位域：测试二级后缀归并分支
}

# 出现即视为疑似凭据，不做上下文推断。
CREDENTIAL_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "私钥"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "GitHub token"),
    (re.compile(r"\bsk-[A-Za-z0-9]{20,}"), "通用 API key"),
    (re.compile(r"(?i)\b(cf_clearance|cookie|set-cookie|authorization)\s*[:=]\s*"
                r"[A-Za-z0-9%_\-./+]{24,}"), "cookie / Authorization 值"),
]

# 签名 URL 的特征参数：命中即说明抄的是真实地址而不是占位符。
SIGNED_PARAM = re.compile(
    r"[?&](st|sig|sign|signature|token|key|auth|expires|exp|auth_key)=", re.I)

URL_RE = re.compile(r"https?://[^\s<>\"'`）】，。；]+")
HOME_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")
ALLOW_MARK = "privacy: allow"

SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf",
                 ".mp4", ".mp3", ".zip", ".gz", ".woff", ".woff2"}


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit("不在 Git 仓库内，或 git 不可用")
    return [Path(p) for p in out.stdout.split("\0") if p]


def read_text(path: Path) -> str | None:
    if path.suffix.lower() in SKIP_SUFFIXES or not path.is_file():
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\0" in raw[:8192]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def allowed_host(host: str) -> bool:
    """保留域及其任意子域都算占位符；其余主机一律要求显式登记。"""
    if host in ALLOWED_HOSTS:
        return True
    return any(host.endswith("." + base) for base in ALLOWED_HOSTS if base[0].isalpha())


def check_line(line: str) -> list[str]:
    if ALLOW_MARK in line:
        return []
    reasons: list[str] = []

    for match in URL_RE.finditer(line):
        url = match.group(0).rstrip(".,;:)]}\"'")
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if host and not allowed_host(host):
            reasons.append(f"真实站点地址 {host}")
        if SIGNED_PARAM.search(url):
            reasons.append("URL 里带签名/凭据参数（如 st=、token=）")

    for pattern, label in CREDENTIAL_PATTERNS:
        if pattern.search(line):
            reasons.append(f"疑似{label}")

    if HOME_PATH_RE.search(line):
        reasons.append("绝对家目录路径（改用 ~）")

    return reasons


def scan(paths: list[Path]) -> list[str]:
    findings: list[str] = []
    for path in paths:
        text = read_text(path)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for reason in check_line(line):
                findings.append(f"{path}:{lineno}: {reason}")
    return findings


def main(argv: list[str]) -> int:
    paths = [Path(a) for a in argv[1:]] or tracked_files()
    findings = scan(paths)
    if not findings:
        print(f"隐私扫描通过：{len(paths)} 个文件，0 命中")
        return 0
    for item in findings:
        print(item)
    print(f"\n隐私扫描失败：{len(findings)} 处命中。请用占位符替换真实数据。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
