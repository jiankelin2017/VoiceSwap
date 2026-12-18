"""
Qwen3-ASR 字幕生成工具（独立版）
=================================
基于 Qwen3-ASR-1.7B + Qwen3-ForcedAligner-0.6B 的本地字幕生成工具。

特点：
- 不依赖 DaVinci Resolve，任何软件都能用
- 图形界面，拖拽文件即可
- GPU 加速（RTX 50 系列 / 任意 CUDA 卡）
- 全本地运行，音频不上传

技术栈：
- 语音识别：Qwen3ASRForConditionalGeneration
- 时间对齐：Qwen3ASRForTokenClassification（与 ASR 同架构）
- 语音活动检测：silero-vad（装了就用）或自适应噪声底的能量阈值
"""

import os
import re
import sys
import json
import math
import time
import subprocess
import unicodedata
import tempfile
import uuid
from pathlib import Path

# ── 路径配置 ──────────────────────────────────────────────────────────
# 优先级：环境变量 VOICESWAP_MODELS > paths.json 的 models > <根>\models > core\models
# paths.json 由安装器写入；没有它时按相对位置推导，源码目录也能直接跑。
_HERE_DIR = Path(__file__).resolve().parent


def _load_paths():
    try:
        with open(_HERE_DIR / "paths.json", "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


PATHS = _load_paths()
_ROOT_DIR = Path(PATHS["root"]) if PATHS.get("root") else _HERE_DIR.parent


def _model_dirs():
    out = []
    env = os.environ.get("VOICESWAP_MODELS")
    if env:
        out.append(Path(env))
    if PATHS.get("models"):
        out.append(Path(PATHS["models"]))
    out.append(_ROOT_DIR / "models")      # 安装布局：<根>\models
    out.append(_HERE_DIR / "models")      # 源码布局：core\models
    seen, uniq = set(), []
    for d in out:
        k = str(d).lower()
        if k not in seen:
            seen.add(k)
            uniq.append(d)
    return uniq


_MODEL_DIRS = _model_dirs()

# ── 是否启用 ForcedAligner 词语级时间对齐 ──────────────────────────────
# ★ 开启后，字幕时间戳由 Qwen3-ForcedAligner 做「词语级」对齐，取代原先
#   按字数比例估算的做法（distribute_timing）。
#   代价：加载多占约 2.5GB 显存、首次多 6~7 秒。
#   兼容性：只有 ALIGNER_LANGS 里列的语言能做对齐；遇到不支持的语种、
#   模型缺失、加载失败，或对齐质量不达标且重试无效时，一律自动降级回
#   按字数比例估算 —— 功能不会中断，只是精度回到老水平。
USE_ALIGNER = True

# ── 性能：对齐器放 GPU 还是 CPU ───────────────────────────────────────
# ★ 默认放 GPU。这条结论被实测推翻过两次，别再凭直觉改回去。
#   8 GB 卡上三方同时要显存 —— Resolve 自己常驻约 3.4~5.6 GB、ASR 1.7B 约
#   3.9 GB、对齐器 0.6B 再要约 1.75 GB，合计超过物理显存。Windows WDDM
#   装不下就把一部分显存换到系统内存（实测【共享显存】345 MB → 2600+ MB）。
#   最初据此认定「换页让 ASR 慢 1.36 倍」，把对齐器搬去 CPU —— 结果更慢。
#
# ★ 实测（真实素材切片 300 秒 / 34 段 / 12 段需对齐；整条管线端到端跑，
#   每个配置独立进程，ASR 与对齐分别计时，3 轮交错取中位）：
#     配置                    总耗时      ASR       对齐
#     1.7B + 对齐器在 GPU       79.3 s   73.7 s    5.3 s
#     1.7B + 对齐器在 CPU      230.5 s   73.7 s  149.2 s
#     0.6B + 对齐器在 GPU       66.8 s   61.2 s    1.5 s
#   → 对齐器搬去 CPU，慢的是【对齐本身】（5.3 → 149.2 秒，28 倍），
#     ASR 一点没变快（两行都是 73.7 秒）。搬去 CPU 救不了场。
#   → 为什么换页没拖慢 ASR：WDDM 换出去的是「冷」的对齐器权重，
#     ASR 的热权重一直留在显存里，ASR 照常跑。
#   → 同一配置的轮间波动很大（48~128 秒），这台机器上 Resolve 的后台
#     活动、功耗状态都会影响吞吐 —— 所以只能看中位数，别拿单次下结论。
#
# ★ 换设备不影响结果：词级时间戳逐词【完全一致】（实测最大差 0.000 s，
#   文本一致，非零时长词数相同），"词级时间戳是契约"这条没被破坏。
#
#   · "gpu"  —— 对齐器在 GPU（默认）。实测最快。
#   · "cpu"  —— 对齐器在 CPU。整条识别慢约 2.9 倍；只在显存实在不够、
#              又必须把显卡让给别的事时才用。
#   · "auto" —— 有 CUDA 就 GPU，没有就 CPU。
#     ★ 不用「空闲显存够不够」来判断：实测那样判断会在 8 GB 卡上挑到 CPU，
#       正好选中慢 2.9 倍的那一边。
ALIGN_DEVICE = "gpu"

# ForcedAligner 支持的语言（对应 transformers 的 FORCED_ALIGNER_LANGUAGES）
ALIGNER_LANGS = frozenset({
    "Chinese", "English", "Cantonese", "French", "German",
    "Italian", "Japanese", "Korean", "Portuguese", "Russian", "Spanish",
})

# ── 性能：短片段不做词语级对齐 ────────────────────────────────────────
# 0.6B 对齐器对【每个】片段都要跑一遍 forward。实测 47 分钟素材 309 段，
# 对齐占了总耗时的三成以上；而几秒钟的短片段用「按字数比例估时」落地
# 没有区别（Resolve 本来就会重新分段）。开启后只有长片段才调对齐器。
#   · 片段时长 ≥ ALIGN_MIN_SEG_SEC  → 对齐
#   · 或文本长度 ≥ ALIGN_MIN_CHARS  → 对齐
# 想要恢复旧行为（全部对齐），把 ALIGN_ON_DEMAND 设 False。
ALIGN_ON_DEMAND = True
ALIGN_MIN_SEG_SEC = 8.0
ALIGN_MIN_CHARS = 40

# ── 性能：批量识别（一次 generate 处理多段）──────────────────────────
# ★ 微基准（真实素材 8 段，时长 5~17 秒，文本逐字一致）：
#     单段串行    0.97 s/段
#     批量 2 段   0.42 s/段
#     批量 4 段   0.21 s/段   ← 快 4.6 倍
#     批量 8 段   0.43 s/段   ← 批次里最长的那段说了算，不是越多越好
#   瓶颈在"逐 token 解码的每步开销"：单段生成时显卡功耗只有 30~64 W，
#   远没跑满（这张卡能到 150 W+），一次喂 4 段就把这些开销摊掉了。
#
# ★ 整管线实测（真实素材 300 秒切片 / 28 段，ASR 部分）：
#     逐段串行        25.1 s
#     批量 4（按长度排序）10.0 s  ← 快 2.5 倍
#     批量 4（不排序）  15.0 s  ← 排序省下 1/3（批内要补齐到最长的那段）
#     批量 8（按长度排序） 9.6 s
#   端到端（含对齐）29.2 s → 14.3 s，快 2.0 倍（对齐部分不随批量变快）。
#
# ★ 文字差异：批量与逐段【不是逐字一致】，28 段里有 1~2 段会差一两个字 ——
#   差的都是模型本来就两可的地方（同音字「他/它」、感叹号 vs 逗号、引号位置），
#   不是截断、不是乱码，长度完全相同。批内怎么搭配会改变补齐后的数值，
#   于是这类两可处会换一边选。asr_batch=1 走原来的单段路径，结果与改造前一致。
#
# ★ 批量必须带 language 预填（跟单段路径完全一致）：不带预填时模型要
#   自己吐 "language xx<asr_text>" 前缀，实测会提前 EOS、文本被截短。
ASR_BATCH = 4

# ── 性能：生成长度按音频时长封顶 ──────────────────────────────────────
# 原来写死 max_new_tokens=1024。一个 0.85 秒的退化片段可以一路生成到 1024，
# 实测一次「拆分重试」就烧掉 68 秒（占整条素材的 19%）。
# 按「每秒语音最多出多少 token」封顶，正常片段完全不受影响。
MAX_TOKENS_PER_SEC = 12
MAX_TOKENS_BASE = 64

# ── 性能：单片段（含拆分重试）的时间预算 ──────────────────────────────
# 超过预算就不再拆分重试，直接降级为比例估算：宁可这一段时间轴粗一点，
# 也不让一个坏片段拖垮整条素材。
SEG_TIME_BUDGET_SEC = 12.0

# 界面上的「自动识别」。★ 必须规范化为 None：transformers 的
# resolve_language() 只接受语言代码或全名，传字符串 "Auto" 会直接抛
# ValueError（"Unsupported language: 'Auto'"）。
_AUTO_LANGS = frozenset({"auto", "自动", "自动识别", "自动检测"})


def normalize_language(lang):
    """把界面传来的语言值规范化；「自动识别」返回 None，交给模型自行检测。"""
    if lang is None:
        return None
    s = str(lang).strip()
    if not s or s.lower() in _AUTO_LANGS:
        return None
    return s


def _find_model(name):
    for d in _MODEL_DIRS:
        p = d / name
        if p.exists():
            return p
    return _MODEL_DIRS[0] / name


# ★ 默认用 0.6B（2026-12-12 改）：这张 8 GB 卡上实测
#   1.7B + 0.6B 对齐器加载完占 8123 MB / 8151 MB（99.7%），只剩 28 MB，
#   加上 Resolve 常驻必然触发 WDDM 换页；
#   0.6B + 对齐器只占 4338 MB（53%），还剩 3.8 GB，而且 ASR 还快约 1.2 倍
#   （300 秒切片受控对照：61.2 s vs 73.7 s）。
#   要更准就在面板里切回 1.7B。
DEFAULT_ASR = "Qwen3-ASR-0.6B-hf"
# ★ 兜底：0.6B 在安装器里是【可选下载】（失败不阻断安装），
#   没下上的机器必须自动回落 1.7B，不能因为改默认就把工具弄挂。
FALLBACK_ASR = "Qwen3-ASR-1.7B-hf"
DEFAULT_ALIGNER = "Qwen3-ForcedAligner-0.6B-hf"

# ── 识别模型二选一（1.7B / 0.6B）────────────────────────────────────
# ★ 为什么要有这个选择：
#   1.7B（Qwen3-ASR-1.7B-hf）准，显存约 3.9 GB，慢；
#   0.6B（Qwen3-ASR-0.6B-hf）快得多，显存只要约 1.4 GB，准确率略低。
#   8 GB 卡上还有一层：1.7B + 0.6B 对齐器 = 5.6 GB，加上 Resolve 常驻的
#   3.4~4.5 GB 就超了物理显存 → Windows WDDM 开始换页，之后每次 forward
#   都要走 PCIe 搬权重，识别会明显变慢。
#   换成 0.6B 后两个模型加起来约 3 GB，不再触发换页 —— 慢的根因没了。
ASR_MODEL_CHOICES = {
    "1.7b": "Qwen3-ASR-1.7B-hf",
    "0.6b": "Qwen3-ASR-0.6B-hf",
}


def normalize_asr_choice(value):
    """把 "1.7B" / "0.6b" 这类写法规范成 "1.7b" / "0.6b"；认不出返回 None。

    ★ 为什么容忍这么多写法：面板、config.json、手改配置都可能出现
      "1.7B" / "1.7b" / "0.6B" / "0.6b"。认不出来就当"没指定"，
      绝不因为一个字符串写法就把整个识别搞挂。
    """
    s = str(value or "").strip().lower()
    for ch in (".", " ", "-", "_"):
        s = s.replace(ch, "")
    if s in ("17b", "17", "1700m"):
        return "1.7b"
    if s in ("06b", "06", "600m"):
        return "0.6b"
    return None


def list_asr_models(base_dir=None):
    """列出可用的 ASR 模型目录（排除 Aligner）"""
    out = []
    dirs = [Path(base_dir)] if base_dir else _MODEL_DIRS
    seen = set()
    for d in dirs:
        if not d.exists():
            continue
        for p in sorted(d.iterdir()):
            if not p.is_dir() or p.name in seen:
                continue
            if not (p / "config.json").exists():
                continue
            low = p.name.lower()
            if "aligner" in low:
                continue
            seen.add(p.name)
            out.append(p)
    return out


def find_aligner(asr_path=None):
    """找配对的时间对齐模型：优先同目录，其次全局搜索"""
    candidates = []
    if asr_path:
        candidates.append(Path(asr_path).parent)
    candidates.extend(_MODEL_DIRS)
    for d in candidates:
        if not d.exists():
            continue
        for p in sorted(d.iterdir()):
            if p.is_dir() and "aligner" in p.name.lower() and (p / "config.json").exists():
                return p
    return _MODEL_DIRS[0] / DEFAULT_ALIGNER


def check_asr_dir(path):
    """校验「自定义模型路径」能不能用，返回 (ok, 人话原因)。

    ★ 为什么单独抽出来：以前路径不对时 resolve_models 直接【静默回退】到
      默认模型，日志一个字都不说。用户填了 D:\\models\\Qwen3-ASR-1.7B-hf，
      界面回显也显示这个路径，结果跑的其实还是 0.6B —— 跟「字数限制永远
      12」是同一类"看着生效其实没有"的坑。现在把原因说清楚。
    """
    p = (path or "").strip()
    if not p:
        return (False, "留空")
    try:
        cand = Path(p)
    except Exception:
        return (False, "路径格式不对：%s" % p)
    if not cand.exists():
        return (False, "路径不存在：%s" % p)
    if not cand.is_dir():
        return (False, "不是文件夹（要给模型目录，不是文件）：%s" % p)
    if not (cand / "config.json").exists():
        return (False, "目录里没有 config.json，不是有效的模型目录：%s" % p)
    return (True, "")


def resolve_models(asr_override=None):
    """解析出实际使用的 (ASR 模型, Aligner 模型)

    asr_override 有三种写法：
      · 空 → 默认 0.6B（没下载 0.6B 时自动回落 1.7B）
      · "0.6b" / "1.7b" → 两个规格二选一（面板与 config.json 都走这条）
      · 一个目录路径 → 自定义模型目录（老行为不变）
    自定义路径无效时**回退默认模型**。是否回退由 check_asr_dir() 判定，
    调用方（Engine / bridge）负责把它讲给用户听。
    """
    asr = None
    spec = str(asr_override or "").strip()
    choice = normalize_asr_choice(spec)
    if choice:
        # 规格二选一：目录不存在就留给调用方回退（它要把原因讲给用户听）
        name = ASR_MODEL_CHOICES.get(choice)
        if name:
            cand = _find_model(name)
            if cand.exists():
                asr = cand
    elif spec:
        ok, _why = check_asr_dir(spec)
        if ok:
            asr = Path(spec)
    if asr is None:
        asr = _find_model(DEFAULT_ASR)
        if not asr.exists():
            # 0.6B 是可选下载 —— 没下上就用 1.7B 顶上，不能让工具起不来
            asr = _find_model(FALLBACK_ASR)
    return asr, find_aligner(asr)


ASR_MODEL = _find_model(DEFAULT_ASR)
if not ASR_MODEL.exists():
    ASR_MODEL = _find_model(FALLBACK_ASR)
ALIGNER_MODEL = _find_model(DEFAULT_ALIGNER)

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".flv", ".wmv", ".mpg", ".mpeg", ".webm", ".ts"}

LANGUAGES = {
    "Chinese": "中文", "English": "English", "Auto": "自动识别",
    "Cantonese": "粤语", "Japanese": "日语", "Korean": "韩语",
    "French": "Français", "German": "Deutsch", "Spanish": "Español",
    "Russian": "Русский", "Italian": "Italiano", "Portuguese": "Português",
}


# ── 音频加载 ────────────────────────────────────────────────────────────
def _tmp_wav_path():
    """提取音频时用的临时 wav 放哪。

    ★ 优先放 <根>\\data\\cache\\tmp，不要只放 %TEMP%：
      两小时的素材转出来是几百 MB 的 wav，用户中途点取消 / 进程被任务管理器
      杀掉时 finally 不会执行，文件就永远留在 C 盘用户临时目录里。攒几次
      C 盘就红了（这正是"插件在我 C 盘留垃圾"的典型来源）。
      放进 data\\cache 后，它跟别的缓存同进同退：用户清缓存、重装、卸载都
      能干净带走，而且和 C 盘容量无关。
    ★ 没有 paths.json 的开发机退回引擎\\rt\\cache\\tmp；连这个都建不出来
      （只读目录）才退回 %TEMP%，保证功能不会因为清理策略而失败。
    """
    name = "qwen3asr_%d.wav" % os.getpid()
    cands = []
    if PATHS.get("cache"):
        cands.append(Path(PATHS["cache"]) / "tmp")
    cands.append(_HERE_DIR / "rt" / "cache" / "tmp")
    for d in cands:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        # 顺手扫掉上次被杀掉的进程留下的同名前缀文件（超过 1 小时的）
        try:
            import time as _t
            for old in d.glob("qwen3asr_*.wav"):
                if old.name == name:
                    continue
                try:
                    if _t.time() - old.stat().st_mtime > 3600:
                        old.unlink()
                except OSError:
                    pass
        except Exception:
            pass
        return d / name
    return Path(tempfile.gettempdir()) / name


# ── 重采样 ────────────────────────────────────────────────────────────
# ★★ 2.0.5 整改（P0）：原来用 np.interp + 两条全长 float64 索引做 48k→16k。
#   两个问题：
#     ① 内存：np.arange/linspace 各是一条与素材等长的 float64。1 小时 48k
#        = 1.73 亿点，光索引就 2×1.38 GB，加中间结果峰值接近 5 GB；
#     ② 质量：线性插值没有低通，8k 以上的齿音/嘶声会折返进 0–8k 语音带。
#   现在：整数比降采样（48k→16k 就是 3:1）走「Kaiser 窗 sinc 低通 + 抽取」，
#   分块处理，内存只与块大小有关；非整数比退化为「先低通再分块线性插值」。
#   scipy 在运行时里不保证存在，所以只用 numpy。
def _fir_lowpass(ratio, taps=33):
    """截止到 1/ratio 的 Kaiser 窗 sinc 低通（归一化到 Nyquist=1）。"""
    import numpy as np
    n = np.arange(taps, dtype=np.float64) - (taps - 1) / 2.0
    h = np.sinc(n / ratio) * np.kaiser(taps, 6.0)
    s = h.sum()
    if not s:
        return np.ones(1, dtype=np.float32)
    return (h / s).astype(np.float32)


def _interp_chunks(data, ratio):
    """分块线性插值（ratio = 输出采样率 / 输入采样率），内存 O(块)。"""
    import numpy as np
    n_out = max(1, int(round(len(data) * ratio)))
    out = np.empty(n_out, dtype=np.float32)
    chunk = 1 << 18
    last = len(data) - 1
    for s in range(0, n_out, chunk):
        e = min(s + chunk, n_out)
        pos = np.arange(s, e, dtype=np.float64) / ratio
        np.clip(pos, 0.0, float(last), out=pos)
        i0 = pos.astype(np.int64)
        frac = (pos - i0).astype(np.float32)
        i1 = np.minimum(i0 + 1, last)
        out[s:e] = data[i0] * (1.0 - frac) + data[i1] * frac
    return out


def _lowpass_all(data, ratio):
    """整段低通（分块 overlap），供非整数比降采样前置使用。"""
    import numpy as np
    h = _fir_lowpass(ratio)
    pad = len(h) // 2
    out = np.empty_like(data)
    chunk = 1 << 18
    n = len(data)
    for s in range(0, n, chunk):
        e = min(s + chunk, n)
        a = max(0, s - pad)
        b = min(n, e + pad)
        conv = np.convolve(data[a:b], h, mode="same")
        out[s:e] = conv[(s - a):(s - a) + (e - s)]
    return out


def _decimate_int(data, step):
    """整数抽取：低通后每 step 个取一个（48k→16k 走这条），内存 O(输出)。"""
    import numpy as np
    h = _fir_lowpass(step)
    pad = len(h) // 2
    n_out = max(1, len(data) // step)
    out = np.empty(n_out, dtype=np.float32)
    chunk = 1 << 18
    for s in range(0, n_out, chunk):
        e = min(s + chunk, n_out)
        i0 = s * step
        base = max(0, i0 - pad)
        i1 = min(len(data), (e - 1) * step + pad + 1)
        conv = np.convolve(data[base:i1], h, mode="same")
        idx = np.arange(s, e, dtype=np.int64) * step - base
        out[s:e] = conv[idx]
    return out


def _resample_audio(data, sr_in, sr_out):
    import numpy as np

    data = np.asarray(data, dtype=np.float32)
    if sr_in == sr_out or data.size == 0:
        return data

    # 升采样不需要低通，直接分块插值
    if sr_out > sr_in:
        return _interp_chunks(data, float(sr_out) / float(sr_in))

    step = int(round(float(sr_in) / float(sr_out)))
    if step >= 2 and abs(sr_in - sr_out * step) < 0.5:
        return _decimate_int(data, step)

    return _interp_chunks(_lowpass_all(data, float(sr_in) / float(sr_out)),
                          float(sr_out) / float(sr_in))


def _find_ffmpeg():
    """定位 ffmpeg 可执行文件。

    顺序：环境变量 → imageio_ffmpeg.get_ffmpeg_exe() → 直接扫包内 binaries。
    第三层是必要的：get_ffmpeg_exe() 内部用 _is_valid_exe() 试跑一次
    `ffmpeg -version`，在无控制台的守护进程里偶发失败，会让整条素材报
    “No ffmpeg exe could be found”，但二进制其实就在包里。
    """
    env = (os.environ.get("IMAGEIO_FFMPEG_EXE") or "").strip()
    if env and os.path.isfile(env):
        return env
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    try:
        import imageio_ffmpeg as _iio
        base = Path(_iio.__file__).resolve().parent / "binaries"
        for pat in ("ffmpeg*.exe", "ffmpeg*"):
            for c in sorted(base.glob(pat)):
                if c.is_file():
                    return str(c)
    except Exception:
        pass
    raise RuntimeError("找不到 ffmpeg 可执行文件：环境变量、imageio_ffmpeg 与包内 binaries 均无")


def extract_audio(path, sr=16000):
    """从视频/音频提取单声道 16k 波形"""
    import soundfile as sf

    ext = Path(path).suffix.lower()
    if ext in VIDEO_EXT or ext not in {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus"}:
        try:
            exe = _find_ffmpeg()

            def _run_ffmpeg(hidden):
                # ★ 守护进程跑在 pythonw 里（没有控制台），ffmpeg 是控制台程序：
                #   不隐藏的话每识别一条素材就闪一下黑窗口。
                si, flags = None, 0
                if hidden and os.name == "nt":
                    si = subprocess.STARTUPINFO()
                    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    si.wShowWindow = 0          # SW_HIDE
                    flags = 0x08000000          # CREATE_NO_WINDOW
                # ★ 直接管道输出 s16le（与旧临时 WAV 的 pcm_s16le 数值一致），
                #   不再落盘临时 WAV 再读回，省一次磁盘写+读和临时文件清理。
                return subprocess.run(
                    [exe, "-v", "error", "-nostdin", "-i", str(path), "-vn",
                     "-ac", "1", "-ar", str(sr),
                     "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"],
                    capture_output=True, check=True, timeout=1800,
                    startupinfo=si, creationflags=flags
                )

            # ★ timeout：损坏/卡死的文件会让 ffmpeg 永久挂住，守护进程跟着卡死
            try:
                try:
                    proc = _run_ffmpeg(True)
                except subprocess.CalledProcessError:
                    # ★ 某些环境（无控制台的 pythonw + CREATE_NO_WINDOW）下 ffmpeg
                    #   会立即退出且 stderr 为空。去掉隐藏参数重试一次，成功就继续；
                    #   仍失败才把真实返回码与 stderr 带到上层。
                    proc = _run_ffmpeg(False)
                import numpy as np
                raw = proc.stdout or b""
                if len(raw) & 1:
                    raw = raw[:len(raw) - 1]
                data = np.frombuffer(raw, dtype="<i2").astype(np.float32)
                if len(data):
                    data /= 32768.0
                return data, sr
            finally:
                pass
        except subprocess.TimeoutExpired:
            raise RuntimeError("ffmpeg 提取音频超时（>30 分钟）：%s" % path)
        except subprocess.CalledProcessError as e:
            # ★ 原来是 except: pass，然后 fallthrough 去 sf.read(视频文件)，
            #   报出来的是"soundfile 打不开 .mp4"这种误导信息。真实原因
            #   （ffmpeg 不在 / 解码失败 / 磁盘满）必须带到上层。
            tail = (e.stderr or b"")[-400:]
            if isinstance(tail, bytes):
                tail = tail.decode("utf-8", "replace")
            # ★ 出错时把判断依据一起带出来：只报 rc= 和路径，遇到
            #   「文件明明在、手动跑 ffmpeg 又能过」这种情况就只能猜。
            #   这几项足够区分"路径不对"和"环境不允许读"：
            #     exists   文件此刻还在不在
            #     cwd      守护进程的工作目录（相对路径就看它）
            #     size     0 字节 = 文件正在被别处重写
            try:
                _sz = os.path.getsize(path)
            except OSError:
                _sz = -1
            diag = ("exists=%s size=%s cwd=%s len(path)=%d"
                    % (os.path.exists(path), _sz, os.getcwd(), len(str(path))))
            raise RuntimeError("ffmpeg 提取音频失败（rc=%s）：%s\n%s\n%s"
                               % (e.returncode, path, diag, tail.strip()))
        except Exception as e:
            # imageio_ffmpeg 缺失之类：也别静默，明确失败原因
            raise RuntimeError("音频提取失败（%s）：%s: %s"
                               % (path, type(e).__name__, e))

    data, file_sr = sf.read(str(path), dtype="float32", always_2d=False)
    if data.ndim > 1:
        data = data.mean(axis=1)
    if file_sr != sr:
        data = _resample_audio(data, file_sr, sr)
    return data, sr


# ── 语音活动检测（能量 + 过零率，无需额外依赖）────────────────────────────
def _valley_cut(energy, voiced, lo, hi, ideal, win, search=3.0, min_seg=2.0):
    """在 ideal ± search 秒内找「谷点」下刀，返回切点秒数；找不到返回 ideal

    为什么不在 ideal 处硬切：理想切点往往落在词语中间，硬切会把一个词
    拦腰截断，后半窗识别出来是个残词。谷点（能量局部最小、且最好落在
    非语音帧上）基本都在词间停顿里，切过去前后两窗都能识别完整。
    """
    import numpy as np

    a = max(int((lo + min_seg) / win), int((ideal - search) / win), 0)
    b = min(int((hi - min_seg) / win), int((ideal + search) / win),
            len(energy) - 1)
    if b <= a:
        return ideal
    seg_e = energy[a:b + 1]
    unvoiced = np.where(~voiced[a:b + 1])[0]
    # 非语音帧里挑能量最低的；一个都没有（整窗都在说话）就挑全局最低
    cand = unvoiced if len(unvoiced) else np.arange(len(seg_e))
    best = cand[int(np.argmin(seg_e[cand]))]
    pos = (a + best) * win
    return min(max(pos, lo + min_seg), hi - min_seg)


def _median3(x):
    """3 点中值平滑：去掉能量序列里的单帧毛刺（爆音、点击声）。

    只用来算阈值和判语音，不改动原始波形，所以不会影响识别。
    """
    import numpy as np

    if len(x) < 3:
        return x
    p = np.pad(x, 1, mode="edge")
    return np.median(np.stack([p[:-2], p[1:-1], p[2:]]), axis=0)


# silero-vad 模型只加载一次（首次约 0.3~1 秒），失败也记下来不再重试
_SILERO = {"model": None, "tried": False}


def silero_available():
    return _SILERO["model"] is not None


def _silero_segments(audio, sr, max_len, min_gap, pad, min_speech):
    """用 silero-vad 切分；不可用/出错返回 None（调用方自动回退能量法）。

    ★ 为什么是"可选"而不是"必须"：
      silero-vad 是个独立 pip 包（自带模型文件，不联网）。安装器会把它和
      numpy / soundfile / transformers 一起装进 runtime 并做导入校验；但用
      `--skip-runtime` / `--skip-torch` 复用现成运行时、或手工搭的环境里可能
      没有。所以做成「装了就用、没装就回退能量法」，两条路都不影响主流程。
    """
    if not _SILERO["tried"]:
        _SILERO["tried"] = True
        try:
            from silero_vad import load_silero_vad
            _SILERO["model"] = load_silero_vad()
        except Exception:
            _SILERO["model"] = None
    model = _SILERO["model"]
    if model is None:
        return None
    try:
        import numpy as np
        import torch
        from silero_vad import get_speech_timestamps

        wav = torch.from_numpy(np.asarray(audio, dtype="float32"))
        ts = get_speech_timestamps(
            wav, model, sampling_rate=sr, return_seconds=True,
            max_speech_duration_s=max_len,
            min_silence_duration_ms=int(min_gap * 1000),
            speech_pad_ms=int(pad * 1000),
        )
        out = [(float(x["start"]), float(x["end"])) for x in (ts or [])
               if float(x["end"]) - float(x["start"]) >= min_speech]
        return out or None
    except Exception:
        return None


def detect_speech(audio, sr, win_ms=30, thresh_ratio=0.08, min_speech=0.6,
                  min_gap=0.6, pad=0.5, max_len=35.0, hang=0.20,
                  use_silero=True):
    """语音活动检测，返回 [(start_sec, end_sec), ...]

    ★ v2.0.0 起两条路径，优先 silero：
      ① silero-vad（如果环境里装了 silero-vad 包）—— 神经网络 VAD，
         对背景音乐、空调声、键盘声这类非平稳噪声远好于能量阈值。
         包自带模型文件，不联网，符合「音频不上传」的定位。
         没装就静默回退，不影响任何功能。
      ② 能量阈值（兜底，零依赖）—— v2.0.0 重写为【自适应噪声底】：
         · 噪声底 = 能量的 15 分位，而不是拿 95 分位当"峰值"再乘固定比例。
           老写法在噪声大的素材上阈值偏低（把噪声当语音，切出大量碎片），
           在安静素材里又偏高（漏掉轻声字）。
         · 阈值 = 噪声底 + max(噪声底 × 1.5, (语音参考 − 噪声底) × 0.12)，
           两头都夹住，噪声再大也不会把整段判成语音。
         · 能量先做 3 点中值平滑，去掉单帧毛刺。
         · 语音段向后延 hang 秒（尾音保持），避免一个词被中间的弱音节切断。

    参数偏保守：宁可把静音也包进来，也不要把一句话切断
    （Qwen3-ASR 需要足够上下文，断得太碎识别质量会下降）。

    ★ 超长片段不按 max_len 硬切，而是在理想切点附近找【谷点】下刀
      （见 _valley_cut）；pad 0.5s、上限 35s，给模型更多上下文。
    """
    import numpy as np

    if use_silero:
        segs = _silero_segments(audio, sr, max_len, min_gap, pad, min_speech)
        if segs:
            return segs

    win = int(sr * win_ms / 1000)
    if len(audio) < win:
        return [(0.0, len(audio) / sr)]

    n = len(audio) // win
    frames = audio[: n * win].reshape(n, win)
    # ★ 分块算能量：原来 (frames ** 2) 会给整段音频建一份同样大的临时数组
    #   （47 分钟 = 4512 万采样 → float32 临时 172.6 MB；两小时就是 440 MB）。
    #   分块后峰值降到 15.8 MB，而每行算的还是同一个 mean，数值逐位相同
    #   （实测最大差 0），耗时不变。
    energy = np.empty(n, dtype=np.float32)
    step = max(1, int(4e6 // max(1, win)))
    for _s0 in range(0, n, step):
        _blk = frames[_s0:_s0 + step]
        energy[_s0:_s0 + step] = np.sqrt((_blk ** 2).mean(axis=1) + 1e-12)

    peak = float(np.percentile(energy, 95))
    if peak <= 1e-6:
        # ★ v4.8.23：整段数字静音【不要】交给模型 —— 它会对静音硬编出
        #   "嗯。"这类字幕（实测 10 秒全零音频 → 2 条"嗯。"）。
        #   这里返回空 = 上游报"未识别到语音内容"，而不是伪造字幕。
        return []

    # ── 自适应噪声底 ──
    energy_s = _median3(energy)
    noise = float(np.percentile(energy_s, 15))
    ref = float(np.percentile(energy_s, 90))
    # 阈值 = clamp(语音参考 × 0.12, 噪声底 × 1.6, 语音参考 × 0.5)
    #   · 下界 噪声底×1.6：噪声再大，阈值也要压住噪声，否则整段都算语音
    #   · 上界 语音参考×0.5：再高就会把轻声说话整段吞掉
    lo = noise * 1.6
    hi = ref * 0.5
    if hi <= lo:
        # 信噪比低于约 1.6:1，能量法已经分不开语音和噪声。
        # 这时候不要硬切（切出来的全是碎片），整段交给模型更稳。
        # ★ v4.8.23 但先卡一道绝对电平：连 -45 dBFS 都不到的"声音"是
        #   底噪/空调声，交给模型只会换来幻觉字幕。
        if 20.0 * np.log10(max(ref, 1e-12)) < -45.0:
            return []
        return [(0.0, len(audio) / sr)]
    thresh = min(max(ref * 0.12, lo), hi)
    thresh = max(thresh, 1e-4)
    voiced = energy_s > thresh

    # ── 尾音保持：把每个语音段向后延 hang 秒 ──
    hang_frames = max(1, int(hang * sr / win))
    if hang_frames > 1:
        idx = np.where(voiced)[0]
        for i in idx:
            voiced[i: i + hang_frames] = True

    segs, i = [], 0
    while i < n:
        if voiced[i]:
            j = i
            while j < n and voiced[j]:
                j += 1
            segs.append([i * win / sr, j * win / sr])
            i = j
        else:
            i += 1

    merged = []
    for s in segs:
        if merged and s[0] - merged[-1][1] < min_gap:
            merged[-1][1] = s[1]
        else:
            merged.append(s)

    # 超长片段再切开：谷点切分（保留 pad 重叠上下文，避免边界截词）
    final = []
    for s, e in merged:
        if e - s <= max_len:
            final.append([s, e])
            continue
        cur = s
        while cur < e:
            nxt = min(e, cur + max_len)
            if nxt < e:   # 尾巴上不足一个窗长时剩下的全拿走，不再找谷点
                nxt = _valley_cut(energy_s, voiced, cur, e, nxt, win)
            final.append([cur, nxt])
            cur = nxt

    # ── padding：前后各扩 pad 秒，但【绝不允许和相邻片段重叠】──
    # ★★ v1.28 的坑：min_gap=0.6、pad=0.5，两段静音间隔只要在 0.6~1.0 秒之间
    #    （正常说话的停顿大量落在这个区间），各扩 0.5 秒后就会重叠 0.1~0.4 秒。
    #    重叠区的话被两个片段各识别一次 → 字幕里出现重复句子。
    #    现在把扩展量夹在「中点」以内，天然不会重叠，重叠区的话只属于一段。
    dur = len(audio) / sr
    padded = []
    for k, (s, e) in enumerate(final):
        left = s - pad
        right = e + pad
        if k > 0:
            left = max(left, (final[k - 1][1] + s) / 2.0 + 0.02)
        if k + 1 < len(final):
            right = min(right, (e + final[k + 1][0]) / 2.0 - 0.02)
        left = max(0.0, left)
        right = min(dur, max(right, e))
        padded.append((left, right))

    out = [(s, e) for s, e in padded if e - s >= min_speech]
    return out or [(0.0, len(audio) / sr)]


# ── 断句（按标点和长度切分文本）─────────────────────────────────────────
END_PUNCT = "。！？!?；;…"
PAUSE_PUNCT = "，,、：:"
# 收尾引号 / 括号 —— 口语里常用引号或书名号把整句包起来，
# 句末标点之后往往还剩一个收尾符号，去标点时要连带吃掉。
CLOSERS = "”’」』）】》〉」\"']"
TRAIL_PUNCT = END_PUNCT + PAUSE_PUNCT + CLOSERS


def _dw(s):
    """显示宽度：CJK 全角字符算 2 列，其余算 1 列

    字幕行宽要看【占多少列】而不是【多少个字符】：同样 12 个单位，
    汉字占 24 列、英文只占 12 列。界面上的「每行最多 12 字」按
    12 个汉字的视觉宽度理解，英文因此能放约 24 个字符。
    """
    w = 0
    for ch in s:
        w += 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
    return w


def _is_wide(ch):
    """单个字符是不是全角（CJK 等）。用于判断合并两段时要不要补空格。"""
    return unicodedata.east_asian_width(ch) in ("F", "W")


# 数字 + 常见量词视为整体，断行时不允许拆开（"3.14" 不能变成 "3." + "14"，
# "12 个" 不能变成 "12" + "个"）。单位表覆盖字幕口语里 95% 的场合。
_NUM_UNIT_RE = re.compile(
    r"\d+(?:[.,]\d+)+"                      # 3.14 / 1,000.50
    r"|\d+\s*(?:个|种|条|只|份|秒|分钟|小时|点|次|位|名|块|片|句|字|行"
    r"|年|月|日|天|号|版|集|章|节|段|台|部|首|幅|张|把|件|套|双|对"
    r"|群|批|堆|串|滴|帧|万|亿|元|块|米|公里|斤|公斤|升|度|折)"
    r"|\d+")


def _spans(s):
    """把字符串切成原子：标点 / 数字单位整体 / 其余单字。

    只有原子【边界】才是合法断点，原子内部不断 —— 这是数字保护的实现。
    """
    spans, i, n = [], 0, len(s)
    while i < n:
        ch = s[i]
        if ch in END_PUNCT or ch in PAUSE_PUNCT or ch in CLOSERS:
            spans.append((i, i + 1))
            i += 1
            continue
        m = _NUM_UNIT_RE.match(s, i)
        if m:
            spans.append((i, m.end()))
            i = m.end()
            continue
        spans.append((i, i + 1))
        i += 1
    return spans


def _allowed_cuts(s):
    """合法断点集合：每个原子边界 + 每个标点之后"""
    spans = _spans(s)
    cuts = set()
    for k, (a, b) in enumerate(spans):
        if s[a] in END_PUNCT or s[a] in PAUSE_PUNCT or s[a] in CLOSERS:
            cuts.add(b)
        if k + 1 < len(spans):
            cuts.add(spans[k + 1][0])
    return cuts


# ★ v4.8.23：折行时宁可提前几格，也要落在标点后 —— 这是中文断行最影响
#   观感的一条（实测 28 行里有 8 行切在词中间："大家晚 / 上好。"）。
_WRAP_PUNCT_WINDOW = 10
# 这些字出现在行首最难看（它们是词尾/虚词）
_WRAP_NO_LINE_START = "的了着过们吗呢吧啊呀嘛哦然的"


def _punct_cut_before(s, i, floor):
    """[floor, i) 里最后一个标点之后的位置；没有就 None"""
    for q in range(min(i, len(s)), floor, -1):
        ch = s[q - 1]
        if ch in END_PUNCT or ch in PAUSE_PUNCT or ch in CLOSERS:
            return q
    return None


def _avoid_bad_break(s, p, start, cuts):
    """别把"的/了/们"甩到行首：往回退一格（必须仍是合法断点）"""
    while p < len(s) and s[p] in _WRAP_NO_LINE_START and p - 1 > start and (p - 1) in cuts:
        p -= 1
    return p


def _wrap_line(s, limit, word_cuts=None, keep=False):
    """按显示宽度把一行折到 limit 列以内，优先在【词边界】断，其次标点。

    ★ v4.8.24：加词边界（word_cuts）。断点优先落在强制对齐给出的词边界上，
      实测能消掉「我代 / 表某地」「中秋祝 / 福。」这类词内断开 —— 原来的
      候选断点只有「标点之后」和「原子边界」，而中文的原子边界就是每个单字，
      等于没有任何词语概念。
      词边界由调用方从 words 换算成【本行内的字符下标】传入，算不出来就传 None，
      行为与 4.8.23 完全一致。
    """
    if _dw(s) <= limit:
        return [s]
    cuts = _allowed_cuts(s)
    wcuts = set()
    for c in (word_cuts or ()):
        try:
            c = int(c)
        except (TypeError, ValueError):
            continue
        if 0 < c < len(s):
            wcuts.add(c)
    if wcuts:
        cuts = cuts | wcuts          # 词与词之间天然是合法断点
    lines, start, w, i, n = [], 0, 0, 0, len(s)
    while i < n:
        cw = _dw(s[i])
        if w + cw > limit:
            p = None
            # ① 标点优先（v1.0.1）：中文断行观感上「句读」永远比「词」重要。
            #   实测 24 字档切出「…大家晚 / 上好。」，根因是对齐器把
            #   「大家晚上」当成一个词、词边界排在标点前面；v4.8.23 的注释
            #   写着"宁可提前几格也要落在标点后"，代码顺序却正好相反。
            p = _punct_cut_before(s, i, max(start + 1, i - _WRAP_PUNCT_WINDOW))
            # ② 窗口内没有标点，再退到词边界（窗口内最靠后的那个）
            if p is None and wcuts:
                cand = [c for c in wcuts if start < c <= i]
                if cand:
                    p = max(cand)
            if p is None:
                # ③ 退回原子边界
                p = i
                while p > start and p not in cuts:
                    p -= 1
                # 词边界不做「行首难看字」回退：回退会把词拆开，正是要避免的事
                p = _avoid_bad_break(s, p, start, cuts)
            # ★ v1.0.1：收尾引号/括号不能落在行首（实测切出过
            #   「…扣一波“一」+「”，好不好？」这种断法）。往后挪一格，
            #   让引号留在上一行末尾 —— 宁可这行多占两列，也不要行首一个「”」。
            p_close = p
            while p < n and s[p] in CLOSERS:
                p += 1
            # ★ 收尾符号不能把这一行撑超宽：往后挪完要重新量一次宽度。
            #   以前挪完不管宽度，「他说”」这种收尾引号会把行宽顶到上限之外
            #   （2 字档：上限 4 列，实际 5 列），而 split_sentences 承诺
            #   "严格不超过 max_chars×2 列"。超了就退回原来的断点。
            if p > p_close and _dw(s[start:p]) > limit:
                p = p_close
            if p <= start:            # 一个断点都没有 → 硬切
                # ★ 必须保证 p > start：否则 start 原地不动、s[i] 也不消费，
                #   下一轮状态完全一样 → 死循环、lines 无限增长。
                #   limit >= 2 时 i 必然 > start（w 累加过才会超限），
                #   但 limit <= 0 时第一轮就 i == start，这里兜一下。
                p = max(i, start + 1)
            # ★ v4.8.24：切完只剩标点时，断点前移。
            #   典型场景：8 字档「各位朋友，大家好。」—— 词边界把断点放在「。」前，
            #   于是这行切成「各位朋友，大家好」+「。」，句号单独成行。
            #   前移到「，」之后 → 「各位朋友，」+「大家好。」，两行都不超宽。
            if p < len(s) and not _has_word_char(s[p:]):
                q = _punct_cut_before(s, p, max(start + 1, start))
                if q and start < q < p:
                    p = q
                else:
                    prev = [c for c in cuts if start < c < p]
                    if prev:
                        p = max(prev)
            # ★ keep=True：SRT 用。一个字都不能丢 —— 行首/行尾的空格
            #   被 strip 掉就等于改了文字（实测「与单位 12 个」被吃成
            #   「与单位12 个」）。正文折行保持原来的 strip 行为。
            lines.append(s[start:p] if keep else s[start:p].strip())
            # ★ v4.8.23：断点被"粘到标点"后会退到 i 前面，i 必须跟着退，
            #   否则 p..i 之间的字没进宽度统计 —— 实测会切出 29 字/58 列的行。
            start, i, w = p, p, 0
            continue                 # 从新起点重新计宽
        w += cw
        i += 1
    if start < n:
        lines.append(s[start:] if keep else s[start:].strip())
    return [x for x in lines if x]


def _has_word_char(s):
    """串里有没有"真字"（汉字/字母/数字）。只有标点的串是脏数据。"""
    return any(unicodedata.category(c)[0] in ("L", "N") for c in str(s or ""))


def _flatten_ws(s):
    """把文本里的换行/制表压平。

    ★ 全角字符之间直接去掉（中文换行不留空格），
      两侧都是半角时才补一个空格（英文换行不粘词）。
    """
    s = str(s or "")
    if "\n" not in s and "\r" not in s and "\t" not in s:
        return s
    out = []
    for i, ch in enumerate(s):
        if ch in "\r\n\t":
            prev = s[i - 1] if i else ""
            nxt = s[i + 1] if i + 1 < len(s) else ""
            if prev and nxt and not _is_wide(prev) and not _is_wide(nxt):
                out.append(" ")
            continue
        out.append(ch)
    return "".join(out)


def _word_char_cuts(text, words):
    """把对齐器的词序列换算成 text 里的字符下标断点。

    ★ v4.8.24：折行时优先断在词边界，靠的就是这张表。
      词序列和原文经常差一点（模型改标点、去空格），一旦对不上就
      返回 None —— 宁可退回 4.8.23 的"标点/原子边界"行为，也不要
      拿一串错位的下标去切文本。
    """
    if not words or not text:
        return None
    cuts, pos = set(), 0
    for w in words:
        try:
            wt = str(w[0] or "")
        except (IndexError, TypeError):
            return None
        if not wt:
            continue
        idx = text.find(wt, pos)
        if idx < 0:
            return None
        pos = idx + len(wt)
        cuts.add(pos)
    return cuts or None


def _word_char_cuts_loose(text, words):
    """宽松版：词在 text 里找不到就跳过，不整份放弃。

    给「长条再切」用 —— 那里传进来的 text 只是整句的一个子串，
    严格版（_word_char_cuts）第一个词就匹配不上，只能返回 None。
    """
    if not words or not text:
        return None
    cuts, pos = set(), 0
    for w in words:
        try:
            wt = str(w[0] or "")
        except (IndexError, TypeError):
            continue
        if not wt:
            continue
        idx = text.find(wt, pos)
        if idx < 0:
            continue
        pos = idx + len(wt)
        cuts.add(pos)
    return cuts or None


def split_sentences(text, max_chars=12, min_chars=None, word_cuts=None):
    """把文本切成字幕行，按【显示宽度】严格不超过 max_chars×2 列

    策略：
      1. 按句末标点断句
      2. 超宽的行按显示宽度折行（优先词边界，其次标点/原子边界，数字单位不拆）
      3. 过窄的行与下一行合并 —— 合并后仍不得超宽
      4. 去掉行首标点
      5. 纯标点片段并回前一条（v4.8.24）
    """
    # ★ 先夹住 max_chars：limit = max_chars*2 一旦 <= 0，_wrap_line 里
    #   每个字符的宽度都 > limit，会一路走进"一个断点都没有"的硬切分支，
    #   而那个分支原来不保证指针前进 → 死循环 + lines 无限增长（内存爆掉）。
    #   Lua 的「开始」路径已把字数夹在 4~200，但命令行参数
    #   （`int(argv[4]) if argv[4].isdigit()` 会把 "0" 传成 0）和
    #   args.json 等入口没有夹，这里做最后一道防线。
    try:
        max_chars = max(1, int(max_chars))
    except (TypeError, ValueError):
        max_chars = 12
    if min_chars is None:
        min_chars = max(4, max_chars // 2)
    limit = max_chars * 2
    min_w = min_chars * 2

    # 1) 按句末标点初步断句（超长行也先粗断，交给第 2 步细折）
    #    ★ v4.8.24：同时记下每段在原文里的起始下标，供词边界映射用。
    #      strip 掉的前导空格要算进偏移，否则英文文本的词边界会整体错位。
    raw, buf, buf_start = [], "", 0

    def _push(seg_buf, start_idx):
        seg = seg_buf.strip()
        if seg:
            raw.append((seg, start_idx + (len(seg_buf) - len(seg_buf.lstrip()))))

    for i, ch in enumerate(text):
        if not buf:
            buf_start = i
        buf += ch
        if ch in END_PUNCT:
            _push(buf, buf_start)
            buf = ""
        elif _dw(buf) >= limit * 2:
            _push(buf, buf_start)
            buf = ""
    _push(buf, buf_start)

    # 2) 超宽行按显示宽度折行（有词边界就传给 _wrap_line 优先用）
    chunks = []
    for seg, off in raw:
        if not seg:
            continue
        local = None
        if word_cuts:
            lo, hi = off, off + len(seg)
            local = [c - off for c in word_cuts if lo <= c <= hi]
        chunks.extend(_wrap_line(seg, limit, local))

    # 3) 过窄的合并（合并后仍不得超过 limit）
    merged = []
    for s in chunks:
        if merged:
            prev = merged[-1]
            # ★ 空格分词语言相接时要补一个空格：前面各步都做过 .strip()，
            #   直接相加会把词间空格吃掉 —— "OK." + "Go now." 变成
            #   "OK.Go now."。中文/日文之间不需要空格，所以只在【两侧
            #   都不是全角字符】时才补（全角判定与 _dw 同一套标准）。
            sep = " " if (prev and s
                          and not _is_wide(prev[-1])
                          and not _is_wide(s[0])) else ""
            if _dw(prev) < min_w and _dw(prev) + _dw(sep) + _dw(s) <= limit:
                merged[-1] = prev + sep + s
                continue
        merged.append(s)

    # 4) 去掉行首标点（硬切容易把逗号甩到下一行开头）
    #    ★ v4.8.24：顺手把文本里的换行/制表压平 —— 模型有时把句号吐在
    #      下一行（"...记在心里\n。"），不压平就会带着换行进 SRT，
    #      第 5 步也认不出它是纯标点。
    cleaned = []
    for s in merged:
        s = _flatten_ws(s).lstrip(PAUSE_PUNCT)
        s = s.strip()
        if s:
            cleaned.append(s)

    # 5) ★ v4.8.24：纯标点片段并回前一条。
    #    实测 24 字档 38 条里有 1 条整条只有一个「。」（0.64 秒），
    #    画面上会闪一下空字幕框，导出的 TXT 还会变成「皓月当空，。」双标点。
    #    模型有时把句号单独吐成一个 token，前面第 3 步的合并条件
    #    （前一条宽度 < min_w 才并）拦不住它。
    final = []
    for s in cleaned:
        if final and not _has_word_char(s):
            # ★ 并回前一条要量宽度：以前无条件并，于是
            #   「天气不错啊。」+「，」= 11 列 > 上限 10 列，行就超宽了。
            #   超宽的行到出口会被 refold_overlong_text 按【字符数比例】重切，
            #   对齐器给的词边界时间戳就丢了（10~13 秒被切成 10~11.33/11.33~13）。
            #   前一条放不下时宁可丢掉这个标点，也别把行撑宽 ——
            #   与 merge_punct_only_blocks 的既定做法一致。
            if _dw(final[-1] + s) > limit:
                continue
            final[-1] = final[-1] + s
            continue
        final.append(s)
    return final


def strip_tail_punct(sents):
    """把每句【行尾】的标点连同收尾引号一起去掉，空句直接丢弃。"""
    out = []
    for s in sents:
        s = s.rstrip(TRAIL_PUNCT).strip()
        if s:
            out.append(s)
    return out


# 去标点用的完整集合：句末 + 停顿 + 收尾引号，再加上成对符号与连接符。
# 只在"去除标点符号"开关打开时使用（会把行内标点也删掉）。
# ★ 引号必须【左右都收】。CLOSERS 里只有右引号（” ’ 等），左引号 “ ‘ 不在
#   任何一张表里 —— 实测结果就是「去除标点符号」勾上以后，SRT 里仍残留
#   `“我用示例能吃吗` 这种以左引号开头的行（右引号被删掉了，只剩半边）。
ALL_PUNCT = (TRAIL_PUNCT
             + "“”‘’〝〞﹁﹂｢｣"          # 中英文引号：左右都要
             + "（）()「」『』《》〈〉【】〔〕［］[]{}"
             + "—－–~～·・…、／/\\|`^&*#@$%+=<>￥$")
_DROP_TABLE = str.maketrans("", "", ALL_PUNCT)


def drop_all_punct(sents):
    """把行内行尾的标点全部删掉（保留空格与字母数字）。

    ★ 断句仍然在标点上做（split_sentences 先切好），这里只是最后把标点抹掉，
    所以不会把一整段话糊成一行。
    """
    out = []
    for s in sents:
        s = s.translate(_DROP_TABLE).strip()
        if s:
            out.append(s)
    return out


# 无间隙时，最多把一条字幕往后延长多少秒。
# 遇到超长静音（比如中场休息 30 秒）就不硬撑 —— 否则一个字幕会在屏幕上
# 挂很久。正常口播的句间空档都远小于这个值，所以效果依然是"没有空隙"。
GAP_MAX_EXTEND = 6.0


def fill_gaps(blocks, min_dur=0.04, max_extend=GAP_MAX_EXTEND):
    """字幕无间隙：把每条的【结束时间】延长到下一条开始之前。

    ★★★ 绝对不能移动【开始时间】！早先的实现是把整条字幕往前挤，
    总时长被压缩（实测 158 条字幕从 212.6 秒被压到 185.9 秒），
    于是越往后偏得越多 —— 用户看到的就是"字幕和音频完全对不上"。
    现在只动结束时间：字幕始终跟着音频走，只是中途不消失。
    """
    out = []
    n = len(blocks)
    for i, (st, en, tx) in enumerate(blocks):
        if i + 1 < n:
            nxt = blocks[i + 1][0]
            # 留 0.04 秒的极短间隔：两段完全首尾相接（尤其是时间戳相同）
            # 在某些播放器/轨道上会被当成重叠处理。
            if nxt - 0.04 > en and (nxt - en) <= max_extend:
                en = nxt - 0.04
        if en < st + min_dur:
            en = st + min_dur
        out.append((st, en, tx))
    return out


# ── 分段结果缓存（断点续跑，v2.0.0 新增）─────────────────────────────
# ★ 解决什么问题：84 分钟的素材识别要 25 分钟（RTF 0.30）。中途断电、
#   显存炸了、用户手滑点了停止 —— 以前只能从头再来一遍。
# ★ 怎么解决：每识别完一个语音片段就把「原文 + 词级对齐结果」落到
#   <根>\data\cache\seg\seg_<音频指纹>.json（老布局/开发机在引擎\rt\cache）。
#   下次跑同一素材，片段直接命中缓存，
#   只重做没跑过的部分。改「每行字数」「去标点」这类纯排版选项不会
#   让缓存失效（缓存的是原文，不是切好的字幕行）。
# ★ 失效条件：音频文件变了（大小/mtime）、换模型、换语言、改提示词 ——
#   签名里都带着，任一不符就整份作废，绝不拿旧结果凑数。
SEG_CACHE_VER = 3
SEG_CACHE_MAX_FILES = 20


def _seg_cache_dir():
    """分段缓存目录：3.0 在 <根>\\data\\cache\\seg，2.x/开发机在引擎\\rt\\cache。

    ★ 放 data 下而不是引擎下：缓存可能几百 MB～几 GB，用户重装/升级时
      不该被当成程序文件一起删；rt 只留运行期的小文件（状态/心跳/日志）。
    """
    if PATHS.get("cache"):
        d = Path(PATHS["cache"]) / "seg"
    else:
        d = _HERE_DIR / "rt" / "cache"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return d


def _audio_sig(path):
    """音频指纹：绝对路径 + 大小 + mtime。"""
    import hashlib
    st = os.stat(path)
    h = hashlib.md5()
    h.update(os.path.abspath(path).encode("utf-8", "replace"))
    h.update(("%d|%d" % (st.st_size, int(st.st_mtime))).encode("ascii"))
    return h.hexdigest()[:16]


_MODEL_SIG_MEMO = {}        # (路径, 文件状态) → 指纹


def _model_sig(path):
    """模型【内容】指纹：只看文件元数据和权重头部，不读权重本体。

    ★ 为什么必须看内容：安装器重装模型是 shutil.copy2【原地覆盖】同一个
      目录，路径没变 —— 只按路径算签名的话，换完模型旧缓存照样命中，
      新模型（甚至坏权重产出的空文本）的识别结果永远出不来。

    ★ 为什么记忆化：_save_seg_cache 每 10 段就要算一次签名，一次要把
      safetensors 的 JSON 头整个读进来解析（几百 KB）。309 段的素材就是
      31 次重复解析同一份头。这里拿【廉价的 stat 结果】当缓存键
      （文件名 / 大小 / mtime），模型没动就直接复用。
    ★ 失败结果【不缓存】：读头失败多半是文件正被占用（模型在下载或被写），
      缓存下来会把一次偶发失败固化成整个进程生命周期的签名。
    """
    import hashlib
    try:
        d = Path(path)
        cfg_mtime = str((d / "config.json").stat().st_mtime_ns)
        w = d / "model.safetensors"
        if not w.is_file():
            shards = sorted(d.glob("*.safetensors"))
            w = shards[0] if shards else None
        if w is not None and w.is_file():
            w_name = w.name
            w_size = str(w.stat().st_size)
            w_mtime = str(w.stat().st_mtime_ns)
        else:
            w_name = w_size = w_mtime = ""
    except (OSError, ValueError):
        # 目录都读不出来（模型正在下载/安装）：状态随时会变，不缓存
        return hashlib.md5(b"unreadable").hexdigest()[:16]

    key = (str(path), cfg_mtime, w_name, w_size, w_mtime)
    hit = _MODEL_SIG_MEMO.get(key)
    if hit:
        return hit

    h = hashlib.md5()
    h.update(cfg_mtime.encode("ascii"))
    if w_name:
        h.update(w_name.encode("utf-8", "replace"))
        h.update(w_size.encode("ascii"))
        h.update(w_mtime.encode("ascii"))
        try:
            head = _safetensors_header(w)
        except Exception:
            h.update(b"nohead")
            return h.hexdigest()[:16]     # ★ 不缓存失败
        h.update(("|".join(sorted(head.keys())[:200])).encode("utf-8", "replace"))
    else:
        h.update(b"noweight")
    sig = h.hexdigest()[:16]
    _MODEL_SIG_MEMO[key] = sig
    return sig


def _seg_sig(model_path, lang, prompt):
    import hashlib
    h = hashlib.md5()
    # ★ 缓存格式版本 + 对齐策略：这两项变了，旧缓存里的 words/时间戳就
    #   不再代表当前行为（比如改成"短片段不对齐"之后，旧缓存仍带着旧
    #   词边界）。带上它们，改配置后自动作废旧缓存，不会拿旧结果冒充新行为。
    for part in ("v%d" % SEG_CACHE_VER,
                 "align=%d/%g/%d" % (1 if ALIGN_ON_DEMAND else 0,
                                           ALIGN_MIN_SEG_SEC, ALIGN_MIN_CHARS),
                 str(model_path), str(lang), str(prompt),
                 _model_sig(model_path)):
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def _seg_cache_prune(keep=SEG_CACHE_MAX_FILES):
    d = _seg_cache_dir()
    if d is None:
        return
    try:
        files = []
        for p in d.iterdir():
            try:
                if p.name.startswith("seg_") and p.suffix == ".json":
                    files.append((p.stat().st_mtime, p))
                elif (p.name.startswith("seg_") and p.name.endswith(".tmp")
                      and time.time() - p.stat().st_mtime > 3600):
                    # ★ 崩溃残留的临时文件（seg_xxx.json.<pid>.tmp）：
                    #   守护被强杀时留在缓存目录里，以前 prune 只看 .json，
                    #   这些孤儿永远不清（文件名带 pid，还会越攒越多）。
                    p.unlink()
            except OSError:
                continue        # 单个文件出问题不能中断整个清理
        files.sort()
        while len(files) > keep:
            _, p = files.pop(0)
            try:
                p.unlink()
            except OSError:
                break
    except OSError:
        pass


def _load_seg_cache(audio_path, model_path, lang, prompt):
    """返回 (缓存字典 或 None, 缓存文件路径)。签名不符一律返回 None。"""
    d = _seg_cache_dir()
    if d is None:
        return None, None
    try:
        fp = _audio_sig(audio_path)
    except OSError:
        return None, None
    path = d / ("seg_%s.json" % fp)
    if not path.exists():
        return None, path
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None, path
    if (data.get("v") != SEG_CACHE_VER
            or data.get("sig") != _seg_sig(model_path, lang, prompt)):
        return None, path
    segs = data.get("segs")
    if not isinstance(segs, dict):
        return None, path
    # ★ 校验词级时间戳：新鲜识别路径会用 check_alignment 拒掉 NaN/Inf 的词，
    #   缓存命中路径以前完全跳过这一步 —— 缓存被写坏（手改、截断后被别的
    #   工具补全、跨版本残留）时，NaN 一路流到 fmt_ts，导 SRT 直接抛
    #   OverflowError，整条素材出不来。这里不合格就当没缓存，重跑一遍。
    for k in list(segs.keys()):
        hit = segs.get(k)
        if not isinstance(hit, dict) or not hit.get("t"):
            segs.pop(k, None)
            continue
        bad = False
        for w in (hit.get("w") or []):
            if not isinstance(w, (list, tuple)) or len(w) != 3:
                bad = True
                break
            try:
                a, b = float(w[1]), float(w[2])
            except (TypeError, ValueError):
                bad = True
                break
            if not (math.isfinite(a) and math.isfinite(b)) or b < a:
                bad = True
                break
        if bad:
            segs.pop(k, None)
    return segs, path


def _save_seg_cache(path, audio_path, model_path, lang, prompt, segs, dur=0.0):
    if not path or segs is None:
        return
    payload = {
        "v": SEG_CACHE_VER,
        "sig": _seg_sig(model_path, lang, prompt),
        "audio": str(audio_path),
        "dur": round(float(dur or 0), 2),
        "t": int(time.time()),
        "segs": segs,
    }
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ── 时间戳估算（按字数比例分配）─────────────────────────────────────────
def distribute_timing(sentences, seg_start, seg_end, gap=0.08):
    """在片段内按字数比例分配时间戳（降级路径）

    ★ ForcedAligner 可用且对齐合格时不会走这里；只有语种不支持、模型
      缺失、加载失败或对齐质量不达标时才退回本函数。
    """
    if not sentences:
        return []
    # ★ 片段时间码必须是有限值。NaN/inf 会一路流到 fmt_ts，
    #   整份 SRT 都写不出来 —— 已经跑完的识别全白干。
    #   在源头报错：异常由片段循环捕获（这一段算失败，其余照常），
    #   比拖到写 SRT 时才炸掉整份结果划算得多。
    if not (math.isfinite(seg_start) and math.isfinite(seg_end)):
        raise ValueError("片段时间码非法：start=%r end=%r" % (seg_start, seg_end))
    weights = [max(1, len(re.sub(r"[^\w\u4e00-\u9fff]", "", s))) for s in sentences]
    total = sum(weights)
    span = max(0.1, seg_end - seg_start - gap * (len(sentences) - 1))

    out, t = [], seg_start
    for s, w in zip(sentences, weights):
        dur = span * w / total
        out.append((t, t + dur, s))
        t += dur + gap
    return out


# ── 词语级对齐（ForcedAligner）───────────────────────────────────────────
# 对齐质量判定的两个阈值：覆盖率下限、允许的最大词间空洞（秒）
ALIGN_MIN_COVERAGE = 0.35
ALIGN_MAX_GAP = 3.0


def parse_asr_output(processor, raw):
    """解析识别原始输出 → (纯文本, 检测到的语言或 None)

    Qwen3-ASR 的输出格式是 `language <LANG><asr_text>转写文本`：
      · 手动指定语言时，语言前缀由 processor 预填，模型只生成转写文本；
      · 自动检测时（language=None），前缀由模型自己生成，必须剥掉 ——
        否则会把 "language Chinese" 这类内容原样写进字幕。
    这里直接调用 processor 自带的官方解析，避免自己造轮子出错。
    """
    if not raw:
        return "", None
    try:
        parsed = processor.parse_output(raw)
    except Exception:
        return raw.strip(), None
    if isinstance(parsed, list):
        parsed = parsed[0] if parsed else {}
    if not isinstance(parsed, dict):
        return raw.strip(), None
    text = (parsed.get("transcription") or "").strip()
    lang = parsed.get("language") or None
    # ★ 解析成功就以解析结果为准。模型遇到空音频会输出
    #   `language None<asr_text>`，官方解析给出的是空转写；此处绝不能
    #   回退成原文，否则这句标记会被当成字幕写进 SRT。
    return text, lang


def check_alignment(words, dur):
    """检查对齐质量 → (合格?, 原因)

    三类问题判为不合格，触发「拆分重试」，重试仍不合格才降级为比例估算：
      · 时间戳异常（非有限值 / 结束早于开始）—— 模型偶发乱序
      · 覆盖率过低 —— 说明整体漂移，开头或结尾没对上
      · 出现过大空洞 —— 说明中间一段没对齐上
    """
    import math

    if not words:
        return False, "没有对齐结果"
    for _t, s, e in words:
        if not (math.isfinite(s) and math.isfinite(e)) or e < s:
            return False, "时间戳异常"
    covered = words[-1][2] - words[0][1]
    if dur > 0 and covered < dur * ALIGN_MIN_COVERAGE:
        return False, "覆盖率仅 %.0f%%" % (covered / dur * 100)
    worst = 0.0
    for i in range(len(words) - 1):
        worst = max(worst, words[i + 1][1] - words[i][2])
    if worst > ALIGN_MAX_GAP:
        return False, "存在 %.1f 秒空洞" % worst
    return True, ""


def enforce_monotonic(blocks, min_gap=0.0):
    """保证时间戳单调不减，避免相邻字幕行时间倒退。"""
    out, prev_end = [], -1.0
    for st, en, tx in blocks:
        if st < prev_end + min_gap:
            st = prev_end + min_gap
        if en < st + 0.04:
            en = st + 0.04
        out.append((st, en, tx))
        prev_end = en
    return out


def enforce_min_duration(blocks, min_dur=0.04, gap=0.04):
    """保证每条字幕至少停留 min_dur 秒（v2.0.0 新增，界面上可调）。

    ★ 为什么需要：太短的字幕一闪而过根本看不清；而且在 Resolve 里，
      不足一帧的条目会被合并甚至丢掉（v1.28 实测 2169 条只落上 2168 条）。
      把最短时长抬到 0.5~1 秒能同时改善观感和落轨成功率。

    ★ 只延长结束时间，不动开始时间 —— 和 fill_gaps 同一原则：
      动开始时间会让字幕整体和音频错位，越往后偏得越多。
      延长到会撞上下一条时，退让到下一条开始前 gap 秒。
    ★ v4.8.24：被下一条挤住、退让后仍然极短（< TINY_SHOW_SEC）的条目，
      由 merge_tiny_blocks 提前并进前一条，不会再留下 0.12 秒的单字。
    """
    if not blocks:
        return blocks
    min_dur = max(0.04, float(min_dur or 0.04))
    out = []
    n = len(blocks)
    for i, (st, en, tx) in enumerate(blocks):
        if en < st + min_dur:
            en = st + min_dur
        if i + 1 < n:
            limit = blocks[i + 1][0] - gap
            if en > limit:
                en = max(st + 0.04, limit)
        out.append((st, en, tx))
    return out


# ══════════════════════════════════════════════════════════════════
# v4.8.24：三条「观感修补」—— 都是实测出来的具体毛病
#   · 碎片：8 字档 72 条里 9 条不到 0.79 秒，最短 0.12 秒（"心"）
#   · 长条：24 字档有一行占 6.20 秒（"…送上一份诚挚的中秋祝"），
#     下一条才是"福。"，等于一句话被拆成 6 秒 + 0.8 秒
#   · 纯标点：整条只有一个「。」，画面上闪一下，还污染导出的 TXT
# ══════════════════════════════════════════════════════════════════
TINY_SHOW_SEC = 0.40        # 短于这个值就并进前一条
MAX_SHOW_SEC = 4.00         # 单条最长显示，超过就再切一刀


def merge_tiny_blocks(blocks, min_show=TINY_SHOW_SEC, max_width=0):
    """把显示时长不足 min_show 的碎片并进前一条。

    ★ 为什么要在 enforce_min_duration 之前做：那条函数只能"延长到不撞下一条"，
      撞上了就只能退让，于是留下 0.12 秒的字幕。与其让它闪一下，不如把
      这几个字并到前一条里 —— 观众看到的是完整一句话。
    ★ 开头的碎片没有前一条可并，原样保留（不能往前并）。
    ★ v4.8.24 补：合并后不得超宽（max_width 是列宽，0=不限）。
      不检查的话会把行拼回 9~12 字（8 字档实测 8 条超字数），
      等于用"超字数"换"不闪"，得不偿失 —— 超宽就放弃这次合并。
    返回 (新块表, 被并掉的条数)。
    """
    if not blocks:
        return blocks, 0
    out, merged = [], 0
    for st, en, tx in blocks:
        if out and (en - st) < min_show:
            pst, pen, ptx = out[-1]
            sep = ""
            if ptx and tx and not _is_wide(ptx[-1]) and not _is_wide(tx[0]):
                sep = " "                     # 英文/数字之间补一个空格
            cand = ptx + sep + tx
            if max_width and _dw(cand) > max_width:
                out.append((st, en, tx))      # 并上去会超宽 → 留着这条短的
                continue
            out[-1] = (pst, max(pen, en), cand)
            merged += 1
            continue
        out.append((st, en, tx))
    return out, merged


def merge_punct_only_blocks(blocks, max_width=0):
    """整条只有标点的块并进前一条（跨语音片段也管）。

    ★ 为什么单独一个函数：split_sentences 只能在【一个片段内】并条，
      而实测的「。」多数来自片段边界 —— 上一个片段收尾吐一个句号，
      它自成一个片段，split 里没有前一条可并。
    ★ v4.8.24：同样不允许拼超宽。
    返回 (新块表, 并掉的条数)。开头就是纯标点且没有前一条时直接丢弃。
    """
    if not blocks:
        return blocks, 0
    out, n = [], 0
    for st, en, tx in blocks:
        tx = str(tx or "")
        if not _has_word_char(tx):
            if out and (not max_width
                        or _dw(out[-1][2] + tx.strip()) <= max_width):
                pst, pen, ptx = out[-1]
                out[-1] = (pst, max(pen, en), ptx + tx.strip())
                n += 1
                continue
            if not out:
                n += 1               # 首条就是纯标点：没有前一条可并，直接丢
                continue
            # 前一条放不下：宁可丢掉这个标点，也别把行撑宽
            n += 1
            continue
        out.append((st, en, tx))
    return out, n


def resplit_overlong_blocks(blocks, words, seg_start, max_show=MAX_SHOW_SEC,
                            min_chars=6):
    """单条显示超过 max_show 秒就再切一刀（优先切在标点/词边界）。

    ★ 只在「字数够多」时才切：一句话只有 6 个字却占了 5 秒，
      那是说话人拖长音，切开反而更碎。
    返回 (新块表, 新增条数)。
    """
    if not blocks:
        return blocks, 0
    bounds = []
    if words:
        try:
            bounds = sorted({seg_start + float(w[1]) for w in words}
                            | {seg_start + float(w[2]) for w in words})
        except (IndexError, TypeError, ValueError):
            bounds = []
    out, added = [], 0
    for st, en, tx in blocks:
        dur = en - st
        chars = len(tx)
        if max_show <= 0 or dur <= max_show or chars < min_chars:
            out.append((st, en, tx))
            continue
        k = min(int(math.ceil(dur / max_show)), max(1, chars // 3))
        if k <= 1:
            out.append((st, en, tx))
            continue
        pieces = _split_text_evenly(tx, k, _word_char_cuts_loose(tx, words))
        if len(pieces) <= 1:
            out.append((st, en, tx))
            continue
        total_c = sum(len(p) for p in pieces) or 1
        acc, cuts, prev_t = 0, [], st
        for p in pieces[:-1]:
            acc += len(p)
            t = st + dur * acc / total_c
            t = _snap_to_bound(t, bounds)
            t = max(prev_t + 0.04, min(t, en - 0.04))
            cuts.append(t)
            prev_t = t
        starts = [st] + cuts
        ends = cuts + [en]
        for a, b, p in zip(starts, ends, pieces):
            out.append((a, b, p))
        added += len(pieces) - 1
    return out, added


def _split_text_evenly(text, k, word_cuts=None):
    """把一段文本切成 k 份，优先切在标点之后，其次词边界。"""
    text = str(text or "")
    if k <= 1 or len(text) < 2:
        return [text]
    # 候选切点：标点之后优先，词边界其次（词边界不该排在硬均分后面）
    cuts = [i + 1 for i, ch in enumerate(text)
            if ch in END_PUNCT or ch in PAUSE_PUNCT]
    cuts = [c for c in cuts if 1 <= c < len(text)]
    wcuts = sorted({int(c) for c in (word_cuts or ())
                    if 1 <= int(c) < len(text)})
    target = len(text) / float(k)
    picked = []
    for j in range(1, k):
        want = target * j
        pool = cuts if cuts else wcuts
        if pool:
            best = min(pool, key=lambda c: abs(c - want))
            if abs(best - want) <= max(2.0, target * 0.5) and best not in picked:
                picked.append(best)
                continue
        if wcuts:
            best = min(wcuts, key=lambda c: abs(c - want))
            if abs(best - want) <= max(2.0, target * 0.5) and best not in picked:
                picked.append(best)
                continue
        picked.append(int(round(want)))
    picked = sorted({max(1, min(len(text) - 1, p)) for p in picked})
    if not picked:
        return [text]
    out, prev = [], 0
    for p in picked:
        seg = text[prev:p].strip()
        if seg:
            out.append(seg)
        prev = p
    tail = text[prev:].strip()
    if tail:
        out.append(tail)
    return out or [text]


def _snap_to_bound(t, bounds, tol=0.35):
    """把切点时间吸附到最近的词边界（差得太远就不动）。"""
    if not bounds:
        return t
    best = min(bounds, key=lambda b: abs(b - t))
    return best if abs(best - t) <= tol else t


def refold_overlong_text(blocks, max_chars):
    """最后一道闸：写 SRT 前把任何超宽的块重新折行。

    ★ 为什么还要这一道：折行 / 长停顿断行 / 并条三条路各自都有宽度判断，
      但实测 8 字档仍漏下 2 条 18 列的行（"月当空，万家团圆。"）。
      与其在上游逐个堵，不如在出口统一兜一次 —— 只对超宽的块生效，
      时间按字符数比例摊（这类块极少，精度损失可以接受）。
    返回 (新块表, 被折开的块数)。
    """
    try:
        max_chars = int(max_chars)
    except (TypeError, ValueError):
        return blocks, 0
    if max_chars < 1 or not blocks:
        return blocks, 0
    max_w = max_chars * 2
    out, n = [], 0
    for st, en, tx in blocks:
        tx = str(tx or "")
        if _dw(tx) <= max_w:
            out.append((st, en, tx))
            continue
        parts = [p for p in _wrap_line(tx, max_w) if p]
        if len(parts) <= 1:
            out.append((st, en, tx))
            continue
        dur = en - st
        total = sum(len(p) for p in parts) or 1
        acc = 0
        for p in parts:
            a = st + dur * acc / total
            acc += len(p)
            b = st + dur * acc / total
            if b < a + 0.04:
                b = a + 0.04
            out.append((a, b, p))
        n += 1
    return out, n


def assign_times_by_words(sentences, words, seg_start):
    """把词语级时间戳分配到字幕行

    sentences 是已经切好行的文本，words 是
    [(词, 相对开始秒, 相对结束秒), ...]（时间相对本片段）。
    做法：把每行的字符区间按比例映射到词序列上，取覆盖该行的第一个词
    的开始时间与最后一个词的结束时间。用「按比例映射」而不是精确字符
    对齐，是因为切行时会去掉标点/空格，行长与词长不可能完全一致；比例
    映射对这点差异是容忍的，而得到的时间戳仍来自真实的音频对齐。
    """
    if not sentences:
        return []
    if not words:
        return []

    # ★ 词时间戳必须是有限值：坏值会污染整份字幕的时间轴。
    #   对齐质量检查（check_alignment）和分段缓存校验各挡过一道，
    #   这里再挡一道 —— 抛错由片段循环捕获，只丢这一段。
    for w in words:
        try:
            ws_, we_ = float(w[1]), float(w[2])
        except (TypeError, ValueError):
            raise ValueError("对齐词时间戳非法：%r" % (w,))
        if not (math.isfinite(ws_) and math.isfinite(we_)):
            raise ValueError("对齐词时间戳非法：%r" % (w,))
    line_lens = [max(1, len(s)) for s in sentences]
    word_lens = [max(1, len(w[0])) for w in words]
    total_line = float(sum(line_lens))
    total_word = float(sum(word_lens))

    bounds, acc = [], 0.0
    for L in word_lens:
        bounds.append((acc, acc + L))
        acc += L

    def index_at(ratio):
        target = ratio * total_word
        for i, (_a, b) in enumerate(bounds):
            if target <= b or i == len(bounds) - 1:
                return i
        return len(bounds) - 1

    out, cum = [], 0.0
    for s, L in zip(sentences, line_lens):
        a = cum / total_line
        cum += L
        b = cum / total_line
        i0, i1 = index_at(a), index_at(b)
        if i1 < i0:
            i1 = i0
        st = seg_start + words[i0][1]
        en = seg_start + words[i1][2]
        if en < st + 0.04:
            en = st + 0.04
        out.append((st, en, s))
    return enforce_monotonic(out)


# ── 长停顿断行（设置页开关，默认关）────────────────────────────────────
# ★ 为什么要它：对齐器把一个片段里的词按真实发音摊到整段音频上，一句话
#   中间要是停了 0.5 秒以上，字幕会连着把那段静音一起盖住。实测 99 秒素材
#   里字幕合计 72.4s、话音 61.9s，多出的 10.6s 基本都是这种"停在静音上"。
#   断行后：两半各自压在说话的那一段上，粗剪时删掉这一行也不会连带切掉静音。
PAUSE_SPLIT_SEC = 0.5


_PUNCT_BREAK = "。！？!?；;，,、"


def _snap_to_punct(text, idx, window=8):
    """把断点吸到最近的句读后面（窗口内），切出来才像一句话。"""
    best, bestd = None, window + 1
    for i, ch in enumerate(text):
        if ch in _PUNCT_BREAK:
            d = abs(i + 1 - idx)
            if d <= window and d < bestd:
                best, bestd = i + 1, d
    return best if best is not None else idx


def _char_pos_of_n_words(text, n_chars):
    """text 里走过 n_chars 个【实字】（跳过标点/空白）后的字符位置"""
    seen = 0
    for i, ch in enumerate(text):
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
            seen += 1
        if seen >= n_chars:
            return i + 1
    return len(text)


def split_at_long_pauses(blocks, words, seg_start, limit, max_chars=0):
    """块内长静音处断成两行 → (新 blocks, 断了几处)

    ★ 在【时间已经算好】之后再切：这些时间是 ForcedAligner 给的真实词边界，
      按词边界切，两半各自落在有声的那一段；先切文本再对齐会重新按比例摊
      时间，等于把刚拿到的精度扔掉。
    ★ words 是【相对本片段】的 (词, 起, 止)，blocks 是绝对时间。
    ★ 每个块最多切一刀：一行里出现两处长静音极罕见，切一刀已足够，
      少切一刀比切乱文本安全。
    """
    if not words or limit <= 0 or not blocks:
        return blocks, 0
    gaps = []
    for i in range(len(words) - 1):
        gs = seg_start + float(words[i][2])
        ge = seg_start + float(words[i + 1][1])
        if ge - gs >= limit:
            gaps.append((gs, ge, i + 1))
    if not gaps:
        return blocks, 0

    total_chars = float(sum(len(b[2]) for b in blocks)) or 1.0
    total_word = float(sum(max(1, len(w[0])) for w in words)) or 1.0
    word_cum, acc = [], 0
    for w in words:
        acc += max(1, len(w[0]))
        word_cum.append(acc)

    def word_at(frac):
        """字符比例 → 词下标（与 assign_times_by_words 同一套映射）"""
        target = frac * total_word
        for i, c in enumerate(word_cum):
            if target <= c or i == len(word_cum) - 1:
                return i
        return len(word_cum) - 1

    out, n_cut, done = [], 0, 0
    for st, en, text in blocks:
        a = done / total_chars
        done += len(text)
        inner = [g for g in gaps if st < g[0] and g[1] < en]
        if not inner or len(text) < 4:
            out.append((st, en, text))
            continue
        gs, ge, wi = inner[0]
        # ★ 断点必须落在【词边界】上：按比例映射找到本块起点对应的词，
        #   再数到停顿前那个词为止有几个实字 —— 这样不会把"聊一聊"切成
        #   "聊一 / 聊"。（第一版按字符比例直接切，实测就切在词中间。）
        wi0 = word_at(a)
        local = word_cum[wi - 1] - (word_cum[wi0 - 1] if wi0 > 0 else 0)
        idx = _char_pos_of_n_words(text, local)
        idx = _snap_to_punct(text, idx)
        if idx <= 0 or idx >= len(text):
            out.append((st, en, text))
            continue
        left, right = text[:idx].strip(), text[idx:].strip()
        # 任何一半短到看不见（<0.2s）就不切，免得制造一闪而过的行
        if not left or not right or gs - st < 0.2 or en - ge < 0.2:
            out.append((st, en, text))
            continue
        # ★ v4.8.24：切完反而超宽就不切。
        #   实测 8 字档切出「时值中秋佳节，皓」+「月当空，万家团圆。」——
        #   两行都是 18 列，既超宽又把「皓月」拆开。断点算偏时宁可不切，
        #   让原块（合规的 8 字行）保持原样。
        if max_chars and max_chars > 0 and (
                _dw(left) > max_chars * 2 or _dw(right) > max_chars * 2):
            out.append((st, en, text))
            continue
        out.append((st, gs, left))
        out.append((ge, en, right))
        n_cut += 1
    if not n_cut:
        return blocks, 0
    return enforce_monotonic(out), n_cut


# ── SRT 输出 ────────────────────────────────────────────────────────────
def fmt_ts(x):
    """秒 → SRT 时间码 HH:MM:SS,mmm

    ★ 按【总毫秒】算，不要先拆时/分/秒再各自进位：
      x=59.9997 时拆法会得到 s=59, ms=1000 → 只把秒+1 变成 60，
      输出 "HH:MM:60,000" —— 非法时间码，部分播放器和 Resolve 直接解析失败。
      总毫秒法一次除到位，天然不会出现 60。
    """
    x = float(x)
    # ★ 非有限值直接报错：inf 会在 int() 处抛 OverflowError，
    #   nan 会被 max(0.0, nan) 静默变成 0 —— 两条都是坏时间戳，
    #   与其让坏值流到 SRT，不如当场说清楚。
    if not math.isfinite(x):
        raise ValueError("非法时间戳：%r" % (x,))
    total = int(round(max(0.0, x) * 1000))
    h, rem = divmod(total, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def split_srt_lines(text, max_chars=12, words=None):
    """把一段长文字折成标准字幕行（每行 ≤ max_chars 字），一个字都不丢。

    ★ 为什么不用 split_sentences：那个会去掉行首标点、还会把过窄的行并进
      下一条 —— 它是给「转录正文」用的。SRT 是转录的载体，掉一个字就等于
      改了字幕（实测「这挺好，就定下来了」会被吃成「这挺好就定下来了」）。
      _wrap_line 是纯切片，一个字都不动。
    ★ words：词级时间（[(词, 开始, 结束), ...]）→ 折行优先断在词边界。
      词对不上就退回标点/原子边界（观感与正文折行一致）。
    """
    if not text:
        return []
    try:
        limit = max(2, int(max_chars or 12)) * 2      # 显示列宽：汉字算 2 列
    except (TypeError, ValueError):
        limit = 24
    cuts = None
    if words:
        cuts = _word_char_cuts(text, words)
        if cuts is None:
            cuts = _word_char_cuts_loose(text, words)
    return _wrap_line(text, limit, word_cuts=cuts, keep=True)


def srt_cues_from_text(text, seg_start, seg_end, words=None, max_chars=12):
    """一段长文字 → [(开始秒, 结束秒, 文字), ...]：标准短行 + 真实时间。

    时间优先用词级时间（words 的时间是相对 seg_start 的秒）；
    没有词（或词时间非法）就按字数比例摊。
    """
    lines = split_srt_lines(text, max_chars=max_chars, words=words)
    if not lines:
        return []
    if words:
        try:
            return assign_times_by_words(lines, words, seg_start)
        except ValueError:
            pass                    # 词时间非法 → 退回按字数摊
    return distribute_timing(lines, seg_start, seg_end)


def write_srt(blocks, path):
    p = Path(path)
    if p.parent and not p.parent.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for i, (st, en, tx) in enumerate(blocks, 1):
        try:
            lines.append(f"{i}\n{fmt_ts(st)} --> {fmt_ts(en)}\n{tx}\n")
        except ValueError as e:
            # ★ 说清楚是哪一条：只报"非法时间戳"的话，用户根本不知道
            #   该去看哪一段。写文件是原子的，这里抛错不会留下半截 SRT。
            raise ValueError("第 %d 条字幕时间码非法：%s" % (i, e))
    # ★ 必须原子写：识别还在写 SRT 时，subs_io / land_subtitle 可能已经在读
    #   （worker 用 Popen 拉起脚本，彼此不等待）—— 直接 write_text 会让
    #   对方读到半截文件，导入一堆残句。和 subs_io / worker 的写法保持一致。
    tmp = p.with_name(p.name + ".%d.tmp" % os.getpid())
    tmp.write_text("\n".join(lines), encoding="utf-8-sig")
    os.replace(tmp, p)


# ── 复读 / 异常输出防御 ────────────────────────────────────────────────
class _RepeatStopper:
    """transformers stopping_criteria：盯生成 token 的「周期重复」

    复读是 Qwen3-ASR 在长静音/纯噪声段的典型崩溃模式（"呃呃呃呃…" 一路
    生成到 1024 token 上限，白白烧掉几十秒）。每 32 个新 token 检查一次：
    最近 2p 个 token 若与更早的 p 个完全相同（p∈[8,64]），判定复读，
    立即停生成。纯 Python，不依赖 transformers 的 StoppingCriteria 基类，
    老版本 transformers 也能用（callable 即可）。
    """

    def __init__(self, min_new=96, check_every=32,
                 min_period=8, max_period=64):
        self.min_new = min_new
        self.check_every = check_every
        self.min_period = min_period
        self.max_period = max_period
        self._base = None
        self._ticks = 0

    def __call__(self, input_ids, scores, **kw):
        n = input_ids.shape[-1]
        if self._base is None:
            self._base = n
        self._ticks += 1
        if n - self._base < self.min_new or self._ticks % self.check_every:
            return False
        rows = input_ids.tolist()
        reps = []
        for seq in rows:
            r = False
            for p in range(self.min_period, min(self.max_period, n // 2) + 1):
                if seq[-2 * p:-p] == seq[-p:]:
                    r = True
                    break
            reps.append(r)
        if len(reps) == 1:
            return reps[0]
        # ★ 批量：所有行都复读了才停。停一行会连带把其它行的结果也砍掉，
        #   而那些行是好的（复读只发生在个别退化片段上）。
        #   已经生成完的行尾部是 pad，看起来也"复读"——不影响这个判断：
        #   只要还有一行在正常生成，all() 就是 False。
        return all(reps)


def _looks_anomalous(text):
    """识别结果异常检测：复读残渣 / 协议标记泄漏 / 单字符统治

    transcribe_segment 解码后先过这一关；命中就作废本段（返回空），
    由 _process_segment 走拆分重试，而不是把 "啊啊啊啊啊" 写进字幕。
    """
    t = text.strip()
    if not t:
        return True
    if "asr_text" in t or "<|" in t or "|>" in t:
        return True
    body = t.replace(" ", "").replace("　", "")
    if len(body) < 2:
        return True
    from collections import Counter
    top, cnt = Counter(body).most_common(1)[0]
    # ★ 单字统治规则要加长度下限（≥4 字）。
    #   "谢谢""嗯嗯""哈哈"这类两字叠词比例恒为 1.0，以前一律被判成复读残渣，
    #   整段直接作废 —— 观众明明说了话，那一段字幕一个字都没有，
    #   而且因为识别结果是空的，这段还进不了缓存，每次续跑都要重算一遍。
    #   真复读（"啊啊啊啊…"）本来就 ≥4 字，下面那条 10 字规则也会兜住。
    if len(body) >= 4 and cnt / len(body) >= 0.9:
        return True
    for i in range(len(body) - 9):
        unit = body[i:i + 2]
        if body[i:i + 10] == unit * 5:   # 同一 2 字串连续 5 遍
            return True
    return False


# ── 加载前体检：模型目录对不对、chat 模板接不接得住 ──────────────────────
# ★ 为什么必须在 load() 之前体检（2026-11-01 实测的坑）：
#   安装器的 REPO 写成了 qwen_asr 原版仓库 Qwen/Qwen3-ASR-0.6B，落盘目录却叫
#   Qwen3-ASR-0.6B-hf。原版仓库的 config.json 把 text_config/audio_config 藏在
#   thinker_config 里、权重键前缀是 thinker.*，而 transformers 要的是扁平 config
#   + model.*。结果 from_pretrained【一声不响】：几百个张量全判 MISSING、按默认
#   结构随机初始化，每个片段都"跑成功"却输出全空，界面最后报
#   「未识别到语音内容（时间线可能没有声音）」—— 排查方向被指到音频上，
#   而实测那段音频峰值 0 dBFS、RMS -24 dBFS，根本没毛病。
#   下面两个函数把「布局不对」和「模板不对」这两种"不报错但全空"的情况
#   在开始识别之前拦下来，并且只说人话：该重装哪个东西。
_WEIGHT_PREFIX = "model."          # transformers 侧 Qwen3ASR 的参数键前缀

# 内置官方模板：与 Qwen3-ASR-0.6B-hf / Qwen3-ForcedAligner-0.6B-hf 仓库里的
# chat_template.jinja 逐字一致。只在模型目录缺模板、或模板接不住 transformers
# 的「assistant 预填」请求时兜底 —— 不替代模型自带的模板。
_FALLBACK_ASR_TEMPLATE = (
    "{%- set ns = namespace(system_text='') -%}{%- for m in messages -%}{%- if m.role == 'system' -%}{%- if m.content is string -%}{%- set ns.system_text = ns.system_text + m.content -%}{%- else -%}{%- for c in m.content -%}{%- if c.type == 'text' and (c.text is defined) -%}{%- set ns.system_text = ns.system_text + c.text -%}{%- endif -%}{%- endfor -%}{%- endif -%}{%- endif -%}{%- endfor -%}{%- set ns2 = namespace(audio_tokens='') -%}{%- for m in messages -%}{%- if m.content is not string -%}{%- for c in m.content -%}{%- if c.type == 'audio' or ('audio' in c) or ('audio_url' in c) -%}{%- set ns2.audio_tokens = ns2.audio_tokens + '<|audio_start|><|audio_pad|><|audio_end|>' -%}{%- endif -%}{%- endfor -%}{%- endif -%}{%- endfor -%}{{- '<|im_start|>system\n' + ns.system_text + '<|im_end|>\n' -}}{{- '<|im_start|>user\n' + ns2.audio_tokens + '<|im_end|>\n' -}}{%- for m in messages -%}{%- if m.role == 'assistant' -%}{%- set ns3 = namespace(assistant_text='') -%}{%- if m.content is string -%}{%- set ns3.assistant_text = m.content -%}{%- else -%}{%- for c in m.content -%}{%- if c.type == 'text' and (c.text is defined) -%}{%- set ns3.assistant_text = ns3.assistant_text + c.text -%}{%- endif -%}{%- endfor -%}{%- endif -%}{{- '<|im_start|>assistant\n' -}}{% generation %}{{- ns3.assistant_text + '<|im_end|>\n' -}}{% endgeneration %}{%- endif -%}{%- endfor -%}{%- if add_generation_prompt -%}{{- '<|im_start|>assistant\n' -}}{%- endif -%}"
)

_FALLBACK_ALIGN_TEMPLATE = (
    "{%- set ns = namespace(audio_tokens='', words=[]) -%}{%- for m in messages -%}{%- if m.content is not string -%}{%- for c in m.content -%}{%- if c.type == 'audio' or ('audio' in c) or ('audio_url' in c) -%}{%- set ns.audio_tokens = ns.audio_tokens + '<|audio_start|><|audio_pad|><|audio_end|>' -%}{%- endif -%}{%- if c.type == 'text' and (c.text is defined) -%}{%- set ns.words = ns.words + [c.text] -%}{%- endif -%}{%- endfor -%}{%- endif -%}{%- endfor -%}{{- ns.audio_tokens + ns.words | join('<timestamp><timestamp>') + '<timestamp><timestamp>' -}}"
)


def _safetensors_header(path):
    """只读 safetensors 的 JSON 头（不碰几个 GB 的权重本体）。"""
    import struct
    with open(path, "rb") as f:
        n = struct.unpack("<Q", f.read(8))[0]
        if not (0 < n <= (64 << 20)):
            raise ValueError("头部长度异常（%d 字节）" % n)
        return json.loads(f.read(n))


def check_model_layout(model_dir):
    """模型目录能不能被当前 transformers 正确加载 → (ok, 原因)

    两条都必须成立，缺一条就是「加载成功、识别全空」：
      ① config.json 的 text_config / audio_config 在【顶层】。原版仓库塞在
         thinker_config 下，transformers 认不出来 → 子模型全走默认结构。
      ② 权重键前缀是 model.*。原版仓库是 thinker.*，一个都对不上 → 全部
         张量按"缺失"处理，等于随机初始化。
    """
    d = Path(model_dir)
    cfg = d / "config.json"
    if not cfg.is_file():
        return False, "缺少 config.json"
    try:
        with open(cfg, "r", encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError) as e:
        return False, "config.json 读不出来（%s）" % e
    if not isinstance(c, dict) or not ("text_config" in c and "audio_config" in c):
        if isinstance(c, dict) and "thinker_config" in c:
            return False, ("这是 qwen_asr 原版仓库的结构（参数藏在 thinker_config 里），"
                           "transformers 认不出顶层结构")
        return False, "config.json 里没有顶层的 text_config / audio_config"

    w = d / "model.safetensors"
    if not w.is_file():
        # 允许分片权重（model-00001-of-00002.safetensors 这类）：只看第一片
        # 的键前缀就够判断命名体系。安装器下的是单文件，这里是为自定义模型目录。
        shards = sorted(d.glob("*.safetensors")) if d.is_dir() else []
        if not shards:
            return False, "缺少 model.safetensors"
        w = shards[0]
    try:
        head = _safetensors_header(w)
    except (OSError, ValueError) as e:
        return False, "model.safetensors 头部损坏（%s）" % e
    prefixes = {str(k).split(".")[0] for k in head if k != "__metadata__"}
    if "thinker" in prefixes:
        return False, ("权重是 qwen_asr 原版命名（thinker.*），当前 transformers 要的是 "
                       "model.* —— 一个张量都载不进去")
    if "model" not in prefixes:
        return False, "权重里找不到 model.* 参数（见到的是 %s）" % "/".join(sorted(prefixes)[:4])
    return True, ""


def _template_probe(proc):
    """模板接不接得住「assistant 预填」的转录请求 → (ok, 原因)

    ★ transformers 的 apply_transcription_request 把 language <LANG><asr_text>
      当成最后一条 assistant 消息、用 continue_final_message=True 渲染。模板若
      只渲染 system/user 两条（原版仓库那份 chat_template.json 就是），每个
      片段都会抛 ValueError: continue_final_message is set but the final
      message does not appear... —— 外层再逐个 except 掉，最后只剩"0 条字幕"。
      用 1 秒静音探一次最省事：只走模板和特征提取，不跑模型。
    """
    import numpy as np
    try:
        proc.apply_transcription_request(
            audio=np.zeros(16000, dtype=np.float32), language=["Chinese"], prompt=[""])
        return True, ""
    except Exception as e:      # noqa: BLE001 —— 任何异常都说明这条路走不通
        return False, "%s: %s" % (type(e).__name__, str(e).splitlines()[0][:160])


def ensure_transcription_template(proc, log):
    """模板不能用就换成内置官方版 → 是否换过"""
    ok, why = _template_probe(proc)
    if ok:
        return False
    log("⚠ 模型目录里的 chat 模板接不住 transformers 的转录请求（%s）" % why)
    log("  改用内置官方模板（与 -hf 仓库的 chat_template.jinja 一致）")
    proc.chat_template = _FALLBACK_ASR_TEMPLATE
    ok2, why2 = _template_probe(proc)
    if not ok2:
        raise RuntimeError("换成内置模板后仍然不行：%s" % why2)
    return True


def ensure_aligner_template(proc, log):
    """对齐模板必须把待对齐的字词渲染进去 → 是否换过

    ★ 探针只用【一个字】：中文是按字切词的，官方模板用 <timestamp><timestamp>
      把逐字连起来，用"测试"这种词去查会永远查不到（那是模板正确时的正常
      样子），白白把好模板判成坏的。
    """
    import numpy as np

    def _probe():
        try:
            inp, _w = proc.prepare_forced_aligner_inputs(
                audio=np.zeros(16000, dtype=np.float32),
                transcript="测", language="Chinese")
        except Exception as e:  # noqa: BLE001
            return False, "%s: %s" % (type(e).__name__, str(e).splitlines()[0][:160])
        if "测" not in proc.tokenizer.decode(inp["input_ids"][0]):
            return False, "模板把待对齐的字词丢了"
        return True, ""

    ok, why = _probe()
    if ok:
        return False
    log("⚠ 对齐模型的 chat 模板不对（%s）" % why)
    log("  改用内置官方模板（与 Qwen3-ForcedAligner-0.6B-hf 的 chat_template.jinja 一致）")
    proc.chat_template = _FALLBACK_ALIGN_TEMPLATE
    ok2, why2 = _probe()
    if not ok2:
        raise RuntimeError("对齐模板换成内置版后仍然不行：%s" % why2)
    return True


# ── 核心引擎 ────────────────────────────────────────────────────────────
class Engine:
    def __init__(self, log=print, asr_model=None, align_device=None,
                 asr_batch=None):
        self.log = log
        self.asr_proc = None
        self.asr_model = None
        self.align_proc = None
        self.align_model = None
        self.align_timestamp_token_id = 0
        self.device = "cpu"
        self.dtype = None          # load() 里按 cuda/cpu 定；float32 兜底
        # ★ 对齐器有【自己的】设备与 dtype（见文件顶部 ALIGN_DEVICE）。
        #   它跟 ASR 分开，是因为两者可以分别选 CPU / GPU：ASR 始终在
        #   CUDA 上，对齐器默认也在 CUDA 上（实测换页对 ASR 几乎无害，
        #   而放 CPU 会让对齐慢 4.8 倍）。
        #   这里的值只是 load() 之前的占位，load() 里按配置定死。
        self.align_device = "gpu"
        self.align_dtype = None    # GPU 上 bfloat16；CPU 上必须 float32
        # ★ 允许外部（配置层）覆盖对齐器设备；None = 用文件顶部的 ALIGN_DEVICE
        self._align_device_override = (align_device or "").strip().lower() or None
        # ★ 批量识别：一次 generate 处理几段（1 = 关掉批量，逐段跑）
        try:
            self.asr_batch = max(1, int(asr_batch)) if asr_batch else ASR_BATCH
        except (TypeError, ValueError):
            self.asr_batch = ASR_BATCH
        self.asr_path, self.aligner_path = resolve_models(asr_model)
        # ★ 1.7B 相位拆分：识别与对齐不同时驻留显存（见 load / _drop_asr）
        self._split_models = False
        self._aligner_failed = False

        # 对齐统计：跑完在日志里报一次，便于判断对齐到底有没有生效
        self.aligned_segments = 0   # 成功走词语级对齐的片段数
        self.retried_segments = 0   # 因质量不合格触发拆分重试的片段数
        self.fallback_segments = 0  # 最终降级为按字数比例估算的片段数
        # ★ v4.8.21：长停顿断行实际切出的行数（设置页开关；0 = 没开或没切）
        self._split_lines = 0
        # 字幕挂在"没有人发声"的时间上的累计秒数（用对齐词表算，跨片段累加）
        self._overhang = 0.0
        # ★ 逐片段失败统计。以前 except 只打一行日志就把片段丢掉，13 个片段
        #   全挂时外层只知道"0 条字幕"，于是报成"时间线可能没有声音"——
        #   真正的原因（模板/模型不对）被埋在日志中段。现在把失败数和首个
        #   错误带回 stats，bridge 才能如实报错。
        self.failed_segments = 0
        self.first_error = ""
        # ★ 1.3.6.4：全局逐字时间线 [(词, 绝对起, 绝对止)]，按片段顺序累加。
        #   为什么要它：对齐器每个片段都给了词语级时间，但 _timed() 只把它
        #   用成"块的起止"，块一交出去就没了。守护那边只能拿到
        #   [(start, end, text)] 三元组，于是 chain_align 的 _build_stream()
        #   永远走"段内均分"分支，切点和词时间全靠假时间算。
        #   这里把它攒起来，通过 stats 一路带到 chain_align。
        self._words_abs = []
        # ★ 1.3.6.4：链式路径要逐字时间 → 短片段也必须对齐（见 _need_align）。
        self._need_words = False

        # 断点续跑缓存（run() 里按音频指纹 + 模型/语言/提示词签名装载）
        self._seg_cache = None
        self._cache_path = None
        self._cache_dirty = False
        self.cached_segments = 0    # 本次命中缓存的片段数

        # ★ 实际用的是哪个模型、以及为什么 —— 一路带回给界面。
        #   自定义路径无效时这里会记下原因，bridge 把它写进状态文件，
        #   用户就能看见"我填的路径没用上，实际跑的是 XXX"，而不是干瞪眼。
        self.model_note = ""
        spec = str(asr_model or "").strip()
        if spec:
            choice = normalize_asr_choice(spec)
            if choice:
                # 规格二选一：目录不在就说明白，不能静默换一个模型
                want = ASR_MODEL_CHOICES.get(choice, "")
                if self.asr_path.name != want:
                    self.model_note = (
                        "⚠ 没找到 %s 模型目录（models/%s），已改用 %s"
                        % (want, want, self.asr_path.name))
            else:
                ok, why = check_asr_dir(spec)
                if ok:
                    self.model_note = str(self.asr_path)
                else:
                    self.model_note = ("⚠ 自定义模型路径无效（%s），已改用默认 %s"
                                       % (why, self.asr_path.name))

    def load(self):
        # ★ 先体检模型目录：布局不对时下面的 from_pretrained 不会报错，只会
        #   悄悄加载成随机权重（见 check_model_layout 的说明）。宁可在开始
        #   识别之前失败，也不要让用户拿"0 条字幕"去怀疑音频。
        ok, why = check_model_layout(self.asr_path)
        if not ok:
            raise RuntimeError(
                "识别模型目录和当前 transformers 对不上：%s\n"
                "目录：%s\n"
                "这份权重不会报错，只会把每个片段识别成空 —— "
                "请用安装器重装模型（装对的文件会跳过，只补不对的）。"
                % (why, self.asr_path))
        import torch
        # ★ v2.0.0：Qwen3ASR 两个类不是每个 transformers 版本都有。装错版本时
        #   原来只会甩一个裸 ImportError，用户完全看不出是版本问题（安装器
        #   那边全绿）。这里换成能照做的说明。
        try:
            from transformers import (
                AutoProcessor,
                Qwen3ASRForConditionalGeneration,
                Qwen3ASRForTokenClassification,
            )
        except ImportError as e:
            import transformers as _tf
            raise RuntimeError(
                "当前 transformers %s 里没有 Qwen3ASR 模型类（%s）。\n"
                "需要含 Qwen3-ASR 的版本，请执行（用同一个解释器）：\n"
                "  \"%s\" -m pip install -U "
                "\"transformers>=5.14\"\n"
                "仍不行就用安装器重装（安装器会自动校验并回退到可用版本）。"
                % (getattr(_tf, "__version__", "?"), e, sys.executable))

        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        # ★ dtype 必须存下来给 _to_device 用。以前那里【硬编码 bfloat16】，
        #   CPU 上大量算子不支持 bf16，generate() 直接 RuntimeError ——
        #   实测 CPU 模式 5 个片段全挂、0 条字幕。CUDA 才用 bf16。
        self.dtype = torch.bfloat16 if self.device == "cuda" else torch.float32
        dtype = self.dtype
        self.log(f"设备: {self.device.upper()}" +
                 (f"  {torch.cuda.get_device_name(0)}" if self.device == "cuda" else ""))
        if self.device == "cpu":
            # ★ 2.0.5：CPU 推理默认吃满全部核心，Resolve 的预览/播放会被一起拖卡。
            #   留一半给系统（识别慢一点，但不至于剪不动）。
            try:
                _n = max(1, (os.cpu_count() or 4) // 2)
                torch.set_num_threads(_n)
                self.log("CPU 线程数: %d（留一半给 Resolve）" % _n)
            except Exception:
                pass

        self.log("识别模型: %s" % self.asr_path.name)
        self.log("模型目录: %s" % self.asr_path)
        if self.model_note:
            self.log(self.model_note)
        self._load_asr()

        # ★ 1.7B 相位拆分：识别和对齐在时间上是分开用的，没必要两个模型同时
        #   占着显存。8 GB 卡上 1.7B(3.9G)+对齐器(1.75G)+Resolve(2.4G) 必然换页
        #   （实测对齐阶段从 19 秒涨到 351 秒）；拆开后峰值从 sum 降到 max。
        #   0.6B 两个加起来才 3.2G，不拆（省一次重载）。
        #   环境变量 VOICESWAP_SPLIT_MODELS=1/0 可强制开/关（调试用）。
        self._split_models = self._want_split_models()
        self._aligner_failed = False
        if self._split_models:
            self.log("对齐模型: 稍后加载（识别阶段不占显存）")
        else:
            self._load_aligner()
        self.loaded = True

    # ── 模型生命周期：ASR 与对齐器分开加载 / 释放（1.7B 相位拆分用）──
    def _want_split_models(self):
        """要不要「识别完先放 ASR，再上对齐器」。

        环境变量优先（调试/压测用）；否则只在 1.7B + 启用对齐器时开：
        没有对齐器就没有「对齐阶段」，拆了只会白白多一次 ASR 重载。
        """
        force = (os.environ.get("VOICESWAP_SPLIT_MODELS") or "").strip().lower()
        if force in ("1", "true", "yes", "on"):
            return True
        if force in ("0", "false", "no", "off"):
            return False
        return bool(USE_ALIGNER) and "1.7b" in self.asr_path.name.lower()

    def _load_asr(self):
        """加载 ASR 处理器 + 权重。_ensure_asr() 会在被释放后重新调用。"""
        from transformers import AutoProcessor, Qwen3ASRForConditionalGeneration
        t0 = time.time()
        self.asr_proc = AutoProcessor.from_pretrained(str(self.asr_path))
        # ★ 模板不对同样"不报错、全空"：见 ensure_transcription_template。
        #   模型自带模板能用就一个字节都不动。
        if ensure_transcription_template(self.asr_proc, self.log):
            self.log("  （识别模板已回落到内置官方版，识别结果不受影响）")
        self.asr_model = Qwen3ASRForConditionalGeneration.from_pretrained(
            str(self.asr_path), dtype=self.dtype).to(self.device).eval()
        self.log(f"  完成 ({time.time() - t0:.1f}s)")

    def _ensure_asr(self):
        if getattr(self, "asr_model", None) is None:
            self.log("  重新加载 ASR 权重…")
            self._load_asr()

    def _drop_asr(self):
        """把 ASR 权重从显存里放掉，只留对齐器。

        只在相位拆分模式（1.7B）里用：识别全部做完之后再对齐，两个模型不需要
        同时在场。拆分重试若临时把 ASR 拉回来，逐段循环末尾会再放掉一次。
        """
        if getattr(self, "asr_model", None) is None:
            return
        self.asr_model = None
        self.asr_proc = None
        try:
            import gc
            import torch
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        self.log("  已释放 ASR 权重（对齐阶段只留对齐器）")

    def _load_aligner(self):
        """加载强制对齐模型。失败只记一行、置 _aligner_failed，不中断识别。"""
        self.align_model = None
        if not USE_ALIGNER:
            self.log("对齐模型: 已关闭（按字数比例估算时间轴）")
            return
        from transformers import AutoProcessor, Qwen3ASRForTokenClassification
        self.log(f"对齐模型: {self.aligner_path.name}")
        t0 = time.time()
        try:
            aok, awhY = check_model_layout(self.aligner_path)
            if not aok:
                raise RuntimeError("目录对不上：%s" % awhY)
            self.align_proc = AutoProcessor.from_pretrained(str(self.aligner_path))
            if ensure_aligner_template(self.align_proc, self.log):
                self.log("  （对齐模板已回落到内置官方版）")
            # ★ 对齐器的设备与 dtype 独立于 ASR（见文件顶部 ALIGN_DEVICE）。
            #   实测：8 GB 卡上三方抢显存会触发 WDDM 换页，但换出去的
            #   是「冷」的对齐器权重，ASR 不受影响；把对齐器搬去 CPU
            #   则慢的是对齐本身（28 倍），整条管线慢 2.9 倍。
            a_dev, a_dtype, a_why = self._pick_align_device()
            self.align_device = a_dev
            self.align_dtype = a_dtype
            self.log("  设备: %s（%s）" % (a_dev.upper(), a_why))
            self.align_model = Qwen3ASRForTokenClassification.from_pretrained(
                str(self.aligner_path), dtype=a_dtype).to(a_dev).eval()
            # 解时间戳要用到；不同版本可能取不到该字段，取不到就留 0
            self.align_timestamp_token_id = int(
                getattr(self.align_model.config, "timestamp_token_id", 0) or 0)
            self.log(f"  完成 ({time.time() - t0:.1f}s)")
        except Exception as e:
            self.align_model = None
            self.align_proc = None
            self._aligner_failed = True
            # ★ 以前只打 type(e).__name__，"RuntimeError" 这种根本没法排查
            self.log(f"  跳过（将用比例估算时间轴）: {type(e).__name__}: {str(e)[:160]}")

    def _ensure_aligner(self):
        if not USE_ALIGNER or getattr(self, "_aligner_failed", False):
            return
        if getattr(self, "align_model", None) is None:
            self._load_aligner()

    def unload(self):
        """释放模型占用的显存/内存，返回释放的 MB（估不出来就是 0）。

        由 daemon 在空闲一段时间后调用：实测两个 0.6B 模型跑完常驻约 3.6 GB
        显存，不释放的话 Resolve 再点官方转录就顶到 8 GB 上限了。
        只做释放，不做状态判断；下次识别会重新 load()。
        """
        if not getattr(self, "loaded", False):
            return 0
        freed = 0
        try:
            import torch
            if getattr(self, "device", "") == "cuda" and torch.cuda.is_available():
                freed = int(torch.cuda.memory_allocated() // (1024 * 1024))
        except Exception:
            freed = 0
        # ★ 对齐器在 CPU 时不占显存，memory_allocated 自然就不算它 ——
        #   上面这个数字已经是「真实还给显卡的显存」，不用额外扣减。
        # 先断开引用，再让 GC 回收，最后把缓存还给驱动
        self.asr_model = None
        self.asr_proc = None
        self.align_model = None
        self.align_proc = None
        self.align_timestamp_token_id = 0
        self.align_device = "gpu"
        self.align_dtype = None
        self.loaded = False
        try:
            import gc
            gc.collect()
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        return freed

    def _to_device(self, inputs):
        import torch
        # ★ 用 load() 定下的 dtype，不能写死 bfloat16（CPU 上会 RuntimeError）
        dtype = getattr(self, "dtype", None) or torch.float32
        out = {}
        for k, v in inputs.items():
            if hasattr(v, "to"):
                out[k] = v.to(self.device, dtype) if v.is_floating_point() else v.to(self.device)
            else:
                out[k] = v
        return out

    def _to_align_device(self, inputs):
        """把对齐器的输入搬到【它自己的】设备上。

        ★ 为什么不能复用 _to_device：那个是按 ASR 的 device/dtype 搬的
          （GPU + bfloat16）。对齐器可能在 CPU 上，dtype 必须是 float32
          —— bf16 在 CPU 上很多算子不支持，会 RuntimeError。
        """
        import torch
        dtype = getattr(self, "align_dtype", None) or torch.float32
        dev = getattr(self, "align_device", None) or "cpu"
        out = {}
        for k, v in inputs.items():
            if hasattr(v, "to"):
                out[k] = v.to(dev, dtype) if v.is_floating_point() else v.to(dev)
            else:
                out[k] = v
        return out

    def _pick_align_device(self):
        """决定对齐器放哪个设备 → (device, dtype, 说明文字)

        ★ 默认 ALIGN_DEVICE="gpu"：实测对齐器在 GPU 才是快的那个 ——
          8 GB 卡上三方抢显存会触发 WDDM 换页，但换出去的是「冷」的
          对齐器权重，ASR 的热权重留在显存里，ASR 不受影响；而把对齐器
          搬去 CPU，慢的是对齐本身（实测 5.3 → 149.2 秒，28 倍），
          整条管线慢 2.9 倍。
        ★ ALIGN_DEVICE="cpu"：显存紧张、或要把显存留给 Resolve 预览时用。
          代价是整条识别慢约 2.9 倍。
        ★ ALIGN_DEVICE="auto"：有 CUDA 就 GPU，没有就 CPU。
          ★ 不按「空闲显存」判断 —— 实测那样判断会在 8 GB 卡上挑到 CPU
            （ASR 加载后只剩约 370 MB），恰好选中慢 1.8 倍的那一边。
        """
        import torch
        # 外部（config.json）指定的优先于文件顶部的默认值
        want = (self._align_device_override or ALIGN_DEVICE or "gpu").strip().lower()
        # 配置是用户手写的：非法值不抛异常，回落到经过实测的默认值
        bad = want not in ("cpu", "gpu", "auto")
        if bad:
            want = "gpu"
        note = "（配置值非法，已按默认 %s 处理）" % want if bad else ""
        # 没有 CUDA 就只能 CPU。
        # ★ 依赖 self.device：load() 会先把它定成 cuda / cpu，再调这里 ——
        #   两者共用同一块卡，ASR 不在 GPU 上时对齐器也没必要上 GPU。
        if self.device != "cuda" or not torch.cuda.is_available():
            return "cpu", torch.float32, "无 CUDA，对齐器走 CPU" + note
        if want == "cpu":
            return "cpu", torch.float32, "按配置：对齐器走 CPU" + note
        if want == "gpu":
            return "cuda", torch.bfloat16, "按配置：对齐器走 GPU" + note
        return "cuda", torch.bfloat16, "auto：有 CUDA，对齐器走 GPU" + note

    def transcribe_segment(self, audio, sr, lang, prompt=""):
        """识别一个片段 → (纯文本, 检测到的语言或 None)

        ★ lang 先过 normalize_language()：界面上的「自动识别」在这里变成
          None —— 这才是 transformers 认可的自动检测写法（传 "Auto" 会抛
          ValueError: Unsupported language: 'Auto'）。
        ★ 自动检测时模型会自己输出 `language XXX<asr_text>` 前缀，用官方
          parse_output() 剥掉，否则前缀会被原样写进字幕。
        """
        language = normalize_language(lang)
        # ★ 相位拆分模式下 ASR 可能已被释放，用到时再拉回来
        self._ensure_asr()
        inputs = self.asr_proc.apply_transcription_request(
            audio=audio, language=[language], prompt=[prompt])
        inputs = self._to_device(inputs)
        stopper = _RepeatStopper()
        # ★ 生成长度按时长封顶：0.85 秒的片段最多给 64+10 个 token，
        #   彻底堵住「退化片段一路生成到 1024」这条路（实测一次烧 68 秒）。
        seg_dur = (len(audio) / float(sr)) if sr else 0.0
        max_new = int(seg_dur * MAX_TOKENS_PER_SEC) + MAX_TOKENS_BASE
        max_new = max(32, min(1024, max_new))
        # ★ 推理必须关梯度：模型参数是 requires_grad=True，不关会为每步
        #   前向保留激活（显存涨、解码也慢几个百分点）。对齐那边一直包着
        #   torch.inference_mode()，识别这两条路以前漏了。
        import torch
        with torch.inference_mode():
            try:
                out = self.asr_model.generate(**inputs, max_new_tokens=max_new,
                                              stopping_criteria=[stopper])
            except TypeError:
                # 老版本 transformers 不认 stopping_criteria 关键字时的退路
                out = self.asr_model.generate(**inputs, max_new_tokens=max_new)
        gen = out[:, inputs["input_ids"].shape[1]:]
        texts = self.asr_proc.tokenizer.batch_decode(gen, skip_special_tokens=True)
        raw = (texts[0] if texts else "").strip()
        if _looks_anomalous(raw):
            self.log("  检测到复读/异常输出（%s…），本段作废" % raw[:24])
            return "", None
        return parse_asr_output(self.asr_proc, raw)

    def transcribe_batch(self, audios, sr, lang, prompt=""):
        """批量识别多段 → [(文本, 检测到的语言或 None), ...]

        ★ 为什么值得做（实测，真实素材 8 段 / 5~17 秒）：
            单段串行 0.97 s/段 → 批量 4 段 0.21 s/段（快 4.6 倍），
            8 段文本与单段完全相同。
          整管线实测（真实素材 300 秒切片 / 28 段）：逐段 25.1 s →
          批量 4 段 10.0 s（快 2.5 倍），端到端 29.2 s → 14.3 s。
          瓶颈在"逐 token 解码的每步开销"：单段生成时显卡功耗只有
          30~64 W，远没跑满；一次喂 4 段就把这些开销摊掉了。

        ★ 文字不是逐字一致（28 段里 1~2 段差一两个字）：差的都是模型
          本来就两可的地方 —— 同音字「他/它」、感叹号 vs 逗号、引号位置，
          长度完全相同，没有截断也没有乱码。原因是批内的补齐改变了
          数值，于是这类两可处会换一边选。批越大越常见。
          要跟改造前逐字一致就把 asr_batch 设成 1（走单段路径）。

        ★ 必须带 language 预填（跟单段路径一模一样）：不带预填时模型要
          自己吐 "language xx<asr_text>" 前缀，实测会提前 EOS、文本被
          截短。那是模型行为不是批量的问题，但两边必须一样才对得上。

        ★ 生成长度按这一批里最长的那段算：短的自己会 EOS，多给的额度
          只在"个别段复读"时才会被浪费（那种段会走拆分重试，结果作废）。
        """
        if not audios:
            return []
        import torch
        # ★ 相位拆分模式下 ASR 可能已被释放；批量路径以前没有这个守卫，
        #   万一在拆分后走到这里就是 AttributeError（asr_proc 为 None）。
        self._ensure_asr()
        language = normalize_language(lang)
        inputs = self.asr_proc.apply_transcription_request(
            audio=list(audios), language=[language] * len(audios),
            prompt=[prompt] * len(audios))
        inputs = self._to_device(inputs)
        caps = []
        for seg in audios:
            dur = (len(seg) / float(sr)) if sr else 0.0
            caps.append(max(32, min(1024, int(dur * MAX_TOKENS_PER_SEC)
                                    + MAX_TOKENS_BASE)))
        stopper = _RepeatStopper()
        # ★ 同 transcribe_segment：关梯度，省显存也快一点
        with torch.inference_mode():
            try:
                out = self.asr_model.generate(**inputs, max_new_tokens=max(caps),
                                              stopping_criteria=[stopper])
            except TypeError:
                out = self.asr_model.generate(**inputs, max_new_tokens=max(caps))
        gen = out[:, inputs["input_ids"].shape[1]:]
        texts = self.asr_proc.tokenizer.batch_decode(gen, skip_special_tokens=True)
        res = []
        for raw in texts:
            raw = (raw or "").strip()
            if _looks_anomalous(raw):
                self.log("  检测到复读/异常输出（%s…），本段作废" % raw[:24])
                res.append(("", None))
                continue
            res.append(parse_asr_output(self.asr_proc, raw))
        return res

    def align_segment(self, audio, text, lang):
        """对本片段做词语级对齐 → [(词, 开始秒, 结束秒), ...]；失败返回 None

        走官方三步：prepare_forced_aligner_inputs → 模型 forward →
        decode_forced_alignment。返回的时间是【相对本片段】的秒数。
        """
        if self.align_model is None or self.align_proc is None:
            return None
        if not text.strip() or lang not in ALIGNER_LANGS:
            return None
        import torch
        try:
            with torch.inference_mode():
                inputs, word_lists = self.align_proc.prepare_forced_aligner_inputs(
                    audio=audio, transcript=text, language=lang)
                # ★ 用对齐器自己的设备搬输入（CPU + float32），
                #   不能用 _to_device —— 那是 ASR 的 GPU + bfloat16。
                inputs = self._to_align_device(inputs)
                out = self.align_model(**inputs)
            logits = out.logits if hasattr(out, "logits") else out[0]
            items = self.align_proc.decode_forced_alignment(
                logits, inputs["input_ids"], word_lists,
                timestamp_token_id=self.align_timestamp_token_id)
            words = items[0] if items else []
            return [(w.get("text", ""), float(w["start_time"]), float(w["end_time"]))
                    for w in words
                    if "start_time" in w and "end_time" in w]
        except Exception as e:
            self.log("  对齐失败（本段改用比例估算）: %s: %s"
                     % (type(e).__name__, str(e)[:160]))
            return None

    def _collect_words(self, words, seg_start):
        """把本片段的词时间（相对片段）转成绝对时间，累进全局时间线。

        ★ 1.3.6.4：这里只做累加，不做去重/排序 —— 片段是按顺序处理的，
          但拆分重试会递归产生子片段，顺序仍是音频顺序；最终 run() 收尾
          时统一排序，保证 chain_align 能单指针扫过去。
        """
        if not words:
            return
        try:
            st = float(seg_start)
        except (TypeError, ValueError):
            return
        for w in words:
            try:
                wtxt, a, b = w[0], float(w[1]), float(w[2])
            except (TypeError, ValueError, IndexError):
                continue
            if not wtxt:
                continue
            self._words_abs.append((wtxt, st + a, st + b))

    def _timed(self, sents, words, st, en, split_pause=0.0, max_chars=0):
        """切好的行 → 带时间戳的块（词级对齐优先，没有就按字数比例摊）。

        ★ 缓存命中和新识别都走这里，长停顿断行也在这里做一次，两条路结果一致。
        ★ v4.8.24：在断行之后补两道观感修补 —— 先给过长的条目再切一刀，
          再把不足 0.4 秒的碎片并进前一条。两刀都放在这里，缓存命中同样生效。
          max_chars 用来算列宽上限，避免"并条把行拼回 9~12 字"（8 字档实测踩过）。
        """
        max_width = max_chars * 2 if max_chars and max_chars > 0 else 0
        if words:
            blocks = assign_times_by_words(sents, words, st)
            if split_pause and split_pause > 0:
                blocks, n = split_at_long_pauses(blocks, words, st, split_pause,
                                                max_chars)
                self._split_lines += n
            blocks, n2 = resplit_overlong_blocks(blocks, words, st)
            self._resplit_lines = getattr(self, "_resplit_lines", 0) + n2
            blocks, n3 = merge_tiny_blocks(blocks, max_width=max_width)
            self._merged_lines = getattr(self, "_merged_lines", 0) + n3
            # ★ 必须在断行【之后】统计，否则开了开关数字也不动
            self._overhang += self._word_overhang(blocks, words, st)
            return blocks
        blocks = distribute_timing(sents, st, en)
        blocks, n2 = resplit_overlong_blocks(blocks, None, st)
        self._resplit_lines = getattr(self, "_resplit_lines", 0) + n2
        blocks, n3 = merge_tiny_blocks(blocks, max_width=max_width)
        self._merged_lines = getattr(self, "_merged_lines", 0) + n3
        return blocks

    def _word_overhang(self, blocks, words, seg_start):
        """块里有多少秒完全没有词覆盖 —— 字幕挂在静音上的量。

        ★ 用对齐器给的词时间算，不用 VAD：VAD 段本身就把停顿算进去了，
          拿它当分母会算出负值（实测 -10.8s），反而误导。
        """
        iv = [(seg_start + float(w[1]), seg_start + float(w[2])) for w in words]
        total = 0.0
        for st, en, _t in blocks:
            covered = 0.0
            for a, b in iv:
                lo, hi = max(a, st), min(b, en)
                if hi > lo:
                    covered += hi - lo
            total += max(0.0, (en - st) - covered)
        return total

    def _blocks_from_text(self, text, words, st, en, align_lang, max_chars,
                          strip_all_punct, trim_punct, split_pause=0.0):
        """原文 → 字幕块（切句 + 分配时间）。

        缓存命中和新识别共用这一段：缓存里存的是【原文 + 词级对齐】，
        所以用户改「每行字数」「去标点」这些纯排版选项时，重跑会命中缓存
        但仍然按新选项重新切行 —— 既省时间又不会拿旧排版凑数。
        ★ v4.8.24：缓存里带着词级对齐，就把词边界传给切句，折行断在词上。
        """
        sents = split_sentences(text, max_chars,
                                word_cuts=_word_char_cuts(text, words))
        if strip_all_punct:
            sents = drop_all_punct(sents)
        elif trim_punct:
            sents = strip_tail_punct(sents)
        if not sents:
            return []
        return self._timed(sents, words, st, en, split_pause, max_chars)

    def _cache_put(self, key, text, align_lang, words):
        if not key or self._seg_cache is None or not text:
            return
        self._seg_cache[key] = {
            "t": text,
            "l": align_lang or "",
            "w": [[str(w[0]), round(float(w[1]), 3), round(float(w[2]), 3)]
                  for w in (words or [])],
        }
        self._cache_dirty = True

    def _need_align(self, seg_dur, text):
        """这个片段值不值得跑 0.6B 对齐器。

        实测：309 段里绝大多数只有几秒、一两句话，做词级对齐对最终落地
        没有区别（Resolve 反正会重新分段），却要付一次完整 forward。
        所以只有「够长」或「字够多」的片段才对；其余按字数比例估时。

        ★ 1.3.6.4：链式路径（原生转录对齐）例外 —— 那时逐字时间是【要写进
          转录的】，不是只用来切块。短片段跳过对齐会让那一段的 word 时间
          退回均分，正是"个别字幕和时间轴对不上"的来源。
          实测这份素材 33 段全部低于 8 秒 / 40 字 → 全部被跳过 → 逐字时间
          一个都没有，接进来的时间线是空的。
        """
        if self._need_words:
            return True
        if not ALIGN_ON_DEMAND:
            return True
        if seg_dur >= ALIGN_MIN_SEG_SEC:
            return True
        return len(text or "") >= ALIGN_MIN_CHARS

    def _seg_too_quiet(self, seg, st, en, log_it=True):
        """这一段电平低到不像有人声吗？（是 → 上层跳过，不进模型）

        ★ v4.8.23：电平极低的片段不进模型。VAD 已经尽量挡了，但音乐、
          电流声这类"有能量没人声"的段仍会漏进来，模型就会编字。
        ★ 算 RMS 不给整段建 float64 副本：35 秒的片段原来是 2 × 4.5 MB，
          309 段累计约 2.8 GB 的瞬时分配。分块累加后峰值只有 1.25 MB、
          耗时从 3.33 ms 降到 1.38 ms，数值差 4e-16（相对），
          离 -52 dBFS 的判定门差着十几个数量级。
        ★ 抽成方法：批量识别前要先扫一遍把"太安静"的段剔掉，
          不然它们会白占批量里的一个位置还产出空文本。
        """
        import numpy as np
        if not len(seg):
            return False
        _acc = 0.0
        for _s0 in range(0, len(seg), 81920):
            _blk = seg[_s0:_s0 + 81920].astype("float64")
            _acc += float(np.dot(_blk, _blk))
        seg_rms = (_acc / len(seg)) ** 0.5
        if seg_rms > 0 and 20.0 * math.log10(max(seg_rms, 1e-12)) < -52.0:
            if log_it:
                self.log("  片段 %.1f~%.1fs 电平 %.0f dBFS，判为无语音（跳过）"
                         % (st, en, 20.0 * math.log10(max(seg_rms, 1e-12))))
            return True
        return False

    def _cached_segment(self, st, en, depth):
        """这一段能直接吃分段缓存吗？→ (key, 文本, 词表, 语言) 或 None

        ★ 抽成方法：批量识别前要预判哪些段要识别、哪些直接吃缓存，
          这里跟 _process_segment 必须用同一套判定，否则会出现
          "预判要识别、实际吃缓存"（白算一遍）或反过来。
        """
        if depth != 0 or self._seg_cache is None:
            return None
        key = "%.2f-%.2f" % (round(st, 2), round(en, 2))
        hit = self._seg_cache.get(key)
        if not (isinstance(hit, dict) and hit.get("t")):
            return None
        words = [tuple(w) for w in (hit.get("w") or [])
                 if isinstance(w, (list, tuple)) and len(w) == 3]
        # ★ 1.3.6.4：要逐字时间时，缓存里没有词边界就当未命中 ——
        #   旧缓存是「短片段跳过对齐」时期写下的，直接拿来用就拿不到
        #   逐字时间，等于这一版白改。重跑一次会把它补全。
        if self._need_words and not words:
            return None
        return (key, hit["t"], words, hit.get("l"))

    def _process_segment(self, audio, sr, st, en, lang, prompt, max_chars,
                         strip_all_punct, trim_punct, depth=0, split_pause=0.0,
                         pre_text=None):
        """处理单个语音片段 → 字幕块列表

        优先走 ForcedAligner 词语级对齐。对齐质量不合格时，把片段
        【一分为二】重新识别并对齐（即「空洞检测重试」，只重试一层），
        两半都拿不到合格结果才降级为按字数比例估算。

        ★ v2.0.0：只在 depth == 0（真正的顶层片段）读写分段缓存。
          拆分出来的子片段不单独缓存 —— 它们的区间是临时算的，
          下次运行未必还是这个切法，缓存了也用不上。

        ★ pre_text：批量模式下这一段的文本已经由 transcribe_batch()
          算好了，传进来就跳过本函数里的识别调用，其余流程一模一样。
          拆分重试的子片段不传（它们没进过批量），走原来的单段路径。
        """
        seg = audio[int(st * sr): int(en * sr)]
        if len(seg) < sr * 0.1:
            return []
        seg_dur = len(seg) / sr
        t0 = time.time()          # 本片段（含拆分重试）的耗时起点

        if self._seg_too_quiet(seg, st, en):
            return []

        # ── 断点续跑：命中上次跑过的同一片段 ──
        key = None
        if depth == 0 and self._seg_cache is not None:
            key = "%.2f-%.2f" % (round(st, 2), round(en, 2))
        cached = self._cached_segment(st, en, depth)
        if cached is not None:
            _key, ctext, words, clang = cached
            self.cached_segments += 1
            self._collect_words(words, st)
            return self._blocks_from_text(
                ctext, words, st, en, clang, max_chars,
                strip_all_punct, trim_punct, split_pause)

        if pre_text is None:
            text, detected = self.transcribe_segment(seg, sr, lang, prompt)
        else:
            text, detected = pre_text
        if not text:
            # 空结果（含复读/异常作废）：也走一次拆分重试 —— 两半各自
            # 有机会出正常结果；重试仍空才真正放弃这个片段。
            if (depth == 0 and (en - st) >= 1.0
                    and (time.time() - t0) < SEG_TIME_BUDGET_SEC):
                self.retried_segments += 1
                self.log("  片段 %.1f~%.1fs 无有效文本，拆分重试" % (st, en))
                mid = (st + en) / 2.0
                parts = []
                for a, b in ((st, mid), (mid, en)):
                    parts.extend(self._process_segment(
                        audio, sr, a, b, lang, prompt, max_chars,
                        strip_all_punct, trim_punct, depth + 1, split_pause))
                return parts
            return []

        # 对齐用的语言：自动检测时以模型报出来的为准（它才准）
        align_lang = normalize_language(lang)
        if detected in ALIGNER_LANGS:
            align_lang = detected

        sents = split_sentences(text, max_chars)
        if strip_all_punct:
            sents = drop_all_punct(sents)
        elif trim_punct:
            sents = strip_tail_punct(sents)
        if not sents:
            return []

        want_align = (USE_ALIGNER and align_lang in ALIGNER_LANGS
                      and self._need_align(seg_dur, text))
        if want_align:
            words = self.align_segment(seg, text, align_lang)
            ok, why = check_alignment(words, seg_dur) if words else (False, "没有结果")
            if ok:
                self.aligned_segments += 1
                self._cache_put(key, text, align_lang, words)
                self._collect_words(words, st)
                # ★ v4.8.24：拿到词边界后按词边界【重切一次】句子。
                #   上面那次切句发生在对齐之前，只能用"标点/原子边界"，
                #   于是出现「我代 / 表某地」「中秋祝 / 福。」这类词内断开。
                #   重切只是纯文本运算，代价可以忽略。
                sents2 = split_sentences(text, max_chars,
                                         word_cuts=_word_char_cuts(text, words))
                if strip_all_punct:
                    sents2 = drop_all_punct(sents2)
                elif trim_punct:
                    sents2 = strip_tail_punct(sents2)
                return self._timed(sents2 or sents, words, st, en, split_pause,
                                    max_chars)

            # ── 空洞检测重试：一分为二，各自重新识别 + 对齐 ──
            # ★ 性能：本段已经超预算就不再拆 —— 拆开是两次完整识别 + 对齐，
            #   坏片段会越拆越慢（实测一次重试烧掉 68 秒）。
            over_budget = (time.time() - t0) >= SEG_TIME_BUDGET_SEC
            if depth == 0 and (en - st) >= 1.0 and not over_budget:
                self.retried_segments += 1
                self.log("  片段 %.1f~%.1fs 对齐不合格（%s），拆分重试" % (st, en, why))
                mid = (st + en) / 2.0
                parts = []
                for a, b in ((st, mid), (mid, en)):
                    parts.extend(self._process_segment(
                        audio, sr, a, b, lang, prompt, max_chars,
                        strip_all_punct, trim_punct, depth + 1, split_pause))
                if parts:
                    return parts
            else:
                self.log("  片段 %.1f~%.1fs 对齐不合格（%s），改用比例估算%s"
                         % (st, en, why, "（已超时预算）" if over_budget else ""))
            self.fallback_segments += 1
        elif USE_ALIGNER and align_lang in ALIGNER_LANGS:
            # ★ 性能：短片段主动跳过对齐 —— 直接按字数比例估时。
            #   日志只打前几条，免得 300 段刷屏；总数在 run() 结束时汇总。
            self.skipped_align += 1
            if depth == 0 and self.skipped_align <= 3:
                self.log("  片段 %.1f~%.1fs 时长 %.1fs / %d 字，跳过对齐（比例估时）"
                         % (st, en, seg_dur, len(text)))
        else:
            self.fallback_segments += 1

        self._cache_put(key, text, align_lang, None)
        return self._timed(sents, None, st, en, split_pause, max_chars)

    def run(self, path, lang="Chinese", prompt="", max_chars=12,
            remove_gaps=False, trim_punct=False, strip_all_punct=False,
            progress=None, min_dur=0.04, split_pause=0.0, stage=None,
            need_words=False, batch_progress=None):

        # ★ stage(msg)：阶段回调。音频提取（几十秒）和 VAD（几十秒）这两段
        #   以前完全没有输出，界面只能干等 —— 47 分钟的素材前 90 秒像卡死。
        #   有它就够了：调用点很少，不需要节流。
        def _stage(msg):
            if stage:
                try:
                    stage(msg)
                except Exception:
                    pass

        # ★ v4.8.21：split_pause 允许两种写法 —— True/False（设置页开关）
        #   或秒数（0 = 关）。统一成秒，后面只用 limit。
        limit = PAUSE_SPLIT_SEC if split_pause is True else float(split_pause or 0.0)

        t_start = time.time()
        _stage("提取音频…")
        audio, sr = extract_audio(path)
        dur = len(audio) / sr
        self.log(f"音频时长 {dur:.1f} 秒")

        _stage("检测语音片段…")
        segs = detect_speech(audio, sr)
        self.log("检测到 %d 个语音片段（%s）"
                 % (len(segs), "silero-vad" if silero_available() else "能量阈值"))
        _stage("识别 0/%d 段…" % len(segs))

        # ── 断点续跑：装载上次的分段缓存 ──
        #   签名 = 音频指纹 + 模型 + 语言 + 提示词。任一项变了就整份作废，
        #   绝不允许拿旧模型的识别结果冒充新模型的。
        self._seg_cache, self._cache_path = _load_seg_cache(
            path, self.asr_path, lang, prompt)
        # ★ 修：以前 MISS 时 _seg_cache 是 None，_cache_put 直接 return，
        #   于是第一次跑永远写不出缓存 —— 每次重跑都从零开始。
        if self._seg_cache is None and self._cache_path is not None:
            self._seg_cache = {}
        if self._seg_cache:
            self.log("发现上次的分段缓存（%d 段），可续跑" % len(self._seg_cache))
        self._cache_dirty = False
        self.cached_segments = 0
        self.failed_segments = 0
        self.first_error = ""
        self._split_lines = 0
        self._resplit_lines = 0     # v4.8.24：长条再切了一刀的次数
        self._merged_lines = 0      # v4.8.24：碎片并进前一条的次数
        self._overhang = 0.0
        # ★ 同一实例连跑两次时，这三个统计以前会累加（日志里出现"24 段对齐"）
        self.aligned_segments = 0
        self.retried_segments = 0
        self.fallback_segments = 0
        self.skipped_align = 0        # 短片段主动跳过对齐（性能优化）
        self._words_abs = []          # 1.3.6.4：本次运行的逐字时间线（重置）
        self._need_words = bool(need_words)   # 1.3.6.4：链式路径强制对齐

        blocks = []
        ctx = ""          # 跨窗上下文粘滞：前一窗已接受文本的尾部
        # ★★ v2.0.7：CTX_CHARS 由 120 改成 0 —— 关掉跨窗上下文。
        #    这个"上下文"本质就是 prompt（拼进 seg_prompt 传给模型），而用户
        #    实测 prompt 会被模型当正文吐出来：每一窗开头重复上一窗的尾巴，
        #    表现出来正是「提示词落在字幕里、位置还不对」。
        #    关掉的代价：跨窗的人名/数字写法可能不一致（同一名字两窗两种写法）。
        #    真要恢复，把这里改回 120 —— 但注意下面的切片必须走 `CTX_CHARS > 0`
        #    的判断，因为 Python 里 `s[-0:]` 等于 `s[0:]`（整个字符串），
        #    直接把 0 塞进切片会变成"每窗都把上一窗全文当 prompt"。
        CTX_CHARS = 0
        # ★ 批量识别：一次 generate 处理几段（见文件顶部 ASR_BATCH）。
        #   实测批量 4 段比逐段快 4.6 倍，文本逐字一致。
        batch_n = max(1, int(getattr(self, "asr_batch", 1) or 1))

        # ── ① 先扫全部片段：哪些段真要识别（不吃缓存、不是太安静）──
        #   判定用的是 _cached_segment / _seg_too_quiet，和 _process_segment
        #   里的是同一套，否则会出现「预判要识别、实际吃缓存」的白算。
        todo = []
        for (st, en) in segs:
            if self._cached_segment(st, en, 0) is not None:
                continue
            seg = audio[int(st * sr): int(en * sr)]
            if len(seg) < sr * 0.1:
                continue
            if self._seg_too_quiet(seg, st, en, log_it=False):
                continue
            todo.append((st, en, seg))

        # ── ② 批量识别 ──
        #   ★ 只有一段要识别时走单段路径：批量没有收益，而单段路径的
        #     生成长度上限是按这一段算的，更省。
        #   ★ CTX_CHARS > 0 时也走单段：跨窗上下文让每段的 prompt 都
        #     不一样（它依赖上一段的识别结果），没法放一起批。
        pre = {}
        # ★ asr_batch=1 时完全不走批量：走原来的单段路径，结果与改造前逐字一致
        #   （实测批量路径会在同音字/标点上偶有分歧，见 transcribe_batch 的说明）。
        if batch_n > 1 and len(todo) > 1 and not ctx and CTX_CHARS == 0:
            # ★ 全局按音频长度排序后再分批：批里的音频会被补齐到同一长度，
            #   一段 30 秒的会把同批其他几段一起拖慢（批越大越亏）。
            #   实测这份素材的片段时长散在 5~32 秒之间，不排序的话每批
            #   都要按最长的那段算额度，短段全在陪跑。
            #   排序只决定「谁跟谁一批」，不影响处理顺序（字幕顺序不变）。
            todo.sort(key=lambda it: len(it[2]))
            # ★ 批量阶段单独报进度（batch_progress）：以前进度只在后面的逐段
            #   循环里发，批量解码（47 分钟素材 2~6 分钟）期间界面一直停在
            #   「识别 0/N 段…、0%」，用户以为卡死。
            for i in range(0, len(todo), batch_n):
                sub = todo[i:i + batch_n]
                try:
                    outs = self.transcribe_batch(
                        [s for (_, _, s) in sub], sr, lang, prompt)
                except Exception as e:
                    # 这一批改逐段识别（pre 里没有它 → 走单段路径）
                    self.log("  批量识别失败（%s: %s），这批改逐段识别"
                             % (type(e).__name__, str(e)[:120]))
                    continue
                for (st, en, _s), o in zip(sub, outs):
                    pre[(st, en)] = o
                if batch_progress:
                    # ★ 不能 try/except 吞掉：守护的进度回调里会检查 STOP 文件并
                    #   抛 Stopped 来中止识别。以前这里 `except Exception: pass`
                    #   会把 Stopped 吞掉 —— 批量解码要 2~6 分钟，这段时间点
                    #   「停止」等于没点。跟逐段那次的 progress() 保持同样语义。
                    batch_progress(min(len(todo), i + len(sub)), len(todo))

        # ── ②.5 相位拆分（1.7B）：批量已覆盖全部待识别段 → 先放 ASR，再上对齐器 ──
        #   任一段没拿到批量结果时不拆：那种情况要留着 ASR 做单段补识别，
        #   拆了反而要来回换模型（比换页更亏）。
        if getattr(self, "_split_models", False):
            missing = [k for k in todo if (k[0], k[1]) not in pre]
            if missing:
                self.log("  有 %d 段没拿到批量结果，本轮保留 ASR（不拆相位）"
                         % len(missing))
            else:
                self._drop_asr()
        self._ensure_aligner()

        # ── ③ 逐段处理（顺序不变：字幕顺序不能乱）──
        for idx, (st, en) in enumerate(segs, 1):
            if progress:
                progress(idx, len(segs))
            # 把上一窗的文本尾部拼进 prompt：模型看到前文，跨窗处的用词、
            # 人名、数字写法才能保持一致（否则同一名字在两窗里两种写法）。
            seg_prompt = prompt
            if ctx:
                seg_prompt = (prompt + " " if prompt else "") + ctx
            try:
                blocks.extend(self._process_segment(
                    audio, sr, st, en, lang, seg_prompt, max_chars,
                    strip_all_punct, trim_punct, split_pause=limit,
                    pre_text=pre.get((st, en))))
            except Exception as e:
                # ★ 只打 type(e).__name__ 会把真正的错误信息吞掉。
                #   CPU 上 5 个片段全挂时只显示"RuntimeError"，根本没法排查。
                self.failed_segments += 1
                if not self.first_error:
                    self.first_error = "%s: %s" % (type(e).__name__, e)
                self.log(f"  片段 {idx} 失败: {type(e).__name__}: {e}"[:300])
                continue
            # ★ 相位拆分：拆分重试可能临时把 ASR 拉回来（子片段没进批量），
            #   处理完这一段就再放掉，别让它一直占着显存。
            if getattr(self, "_split_models", False) and self.asr_model is not None:
                self._drop_asr()
            # 更新粘滞上下文（失败片段沿用上一窗的，不更新）
            # ★ v2.0.7：必须判 CTX_CHARS > 0 —— Python 的 s[-0:] 是 s[0:]
            #   （整个字符串），写成无条件切片会在 CTX_CHARS=0 时把上一窗
            #   全文当 prompt 塞进去，正好是我们要避免的事。
            if blocks and CTX_CHARS > 0:
                ctx = str(blocks[-1][2]).strip()[-CTX_CHARS:]
            # 断点续跑：每 10 段落一次盘。不能等全部跑完才写 ——
            # 中途断电/显存炸了正是最需要缓存的时候。
            if self._cache_dirty and idx % 10 == 0:
                _save_seg_cache(self._cache_path, path, self.asr_path,
                                lang, prompt, self._seg_cache, dur)
                self._cache_dirty = False

        if self._cache_dirty:
            _save_seg_cache(self._cache_path, path, self.asr_path,
                            lang, prompt, self._seg_cache, dur)
            self._cache_dirty = False
        if self._cache_path:
            _seg_cache_prune()
        if self.cached_segments:
            self.log("断点续跑：%d 段直接复用上次结果（共 %d 段）"
                     % (self.cached_segments, len(segs)))

        if USE_ALIGNER:
            self.log("对齐结果：%d 段词语级对齐，%d 段拆分重试，%d 段降级为比例估算"
                     % (self.aligned_segments, self.retried_segments,
                        self.fallback_segments))
            if self.skipped_align:
                self.log("  另有 %d 段为短片段，按比例估时（跳过对齐）"
                         % self.skipped_align)

        # ★ 有片段抛异常就必须说出来。"片段失败"N 行 + "完成 0 条字幕" 之间
        #   隔着几十行对齐日志，用户最先看到的是最后那句"没有声音"。
        if self._split_lines:
            self.log("长停顿断行：多切出 %d 行（块内静音 ≥%.2fs）"
                     % (self._split_lines, limit))

        if self.failed_segments:
            self.log("⚠ %d/%d 个片段识别失败，首个错误：%s"
                     % (self.failed_segments, len(segs), self.first_error[:160]))

        # ★ 兜底：绝不能出现空字幕块（Resolve 里会显示一个空的字幕 Box）。
        #   极短片段偶尔会被识别成一串纯标点，切完句就被清掉了，但时间戳已经
        #   排好 —— 实测 121 条里就有 2 条这种空块，一起写进 SRT 会造成脏数据。
        # ★ v4.8.24：整条只有一个「。」的块也要处理（它 strip 后不是空串，
        #   原来的过滤拦不住），跨片段的那种在 split_sentences 里管不到，
        #   这里统一并进前一条。
        blocks, n_punct = merge_punct_only_blocks(blocks, max_width=max_chars * 2)
        self._merged_lines = getattr(self, "_merged_lines", 0) + n_punct

        # ★ v4.8.25：跨片段再并一次碎片。
        #   merge_tiny_blocks 在 _timed 里只处理【片段内部】，而实测那批
        #   0.30 秒的「好，可以。」正好是每个 VAD 片段末尾的降级段，
        #   自成一个片段 → 片段内没有"前一条"可并，于是每条都留了下来
        #   （10 分钟素材里出现了 5 次）。这里在片段之间再收一次。
        blocks, n_tiny = merge_tiny_blocks(blocks, max_width=max_chars * 2)
        self._merged_lines = getattr(self, "_merged_lines", 0) + n_tiny

        # ★ v4.8.24：出口统一兜一次宽度 —— 上游三条路各自判断过，
        #   实测 8 字档仍会漏 2 条 18 列的行。
        blocks, n_refold = refold_overlong_text(blocks, max_chars)
        if n_refold:
            self.log("超宽再折：%d 条超过 %d 字的行在写盘前重新折开"
                     % (n_refold, max_chars))

        # ★★ v1.2.0：行尾标点的【最后一道收口】。
        #   为什么必须有：strip_tail_punct 只在切句之后执行一次（见
        #   _blocks_from_text / _process_segment），而它后面还有三条会重新
        #   切分文本的路径 —— 长条再切（resplit_overlong_blocks）、长停顿
        #   断行（split_at_long_pauses）、超宽再折（refold_overlong_text）。
        #   三条都【优先切在标点之后】，于是「时值中秋佳节，」这种行尾逗号
        #   又被造了出来，而且最后一条正好在写盘前，必然进 SRT。
        #   实测复现：输入「我们今天在这里欢聚一堂，共同庆祝…」8 字档，
        #   上面三条分别产出「…欢聚一堂，」「聚一堂，」「…欢聚一堂，」。
        #   这里不管前面几条路径动过文本，写盘前统一抹一遍，出口一律干净。
        #   与「去除标点符号」不冲突：那条路早把标点删光了，这里只是空转。
        if trim_punct or strip_all_punct:
            swept, n_tail = [], 0
            for st, en, tx in blocks:
                t = _flatten_ws(str(tx or ""))
                t2 = t.rstrip(TRAIL_PUNCT).strip()
                if t2 != t.strip():
                    n_tail += 1
                if t2:
                    swept.append((st, en, t2))
                else:
                    self.log("  丢弃 1 个只剩标点的块（%.2f~%.2fs）" % (st, en))
            blocks = swept
            if n_tail:
                self.log("句末去标点：%d 条行尾标点已抹掉" % n_tail)

        bad = [b for b in blocks if not str(b[2]).strip()]
        if bad:
            self.log("丢弃 %d 个空字幕块（原始文本只剩标点）" % len(bad))
            blocks = [b for b in blocks if str(b[2]).strip()]

        if getattr(self, "_merged_lines", 0):
            self.log("碎片并条：%d 条过短/纯标点的字幕并入前一条"
                     % self._merged_lines)
        if getattr(self, "_resplit_lines", 0):
            self.log("长条再切：%d 条超过 %.1f 秒的字幕按词边界又切了一刀"
                     % (self._resplit_lines, MAX_SHOW_SEC))

        if remove_gaps and blocks:
            # ★★ 以前这里写成 `for b in blocks: b = (...)` —— 循环变量 b 只是
            #    元组的一个副本，改完丢掉，blocks 一行没动 ⇒ "字幕无间隙"
            #    勾了等于没勾。改成真正重建列表。
            # ★★★ 但"重建"必须是【延长结束时间】，不能是【前移开始时间】：
            #    后者把总时长压短（212.6s → 185.9s），越往后偏得越多。
            before = blocks[-1][1]
            shown = sum(e - s for s, e, _ in blocks)
            blocks = fill_gaps(blocks, min_dur=min_dur)
            self.log(
                "无间隙：显示区间 %.1fs → %.1fs，末尾 %.1fs 未变"
                "（只拉长结束时间，开始时间一律不动 → 始终与音频同步）"
                % (shown, sum(e - s for s, e, _ in blocks), before))
        elif min_dur and min_dur > 0.04:
            # 没勾「无间隙」时也要尊重最短显示时长（v2.0.0）
            blocks = enforce_min_duration(blocks, min_dur)

        elapsed = time.time() - t_start
        rtf = elapsed / dur if dur > 0 else 0
        self.log(f"完成 {len(blocks)} 条字幕，耗时 {elapsed:.1f}s（实时系数 {rtf:.2f}）")
        # ★ 1.3.6.4：全局逐字时间线。chain_align 拿它当时间锚点，把"段内
        #   均分的假时间"换成"这个字被念出来的真实时刻"。
        wline = sorted(self._words_abs, key=lambda x: x[1])
        if wline:
            self.log("逐字时间线：%d 个词（覆盖 %.1f~%.1fs）"
                     % (len(wline), wline[0][1], wline[-1][2]))
        return blocks, {"duration": dur, "elapsed": elapsed, "rtf": rtf,
                        "device": self.device, "segments": len(segs),
                        # ★ 给 bridge 报实话用：0 条字幕到底是"没声音"还是"全挂了"
                        "failed": self.failed_segments,
                        "first_error": self.first_error[:200],
                        # ★ v4.8.21：给界面/诊断看的两个量
                        "split_lines": self._split_lines,
                        # ★ v4.8.24：长条再切 / 碎片并条 的次数
                        "resplit_lines": getattr(self, "_resplit_lines", 0),
                        "merged_lines": getattr(self, "_merged_lines", 0),
                        # 字幕挂在"没有人发声"的时间上的总量（用对齐词表算）
                        "overhang_s": round(self._overhang, 2),
                        # ★ 1.3.6.4：逐字时间线（绝对时间）。给 chain_align 当锚点。
                        "words": [[w[0], round(w[1], 3), round(w[2], 3)]
                                  for w in wline]}
