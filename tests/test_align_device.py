# -*- coding: utf-8 -*-
"""对齐器设备选择的回归测试。

背景
----
8 GB 卡上三方同时要显存：Resolve 常驻约 3.4 GB、ASR 1.7B 约 3.9 GB、
对齐器 0.6B 再要约 1.75 GB —— 合计超过物理显存，Windows WDDM 会把一部分
显存换到系统内存（实测共享显存 345 MB → 2600+ MB）。

真实素材切片 300 秒 / 22 段（13 段需对齐）端到端实测，每个配置独立进程跑：

    配置                      总耗时     ASR      对齐
    不加载对齐器（ASR 独占）  129.5 s  124.8 s     —
    对齐器在 GPU              166.7 s  126.4 s   35.9 s
    对齐器在 CPU              303.4 s  127.6 s  171.4 s

→ 换页没有拖慢 ASR（只差 1.3%）；把对齐器搬去 CPU 才让整条管线慢 1.82 倍。
→ 所以默认必须是 GPU。曾经的"默认 CPU"是照着"换页让 ASR 慢 1.36 倍"的
   微基准结论写的 —— 那个结论在真实管线上不成立，别再照它改回去。

钉住的不变量
------------
① 默认 ALIGN_DEVICE="gpu"；按"空闲显存"判断的阈值必须已删除
   （它在 8 GB 卡上会挑到 CPU，恰好选中慢的那一边）
② _pick_align_device() 的返回值自洽：device/dtype 匹配（CPU 必 float32，
   GPU 必 bfloat16），说明文字非空
③ 覆盖优先于默认；非法值回落到默认；无 CUDA 时只能是 cpu
④ _to_align_device() 搬输入时用【对齐器自己的】设备与 dtype，
   不能用 ASR 的 GPU+bfloat16（CPU 上 bf16 算子不支持会 RuntimeError）
⑤ Engine 构造签名收下 align_device，默认值与 ALIGN_DEVICE 一致
⑥ 配置层贯通：backends.get(align_device=...) 不 TypeError

跑法：py -3 tests/test_align_device.py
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


class _FakeEngine(E.Engine):
    """不碰 torch 的替身：只借用 _pick_align_device / _to_align_device。"""

    def __init__(self, device="cuda", override=None):
        self.device = device
        self.align_device = "gpu"
        self.align_dtype = None
        self._align_device_override = override


def main():
    fails = []
    import torch
    has_cuda = torch.cuda.is_available()
    default_dev = "cuda" if has_cuda else "cpu"

    # ── ① 默认必须是对齐器走 GPU ───────────────────────────────────
    if (E.ALIGN_DEVICE or "").strip().lower() != "gpu":
        fails.append("ALIGN_DEVICE 默认不是 gpu（实测 CPU 对齐慢 4.8 倍、"
                     "整条管线慢 1.82 倍）：%r" % E.ALIGN_DEVICE)
    if hasattr(E, "ALIGN_GPU_MIN_FREE_MB"):
        fails.append("ALIGN_GPU_MIN_FREE_MB 还在：按空闲显存判断会在 8 GB 卡上"
                     "挑到 CPU，正好选中慢的那一边")

    # ── ② 三种取值都要给出自洽的 (device, dtype, 说明) ────────────
    for override, want_dev in ((None, default_dev), ("cpu", "cpu"),
                               ("gpu", default_dev), ("auto", default_dev)):
        eng = _FakeEngine(override=override)
        try:
            dev, dtype, why = eng._pick_align_device()
        except Exception as e:
            fails.append("override=%r 时 _pick_align_device 抛异常：%s: %s"
                         % (override, type(e).__name__, e))
            continue
        if not why or not str(why).strip():
            fails.append("override=%r 时没有给出选择说明" % override)
        if dev == "cpu" and dtype is not torch.float32:
            fails.append("override=%r：CPU 上 dtype 应为 float32，实为 %r"
                         % (override, dtype))
        if dev == "cuda" and dtype is not torch.bfloat16:
            fails.append("override=%r：GPU 上 dtype 应为 bfloat16，实为 %r"
                         % (override, dtype))
        if dev not in ("cpu", "cuda"):
            fails.append("override=%r：非法设备 %r" % (override, dev))
        if dev != want_dev:
            fails.append("override=%r：设备应为 %r，实为 %r"
                         % (override, want_dev, dev))

    # ── ③ 非法值必须回落到默认，不能抛异常 ─────────────────────────
    for bad in ("CUDA", "显卡", "", "  ", None, "gpu0"):
        eng = _FakeEngine(override=bad)
        try:
            dev, dtype, why = eng._pick_align_device()
        except Exception as e:
            fails.append("非法值 %r 让 _pick_align_device 抛异常：%s"
                         % (bad, type(e).__name__))
            continue
        if dev not in ("cpu", "cuda"):
            fails.append("非法值 %r 得到非法设备 %r" % (bad, dev))
        if dev != default_dev:
            fails.append("非法值 %r 没有回落到默认设备 %r，实为 %r"
                         % (bad, default_dev, dev))

    #   没有 CUDA 时只能 CPU
    eng = _FakeEngine(device="cpu", override="gpu")
    dev, dtype, why = eng._pick_align_device()
    if dev != "cpu":
        fails.append("无 CUDA 时却选了 %r" % dev)

    # ── ④ _to_align_device 必须用对齐器自己的设备与 dtype ──────────
    class _T:
        """像张量但能记录 .to() 参数的假张量。"""

        def __init__(self, floating=True):
            self.floating = floating
            self.moved_to = None
            self.moved_dtype = None

        def is_floating_point(self):
            return self.floating

        def to(self, device, dtype=None):
            self.moved_to = device
            self.moved_dtype = dtype
            return self

    eng = _FakeEngine()
    eng.align_device = "cpu"
    eng.align_dtype = torch.float32
    inp = {"input_features": _T(True), "input_ids": _T(False)}
    out = eng._to_align_device(inp)
    if out["input_features"].moved_to != "cpu":
        fails.append("浮点输入没搬到对齐器的设备：%r" % out["input_features"].moved_to)
    if out["input_features"].moved_dtype is not torch.float32:
        fails.append("浮点输入 dtype 不是对齐器的 dtype：%r"
                     % out["input_features"].moved_dtype)
    if out["input_ids"].moved_dtype is not None:
        fails.append("整型输入不该带 dtype（会毁掉 token id）：%r"
                     % out["input_ids"].moved_dtype)

    #   对齐器在 GPU 时也不能用 ASR 的设置串味
    eng.align_device = "cuda"
    eng.align_dtype = torch.bfloat16
    out = eng._to_align_device(inp)
    if out["input_features"].moved_to != "cuda":
        fails.append("GPU 模式下没搬到 cuda：%r" % out["input_features"].moved_to)

    #   ★ 不能退回用 ASR 的 _to_device（那是 GPU+bfloat16）
    eng = _FakeEngine()
    eng.align_device = "cpu"
    eng.align_dtype = torch.float32
    eng.dtype = torch.bfloat16
    eng._to_device = lambda inputs: {k: (_T(True).to("cuda", torch.bfloat16))
                                     for k in inputs}
    out = eng._to_align_device(inp)
    if out["input_features"].moved_to == "cuda":
        fails.append("_to_align_device 用了 ASR 的设备（CPU 上 bf16 会 RuntimeError）")

    # ── ⑤ Engine 构造签名要收下 align_device ───────────────────────
    try:
        import inspect
        sig = inspect.signature(E.Engine.__init__)
        if "align_device" not in sig.parameters:
            fails.append("Engine.__init__ 不接受 align_device（配置无法生效）")
    except Exception as e:
        fails.append("检查 Engine 签名失败：%s: %s" % (type(e).__name__, e))

    #   默认构造不能因为多了参数而炸，且默认设备跟 ALIGN_DEVICE 一致
    try:
        e2 = E.Engine(log=lambda m: None)
        if getattr(e2, "align_device", None) != "gpu":
            fails.append("新构造的 Engine 默认 align_device 应为 gpu：%r"
                         % getattr(e2, "align_device", None))
    except Exception as ex:
        fails.append("Engine 默认构造抛异常：%s: %s" % (type(ex).__name__, ex))

    # ── ⑥ 配置层要能贯通（backends 收下 align_device 不 TypeError）──
    try:
        import backends
        for name in ("local-qwen3", "native-resolve"):
            be = backends.get(name, align_device="cpu")
            if getattr(be, "align_device", None) != "cpu":
                fails.append("%s 后端没接住 align_device：%r"
                             % (name, getattr(be, "align_device", None)))
    except Exception as e:
        fails.append("backends.get(align_device=...) 抛异常：%s: %s"
                     % (type(e).__name__, e))

    if fails:
        print("!!! 对齐器设备 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 对齐器设备：默认 GPU / 覆盖与非法值回落 / dtype 匹配 / 输入搬运 / 配置贯通")
    return 0


if __name__ == "__main__":
    sys.exit(main())
