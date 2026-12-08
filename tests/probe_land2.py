# -*- coding: utf-8 -*-
"""找出"让字幕落到时间线起点"的正确做法（在复制副本上试，试完删除）。

变体：
  A. AppendToTimeline 带 recordFrame=0
  B. AppendToTimeline 不带 → 再 MoveItems 整体平移回 0
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "01_核心"))
import resolve_io  # noqa: E402
import land as LAND  # noqa: E402

NAME = "LAND_probe2"
SRT = os.path.join(ROOT, "output", "output.srt")


def first_start(tl, track):
    items = tl.GetItemListInTrack("subtitle", track) or []
    if not items:
        return None, 0
    return int(round(float(items[0].GetStart()))), len(items)


def main():
    rs = resolve_io.connect()
    proj, tl, mp = resolve_io.ctx(rs)
    dup = tl.DuplicateTimeline(NAME)
    proj.SetCurrentTimeline(dup)
    time.sleep(1.0)
    cur = proj.GetCurrentTimeline()
    try:
        track, created = LAND._ensure_track(cur, log=print)
        print("track:", track, "created:", created)
        n = cur.GetTrackCount("subtitle") or 0
        for i in range(1, n + 1):
            try:
                cur.SetTrackEnable("subtitle", i, i == track)
            except Exception:
                pass
        try:
            cur.SetCurrentTimecode(cur.GetStartTimecode())
        except Exception:
            pass

        got = mp.ImportMedia([SRT]) or []
        item = got[0]

        # A：带 recordFrame
        added = mp.AppendToTimeline([{"mediaPoolItem": item, "recordFrame": 0}]) or []
        time.sleep(0.5)
        fsA, cntA = first_start(cur, track)
        print("A recordFrame=0 → 首条 %s，%d 条，返回 %d" % (fsA, cntA, len(added)))

        # 清掉
        old = cur.GetItemListInTrack("subtitle", track) or []
        if old:
            cur.DeleteClips(old, False)
        time.sleep(0.5)

        # B：不带 recordFrame，然后整体平移
        added2 = mp.AppendToTimeline([{"mediaPoolItem": item}]) or []
        time.sleep(0.5)
        fsB, cntB = first_start(cur, track)
        print("B 裸追加 → 首条 %s，%d 条" % (fsB, cntB))
        items = cur.GetItemListInTrack("subtitle", track) or []
        if items and fsB:
            moved = cur.MoveItems(items, {"startFrame": 0})
            time.sleep(0.5)
            fsB2, cntB2 = first_start(cur, track)
            print("B MoveItems→0：%s，首条 %s，%d 条" % (moved, fsB2, cntB2))
    finally:
        try:
            proj.SetCurrentTimeline(tl)
        except Exception:
            pass
        try:
            print("删除副本：%s" % mp.DeleteTimelines([cur]))
        except Exception as e:
            print("删除副本失败：%s" % e)


if __name__ == "__main__":
    main()
