# -*- coding: utf-8 -*-
"""试验：能不能用 Resolve 自带的"从音频生成字幕"来落轨（复用我们的转录）。

做法：建一条 1 分钟的测试时间线（用同一素材），调 CreateSubtitlesFromAudio，
看它是【复用已有转录】还是【重新转写】；测完恢复转录、删测试时间线。
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "01_核心"))
import resolve_io  # noqa: E402
import transcription as TR  # noqa: E402

NAME = "SUB_probe"
SEC = 60


def main():
    rs = resolve_io.connect()
    proj, tl, mp = resolve_io.ctx(rs)
    fps = resolve_io.timeline_fps(tl)
    clips = TR.timeline_clips(tl)
    media = clips[0]["item"].GetMediaPoolItem()
    print("原时间线：%s  素材：%s  fps %.2f" % (tl.GetName(), media.GetName(), fps))

    # 备份当前转录（素材级 + 时间线级），万一被重新转写覆盖
    bak_media = media.GetTranscription() or {}
    tli_old = tl.GetMediaPoolItem()
    bak_tl = (tli_old.GetTranscription(True) if tli_old else {}) or {}
    print("备份转录：素材 %d 段 / 时间线 %d 段"
          % (len(bak_media.get("segments") or []), len(bak_tl.get("segments") or [])))
    bp = os.path.join(ROOT, "output", "_sub_probe_bak.json")
    io = open(bp, "w", encoding="utf-8")
    json.dump({"media": bak_media, "tl": bak_tl}, io, ensure_ascii=False)
    io.close()

    try:
        proj.DeleteTimeline(NAME)
    except Exception:
        pass
    new = mp.CreateEmptyTimeline(NAME)
    if not new:
        print("建时间线失败")
        return 2
    proj.SetCurrentTimeline(new)
    time.sleep(0.8)
    cur = proj.GetCurrentTimeline()
    added = mp.AppendToTimeline([{"mediaPoolItem": media,
                                  "startFrame": 0, "endFrame": int(SEC * fps)}])
    print("测试时间线：%s，追加 %d 条" % (cur.GetName(), len(added or [])))
    time.sleep(0.8)

    t0 = time.time()
    try:
        ok = cur.CreateSubtitlesFromAudio({"charsPerLine": 10})
    except Exception as e:
        print("CreateSubtitlesFromAudio 异常：%s" % e)
        ok = False
    print("CreateSubtitlesFromAudio → %s（%.1fs）" % (ok, time.time() - t0))

    # 等它完成
    for _ in range(120):
        try:
            st = proj.GetCreateSubtitlesFromAudioStatus() or {}
        except Exception:
            st = {}
        if str(st.get("JobStatus") or "") in ("Complete", "Inactive", "Cancelled", ""):
            print("状态：%r" % st)
            break
        time.sleep(1.0)
    print("总耗时 %.1fs" % (time.time() - t0))

    # 看字幕轨
    n = cur.GetTrackCount("subtitle") or 0
    print("字幕轨：%d 条" % n)
    for i in range(1, n + 1):
        items = cur.GetItemListInTrack("subtitle", i) or []
        lens = [len((it.GetName() or "")) for it in items]
        print("  S%d：%d 条，字数 min/max/avg = %s/%s/%.1f"
              % (i, len(items), min(lens or [0]), max(lens or [0]),
                 (sum(lens) / len(lens)) if lens else 0))
        for it in items[:3]:
            print("     %s ~ %s  %r" % (it.GetStart(), it.GetEnd(),
                                        (it.GetName() or "")[:30]))

    # 转录有没有被覆盖？
    now = media.GetTranscription() or {}
    a = json.dumps(bak_media.get("segments") or [], ensure_ascii=False, sort_keys=True)
    b = json.dumps(now.get("segments") or [], ensure_ascii=False, sort_keys=True)
    print("素材转录被改动：%s" % (a != b))

    # 恢复
    try:
        media.SetTranscription(bak_media)
        if tli_old:
            tli_old.SetTranscription(bak_tl)
        print("已恢复原转录")
    except Exception as e:
        print("恢复失败：%s" % e)

    # 收尾
    try:
        proj.SetCurrentTimeline(tl)
    except Exception:
        pass
    try:
        print("删除测试时间线：%s" % mp.DeleteTimelines([cur]))
    except Exception as e:
        print("删除测试时间线失败：%s" % e)


if __name__ == "__main__":
    main()
