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
import json
import os
import re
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
import tctime as _TC  # noqa: E402
import chain_align as CHAIN  # noqa: E402
import notify  # noqa: E402
import statefile  # noqa: E402
import textfix  # noqa: E402

STATE_DIR = os.path.join(ROOT, "state")
LOG_FILE = os.path.join(ROOT, "logs", "daemon.log")
STOP_FILE = os.path.join(ROOT, "STOP")
STATUS_LUA = os.path.join(STATE_DIR, "status.lua")
CHECK_FILE = os.path.join(ROOT, "CHECK_NOW")
HB_FILE = os.path.join(STATE_DIR, "hb.txt")
PID_FILE = os.path.join(STATE_DIR, "daemon.pid")
STRIP_FLAG = os.path.join(STATE_DIR, "strip.set")
DEFAULT_CFG = {"enabled": True, "check_sec": 10, "chars": 12, "model": "",
               # 识别语言与热词：默认不改旧行为（Chinese / 空提示词）。
               # asr_prompt 会进 ASR 缓存签名；改它 = 重跑识别，不是只改字。
               "asr_lang": "Chinese",
               "asr_prompt": "",
               # 空闲卸载：模型常驻约 3.6 GB 显存，空闲久了要还给 Resolve，
               # 否则用户接着点官方转录会顶到显存上限。但卸载后再用要重新
               # 加载（约 10 秒），所以别设太短：5 分钟会让"隔一会儿再转一次"
               # 每次都白等 10 秒。30 分钟是显存与响应速度的折中。
               "idle_unload_sec": 1800,
               # ── 预写占位：只在「文件夹模式」下还有效 ──────────────────────
               # 1.2.0 起，时间线模式（mode_native）固定走「模式二 · 原生转录」：
               # 必须先有官方转录才有段边界、说话人和逐词时间可借，所以那条路上
               # 占位永远不会触发（_process 里 `not chain` 这个条件挡住了）。
               # 文件夹模式没有官方结构，占位仍能挡住官方任务、避免错字闪现。
               # "prewrite" 键是 1.1.0 的遗留，现在没有任何代码读它，只为兼容
               # 老 config.json 保留；新配置不要再写。
               "placeholder": False,
               "placeholder_text": "（识别中…）",
               # 面板刷新：我们写完转录后 Resolve 不会自己重绘转录面板（只有官方转录
               # 完成时它才自动打开/刷新）。page = 用 OpenPage 往返一次触发同样的重绘；
               # timeline = 只重设当前时间线（旧做法，实测不够）；none = 不管。
               "refresh_mode": "page",
               # ── 模式二 · 原生转录（让官方先跑完，我们只换文字） ───────────
               # 官方先转录 → 拿到它算好的段边界、说话人、逐词时间 → 我们的模型
               # 串行识别 → 按时间重叠把文字切进官方段 → 只换 text。
               # 代价是官方错字会闪现一会儿；收益是说话人和词级高亮都是真的。
               # 现在这是时间线模式的唯一实现，mode_native 开着就是它。
               # 官方转录是流式写入的，中途读到半截就写会错位。要求字数连续
               # N 轮不变才算"转完了"。每轮 check_sec 秒，默认 2 轮 ≈ 20 秒。
               "chain_settle_rounds": 2,
               # 等官方转录的上限；超时就放弃（保持官方原样，不硬写）。
               "chain_timeout_sec": 600,
               # ── 完成通知 ──────────────────────────────────────────────
               "notify_toast": True,     # 转录结束右下角弹窗
               "notify_sound": True,     # 成功/失败不同提示音
               "notify_quiet": True,     # 批量时攒到本轮结束只弹一次
               # 同一素材 + 同一原因，多少秒内不重复提醒（0 = 不去重）。
               # 守护失败后会重试，没有这层的话每轮（10 秒）都弹一次。
               "notify_dedup_sec": 600,
               # 纠正词典：识别完先按「纠正词典.txt」换字再建 doc。
               # 只换字不动时间轴，改词典不用重跑识别。
               "dict_fix": True,
               # 标点风格：False = 转录保留标点（只去句号），True = 全部去掉。
               # 产品默认「保留」（见 README「导出的 SRT 是什么样」）。
               # 以前这里没有这个键，而各处用 .get("strip_punct", True) 兜底 ——
               # 配置里万一缺键，代码会去标点、面板却显示「关」，两边不一致。
               "strip_punct": False}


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


def _job_snapshot(proj, api="GetTranscribeAudioStatus"):
    """官方任务快照：(JobStatus, 是否在跑, 原始 dict, 给人看的说明串)。

    21.2.2 的 TranscribeAudioStatus 字段：JobStatus / CompletionPercentage /
    CurrentClipIndex / TotalClips / EstimatedTimeRemaining / Error。
    ★ 官方文档提醒：这是 app 级状态，可能滞后、不带素材标识 —— 所以这里
      只拿它补充提示、避免把"仍在跑"误判成完成；真正完成证据仍是
      GetTranscription() 非空。API 缺失/异常时返回空值（退回旧行为）。
    """
    try:
        fn = getattr(proj, api, None)
        raw = (fn() or {}) if fn is not None else {}
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    st = str(raw.get("JobStatus") or "")
    running = st.strip().lower() not in _JOB_TERMINAL
    bits = []
    if st:
        bits.append(st)
    try:
        pct = int(raw.get("CompletionPercentage"))
        if pct > 0:
            bits.append("%d%%" % pct)
    except (TypeError, ValueError):
        pass
    try:
        ci = int(raw.get("CurrentClipIndex"))
        tc = int(raw.get("TotalClips"))
        if tc > 0 and ci > 0:
            bits.append("片段 %d/%d" % (ci, tc))
    except (TypeError, ValueError):
        pass
    try:
        eta = int(raw.get("EstimatedTimeRemaining"))
        if eta > 0:
            bits.append("剩余约 %d 秒" % eta)
    except (TypeError, ValueError):
        pass
    err = str(raw.get("Error") or "").strip()
    if err:
        bits.append("错误：%s" % err[:80])
    return st, running, raw, "，".join(bits)


def _native_job(proj, api="GetTranscribeAudioStatus"):
    """(状态字符串, 是否正在跑)。API 不存在/异常时当"没在跑"。"""
    st, running, _raw, _txt = _job_snapshot(proj, api)
    return st, running


_SD_SEEN = {"key": None, "orig": None, "project": None}


def _get_project_setting(proj, key):
    """读工程设置：优先单数 GetSetting(key)（轻量），取不到再退回全量 GetSettings()。"""
    if proj is None:
        return None
    if hasattr(proj, "GetSetting"):
        try:
            v = proj.GetSetting(key)
            if v is not None and str(v).strip() != "":
                return v
        except Exception:
            pass
    if hasattr(proj, "GetSettings"):
        try:
            d = proj.GetSettings() or {}
            if isinstance(d, dict) and key in d:
                v = d.get(key)
                if v is not None and str(v).strip() != "":
                    return v
        except Exception:
            pass
    return None


def _set_project_setting(proj, key, val):
    """写工程设置 → (成功吗, 错误说明)。优先官方 SetSettings()，兼容 SetSetting()。"""
    if proj is None:
        return False, "工程对象为空"
    errs = []
    if hasattr(proj, "SetSettings"):
        try:
            return bool(proj.SetSettings({key: val})), ""
        except Exception as e:
            errs.append("SetSettings %s: %s" % (type(e).__name__, e))
    if hasattr(proj, "SetSetting"):
        try:
            return bool(proj.SetSetting(key, val)), ""
        except Exception as e:
            errs.append("SetSetting %s: %s" % (type(e).__name__, e))
    return False, "；".join(errs) or "该版本没有工程设置写入接口"


def _proj_drop_frame(proj=None, tl=None):
    """工程/时间线的 Drop-Frame 开关（都查不到当 False）。"""
    try:
        if tl is not None and TR.drop_frame_of(tl):
            return True
    except Exception:
        pass
    try:
        if proj is not None and TR.drop_frame_of(proj):
            return True
    except Exception:
        pass
    return False


def _guard_speaker_detection(proj):
    """把工程的「说话人检测」关掉（文件夹模式不需要，且会覆盖我们的预写）。

    实测（Resolve Studio 21.2.1）：
      · 素材已有我们的转录 + 说话人检测关 → 官方 TranscribeAudio 任务根本不启动，
        40 秒后我们的文本原样保留；
      · 说话人检测开 → 官方任务照跑，2 秒后用官方文本覆盖我们的。
    ★ 21.2.2 官方 Project 契约只声明 GetSettings()/SetSettings()；运行时
      单数 GetSetting()/SetSetting() 也在。两个都兼容。
    ★ 失败不写缓存：偶发失败下一轮还要重试。
    ★ 记下用户原来的值，切到原生模式时由 _restore_speaker_detection 恢复。
    """
    try:
        cur = str(_get_project_setting(proj, "speakerDetection") or "").strip()
    except Exception:
        return
    if cur in ("", "0", "false", "False", "off", "no"):
        _SD_SEEN["key"] = None
        return
    try:
        pname = proj.GetName() or ""
    except Exception:
        pname = ""
    key = (pname, cur)
    if _SD_SEEN["key"] == key:
        return                     # 同一件事只记一次，别刷屏
    if _SD_SEEN.get("project") != pname:
        _SD_SEEN["project"] = pname
        _SD_SEEN["orig"] = cur
    ok, err = _set_project_setting(proj, "speakerDetection", "0")
    if not ok:
        log("关闭说话人检测失败：%s（下一轮会重试）" % (err or "返回 False"))
        return
    _SD_SEEN["key"] = key        # 只有写成功才缓存
    log("工程的说话人检测开着（%s）→ 已自动关闭："
        "开着时官方转录会覆盖我们的预写" % cur)


def _restore_speaker_detection(proj):
    """切回原生模式时，把用户原来的「说话人检测」设置恢复回去。"""
    orig = _SD_SEEN.get("orig")
    if not orig:
        return
    try:
        pname = proj.GetName() or ""
    except Exception:
        pname = ""
    if _SD_SEEN.get("project") not in (None, pname):
        return
    cur = str(_get_project_setting(proj, "speakerDetection") or "").strip()
    if cur not in ("", "0", "false", "False", "off", "no"):
        _SD_SEEN.update({"key": None, "orig": None, "project": None})
        return
    ok, err = _set_project_setting(proj, "speakerDetection", orig)
    if ok:
        log("已恢复工程的说话人检测设置：%s" % orig)
        _SD_SEEN.update({"key": None, "orig": None, "project": None})
    else:
        log("恢复说话人检测设置失败（%s），下一轮重试" % (err or "返回 False"))


def _clip_start_frame(media, fps, drop_frame=False):
    """素材 Start TC 的帧号（0 = 从 00:00:00:00 起算）。实现统一在 transcription。"""
    return TR.media_start_frame(media, fps, drop_frame=drop_frame)


def _clip_frames(media):
    try:
        v = str(media.GetClipProperty("Frames") or "").strip()
    except Exception:
        return 0
    return int(v) if v.isdigit() else 0


def _placeholder_doc(media, fps, text, base_mode="start_tc", drop_frame=False):
    """一条占位转录：1 段 1 词，跨 1 秒。

    base_mode 是时间码基准：官方文档说词时间是素材源时间码、从片段 Start TC 起算，
    而现有 build_doc 是从 0 起算；Start TC 为 00:00:00:00 时两者一致。
    非零起点时先按 Start TC 写，被拒再按 0 写。
    """
    base = (_clip_start_frame(media, fps, drop_frame)
            if base_mode == "start_tc" else 0)
    span = max(1, min(_clip_frames(media) or 1, int(round(_TC.real_fps(fps)))))
    s = TR.fmt_tc(base, fps, drop_frame)
    e = TR.fmt_tc(base + span, fps, drop_frame)
    return {"language": "zh-CN", "segments": [
        {"start": s, "end": e, "text": text,
         "words": [{"start": s, "end": e, "text": text}]}]}


def _write_placeholder(media, fps, cfg, drop_frame=False):
    text = str(cfg.get("placeholder_text") or "（识别中…）")
    for mode in ("start_tc", "zero"):
        try:
            ok = bool(media.SetTranscription(
                _placeholder_doc(media, fps, text, mode, drop_frame=drop_frame)))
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
    return "%s|%d|%d|%s" % (uid, mtime, size, _base_sig(cfg))


def _cache_get(key):
    hit = _DOC_CACHE.get(key)
    if not hit:
        return None
    if time.time() - hit["t"] > 3600:
        _DOC_CACHE.pop(key, None)
        return None
    return hit


def _cache_put(key, blocks, words=None):
    """只缓存**原始识别块**，不缓存 doc。

    因为 doc 是"块 + 词典修正 + 去标点"算出来的，词典一改 doc 就过期了；
    块是 ASR 的产物（几十分钟的活），缓存它才有意义。doc 重建只要几毫秒。

    ★ 1.3.6.4：逐字时间线（words）和块是同一份 ASR 产物，必须一起缓存 ——
      只缓存块的话，命中缓存的那一轮就退回"段内均分假时间"，同一素材
      两次运行的结果会不一致。
    """
    _DOC_CACHE[key] = {"blocks": blocks, "words": words or [], "t": time.time()}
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
    # 模式二（预写）已下线，这两个字段固定 0，只为老面板不报错而保留
    kw.setdefault("placeholder", 0)
    kw.setdefault("refresh_mode", str(cfg.get("refresh_mode") or "page"))
    kw.setdefault("clip_color", str(cfg.get("clip_color") or ""))
    # 识别模型二选一：面板要把当前选择显示出来
    kw.setdefault("asr_model", str(cfg.get("asr_model") or "0.6b"))
    # 批量解码大小：只写状态，不进面板 —— 改了会重建后端（见 sync_backend）
    kw.setdefault("asr_batch", int(cfg.get("asr_batch") or 4))
    # 模式二 · 原生转录的两个数值项 + 通知开关
    kw.setdefault("chain_settle_rounds", int(cfg.get("chain_settle_rounds") or 2))
    kw.setdefault("chain_timeout_sec", int(float(cfg.get("chain_timeout_sec") or 600)))
    kw.setdefault("notify_toast", 1 if cfg.get("notify_toast", True) else 0)
    kw.setdefault("notify_sound", 1 if cfg.get("notify_sound", True) else 0)
    kw.setdefault("ai_fix", 1 if cfg.get("ai_fix") else 0)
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
# 识别模型二选一（1.7B 准 / 0.6B 快）—— 面板上的枚举按钮写这个标记文件
ASR_MODEL_FLAG = os.path.join(STATE_DIR, "asr_model.set")
# 原生转录的两个数值项 + 通知两个开关（取代旧模式二的三个控件）
CHAIN_SETTLE_FLAG = os.path.join(STATE_DIR, "chain_settle.set")
CHAIN_TIMEOUT_FLAG = os.path.join(STATE_DIR, "chain_timeout.set")
NOTIFY_TOAST_FLAG = os.path.join(STATE_DIR, "notify_toast.set")
NOTIFY_SOUND_FLAG = os.path.join(STATE_DIR, "notify_sound.set")
AIFIX_FLAG = os.path.join(STATE_DIR, "ai_fix.set")
# 面板上的「导出/导回字幕」在跑时放这个文件：守护这一轮不写转录。
# 两个进程同时 SetTranscription 会互相覆盖，谁后写谁算数。
PAUSE_FILE = os.path.join(STATE_DIR, "pause")

# 等待循环要盯的全部信号文件：出现任何一个就立刻醒
# （否则用户点了开关要等一整轮 check_sec 才看到变化）
# 注意：PREWRITE_FLAG / PLACEHOLDER_FLAG 仍留在里面，是为了让老的标记文件
# 出现时也能立刻唤醒并把它丢掉，不至于卡在 state 目录里反复被读到。
_SIGNALS = (CHECK_FILE, STOP_FILE, STRIP_FLAG, MODE_FOLDER_FLAG, MODE_NATIVE_FLAG,
            PREWRITE_FLAG, PLACEHOLDER_FLAG, REFRESH_FLAG, WATCH_FOLDER_FLAG,
            CLIP_COLOR_FLAG, CHAIN_SETTLE_FLAG, CHAIN_TIMEOUT_FLAG,
            NOTIFY_TOAST_FLAG, NOTIFY_SOUND_FLAG, AIFIX_FLAG, ASR_MODEL_FLAG)
# ★ PAUSE_FILE 故意不在这里：面板任务只跑几秒，把它当唤醒信号会让守护
#   在 pause 期间每 0.5 秒醒一次空转。写入前查一次就够。

# 取值类设置只认白名单里的值（ClipColor 取值见 DaVinciResolveScript.pyi）
_REFRESH_MODES = ("page", "timeline", "none")
_CHAIN_SETTLE = ("1", "2", "3", "4")           # 官方转录稳定几轮才算转完
# 识别模型二选一。1.7B 准但慢、显存 3.9 GB；0.6B 快、显存约 1.4 GB。
_ASR_MODELS = ("1.7b", "0.6b")
_CHAIN_TIMEOUT = ("180", "300", "600", "1200")  # 等官方转录的上限（秒）
_CLIP_COLORS = ("", "Orange", "Apricot", "Yellow", "Lime", "Olive", "Green",
                "Teal", "Navy", "Blue", "Purple", "Violet", "Pink",
                "Tan", "Beige", "Brown", "Chocolate")

# 布尔类：(标记文件, 配置键, 面板上的名字, 配置里没这个键时的默认值)
# 模式二的两个开关（预写优先 / 识别中占位）已下线，不再出现在面板上；
# 它们的标记文件仍会被读掉丢弃，见 _read_flag 调用处。
_UI_FLAGS = ((STRIP_FLAG, "strip_punct", "去除标点", False),
             (MODE_FOLDER_FLAG, "mode_folder", "模式一 · 文件夹转录", True),
             (MODE_NATIVE_FLAG, "mode_native", "模式二 · 原生转录", False),
             (NOTIFY_TOAST_FLAG, "notify_toast", "完成弹窗", True),
             (NOTIFY_SOUND_FLAG, "notify_sound", "提示音", True),
             (AIFIX_FLAG, "ai_fix", "写入前 AI 校正", False))
# 取值类：(标记文件, 配置键, 面板上的名字, 允许的取值；None = 任意字符串)
_UI_VALUES = ((WATCH_FOLDER_FLAG, "watch_folder", "监视文件夹", None),
              (CLIP_COLOR_FLAG, "clip_color", "素材上色", _CLIP_COLORS),
              (REFRESH_FLAG, "refresh_mode", "写完刷新", _REFRESH_MODES),
              (CHAIN_SETTLE_FLAG, "chain_settle_rounds", "稳定判定", _CHAIN_SETTLE),
              (CHAIN_TIMEOUT_FLAG, "chain_timeout_sec", "等待上限", _CHAIN_TIMEOUT),
              (ASR_MODEL_FLAG, "asr_model", "识别模型", _ASR_MODELS))


def _read_flag(flag):
    """读一个面板标记文件并删掉它；返回内容（去首尾空白），没有/读失败返回 None。"""
    try:
        if not os.path.exists(flag):
            return None
        # ★ 用 utf-8-sig 读：记事本另存的标记文件带 BOM，
        #   utf-8 读出来前面会挂一个 \ufeff，取值就被白名单拒了
        #   （实测：写 "0.6b" 带 BOM → 日志报「忽略认不出的取值」）。
        with open(flag, "r", encoding="utf-8-sig") as f:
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
    # 模式二（预写）已下线：把可能残留的旧标记文件读掉丢掉，
    # 否则它们会一直躺在 state 目录里、每轮都触发唤醒。
    for _stale in (PREWRITE_FLAG, PLACEHOLDER_FLAG):
        if _read_flag(_stale) is not None:
            log("已忽略旧开关：%s（预写机制已下线）" % os.path.basename(_stale))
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
    return statefile.fp(tr)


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
    return statefile.state_path(media_path)


def _load_state(media_path):
    return statefile.load(media_path)


def _base_sig(cfg):
    """识别风格指纹。只跟"怎么识别"有关，跟词典无关 —— 词典改了就重写文字，
    但不能让识别缓存失效（否则改一个错字要重跑几十分钟 ASR）。"""
    return statefile.base_sig(cfg)


def _cfg_sig(cfg):
    """状态指纹：识别风格 + 纠正词典。任一改动，已有素材都按新设置重做一遍。"""
    return statefile.sig(cfg)


def _save_state(media_path, fp, segs, sig="", job_seq=None, tr=None):
    try:
        statefile.save(media_path, fp, segs, sig,
                       job_seq=(_JOB_SEQ[0] if job_seq is None else job_seq),
                       struct_value=statefile.struct(tr) if tr else "")
    except Exception as e:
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
        # 指纹命中：回写状态刷新时间戳与 job_seq，让快速通道覆盖更久
        # （减少每轮 GetTranscription 的序列化开销），同时补上老状态缺的 struct。
        _save_state(mpath, fp, segs, sig, job_seq=job_seq, tr=cur)
        return False, "已替换"
    # 指纹变了不等于要重做：段边界、段数、说话人全都没动，说明只是**文字**
    # 被人改过（在 Resolve 面板里改字，或别的脚本写了文字）。这是人家想要的
    # 结果，拿原始 ASR 盖回去就是事故 —— 采纳现文字，把状态记成"我们的"。
    # 官方重新转录一定会动段边界，所以这条不会挡掉真正的重做。
    st_struct = (stt or {}).get("struct") or ""
    if same_file and st_struct and st_struct == statefile.struct(cur):
        _save_state(mpath, fp, segs, sig, job_seq=job_seq, tr=cur)
        log("  文字被人工改过（结构未变），保留现文字，不重做")
        return False, "文字已人工修改（保留）"
    return True, "转录不是我们的（或素材变了）"


# ── 模式二 · 原生转录（官方先跑完，我们只换文字） ───────────────────
_CHAIN = {}          # mpath -> {"n": 上次字数, "rounds": 连续不变轮数, "first": 首次时刻}


# ── 失败退避：同一素材连续失败就拉开重试间隔，别每轮都重试、每轮都弹窗 ──
_FAIL = {}            # mpath -> {"n": 连续失败次数, "t": 上次失败时刻, "msg": 原因, "sig": 配置签名}
_FAIL_MAX = 3         # 连续失败几次后放弃（改设置或重启守护才重试）
_FAIL_WAIT = (120, 600)   # 第 1 次失败后等 2 分钟，第 2 次后等 10 分钟
_LAST_FAIL = [""]     # 最近一次失败原因，供 do_one → run_once 传话


def _fail_note(mpath, cfg, msg):
    """记一次失败，返回连续失败次数。"""
    fd = _FAIL.get(mpath)
    sig = _cfg_sig(cfg)
    if not fd or fd.get("sig") != sig:
        fd = {"n": 0, "sig": sig}
    fd["n"] = int(fd.get("n") or 0) + 1
    fd["t"] = time.time()
    fd["msg"] = msg or ""
    _FAIL[mpath] = fd
    return fd["n"]


def _fail_gate(mpath, cfg):
    """要不要因为上次失败而跳过。返回 (跳过吗, 说明)。"""
    fd = _FAIL.get(mpath)
    if not fd or fd.get("sig") != _cfg_sig(cfg):
        return False, ""
    n = int(fd.get("n") or 0)
    if n >= _FAIL_MAX:
        return True, "已放弃（连续失败 %d 次：%s；改设置或重启守护后重试）" % (n, fd.get("msg") or "")
    wait = _FAIL_WAIT[min(n, len(_FAIL_WAIT)) - 1]
    left = int(wait - (time.time() - float(fd.get("t") or 0)))
    if left > 0:
        return True, "上次失败，%d 秒后重试（%s）" % (left, fd.get("msg") or "")
    return False, ""


def _chain_ready(media, mpath, cfg, proj=None):
    """官方转录是否已经稳定。返回 (就绪, 说明)。

    ★ 不能"有转录就算完成"：官方是流式写入的，中途读到半截（比如只落了
      前三段）就拿去对齐，段边界会整体错位。要求字数连续
      chain_settle_rounds 轮不变才认，每轮 check_sec 秒。
    ★ 21.2.2：等待期间读 Project.GetTranscribeAudioStatus()，把 JobStatus /
      完成百分比 / 当前片段 / 预计剩余时间放进状态串；任务仍在跑时即使字数
      暂时不变也不当完成。该状态是 app 级、可能滞后，API 缺失/异常时退回
      只看字数稳定的旧行为。
    ★ 超时必须清掉 _CHAIN 状态：旧代码超时后把 first 留原地，下一轮一开始
      就立刻再次超时 → 素材永久卡在"等官方转录超时"（实机出现过）。
    """
    try:
        cur = media.GetTranscription() or {}
    except Exception as e:
        return False, "读转录失败（%s）" % type(e).__name__
    segs = cur.get("segments") or []
    jstat, jrun, _jinfo, jtxt = ("", False, {}, "")
    if proj is not None:
        jstat, jrun, _jinfo, jtxt = _job_snapshot(proj)
    now = time.time()
    if not segs:
        _CHAIN.pop(mpath, None)
        if jrun:
            return False, "等官方转录（%s）" % (jtxt or jstat or "进行中")
        low = jstat.strip().lower()
        if low in ("failed", "error", "cancelled", "canceled"):
            return False, "官方转录未产出（%s）" % (jtxt or jstat)
        return False, "还没有官方转录"
    n = sum(len(s.get("text") or "") for s in segs)
    fp, _nseg = _fp(cur)
    sig = "%s|%d|%d" % (fp, len(segs), n)
    seq = _JOB_SEQ[0]
    st = _CHAIN.get(mpath)
    if st is None:
        st = {"n": n, "rounds": 0, "first": now, "sig": sig, "job_seq": seq}
    elif st.get("sig") is not None and st.get("sig") != sig:
        st.update({"n": n, "rounds": 0, "sig": sig})
        st.pop("settled", None)         # 段数/字数/文字变了：重新等稳定
    elif (st.get("settled") and st.get("job_seq") is not None
          and st.get("job_seq") != seq):
        # 官方又完成过一次任务：之前缓存的"已稳定"作废，重新确认
        st["rounds"] = 0
        st["job_seq"] = seq
        st.pop("settled", None)
    else:
        st["rounds"] = int(st.get("rounds") or 0) + 1
    _CHAIN[mpath] = st

    need = max(1, int(cfg.get("chain_settle_rounds", 2)))
    evidence = bool(segs) and n > 0
    if st.get("settled") and evidence:
        return True, "官方转录已完成（%d 段 / %d 字）" % (len(segs), n)
    if not jrun and evidence and int(st.get("rounds") or 0) >= need:
        st["settled"] = True
        st["job_seq"] = seq
        st["sig"] = sig
        _CHAIN[mpath] = st
        return True, "官方转录已完成（%d 段 / %d 字）" % (len(segs), n)

    limit = float(cfg.get("chain_timeout_sec", 600) or 0)
    elapsed = now - st["first"]
    if limit and elapsed > limit:
        _CHAIN.pop(mpath, None)         # ★ 清掉，下一轮重新计时（否则永久超时）
        extra = ("；官方任务仍在跑（%s）" % jtxt) if jrun else ""
        return False, "等官方转录超时（%d 字，%d 秒%s）" % (n, int(elapsed), extra)
    if jrun:
        return False, "等官方转录完成（%s；%d 字，稳定 %d/%d 轮）" % (
            jtxt or jstat or "进行中", n, int(st.get("rounds") or 0), need)
    return False, "等官方转录稳定（%d/%d 轮，%d 字）" % (
        int(st.get("rounds") or 0), need, n)


def _official_baseline(mpath):
    """第一次写回时 inject_doc 留下的官方原文（state/<素材>.transcription.bak.json）。"""
    bak = os.path.join(STATE_DIR, os.path.basename(mpath) + ".transcription.bak.json")
    try:
        with open(bak, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    # ★ 备份文件也可能是老版本写的（或被人改过）：不是 dict / 没有段就当没有，
    #   否则 doc.get 会抛 AttributeError，把整轮重做打断。
    if not isinstance(doc, dict):
        return None
    return doc if (doc.get("segments") or []) else None


def _structure_doc(media, mpath):
    """挑「借结构」用的官方转录：优先用第一次写回时备份的官方基线。

    ★ 2026-12-12：写完一次之后，素材里的转录就是我们自己的文字。此后任何
      重做（换模型、改设置）都会拿我们自己的分段当「官方结构」再切一遍，
      边界会逐次微移 —— 实测两次重写后 12 918 → 12 881 字（相似度 0.9986），
      专名没变但分段每次都在动。inject_doc 第一次写回时已经把当时的官方
      原文备份下来了，只要当前转录确实是我们的（状态指纹一致）且基线还在，
      就拿基线当结构源；官方重新转录过（指纹对不上）时仍然用当前转录。
    """
    cur = media.GetTranscription() or {}
    st = _load_state(mpath) or {}
    st_fp = st.get("fp")
    if st_fp:
        try:
            fp, _n = _fp(cur)
        except Exception:
            fp = None
        if fp and fp == st_fp:
            base = _official_baseline(mpath)
            if base is not None:
                return base, "官方基线"
        elif fp and fp != st_fp and (cur.get("segments") or []):
            # 当前转录不是我们上次写的那份 → 官方重新转录/外部写入：
            # 刷新基线为新官方结构，避免之后重做还拿旧基线 A 覆盖新官方 B
            try:
                bak = os.path.join(STATE_DIR,
                                   os.path.basename(mpath) + ".transcription.bak.json")
                os.makedirs(os.path.dirname(bak), exist_ok=True)
                with open(bak, "w", encoding="utf-8", newline="\n") as f:
                    json.dump(cur, f, ensure_ascii=False)
                log("  [结构] 当前转录不是上次写入的内容 → 已刷新官方基线：%s"
                    % os.path.basename(bak))
            except Exception as e:
                log("  [结构] 刷新官方基线失败：%s" % e)
            return cur, "当前转录（已刷新官方基线）"
    return cur, "当前转录"


def _chain_doc(media, blocks, fps, cfg, words_abs=None, mpath="", drop_frame=False):
    """把我们的识别结果对齐到官方转录结构上。返回 (doc, 说明)。

    对齐失败一律不写：宁可不改，也不能把文字写错段。

    ★ 结构判据：先判官方结构值不值得借。不值得（词级时间基本缺失）就
      **一个字都不写**，由上层保留官方原文 —— 以前会退到「用我们自己的段」，
      实测那等于把字幕粒度压成 16~60 秒一段，用户已定删掉这条兜底。

    ★ 1.3.6.4：words_abs 是我们自己的逐字时间线（绝对时间）。以前这里写
      `our = [(s, e, t, []) ...]` —— 第四个字段恒空，逐字时间在这一步被
      整体丢掉，下游 chain_align 只能段内均分。接上之后切点和词时间都是
      真实的，不再靠"官方词槽 + 吸附"猜。
    """
    official, src = _structure_doc(media, mpath)
    osegs = official.get("segments") or []
    if not osegs:
        return None, "官方转录为空"
    log("  [结构] 借结构来源：%s（%d 段）" % (src, len(osegs)))
    # ★ Start TC 非零：我们的识别块/逐字时间是【文件 0 帧】基准（ASR 从 0 秒起），
    #   官方结构是【素材源时间码】（从 Start TC 起算）。对齐前把我们的时间整体
    #   平移到同一基准；否则静音区间/切点/词时间全都会错位。
    base_f = TR.media_start_frame(media, fps, drop_frame)
    base_s = _TC.frame_to_seconds(base_f, fps)
    if base_s:
        # 防御：若官方转录实际是 0 基（与 21.2.2 文档不符），就别平移
        try:
            first_o = min(CHAIN.tc2s(s["start"], fps) for s in osegs
                          if s.get("start"))
        except Exception:
            first_o = None
        if first_o is not None and first_o < base_s:
            base_s = 0.0
    if base_s:
        blocks = [(s + base_s, e + base_s, t) for s, e, t in blocks]
        shifted = []
        for w in (words_abs or []):
            try:
                shifted.append((w[0], float(w[1]) + base_s, float(w[2]) + base_s))
            except Exception:
                shifted.append(w)
        words_abs = shifted
        log("  [时间] 素材 Start TC 基准 +%.2f 秒（%d 帧 @%gfps）"
            % (base_s, base_f, fps))
    our = CHAIN.attach_words(blocks, words_abs)
    strip = bool(cfg.get("strip_punct", False))
    try:
        new, _rep, st = CHAIN.align(osegs, our, fps, strip=strip)
    except Exception as e:
        return None, "对齐异常（%s: %s）" % (type(e).__name__, e)
    mode = st.get("mode") or "borrow"
    # ★ 官方结构不可用：一个字都不写，保留官方原文（用户已定删掉自有段兜底）。
    if mode == "refuse":
        m = st.get("struct_metrics") or {}
        log("  [结构] 不可用（%s：%d 段 / 均 %.1fs / 均 %.0f 字 / 最长词 %.1fs）"
            % (st.get("struct_why") or "?", m.get("voiced", 0),
               m.get("avg_dur", 0.0), m.get("avg_chars", 0.0),
               m.get("max_word", 0.0)))
        return None, "官方结构不可用（%s），保留官方原文" % (st.get("struct_why") or "?")
    # ★ 只有 borrow 一种模式：必须与官方逐段一致（段数 / 时间码 / 说话人）。
    errs = CHAIN.verify(osegs, new, fps)
    if errs:
        return None, "对齐校验失败：" + errs[0]
    if st["filled"] == 0:
        return None, "一个段都没填上（识别结果可能是空的）"
    log("  原生转录对齐：%d 字 → %d 个有声段（静音 %d 段 / 顺延 %d 字 / 丢弃 %d）"
        % (st["chars"], st["filled"], st.get("mute", 0),
           st.get("pushed", 0), st["dropped"]))
    # ★ 静音段幻觉字：整段落在官方 "(...)" / "(Music)" 里的我们的段已被丢弃。
    if st.get("mute_segs"):
        log("  [静音] 剔除幻听 %d 段 / %d 字（官方标为非语音的区间）"
            % (st["mute_segs"], st.get("mute_chars", 0)))
    # ★ #4：断句质量的直接指标 —— 超长段是"断句崩"的信号。
    if st.get("fat"):
        log("  [断句] ⚠ 超长段 %d 个（最长 %d 字）—— 官方段结构可能过粗"
            % (st["fat"], st.get("max_chars", 0)))
    else:
        log("  [断句] 最长段 %d 字，无超长段" % st.get("max_chars", 0))
    # ★ 切点来源分布（#0 诊断）：看"用官方文字找锚点"到底命不命中。
    #   time 占绝对多数 = 官方文字与我们的文字对不上，切点靠均分的假时间切，
    #   这正是"字更准了但断句变乱"的根因。
    log("  [切点] 边界 %d 个：时间 %d / 官方结尾 %d / 官方开头 %d / 无间隙 %d"
        % (st.get("cut_bounds", 0), st.get("cut_time", 0),
           st.get("cut_tail", 0), st.get("cut_head", 0), st.get("cut_nogap", 0)))
    # ★ 1.3.6.4：时间锚点质量。timed_segs = 0 说明逐字时间没接上，
    #   这一轮仍然靠官方词槽 + 吸附（差 0.2~0.4 秒）。
    if st.get("timed_segs"):
        log("  [时间] 逐字锚点：%d/%d 段（我们 %d 个词 / 覆盖 %d 字）"
            % (st["timed_segs"], st.get("filled", 0),
               st.get("our_words", 0), st.get("timed_chars", 0)))
    else:
        log("  [时间] ⚠ 没有逐字时间 → 退回官方词槽 + 吸附（时间会差 0.2~0.4 秒）")
    log("  [结构] 可用（%s）→ 沿用官方段边界" % (st.get("struct_why") or "?"))
    return {"language": official.get("language") or "zh-CN", "segments": new}, \
           "填入 %d 段 / %d 字" % (st["filled"], st["chars"])


class Worker:
    """识别后端 + 写入通道都从配置里取，换实现只改 config.json。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.backend = self._make_backend(cfg)
        self._bspec = self._spec_of(cfg)
        self.last_stats = {}          # 最近一次识别的诊断信息
        self.sink = sinks.get(cfg.get("sink"))
        log("后端：%s（可用=%s）" % (self.backend.name, self.backend.available()))
        if not self.backend.available():
            log("后端不可用：%s" % self.backend.reason())

    @staticmethod
    def _spec_of(cfg):
        """当前配置下的（识别模型, 对齐器设备, 批量大小）—— 变了就得重建后端。"""
        return (((cfg.get("model") or None) or (cfg.get("asr_model") or None) or ""),
                (cfg.get("align_device") or ""),
                str(cfg.get("asr_batch") or ""),
                str(cfg.get("asr_lang") or ""),
                str(cfg.get("asr_prompt") or ""))

    @staticmethod
    def _make_backend(cfg):
        """按配置造后端。"""
        return backends.get(cfg.get("backend"),
                            # ★ 识别模型：model 是高级自定义路径（优先）；
                            #   asr_model 是面板上的规格二选一（1.7b / 0.6b）。
                            model=((cfg.get("model") or None)
                                   or (cfg.get("asr_model") or None)),
                            log=log,
                            # ★ 对齐器放哪个设备：gpu（默认）/ cpu / auto。
                            #   实测对齐器留在 GPU 才是快的那个：搬去 CPU 慢的
                            #   是对齐本身（28 倍），整条管线慢 2.9 倍
                            #   （详见 asr_engine.py 顶部 ALIGN_DEVICE）。
                            align_device=(cfg.get("align_device") or None),
                            # ★ 批量识别：一次 generate 处理几段（1 = 逐段跑）
                            asr_batch=(cfg.get("asr_batch") or None),
                            # ★ 识别语言 + 热词（默认 Chinese / 空，旧行为不变）
                            asr_prompt=(cfg.get("asr_prompt") or None),
                            lang=(cfg.get("asr_lang") or None))

    def sync_backend(self, cfg):
        """配置换了识别模型 / 对齐器设备 → 重建后端。

        ★ 为什么必须重建：Engine 是后端懒加载后缓存下来的，不重建的话
          用户在面板上把模型换成 0.6B，守护还在用 1.7B 跑 —— 界面上写着
          "0.6B"实际跑的是 1.7B，跟"字数限制永远 12"是同一类
          "看着生效其实没有"的坑。换之前先把旧模型卸掉，显存别白白占着。
        """
        spec = self._spec_of(cfg)
        if spec == getattr(self, "_bspec", None):
            return False
        self._bspec = spec
        log("识别设置变更：模型 %s / 对齐器 %s / 批量 %s / 语言 %s / 提示词 %s → 重建后端"
            % (spec[0] or "0.6b（默认）", spec[1] or "gpu（默认）",
               spec[2] or "4（默认）", spec[3] or "Chinese",
               (spec[4] or "（空）")[:40]))
        try:
            self.backend.unload(log=log)
        except Exception as e:
            log("换模型时卸载旧模型失败：%s: %s" % (type(e).__name__, e))
        self.backend = self._make_backend(cfg)
        self.cfg = cfg
        return True

    def transcribe(self, path, on_progress=None, on_stage=None, need_words=False,
                   on_batch=None):
        blocks = self.backend.transcribe(path,
                                          chars=int(self.cfg.get("chars") or 12),
                                          log=log, progress=on_progress,
                                          stage=on_stage,
                                          need_words=need_words,
                                          batch_progress=on_batch)
        # ★ 把后端的诊断信息带出来（失败段数 / 首个错误）。
        #   没有它，do_one 分不清"这段没声音"和"所有片段都抛异常"。
        self.last_stats = getattr(self.backend, "last_stats", None) or {}
        return blocks

    def apply(self, mp, tl, doc, fps, media, backup_key, drop_frame=None):
        return self.sink.apply(mp, tl, doc, fps, media=media,
                               backup_key=backup_key, log=log,
                               drop_frame=drop_frame)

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
    return [(_TC.seconds_to_frame(s, fps), _TC.seconds_to_frame(e, fps), t)
            for s, e, t in blocks]


def _fix_dict(blocks, cfg):
    """按纠正词典换字。返回新 blocks；没开或词典为空时原样返回。

    词典是"改一次永久生效"的那一层：不重跑 ASR、不动时间轴，只把识别出来
    的错字换成对的（某错字 → 某药材）。改完保存词典，下一轮自动按新词典重写。
    """
    if not cfg.get("dict_fix", True):
        return blocks
    try:
        rules = textfix.load(groups=cfg.get("dict_groups"))
    except Exception as e:
        log("  纠正词典读入失败（本轮不修正）：%s: %s" % (type(e).__name__, e))
        return blocks
    if not rules:
        for p in rules.problems[:3]:
            log("  纠正词典：%s" % p)
        return blocks
    if rules.enabled is not None:
        log("  纠正词典启用分组：%s（共 %d 条有效规则）"
            % ("、".join(sorted(rules.enabled)), len(rules)))
    for p in rules.problems[:3]:
        log("  纠正词典：%s" % p)
    new, tally = textfix.apply_blocks(blocks, rules)
    if tally:
        detail = "、".join("%s→%s×%d" % (w, r or "（删）", n)
                          for (w, r), n in sorted(tally.items(), key=lambda x: -x[1])[:6])
        log("  纠正词典命中 %d 处：%s" % (sum(tally.values()), detail))
    return new


def _ai_fix(blocks, cfg):
    """AI 校正：调模型按上下文改字。返回 (blocks, 给人看的一句话)。

    分工：词典是「确定性的替换」（某错字→某药材），AI 是「按上下文猜」。
    先跑词典，AI 拿到的是已经改对过一遍的文本，出错面更小。

    失败一律回落词典结果 —— 这条链路上「不写」比「写错」贵得多：
    没配 key、网络超时、模型多写一条少写一条、改动幅度过大，都只记一行日志。
    """
    try:
        import aifix
    except Exception as e:
        return blocks, "跳过（加载 aifix 失败）：%s: %s" % (type(e).__name__, e)
    try:
        return aifix.fix_blocks(blocks, cfg)
    except Exception as e:
        return blocks, "跳过（%s: %s），本轮用词典结果" % (type(e).__name__, e)


def do_one(rs, worker, media, mpath, fps, cfg, tl_name="", tl_obj=None,
           why="", job_running=False, chain=False):
    base = os.path.basename(mpath)
    _touch_work()          # 有活干：重置空闲计时，别在识别中途卸载模型
    # ★ 开始就先报状态：否则识别跑 3 分钟，界面一直停在上一轮的旧状态
    _pub(cfg, state="识别中…", timeline=tl_name, media=base, pct=1)

    proj = rs.GetProjectManager().GetCurrentProject()
    df = _proj_drop_frame(proj, tl_obj)
    try:
        if _TC.is_df_tc(str(media.GetClipProperty("Start TC") or "")):
            df = True
    except Exception:
        pass
    key = _cache_key(media, mpath, cfg)
    if chain:
        # 原生转录的 doc 依赖官方段结构，同一份识别结果配不同官方转录会得到
        # 不同 doc。缓存只复用 blocks（省识别时间），doc 每次重新对齐。
        key += ":chain"
    hit = _cache_get(key)

    # ★ 占位：素材还没有任何转录时，先写一条占位。
    #   实测：素材只要有转录且工程没开说话人检测，官方转录任务就不会启动，
    #   于是识别这几分钟里用户点官方「转录」也不会产生官方错字。
    ph = False
    if (not job_running and not chain and hit is None
            and cfg.get("placeholder", False)
            and why.startswith("还没有转录")):
        ph = _write_placeholder(media, fps, cfg, drop_frame=df)

    # 当前阶段/进度：心跳线程要用它，否则每 2 秒会把阶段消息盖成「识别中…」
    _cur = {"state": "识别中…", "pct": 1}
    # ★ 进度分两段：批量解码 1–55%，逐段/对齐 55–99%。
    #   以前批量阶段一个回调都没有（47 分钟素材静默 2~6 分钟）；只补一段又会
    #   让 1.7B 那种几分钟的对齐阶段卡在 99%。_pct_hi 保证只涨不落。
    _pct_hi = [0]

    def _pub_pct(pct):
        pct = max(1, min(99, int(pct)))
        if pct < _pct_hi[0]:
            pct = _pct_hi[0]
        else:
            _pct_hi[0] = pct
        _cur["state"] = "识别中 %d%%" % pct
        _cur["pct"] = pct
        _pub(cfg, state=_cur["state"], timeline=tl_name, media=base, pct=pct)

    def _tick(force):
        now = time.time()
        if not force and now - _last_pub[0] < 2.0:
            return False
        _last_pub[0] = now
        # ★ 识别途中也响应 UI 的模式/去标点切换（不用等整轮跑完）
        _apply_ui_toggle(cfg)
        return True

    def on_batch(cur, tot):
        # ★ 识别中途也能停：进度回调里查 STOP，命中就抛出去中止
        if os.path.exists(STOP_FILE):
            raise Stopped()
        if not _tick(False):
            return
        _pub_pct(1 + int(54 * cur / max(1, tot)))

    def on_prog(cur, tot):
        if os.path.exists(STOP_FILE):
            raise Stopped()
        if not _tick(cur >= tot):
            return
        _pub_pct(55 + int(44 * cur / max(1, tot)))

    _last_stage = [""]

    def on_stage(msg):
        # ★ 阶段进度：音频提取（几十秒）和 VAD（几十秒）这两段以前完全静默，
        #   界面只有一个「（识别中…）」，47 分钟的素材前 90 秒像卡死。
        #   同一句话不重复写，避免 VAD 前后连写两次。
        if not msg or msg == _last_stage[0]:
            return
        _last_stage[0] = msg
        _cur["state"] = msg
        _cur["pct"] = 0
        try:
            _pub(cfg, state=msg, timeline=tl_name, media=base, pct=0)
        except Exception:
            pass

    # ★ 心跳线程：模型加载和 VAD 阶段没有任何进度回调，主循环的 _pub 也就停了。
    #   UI 用「心跳超过 check_sec×3 秒」判断守护挂了，于是识别中「启动」键
    #   反而会被点亮（实测踩到）。这里每 2 秒补一次心跳，和进度回调互不冲突。
    import threading
    hb_stop = threading.Event()

    def _hb_loop():
        while not hb_stop.wait(2.0):
            try:
                # ★ 沿用当前阶段，别把「提取音频…」盖成「识别中…」
                _pub(cfg, state=_cur["state"], timeline=tl_name,
                     media=base, pct=_cur["pct"])
            except Exception:
                pass

    # ★ 1.3.6.4：逐字时间线（绝对时间）。新识别从 stats 里取，命中缓存从
    #   缓存里取 —— 两条路都必须有，否则同一素材跑两次结果不一样。
    words_abs = []
    if hit is not None:
        blocks = hit["blocks"]
        words_abs = hit.get("words") or []
        log("  命中识别缓存%s" % ("，按官方结构重新对齐"
                                 if chain else "，直接写入（省掉一次识别）"))
    else:
        hb = threading.Thread(target=_hb_loop, daemon=True)
        hb.start()
        try:
            blocks = worker.transcribe(mpath, on_progress=on_prog,
                                       on_stage=on_stage,
                                       on_batch=on_batch,
                                       # ★ 1.3.6.4：链式路径要逐字时间，短片段
                                       #   也必须对齐（见 Engine._need_align）。
                                       need_words=bool(chain))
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
            # ★ 必须区分"这段没声音"和"所有片段都识别失败"。
            #   引擎把失败段数算在 stats["failed"] 里。以前 stats 被丢掉，
            #   守护只看到 blocks 为空 → 一律记成"无语音（EMPTY）"，
            #   而 EMPTY 在下一轮被 _needs_work 判成"已跳过" →
            #   这条素材【永远不再重试】，一次 CUDA OOM 就能让它永久没有字幕。
            st = getattr(worker, "last_stats", None) or {}
            failed = int(st.get("failed") or 0)
            if failed:
                err = str(st.get("first_error") or "识别失败")
                log("  %d 段识别失败（%s）：本轮不算无语音，走失败退避重试"
                    % (failed, err[:140]))
                if ph:
                    _clear_placeholder(media)
                _LAST_FAIL[0] = "识别失败：%s" % err
                notify.notify("fail", cfg, media, base, "识别失败：%s" % err)
                _pub(cfg, state="识别失败", timeline=tl_name, media=base, pct=0)
                return False
            log("  没有识别到字幕，记为无语音（不再重试）")
            if ph:
                _clear_placeholder(media)
            _save_state(mpath, "EMPTY", 0, _cfg_sig(cfg))
            _pub(cfg, state="无语音", timeline=tl_name, media=base, pct=0)
            return "empty"
        words_abs = (getattr(worker, "last_stats", None) or {}).get("words") or []
        _cache_put(key, blocks, words_abs)

    # ★ 纠正词典：识别之后、建 doc / 对齐官方结构之前。
    #   只换字，时间轴、段边界、词槽全不动；两种模式和 SRT 导出都吃到。
    blocks = _fix_dict(blocks, cfg)

    # ★ AI 校正：词典之后、建 doc / 对齐之前。同样是只换字。
    #   没配 key、超时、闸门不过 → 回落词典结果，绝不阻塞出片。
    if cfg.get("ai_fix"):
        blocks, arep = _ai_fix(blocks, cfg)
        if arep:
            log("  AI 校正：%s" % arep)

    base_frame = _clip_start_frame(media, fps, df)
    if not chain:
        doc = None
        try:
            old_doc = media.GetTranscription() or {}
        except Exception:
            old_doc = {}
        if (old_doc.get("segments") or []):
            # 已有转录（官方或之前写入）：能借官方段边界/说话人/词级时间就借结构，
            # 只替换文字；结构不可用时才退回按我们的识别块重新分段。
            aligned, cerr = _chain_doc(media, blocks, fps, cfg,
                                       words_abs=words_abs, mpath=mpath,
                                       drop_frame=df)
            if aligned is not None:
                doc = aligned
                log("  [结构] 已有转录 → 按官方结构替换文字（%s）" % cerr)
            else:
                log("  [结构] 已有转录结构不可用（%s）→ 退回重新分段" % cerr)
        if doc is None:
            doc = TR.build_doc(
                _source_time_cues(blocks, fps), fps,
                language=TR.doc_language(cfg.get("asr_lang")),
                strip_punct=bool(cfg.get("strip_punct")),
                base_frame=base_frame, drop_frame=df)
        else:
            doc = TR.format_doc_tc(doc, fps, df)

    # ★ 官方任务在跑：变更类调用会被拒，先缓存，等它结束再写
    if job_running or _native_job(proj)[1]:
        log("  官方任务在跑：结果已缓存，等它结束再写入")
        _pub(cfg, state="已预识别，等官方任务结束", timeline=tl_name,
             media=base, pct=100)
        return "deferred"

    if chain:
        # 原生转录：官方结构已稳定，把文字对齐进去（不重新分段）
        _pub(cfg, state="对齐官方结构…", timeline=tl_name, media=base, pct=100)
        doc, cerr = _chain_doc(media, blocks, fps, cfg, words_abs=words_abs,
                               mpath=mpath, drop_frame=df)
        if doc is None:
            # ★ 日志说清「没写」而不是「失败」：结构不可用是故意不写。
            #   面板状态串保持原样 —— 面板靠它判断终态，改字要同步改契约。
            log("  原生转录未写入，保留官方原文：%s" % cerr)
            _LAST_FAIL[0] = "对齐失败：%s" % cerr
            notify.notify("fail", cfg, media, base, cerr)
            _pub(cfg, state="对齐失败，保留官方原文", timeline=tl_name,
                 media=base, pct=0)
            return False
        doc = TR.format_doc_tc(doc, fps, df)
        log("  原生转录：%s" % cerr)

    mp = proj.GetMediaPool()
    tl = tl_obj      # 监视文件夹里的素材可能不在时间线上（tl=None 时只写素材级）
    # ★ 面板上「导回字幕」正在写同一个转录：这一轮让路。
    #   两个进程同时 SetTranscription，谁后写谁覆盖，结果不可预期。
    #   返回 "paused" 而不是失败：指纹没变，下一轮自然还会再试。
    if os.path.exists(PAUSE_FILE):
        log("  面板任务正在写转录，本轮让路（下一轮再看）")
        _pub(cfg, state="等面板任务结束", timeline=tl_name, media=base, pct=100)
        return "paused"
    bak = os.path.join(STATE_DIR, os.path.basename(mpath))
    _pub(cfg, state="写入中…", timeline=tl_name, media=base, pct=100)
    res = worker.apply(mp, tl, doc, fps, media=media, backup_key=bak,
                       drop_frame=df)
    if not res.get("ok"):
        if _native_job(proj)[1]:
            log("  写入被官方任务挡住：结果已缓存，等它结束再写")
            _pub(cfg, state="已预识别，等官方任务结束", timeline=tl_name,
                 media=base, pct=100)
            return "deferred"
        log("  写入失败：%s" % res.get("err"))
        _LAST_FAIL[0] = str(res.get("err") or "写入失败")
        if ph:
            _clear_placeholder(media)
        notify.notify("fail", cfg, media, base, res.get("err") or "写入失败")
        return False
    fp, segs = _fp(media.GetTranscription() or {})
    # ★ 官方「转写」可能刚好在我们写入之后才落盘，把我们的覆盖掉。
    #   但 Resolve 一定会重新分段（364 段→39 段）、加 "(...)" 空隙标记，
    #   所以不能拿"指纹相同"判断，只能比对**文字内容**（去掉标点后前 24 字）。
    time.sleep(1.5)
    cur2 = media.GetTranscription() or {}
    if not _same_text(doc, cur2):
        log("  写入被覆盖，重写一次")
        res = worker.apply(mp, tl, doc, fps, media=media, backup_key=bak,
                       drop_frame=df)
        time.sleep(1.0)
        cur2 = media.GetTranscription() or {}
    fp2, segs2 = _fp(cur2)
    _save_state(mpath, fp2, segs2, _cfg_sig(cfg), tr=cur2)
    _CHAIN.pop(mpath, None)         # 写完了：下次要重做时重新计"等官方"的计时
    _FAIL.pop(mpath, None)          # 成功就清掉失败计数
    log("  写入成功：%d 段 / %d 词（指纹 %s）" % (res["segments"], res["words"], fp2))
    # ★ #6：写入后结构衰减。Resolve 会自己重排，这里量一下"借来的结构还剩多少"。
    try:
        mm = TR.measure_struct(doc, cur2, fps)
        dseg = mm["w_segs"] - mm["r_segs"]
        log("  [结构] 写入 %d 段/%d 词 → 回读 %d 段/%d 词"
            "（段合并 %d、Resolve 补静音段 %d、说话人存活 %d、冲突 %d）"
            % (mm["w_segs"], mm["w_words"], mm["r_segs"], mm["r_words"],
               max(0, dseg), max(0, -dseg), mm["spk_alive"], mm["spk_clash"]))
        if dseg > 0:
            log("  [结构] 注：Resolve 会合并段间空隙 <1 秒的相邻段（它自己的官方转录"
                "也是这个粒度），所以回读段数会比写入少；文字与时间轴不受影响")
        if mm["spk_clash"] > 0:
            log("  [结构] ⚠ %d 段合并后跨了多个说话人，标签归属不可靠"
                % mm["spk_clash"])
    except Exception as e:
        log("  [结构] 衰减度量失败（不影响写入）：%s: %s"
            % (type(e).__name__, e))
    nchars = sum(len(s.get("text") or "") for s in (doc.get("segments") or []))
    notify.notify("done", cfg, media, base, "%d 段 / %d 字" % (res["segments"], nchars))
    # 可选：SRT 跟原视频放一起；失败不影响转录
    #   ★ 标点策略跟转录正文保持一致：strip_punct 打开 → 全去（老行为）；
    #     关掉 → 保留标点，只去句号（选项 B，见 chain_align.DROP_PUNCT）。
    _sp = bool(cfg.get("strip_punct", False))

    def _srt_txt(t):
        return TR.strip_punctuation(t) if _sp else CHAIN.clean_out(t)

    if cfg.get("srt_export", True):
        # ★ SRT 从【真正写进 Resolve 的那份 doc】出，不再从 blocks 出：
        #   borrow 模式下 doc 的段边界用的是官方时间码，blocks 是识别器自己的
        #   块；两边各写一份会出现「SRT 和转录不是同一份字幕」。
        #   非语音段（"(...)" / "(Music)"）与空文本不进 SRT。
        # ★ 长段拆成标准短行 —— 见 _srt_cues_from_doc()。
        cues = _srt_cues_from_doc(doc, fps, int(cfg.get("chars") or 12),
                                  _srt_txt, base_frame=base_frame)
        try:
            import asr_engine as _E
            srt_path = os.path.splitext(mpath)[0] + ".srt"
            _E.write_srt(cues, srt_path)
            log("  SRT：%s（%d 条，与转录同一份）" % (srt_path, len(cues)))
        except Exception as e:
            # 原视频目录不可写（只读盘/网络盘）→ 退回项目 output 目录
            try:
                import asr_engine as _E
                srt_path = os.path.join(ROOT, "output",
                                        os.path.splitext(os.path.basename(mpath))[0] + ".srt")
                os.makedirs(os.path.dirname(srt_path), exist_ok=True)
                _E.write_srt(cues, srt_path)
                log("  SRT（原目录不可写，改放这里）：%s（%d 条，与转录同一份）"
                    % (srt_path, len(cues)))
            except Exception as e2:
                log("  写 SRT 失败（不影响转录）：%s / %s" % (e, e2))
    # ★ 面板重绘统一放到本轮全部写完之后做一次（见 run_once 末尾），
    #   免得一轮写多个素材时页面来回跳。
    return True


def _srt_cues_from_doc(doc, fps, max_chars=12, clean=None, base_frame=0):
    """doc → SRT 的 [(开始秒, 结束秒, 文字), ...]：标准短行。

    ★ 为什么不能照抄 doc 的段：链式模式下 doc 的段是【官方转录结构】，
      官方一段可能几十秒、一百多字（实测 31 秒 / 130 字），
      直接写成一条根本不像字幕文件。
    ★ 拆法：用 doc 段自带的词槽（官方逐词时间，已铺到我们的文字上），
      断点落在词边界、时间取真实词时间 —— 和第三方字幕工具一个路子。
      没有词槽时退回按字数比例摊。
    ★ 文字一个都不改：先在【原文】上切行，切完再按标点策略洗每一行。
      反过来（先洗标点再切）会掉字：实测行首的逗号会被吃掉，
      「这挺好，就定下来了」变成「这挺好就定下来了」。
      实测同一份 doc，新旧两种写法拼起来的文字逐字一致（496 字 = 496 字）。
    """
    import asr_engine as _E
    if clean is None:
        clean = CHAIN.clean_out
    # ★ Start TC 非零：doc 的时间码是素材源时间（从 Start TC 起算），
    #   而伴随原视频的 SRT 要 0 基（从文件开头算），这里统一减掉基准。
    #   若 doc 实际是 0 基（首条比基准还小），不减，避免出现负时间。
    segs = doc.get("segments") or []
    base_s = _TC.frame_to_seconds(base_frame or 0, fps)
    if base_s > 0:
        try:
            first_seg = min(CHAIN.tc2s(s["start"], fps) for s in segs
                            if not CHAIN.is_placeholder(s.get("text"))
                            and s.get("start"))
        except Exception:
            first_seg = None
        if first_seg is not None and first_seg < base_s:
            base_s = 0.0
    cues = []
    for s in segs:
        if CHAIN.is_placeholder(s.get("text")):
            continue
        raw = s.get("text") or ""
        if not raw:
            continue
        try:
            st = CHAIN.tc2s(s["start"], fps) - base_s
            en = CHAIN.tc2s(s["end"], fps) - base_s
        except Exception:
            continue
        wrel = []
        for w in (s.get("words") or []):
            try:
                a = CHAIN.tc2s(w["start"], fps) - base_s - st
                b = CHAIN.tc2s(w["end"], fps) - base_s - st
            except Exception:
                continue                    # 官方没给词时间 → 跳过
            wrel.append((w.get("text") or "", a, b))
        try:
            pieces = _E.srt_cues_from_text(raw, st, en, wrel, max_chars)
        except Exception as e:
            log("  SRT 拆行失败（%s: %s），本段按原样写" % (type(e).__name__, e))
            pieces = [(st, en, raw)]
        for (a, b, tx) in pieces:
            t = clean(tx)
            if not t:
                continue
            cues.append((a, b, t))
    return cues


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


_CAP_WARNED = [""]
_SUBTITLE_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".sub", ".lrc", ".sbv")


def _is_subtitle_path(path):
    return os.path.splitext(str(path or ""))[1].lower() in _SUBTITLE_EXTS


def _check_resolve_caps(rs):
    """前置能力检查 → (可用?, 原因)。免费版/过旧版本提前拦住，不白跑 ASR。"""
    is_studio = getattr(rs, "IsStudio", None)
    if callable(is_studio):
        try:
            studio = bool(is_studio())
        except Exception:
            studio = True
        if not studio:
            return False, "需要 DaVinci Resolve Studio（免费版不支持写转录）"
    gv = getattr(rs, "GetVersionString", None)
    ver = ""
    if callable(gv):
        try:
            ver = str(gv() or "").strip()
        except Exception:
            ver = ""
    if ver:
        m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", ver)
        if m:
            tup = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
            if tup < (21, 1, 2):
                return False, "Resolve 版本过旧（%s）：写转录需要 21.1.2 以上" % ver
    return True, ""


def run_once(rs, worker, cfg, adopt=False):
    """只处理媒体池「监视文件夹」；时间线上的素材一概不动。

    规则：
      · 放进文件夹 = 允许转录；移出文件夹且还没转录 = 不再转录
      · 文件夹不存在会自动创建并保存（保证每个新工程都有）
    """
    ok_cap, cap_msg = _check_resolve_caps(rs)
    if not ok_cap:
        if _CAP_WARNED[0] != cap_msg:
            _CAP_WARNED[0] = cap_msg
            log("环境不满足：%s" % cap_msg)
        return 0, 0, {"state": cap_msg}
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

    # ★ 说话人检测：时间线模式（模式二 · 原生转录）必须开着，我们继承的正是
    #   官方开着检测算出来的标签，关了就没标签可继承。
    #    文件夹模式仍按老逻辑关掉，否则官方转录会覆盖我们写进素材的转录
    #    （实测 2 秒覆盖）。
    if mode_native:
        _restore_speaker_detection(proj)
    else:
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
    if mode_folder:
        # 排除导入的 SRT/VTT 等字幕文件：它们不是音视频素材，不能拿去识别
        items = [(mi, p) for mi, p in items if not _is_subtitle_path(p)]
    watch_n = len(items)

    seen, todo = set(), []
    last_media, last_state = "", ""

    def consider(mi, path, tl_obj, fps_use, empty_ok, source="", chain=False,
                 skip_uids=None):
        """判定一条素材要不要做。empty_ok=False 时，没有转录的先留着等官方。"""
        nonlocal last_media, last_state
        try:
            uid = mi.GetUniqueId() or mi.GetName()
        except Exception:
            uid = path
        if skip_uids and uid in skip_uids:
            return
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
        if not need:
            # 不需要做：清掉旧的"等官方"计时，免得下次重做时拿旧 first 立刻超时
            _CHAIN.pop(path, None)
        if adopt and not need:
            cur = mi.GetTranscription() or {}
            fpa, sega = _fp(cur)
            _save_state(path, fpa, sega, _cfg_sig(cfg), tr=cur)
            log("素材 %s → 接管（记为我们的）" % os.path.basename(path))
            return
        if adopt and need:
            cur = mi.GetTranscription() or {}
            if (cur.get("segments") or []):
                fpa, sega = _fp(cur)
                _save_state(path, fpa, sega, _cfg_sig(cfg), tr=cur)
                log("素材 %s → 接管现有转录" % os.path.basename(path))
                return
        if need and chain:
            # 原生转录：有官方转录还不够，得等它写完（字数连续 N 轮不变）
            ok, cwhy = _chain_ready(mi, path, cfg, proj=proj)
            if not ok:
                log("素材 %s → %s" % (os.path.basename(path), cwhy))
                last_media, last_state = os.path.basename(path), cwhy
                return
            why = cwhy
        elif not empty_ok and why.startswith("还没有转录"):
            log("素材 %s → 还没官方转录，等它跑完（原生转录要等官方先转）"
                % os.path.basename(path))
            last_media, last_state = os.path.basename(path), "等官方转写"
            return
        # ★ 失败退避：上一次写入失败就别每轮重试（否则日志和弹窗一起刷屏）
        if need:
            skip, sreason = _fail_gate(path, cfg)
            if skip:
                log("素材 %s → %s" % (os.path.basename(path), sreason))
                last_media, last_state = os.path.basename(path), sreason
                return
        base = os.path.basename(path)
        # 稳态（已替换 / 已就绪）每轮轮询都会成立一次，同一句别每 10 秒刷一遍，
        # 否则面板的日志框里全是重复行，真出事的那几行反而被冲走。
        if need or why != last_state or base != last_media:
            log("素材 %s → %s" % (base, why))
        last_media, last_state = base, why
        if need:
            todo.append((len(todo), mi, path, fps_use, tl_obj, why, chain))

    clips_chain = (TR.all_timeline_clips(tl)
                   if (mode_native and tl is not None) else [])
    tl_uids = set()
    for c in clips_chain:
        try:
            mi0 = c["item"].GetMediaPoolItem()
            if mi0 is not None:
                tl_uids.add(mi0.GetUniqueId() or mi0.GetName())
        except Exception:
            pass

    # ① 文件夹模式：放进去就转（空转录也转）
    #    两个模式同时开时，已在当前时间线上的素材交给原生链处理，这里跳过，
    #    避免文件夹模式先用我们的分段覆盖掉官方结构/说话人。
    if mode_folder:
        for mi, path in items:
            consider(mi, path, None, _media_fps(mi), True, "folder",
                     skip_uids=tl_uids or None)

    # ② 时间线模式 = 模式二 · 原生转录（唯一实现）：
    #    让官方先跑完，我们只换文字。旧的「预写」路径已永久下线 ——
    #    预写会让官方看到"已有转录"而不启动，段边界、说话人、逐词时间全拿不到。
    #    时间码按时间线帧率解析/生成（Resolve 转录时间码随工程/时间线帧率），
    #    不再按素材帧率 —— 素材与时间线帧率不同时那样会整体偏移。
    if mode_native and tl is not None:
        tl_fps = resolve_io.timeline_fps(tl)
        for c in clips_chain:
            try:
                mi = c["item"].GetMediaPoolItem()
                path = mi.GetClipProperty("File Path") or "" if mi else ""
            except Exception:
                continue
            if mi is None:
                continue
            consider(mi, path, tl, tl_fps, False, "chain", chain=True)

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
    for qi, (seq, mi, path, fps_use, tl_obj, why, is_chain) in enumerate(todo, 1):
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
                    why=why, job_running=jrun, chain=is_chain)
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
        elif st == "paused":
            last_state = "等面板任务结束"
        elif st == "empty":
            last_state = "无语音"
        elif st == "stopped":
            last_state = "已停止"
            break
        else:
            last_state = "写入失败"
            _fail_note(path, cfg, _LAST_FAIL[0])
    if need_refresh:
        how = _force_refresh(rs, cfg)
        if how != "none":
            log("已触发面板刷新（%s）" % how)
    # 通知收尾：批量模式下攒到现在只弹一次（单个素材时在 do_one 里已弹过）
    notify.flush(cfg)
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
    # ★ 状态文件只允许 _pub 写：字段集恒定，面板才不会把「字段缺了」误当成
    #   「守护不支持这个开关」。以前这里直接 write_status 少写了 ai_fix，
    #   面板读到状态就显示"本机守护进程不支持：AI 校正"（真机实测）。
    _pub(cfg, state="启动中", timeline="", media="")
    _LAST_WHY = ""            # 上一次"连不上"的原因，用于避免重复刷同样的详细日志
    while True:
        cfg = load_cfg()          # ★ 每轮重读：UI 改设置立即生效
        cfg = _apply_ui_toggle(cfg)
        # ★ 换了识别模型 / 对齐器设备 → 重建后端（否则新设置不生效）
        try:
            worker.sync_backend(cfg)
        except Exception as e:
            log("重建后端失败：%s: %s" % (type(e).__name__, e))
        if os.path.exists(STOP_FILE):
            log("发现 STOP 文件，退出")
            # ★ 把闩拔掉再退：否则这个残留的 STOP 会让下一次启动秒退
            #   （面板的「启动」会自己删，但开机自启 / 手动启动不会删）
            try:
                os.remove(STOP_FILE)
            except OSError:
                pass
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
        # ★ 同上：走 _pub，保证 status.lua 的字段集恒定（ai_fix 等不能漏，
        #   漏了面板就会把对应开关藏起来，还写"本机守护进程不支持"）
        _pub(cfg,
              timeline=info.get("timeline", ""),
              media=info.get("media", ""),
              state=info.get("state", ""),
              watch=int(info.get("watch") or 0),
              watch_name=str(info.get("watch_name") or cfg.get("watch_folder") or ""),
              job=str(info.get("job") or _JOB.get("status") or ""),
              queue=int(info.get("queue") or 0),
              qi=int(info.get("qi") or 0))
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
