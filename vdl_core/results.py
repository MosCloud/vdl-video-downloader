"""按实际的单项结果统计，不依赖终端文案或页面退出码。"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import os


@dataclass(frozen=True)
class VideoOutcome:
    success: bool = False
    path: str | None = None
    scope: str = ""
    verification: str = ""


@dataclass
class VideoTotals:
    count: int = 0
    succeeded: int = 0
    size: int | None = 0
    folders: set[str] = field(default_factory=set)
    saved: Counter[str] = field(default_factory=Counter)
    checks: Counter[str] = field(default_factory=Counter)

    def add(self, video: VideoOutcome) -> None:
        self.count += 1
        self.succeeded += video.success
        if video.verification:
            self.checks[video.verification] += 1
        if video.path:
            self.saved[video.scope] += 1
            self.folders.add(os.path.dirname(os.path.abspath(video.path)))
            if self.size is not None:
                try:
                    self.size += os.path.getsize(video.path)
                except OSError:
                    # 文件被移走时，不能把大小未知算成零。
                    self.size = None
