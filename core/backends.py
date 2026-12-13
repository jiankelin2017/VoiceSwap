# -*- coding: utf-8 -*-
"""识别后端的抽象层。

现在只有一种实现：本地 Qwen3-ASR（`local-qwen3`）。
这一层的价值是：**将来如果 Resolve 真开放了"替换 ASR 模型"的接口**
（或者你想接云端识别），只要在这里加一个 Backend 子类，
daemon / voiceswap 一行都不用改。

    from backends import get_backend
    be = get_backend(cfg.get("backend"))
    blocks = be.transcribe(path, chars=12, log=log)

约定：`transcribe()` 返回 [(起始秒, 结束秒, 文本)]，文本**保留标点**。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


class Backend:
    """识别后端接口。新后端实现这三个成员即可。"""

    name = "base"
    label = "未命名"

    def __init__(self, model=None, log=print):
        # ★ 最近一次识别的诊断信息。引擎把"失败了几段、首个错误是什么"
        #   算好了放在 stats 里，必须传出去：以前 transcribe() 只返回 blocks，
        #   守护看不到 stats，于是"所有片段都抛异常"被当成"这段没声音"，
        #   写进状态文件后【永远不再重试】—— 一次 CUDA OOM 就够。
        self.last_stats = {}

    def available(self):
        """当前环境能不能用。"""
        return False

    def reason(self):
        """不能用的原因（给界面显示）。"""
        return ""

    def transcribe(self, media_path, chars=12, log=print, progress=None,
                   batch_progress=None):
        raise NotImplementedError

    def unload(self, log=print):
        """释放模型占用的显存/内存，返回释放的 MB。

        由 daemon 在空闲一段时间后调用（config: idle_unload_sec）。
        默认什么都不做；占用显存的后端自己覆盖。
        """
        return 0


class LocalQwenBackend(Backend):
    """本地 Qwen3-ASR + 强制对齐（当前唯一可用实现）。"""

    name = "local-qwen3"
    label = "本地 Qwen3-ASR"

    def __init__(self, model=None, log=print, align_device=None,
                 asr_batch=None, asr_prompt=None, lang=None):
        self.model = model or None
        self.log = log
        # ★ 批量识别：一次 generate 处理几段（1 = 逐段跑）。
        #   实测批量 4 段比逐段快 4.6 倍，文本逐字一致。
        self.asr_batch = asr_batch or None
        # ★ 对齐器放哪个设备（"gpu" 默认 / "cpu" / "auto"）。
        #   见 asr_engine.py 顶部 ALIGN_DEVICE 的说明：实测对齐器留在 GPU
        #   才是快的那个 —— 搬去 CPU 慢的是对齐本身（28 倍），
        #   整条管线慢 2.9 倍。
        self.align_device = align_device or None
        # ★ 2026-12-13：Qwen3-ASR 支持 prompt（热词/上下文），实测 9.5s 中文
        #   里 3 个专名从全错到全对（CER 8.33%→0）。默认空 = 不改现有行为。
        #   长度压到 300 字以内：prompt 太长会喧宾夺主，反而诱导幻觉。
        self.asr_prompt = str(asr_prompt or "").strip()[:300]
        # ★ 识别语言：默认 Chinese，跟旧行为一致；换语言要同时换模型能力。
        self.lang = str(lang or "").strip() or "Chinese"
        self._engine = None
        self.last_stats = {}

    def available(self):
        try:
            import asr_engine  # noqa: F401
            return True
        except Exception:
            return False

    def reason(self):
        return "" if self.available() else "找不到 asr_engine（模型/运行时缺失）"

    def _engine_or_load(self):
        if self._engine is None:
            import asr_engine
            t0 = time.time()
            self._engine = asr_engine.Engine(log=self.log, asr_model=self.model,
                                              align_device=self.align_device,
                                              asr_batch=self.asr_batch)
            self._engine.load()
            self.log("模型就绪（%.1f 秒）" % (time.time() - t0))
        return self._engine

    def transcribe(self, media_path, chars=12, log=print, progress=None,
                   stage=None, need_words=False, batch_progress=None):
        # ★ 首次加载模型要 10~25 秒（含 CUDA 上下文初始化），这段时间以前
        #   界面完全没反应。先报一声，别让人以为卡死了。
        if self._engine is None and stage:
            try:
                stage("加载模型…")
            except Exception:
                pass
        eng = self._engine_or_load()
        t0 = time.time()
        blocks, stats = eng.run(media_path, lang=self.lang,
                                prompt=self.asr_prompt, max_chars=chars,
                                strip_all_punct=False, trim_punct=False,
                                min_dur=0.04, split_pause=False,
                                progress=progress, stage=stage,
                                need_words=need_words,
                                batch_progress=batch_progress)
        # ★ 诊断信息必须往外传：守护要靠 stats["failed"] 区分
        #   "这段没声音"和"所有片段都识别失败"。丢掉它，后一种情况
        #   会被永久记成"无语音"，那条素材就再也试不了了。
        self.last_stats = stats or {}
        log("识别完成：%d 条，%.1f 秒" % (len(blocks), time.time() - t0))
        if self.last_stats.get("failed"):
            log("⚠ %s 段识别失败，首个错误：%s"
                % (self.last_stats.get("failed"),
                   str(self.last_stats.get("first_error") or "")[:160]))
        return blocks

    def unload(self, log=print):
        """空闲卸载：把 Engine 连同模型引用一起丢掉，下次用时重新加载。

        实测 1.7B + 对齐器常驻约 5 GB 显存；不释放的话，用户跑完本地识别
        再去点官方转录，8 GB 卡就只剩几百 MB 余量了。
        """
        eng, self._engine = self._engine, None
        if eng is None:
            return 0
        try:
            freed = eng.unload()
        except Exception as e:
            log("卸载模型失败：%s: %s" % (type(e).__name__, e))
            return 0
        if freed:
            log("已卸载模型，释放约 %d MB 显存" % freed)
        else:
            log("已卸载模型")
        return freed


class NativeBackend(Backend):
    """占位：如果 Resolve 以后开放"指定 ASR 模型"，在这里接它的接口。

    现在 Resolve 的识别引擎是编译进程序里的，模型格式/运行时/分词器都和
    我们不同，也没有任何插件点可以换 —— 所以这里保持不可用。
    """

    name = "native-resolve"
    label = "Resolve 原生（待开放）"

    def __init__(self, model=None, log=print, align_device=None,
                 asr_batch=None, asr_prompt=None, lang=None):
        # 以前这个类没有 __init__，backends.get() 带着 model/log 两个参数
        # 构造它会直接 TypeError（参数对不上），守护只能靠"后端初始化失败"
        # 兜底回落到本地模型 —— 配置里明明写的是 native-resolve。
        # align_device 也要收下：backends.get() 会把配置里的同名项传进来，
        # 不接住就会 TypeError（跟上面那个老坑一模一样）。
        self.model = model or None
        self.log = log
        self.align_device = align_device or None
        self.asr_batch = asr_batch or None
        self.asr_prompt = str(asr_prompt or "").strip()[:300]
        self.lang = str(lang or "").strip() or "Chinese"
        self.last_stats = {}

    def available(self):
        return False

    def reason(self):
        return "Resolve 未开放模型替换接口（引擎内置，格式不兼容）"

    def transcribe(self, media_path, chars=12, log=print, progress=None,
                   batch_progress=None):
        raise RuntimeError(self.reason())


_REGISTRY = {c.name: c for c in (LocalQwenBackend, NativeBackend)}
DEFAULT = LocalQwenBackend.name


def get(name=None, **kw):
    cls = _REGISTRY.get((name or "").strip() or DEFAULT)
    if cls is None:
        raise ValueError("未知的识别后端：%r（可选：%s）"
                         % (name, ", ".join(_REGISTRY)))
    return cls(**kw)


def list_backends():
    """[(name, label, available, reason)]"""
    out = []
    for name, cls in _REGISTRY.items():
        try:
            be = cls()
            out.append((name, be.label, be.available(), be.reason()))
        except Exception as e:
            out.append((name, name, False, str(e)))
    return out
