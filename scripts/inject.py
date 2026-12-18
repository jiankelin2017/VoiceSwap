# -*- coding: utf-8 -*-
"""把一个已有的 SRT 写进 Resolve 的转录库（不跑识别）。

    python inject.py --srt 鞋子视频.srt
    python inject.py --srt x.srt --dry-run

用途：你手上已经有 SRT（比如旧插件产的、或者别处调好的），
只想把它灌进 Resolve 的「文本」面板用来剪。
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
import transcription  # noqa: E402


def log(msg):
    print("%s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def main():
    ap = argparse.ArgumentParser(description="把 SRT 写进 Resolve 转录库")
    ap.add_argument("--srt", required=True)
    ap.add_argument("--dry-run", action="store_true",
                    help="只解析并校验，不写 Resolve（不连接也能校验）")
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

    if args.dry_run:
        fps = resolve_io.timeline_fps(tl)
        cues = transcription.parse_srt(args.srt, fps)
        clips = transcription.timeline_clips(tl)
        mapped, skipped = transcription.map_to_source(cues, clips)
        media = None
        if clips:
            try:
                c0 = (transcription.clip_at(clips, cues[0][0]) if cues
                      else clips[0]) or clips[0]
                media = c0["item"].GetMediaPoolItem()
            except Exception:
                media = None
        base_frame = transcription.media_start_frame(media, fps)
        doc = transcription.build_doc(mapped, fps, base_frame=base_frame)
        issues = transcription.validate(doc, fps)
        log("dry-run：%d 条 cue → %d 段 / %d 词，剔除 %d 条"
            % (len(cues), len(doc["segments"]),
               sum(len(s["words"]) for s in doc["segments"]), skipped))
        if issues:
            log("结构问题：%r" % (issues[:5],))
            return 4
        log("结构校验通过（未写入）")
        return 0

    res = transcription.inject(mp, tl, args.srt, log=log)
    if res.get("ok"):
        log("写入成功：%d 段 / %d 词（素材=%s）"
            % (res["segments"], res["words"], res["media"]))
        return 0
    log("写入失败：%s" % (res.get("err") or res.get("note") or "未知原因"))
    return 4


if __name__ == "__main__":
    sys.exit(main())
