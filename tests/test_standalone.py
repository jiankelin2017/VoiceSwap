# -*- coding: utf-8 -*-
"""VoiceSwap 独立性自检：换一台干净机器，这份安装能不能自己跑起来。

用【目标安装目录里的运行时解释器】跑，不要用本机系统 Python：

    <base>\\runtime\\python.exe -X utf8 <base>\\tests\\test_standalone.py --base <base>
    <base>\\runtime\\python.exe -X utf8 tests\\test_standalone.py --audio a.mp3
    ... --skip-e2e      跳过识别链路（只查运行时与模型）
    ... --quiet         只打印结果表

它检查六件事：
    ① 解释器    —— 跑的是哪个 python，是否落在 <base>\\runtime 内
    ② 依赖      —— numpy / soundfile / torch / transformers 是否齐、版本是多少
    ③ GPU       —— 不是只看 is_available()，要跑真实 kernel（matmul + softmax）
    ④ 模型权重  —— asr_engine 解析出的 ASR / Aligner 目录是否齐全
    ⑤ 识别链路  —— 脱离 Resolve（--file --no-inject）跑一段音频，看 SRT 出不出
    ⑥ 路径卫生  —— 包内代码有没有夹带开发机的绝对路径

退出码：0 全部通过；1 有失败项。
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_BASE = os.path.dirname(HERE)


# ── 输出 ────────────────────────────────────────────────────────────────
ROWS = []


def rec(stage, name, ok, detail=""):
    ROWS.append((stage, name, ok, detail))
    if not QUIET:
        mark = "PASS" if ok else "FAIL"
        print("  [%s] %-28s %s" % (mark, name, detail), flush=True)
    return ok


QUIET = False

# ── 路径卫生：检查开发机专属痕迹 ──────────────────────────────────────
# 「D:\VoiceSwap」这种默认安装路径不算问题——安装器按实际目录做文本替换。
# 任何文件都不许出现的开发机专属痕迹
FORBIDDEN = [
    (r"[A-Za-z]:\\插件", "开发机源码目录 D:\\插件"),
    (r"C:\\Users\\[A-Za-z0-9_.-]+", "开发机用户目录"),
    (r"D:\\AsrSubs", "已删除的旧插件目录"),
    (r"D:\\VoiceSwap\\runtime\\Lib", "写死的 site-packages 路径"),
]


def _core_dir(base):
    """程序目录：优先 base\\core；开发布局下 c 是 junction（如 01_核心），以真实目标为准。"""
    core = os.path.join(base, "core")
    link = os.path.join(base, "c")
    if os.path.isdir(link):
        real = os.path.realpath(link)
        if os.path.isdir(real):
            return real
    return core


def _scripts_dir(base):
    scr = os.path.join(base, "scripts")
    link = os.path.join(base, "s")
    if os.path.isdir(link):
        real = os.path.realpath(link)
        if os.path.isdir(real):
            return real
    return scr


def check_interpreter(base):
    exe = os.path.abspath(sys.executable)
    want = os.path.join(os.path.abspath(base), "runtime")
    # 用 samefile 比较：路径里可能有 8.3 短名（ADMINI~1）或 junction，字符串比对会误判
    try:
        inside = os.path.samefile(os.path.dirname(exe), want)
    except OSError:
        inside = exe.lower().startswith(os.path.normcase(want).lower())
    rec("① 解释器", "可执行文件位置", inside,
        "%s%s" % (exe, "" if inside else "（期望在 %s 下）" % want))
    rec("① 解释器", "sys.prefix", True, sys.prefix)
    rec("① 解释器", "版本", sys.version_info[:2] == (3, 12),
        "%d.%d.%d" % sys.version_info[:3])
    return inside


def check_deps():
    mods = [("numpy", "numpy"), ("soundfile", "soundfile"),
            ("torch", "torch"), ("transformers", "transformers")]
    ok_all = True
    for name, mod in mods:
        try:
            m = __import__(mod)
            ver = getattr(m, "__version__", "?")
            ok_all &= rec("② 依赖", name, True, ver)
        except Exception as e:
            ok_all &= rec("② 依赖", name, False, "导入失败：%s" % e)
    return ok_all


def check_gpu():
    try:
        import torch
    except Exception as e:
        return rec("③ GPU", "导入 torch", False, str(e))
    if not torch.cuda.is_available():
        return rec("③ GPU", "cuda 可用", False, "is_available() 为假")
    rec("③ GPU", "cuda 可用", True, "")
    try:
        d = torch.device("cuda")
        a = torch.randn(512, 512, device=d)
        b = torch.randn(512, 512, device=d)
        s = (a @ b).sum().item()            # matmul：真实 kernel
        p = torch.nn.functional.softmax(a, dim=-1).sum().item()   # 另一个 kernel
        ok = abs(p - 512.0) < 1.0
        rec("③ GPU", "真实 kernel（matmul）", True, "sum=%.1f" % s)
        rec("③ GPU", "真实 kernel（softmax）", ok, "sum=%.4f（应≈512）" % p)
    except Exception as e:
        # 典型：no kernel image is available（torch 通道与显卡算力不匹配）
        rec("③ GPU", "真实 kernel", False, "%s: %s" % (type(e).__name__, e))
        return False
    name = torch.cuda.get_device_name(0)
    cc = torch.cuda.get_device_capability(0)
    rec("③ GPU", "设备", True, "%s（CC %d.%d）" % (name, cc[0], cc[1]))
    rec("③ GPU", "torch 构建", True,
        "%s / cuda %s" % (torch.__version__, torch.version.cuda))
    return True


def check_models(base):
    core = _core_dir(base)
    if not os.path.isdir(core):
        return rec("④ 模型", "core 目录", False, core)
    sys.path.insert(0, core)
    try:
        import asr_engine
    except Exception as e:
        return rec("④ 模型", "导入 asr_engine", False, str(e))
    asr, aligner = asr_engine.resolve_models()
    ok = True
    for label, p in (("ASR", asr), ("Aligner", aligner)):
        p = str(p)
        cfg = os.path.join(p, "config.json")
        has_cfg = os.path.isfile(cfg)
        weight = 0
        for fn in os.listdir(p) if os.path.isdir(p) else []:
            if fn.endswith((".safetensors", ".bin")):
                weight += os.path.getsize(os.path.join(p, fn))
        ok &= rec("④ 模型", "%s 目录" % label, has_cfg, p)
        ok &= rec("④ 模型", "%s 权重" % label, weight > 0,
                  "%.2f GB" % (weight / 1024 ** 3) if weight else "没找到权重文件")
    return ok


def check_e2e(base, audio, out_dir):
    exe = sys.executable
    script = os.path.join(_scripts_dir(base), "voiceswap.py")
    if not os.path.isfile(script):
        return rec("⑤ 识别链路", "入口脚本", False, script)
    if not audio or not os.path.isfile(audio):
        return rec("⑤ 识别链路", "测试音频", False,
                   "%s（用 --audio 指定一段带人声的音频）" % (audio or "未提供"))
    t0 = time.time()
    cmd = [exe, "-X", "utf8", script, "--file", audio,
           "--no-inject", "--out", out_dir]
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=1800, env=env)
    except subprocess.TimeoutExpired:
        return rec("⑤ 识别链路", "运行", False, "超时 1800 秒")
    dur = time.time() - t0
    tail = (r.stdout or "").strip().splitlines()[-3:]
    detail = " / ".join(tail) if tail else (r.stderr or "")[-200:]
    if r.returncode != 0:
        return rec("⑤ 识别链路", "运行", False,
                   "退出码 %d：%s" % (r.returncode, detail))
    srt = os.path.join(out_dir,
                       os.path.splitext(os.path.basename(audio))[0] + ".srt")
    ok = os.path.isfile(srt) and os.path.getsize(srt) > 0
    cues = 0
    if ok:
        with open(srt, "r", encoding="utf-8", errors="replace") as f:
            cues = f.read().count(" --> ")
    rec("⑤ 识别链路", "SRT 产出", ok and cues > 0,
        "%d 条字幕，%.1f 秒" % (cues, dur))
    if QUIET is False and ok:
        print("       SRT：%s" % srt)
    return ok


def check_hygiene(base):
    """扫运行时会读到的文件，找夹带的开发机绝对路径。

    跳过三类目录：
      · installer/ —— 它的本职就是替换安装路径；
      · tests/     —— 本脚本含有这些正则字面量，会自我命中；
      · backup*    —— 历史备份里的旧副本，不在运行路径上。
    「写死 D:\\VoiceSwap」不算失败：安装器会按实际目录文本替换，属设计约定，
    只统计条数供参考。
    """
    hits = 0
    hardcoded = 0
    skip_dirs = (".git", "runtime", "models", "logs", "state", "output",
                 "__pycache__", "dist", "build", "installer", "tests")
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs
                   if d not in skip_dirs and not d.lower().startswith("backup")]
        for fn in files:
            if not fn.endswith((".py", ".cmd", ".bat", ".lua", ".json")):
                continue
            p = os.path.join(root, fn)
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    txt = f.read()
            except OSError:
                continue
            for pat, why in FORBIDDEN:
                if re.search(pat, txt, re.I):
                    hits += 1
                    rec("⑥ 路径卫生", fn, False, why)
            if re.search(r"[A-Za-z]:\\\\VoiceSwap|D:\\\\VoiceSwap", txt):
                hardcoded += 1
    return rec("⑥ 路径卫生", "无开发机专属路径", hits == 0,
               ("发现 %d 处" % hits) if hits
               else "另有 %d 个文件含默认安装路径（安装器会替换）" % hardcoded)


def main():
    global QUIET
    ap = argparse.ArgumentParser(description="VoiceSwap 独立性自检")
    ap.add_argument("--base", default=DEFAULT_BASE,
                    help="安装目录（默认取本脚本的上一级）")
    ap.add_argument("--audio", help="端到端测试用的音频（带人声）")
    ap.add_argument("--out", help="SRT 输出目录（默认系统临时目录）")
    ap.add_argument("--skip-e2e", action="store_true", help="跳过识别链路")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    QUIET = a.quiet
    base = os.path.abspath(a.base)
    out_dir = a.out or os.path.join(tempfile.gettempdir(), "voiceswap-indep")

    print("VoiceSwap 独立性自检")
    print("  安装目录：%s" % base)
    print("  解释器  ：%s" % sys.executable)
    print("  时间    ：%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    print()

    check_interpreter(base)
    check_deps()
    check_gpu()
    check_models(base)
    if a.skip_e2e:
        rec("⑤ 识别链路", "跳过", True, "--skip-e2e")
    else:
        check_e2e(base, a.audio, out_dir)
    check_hygiene(base)

    fails = [r for r in ROWS if not r[2]]
    print()
    print("结果：%d 项检查，%d 项通过，%d 项失败"
          % (len(ROWS), len(ROWS) - len(fails), len(fails)))
    if fails:
        print("失败项：")
        for stage, name, _ok, detail in fails:
            print("  · %s / %s —— %s" % (stage, name, detail))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
