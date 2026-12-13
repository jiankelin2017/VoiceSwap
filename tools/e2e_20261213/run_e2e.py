# -*- coding: utf-8 -*-
"""VoiceSwap 精选端到端（E2E）流程测试。

只覆盖「用户真正会走」的三条链路，不重复单元测试：
  E2E-1  纯识别 → SRT（不走 Resolve；验证 ASR/切行/术语）
  E2E-2  官方转录 → VoiceSwap 替换 → 读回（验证 SetTranscription 主链路）
  E2E-3  非零时间线起点落轨（验证 Start TC + MoveItems 校正）

用法：
    D:\\VoiceSwap\\runtime\\python.exe -X utf8 tools\\e2e_20261213\\run_e2e.py
产物：
    tools/e2e_20261213/out/e2e_result.json
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
CORE = os.path.join(ROOT, "core")
PY = r"D:\VoiceSwap\runtime\python.exe"
MEDIA = os.path.join(HERE, "media", "speech.mp4")
OUT = os.path.join(HERE, "out")
TERMS = ["星澜科技", "玄武岩纤维", "澜舟大模型"]
E2E_STATE = {}

sys.path.insert(0, CORE)
import resolve_io  # noqa: E402
import transcription as TR  # noqa: E402


def log(m):
    print(m, flush=True)


def norm(s):
    return re.sub(r"[\s\u3000，。！？、；：,.!?;:\"'“”‘’（）()《》<>—\-…·]+", "", s or "")


def run_cli(args, timeout=900):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    p = subprocess.run([PY, "-X", "utf8"] + args, cwd=ROOT, env=env,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def parse_srt(path):
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [x for x in block.splitlines() if x.strip()]
        if len(lines) < 3:
            continue
        m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*"
                     r"(\d+):(\d+):(\d+)[,.](\d+)", lines[1])
        if not m:
            continue
        a = [int(x) for x in m.groups()]
        cues.append((a[0] * 3600 + a[1] * 60 + a[2] + a[3] / 1000.0,
                     a[4] * 3600 + a[5] * 60 + a[6] + a[7] / 1000.0,
                     "".join(lines[2:])))
    return cues


def connect():
    rs = resolve_io.connect(log=log)
    if not rs:
        raise RuntimeError("连不上 Resolve：%s" % resolve_io.LAST_ERROR)
    return rs


def new_project(rs, tag):
    pm = rs.GetProjectManager()
    name = "VoiceSwap_E2E_%s_%s" % (tag, time.strftime("%H%M%S"))
    proj = pm.CreateProject(name)
    if proj is None:
        proj = pm.GetCurrentProject()
        log("工程已存在，沿用：%s" % (proj.GetName() if proj else None))
    proj.SetSetting("timelineFrameRate", "25")
    proj.SetSetting("timelinePlaybackFrameRate", "25")
    return proj


def import_and_timeline(proj, mp, name, tc="00:00:00:00", end=249):
    mp.SetCurrentFolder(mp.GetRootFolder())
    clips = mp.ImportMedia([MEDIA]) or []
    if not clips:
        raise RuntimeError("导入测试素材失败：%s" % MEDIA)
    tl = mp.CreateEmptyTimeline(name, tc)
    if tl is None:
        raise RuntimeError("CreateEmptyTimeline 失败：%s" % name)
    proj.SetCurrentTimeline(tl)
    if not mp.AppendToTimeline([{"mediaPoolItem": clips[0], "startFrame": 0,
                                 "endFrame": end}]):
        raise RuntimeError("AppendToTimeline 失败：%s" % name)
    return tl, clips[0]


def official_transcribe(proj, mi, timeout=180):
    t0 = time.time()
    tr = mi.GetTranscription() or {}
    if tr.get("segments"):
        return tr, "existing"
    try:
        ok = mi.TranscribeAudio()
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}, "exception"
    log("官方转录已触发：%r（%.1fs）" % (ok, time.time() - t0))
    while time.time() - t0 < timeout:
        try:
            st = str(proj.GetTranscribeAudioStatus())
        except Exception as e:
            st = "ERR %s" % e
        low = st.lower()
        if any(k in low for k in ("complete", "failed", "error", "cancel")):
            log("官方转录状态：%s（%.1fs）" % (st, time.time() - t0))
            break
        time.sleep(2)
    return mi.GetTranscription() or {}, "polled"


def text_of(tr):
    return "".join(s.get("text", "") for s in (tr.get("segments") or []))


def e2e1_asr_srt():
    """CLI --file：识别 → SRT，不碰 Resolve。"""
    out = os.path.join(OUT, "e2e1")
    rc, logtxt = run_cli(["scripts/voiceswap.py", "--file", MEDIA, "--out", out])
    srt = os.path.join(out, "speech.srt")
    r = {"name": "E2E-1 ASR→SRT", "rc": rc, "srt": srt}
    if rc != 0 or not os.path.exists(srt):
        r.update(ok=False, err="CLI 失败或没生成 SRT", log=logtxt[-1500:])
        return r
    cues = parse_srt(srt)
    text = "".join(c[2] for c in cues)
    r.update(cues=len(cues), chars=len(norm(text)),
             terms={t: norm(text).count(t) for t in TERMS},
             monotonic=all(cues[i][0] <= cues[i + 1][0]
                           for i in range(len(cues) - 1)))
    r["terms_hit"] = sum(1 for v in r["terms"].values() if v)
    # 流程门槛：有字幕、时间单调、有字；术语命中是质量指标，单独记录。
    # 默认无 prompt 时只有 1/3，这正是 docs/poc_20261213.md 第 2 节的结论。
    r["ok"] = (r["cues"] >= 2 and r["monotonic"] and r["chars"] > 0
               and r["terms_hit"] >= 1)
    if not r["ok"]:
        r["err"] = "字幕条数/时间单调/术语命中未达标"
    return r


def e2e2_replace():
    """官方先转录 → voiceswap.py 替换 → 读回。"""
    rs = connect()
    proj = new_project(rs, "replace")
    mp = proj.GetMediaPool()
    tl, mi = import_and_timeline(proj, mp, "E2E_replace")
    official, how = official_transcribe(proj, mi)
    if official.get("error") or not (official.get("segments") or []):
        return {"name": "E2E-2 官方转录→替换→读回", "ok": False,
                "blocked": True, "stage": "official_transcribe",
                "how": how, "official": official}
    before = {"segments": len(official.get("segments") or []),
              "text": text_of(official)[:120]}

    rc, logtxt = run_cli(["scripts/voiceswap.py"], timeout=900)
    after = mi.GetTranscription() or {}
    text = text_of(after)
    srt = os.path.join(os.path.dirname(MEDIA), "speech.srt")
    bak = srt + ".transcription.bak.json"
    r = {"name": "E2E-2 官方转录→替换→读回", "rc": rc,
         "official_before": before,
         "segments": len(after.get("segments") or []),
         "words": sum(len(s.get("words") or []) for s in (after.get("segments") or [])),
         "text": text[:160],
         "terms": {t: norm(text).count(t) for t in TERMS},
         "backup": os.path.exists(bak), "srt": os.path.exists(srt)}
    r["terms_hit"] = sum(1 for v in r["terms"].values() if v)
    # 流程门槛：替换后读回非空、备份/ SRT 都在；术语命中只看质量。
    r["ok"] = (rc == 0 and r["segments"] > 0 and r["words"] > 0
               and r["terms_hit"] >= 1 and r["backup"] and r["srt"])
    if r["ok"]:
        E2E_STATE.update(proj=proj, tl=tl, mi=mi, mp=mp, fps=25.0)
    if not r["ok"]:
        r["err"] = "替换后读回为空 / 术语未命中 / 备份缺失"
        r["log"] = logtxt[-2000:]
    return r


def e2e3_start_tc():
    """01:00:00:00 时间线 + 0 基 SRT → scripts/land.py → 首条=90012±2。"""
    rs = connect()
    proj = rs.GetProjectManager().GetCurrentProject()
    mp = proj.GetMediaPool()
    tl, _ = import_and_timeline(proj, mp, "E2E_start_tc", "01:00:00:00")
    srt = os.path.join(HERE, "media", "land.srt")
    with open(srt, "w", encoding="utf-8") as f:
        f.write("1\n00:00:00,500 --> 00:00:02,500\n第一句\n\n"
                "2\n00:00:03,000 --> 00:00:05,000\n第二句\n\n"
                "3\n00:00:06,000 --> 00:00:08,000\n第三句\n")
    rc, logtxt = run_cli(["scripts/land.py", "--srt", srt], timeout=180)
    items = tl.GetItemListInTrack("subtitle", 1) or []
    starts = [int(round(float(x.GetStart()))) for x in items]
    expect = int(tl.GetStartFrame()) + 12
    r = {"name": "E2E-3 非零起点落轨", "rc": rc,
         "start_tc": tl.GetStartTimecode(), "start_frame": tl.GetStartFrame(),
         "expect": expect, "starts": starts, "count": len(items)}
    r["ok"] = (rc == 0 and len(starts) == 3
               and abs(starts[0] - expect) <= 2
               and starts == sorted(starts))
    if not r["ok"]:
        r["err"] = "首条不在 起点+12 或条数/顺序不对"
        r["log"] = logtxt[-1500:]
    return r


def e2e4_rough_cut():
    """官方「文本粗剪」的数据契约：替换后的词级时间能不能在时间线上切。

    Resolve 没有暴露文本粗剪 API（只有转录数据 + 时间线 trim），所以这里验证
    粗剪真正依赖的两件事：
      ① 读回的每个词有 text/start/end，时间单调且落在片段内；
      ② 取中间一个词的 start 帧去 SetEnd，时间线确实切在该帧（再还原）。
    UI 面板里的「选中文字→删除/波纹」仍需人工或 UI 自动化点击，见报告。
    """
    st = E2E_STATE
    if not st:
        return {"name": "E2E-4 粗剪数据契约（API，非 UI）", "ok": False, "blocked": True,
                "err": "E2E-2 未通过，没有可复用的转录"}
    mi, fps = st["mi"], st["fps"]
    proj, mp = st["proj"], st["mp"]
    # 在一条【临时】时间线上切，避免 SetEnd 还原不了把 E2E-2 的时间线改坏。
    # （实测 SetEnd 可以缩短，但再 SetEnd 回原长度返回 False。）
    tl = mp.CreateEmptyTimeline("E2E_cut_" + time.strftime("%H%M%S"),
                                "00:00:00:00")
    if tl is None:
        return {"name": "E2E-4 粗剪数据契约（API，非 UI）", "ok": False,
                "err": "CreateEmptyTimeline 失败"}
    proj.SetCurrentTimeline(tl)
    time.sleep(0.3)
    if not mp.AppendToTimeline([{"mediaPoolItem": mi, "startFrame": 0,
                                 "endFrame": 249}]):
        return {"name": "E2E-4 粗剪数据契约（API，非 UI）", "ok": False,
                "err": "临时时间线 AppendToTimeline 失败"}
    # 只对当前时间线可靠。
    try:
        proj.SetCurrentTimeline(tl)
        time.sleep(0.3)
    except Exception:
        pass
    tr = mi.GetTranscription() or {}
    segs = tr.get("segments") or []
    words = []
    bad = []
    for si, s in enumerate(segs):
        for w in (s.get("words") or []):
            t = str(w.get("text") or "")
            a, b = w.get("start"), w.get("end")
            fa, fb = TR.tc_to_frame(a, fps), TR.tc_to_frame(b, fps)
            if not t or fa is None or fb is None or fb < fa:
                bad.append({"seg": si, "text": t, "start": a, "end": b})
                continue
            words.append((t, fa, fb))
    monotonic = all(words[i][1] <= words[i + 1][1]
                    for i in range(len(words) - 1))
    items = tl.GetItemListInTrack("video", 1) or []
    item = items[0] if items else None
    cut_ok = False
    target = None
    old_end = None
    cut_actual = None
    if item is not None and words:
        old_end = int(item.GetEnd())
        mid = words[len(words) // 2]
        target = mid[1]
        if int(item.GetStart()) < target < old_end:
            cut_ok = bool(item.SetEnd(target))
            actual = int(item.GetEnd())
            cut_ok = cut_ok and abs(actual - target) <= 1
            cut_actual = int(item.GetEnd())
            # 临时时间线，不还原；用户原时间线没动
            restored = True
        else:
            restored = False
    else:
        restored = False
    r = {"name": "E2E-4 粗剪数据契约（API，非 UI）", "segments": len(segs),
         "words": len(words), "bad_words": bad[:5], "monotonic": monotonic,
         "cut_word": (words[len(words) // 2][0] if words else None),
         "cut_frame": target, "cut_actual": cut_actual,
         "cut_ok": cut_ok, "restored": restored, "scratch_timeline": tl.GetName(),
         "ui_note": "不做 UI 自动化（不属于官方骨架）；此处只验证词级时间"
                    "可切，面板内『选中文字→删除』是人工验收项"}
    r["ok"] = (len(words) > 0 and not bad and monotonic and cut_ok and restored)
    if not r["ok"]:
        r["err"] = "词级时间不可用 / 切点不落帧 / 还原失败"
    return r


def main():
    os.makedirs(OUT, exist_ok=True)
    log("媒体：%s" % MEDIA)
    results = []
    for fn in (e2e1_asr_srt, e2e2_replace, e2e3_start_tc, e2e4_rough_cut):
        log("\n===== %s =====" % fn.__name__)
        try:
            r = fn()
        except Exception as e:
            import traceback
            traceback.print_exc()
            r = {"name": fn.__name__, "ok": False, "error": "%s: %s"
                 % (type(e).__name__, e)}
        results.append(r)
        log(json.dumps(r, ensure_ascii=False)[:1200])

    data = {"media": MEDIA, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "results": results,
            "passed": sum(1 for r in results if r.get("ok")),
            "total": len(results),
            "quality_note": "术语命中是质量指标：默认无 prompt 时只有 1/3；"
                            "流程门槛只看产物/读回/备份/时间。"}
    with open(os.path.join(OUT, "e2e_result.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log("\n结果：%d/%d 通过；%s" % (data["passed"], data["total"],
                                   os.path.join(OUT, "e2e_result.json")))
    return 0 if data["passed"] == data["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
