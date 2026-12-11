# -*- coding: utf-8 -*-
"""触发官方转录并轮询到完成，然后 dump 结构。会写转录（不改画面）。"""
import json
import os
import sys
import time

MOD = (r"C:\ProgramData\Blackmagic Design\DaVinci Resolve"
       r"\Support\Developer\Scripting\Modules")
if MOD not in sys.path:
    sys.path.append(MOD)
import DaVinciResolveScript as dvr

r = dvr.scriptapp("Resolve")
proj = r.GetProjectManager().GetCurrentProject()
tl = proj.GetCurrentTimeline()
mi = None
for i in range(1, (tl.GetTrackCount("video") or 0) + 1):
    for it in (tl.GetItemListInTrack("video", i) or []):
        if it.GetMediaPoolItem():
            mi = it.GetMediaPoolItem()
            break
    if mi:
        break
if not mi:
    print("NO_CLIP")
    sys.exit(1)

print("speakerDetection =", proj.GetSetting("speakerDetection"))
print("clip:", mi.GetName())

tr = mi.GetTranscription() or {}
if not (tr.get("segments") or []):
    t0 = time.time()
    try:
        ok = mi.TranscribeAudio()
    except Exception as e:
        print("TranscribeAudio 异常:", type(e).__name__, e)
        ok = False
    print("TranscribeAudio ->", ok, "(%.1fs)" % (time.time() - t0))
    for i in range(180):
        try:
            st = proj.GetTranscribeAudioStatus()
        except Exception as e:
            st = "ERR %s" % e
        if i % 5 == 0:
            print("  [%3ds] status=%s" % (int(time.time() - t0), st))
        s = str(st).lower()
        if s in ("complete", "completed", "done", "failed", "error", "cancelled"):
            break
        time.sleep(2)

tr = mi.GetTranscription() or {}
segs = tr.get("segments") or []
print("段=%d 词=%d 字=%d" % (
    len(segs),
    sum(len(s.get("words") or []) for s in segs),
    sum(len(s.get("text") or "") for s in segs)))
out = {"clip": mi.GetName(), "path": mi.GetClipProperty("File Path"),
       "tl_fps": tl.GetSetting("timelineFrameRate"),
       "clip_fps": mi.GetClipProperty("FPS"),
       "segments": segs}
dst = os.path.join(os.path.dirname(os.path.abspath(__file__)), "official_tr.json")
with open(dst, "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=1)
print("DUMP:", dst)
for s in segs[:6]:
    print("  %s~%s %-4s %s" % (s.get("start"), s.get("end"),
                               s.get("speaker") or "-",
                               (s.get("text") or "")[:44]))
