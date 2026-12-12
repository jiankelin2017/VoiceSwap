# -*- coding: utf-8 -*-
"""正文标点保留（选项 B）的离线自检。

背景
----
Resolve 的「从音频创建字幕」靠转录里的标点决定在哪提前断行。实测同一素材：
  官方转录带 25 逗号 + 2 问号 → 字幕 64 条，行长 4/6/7/8 自然散开
  我们去掉全部标点             → 字幕 60 条，54 条都是满 8 字硬切
硬切把词劈开：「示例|例也是」「干什|么」「文|本」「十五|年」。

所以：字符流仍然去标点（锚点要和官方文字比），但写出去的正文必须带标点。
选项 B = 只去句号，其余标点保留（官方转录里本来也没有句号）。

这里钉死三条不变式：
  1. 输出正文带标点，且【不含句号】
  2. 我们的字一个不多一个不少 —— 输出拼起来 == 原文去句号
  3. 切点仍按去标点的字符流算，标点不会把切点带偏
"""
import os
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "core"))

import chain_align as CA  # noqa: E402

FPS = 25


def split_words(text, s, e, per=2):
    n = len(text)
    if n <= 0:
        return []
    span = max(float(e) - float(s), 1e-3)
    out, i = [], 0
    while i < n:
        k = min(per, n - i)
        out.append({"start": CA.s2tc(s + span * i / n, FPS),
                    "end": CA.s2tc(s + span * (i + k) / n, FPS),
                    "text": text[i:i + k]})
        i += k
    return out


def mk(s, e, text):
    return {"start": CA.s2tc(s, FPS), "end": CA.s2tc(e, FPS), "text": text,
            "words": split_words(text, s, e)}


def check(name, cond, detail=""):
    print("%-54s %s %s" % (name, "OK" if cond else "FAIL", detail))
    return 0 if cond else 1


def has_punct(s):
    return any(unicodedata.category(ch).startswith("P") for ch in s)


def has_period(s):
    return any(ch in CA.DROP_PUNCT for ch in s)


fails = 0

# ── 1：clean_out 本身 ────────────────────────────────────────────────
print("\n[1] clean_out：只去句号，其余标点保留")
src = "今天天气不错，我们出去走走。你说是吧？好、很好！"
out = CA.clean_out(src)
print("  原文: %r" % src)
print("  输出: %r" % out)
fails += check("  逗号保留", "，" in out)
fails += check("  问号保留", "？" in out)
fails += check("  顿号保留", "、" in out)
fails += check("  感叹号保留", "！" in out)
fails += check("  句号被去掉", "。" not in out and "." not in out)
fails += check("  去句号后字数 = 原文 - 1",
               len(out) == len(src) - 1, "%d vs %d" % (len(out), len(src) - 1))

# ── 2：borrow 模式下正文带标点 ──────────────────────────────────────
print("\n[2] borrow 对齐：输出正文必须带标点")
official = [mk(0.0, 3.0, "今天我们来聊一聊显卡，"),
            mk(3.0, 6.0, "这张卡的显存只有八个g。"),
            mk(6.0, 9.0, "跑大模型会直接爆掉，对吧？")]
our = [(0.0, 3.0, "今天我们来聊一聊显卡，", []),
       (3.0, 6.0, "这张卡的显存只有八个g。", []),
       (6.0, 9.0, "跑大模型会直接爆掉，对吧？", [])]
new, rep, st = CA.align(official, our, FPS, strip=True)
print("  mode=%s" % st.get("mode"))
for s in new:
    print("    %r" % (s.get("text") or ""))
fails += check("  走 borrow 模式", st.get("mode") == "borrow", str(st.get("mode")))
fails += check("  输出带标点", any(has_punct(s.get("text") or "") for s in new))
fails += check("  输出不含句号", not any(has_period(s.get("text") or "") for s in new))

# ── 3：不变式 —— 字一个不多一个不少 ─────────────────────────────────
print("\n[3] 不变式：输出拼起来 == 原文去句号（不丢字、不重复）")
joined = "".join(s.get("text") or "" for s in new)
expect = CA.clean_out("".join(t for _s, _e, t, _w in our))
print("  输出合计 %d 字 / 期望 %d 字" % (len(joined), len(expect)))
fails += check("  字数相等", len(joined) == len(expect),
               "%d vs %d" % (len(joined), len(expect)))
fails += check("  内容完全一致", joined == expect,
               "" if joined == expect else "%r != %r" % (joined[:30], expect[:30]))

# ── 4：字符流仍去标点（锚点匹配不受影响）────────────────────────────
print("\n[4] 字符流仍然去标点：锚点匹配正常")
stream = CA._build_stream(our, True)
stream_txt = "".join(c for _t, c, _w in stream)
print("  流文本: %r" % stream_txt)
fails += check("  流里没有标点", not has_punct(stream_txt))
fails += check("  流里没有句号", not has_period(stream_txt))
fails += check("  锚点命中（tail+head > 0）",
               st.get("cut_tail", 0) + st.get("cut_head", 0) > 0,
               "结尾 %s 开头 %s" % (st.get("cut_tail"), st.get("cut_head")))

# ── 5：切点跨我们多个段时，标点不丢不重 ─────────────────────────────
print("\n[5] 切点落在我们段中间：跨段取原文，标点不丢不重")
official2 = [mk(0.0, 4.0, "第一句话说完了，第二句话开始，"),
             mk(4.0, 8.0, "第三句话也说完了吧？")]
our2 = [(0.0, 1.5, "第一句话说完了，", []),
        (1.5, 3.0, "第二句话开始，", []),
        (3.0, 4.5, "第三句话也", []),
        (4.5, 8.0, "说完了吧？", [])]
new2, _r2, st2 = CA.align(official2, our2, FPS, strip=True)
print("  mode=%s" % st2.get("mode"))
for s in new2:
    print("    %r" % (s.get("text") or ""))
j2 = "".join(s.get("text") or "" for s in new2)
e2 = CA.clean_out("".join(t for _s, _e, t, _w in our2))
fails += check("  跨段也不丢不重", j2 == e2,
               "" if j2 == e2 else "%r != %r" % (j2, e2))
fails += check("  跨段仍带标点", has_punct(j2))

# ── 6：结构不可用 → 不写（自有段兜底已删）──────────────────────────────
print("\n[6] 结构不可用 → refuse，不产出任何段")
big = "神" * 200
official3 = [{"start": CA.s2tc(0, FPS), "end": CA.s2tc(200, FPS),
              "text": big,
              "words": [{"start": CA.s2tc(0, FPS),
                         "end": CA.s2tc(200, FPS), "text": big}]}]
our3 = [(0.0, 2.0, "第一句，", []), (2.0, 4.0, "第二句。", [])]
new3, _r3, st3 = CA.align(official3, our3, FPS, strip=True)
print("  mode=%s  输出=%r" % (st3.get("mode"),
                              [s.get("text") for s in new3]))
fails += check("  走 refuse", st3.get("mode") == "refuse", str(st3.get("mode")))
fails += check("  一个字都不写", not new3, repr(new3)[:30])

print("\n%s（%d 项失败）" % ("全部通过" if fails == 0 else "有失败", fails))
sys.exit(1 if fails else 0)
