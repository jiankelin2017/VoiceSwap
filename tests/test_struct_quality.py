# -*- coding: utf-8 -*-
"""struct_quality 的离线自检：判据必须看词级，不能看段级。

为什么单独测这一条
------------------
第 0 步实测 9 份真实素材，旧判据（平均段长 > 8s / 平均段字 > 30）把 8 份
完全健康的素材全毙了，只有国参传奇那条真坏的"碰巧"被毙 —— 结果是 borrow
模式一次都跑不起来，产品永远落到 align_own，前提被架空。

所以这里把判据钉死：
  · 段粗但词级健康  → 可用（真实 Resolve 输出就是这样的）
  · 词级缺失/凑数   → 不可用
"""
import os
import sys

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


def mk(s, e, text, words=None):
    return {"start": CA.s2tc(s, FPS), "end": CA.s2tc(e, FPS), "text": text,
            "words": split_words(text, s, e) if words is None else words}


def check(name, cond, detail=""):
    print("%-52s %s %s" % (name, "OK" if cond else "FAIL", detail))
    return 0 if cond else 1


fails = 0

# ── 1：真实健康形状 —— 段很粗（16~60s / 72~270 字），但词级 0.65 ──────
print("\n[1] 段粗 + 词级健康（上山/工厂那种真实形状）")
healthy = [
    mk(0.0, 60.0, "今天我们来聊一聊这张显卡的显存到底够不够用" * 8),
    mk(60.0, 120.0, "跑大模型的时候会直接爆掉所以必须换一张" * 8),
]
u, why, m = CA.struct_quality(healthy, FPS)
print("  usable=%s  avg_dur=%.1fs  avg_chars=%.0f  词/字=%.2f"
      % (u, m.get("avg_dur", 0), m.get("avg_chars", 0),
         m.get("word_char_ratio", 0)))
fails += check("  段很粗仍判可用", u is True, why[:60])
fails += check("  词/字比 >= 0.20", m.get("word_char_ratio", 0) >= 0.20)

# ── 2：国参传奇形状 —— 1 段 223 字 + 3 个词 ──────────────────────────
print("\n[2] 转录没跑完（国参传奇那种：3 个词扛 223 字）")
broken = [mk(30.0, 271.7, "神" * 223, words=[
    {"start": CA.s2tc(30, FPS), "end": CA.s2tc(48, FPS), "text": "神" * 18},
    {"start": CA.s2tc(48, FPS), "end": CA.s2tc(59, FPS), "text": "神" * 11},
    {"start": CA.s2tc(59, FPS), "end": CA.s2tc(271.7, FPS), "text": "神" * 194},
])]
u, why, m = CA.struct_quality(broken, FPS)
print("  usable=%s  why=%s" % (u, why))
fails += check("  判为不可用", u is False)
fails += check("  原因是词级缺失", "词/字" in why, why[:60])

# ── 3：有段无词（词级时间完全没产出）→ 不可用 ────────────────────────
print("\n[3] 有段无词")
nowords = [{"start": CA.s2tc(0, FPS), "end": CA.s2tc(2, FPS),
            "text": "今天我们来聊显卡", "words": []}]
u, why, _m = CA.struct_quality(nowords, FPS)
print("  usable=%s  why=%s" % (u, why))
fails += check("  判为不可用", u is False)

# ── 4：词很多但时间是凑的（单个词跨 200 秒）→ 不可用 ─────────────────
print("\n[4] 词数够但最长词 200 秒")
fake = [mk(0.0, 200.0, "神" * 200, words=[
    {"start": CA.s2tc(0, FPS), "end": CA.s2tc(200, FPS), "text": "神" * 200}])]
u, why, _m = CA.struct_quality(fake, FPS)
print("  usable=%s  why=%s" % (u, why))
fails += check("  判为不可用", u is False)
fails += check("  原因是最长词超限", "最长词" in why, why[:60])

# ── 5：全静音段 → 不可用 ─────────────────────────────────────────────
print("\n[5] 只有静音段")
onlyph = [{"start": CA.s2tc(0, FPS), "end": CA.s2tc(10, FPS),
           "text": "(...)", "words": []}]
u, why, _m = CA.struct_quality(onlyph, FPS)
print("  usable=%s  why=%s" % (u, why))
fails += check("  判为不可用", u is False)

# ── 6：空输入不炸 ────────────────────────────────────────────────────
print("\n[6] 空输入")
for v in (None, []):
    try:
        u, why, _m = CA.struct_quality(v, FPS)
        ok = (u is False)
    except Exception as e:
        ok, why = False, "%s: %s" % (type(e).__name__, e)
    fails += check("  %r 返回不可用而不是抛异常" % (v,), ok, str(why)[:40])

# ── 7：阈值边界 —— 词/字 0.25 应通过，0.15 应拒绝 ─────────────────────
print("\n[7] 阈值边界（MAX_WORD_CHAR_RATIO=%.2f）" % CA.MAX_WORD_CHAR_RATIO)
for ratio, want in ((0.25, True), (0.15, False)):
    n_ch = 40
    n_w = int(n_ch * ratio)
    txt = "神" * n_ch
    ws = []
    step = n_ch / n_w
    for i in range(n_w):
        a = 10.0 + 4.0 * i / n_w
        b = 10.0 + 4.0 * (i + 1) / n_w
        ws.append({"start": CA.s2tc(a, FPS), "end": CA.s2tc(b, FPS),
                   "text": txt[int(i * step):int((i + 1) * step)] or "神"})
    seg = {"start": CA.s2tc(10, FPS), "end": CA.s2tc(14, FPS), "text": txt,
           "words": ws}
    u, why, m = CA.struct_quality([seg], FPS)
    print("  词/字≈%.2f → usable=%s（期望 %s） 实际=%.2f"
          % (ratio, u, want, m.get("word_char_ratio", 0)))
    fails += check("  词/字 %.2f 判定为 %s" % (ratio, want), u is want, why[:40])

print("\n%s（%d 项失败）" % ("全部通过" if fails == 0 else "有失败", fails))
sys.exit(1 if fails else 0)
