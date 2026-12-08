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
② 每个字符按时间点落到官方段；落在官方静音段（整段只有 "(...)"）的，
   顺延到时间上最近的有声段，不丢字
③ 每个官方段收集到的字 → 新 text；再按字数把新 text 铺回官方 words 的时间槽，
   高亮节奏因此跟官方真实发音走，而不是整段均分

用法
----
    python chain_align.py --official tr.json --ours seg.json --out-prefix chain
不传参数则用本次实测的默认路径。
"""
import argparse
import io
import json
import os
import re
import sys

PLACEHOLDER = "(...)"


# ---------------------------------------------------------------- 时间码

def tc2s(tc, fps):
    """HH:MM:SS:FF → 秒。

    ★ 帧号必须用**整数时基**除，不能用 29.97。Resolve 的时间码是
      30fps 时基（:25 就是第 25 帧），拿 29.97 去除会让 s2tc(tc2s(x))
      回不到原值 —— 实测往返差 2 帧。
    """
    h, m, s, f = (int(x) for x in tc.split(":"))
    return h * 3600 + m * 60 + s + f / float(max(1, int(round(fps))))


def s2tc(sec, fps):
    """秒 → HH:MM:SS:FF。四舍五入到最近帧，防止 24.9999 掉帧。"""
    if sec < 0:
        sec = 0.0
    n = max(1, int(round(fps)))
    total = int(round(sec * n))
    f = total % n
    total //= n
    s = total % 60
    total //= 60
    m = total % 60
    h = total // 60
    return "%02d:%02d:%02d:%02d" % (h, m, s, f)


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
    d = json.load(io.open(path, encoding="utf-8"))
    return d.get("language") or "zh-CN", d["segments"]


def load_our_segs(path):
    """我们引擎的段级缓存 → [(start_sec, end_sec, text, words)]。

    兼容两种：asr_engine 的 seg_*.json（segs 是 {"a-b": {...}}），
    以及普通 [{start,end,text}] 列表。
    words 是引擎的逐字时间 [[字, 相对起, 相对止], ...]，部分段为空
    （对齐器只对长片段跑），空的就退回段内均分。
    """
    d = json.load(io.open(path, encoding="utf-8"))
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
    """去掉标点与空白。用 unicodedata 分类，不维护字符表。"""
    import unicodedata
    return "".join(ch for ch in text
                   if not unicodedata.category(ch).startswith("P")
                   and not ch.isspace())


def is_placeholder(text):
    """整段只有占位符（Resolve 的静音标记）。"""
    return (text or "").replace(PLACEHOLDER, "").strip() == ""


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


def _cut_points(stream, bounds, heads, tails, window=60, word_bonus=0.10):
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
    """
    n = len(stream)
    if n == 0 or not bounds:
        return []
    text = "".join(c for _, c, _ in stream)
    gaps = [((stream[i][0] + stream[i + 1][0]) / 2.0, i + 1, stream[i + 1][2])
            for i in range(n - 1)]
    cuts, prev = [], 0
    for b, head, tail in zip(bounds, heads, tails):
        # ① 时间候选
        best, best_score = None, None
        for t, p, is_word_start in gaps:
            if p <= prev or p >= n:
                continue
            score = abs(t - b) - (word_bonus if is_word_start else 0.0)
            if best_score is None or score < best_score:
                best_score, best = score, p
        if best is None:
            best = min(max(prev + 1, 1), n - 1)
        lo = max(prev + 1, best - window)
        hi = min(n - 1, best + window)

        found = None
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
                        break
                if found is not None:
                    break
        if found is not None:
            best = found
        cuts.append(best)
        prev = best
    return cuts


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


def _f2tc(frames, fi):
    """整帧号 → HH:MM:SS:FF（不经过秒，避免二次四舍五入）。"""
    s, f = divmod(int(frames), fi)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return "%02d:%02d:%02d:%02d" % (h, m, s, f)


def _quantize_words(words, fps, seg_start=None, seg_end=None):
    """把词的起止时间码落到整帧，保证每词至少 1 帧且严格单调。

    ★ 为什么必须做：官方词槽里存在只有 1 帧的槽（单个语气词）。按比例把
      几个字塞进 1 帧的槽时，两端四舍五入会落到同一帧，SetTranscription
      直接判「word 时长非正」整份拒绝写入（实测 22.mp4 段 8 就是这么挂的）。
      这里改成帧号运算，逐词保证 end >= start + 1，并夹在段边界内。
    """
    if not words:
        return words
    fi = max(1, int(round(fps)))

    def fr(tc):
        h, m, s, f = (int(x) for x in str(tc).split(":"))
        return ((h * 60 + m) * 60 + s) * fi + f

    frames = [[fr(w["start"]), fr(w["end"])] for w in words]
    lo = fr(seg_start) if seg_start else frames[0][0]
    hi = fr(seg_end) if seg_end else frames[-1][1]
    if hi <= lo:
        hi = lo + len(words)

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
        w["start"], w["end"] = _f2tc(a, fi), _f2tc(b, fi)
    return words


def remap_words(words, text, fps, seg_start=None, seg_end=None):
    """把 text 铺回官方词槽的时间边界，返回新 words。

    字数 ≥ 词槽数：按各槽时长比例分字，每槽至少 1 字（高亮跟随官方节奏）
    字数 < 词槽数：把相邻词槽合并成等量的组，每组 1 字
    官方没有词槽：退回"每字一个无时间 word"，交给 Resolve 均分

    最后统一走 _quantize_words 落帧，保证不会出现零时长词。
    """
    if not text:
        return list(words or [])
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
            out.append({"start": s2tc(starts[i], fps), "end": s2tc(ends[i], fps),
                        "text": text[p:p + sz]})
            p += sz
        if p < m:                      # 兜底：余下的字挂到最后一个槽
            out[-1]["text"] += text[p:]
    else:
        for a, b in _merge_slots(starts, ends, m):
            out.append({"start": s2tc(a, fps), "end": s2tc(b, fps), "text": text[p]})
            p += 1
    return _quantize_words(out, fps, seg_start, seg_end)


# ---------------------------------------------------------------- 主对齐

def align(official_segs, our_segs, fps, strip=True):
    """返回 (新 doc 的 segments, 报告行, 统计 dict)。"""
    # 官方段边界（秒）
    o_spans = [(tc2s(s["start"], fps), tc2s(s["end"], fps), s) for s in official_segs]
    voiced = [i for i, (_, _, s) in enumerate(o_spans) if not is_placeholder(s["text"])]

    # ① 字符流（有逐字时间就用，没有就段内均分）
    stream = _build_stream(our_segs, strip)

    # ② 连续切分：有声段之间的边界各取一个切点，一次切到底
    bounds = [o_spans[v][1] for v in voiced[:-1]]
    heads = [strip_punct(official_segs[voiced[k + 1]]["text"])
             for k in range(len(voiced) - 1)]
    tails = [strip_punct(official_segs[voiced[k]]["text"])
             for k in range(len(voiced) - 1)]
    cuts = _cut_points(stream, bounds, heads, tails)
    blocks, prev = [], 0
    for p in cuts:
        blocks.append(stream[prev:p])
        prev = p
    blocks.append(stream[prev:])

    # ③ 生成新段
    new_segs, report = [], []
    kept, filled, vi = 0, 0, 0
    for i, s in enumerate(official_segs):
        if is_placeholder(s["text"]):
            new_segs.append(dict(s))                     # 静音段原样保留
            report.append("段%-2d %-9s %s  [静音段，原样保留]"
                          % (i, s.get("speaker") or "-", s["start"]))
            continue
        block = blocks[vi] if vi < len(blocks) else []
        vi += 1
        raw = "".join(c for _, c, _ in block)
        if not raw:
            new_segs.append(dict(s))                     # 官方有字我们没字：保留原文
            kept += 1
            report.append("段%-2d %-9s %s  [我们没字，保留官方原文] 官方=%s"
                          % (i, s.get("speaker") or "-", s["start"], s["text"][:24]))
            continue
        filled += 1
        seg = {"start": s["start"], "end": s["end"],
               "text": raw,
               "words": remap_words(s.get("words"), raw, fps,
                                    seg_start=s["start"], seg_end=s["end"])}
        if s.get("speaker"):
            seg["speaker"] = s["speaker"]
        new_segs.append(seg)
        report.append("段%-2d %-9s %s  字 %d→%d  槽 %d→%d\n    官方: %s\n    新文: %s"
                      % (i, s.get("speaker") or "-", s["start"],
                         len(s["text"]), len(raw),
                         len(s.get("words") or []), len(seg["words"]),
                         s["text"][:40], raw[:40]))

    stats = {"chars": len(stream), "dropped": 0, "pushed": 0,
             "filled": filled, "kept": kept, "voiced": len(voiced),
             "segs": len(official_segs)}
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
    json.dump(doc, io.open(out_json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    io.open(a.out_prefix + "_report.txt", "w", encoding="utf-8").write("\n".join(report))
    print("\n已写出 %s" % out_json)
    return 0 if not errs else 1


if __name__ == "__main__":
    sys.exit(main())
