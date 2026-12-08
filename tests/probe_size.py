# -*- coding: utf-8 -*-
"""诊断：SetTranscription 返回 False 是不是"词太多"。

用累积前缀二分，找到能成功的最大段数；再试 2 字/词 的版本。
注意：每次成功都会覆盖当前转录（前缀），最后会尝试写一份完整版。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "01_核心"))
import resolve_io  # noqa: E402
import transcription as TR  # noqa: E402

SRT = os.path.join(ROOT, "output", "output.srt")


def try_write(media, doc):
    try:
        return bool(media.SetTranscription(doc))
    except Exception as e:
        print("   异常:", e)
        return False


def main():
    rs = resolve_io.connect()
    proj, tl, mp = resolve_io.ctx(rs)
    fps = resolve_io.timeline_fps(tl)
    clips = TR.timeline_clips(tl)
    media = clips[0]["item"].GetMediaPoolItem()
    print("media:", media.GetName(), "fps:", fps, "clips:", len(clips))

    cues = TR.parse_srt(SRT, fps)
    print("cues:", len(cues))
    doc = TR.build_doc(cues, fps)          # tokenize=True（单字）
    segs = doc["segments"]
    words = sum(len(s["words"]) for s in segs)
    print("单字版：%d 段 / %d 词" % (len(segs), words))

    # 累积前缀
    last_ok = 0
    for k in (10, 20, 50, 100, 200, 400, 600, 856):
        if k > len(segs):
            break
        d = {"language": doc["language"], "segments": segs[:k]}
        ok = try_write(media, d)
        print("  前缀 %3d 段（%5d 词）→ %s"
              % (k, sum(len(s["words"]) for s in d["segments"]), ok))
        if ok:
            last_ok = k
        else:
            break
    print("最大成功前缀：%d 段" % last_ok)

    # 2 字/词的完整版
    def build_two(cues, fps):
        cues2 = []
        for s, e, t in cues:
            toks = TR.split_tokens(t)
            merged, buf = [], ""
            for tok in toks:
                buf += tok
                if len(buf) >= 2:
                    merged.append(buf)
                    buf = ""
            if buf:
                merged.append(buf)
            k = max(1, len(merged))
            span = max(k, e - s)
            cur = s
            for i, tok in enumerate(merged):
                end = e if i == k - 1 else cur + max(1, int(round(span / k)))
                end = min(end, e - (k - 1 - i))
                if end <= cur:
                    end = cur + 1
                cues2.append((cur, end, tok))
                cur = end
        return cues2

    doc2 = TR.build_doc(build_two(cues, fps), fps, tokenize=False)
    w2 = sum(len(s["words"]) for s in doc2["segments"])
    print("\n2 字版：%d 段 / %d 词" % (len(doc2["segments"]), w2))
    ok2 = try_write(media, doc2)
    print("  完整写入 →", ok2)

    # 恢复单字完整版（成功就说明只是段数阈值）
    ok3 = try_write(media, doc)
    print("单字完整版 →", ok3)


if __name__ == "__main__":
    main()
