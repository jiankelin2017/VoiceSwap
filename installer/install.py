# -*- coding: utf-8 -*-
"""VoiceSwap 安装器（控制台版）

安装器本体很小（只带脚本），
**运行环境与模型在安装时按需下载**，不塞进安装包。

用法：
    python install_voiceswap.py                 # 装到 D:\\VoiceSwap，模型缺失才下
    python install_voiceswap.py --base E:\\VoiceSwap
    python install_voiceswap.py --skip-models   # 只铺程序，不下模型
    python install_voiceswap.py --no-menu --no-autostart

它做四件事：
    1. 把程序文件铺到安装目录（core / scripts / VoiceSwap.lua / run.cmd）
    2. 写 paths.json（模型、运行时、输出目录）
    3. 下载两个模型（Qwen3-ASR-0.6B-hf + Qwen3-ForcedAligner-0.6B-hf）
    4. 装 Resolve 菜单 + 开机自启（可选）

模型下载源按顺序尝试：ModelScope → hf-mirror → HuggingFace 官方。
支持断点续传：中断后重跑会接着下。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PAYLOAD = os.path.join(HERE, "payload")

ASR_REPO = "Qwen/Qwen3-ASR-0.6B-hf"
ALIGNER_REPO = "Qwen/Qwen3-ForcedAligner-0.6B-hf"
SMALL_FILES = [
    "config.json", "generation_config.json", "tokenizer.json",
    "tokenizer_config.json", "preprocessor_config.json", "processor_config.json",
    "chat_template.json", "chat_template.jinja", "vocab.json", "merges.txt",
    "special_tokens_map.json", "added_tokens.json", "preprocessor_config.json",
]
WEIGHT = "model.safetensors"
UA = {"User-Agent": "Mozilla/5.0 VoiceSwapInstaller"}

MIRRORS = [
    ("ModelScope", "https://www.modelscope.cn/models/%s/resolve/master/"),
    ("hf-mirror", "https://hf-mirror.com/%s/resolve/main/"),
    ("HuggingFace", "https://huggingface.co/%s/resolve/main/"),
]

RESOLVE_UTIL = os.path.join(
    os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
    r"Blackmagic Design\DaVinci Resolve\Fusion\Scripts\Utility\VoiceSwap")


def log(msg=""):
    print(msg, flush=True)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0


def _is_reparse(path):
    """junction 不是 symlink：要看 FILE_ATTRIBUTE_REPARSE_POINT。
    ★ 用 lstat：目标已被删掉的"悬空 junction"也能识别。"""
    try:
        return bool(os.lstat(path).st_file_attributes & 0x400)
    except (OSError, AttributeError):
        return False


def is_junction(path):
    try:
        return os.path.isdir(path) and _is_reparse(path)
    except OSError:
        return False


def download(url, dst, timeout=30, tries=3):
    """带断点续传的下载。返回 True/False。"""
    for attempt in range(1, tries + 1):
        pos = os.path.getsize(dst) if os.path.exists(dst) else 0
        headers = dict(UA)
        if pos:
            headers["Range"] = "bytes=%d-" % pos
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                total = int(r.headers.get("Content-Length") or 0)
                mode = "ab" if (pos and getattr(r, "status", 200) == 206) else "wb"
                if mode == "wb":
                    pos = 0
                got = pos
                with open(dst, mode) as f:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        if total:
                            pct = got * 100 // (pos + total)
                            print("\r    %s  %d%%" % (os.path.basename(dst), pct),
                                  end="", flush=True)
                print()
                return True
        except urllib.error.HTTPError as e:
            if e.code == 416 and pos:
                return True      # 已经下完了
            if e.code == 404:
                return False
            if attempt == tries:
                return False
            time.sleep(1.5 * attempt)
        except (urllib.error.URLError, OSError) as e:
            if attempt == tries:
                log("    下载失败：%s（%s）" % (url, e))
                return False
            time.sleep(1.5 * attempt)
    return False


def fetch_repo(repo, dst):
    """把一个 HF 仓库下到 dst。返回缺失的文件列表（空 = 完整）。"""
    os.makedirs(dst, exist_ok=True)
    missing = []
    for f in SMALL_FILES + [WEIGHT]:
        target = os.path.join(dst, f)
        if os.path.exists(target) and os.path.getsize(target) > 0:
            continue
        ok = False
        for name, tpl in MIRRORS:
            url = (tpl % repo) + f
            log("  [%s] %s" % (name, f))
            if download(url, target):
                ok = True
                break
        if not ok:
            missing.append(f)
    return missing


def verify_model(dst):
    cfg = os.path.join(dst, "config.json")
    if not os.path.isfile(cfg):
        return "缺 config.json"
    try:
        with open(cfg, "r", encoding="utf-8") as f:
            json.load(f)
    except (OSError, ValueError):
        return "config.json 不是合法 JSON"
    w = os.path.join(dst, WEIGHT)
    if not os.path.isfile(w) or os.path.getsize(w) < 50 * 1024 * 1024:
        return "权重缺失或太小"
    return ""


def deploy(base):
    """铺程序文件。payload 存在就用 payload，否则从项目目录拷。"""
    src = PAYLOAD if os.path.isdir(PAYLOAD) else ROOT
    core_dst = os.path.join(base, "core")
    scr_dst = os.path.join(base, "scripts")
    for d in (core_dst, scr_dst, os.path.join(base, "state"),
              os.path.join(base, "logs"), os.path.join(base, "output")):
        os.makedirs(d, exist_ok=True)

    copied = 0
    pairs = [("core", core_dst), ("scripts", scr_dst)]
    for sub, dst in pairs:
        src_dir = os.path.join(src, sub)
        if not os.path.isdir(src_dir):
            continue
        for fn in os.listdir(src_dir):
            if not fn.endswith(".py"):
                continue
            shutil.copy2(os.path.join(src_dir, fn), os.path.join(dst, fn))
            copied += 1
    # UI 脚本：仓库里在 ui\ 下，payload 里平铺
    for p in (os.path.join(src, "ui", "VoiceSwap.lua"),
              os.path.join(src, "VoiceSwap.lua")):
        if os.path.isfile(p):
            shutil.copy2(p, os.path.join(base, "VoiceSwap.lua"))
            break
    if os.path.isfile(os.path.join(src, "run.cmd")):
        shutil.copy2(os.path.join(src, "run.cmd"), os.path.join(base, "run.cmd"))
    cfg = os.path.join(base, "config.json")
    if not os.path.exists(cfg):
        tpl = os.path.join(src, "config.example.json")
        if os.path.isfile(tpl):
            shutil.copy2(tpl, cfg)
        else:
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"enabled": True, "check_sec": 10, "chars": 14,
                           "model": "", "backend": "local-qwen3", "sink": "api",
                           "watch_folder": "自动转录", "order": "timeline_first",
                           "clip_color": "", "strip_punct": True,
                           "mode_folder": True, "mode_native": True,
                           "srt_export": True},
                          f, ensure_ascii=False, indent=1)
    return copied


def ensure_junction(link, target):
    if os.path.exists(link):
        return True
    try:
        subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                       check=True, capture_output=True)
        return True
    except (subprocess.CalledProcessError, OSError) as e:
        log("  建 junction 失败：%s -> %s（%s）" % (link, target, e))
        return False


def write_paths(base, models, runtime):
    p = os.path.join(base, "core", "paths.json")
    data = {
        "root": base,
        "models": models,
        "runtime": runtime,
        "output": os.path.join(base, "output"),
        "note": "由安装器写入；改这里等于改模型/运行时位置",
    }
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return p


def install_menu(base):
    os.makedirs(RESOLVE_UTIL, exist_ok=True)
    src = os.path.join(base, "VoiceSwap.lua")
    if not os.path.isfile(src):
        return False
    # 把默认安装路径替换成实际路径（Lua 里是 "D:\\VoiceSwap" 的转义写法）
    try:
        with open(src, encoding="utf-8") as f:
            lua = f.read()
        lua = lua.replace("D:\\\\VoiceSwap", base.replace("\\", "\\\\"))
        with open(os.path.join(RESOLVE_UTIL, "VoiceSwap.lua"), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write(lua)
    except OSError:
        shutil.copy2(src, os.path.join(RESOLVE_UTIL, "VoiceSwap.lua"))
    return True


def install_autostart(base):
    startup = os.path.join(os.environ.get("APPDATA", ""),
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
    if not os.path.isdir(startup):
        return False
    py = find_python(base)
    daemon = os.path.join(base, "c", "daemon.py")
    if not py or not os.path.isfile(daemon):
        return False
    vbs = ('CreateObject("WScript.Shell").Run """%s"" -X utf8 """%s""", 0, False\r\n'
           % (py, daemon))
    with open(os.path.join(startup, "VoiceSwapDaemon.vbs"), "w", encoding="ascii") as f:
        f.write(vbs)
    return True


def find_python(base):
    """找运行时的 pythonw：优先安装目录，其次环境变量 VOICESWAP_PYTHON。"""
    cands = [os.path.join(base, "runtime", "Scripts", "pythonw.exe")]
    env = os.environ.get("VOICESWAP_PYTHON")
    if env:
        cands.append(env)
    for p in cands:
        if os.path.isfile(p):
            return p
    return None


def do_uninstall(a, cleanup_only=False):
    """卸载：停守护 → 删菜单/自启 → 删程序文件 →（可选）删模型 → 删目录。"""
    base = os.path.abspath(a.base)
    # ★ 模型目录以 paths.json 为准（安装时可能指到别处，比如共用别的插件）
    models = a.models_dir
    if not models:
        try:
            with open(os.path.join(base, "core", "paths.json"),
                      encoding="utf-8") as f:
                models = json.load(f).get("models") or ""
        except (OSError, ValueError):
            models = ""
    if not models:
        models = os.path.join(base, "models")
    if not a.yes:
        print("即将卸载：%s" % base)
        if a.remove_models:
            print("  模型也会删除：%s" % models)
        else:
            print("  模型保留：%s" % models)
        if input("确认？(y/N) ").strip().lower() not in ("y", "yes"):
            print("已取消")
            return 0

    log("[1/5] 停守护进程…")
    try:
        with open(os.path.join(base, "STOP"), "w", encoding="utf-8") as f:
            f.write("1")
    except OSError:
        pass
    pidf = os.path.join(base, "state", "daemon.pid")
    time.sleep(2)
    if os.path.isfile(pidf):
        try:
            pid = open(pidf, encoding="utf-8").read().strip()
            if pid.isdigit():
                subprocess.run(["taskkill", "/PID", pid, "/F"],
                               capture_output=True)
                log("      已结束进程 %s" % pid)
        except (OSError, ValueError):
            pass
    time.sleep(1)

    log("[2/5] 删菜单 / 开机自启…")
    for d in (RESOLVE_UTIL,):
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
            log("      %s" % d)
    startup = os.path.join(os.environ.get("APPDATA", ""),
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
    for fn in ("VoiceSwapDaemon.vbs",):
        p = os.path.join(startup, fn)
        if os.path.isfile(p):
            try:
                os.remove(p)
                log("      %s" % fn)
            except OSError:
                pass

    if cleanup_only:
        log("\n菜单与自启已清理（文件留给卸载程序处理）。")
        return 0

    log("[3/5] 删程序文件…")
    for name in ("c", "s", "core", "scripts", "state", "logs", "output"):
        p = os.path.join(base, name)
        if not os.path.exists(p):
            continue
        try:
            if _is_reparse(p):
                os.rmdir(p)          # junction：只删链接，不动目标
            else:
                shutil.rmtree(p, ignore_errors=True)
        except (OSError, AttributeError):
            shutil.rmtree(p, ignore_errors=True)
    for fn in ("VoiceSwap.lua", "run.cmd", "config.json", "STOP",
               "安装到Resolve菜单.bat", "识别并替换.bat", "剪完重计时.bat"):
        try:
            os.remove(os.path.join(base, fn))
        except OSError:
            pass

    log("[4/5] 模型…")
    inside = False
    try:
        inside = os.path.commonpath([os.path.abspath(models), base]) == base
    except ValueError:
        inside = False
    if a.remove_models and os.path.isdir(models) and inside:
        shutil.rmtree(models, ignore_errors=True)
        log("      已删除：%s" % models)
    elif a.remove_models and not inside:
        log("      模型在安装目录之外（%s），不删（可能被别的插件共用）" % models)
    else:
        log("      保留：%s" % models)

    log("[5/5] 收尾…")
    left = [n for n in os.listdir(base)] if os.path.isdir(base) else []
    if left:
        log("      目录里还有：%s（安装器本体，可手动删）" % ", ".join(left))
    else:
        try:
            os.rmdir(base)
            log("      已删除目录：%s" % base)
        except OSError:
            pass
    log("\n卸载完成。重启 Resolve 后菜单即消失。")
    return 0


def main():
    ap = argparse.ArgumentParser(description="VoiceSwap 安装器")
    ap.add_argument("--base", default=r"D:\VoiceSwap")
    ap.add_argument("--models-dir", default="")
    ap.add_argument("--runtime", default="",
                    help="Python 运行时目录；默认 <安装目录>\\runtime，"
                         "找不到就用环境变量 VOICESWAP_RUNTIME")
    ap.add_argument("--skip-models", action="store_true")
    ap.add_argument("--no-menu", action="store_true")
    ap.add_argument("--no-autostart", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--uninstall", action="store_true", help="卸载")
    ap.add_argument("--remove-models", action="store_true",
                    help="卸载时连模型一起删（默认保留）")
    ap.add_argument("--cleanup", action="store_true",
                    help="只清菜单/自启/停守护（供卸载程序调用）")
    a = ap.parse_args()

    if a.uninstall:
        return do_uninstall(a)
    if a.cleanup:
        return do_uninstall(a, cleanup_only=True)

    base = os.path.abspath(a.base)
    log("安装位置：%s" % base)
    if os.path.exists(base) and is_junction(base) and not a.yes:
        log("!! 这个目录是指向别处的 junction（开发用）。")
        log("   要装到别处请用 --base，或加 --yes 强制在目标里写文件。")
        return 2

    models = a.models_dir or os.path.join(base, "models")
    models = os.path.abspath(models)

    log("\n[1/5] 铺程序文件…")
    n = deploy(base)
    log("      复制 %d 个 py 文件" % n)

    runtime = a.runtime or os.environ.get("VOICESWAP_RUNTIME") or os.path.join(base, "runtime")
    log("\n[2/5] 写 paths.json…")
    log("      %s" % write_paths(base, models, runtime))

    log("\n[3/5] 建 ASCII 短路径（c / s）…")
    ensure_junction(os.path.join(base, "c"), os.path.join(base, "core"))
    ensure_junction(os.path.join(base, "s"), os.path.join(base, "scripts"))

    log("\n[4/5] 模型…")
    if a.skip_models:
        log("      跳过（--skip-models）")
    else:
        for repo in (ASR_REPO, ALIGNER_REPO):
            name = repo.split("/")[-1]
            dst = os.path.join(models, name)
            bad = verify_model(dst) if os.path.isdir(dst) else "未安装"
            if not bad:
                log("      %s 已就绪" % name)
                continue
            log("      %s：%s → 开始下载" % (name, bad))
            missing = fetch_repo(repo, dst)
            bad2 = verify_model(dst)
            if missing or bad2:
                log("      !! %s 不完整：缺 %s / %s" % (name, missing, bad2))
                return 3
            log("      %s 完成" % name)

    log("\n[5/5] 集成…")
    if not a.no_menu:
        log("      Resolve 菜单：%s" % ("已安装" if install_menu(base) else "跳过（缺 VoiceSwap.lua）"))
    if not a.no_autostart:
        log("      开机自启：%s" % ("已设置" if install_autostart(base) else "跳过（缺 runtime）"))

    log("\n完成。")
    log("  程序：%s" % base)
    log("  模型：%s" % models)
    log("  下一步：重启 Resolve → 工作区 → 脚本 → VoiceSwap")
    return 0


if __name__ == "__main__":
    sys.exit(main())
