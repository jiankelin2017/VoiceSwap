# -*- coding: utf-8 -*-
"""时间码 / 帧率 / DF / 撇号分词兼容回归（离线自检）。

覆盖：
  1. tctime：25/29.97/59.94/23.976 的 NDF/DF 换算与往返
  2. transcription：build_doc / validate / media_start_frame / format_doc_tc
  3. chain_align：DF 官方结构对齐 + 英文撇号不被拆词/拆句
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

import chain_align as CA  # noqa: E402
import tctime as TC  # noqa: E402
import transcription as TR  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  " + str(detail)))
    if not cond:
        fails.append(name)


class FakeMedia(object):
    def __init__(self, start_tc):
        self.start_tc = start_tc

    def GetClipProperty(self, key):
        if key == "Start TC":
            return self.start_tc
        return ""


def main():
    print("[1] tctime 基础换算")
    for fps, expect in ((25, "00:01:12:00"), (30, "00:01:00:00"),
                        (29.97, "00:01:00:00"), (23.976, "00:01:15:00")):
        tc = TC.frame_to_tc(1800, fps)
        check("%.3f NDF 第 1800 帧=%s" % (fps, expect), tc == expect, tc)
        check("%.3f NDF 往返" % fps, TC.tc_to_frame(tc, fps) == 1800,
              TC.tc_to_frame(tc, fps))
    check("23.976 真实秒（24 帧=1.001s）",
          abs(TC.frame_to_seconds(24, 23.976) - 1.001) < 1e-6,
          TC.frame_to_seconds(24, 23.976))
    check("23.976 秒→帧往返", TC.seconds_to_frame(1.001, 23.976) == 24,
          TC.seconds_to_frame(1.001, 23.976))

    print("[2] 29.97 / 59.94 Drop-Frame")
    cases = [
        (0, "00:00:00;00"),
        (1799, "00:00:59;29"),
        (1800, "00:01:00;02"),
        (17981, "00:09:59;29"),
        (17982, "00:10:00;00"),
        (107892, "01:00:00;00"),
    ]
    for n, expect in cases:
        tc = TC.frame_to_tc(n, 29.97, drop_frame=True)
        check("29.97 DF %d → %s" % (n, expect), tc == expect, tc)
        check("29.97 DF 往返 %s" % expect,
              TC.tc_to_frame(tc, 29.97, drop_frame=True) == n,
              TC.tc_to_frame(tc, 29.97, drop_frame=True))
    check("DF 非法时间码 00:01:00;00 被拒",
          TC.tc_to_frame("00:01:00;00", 29.97, drop_frame=True) is None,
          TC.tc_to_frame("00:01:00;00", 29.97, drop_frame=True))
    check("冒号字符串不按 DF 解析",
          TC.tc_to_frame("00:01:00:00", 29.97) == 1800,
          TC.tc_to_frame("00:01:00:00", 29.97))
    for n in (0, 3599, 3600, 35963, 35964, 71928):
        tc = TC.frame_to_tc(n, 59.94, drop_frame=True)
        back = TC.tc_to_frame(tc, 59.94, drop_frame=True)
        check("59.94 DF 往返 %d → %s" % (n, tc), back == n and ";" in tc, (tc, back))
    check("59.94 DF 1 分钟=00:01:00;04",
          TC.frame_to_tc(3600, 59.94, drop_frame=True) == "00:01:00;04",
          TC.frame_to_tc(3600, 59.94, drop_frame=True))

    print("[3] transcription：build_doc / validate / format_doc_tc / Start TC")
    doc = TR.build_doc([(0, 30, "甲")], 29.97, tokenize=False, drop_frame=True)
    seg = doc["segments"][0]
    check("build_doc DF 起点 00:00:00;00", seg["start"] == "00:00:00;00", seg["start"])
    check("build_doc DF 终点 00:00:01;00", seg["end"] == "00:00:01;00", seg["end"])
    check("validate DF 通过", TR.validate(doc, 29.97, drop_frame=True) == [],
          TR.validate(doc, 29.97, drop_frame=True))
    doc_ndf = TR.build_doc([(0, 1800, "甲")], 29.97, tokenize=False)
    check("NDF build_doc 1 分钟=00:01:00:00",
          doc_ndf["segments"][0]["end"] == "00:01:00:00",
          doc_ndf["segments"][0]["end"])
    conv = TR.format_doc_tc(doc_ndf, 29.97, True)
    check("NDF→DF 转换后终点=00:01:00;02",
          conv["segments"][0]["end"] == "00:01:00;02",
          conv["segments"][0]["end"])
    check("NDF→DF 转换后帧号不变",
          TR.tc_to_frame(conv["segments"][0]["end"], 29.97, drop_frame=True) == 1800,
          TR.tc_to_frame(conv["segments"][0]["end"], 29.97, drop_frame=True))
    back = TR.format_doc_tc(conv, 29.97, False)
    check("DF→NDF 转换回 00:01:00:00",
          back["segments"][0]["end"] == "00:01:00:00",
          back["segments"][0]["end"])
    check("DF Start TC 解析 1800",
          TR.media_start_frame(FakeMedia("00:01:00;02"), 29.97, True) == 1800,
          TR.media_start_frame(FakeMedia("00:01:00;02"), 29.97, True))
    check("NDF Start TC 解析 1800",
          TR.media_start_frame(FakeMedia("00:01:00:00"), 29.97, False) == 1800,
          TR.media_start_frame(FakeMedia("00:01:00:00"), 29.97, False))
    check("25fps Start TC 回归 90000",
          TR.media_start_frame(FakeMedia("01:00:00:00"), 25, False) == 90000,
          TR.media_start_frame(FakeMedia("01:00:00:00"), 25, False))

    print("[4] 英文撇号：分词 / 标点尾巴 / 词级重排")
    raw = "don't it's"
    toks = TR.split_tokens(raw)
    check("split_tokens 拼回原文", "".join(toks) == raw, toks)
    check("split_tokens 撇号不拆词",
          [t.strip() for t in toks] == ["don't", "it's"], toks)
    tk = CA._tokenize(raw)
    check("_tokenize 撇号不拆词",
          "".join(tk) == raw and [t.strip() for t in tk] == ["don't", "it's"], tk)
    w_apos = {"start": "00:00:00:00", "end": "00:00:01:00", "text": "don't"}
    check("_split_at_punct 不在撇号处切",
          len(CA._split_at_punct(w_apos, 30.0)) == 1, CA._split_at_punct(w_apos, 30.0))
    tail = CA._punct_to_tail(
        [{"start": "00:00:00:00", "end": "00:00:01:00", "text": "don't"},
         {"start": "00:00:01:00", "end": "00:00:02:00", "text": "stop"}], 30.0)
    check("_punct_to_tail 保留撇号词",
          [w["text"] for w in tail] == ["don't", "stop"], [w["text"] for w in tail])
    words = [{"start": "00:00:00:00", "end": "00:00:01:00", "text": "a"},
             {"start": "00:00:01:00", "end": "00:00:02:00", "text": "b"}]
    en_words = CA.remap_words(words, "Don't stop", 30.0,
                              seg_start="00:00:00:00", seg_end="00:00:02:00",
                              word_level=True)
    check("remap_words 英文词级拼接=正文",
          "".join(w["text"] for w in en_words) == "Don't stop",
          [w["text"] for w in en_words])
    check("remap_words 撇号不单独成词首标点",
          all(not w["text"].startswith("'") for w in en_words),
          [w["text"] for w in en_words])

    print("[5] chain_align：29.97 DF 官方结构对齐")
    FPS = 29.97

    def dtc(sec):
        return CA.s2tc(sec, FPS, True)

    official = [{
        "start": dtc(0.0), "end": dtc(3.0), "text": "测试语音",
        "speaker": "Speaker 1",
        "words": [
            {"start": dtc(0.0), "end": dtc(1.0), "text": "测试"},
            {"start": dtc(1.0), "end": dtc(3.0), "text": "语音"},
        ],
    }]
    ours = [(0.0, 3.0, "测试语音", [])]
    new, rep, st = CA.align(official, ours, FPS)
    check("DF 官方结构可借用", st.get("mode") == "borrow", st.get("mode"))
    check("DF 硬校验通过", new and not CA.verify(official, new, FPS),
          CA.verify(official, new, FPS) if new else None)
    if new:
        w_tcs = [w.get("start") for w in new[0]["words"]] + \
                [w.get("end") for w in new[0]["words"]]
        check("DF 输出词时间码带分号",
              bool(w_tcs) and all(TC.is_df_tc(x) for x in w_tcs), w_tcs[:4])
        check("DF 输出 validate 通过",
              TR.validate({"language": "zh-CN", "segments": new}, FPS,
                          drop_frame=True) == [],
              TR.validate({"language": "zh-CN", "segments": new}, FPS,
                          drop_frame=True))

    print()
    if fails:
        print("失败 %d 项：" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("全部通过 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
