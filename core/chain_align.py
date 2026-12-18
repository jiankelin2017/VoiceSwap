# -*- coding: utf-8 -*-
"""模式三 · 时间重叠对齐（纯离线，不连 Resolve）。

场景
----
官方先转录完（有 speaker、有真实词级时间），我们串行识别同一素材。
本模块负责：把我们的文字按时间切进官方的段里 —— start / end / speaker 原样
继承，words 只借官方的时间边界，文字换成我们的。

为什么用时间对齐，不用文字对齐
------------------------------
官方文字可能错得离谱（"金铲铲" → "新产产"），拿它跟我们的文字比相似度会
大面积失配；时间戳不会骗人。所以主判据是时间重叠，文字只在段内按字数切。

三段式
------
① 我们的每段文字按字数均分成字符流，每个字符带一个时间点
   （我们没有词级时间，只有段级；段内均分是当前能拿到的最细粒度）
② 每个字符按时间点落到官方段；整段落在官方非语音段（"(...)" / "[Music]"
   等）里的我们的段，先整段丢弃 —— 那是幻听，不能写进正文
③ 每个官方段收集到的字 → 新 text；再按字数把新 text 铺回官方 words 的时间槽，
   高亮节奏因此跟官方真实发音走，而不是整段均分

官方结构不可用（词级时间基本缺失）时**一个字都不写**，由上层保留官方原文。

用法
----
    python chain_align.py --official tr.json --ours seg.json --out-prefix chain
不传参数则用本次实测的默认路径。
"""
import argparse
import bisect
import io
import json
import re
import sys

try:
    import tctime as _TC
except ImportError:            # 独立运行/被拷走时补 core 目录
    import os as _os
    sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    import tctime as _TC

PLACEHOLDER = "(...)"


# ---------------------------------------------------------------- 时间码

def tc2s(tc, fps):
    """HH:MM:SS:FF / HH:MM:SS;FF → 真实秒数。

    ★ 时间码字段用整数时基（30fps 时基 :25 就是第 25 帧），但换算成秒
      必须用实际帧率（29.97 不是 30）：否则 1 小时素材会和 ASR 的真实秒
      差 3.6 秒。丢帧时间码（分号）按官方规则扣除跳过的帧号。
    """
    fr = _TC.tc_to_frame(tc, fps, drop_frame=None)
    if fr is None:
        # 保持旧调用方的异常类型（解析失败会让上层 catch Exception）
        h, m, s, f = (int(x) for x in str(tc).split(":"))
        return h * 3600 + m * 60 + s + f / float(max(1, int(round(fps))))
    return _TC.frame_to_seconds(fr, fps)


def s2tc(sec, fps, drop_frame=False):
    """秒 → HH:MM:SS:FF（drop_frame=True 时输出分号丢帧时间码）。"""
    if sec < 0:
        sec = 0.0
    return _TC.seconds_to_tc(sec, fps, drop_frame=drop_frame)


def _has_df(tcs):
    for tc in tcs or ():
        if _TC.is_df_tc(tc):
            return True
    return False


def guess_fps(segs, dur):
    """从官方时间码反推帧率。

    关键约束：fps 必须大于最大帧号 —— 时间码里出现过 :27、:29 的话，
    25fps 及以下直接排除（25fps 不可能有第 27 帧）。不排除的话，
    短素材上 25 反而可能算出更小的误差，选错。
    """
    if not segs:
        return 25.0
    max_frame = 0
    for s in segs:
        for tc in (s["start"], s["end"]):
            max_frame = max(max_frame, int(tc.split(":")[3]))
    h, m, sec, f = (int(x) for x in segs[-1]["end"].split(":"))
    base = h * 3600 + m * 60 + sec
    cands = [23.976, 24, 25, 27, 29.97, 30, 50, 59.94, 60]
    cands = [c for c in cands if c > max_frame]
    if not cands:
        return 30.0
    if dur:
        return min(cands, key=lambda c: abs(base + f / c - dur))
    return min(cands, key=lambda c: abs(c - 30))


# ---------------------------------------------------------------- 读数据

def load_official(path):
    """官方转录 → {language, segments, dur}。"""
    with io.open(path, encoding="utf-8") as f:
        d = json.load(f)
    return d.get("language") or "zh-CN", d["segments"]


def load_our_segs(path):
    """我们引擎的段级缓存 → [(start_sec, end_sec, text, words)]。

    兼容两种：asr_engine 的 seg_*.json（segs 是 {"a-b": {...}}），
    以及普通 [{start,end,text}] 列表。
    words 是引擎的逐字时间 [[字, 相对起, 相对止], ...]，部分段为空
    （对齐器只对长片段跑），空的就退回段内均分。
    """
    with io.open(path, encoding="utf-8") as f:
        d = json.load(f)
    out, dur = [], 0.0
    raw = d.get("segs") if isinstance(d, dict) else d
    dur = float(d.get("dur") or 0) if isinstance(d, dict) else 0.0
    if isinstance(raw, dict):
        for k, v in raw.items():
            m = re.match(r"^\s*([\d.]+)\s*-\s*([\d.]+)\s*$", k)
            if not m:
                continue
            out.append((float(m.group(1)), float(m.group(2)),
                        (v or {}).get("t") or "", (v or {}).get("w") or []))
    elif isinstance(raw, list):
        for v in raw:
            out.append((float(v["start"]), float(v["end"]), v.get("text") or "",
                        v.get("words") or []))
    out.sort()
    return out, dur


# ---------------------------------------------------------------- 文本处理

def strip_punct(text):
    """去掉标点与空白。用 unicodedata 分类，不维护字符表。

    ★ 只用于【对齐】：和官方文字做锚点匹配时，两边都必须去标点，
      否则 "所以，就是说" 和 "所以就是说" 永远匹配不上。
      **不要拿它处理写出去的正文** —— 正文必须带标点，见 kept_positions()。
    """
    import unicodedata
    return "".join(ch for ch in text
                   if not unicodedata.category(ch).startswith("P")
                   and not ch.isspace())


# ── 正文标点策略（选项 B）──────────────────────────────────────────
# 为什么正文必须带标点
# --------------------
# Resolve 的「从音频创建字幕」在转录里找标点决定在哪里提前断行。实测同一份
# 素材、同一个宽度上限（约 8 字）：
#   官方转录带 25 个逗号 + 2 个问号 → 字幕 64 条，行长 4/6/7/8 自然散开
#   我们去掉全部标点             → 字幕 60 条，其中 54 条都是满 8 字硬切
# 硬切的后果是把词劈开：「示例|参也是」「干什|么」「病|人」「十五|年」。
#
# 保留哪些
# --------
# 官方转录里【没有句号】，只有逗号和问号。句号会让行过碎，所以按官方风格
# 只去句号，其余标点（，、？！：；""''（）《》…—）全留。
DROP_PUNCT = set("。.")          # 只去句号（中文句号 / 英文句点）


def kept_positions(text):
    """返回 (去标点后的文本, 每个保留字在原文里的下标)。

    与 strip_punct 用同一套判据，保证下标能一一对上字符流。
    """
    import unicodedata
    out, pos = [], []
    for i, ch in enumerate(text or ""):
        if unicodedata.category(ch).startswith("P") or ch.isspace():
            continue
        out.append(ch)
        pos.append(i)
    return "".join(out), pos


def _keep_body_char(text, i, ch):
    """正文该不该保留这个字符：去句号，但保留英文/数字里的点号（3.5、v1.2）。

    ★ 空白必须保留：英文单词靠空格分隔，以前 clean_out 连空格一起删，
      会把 "Hello world" 拼成 "Helloworld"。中文文本一般没有空白，
      保留空白不会改变原有结果。
    """
    if ch in DROP_PUNCT:
        if (ch == "." and 0 < i < len(text) - 1
                and text[i - 1].isdigit() and text[i + 1].isdigit()):
            return True
        return False
    return True


def clean_out(text):
    """正文清洗：去句号（保留小数点/版本号里的点），保留空白与其余标点。"""
    s = text or ""
    return "".join(ch for i, ch in enumerate(s)
                   if _keep_body_char(s, i, ch))


# ★ 官方「这段没人说话」的写法不止一种。实测出现过：
#     (...)                          ← 原版静音占位
#     [Music] / (Music)              ← 音乐段
#     (singing in foreign language)  ← 外语演唱
#   以前只认 "(...)"，其余都被当成有声段 —— 结构判据、静音段剔除、
#   SRT 过滤三处跟着一起误判。
_MARK_BRACKET = re.compile(r"[\(（\[\【｛{][^\)）\]\】｝}]{0,60}[\)）\]\】｝}]")
_MUSIC_SYMBOLS = "♪♫♬♩"


def is_placeholder(text):
    """整段只有非语音标记（静音 / 音乐 / 外语演唱 …）。

    ★ 判据：把括号里的说明整段拿掉之后，还剩不剩实字。
        "(...)"                         → 空 → 占位
        "[Music]"                       → 空 → 占位
        "(singing in foreign language)" → 空 → 占位
        "（笑）好的"                     → 剩「好的」 → 有声
      这样不必维护一张英文标记词表，官方换个新标记也能认出来。
    ★ 代价：整段就是一句括号旁白（如「（旁白）」）会被判成非语音。
      这类段本来也没有可对齐的字，判成非语音更接近事实。
    """
    t = (text or "").strip()
    if not t:
        return True
    rest = _MARK_BRACKET.sub("", t)
    for ch in _MUSIC_SYMBOLS:
        rest = rest.replace(ch, "")
    return strip_punct(rest) == ""


# 判定「整段落在静音区间里」时留的边距。0.15 秒够吸收时间码取整误差，
# 又不至于把贴着音乐段结束处开口的那句话误判进来。
MUTE_MARGIN_SEC = 0.15


def mute_spans(official_segs, fps):
    """官方转录里的非语音区间（秒）。"""
    out = []
    for s in (official_segs or []):
        if not is_placeholder(s.get("text")):
            continue
        try:
            out.append((tc2s(s["start"], fps), tc2s(s["end"], fps)))
        except Exception:
            continue
    return out


def drop_mute_ours(our_segs, spans, margin=MUTE_MARGIN_SEC):
    """丢掉整段落在官方静音区间里的「我们的字」。→ (保留段, 段数, 字数)。

    ★ 只丢【整段都在】静音区间里的段，不做逐字剔除。我们的逐字时间是
      段内均分或吸附来的，一个字的时间落进静音，不代表这个字是幻听 ——
      它可能只是段尾偏了几百毫秒。整段判定才不会把正常台词的头尾削掉。
    ★ 目标病例：国参传奇 0~30s 是纯音乐，官方标 "(Music)"，我们幻听出
      一个「啊」，被当成正文写进了转录。
    """
    if not spans:
        return our_segs, 0, 0
    kept, n, chars = [], 0, 0
    for st, en, text, words in our_segs:
        t = strip_punct(text)
        if t and any(st >= a + margin and en <= b - margin for a, b in spans):
            n += 1
            chars += len(t)
            continue
        kept.append((st, en, text, words))
    return kept, n, chars


# ---------------------------------------------------------------- 字符流

def _build_stream(our_segs, strip=True):
    """我们的段 → 字符流 [(时间, 字, 是否词首)]。

    有逐字时间就用（更准），没有就段内均分。逐字时间里词与词的间隙是
    天然切分点，后面切分时优先吸附过去，避免把"功效"劈成"功"+"效"。
    """
    out = []
    for st, en, text, words in our_segs:
        t = strip_punct(text) if strip else text
        if not t:
            continue
        joined = "".join((strip_punct(w[0]) if strip else w[0]) for w in words) if words else ""
        if words and joined == t:                 # 逐字时间与正文一致才敢用
            for wtxt, ws, we in words:
                w = strip_punct(wtxt) if strip else wtxt
                if not w:
                    continue
                a, b = st + float(ws), st + float(we)
                span = max(b - a, 1e-3)
                for i, ch in enumerate(w):
                    out.append((a + span * (i + 0.5) / len(w), ch, i == 0))
        else:
            span = max(en - st, 1e-3)
            for i, ch in enumerate(t):
                out.append((st + span * (i + 0.5) / len(t), ch, i == 0))
    return out


def _build_posmap(our_segs, strip=True):
    """与 _build_stream 一一对应的 (段下标, 原文下标)。

    字符流是去标点的（为了和官方文字做锚点匹配），但写出去的正文必须带
    标点 —— 这张表就是两者之间的桥：流里第 i 个字，来自第 si 段的第 op 个字。
    """
    out = []
    for si, (st, en, text, words) in enumerate(our_segs):
        t = strip_punct(text) if strip else (text or "")
        if not t:
            continue
        if strip:
            kept, pos = kept_positions(text)
            if len(kept) != len(t):        # 理论上不会不等；不等就退化成顺序
                pos = list(range(len(text)))[:len(t)]
        else:
            pos = list(range(len(text)))
        out.extend((si, p) for p in pos)
    return out


def _stream_bounds(st, en, tgt, words, strip=True):
    """逐字【边界】时间，长度 = len(tgt) + 1。返回 (数组, 是否真的用了词时间)。

    ★ 为什么是边界而不是字符中点（1.3.6.4 的第二刀）：输出词是按字符区间
      切的，词 [i, j) 的起止就是「第 i 个字之前」和「第 j 个字之后」这两个
      边界。用字符中点再线性插值，词起点会差半个字宽 —— 实测 1.15 字/词时
      约 0.15 秒，正好是用户说的"个别字幕和时间轴对不上"。直接给边界，
      词边界落在某个词的第一个字上时，取到的就是那个词的真实起始时刻。

    ★ 第二个返回值不能省：段内均分出来的也是"时间"，但它只是假时间。
      调用方必须能分辨，否则会拿假时间顶替官方词槽锚点 —— 比 1.3.6.3 更差。
    """
    if words:
        joined = "".join((strip_punct(w[0]) if strip else w[0]) for w in words)
        if joined == tgt:
            out, last_end = [], None
            for wtxt, ws, we in words:
                w = strip_punct(wtxt) if strip else wtxt
                if not w:
                    continue
                a, b = st + float(ws), st + float(we)
                span = max(b - a, 1e-3)
                n = len(w)
                for k in range(n):
                    out.append(a + span * k / n)   # 第 k 个字之前的边界
                last_end = b
            if last_end is not None:
                out.append(last_end)
            if len(out) == len(tgt) + 1:           # 一字不差才敢用
                return out, True
    span = max(en - st, 1e-3)
    n = len(tgt)
    return [st + span * i / max(1, n) for i in range(n + 1)], False


def _seg_char_times(st, en, text, words, strip=True):
    """一个我们自己的段 → 逐字【边界】时间数组，长度 = len(text) + 1。

    ★ 为什么必须「含标点」：交出去的正文是带标点的（选项 B），
      remap_words 要按正文的字符下标查时间，下标必须和正文一一对应。
      标点自己没有发音时间，它的边界就用相邻那个字的边界。
    ★ 没有可用的词时间时返回 None（不是均分数组）—— 见 _stream_bounds 注释。
    """
    text = text or ""
    n = len(text)
    if n == 0:
        return None
    if strip:
        _kept, kpos = kept_positions(text)
        tgt = _kept
    else:
        kpos = list(range(n))
        tgt = text
    bt, real = _stream_bounds(st, en, tgt, words, strip)
    if not real:
        return None                        # 假时间：交给官方词槽锚点去管
    arr = [None] * (n + 1)
    k = 0
    for p in range(n):
        if k < len(kpos) and kpos[k] == p:
            arr[p] = bt[k]
            k += 1
        else:                              # 标点：用它后面那个字的边界
            arr[p] = bt[k] if k < len(bt) else bt[-1]
    arr[n] = bt[-1]
    # 洞：先借前一个边界，段首再借后一个
    last = None
    for i in range(n + 1):
        if arr[i] is None:
            arr[i] = last
        else:
            last = arr[i]
    nxt = None
    for i in range(n, -1, -1):
        if arr[i] is None:
            arr[i] = nxt
        else:
            nxt = arr[i]
    for i in range(1, n + 1):              # 轻微倒退按前值压平（噪声，不否决）
        if arr[i] is not None and arr[i - 1] is not None and arr[i] < arr[i - 1]:
            arr[i] = arr[i - 1]
    if arr[0] is None or arr[n] is None:
        return None                        # 整段一个字都没时间
    return arr


def _build_ctimes(our_segs, strip=True):
    """our_segs → 每个段的逐字边界时间（下标与 our_segs 对齐；无真时间则为 None）。"""
    return [_seg_char_times(float(st), float(en), text or "",
                            list(words or []), strip)
            for st, en, text, words in our_segs]


def attach_words(blocks, words_abs, strip=True):
    """把全局逐字时间按【文字】对位切进块里，填进 our_segs 第 4 项。

    ★ 1.3.6.4 的意义：此前 daemon 传的是
        our = [(s, e, t, []) for s, e, t in blocks]
      第四个字段恒为空列表 —— 我们自己的逐字时间在这一步被整体丢掉，
      于是 _build_stream 只能段内均分，切点全靠"假时间"，remap_words 也只能
      借官方词槽再吸附（差 0.2~0.4 秒）。接上之后时间是逐字真实的。

    ★ 为什么按文字而不是按时间窗（踩过的坑）：块和词是两套切法，块经常从
      词中间开始/结束，按时间窗切出来会多带半截邻居的字，_build_stream 的
      「拼接一字不差」检查直接不过 —— 实测 67 块 0 块通过，逐字时间一个字
      都没用上。按文字对位则是精确的：块文字和词文字本来就来自同一份识别
      结果，拼起来应当一字不差；差几个字就用 difflib 找回来。

    返回 [(start, end, text, [(块内文字片段, 相对起, 相对止), ...]), ...]。
    第 4 项为空 = 这个块拿不到逐字时间，下游自动退回官方词槽锚点。
    """
    import unicodedata

    bl = [(float(s), float(e), t) for s, e, t in blocks]
    if not words_abs or not bl:
        return [(s, e, t, []) for s, e, t in bl]

    def keep(ch):
        if not strip:
            return True
        return not (unicodedata.category(ch).startswith("P") or ch.isspace())

    # ① 块文字 → 去标点字符流，记下每个字符的归属（块下标, 块内下标）
    T, towner = [], []
    for bi, (_s, _e, t) in enumerate(bl):
        for ci, ch in enumerate(t or ""):
            if not keep(ch):
                continue
            T.append(ch)
            towner.append((bi, ci))

    # ② 逐字时间线 → 同样的字符流，记下每个字符的时刻、所属词、词内序号
    W, wtime, wid, wpos, wspan = [], [], [], [], []
    for wi, w in enumerate(sorted(words_abs, key=lambda x: float(x[1]))):
        wtxt = str(w[0] or "")
        try:
            a, b = float(w[1]), float(w[2])
        except (TypeError, ValueError):
            continue
        kept = [ch for ch in wtxt if keep(ch)]
        if not kept:
            continue
        span = max(b - a, 1e-3)
        n = len(kept)
        for k, ch in enumerate(kept):
            W.append(ch)
            wtime.append(a + span * (k + 0.5) / n)
            wid.append(wi)
            wpos.append(k)
            wspan.append((a, b, n))
    if not W or not T:
        return [(s, e, t, []) for s, e, t in bl]

    # ③ 两边对位：一字不差就直通，否则用 difflib 找回对应关系
    Ts, Ws = "".join(T), "".join(W)
    t2w = [None] * len(T)
    if Ts == Ws:
        t2w = list(range(len(T)))
    elif abs(len(Ts) - len(Ws)) <= max(32, len(Ts) // 3):
        import difflib
        sm = difflib.SequenceMatcher(None, Ws, Ts, autojunk=False)
        for a, b, n in sm.get_matching_blocks():
            for k in range(n):
                t2w[b + k] = a + k
    # 对不上的字（识别/纠错差异）挂到相邻词上，别让它断出一个"无时间碎片"
    last = None
    for i in range(len(t2w)):
        if t2w[i] is None:
            t2w[i] = last
        else:
            last = t2w[i]
    nxt = None
    for i in range(len(t2w) - 1, -1, -1):
        if t2w[i] is None:
            t2w[i] = nxt
        else:
            nxt = t2w[i]

    # ④ 逐块把「连续同词」的字符聚成一个片段
    #   ★ t2w 存的是【W 的字符下标】，要再查 wid/wtime 换成"第几个词 + 时刻"。
    #     直接拿字符下标当词下标用，会让每个字自成一"词"，时间被摊成单字宽度。
    per = {}
    for ti, (bi, ci) in enumerate(towner):
        wi = t2w[ti]
        if wi is None:
            per.setdefault(bi, []).append((ci, None, None, None))
        else:
            per.setdefault(bi, []).append(
                (ci, wid[wi], wpos[wi], wspan[wi]))

    out = []
    for bi, (s, e, t) in enumerate(bl):
        groups, cur = [], None
        for ci, wi, k, sp in per.get(bi) or []:
            if cur is not None and wi is not None and wi == cur[0]:
                cur[1].append((ci, k))
            else:
                cur = (wi, [(ci, k)], sp)
                groups.append(cur)
        rel = []
        for wi, arr, sp in groups:
            if wi is None or sp is None:
                continue
            c0, c1 = arr[0][0], arr[-1][0]
            piece = (t or "")[c0:c1 + 1]        # 连标点一起带上，拼接才不丢字
            # ★ 时间用【词的真实起止】按词内序号切，不是"中点 ± 半个字宽"。
            #   实测单字词用中点±0.06 估，边界能偏 0.1 秒，正是"对不上"的量级。
            a_w, b_w, n_w = sp
            ks = [k for _ci, k in arr if k is not None]
            if not ks:
                continue
            k0, k1 = min(ks), max(ks)
            aa = a_w + (b_w - a_w) * k0 / n_w
            bb = a_w + (b_w - a_w) * (k1 + 1.0) / n_w
            aa = max(0.0, min(aa - s, (e - s) - 0.04))
            bb = min(e - s, bb - s)
            # ★ 对齐器会给零时长的词（实测「么 8.12~8.12」），算出来 bb==aa。
            #   以前这里 continue 掉整组，拼接就对不上，整块失去逐字时间 ——
            #   实测 68 块里被这一条干掉 20 块。给一个最小宽度，别丢。
            if bb <= aa:
                bb = min(e - s, aa + 0.04)
            if bb <= aa:
                continue
            rel.append((piece, aa, bb))
        # ★ 自检：拼起来必须和块文字一字不差，否则宁可不用（下游会退回
        #   官方词槽锚点）。这是最后一道闸，防止错位的时间写进转录。
        if rel:
            got = "".join(strip_punct(p) for p, _a, _b in rel) if strip \
                else "".join(p for p, _a, _b in rel)
            want = strip_punct(t or "") if strip else (t or "")
            if got != want:
                rel = []
        out.append((s, e, t, rel))
    return out


def _tail_slice(text, s, e):
    """取 text[s:e+1]，并把紧跟其后的标点一并带上（句号稍后统一清掉）。"""
    import unicodedata
    text = text or ""
    if not text or s > len(text) - 1:
        return ""
    e = min(e, len(text) - 1)
    end = e + 1
    while end < len(text):
        ch = text[end]
        if unicodedata.category(ch).startswith("P") or ch.isspace():
            end += 1
            continue
        break
    return text[s:end]


def _orig_text(s0, s1, our_segs, gpos):
    """字符流区间 [s0, s1) → 带标点的原文切片。

    ★ 这是「断句不崩」的关键：切点是在去标点的字符流上选的，但交出去的
      正文从原文取，标点原样带着，Resolve 才有东西可依来提前断行。
    """
    if s1 <= s0 or not gpos:
        return ""
    parts, cur, a, b = [], None, 0, 0
    for i in range(s0, min(s1, len(gpos))):
        si, op = gpos[i]
        if si != cur:
            if cur is not None:
                parts.append(_tail_slice(our_segs[cur][2], a, b))
            cur, a = si, op
        b = op
    if cur is not None:
        parts.append(_tail_slice(our_segs[cur][2], a, b))
    return clean_out("".join(parts))


def _clean_timed(text, bounds):
    """与 clean_out 同一套判据，但把逐字边界一起筛，保证下标不歪。

    bounds 长度是 len(text)+1（第 i 项 = 第 i 个字之前的时刻）。删掉一个字
    就把「它之前」和「它之后」两个边界并成一个，保留前一个。
    """
    ot, ob = [], []
    for i, ch in enumerate(text):
        if not _keep_body_char(text, i, ch):
            continue
        ot.append(ch)
        ob.append(bounds[i] if i < len(bounds) else None)
    ob.append(bounds[len(text)] if len(bounds) > len(text) else (ob[-1] if ob else None))
    return "".join(ot), ob


def _orig_text_timed(s0, s1, our_segs, gpos, ctimes):
    """_orig_text 的带时间版本：返回 (正文, 与正文对应的逐字边界时间)。

    边界数组长度 = len(正文) + 1。取不到时间时返回 (正文, [])。

    ★ 为什么必须和 _orig_text 一模一样地取字：正文是从【带标点的原文】里
      按段切片拼出来的（见 _orig_text 注释），时间必须跟着同一批字符走，
      否则下标一歪，整段字幕的时间就整体偏移。
    """
    if s1 <= s0 or not gpos:
        return "", []
    parts, bnd = [], []

    def _flush(cur, a, b):
        if cur is None:
            return
        piece = _tail_slice(our_segs[cur][2], a, b)
        arr = ctimes[cur] if cur < len(ctimes) else None
        seg = list(arr[a:a + len(piece) + 1]) if arr else []
        if len(seg) < len(piece) + 1:
            seg += [None] * (len(piece) + 1 - len(seg))
        parts.append(piece)
        if not bnd:
            bnd.extend(seg)
        else:
            # ★ 衔接处取【后一段的第一个边界】，不是前一段的最后一个。
            #   两段之间常有停顿（实测块 0 收在 1.28s、块 1 从 1.86s 起），
            #   用前一段的结尾会把后一段整段的起点提前 0.6 秒 —— 表现出来
            #   就是"这个字比声音早了半秒"。
            bnd[-1] = seg[0]
            bnd.extend(seg[1:])

    cur, a, b = None, 0, 0
    for i in range(s0, min(s1, len(gpos))):
        si, op = gpos[i]
        if si != cur:
            _flush(cur, a, b)
            cur, a = si, op
        b = op
    _flush(cur, a, b)
    txt = "".join(parts)
    if len(bnd) < len(txt) + 1:
        bnd += [None] * (len(txt) + 1 - len(bnd))
    txt2, bnd2 = _clean_timed(txt, bnd[:len(txt) + 1])
    # ★ 跨洞线性补：一个块（比如一句"嗯。"）拿不到对齐词时间很常见，但它是
    #   夹在前后都有时间的块中间的，用前后时刻插值出来比整段放弃准得多 ——
    #   实测 15 段里 13 段就是因为这种小洞被整段否决，等于白接。
    if all(t is None for t in bnd2):
        return txt2, []
    n = len(bnd2)
    i = 0
    while i < n:
        if bnd2[i] is not None:
            i += 1
            continue
        j = i
        while j < n and bnd2[j] is None:
            j += 1
        prev_t = bnd2[i - 1] if i > 0 else None
        next_t = bnd2[j] if j < n else None
        if prev_t is None:
            prev_t = next_t
        if next_t is None:
            next_t = prev_t
        k = j - i
        for m in range(k):
            bnd2[i + m] = prev_t + (next_t - prev_t) * (m + 1.0) / (k + 1.0)
        i = j
    for i in range(1, n):
        if bnd2[i] < bnd2[i - 1]:
            bnd2[i] = bnd2[i - 1]
    return txt2, bnd2


def _cut_points(stream, bounds, heads, tails, window=60, word_bonus=0.10, diag=None,
                our_bounds=None, our_bonus=2.0):
    """为每个官方边界在字符流里选一个切分位置，保证单调递增。

    ★ 这里必须是"连续切分"而不是"逐字判段"。逐字独立判断时，落在边界
      附近的那几个字会被前一段吞掉、后面的字又被下一段吞掉，结果是相邻
      两段各错位几个字（实测段 0 少"效呢"、段 6 少"所以就是说人"）。
      按切点一次切到底，每块整段交给一个官方段，不重不漏。

    切点怎么定，三层：
      ① 时间：找最接近边界时刻的字符间隙（有逐字时间时很准）
      ② 上一段结尾（首选）：官方上一段最后几个字在我们的文字里定位，
         位置 + 长度就是切点。"结尾"比"开头"稳 —— 开头会被上一段末尾
         的残留字污染（实测官方段 9 开头"过去"对应我们"只有过去啊"，
         用开头定位会切在"过|去"中间）
      ③ 下一段开头（兜底）：逐级缩短锚点（8→3 字），再跳过官方开头的
         几个字（官方有"过去啊"这类多字时）

    ★ diag（可选，传入可变 dict）：把三层各命中多少次累加进去，供上层
      判断"文字锚点到底还有没有用"。键：bounds / time / tail / head / nogap。
      只做统计，不影响切点选择。

    ★ our_bounds（可选）：我们【自己识别出的段边界】（秒）。这是现成的、
      真实反映"我们这句话在哪结束"的信息。命中它的字符间隙给 our_bonus 秒
      的强加成 —— 当官方文字与我们的对不上（文字锚点失效）、字流时间又是
      段内均分（假时间）时，这一项能把切点拉回我们自己的自然停顿上。
    """
    n = len(stream)
    if diag is not None:
        for k in ("bounds", "time", "tail", "head", "nogap", "near_our"):
            diag.setdefault(k, 0)
    if n == 0 or not bounds:
        return []
    text = "".join(c for _, c, _ in stream)
    gaps = [((stream[i][0] + stream[i + 1][0]) / 2.0, i + 1, stream[i + 1][2])
            for i in range(n - 1)]
    gtime = {p: t for t, p, _ in gaps}      # gap 位置 → 该间隙的时刻
    ob = sorted(float(x) for x in (our_bounds or ()))
    # ★ 容差必须是帧级精度（0.2s ≈ 5 帧@25fps）。
    #   一开始按"1.5/边界数"算，结果一条边界能覆盖前后 1.5 秒，附近所有间隙
    #   都算命中，加成失效 —— 实测切点反而落在官方边界上（用例 4 抓到的）。
    tol = 0.2

    def _near_ours(t):
        """t 是否落在我们某个段边界附近（容差 tol 秒）。"""
        if not ob:
            return False
        # 排序后只看插入点两侧最近的两个边界；与逐个 abs(t-v)<=tol 等价
        k = bisect.bisect_left(ob, t)
        if k < len(ob) and abs(t - ob[k]) <= tol:
            return True
        if k > 0 and abs(t - ob[k - 1]) <= tol:
            return True
        return False

    # ★ 性能：旧实现每个官方边界全量扫 gaps，每个间隙里又线性扫 our_bounds，
    #   复杂度 O(边界数×字符数×块数)，长素材能拖到几十秒。
    #   这里把"贴着我们的边界"预计算一次，按时间排序后二分出可能胜出的窗口，
    #   再按字符位置升序复算；分数、严格 '<' 的平局规则与旧实现完全一致。
    gnear = [_near_ours(t) for t, _p, _w in gaps]
    torder = sorted(range(len(gaps)), key=lambda i: gaps[i][0])
    tvals = [gaps[i][0] for i in torder]
    total_bonus = word_bonus + (our_bonus if ob else 0.0)

    cuts, prev = [], 0
    for b, head, tail in zip(bounds, heads, tails):
        if diag is not None:
            diag["bounds"] += 1
        # ① 时间候选
        best, best_score = None, None
        if prev < n - 1:
            # 旧实现的第一个候选（p = prev + 1）给出分数上界：
            # 窗口外 |t-b| - 全部加成 > 上界，不可能胜出或打平，可直接跳过。
            t0, _p0, w0 = gaps[prev]
            s0 = abs(t0 - b) - (word_bonus if w0 else 0.0)
            if gnear[prev]:
                s0 -= our_bonus
            radius = max(0.0, s0 + total_bonus) + 1e-9
            lo_i = bisect.bisect_left(tvals, b - radius)
            hi_i = bisect.bisect_right(tvals, b + radius)
            cand = sorted(torder[k] for k in range(lo_i, hi_i))
            for gi in cand:
                t, p, is_word_start = gaps[gi]
                if p <= prev or p >= n:
                    continue
                score = abs(t - b) - (word_bonus if is_word_start else 0.0)
                if gnear[gi]:
                    score -= our_bonus      # 我们自己的段边界：强加成
                if best_score is None or score < best_score:
                    best_score, best = score, p
        if best is None:
            best = min(max(prev + 1, 1), n - 1)
            if diag is not None:
                diag["nogap"] += 1
        lo = max(prev + 1, best - window)
        hi = min(n - 1, best + window)

        found = None
        hit = "time"
        # ② 上一段结尾定位（首选）
        if tail:
            for L in (10, 8, 6, 5, 4, 3):
                probe = tail[-L:]
                if len(probe) < L:
                    continue
                p = text.find(probe, lo)
                if p != -1 and lo <= p and p + L <= hi + L:
                    cand = p + L
                    if prev < cand <= n - 1:
                        found = cand
                        hit = "tail"
                        break
        # ③ 下一段开头兜底
        if found is None and head:
            for off in range(0, 4):
                for L in (8, 6, 5, 4, 3):
                    probe = head[off:off + L]
                    if len(probe) < L:
                        continue
                    p = text.find(probe, lo)
                    if p != -1 and p <= hi:
                        found = max(prev + 1, p - off)
                        hit = "head"
                        break
                if found is not None:
                    break
        if found is not None:
            # ★ 块边界优先于文字锚点：3 字锚点极易假阳性命中
            #   （"二三四" 在 "一二三四" 里就能匹配上），把切点从真实的
            #   句子结尾拉走。实测用例：我们的段边界在 2.5s，官方边界在
            #   2.0s，tail 锚点把切点拉到 4 字处，正好切错。
            #   规则：如果时间候选（best）正好落在我们的块边界上、而文字
            #   锚点不在，就不采信锚点。
            use_found = True
            if ob:
                try:
                    t_found = gtime.get(found)
                    t_best = gtime.get(best)
                    if (t_best is not None and t_found is not None
                            and _near_ours(t_best) and not _near_ours(t_found)):
                        use_found = False
                        if diag is not None:
                            diag["over_our"] = diag.get("over_our", 0) + 1
                except Exception:
                    pass
            if use_found:
                best = found
            else:
                hit = "time"
        if diag is not None:
            diag[hit] += 1
        cuts.append(best)
        prev = best
    return cuts


# ── 官方结构可用性（1a）──────────────────────────────────────────────
# ★ 判据只看【词级】，不看【段级】。这是第 0 步拿 9 份真实素材量出来的：
#
#   官方转录的"段"天生就粗 —— Resolve 按停顿分组，连续口播就是 16~61 秒
#   一段、72~270 字一段。用"平均段长 > 8s"当判据，会把 8/9 份完全健康的
#   素材全毙掉（上山 15.8s/72 字、工厂 60.8s/270 字、2026-12-06 36.2s/143 字
#   ……），结果是 borrow 模式一次都跑不起来，产品永远判「不可用」
#   （那时退到自有段，现在直接不写）—— 前提被架空。
#
#   而 Resolve 的「从转录生成字幕」是按【词】断行的，词级时间才真正决定
#   断句质量。所以判据只问一件事：词级时间够不够用。
#
#     指标        8 份健康素材      国参传奇（转录没跑完）
#     词/字比     0.644 ~ 0.721     0.018   ← 3 个词扛 228 字
#     最长词      1.1 ~ 8.1s        212.6s  ← 剩余文字全塞进一个"词"
#
#   两个量差 35 倍，判据非常干净。
MAX_WORD_CHAR_RATIO = 0.20   # 词数/字数 低于此值 → 词级时间基本缺失
MAX_WORD_SPAN_SEC = 30.0     # 单个"词"跨超过 30 秒 → 词级时间是凑出来的
MAX_SEG_SEC = 8.0            # 以下三个只用于日志提示，不再作为判死依据
MAX_SEG_CHARS = 30
MAX_WORD_SEC = 5.0
FAT_CHARS = 30               # 一段超过 30 字算"超长段"（断句崩的信号）

# 1.3.6.3：词级模式开关。True = 语义分词 + 官方词时间锚点（粗剪粒度 2~3 字）；
# 行级装箱 _pack_lines() 保留备用，但默认不用 —— 它会让粗剪粒度变成 8~10 字。
# 下面这个 10 只在手工调用 _pack_lines 时当行宽用。
SUBTITLE_LINE_CHARS = 10
WORD_LEVEL = True


def struct_quality(official_segs, fps):
    """官方转录的词级时间够不够用、值不值得借。返回 (usable, why, metrics)。

    ★ 只判词级，不判段级。官方段天生粗（Resolve 按停顿分组），段长/段字
      代表不了结构好坏 —— 见上面那段实测数据。
    ★ 段粗但词级可用时，仍然判"可用"，只在 why 里带一句提示：这种情况下
      字幕行不是官方段边界，而是 Resolve 从转录生成字幕时按【词】断的。
    """
    voiced = [s for s in (official_segs or [])
              if not is_placeholder(s.get("text"))]
    if not voiced:
        return False, "官方转录没有有声段", {"voiced": 0}
    durs, chars, max_word = [], [], 0.0
    n_words = 0
    for s in voiced:
        try:
            d = tc2s(s["end"], fps) - tc2s(s["start"], fps)
        except Exception:
            d = 0.0
        durs.append(max(0.0, d))
        chars.append(len(strip_punct(s.get("text") or "")))
        ws = s.get("words") or []
        n_words += len(ws)
        for w in ws:
            try:
                wd = tc2s(w["end"], fps) - tc2s(w["start"], fps)
            except Exception:
                continue
            max_word = max(max_word, wd)
    n = len(voiced)
    total_chars = sum(chars)
    # ★ 词/字比按「语言无关的字量」算：中文 1 字 = 1 单位，英文/数字约 5 个
    #   字母 = 1 单位（每个 ASCII 字符 0.2）。以前直接用字符数，英文短句
    #   （如 "Hello everyone"：2 词 / 13 字母 = 0.154）会被误判成词级缺失，
    #   整条英文素材一个字都不换。中文的权重是 1，判据与旧版完全一致。
    units = sum(0.2 if ch.isascii() else 1.0
                for s in voiced
                for ch in strip_punct(s.get("text") or ""))
    ratio = (n_words / units) if units else 0.0
    avg_dur = sum(durs) / n
    avg_ch = total_chars / n
    m = {"voiced": n, "avg_dur": round(avg_dur, 2),
         "avg_chars": round(avg_ch, 1), "max_word": round(max_word, 2),
         "words": n_words, "chars": total_chars, "char_units": round(units, 1),
         "word_char_ratio": round(ratio, 3)}
    bad = []
    if ratio < MAX_WORD_CHAR_RATIO:
        bad.append("词/字 %.3f<%.2f（%d 个词扛 %d 字）"
                   % (ratio, MAX_WORD_CHAR_RATIO, n_words, total_chars))
    if max_word > MAX_WORD_SPAN_SEC:
        bad.append("最长词 %.1fs>%.0fs" % (max_word, MAX_WORD_SPAN_SEC))
    if bad:
        return False, "；".join(bad), m
    note = ""
    if avg_dur > MAX_SEG_SEC or avg_ch > MAX_SEG_CHARS:
        note = "；段粗（均 %.1fs/%.0f 字）但词级可用，字幕行由按词断行决定" \
               % (avg_dur, avg_ch)
    return True, ("词级可用（%d 段 / 均 %.1fs / 均 %.0f 字 / 词字比 %.2f）%s"
                  % (n, avg_dur, avg_ch, ratio, note)), m


# ---------------------------------------------------------------- 分配算法

def _distribute(total, weights, min_size=1):
    """按权重把 total 个字符分给 len(weights) 个槽，每槽至少 min_size。

    最大余数法：先保底，再按权重分剩下的，小数部分从大到小补。
    """
    n = len(weights)
    if n == 0:
        return []
    if total <= n * min_size:
        # 不够分：先保证每槽 1，剩下的从头补
        sizes = [min_size] * n
        for i in range(total - n * min_size):
            sizes[i % n] += 1
        return sizes
    left = total - n * min_size
    wsum = sum(weights) or 1.0
    raw = [left * w / wsum for w in weights]
    base = [int(x) for x in raw]
    sizes = [min_size + b for b in base]
    rest = total - sum(sizes)
    order = sorted(range(n), key=lambda i: raw[i] - base[i], reverse=True)
    for i in range(rest):
        sizes[order[i % n]] += 1
    return sizes


def _merge_slots(starts, ends, m):
    """把 n 个词槽合并成 m 组，返回 [(起, 止)]。"""
    n = len(starts)
    groups = []
    for j in range(m):
        a = j * n // m
        b = (j + 1) * n // m - 1
        if b < a:
            b = a
        groups.append((starts[a], ends[min(b, n - 1)]))
    return groups


def _f2tc(frames, fps, drop_frame=False):
    """整帧号 → HH:MM:SS:FF / HH:MM:SS;FF（不经过秒，避免二次四舍五入）。"""
    return _TC.frame_to_tc(frames, fps, drop_frame=drop_frame)


def _quantize_words(words, fps, seg_start=None, seg_end=None, drop_frame=None):
    """把词的起止时间码落到整帧，保证每词至少 1 帧且严格单调。

    ★ 为什么必须做：官方词槽里存在只有 1 帧的槽（单个语气词）。按比例把
      几个字塞进 1 帧的槽时，两端四舍五入会落到同一帧，SetTranscription
      直接判「word 时长非正」整份拒绝写入（实测 22.mp4 段 8 就是这么挂的）。
      这里改成帧号运算，逐词保证 end >= start + 1，并夹在段边界内。

    ★ 段内帧数不够「每词至少 1 帧」时，必须先把相邻词合并到放得下为止。
      否则左→右撑开、右→左压回会在段首把多个词压到同一帧 —— 这正是
      「word 与前一个重叠/倒退」整份被拒的来源：实测 60fps 素材第 7 段
      只有 7 帧却塞进 11 个词，写入直接失败。合并只改变这些词的切分粒度，
      拼接后的文字一字不变。
    """
    if not words:
        return words
    if drop_frame is None:
        tcs = [seg_start, seg_end]
        for w in words:
            tcs.extend((w.get("start"), w.get("end")))
        drop_frame = _has_df(tcs)

    def fr(tc):
        n = _TC.tc_to_frame(tc, fps, drop_frame=drop_frame)
        if n is None:
            raise ValueError("非法时间码：%r" % (tc,))
        return n

    frames = [[fr(w.get("start")), fr(w.get("end"))] for w in words]
    lo = fr(seg_start) if seg_start else frames[0][0]
    hi = fr(seg_end) if seg_end else frames[-1][1]

    avail = hi - lo
    if avail <= 0:                      # 段时长非正：给 1 帧窗口，至少保证正时长
        avail = 1
        hi = lo + 1
    if len(words) > avail:
        n = len(words)
        base, rem = divmod(n, avail)
        merged_w, merged_f, idx = [], [], 0
        for g in range(avail):
            size = base + (1 if g < rem else 0)
            grp = words[idx:idx + size]
            d = dict(grp[0])
            d["text"] = "".join(str(w.get("text") or "") for w in grp)
            merged_w.append(d)
            merged_f.append([frames[idx][0], frames[idx + size - 1][1]])
            idx += size
        words, frames = merged_w, merged_f

    # 左→右：每词至少 1 帧，起点不倒退
    prev = lo
    for i, fr_pair in enumerate(frames):
        a = max(fr_pair[0], prev)
        b = max(fr_pair[1], a + 1)
        frames[i] = [a, b]
        prev = b

    # 右→左：越过段尾的推回来（只压不改顺序）
    limit = hi
    for i in range(len(frames) - 1, -1, -1):
        a, b = frames[i]
        if b > limit:
            b = limit
            a = min(a, b - 1)
            if a < lo:                     # 段太短、词太多：贴着段首放
                a, b = lo, max(lo + 1, b)
        frames[i] = [a, b]
        limit = a

    for i, w in enumerate(words):
        a, b = frames[i]
        w["start"] = _f2tc(a, fps, drop_frame)
        w["end"] = _f2tc(b, fps, drop_frame)
    return words


def _split_at_punct(word, fps, drop_frame=False):
    """把一个词按标点拆成若干块，标点跟在它前面的字后面。

    "吧？所以" → ["吧？", "所以"]；"？一" → ["？", "一"]。
    时间按字数比例在原词的时间范围内切分，词的总时间不变。
    """
    import unicodedata
    t = word.get("text") or ""
    if not t:
        return []
    chunks, cur = [], ""
    for idx, ch in enumerate(t):
        cur += ch
        # 英文撇号（don't / it's）是词内字符，不当作断词标点
        apos = (ch in ("'", "\u2019") and idx > 0 and idx + 1 < len(t)
                and t[idx - 1].isascii() and t[idx - 1].isalnum()
                and t[idx + 1].isascii() and t[idx + 1].isalnum())
        if unicodedata.category(ch).startswith("P") and not apos:
            chunks.append(cur)
            cur = ""
    if cur:
        chunks.append(cur)
    if len(chunks) <= 1:
        return [word]
    a, b = tc2s(word["start"], fps), tc2s(word["end"], fps)
    span = max(1e-3, b - a)
    total = sum(len(c) for c in chunks) or 1
    out, acc = [], 0
    for c in chunks:
        sa = a + span * acc / total
        acc += len(c)
        sb = a + span * acc / total
        out.append({"start": s2tc(sa, fps, drop_frame),
                    "end": s2tc(sb, fps, drop_frame), "text": c})
    return out


def _punct_to_tail(words, fps, drop_frame=None):
    """保证每个词的首字符不是标点：词首标点一律挪给前一个词的末尾。

    ★ 为什么必须做：remap_words 是按字数均分切段正文的，切点会落在标点上，
      切出「？一」「，并」「，是吧」这类以标点开头的词。Resolve 面板
      「从音频创建字幕」遇到这种词会中断当前段、直接跳到下一段 —— 实测
      T2 段 00 后面 44 字、段 06 后面 97 字被整段吞掉，还重复输出一次
      「？一」「吧？所以」。回归见 `tests/test_punct_tail.py`。

    词中间的标点（"吧？所以"）也一并切开，标点跟在前半截后面 ——
    这样每个词里最多只有末尾一个标点，不会出现在词首。
    """
    import unicodedata
    if drop_frame is None:
        tcs = []
        for w in words or []:
            tcs.extend((w.get("start"), w.get("end")))
        drop_frame = _has_df(tcs)
    out = []
    pending_lead = ""
    for w in words:
        for piece in _split_at_punct(w, fps, drop_frame):
            t = piece.get("text") or ""
            lead = ""
            while t and unicodedata.category(t[0]).startswith("P"):
                lead += t[0]
                t = t[1:]
            if lead:
                if out:
                    out[-1]["text"] += lead      # 归前一个词
                elif t:
                    t = lead + t                 # 段首没有前词：挂到后面正文
                else:
                    pending_lead += lead         # 纯标点、后面可能还有词
                    continue
            if pending_lead:
                t = pending_lead + t
                pending_lead = ""
            if t:
                piece["text"] = t
                out.append(piece)
    if pending_lead:
        if out:
            out[-1]["text"] += pending_lead
        elif words:
            w0 = dict(words[0])
            w0["text"] = pending_lead
            out.append(w0)
    return out


def _tokenize(text):
    """分词：复用 transcription.split_tokens（jieba + 用户词典 + 标点粘前词）。

    ★ 为什么复用而不是另写一套：transcription.py 里那份已经处理了两件
      要紧事 —— ① 用户词典里的专有名词整体保留（林下参、独参汤…）；
      ② 标点粘在前一个词上，不会单独成一个 word（单独标点的 word 会被
      Resolve 拒收）。SRT 导出那条路一直在用它，只有写转录这条路上被
      remap_words 的均分切覆盖掉了，于是同一个产品两套词边界。
    """
    if not text:
        return []
    try:
        from transcription import split_tokens
        toks = split_tokens(text)
        if toks and "".join(toks) == text:     # 一字不差才敢用
            return toks
    except Exception:
        pass
    import unicodedata
    # 极少数退路：ASCII 连续按词、中文按单字、空白挂到后一个词、标点粘前词。
    chunks = re.findall(r"\s+|[A-Za-z0-9_+.'\u2019\-]+|[^\sA-Za-z0-9_+.'\u2019\-]", text)
    out, pending = [], ""
    for c in chunks:
        if c.isspace():
            pending += c
            continue
        if len(c) == 1 and unicodedata.category(c).startswith("P"):
            if out:
                out[-1] += pending + c
            else:
                out.append(pending + c)
            pending = ""
            continue
        out.append(pending + c)
        pending = ""
    if pending and out:
        out[-1] += pending
    return out


# 中文排版禁则：这些字不该落在行首 / 行尾（1.3.6.1）。
# 行首出现「了/是/在/就/很/把」，行尾出现「的/在/把/就」，都会把语义单元
# 从中间劈开 —— 实测 T2 67 条里 24% 行首违规、15% 行尾违规，
# 「起到了」被拆成「起到|了」，「示例起了非常大的」把「的」甩到行尾。
_NO_HEAD = set("的了着过吗呢吧啊呀哦嘛是在就也都而但却很太更最又还被把给让使对从向于以")
_NO_TAIL = set("的地得着过把被将对从向以及就在和与")

# 单字虚词黏连：后置虚词黏到前一个词（以上|的 → 以上的），
# 前置副词黏到后一个词（很|疲劳 → 很疲劳）。不黏的话它们会单独成 token，
# 装箱时落单，就出现「的抗疲劳，」「很疲劳是吧？」这种行首。
_GLUE_PREV = set("的了着过吗呢吧啊呀哦嘛")
_GLUE_NEXT = set("很更最都也就还又太再")


def _glue(toks):
    """把单字虚词黏到相邻词上，减少落单。拼接结果不变。"""
    out = []
    for t in toks:
        if len(t) == 1 and t in _GLUE_PREV and out:
            out[-1] += t
        else:
            out.append(t)
    merged, i = [], 0
    while i < len(out):
        t = out[i]
        if len(t) == 1 and t in _GLUE_NEXT and i + 1 < len(out):
            merged.append(t + out[i + 1])
            i += 2
        else:
            merged.append(t)
            i += 1
    return merged


def _time_anchors(words, our_text, fps):
    """官方词时间 → 我们的字符位置，得到「字符位置 → 秒」的分段线性采样点。

    ★ 为什么不能匀速（1.3.6.2）：段内按字数平均分摊，语速一快一慢就整体
      错位。官方每个词都有真实起止时间，拿它当锚点，段内语速变化就被捕捉。

    ★ 为什么不能只做字数等比（1.3.6.3）：我们识别出的字常比官方多或少
      （T2 段 06 官方 119 字、我们 139 字），等比会把整段时间轴拉长，后半段
      普遍偏晚。这里在等比锚点之上再做一次「吸附」——见 _snap_time()。

    返回 (采样点列表, 官方词边界时间集合)，无法构造时返回 (None, [])。
    """
    if not words or not our_text:
        return None, []
    pts, bounds, acc = [], [], 0
    for w in words:
        wt = w.get("text") or ""
        if not wt or wt.startswith("("):
            continue
        # ★ 21.2.2 契约允许省略 word 的 start/end（整段无词时间或个别词缺失）。
        #   以前直接 w["start"] 会 KeyError，把整个对齐打断；现在缺时间的词
        #   只累计文字长度，不产生锚点，下游退回段内均分（有逐字时间仍优先用）。
        try:
            a, b = tc2s(w["start"], fps), tc2s(w["end"], fps)
        except Exception:
            acc += len(wt)
            continue
        pts.append((acc, a))
        acc += len(wt)
        pts.append((acc, b))
        bounds.extend((a, b))
    if acc <= 0 or not pts:
        return None, []
    scale = float(len(our_text)) / acc
    return [(p * scale, t) for p, t in pts], sorted(set(bounds))


def _snap_time(t, bounds, tol=0.18):
    """把时刻吸附到最近的官方词边界（容差 0.18s）。

    ★ 为什么：等比锚点插出来的时刻常落在两个词中间，差 0.2~0.4 秒。
      官方词边界是真实语音的停顿点，靠近就贴上去，字幕起落立刻准了。
    """
    if not bounds:
        return t
    import bisect
    k = bisect.bisect_left(bounds, t)
    best, dist = t, tol
    for j in (k - 1, k):
        if 0 <= j < len(bounds):
            d = abs(bounds[j] - t)
            if d < dist:
                best, dist = bounds[j], d
    return best


def _lookup(pts, x):
    """在采样点里线性插值求时刻。"""
    if not pts:
        return 0.0
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    lo, hi = 0, len(pts) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if pts[mid][0] <= x:
            lo = mid
        else:
            hi = mid
    x0, t0 = pts[lo]
    x1, t1 = pts[hi]
    if x1 <= x0:
        return t1
    return t0 + (t1 - t0) * (x - x0) / (x1 - x0)


def _pack_lines(text, max_chars, fps, seg_start, seg_end, words=None, drop_frame=None):
    """按「标点切句 → 分词 → 字数装箱」生成字幕行，每行一个 word。

    ★ 为什么要这样（1.3.6.0 / 方案 B）：Resolve 的「从音频创建字幕」是
      【严格按 word 边界 + 每行字数上限】断行的 —— 实测官方 64 条字幕
      行尾 100% 落在它自己的词边界上，一条都没劈词。我们之前把正文按
      官方词槽【时长比例均分】切词，切出 `示例也|是养|生的是` 这种错位
      边界，Resolve 忠实地在这些碎边界上断，于是「养生」被劈开。
      让 word 就等于我们想要的字幕行，断行权才真正回到语义这边。

    时间：段边界仍然是官方的（seg_start/seg_end），行内按字符位置线性
    插值。段结构、说话人一概不动。
    """
    import unicodedata
    if not text:
        return []
    # ① 按标点切句，标点留在前一句末尾
    sents, cur = [], ""
    for idx, ch in enumerate(text):
        cur += ch
        apos = (ch in ("'", "\u2019") and idx > 0 and idx + 1 < len(text)
                and text[idx - 1].isascii() and text[idx - 1].isalnum()
                and text[idx + 1].isascii() and text[idx + 1].isalnum())
        if unicodedata.category(ch).startswith("P") and not apos:
            sents.append(cur)
            cur = ""
    if cur:
        sents.append(cur)

    # ② 每句分词 + 装箱（装不下就换行，绝不劈开一个词）
    #    换行位置还要过一遍中文禁则：下一个词不能以虚词开头，当前行末字
    #    不能是「的/在/把/就」这类悬挂字 —— 否则把行末那个词一起带下去。
    lines = []
    for sent in sents:
        buf = []                                # token 列表，不是字符串
        for t in _glue(_tokenize(sent)):
            if len(t) > max_chars:              # 单词本身超长：先冲缓冲，再硬切
                if buf:
                    lines.append("".join(buf))
                    buf = []
                for i in range(0, len(t), max_chars):
                    lines.append(t[i:i + max_chars])
                continue
            if buf and len("".join(buf)) + len(t) > max_chars:
                carry = None
                # 只处理「行首是虚词」——行尾虚词（…非常大的）读起来还能接受，
                # 强行 carry 会把行压成 2~3 字的碎片。
                if len(buf) > 1 and t[0] in _NO_HEAD:
                    carry = buf.pop()
                lines.append("".join(buf))
                buf = [carry, t] if carry else [t]
            else:
                buf.append(t)
        if buf:
            lines.append("".join(buf))

    # ③ 时间：优先用官方词时间做锚点（分段线性），没有词才退回段内匀速
    if drop_frame is None:
        drop_frame = _has_df([seg_start, seg_end] + [w.get("start") for w in (words or [])]
                             + [w.get("end") for w in (words or [])])
    anchors, bounds = _time_anchors(words, text, fps)
    a = tc2s(seg_start, fps) if seg_start else 0.0
    b = tc2s(seg_end, fps) if seg_end else a + 1.0
    span = max(1e-3, b - a)
    n = max(1, len(text))
    out, p = [], 0
    for ln in lines:
        i = text.find(ln, p)
        if i < 0:                                # 理论上不会发生，兜底顺序推进
            i = p
        j = i + len(ln)
        if anchors:
            sa = _snap_time(_lookup(anchors, i), bounds)
            sb = _snap_time(_lookup(anchors, j), bounds)
        else:
            sa, sb = a + span * i / n, a + span * j / n
        out.append({"start": s2tc(sa, fps, drop_frame),
                    "end": s2tc(sb, fps, drop_frame), "text": ln})
        p = j
    return out


def _word_spans(text, fps, seg_start, seg_end, words=None, our_times=None,
                drop_frame=None):
    """按语义分词切词，每词一个 word，时间用逐字真实边界（其次官方词锚点）。

    ★ 为什么不做「行级装箱」（1.3.6.3）：装箱让 word = 一行（8~10 字），
      字幕断句最自然，但把 Resolve 转录面板的【粗剪粒度】一起改粗了 ——
      官方是 289 个 2~3 字的词，装箱后只剩 75 个 8~10 字的词，选中「养生」
      两个字会剪掉整行 1.8 秒。
      用户的目的是「用官方转录粗剪 + 用我们的文字替换」，粗剪精度是刚需，
      所以词必须保持细粒度。词边界换成 jieba 语义分词后，Resolve 按这些
      边界断行，断点落在合法语义边界上，不会出现 1.3.5.0 那种劈词。

    ★ 三档时间来源（1.3.6.4），从准到粗：
      ① our_times  我们自己的逐字【边界】时间 —— 词边界就是真实发音边界，不吸附
      ② words      官方词时间锚点 + 吸附 —— 差 0.2~0.4 秒（1.3.6.3 的做法）
      ③ 都没有     段内均分 —— 假时间，仅兜底
    """
    toks = _glue(_tokenize(text))
    if not toks:
        return []
    if drop_frame is None:
        tcs = [seg_start, seg_end]
        for w in words or []:
            tcs.extend((w.get("start"), w.get("end")))
        drop_frame = _has_df(tcs)
    a = tc2s(seg_start, fps) if seg_start else 0.0
    b = tc2s(seg_end, fps) if seg_end else a + 1.0
    span = max(1e-3, b - a)
    n = max(1, len(text))
    bnd = our_times if (our_times and len(our_times) == len(text) + 1) else None
    if bnd is not None and None in bnd:
        bnd = None
    # ★ 不在这里把边界夹进段窗。试过整体右移 / 等比压缩，边界命中率从 96%
    #   掉到 68% —— 因为几十个词的边界会跟着一起挪，比"开头几个词各占 1 帧"
    #   糟得多。越界的那几个词交给 _quantize_words 处理：它按帧保证单调且
    #   至少 1 帧，误差只影响开头一两个字，后面全部保持精确。
    anchors, bounds = (None, []) if bnd is not None else \
        _time_anchors(words, text, fps)
    out, p = [], 0
    for t in toks:
        i = text.find(t, p)
        if i < 0:                                # 理论上不会发生，兜底顺序推进
            i = p
        j = i + len(t)
        if bnd is not None:
            sa, sb = bnd[i], bnd[j]
        elif anchors:
            sa = _snap_time(_lookup(anchors, i), bounds)
            sb = _snap_time(_lookup(anchors, j), bounds)
        else:
            sa, sb = a + span * i / n, a + span * j / n
        out.append({"start": s2tc(sa, fps, drop_frame),
                    "end": s2tc(sb, fps, drop_frame), "text": t})
        p = j
    return out


def remap_words(words, text, fps, seg_start=None, seg_end=None, word_level=False,
                our_times=None, drop_frame=None):
    """把 text 铺回官方词槽的时间边界，返回新 words。

    字数 ≥ 词槽数：按各槽时长比例分字，每槽至少 1 字（高亮跟随官方节奏）
    字数 < 词槽数：把相邻词槽合并成等量的组，每组 1 字
    官方没有词槽：退回"每字一个无时间 word"，交给 Resolve 均分

    最后统一走 _quantize_words 落帧，保证不会出现零时长词。

    our_times（1.3.6.4）：我们自己的逐字时间，与 text 等长。给了就优先用，
    这是"个别字幕和时间轴对不上"的根治手段。
    """
    if not text:
        return list(words or [])
    if drop_frame is None:
        tcs = [seg_start, seg_end]
        for w in words or []:
            tcs.extend((w.get("start"), w.get("end")))
        drop_frame = _has_df(tcs)
    # ★ 词级模式（1.3.6.3）：语义分词 + 逐字时间/官方词锚点，保住粗剪粒度。
    #   行级装箱 _pack_lines() 保留在文件里备用，但默认不走 —— 它会把
    #   粗剪粒度从 2~3 字改粗到 8~10 字。
    if word_level:
        spans = _word_spans(text, fps, seg_start, seg_end, words=words,
                            our_times=our_times, drop_frame=drop_frame)
        return _quantize_words(
            _punct_to_tail(spans, fps, drop_frame),
            fps, seg_start, seg_end, drop_frame=drop_frame)

    if not words:
        return [{"text": ch} for ch in text]
    n, m = len(words), len(text)
    starts = [tc2s(w["start"], fps) for w in words]
    ends = [tc2s(w["end"], fps) for w in words]
    out, p = [], 0
    if m >= n:
        durs = [max(1e-3, ends[i] - starts[i]) for i in range(n)]
        sizes = _distribute(m, durs, 1)
        for i in range(n):
            sz = sizes[i]
            if p >= m:
                break
            out.append({"start": s2tc(starts[i], fps, drop_frame),
                        "end": s2tc(ends[i], fps, drop_frame),
                        "text": text[p:p + sz]})
            p += sz
        if p < m:                      # 兜底：余下的字挂到最后一个槽
            out[-1]["text"] += text[p:]
    else:
        for a, b in _merge_slots(starts, ends, m):
            out.append({"start": s2tc(a, fps, drop_frame),
                        "end": s2tc(b, fps, drop_frame), "text": text[p]})
            p += 1
    return _quantize_words(_punct_to_tail(out, fps, drop_frame), fps,
                           seg_start, seg_end, drop_frame=drop_frame)


# ---------------------------------------------------------------- 主对齐

def align(official_segs, our_segs, fps, strip=True):
    """返回 (新 doc 的 segments, 报告行, 统计 dict)。

    ★ 官方结构不可用时返回空列表 + mode="refuse"：由调用方保留官方原文，
      一个字都不写。1.4 之前这里会退到「用我们自己的段」（align_own），
      实测那等于把字幕粒度压成 16~60 秒一段，用户明确要求删掉这条兜底。
      宁可不改，也不能把文字写错段。
    """
    # ★ 先量官方结构值不值得借。不值得就不写。
    usable, why, qm = struct_quality(official_segs, fps)
    if not usable:
        stats = {"chars": 0, "dropped": 0, "pushed": 0, "filled": 0,
                 "kept": 0, "voiced": qm.get("voiced", 0),
                 "segs": len(official_segs or []), "mute": 0,
                 "fat": 0, "max_chars": 0, "mode": "refuse",
                 "mute_segs": 0, "mute_chars": 0,
                 "struct_usable": 0, "struct_why": why, "struct_metrics": qm}
        return [], ["[结构] 不可用：%s → 本次不写，保留官方原文" % why], stats

    # Drop-Frame：官方时间码用分号时沿用同一格式生成词时间码
    df = False
    for s in official_segs or []:
        if _TC.is_df_tc(s.get("start")) or _TC.is_df_tc(s.get("end")):
            df = True
            break
        for w in s.get("words") or []:
            if _TC.is_df_tc(w.get("start")) or _TC.is_df_tc(w.get("end")):
                df = True
                break
        if df:
            break
    # 官方段边界（秒）
    o_spans = [(tc2s(s["start"], fps), tc2s(s["end"], fps), s) for s in official_segs]
    voiced = [i for i, (_, _, s) in enumerate(o_spans) if not is_placeholder(s["text"])]

    # ★ 静音段幻觉字：整段落在官方非语音区间里的我们的段，先整段丢掉。
    #   必须在建字符流之前丢 —— 字符流、下标表、逐字时间表要一起少掉这些字，
    #   否则切点会把这些幻听字带进隔壁正文。
    our_all = our_segs
    our_segs, mute_segs, mute_chars = drop_mute_ours(our_all,
                                                     mute_spans(official_segs, fps))

    # ① 字符流（有逐字时间就用，没有就段内均分）
    #   ★ 字符流【永远去标点】：锚点要和官方文字比，带标点会比不上。
    #     标点不在这里处理，留到 _orig_text() 从原文取回 —— 见 kept_positions 注释。
    stream = _build_stream(our_segs, True)
    gpos = _build_posmap(our_segs, True)
    # ★ 1.3.6.4：逐字时间表。daemon 把我们的词时间接进 our_segs[3] 之后，
    #   这里才有真实时间可用；没接上时 _seg_char_times 自动退回段内均分，
    #   行为与 1.3.6.3 完全一致（不会更差）。
    ctimes = _build_ctimes(our_segs, True)
    timed_chars = sum(1 for arr in ctimes if arr
                      for t in arr if t is not None)

    # ② 连续切分：有声段之间的边界各取一个切点，一次切到底
    bounds = [o_spans[v][1] for v in voiced[:-1]]
    heads = [strip_punct(official_segs[voiced[k + 1]]["text"])
             for k in range(len(voiced) - 1)]
    tails = [strip_punct(official_segs[voiced[k]]["text"])
             for k in range(len(voiced) - 1)]
    # ★ 1c：把我们自己的段边界也交给切点，让它在官方文字锚点失效时
    #   优先吸附到我们识别的自然停顿上。
    # ★ 逐字时间是真实的时候，官方边界附近本来就该按时间切；此时还给
    #   "我们的段边界" 2 秒强加成，会把切点从官方边界拉走到 2 秒外的
    #   另一个块边界（实测 7 帧短段被塞进 20 字）。真实时间覆盖过半时
    #   只留 0.25 秒的轻量偏好；没有真实逐字时间（段内均分）才保留 2 秒。
    our_bounds = [float(x[1]) for x in our_segs[:-1]] if len(our_segs) > 1 else []
    timed_cover = float(timed_chars) / max(1, len(stream))
    our_bonus = 2.0 if timed_cover < 0.5 else 0.25
    cut_diag = {}
    cuts = _cut_points(stream, bounds, heads, tails, diag=cut_diag,
                       our_bounds=our_bounds, our_bonus=our_bonus)
    spans, prev = [], 0
    for p in cuts:
        spans.append((prev, p))
        prev = p
    spans.append((prev, len(stream)))

    # ③ 生成新段
    new_segs, report = [], []
    kept, filled, vi, timed_segs = 0, 0, 0, 0
    for i, s in enumerate(official_segs):
        if is_placeholder(s["text"]):
            new_segs.append(dict(s))                     # 静音段原样保留
            report.append("段%-2d %-9s %s  [静音段，原样保留]"
                          % (i, s.get("speaker") or "-", s["start"]))
            continue
        s0, s1 = spans[vi] if vi < len(spans) else (len(stream), len(stream))
        vi += 1
        # ★ 官方可能产出 start==end 的零时长有声段（实测 60fps 素材第 159 段
        #   00:48:58:11~00:48:58:11，单词也全是零时长）。这种段没有帧可用，
        #   任何正时长词都放不进去，硬改写会把后面的段一起顶到重叠。
        #   原样保留官方这一段（官方转录本身已被 Resolve 接受），其余段照常换字。
        if tc2s(s["end"], fps) <= tc2s(s["start"], fps):
            new_segs.append(dict(s))
            kept += 1
            report.append("段%-2d %-9s %s  [官方段时长为 0，原样保留]"
                          % (i, s.get("speaker") or "-", s["start"]))
            continue
        # ★ 正文从【带标点的原文】取，不是从去标点的字符流取 —— 标点是
        #   Resolve 断行的依据，丢了就会每 8 字硬切（见 DROP_PUNCT 注释）。
        # ★ 1.3.6.4：同时取出与正文等长的逐字时间，交给 remap_words 当锚点。
        raw, raw_times = _orig_text_timed(s0, s1, our_segs, gpos, ctimes)
        if not raw:
            new_segs.append(dict(s))                     # 官方有字我们没字：保留原文
            kept += 1
            report.append("段%-2d %-9s %s  [我们没字，保留官方原文] 官方=%s"
                          % (i, s.get("speaker") or "-", s["start"], s["text"][:24]))
            continue
        filled += 1
        # ★ 逐字边界要「整段齐」才算数：长度对得上且没有洞。
        if (raw_times and len(raw_times) == len(raw) + 1
                and all(t is not None for t in raw_times)):
            timed_segs += 1                  # 这一段用的是逐字真实时间
        seg = {"start": s["start"], "end": s["end"],
               "text": raw,
               "words": remap_words(s.get("words"), raw, fps,
                                    seg_start=s["start"], seg_end=s["end"],
                                    word_level=WORD_LEVEL,
                                    our_times=raw_times if raw_times else None,
                                    drop_frame=df)}
        if s.get("speaker"):
            seg["speaker"] = s["speaker"]
        new_segs.append(seg)
        report.append("段%-2d %-9s %s  字 %d→%d  槽 %d→%d%s\n    官方: %s\n    新文: %s"
                      % (i, s.get("speaker") or "-", s["start"],
                         len(s["text"]), len(raw),
                         len(s.get("words") or []), len(seg["words"]),
                         "" if raw_times else "  [无逐字时间→官方词槽]",
                         s["text"][:40], raw[:40]))

    # ★ #4：把 dropped / pushed / mute 真正算出来（此前恒为 0），
    #   并加两个直接反映断句质量的量：
    #     fat      字数超过 FAT_CHARS 的段数（超长段 = 断句崩的信号）
    #     max_chars 最长一段的字数
    #   注意 borrow 模式下 dropped 通常为 0：所有字都会被分进某个块，
    #   真正会出问题的是"塞进一段的字太多"，所以 fat/max_chars 更有用。
    used = sum(s1 - s0 for s0, s1 in spans[:len(voiced)])
    dropped = max(0, len(stream) - used)
    mute_n = len(official_segs) - len(voiced)
    pushed = 0
    for s in official_segs:
        if not is_placeholder(s.get("text")):
            continue
        try:
            a, b = tc2s(s["start"], fps), tc2s(s["end"], fps)
        except Exception:
            continue
        pushed += sum(1 for t, _c, _w in stream if a <= t < b)
    seg_lens = [len(strip_punct(s.get("text") or "")) for s in new_segs]
    fat = sum(1 for n in seg_lens if n > FAT_CHARS)
    max_chars = max(seg_lens) if seg_lens else 0

    stats = {"chars": len(stream), "dropped": dropped, "pushed": pushed,
             "filled": filled, "kept": kept, "voiced": len(voiced),
             "segs": len(official_segs), "mute": mute_n,
             "fat": fat, "max_chars": max_chars,
             # ★ 切点来源分布：判断"用官方文字找锚点"这条路还有没有用。
             #   若 time 占绝大多数，说明官方文字与我们的文字对不上，
             #   切点实际是靠（均分的假）时间切的 —— 断句错位的根因。
             "cut_bounds": cut_diag.get("bounds", 0),
             "cut_time": cut_diag.get("time", 0),
             "cut_tail": cut_diag.get("tail", 0),
             "cut_head": cut_diag.get("head", 0),
             "cut_nogap": cut_diag.get("nogap", 0),
             # ★ 1.3.6.4：时间锚点质量 —— timed_segs 是"用上逐字真实时间"的
             #   段数，timed_chars 是逐字时间覆盖的字数。两个都为 0 就说明
             #   daemon 没把词时间接进来，时间退回官方词槽 + 吸附（1.3.6.3）。
             "timed_segs": timed_segs, "timed_chars": timed_chars,
             "our_words": sum(len(x[3] or []) for x in our_segs),
             # ★ 静音段幻觉字：整段落在官方非语音区间里、被丢掉的我们的段
             "mute_segs": mute_segs, "mute_chars": mute_chars,
             "mode": "borrow", "struct_usable": 1, "struct_why": why,
             "struct_metrics": qm}
    report.insert(0, "[切点] 边界 %d 个：时间 %d / 官方结尾 %d / 官方开头 %d / 无间隙 %d"
                  % (cut_diag.get("bounds", 0), cut_diag.get("time", 0),
                     cut_diag.get("tail", 0), cut_diag.get("head", 0),
                     cut_diag.get("nogap", 0)))
    report.insert(1, "[时间] 逐字锚点：%d/%d 段（%d 字）%s"
                  % (timed_segs, filled, timed_chars,
                     "" if timed_segs else " → 退回官方词槽 + 吸附"))
    if mute_segs:
        report.insert(0, "[静音] 剔除整段落在非语音区间里的幻听 %d 段 / %d 字"
                      % (mute_segs, mute_chars))
    return new_segs, report, stats


def verify(official_segs, new_segs, fps):
    """硬校验：段数、时间码、说话人必须逐段完全一致。"""
    errs = []
    if len(official_segs) != len(new_segs):
        errs.append("段数不一致：%d → %d" % (len(official_segs), len(new_segs)))
    for i, (a, b) in enumerate(zip(official_segs, new_segs)):
        if a["start"] != b["start"] or a["end"] != b["end"]:
            errs.append("段%d 时间码变了：%s-%s → %s-%s"
                        % (i, a["start"], a["end"], b["start"], b["end"]))
        if (a.get("speaker") or "") != (b.get("speaker") or ""):
            errs.append("段%d 说话人变了：%s → %s"
                        % (i, a.get("speaker"), b.get("speaker")))
    return errs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--official", default=r"D:/VoiceSwap/output/tr_Timeline_1.json")
    ap.add_argument("--ours", default=r"D:/VoiceSwap/01_核心/rt/cache/seg_6248f689f92f99de.json")
    ap.add_argument("--out-prefix", default=r"D:/VoiceSwap/output/chain")
    ap.add_argument("--keep-punct", action="store_true")
    a = ap.parse_args()

    lang, official = load_official(a.official)
    ours, dur = load_our_segs(a.ours)
    fps = guess_fps(official, dur)
    print("官方 %d 段 / 我们 %d 段 / 素材 %.2fs / 推断帧率 %.2f"
          % (len(official), len(ours), dur, fps))

    new_segs, report, st = align(official, ours, fps, strip=not a.keep_punct)
    errs = verify(official, new_segs, fps)

    print("\n".join(report))
    print("\n--- 统计 ---")
    print("字符 %d，静音段顺延 %d，丢弃 %d" % (st["chars"], st["pushed"], st["dropped"]))
    print("有声段 %d：填入 %d，保留官方原文 %d"
          % (st["voiced"], st["filled"], st["kept"]))
    print("硬校验：%s" % ("通过" if not errs else "失败"))
    for e in errs:
        print("  ✗ " + e)

    doc = {"language": lang, "segments": new_segs}
    out_json = a.out_prefix + "_doc.json"
    with io.open(out_json, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    with io.open(a.out_prefix + "_report.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(report))
    print("\n已写出 %s" % out_json)
    return 0 if not errs else 1


if __name__ == "__main__":
    sys.exit(main())
