# -*- coding: utf-8 -*-
"""重计时（P1.5）纯逻辑自检：
    ① 源时间 → 剪完之后的时间线时间（跨片段、跨空隙、变速）
    ② 被剪断的字幕取最长的一段，其余丢弃
    ③ 完全落在删除区间的字幕丢弃
    ④ 输出严格升序、不重叠；SRT 时间戳正确
"""
import io
import os
import sys

def _core_dir(root):
    """核心目录：仓库布局是 core；开发布局下目录叫 01_核心（c 是 junction）。

    写死目录名的话，仓库里的测试在仓库布局下 import 不到模块。
    """
    for name in ("core", "01_核心", "01_core"):
        p = os.path.join(root, name)
        if os.path.isdir(p):
            return p
    link = os.path.join(root, "c")
    if os.path.isdir(link):
        return os.path.realpath(link)
    return os.path.join(root, "core")


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = _core_dir(ROOT)
sys.path.insert(0, CORE)

import retime  # noqa: E402


def main():
    fails = []
    fps = 30.0

    # 片段 A：rec 0~100 ↔ 源 0~100；空洞 100~200；片段 B：rec 200~400 ↔ 源 500~700
    clips = [
        {"rec0": 0, "rec1": 100, "src0": 0, "speed": 1.0},
        {"rec0": 200, "rec1": 400, "src0": 500, "speed": 1.0},
    ]
    cues = [
        (30, 60, "a"),     # 完整落在 A
        (90, 150, "b"),    # 尾部被剪掉，只剩 90~100
        (500, 540, "c"),   # 落在 B
        (700, 720, "d"),   # 完全在 B 之后 → 丢弃
        (95, 510, "e"),    # 被剪成两段：A 里 5 帧 / B 里 10 帧 → 取 B
    ]
    rec, src, st = retime.retime_cues(cues, clips, fps)

    if st["dropped"] != 1:
        fails.append("丢弃数：期望 1，实际 %d" % st["dropped"])
    if st["split"] != 1:
        fails.append("被剪断数：期望 1，实际 %d" % st["split"])
    if len(rec) != 4:
        fails.append("保留数：期望 4，实际 %d" % len(rec))
    if rec and rec[0][:2] != (30, 60):
        fails.append("首条应为 30~60，实际 %r" % (rec[0][:2],))
    if any(100 <= s < 200 for s, e, t in rec):
        fails.append("有字幕落进了空洞（100~200）")

    # 升序不重叠
    prev = -1
    for s, e, t in rec:
        if e <= s:
            fails.append("时长非正：%r" % ((s, e, t),))
        if s < prev:
            fails.append("重叠/倒退：%r" % ((s, e, t),))
        prev = max(prev, e)

    # 被剪断那条取的是 B（源 500~510）
    if src and (500, 510) not in [(a, b) for a, b, _ in src]:
        fails.append("被剪断的 e 应保留 B 段 500~510，实际 %r" % (src,))

    # 变速：0.5 倍速，rec 0~100 覆盖源 0~200
    clips2 = [{"rec0": 0, "rec1": 100, "src0": 0, "speed": 0.5}]
    rec2, _, _ = retime.retime_cues([(0, 50, "x")], clips2, fps)
    if not rec2 or rec2[0][:2] != (0, 100):
        fails.append("变速映射：期望 0~100，实际 %r" % (rec2[:1],))

    # SRT 时间戳
    if retime._ts(30, fps) != "00:00:01,000":
        fails.append("时间戳：%r" % (retime._ts(30, fps),))
    if retime._ts(45, fps) != "00:00:01,500":
        fails.append("时间戳半秒：%r" % (retime._ts(45, fps),))

    # 写文件
    tmp = os.path.join(ROOT, "_tmp_retime.srt")
    try:
        n = retime.write_srt(rec, tmp, fps)
        body = io.open(tmp, encoding="utf-8").read()
        if n != len(rec) or "-->" not in body:
            fails.append("write_srt 输出异常")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass

    # 转录 doc：源时间保留段 → 结构合规
    doc = retime.build_doc(src, fps)
    import transcription as TR
    issues = TR.validate(doc, fps)
    if issues:
        fails.append("转录结构问题：%r" % (issues[:3],))

    if fails:
        print("!!! 重计时 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 重计时：跨片段/跨空隙/变速/剪断取长/升序不重叠/时间戳/转录结构")
    return 0


if __name__ == "__main__":
    sys.exit(main())
