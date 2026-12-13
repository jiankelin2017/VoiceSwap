# -*- coding: utf-8 -*-
"""验证：SetTranscription 写入无标点文字后，Resolve 会不会自动补回标点。"""
import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "core"))
import resolve_io  # noqa: E402

PUNCT = set("，。！？、；：,.!?;:\"'“”‘’（）()《》〈〉【】[]{}—…·")


def strip(s):
    return "".join(ch for ch in (s or "") if ch not in PUNCT).strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--media", default=r"D:\插件\VoiceSwap\tools\probe_20261213\media\en.mp4")
    args = ap.parse_args()
    rs = resolve_io.connect()
    if not rs:
        raise SystemExit("connect failed: %s" % resolve_io.LAST_ERROR)
    proj = rs.GetProjectManager().GetCurrentProject()
    mp = proj.GetMediaPool()
    mp.SetCurrentFolder(mp.GetRootFolder())
    clips = mp.ImportMedia([args.media]) or []
    if not clips:
        raise SystemExit("import failed")
    mi = clips[0]
    tr = mi.GetTranscription() or {}
    if not (tr.get("segments") or []):
        print("transcribe:", mi.TranscribeAudio())
        for _ in range(90):
            st = str(proj.GetTranscribeAudioStatus())
            if any(k in st.lower() for k in ("complete", "failed", "error", "cancel")):
                print("status:", st)
                break
            time.sleep(2)
        tr = mi.GetTranscription() or {}
    before = "".join(s.get("text", "") for s in (tr.get("segments") or []))
    print("BEFORE:", repr(before))

    doc = {"language": tr.get("language"), "segments": []}
    for s in tr.get("segments") or []:
        words = []
        for w in s.get("words") or []:
            t = w.get("text", "")
            if t == "(...)":
                words.append({"start": w.get("start"), "end": w.get("end"),
                              "text": t})
                continue
            t2 = strip(t)
            if t2:
                words.append({"start": w.get("start"), "end": w.get("end"),
                              "text": t2})
        if not words:
            continue
        text = "".join(w["text"] for w in words if w["text"] != "(...)")
        doc["segments"].append({"start": s.get("start"), "end": s.get("end"),
                                "text": text, "speaker": s.get("speaker"),
                                "words": words})
    print("DOC:", repr(doc["segments"][0]["text"] if doc["segments"] else ""))
    print("SET:", mi.SetTranscription(doc))
    time.sleep(0.5)
    tr2 = mi.GetTranscription() or {}
    after = "".join(s.get("text", "") for s in (tr2.get("segments") or []))
    print("AFTER:", repr(after))
    if tr2.get("segments"):
        print("AFTER_WORDS:", [w.get("text") for w in
                               (tr2["segments"][0].get("words") or [])])


if __name__ == "__main__":
    main()
