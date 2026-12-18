# -*- coding: utf-8 -*-
"""_cut_points 性能优化后的行为等价回归（优化版 vs 逐字对比参考版）。"""
import os
import random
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
sys.path.insert(0, CORE)

import chain_align as CA  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  OK " if cond else "  FAIL ") + name + ("" if cond else "  " + str(detail)))
    if not cond:
        fails.append(name)


def ref_cut_points(stream, bounds, heads, tails, window=60, word_bonus=0.10, diag=None,
                   our_bounds=None, our_bonus=2.0):
    """优化前的原始实现，逐字保留用于对拍。"""
    n = len(stream)
    if diag is not None:
        for k in ("bounds", "time", "tail", "head", "nogap", "near_our"):
            diag.setdefault(k, 0)
    if n == 0 or not bounds:
        return []
    text = "".join(c for _, c, _ in stream)
    gaps = [((stream[i][0] + stream[i + 1][0]) / 2.0, i + 1, stream[i + 1][2])
            for i in range(n - 1)]
    gtime = {p: t for t, p, _ in gaps}
    ob = sorted(float(x) for x in (our_bounds or ()))
    tol = 0.2

    def _near_ours(t):
        if not ob:
            return False
        for v in ob:
            if abs(t - v) <= tol:
                return True
        return False

    cuts, prev = [], 0
    for b, head, tail in zip(bounds, heads, tails):
        if diag is not None:
            diag["bounds"] += 1
        best, best_score = None, None
        for t, p, is_word_start in gaps:
            if p <= prev or p >= n:
                continue
            score = abs(t - b) - (word_bonus if is_word_start else 0.0)
            if ob and _near_ours(t):
                score -= our_bonus
            if best_score is None or score < best_score:
                best_score, best = score, p
        if best is None:
            best = min(max(prev + 1, 1), n - 1)
            if diag is not None:
                diag["nogap"] += 1
        lo = max(prev + 1, best - window)
        hi = min(n - 1, best + window)
        found = None
        hit = "time"
        if tail:
            for L in (10, 8, 6, 5, 4, 3):
                probe = tail[-L:]
                if len(probe) < L:
                    continue
                p = text.find(probe, lo)
                if p != -1 and lo <= p and p + L <= hi + L:
                    cand = p + L
                    if prev < cand <= n - 1:
                        found = cand
                        hit = "tail"
                        break
        if found is None and head:
            for off in range(0, 4):
                for L in (8, 6, 5, 4, 3):
                    probe = head[off:off + L]
                    if len(probe) < L:
                        continue
                    p = text.find(probe, lo)
                    if p != -1 and p <= hi:
                        found = max(prev + 1, p - off)
                        hit = "head"
                        break
                if found is not None:
                    break
        if found is not None:
            use_found = True
            if ob:
                t_found = gtime.get(found)
                t_best = gtime.get(best)
                if (t_best is not None and t_found is not None
                        and _near_ours(t_best) and not _near_ours(t_found)):
                    use_found = False
                    if diag is not None:
                        diag["over_our"] = diag.get("over_our", 0) + 1
            if use_found:
                best = found
            else:
                hit = "time"
        if diag is not None:
            diag[hit] += 1
        cuts.append(best)
        prev = best
    return cuts


def run_case(stream, bounds, heads, tails, word_bonus=0.10, our_bounds=None, our_bonus=2.0):
    d1, d2 = {}, {}
    got = CA._cut_points(stream, bounds, heads, tails, word_bonus=word_bonus,
                         diag=d1, our_bounds=our_bounds, our_bonus=our_bonus)
    exp = ref_cut_points(stream, bounds, heads, tails, word_bonus=word_bonus,
                         diag=d2, our_bounds=our_bounds, our_bonus=our_bonus)
    return got == exp and d1 == d2, got, exp, d1, d2


print("1) 边界/空输入")
for stream, bounds in (([], [1.0]), ([(0.0, "字", True)], []),
                       ([(0.0, "字", True)], [0.5])):
    ok, got, exp, d1, d2 = run_case(stream, bounds, [""] * len(bounds),
                                    [""] * len(bounds))
    check("edge n=%d b=%d" % (len(stream), len(bounds)), ok, (got, exp, d1, d2))

print("2) 随机对拍")
rnd = random.Random(20261218)
alphabet = "的一二三四五六七八九十我们你们他们说话测试内容官方字幕"
for trial in range(120):
    n = rnd.choice([2, 3, 5, 12, 40, 120, 260])
    base, stream = 0.0, []
    for _ in range(n):
        r = rnd.random()
        if r < 0.05:
            base += rnd.choice([0.0, 0.05, 0.3, 1.5])
        elif r < 0.07:
            base = max(0.0, base - rnd.uniform(0.1, 2.0))
        else:
            base += rnd.uniform(0.05, 0.6)
        stream.append((base, rnd.choice(alphabet), rnd.random() < 0.35))
    nb = rnd.choice([0, 1, 2, 3, max(1, n // 20)])
    bounds = sorted(rnd.uniform(-1.0, base + 2.0) for _ in range(nb))
    txt = "".join(c for _, c, _ in stream)
    heads, tails = [], []
    for _ in range(nb):
        if txt and rnd.random() < 0.6:
            s = rnd.randrange(len(txt))
            L = rnd.randint(1, min(10, len(txt) - s))
            seg = txt[s:s + L]
        else:
            seg = rnd.choice(["", "官方文字示例", "不存在的内容"])
        heads.append(seg)
        tails.append(rnd.choice([seg, seg[::-1], ""]) if rnd.random() < 0.7 else seg)
    no = rnd.choice([0, 0, 1, 2, max(1, n // 12)])
    ob = [rnd.uniform(0, base + 1) for _ in range(no)]
    ok, got, exp, d1, d2 = run_case(
        stream, bounds, heads, tails,
        word_bonus=rnd.choice([0.0, 0.1, 0.5]),
        our_bounds=ob, our_bonus=rnd.choice([0.0, 0.25, 2.0]))
    if not ok:
        check("random trial %d" % trial, False,
              {"got": got, "exp": exp, "d1": d1, "d2": d2})
        break
else:
    check("random 120 cases", True)

print("3) 单调性与范围")
stream = [(i * 0.25, "字", i % 3 == 0) for i in range(600)]
bounds = [15 + i * 12.5 for i in range(50)]
heads = ["官方文字"] * len(bounds)
tails = ["官方文字"] * len(bounds)
ours = [10 + i * 3.1 for i in range(120)]
cuts = CA._cut_points(stream, bounds, heads, tails, our_bounds=ours)
check("cuts non-decreasing", all(cuts[i] <= cuts[i + 1] for i in range(len(cuts) - 1)), cuts)
check("cuts in range", all(1 <= c <= len(stream) - 1 for c in cuts))

print("")
if fails:
    print("FAILED: %d -> %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("ALL PASS")
