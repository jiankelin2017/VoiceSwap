# -*- coding: utf-8 -*-
"""把转录"写进 Resolve"的通道抽象。

只有一种实现：官方 API（`MediaPoolItem.SetTranscription`）。

"直接改 Project.db"那条路（C 方案）已确认不可行：格式是 Resolve 私有二进制，
写坏 = 工程打不开。相关占位类和探针脚本已于 1.2.7 移除。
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

    def apply(self, mp, tl, doc, fps, media=None, backup_key=None, log=print,
              drop_frame=None):
        raise NotImplementedError


class ApiSink(Sink):
    """官方 API：SetTranscription（只写素材媒体项；时间线转录由片段生成，不能直接设）。"""

    name = "api"
    label = "官方 API（SetTranscription）"

    def available(self):
        return True

    def apply(self, mp, tl, doc, fps, media=None, backup_key=None, log=print,
              drop_frame=None):
        return TR.inject_doc(mp, tl, doc, fps, backup_key=backup_key,
                             media=media, log=log, drop_frame=drop_frame)


_REGISTRY = {c.name: c for c in (ApiSink,)}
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
