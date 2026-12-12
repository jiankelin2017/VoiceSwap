# -*- coding: utf-8 -*-
"""文稿对齐 PoC：把「文稿」映射到已有 ASR 结构上，只换文字、不动时间。

不依赖模型，先用 DP（Needleman-Wunsch）验证三件事：
  1. 文稿与 ASR 有替换/漏字/多字时，能否稳定对齐；
  2. 按 ASR 段回填文稿后，字符准确率能到多少；
  3. 文稿缺失的段落，覆盖率会掉下来 —— 必须能识别并回落 ASR。

约束（docs/实测事实.md）：
  · 段数、段边界、词槽时间不变（本脚本只产出 text，不写 Resolve）；
  · 覆盖率低于阈值的段回落 ASR，绝不硬套；
  · 这里验证的是「映射算法」，真实 Resolve 写回仍走 SetTranscription。
"""
import argparse
import json
import os
import random
import re


def norm(s):
    s = re.sub(r"[\s\u3000]+", "", str(s or ""))
    s = re.sub(r"[，。！？、；：,.!?;:\"'“”‘’（）()《》<>—\-…·]", "", s)
    return s


def lev(a, b):
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def cer(ref, hyp):
    ref, hyp = norm(ref), norm(hyp)
    if not ref:
        return 0.0 if not hyp else 1.0
    return lev(ref, hyp) / len(ref)


def align(script, asr, match=2.0, mismatch=-0.5, gap=-1.0):
    """返回 mapping[j] = i 或 -1（asr 第 j 个字符对齐到 script 第 i 个字符）。"""
    n, m = len(script), len(asr)
    S = [[0.0] * (m + 1) for _ in range(n + 1)]
    P = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        S[i][0] = S[i - 1][0] + gap
        P[i][0] = 1
    for j in range(1, m + 1):
        S[0][j] = S[0][j - 1] + gap
        P[0][j] = 2
    for i in range(1, n + 1):
        si = script[i - 1]
        for j in range(1, m + 1):
            diag = S[i - 1][j - 1] + (match if si == asr[j - 1] else mismatch)
            up = S[i - 1][j] + gap
            left = S[i][j - 1] + gap
            if diag >= up and diag >= left:
                S[i][j], P[i][j] = diag, 0
            elif up >= left:
                S[i][j], P[i][j] = up, 1
            else:
                S[i][j], P[i][j] = left, 2
    mapping = [-1] * m
    i, j = n, m
    while i > 0 or j > 0:
        p = P[i][j]
        if i > 0 and j > 0 and p == 0:
            mapping[j - 1] = i - 1
            i -= 1
            j -= 1
        elif i > 0 and (j == 0 or p == 1):
            i -= 1
        else:
            j -= 1
    return mapping


def corrupt(pairs, seed=7):
    """pairs: [(char, seg)] -> 模拟 ASR 的 [(char, seg)]（替换/漏字/多字）。"""
    rnd = random.Random(seed)
    pool = "的地得在是有和了就都而及与这那们个么什怎样"
    out = []
    for ch, seg in pairs:
        r = rnd.random()
        if r < 0.05:
            out.append((rnd.choice(pool), seg))
        elif r < 0.07:
            continue
        else:
            out.append((ch, seg))
    pos = rnd.randrange(len(out))
    seg = out[pos][1]
    out[pos:pos] = [("嗯", seg), ("嗯", seg)]
    return out


def scenario(segs, script_chars, label, cover_th=0.85):
    pairs = [(c, si) for si, s in enumerate(segs) for c in s]
    asr_pairs = corrupt(pairs)
    asr = [p[0] for p in asr_pairs]
    asr_seg = [p[1] for p in asr_pairs]
    mapping = align(script_chars, asr)

    recon = []
    for j, ch in enumerate(asr):
        i = mapping[j]
        recon.append(script_chars[i] if i >= 0 else ch)

    per = []
    base_hits = rec_hits = strict_hits = total = 0.0
    fallback = 0
    for si, s in enumerate(segs):
        idx = [j for j in range(len(asr)) if asr_seg[j] == si]
        asr_txt = "".join(asr[j] for j in idx)
        rec_txt = "".join(recon[j] for j in idx)
        mapped = sum(1 for j in idx if mapping[j] >= 0)
        cov = mapped / max(1, len(idx))
        # 文稿和 ASR 真正「同字」的比例：文稿缺句/错位时这里会掉，
        # 只看 mapped 比例会被 DP 的错配掩盖。
        exact = sum(1 for j in idx
                    if mapping[j] >= 0 and script_chars[mapping[j]] == asr[j])
        match_ratio = exact / max(1, len(idx))
        if match_ratio < cover_th:
            rec_txt = asr_txt
            fallback += 1
        truth_txt = "".join(s)
        n = len(norm(truth_txt))
        base_hits += (1 - cer(truth_txt, asr_txt)) * n
        rec_hits += (1 - cer(truth_txt, rec_txt)) * n
        # 「文稿优先」变体：高置信段只保留能对上文稿的字符，
        # 丢掉 ASR 多出来的口头词（也会丢掉文稿漏掉的真词，故只在高置信段用）。
        strict_txt = rec_txt
        if match_ratio >= 0.9:
            strict_txt = "".join(script_chars[mapping[j]] for j in idx
                                 if mapping[j] >= 0)
        strict_hits += (1 - cer(truth_txt, strict_txt)) * n
        total += n
        per.append({"cov": round(cov, 3),
                    "match_ratio": round(match_ratio, 3),
                    "cer_asr": round(cer(truth_txt, asr_txt), 3),
                    "cer_rec": round(cer(truth_txt, rec_txt), 3),
                    "cer_strict": round(cer(truth_txt, strict_txt), 3),
                    "fallback": match_ratio < cover_th,
                    "asr": asr_txt[:36], "rec": rec_txt[:36]})
    return {
        "label": label,
        "asr_chars": len(asr),
        "script_cov": round(sum(1 for x in mapping if x >= 0) / max(1, len(asr)), 3),
        "acc_asr": round(base_hits / max(1, total), 4),
        "acc_rec": round(rec_hits / max(1, total), 4),
        "acc_strict": round(strict_hits / max(1, total), 4),
        "fallback_segs": fallback,
        "segments": per,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", default=r"D:\VoiceSwap\output\字幕\22.ai.doc.json")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "out", "script_align.json"))
    args = ap.parse_args()

    with open(args.doc, encoding="utf-8") as f:
        doc = json.load(f)
    segs = [norm(s.get("text", "")) for s in doc.get("segments", [])
            if s.get("text") and s.get("text") != "(...)"]
    segs = [s for s in segs if s]
    truth = [c for s in segs for c in s]
    print("doc=%s segments=%d chars=%d" % (args.doc, len(segs), len(truth)))

    clean = list(truth)
    missing = list(truth)
    cut = len(missing) // 2
    del missing[cut:cut + 8]
    missing_big = list(truth)
    del missing_big[cut:cut + 25]
    extra = list(truth)
    extra[len(extra) // 3:len(extra) // 3] = list("另外补充一句")
    wrong = list(truth)
    ws = len(wrong) // 3
    wrong[ws:ws + 30] = list("这是一段完全无关的替换文稿内容")

    rows = [scenario(segs, clean, "clean_script"),
            scenario(segs, missing, "missing_8chars"),
            scenario(segs, missing_big, "missing_25chars"),
            scenario(segs, extra, "extra_6chars"),
            scenario(segs, wrong, "wrong_30chars")]
    for r in rows:
        assert len(r["segments"]) == len(segs), "segment count changed"

    data = {"doc": args.doc, "segments": len(segs), "chars": len(truth), "rows": rows}
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    for r in rows:
        print("[%s] script_cov=%.3f acc_asr=%.4f acc_rec=%.4f acc_strict=%.4f fallback=%d"
              % (r["label"], r["script_cov"], r["acc_asr"], r["acc_rec"],
                 r["acc_strict"],
                 r["fallback_segs"]))
    print("写出：%s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
