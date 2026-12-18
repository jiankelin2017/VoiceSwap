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

try:
    import tctime as _TC
except ImportError:            # 被单独拷走时退回相对目录
    from . import tctime as _TC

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
def timeline_clips(tl, kinds=("video",), require_media=False, dedupe=False):
    """列出时间线片段：rec0/rec1/src0/speed/item。按 rec0 排序。

    kinds 默认只扫视频轨；纯音频项目传 ("audio",)。
    require_media=True：跳过取不到媒体池项的片段（标题/生成器/调整层等，
    它们没有可替换的素材转录，留着会挡住同时间线的音频轨）。
    dedupe=True：视频与链接音频指向同一素材且时间范围相同时只留一条。
    """
    clips = []
    seen = set()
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
                mi = None
                if require_media:
                    try:
                        mi = it.GetMediaPoolItem()
                    except Exception:
                        mi = None
                    if mi is None:
                        continue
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
                    c = {
                        "rec0": int(round(float(it.GetStart() or 0))),
                        "rec1": int(round(float(it.GetEnd() or 0))),
                        "src0": int(round(float(it.GetSourceStartFrame() or 0))),
                        "speed": speed,
                        "name": it.GetName() or "",
                        "item": it,
                    }
                    if dedupe:
                        uid = ""
                        if require_media and mi is not None:
                            try:
                                uid = mi.GetUniqueId() or mi.GetName()
                            except Exception:
                                uid = c["name"]
                        key = (uid or c["name"], c["rec0"], c["rec1"], c["src0"], c["speed"])
                        if key in seen:
                            continue
                        seen.add(key)
                    clips.append(c)
                except Exception:
                    continue
    clips.sort(key=lambda c: c["rec0"])
    return clips


def all_timeline_clips(tl):
    """视频 + 音频轨上有媒体池素材的片段（去重、跳过标题/生成器等）。

    原生转录、导回字幕、重计时都该用它：只扫视频轨会在「V1 是标题、
    A1 才是有声素材」或纯音频时间线上漏掉整条语音。
    """
    return timeline_clips(tl, kinds=("video", "audio"),
                          require_media=True, dedupe=True)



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
def fmt_tc(frame, fps, drop_frame=False):
    """帧号 → Resolve 时间码。29.97/59.94 丢帧时输出 HH:MM:SS;FF。"""
    return _TC.frame_to_tc(frame, fps, drop_frame=drop_frame)


def tc_to_frame(tc, fps, drop_frame=None):
    """HH:MM:SS:FF / HH:MM:SS;FF → 帧号。非法返回 None。"""
    return _TC.tc_to_frame(tc, fps, drop_frame=drop_frame)


def drop_frame_of(obj):
    """读工程/时间线的 Drop-Frame 开关（'0'/'1'，见官方 ProjectSettings）。

    对象可以是 Project 或 Timeline；查询失败一律当 False，不抛异常。
    """
    if obj is None:
        return False
    val = None
    try:
        if hasattr(obj, "GetSetting"):
            val = obj.GetSetting("timelineDropFrameTimecode")
    except Exception:
        val = None
    if val is None or str(val).strip() == "":
        try:
            if hasattr(obj, "GetSettings"):
                d = obj.GetSettings() or {}
                if isinstance(d, dict):
                    val = d.get("timelineDropFrameTimecode")
        except Exception:
            val = None
    return str(val or "").strip().lower() in ("1", "true", "yes", "df", "on")


def format_doc_tc(doc, fps, drop_frame=False):
    """把 doc 里所有段/词时间码统一成指定 DF/NDF 格式（帧号不变）。

    用途：项目 DF 设置与 doc 当前时间码格式不一致时（例如从 NDF 伴生文件
    导回 DF 工程），写前统一成 Resolve 期望的格式，避免 SetTranscription
    把时间码按另一种规则解读导致整体错位。
    """
    def _cv(tc):
        if tc is None or (isinstance(tc, str) and not tc.strip()):
            return tc
        fr = tc_to_frame(tc, fps, drop_frame=None)
        if fr is None:
            return tc
        return fmt_tc(fr, fps, bool(drop_frame))

    out = {}
    for k, v in (doc or {}).items():
        if k != "segments":
            out[k] = v
    segs = []
    for sg in (doc or {}).get("segments") or []:
        ns = dict(sg)
        for k in ("start", "end"):
            if k in ns:
                ns[k] = _cv(ns[k])
        if isinstance(ns.get("words"), list):
            nw = []
            for w in ns["words"]:
                if isinstance(w, dict):
                    w2 = dict(w)
                    for k in ("start", "end"):
                        if k in w2:
                            w2[k] = _cv(w2[k])
                    nw.append(w2)
                else:
                    nw.append(w)
            ns["words"] = nw
        segs.append(ns)
    out["segments"] = segs
    return out


def media_start_frame(media, fps, drop_frame=False):
    """素材源时间码基准：Start TC 对应的帧号（0 = 从 00:00:00:00 起算）。

    ★ 21.2.2 官方文档「Setting a Transcription」与 SKILLS 都写明：转录的
      段/词时间码是【素材源时间码】，从素材片段的 Start TC 起算；而我们的
      ASR 时间（提取音频后从 0 起算）和 TimelineItem.GetSourceStartFrame()
      都是【文件 0 帧】基准（真机实测：Start TC=01:00:00:00 的素材放进
      01:00:00:00 的时间线，GetSourceStartFrame() 仍然是 0）。
      写回转录前要加上这个基准；从转录生成给人看的 SRT 时再减回去。
    ★ Drop-Frame：Start TC 字符串自带分号时按丢帧换算；工程是 DF 但
      返回了冒号格式时由调用方传 drop_frame=True。
    """
    if media is None:
        return 0
    try:
        tc = str(media.GetClipProperty("Start TC") or "").strip()
    except Exception:
        tc = ""
    f = None
    if tc:
        df = True if _TC.is_df_tc(tc) else (True if drop_frame else None)
        f = tc_to_frame(tc, fps, drop_frame=df)
    if f is None or f < 0:
        return 0
    return int(f)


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
    pending = []                     # 还没挂到词上的空白（英文/中英混排的词间隔）

    def take_space():
        sp = "".join(pending)
        del pending[:]
        return sp

    def flush_cjk():
        nonlocal buf_cjk
        if buf_cjk:
            chunks = _cut_cjk(buf_cjk)
            buf_cjk = ""
            if chunks:
                chunks[0] = take_space() + chunks[0]
                out.extend(chunks)

    def flush_ascii():
        nonlocal buf_ascii
        if buf_ascii:
            out.append(take_space() + buf_ascii)
            buf_ascii = ""

    role = len(text)
    for idx, ch in enumerate(text):
        nxt = text[idx + 1] if idx + 1 < role else ""
        # 英文撇号（don't / it's / l'homme）是词内字符，不能当标点把词拆开
        if (ch in ("'", "\u2019") and buf_ascii and nxt
                and nxt.isascii() and nxt.isalnum()):
            buf_ascii += ch
        elif ch.isascii() and (ch.isalnum() or ch in "_+-."):
            flush_cjk()
            buf_ascii += ch
        elif ch.isspace():
            flush_cjk()
            flush_ascii()
            pending.append(ch)
        elif ch in _PUNCT:
            # ★ 标点粘到前一个词上：单独一个"。"当 word 会被 Resolve 拒收
            flush_cjk()
            flush_ascii()
            sp = take_space()
            if out:
                out[-1] += sp + ch
            else:
                buf_ascii += sp + ch
        else:
            flush_ascii()
            buf_cjk += ch
    flush_cjk()
    flush_ascii()
    if pending and out:
        out[-1] += "".join(pending)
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


_DOC_LANGS = {
    "chinese": "zh-CN", "mandarin": "zh-CN", "zh": "zh-CN", "zh-cn": "zh-CN",
    "zh-hans": "zh-CN", "中文": "zh-CN", "普通话": "zh-CN", "国语": "zh-CN",
    "cantonese": "zh-HK", "yue": "zh-HK", "zh-hk": "zh-HK", "粤语": "zh-HK",
    "zh-hant": "zh-TW", "zh-tw": "zh-TW",
    "english": "en-US", "en": "en-US", "en-us": "en-US", "en-gb": "en-GB",
    "英文": "en-US", "英语": "en-US",
    "japanese": "ja-JP", "ja": "ja-JP", "日语": "ja-JP",
    "korean": "ko-KR", "ko": "ko-KR", "韩语": "ko-KR",
    "french": "fr-FR", "fr": "fr-FR", "german": "de-DE", "de": "de-DE",
    "spanish": "es-ES", "es": "es-ES", "russian": "ru-RU", "ru": "ru-RU",
    "portuguese": "pt-BR", "pt": "pt-BR", "italian": "it-IT", "it": "it-IT",
    "arabic": "ar-SA", "ar": "ar-SA", "turkish": "tr-TR", "tr": "tr-TR",
    "vietnamese": "vi-VN", "vi": "vi-VN", "thai": "th-TH", "th": "th-TH",
    "indonesian": "id-ID", "id": "id-ID", "hindi": "hi-IN", "hi": "hi-IN",
    "dutch": "nl-NL", "nl": "nl-NL", "polish": "pl-PL", "pl": "pl-PL",
}
_AUTO_LANGS = {"auto", "自动", "自动识别", "自动检测"}


def doc_language(lang, default="zh-CN"):
    """把 asr_lang / Qwen 语言名规范成 Resolve 转录 doc 的 BCP-47 写法。

    文件夹模式写出的 doc 以前一律标 zh-CN，即使用户把识别语言设成 English
    也一样；Resolve 读回后语言元数据与正文不符。认不出的值回 default
    （不抛异常；Auto/空也回 default）。
    """
    s = str(lang or "").strip()
    if not s:
        return default
    low = s.lower().replace("_", "-")
    if low in _AUTO_LANGS:
        return default
    if low in _DOC_LANGS:
        return _DOC_LANGS[low]
    if re.match(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$", s):
        parts = s.split("-")
        if len(parts) == 2:
            tail = parts[1].upper() if len(parts[1]) == 2 and parts[1].isalpha() else parts[1]
            return parts[0].lower() + "-" + tail
        return s.lower()
    return default


def build_doc(cues, fps, gap=RESOLVE_SEG_GAP_SEC, max_chars=28, language="zh-CN",
              tokenize=True, strip_punct=False, base_frame=0, drop_frame=False):
    """[(起始帧, 结束帧, 文本)] → SetTranscription 要的 dict。

    ★ 换段只按「停顿 ≥ gap（默认 1 秒）」一条规则。
      max_chars / 句末标点切出来的边界是首尾相接的（间隙 0），Resolve 一定
      合并回去，写了等于没写。段内的字怎么分行交给 SRT（按字数打包）。
      max_chars 保留在签名里只为兼容老调用，不再参与换段。

    ★ base_frame：写进时间码时加的源时间基准（素材 Start TC 的帧号）。
      cues 本身仍是文件 0 帧基准；Start TC 为 00:00:00:00 时等于 0，行为不变。
      Resolve 读回/官方转录都是 Start TC 基准，所以非零 Start TC 必须传它。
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
                        if not t2.strip():
                            continue        # 只剩标点/空白：整词丢掉，时间轴不受影响
                    if s2 < prev_end:
                        s2 = prev_end
                    if e2 <= s2:
                        e2 = s2 + 1
                    words.append({"start": fmt_tc(s2 + base_frame, fps, drop_frame),
                                  "end": fmt_tc(e2 + base_frame, fps, drop_frame), "text": t2})
                    prev_end = e2
            else:
                wt = strip_punctuation(text) if strip_punct else text
                if not wt.strip():
                    continue
                words.append({"start": fmt_tc(sf + base_frame, fps, drop_frame),
                              "end": fmt_tc(ef + base_frame, fps, drop_frame),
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


def validate(doc, fps, drop_frame=None):
    """按官方「Setting a Transcription」(21.2.2) 契约自检。返回问题列表。

    契约要点：
      · segments 非空；每段 words 非空；每个 word 必须有非空 text；
      · word 的 start/end 可省略（Resolve 会在前后已知时间之间插值；整段
        都没时间就在段起止内均分）——省略时不做时长检查，但不能乱序；
      · 每段必须有 start/end，除非首词有 start 且末词有 end；
      · 段与段、段内词都必须升序且不重叠；
      · language / speaker 可省略；静音词 "(...)" 允许。
    """
    issues = []
    segs = (doc or {}).get("segments") or []
    if not segs:
        return ["segments 为空"]

    def _opt_frame(val):
        """(是否有值, 帧号)。缺失/空串 = 省略；非法字符串返回 (True, None)。"""
        if val is None or (isinstance(val, str) and not val.strip()):
            return False, None
        return True, tc_to_frame(val, fps, drop_frame=drop_frame)

    prev_word_end = -1
    prev_seg_end = -1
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
        has_s, sf = _opt_frame(sg.get("start"))
        has_e, ef = _opt_frame(sg.get("end"))
        if (has_s and sf is None) or (has_e and ef is None):
            issues.append("第 %d 段起止时间码非法" % (i + 1))
        if not has_s:
            w_has, wf = _opt_frame(ws[0].get("start"))
            if not (w_has and wf is not None):
                issues.append("第 %d 段缺少 start（首词也没有 start）" % (i + 1))
            else:
                sf = wf
        if not has_e:
            w_has, wf = _opt_frame(ws[-1].get("end"))
            if not (w_has and wf is not None):
                issues.append("第 %d 段缺少 end（末词也没有 end）" % (i + 1))
            else:
                ef = wf
        if sf is not None and ef is not None:
            if ef < sf:
                issues.append("第 %d 段时长非法（end 早于 start）" % (i + 1))
            if sf < prev_seg_end:
                issues.append("第 %d 段与前一段重叠/倒退" % (i + 1))
            prev_seg_end = max(prev_seg_end, ef)
        elif sf is not None:
            if sf < prev_seg_end:
                issues.append("第 %d 段与前一段重叠/倒退" % (i + 1))
            prev_seg_end = max(prev_seg_end, sf)
        # ★ 官方自己会产出 start==end 的零时长段（段内词也全是零时长），
        #   Resolve 接受这种形状；chain_align 对这类段原样保留，校验时不能
        #   把「官方原样保留的零时长词」当成我们的非法输出拒掉。
        zero_span = (sf is not None and ef is not None and ef <= sf)
        for w in ws:
            w_has_s, f0 = _opt_frame(w.get("start"))
            w_has_e, f1 = _opt_frame(w.get("end"))
            if (w_has_s and f0 is None) or (w_has_e and f1 is None):
                issues.append("第 %d 段时间码非法" % (i + 1))
                continue
            if f0 is not None and f1 is not None:
                if f1 <= f0 and not (zero_span and f0 == f1):
                    issues.append("第 %d 段 word 时长非正" % (i + 1))
                if f0 < prev_word_end:
                    issues.append("第 %d 段 word 与前一个重叠/倒退" % (i + 1))
                prev_word_end = max(prev_word_end, f1)
            elif f0 is not None:
                if f0 < prev_word_end:
                    issues.append("第 %d 段 word 与前一个重叠/倒退" % (i + 1))
                prev_word_end = max(prev_word_end, f0)
            elif f1 is not None:
                if f1 < prev_word_end:
                    issues.append("第 %d 段 word 与前一个重叠/倒退" % (i + 1))
                prev_word_end = max(prev_word_end, f1)
    return issues


def without_word_times(doc):
    """生成「省略词时间」的降级 doc（21.2.2 契约允许）。

    Word 的 start/end 是可选的：Resolve 会把缺时间的词按前后已知时间插值，
    整段都没有时间就在段起止内均分。段起止/文本/说话人原样保留，所以文字
    仍然落在同一个官方段里，不会跑段。
    """
    out = {}
    if isinstance(doc, dict) and "language" in doc:
        out["language"] = doc.get("language")
    segs = []
    for sg in ((doc or {}).get("segments") or []):
        ns = {}
        for k in ("start", "end", "text", "speaker"):
            if k in sg:
                ns[k] = sg.get(k)
        ns["words"] = [{"text": (w or {}).get("text") or ""}
                       for w in (sg.get("words") or [])]
        segs.append(ns)
    out["segments"] = segs
    return out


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
def inject_doc(mp, tl, doc, fps, backup_key=None, media=None, skipped=0, log=print,
               drop_frame=None):
    """把已经组好的转录 doc 写进 Resolve（只写【素材媒体项】）。

    backup_key 用于给旧转录备份命名；media 为 None 时取时间线第一个片段的素材。
    ★ 21.2.2 文档：时间线的转录由时间线上各片段的转录生成，不能直接设；
      "面板读的是素材媒体项"也已被实机验证。以前还会尝试写
      tl.GetMediaPoolItem().SetTranscription()，实测永远不生效（日志里的
      "时间线媒体项=未写"），只会多一次无效调用，已删掉。
    """
    out = {"ok": False, "segments": 0, "words": 0, "media": "",
           "skipped": skipped, "backup": "", "err": ""}

    issues = validate(doc, fps, drop_frame=drop_frame)
    if issues:
        out["err"] = "转录结构不合规：" + "；".join(issues[:3])
        return out
    segs = doc.get("segments") or []
    out["segments"] = len(segs)
    out["words"] = sum(len(s["words"]) for s in segs)

    if media is None:
        clips = all_timeline_clips(tl)
        if not clips:
            out["note"] = "时间线上没有可用的音频/视频片段，未写转录"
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

    def _set(d):
        try:
            return bool(media.SetTranscription(d)), ""
        except Exception as e:
            return False, "SetTranscription 失败：%s: %s" % (type(e).__name__, e)

    ok, err = _set(doc)
    if not ok:
        # ★ 21.2.2 契约：word 的 start/end 可以省略（Resolve 在段内插值/均分）。
        #   严格形状被拒（或抛异常）时，用「省略词时间」的降级写法再试一次：
        #   段边界、文字、说话人都没变，只是词级时间交给 Resolve 均分。
        has_timing = any(("start" in w or "end" in w)
                         for sg in (doc.get("segments") or [])
                         for w in (sg.get("words") or []))
        fb_issues = validate(without_word_times(doc), fps,
                             drop_frame=drop_frame) if has_timing else ["no timing"]
        if has_timing and not fb_issues:
            log("[transcription] 严格写入失败（%s），改用省略词时间的降级写法重试"
                % (err or "SetTranscription 返回 False"))
            ok2, err2 = _set(without_word_times(doc))
            if ok2:
                out["fallback"] = "omit_word_times"
            else:
                out["err"] = (err2 or err or "SetTranscription 返回 False") \
                    + "（省略词时间的降级写法也被拒）"
                return out
        else:
            out["err"] = err or "SetTranscription 返回 False（非 Studio / 结构被拒 / 媒体被占用）"
            return out
    out["ok"] = True

    log("[transcription] 写入完成：%d 段 / %d 词；素材=%s%s"
        % (out["segments"], out["words"], out["media"],
           "（降级：省略词时间）" if out.get("fallback") else ""))
    return out


def inject(mp, tl, srt_path, log=print, drop_frame=None):
    """把一份【时间线时间】的 SRT 映射成源时间后写进 Resolve 转录库。"""
    try:
        fps = float(tl.GetSetting("timelineFrameRate") or 30) or 30.0
    except Exception:
        fps = 30.0

    cues = parse_srt(srt_path, fps)
    if not cues:
        return {"ok": False, "err": "SRT 里没有可用条目", "segments": 0,
                "words": 0, "skipped": 0, "media": "", "backup": ""}
    clips = all_timeline_clips(tl)
    if not clips:
        return {"ok": False, "note": "时间线上没有可转写的音频/视频片段，未写转录",
                "err": "", "segments": 0, "words": 0, "skipped": 0,
                "media": "", "backup": ""}

    mapped, skipped = map_to_source(cues, clips)
    if not mapped:
        return {"ok": False, "err": "字幕全部落在空隙里（没有可映射的片段）",
                "segments": 0, "words": 0, "skipped": skipped, "media": "",
                "backup": ""}

    c0 = clip_at(clips, cues[0][0]) or clips[0]
    media = None
    try:
        media = c0["item"].GetMediaPoolItem()
    except Exception:
        media = None
    # ★ 时间线→源时间映射出来的帧是【文件 0 帧】基准；写转录要换到素材
    #   Start TC 基准（非零 Start TC 的素材不加偏移会写到 00:00 附近）。
    df = drop_frame_of(tl) if drop_frame is None else bool(drop_frame)
    doc = build_doc(mapped, fps, base_frame=media_start_frame(media, fps, df),
                    drop_frame=df)
    return inject_doc(mp, tl, doc, fps, backup_key=srt_path, media=media,
                      skipped=skipped, log=log, drop_frame=df)
