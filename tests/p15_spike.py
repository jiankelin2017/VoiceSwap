# -*- coding: utf-8 -*-
"""P1.5 真机 spike：在一条【复制出来的】时间线上模拟"剪掉中间一段"，
验证重计时能不能把字幕重新对回去。测完删除测试时间线，不动原时间线。

    python p15_spike.py --srt <源时间SRT>
"""
import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "01_核心"))

import resolve_io  # noqa: E402
import transcription as TR  # noqa: E402
import retime  # noqa: E402

TEST_NAME = "P15_spike"
CUT_AT = 5000          # 前段裁到这里
RESUME_AT = 6000       # 后段从源 6000 接回来，中间留 1000 帧空隙


def wait_clips(tl, timeout=6.0):
    """复制/追加后时间线要一点时间才把条目读出来。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        c = resolve_io.video_clips(tl)
        if c:
            return c
        time.sleep(0.3)
    return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--srt", required=True)
    args = ap.parse_args()

    rs = resolve_io.connect()
    if not rs:
        return 2
    proj, tl, mp = resolve_io.ctx(rs)
    if not tl:
        print("没有打开的时间线")
        return 2
    orig = tl.GetName()
    fps = resolve_io.timeline_fps(tl)
    print("原时间线：%s（fps %.2f）" % (orig, fps))

    dup = tl.DuplicateTimeline(TEST_NAME)
    if not dup:
        print("复制时间线失败")
        return 3
    proj.SetCurrentTimeline(dup)
    time.sleep(0.8)
    cur = proj.GetCurrentTimeline()   # 切换后必须重新取句柄，旧对象会失效
    print("已复制为：%s" % cur.GetName())

    try:
        clips = wait_clips(cur)
        if len(clips) != 1:
            print("测试要求单片段时间线，实际 %d 个" % len(clips))
            return 3
        item = clips[0]["item"]
        mi = item.GetMediaPoolItem()
        src_end = int(round(float(item.GetSourceEndFrame() or 0)))
        print("原片段：rec %d~%d，源 %d~%d"
              % (clips[0]["rec0"], clips[0]["rec1"], clips[0]["src0"], src_end))

        # ① 前段裁到 CUT_AT
        print("SetEnd(%d) → %s" % (CUT_AT, item.SetEnd(CUT_AT)))

        # ② 从源 RESUME_AT 接回后段
        added = mp.AppendToTimeline([{
            "mediaPoolItem": mi,
            "startFrame": RESUME_AT,
            "endFrame": src_end,
            "recordFrame": RESUME_AT,
        }])
        print("AppendToTimeline → %d 条" % (len(added or [])))
        time.sleep(0.5)

        # ③ 如果 Resolve 把它紧贴在前段后面（忽略 recordFrame），用 SetPosition 拉开空隙
        items = cur.GetItemListInTrack("video", 1) or []
        tail = None
        for it in items:
            if int(round(float(it.GetStart() or 0))) > 0 and it is not item:
                tail = it
        if tail is not None:
            st = int(round(float(tail.GetStart() or 0)))
            if st < RESUME_AT:
                moved = tail.SetPosition({"startFrame": RESUME_AT})
                print("后段原本落在 %d，SetPosition(%d) → %s" % (st, RESUME_AT, moved))

        clips2 = wait_clips(cur)
        print("剪后片段：")
        for c in clips2:
            print("   rec %d~%d  源 %d  speed %.1f%%"
                  % (c["rec0"], c["rec1"], c["src0"], c["speed"]))

        # ④ 重计时
        cues = TR.parse_srt(args.srt, fps)
        rec, src_kept, st = retime.retime_cues(cues, TR.timeline_clips(cur), fps)
        print("\n源字幕 %d 条 → 保留 %d / 丢弃 %d / 被剪断 %d"
              % (len(cues), st["kept"], st["dropped"], st["split"]))

        holes = []
        for a, b in zip(clips2, clips2[1:]):
            if b["rec0"] > a["rec1"]:
                holes.append((a["rec1"], b["rec0"]))
        print("空隙：%r" % (holes,))
        fully = sum(1 for c in cues
                    if any(h0 <= c[0] and c[1] <= h1 for h0, h1 in holes))
        print("完全落在空隙里的：%d 条（必须全丢）；被丢弃 %d 条"
              % (fully, st["dropped"]))

        def covered(frame):
            return any(c["rec0"] <= frame < c["rec1"] for c in clips2)

        bad = [c for c in rec if not covered(c[0])]
        bad_start = sum(1 for c in rec
                        if any(h0 <= c[0] < h1 for h0, h1 in holes))
        print("剪后字幕落点不在任何片段里的：%d 条" % len(bad))
        print("剪后仍有字幕起始于空隙的：%d 条（必须为 0）" % bad_start)

        # 抽 3 条剪后字幕
        for s, e, t in rec[:3]:
            print("   样例 %.2fs~%.2fs  %s" % (s / fps, e / fps, t[:20]))

        ok_all = (st["dropped"] >= fully) and bad_start == 0 and not bad and st["kept"] > 0
        print("\nP1.5 spike：%s" % ("通过" if ok_all else "有问题"))
        return 0 if ok_all else 4
    finally:
        try:
            proj.SetCurrentTimeline(tl)
        except Exception:
            pass
        try:
            print("删除测试时间线：%s" % mp.DeleteTimelines([cur]))
        except Exception as e:
            print("删除测试时间线失败（请手动删）：%s" % e)


if __name__ == "__main__":
    sys.exit(main())
