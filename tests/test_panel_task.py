# -*- coding: utf-8 -*-
"""面板三键 + 守护内联 AI 校正：不碰 Resolve 的离线自测。

跑法：python -X utf8 04_测试/test_panel_task.py

只测"决策"部分：挑哪份 srt、条数怎么数、结果怎么写、AI 校正什么时候该放弃。
真正写 Resolve 的那一段（SetTranscription）由真机验证覆盖，这里一律不碰。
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

import aifix  # noqa: E402
import taskrun  # noqa: E402

FAIL = []


def ok(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        FAIL.append(msg)


SRT = """1
00:00:00,000 --> 00:00:02,000
某错字的功效

2
00:00:02,000 --> 00:00:04,000
(...)

3
00:00:04,000 --> 00:00:06,000
示例文本
"""


def main():
    tmp = tempfile.mkdtemp()
    srt = os.path.join(tmp, "22.srt")
    io.open(srt, "w", encoding="utf-8").write(SRT)
    json.dump({"source": "22.mp4", "fps": 30, "segments": []},
              io.open(srt + ".speakers.json", "w", encoding="utf-8"))

    print("① 条数 / 素材名从文件里读，不靠猜")
    ok(taskrun._cues_of(srt) == 3, "数出 3 条（实际 %d）" % taskrun._cues_of(srt))
    ok(taskrun._media_of(srt) == "22.mp4", "伴生文件里的 source 优先")
    bare = os.path.join(tmp, "33.srt")
    io.open(bare, "w", encoding="utf-8").write(SRT)
    ok(taskrun._media_of(bare) == "33", "没有伴生文件时退回文件名")

    print("② 结果文件：原子写、能读回")
    taskrun._pub("preview", "将导回 22.srt · 3 条", srt=srt, media="22.mp4", cues=3)
    t = taskrun._read_task()
    ok(t.get("state") == "preview" and t.get("cues") == 3, "读回 state/cues")
    ok(isinstance(t.get("t"), int), "带时间戳（面板靠它判过期）")
    ok(not os.path.exists(taskrun.TASK_FILE + ".tmp"), "临时文件不残留")

    print("③ preview 过期就不能直接写（防止导错文件）")
    # 导回要先读 state\last_txt.json 里的清单。仓库里没有「上次导出的产物」，
    # 这里造一份临时的（测完还原），否则这条测的是「没有清单」而不是「过期」。
    _last_backup = None
    if os.path.exists(taskrun.LAST_TXT):
        _last_backup = io.open(taskrun.LAST_TXT, "rb").read()
    _txtf = os.path.join(tmp, "22.txt")
    # 清单行数要和字幕条数一致（3 条），否则导回先报「条数对不上」
    io.open(_txtf, "w", encoding="utf-8").write("某错字的功效\n（…）\n示例文本\n")
    _sd = os.path.dirname(taskrun.LAST_TXT)
    if not os.path.isdir(_sd):
        os.makedirs(_sd)
    with io.open(taskrun.LAST_TXT, "w", encoding="utf-8") as _f:
        json.dump({"txt": _txtf, "srt": srt, "media": "22.mp4", "cues": 3}, _f)
    old = taskrun._read_task()
    old["t"] = int(time.time()) - 3600
    taskrun._dump(old)
    # do_apply 发现过期 → 重新 preview → 报"再点一次"，绝不写 Resolve
    rc = taskrun.do_apply()
    t2 = taskrun._read_task()
    ok(rc == 1, "过期时返回失败（实际 %d）" % rc)
    ok(t2.get("state") == "error" and "再点一次" in (t2.get("msg") or ""),
       "提示先确认再导回：%s" % t2.get("msg"))

    print("④ 未知任务不能静默成功")
    rc = taskrun.main(["taskrun.py", "nonsense"])
    ok(rc == 2 and "未知任务" in (taskrun._read_task().get("msg") or ""),
       "未知命令返回 2 并写原因")

    print("⑤ AI 校正：该放弃的时候一定放弃")
    blocks = [(0.0, 2.0, "某错字补气"), (2.0, 4.0, "(...)"), (4.0, 6.0, "示例文本")]
    real = aifix.load_cfg
    aifix.load_cfg = lambda: {"api_key": "", "base_url": "http://x/v1", "model": "m"}
    out, rep = aifix.fix_blocks(blocks, {})
    ok(out == blocks and "没配 api_key" in rep, "没 key → 原样返回：%s" % rep)

    cfg = {"api_key": "sk-x", "base_url": "http://x/v1", "model": "m", "timeout": 1,
           "max_ratio": 0.5, "max_fail_ratio": 0.3, "chunk_chars": 900,
           "chunk_cues": 40, "add_punct": False}
    aifix.load_cfg = lambda: dict(cfg)

    def boom(c, u):
        raise RuntimeError("网络断了")
    real_post = aifix._post
    aifix._post = boom
    out, rep = aifix.fix_blocks(blocks, {})
    ok(out == blocks and "请求失败" in rep, "请求失败 → 原样返回：%s" % rep)

    def longone(c, u):
        return json.dumps({l.split("|", 1)[0]: "一段被彻底重写过的很长很长的句子内容"
                           for l in u.splitlines()}, ensure_ascii=False)
    aifix._post = longone
    out, rep = aifix.fix_blocks(blocks, {})
    ok(out == blocks and "没过闸" in rep, "整体过闸失败 → 原样返回：%s" % rep)

    def good(c, u):
        got = {}
        for line in u.splitlines():
            i, t = line.split("|", 1)
            got[i] = t.replace("某错字", "某药材")
        return json.dumps(got, ensure_ascii=False)
    aifix._post = good
    out, rep = aifix.fix_blocks(blocks, {"strip_punct": True})
    ok([t for _s, _e, t in out] == ["某药材补气", "(...)", "示例文本"],
       "只改该改的那条：%s" % [t for _s, _e, t in out])
    ok([(s, e) for s, e, _t in out] == [(s, e) for s, e, _t in blocks],
       "时间轴一点没动")
    ok("改 1 处" in rep, "报告条数：%s" % rep)

    print("⑥ 静音标记与占位段不送模型")
    ok(aifix._skip_ai("(...)"), "官方静音标记跳过")
    ok(aifix._skip_ai("（识别中…）"), "面板占位跳过")
    ok(not aifix._skip_ai("(这是台词)"), "带括号的真台词不跳过")

    print("⑦ 守护侧接线：开关与让路信号都在")
    import daemon
    keys = dict((k, f) for f, k, _n, _d in daemon._UI_FLAGS)
    ok("ai_fix" in keys, "面板开关映射到 ai_fix")
    ok(os.path.basename(keys["ai_fix"]) == "ai_fix.set", "标记文件名 ai_fix.set")
    ok(os.path.basename(daemon.PAUSE_FILE) == "pause", "让路信号叫 pause")
    ok(daemon.PAUSE_FILE not in daemon._SIGNALS,
       "pause 不在唤醒信号里（否则守护会空转）")
    daemon.log = lambda m: None
    aifix.load_cfg = lambda: {"api_key": "", "base_url": "", "model": ""}
    out, rep = daemon._ai_fix(blocks, {"ai_fix": True})
    ok(out == blocks and "跳过" in rep, "守护里没 key 也不炸：%s" % rep)
    aifix.load_cfg = real
    aifix._post = real_post

    print()
    # 这个测试会往真实 state\task.json 里写：跑完清掉，否则面板一开就显示
    # 一句"未知任务"的错误，看着像出事了
    try:
        os.remove(taskrun.TASK_FILE)
    except OSError:
        pass
    # 还原刚才造的那份导出清单
    try:
        if _last_backup is not None:
            io.open(taskrun.LAST_TXT, "wb").write(_last_backup)
        else:
            os.remove(taskrun.LAST_TXT)
    except OSError:
        pass
    if FAIL:
        print("失败 %d 项：" % len(FAIL))
        for f in FAIL:
            print("  - " + f)
        return 1
    print("全部通过 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
