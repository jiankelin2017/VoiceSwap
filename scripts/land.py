# -*- coding: utf-8 -*-
"""把一份 SRT 落到当前时间线的 VoiceSwap 字幕轨上。

    python land.py --srt D:\\VoiceSwap\\output\\output.srt
    python land.py --srt x.srt --dry-run     # 只检查，不落

落轨用官方通道（ImportMedia + AppendToTimeline），切行在识别时由
voiceswap.py --chars N 控制（按字符数，不是字节）。
"""
import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# 程序目录：标准安装是 <根>\core，开发布局是 c 这个 junction（多半指向 01_核心）
_ROOT = os.path.dirname(HERE)
CORE = next((os.path.realpath(os.path.join(_ROOT, n)) for n in ("core", "c")
             if os.path.isdir(os.path.join(_ROOT, n))),
            os.path.join(_ROOT, "core"))
sys.path.insert(0, CORE)

import resolve_io  # noqa: E402
import land as LAND  # noqa: E402
import transcription as TR  # noqa: E402


def log(msg):
    print("%s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def main():
    ap = argparse.ArgumentParser(description="落到 VoiceSwap 字幕轨")
    ap.add_argument("--srt", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not os.path.exists(args.srt):
        log("找不到 SRT：%s" % args.srt)
        return 2

    rs = resolve_io.connect(log=log)
    if not rs:
        return 3
    proj, tl, mp = resolve_io.ctx(rs)
    if not tl:
        log("当前没有打开的时间线")
        return 3
    fps = resolve_io.timeline_fps(tl)
    cues = TR.parse_srt(args.srt, fps)
    log("时间线：%s（fps %.2f），SRT %d 条，首条 %.2fs / 末条 %.2fs"
        % (tl.GetName(), fps, len(cues),
           (cues[0][0] / fps) if cues else 0, (cues[-1][1] / fps) if cues else 0))
    if args.dry_run:
        log("dry-run：不落轨")
        return 0

    first_frame = LAND.absolute_first_frame(tl, cues[0][0] if cues else 0)
    log("落点目标：%d 帧（时间线起点 %d + SRT 首条 %d）"
        % (first_frame, tl.GetStartFrame(), cues[0][0] if cues else 0))
    res = LAND.land(mp, tl, args.srt, first_frame=first_frame,
                    log=log, expect=len(cues))
    if not res.get("ok"):
        log("落轨失败：%s" % res.get("err"))
        return 4
    log("已落轨：S%d 共 %d 条（本次追加 %d 条）"
        % (res["track"], res["total"], res["placed"]))
    if res.get("short"):
        log("⚠ SRT %d 条里丢了 %d 条（Resolve 吞掉了零长/重叠的条目）"
            % (len(cues), res["short"]))
    if res.get("shift_err"):
        log("⚠ " + res["shift_err"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
