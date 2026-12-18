# -*- coding: utf-8 -*-
"""素材 Start TC 非零的统一处理（离线自检）。

21.2.2 实测/文档：转录时间码是【素材源时间码】，从片段 Start TC 起算；
TimelineItem.GetSourceStartFrame() 仍是【文件 0 帧】基准。
  · build_doc(base_frame=Start TC 帧) 把 0 基 cue 写成 Start TC 基准
  · _chain_doc 对齐前把我们的 0 基时间平移到官方结构的基准
  · _srt_cues_from_doc 从 Start TC 基准的 doc 导出 0 基 SRT（伴随原视频）
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CORE = os.path.join(ROOT, "core")
if not os.path.isdir(CORE):
    for name in ("01_核心", "01_core"):
        p = os.path.join(ROOT, name)
        if os.path.isdir(p):
            CORE = p
            break
    else:
        CORE = os.path.realpath(os.path.join(ROOT, "c"))
sys.path.insert(0, CORE)

import transcription as TR  # noqa: E402
import daemon  # noqa: E402
daemon.log = lambda m: None


class FakeMedia:
    def __init__(self, tc="", tr=None, name="m.mp4"):
        self.tc = tc
        self.tr = tr
        self.name = name

    def GetClipProperty(self, key):
        if key == "Start TC":
            return self.tc
        return ""

    def GetName(self):
        return self.name

    def GetTranscription(self, nested=False):
        return self.tr or {}


def main():
    fails = []
    fps = 25.0
    m = FakeMedia("01:00:00:00")
    if TR.media_start_frame(m, fps) != 90000:
        fails.append("25fps Start TC 帧号应为 90000：%r" % TR.media_start_frame(m, fps))
    if TR.media_start_frame(m, 30.0) != 108000:
        fails.append("30fps Start TC 帧号应为 108000")
    if TR.media_start_frame(FakeMedia(""), fps) != 0:
        fails.append("空 Start TC 应回 0")
    if TR.media_start_frame(FakeMedia("bad"), fps) != 0:
        fails.append("非法 Start TC 应回 0")
    if TR.media_start_frame(None, fps) != 0:
        fails.append("media=None 应回 0")

    # build_doc：0 基 cue → Start TC 基准时间码
    doc = TR.build_doc([(0, 25, "测试")], fps, tokenize=False, base_frame=90000)
    seg = doc["segments"][0]
    if seg["start"] != "01:00:00:00" or seg["end"] != "01:00:01:00":
        fails.append("build_doc base_frame 输出不对：%r ~ %r" % (seg["start"], seg["end"]))
    if TR.validate(doc, fps):
        fails.append("Start TC 基准 doc 校验不过：%r" % (TR.validate(doc, fps),))

    # SRT 导出：Start TC 基准 doc → 0 基秒数
    cues = daemon._srt_cues_from_doc(doc, fps, 20, lambda t: t, base_frame=90000)
    if not cues or abs(cues[0][0]) > 0.11 or abs(cues[-1][1] - 1.0) > 0.11:
        fails.append("SRT 未减回 Start TC 基准：%r" % (cues[:2],))
    # doc 实际是 0 基时不能减出负数
    doc0 = TR.build_doc([(0, 25, "测试")], fps, tokenize=False)
    cues0 = daemon._srt_cues_from_doc(doc0, fps, 20, lambda t: t, base_frame=90000)
    if not cues0 or cues0[0][0] < -0.01 or abs(cues0[-1][1] - 1.0) > 0.11:
        fails.append("0 基 doc 被误减 Start TC：%r" % (cues0[:2],))

    # _chain_doc：官方结构在 Start TC 基准、我们识别在 0 基，对齐要成功
    official = {"language": "zh-CN", "segments": [
        {"start": "01:00:00:10", "end": "01:00:01:05", "text": "你好世界",
         "words": [{"start": "01:00:00:10", "end": "01:00:00:20", "text": "你好"},
                   {"start": "01:00:00:20", "end": "01:00:01:05", "text": "世界"}]},
        {"start": "01:00:01:05", "end": "01:00:02:00", "text": "第二段",
         "words": [{"start": "01:00:01:05", "end": "01:00:01:15", "text": "第二"},
                   {"start": "01:00:01:15", "end": "01:00:02:00", "text": "段"}]}]}
    blocks = [(0.4, 1.2, "你好世界"), (1.2, 2.0, "第二段")]
    words_abs = [("你好", 0.4, 0.7), ("世界", 0.7, 1.2),
                 ("第二", 1.2, 1.5), ("段", 1.5, 2.0)]
    mp = os.path.join(ROOT, "_tmp_start_tc_nonexistent.mp4")
    out, note = daemon._chain_doc(FakeMedia("01:00:00:00", official), blocks,
                                  fps, {"strip_punct": False},
                                  words_abs=words_abs, mpath=mp)
    if not out:
        fails.append("Start TC 非零时链式对齐失败：%s" % (note,))
    else:
        segs = out.get("segments") or []
        if [s.get("start") for s in segs] != ["01:00:00:10", "01:00:01:05"]:
            fails.append("对齐后官方段起止被改：%r" % ([s.get("start") for s in segs],))
        txt = "".join(s.get("text") or "" for s in segs)
        if "你好世界" not in txt or "第二段" not in txt:
            fails.append("对齐文字不对：%r" % (txt,))
        if TR.validate(out, fps):
            fails.append("对齐后结构校验不过：%r" % (TR.validate(out, fps),))
        srt = daemon._srt_cues_from_doc(out, fps, 20, lambda t: t, base_frame=90000)
        if not srt or min(c[0] for c in srt) < -0.01:
            fails.append("链式 SRT 出现负时间：%r" % (srt[:2],))

    if fails:
        print("!!! Start TC 自检 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS Start TC：基准解析 / build_doc 偏移 / 链式对齐 / SRT 还原")
    return 0


if __name__ == "__main__":
    sys.exit(main())
