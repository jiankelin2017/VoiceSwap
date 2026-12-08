# -*- coding: utf-8 -*-
"""清理 P15_spike 测试时间线并列出当前时间线。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "01_核心"))
import resolve_io  # noqa: E402

rs = resolve_io.connect()
proj, tl, mp = resolve_io.ctx(rs)
names = []
for i in range(1, (proj.GetTimelineCount() or 0) + 1):
    t = proj.GetTimelineByIndex(i)
    if t:
        names.append(t.GetName())
print("timelines:", names)
victims = []
for i in range(1, (proj.GetTimelineCount() or 0) + 1):
    t = proj.GetTimelineByIndex(i)
    if t and t.GetName().startswith("P15_spike"):
        victims.append(t)
if victims:
    try:
        proj.SetCurrentTimeline(victims[0] if tl is None else tl)
    except Exception:
        pass
    print("delete:", mp.DeleteTimelines(victims))
else:
    print("no leftover")
