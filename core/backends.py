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

    def available(self):
        """当前环境能不能用。"""
        return False

    def reason(self):
        """不能用的原因（给界面显示）。"""
        return ""

    def transcribe(self, media_path, chars=12, log=print, progress=None):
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

    def __init__(self, model=None, log=print):
        self.model = model or None
        self.log = log
        self._engine = None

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
            self._engine = asr_engine.Engine(log=self.log, asr_model=self.model)
            self._engine.load()
            self.log("模型就绪（%.1f 秒）" % (time.time() - t0))
        return self._engine

    def transcribe(self, media_path, chars=12, log=print, progress=None, stage=None):
        # ★ 首次加载模型要 10~25 秒（含 CUDA 上下文初始化），这段时间以前
        #   界面完全没反应。先报一声，别让人以为卡死了。
        if self._engine is None and stage:
            try:
                stage("加载模型…")
            except Exception:
                pass
        eng = self._engine_or_load()
        t0 = time.time()
        blocks, _stats = eng.run(media_path, lang="Chinese", max_chars=chars,
                                 strip_all_punct=False, trim_punct=False,
                                 min_dur=0.04, split_pause=False,
                                 progress=progress, stage=stage)
        log("识别完成：%d 条，%.1f 秒" % (len(blocks), time.time() - t0))
        return blocks

    def unload(self, log=print):
        """空闲卸载：把 Engine 连同模型引用一起丢掉，下次用时重新加载。

        实测 0.6B + 对齐器常驻约 3.6 GB 显存；不释放的话，用户跑完本地识别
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

    def available(self):
        return False

    def reason(self):
        return "Resolve 未开放模型替换接口（引擎内置，格式不兼容）"

    def transcribe(self, media_path, chars=12, log=print, progress=None):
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
