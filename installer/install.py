# -*- coding: utf-8 -*-
"""VoiceSwap 安装器（控制台版）

安装器本体很小（只带脚本），
**运行环境与模型在安装时按需下载**，不塞进安装包。

用法：
    python install_voiceswap.py                 # 装到 D:\\VoiceSwap，模型缺失才下
    python install_voiceswap.py --base E:\\VoiceSwap
    python install_voiceswap.py --skip-models   # 只铺程序，不下模型
    python install_voiceswap.py --no-menu --no-autostart

它做六件事：
    1. 把程序文件铺到安装目录（core / scripts / VoiceSwap.lua / run.cmd）
    2. 写 paths.json（模型、运行时、输出目录）
    3. 部署 Python 运行时（3.12.9 embeddable + pip + torch + 推理依赖）
    4. 下载两个模型（Qwen3-ASR-1.7B-hf + Qwen3-ForcedAligner-0.6B-hf）
    5. 装 Resolve 菜单面板 + 开机自启（菜单默认装，`--no-menu` 跳过）
    6. 汇总结果

打包成 exe 后（PyInstaller 单文件），payload 由 sys._MEIPASS 提供，
本文件既是「安装核心」也是解压包内的安装脚本。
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
import zipfile

def _app_dir():
    """PyInstaller 单文件模式把资源解到 sys._MEIPASS；直接跑脚本时是本文件目录。"""
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass and os.path.isdir(meipass):
        return meipass
    return os.path.dirname(os.path.abspath(__file__))


HERE = _app_dir()
ROOT = os.path.dirname(HERE)
PAYLOAD = os.path.join(HERE, "payload")

# 给 Resolve 用的纯 ASCII 目录联接入口（安装目录含中文时才用得上）。
# 名字刻意避开 D:\VoiceSwap，免得和真实目录撞车。
ASCII_LINK = "D:" + chr(92) + "VoiceSwapLink"

ASR_REPO = "Qwen/Qwen3-ASR-1.7B-hf"
ALIGNER_REPO = "Qwen/Qwen3-ForcedAligner-0.6B-hf"
# ★ 0.6B 小模型：面板上的「识别模型」二选一要它。
#   准 1.7B 快不了多少，但 8 GB 卡上它不跟 Resolve 抢显存（换页是慢的根因）。
#   下不到不算安装失败 —— 只是面板上暂时选不了 0.6B。
ASR_SMALL_REPO = "Qwen/Qwen3-ASR-0.6B-hf"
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

# ── Python 运行时 ──────────────────────────────────────────────────────────
# 用 embeddable 版：免安装、约 11 MB、不写注册表、不需要管理员权限。
# 装到 <安装目录>\runtime，pip 的脚本会落到 runtime\Scripts\。
PY_VER = "3.12.9"
EMBED_MIRRORS = [
    ("npmmirror",
     "https://registry.npmmirror.com/-/binary/python/%s/python-%s-embed-amd64.zip"),
    ("python.org",
     "https://www.python.org/ftp/python/%s/python-%s-embed-amd64.zip"),
    ("清华镜像",
     "https://mirrors.tuna.tsinghua.edu.cn/python/%s/python-%s-embed-amd64.zip"),
]
GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"
PIP_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
# 推理引擎需要的第三方包（torch 单独按 GPU/CPU 通道装）
# ★ jieba 是转录分词用的：Resolve 的转录面板按【词】搜索，切成单字就得
#   输入「晚 上」才能搜到「晚上」。以前 jieba 没写进这个清单，装好的机器
#   上永远退成单字切分（transcription.py:_cut_cjk 的退路），
#   专有名词还会被切碎 —— 整个按词搜索的能力等于没有。
RUNTIME_PKGS = [
    "numpy", "soundfile", "imageio-ffmpeg",
    "transformers", "safetensors", "silero-vad",
    "jieba",
]
# torch 通道：先 GPU（cu126 对 525+ 驱动兼容面最广），失败退 CPU
TORCH_CPU = "https://download.pytorch.org/whl/cpu"


def gpu_compute_cap():
    """读显卡计算能力（nvidia-smi 支持 compute_cap 字段时才拿得到）。"""
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=compute_cap",
                            "--format=csv,noheader"],
                           capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    lines = (r.stdout or b"").decode("utf-8", "replace").strip().splitlines()
    try:
        return float(lines[0].strip())
    except (IndexError, ValueError):
        return None


def torch_channels():
    """按显卡架构选 torch 通道。

    ★ Blackwell（RTX 50 系，CC 12.0 / sm_120）必须用 cu13x：cu126 包里没有
      sm_120 内核，`import torch` 照样成功、`torch.cuda.is_available()` 也返回 True，
      但一做运算就抛 "no kernel image is available" —— 表现为"装了 GPU 版却用不了 GPU"。
      所以这里按 CC 排序，下面还要用真实 kernel 验证。
    """
    cc = gpu_compute_cap()
    chans = []
    if cc is not None and cc >= 12.0:
        chans.append(("cu130 官方（Blackwell/sm_120）",
                      "https://download.pytorch.org/whl/cu130"))
    chans.append(("cu126 官方", "https://download.pytorch.org/whl/cu126"))
    chans.append(("cu126 上海交大", "https://mirror.sjtu.edu.cn/pytorch-wheels/cu126/"))
    return chans

RESOLVE_UTIL = os.path.join(
    os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
    r"Blackmagic Design\DaVinci Resolve\Fusion\Scripts\Utility")
# 菜单默认只装中文名一项，直接落在 Utility 根目录（文件名即菜单显示名）。
# 历史入口（旧目录 / 英文名 / 其它旧名）装菜单时一并清理，避免菜单出现两项。
MENU_LUA = "转写替换.lua"
LEGACY_MENU_DIRS = ("VoiceSwap", "TextCut")
LEGACY_MENU_FILES = ("VoiceSwap.lua", "TextCut.lua",
                     "VoiceSwap自动替换.lua", "VoiceSwap控制台.lua")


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


def download(url, dst, timeout=30, tries=8):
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
                # ★ 断流检测：有的镜像会提前 EOF，r.read() 拿到空串就被当成
                #   "下完了"，实际留下一个半截的权重文件（实测 0.6B 的
                #   1.49 GB 权重下到 574 MB 就"完成"了，模型加载后全是垃圾）。
                #   必须拿落盘大小跟服务端声明的长度比一比，差了就接着下。
                if total:
                    now = os.path.getsize(dst)
                    if now < pos + total:
                        if now <= pos:
                            log("    断流且该镜像不支持续传（%d/%d）" % (now, pos + total))
                            return False
                        log("    断流（%d/%d 字节），续传" % (now, pos + total))
                        continue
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


def remote_size(url):
    """问服务器这个文件多大（字节）；拿不到返回 0。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers=dict(UA))
        with urllib.request.urlopen(req, timeout=30) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def verify_model(dst, repo=None):
    cfg = os.path.join(dst, "config.json")
    if not os.path.isfile(cfg):
        return "缺 config.json"
    try:
        with open(cfg, "r", encoding="utf-8") as f:
            json.load(f)
    except (OSError, ValueError):
        return "config.json 不是合法 JSON"
    w = os.path.join(dst, WEIGHT)
    if not os.path.isfile(w):
        return "权重缺失"
    size = os.path.getsize(w)
    if size < 50 * 1024 * 1024:
        return "权重太小"
    # ★ 跟服务器声明的大小对一次：镜像提前 EOF 也会返回"下载成功"，
    #   半截的权重文件比没有更糟（能加载但全是垃圾）。
    if repo:
        want = 0
        for name, tpl in MIRRORS:
            want = remote_size((tpl % repo) + WEIGHT)
            if want:
                break
        if want and size != want:
            return "权重不完整（%.0f MB / 期望 %.0f MB）" % (size / 1048576.0,
                                                           want / 1048576.0)
    return ""


def resolve_dirs(base):
    """程序目录：默认 <base>\\core 与 <base>\\scripts；
    若 c / s 已经是指向别处的 junction（开发布局常见，如 01_核心 / 02_脚本），
    就以 junction 的真实目标为准 —— 否则新铺的代码永远不是被运行的那份。"""
    core = os.path.join(base, "core")
    scr = os.path.join(base, "scripts")
    for link, name in ((os.path.join(base, "c"), "core"),
                       (os.path.join(base, "s"), "scripts")):
        if is_junction(link):
            real = os.path.realpath(link)
            if os.path.isdir(real):
                if name == "core":
                    core = real
                else:
                    scr = real
    return core, scr


def deploy(base, alias):
    """铺程序文件。payload 存在就用 payload，否则从项目目录拷。"""
    src = PAYLOAD if os.path.isdir(PAYLOAD) else ROOT
    core_dst, scr_dst = resolve_dirs(base)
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
            # .ps1 也要一起装：通知卡片依赖 core\notify_card.ps1
            # （notify.py:45 CARD_PS1）。只装 .py 的话新装机器上弹不出卡片。
            if not (fn.endswith(".py") or fn.endswith(".ps1")):
                continue
            shutil.copy2(os.path.join(src_dir, fn), os.path.join(dst, fn))
            copied += 1
    # jieba 的分词词典（transcription.py:_userdict_words 读 core\userdict.txt）：
    # 缺了专有名词会被切碎（"金铲铲" → "金铲"+"铲"）。
    # 用户自己改过就别覆盖，只在缺失时补一份默认的。
    ud_src = os.path.join(src, "core", "userdict.txt")
    ud_dst = os.path.join(core_dst, "userdict.txt")
    if os.path.isfile(ud_src) and not os.path.exists(ud_dst):
        shutil.copy2(ud_src, ud_dst)
        copied += 1
    # 纠正词典：面板的「编辑词典」直接打开安装目录里的这一份。
    # 以前安装器不建它 —— 用户第一次点就是"找不到词典文件"。
    # 模板从刚铺好的 core\textfix 里取（单一来源）；用户写过的绝不覆盖。
    try:
        if core_dst not in sys.path:
            sys.path.insert(0, core_dst)
        import textfix as _tf
        _dp, _made = _tf.ensure(os.path.join(base, "纠正词典.txt"))
        if _made:
            copied += 1
    except Exception as e:
        log("      建纠正词典.txt 失败（面板里可以手动新建）：%s" % e)
    # UI 脚本：仓库里在 ui\ 下，payload 里平铺
    for p in (os.path.join(src, "ui", "VoiceSwap.lua"),
              os.path.join(src, "VoiceSwap.lua")):
        if os.path.isfile(p):
            # ★ 面板里 ROOT 写死默认安装路径，这里替换成实际安装目录：
            #   装到非默认目录（比如没有 D 盘、装到 C:\VoiceSwap）时，
            #   面板不该再去读一个根本不存在的 D:\VoiceSwap。
            #   （install_menu() 里还有一次同样的替换，幂等。）
            dst_lua = os.path.join(base, "VoiceSwap.lua")
            try:
                with open(p, encoding="utf-8") as f:
                    lua = f.read()
                lua = _set_lua_root(lua, alias)
                with open(dst_lua, "w", encoding="utf-8", newline="\n") as f:
                    f.write(lua)
            except OSError as e:
                log("      写 VoiceSwap.lua 失败：%s" % e)
                shutil.copy2(p, dst_lua)
            break
    if os.path.isfile(os.path.join(src, "run.cmd")):
        shutil.copy2(os.path.join(src, "run.cmd"), os.path.join(base, "run.cmd"))
    if os.path.isfile(os.path.join(src, "vsctl.cmd")):
        shutil.copy2(os.path.join(src, "vsctl.cmd"), os.path.join(base, "vsctl.cmd"))
    cfg = os.path.join(base, "config.json")
    if not os.path.exists(cfg):
        tpl = os.path.join(src, "config.example.json")
        if os.path.isfile(tpl):
            shutil.copy2(tpl, cfg)
        else:
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"enabled": True, "check_sec": 10, "chars": 14,
                           "model": "", "asr_model": "0.6b",
                           "backend": "local-qwen3", "sink": "api",
                           "watch_folder": "自动转录", "order": "timeline_first",
                           "clip_color": "", "strip_punct": False,
                           "mode_folder": True, "mode_native": True,
                           "srt_export": True},
                          f, ensure_ascii=False, indent=1)
    return copied



def _set_lua_root(lua, root):
    """把面板里的 ROOT 常量换成实际安装目录。

    只认 local ROOT = os.getenv("VOICESWAP_HOME") or "..." 那一行，
    整行重写：重复调用幂等（做字符串前缀替换会越替越长）。
    """
    bs = chr(92)
    lit = root.replace(bs, bs + bs)
    marker = 'local ROOT = os.getenv("VOICESWAP_HOME") or "'
    out = []
    hit = False
    for line in lua.splitlines(True):
        i = line.find(marker)
        if i >= 0:
            j = line.find('"', i + len(marker))
            if j >= 0:
                line = line[:i + len(marker)] + lit + line[j:]
                hit = True
        out.append(line)
    if not hit:
        log("  !! VoiceSwap.lua 里没找到 ROOT 定义，面板可能指向旧路径")
    return "".join(out)

def ensure_ascii_link(base):
    """安装目录含非 ASCII 字符时，建一个纯 ASCII 的目录联接指过去。

    Resolve 的 os.execute 走 ANSI 通道：UTF-8 的中文路径会被 GBK 拆成乱码、
    命令静默失败（实测 CreateProcessA 返回成功但命令找不到路径）。
    所以面板与开机自启一律走 ASCII 入口，真实目录名可以带中文。
    纯 ASCII 目录直接返回原路径，不用绕。
    """
    try:
        base.encode("ascii")
        return base
    except UnicodeEncodeError:
        pass
    if is_junction(ASCII_LINK):
        return ASCII_LINK
    if os.path.exists(ASCII_LINK):
        log("  !! %s 已存在但不是联接，跳过 ASCII 入口" % ASCII_LINK)
        return base
    try:
        subprocess.run(["cmd", "/c", "mklink", "/J", ASCII_LINK, base],
                       check=True, capture_output=True)
        log("      ASCII 入口：%s -> %s" % (ASCII_LINK, base))
        return ASCII_LINK
    except (subprocess.CalledProcessError, OSError) as e:
        log("  建 ASCII 入口失败：%s -> %s（%s）" % (ASCII_LINK, base, e))
        log("  !! Resolve 面板里的启动按钮可能不可用，请手动建该联接。")
        return base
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


def has_nvidia():
    """检测本机是否有 NVIDIA 显卡：nvidia-smi -L 能列出设备才算有。"""
    try:
        r = subprocess.run(["nvidia-smi", "-L"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and b"GPU 0" in r.stdout


def py_exe(runtime):
    """运行时里的解释器：embeddable 在 runtime\\python.exe，venv 在 runtime\\Scripts\\python.exe。"""
    for p in (os.path.join(runtime, "python.exe"),
              os.path.join(runtime, "Scripts", "python.exe")):
        if os.path.isfile(p):
            return p
    return None


def _run(cmd, timeout=7200):
    """跑子进程，输出直接透传到控制台。返回退出码。"""
    try:
        return subprocess.run(cmd, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        log("      !! 超时（%d 秒）：%s …" % (timeout, " ".join(cmd[:4])))
        return 124
    except OSError as e:
        log("      !! 无法执行：%s" % e)
        return 127


def _check_python(py):
    """确认这个 python.exe 能跑且是 3.12。"""
    try:
        r = subprocess.run([py, "-c", "import sys;print(sys.version_info[:2])"],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and b"(3, 12)" in r.stdout


def _has_pip(py):
    try:
        return subprocess.run([py, "-m", "pip", "--version"],
                              capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _probe(py, code, timeout=180):
    """在运行时里执行一段代码，返回 (成功, 输出)。"""
    try:
        r = subprocess.run([py, "-c", code], capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return False, ""
    out = (r.stdout or b"").decode("utf-8", "replace").strip()
    return r.returncode == 0, out


def _patch_pth(runtime):
    """embeddable 自带 ._pth 把 site 注释掉了，pip 装的包会看不见。
    这里取消注释、补上 site-packages，再补一行 import site。"""
    try:
        names = [n for n in os.listdir(runtime) if n.endswith("._pth")]
    except OSError:
        return None
    if not names:
        return None
    p = os.path.join(runtime, names[0])
    try:
        with open(p, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    keep = [ln for ln in lines if ln.strip() not in ("#import site", "import site")]
    for extra in ("Lib\\site-packages", "import site"):
        if extra not in [x.strip() for x in keep]:
            keep.append(extra)
    try:
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(keep) + "\n")
    except OSError:
        return None
    return p


def deploy_runtime(runtime, with_torch=True):
    """把 Python 3.12 运行时装进 runtime 目录。
    返回空字符串表示成功，否则返回失败原因。"""
    os.makedirs(runtime, exist_ok=True)
    py = py_exe(runtime)
    if py and _check_python(py):
        log("      已存在：%s" % py)
    else:
        log("      下载 Python %s embeddable…" % PY_VER)
        zpath = os.path.join(runtime, "python-embed.zip")
        ok = False
        for name, tpl in EMBED_MIRRORS:
            url = tpl % (PY_VER, PY_VER)
            log("      [%s] %s" % (name, os.path.basename(url)))
            if download(url, zpath, timeout=60):
                ok = True
                break
        if not ok:
            return "Python 运行时下载失败（三个镜像都不通）"
        try:
            with zipfile.ZipFile(zpath) as z:
                bad = z.testzip()
                if bad:
                    return "运行时压缩包损坏：%s" % bad
                z.extractall(runtime)
        except (OSError, zipfile.BadZipFile) as e:
            return "运行时解压失败：%s" % e
        finally:
            try:
                os.remove(zpath)
            except OSError:
                pass
        _patch_pth(runtime)
        py = py_exe(runtime)
        if not py or not _check_python(py):
            return "运行时不可用：解压后没有可执行的 python.exe"
        log("      运行时就绪：%s" % py)

    if not _has_pip(py):
        log("      安装 pip…")
        gp = os.path.join(runtime, "get-pip.py")
        if not download(GET_PIP_URL, gp, timeout=60):
            return "get-pip.py 下载失败"
        rc = _run([py, gp, "--no-warn-script-location"], timeout=900)
        try:
            os.remove(gp)
        except OSError:
            pass
        if rc != 0 or not _has_pip(py):
            return "pip 安装失败（退出码 %s）" % rc

    if not with_torch:
        log("      跳过 torch（--skip-torch）")
        return ""

    cc = gpu_compute_cap()
    log("      安装 torch（%s）…" % (
        "检测到 NVIDIA 显卡%s，走 GPU 通道" % ("，计算能力 CC %.1f" % cc if cc else "")
        if has_nvidia() else "未检测到 NVIDIA 显卡，装 CPU 版"))
    # 真实 kernel 验证：只 import 通过不算数（cu126 在 Blackwell 上就是"假成功"）
    GPU_PROBE = ("import torch;x=torch.randn(4,device='cuda');"
                 "print('gpu-kernel-ok',float(x.sum()))")
    torch_ok = False
    if has_nvidia():
        for label, idx in torch_channels():
            log("      [%s]" % label)
            rc = _run([py, "-m", "pip", "install", "--no-warn-script-location",
                       "--index-url", idx, "torch"], timeout=5400)
            if rc != 0 or not _probe(py, "import torch")[0]:
                log("      !! 该通道失败，试下一个")
                continue
            ok_run, out = _probe(py, GPU_PROBE, timeout=300)
            if ok_run:
                torch_ok = True
                break
            log("      !! 能导入但 GPU 运算不可用（%s），换下一个通道"
                % (out or "no kernel image")[:80])
    if not torch_ok:
        rc = _run([py, "-m", "pip", "install", "--no-warn-script-location",
                   "--index-url", TORCH_CPU, "torch"], timeout=5400)
        if rc != 0 and not _probe(py, "import torch")[0]:
            return "torch 安装失败（退出码 %s）" % rc
    ok, info = _probe(py, "import torch;print(torch.__version__,"
                          "'| cuda:',torch.cuda.is_available())")
    log("      torch：%s" % (info if ok else "已安装但导入失败"))

    log("      安装推理依赖…")
    rc = _run([py, "-m", "pip", "install", "--no-warn-script-location",
               "-i", PIP_INDEX, "--upgrade-strategy", "only-if-needed"]
              + RUNTIME_PKGS, timeout=3600)
    if rc != 0:
        return "推理依赖安装失败（退出码 %s）" % rc

    ok, _ = _probe(py, "import torch,transformers,silero_vad,numpy,soundfile,"
                       "imageio_ffmpeg,jieba;print('ok')", timeout=300)
    if not ok:
        return "依赖装完但导入校验不通过（缺包或版本冲突）"
    log("      导入校验通过")
    return ""


def write_paths(base, models, runtime, core_dir=None):
    p = os.path.join(core_dir or os.path.join(base, "core"), "paths.json")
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


def install_menu(base, alias):
    """把面板装进 Resolve 脚本目录。失败只返回 False，不让安装中断。"""
    src = os.path.join(base, "VoiceSwap.lua")
    if not os.path.isfile(src):
        return False
    # 把默认安装路径替换成实际路径（Lua 里是 "D:\\VoiceSwap" 的转义写法）
    try:
        os.makedirs(RESOLVE_UTIL, exist_ok=True)
        with open(src, encoding="utf-8") as f:
            lua = f.read()
        lua = _set_lua_root(lua, alias)
        # 先清历史入口，避免菜单里同时出现「VoiceSwap」和「转写替换」两项。
        for d in LEGACY_MENU_DIRS:
            p = os.path.join(RESOLVE_UTIL, d)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
        for fn in LEGACY_MENU_FILES:
            p = os.path.join(RESOLVE_UTIL, fn)
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        with open(os.path.join(RESOLVE_UTIL, MENU_LUA), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write(lua)
    except OSError as e:
        log("      写 Resolve 菜单失败：%s: %s" % (type(e).__name__, e))
        return False
    return True


def install_autostart(base, alias):
    startup = os.path.join(os.environ.get("APPDATA", ""),
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
    if not os.path.isdir(startup):
        return False
    # ★ 一律走 alias（纯 ASCII 入口）：开机自启是 WScript 拉起来的，
    #   走 Windows 的 ANSI 通道，中文路径会被拆成乱码、命令找不到文件。
    #   以前这里找的是 base：非 ASCII 安装目录下 find_python 返回中文路径，
    #   再用 encoding="ascii" 写文件直接抛 UnicodeEncodeError ——
    #   自启根本装不上，安装器还在最后一步崩掉。
    py = find_python(alias)
    daemon = os.path.join(alias, "c", "daemon.py")
    if not py or not os.path.isfile(daemon):
        return False
    # ★ 引号用 Chr(34) 拼，不要写 """路径"""。
    #   VBScript 字符串里想放一个引号要写两个，"""A"" ... """B""" 这种写法会在
    #   第三组引号处提前闭合（前两个是转义、第三个才是结尾），B 掉进代码区，
    #   开机就弹 800A0401「语句未结束」。路径放在普通字符串里最省心。
    q = lambda p: 'Chr(34) & "' + p + '" & Chr(34)'
    vbs = ('CreateObject("WScript.Shell").Run ' + q(py)
           + ' & " -X utf8 " & ' + q(daemon) + ', 0, False\r\n')
    try:
        # newline=""：Windows 文本模式默认把 \n 再翻成 \r\n，
        #   串里已经是 \r\n 的话就会写成 \r\r\n。
        with open(os.path.join(startup, "VoiceSwapDaemon.vbs"), "w",
                  encoding="ascii", newline="") as f:
            f.write(vbs)
    except UnicodeEncodeError:
        # 理论上走不到（路径都经 alias 变成 ASCII 了）：真出现就明说，别崩
        log("  !! 自启脚本里还有非 ASCII 字符，写不了"
            "（安装目录路径得是纯 ASCII，或 ASCII 联接建失败）")
        return False
    return True


def find_python(base):
    """找运行时的解释器：venv 在 runtime\\Scripts\\，embeddable 在 runtime\\ 根下。"""
    cands = [
        os.path.join(base, "runtime", "Scripts", "pythonw.exe"),
        os.path.join(base, "runtime", "Scripts", "python.exe"),
        os.path.join(base, "runtime", "pythonw.exe"),
        os.path.join(base, "runtime", "python.exe"),
    ]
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
            with open(os.path.join(resolve_dirs(base)[0], "paths.json"),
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
            with open(pidf, encoding="utf-8") as f:
                pid = f.read().strip()
            if pid.isdigit():
                subprocess.run(["taskkill", "/PID", pid, "/F"],
                               capture_output=True)
                log("      已结束进程 %s" % pid)
        except (OSError, ValueError):
            pass
    time.sleep(1)

    log("[2/5] 删菜单 / 开机自启…")
    # 只删本项目菜单项，不能 rmtree 整个 Utility（那里还有别的 Resolve 脚本）。
    for d in LEGACY_MENU_DIRS:
        p = os.path.join(RESOLVE_UTIL, d)
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
            log("      %s" % p)
    for fn in (MENU_LUA,) + LEGACY_MENU_FILES:
        p = os.path.join(RESOLVE_UTIL, fn)
        if os.path.isfile(p):
            try:
                os.remove(p)
                log("      %s" % p)
            except OSError:
                pass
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
    for name in ("c", "s", "core", "scripts", "state", "logs", "output", "runtime"):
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
    for fn in ("VoiceSwap.lua", "run.cmd", "vsctl.cmd", "config.json", "STOP",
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
    ap.add_argument("--skip-runtime", action="store_true",
                    help="跳过 Python 运行时与推理依赖部署")
    ap.add_argument("--skip-torch", action="store_true",
                    help="只装 Python 与 pip，不装 torch")
    ap.add_argument("--no-menu", action="store_true",
                    help="不安装 Resolve 菜单面板（默认安装）")
    ap.add_argument("--menu", action="store_true",
                    help="安装 Resolve 菜单面板（默认行为，留着兼容旧命令行）")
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
    alias = ensure_ascii_link(base)
    if os.path.exists(base) and is_junction(base) and not a.yes:
        log("!! 这个目录是指向别处的 junction（开发用）。")
        log("   要装到别处请用 --base，或加 --yes 强制在目标里写文件。")
        return 2

    models = a.models_dir or os.path.join(base, "models")
    models = os.path.abspath(models)

    log("\n[1/6] 铺程序文件…")
    n = deploy(base, alias)
    log("      复制 %d 个 py 文件" % n)

    runtime = a.runtime or os.environ.get("VOICESWAP_RUNTIME") or os.path.join(base, "runtime")
    log("\n[2/6] 写 paths.json…")
    core_dir, scr_dir = resolve_dirs(base)
    log("      %s" % write_paths(base, models, runtime, core_dir))

    log("\n[3/6] 建 ASCII 短路径（c / s）…")
    ensure_junction(os.path.join(base, "c"), core_dir)
    ensure_junction(os.path.join(base, "s"), scr_dir)

    log("\n[4/6] Python 运行时…")
    if a.skip_runtime:
        log("      跳过（--skip-runtime）")
    else:
        err = deploy_runtime(runtime, with_torch=not a.skip_torch)
        if err:
            log("      !! %s" % err)
            return 4

    log("\n[5/6] 模型…")
    if a.skip_models:
        log("      跳过（--skip-models）")
    else:
        for repo in (ASR_REPO, ALIGNER_REPO):
            name = repo.split("/")[-1]
            dst = os.path.join(models, name)
            bad = verify_model(dst, repo) if os.path.isdir(dst) else "未安装"
            if not bad:
                log("      %s 已就绪" % name)
                continue
            log("      %s：%s → 开始下载" % (name, bad))
            missing = fetch_repo(repo, dst)
            bad2 = verify_model(dst, repo)
            if missing or bad2:
                log("      !! %s 不完整：缺 %s / %s" % (name, missing, bad2))
                return 3
            log("      %s 完成" % name)
        # ── 可选：0.6B 小模型（面板上的识别模型二选一）────────────────
        sname = ASR_SMALL_REPO.split("/")[-1]
        sdst = os.path.join(models, sname)
        sbad = verify_model(sdst) if os.path.isdir(sdst) else "未安装"
        if not sbad:
            log("      %s 已就绪" % sname)
        else:
            log("      %s：%s → 开始下载（可选）" % (sname, sbad))
            fetch_repo(ASR_SMALL_REPO, sdst)
            sbad2 = verify_model(sdst, ASR_SMALL_REPO)
            if sbad2:
                log("      %s 不完整（%s）—— 面板上暂时选不了 0.6B" % (sname, sbad2))
            else:
                log("      %s 完成" % sname)

    log("\n[6/6] 集成…")
    if a.no_menu:
        log("      Resolve 菜单：未安装（--no-menu）")
    else:
        log("      Resolve 菜单：%s"
            % ("已安装" if install_menu(base, alias) else "未安装（缺 VoiceSwap.lua 或没有管理员权限）"))
    if not a.no_autostart:
        log("      开机自启：%s" % ("已设置" if install_autostart(base, alias) else "跳过（缺 runtime）"))

    log("\n完成。")
    log("  程序：%s" % base)
    log("  运行时：%s" % runtime)
    log("  模型：%s" % models)
    log("  下一步：重启 Resolve → 工作区 → 脚本 → VoiceSwap")
    return 0


if __name__ == "__main__":
    sys.exit(main())
