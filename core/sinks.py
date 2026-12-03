# -*- coding: utf-8 -*-
"""把转录"写进 Resolve"的通道抽象。

现在只有一种实现：官方 API（`MediaPoolItem.SetTranscription`）。
将来如果真要做"直接写工程数据库"（C 方案），在这里加一个 DatabaseSink，
daemon / voiceswap 同样一行都不用改。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import transcription as TR  # noqa: E402


class Sink:
    name = "base"
    label = "未命名"

    def available(self):
        return False

    def reason(self):
        return ""

    def apply(self, mp, tl, doc, fps, media=None, backup_key=None, log=print):
        raise NotImplementedError


class ApiSink(Sink):
    """官方 API：SetTranscription（素材项 + 时间线媒体项）。"""

    name = "api"
    label = "官方 API（SetTranscription）"

    def available(self):
        return True

    def apply(self, mp, tl, doc, fps, media=None, backup_key=None, log=print):
        return TR.inject_doc(mp, tl, doc, fps, backup_key=backup_key,
                             media=media, log=log)


class DatabaseSink(Sink):
    """占位：直接改 Project.db（C 方案）。

    格式已确认是 Resolve 私有二进制（BlobData 头 + zstd 段 + 长度前缀），
    没有规范；写错会损坏工程。所以这里刻意保持不可用 —— 只留位置。
    """

    name = "db"
    label = "工程数据库（未实现）"

    def available(self):
        return False

    def reason(self):
        return "私有二进制格式，未实现写入（见 docs/计划.md 的 C 方案）"

    def apply(self, mp, tl, doc, fps, media=None, backup_key=None, log=print):
        raise RuntimeError(self.reason())


_REGISTRY = {c.name: c for c in (ApiSink, DatabaseSink)}
DEFAULT = ApiSink.name


def get(name=None):
    cls = _REGISTRY.get((name or "").strip() or DEFAULT)
    if cls is None:
        raise ValueError("未知的写入通道：%r（可选：%s）"
                         % (name, ", ".join(_REGISTRY)))
    return cls()


def list_sinks():
    out = []
    for name, cls in _REGISTRY.items():
        s = cls()
        out.append((name, s.label, s.available(), s.reason()))
    return out
