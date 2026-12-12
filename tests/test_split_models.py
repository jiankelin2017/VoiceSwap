# -*- coding: utf-8 -*-
"""相位拆分决策 + ASR 释放/重载的最小回归（不加载模型、不碰 GPU）。

背景：1.7B 在 8 GB 卡上会「识别 + 对齐」两个模型同时驻留 → 换页。
拆分的开关逻辑、以及 ASR 被释放后的重载守卫，都不该依赖真模型才能验。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.join(os.path.dirname(HERE), "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import asr_engine as E  # noqa: E402

fails = []


def check(cond, name):
    print("  %s %s" % ("OK  " if cond else "FAIL", name))
    if not cond:
        fails.append(name)


class FakePath(object):
    """只需要 .name（引擎用它判断是不是 1.7B）。"""
    def __init__(self, name):
        self.name = name


def new_engine(model_name="Qwen3-ASR-1.7B-hf"):
    eng = E.Engine.__new__(E.Engine)          # 跳过 __init__：不解析模型路径
    eng.asr_path = FakePath(model_name)
    eng.log = lambda *a, **k: None            # _ensure_asr 会写日志
    return eng


print("[1] 默认决策：1.7B 拆、0.6B 不拆")
os.environ.pop("VOICESWAP_SPLIT_MODELS", None)
check(new_engine("Qwen3-ASR-1.7B-hf")._want_split_models() is True, "1.7B -> True")
check(new_engine("Qwen3-ASR-0.6B-hf")._want_split_models() is False, "0.6B -> False")

print("[2] 环境变量可强制（调试/压测用）")
os.environ["VOICESWAP_SPLIT_MODELS"] = "1"
check(new_engine("Qwen3-ASR-0.6B-hf")._want_split_models() is True, "0.6B + 强制 1 -> True")
os.environ["VOICESWAP_SPLIT_MODELS"] = "0"
check(new_engine("Qwen3-ASR-1.7B-hf")._want_split_models() is False, "1.7B + 强制 0 -> False")
os.environ.pop("VOICESWAP_SPLIT_MODELS", None)

print("[3] 没有对齐器时不拆（拆了只会白重载一次 ASR）")
_old = E.USE_ALIGNER
try:
    E.USE_ALIGNER = False
    check(new_engine("Qwen3-ASR-1.7B-hf")._want_split_models() is False,
          "1.7B + 无对齐器 -> False")
finally:
    E.USE_ALIGNER = _old

print("[4] _ensure_asr 只在被释放后重载")
eng = new_engine()
calls = []
eng._load_asr = lambda: calls.append(1)
eng.asr_model = object()
eng._ensure_asr()
check(calls == [], "已有模型 -> 不重载")
eng.asr_model = None
eng._ensure_asr()
check(calls == [1], "模型为 None -> 重载一次")

print("[5] _drop_asr 对 None 是空操作")
eng2 = new_engine()
eng2.asr_model = None
eng2._drop_asr()                 # 早返回，不会 import torch / 碰 CUDA
check(True, "None -> 安全返回，不抛异常")

print()
if fails:
    print("失败 %d 项：%s" % (len(fails), "；".join(fails)))
    sys.exit(1)
print("全部通过（0 项失败）")
