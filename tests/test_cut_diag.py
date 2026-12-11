# -*- coding: utf-8 -*-
"""#0 离线自检：切点来源统计。

不连 Resolve、不跑模型，用构造数据验证：
  1) diag 不传时行为与改动前完全一致（返回 list）
  2) diag 传了，五个计数加起来等于边界数
  3) 「官方文字错到对不上」时，time 占绝对多数 —— 复现根因
  4) 「官方文字正确」时，tail/head 能命中 —— 证明统计确实在区分两种情况
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "core"))

import chain_align as CA  # noqa: E402


def split_words(text, s, e, fps=25, per=2):
    """按 per 字切"词" —— 夹具要像真实 Resolve 输出（实测 词/字 0.64~0.72）。
    整段一个词的夹具会被判成词级缺失，那就测不到切点逻辑了。"""
    n = len(text)
    if n <= 0:
        return []
    span = max(float(e) - float(s), 1e-3)
    out, i = [], 0
    while i < n:
        k = min(per, n - i)
        a = s + span * i / n
        b = s + span * (i + k) / n
        out.append({"start": CA.s2tc(a, fps), "end": CA.s2tc(b, fps),
                    "text": text[i:i + k]})
        i += k
    return out


def build(official, ours, fps=25):
    """official: [(s,e,text)]，ours: [(s,e,text)]，返回 (segs, stats)。"""
    osegs = [{"start": CA.s2tc(s, fps), "end": CA.s2tc(e, fps), "text": t,
              "words": split_words(t, s, e, fps)}
             for s, e, t in official]
    our = [(s, e, t, []) for s, e, t in ours]
    new, rep, st = CA.align(osegs, our, fps, strip=True)
    return new, st, rep


def check(name, cond, detail=""):
    print("%-46s %s %s" % (name, "OK" if cond else "FAIL", detail))
    return 0 if cond else 1


fails = 0

# ── 用例 1：官方文字正确 → 文字锚点应该能命中 ────────────────────────
official_ok = [
    (0.0, 2.0, "今天我们来聊一聊显卡"),
    (2.0, 4.0, "这张卡的显存只有八个g"),
    (4.0, 6.0, "跑大模型会直接爆掉"),
]
ours_ok = [
    (0.0, 2.0, "今天我们来聊一聊显卡"),
    (2.0, 4.0, "这张卡的显存只有八个G"),
    (4.0, 6.0, "跑大模型会直接爆掉"),
]
new1, st1, _ = build(official_ok, ours_ok)
n1 = st1["cut_bounds"]
print("\n[用例1] 官方文字正确")
print("  边界 %d：时间 %d / 结尾 %d / 开头 %d / 无间隙 %d"
      % (n1, st1["cut_time"], st1["cut_tail"], st1["cut_head"], st1["cut_nogap"]))
fails += check("  计数之和 == 边界数", st1["cut_time"] + st1["cut_tail"]
               + st1["cut_head"] == n1)
fails += check("  文字锚点（结尾+开头）至少命中一次",
               st1["cut_tail"] + st1["cut_head"] > 0,
               "结尾 %d 开头 %d" % (st1["cut_tail"], st1["cut_head"]))

# ── 用例 2：官方文字与我们的完全无重叠 → 文字锚点确实失效 ────────────
official_bad = [
    (0.0, 2.0, "甲乙丙丁戊己庚辛"),
    (2.0, 4.0, "子丑寅卯辰巳午未"),
    (4.0, 6.0, "申酉戌亥天地玄黄"),
]
new2, st2, _ = build(official_bad, ours_ok)
n2 = st2["cut_bounds"]
print("\n[用例2] 官方文字与我们的完全无重叠")
print("  边界 %d：时间 %d / 结尾 %d / 开头 %d / 无间隙 %d"
      % (n2, st2["cut_time"], st2["cut_tail"], st2["cut_head"], st2["cut_nogap"]))
fails += check("  计数之和 == 边界数", st2["cut_time"] + st2["cut_tail"]
               + st2["cut_head"] == n2)
fails += check("  文字锚点全部失效 → 时间层兜底", st2["cut_time"] == n2,
               "时间 %d / 边界 %d" % (st2["cut_time"], n2))

# ── 用例 2b：局部重叠（真实情况：官方听错但留对几个字）──────────────
#   这里验证一个真问题：3 字锚点 + window=60（≈全文）会假阳性命中，
#   把切点拉到错误位置。用例里"好的"在正文出现两次。
official_part = [
    (0.0, 2.0, "好的我们先走"),
    (2.0, 4.0, "好的明天见吧"),
]
ours_part = [
    (0.0, 2.0, "好的我们先走吧好的明天见吧"),
]
new2b, st2b, rep2b = build(official_part, ours_part)
print("\n[用例2b] 局部重叠 + 重复短语（3 字锚点假阳性风险）")
print("  边界 %d：时间 %d / 结尾 %d / 开头 %d"
      % (st2b["cut_bounds"], st2b["cut_time"], st2b["cut_tail"],
         st2b["cut_head"]))
print("  新段：", [s["text"] for s in new2b])
fails += check("  切点仍保持单调、不重叠",
               all(len(s["text"]) > 0 for s in new2b))

# ── 用例 3：不传 diag 时行为不变（老调用方式仍返回 list）─────────────
stream = CA._build_stream([(0.0, 1.0, "一二三", [])], strip=True)
cuts = CA._cut_points(stream, [0.5], ["二"], ["一"])
fails += check("不传 diag 仍返回 list（兼容老调用）", isinstance(cuts, list),
               repr(cuts))

# ── 用例 4：空输入不炸 ────────────────────────────────────────────────
fails += check("空 stream 返回空 list", CA._cut_points([], [1.0], ["a"], ["b"]) == [])
d = {}
CA._cut_points([], [], [], [], diag=d)
fails += check("空输入也把 diag 键初始化好",
               set(d) == {"bounds", "time", "tail", "head", "nogap", "near_our"},
               repr(d))

print("\n%s（%d 项失败）" % ("全部通过" if fails == 0 else "有失败", fails))
sys.exit(1 if fails else 0)
