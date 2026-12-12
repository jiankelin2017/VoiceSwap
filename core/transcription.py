# -*- coding: utf-8 -*-
"""SRT → Resolve 转录（Transcription）—— P1：识别完把结果写进 Resolve 的转录库

为什么要它
----------
Resolve 的「文本面板」只能编辑它自己的转录。我们把 ASR 结果写成同结构的
Transcription，用官方 `MediaPoolItem.SetTranscription()` 写回去，面板就显示
我们的中文；用户在里面删句，Resolve 自己 ripple、自己维护撤销。

关键约束（官方 README「Setting a Transcription」）
    · 需要 Studio 版 + 21.1.2 以上；
    · segments 升序、不重叠；每个 segment 有非空 words；每个 word 有 text；
    · 时间码是【素材源时间】，不是时间线时间 —— 所以要先做时间映射。

时间映射
--------
SRT 是时间线时间（land_srt 已经是校准到素材位置的绝对时间）。
时间线上的片段给出 (rec0, rec1, src0, speed)，于是：
    源帧 = src0 + (时间线帧 - rec0) × speed
一条字幕如果跨了片段边界，只保留第一段覆盖的部分（P1 先这样，重计时留给 P3）；
落在空隙里（被剪掉的区域）的字幕直接跳过。
"""
import io
import json
import os
import re

SENT_END = "。！？!?…"
_PUNCT = set(SENT_END + "，,、；;：:（）()《》【】〈〉“”‘’\"'…—·,.!?")
_PUNCT_STRIP = re.compile("[" + re.escape("".join(sorted(_PUNCT))) + "]+")


def strip_punctuation(text):
    """去掉标点，不动时间戳（标点本来就粘在前一个字上，删了不影响对齐）。"""
    return _PUNCT_STRIP.sub("", text or "")
TC_FMT = "%02d:%02d:%02d:%02d"


# ── SRT 解析 ────────────────────────────────────────────────────────
def parse_srt(path, fps):
    """返回 [(起始帧, 结束帧, 文本)]。容忍 BOM / CRLF / 无序号 / GBK 编码。

    编码为什么要猜：用户拿记事本或 WPS 改完 srt，"另存"可能变成 ANSI(GBK)。
    原来用 errors="replace" 硬解 UTF-8，中文会整片变成 �，再写回 Resolve
    就是把字幕写坏了 —— 宁可换一种编码重试。
    """
    with io.open(path, "rb") as f:
        blob = f.read()
    raw = None
    for enc in ("utf-8-sig", "gb18030"):
        try:
            raw = blob.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if raw is None:
        raw = blob.decode("utf-8", "replace")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for chunk in re.split(r"\n{2,}", raw):
        lines = [x for x in chunk.split("\n") if x.strip()]
        if not lines:
            continue
        i = next((k for k, x in enumerate(lines) if "-->" in x), None)
        if i is None:
            continue
        a, _, b = lines[i].partition("-->")
        s = _sec(a)
        e = _sec(b)
        if s is None or e is None:
            continue
        text = " ".join(" ".join(lines[i + 1:]).split())
        if not text:
            continue
        out.append((int(round(s * fps)), int(round(e * fps)), text))
    return out


def _sec(x):
    x = (x or "").strip()
    if not x:
        return None
    hms = x.split()[0].replace(",", ".").split(":")
    if len(hms) != 3:
        return None
    try:
        return int(hms[0]) * 3600 + int(hms[1]) * 60 + float(hms[2])
    except ValueError:
        return None


# ── 时间线 → 源时间映射 ─────────────────────────────────────────────
def timeline_clips(tl, kinds=("video",)):
    """列出时间线片段：rec0/rec1/src0/speed/item。按 rec0 排序。

    kinds 默认只扫视频轨；纯音频项目传 ("audio",)。
    """
    clips = []
    for kind in kinds:
        try:
            n = tl.GetTrackCount(kind) or 0
        except Exception:
            n = 0
        for i in range(1, n + 1):
            try:
                items = tl.GetItemListInTrack(kind, i) or []
            except Exception:
                items = []
            for it in items:
                try:
                    sp = it.GetSpeed()
                    if isinstance(sp, dict):      # 21.x 返回 {'Percentage':..,'PitchCorrection':..}
                        sp = sp.get("Percentage", 100.0)
                    speed = float(sp or 100.0) / 100.0
                except Exception:
                    speed = 1.0
                if speed <= 0:
                    speed = 1.0
                try:
                    clips.append({
                        "rec0": int(round(float(it.GetStart() or 0))),
                        "rec1": int(round(float(it.GetEnd() or 0))),
                        "src0": int(round(float(it.GetSourceStartFrame() or 0))),
                        "speed": speed,
                        "name": it.GetName() or "",
                        "item": it,
                    })
                except Exception:
                    continue
    clips.sort(key=lambda c: c["rec0"])
    return clips



def clip_at(clips, frame):
    """返回覆盖该时间线帧的片段；没有则 None。"""
    for c in clips:
        if c["rec0"] <= frame < c["rec1"]:
            return c
    return None


def map_to_source(cues, clips):
    """时间线帧 → 源帧。返回 (mapped, skipped)。

    一条字幕只认它起始位置所在的那一段；跨边界取第一段并截断；
    落在空隙（没有片段覆盖）就跳过。
    """
    mapped, skipped = [], 0
    for sf, ef, text in cues:
        c = clip_at(clips, sf)
        if c is None:
            skipped += 1
            continue
        e_clip = min(ef, c["rec1"])
        s0 = c["src0"] + int(round((sf - c["rec0"]) * c["speed"]))
        e0 = c["src0"] + int(round((e_clip - c["rec0"]) * c["speed"]))
        if e0 <= s0:
            skipped += 1
            continue
        mapped.append((s0, e0, text))
    return mapped, skipped


# ── 组段 + 时间码 ───────────────────────────────────────────────────
def fmt_tc(frame, fps):
    f = max(0, int(round(frame)))
    n = max(1, int(round(fps)))
    return TC_FMT % (f // (3600 * n) % 100, f // (60 * n) % 60,
                     f // n % 60, f % n)


def tc_to_frame(tc, fps):
    try:
        h, m, s, f = [int(x) for x in str(tc).split(":")]
    except Exception:
        return None
    return ((h * 60 + m) * 60 + s) * max(1, int(round(fps))) + f


_JIEBA = {"mod": None, "tried": False, "udict": None}
_UDICT = {"key": None, "words": []}     # 用户词典缓存：(mtime, size) -> 词列表


def _udict_path():
    """用户词典路径：core\\userdict.txt（jieba 用户词典格式）。"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "userdict.txt")


def _userdict_words(path=None):
    """读用户词典，返回词列表（长的优先）。

    ★ 为什么退路也要用它：jieba 默认不认识专有名词（"金铲铲" 会被切成
      "金铲"+"铲"），用户在词典里补上就是希望它**整体**算一个词。
      jieba 缺席时如果退成单字，词典就白写了 —— 切碎了照样搜不到。
    """
    p = path or _udict_path()
    try:
        st = os.stat(p)
        key = (int(st.st_mtime), st.st_size)
    except OSError:
        return []
    if _UDICT["key"] == key:
        return _UDICT["words"]
    words = []
    try:
        with io.open(p, "r", encoding="utf-8-sig") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                # jieba 用户词典格式：词 [词频] [词性]；只取第一个字段
                w = s.split()[0].strip()
                if w:
                    words.append(w)
    except (OSError, UnicodeDecodeError):
        words = []
    words.sort(key=len, reverse=True)      # 长的优先，免得短词先吃掉长词
    _UDICT["key"] = key
    _UDICT["words"] = words
    return words


def _cut_cjk_fallback(s, words):
    """没有 jieba 时的退路：按用户词典最长匹配切，其余按单字。

    ★ 切分前后拼回来必须完全相等：少字、多字都会让转录对不上原音。
    """
    if not words:
        return list(s)
    by_first = {}
    for w in words:
        by_first.setdefault(w[0], []).append(w)
    out, i, n = [], 0, len(s)
    while i < n:
        hit = None
        for w in by_first.get(s[i], ()):
            if s.startswith(w, i):
                hit = w
                break
        if hit:
            out.append(hit)
            i += len(hit)
        else:
            out.append(s[i])
            i += 1
    return out


def _reload_userdict(mod):
    """用户词典改了要能生效。

    ★ jieba 启动时 load 一次就不再管了：用户事后往词典里加的专有名词
      （游戏名、人名、产品名）会被永远切碎，搜索搜不到。
      词典文件变了就重新 load —— load 是"加词"，用户删掉的词不会消失
      （jieba 不支持删词），可以接受。
    """
    p = _udict_path()
    try:
        st = os.stat(p)
        key = (int(st.st_mtime), st.st_size)
    except OSError:
        return
    if _JIEBA.get("udict") == key:
        return
    try:
        mod.load_userdict(p)
    except Exception:
        return
    _JIEBA["udict"] = key


def _cut_cjk(s):
    """把一段连续中文切成词。

    首选 jieba（真词切分）；jieba 缺席时退到"用户词典最长匹配"：
    词典里的专有名词整体保留，其余按单字 —— 搜索不如 jieba 准，
    但至少不会把用户明确登记过的词切碎。
    """
    if not _JIEBA["tried"]:
        _JIEBA["tried"] = True
        try:
            import logging

            import jieba
            jieba.setLogLevel(logging.WARNING)   # 别在 pythonw 里吐 "Building prefix dict"
            jieba.initialize()                   # 首次加载词典约 0.5~1 秒，预热掉
            _JIEBA["mod"] = jieba
        except Exception:
            _JIEBA["mod"] = None
    mod = _JIEBA["mod"]
    if mod is None:
        return _cut_cjk_fallback(s, _userdict_words())
    _reload_userdict(mod)
    return [w for w in mod.cut(s) if w.strip()]


def split_tokens(text):
    """把一段文本切成"词"：中文按词（jieba），连续 ASCII 字母/数字算一个，
    标点粘到前一个词上。

    ★ 为什么按词而不是按字（v2.1.0 改）：
      Resolve 转录面板的搜索是【按 word 匹配】的 —— word 之间视为有分隔。
      切成单字时「晚上」在 Resolve 眼里是两个词，必须输入「晚 上」才能
      搜到（字幕管理那条路是纯文本，不受影响，于是两边行为不一致）。
      按词切之后搜「晚上」即可命中。

    ★ 代价：Resolve 的 charsPerLine 只能在词边界折行，粒度从"任意字"变成
      "词边界"。14 字/行会浮动到 12~16 字。这是搜索可用的必要代价 ——
      相比"每次搜台词都要手动加空格"，这点浮动可以接受。
    """
    if not text:
        return []

    out = []
    buf_ascii = ""
    buf_cjk = ""

    def flush_cjk():
        nonlocal buf_cjk
        if buf_cjk:
            out.extend(_cut_cjk(buf_cjk))
            buf_cjk = ""

    def flush_ascii():
        nonlocal buf_ascii
        if buf_ascii:
            out.append(buf_ascii)
            buf_ascii = ""

    for ch in text:
        if ch.isascii() and (ch.isalnum() or ch in "_+-."):
            flush_cjk()
            buf_ascii += ch
        elif ch.isspace():
            flush_cjk()
            flush_ascii()
        elif ch in _PUNCT:
            # ★ 标点粘到前一个词上：单独一个"。"当 word 会被 Resolve 拒收
            flush_cjk()
            flush_ascii()
            if out:
                out[-1] += ch
            else:
                buf_ascii += ch
        else:
            flush_ascii()
            buf_cjk += ch
    flush_cjk()
    flush_ascii()
    return out


def _tokens_with_times(sf, ef, text):
    """把一条字幕按字数比例切给它的词块，返回 [(起, 止, 词)]。"""
    toks = split_tokens(text)
    if not toks:
        return [(sf, ef, text)]
    # 帧数比词还少：再切下去只能让时间倒挂，干脆整条当一个词
    if ef - sf < len(toks):
        return [(sf, ef, text)]
    total = sum(len(t) for t in toks) or 1
    span = max(len(toks), ef - sf)
    out, cur = [], sf
    for i, t in enumerate(toks):
        if i == len(toks) - 1:
            end = ef
        else:
            end = cur + max(1, int(round(span * len(t) / total)))
            end = min(end, ef - (len(toks) - 1 - i))
        if end <= cur:
            end = cur + 1
        out.append((cur, end, t))
        cur = end
    return out


# Resolve 会合并「段间空隙 < 1 秒」的相邻转录段。实测（同一份 doc 写两段）：
#   间隙 0 / 3 / 6 / 15 帧（0–0.5 秒）→ 读回 1 段（被合并）
#   间隙 30 / 60 帧（1–2 秒）      → 读回两段 + Resolve 自己补的 "(...)"
# 而且 1 帧 / 0.5 秒的显式 "(...)" 分隔段也拦不住合并，只有 ≥1 秒的真空隙才行。
# 对照：同一段 30 秒素材，Resolve 自己的官方转录也是 1 段 —— 连续讲话就是这个粒度。
# 所以切段阈值必须 ≥ 1 秒：小于 1 秒写出去的边界一定被抹掉，只会让
# 「写入 N 段」的日志骗人（实测文件夹模式 22 段 → 读回 1 段）。
RESOLVE_SEG_GAP_SEC = 1.0


def build_doc(cues, fps, gap=RESOLVE_SEG_GAP_SEC, max_chars=28, language="zh-CN",
              tokenize=True, strip_punct=False):
    """[(起始帧, 结束帧, 文本)] → SetTranscription 要的 dict。

    ★ 换段只按「停顿 ≥ gap（默认 1 秒）」一条规则。
      max_chars / 句末标点切出来的边界是首尾相接的（间隙 0），Resolve 一定
      合并回去，写了等于没写。段内的字怎么分行交给 SRT（按字数打包）。
      max_chars 保留在签名里只为兼容老调用，不再参与换段。
    """
    groups, cur = [], []
    for sf, ef, text in cues:
        if cur and (sf - cur[-1][1]) / fps >= gap:
            groups.append(cur)
            cur = []
        cur.append((sf, ef, text))
    if cur:
        groups.append(cur)

    segs = []
    prev_end = -1
    for g in groups:
        words = []
        for sf, ef, text in g:
            if sf < prev_end:
                sf = prev_end
            if ef <= sf:
                ef = sf + 1
            if tokenize:
                for s2, e2, t2 in _tokens_with_times(sf, ef, text):
                    if strip_punct:
                        t2 = strip_punctuation(t2)
                        if not t2:
                            continue        # 只剩标点：整词丢掉，时间轴不受影响
                    if s2 < prev_end:
                        s2 = prev_end
                    if e2 <= s2:
                        e2 = s2 + 1
                    words.append({"start": fmt_tc(s2, fps),
                                  "end": fmt_tc(e2, fps), "text": t2})
                    prev_end = e2
            else:
                wt = strip_punctuation(text) if strip_punct else text
                if not wt:
                    continue
                words.append({"start": fmt_tc(sf, fps), "end": fmt_tc(ef, fps),
                              "text": wt})
                prev_end = ef
        if not words:
            continue
        segs.append({
            "start": words[0]["start"],
            "end": words[-1]["end"],
            "text": "".join(w["text"] for w in words),
            "words": words,
        })
    return {"language": language, "segments": segs}


def validate(doc, fps):
    """官方硬要求自检：段非空、词非空、升序、不重叠。返回问题列表。"""
    issues = []
    segs = (doc or {}).get("segments") or []
    if not segs:
        return ["segments 为空"]
    prev = -1
    for i, sg in enumerate(segs):
        if not str(sg.get("text") or "").strip():
            issues.append("第 %d 段 text 为空" % (i + 1))
        ws = sg.get("words") or []
        if not ws:
            issues.append("第 %d 段没有 words" % (i + 1))
            continue
        for w in ws:
            if not str(w.get("text") or "").strip():
                issues.append("第 %d 段有空 word" % (i + 1))
            f0 = tc_to_frame(w.get("start"), fps)
            f1 = tc_to_frame(w.get("end"), fps)
            if f0 is None or f1 is None:
                issues.append("第 %d 段时间码非法" % (i + 1))
                continue
            if f1 <= f0:
                issues.append("第 %d 段 word 时长非正" % (i + 1))
            if f0 < prev:
                issues.append("第 %d 段 word 与前一个重叠/倒退" % (i + 1))
            prev = max(prev, f1)
    return issues


# ── 结构衰减度量（#6）────────────────────────────────────────────────
def measure_struct(doc, back, fps):
    """写入 vs 回读的结构衰减。

    官方会重排（实测 244 段→37 段、364 段→39 段），所以"借来的结构"到底
    还剩多少必须量出来。按【时间重叠】匹配，不按段序号 —— 段数已经变了。

    返回：w_segs/r_segs（段数）、w_words/r_words（词数）、
          spk_alive（回读段里 speaker 能唯一对上写入段的个数）、
          spk_clash（回读段跨了多个不同 speaker 的个数 —— 合并把两个人拼一起了）。
    算不出来给 -1，绝不抛异常。
    """
    ws = (doc or {}).get("segments") or []
    rs = (back or {}).get("segments") or []
    if not ws or not rs:
        return {"w_segs": len(ws), "r_segs": len(rs), "w_words": -1,
                "r_words": -1, "spk_alive": -1, "spk_clash": -1}

    def _span(s):
        try:
            return (tc_to_frame(s["start"], fps), tc_to_frame(s["end"], fps))
        except Exception:
            return None, None

    wspans = [(_span(s), s.get("speaker") or "") for s in ws]
    alive = clash = 0
    for r in rs:
        a, b = _span(r)
        if a is None or b is None:
            continue
        spks, ov_total = set(), 0
        for (sa, sb), spk in wspans:
            if sa is None:
                continue
            ov = min(b, sb) - max(a, sa)
            if ov > 0:
                ov_total += ov
                if spk:
                    spks.add(spk)
        if ov_total <= 0:
            continue
        if len(spks) == 1:
            alive += 1
        elif len(spks) > 1:
            clash += 1
    return {"w_segs": len(ws), "r_segs": len(rs),
            "w_words": sum(len(s.get("words") or []) for s in ws),
            "r_words": sum(len(s.get("words") or []) for s in rs),
            "spk_alive": alive, "spk_clash": clash}


# ── 写入 Resolve ────────────────────────────────────────────────────
def _readback_segments(item):
    """读回一个媒体项的转录段数；读不到返回 0，调用出错返回 -1。

    ★ 时间线媒体项的转录可能只在其中一种读法里可见（实测：新建时间线是嵌套读
      GetTranscription(True) 能读到、普通读恒为 None；旧时间线正好相反），所以
      先试嵌套读再退回普通读。素材媒体项两种读法都能读到。
      只看 SetTranscription 的返回值会把"写成功"和"没写进去"混为一谈。
    """
    for args in ((True,), ()):
        try:
            tr = item.GetTranscription(*args)
        except TypeError:
            continue
        except Exception:
            return -1
        if isinstance(tr, dict):
            return len(tr.get("segments") or [])
        return 0
    return -1


def inject_doc(mp, tl, doc, fps, backup_key=None, media=None, skipped=0, log=print):
    """把已经组好的转录 doc 写进 Resolve（素材项 + 时间线媒体项）。

    backup_key 用于给旧转录备份命名；media 为 None 时取时间线第一个片段的素材。
    """
    out = {"ok": False, "segments": 0, "words": 0, "media": "",
           "timeline_item": False, "timeline_item_readback": 0,
           "skipped": skipped, "backup": "", "err": ""}

    issues = validate(doc, fps)
    if issues:
        out["err"] = "转录结构不合规：" + "；".join(issues[:3])
        return out
    segs = doc.get("segments") or []
    out["segments"] = len(segs)
    out["words"] = sum(len(s["words"]) for s in segs)

    if media is None:
        clips = timeline_clips(tl)
        if not clips:
            out["note"] = "时间线上没有视频片段，未写转录"
            return out
        try:
            media = clips[0]["item"].GetMediaPoolItem()
        except Exception:
            media = None
    if media is None:
        out["err"] = "取不到素材的媒体池项"
        return out
    try:
        out["media"] = media.GetName() or ""
    except Exception:
        pass

    # 写前备份（避免把 Resolve 自己那份覆盖后再也拿不回来）
    # ★ 只备份一次：bak 已存在（且非空）就不写。以前每次写前都备份，
    #   第二次运行时备份到的正是我们上一轮写进去的文字，官方原文被永久
    #   覆盖 —— 国参传奇那份带 228 个中文字的「官方转录」就是这么丢的
    #   （它其实是我们自己的输出）。
    try:
        old = media.GetTranscription() or {}
        if (old.get("segments") or []):
            bak = (backup_key or "transcription") + ".transcription.bak.json"
            if os.path.exists(bak) and os.path.getsize(bak) > 2:
                out["backup"] = bak
                out["backup_kept"] = True     # 已有备份，本轮没覆盖
            else:
                with io.open(bak, "w", encoding="utf-8", newline="\n") as bf:
                    bf.write(json.dumps(old, ensure_ascii=False))
                out["backup"] = bak
    except Exception:
        pass

    if not hasattr(media, "SetTranscription"):
        out["err"] = "该版本没有 SetTranscription（需 Studio + 21.1.2 以上）"
        return out

    try:
        out["ok"] = bool(media.SetTranscription(doc))
    except Exception as e:
        out["err"] = "SetTranscription 失败：%s: %s" % (type(e).__name__, e)
        return out
    if not out["ok"]:
        out["err"] = "SetTranscription 返回 False（非 Studio / 结构被拒 / 媒体被占用）"
        return out

    # 时间线媒体项上也写一份。实测面板读的是【素材媒体项】：素材项被官方转录覆盖后
    # 面板立刻显示官方文本，而时间线媒体项里仍是我们的。所以这份只是让时间线级
    # 接口（GetTranscription(True)）也能看到我们的文本。
    # 媒体池"监视文件夹"里的素材可能不在任何时间线上，这时 tl 为 None。
    # ★ 写完读回校验一遍（先嵌套读再普通读），只看返回值会漏掉"写不进去"。
    try:
        tli = tl.GetMediaPoolItem() if tl is not None else None
        if tli is not None and hasattr(tli, "SetTranscription"):
            out["timeline_item"] = bool(tli.SetTranscription(doc))
            if out["timeline_item"]:
                n = _readback_segments(tli)
                out["timeline_item_readback"] = n
                if n <= 0:
                    log("[transcription] 时间线媒体项写入后读回为空（不影响面板：面板读的是素材媒体项）")
    except Exception as e:
        log("[transcription] 写时间线媒体项失败（不影响素材级）：%s" % e)

    tli_state = "未写"
    if out.get("timeline_item"):
        n = out.get("timeline_item_readback", -1)
        tli_state = ("已写，读回 %d 段" % n) if n > 0 else "已写但读回为空"
    log("[transcription] 写入完成：%d 段 / %d 词；素材=%s；时间线媒体项=%s"
        % (out["segments"], out["words"], out["media"], tli_state))
    return out


def inject(mp, tl, srt_path, log=print):
    """把一份【时间线时间】的 SRT 映射成源时间后写进 Resolve 转录库。"""
    try:
        fps = float(tl.GetSetting("timelineFrameRate") or 30) or 30.0
    except Exception:
        fps = 30.0

    cues = parse_srt(srt_path, fps)
    if not cues:
        return {"ok": False, "err": "SRT 里没有可用条目", "segments": 0,
                "words": 0, "skipped": 0, "media": "", "timeline_item": False,
                "backup": ""}
    clips = timeline_clips(tl)
    if not clips:
        return {"ok": False, "note": "时间线上没有视频片段，未写转录",
                "err": "", "segments": 0, "words": 0, "skipped": 0,
                "media": "", "timeline_item": False, "backup": ""}

    mapped, skipped = map_to_source(cues, clips)
    if not mapped:
        return {"ok": False, "err": "字幕全部落在空隙里（没有可映射的片段）",
                "segments": 0, "words": 0, "skipped": skipped, "media": "",
                "timeline_item": False, "backup": ""}

    doc = build_doc(mapped, fps)
    c0 = clip_at(clips, cues[0][0]) or clips[0]
    media = None
    try:
        media = c0["item"].GetMediaPoolItem()
    except Exception:
        media = None
    return inject_doc(mp, tl, doc, fps, backup_key=srt_path, media=media,
                      skipped=skipped, log=log)
