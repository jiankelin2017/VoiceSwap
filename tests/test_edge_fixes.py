# -*- coding: utf-8 -*-
"""这一轮补的边界回归。

上一轮修完 20 个缺陷后，顾问又挑出几条"改完没钉住"的地方，这里逐条钉死：

  ① 清单扫描不能因缺号漏文件（a.txt + a(2).txt，缺 a(1).txt）
  ② 多份改过的清单：取最近改动的那份，并把跳过的列出来
  ③ import_srt 抛的 ValueError 到了命令行不能变成一屏 traceback
  ④ 模型指纹：同一状态只解析一次权重头；失败结果不许被缓存
  ⑤ NaN/inf 时间码在源头就被拦下，不许流到 SRT
  ⑥ 面板写的 ai_cfg.set 必须能被 taskrun 读走并合并进配置

跑法：py -3 tests/test_edge_fixes.py
"""
import io
import json
import os
import shutil
import sys
import tempfile
import time
from contextlib import redirect_stdout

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

import aifix            # noqa: E402
import asr_engine       # noqa: E402
import srt_roundtrip as SR   # noqa: E402
import taskrun          # noqa: E402


def _touch(path, mtime):
    os.utime(path, (mtime, mtime))


def _write(path, text):
    with io.open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


# ── ① 清单扫描：缺号不漏，用过的清单不误认 ─────────────────────────────
def t_existing_lists(tmp, fails):
    d = os.path.join(tmp, "lists")
    os.makedirs(d, exist_ok=True)
    keep = os.path.join(d, "a.txt")
    gap = os.path.join(d, "a(2).txt")          # 故意没有 a(1).txt
    used = os.path.join(d, "_a.已用1234.txt")   # 用过的清单，不该被认出来
    other = os.path.join(d, "b.txt")           # 别的素材
    _write(keep, "1|甲\n")
    _write(gap, "1|乙\n")
    _write(used, "1|丙\n")
    _write(other, "1|丁\n")
    _touch(keep, 1000)
    _touch(gap, 2000)
    _touch(used, 3000)

    old = aifix._list_dir
    aifix._list_dir = lambda name: ("a", d)
    try:
        got = [os.path.basename(p) for p in aifix._existing_lists("a")]
    finally:
        aifix._list_dir = old

    if "a(2).txt" not in got:
        fails.append("缺号时 a(2).txt 被漏掉了（回填这一步会永远走不到）：%r" % got)
    if "a.txt" not in got:
        fails.append("a.txt 没被认出来：%r" % got)
    if "b.txt" in got:
        fails.append("别的素材的清单被认进来了：%r" % got)
    if "_a.已用1234.txt" in got:
        fails.append("用过的清单被当成待回填的清单了：%r" % got)


# ── ② 多份改过的清单：取最近改动的，其余要列出来 ───────────────────────
def t_pick_edited(tmp, fails):
    d = os.path.join(tmp, "pick")
    os.makedirs(d, exist_ok=True)
    old_p = os.path.join(d, "a.txt")        # 改过，但改得早
    new_p = os.path.join(d, "a(1).txt")     # 改过，改得晚 → 该用这份
    same_p = os.path.join(d, "a(2).txt")    # 没改过
    _write(old_p, "1|旧的改法\n")
    _write(new_p, "1|新的改法\n")
    _write(same_p, "1|原样\n")
    _touch(old_p, 1000)
    _touch(new_p, 3000)
    _touch(same_p, 2000)

    old_dir = aifix._list_dir
    aifix._list_dir = lambda name: ("a", d)
    try:
        txt, others = aifix._pick_edited("a", "1|原样\n")
    finally:
        aifix._list_dir = old_dir

    if os.path.basename(txt) != "a(1).txt":
        fails.append("没有取最近改动的那份清单，而是 %r" % (txt and os.path.basename(txt),))
    if [os.path.basename(p) for p in others] != ["a.txt"]:
        fails.append("跳过的改过清单没有如实列出：%r"
                     % [os.path.basename(p) for p in others])


# ── ③ 命令行：ValueError 要变成人话，不能是 traceback ─────────────────
def t_cli_valueerror(tmp, fails):
    srt = os.path.join(tmp, "cli.srt")
    _write(srt, "1\n00:00:01,000 --> 00:00:02,000\n甲\n")

    def boom(*a, **kw):
        raise ValueError("SRT 的时间码和伴生文件对不上（第 1 条），已拒绝写回。")

    old = SR.import_srt
    old_argv = sys.argv
    SR.import_srt = boom
    sys.argv = ["srt_roundtrip.py", "import", "--srt", srt]
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            rc = SR.main()
    except Exception as e:
        fails.append("命令行直接抛异常了：%s: %s" % (type(e).__name__, e))
        rc = None
    finally:
        SR.import_srt = old
        sys.argv = old_argv

    if rc != 1:
        fails.append("命令行没有以返回码 1 收场，而是 %r" % (rc,))
    if "导回失败" not in buf.getvalue():
        fails.append("命令行没有给出可读的失败提示：%r" % buf.getvalue()[-200:])


# ── ④ 模型指纹：记忆化 + 失败不缓存 ──────────────────────────────────
def t_model_sig(tmp, fails):
    d = os.path.join(tmp, "model")
    os.makedirs(d, exist_ok=True)
    _write(os.path.join(d, "config.json"), '{"text_config":{}}')
    w = os.path.join(d, "model.safetensors")
    with open(w, "wb") as f:
        f.write(b"\x00" * 16)
    _touch(os.path.join(d, "config.json"), 1000)
    _touch(w, 1000)

    calls = {"n": 0, "fail": False}
    old = asr_engine._safetensors_header

    def counting(path):
        calls["n"] += 1
        if calls["fail"]:
            raise OSError("文件被占用")
        return {"model.layers.0.weight": 1}

    asr_engine._safetensors_header = counting
    try:
        s1 = asr_engine._model_sig(d)
        n1 = calls["n"]
        s2 = asr_engine._model_sig(d)
        n2 = calls["n"]
        if n2 != n1:
            fails.append("模型没动却重复解析了权重头：%d → %d" % (n1, n2))
        if s1 != s2:
            fails.append("同一模型两次算出不同指纹：%s / %s" % (s1, s2))

        # 权重变了 → 必须重算
        _touch(w, 5000)
        s3 = asr_engine._model_sig(d)
        if calls["n"] == n2:
            fails.append("权重变了却没重算指纹")
        if s3 == s1:
            fails.append("权重变了指纹却没变")

        # 读头失败不许被缓存：换个新状态（新的 mtime），先失败再重试。
        # 失败时返回的指纹不能留在缓存里 —— 否则一次偶发的"文件被占用"
        # 会把整个进程生命周期的分段缓存签名都带偏。
        calls["fail"] = True
        _touch(w, 7000)
        before = calls["n"]
        s_fail = asr_engine._model_sig(d)
        after1 = calls["n"]
        if after1 != before + 1:
            fails.append("状态变了却没有重新读权重头")
        calls["fail"] = False
        s_ok = asr_engine._model_sig(d)
        after2 = calls["n"]
        if after2 != after1 + 1:
            fails.append("读权重头失败的结果被缓存了（一次偶发失败会固化整个进程）")
        if s_ok == s_fail:
            fails.append("读头失败后重试仍然拿到失败结果")
    finally:
        asr_engine._safetensors_header = old


# ── ⑤ NaN / inf 时间码：源头拦住 ─────────────────────────────────────
def t_nan_guard(tmp, fails):
    nan = float("nan")
    inf = float("inf")
    try:
        asr_engine.distribute_timing(["测试"], nan, 1.0)
        fails.append("distribute_timing 放过了 NaN 片段时间")
    except ValueError:
        pass
    try:
        asr_engine.distribute_timing(["测试"], 0.0, inf)
        fails.append("distribute_timing 放过了 inf 片段时间")
    except ValueError:
        pass
    try:
        asr_engine.assign_times_by_words(["测试"], [("测", nan, 1.0)], 0.0)
        fails.append("assign_times_by_words 放过了 NaN 词时间戳")
    except ValueError:
        pass

    out = os.path.join(tmp, "nan.srt")
    try:
        asr_engine.write_srt([(0.0, 1.0, "甲"), (nan, 2.0, "乙")], out)
        fails.append("write_srt 放过了 NaN 时间码")
    except ValueError as e:
        if "第 2 条" not in str(e):
            fails.append("write_srt 的报错没有点名是哪一条：%s" % e)
    if os.path.exists(out):
        fails.append("write_srt 出错后留下了半截 SRT")
        os.remove(out)


# ── ⑥ 面板 → taskrun 的 ai_cfg.set 契约 ─────────────────────────────
def t_aicfg_contract(tmp, fails):
    d = os.path.join(tmp, "cfg")
    os.makedirs(d, exist_ok=True)
    ai_set = os.path.join(d, "ai_cfg.set")
    ai_cfg = os.path.join(d, "AI校正.json")
    task_file = os.path.join(d, "task.json")
    log_file = os.path.join(d, "daemon.log")

    # 面板 Lua 里 jesc() 的转义规则：先转义反斜杠和引号，再处理 \t \n
    def jesc(s):
        s = s.replace("\r\n", "\n").replace("\r", "\n")
        s = s.replace("\\", "\\\\").replace('"', '\\"')
        s = s.replace("\t", "\\t").replace("\n", "\\n")
        return s

    url = "https://api.example.com/v1"
    model = "deepseek-chat"
    key = 'sk-abc"def\\ghi'
    custom = "第一行\n第二行\t带制表符"
    payload = ('{"base_url":"' + jesc(url) + '","model":"' + jesc(model)
               + '","api_key":"' + jesc(key)
               + '","custom_prompt":"' + jesc(custom) + '"}')
    _write(ai_set, payload)

    # 注释键要原样保留
    _write(ai_cfg, json.dumps({"_说明": "注释键", "model": "旧模型"},
                               ensure_ascii=False))

    old = (taskrun.AI_SET, taskrun.AI_CFG, taskrun.TASK_FILE,
           taskrun.LOG_FILE, taskrun.STATE_DIR)
    taskrun.AI_SET = ai_set
    taskrun.AI_CFG = ai_cfg
    taskrun.TASK_FILE = task_file
    taskrun.LOG_FILE = log_file
    taskrun.STATE_DIR = d
    try:
        rc = taskrun.do_aicfg()
    finally:
        (taskrun.AI_SET, taskrun.AI_CFG, taskrun.TASK_FILE,
         taskrun.LOG_FILE, taskrun.STATE_DIR) = old

    if rc != 0:
        fails.append("do_aicfg 没成功（面板保存接口设置会失败）：%r" % rc)
    if os.path.exists(ai_set):
        fails.append("ai_cfg.set 用完没删掉（下次会重复保存一次）")
    try:
        got = json.load(io.open(ai_cfg, encoding="utf-8-sig"))
    except Exception as e:
        fails.append("合并后的 AI校正.json 读不出来：%s" % e)
        return
    if got.get("base_url") != url:
        fails.append("base_url 没合并进去：%r" % got.get("base_url"))
    if got.get("model") != model:
        fails.append("model 没合并进去：%r" % got.get("model"))
    if got.get("api_key") != key:
        fails.append("api_key 没合并进去（含转义字符的 Key 会丢）：%r"
                     % got.get("api_key"))
    if got.get("custom_prompt") != custom:
        fails.append("custom_prompt 没合并进去：%r" % got.get("custom_prompt"))
    if got.get("_说明") != "注释键":
        fails.append("注释键 _说明 被覆盖了：%r" % got.get("_说明"))

    # 面板和 taskrun 用的键名必须对得上
    lua = io.open(os.path.join(ROOT, "ui", "VoiceSwap.lua"),
                  encoding="utf-8").read()
    tr = io.open(os.path.join(CORE, "taskrun.py"), encoding="utf-8").read()
    for k in ("base_url", "model", "api_key", "custom_prompt"):
        if '"%s"' % k not in lua:
            fails.append("面板没有写 %s 这个键" % k)
        if 'new.get("%s")' % k not in tr:
            fails.append("taskrun 没有读 %s 这个键" % k)


def main():
    fails = []
    tmp = tempfile.mkdtemp(prefix="vs-edge-")
    try:
        t_existing_lists(tmp, fails)
        t_pick_edited(tmp, fails)
        t_cli_valueerror(tmp, fails)
        t_model_sig(tmp, fails)
        t_nan_guard(tmp, fails)
        t_aicfg_contract(tmp, fails)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if fails:
        print("!!! 边界回归 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 边界回归：清单扫描 / 双清单选择 / CLI 异常 / 模型指纹 / NaN 防线 / ai_cfg 契约")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)
