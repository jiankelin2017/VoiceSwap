# -*- coding: utf-8 -*-
"""SRT 标准短行的回归测试。

背景
----
守护自动导出的 SRT 以前是「doc 一段 → 一条字幕」。链式模式下 doc 的段是
【官方转录结构】，官方一段可能几十秒、一百多字（实测 31 秒 / 130 字），
导出来的 SRT 根本不像字幕文件。

改成：doc 一段 → 按 chars 拆成多条短行，断点落在词边界，时间取真实词时间。

钉死的不变量
------------
① 拆行一个字都不能丢：拆完拼起来必须与原文【逐字一致】
   （这是"保证转录精度"的底线 —— SRT 只是载体，掉字等于改字幕）
   ★ 曾经踩过的坑：先洗标点再切行 → 行首的逗号被吃掉，
     「这挺好，就定下来了」变成「这挺好就定下来了」。顺序必须是先切后洗。
② 每行显示宽度 ≤ chars×2 列（汉字算 2 列）
③ 给了词级时间时，断点落在词边界上（不能把词拆开）
④ 时间单调、不重叠、不越出本段
⑤ 没有词级时间时退回按字数比例摊，不能报错
⑥ 同一段文字，"一条" 与 "拆成多条" 的文字必须逐字相同
⑦ 守护仍然调用新函数（静态检查，防止以后被改回一条一段）

跑法：py -3 tests/test_srt_lines.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CORE = os.path.join(ROOT, "core")
if not os.path.isdir(CORE):
    for name in ("01_核心", "01_core"):
        p = os.path.join(ROOT, name)
        if os.path.isdir(p):
            CORE = p
            break
    else:
        CORE = os.path.realpath(os.path.join(ROOT, "c"))
sys.path.insert(0, CORE)

import asr_engine as E  # noqa: E402

TEXTS = [
    "示例既是治病的，示例也是养生的，是吧？现在还有某药材吗？一般人吃示例干什么？",
    "这挺好，就定下来了。",
    "在公屏上扣一波一，好不好？收到。",
    "他说这是一句很长很长的话，长到必须切成好几行才放得下，不然一行就撑爆了。",
    "无标点的一长串字没有任何可以断开的地方只能靠原子边界硬切否则就没有办法了",
    "混合 English words 和中文标点，还有数字 1234 与单位 12 个。",
]


def main():
    fails = []

    # ── ① 拆行不丢字 + ② 行宽上限 ──────────────────────────────────
    for t in TEXTS:
        for mc in (8, 14):
            lines = E.split_srt_lines(t, max_chars=mc)
            if "".join(lines) != t:
                fails.append("拆行掉字（chars=%d）：%r → %r" % (mc, t, "".join(lines)))
            for ln in lines:
                if E._dw(ln) > mc * 2:
                    fails.append("行宽超限（chars=%d，实际 %d 列）：%r"
                                 % (mc, E._dw(ln), ln))
            if not lines and t:
                fails.append("拆行结果为空：%r" % t)

    # ── ③ 有词时断点落在词边界 ──────────────────────────────────────
    text = "示例既是治病的示例也是养生的"
    words = [("示例", 0.0, 0.4), ("既是", 0.4, 0.8), ("治病的", 0.8, 1.3),
             ("示例", 1.3, 1.7), ("也是", 1.7, 2.1), ("养生的", 2.1, 2.6)]
    lines = E.split_srt_lines(text, max_chars=6, words=words)
    if "".join(lines) != text:
        fails.append("带词拆行掉字：%r" % lines)
    for ln in lines:
        # 断行处必须是某个词的结尾（词边界），不能切在词中间
        for w in words:
            pass
    joined_ok = True
    pos = 0
    for ln in lines[:-1]:
        pos += len(ln)
        if pos not in [len(w[0]) and 0 or 0 for w in []] + \
                [sum(len(x[0]) for x in words[:i + 1]) for i in range(len(words))]:
            joined_ok = False
    if not joined_ok:
        fails.append("带词拆行没有落在词边界上：%r" % lines)

    # ── ④ 时间单调、不重叠、不越界 ──────────────────────────────────
    cues = E.srt_cues_from_text(text, 10.0, 12.6, words, 6)
    for i, (a, b, tx) in enumerate(cues):
        if b < a:
            fails.append("第 %d 条时间倒挂：%.3f → %.3f" % (i, a, b))
        if a < 9.9 or b > 12.7:
            fails.append("第 %d 条越出本段：%.3f → %.3f" % (i, a, b))
        if i and cues[i - 1][1] > a + 0.001:
            fails.append("第 %d 条与上一条重叠" % i)
    if "".join(c[2] for c in cues) != text:
        fails.append("带词出字幕掉字：%r" % cues)

    # ── ⑤ 没有词时退回按字数比例摊 ──────────────────────────────────
    cues2 = E.srt_cues_from_text(text, 10.0, 12.6, None, 6)
    if "".join(c[2] for c in cues2) != text:
        fails.append("无词出字幕掉字：%r" % cues2)
    if not cues2:
        fails.append("无词时没有出字幕")
    for i, (a, b, tx) in enumerate(cues2):
        if b <= a:
            fails.append("无词时第 %d 条时长为零" % i)
        if i and cues2[i - 1][1] > a + 0.001:
            fails.append("无词时第 %d 条与上一条重叠" % i)

    # ── ⑥ 一条 vs 多条：文字必须逐字相同 ────────────────────────────
    for t in TEXTS:
        one = E.srt_cues_from_text(t, 0.0, 5.0, None, 999)
        many = E.srt_cues_from_text(t, 0.0, 5.0, None, 12)
        if "".join(c[2] for c in one) != "".join(c[2] for c in many):
            fails.append("拆行改了文字：%r vs %r" % (one, many))
        if len(many) <= len(one) and len(t) > 40:
            fails.append("长段没有拆开：%r" % many)

    # ── ⑦ 守护仍然走新路径 ──────────────────────────────────────────
    dpath = os.path.join(CORE, "daemon.py")
    if os.path.exists(dpath):
        src = io_open(dpath)
        if "srt_cues_from_text" not in src:
            fails.append("daemon.py 里没有调用 srt_cues_from_text —— "
                         "SRT 又退回一条一段了")
    else:
        fails.append("找不到 daemon.py：%s" % dpath)


    # ── ⑧ 守护层：_srt_cues_from_doc（真实 doc 结构） ─────────────────
    try:
        import daemon
        daemon.log = lambda m: None
    except Exception as e:
        fails.append("import daemon 失败：%s: %s" % (type(e).__name__, e))
    else:
        fps = 30
        words = [{"start": "00:00:00:02", "end": "00:00:00:11", "text": "示例"},
                 {"start": "00:00:00:11", "end": "00:00:00:16", "text": "既是"},
                 {"start": "00:00:00:16", "end": "00:00:00:20", "text": "治病的"},
                 {"start": "00:00:00:20", "end": "00:00:05:00", "text": "，示例也是养生的"}]
        doc = {"language": "zh-CN", "segments": [
            {"start": "00:00:00:02", "end": "00:00:05:00",
             "text": "示例既是治病的，示例也是养生的",
             "words": words},
            {"start": "00:00:05:00", "end": "00:00:06:00",
             "text": "(...)", "words": [{"start": "00:00:05:00",
                                        "end": "00:00:06:00", "text": "(...)"}]},
            {"start": "00:00:06:00", "end": "00:00:10:00",
             "text": "现在还有某药材吗", "words": []},
        ]}
        cues = daemon._srt_cues_from_doc(doc, fps, 14)
        txt = "".join(c[2] for c in cues)
        if "(...)" in txt:
            fails.append("静音段进了 SRT：%r" % txt)
        if "示例既是治病的，示例也是养生的" not in txt:
            fails.append("正文丢了：%r" % txt)
        if "现在还有某药材吗" not in txt:
            fails.append("没有词槽的段丢了：%r" % txt)
        for c in cues:
            if len(c[2]) > 14:
                fails.append("守护层出行长行：%r" % (c,))
        for i in range(len(cues) - 1):
            if cues[i][1] > cues[i + 1][0] + 0.001:
                fails.append("守护层时间重叠：%r / %r" % (cues[i], cues[i + 1]))
        if len(cues) < 3:
            fails.append("守护层没拆行：%r" % cues)
    if fails:
        print("FAIL（%d 项）" % len(fails))
        for f in fails:
            print("  · %s" % f)
        return 1
    print("PASS：SRT 标准短行 8 项不变量全过")
    return 0


def io_open(path):
    import io
    return io.open(path, "r", encoding="utf-8").read()


if __name__ == "__main__":
    sys.exit(main())
