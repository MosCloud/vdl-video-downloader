"""命令行地址还原和批量下载清单校验。"""

from pathlib import Path
import sys
from urllib.parse import urlsplit


_SHELL_ESCAPED_CHARS = set("?=&;|<>()[]{}!#$*'\"`~%,:")


def normalize_url(raw: str) -> str:
    """还原终端/复制粘贴带来的 shell 转义和引号。

    从终端粘贴 URL 时，不少终端（Ghostty、iTerm 的 bracketed paste 保护、
    zsh 的 url-quote-magic 等）会把 ``?`` ``=`` ``&`` 前面加上反斜杠，
    例如 ``...watch\\?id\\=xxx\\&page\\=1``。
    这些反斜杠是给 shell 看的，真正发出去的 URL 里不该有，否则站点直接 404。
    """
    s = raw.strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    if "\\" in s:
        out: list[str] = []
        i = 0
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s) and s[i + 1] in _SHELL_ESCAPED_CHARS:
                out.append(s[i + 1])
                i += 2
                continue
            out.append(ch)
            i += 1
        s = "".join(out)
    return s


def read_batch_file(path: str) -> list[tuple[int, str]]:
    """先验证整个清单，再返回原行号和待 CLI 还原转义的地址。"""
    try:
        data = getattr(sys.stdin, "buffer", sys.stdin).read() if path == "-" else Path(path).read_bytes()
    except (OSError, ValueError):
        raise ValueError("无法读取批量清单，请检查文件或标准输入。") from None

    entries = []
    for number, line in enumerate(data.splitlines(), 1):
        try:
            text = line.decode("utf-8") if isinstance(line, bytes) else line
        except UnicodeDecodeError:
            raise ValueError(f"批量清单第 {number} 行不是有效的 UTF-8 文本。") from None
        if number == 1:
            text = text.removeprefix("\ufeff")
        url = text.strip()
        if not url or url.startswith("#"):
            continue
        try:
            parsed = urlsplit(normalize_url(url))
            # urlsplit 延迟到访问 port 时才检查端口是否合法。
            _ = parsed.port
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or any(c.isspace() or ord(c) < 32 for c in url)):
                raise ValueError
        except ValueError:
            raise ValueError(f"批量清单第 {number} 行需要一个有效的 HTTP 或 HTTPS 地址。") from None
        entries.append((number, url))

    if not entries:
        raise ValueError("批量清单中没有可下载的地址。")
    return entries


def select_batch_lines(
    entries: list[tuple[int, str]], selection: int | tuple[int | range, ...],
) -> list[tuple[int, str]]:
    """按清单原行号选择，重叠时保留首次出现的顺序。"""
    if selection == ():
        return entries
    by_line = dict(entries)
    selected = {}
    items = (selection,) if isinstance(selection, int) else selection
    for item in items:
        # 逐行检查，超长范围遇到第一个缺行就停止。
        for number in item if isinstance(item, range) else (item,):
            if number not in by_line:
                raise ValueError(f"清单第 {number} 行没有可下载的地址。")
            selected[number] = by_line[number]
    return list(selected.items())
