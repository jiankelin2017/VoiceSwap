# -*- coding: utf-8 -*-
"""识别模型二选一（1.7B / 0.6B）的回归测试。

背景
----
8 GB 卡上：Resolve 常驻 3.4~4.5 GB + ASR 1.7B 3.9 GB + 0.6B 对齐器 1.75 GB
= 超物理显存 → Windows WDDM 换页 → 识别变慢。
换成 0.6B 识别模型后两个模型加起来约 3 GB，不再触发换页。

钉住的不变量
------------
① normalize_asr_choice() 把 "1.7B"/"0.6b"/"1.7"/"0.6" 都规范成 "1.7b"/"0.6b"，
   认不出的返回 None（不抛异常）
② resolve_models() 能按规格选中对应目录；目录不在就回退默认模型
③ Engine 会把"没找到 0.6B"这件事讲出来（model_note），不静默换模型
④ 守护的取值白名单里认 "1.7b"/"0.6b" 两个值，状态文件里也带着它
⑤ 配置层贯通：backends.get(model="0.6b") 不 TypeError

跑法：py -3 tests/test_asr_choice.py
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

import asr_engine as E  # noqa: E402


def main():
    fails = []

    # ── ① 写法归一 ─────────────────────────────────────────────────
    cases = {
        "1.7B": "1.7b", "1.7b": "1.7b", "1.7": "1.7b", "17b": "1.7b",
        "0.6B": "0.6b", "0.6b": "0.6b", "0.6": "0.6b", "06b": "0.6b",
        " 0.6B ": "0.6b", "1_7b": "1.7b",
    }
    for raw, want in cases.items():
        got = E.normalize_asr_choice(raw)
        if got != want:
            fails.append("normalize_asr_choice(%r) = %r，应为 %r" % (raw, got, want))
    for bad in ("gpu", "cpu", "", "   ", None, "0.9b", "abc"):
        if E.normalize_asr_choice(bad) is not None:
            fails.append("normalize_asr_choice(%r) 不该有结果" % (bad,))

    # ── ② 规格 → 模型目录 ─────────────────────────────────────────
    if E.ASR_MODEL_CHOICES.get("1.7b") != "Qwen3-ASR-1.7B-hf":
        fails.append("1.7b 应指向 Qwen3-ASR-1.7B-hf：%r" % E.ASR_MODEL_CHOICES.get("1.7b"))
    if E.ASR_MODEL_CHOICES.get("0.6b") != "Qwen3-ASR-0.6B-hf":
        fails.append("0.6b 应指向 Qwen3-ASR-0.6B-hf：%r" % E.ASR_MODEL_CHOICES.get("0.6b"))

    have_06 = any((p / "config.json").exists()
                  for p in E.list_asr_models() if p.name == "Qwen3-ASR-0.6B-hf")

    asr, _aligner = E.resolve_models("0.6b")
    if have_06:
        if asr.name != "Qwen3-ASR-0.6B-hf":
            fails.append("选了 0.6b 却解析到 %r" % asr.name)
    else:
        # 没装 0.6B 时必须回退到 1.7B，不能崩
        # （0.6B 在安装器里是可选下载，装不上的机器照样要能用）
        if asr.name != E.FALLBACK_ASR:
            fails.append("没装 0.6B 时应回退 %r，实为 %r" % (E.FALLBACK_ASR, asr.name))

    # ── 默认（不指定规格）优先 0.6B ──────────────────────────────────
    asr_def, _ = E.resolve_models("")
    want_def = "Qwen3-ASR-0.6B-hf" if have_06 else E.FALLBACK_ASR
    if asr_def.name != want_def:
        fails.append("默认模型应为 %r，实为 %r" % (want_def, asr_def.name))
    if E.DEFAULT_ASR != "Qwen3-ASR-0.6B-hf":
        fails.append("DEFAULT_ASR 应为 0.6B：%r" % E.DEFAULT_ASR)
    if E.FALLBACK_ASR != "Qwen3-ASR-1.7B-hf":
        fails.append("FALLBACK_ASR 应为 1.7B：%r" % E.FALLBACK_ASR)

    asr17, _ = E.resolve_models("1.7b")
    if asr17.name != "Qwen3-ASR-1.7B-hf":
        fails.append("选了 1.7b 却解析到 %r" % asr17.name)

    # ── ③ Engine 的提示：不能静默换模型 ────────────────────────────
    try:
        e = E.Engine(log=lambda m: None, asr_model="0.6b")
        if have_06:
            if e.asr_path.name != "Qwen3-ASR-0.6B-hf":
                fails.append("Engine(asr_model='0.6b') 用的是 %r" % e.asr_path.name)
            if e.model_note:
                fails.append("0.6B 已安装却还有提示：%r" % e.model_note)
        else:
            if "没找到" not in (e.model_note or ""):
                fails.append("0.6B 没装时应讲清楚：%r" % e.model_note)
    except Exception as ex:
        fails.append("Engine(asr_model='0.6b') 抛异常：%s: %s" % (type(ex).__name__, ex))

    #   自定义路径无效 → 回退 + 说明
    try:
        e2 = E.Engine(log=lambda m: None, asr_model="D:/绝对不存在的模型目录")
        if "无效" not in (e2.model_note or ""):
            fails.append("路径无效时应说明：%r" % e2.model_note)
    except Exception as ex:
        fails.append("Engine(坏路径) 抛异常：%s: %s" % (type(ex).__name__, ex))

    # ── ④ 守护层：白名单 + 状态字段 ───────────────────────────────
    try:
        import daemon
        allowed = None
        for flag, key, label, vals in daemon._UI_VALUES:
            if key == "asr_model":
                allowed = vals
        if allowed is None:
            fails.append("守护的取值白名单里没有 asr_model")
        elif set(allowed) != set(("1.7b", "0.6b")):
            fails.append("asr_model 的允许取值应为 1.7b/0.6b：%r" % (allowed,))
        if not hasattr(daemon, "ASR_MODEL_FLAG"):
            fails.append("守护缺少 ASR_MODEL_FLAG（面板写不了这个设置）")
    except Exception as ex:
        fails.append("检查守护层失败：%s: %s" % (type(ex).__name__, ex))

    # ── ⑤ 配置层贯通 ──────────────────────────────────────────────
    try:
        import backends
        for name in ("local-qwen3", "native-resolve"):
            be = backends.get(name, model="0.6b")
            if getattr(be, "model", None) != "0.6b":
                fails.append("%s 后端没接住 model：%r" % (name, getattr(be, "model", None)))
    except Exception as ex:
        fails.append("backends.get(model=...) 抛异常：%s: %s" % (type(ex).__name__, ex))

    if fails:
        print("!!! 识别模型二选一 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 识别模型：写法归一 / 规格解析 / 回退说明 / 守护白名单 / 配置贯通")
    return 0


if __name__ == "__main__":
    sys.exit(main())
