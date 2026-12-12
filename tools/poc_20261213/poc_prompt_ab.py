# -*- coding: utf-8 -*-
"""Prompt 热词 A/B：同一段音频、同一模型，只改 prompt。

用法：
    D:/VoiceSwap/runtime/python.exe -X utf8 tools/poc_20261213/poc_prompt_ab.py ^
        --wav tools/poc_20261213/out/prompt_ab.wav

约束（来自 docs/实测事实.md）：
  · 仍然只输出 [(start, end, text)]，不碰官方段/词结构；
  · 结构是否可写由 chain_align 判定，本实验只看文本层；
  · prompt 会进 asr_engine 的缓存签名，A/B 两次不会互相命中缓存。
"""
import argparse
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
CORE = os.path.join(ROOT, "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import asr_engine  # noqa: E402


def norm(s):
    """去掉标点/空白，用于 CER 与热词计数。"""
    s = str(s or "")
    s = re.sub(r"[\s\u3000]+", "", s)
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


def term_hits(text, terms):
    t = norm(text)
    return {k: t.count(norm(k)) for k in terms}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", required=True)
    ap.add_argument("--model", default="0.6b")
    ap.add_argument("--ref", default="今天我们讨论星澜科技的玄武岩纤维项目，重点看澜舟大模型的推理延迟和显存占用。")
    ap.add_argument("--terms", default="星澜科技,玄武岩纤维,澜舟大模型")
    ap.add_argument("--out", default=os.path.join(HERE, "out", "prompt_ab.json"))
    args = ap.parse_args()

    terms = [x.strip() for x in args.terms.split(",") if x.strip()]
    variants = [
        ("no_prompt", ""),
        ("term_list", "术语：" + "、".join(terms) + "。"),
        ("sentence", "这是一段关于" + "、".join(terms) + "的录音。"),
    ]

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    print("模型：%s  音频：%s" % (args.model, args.wav), flush=True)
    eng = asr_engine.Engine(log=lambda m: print(m, flush=True),
                            asr_model=args.model, align_device="cpu",
                            asr_batch=1)
    t0 = time.time()
    eng.load()
    print("加载完成 %.1fs，实际模型：%s %s"
          % (time.time() - t0, eng.asr_path.name, eng.model_note or ""), flush=True)

    rows = []
    try:
        for name, prompt in variants:
            t = time.time()
            blocks, stats = eng.run(
                args.wav, lang="Chinese", prompt=prompt, max_chars=100,
                strip_all_punct=False, trim_punct=False, min_dur=0.04,
                split_pause=0.0, need_words=False)
            text = "".join(b[2] for b in blocks)
            row = {
                "variant": name,
                "prompt": prompt,
                "text": text,
                "blocks": len(blocks),
                "secs": round(time.time() - t, 2),
                "cer": round(cer(args.ref, text), 4),
                "term_hits": term_hits(text, terms),
                "stats": {k: v for k, v in (stats or {}).items()
                          if k in ("failed", "aligned", "fallback", "cached",
                                   "total", "words")},
            }
            rows.append(row)
            print("[%s] %.2fs CER=%.4f hits=%s\n  %s"
                  % (name, row["secs"], row["cer"], row["term_hits"], text),
                  flush=True)
    finally:
        try:
            eng.unload()
        except Exception as e:
            print("unload: %s" % e, flush=True)

    baseline = next(r for r in rows if r["variant"] == "no_prompt")
    for r in rows:
        r["cer_delta"] = round(r["cer"] - baseline["cer"], 4)
        r["hit_delta"] = {k: r["term_hits"][k] - baseline["term_hits"][k]
                          for k in terms}

    data = {"wav": args.wav, "ref": args.ref, "terms": terms,
            "model": eng.asr_path.name, "rows": rows}
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print("写出：%s" % args.out, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
