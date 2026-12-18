# -*- coding: utf-8 -*-
"""VoiceSwap 核心自检（纯逻辑，不需要 Resolve）：
    ① transcription：SRT→帧、时间线→源时间映射、组段、结构校验、写入与备份
    ② resolve_io.media_file 的三条前提（单片段 / 从 0 帧 / 原速）
"""
import importlib.util
import io
import json
import os
import sys

def _core_dir(root):
    """核心目录：仓库布局是 core；开发布局下目录叫 01_核心（c 是 junction）。

    写死目录名的话，仓库里的测试在仓库布局下 import 不到模块。
    """
    for name in ("core", "01_核心", "01_core"):
        p = os.path.join(root, name)
        if os.path.isdir(p):
            return p
    link = os.path.join(root, "c")
    if os.path.isdir(link):
        return os.path.realpath(link)
    return os.path.join(root, "core")


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = _core_dir(ROOT)
sys.path.insert(0, CORE)

import transcription as TR  # noqa: E402
import resolve_io as RIO  # noqa: E402

SRT = """1
00:00:01,000 --> 00:00:02,000
你看看

2
00:00:02,040 --> 00:00:03,000
全部不渗出水啊

3
00:00:06,000 --> 00:00:07,000
然后我给你拿出来
"""


class Item:
    def __init__(self, rec0, rec1, src0, speed=100.0, path=None):
        self.rec0, self.rec1, self.src0 = rec0, rec1, src0
        self.speed, self.path = speed, path

    def GetStart(self):
        return self.rec0

    def GetEnd(self):
        return self.rec1

    def GetSourceStartFrame(self):
        return self.src0

    def GetSpeed(self):
        return self.speed

    def GetName(self):
        return os.path.basename(self.path or "clip")

    def GetMediaPoolItem(self):
        return type("M", (), {
            "GetName": lambda s: "m.mp4",
            "GetClipProperty": lambda s, k: self.path,
            "GetTranscription": lambda s, n=False: {},
        })()


class TL:
    def __init__(self, items, fps=30.0):
        self.items, self.fps = items, fps

    def GetTrackCount(self, kind):
        return 1 if kind == "video" else 0

    def GetItemListInTrack(self, kind, idx):
        return list(self.items)

    def GetSetting(self, key):
        return str(self.fps)


class Media:
    def __init__(self, name="m.mp4", old=None):
        self.name, self.old, self.doc = name, old, None

    def GetName(self):
        return self.name

    def GetTranscription(self, nested=False):
        return self.old or {}

    def SetTranscription(self, doc):
        self.doc = doc
        return True


class MediaTL(TL):
    def __init__(self, items, tli=None, fps=30.0):
        super().__init__(items, fps)
        self.tli = tli

    def GetMediaPoolItem(self):
        return self.tli


def main():
    fails = []
    tmp = os.path.join(ROOT, "_tmp_core.srt")
    io.open(tmp, "w", encoding="utf-8").write(SRT)
    try:
        fps = 30.0
        cues = TR.parse_srt(tmp, fps)
        if len(cues) != 3 or cues[0][:2] != (30, 60):
            fails.append("SRT 解析：%r" % (cues,))

        # 映射：单片段 src0=0
        tl = TL([Item(0, 3000, 0)])
        mapped, skipped = TR.map_to_source(cues, TR.timeline_clips(tl))
        if skipped or mapped[0][:2] != (30, 60):
            fails.append("映射 1：%r / 跳过 %d" % (mapped[:1], skipped))

        # 映射：src0=195
        tl2 = TL([Item(0, 3000, 195)])
        m2, _ = TR.map_to_source(cues, TR.timeline_clips(tl2))
        if m2[0][:2] != (225, 255):
            fails.append("映射 2：%r" % (m2[:1],))

        # 组段 + 校验
        doc = TR.build_doc(mapped, fps)
        if len(doc["segments"]) != 2:
            fails.append("组段：期望 2 段，实际 %d" % len(doc["segments"]))
        issues = TR.validate(doc, fps)
        if issues:
            fails.append("validate：%r" % (issues[:3],))

        # 写入 + 备份
        tli = Media("UITest")
        media = Media(old={"segments": [{"text": "旧的"}]})
        class It(Item):
            def GetMediaPoolItem(self):
                return media
        tl3 = MediaTL([It(0, 3000, 0)], tli=tli)
        res = TR.inject(None, tl3, tmp, log=lambda *_: None)
        if not res.get("ok"):
            fails.append("inject：%r" % (res.get("err"),))
        if not media.doc:
            fails.append("注入没有写到素材媒体项")
        # ★ 21.2.2：时间线转录由时间线片段的转录生成，不能直接设；
        #   时间线媒体项上的 SetTranscription 不再调用。
        if tli.doc:
            fails.append("不该再写时间线媒体项")
        if not res.get("backup") or not os.path.exists(res["backup"]):
            fails.append("旧转录没备份")
        else:
            os.remove(res["backup"])

        # ★ 备份只写一次：bak 已存在时不许被我们下一轮的输出覆盖。
        #   某个素材的官方原文就是这么丢的 —— 第二次运行时「备份」到的是
        #   我们上一轮写进去的文字。
        bak = tmp + ".transcription.bak.json"
        sentinel = '{"segments":[{"text":"官方原文"}]}'
        io.open(bak, "w", encoding="utf-8").write(sentinel)
        media2 = Media(old={"segments": [{"text": "我们的上一轮输出"}]})

        class It3(Item):
            def GetMediaPoolItem(self):
                return media2
        r3 = TR.inject(None, MediaTL([It3(0, 3000, 0)], tli=Media("T3")),
                       tmp, log=lambda *_: None)
        kept = io.open(bak, encoding="utf-8").read()
        if kept != sentinel:
            fails.append("已有备份被覆盖：%r" % (kept[:40],))
        if not r3.get("backup_kept"):
            fails.append("没标出「备份已存在」：%r" % (r3.get("backup_kept"),))
        os.remove(bak)

        # 没有 SetTranscription 的老版本 → 明确报错
        class OldMedia(Media):
            SetTranscription = None
        old = OldMedia()
        class It2(Item):
            def GetMediaPoolItem(self):
                return old
        r2 = TR.inject(None, MediaTL([It2(0, 3000, 0)]), tmp, log=lambda *_: None)
        if r2.get("ok") or "SetTranscription" not in (r2.get("err") or ""):
            fails.append("缺接口未报错：%r" % (r2,))

        # ★ 21.2.2 契约：省略词时间/段起止时词带时间 → 合法；重叠/缺时间非法
        d_omit = {"language": "zh-CN", "segments": [
            {"start": "00:00:01:00", "end": "00:00:02:00", "text": "甲乙",
             "words": [{"text": "甲"}, {"text": "乙"}]}]}
        if TR.validate(d_omit, fps):
            fails.append("省略词时间应通过 validate：%r" % (TR.validate(d_omit, fps),))
        d_seg_omit = {"segments": [{"text": "甲乙", "words": [
            {"start": "00:00:01:00", "end": "00:00:01:15", "text": "甲"},
            {"start": "00:00:01:15", "end": "00:00:02:00", "text": "乙"}]}]}
        if TR.validate(d_seg_omit, fps):
            fails.append("段起止可由首末词提供：%r" % (TR.validate(d_seg_omit, fps),))
        d_bad = {"segments": [{"text": "甲", "words": [{"text": "甲"}]}]}
        if not TR.validate(d_bad, fps):
            fails.append("段和词都没时间码应被拒")
        d_over = {"segments": [
            {"start": "00:00:01:00", "end": "00:00:03:00", "text": "甲",
             "words": [{"start": "00:00:01:00", "end": "00:00:03:00", "text": "甲"}]},
            {"start": "00:00:02:00", "end": "00:00:04:00", "text": "乙",
             "words": [{"start": "00:00:02:00", "end": "00:00:04:00", "text": "乙"}]}]}
        if not any("重叠" in x for x in TR.validate(d_over, fps)):
            fails.append("段重叠应被拒：%r" % (TR.validate(d_over, fps),))
        d_badtc = {"segments": [{"start": "bad", "end": "00:00:02:00",
                                 "text": "甲", "words": [{"text": "甲"}]}]}
        if not any("非法" in x for x in TR.validate(d_badtc, fps)):
            fails.append("非法时间码应被拒：%r" % (TR.validate(d_badtc, fps),))

        # ★ 降级写入：严格形状被拒 → 省略词时间再试一次（21.2.2 允许）
        class PickyMedia(Media):
            def __init__(self):
                super().__init__()
                self.calls = []
            def SetTranscription(self, doc):
                self.calls.append(doc)
                ws = [w for s in doc["segments"] for w in s["words"]]
                if any(("start" in w or "end" in w) for w in ws):
                    return False
                self.doc = doc
                return True
        pm = PickyMedia()
        class It4(Item):
            def GetMediaPoolItem(self):
                return pm
        r4 = TR.inject(None, MediaTL([It4(0, 3000, 0)]), tmp, log=lambda *_: None)
        if not r4.get("ok") or r4.get("fallback") != "omit_word_times":
            fails.append("省略词时间降级写入未生效：%r" % (r4,))
        if len(pm.calls) != 2:
            fails.append("降级写入应重试一次（实际调用 %d 次）" % len(pm.calls))
        elif not all(("start" not in w and "end" not in w)
                     for s in pm.doc["segments"] for w in s["words"]):
            fails.append("降级 doc 仍带词时间")
        elif "".join(w["text"] for s in pm.doc["segments"] for w in s["words"]) != \
                "".join(w["text"] for s in pm.calls[0]["segments"] for w in s["words"]):
            fails.append("降级 doc 改动文字了")

        # resolve_io.media_file 的三条前提
        # 用测试自己写的临时文件当素材路径：media_file 只看文件在不在，
        # 不看扩展名。原来用 core\paths.json，安装器才生成，仓库里根本没有。
        real = tmp
        p, why = RIO.media_file(TL([Item(0, 3000, 0, path=real)]))
        if not p:
            fails.append("media_file 单片段应通过：%s" % why)
        p, why = RIO.media_file(TL([Item(0, 100, 0, path=real), Item(200, 300, 0, path=real)]))
        if p or "2 个" not in (why or ""):
            fails.append("media_file 多片段应拒绝：%r" % (why,))
        p, why = RIO.media_file(TL([Item(0, 3000, 195, path=real)]))
        if p or "195" not in (why or ""):
            fails.append("media_file src0≠0 应拒绝：%r" % (why,))
        p, why = RIO.media_file(TL([Item(0, 3000, 0, speed=50.0, path=real)]))
        if p or "变速" not in (why or ""):
            fails.append("media_file 变速应拒绝：%r" % (why,))

        # 分词：中文按词（jieba）、ASCII 连续算一个；时间严格递增、收尾对齐
        # ★ 真词切分要 jieba。装好的机器一定有（安装器把 jieba 一起装上，
        #   装完的导入校验里也会查它）；开发机没装 jieba 时退到"用户词典
        #   最长匹配"，这条精确断言跳过 —— 但下面"词典词整体保留"必须过：
        #   退路也不能把专有名词切碎。
        TR.split_tokens("测试")          # 触发一次 jieba 加载
        if TR._JIEBA["mod"] is not None:
            toks = TR.split_tokens("S19赛季开始了")
            if toks != ["S19", "赛季", "开始", "了"]:
                fails.append("分词：%r" % (toks,))
        else:
            print("  · 本机没装 jieba：跳过真词切分断言"
                  "（安装器会装，装完的导入校验里会查）")
        toks2 = TR.split_tokens("好，走吧。")
        if toks2 != ["好，", "走", "吧。"]:
            fails.append("标点应粘在前一个词上：%r" % (toks2,))
        # 用户词典里的专有名词不能被切碎，否则 Resolve 里搜不到
        toks3 = TR.split_tokens("金铲铲")
        if toks3 != ["金铲铲"]:
            fails.append("用户词典词应整体保留：%r" % (toks3,))
        doc2 = TR.build_doc([(0, 30, "今天晚上吃饭")], fps, tokenize=True)
        ws = doc2["segments"][0]["words"]
        if len(ws) < 2:
            fails.append("多词文本应切成多个词：%r" % ([w["text"] for w in ws],))
        if TR.tc_to_frame(ws[-1]["end"], fps) != 30:
            fails.append("末词结束应=30 帧")
        for i in range(len(ws) - 1):
            if not (TR.tc_to_frame(ws[i]["end"], fps)
                    <= TR.tc_to_frame(ws[i + 1]["start"], fps)):
                fails.append("词之间重叠/倒挂")
                break
        doc3 = TR.build_doc([(0, 30, "金铲铲")], fps, tokenize=False)
        if len(doc3["segments"][0]["words"]) != 1:
            fails.append("tokenize=False 应只有一个词")
        if fails:
            print("!!! VoiceSwap 核心 %d 处不符合预期 !!!" % len(fails))
            for f in fails:
                print("  - " + f)
            return 1
        print("PASS VoiceSwap 核心：映射 / 组段 / 校验 / 写入备份 / 缺接口 / 素材前提")
        return 0
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
