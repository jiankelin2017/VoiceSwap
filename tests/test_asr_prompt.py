# -*- coding: utf-8 -*-
"""ASR 语言 / 热词（prompt）的配置层自检。

只测“配置有没有真的传到 Engine、签名有没有跟着变”，不加载模型。
真机效果见 docs/poc_20261213.md 第 2 节。

跑法：D:\\VoiceSwap\\runtime\\python.exe -X utf8 tests\\test_asr_prompt.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CORE = os.path.join(ROOT, "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import backends          # noqa: E402
import statefile         # noqa: E402


class FakeEngine(object):
    def __init__(self):
        self.kw = {}

    def run(self, path, **kw):
        self.kw = kw
        return [], {}


def main():
    fails = []

    # ① 显式配置：原样传到 Engine.run
    be = backends.LocalQwenBackend(asr_prompt="术语：星澜科技、澜舟大模型",
                                   lang="English")
    fake = FakeEngine()
    be._engine = fake
    be.transcribe("x.wav")
    if fake.kw.get("prompt") != "术语：星澜科技、澜舟大模型":
        fails.append("prompt 没传到 Engine.run：%r" % fake.kw.get("prompt"))
    if fake.kw.get("lang") != "English":
        fails.append("lang 没传到 Engine.run：%r" % fake.kw.get("lang"))

    # ② 默认：空 prompt / Chinese，旧行为不变
    be = backends.LocalQwenBackend()
    fake = FakeEngine()
    be._engine = fake
    be.transcribe("x.wav")
    if fake.kw.get("prompt") != "":
        fails.append("默认 prompt 不是空：%r" % fake.kw.get("prompt"))
    if fake.kw.get("lang") != "Chinese":
        fails.append("默认 lang 不是 Chinese：%r" % fake.kw.get("lang"))

    # ③ 超长 prompt 截断到 300 字
    be = backends.LocalQwenBackend(asr_prompt="术" * 500)
    if len(be.asr_prompt) != 300:
        fails.append("prompt 没截断到 300：%d" % len(be.asr_prompt))

    # ④ NativeBackend 也要接住这两个参数（backends.get 会统一传）
    try:
        backends.NativeBackend(asr_prompt="a", lang="English")
    except TypeError as e:
        fails.append("NativeBackend 不接受 prompt/lang：%s" % e)

    # ⑤ 签名：默认不变；语言/热词变了要变（否则老状态会跳过重识别）
    base = statefile.base_sig({"chars": 12})
    if base != "c12-p0-mdefault-l":
        fails.append("默认签名变了，老素材会被迫重跑：%r" % base)
    if statefile.base_sig({"chars": 12, "asr_prompt": "术语"}) == base:
        fails.append("改 prompt 没有进签名")
    if statefile.base_sig({"chars": 12, "asr_lang": "English"}) == base:
        fails.append("改语言没有进签名")
    if statefile.base_sig({"chars": 12, "asr_lang": "Chinese"}) != base:
        fails.append("默认语言不该改签名")

    if fails:
        for f in fails:
            print("FAIL " + f)
        return 1
    print("PASS ASR 语言/热词：传参 / 默认值 / 截断 / 签名")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
