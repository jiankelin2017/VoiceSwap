# -*- coding: utf-8 -*-
"""守护「尊重人工修改」判定：不碰 Resolve 的离线自测。

规则：指纹变了，但结构（段数 + 每段起止 + speaker）和上次写的一模一样
      → 只是文字被改过，采纳、不重做；
      结构也变了 → 官方重新转录，照常重做。

跑法：python -X utf8 04_测试/test_respect_manual.py
"""
import io
import os
import shutil
import sys
import tempfile
import time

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


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CORE = _core_dir(ROOT)
sys.path.insert(0, CORE)

import statefile  # noqa: E402
import daemon  # noqa: E402
daemon.log = lambda m: None   # 别把测试的判定写进真实 daemon.log

FAIL = []


def ok(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        FAIL.append(msg)


class FakeMedia:
    def __init__(self, doc):
        self.doc = doc

    def GetTranscription(self):
        return self.doc


def seg(txt, start, end, speaker="Speaker 1", wt=None):
    """wt=词级时间列表；不给就按整段铺一个词。"""
    words = wt or [{"start": start, "end": end, "text": txt}]
    return {"start": start, "end": end, "text": txt, "speaker": speaker,
            "words": words}


def doc(*segs):
    return {"language": "zh-CN", "segments": list(segs)}


def main():
    tmp = tempfile.mkdtemp(prefix="vs_respect_")
    old_dir = statefile.STATE_DIR
    statefile.STATE_DIR = os.path.join(tmp, "state")   # 别写到真实 state 里
    try:
        mp4 = os.path.join(tmp, "22.mp4")
        io.open(mp4, "wb").write(b"0" * 2048)
        cfg = statefile.load_cfg()
        sig = daemon._cfg_sig(cfg)

        # 我们写完的样子：两段，各一个字幕块
        wrote = doc(seg("这个示例甲呢在过去", "00:00:01:00", "00:00:03:00"),
                    seg("主要是备份", "00:00:03:00", "00:00:05:00", "Speaker 2"))
        fp0, n0 = statefile.fp(wrote)
        statefile.save(mp4, fp0, n0, sig, job_seq=5, struct_value=statefile.struct(wrote))
        st = statefile.load(mp4)
        ok(st.get("struct") == statefile.struct(wrote), "状态里记下了结构指纹")

        print("① 用户在 Resolve 里改字（段边界/speaker 没动，词时间被 Resolve 重算）")
        edited = doc(seg("这个示例呢在过去", "00:00:01:00", "00:00:03:00",
                         wt=[{"start": "00:00:01:00", "end": "00:00:02:00",
                              "text": "这个示例"},
                             {"start": "00:00:02:00", "end": "00:00:03:00",
                              "text": "呢在过去"}]),
                     seg("主要是备份", "00:00:03:00", "00:00:05:00", "Speaker 2"))
        need, why = daemon._needs_work(FakeMedia(edited), mp4, sig, job_seq=99)
        ok(not need, "不重做（%s）" % why)
        ok("人工" in why, "理由说得清：%s" % why)
        st2 = statefile.load(mp4)
        fp1, _ = statefile.fp(edited)
        ok(st2.get("fp") == fp1, "状态被刷新成新文字（%s）" % st2.get("fp"))

        print("② 刷新后再查一次：直接认「已替换」（fresh_secs=0 逼它真读）")
        need, why = daemon._needs_work(FakeMedia(edited), mp4, sig, job_seq=99,
                                       fresh_secs=0)
        ok(not need and why == "已替换", "判定：%s（%s）" % (need, why))

        print("③ 官方重新转录了：段边界变了 → 必须重做")
        retrans = doc(seg("这个示例甲呢在过去主要是备份", "00:00:00:12", "00:00:05:00"),
                      seg("(…)", "00:00:05:00", "00:00:06:00"))
        need, why = daemon._needs_work(FakeMedia(retrans), mp4, sig, job_seq=99,
                                       fresh_secs=0)
        ok(need, "要重做（%s）" % why)

        print("④ 段数被官方改了（合并/拆分）→ 也要重做")
        merged = doc(seg("这个示例甲呢在过去主要是备份", "00:00:01:00", "00:00:05:00"))
        need, why = daemon._needs_work(FakeMedia(merged), mp4, sig, job_seq=99,
                                       fresh_secs=0)
        ok(need, "要重做（%s）" % why)

        print("⑤ 词典/设置改了 → 结构没变也重做（人工改的那份会被覆盖，符合预期）")
        need, why = daemon._needs_work(FakeMedia(edited), mp4, sig + "X", job_seq=99,
                                       fresh_secs=0)
        ok(need and "设置" in why, "重做（%s）" % why)

        print("⑥ 老状态文件没有 struct → 退回老逻辑，重做（不会误判成人工改）")
        statefile.save(mp4, "deadbeefdeadbeef", n0, sig, job_seq=5)
        # 手工抹掉 struct，模拟升级前写下的状态
        stp = statefile.state_path(mp4)
        import json
        d = json.load(io.open(stp, encoding="utf-8"))
        d.pop("struct", None)
        io.open(stp, "w", encoding="utf-8").write(json.dumps(d, ensure_ascii=False))
        need, why = daemon._needs_work(FakeMedia(edited), mp4, sig, job_seq=99,
                                       fresh_secs=0)
        ok(need, "重做（%s）" % why)

        print("⑦ 结构指纹只看结构：文字全换、结构不变 → 指纹不变")
        a = statefile.struct(doc(seg("原文", "00:00:01:00", "00:00:03:00")))
        b = statefile.struct(doc(seg("改过的文字", "00:00:01:00", "00:00:03:00")))
        c = statefile.struct(doc(seg("原文", "00:00:01:00", "00:00:04:00")))
        ok(a == b, "只改字 → 结构指纹相同")
        ok(a != c, "改段尾时间 → 结构指纹不同")
    finally:
        statefile.STATE_DIR = old_dir
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAIL:
        print("失败 %d 项：" % len(FAIL))
        for f in FAIL:
            print("  - " + f)
        return 1
    print("全部通过 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
