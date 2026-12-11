# -*- coding: utf-8 -*-
"""#0 真机验证：拿真实官方转录 + 我们自己的识别结果，跑一次 align，
看切点来源分布和每段文字是否是完整句子。

不连 Resolve、不写任何东西。
用法：python tools/verify_cut.py <官方json> <我们的srt> [fps]
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "core"))

import chain_align as CA  # noqa: E402


def parse_srt(path, fps):
    """SRT → [(起始秒, 结束秒, 文本)]。容忍 BOM / CRLF。"""
    with open(path, "rb") as f:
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
    for chunk in re.split(r"\n{2,}", raw.strip()):
        lines = [x for x in chunk.split("\n") if x.strip()]
        if len(lines) < 2:
            continue
        ti = None
        for i, ln in enumerate(lines):
            if "-->" in ln:
                ti = i
                break
        if ti is None:
            continue
        m = re.match(r"\s*(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*"
                     r"(\d+):(\d+):(\d+)[,.](\d+)", lines[ti])
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        s = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
        e = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
        text = "".join(lines[ti + 1:]).strip()
        if text:
            out.append((s, e, text))
    return out


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 1
    ojson, srt = sys.argv[1], sys.argv[2]
    fps = float(sys.argv[3]) if len(sys.argv) > 3 else 25.0

    d = json.load(open(ojson, encoding="utf-8"))
    osegs = d.get("segments") or []
    our = [(s, e, t, []) for s, e, t in parse_srt(srt, fps)]

    print("官方：%d 段 / %d 词 / %d 字（fps %s）"
          % (len(osegs), sum(len(s.get("words") or []) for s in osegs),
             sum(len(s.get("text") or "") for s in osegs), d.get("clip_fps")))
    print("我们：%d 段 / %d 字"
          % (len(our), sum(len(t) for _, _, t, _ in our)))

    new, rep, st = CA.align(osegs, our, fps, strip=True)
    print("\n[模式] %s — %s" % (st.get("mode"), st.get("struct_why")))
    m = st.get("struct_metrics") or {}
    if m:
        print("[官方结构] 有声段 %s / 均 %ss / 均 %s 字 / 最长词 %ss"
              % (m.get("voiced"), m.get("avg_dur"), m.get("avg_chars"),
                 m.get("max_word")))
    if st.get("mode") == "borrow":
        print("[切点] 边界 %d 个：时间 %d / 官方结尾 %d / 官方开头 %d / 无间隙 %d"
              % (st["cut_bounds"], st["cut_time"], st["cut_tail"],
                 st["cut_head"], st["cut_nogap"]))
    print("[统计] 有声段 %d / 填入 %d / 保留官方原文 %d / 丢弃 %d"
          % (st["voiced"], st["filled"], st["kept"], st["dropped"]))
    print("[结果] %d 段" % len(new))

    print("\n--- 每段结果（前 12 段）---")
    for i, s in enumerate(new[:12]):
        flag = ""
        if len(s.get("text") or "") > 40:
            flag = "  ⚠ 超长段"
        print("段%-3d %s~%s 字%-4d %s%s"
              % (i, s.get("start"), s.get("end"), len(s.get("text") or ""),
                 (s.get("text") or "")[:60], flag))
    if len(new) > 12:
        print("...（共 %d 段）" % len(new))
    return 0


if __name__ == "__main__":
    sys.exit(main())
