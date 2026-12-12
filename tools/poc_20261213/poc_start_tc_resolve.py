# -*- coding: utf-8 -*-
"""Start TC 真机 PoC：在 01:00:00:00 与 00:00:00:00 两条时间线上落同一份 0 基 SRT。

要回答三件事：
  1. AppendToTimeline 之后，字幕实际落在时间线起点（90000 帧）还是 0 帧？
  2. 现在 land.py 的 first_frame=0 会不会把正确落点又搬回 0？
  3. 修法：first_frame 是否应加 Timeline.GetStartFrame()？

只建临时工程/时间线，不动用户现有工程。
"""
import json
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
CORE = os.path.join(ROOT, "core")
sys.path.insert(0, CORE)

import resolve_io  # noqa: E402
import land as LAND  # noqa: E402
import transcription as TR  # noqa: E402

MEDIA = os.path.join(HERE, "media", "test.mp4")
SRT = os.path.join(HERE, "media", "test.srt")
OUT = os.path.join(HERE, "out", "start_tc.json")


def log(m):
    print(m, flush=True)


def first_item(tl, track):
    items = tl.GetItemListInTrack("subtitle", track) or []
    if not items:
        return None
    it = items[0]
    try:
        return {"start": int(round(float(it.GetStart()))),
                "end": int(round(float(it.GetEnd()))),
                "name": it.GetName()}
    except Exception as e:
        return {"err": "%s: %s" % (type(e).__name__, e)}


def raw_land(mp, tl, logf):
    """复刻 land.py 的落轨步骤，但先不 MoveItems，观察原始落点。"""
    target, created = LAND._ensure_track(tl, logf)
    n = tl.GetTrackCount("subtitle") or 0
    before = {}
    for i in range(1, n + 1):
        try:
            before[i] = bool(tl.GetIsTrackEnabled("subtitle", i))
        except Exception:
            before[i] = True
    try:
        for i in range(1, n + 1):
            try:
                tl.SetTrackEnable("subtitle", i, i == target)
            except Exception:
                pass
        start_tc = tl.GetStartTimecode()
        tl.SetCurrentTimecode(start_tc)
        time.sleep(0.2)
        got = mp.ImportMedia([SRT]) or []
        added = mp.AppendToTimeline([{"mediaPoolItem": got[0]}]) if got else []
        items = tl.GetItemListInTrack("subtitle", target) or []
        return {
            "track": target, "created": created,
            "start_tc": start_tc, "start_frame": tl.GetStartFrame(),
            "imported": bool(got), "appended": len(added or []),
            "count": len(items), "first": first_item(tl, target),
            "all_starts": [int(round(float(x.GetStart()))) for x in items][:5],
        }
    finally:
        for i, v in before.items():
            try:
                tl.SetTrackEnable("subtitle", i, v)
            except Exception:
                pass


def build_timeline(mp, name, tc, clip):
    tl = mp.CreateEmptyTimeline(name, tc)
    if tl is None:
        raise RuntimeError("CreateEmptyTimeline 失败：%s" % name)
    if not mp.AppendToTimeline([{"mediaPoolItem": clip, "startFrame": 0,
                                 "endFrame": 299}]):
        raise RuntimeError("AppendToTimeline 失败：%s" % name)
    return tl


def main():
    rs = resolve_io.connect(log=log)
    if not rs:
        raise SystemExit("连不上 Resolve：%s" % resolve_io.LAST_ERROR)
    pm = rs.GetProjectManager()
    name = "VoiceSwap_PoC_TC_" + time.strftime("%H%M%S")
    proj = pm.CreateProject(name)
    if proj is None:
        proj = pm.GetCurrentProject()
        log("CreateProject 返回 None，沿用当前工程：%s" % (proj.GetName() if proj else None))
    else:
        log("已建临时工程：%s" % name)
    proj.SetSetting("timelineFrameRate", "25")
    proj.SetSetting("timelinePlaybackFrameRate", "25")
    mp = proj.GetMediaPool()
    try:
        mp.SetCurrentFolder(mp.GetRootFolder())
    except Exception:
        pass
    clips = mp.ImportMedia([MEDIA]) or []
    if not clips:
        raise SystemExit("导入测试素材失败")
    clip = clips[0]
    fps = 25.0

    out = {"project": proj.GetName(), "media": MEDIA, "srt": SRT,
           "fps": fps, "cases": []}

    for label, tc in (("zero", "00:00:00:00"), ("one_hour", "01:00:00:00")):
        tl = build_timeline(mp, "PoC_%s_%s" % (label, time.strftime("%H%M%S")),
                            tc, clip)
        proj.SetCurrentTimeline(tl)
        time.sleep(0.3)
        case = {"label": label, "timeline": tl.GetName(),
                "requested_tc": tc, "start_tc": tl.GetStartTimecode(),
                "start_frame": tl.GetStartFrame()}
        log("== %s: start_tc=%s start_frame=%s"
            % (label, case["start_tc"], case["start_frame"]))
        case["raw"] = raw_land(mp, tl, log)
        log("   raw first=%s count=%s"
            % (case["raw"].get("first"), case["raw"].get("count")))

        cues = TR.parse_srt(SRT, fps)
        # 当前行为：first_frame=0
        case["land_current"] = LAND.land(mp, tl, SRT, first_frame=0,
                                         log=log, expect=len(cues))
        case["land_current_first"] = first_item(tl, case["land_current"].get("track", 1))
        # 假设修法：first_frame = 时间线起点 + SRT 首条
        fix = int(tl.GetStartFrame()) + (cues[0][0] if cues else 0)
        case["land_fix"] = LAND.land(mp, tl, SRT, first_frame=fix,
                                     log=log, expect=len(cues))
        case["land_fix_first"] = first_item(tl, case["land_fix"].get("track", 1))
        case["expected_fix_start"] = fix
        log("   current first=%s  fix(%d) first=%s"
            % (case.get("land_current_first"), fix, case.get("land_fix_first")))
        out["cases"].append(case)

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    log("写出：%s" % OUT)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise SystemExit(1)
