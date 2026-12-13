# -*- coding: utf-8 -*-
"""查官方转录是否带标点：中文/英文各跑一次，dump segments + words。"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
E2E = os.path.join(os.path.dirname(HERE), "e2e_20261213")
sys.path.insert(0, E2E)
import run_e2e as E  # noqa: E402

OUT = os.path.join(HERE, "out")
os.makedirs(OUT, exist_ok=True)


def dump(path, tag, media):
    E.MEDIA = media
    rs = E.connect()
    proj = E.new_project(rs, "punct_" + tag)
    try:
        print("transcriptionLanguage =", proj.GetSetting("transcriptionLanguage"))
    except Exception as e:
        print("get setting:", e)
    mp = proj.GetMediaPool()
    tl, mi = E.import_and_timeline(proj, mp, "PUNCT_" + tag,
                                  "00:00:00:00", 299)
    tr, how = E.official_transcribe(proj, mi, timeout=180)
    segs = tr.get("segments") or []
    data = {"tag": tag, "how": how, "language": tr.get("language"),
            "segments": []}
    for s in segs:
        data["segments"].append({
            "text": s.get("text"),
            "speaker": s.get("speaker"),
            "words": [{"text": w.get("text"), "start": w.get("start"),
                       "end": w.get("end")} for w in (s.get("words") or [])],
        })
    with open(os.path.join(OUT, "official_punct_%s.json" % tag), "w",
              encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print("\n[%s] lang=%r how=%s segments=%d"
          % (tag, data["language"], how, len(segs)))
    for i, s in enumerate(data["segments"]):
        print("  SEG%d text=%r" % (i, s["text"]))
        print("    words=%r" % [(w["text"], w["start"], w["end"])
                                for w in s["words"]])


if __name__ == "__main__":
    dump("zh", "zh", r"D:\插件\VoiceSwap\tools\e2e_20261213\media\speech.mp4")
    dump("en", "en", r"D:\插件\VoiceSwap\tools\probe_20261213\media\en.mp4")
