from __future__ import annotations

import base64
from dataclasses import dataclass
from html.parser import HTMLParser
import json
import re
import urllib.parse


def _balanced_json(text: str, start: int) -> str | None:
    """从 start（指向 '{'）开始，返回配平的 JSON 文本（跳过字符串内的括号）。"""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


_STREAM_RE = re.compile(
    r"""(?:https?://|(?<=["'])(?:/|\.\.?/))[^\s"'<>]{1,400}?\.(?:m3u8|mp4|flv|webm|m4v|mpd|mkv)"""
    r"""(?:\?[^\s"'<>]*)?(?=["'\s<>),;]|$)""",
    re.IGNORECASE,
)
_MEDIA_URL_PATH_RE = re.compile(r"\.(?:m3u8|mp4|flv|webm|m4v|mpd|mkv)$", re.I)
_PREVIEW_MEDIA_RE = re.compile(r"(?:^|/)(?:[^/]*_)?preview\.(?:mp4|m3u8|flv|webm|m4v|mpd|mkv)$", re.I)
_AD_PATH_RE = re.compile(r"/(?:ads?|advertisements?)(?:/|\.(?:mp4|m3u8|webm|mpd)$)", re.I)


def _media_url_path(url: str) -> str | None:
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        return None
    return path if _MEDIA_URL_PATH_RE.search(path) else None


def _is_preview_media(url: str) -> bool:
    """相关推荐卡片的悬停预览片段/缩略图目录不是正文媒体。"""
    try:
        path = urllib.parse.urlsplit(url).path.lower()
    except ValueError:
        return False
    return "/videos_screenshots/" in path or bool(_PREVIEW_MEDIA_RE.search(path))


def _clean_stream_url(value: str) -> str | None:
    v = value.strip()
    if not v:
        return None
    if v.startswith("//"):
        v = "https:" + v
    if v.lower().startswith(("http://", "https://")):
        return v if _media_url_path(v) else None
    # macCMS encrypt=1：URL 常被 base64 包裹
    try:
        raw = base64.b64decode(v + "=" * (-len(v) % 4), validate=False)
        s = raw.decode("utf-8", "ignore").strip().strip("\x00")
        if s.lower().startswith(("http://", "https://")):
            return s
    except Exception:
        pass
    return None


@dataclass(frozen=True)
class VideoCandidate:
    """一项正文视频。同一播放器的多个 source 按声明顺序尝试。"""
    urls: tuple[str, ...]

    @property
    def url(self) -> str:
        return self.urls[0]


def _script_streams(script: str):
    # macCMS 的 url_next / url_pre 属于其他页面，不参与本页编号。
    script = script.replace(r"\/", "/")
    offset = 0
    for match in re.finditer(r"player_\w*\s*=\s*\{", script):
        start = match.end() - 1
        blob = _balanced_json(script, start)
        if not blob:
            continue
        try:
            config = json.loads(blob)
        except (ValueError, RecursionError):
            continue
        yield from ((m.group(0), False) for m in _STREAM_RE.finditer(script, offset, start))
        offset = start + len(blob)
        pending = [(config, False)]
        while pending:
            value, blocked = pending.pop()
            if isinstance(value, dict):
                pending.extend((v, blocked or k in ("preview", "ad", "ads", "poster"))
                               for k, v in reversed(value.items()) if k not in ("url_next", "url_pre"))
            elif isinstance(value, list):
                pending.extend((v, blocked) for v in reversed(value))
            elif isinstance(value, str):
                if url := _clean_stream_url(value):
                    yield url, blocked
                elif _media_url_path(value):
                    yield value, blocked
    yield from ((m.group(0), False) for m in _STREAM_RE.finditer(script, offset))


_NON_BODY = re.compile(r"(?:^|[\s_-])(?:ads?|advertisement|preview|related|recommend(?:ed)?)(?:$|[\s_-])", re.I)
_VOID_TAGS = {"area", "base", "br", "col", "embed", "frame", "hr", "img", "input", "link",
              "meta", "param", "source", "track", "wbr"}


class _PageVideos(HTMLParser):
    def __init__(self, page_url: str, rendered: bool):
        super().__init__()
        self.base = page_url
        self.rendered = rendered
        self.groups: list[list[str]] = []
        self.excluded: set[str] = set()
        self.stack: list[tuple[str, bool, list[str] | None]] = []

    def add(self, raw: str, blocked: bool, group=None, *, frame=False):
        if not raw or not raw.strip():
            return
        try:
            url = urllib.parse.urljoin(self.base, raw.strip())
            if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
                return
        except ValueError:
            return
        if blocked:
            self.excluded.add(url)
        elif (frame or _media_url_path(url)) and not _AD_PATH_RE.search(urllib.parse.urlsplit(url).path):
            if group is None:
                self.groups.append([url])
            else:
                group.append(url)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        _, blocked, group = self.stack[-1] if self.stack else ("", False, None)
        labels = f"{values.get('class') or ''} {values.get('id') or ''}"
        blocked = blocked or tag in ("aside", "audio", "picture", "template") or bool(_NON_BODY.search(labels))
        self.add(values.get("data-preview"), True)
        if tag == "video":
            group = []
            self.groups.append(group)
        if tag in ("video", "source"):
            self.add(values.get("src") or values.get("data-src"), blocked, group)
        elif tag in ("iframe", "frame", "embed") and (blocked or not self.rendered):
            self.add(values.get("src"), blocked, frame=True)
        elif blocked or not self.rendered:
            if tag == "meta" and (values.get("property") or "").lower() in (
                "og:video", "og:video:url", "og:video:secure_url",
            ):
                self.add(values.get("content"), blocked)
            self.add(values.get("data-video") or values.get("data-src") or values.get("data-url"), blocked)
            if tag == "a":
                self.add(values.get("href"), blocked)
        if tag not in _VOID_TAGS:
            self.stack.append((tag, blocked, group))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        tag, blocked, _ = self.stack[-1] if self.stack else ("", False, None)
        if tag != "style" and (not self.rendered or blocked or tag == "script"):
            for url, excluded in _script_streams(data):
                if blocked or excluded or not self.rendered:
                    self.add(url, blocked or excluded)


def extract_video_candidates(html: str, page_url: str, *,
                             observed: list[str] | None = None) -> tuple[VideoCandidate, ...]:
    """浏览器按渲染后的节点分组，再补充由播放请求捕获的地址。"""
    parser = _PageVideos(page_url, observed is not None)
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):
        pass
    for url in observed or ():
        parser.add(url, False)
    # 脚本或元数据可能提前列出同一 video 的多个来源，合并到最早的编号。
    owner: dict[str, int] = {}
    groups: dict[int, dict[str, None]] = {}
    for index, group in enumerate(parser.groups):
        urls = [url for url in group if url not in parser.excluded
                and not _is_ad_host(url) and not _is_preview_media(url)]
        if not urls:
            continue
        matches = sorted({owner[url] for url in urls if url in owner})
        first = matches[0] if matches else index
        sources = groups.setdefault(first, {})
        if len(sources) < 2:  # 先遇到单独链接时，以 video 的 source 顺序为准。
            groups[first] = sources = dict.fromkeys(urls)
        else:
            sources.update(dict.fromkeys(urls))
        owner.update(dict.fromkeys(urls, first))
        for other in matches[1:]:
            merged = groups.pop(other)
            sources.update(merged)
            owner.update(dict.fromkeys(merged, first))
    return tuple(VideoCandidate(tuple(sources)) for sources in groups.values())


def extract_stream_urls(html: str, page_url: str) -> list[str]:
    """保留原有扁平接口，每项返回首选地址。"""
    return [video.url for video in extract_video_candidates(html, page_url)]


_MEDIA_PATH_RE = re.compile(
    r"\.(mp4|m3u8|flv|webm|mkv|m4s|mpd|ts)$", re.I
)


def _looks_like_media_url(url: str) -> bool:
    """按路径后缀粗判是不是媒体地址（不看域名，只看扩展名）。"""
    try:
        path = urllib.parse.urlparse(url).path
    except ValueError:
        return False
    return bool(_MEDIA_PATH_RE.search(path))


_AD_HOST_HINTS = (
    "kwai.net",
    "rmhfrtnd.com",
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "adnxs.com",
    "adsystem.com",
    "criteo.",
    "taboola.com",
    "outbrain.com",
    "adservice.google",
    "go.mob",
    "app-adforce.jp",
)


def _is_ad_host(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host.startswith(("ads.", "ad.")) or any(h in host for h in _AD_HOST_HINTS)
