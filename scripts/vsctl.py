# -*- coding: utf-8 -*-
"""VoiceSwap 守护进程控制（无界面）：start / stop / status / restart。

面板去掉之后，守护进程只靠开机自启 + 这里控制。
    python vsctl.py start     启动（后台无窗口）
    python vsctl.py stop      停止（写 STOP 文件，识别中则等当前素材结束）
    python vsctl.py status    看状态与最近日志
    python vsctl.py restart   停 → 等它退出 → 启
"""
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 程序目录：标准安装是 <根>\core，开发布局是 c 这个 junction（多半指向 01_核心）
# 原先写死 ROOT\c\daemon.py，标准安装布局下没有 c，start 会直接失败。
CORE = next((os.path.realpath(os.path.join(ROOT, n)) for n in ("core", "c")
             if os.path.isdir(os.path.join(ROOT, n))),
            os.path.join(ROOT, "core"))
STOP = os.path.join(ROOT, "STOP")
STATE = os.path.join(ROOT, "state")
PID = os.path.join(STATE, "daemon.pid")
STATUS = os.path.join(STATE, "status.lua")
LOG = os.path.join(ROOT, "logs", "daemon.log")
DAEMON = os.path.join(CORE, "daemon.py")


def _no_window():
    si, flags = None, 0
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        flags = 0x08000000
    return si, flags


def find_pythonw():
    cands = [os.path.join(ROOT, "runtime", "Scripts", "pythonw.exe"),
             os.path.join(ROOT, "runtime", "pythonw.exe")]
    env = os.environ.get("VOICESWAP_PYTHON")
    if env:
        cands.append(env)
    for p in cands:
        if os.path.isfile(p):
            return p
    return None


def running_pid():
    """守护进程是否在跑；返回 PID 或 0。"""
    try:
        with open(PID, "r", encoding="utf-8") as f:
            pid = int((f.read() or "0").strip() or 0)
    except (OSError, ValueError):
        return 0
    if pid <= 0:
        return 0
    si, flags = _no_window()
    try:
        r = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                           capture_output=True, timeout=15,
                           startupinfo=si, creationflags=flags)
        out = (r.stdout or b"").decode("utf-8", "replace").lower()
    except Exception:
        return pid          # 查不了就别下结论
    return pid if "python" in out else 0


def cmd_start():
    if os.path.exists(STOP):
        os.remove(STOP)
    pid = running_pid()
    if pid:
        print("守护已在运行（PID %d）" % pid)
        return 0
    py = find_pythonw()
    if not py:
        print("找不到运行时：%s\\runtime\\pythonw.exe（或设 VOICESWAP_PYTHON）" % ROOT)
        return 1
    si, flags = _no_window()
    subprocess.Popen([py, "-X", "utf8", DAEMON], cwd=ROOT,
                     startupinfo=si, creationflags=flags)
    for _ in range(20):
        time.sleep(0.5)
        pid = running_pid()
        if pid:
            break
    print("已启动守护（PID %s）" % (pid or "?"))
    return 0


def cmd_stop():
    # ★ 守护没在跑时别假装"已请求停止"：写 STOP 文件没人消费，
    #   还会把下一次启动挡一次（面板/用户都会以为是"点了没反应"）。
    if not running_pid():
        print("守护未在运行，无需停止（未写 STOP 文件）")
        return 0
    with open(STOP, "w", encoding="utf-8") as f:
        f.write("stop\n")
    print("已写 STOP 文件：守护会在下一轮退出（识别中则等当前素材结束）")
    return 0


def cmd_status():
    pid = running_pid()
    print("守护：%s" % (("运行中 PID %d" % pid) if pid else "未运行"))
    if os.path.exists(STOP):
        print("STOP 文件：存在（守护不会启动，先删掉它或用 start）")
    try:
        with open(STATUS, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    print("  " + line)
    except OSError:
        print("  （没有状态文件）")
    try:
        with open(LOG, "r", encoding="utf-8", errors="replace") as f:
            tail = f.readlines()[-12:]
        print("最近日志：")
        for ln in tail:
            print("  " + ln.rstrip())
    except OSError:
        pass
    return 0


def cmd_restart():
    cmd_stop()
    for _ in range(60):
        time.sleep(1.0)
        if not running_pid():
            break
    return cmd_start()


def cmd_dictgroups():
    """查看 / 切换纠正词典的启用分组。

        python vsctl.py dictgroups            列出分组与开关状态
        python vsctl.py dictgroups 医药,政务     只启用「默认 + 医药 + 政务」
        python vsctl.py dictgroups all        全部启用（写空列表）
    """
    import io
    import json

    sys.path.insert(0, CORE)
    try:
        import textfix
    except Exception as e:
        print("读不到 textfix：%s: %s" % (type(e).__name__, e))
        return 1

    cfg_path = os.path.join(ROOT, "config.json")
    try:
        with io.open(cfg_path, "r", encoding="utf-8-sig") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        print("读不到配置 %s：%s" % (cfg_path, e))
        return 1

    arg = sys.argv[2].strip() if len(sys.argv) > 2 else ""
    if arg:
        picked = [] if arg.lower() in ("all", "全部", "*") else \
            [g.strip() for g in arg.replace("，", ",").split(",") if g.strip()]
        cfg["dict_groups"] = picked
        # 原子写：先写临时文件再 replace，避免写到一半崩掉留下坏 config.json
        tmp = cfg_path + ".tmp"
        with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
        os.replace(tmp, cfg_path)
        print("已设为：%s" % ("全部启用" if not picked else "默认 + " + "、".join(picked)))

    cur = cfg.get("dict_groups") or []
    rules = textfix.load(groups=cur)
    base = textfix.load(groups=None)
    print("词典：%s" % rules.path)
    for g in base.groups:
        on = (rules.enabled is None) or (g in rules.enabled)
        print("  [%s] %s" % (g, "启用" if on else "关闭"))
    print("生效规则 %d 条（切换后守护下一轮会按新分组重写已有素材）" % len(rules))
    return 0


def main():
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").strip().lower()
    return {"start": cmd_start, "stop": cmd_stop, "status": cmd_status,
            "restart": cmd_restart, "dictgroups": cmd_dictgroups}.get(cmd, cmd_status)()


if __name__ == "__main__":
    sys.exit(main())
