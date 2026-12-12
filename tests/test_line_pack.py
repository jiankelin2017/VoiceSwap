# -*- coding: utf-8 -*-
"""行级装箱（1.3.6.0 / 方案 B）的离线自检。

背景
----
Resolve 的「从音频创建字幕」是【严格按 word 边界 + 每行字数上限】断行的。
实测官方 64 条字幕，行尾 100% 落在它自己的词边界上，一条都没劈词：

    官方词边界：示例 | 也是 | 测试 | 的 | 是 | 吧, | …
    官方字幕：  「示例也是测试的是」= 示例|也是|测试|的|是  → 断在合法的词边界

我们之前把正文按官方词槽【时长比例均分】切词，切出 `示例也|是测|试的是`，
Resolve 忠实地在这些碎边界上断，于是「测试」被劈成「测|试」。

B 的做法：按标点切句 → split_tokens 分词（jieba + 用户词典）→ 字数装箱，
让每个 word 就等于一行字幕。断行权回到语义这边。

这里钉死五条不变式：
  1. 每行长度 ≤ max_chars（含标点），Resolve 不会再二次切
  2. 拼接起来 == 段正文（一个字符都不差）
  3. 时间单调递增、每行至少 1 帧、不越出段边界
  4. 不劈词：常用双字/三字词必须完整出现在同一行
  5. 行首不是标点（按标点切句，每行从字开始）
"""
import os
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "core"))

import chain_align as CA  # noqa: E402

FPS = 25


def check(name, cond, detail=""):
    print("%-58s %s %s" % (name, "OK" if cond else "FAIL", detail))
    return 0 if cond else 1


def is_p(ch):
    return unicodedata.category(ch).startswith("P")


def audit(lines, text, tag, max_chars=10):
    f = 0
    longest = max((len(l["text"]) for l in lines), default=0)
    f += check("%s ① 每行 ≤ %d 字" % (tag, max_chars), longest <= max_chars,
               "最长 %d" % longest)

    joined = "".join(l["text"] for l in lines)
    f += check("%s ② 拼接 == 正文" % tag, joined == text,
               "" if joined == text else "差 %d 字" % (len(joined) - len(text)))

    mono = True
    for i in range(len(lines) - 1):
        if CA.tc2s(lines[i]["end"], FPS) > CA.tc2s(lines[i + 1]["start"], FPS) + 1e-6:
            mono = False
    f += check("%s ③ 时间单调、无零时长" % tag,
               mono and all(CA.tc2s(l["end"], FPS) > CA.tc2s(l["start"], FPS)
                            for l in lines))

    head_bad = [l["text"] for l in lines if l["text"] and is_p(l["text"][0])]
    f += check("%s ⑤ 行首无标点" % tag, not head_bad,
               "" if not head_bad else str(head_bad[:4]))
    return f


fails = 0

# ── 1：段 00 真实形状（72 字）──────────────────────────────────────
print("\n[1] 段 00：72 字 / 15 秒")
TEXT0 = ("我们先看这一句，这句话应该怎么处理？要不要再核对一遍？"
         "你看这样写得对不对？要不要换个写法？所以我们说，如果方案定稿以后，"
         "后面就都按这个流程来做吧")
L0 = CA._pack_lines(TEXT0, 10, FPS, CA.s2tc(0.08, FPS), CA.s2tc(15.08, FPS))
print("  %d 行" % len(L0))
for l in L0:
    print("    %2d字  %r" % (len(l["text"]), l["text"]))
fails += audit(L0, TEXT0, "段00")

# ── 2：段 06 真实形状（139 字 / 31 秒）──────────────────────────────
print("\n[2] 段 06：139 字 / 31 秒")
TEXT6 = ("是吧？所以这个东西呢，它的处理作用突出，测试作用也很突出，"
         "并且好用的文本是不出错，是吧？是我们这次在项目复盘的时候，"
         "对于复杂场景处理，示例起了非常大的作用复杂场景，"
         "我们用分头处理的办法先把旧版本都换过一遍，备份也给上了，"
         "但是旧的记录都对不上，旧的模板先别去动它，一动手就乱、出错")
L6 = CA._pack_lines(TEXT6, 10, FPS, CA.s2tc(61.40, FPS), CA.s2tc(92.68, FPS))
print("  %d 行（前 10 行）" % len(L6))
for l in L6[:10]:
    print("    %2d字  %r" % (len(l["text"]), l["text"]))
fails += audit(L6, TEXT6, "段06")

# ── 3：不劈词 —— 常用词必须整体出现在某一行 ──────────────────────────
print("\n[3] 不劈词：关键双字/三字词必须完整")
must_keep = ["测试", "处理", "以后", "示例", "作用", "流程", "旧版本"]
all_text = "".join(l["text"] for l in L0 + L6)
for w in must_keep:
    if w not in all_text:
        print("  （%r 不在正文里，跳过）" % w)
        continue
    # 词存在，但必须能在某一行里连续找到
    ok = any(w in l["text"] for l in L0 + L6)
    fails += check("  %r 完整出现在某一行" % w, ok)

# ── 4：时间落在段内 ────────────────────────────────────────────────
print("\n[4] 时间不越出段边界")
a0, b0 = 0.08, 15.08
in0 = all(a0 - 1e-6 <= CA.tc2s(l["start"], FPS)
          and CA.tc2s(l["end"], FPS) <= b0 + 1e-6 for l in L0)
fails += check("  段00 所有行在 0.08~15.08 之间", in0)

# ── 5：短段 / 单词不崩 ──────────────────────────────────────────────
print("\n[5] 边界情况")
L5 = CA._pack_lines("好", 10, FPS, CA.s2tc(0, FPS), CA.s2tc(1, FPS))
fails += check("  单字正文 → 1 行", len(L5) == 1 and L5[0]["text"] == "好")
L6b = CA._pack_lines("一二三四五六七八九十", 10, FPS,
                     CA.s2tc(0, FPS), CA.s2tc(2, FPS))
fails += check("  无标点 10 字 → 不超 10 字",
               max(len(l["text"]) for l in L6b) <= 10,
               str([l["text"] for l in L6b]))
fails += check("  无标点也不丢字",
               "".join(l["text"] for l in L6b) == "一二三四五六七八九十")

# ── 6：词级模式（1.3.6.3）—— 粗剪粒度必须保持 2~3 字 ──────────────
print("\n[6] remap_words 词级模式：粒度 2~3 字（粗剪用）")
w = [{"start": CA.s2tc(0, FPS), "end": CA.s2tc(1, FPS), "text": "槽"} for _ in range(20)]
ws = CA.remap_words(w, "示例也是测试的是吧？", FPS,
                    seg_start=CA.s2tc(0, FPS), seg_end=CA.s2tc(3, FPS),
                    word_level=True)
print("  %r" % [x["text"] for x in ws])
lens = [len(x["text"]) for x in ws]
fails += check("  词数接近官方（不是压成一行）", len(ws) >= 4, "%d 词" % len(ws))
fails += check("  平均词长 ≤ 3 字", sum(lens) / len(lens) <= 3.0,
               "平均 %.1f 字 / 最长 %d" % (sum(lens) / len(lens), max(lens)))
fails += check("  拼接不变", "".join(x["text"] for x in ws) == "示例也是测试的是吧？")
fails += check("  「测试」没被劈开", any("测试" in x["text"] for x in ws))
fails += check("  时间单调无零时长",
               all(CA.tc2s(ws[i]["end"], FPS) <= CA.tc2s(ws[i + 1]["start"], FPS) + 1e-6
                   and CA.tc2s(ws[i]["end"], FPS) > CA.tc2s(ws[i]["start"], FPS)
                   for i in range(len(ws) - 1)))

print("\n%s（%d 项失败）" % ("全部通过" if fails == 0 else "有失败", fails))
sys.exit(1 if fails else 0)
