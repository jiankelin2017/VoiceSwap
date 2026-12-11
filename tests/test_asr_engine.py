# -*- coding: utf-8 -*-
"""引擎自检：宽度不变式 / 复读判定 / 缓存健壮性 / 诊断信息管道。

这些全是不碰 torch 的纯逻辑，所以本机就能跑 —— 引擎的顶层 import
只有标准库，numpy/torch 都是函数内懒加载。

跑法：py -3 tests/test_asr_engine.py
"""
import io
import json
import os
import random
import shutil
import sys
import tempfile
import time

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

import asr_engine as E  # noqa: E402


def main():
    fails = []

    # ── ① 两字叠词不是复读 ────────────────────────────────────────
    #   "谢谢""嗯嗯""哈哈"比例恒为 1.0，以前一律被判成复读残渣 →
    #   整段作废 → 观众说了话却一个字幕都没有。
    for t in ("谢谢", "嗯嗯", "哈哈", "啊啊", "好好", "是是"):
        if E._looks_anomalous(t):
            fails.append("两字叠词被判成复读：%s" % t)
    #   真复读仍然要判出来
    for t in ("啊啊啊啊啊啊啊啊啊啊", "谢谢谢谢谢谢谢谢谢谢"):
        if not E._looks_anomalous(t):
            fails.append("真复读没判出来：%s" % t)
    #   协议标记仍然要判出来
    for t in ("<|asr_text|>", "asr_text"):
        if not E._looks_anomalous(t):
            fails.append("协议标记没判出来：%s" % t)

    # ── ② 宽度不变式：任何一行都不许超过 max_chars×2 列 ────────────
    #   split_sentences 的 docstring 承诺"严格不超过 max_chars×2 列"，
    #   以前有两条路会超宽：收尾引号把行撑宽、纯标点碎片无条件并进上一行。
    #   超宽的行到出口会被 refold 按【字符数比例】重切，
    #   对齐器给的词边界时间戳就丢了。
    rnd = random.Random(20261208)
    pool = "abcdefghij0123456789 ，。、！？的了今天天气不错啊他说”』】》"
    over = []
    for _ in range(4000):
        n = rnd.randint(1, 30)
        text = "".join(rnd.choice(pool) for _ in range(n))
        mc = rnd.choice((4, 8, 12))
        for line in E.split_sentences(text, mc):
            w = E._dw(line)
            if w > mc * 2:
                over.append((mc, w, line))
    if over:
        fails.append("行超宽 %d 次，例：%r" % (len(over), over[:3]))

    #   最小复现也钉住
    for text, mc in (("他说”", 2), ("大家好今天天气不错啊。", 5)):
        for line in E.split_sentences(text, mc):
            if E._dw(line) > mc * 2:
                fails.append("超宽复现：%r(max_chars=%d) 宽 %d"
                             % (line, mc, E._dw(line)))

    # ── ③ fmt_ts 拒绝非法时间戳 ────────────────────────────────────
    for bad in (float("inf"), float("-inf"), float("nan")):
        try:
            E.fmt_ts(bad)
            fails.append("fmt_ts 没拒绝非法时间戳：%r" % bad)
        except ValueError:
            pass
        except OverflowError:
            fails.append("fmt_ts 抛 OverflowError 而不是 ValueError：%r" % bad)
    if E.fmt_ts(59.9997) != "00:01:00,000":
        fails.append("fmt_ts(59.9997) 应为 00:01:00,000，实际 %s" % E.fmt_ts(59.9997))

    tmp = tempfile.mkdtemp(prefix="vs-segcache-")
    try:
        # ── ④ 缓存：坏的时间戳必须被剔除 ────────────────────────────
        E.PATHS["cache"] = tmp
        audio = os.path.join(tmp, "a.wav")
        with io.open(audio, "wb"):
            pass
        model = os.path.join(tmp, "model")
        os.makedirs(model, exist_ok=True)
        with io.open(os.path.join(model, "config.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        segs, cpath = E._load_seg_cache(audio, model, "Chinese", "")
        bad = {"0.00-5.00": {"t": "你好世界",
                             "w": [["你", float("nan"), 0.5], ["好", 0.5, float("inf")]]}}
        with io.open(cpath, "w", encoding="utf-8") as f:
            json.dump({"v": E.SEG_CACHE_VER,
                       "sig": E._seg_sig(model, "Chinese", ""),
                       "audio": audio, "dur": 5.0, "t": 0, "segs": bad}, f)
        segs, _ = E._load_seg_cache(audio, model, "Chinese", "")
        if segs:
            fails.append("坏缓存没被剔除：%r" % (segs,))

        #   正常缓存要能读回来
        good = {"0.00-5.00": {"t": "你好世界", "w": [["你", 0.0, 0.5], ["好", 0.5, 1.0]]}}
        with io.open(cpath, "w", encoding="utf-8") as f:
            json.dump({"v": E.SEG_CACHE_VER,
                       "sig": E._seg_sig(model, "Chinese", ""),
                       "audio": audio, "dur": 5.0, "t": 0, "segs": good}, f)
        segs, _ = E._load_seg_cache(audio, model, "Chinese", "")
        if not segs or "0.00-5.00" not in segs:
            fails.append("正常缓存读不回来：%r" % (segs,))

        # ── ⑤ 签名要跟模型【内容】有关 ─────────────────────────────
        s1 = E._seg_sig(model, "Chinese", "")
        cfgp = os.path.join(model, "config.json")
        with io.open(cfgp, "w", encoding="utf-8") as f:
            f.write('{"changed": 1}')
        later = time.time() + 10
        os.utime(cfgp, (later, later))
        s2 = E._seg_sig(model, "Chinese", "")
        if s1 == s2:
            fails.append("模型内容变了但缓存签名没变（换权重后旧缓存还会命中）")
        if s1 == E._seg_sig(model, "English", ""):
            fails.append("语种变了但缓存签名没变")
        if s1 == E._seg_sig(model, "Chinese", "提示词"):
            fails.append("提示词变了但缓存签名没变")

        # ── ⑥ 崩溃残留的 .tmp 要被清理 ──────────────────────────────
        d = E._seg_cache_dir()
        orphan = d / ("seg_orphan.json.999.tmp")
        with io.open(str(orphan), "w", encoding="utf-8") as f:
            f.write("x")
        old = time.time() - 7200
        os.utime(str(orphan), (old, old))
        E._seg_cache_prune(keep=100)
        if orphan.exists():
            fails.append("崩溃残留的 .tmp 没被清理")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ── ⑦ 诊断信息要能从后端传出去 ────────────────────────────────
    import backends
    try:
        be = backends.get("native-resolve")
    except TypeError as e:
        fails.append("构造 native-resolve 后端就炸了：%s" % e)
        be = None
    if be is not None and not hasattr(be, "last_stats"):
        fails.append("Backend 没有 last_stats（识别失败信息传不出去）")

    if fails:
        print("!!! 引擎 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 引擎：宽度不变式 / 叠词不误杀 / 缓存校验 / 模型指纹 / 诊断管道")
    return 0


if __name__ == "__main__":
    sys.exit(main())
