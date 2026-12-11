# -*- coding: utf-8 -*-
"""只读：dump 当前时间线第一个片段素材的转录结构。不写、不改任何东西。

用 ResolvePython.exe 跑（Resolve 自带），因为它有 DaVinciResolveScript。
输出 JSON 到同目录 dump_tr.json（纯 ASCII 路径）。
"""
import json
import os
import sys

MOD = (r"C:\ProgramData\Blackmagic Design\DaVinci Resolve"
       r"\Support\Developer\Scripting\Modules")
if MOD not in sys.path:
    sys.path.append(MOD)

try:
    import DaVinciResolveScript as dvr
except Exception as e:
    print("IMPORT_FAIL: %s: %s" % (type(e).__name__, e))
    sys.exit(2)

resolve = dvr.scriptapp("Resolve")
if not resolve:
    print("NO_RESOLVE")
    sys.exit(3)

pm = resolve.GetProjectManager()
proj = pm.GetCurrentProject()
if not proj:
    print("NO_PROJECT")
    sys.exit(4)
print("PROJECT:", proj.GetName())

tl = proj.GetCurrentTimeline()
if not tl:
    print("NO_TIMELINE")
    sys.exit(5)
print("TIMELINE:", tl.GetName())
try:
    print("FPS:", tl.GetSetting("timelineFrameRate"))
except Exception:
    pass

mp = proj.GetMediaPool()

# 收集时间线上的视频片段（去重素材）
seen, clips = set(), []
n = 0
try:
    n = tl.GetTrackCount("video") or 0
except Exception:
    n = 0
for i in range(1, n + 1):
    for it in (tl.GetItemListInTrack("video", i) or []):
        mi = None
        try:
            mi = it.GetMediaPoolItem()
        except Exception:
            pass
        if not mi:
            continue
        try:
            key = mi.GetUniqueId()
        except Exception:
            key = mi.GetName()
        if key in seen:
            continue
        seen.add(key)
        info = {"name": mi.GetName(), "item_start": None, "item_end": None,
                "segs": [], "n_words": 0, "err": ""}
        try:
            info["item_start"] = int(round(float(it.GetStart())))
            info["item_end"] = int(round(float(it.GetEnd())))
        except Exception:
            pass
        try:
            tr = mi.GetTranscription() or {}
        except Exception as e:
            info["err"] = "GetTranscription: %s" % e
            tr = {}
        # ★ 时间线媒体项的转录可能只在 GetTranscription(True) 里可见
        #   （项目里 _readback_segments 实测过两种读法各能看到一部分）
        if not (tr.get("segments") or []):
            for args in ((True,), ()):
                try:
                    tr2 = it.GetTranscription(*args) or {}
                except TypeError:
                    continue
                except Exception:
                    continue
                if tr2.get("segments"):
                    tr = tr2
                    info["via"] = "item%s" % ("(True)" if args else "")
                    break
        segs = tr.get("segments") or []
        info["lang"] = tr.get("language") or ""
        for s in segs:
            ws = s.get("words") or []
            info["n_words"] += len(ws)
            info["segs"].append({
                "start": s.get("start"), "end": s.get("end"),
                "speaker": s.get("speaker") or "",
                "text": s.get("text") or "",
                "n_words": len(ws),
                "w0": (ws[0].get("text") if ws else ""),
                "w1": (ws[-1].get("text") if ws else ""),
            })
        clips.append(info)

out = {"project": proj.GetName(), "timeline": tl.GetName(), "clips": clips}
dst = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dump_tr.json")
with open(dst, "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=1)

print("CLIPS:", len(clips))
for c in clips:
    spk = sorted({s["speaker"] for s in c["segs"] if s["speaker"]})
    chars = sum(len(s["text"]) for s in c["segs"])
    print("  - %-30s 段=%-4d 词=%-5d 字=%-5d speaker=%s err=%s"
          % (c["name"][:30], len(c["segs"]), c["n_words"], chars,
             ",".join(spk) or "-", c["err"] or "-"))
    for s in c["segs"][:4]:
        print("      %s~%s %-4s %s" % (s["start"], s["end"], s["speaker"] or "-",
                                       (s["text"] or "")[:40]))
print("DUMP:", dst)
