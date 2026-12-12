# -*- coding: utf-8 -*-
"""词边界标点归位（1.3.5.0 / 方案 A）的离线自检。

背景
----
`remap_words()` 把段正文按官方词槽的【时长比例】均分切字，切点不看语义、
也不看标点位置。实测素材切出这些词：

    我们 | 先看 | 这一 | 句， | 这句 | 话应 | 该 | 怎么 | 处理 | ？要 |
    不要 | 再核 | 对一 | 遍？ | 你看 | …
                              ↑ 问号跑到词首

    （段06）是吧 | ？所 | 以这 | 个东 | 西呢 | … | 突出 | ，测 | 试作 | 用也
                    ↑ 问号被切到词首（本该跟在「是吧」后面）

Resolve 面板「从音频创建字幕」遇到这种词会【中断当前段、直接跳到下一段】：
  · 停在段 00 以「？」开头的词 → 后面的正文整段被吞掉
  · 停在段 06「？所」→ 直接从「所以」前面断开
结果是一大段字被吞、还重复输出一次以「？」开头的词，字幕被拉成
十几秒一条的怪物。

这里钉死四条不变式：
  1. 每个词的【首字符不是标点】
  2. 每个词的【词中间没有标点】（标点只允许在词尾）
  3. 标点不丢不重：words 拼起来 == 段正文（一个字符都不差）
  4. 时间仍然单调递增、每词至少 1 帧
"""
import os
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "core"))

import chain_align as CA  # noqa: E402

FPS = 25


def check(name, cond, detail=""):
    print("%-56s %s %s" % (name, "OK" if cond else "FAIL", detail))
    return 0 if cond else 1


def is_p(ch):
    return unicodedata.category(ch).startswith("P")


def slots(n, s, e):
    """n 个等分官方词槽。"""
    span = float(e) - float(s)
    return [{"start": CA.s2tc(s + span * i / n, FPS),
             "end": CA.s2tc(s + span * (i + 1) / n, FPS),
             "text": "槽%d" % i} for i in range(n)]


def audit(words, tag):
    """检查四条不变式，返回失败数。"""
    f = 0
    head_bad = [w["text"] for w in words if w.get("text") and is_p(w["text"][0])]
    f += check("%s ① 词首无标点" % tag, not head_bad,
               "" if not head_bad else "违规词 %r" % head_bad[:5])

    mid_bad = []
    for w in words:
        t = w.get("text") or ""
        if any(is_p(ch) for ch in t[:-1]):
            mid_bad.append(t)
    f += check("%s ② 词中间无标点" % tag, not mid_bad,
               "" if not mid_bad else "违规词 %r" % mid_bad[:5])

    f += check("%s ③ 时间单调、无零时长" % tag,
               all(CA.tc2s(words[i]["end"], FPS) <= CA.tc2s(words[i + 1]["start"], FPS) + 1e-6
                   and CA.tc2s(w["end"], FPS) > CA.tc2s(w["start"], FPS)
                   for i in range(len(words) - 1) for w in [words[i]]))
    return f


fails = 0

# ── 1：真实坏样本 —— 段 00 的形状（42 槽 / 72 字）────────────────────
print("\n[1] 段 00 真实形状：42 个官方槽，72 字正文")
TEXT0 = ("我们先看这一句，这句话应该怎么处理？要不要再核对一遍？"
         "你看这样写得对不对？要不要换个写法？所以我们说，如果方案定稿以后，"
         "后面就都按这个流程来做吧")
print("  正文 %d 字" % len(TEXT0))
w0 = slots(42, 0.08, 15.08)
new0 = CA.remap_words(w0, TEXT0, FPS,
                      seg_start=CA.s2tc(0.08, FPS), seg_end=CA.s2tc(15.08, FPS))
print("  切出 %d 个词" % len(new0))
print("  前 16 个：%s" % " | ".join(w["text"] for w in new0[:16]))
fails += audit(new0, "段00")

joined = "".join(w["text"] for w in new0)
fails += check("段00 ③ 拼接 == 正文（不丢不重）", joined == TEXT0,
               "" if joined == TEXT0 else
               "差 %d 字 / %r" % (len(joined) - len(TEXT0), joined[:40]))

fails += check("段00 没有以「？」开头的词",
               not any(w["text"].startswith("？") for w in new0))
fails += check("段00 问号归到前一个字后面（词尾）",
               any(w["text"].endswith("？") for w in new0),
               str([w["text"] for w in new0 if "？" in w["text"]]))

# ── 2：真实坏样本 —— 段 06 的形状（69 槽 / 139 字）──────────────────
print("\n[2] 段 06 真实形状：69 个官方槽，139 字正文（含「吧？所以」）")
TEXT6 = ("是吧？所以这个东西呢，它的处理作用突出，测试作用也很突出，"
         "并且好用的文本是不出错，是吧？是我们这次在项目复盘的时候，"
         "对于复杂场景处理，示例起了非常大的作用复杂场景，"
         "我们用分头处理的办法先把旧版本都换过一遍，备份也给上了，"
         "但是旧的记录都对不上，旧的模板先别去动它，一动手就乱、出错")
print("  正文 %d 字" % len(TEXT6))
w6 = slots(69, 61.40, 92.68)
new6 = CA.remap_words(w6, TEXT6, FPS,
                      seg_start=CA.s2tc(61.40, FPS), seg_end=CA.s2tc(92.68, FPS))
print("  切出 %d 个词" % len(new6))
print("  前 16 个：%s" % " | ".join(w["text"] for w in new6[:16]))
fails += audit(new6, "段06")

j6 = "".join(w["text"] for w in new6)
fails += check("段06 ③ 拼接 == 正文（不丢不重）", j6 == TEXT6,
               "" if j6 == TEXT6 else
               "差 %d 字 / %r" % (len(j6) - len(TEXT6), j6[:40]))
fails += check("段06 「吧？」已从「所以」前剥开",
               not any(w["text"].startswith("吧？") and len(w["text"]) > 2
                       for w in new6),
               str([w["text"] for w in new6 if "所以" in w["text"]][:4]))

# ── 3：纯标点词（"，" / "、"）必须归到前一个词 ──────────────────────
print("\n[3] 独立标点词归位")
w3 = [{"start": CA.s2tc(0, FPS), "end": CA.s2tc(1, FPS), "text": "突出"},
      {"start": CA.s2tc(1, FPS), "end": CA.s2tc(1.4, FPS), "text": "，"},
      {"start": CA.s2tc(1.4, FPS), "end": CA.s2tc(2, FPS), "text": "并"},
      {"start": CA.s2tc(2, FPS), "end": CA.s2tc(2.4, FPS), "text": "且"}]
new3 = CA.remap_words(w3, "突出，并且", FPS)
print("  %r" % [w["text"] for w in new3])
fails += check("  独立逗号并入前词", "突出，" in [w["text"] for w in new3],
               str([w["text"] for w in new3]))
fails += check("  拼接不变", "".join(w["text"] for w in new3) == "突出，并且")

# ── 4：段首就是标点（极端情况）──────────────────────────────────────
print("\n[4] 段首即标点：不能丢，也不能留成词首")
w4 = [{"start": CA.s2tc(0, FPS), "end": CA.s2tc(1, FPS), "text": "，开头"},
      {"start": CA.s2tc(1, FPS), "end": CA.s2tc(2, FPS), "text": "后文"}]
new4 = CA.remap_words(w4, "，开头后文", FPS)
print("  %r" % [w["text"] for w in new4])
fails += check("  一个字都没丢", "".join(w["text"] for w in new4) == "，开头后文",
               str([w["text"] for w in new4]))

print("\n%s（%d 项失败）" % ("全部通过" if fails == 0 else "有失败", fails))
sys.exit(1 if fails else 0)
