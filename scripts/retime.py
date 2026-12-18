# -*- coding: utf-8 -*-
"""重计时：剪完之后把字幕重新对到时间线上。

    python retime.py --srt output_ours.srt                # 出 *_retimed.srt
    python retime.py --srt output_ours.srt --inject       # 同时重建 Resolve 转录
    python retime.py --srt output_ours.srt --dry-run      # 只统计，不落盘

输入 SRT 必须是**源时间**（识别时对素材文件跑出来的那份）。
输出 SRT 是**时间线时间**，可直接落轨。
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
import tctime as _TC  # noqa: E402
import transcription as TR  # noqa: E402
import retime  # noqa: E402
import land as LAND  # noqa: E402


def log(msg):
    print("%s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def main():
    ap = argparse.ArgumentParser(description="按剪完的时间线重计时字幕")
    ap.add_argument("--srt", required=True, help="源时间的 SRT")
    ap.add_argument("--out", help="输出 SRT（默认 <名字>_retimed.srt）")
    ap.add_argument("--inject", action="store_true", help="同时重建 Resolve 转录")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写文件")
    ap.add_argument("--land", action="store_true", help="把重计时后的字幕直接落轨")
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
    df = bool(TR.drop_frame_of(tl) or TR.drop_frame_of(proj))
    clips = TR.all_timeline_clips(tl)
    log("时间线：%s（fps %.2f，%d 个音视频片段，DF=%s）"
        % (tl.GetName(), fps, len(clips), "是" if df else "否"))
    if not clips:
        log("时间线上没有可用的音视频片段")
        return 3

    cues = TR.parse_srt(args.srt, fps)
    if not cues:
        log("SRT 里没有可用条目")
        return 2
    rec, src_kept, stats = retime.retime_cues(cues, clips, fps)
    total = _TC.frame_to_seconds(cues[-1][1], fps) if cues else 0
    log("源字幕 %d 条（到 %.1f 秒）→ 保留 %d 条，丢弃 %d 条，被剪断 %d 条"
        % (len(cues), total, stats["kept"], stats["dropped"], stats["split"]))
    if not rec:
        log("没有任何字幕留在时间线上 —— 检查是不是传错了 SRT（要源时间的）")
        return 4

    out = args.out or os.path.join(
        os.path.dirname(args.srt),
        os.path.splitext(os.path.basename(args.srt))[0] + "_retimed.srt")
    if args.dry_run:
        log("dry-run：不写文件（否则输出 %s）" % out)
    else:
        n = retime.write_srt(rec, out, fps)
        log("已写出：%s（%d 条）" % (out, n))

    if args.land and not args.dry_run:
        first_frame = LAND.absolute_first_frame(tl, rec[0][0])
        rl = LAND.land(mp, tl, out, first_frame=first_frame, log=log,
                      expect=len(rec))
        if rl.get("ok"):
            log("已落轨：S%d 共 %d 条" % (rl["track"], rl["total"]))
            if rl.get("short"):
                log("⚠ 丢了 %d 条（Resolve 吞掉了零长/重叠的条目）"
                    % rl["short"])
            if rl.get("shift_err"):
                log("⚠ " + rl["shift_err"])
        else:
            log("落轨失败：%s" % rl.get("err"))
            return 6

    # ★ dry-run 只统计、不写盘，更不许改 Resolve。
    #   以前 --dry-run --inject 照样重建了转录 —— 干跑一次就把
    #   用户的转录改掉了，这是 dry-run 最不该有的副作用。
    if args.inject and args.dry_run:
        log("dry-run：不重建 Resolve 转录")
    elif args.inject:
        media = None
        try:
            media = clips[0]["item"].GetMediaPoolItem()
        except Exception:
            media = None
        # ★ src_kept 是源 SRT 的 0 基源帧；写转录按素材 Start TC 平移
        base_frame = (TR.media_start_frame(media, fps, df)
                      if media is not None else 0)
        doc = retime.build_doc(src_kept, fps, base_frame=base_frame,
                               drop_frame=df)
        res = TR.inject_doc(mp, tl, doc, fps, backup_key=args.srt,
                            media=media, skipped=stats["dropped"], log=log,
                            drop_frame=df)
        if res.get("ok"):
            log("转录已重建：%d 段 / %d 词" % (res["segments"], res["words"]))
        else:
            log("转录重建失败：%s" % (res.get("err") or res.get("note") or "未知"))
            return 5
    return 0


if __name__ == "__main__":
    sys.exit(main())
