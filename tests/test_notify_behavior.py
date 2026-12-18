# -*- coding: utf-8 -*-
"""通知开关组合：弹窗与提示音互不连坐。

跑法：python -X utf8 tests/test_notify_behavior.py

不真的弹窗/响铃：_show/_beep 全部换成本地计数函数。
钉住的行为：
  ① notify_toast=false + notify_sound=true（默认攒批）→ 结束时只响铃；
  ② notify_toast=true  + notify_sound=false → 只弹卡片；
  ③ 两个都关 → 既不攒批也不响/弹；
  ④ notify_quiet=false → 立即提示，flush 不重复；
  ⑤ 多个完成攒成一张汇总卡。
"""
import os
import sys


def _core_dir(root):
    for name in ("core", "01_核心", "01_core"):
        p = os.path.join(root, name)
        if os.path.isdir(p):
            return p
    link = os.path.join(root, "c")
    if os.path.isdir(link):
        return os.path.realpath(link)
    return os.path.join(root, "core")


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, _core_dir(ROOT))

import notify  # noqa: E402

FAIL = []


def ok(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        FAIL.append(msg)


class Recorder(object):
    def __init__(self):
        self.shown = []
        self.beeps = []
        self.logs = []
        self._old = {}

    def __enter__(self):
        self._old = {"_show": notify._show, "_beep": notify._beep, "_log": notify._log}
        notify._show = lambda kind, title, status, detail="": self.shown.append((kind, title, status, detail))
        notify._beep = lambda kind: self.beeps.append(kind)
        notify._log = lambda msg: self.logs.append(msg)
        with notify._lock:
            notify._pending["done"] = []
            notify._pending["fail"] = []
            notify._DEDUP.clear()
            notify._LAST_DETAIL[0] = ""
        return self

    def __exit__(self, *a):
        for k, v in self._old.items():
            setattr(notify, k, v)
        return False

    def reset(self):
        with notify._lock:
            notify._pending["done"] = []
            notify._pending["fail"] = []
            notify._DEDUP.clear()
            notify._LAST_DETAIL[0] = ""
        self.shown[:] = []
        self.beeps[:] = []
        self.logs[:] = []


def main():
    print("① 只响铃不弹窗（默认攒批）")
    with Recorder() as R:
        cfg = {"notify_toast": False, "notify_sound": True, "notify_quiet": True}
        notify.notify("done", cfg, name="甲.mp4")
        ok(not R.shown and not R.beeps, "notify 时先不弹/不响（等本轮结束）")
        notify.flush(cfg)
        ok(not R.shown, "关弹窗 → 不弹卡片")
        ok(R.beeps == ["done"], "开提示音 → 本轮结束响铃：%r" % R.beeps)

    print("② 只弹卡片不响铃")
    R.reset()
    with R:
        cfg = {"notify_toast": True, "notify_sound": False, "notify_quiet": True}
        notify.notify("fail", cfg, name="乙.mp4", detail="写入失败")
        notify.flush(cfg)
        ok(len(R.shown) == 1 and R.shown[0][0] == "fail", "弹一张失败卡片：%r" % R.shown)
        ok(R.shown and R.shown[0][3] == "写入失败", "失败原因带在卡片上")
        ok(not R.beeps, "关提示音 → 不响铃")

    print("③ 两个都关 → 完全静默")
    R.reset()
    with R:
        cfg = {"notify_toast": False, "notify_sound": False, "notify_quiet": True}
        r = notify.notify("done", cfg, name="丙.mp4")
        notify.flush(cfg)
        ok(r is False, "直接返回未发送")
        ok(not R.shown and not R.beeps and not R.logs, "不弹、不响、不写本轮结束日志")

    print("④ 非攒批：立即提示，flush 不重复")
    R.reset()
    with R:
        cfg = {"notify_toast": True, "notify_sound": True, "notify_quiet": False}
        notify.notify("done", cfg, name="丁.mp4")
        ok(len(R.shown) == 1 and R.beeps == ["done"], "立即弹一次并响一次")
        notify.flush(cfg)
        ok(len(R.shown) == 1 and R.beeps == ["done"], "flush 不重复提示")

    print("⑤ 多个完成攒成一张汇总卡")
    R.reset()
    with R:
        cfg = {"notify_toast": True, "notify_sound": True, "notify_quiet": True}
        notify.notify("done", cfg, name="A.mp4")
        notify.notify("done", cfg, name="B.mp4")
        notify.flush(cfg)
        ok(len(R.shown) == 1 and "2" in R.shown[0][1], "只弹一张汇总卡：%r" % R.shown)
        ok(R.beeps == ["done"], "只响一次")

    print()
    if FAIL:
        print("失败 %d 项：" % len(FAIL))
        for f in FAIL:
            print("  - " + f)
        return 1
    print("全部通过 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
