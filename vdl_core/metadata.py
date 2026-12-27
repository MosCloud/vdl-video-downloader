from __future__ import annotations

from email.message import Message
from html import unescape
from html.parser import HTMLParser
import json
import os
import re
import urllib.parse


_MEDIA_EXTENSIONS = frozenset(("mp4", "m4v", "mkv", "webm", "flv", "ts", "mov", "m4a", "aac", "mp3", "avi"))


def guess_ext_from_url(url: str, default: str = "mp4") -> str:
    path = urllib.parse.urlparse(url).path
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if ext in _MEDIA_EXTENSIONS:
        return ext
    return default


_GENERIC_MEDIA_NAMES = frozenset((
    "index", "playlist", "master", "manifest", "video", "watch", "default",
    "player", "play", "download", "stream", "media", "untitled", "404",
    "just a moment...", "attention required", "播放器", "视频播放", "播放页",
))

_GENERIC_TITLES = frozenset(title.casefold() for title in (
    "在线播放", "在线观看", "视频", "视频详情", "播放", "视频播放器", "正在播放",
))

_DETAIL_UI_TITLES = frozenset(title.casefold() for title in (
    "视频信息", "此视频留言", "视频评论", "评论", "留言",
    "link", "embed", "social", "share", "chapters", "comment", "comments",
))

_DETAIL_REGION_RE = re.compile(r"(?:^|[\s_-])video[-_]?details?(?:$|[\s_-])", re.I)
_NON_BODY_REGION_RE = re.compile(
    r"(?:^|[\s_-])(?:related|recommend(?:ed)?|sidebar|footer|comments?)(?:$|[\s_-])", re.I
)


def media_filename_stem(value: object) -> str | None:
    if not isinstance(value, str) or "\ufffd" in value:
        return None
    value = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", value)
    value = " ".join(value.split()).strip(" .")
    stem, ext = os.path.splitext(value)
    if ext[1:].lower() in _MEDIA_EXTENSIONS | {"m3u8", "mpd"}:
        value = stem
    value = re.sub(r'[\\/:*?"<>|]', "_", value).strip(" .")
    if (not value or value.casefold() in _GENERIC_MEDIA_NAMES
            or not any(char.isalnum() for char in value)):
        return None
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", value.split(".")[0], re.I):
        value = "_" + value
    # Leave room for a collision suffix, extension and the .parts directory.
    return value.encode("utf-8", "replace")[:200].decode("utf-8", "ignore").rstrip(" .") or None


def video_objects(text: str):
    """只跟随描述正文的关系，避免把作者、站点或推荐列表当成视频。"""
    try:
        pending = [json.loads(text)]
    except (ValueError, RecursionError):
        return
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            types = node.get("@type")
            if not isinstance(types, list):
                types = [types]
            if any(isinstance(t, str) and t.rsplit("/", 1)[-1] == "VideoObject" for t in types):
                yield node
            pending.extend(node[key] for key in ("@graph", "mainEntity", "video") if key in node)


def _video_names(text: str) -> list[str]:
    return [unescape(name) for node in video_objects(text)
            if isinstance(name := node.get("name") or node.get("headline"), str)]


class _PageTitle(HTMLParser):
    def __init__(self):
        super().__init__()
        self.metadata: dict[str, list[str]] = {}
        self.skip = None
        self.capture = None
        self.nested = 0
        self.text: list[str] = []
        self.region_stack: list[tuple[str, bool]] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        labels = f"{values.get('class') or ''} {values.get('id') or ''}".lower()
        is_void = tag in {
            "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
            "meta", "param", "source", "track", "wbr",
        }
        if not is_void:
            in_details_region = (not self.skip
                                 and bool(_DETAIL_REGION_RE.search(labels))
                                 and not _NON_BODY_REGION_RE.search(labels))
            self.region_stack.append((tag, in_details_region))
        if self.skip:
            return
        if tag in ("aside", "nav", "svg", "style", "template", "footer"):
            self.skip = tag
        elif tag == "script":
            script_type = (values.get("type") or "").lower().split(";")[0].strip()
            if not self.capture and script_type == "application/ld+json":
                self.capture = (tag, "json")
            else:
                self.skip = tag
        elif self.capture:
            if tag == self.capture[0]:
                self.nested += 1
            elif tag == "br":
                self.text.append(" ")
        elif tag == "meta":
            name = (values.get("property") or values.get("name") or "").lower()
            if name in ("og:title", "twitter:title", "og:site_name", "application-name") and values.get("content"):
                self.metadata.setdefault(name, []).append(values["content"])
        elif tag in ("title", "h1", "h2", "h3", "h4", "h5", "h6", "div", "p", "span"):
            label_tokens = labels.split()
            in_details = any(flag for _, flag in self.region_stack)
            details_heading = in_details and tag in ("h1", "h2", "h3", "h4", "h5", "h6")
            if (values.get("itemprop") == "headline"
                    or {"video-title", "entry-title", "post-title", "video_title"}.intersection(label_tokens)
                    or details_heading):
                self.capture = (tag, "details" if details_heading else "heading")
            elif tag in ("h1", "title"):
                self.capture = (tag, tag)

    def handle_data(self, data):
        if self.capture and not self.skip:
            self.text.append(data)

    def handle_endtag(self, tag):
        for index in range(len(self.region_stack) - 1, -1, -1):
            if self.region_stack[index][0] == tag:
                del self.region_stack[index:]
                break
        if self.skip:
            if tag == self.skip:
                self.skip = None
        elif self.capture and self.capture[0] == tag:
            if self.nested:
                self.nested -= 1
                return
            source = self.capture[1]
            value = "".join(self.text)
            self.metadata.setdefault(source, []).extend(_video_names(value) if source == "json" else [value])
            self.capture = None
            self.text.clear()


def video_title(raw: str, sites: set[str] | None = None) -> str | None:
    value = " ".join(raw.split())
    if re.search(r"https?://|[?&][^\s=]+=|\b(?:token|signature|sig)=", value, re.I):
        return None
    for site in sites or ():
        if value.casefold() == site:
            return None
        value = re.sub(r"\s*[-–—|_·]\s*" + re.escape(site) + "$", "", value, flags=re.I)
    if value.casefold() in _GENERIC_TITLES:
        return None
    return media_filename_stem(value)


def playback_page_title(html: str) -> str | None:
    parser = _PageTitle()
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):
        return None
    sites = {" ".join(value.split()).casefold() for key in ("og:site_name", "application-name")
             for value in parser.metadata.get(key, []) if value.strip()}
    for key in ("details", "heading", "json", "h1", "og:title", "twitter:title", "title"):
        names = set()
        for value in parser.metadata.get(key, []):
            stem = video_title(value, sites)
            if not stem:
                continue
            if key == "details" and " ".join(value.split()).casefold() in _DETAIL_UI_TITLES:
                continue
            names.add(stem)
        if len(names) == 1:
            return names.pop()
    return None


def disposition_filename_stem(header: str | None) -> str | None:
    if not header:
        return None
    message = Message()
    message["Content-Disposition"] = header
    plain = None
    for key, value in message.get_params(header="Content-Disposition", failobj=[]):
        if key != "filename":
            continue
        extended = isinstance(value, tuple)
        if extended:
            charset, _, data = value
            try:
                value = data.encode("latin-1").decode(charset or "utf-8")
            except (UnicodeError, LookupError):
                continue
        basename = re.split(r"[/\\]", value.strip())[-1]
        name = media_filename_stem(basename)
        if name:
            if extended:
                return name
            plain = plain or name
    return plain
