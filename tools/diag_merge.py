# -*- coding: utf-8 -*-
"""对比：我们写入的 SRT（55 条）vs Resolve 回读的转录（30 段）。

找出合并模式、时长异常、字幕挂静音等问题。
用法：python tools/diag_merge.py <srt> <dump_tr.json> [fps]
"""
import json
import re
import sys


def parse_srt(path):
    with open(path, "rb") as f:
        blob = f.read()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            raw = blob.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raw = blob.decode("utf-8", "replace")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for chunk in re.split(r"\n{2,}", raw.strip()):
        lines = [x for x in chunk.split("\n") if x.strip()]
        ti = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if ti is None:
            continue
        m = re.match(r"\s*(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*"
                     r"(\d+):(\d+):(\d+)[,.](\d+)", lines[ti])
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        s = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
        e = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
        out.append((s, e, "".join(lines[ti + 1:]).strip()))
    return out


def tc2s(tc, fps):
    h, m, s, f = (int(x) for x in tc.split(":"))
    return h * 3600 + m * 60 + s + f / float(max(1, int(round(fps))))


def main():
    srt, dump = sys.argv[1], sys.argv[2]
    fps = float(sys.argv[3]) if len(sys.argv) > 3 else 25.0
    ours = parse_srt(srt)
    d = json.load(open(dump, encoding="utf-8"))
    segs = []
    for c in d.get("clips") or []:
        for s in c.get("segs") or []:
            segs.append((tc2s(s["start"], fps), tc2s(s["end"], fps),
                         s.get("text") or ""))
    segs.sort()

    print("我们写入（SRT）：%d 条" % len(ours))
    print("Resolve 回读    ：%d 段" % len(segs))

    # 每条回读段覆盖了几条我们的段
    print("\n--- 合并明细（回读段 → 覆盖的我们的段）---")
    merged = 0
    for a, b, t in segs:
        hit = [o for o in ours if o[0] < b - 0.05 and o[1] > a + 0.05]
        if len(hit) > 1:
            merged += 1
            print("  %6.2f~%6.2f (%4.1fs) 字%-3d ← 合并 %d 条：%s"
                  % (a, b, b - a, len(t), len(hit),
                     " | ".join("%s(%.1f-%.1f)" % (h[2], h[0], h[1])
                                for h in hit)))
    print("  共 %d 段发生合并" % merged)

    # 异常：时长明显大于字数所能覆盖的（字幕挂静音）
    print("\n--- 可疑：时长/字数比过大（字幕可能挂在静音上）---")
    bad = 0
    for a, b, t in segs:
        n = len([ch for ch in t if ch not in "(...)" and ch.strip()])
        dur = b - a
        if n <= 0:
            continue
        per = dur / n
        if per > 0.75 and dur > 1.5:
            bad += 1
            print("  %6.2f~%6.2f  %4.1fs / %2d 字 = %.2fs每字  %s"
                  % (a, b, dur, n, per, t[:28]))
    if bad == 0:
        print("  无")

    # 时长分布
    durs = sorted(b - a for a, b, t in segs if t and t != "(...)")
    if durs:
        print("\n--- 段时长分布（有声段 %d 个）---" % len(durs))
        print("  最短 %.2fs  中位 %.2fs  最长 %.2fs  合计 %.1fs"
              % (durs[0], durs[len(durs) // 2], durs[-1], sum(durs)))

    # 静音段
    mute = [(a, b) for a, b, t in segs if t.replace("(...)", "").strip() == ""]
    if mute:
        print("\n--- 静音标记段 %d 个 ---" % len(mute))
        for a, b in mute:
            print("  %6.2f~%6.2f  %.1fs" % (a, b, b - a))
    return 0


if __name__ == "__main__":
    sys.exit(main())
