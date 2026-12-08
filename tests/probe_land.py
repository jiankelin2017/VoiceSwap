# -*- coding: utf-8 -*-
"""验证落轨：在复制出来的时间线上落 SRT，检查条数/首尾时间；测完删副本。"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "01_核心"))
import resolve_io  # noqa: E402
import land as LAND  # noqa: E402
import transcription as TR  # noqa: E402

NAME = "LAND_probe"


def main():
    srt = sys.argv[1]
    rs = resolve_io.connect()
    proj, tl, mp = resolve_io.ctx(rs)
    fps = resolve_io.timeline_fps(tl)
    cues = TR.parse_srt(srt, fps)
    print("原时间线：%s  素材：%s" % (tl.GetName(), "?"))
    print("SRT：%d 条，首条 %.2fs，末条 %.2fs"
          % (len(cues), cues[0][0] / fps, cues[-1][1] / fps))

    try:
        proj.DeleteTimeline(NAME)
    except Exception:
        pass
    dup = tl.DuplicateTimeline(NAME)
    if not dup:
        print("复制失败")
        return 2
    proj.SetCurrentTimeline(dup)
    time.sleep(1.0)
    cur = proj.GetCurrentTimeline()
    try:
        res = LAND.land(mp, cur, srt, log=print)
        print("结果：%r" % (res,))
        n = cur.GetTrackCount("subtitle") or 0
        print("字幕轨数：%d" % n)
        for i in range(1, n + 1):
            items = cur.GetItemListInTrack("subtitle", i) or []
            print("  S%d（%s）：%d 条" % (i, cur.GetTrackName("subtitle", i), len(items)))
            if items:
                print("     首 %s ~ %s  %r" % (items[0].GetStart(), items[0].GetEnd(),
                                               (items[0].GetName() or "")[:24]))
                print("     末 %s ~ %s  %r" % (items[-1].GetStart(), items[-1].GetEnd(),
                                               (items[-1].GetName() or "")[:24]))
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
