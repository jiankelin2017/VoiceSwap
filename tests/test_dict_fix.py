# -*- coding: utf-8 -*-
"""纠正词典 + 状态刷新：不碰 Resolve 的离线自测。

跑法：python -X utf8 04_测试/test_dict_fix.py
"""
import io
import json
import os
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
import textfix  # noqa: E402

FAIL = []


def ok(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        FAIL.append(msg)


class FakeMedia:
    """只实现 GetTranscription()，够 _needs_work 用。"""

    def __init__(self, doc):
        self.doc = doc

    def GetTranscription(self):
        return self.doc


def doc_of(text, start="00:00:00:00", end="00:00:02:00"):
    return {"language": "zh-CN", "segments": [
        {"start": start, "end": end, "text": text, "speaker": "Speaker 1",
         "words": [{"start": start, "end": end, "text": text}]}]}


def main():
    print("① 词典替换只动字，不动时间")
    d = tempfile.mkdtemp()
    dp = os.path.join(d, "dict.txt")
    io.open(dp, "w", encoding="utf-8").write(
        "# 注释\n某错字 = 某药材\n呃=\n某药=某药材X\n")
    rules = textfix.load(dp)
    ok(len(rules) == 3, "读到 3 条规则（实际 %d）" % len(rules))
    blocks = [(0.0, 2.0, "某错字的功效"), (2.0, 4.0, "呃，这个某药")]
    new, tally = textfix.apply_blocks(blocks, rules)
    ok([b[0] for b in new] == [0.0, 2.0] and [b[1] for b in new] == [2.0, 4.0],
       "时间轴原样：%s" % [(b[0], b[1]) for b in new])
    ok(new[0][2] == "某药材的功效", "某错字 → 某药材：%s" % new[0][2])
    ok(new[1][2] == "，这个某药材X", "删词 + 长词优先：%s" % new[1][2])

    print("② 词典改一次不重跑 ASR：签名变、基础签名不变")
    b1 = statefile.base_sig({"chars": 14, "strip_punct": True})
    d1 = textfix.sig(dp)
    time.sleep(1.1)
    io.open(dp, "a", encoding="utf-8").write("气聚在盛 = 气聚在肾\n")
    os.utime(dp, None)
    ok(statefile.base_sig({"chars": 14, "strip_punct": True}) == b1,
       "识别风格签名没变（缓存还能用）")
    ok(textfix.sig(dp) != d1, "词典签名变了（%s → %s）" % (d1, textfix.sig(dp)))
    ok(statefile.sig({"chars": 14, "strip_punct": True}) != b1,
       "状态签名带上了词典部分")
    ok(textfix.load(dp).apply("气聚在盛")[0] == "气聚在肾", "新规则立刻生效")

    print("③ 导回字幕刷新指纹后，守护认为「已替换」")
    mp4 = os.path.join(d, "22.mp4")
    io.open(mp4, "wb").write(b"0" * 1024)
    doc = doc_of("这个某药材呢在过去啊主要是救急")
    fp, n = statefile.fp(doc)
    cfg = statefile.load_cfg()
    statefile.save(mp4, fp, n, statefile.sig(cfg), job_seq=7)
    st = statefile.load(mp4)
    ok(st and st["fp"] == fp and st["segments"] == n, "状态写进去了：%s / %d 段" % (fp, n))
    ok(st["job_seq"] == 7, "job_seq 保留")

    import daemon
    daemon.log = lambda m: None   # 别把测试的判定写进真实 daemon.log
    need, why = daemon._needs_work(FakeMedia(doc), mp4, daemon._cfg_sig(cfg),
                                   job_seq=99)   # 序号故意对不上，逼它读转录
    ok(not need and why == "已替换", "守护判定：%s（%s）" % (need, why))

    print("④ 指纹对不上但结构没变 → 判为人工改字，采纳（1.2.4 起）")
    # ③ 那次判定顺手补了 struct；这里把 fp 改成旧的，模拟"状态没刷新"
    statefile.save(mp4, "deadbeefdeadbeef", n, statefile.sig(cfg), job_seq=5)
    need2, why2 = daemon._needs_work(FakeMedia(doc), mp4, daemon._cfg_sig(cfg),
                                     job_seq=99)
    ok(not need2 and "人工" in why2, "采纳现文字，不覆盖（%s）" % why2)
    ok((statefile.load(mp4) or {}).get("fp") == fp, "状态被顺手刷新成现文字的指纹")

    print("⑤ 词典为空时不做任何事")
    empty = os.path.join(d, "empty.txt")
    io.open(empty, "w", encoding="utf-8").write("# 只有注释\n")
    ok(not textfix.load(empty), "空词典是假值")
    same, t2 = textfix.apply_blocks(blocks, textfix.load(empty))
    ok(same is blocks and not t2, "原样返回同一个列表")

    print("⑥ 分组：默认组始终生效，领域组按 dict_groups 开关")
    gp = os.path.join(d, "grouped.txt")
    io.open(gp, "w", encoding="utf-8").write(
        "通用错误 = 通用正确\n"
        "[医药]\n"
        "生麦盐 = 参麦饮\n"
        "[政务]\n"
        "政府专办 = 政府专卖\n")
    allr = textfix.load(gp)
    ok(len(allr) == 3, "不选分组时三条都生效（实际 %d）" % len(allr))
    ok("医药" in allr.groups and "政务" in allr.groups,
       "分组被识别出来：%s" % allr.groups)
    med = textfix.load(gp, ["医药"])
    ok(len(med) == 2, "选医药时 默认+医药 两条（实际 %d）" % len(med))
    ok(med.apply("通用错误 生麦盐 政府专办")[0] == "通用正确 参麦饮 政府专办",
       "默认组仍然生效、未选分组不生效")
    ok(textfix.sig(gp) != textfix.sig(gp, ["医药"]),
       "切换分组会让词典签名变化（触发重做）")
    ok(statefile.sig({"chars": 14, "strip_punct": True, "dict_groups": ["医药"]})
       != statefile.sig({"chars": 14, "strip_punct": True, "dict_groups": []}),
       "状态指纹带上了分组选择")
    ok(len(textfix.load(gp, [])) == 3, "空列表 = 全部启用（向后兼容）")

    print("⑦ 脏配置 / 缺文件不能让守护崩（审查回归）")
    # 文件不存在：早退路径也要有 groups / enabled，否则 vsctl / CLI 会 AttributeError
    missing = textfix.load(os.path.join(d, "nope.txt"))
    ok(not missing, "缺文件时是空词典")
    ok(missing.groups == ["默认"], "缺文件时 groups 有默认值：%r" % (missing.groups,))
    ok(missing.enabled is None, "缺文件时 enabled 为 None")
    # 配置被手改坏：不能抛 TypeError（否则 statefile.sig → 守护主循环崩）
    bad_ok = True
    for bad in (123, {"a": 1}, object(), [None]):
        try:
            textfix.norm_groups(bad)
        except Exception as e:
            bad_ok = False
            print("      %r 抛了 %s" % (bad, type(e).__name__))
    ok(bad_ok, "norm_groups 容忍脏配置（数字/字典/对象/含 None 的列表）")
    ok(textfix.sig(gp, 123) != "", "sig 遇到脏配置也不抛")
    try:
        statefile.sig({"chars": 14, "strip_punct": True, "dict_groups": 123})
        ok(True, "状态指纹遇到脏 dict_groups 不抛")
    except Exception as e:
        ok(False, "状态指纹遇到脏 dict_groups 抛了：%s: %s" % (type(e).__name__, e))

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
