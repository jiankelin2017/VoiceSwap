# -*- coding: utf-8 -*-
"""SRT 往返：转录 → SRT → 改字 → 转录，时间轴与说话人不动。

核心约定
--------
**SRT 只是文字的载体，时间轴和说话人的真相在伴生文件里。**

导出时除了 .srt 还会写一个 <名字>.speakers.json，里面存每段的
原始时间码（HH:MM:SS:FF 字符串）、说话人、以及词级时间槽，但不存文字
（文字在 SRT 里，避免两份不一致）。

导回时：
  · 条数没变 → 时间码直接用伴生文件的原始值，**零精度损失**；
    词槽也原样复用，高亮节奏不变。
  · 条数变了（AI 合并/拆分了）→ 退回用 SRT 的毫秒时间码（±1 帧），
    说话人按时间重叠度重新匹配。

为什么不让 SRT 自己承担时间轴
---------------------------
SRT 的精度是毫秒，转回帧会四舍五入；29.97fps 下累积几十条就可能差一帧。
更重要的是 SRT 没有说话人字段 —— 一旦以 SRT 为唯一真相，标签就丢了。

用法
----
    python srt_roundtrip.py export --doc chain_doc.json --srt 22.srt
    python srt_roundtrip.py import --srt 22.srt --out chain_doc2.json
    python srt_roundtrip.py import --srt 22.srt --out chain_doc2.json --apply 22.mp4
    python srt_roundtrip.py diff --a chain_doc.json --b chain_doc2.json
"""
import argparse
import glob
import io
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from chain_align import is_placeholder, remap_words, s2tc  # noqa: E402
import tctime as _TC  # noqa: E402
import transcription as TR  # noqa: E402
from transcription import parse_srt, tc_to_frame  # noqa: E402

DEFAULT_FPS = 29.97
SRT_DIR = os.path.join(ROOT, "output", "字幕")   # 往返用的 srt 都放这里，别和交付版混


# ---------------------------------------------------------------- 导出

def _connect():
    """连 Resolve 并取 (proj, mp, tl)；失败直接打印原因并退出。"""
    import resolve_io
    app = resolve_io.connect()
    if not app:
        raise SystemExit("连不上 Resolve：%s" % resolve_io.LAST_ERROR)
    pm = app.GetProjectManager()
    proj = pm.GetCurrentProject() if pm else None
    if not proj:
        raise SystemExit("没有打开中的工程。")
    return proj, proj.GetMediaPool(), proj.GetCurrentTimeline()


def _walk_clips(mp):
    """媒体池里所有素材（含子文件夹）。"""
    out, stack = [], [mp.GetRootFolder()]
    while stack:
        f = stack.pop()
        if not f:
            continue
        out.extend(f.GetClipList() or [])
        stack.extend(f.GetSubFolderList() or [])
    return out


def _find_media_ex(mp, name):
    """按名字找素材 → (媒体项, 错误说明)。给的是 22 也认 22.mp4。

    ★ 同名素材不猜：写回 Resolve 转录不可撤销，媒体池里有两个同名素材
      （不同文件/不同文件夹）时返回 None 并说明，否则可能把字写到另一个素材上。
    """
    clips = _walk_clips(mp)
    exact = []
    for c in clips:
        try:
            if c.GetName() == name:
                exact.append(c)
        except Exception:
            continue
    if len(exact) == 1:
        return exact[0], ""
    if len(exact) > 1:
        return None, ("媒体池里有 %d 个同名素材「%s」，无法确定是哪一个；"
                      "请先在媒体池里重命名或用完整不重名的素材名" % (len(exact), name))
    stem = os.path.splitext(name)[0]
    hits = []
    for c in clips:
        try:
            if os.path.splitext(c.GetName())[0] == stem:
                hits.append(c)
        except Exception:
            continue
    if len(hits) == 1:
        return hits[0], ""
    if len(hits) > 1:
        return None, ("媒体池里有 %d 个同名素材（不含扩展名）匹配「%s」，无法确定是哪一个"
                      % (len(hits), name))
    return None, "媒体池里找不到素材：%s" % name


def _find_media(mp, name):
    """按名字找素材；给的是 22 也认 22.mp4。同名多个时返回 None（拒绝猜测）。"""
    clip, _err = _find_media_ex(mp, name)
    return clip


def _tr_fps(clip, tl=None):
    """转录时间码用的帧率 —— **优先时间线帧率，不是素材帧率**。

    实测 22.mp4：素材 27fps、时间线 30fps，转录时间码里 FF 最大到 29，
    所以它是按时间线的 30 解析的。拿素材帧率去折算，每条会差几十毫秒
    （FF 从 27 起就错），SRT 整体漂一点，往返后和官方对不齐。
    """
    if tl is not None:
        try:
            raw = str(tl.GetSetting("timelineFrameRate") or "").strip()
            f = float(raw.split()[0]) if raw else 0.0
            if 1 < f < 240:
                return f
        except Exception:
            pass
    for src in ("FPS", "Frame Rate"):
        try:
            v = clip.GetClipProperty(src)
            if v:
                f = float(str(v).replace(",", "."))
                if 1 < f < 240:
                    return f
        except Exception:
            pass
    return DEFAULT_FPS


def _doc_has_df(doc):
    """doc 的时间码是否使用 Drop-Frame 分号（HH:MM:SS;FF）。"""
    for s in (doc or {}).get("segments") or []:
        if _TC.is_df_tc(s.get("start")) or _TC.is_df_tc(s.get("end")):
            return True
        for w in s.get("words") or []:
            if isinstance(w, dict) and (_TC.is_df_tc(w.get("start"))
                                        or _TC.is_df_tc(w.get("end"))):
                return True
    return False


def _tc_frame(tc, fps, drop_frame=None):
    """按时间码自身分隔符识别 DF/NDF 解析成帧号。"""
    if tc is None or (isinstance(tc, str) and not tc.strip()):
        return None
    df = True if _TC.is_df_tc(tc) else drop_frame
    return tc_to_frame(tc, fps, drop_frame=df)


def _safe_name(s):
    for ch in '\\/:*?"<>|':
        s = s.replace(ch, "_")
    return s.strip() or "字幕"


def export_from_resolve(name="", srt_path="", fps=0, timeline=False, quiet=False):
    """从 Resolve 读转录 → srt + 伴生 json。返回 [(srt, sidecar, 段数, 素材名)]。"""
    proj, mp, tl = _connect()
    targets = []
    if timeline:
        clips = TR.all_timeline_clips(tl)
        if not clips:
            raise SystemExit("当前时间线上没有带素材的音频/视频片段。")
        seen = set()
        for c in clips:
            try:
                mi = c["item"].GetMediaPoolItem()
            except Exception:
                mi = None
            if mi is None:
                continue
            try:
                uid = mi.GetUniqueId() or mi.GetName()
            except Exception:
                try:
                    uid = mi.GetName()
                except Exception:
                    uid = id(mi)
            if uid in seen:
                continue
            seen.add(uid)
            targets.append(mi)
    else:
        if not name:
            raise SystemExit("没给素材名：用 --media 22.mp4 或 --timeline 导整条时间线。")
        mi, merr = _find_media_ex(mp, name)
        if mi is None:
            raise SystemExit(merr)
        targets.append(mi)

    out = []
    for mi in targets:
        nm = mi.GetName()
        doc = {}
        try:
            doc = mi.GetTranscription() or {}
        except Exception as e:
            print("%s：读转录失败（%s）" % (nm, e))
            continue
        if not (doc.get("segments") or []):
            print("%s：还没有转录，先让它转完（原生转录要等官方先跑完）。" % nm)
            continue
        f = fps or _tr_fps(mi, tl)
        path = srt_path if (srt_path and len(targets) == 1) else ""
        if not path:
            os.makedirs(SRT_DIR, exist_ok=True)
            path = os.path.join(SRT_DIR, _safe_name(os.path.splitext(nm)[0]) + ".srt")
        srt, side, n = export_doc(doc, path, f, source=nm,
                                  drop_frame=_doc_has_df(doc))
        nch = sum(len(s.get("text") or "") for s in doc.get("segments") or [])
        out.append((srt, side, n, nm))
        if not quiet:
            print("%s → %s" % (nm, srt))
            print("  %d 段 / %d 字 / 帧率 %.2f / 伴生 %s"
                  % (n, nch, f, os.path.basename(side)))
    if not out:
        raise SystemExit("没有导出任何文件（素材都没有转录）。")
    return out


def media_file(name):
    """素材名 → 磁盘上的原文件路径；拿不到返回 ""。

    面板导出文字要落在"和视频放一起"，所以得知道视频在哪个盘。
    Resolve 的 GetClipProperty("File Path") 是唯一可靠的来源（媒体池里的名字
    和磁盘文件名可能不一样）。
    """
    if not name:
        return ""
    try:
        _proj, mp, _tl = _connect()
        mi = _find_media(mp, name)
        if mi is None:
            return ""
        p = mi.GetClipProperty("File Path") or ""
        p = str(p).strip()
        return p if p and os.path.exists(p) else ""
    except (Exception, SystemExit):
        # ★ 连不上 Resolve 时 _connect() 抛的是 SystemExit（不是 Exception），
        #   只接 Exception 接不住 —— 它会一路穿到调用方。
        #   media_file 的约定是"拿不到就返回空串"，所以这里必须一起接住。
        return ""


def _frame_to_srt(frame, fps):
    """帧 → SRT 时间戳 HH:MM:SS,mmm（NTSC 帧率按真实秒换算）。"""
    ms = int(round(_TC.frame_to_seconds(frame, fps) * 1000.0))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def export_doc(doc, srt_path, fps=DEFAULT_FPS, source="", drop_frame=None):
    """doc → srt + 伴生 json。返回 (srt_path, sidecar_path, 段数)。"""
    if drop_frame is None:
        drop_frame = _doc_has_df(doc)
    df = bool(drop_frame)
    segs = doc.get("segments") or []
    lines, side = [], []
    for i, s in enumerate(segs, 1):
        sf = _tc_frame(s["start"], fps, df)
        ef = _tc_frame(s["end"], fps, df)
        if sf is None or ef is None:
            raise SystemExit("段%d 时间码无法解析：%s / %s" % (i - 1, s["start"], s["end"]))
        text = (s.get("text") or "").strip()
        lines.append("%d\n%s --> %s\n%s\n" % (i, _frame_to_srt(sf, fps),
                                             _frame_to_srt(ef, fps), text))
        side.append({"start": s["start"], "end": s["end"],
                     "speaker": s.get("speaker") or "",
                     "placeholder": is_placeholder(text),
                     "words": s.get("words") or []})
    with io.open(srt_path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("\n".join(lines))
    sidecar = srt_path + ".speakers.json"
    with io.open(sidecar, "w", encoding="utf-8") as f:
        json.dump({"language": doc.get("language") or "", "fps": fps,
                   "drop_frame": df, "source": source, "segments": side}, f,
                  ensure_ascii=False, indent=1)
    return srt_path, sidecar, len(segs)


# ---------------------------------------------------------------- 导入

def _speaker_by_overlap(sf, ef, side_segs, fps, drop_frame=None):
    """条数变了时的兜底：按时间重叠最多的那段取说话人。"""
    best, best_ov = "", 0
    for s in side_segs:
        a = _tc_frame(s["start"], fps, drop_frame)
        b = _tc_frame(s["end"], fps, drop_frame)
        if a is None or b is None:
            continue
        ov = min(ef, b) - max(sf, a)
        if ov > best_ov:
            best_ov, best = ov, s.get("speaker") or ""
    return best


def import_srt(srt_path, sidecar_path, fps=None, out_path=None, drop_frame=None):
    """srt（+ 伴生）→ doc。返回 (doc, 报告 dict)。"""
    side = None
    if sidecar_path and os.path.exists(sidecar_path):
        with io.open(sidecar_path, encoding="utf-8") as f:
            side = json.load(f)
        fps = fps or side.get("fps") or DEFAULT_FPS
    fps = fps or DEFAULT_FPS
    if drop_frame is None:
        drop_frame = bool((side or {}).get("drop_frame")) if side else False
    df = bool(drop_frame)
    real = _TC.real_fps(fps)

    cues = parse_srt(srt_path, fps)
    side_segs = (side or {}).get("segments") or []
    same_count = bool(side_segs) and len(cues) == len(side_segs)

    # ★ 同条数也要校验【时间码】对不对得上。
    #   伴生文件存的是 Resolve 的原始时间码，srt 里是导出的毫秒串 ——
    #   两者本来应该逐条一致（差 1~2 帧是毫秒↔帧换算的正常误差）。
    #   以前只看"条数一样"就按位置配对：用户把字幕块调换或重排之后，
    #   文字会被静默写到别的时间段上，报告里看不出任何异常。
    #   这里对不上就拒收 —— 写回 Resolve 是不可撤销的，宁可报错也不能错位。
    if same_count:
        bad = []
        for i, (sf, ef, _t) in enumerate(cues):
            bs = _tc_frame(side_segs[i].get("start"), fps, df)
            be = _tc_frame(side_segs[i].get("end"), fps, df)
            if bs is None or be is None:
                continue
            if abs(sf - bs) > 2 or abs(ef - be) > 2:
                bad.append(i + 1)
        if bad:
            raise ValueError(
                "SRT 的时间码和伴生文件对不上（第 %s 条），已拒绝写回。\n"
                "  导回只改文字、时间码不能动 —— 你大概是调换或重排了字幕块。\n"
                "  请重新导出一次、只改文字后再导回。"
                % "、".join(str(b) for b in bad[:8]))

    segs, no_speaker = [], 0
    for i, (sf, ef, text) in enumerate(cues):
        if same_count:
            base = side_segs[i]
            start, end = base["start"], base["end"]      # 原始时间码，零损失
            speaker = base.get("speaker") or ""
            words = base.get("words") or []
        else:
            start, end = s2tc(sf / real, fps, df), s2tc(ef / real, fps, df)
            speaker = _speaker_by_overlap(sf, ef, side_segs, fps, df)
            # ★ 没有官方词槽时也要给出时间码：以前 words=[]，
            #   remap_words 会退回"每字一个【无时间】word"，
            #   而 transcription.validate 要求每个 word 都有合法时间码 →
            #   降级路径 100% 失败，报的还是"第 N 段时间码非法"，指不到真因。
            #   这里按整段均分造逐字词槽（有起始有结束），降级路径才真能用。
            n_ch = max(1, len(text))
            seg0 = sf / real                       # 段起点（秒）
            step = (ef - sf) / real / float(n_ch)
            words = []
            for k in range(n_ch):
                a0 = seg0 + step * k
                a1 = seg0 + step * (k + 1)
                words.append({"start": s2tc(a0, fps, df), "end": s2tc(a1, fps, df),
                              "text": ""})
        seg = {"start": start, "end": end, "text": text,
               "words": remap_words(words, text, fps, drop_frame=df)
                        if not is_placeholder(text) else
                        (words or [{"text": text}])}
        if speaker:
            seg["speaker"] = speaker
        else:
            no_speaker += 1
        segs.append(seg)

    # 没有伴生文件（或伴生没记语言）时不写 language：保留 Resolve 当前工程语言设置
    doc = {"segments": segs}
    lang = (side or {}).get("language")
    if lang:
        doc["language"] = lang
    report = {"cues": len(cues), "side": len(side_segs), "same_count": same_count,
              "fps": fps, "drop_frame": df, "no_speaker": no_speaker}
    if out_path:
        with io.open(out_path, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1)
    return doc, report


# ---------------------------------------------------------------- 比对

def diff_docs(a, b, fps=DEFAULT_FPS):
    """比较两份 doc：段数、时间码、说话人、字数。返回 (错误列表, 差异列表)。"""
    sa, sb = a.get("segments") or [], b.get("segments") or []
    errs, notes = [], []
    if len(sa) != len(sb):
        errs.append("段数不一致：%d → %d" % (len(sa), len(sb)))
    for i, (x, y) in enumerate(zip(sa, sb)):
        if x["start"] != y["start"] or x["end"] != y["end"]:
            errs.append("段%d 时间码变了：%s-%s → %s-%s"
                        % (i, x["start"], x["end"], y["start"], y["end"]))
        if (x.get("speaker") or "") != (y.get("speaker") or ""):
            errs.append("段%d 说话人变了：%s → %s"
                        % (i, x.get("speaker"), y.get("speaker")))
        if (x.get("text") or "") != (y.get("text") or ""):
            notes.append("段%d 文字变了（这是预期内的）\n    %s\n    %s"
                         % (i, (x.get("text") or "")[:40], (y.get("text") or "")[:40]))
        wa = [w for w in (x.get("words") or []) if "start" in w]
        wb = [w for w in (y.get("words") or []) if "start" in w]
        if wa and wb and (wa[0]["start"] != wb[0]["start"] or wa[-1]["end"] != wb[-1]["end"]):
            errs.append("段%d 词槽首尾时间变了：%s~%s → %s~%s"
                        % (i, wa[0]["start"], wa[-1]["end"], wb[0]["start"], wb[-1]["end"]))
    return errs, notes


# ---------------------------------------------------------------- 写 Resolve

def apply_to_resolve(doc, clip_name, fps=0, refresh_state=True):
    """把 doc 写进指定素材的转录，回读校验，并刷新状态指纹。

    ★ 刷新指纹是必须的：守护每 check_sec 秒拿「状态文件里的指纹」和「当前
      转录」比对，对不上就判定"转录不是我们的"，把刚导回去的字整份重写成
      原始 ASR 结果。这里写完就把**回读到的**指纹写进同一份状态文件，
      守护下一轮看到"已替换"就什么都不做。
    """
    import transcription as TR
    import statefile

    proj, mp, tl = _connect()
    clip, merr = _find_media_ex(mp, clip_name)
    if clip is None:
        print(merr)
        return False
    name = clip.GetName()
    f = fps or _tr_fps(clip, tl)
    # 时间线媒体项：Resolve 里「Timeline 1」自己也是一个媒体池项，守护写的是它。
    # 只有当这条时间线上**只有这一个素材**时才写，多片段时间线写它会顶掉别的片段。
    use_tl = None
    try:
        names = set()
        for c in (TR.all_timeline_clips(tl) or []):
            mi = c["item"].GetMediaPoolItem()
            if mi is not None:
                try:
                    names.add(mi.GetUniqueId() or mi.GetName())
                except Exception:
                    names.add(mi.GetName())
        try:
            clip_uid = clip.GetUniqueId() or name
        except Exception:
            clip_uid = name
        if tl is not None and names == {clip_uid}:
            use_tl = tl
    except Exception:
        use_tl = None

    # 时间码格式跟素材 Start TC 对齐（DF 素材用分号、NDF 用冒号），帧号不变
    try:
        start_tc = str(clip.GetClipProperty("Start TC") or "").strip()
    except Exception:
        start_tc = ""
    if start_tc:
        target_df = _TC.is_df_tc(start_tc)
    else:
        target_df = _doc_has_df(doc)
        if not target_df:
            try:
                target_df = bool(TR.drop_frame_of(tl) or TR.drop_frame_of(proj))
            except Exception:
                target_df = False
    doc = TR.format_doc_tc(doc, f, target_df)

    # ★ 备份要落在项目 state 目录里：以前不传 backup_key，
    #   inject_doc 用默认值 "transcription"，写出来的是【当前工作目录】下的
    #   transcription.transcription.bak.json —— 面板是 Resolve 用 os.execute
    #   拉起来的，工作目录通常不可写，备份很可能根本没生成，
    #   而覆盖照样发生（写回 Resolve 是不可撤销的）。
    bak_key = os.path.join(ROOT, "state", "roundtrip_%s" % (name or "media"))
    try:
        os.makedirs(os.path.dirname(bak_key), exist_ok=True)
    except OSError:
        pass
    res = TR.inject_doc(mp, use_tl, doc, f, media=clip, backup_key=bak_key,
                         log=print, drop_frame=target_df)
    if not res.get("ok"):
        print("写入失败：%s" % (res.get("err") or "未知原因"))
        return False
    if not res.get("backup"):
        print("⚠ 旧转录没备份成（目录不可写？）—— 这次覆盖不可撤销，请留意")
    elif res.get("backup_kept"):
        print("旧转录备份已存在，本轮未覆盖：%s" % res.get("backup"))
    else:
        print("旧转录已备份：%s" % res.get("backup"))
    after = clip.GetTranscription() or {}
    segs = after.get("segments") or []
    txt = "".join(s.get("text") for s in segs)
    print("回读：%d 段 / %d 字 / %d 词 / 说话人 %s"
          % (len(segs), len(txt), sum(len(s.get("words") or []) for s in segs),
             sorted({s.get("speaker") for s in segs if s.get("speaker")}) or "无"))

    # ★ 写完要真的核对一遍：以前回读只打印，不与写入的 doc 比。
    #   Resolve 只写进去一部分（权限、结构被裁）时，界面上只是一行"回读 N 段"，
    #   人眼很容易忽略 —— 而写回是不可撤销的。
    #   注意 Resolve 读回时会重新分段、插入 "(...)"，所以比的是【整份文字】。
    want_segs = doc.get("segments") or []
    want_txt = TR.strip_punctuation("".join(s.get("text") or "" for s in want_segs))
    got_txt = TR.strip_punctuation(txt)
    if want_txt:
        if not got_txt:
            print("⚠ 回读是空的：什么都没写进去")
            return False
        if want_txt[:24] not in got_txt:
            print("⚠ 回读文字与写入的不一致：可能只写进去一部分")
            return False
        if len(got_txt) < len(want_txt) * 0.8:
            print("⚠ 回读只有 %d 字、写入 %d 字：可能只写进去一部分"
                  % (len(got_txt), len(want_txt)))
            return False

    if refresh_state:
        try:
            mpath = clip.GetClipProperty("File Path") or ""
        except Exception:
            mpath = ""
        if mpath and os.path.exists(mpath):
            fp, n = statefile.fp(after)
            cfg = statefile.load_cfg()
            ok = statefile.save(mpath, fp, n, statefile.sig(cfg),
                                struct_value=statefile.struct(after))
            print("状态已刷新（守护不会再改回去）：%s"
                  % ("指纹 %s / %d 段" % (fp, n) if ok else "写状态失败"))
        else:
            print("拿不到素材文件路径，状态未刷新（守护可能会覆盖，请手动确认）")
    return True


# ---------------------------------------------------------------- 自动挑文件

def _newest_srt():
    os.makedirs(SRT_DIR, exist_ok=True)
    # 下划线开头的是临时/备份文件；.ai.srt 是「AI校正」生成的候选版本，
    # 都别参与"最新"的挑选 —— 否则用户点「导回字幕」会莫名其妙导到 AI 那份。
    cands = [p for p in glob.glob(os.path.join(SRT_DIR, "*.srt"))
             if not os.path.basename(p).startswith("_")
             and not os.path.basename(p).lower().endswith(".ai.srt")]
    if not cands:
        raise SystemExit("没有找到 srt：%s 里是空的。先跑「导出字幕」。" % SRT_DIR)
    cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    if len(cands) > 1:
        print("目录里有 %d 个 srt，取最新的：" % len(cands))
        for p in cands[:5]:
            print("  %s  %s" % (time.strftime("%m-%d %H:%M", time.localtime(os.path.getmtime(p))),
                                os.path.basename(p)))
    return cands[0]


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("export", help="转录 → srt + 伴生 json")
    e.add_argument("--doc", default="", help="已有的 doc.json（离线用）")
    e.add_argument("--media", default="", help="素材名，如 22.mp4（直接从 Resolve 读）")
    e.add_argument("--timeline", action="store_true", help="导当前时间线上所有素材")
    e.add_argument("--srt", default="")
    e.add_argument("--fps", type=float, default=0)
    e.add_argument("--source", default="")

    i = sub.add_parser("import", help="srt → doc → 写回 Resolve")
    i.add_argument("--srt", default="")
    i.add_argument("--auto", action="store_true",
                   help="用 output\\字幕 里最新的 srt，素材名取同名")
    i.add_argument("--sidecar", default="")
    i.add_argument("--out", default="")
    i.add_argument("--fps", type=float, default=0)
    i.add_argument("--apply", default="", help="写入 Resolve 的素材名，如 22.mp4")
    i.add_argument("--no-state", action="store_true", help="不刷新状态指纹（调试用）")

    d = sub.add_parser("diff", help="比较两份 doc")
    d.add_argument("--a", required=True)
    d.add_argument("--b", required=True)
    d.add_argument("--fps", type=float, default=DEFAULT_FPS)

    a = ap.parse_args()

    if a.cmd == "export":
        if a.doc:
            with io.open(a.doc, encoding="utf-8") as f:
                doc = json.load(f)
            if not a.srt:
                raise SystemExit("用 --doc 时要给 --srt 输出路径。")
            srt, side, n = export_doc(doc, a.srt, a.fps or DEFAULT_FPS, a.source)
            print("导出 %d 段 → %s" % (n, srt))
            print("伴生文件 → %s" % side)
            return 0
        print("从 Resolve 读转录 → %s" % SRT_DIR)
        print("改完 srt 里的文字（时间码一个字都别动），再双击「导回字幕.bat」。")
        print()
        rows = export_from_resolve(a.media, a.srt, a.fps, a.timeline)
        print("\n共 %d 个文件。改完文字后跑「导回字幕」，或："
              % len(rows))
        print("  python srt_roundtrip.py import --srt \"%s\" --apply \"%s\""
              % (rows[0][0], rows[0][3]))
        return 0

    if a.cmd == "import":
        srt = a.srt
        media = a.apply
        if a.auto:
            srt = srt or _newest_srt()
            if not media:
                media = os.path.basename(srt)[:-4]      # 22.srt → 22
        if not srt:
            raise SystemExit("没给 --srt（或用 --auto 自动取最新的）。")
        if not os.path.exists(srt):
            raise SystemExit("srt 不存在：%s" % srt)
        print("把 srt 里的文字写回 Resolve：%s" % srt)
        print("时间轴和说话人取伴生文件，只有文字会变。")

        side = a.sidecar or (srt + ".speakers.json")
        if not os.path.exists(side):
            # SRT 被改名/复制后伴生文件对不上：同目录只有一个就直接用，
            # 有多个才要求显式指定 —— 猜错比报错更贵（说话人会整份错位）
            cands = glob.glob(os.path.join(os.path.dirname(os.path.abspath(srt)),
                                           "*.speakers.json"))
            if len(cands) == 1:
                side = cands[0]
                print("伴生文件按同名找不到，自动使用：%s" % os.path.basename(side))
            elif cands:
                print("找不到伴生文件，且同目录有 %d 个候选，请用 --sidecar 指定："
                      % len(cands))
                for c in cands:
                    print("  " + c)
            else:
                print("没有伴生文件：时间轴按 srt 毫秒折算（±1 帧），说话人会丢。")
        out = a.out or (os.path.splitext(srt)[0] + ".doc.json")
        try:
            doc, rep = import_srt(srt, side, a.fps or None, out)
        except ValueError as e:
            # ★ 时间码对不上这类问题要给人话，不要一屏 traceback
            print("导回失败：%s" % e)
            return 1
        print("SRT %d 条 / 伴生 %d 段 / 条数一致 %s / 帧率 %.2f"
              % (rep["cues"], rep["side"], rep["same_count"], rep["fps"]))
        print("无说话人段：%d" % rep["no_speaker"])
        print("已写出 %s" % out)
        if media:
            ok = apply_to_resolve(doc, media, rep["fps"],
                                  refresh_state=not a.no_state)
            return 0 if ok else 1
        print("（没给 --apply，只生成了 doc，没写进 Resolve）")
        return 0

    if a.cmd == "diff":
        with io.open(a.a, encoding="utf-8") as f:
            A = json.load(f)
        with io.open(a.b, encoding="utf-8") as f:
            B = json.load(f)
        errs, notes = diff_docs(A, B, a.fps)
        print("时间轴 / 说话人 / 词槽：%s" % ("全部一致 ✓" if not errs else "有差异 ✗"))
        for x in errs:
            print("  ✗ " + x)
        if notes:
            print("\n文字差异 %d 处（预期内）：" % len(notes))
            for x in notes:
                print("  " + x)
        return 0 if not errs else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
