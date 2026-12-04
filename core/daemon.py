# -*- coding: utf-8 -*-
"""VoiceSwap 守护进程：自动把"还没有我们的转录"的素材替换成我们的识别结果。

它做的事（每 check_sec 秒一轮）：
    ① 看 Resolve 当前时间线上的视频片段，取它们背后的素材；
    ② 对每个素材比对"状态文件 + 当前转录指纹"：
         状态一致 → 说明还是我们上次写的，跳过；
         不一致 / 没有状态 → 需要（重新）识别；
    ③ 需要时：跑我们的 ASR → 写 SRT → SetTranscription → 保存工程 → 记状态。

为什么用指纹而不是只看"有没有转录"：
    你或 Resolve 都可能用自带模型重新转写一次；那时候转录不为空，但**不是我们的**。
    状态文件里存的是我们写入内容的指纹，对不上就重做。

安全边界：
    · 只用官方 API（SetTranscription / SaveProject），不碰工程数据库；
    · 识别在同一个进程里串行跑，跑的时候不处理别的素材；
    · 素材文件变了（mtime/size）自动视为需要重做；
    · 想停：关窗口，或在项目根目录建一个 STOP 文件（下一轮会自己退出）。
"""
import hashlib
import json
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import backends  # noqa: E402
import sinks  # noqa: E402
import resolve_io  # noqa: E402
import transcription as TR  # noqa: E402

STATE_DIR = os.path.join(ROOT, "state")
LOG_FILE = os.path.join(ROOT, "logs", "daemon.log")
STOP_FILE = os.path.join(ROOT, "STOP")
STATUS_LUA = os.path.join(STATE_DIR, "status.lua")
CHECK_FILE = os.path.join(ROOT, "CHECK_NOW")
HB_FILE = os.path.join(STATE_DIR, "hb.txt")
PID_FILE = os.path.join(STATE_DIR, "daemon.pid")
STRIP_FLAG = os.path.join(STATE_DIR, "strip.set")
DEFAULT_CFG = {"enabled": True, "check_sec": 10, "chars": 12, "model": "",
               "idle_unload_sec": 300,
               # ── 预写：零注入实现"错字不闪" ──────────────────────────────
               # 时间线上的素材也先写我们的转录，不等官方转录。实测：素材已有转录
               # 且工程没开说话人检测时，官方转录任务根本不会启动。
               "prewrite": True,
               # 识别期间先写一条占位转录，把"用户可能点官方转录"的窗口
               # 从识别耗时（分钟级）压到轮询间隔（秒级）。
               "placeholder": True,
               "placeholder_text": "（识别中…）",
               # 面板刷新：我们写完转录后 Resolve 不会自己重绘转录面板（只有官方转录
               # 完成时它才自动打开/刷新）。page = 用 OpenPage 往返一次触发同样的重绘；
               # timeline = 只重设当前时间线（旧做法，实测不够）；none = 不管。
               "refresh_mode": "page"}


class Stopped(Exception):
    """用户在识别过程中点了停止。"""


def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _lua_str(s):
    """转成 Lua 字符串字面量。换行/制表/控制字符必须转义，
    否则素材名里带换行时会把 status.lua 写成语法错误（界面显示"未启动"）。"""
    out = []
    for ch in str(s or ""):
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 32:
            out.append("\\%d" % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def write_status(**kw):
    """给 UI 读的状态文件：纯文本 key=value，一行一个。

    ★ 不用 Lua 表：UI 那边就不需要 dofile（避免"状态目录里被放一个文件
      就等于任意代码执行"的面），也不会因为素材名带换行把文件写坏。
    """
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        lines = []
        for k, v in kw.items():
            s = str(v)
            s = s.replace("\r", " ").replace("\n", " ").replace("\t", " ")
            lines.append("%s=%s" % (k, s))
        with open(STATUS_LUA + ".tmp", "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(STATUS_LUA + ".tmp", STATUS_LUA)   # 原子替换，UI 不会读到半截
    except OSError:
        pass


_last_pub = [0.0]
_Q = {"total": 0, "idx": 0}      # 当前队列：总数 / 第几个（给状态文件用）
_LOG_PROJECT = [""]              # 当前日志对应的工程（换工程就清空日志）
_JOB = {"status": "", "last": ""}   # 官方任务状态（Project 级 API）
_JOB_SEQ = [0]                      # 官方任务"完成"的次数；变了就说明有人转过

# Project.GetTranscribeAudioStatus() 返回 {'JobStatus': '...'}。
# 文档没列取值，实测见过 Inactive / Cancelled；下面按"非终态即运行中"处理。
_JOB_TERMINAL = {"", "inactive", "completed", "complete", "cancelled",
                 "canceled", "failed", "error", "done", "idle", "none"}


def _native_job(proj, api="GetTranscribeAudioStatus"):
    """(状态字符串, 是否正在跑)。API 不存在/异常时当"没在跑"。"""
    try:
        fn = getattr(proj, api, None)
        if fn is None:
            return "", False
        st = str((fn() or {}).get("JobStatus") or "")
    except Exception:
        return "", False
    return st, st.strip().lower() not in _JOB_TERMINAL


_SD_SEEN = {"key": None}


def _guard_speaker_detection(proj):
    """把工程的「说话人检测」关掉（这个模式不需要，且会破坏预写）。

    实测（Resolve Studio 21.2.1）：
      · 素材已有我们的转录 + 说话人检测关 → 官方 TranscribeAudio 任务根本不启动，
        40 秒后我们的文本原样保留；
      · 说话人检测开 → 官方任务照跑，2 秒后用官方文本覆盖我们的。
    """
    try:
        cur = str(proj.GetSetting("speakerDetection") or "").strip()
    except Exception:
        return
    if cur in ("", "0", "false", "False", "off", "no"):
        _SD_SEEN["key"] = None
        return
    key = (proj.GetName() or "", cur)
    if _SD_SEEN["key"] == key:
        return                     # 同一件事只记一次，别刷屏
    _SD_SEEN["key"] = key
    try:
        ok = proj.SetSetting("speakerDetection", "0")
    except Exception as e:
        log("关闭说话人检测失败：%s: %s" % (type(e).__name__, e))
        return
    log("工程的说话人检测开着（%s）→ 已自动关闭（%s）："
        "开着时官方转录会覆盖我们的预写" % (cur, "成功" if ok else "返回 False"))


def _clip_start_frame(media, fps):
    try:
        tc = str(media.GetClipProperty("Start TC") or "").strip()
    except Exception:
        tc = ""
    f = TR.tc_to_frame(tc, fps) if tc else None
    return f if f is not None else 0


def _clip_frames(media):
    try:
        v = str(media.GetClipProperty("Frames") or "").strip()
    except Exception:
        return 0
    return int(v) if v.isdigit() else 0


def _placeholder_doc(media, fps, text, base_mode="start_tc"):
    """一条占位转录：1 段 1 词，跨 1 秒。

    base_mode 是时间码基准：官方文档说词时间是素材源时间码、从片段 Start TC 起算，
    而现有 build_doc 是从 0 起算；Start TC 为 00:00:00:00 时两者一致。
    非零起点时先按 Start TC 写，被拒再按 0 写。
    """
    base = _clip_start_frame(media, fps) if base_mode == "start_tc" else 0
    span = max(1, min(_clip_frames(media) or 1, int(round(fps))))
    s, e = TR.fmt_tc(base, fps), TR.fmt_tc(base + span, fps)
    return {"language": "zh-CN", "segments": [
        {"start": s, "end": e, "text": text,
         "words": [{"start": s, "end": e, "text": text}]}]}


def _write_placeholder(media, fps, cfg):
    text = str(cfg.get("placeholder_text") or "（识别中…）")
    for mode in ("start_tc", "zero"):
        try:
            ok = bool(media.SetTranscription(_placeholder_doc(media, fps, text, mode)))
        except Exception as e:
            log("  写占位转录失败：%s: %s" % (type(e).__name__, e))
            return False
        if ok:
            log("  已写占位转录「%s」：识别期间官方转录不会启动" % text)
            return True
    log("  占位转录被拒（SetTranscription 返回 False）：识别期间官方转录仍可能启动")
    return False


def _clear_placeholder(media):
    try:
        media.ClearTranscription()
        log("  已清掉占位转录")
        return True
    except Exception as e:
        log("  清占位转录失败：%s: %s" % (type(e).__name__, e))
        return False


def _force_refresh(rs, cfg):
    """让 Resolve 的转录面板重绘。

    官方转录完成时 Resolve 会自动打开/刷新转录面板；我们用 SetTranscription
    写进去之后面板**不会**自己重绘 —— 实测必须切一次页面再切回来才显示新文字。
    OpenPage 就是官方切页面的接口，所以用一次往返来触发同样的重绘。
    """
    mode = str(cfg.get("refresh_mode") or "page").strip().lower()
    if mode == "none":
        return "none"
    p = None
    try:
        p = rs.GetProjectManager().GetCurrentProject()
    except Exception:
        p = None
    if mode != "page" or p is None:
        try:
            t = p.GetCurrentTimeline() if p is not None else None
            if t is not None:
                p.SetCurrentTimeline(t)
                return "timeline"
        except Exception as e:
            log("  刷新面板失败（不影响写入）：%s" % e)
        return "none"
    try:
        cur = str(rs.GetCurrentPage() or "").strip().lower()
    except Exception:
        cur = ""
    if not cur:
        try:
            t = p.GetCurrentTimeline()
            if t is not None:
                p.SetCurrentTimeline(t)
                return "timeline"
        except Exception as e:
            log("  刷新面板失败（不影响写入）：%s" % e)
        return "none"
    other = "edit" if cur == "media" else "media"
    try:
        rs.OpenPage(other)
        time.sleep(0.4)
        rs.OpenPage(cur)
    except Exception as e:
        log("  刷新面板失败（不影响写入）：%s" % e)
        return "none"
    return "page:%s→%s→%s" % (cur, other, cur)


# ── 识别结果缓存：官方任务期间只识别不写，任务结束后直接写 ──────────────
_DOC_CACHE = {}
_DOC_CACHE_MAX = 8


def _cache_key(media, mpath, cfg):
    try:
        st = os.stat(mpath)
        mtime, size = int(st.st_mtime), st.st_size
    except OSError:
        mtime, size = 0, 0
    try:
        uid = media.GetUniqueId() or mpath
    except Exception:
        uid = mpath
    return "%s|%d|%d|%s" % (uid, mtime, size, _cfg_sig(cfg))


def _cache_get(key):
    hit = _DOC_CACHE.get(key)
    if not hit:
        return None
    if time.time() - hit["t"] > 3600:
        _DOC_CACHE.pop(key, None)
        return None
    return hit


def _cache_put(key, doc, blocks):
    _DOC_CACHE[key] = {"doc": doc, "blocks": blocks, "t": time.time()}
    while len(_DOC_CACHE) > _DOC_CACHE_MAX:
        oldest = min(_DOC_CACHE, key=lambda k: _DOC_CACHE[k]["t"])
        _DOC_CACHE.pop(oldest, None)


def _rotate_log(project_name):
    """新工程/新会话：日志从 0 开始，只留这次的。"""
    try:
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write("%s === 工程：%s ===\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), project_name or "（未命名）"))
    except OSError:
        pass


def _pub(cfg, **kw):
    """写状态 + 心跳。识别这种长任务期间也要调，否则 UI 会以为守护挂了。"""
    kw.setdefault("t", int(time.time()))
    kw.setdefault("running", 1)
    kw.setdefault("check_sec", int(cfg.get("check_sec") or 10))
    kw.setdefault("chars", int(cfg.get("chars") or 12))
    kw.setdefault("backend", str(cfg.get("backend") or "local-qwen3"))
    kw.setdefault("sink", str(cfg.get("sink") or "api"))
    kw.setdefault("timeline", "")
    kw.setdefault("media", "")
    kw.setdefault("state", "")
    kw.setdefault("pct", 0)
    kw.setdefault("watch", 0)
    kw.setdefault("queue", _Q["total"])
    kw.setdefault("strip_punct", 1 if cfg.get("strip_punct") else 0)
    kw.setdefault("mode_folder", 1 if cfg.get("mode_folder", True) else 0)
    kw.setdefault("mode_native", 1 if cfg.get("mode_native") else 0)
    kw.setdefault("qi", _Q["idx"])
    kw.setdefault("watch_name", str(cfg.get("watch_folder") or ""))
    kw.setdefault("prewrite", 1 if cfg.get("prewrite", True) else 0)
    kw.setdefault("placeholder", 1 if cfg.get("placeholder", True) else 0)
    kw.setdefault("refresh_mode", str(cfg.get("refresh_mode") or "page"))
    kw.setdefault("clip_color", str(cfg.get("clip_color") or ""))
    write_status(**kw)
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(HB_FILE, "w", encoding="utf-8") as f:
            f.write("%d" % int(time.time()))
    except OSError:
        pass


MODE_FOLDER_FLAG = os.path.join(STATE_DIR, "mode_folder.set")
MODE_NATIVE_FLAG = os.path.join(STATE_DIR, "mode_native.set")
PREWRITE_FLAG = os.path.join(STATE_DIR, "prewrite.set")
PLACEHOLDER_FLAG = os.path.join(STATE_DIR, "placeholder.set")
REFRESH_FLAG = os.path.join(STATE_DIR, "refresh_mode.set")
WATCH_FOLDER_FLAG = os.path.join(STATE_DIR, "watch_folder.set")
CLIP_COLOR_FLAG = os.path.join(STATE_DIR, "clip_color.set")

# 等待循环要盯的全部信号文件：出现任何一个就立刻醒
# （否则用户点了开关要等一整轮 check_sec 才看到变化）
_SIGNALS = (CHECK_FILE, STOP_FILE, STRIP_FLAG, MODE_FOLDER_FLAG, MODE_NATIVE_FLAG,
            PREWRITE_FLAG, PLACEHOLDER_FLAG, REFRESH_FLAG, WATCH_FOLDER_FLAG,
            CLIP_COLOR_FLAG)

# 取值类设置只认白名单里的值（ClipColor 取值见 DaVinciResolveScript.pyi）
_REFRESH_MODES = ("page", "timeline", "none")
_CLIP_COLORS = ("", "Orange", "Apricot", "Yellow", "Lime", "Olive", "Green",
                "Teal", "Navy", "Blue", "Purple", "Violet", "Pink",
                "Tan", "Beige", "Brown", "Chocolate")

# 布尔类：(标记文件, 配置键, 面板上的名字, 配置里没这个键时的默认值)
_UI_FLAGS = ((STRIP_FLAG, "strip_punct", "去除标点", False),
             (MODE_FOLDER_FLAG, "mode_folder", "模式一 · 文件夹转录", True),
             (MODE_NATIVE_FLAG, "mode_native", "模式二 · 时间线转录", False),
             (PREWRITE_FLAG, "prewrite", "预写优先", True),
             (PLACEHOLDER_FLAG, "placeholder", "识别中占位", True))
# 取值类：(标记文件, 配置键, 面板上的名字, 允许的取值；None = 任意字符串)
_UI_VALUES = ((WATCH_FOLDER_FLAG, "watch_folder", "监视文件夹", None),
              (CLIP_COLOR_FLAG, "clip_color", "素材上色", _CLIP_COLORS),
              (REFRESH_FLAG, "refresh_mode", "写完刷新", _REFRESH_MODES))


def _read_flag(flag):
    """读一个面板标记文件并删掉它；返回内容（去首尾空白），没有/读失败返回 None。"""
    try:
        if not os.path.exists(flag):
            return None
        with open(flag, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        os.remove(flag)
        return raw
    except OSError:
        return None


def _apply_ui_toggle(cfg):
    """面板改的设置：读 state\\*.set 标记文件 → 改 cfg → 写回 config.json。

    布尔类：内容不是 "0"/""/"false" 就当开。
    取值类：原样采用，但只认白名单里的值（监视文件夹名另禁路径分隔符）；
            认不出的值保持原样并记一行日志 —— 面板上一个手滑不至于把配置写坏。
    """
    changed = []
    for flag, key, label, default in _UI_FLAGS:
        raw = _read_flag(flag)
        if raw is None:
            continue
        want = raw not in ("0", "", "false", "False")
        if bool(cfg.get(key, default)) != want:
            cfg[key] = want
            changed.append("%s = %s" % (label, "开" if want else "关"))
    for flag, key, label, allowed in _UI_VALUES:
        raw = _read_flag(flag)
        if raw is None:
            continue
        val = raw
        if allowed is not None and val not in allowed:
            log("%s：忽略认不出的取值 %r（保持 %r）" % (label, val, cfg.get(key)))
            continue
        if key == "watch_folder" and (
                not val or len(val) > 64
                or any(c in val for c in '\\/:*?"<>|')):
            log("监视文件夹：忽略不合法的名字 %r（保持 %r）" % (val, cfg.get(key)))
            continue
        if str(cfg.get(key) or "") != val:
            cfg[key] = val
            changed.append("%s = %s" % (label, val or "（无）"))
    if not changed:
        return cfg
    try:
        with open(os.path.join(ROOT, "config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
        log("设置变更：" + "；".join(changed))
    except OSError as e:
        log("写配置失败：%s" % e)
    return cfg


def load_cfg():
    p = os.path.join(ROOT, "config.json")
    cfg = dict(DEFAULT_CFG)
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        if isinstance(d, dict):
            cfg.update(d)
    except (OSError, ValueError):
        pass
    return cfg


def _fp(tr):
    """转录内容指纹：所有 word 文本拼起来取 sha1，再带段数。"""
    segs = (tr or {}).get("segments") or []
    text = "".join(w.get("text", "") for s in segs for w in (s.get("words") or []))
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16], len(segs)


def _same_text(doc_a, doc_b):
    """判断两份转录是不是同一段文字。

    Resolve 读回时会重新分段、插入 "(...)"，所以不能比指纹/段数；
    去标点后取前 24 字互相包含即可（足够区分"被官方覆盖"这种情况）。
    """
    def txt(d):
        try:
            segs = (d or {}).get("segments") or []
            return TR.strip_punctuation(
                "".join(w.get("text", "") for s in segs
                        for w in (s.get("words") or [])))
        except Exception:
            return ""
    a, b = txt(doc_a), txt(doc_b)
    if not a or not b:
        return False
    return a[:24] in b or b[:24] in a


def _state_path(media_path):
    h = hashlib.sha1(os.path.abspath(media_path).encode("utf-8", "replace")).hexdigest()[:16]
    return os.path.join(STATE_DIR, h + ".json")


def _load_state(media_path):
    try:
        with open(_state_path(media_path), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _cfg_sig(cfg):
    """识别风格指纹：改了字符数/去标点/换引擎，已经转好的也要重做。"""
    return "c%s-p%d-l" % (int(cfg.get("chars") or 12),
                          1 if cfg.get("strip_punct") else 0)


def _save_state(media_path, fp, segs, sig="", job_seq=None):
    try:
        st = os.stat(media_path)
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(_state_path(media_path), "w", encoding="utf-8") as f:
            json.dump({"path": os.path.abspath(media_path),
                       "mtime": int(st.st_mtime), "size": st.st_size,
                       "fp": fp, "segments": segs, "sig": sig,
                       "job_seq": (_JOB_SEQ[0] if job_seq is None else job_seq),
                       "t": int(time.time())}, f, ensure_ascii=False)
    except OSError as e:
        log("写状态失败：%s" % e)


def _needs_work(media, mpath, sig="", job_seq=None, fresh_secs=20.0):
    """(需要做吗, 原因)。

    ★ 快速通道：文件没变 + 没有新任务 + 最近刚查过（fresh_secs 内）
      就**不读整份转录**——长素材一次 GetTranscription 要序列化几千个词，
      每 3 秒读一遍是最大的开销。
    """
    try:
        st = os.stat(mpath)
    except OSError:
        return False, "文件不存在"
    stt = _load_state(mpath)
    same_file = bool(stt) and stt.get("mtime") == int(st.st_mtime) \
        and stt.get("size") == st.st_size
    if same_file:
        if stt.get("sig") != sig:
            return True, "设置改了（重新生成字幕风格）"
        if stt.get("fp") == "EMPTY":
            return False, "无语音（已跳过）"
        fresh = (time.time() - float(stt.get("t") or 0)) < fresh_secs
        no_new_job = (job_seq is None or stt.get("job_seq") == job_seq)
        if fresh and no_new_job:
            return False, "已就绪"
    cur = media.GetTranscription() or {}
    fp, segs = _fp(cur)
    if segs == 0:
        return True, "还没有转录"
    if same_file and stt.get("fp") == fp:
        return False, "已替换"
    return True, "转录不是我们的（或素材变了）"


class Worker:
    """识别后端 + 写入通道都从配置里取，换实现只改 config.json。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.backend = backends.get(cfg.get("backend"),
                                    model=(cfg.get("model") or None), log=log)
        self.sink = sinks.get(cfg.get("sink"))
        log("后端：%s（可用=%s）" % (self.backend.name, self.backend.available()))
        if not self.backend.available():
            log("后端不可用：%s" % self.backend.reason())

    def transcribe(self, path, on_progress=None):
        return self.backend.transcribe(path,
                                       chars=int(self.cfg.get("chars") or 12),
                                       log=log, progress=on_progress)

    def apply(self, mp, tl, doc, fps, media, backup_key):
        return self.sink.apply(mp, tl, doc, fps, media=media,
                               backup_key=backup_key, log=log)

    def unload(self):
        """空闲卸载后端模型（释放显存）。后端不支持时返回 0。"""
        try:
            return self.backend.unload(log=log)
        except Exception as e:
            log("卸载后端失败：%s: %s" % (type(e).__name__, e))
            return 0


# ── 空闲卸载：模型常驻约 3.6 GB 显存，空闲一段时间就还给 Resolve ─────
#   实测 8 GB 卡上，本地识别跑完后总占用 7.6 GB；此时用户再点官方转录，
#   官方还要 +0.3 GB，直接顶到上限。所以必须有这一步。
_IDLE = {"last": time.time(), "done": False}


def _touch_work():
    """有活干了：重置空闲计时，并允许下一次卸载。"""
    _IDLE["last"] = time.time()
    _IDLE["done"] = False


def _idle_unload(worker, cfg):
    sec = int(cfg.get("idle_unload_sec") or 0)
    if sec <= 0 or _IDLE["done"]:
        return
    idle = time.time() - _IDLE["last"]
    if idle < sec:
        return
    freed = worker.unload()
    _IDLE["done"] = True
    log("空闲 %d 秒，卸载模型（释放约 %d MB 显存）" % (int(idle), freed))


def _source_time_cues(blocks, fps):
    return [(int(round(s * fps)), int(round(e * fps)), t) for s, e, t in blocks]


def _official_transcribe(proj, media, mpath, cfg, tl_name, base):
    """用官方引擎：清空旧转录 → TranscribeAudio → 等任务结束。

    实测：素材已有转录时，官方任务会被立刻 Cancelled；所以必须先清空。
    失败时把原转录写回去（不丢数据）。
    """
    old = media.GetTranscription() or {}
    old_fp, old_n = _fp(old)
    _pub(cfg, state="官方转写中…", timeline=tl_name, media=base, pct=2)
    try:
        if old_n:
            media.ClearTranscription()
        started = media.TranscribeAudio()
    except Exception as e:
        log("  调用官方转写失败：%s: %s" % (type(e).__name__, e))
        if old_n:
            try:
                media.SetTranscription(old)
            except Exception:
                pass
        return False
    if not started:
        log("  官方转写没能启动（返回 False）")
        if old_n:
            try:
                media.SetTranscription(old)
            except Exception:
                pass
        return False

    log("  已调用官方转写，等待任务结束…")
    t0 = time.time()
    last, pct_last = "", -1
    while time.time() - t0 < 1800:
        if os.path.exists(STOP_FILE):
            log("  用户停止（官方任务可能仍在后台跑）")
            return "stopped"
        info = {}
        try:
            info = proj.GetTranscribeAudioStatus() or {}
        except Exception:
            info = {}
        st = str(info.get("JobStatus") or "")
        pct = int(info.get("CompletionPercentage") or 0)
        if st != last:
            log("  官方任务状态：%s" % (st or "?"))
            last = st
        if pct != pct_last:
            pct_last = pct
            _pub(cfg, state="官方转写中 %d%%" % pct, timeline=tl_name,
                 media=base, pct=max(2, min(99, pct)))
        low = st.strip().lower()
        tr = media.GetTranscription() or {}
        nseg = len(tr.get("segments") or [])
        if low in ("complete", "completed") and nseg > 0:
            break
        if low in ("failed", "error", "cancelled", "canceled", "inactive"):
            time.sleep(1.0)
            tr = media.GetTranscription() or {}
            nseg = len(tr.get("segments") or [])
            if nseg == 0:
                break
        time.sleep(1.0)

    tr = media.GetTranscription() or {}
    fp, n = _fp(tr)
    if n == 0:
        # 失败：原转录写回去，别把人家的东西弄丢
        if old_n:
            try:
                media.SetTranscription(old)
                log("  官方未产出转录，已恢复原转录（%d 段）" % old_n)
            except Exception as e:
                log("  恢复原转录失败：%s" % e)
        _pub(cfg, state="官方未产出转录", timeline=tl_name, media=base, pct=0)
        _save_state(mpath, old_fp if old_n else "EMPTY", old_n, _cfg_sig(cfg))
        return "empty"
    _save_state(mpath, fp, n, _cfg_sig(cfg))
    log("  官方转写完成：%d 段（指纹 %s）" % (n, fp))
    _pub(cfg, state="官方已转写", timeline=tl_name, media=base, pct=0)
    return True



def do_one(rs, worker, media, mpath, fps, cfg, tl_name="", tl_obj=None,
           why="", job_running=False):
    base = os.path.basename(mpath)
    _touch_work()          # 有活干：重置空闲计时，别在识别中途卸载模型
    # ★ 开始就先报状态：否则识别跑 3 分钟，界面一直停在上一轮的旧状态
    _pub(cfg, state="识别中…", timeline=tl_name, media=base, pct=1)

    proj = rs.GetProjectManager().GetCurrentProject()
    key = _cache_key(media, mpath, cfg)
    hit = _cache_get(key)

    # ★ 占位：素材还没有任何转录时，先写一条占位。
    #   实测：素材只要有转录且工程没开说话人检测，官方转录任务就不会启动，
    #   于是识别这几分钟里用户点官方「转录」也不会产生官方错字。
    ph = False
    if (not job_running and hit is None and cfg.get("placeholder", True)
            and why.startswith("还没有转录")):
        ph = _write_placeholder(media, fps, cfg)

    def on_prog(cur, tot):
        # ★ 识别中途也能停：进度回调里查 STOP，命中就抛出去中止
        if os.path.exists(STOP_FILE):
            raise Stopped()
        now = time.time()
        if now - _last_pub[0] < 2.0 and cur < tot:
            return
        _last_pub[0] = now
        # ★ 识别途中也响应 UI 的模式/去标点切换（不用等整轮跑完）
        _apply_ui_toggle(cfg)
        pct = int(cur * 100 / max(1, tot))
        if pct < 1:
            pct = 1
        if pct > 99:
            pct = 99
        _pub(cfg, state="识别中 %d%%" % pct,
             timeline=tl_name, media=base, pct=pct)

    # ★ 心跳线程：模型加载和 VAD 阶段没有任何进度回调，主循环的 _pub 也就停了。
    #   UI 用「心跳超过 check_sec×3 秒」判断守护挂了，于是识别中「启动」键
    #   反而会被点亮（实测踩到）。这里每 2 秒补一次心跳，和进度回调互不冲突。
    import threading
    hb_stop = threading.Event()

    def _hb_loop():
        while not hb_stop.wait(2.0):
            try:
                _pub(cfg, state="识别中…", timeline=tl_name, media=base, pct=1)
            except Exception:
                pass

    if hit is not None:
        doc, blocks = hit["doc"], hit["blocks"]
        log("  命中识别缓存，直接写入（省掉一次识别）")
    else:
        hb = threading.Thread(target=_hb_loop, daemon=True)
        hb.start()
        try:
            blocks = worker.transcribe(mpath, on_progress=on_prog)
        except Stopped:
            log("用户停止：中止当前识别")
            if ph:
                _clear_placeholder(media)
            _pub(cfg, state="已停止", timeline=tl_name, media=base, pct=0, running=0)
            return "stopped"
        except Exception:
            if ph:
                _clear_placeholder(media)      # 别把「识别中…」留在面板里
            raise
        finally:
            hb_stop.set()
        if not blocks:
            log("  没有识别到字幕，记为无语音（不再重试）")
            if ph:
                _clear_placeholder(media)
            _save_state(mpath, "EMPTY", 0, _cfg_sig(cfg))
            _pub(cfg, state="无语音", timeline=tl_name, media=base, pct=0)
            return "empty"
        doc = TR.build_doc(_source_time_cues(blocks, fps), fps,
                           strip_punct=bool(cfg.get("strip_punct")))
        _cache_put(key, doc, blocks)

    # ★ 官方任务在跑：变更类调用会被拒，先缓存，等它结束再写
    if job_running or _native_job(proj)[1]:
        log("  官方任务在跑：结果已缓存，等它结束再写入")
        _pub(cfg, state="已预识别，等官方任务结束", timeline=tl_name,
             media=base, pct=100)
        return "deferred"

    mp = proj.GetMediaPool()
    tl = tl_obj      # 监视文件夹里的素材可能不在时间线上（tl=None 时只写素材级）
    bak = os.path.join(STATE_DIR, os.path.basename(mpath))
    _pub(cfg, state="写入中…", timeline=tl_name, media=base, pct=100)
    res = worker.apply(mp, tl, doc, fps, media=media, backup_key=bak)
    if not res.get("ok"):
        if _native_job(proj)[1]:
            log("  写入被官方任务挡住：结果已缓存，等它结束再写")
            _pub(cfg, state="已预识别，等官方任务结束", timeline=tl_name,
                 media=base, pct=100)
            return "deferred"
        log("  写入失败：%s" % res.get("err"))
        if ph:
            _clear_placeholder(media)
        return False
    fp, segs = _fp(media.GetTranscription() or {})
    # ★ 官方「转写」可能刚好在我们写入之后才落盘，把我们的覆盖掉。
    #   但 Resolve 一定会重新分段（364 段→39 段）、加 "(...)" 空隙标记，
    #   所以不能拿"指纹相同"判断，只能比对**文字内容**（去掉标点后前 24 字）。
    time.sleep(1.5)
    cur2 = media.GetTranscription() or {}
    if not _same_text(doc, cur2):
        log("  写入被覆盖，重写一次")
        res = worker.apply(mp, tl, doc, fps, media=media, backup_key=bak)
        time.sleep(1.0)
        cur2 = media.GetTranscription() or {}
    fp2, segs2 = _fp(cur2)
    _save_state(mpath, fp2, segs2, _cfg_sig(cfg))
    log("  写入成功：%d 段 / %d 词（指纹 %s）" % (res["segments"], res["words"], fp2))
    # 可选：SRT 跟原视频放一起（去标点，交付用）；失败不影响转录
    if cfg.get("srt_export", True):
        try:
            import asr_engine as _E
            srt_path = os.path.splitext(mpath)[0] + ".srt"
            _E.write_srt([(s, e, TR.strip_punctuation(t)) for s, e, t in blocks],
                         srt_path)
            log("  SRT：%s" % srt_path)
        except Exception as e:
            # 原视频目录不可写（只读盘/网络盘）→ 退回项目 output 目录
            try:
                import asr_engine as _E
                srt_path = os.path.join(ROOT, "output",
                                        os.path.splitext(os.path.basename(mpath))[0] + ".srt")
                os.makedirs(os.path.dirname(srt_path), exist_ok=True)
                _E.write_srt([(s, e, TR.strip_punctuation(t)) for s, e, t in blocks],
                             srt_path)
                log("  SRT（原目录不可写，改放这里）：%s" % srt_path)
            except Exception as e2:
                log("  写 SRT 失败（不影响转录）：%s / %s" % (e, e2))
    # ★ 面板重绘统一放到本轮全部写完之后做一次（见 run_once 末尾），
    #   免得一轮写多个素材时页面来回跳。
    return True


def _media_fps(mi, fallback=25.0):
    """素材自身的帧率（媒体池里的素材不在时间线上时用它）。"""
    for key in ("FPS", "Video Frame Rate", "Frame Rate"):
        try:
            v = mi.GetClipProperty(key)
        except Exception:
            v = None
        try:
            f = float(str(v).strip())
            if 1 < f < 240:
                return f
        except (TypeError, ValueError):
            pass
    return fallback


def _folder_uids(mp, watch):
    """当前文件夹里的素材 uid 集合（用于"移出了就别再转"的复查）。"""
    uids = set()
    try:
        folder = resolve_io.ensure_folder(mp, watch)
        for mi, _p in resolve_io.folder_clips(folder):
            try:
                uids.add(mi.GetUniqueId() or mi.GetName())
            except Exception:
                pass
    except Exception:
        pass
    return uids


def run_once(rs, worker, cfg, adopt=False):
    """只处理媒体池「监视文件夹」；时间线上的素材一概不动。

    规则：
      · 放进文件夹 = 允许转录；移出文件夹且还没转录 = 不再转录
      · 文件夹不存在会自动创建并保存（保证每个新工程都有）
    """
    pm = rs.GetProjectManager()
    proj = pm.GetCurrentProject()
    if not proj:
        return 0, 0, {"state": "没有打开的工程"}
    mp = proj.GetMediaPool()
    tl = proj.GetCurrentTimeline()          # 原生模式要看当前时间线
    # 换工程就把日志清空重来（只留本次的）
    pname = proj.GetName() or ""
    if pname != _LOG_PROJECT[0]:
        _LOG_PROJECT[0] = pname
        _rotate_log(pname)
    mode_folder = bool(cfg.get("mode_folder", True))
    mode_native = bool(cfg.get("mode_native"))
    if not mode_folder and not mode_native:
        return 0, 0, {"state": "两个模式都关着",
                      "mode_folder": 0, "mode_native": 0}

    # ★ 官方任务状态：以前"官方在跑就整轮让路"，现在只让"写"——
    #   官方任务期间变更类调用会被拒，但识别可以并行跑完并缓存，
    #   官方一结束就能立刻写入（总耗时从「官方 + 我们」变成 max）。
    jstat, jrun = _native_job(proj)
    _JOB["status"] = jstat
    if jstat.strip().lower() in ("complete", "completed") \
            and _JOB.get("last", "").lower() not in ("complete", "completed"):
        _JOB_SEQ[0] += 1          # 有人刚转完 → 下一轮要重新比对
    _JOB["last"] = jstat
    if jrun and _JOB.get("last_yield") != jstat:
        _JOB["last_yield"] = jstat
        log("官方正在转写（%s）：本轮只识别不写入，结果缓存到它结束" % jstat)
    if not jrun and _JOB.get("last_yield"):
        _JOB["last_yield"] = ""

    # ★ 说话人检测必须关着，否则官方转录会照跑并覆盖我们的预写（实测 2 秒覆盖）
    _guard_speaker_detection(proj)

    watch = (cfg.get("watch_folder") or "").strip()
    _Q["total"], _Q["idx"] = 0, 0
    if mode_folder and not watch:
        return 0, 0, {"state": "文件夹模式开着，但 watch_folder 为空",
                      "mode_folder": 1, "mode_native": 1 if mode_native else 0}

    # ① 确保文件夹存在并落盘（官方任务期间不能建文件夹，也不能存工程）
    folder = None
    if mode_folder:
        try:
            existed = resolve_io.find_subfolder(mp.GetRootFolder(), watch) is not None
        except Exception:
            existed = True
        if jrun and not existed:
            return 0, 0, {"state": "等待官方转写…", "watch_name": watch,
                          "job": jstat, "waiting": 1,
                          "mode_folder": 1, "mode_native": 1 if mode_native else 0}
        folder = resolve_io.ensure_folder(mp, watch)
        if folder is not None and not existed:
            try:
                pm.SaveProject()
                log("已创建监视文件夹：%s" % watch)
            except Exception as e:
                log("创建监视文件夹后保存失败：%s" % e)
            # 建完把媒体池视图切回根目录，别把用户留在新建的文件夹里
            try:
                mp.SetCurrentFolder(mp.GetRootFolder())
            except Exception:
                pass
        if folder is None:
            return 0, 0, {"state": "创建监视文件夹失败", "watch_name": watch}

    items = resolve_io.folder_clips(folder) if mode_folder else []
    watch_n = len(items)

    seen, todo = set(), []
    last_media, last_state = "", ""

    def consider(mi, path, tl_obj, fps_use, empty_ok, source=""):
        """判定一条素材要不要做。empty_ok=False 时，没有转录的先留着等官方。"""
        nonlocal last_media, last_state
        try:
            uid = mi.GetUniqueId() or mi.GetName()
        except Exception:
            uid = path
        if uid in seen:
            return
        seen.add(uid)
        if not path or not os.path.exists(path):
            return
        # 可选上色（只对文件夹里的素材）
        if source == "folder":
            want = (cfg.get("clip_color") or "").strip()
            if want:
                try:
                    if (mi.GetClipColor() or "") != want:
                        mi.SetClipColor(want)
                except Exception:
                    pass
            else:
                try:
                    if (mi.GetClipColor() or "") == "Teal":
                        mi.ClearClipColor()
                except Exception:
                    pass
        try:
            need, why = _needs_work(mi, path, _cfg_sig(cfg), job_seq=_JOB_SEQ[0])
        except Exception as e:
            # 官方任务期间读接口也可能被拒；这轮先不判定，下轮再说
            log("素材 %s → 判定失败（%s: %s），本轮跳过"
                % (os.path.basename(path), type(e).__name__, e))
            return
        if adopt and not need:
            fpa, sega = _fp(mi.GetTranscription() or {})
            _save_state(path, fpa, sega, _cfg_sig(cfg))
            log("素材 %s → 接管（记为我们的）" % os.path.basename(path))
            return
        if adopt and need:
            cur = mi.GetTranscription() or {}
            if (cur.get("segments") or []):
                fpa, sega = _fp(cur)
                _save_state(path, fpa, sega, _cfg_sig(cfg))
                log("素材 %s → 接管现有转录" % os.path.basename(path))
                return
        if not empty_ok and why.startswith("还没有转录"):
            log("素材 %s → 还没官方转录，等它跑完（prewrite=false）"
                % os.path.basename(path))
            last_media, last_state = os.path.basename(path), "等官方转写"
            return
        log("素材 %s → %s" % (os.path.basename(path), why))
        last_media, last_state = os.path.basename(path), why
        if need:
            todo.append((len(todo), mi, path, fps_use, tl_obj, why))

    # ① 文件夹模式：放进去就转（空转录也转）
    if mode_folder:
        for mi, path in items:
            consider(mi, path, None, _media_fps(mi), True, "folder")

    # ② 时间线模式：prewrite=true 时先写我们的（不等官方），官方转录因此被挡住；
    #    prewrite=false 时退回老行为（等官方转完再覆盖，会闪错字）。
    if mode_native and tl is not None:
        clips_native = TR.timeline_clips(tl) or TR.timeline_clips(tl, kinds=("audio",))
        prewrite = bool(cfg.get("prewrite", True))
        for c in clips_native:
            try:
                mi = c["item"].GetMediaPoolItem()
                path = mi.GetClipProperty("File Path") or "" if mi else ""
            except Exception:
                continue
            if mi is None:
                continue
            consider(mi, path, tl, resolve_io.timeline_fps(tl), prewrite, "timeline")

    if not todo:
        if mode_folder and watch_n == 0 and last_state == "":
            st = "等待放入素材"
        else:
            st = last_state or "没有需要处理的素材"
        return len(seen), 0, {"timeline": (tl.GetName() if tl is not None else ""), "media": last_media,
                              "state": st, "watch": watch_n,
                              "watch_name": watch, "queue": 0, "qi": 0,
                              "mode_folder": 1 if mode_folder else 0,
                              "mode_native": 1 if mode_native else 0}

    folder_ids = set()
    for mi0, _p0 in items:
        try:
            folder_ids.add(mi0.GetUniqueId() or mi0.GetName())
        except Exception:
            pass
    done = 0
    need_refresh = False
    total = len(todo)
    for qi, (seq, mi, path, fps_use, tl_obj, why) in enumerate(todo, 1):
        if os.path.exists(STOP_FILE):
            log("发现 STOP 文件，停止")
            break
        try:
            uid = mi.GetUniqueId() or mi.GetName()
        except Exception:
            uid = path
        # 文件夹来源：移出了就不转（成员表在进入循环前扫一次，不再每条重扫）
        if tl_obj is None and uid not in folder_ids:
            log("已移出文件夹，跳过：%s" % os.path.basename(path))
            continue
        tname = tl_obj.GetName() if tl_obj is not None else watch
        log("开始处理（%d/%d）：%s" % (qi, total, os.path.basename(path)))
        last_media, last_state = os.path.basename(path), "识别中…"
        _Q["total"], _Q["idx"] = total, qi

        # ★ 时间线素材要把 tl_obj 传下去：面板读的是时间线媒体项的转录，
        #   只写素材级的话「时间轴转录」看不到我们的文本。
        st = do_one(rs, worker, mi, path, fps_use, cfg, tname, tl_obj,
                    why=why, job_running=jrun)
        if st is True:
            done += 1
            last_state = "已写入"
            if tl_obj is not None:
                need_refresh = True     # 时间线素材写完要刷新面板（一轮只刷一次）
            try:
                log("保存工程：%s" % pm.SaveProject())
            except Exception as e:
                log("保存工程失败：%s" % e)
        elif st == "deferred":
            last_state = "已预识别，等官方任务结束再写"
        elif st == "empty":
            last_state = "无语音"
        elif st == "stopped":
            last_state = "已停止"
            break
        else:
            last_state = "写入失败"
    if need_refresh:
        how = _force_refresh(rs, cfg)
        if how != "none":
            log("已触发面板刷新（%s）" % how)
    return len(seen), done, {"timeline": (tl.GetName() if tl is not None else ""), "media": last_media,
                             "state": last_state, "watch": watch_n,
                             "watch_name": watch,
                             "queue": total, "qi": total}



def main():
    once = "--once" in sys.argv
    adopt = "--adopt" in sys.argv
    cfg = load_cfg()
    if not cfg.get("enabled", True):
        log("config.json 里 enabled=false，退出")
        return 0

    # 单实例：开机自启 + 手动点启动 可能各起一个，串起来会互相打架
    if not once:
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(HB_FILE, "r", encoding="utf-8") as f:
                last = float((f.read() or "0").strip() or 0)
            if time.time() - last < 60:
                log("已有守护进程在运行（心跳 %d 秒前），本进程退出" % (time.time() - last))
                return 0
        except (OSError, ValueError):
            pass

    log("VoiceSwap 守护启动（每 %s 秒检查一次，%s）"
        % (cfg.get("check_sec"), "单次模式" if once else "常驻"))
    try:
        worker = Worker(cfg)
    except Exception as e:
        # 配置里写了不存在的后端名之类：不能让守护直接崩掉
        log("后端初始化失败，回退本地模型：%s: %s" % (type(e).__name__, e))
        cfg["backend"] = "local-qwen3"
        worker = Worker(cfg)
    info = {}
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    write_status(t=int(time.time()), running=1, check_sec=int(cfg.get("check_sec") or 10),
                 chars=int(cfg.get("chars") or 12), state="启动中", timeline="", media="",
                 backend=str(cfg.get("backend") or "local-qwen3"),
                 strip_punct=1 if cfg.get("strip_punct") else 0,
                 mode_folder=1 if cfg.get("mode_folder", True) else 0,
                 mode_native=1 if cfg.get("mode_native") else 0,
                 prewrite=1 if cfg.get("prewrite", True) else 0,
                 placeholder=1 if cfg.get("placeholder", True) else 0,
                 refresh_mode=str(cfg.get("refresh_mode") or "page"),
                 clip_color=str(cfg.get("clip_color") or ""),
                 watch_name=str(cfg.get("watch_folder") or ""),
                 sink=str(cfg.get("sink") or "api"))
    _LAST_WHY = ""            # 上一次"连不上"的原因，用于避免重复刷同样的详细日志
    while True:
        cfg = load_cfg()          # ★ 每轮重读：UI 改设置立即生效
        cfg = _apply_ui_toggle(cfg)
        if os.path.exists(STOP_FILE):
            log("发现 STOP 文件，退出")
            break
        try:
            rs = resolve_io.connect(log=log)
            if rs:
                _LAST_WHY = ""
                n, done, info = run_once(rs, worker, cfg, adopt=adopt)
                log("本轮：检查 %d 个素材，处理 %d 个" % (n, done))
                # 空闲卸载：没有活、也没有官方任务在等时，把模型显存还给 Resolve
                if done:
                    _touch_work()
                elif (not info.get("waiting") and not info.get("pending")
                      and not info.get("queue")):
                    _idle_unload(worker, cfg)
            else:
                why = getattr(resolve_io, "LAST_ERROR", "") or "原因未知"
                info = {"state": "连不上 Resolve"}
                # Resolve 没开就干不了活：把模型显存也让出来
                _idle_unload(worker, cfg)
                # 同一种原因只详细记一次，之后降级成一句话，免得日志被刷屏
                if why != _LAST_WHY:
                    _LAST_WHY = why
                    log("连不上 Resolve：%s" % why)
                else:
                    log("连不上 Resolve（%s），稍后重试" % why)
        except Exception as e:
            info = {"state": "异常：%s" % e}
            log("本轮异常：%s: %s" % (type(e).__name__, e))
            log(traceback.format_exc().strip())
        write_status(t=int(time.time()), running=1,
                     check_sec=int(cfg.get("check_sec") or 10),
                     chars=int(cfg.get("chars") or 12),
                     timeline=info.get("timeline", ""),
                     media=info.get("media", ""),
                     state=info.get("state", ""),
                     watch=int(info.get("watch") or 0),
                     watch_name=str(info.get("watch_name") or cfg.get("watch_folder") or ""),
                     job=str(info.get("job") or _JOB.get("status") or ""),
                     queue=int(info.get("queue") or 0),
                     qi=int(info.get("qi") or 0),
                     backend=str(cfg.get("backend") or "local-qwen3"),
                     strip_punct=1 if cfg.get("strip_punct") else 0,
                     mode_folder=1 if cfg.get("mode_folder", True) else 0,
                     mode_native=1 if cfg.get("mode_native") else 0,
                     prewrite=1 if cfg.get("prewrite", True) else 0,
                     placeholder=1 if cfg.get("placeholder", True) else 0,
                     refresh_mode=str(cfg.get("refresh_mode") or "page"),
                     clip_color=str(cfg.get("clip_color") or ""),
                     sink=str(cfg.get("sink") or "api"))
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(HB_FILE, "w", encoding="utf-8") as f:
                f.write("%d" % int(time.time()))
        except OSError:
            pass
        if once:
            break
        # 可被「立即检查」/「停止」打断的等待
        wait = max(3, int(cfg.get("check_sec") or 10))
        if info.get("waiting"):
            # 官方任务正在跑：1 秒看一次，它一结束就立刻接手
            wait = 1
        elif info.get("pending"):
            # 有素材要处理 → 3 秒一轮
            wait = 3
        t0 = time.time()
        while time.time() - t0 < wait:
            # 有信号文件（立即检查/停止/UI 改了设置）就马上醒，
            # 否则用户点了模式要等 10 秒才看到颜色变化
            if any(os.path.exists(p) for p in _SIGNALS):
                break
            time.sleep(0.5)
        if os.path.exists(CHECK_FILE):
            try:
                os.remove(CHECK_FILE)
            except OSError:
                pass
    # ★ 退出时也要写全字段：只写 running/state 的话，面板会把模式开关
    #   和模式专属设置全读成"没有" → 停止后看起来像全被关掉了
    _pub(cfg, state="已停止", running=0, pct=0)
    # ★ 退出时清掉心跳：否则 60 秒内重启会被单实例检查挡掉（表现为"启动没反应"）
    for p in (HB_FILE, PID_FILE):
        try:
            os.remove(p)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
