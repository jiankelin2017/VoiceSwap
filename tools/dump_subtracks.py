# -*- coding: utf-8 -*-
"""只读：dump 当前时间线所有字幕轨的条目（条数/起止/文本）。"""
import os
import sys

MOD = (r"C:\ProgramData\Blackmagic Design\DaVinci Resolve"
       r"\Support\Developer\Scripting\Modules")
if MOD not in sys.path:
    sys.path.append(MOD)
import DaVinciResolveScript as dvr

r = dvr.scriptapp("Resolve")
proj = r.GetProjectManager().GetCurrentProject()
tl = proj.GetCurrentTimeline()
print("时间线:", tl.GetName(), "fps", tl.GetSetting("timelineFrameRate"))
n = 0
try:
    n = tl.GetTrackCount("subtitle") or 0
except Exception:
    pass
print("字幕轨数:", n)
for i in range(1, n + 1):
    name = ""
    en = None
    try:
        name = tl.GetTrackName("subtitle", i) or ""
    except Exception:
        pass
    try:
        en = tl.GetIsTrackEnabled("subtitle", i)
    except Exception:
        pass
    items = []
    try:
        items = tl.GetItemListInTrack("subtitle", i) or []
    except Exception as e:
        print("  轨%d 读取失败: %s" % (i, e))
    print("\n轨 S%d  名称=%r  启用=%s  条目=%d"
          % (i, name, en, len(items)))
    for it in items[:6]:
        try:
            s = int(round(float(it.GetStart())))
            e = int(round(float(it.GetEnd())))
        except Exception:
            s = e = -1
        nm = ""
        try:
            nm = it.GetName() or ""
        except Exception:
            pass
        print("   %5d~%-5d  %s" % (s, e, nm[:40]))
    if len(items) > 6:
        print("   ...（共 %d 条）" % len(items))
