# -*- coding: utf-8 -*-
"""重计时：把【源时间】的字幕重新映射到【剪完之后】的时间线时间。

为什么需要
----------
识别是在原始素材上做的，SRT 里是**源时间**。用户在 Resolve 的「文本」面板里
删句之后，时间线被剪成多段、出现空隙、后半段整体前移 —— 源时间就对不上了。
这个模块按当前时间线的片段表 (rec0, rec1, src0, speed) 把每条字幕映射回
record 时间：

    rec = rec0 + (src - src0) / speed

一条字幕如果被剪成两半：
    · 记录用**最长的那一段**（其余丢弃）—— 一句话被切断后重复显示更糟；
    · 同时把这一段对应的**源时间**也返回，用来重建转录。
完全落在被删区域里的字幕直接丢弃。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import tctime as _TC  # noqa: E402
import transcription as TR  # noqa: E402


def _clip_src_range(c):
    """片段覆盖的源帧区间 [src0, src1)。"""
    span = int(round((c["rec1"] - c["rec0"]) * c["speed"]))
    return c["src0"], c["src0"] + span


def retime_cues(cues, clips, fps):
    """源时间字幕 → (记录用 cues, 重建转录用的源 cues, 统计)。

    cues: [(源起, 源止, 文本)]
    返回: (record, source_kept, stats)
          record      = [(rec起, rec止, 文本)]
          source_kept = [(源起, 源止, 文本)]
          stats       = {dropped, split, kept}
    """
    record, src_kept = [], []
    dropped = split = 0
    for s0, e0, text in cues:
        pieces = []
        for c in clips:
            cs, ce = _clip_src_range(c)
            a, b = max(s0, cs), min(e0, ce)
            if b <= a:
                continue
            r0 = c["rec0"] + int(round((a - cs) / c["speed"]))
            r1 = c["rec0"] + int(round((b - cs) / c["speed"]))
            if r1 <= r0:
                r1 = r0 + 1
            pieces.append((r0, r1, a, b))
        if not pieces:
            dropped += 1
            continue
        if len(pieces) > 1:
            split += 1
            # 取时间线上最长的一段；它对应的源段才是"留下来的话"
            pieces.sort(key=lambda p: (p[1] - p[0]), reverse=True)
        r0, r1, a, b = pieces[0]
        record.append((max(0, r0), max(1, r1), text))
        src_kept.append((a, b, text))

    # 按时间排序 + 去重叠（同一时刻只留一条）
    record.sort(key=lambda x: x[0])
    fixed = []
    prev_end = -1
    for s, e, t in record:
        if s < prev_end:
            s = prev_end
        if e <= s:
            e = s + 1
        fixed.append((s, e, t))
        prev_end = e
    return fixed, src_kept, {"dropped": dropped, "split": split, "kept": len(fixed)}


def _ts(frame, fps):
    total_ms = int(round(
        max(0.0, _TC.frame_to_seconds(max(0, int(frame)), fps)) * 1000.0))
    h, rem = divmod(total_ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def write_srt(cues, path, fps):
    """帧时间的 cue 列表 → SRT 文件（原子写）。"""
    import io

    lines = []
    for i, (s, e, t) in enumerate(cues, 1):
        lines.append("%d\n%s --> %s\n%s\n" % (i, _ts(s, fps), _ts(e, fps), t))
    tmp = "%s.%d.tmp" % (path, os.getpid())
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    os.replace(tmp, path)
    return len(cues)


def build_doc(src_cues, fps, **kw):
    """源时间 cue → 转录 doc（复用 transcription 的组段规则）。"""
    return TR.build_doc(src_cues, fps, **kw)
