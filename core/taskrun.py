# -*- coding: utf-8 -*-
"""面板上的「导出字幕 / 导回字幕 / 编辑词典」后台任务。

为什么不让面板直接跑 srt_roundtrip.py
--------------------------------------
面板（Lua）能 os.execute，但 python.exe 是控制台程序：从面板里起会闪一个黑窗，
输出还没人看得见。所以这里统一成一个入口，做三件事：

1. 干活前放 state\\pause，让守护这一轮**别写转录**——它和导回会抢同一个
   SetTranscription，谁后写谁覆盖；
2. 干活；
3. 把结果写 state\\task.json，面板每秒读一次显示在日志行里。

导回为什么分两步
----------------
`--auto` 取的是「最新的一份 srt」。桌面上要是还躺着别的 srt，很可能拿错文件
写进时间线，而写错是覆盖式的、不可撤销。所以先 `preview` 把「将导回哪份、
几条、什么时候改的」摆到面板上，用户点「确认导回」才真写。

命令
----
    taskrun.py export     导当前时间线的文字 → 视频旁的 <素材>.txt
    taskrun.py preview    只看会导回哪份，不写任何东西
    taskrun.py apply      按 preview 的结果写回 Resolve
    taskrun.py dict       打开纠正词典（不阻塞，改完保存即生效）
    taskrun.py aicfg      把面板填的接口/模型/Key 合并进 AI校正.json
    taskrun.py aitest     发一条最小请求，验接口通不通

状态字段（state\\task.json）
    state   running / ok / error / preview
    msg     给人看的一句话
    srt     涉及的文件（有就填）
    media   素材名（有就填）
    cues    条数（有就填）
    t       写时刻
"""
import io
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

STATE_DIR = os.path.join(ROOT, "state")
TASK_FILE = os.path.join(STATE_DIR, "task.json")
STATUS_FILE = os.path.join(STATE_DIR, "status.lua")
PAUSE_FILE = os.path.join(STATE_DIR, "pause")
LAST_TXT = os.path.join(STATE_DIR, "last_txt.json")   # 上次导出的清单路径
LOG_FILE = os.path.join(ROOT, "logs", "daemon.log")
AI_CFG = os.path.join(ROOT, "AI校正.json")
AI_SET = os.path.join(STATE_DIR, "ai_cfg.set")      # 面板填的值先落这里
SRT_DIR = os.path.join(ROOT, "output", "字幕")
DICT_FILE = os.path.join(ROOT, "纠正词典.txt")

PREVIEW_TTL = 600          # preview 结果 10 分钟内可以直接「确认导回」
BUSY_WORDS = ("识别", "写入", "官方转写", "等待官方", "对齐")
# ★ 终态：这些状态说明守护这一轮【已经结束】，不该再等它。
#   以前只做子串判断，"已写入"里含"写入" → 每次面板任务都白等满 25 秒
#   （面板的 is_busy 有同一个毛病，一起改了）。
IDLE_STATES = ("", "已写入", "写入失败", "官方已转写", "官方未产出转录",
               "对齐失败，保留官方原文", "无语音", "已停止", "待命")
IDLE_PREFIX = ("已放弃", "上次失败", "对齐失败", "写入失败", "异常：")


def _is_busy(state):
    """守护现在是不是在干活。终态一律算"不忙"。"""
    s = str(state or "")
    if s in IDLE_STATES:
        return False
    for p in IDLE_PREFIX:
        if s.startswith(p):
            return False
    return any(w in s for w in BUSY_WORDS)


# ---------------------------------------------------------------- 结果文件

def _dump(obj):
    """原子写 task.json：面板可能正在读，不能让它读到半截。"""
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = TASK_FILE + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, TASK_FILE)
    except OSError:
        pass


def _pub(state, msg, **kw):
    obj = {"state": state, "msg": msg, "t": int(time.time())}
    obj.update(kw)
    _dump(obj)


def _read_task():
    try:
        with io.open(TASK_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- 让守护让路

def _status():
    d = {}
    try:
        with io.open(STATUS_FILE, encoding="utf-8") as f:
            for line in f:
                k, _, v = line.rstrip("\n").partition("=")
                if k:
                    d[k.strip()] = v
    except OSError:
        pass
    return d


def _wait_idle(limit=25):
    """等守护这一轮做完（它可能正卡在 SetTranscription 里）。

    读的是守护自己写的 status.lua：状态里带「识别/写入/官方转写」就还在忙。
    守护没在跑（没有 status 或心跳很旧）时立刻返回 —— 没有对手就不用等。
    """
    t0 = time.time()
    while time.time() - t0 < limit:
        st = _status()
        if not st:
            return True
        age = int(time.time()) - int(st.get("t") or 0)
        alive = (st.get("running") or "0") == "1" and age <= max(6, int(st.get("check_sec") or 10) * 3)
        if not alive:
            return True
        if not _is_busy(st.get("state")):
            return True
        time.sleep(0.4)
    return False


class _Pause(object):
    """任务期间让守护跳过写入。退出时一定删掉，否则守护会一直不干活。"""

    def __enter__(self):
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with io.open(PAUSE_FILE, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        except OSError:
            pass
        idle = _wait_idle()
        if idle:
            time.sleep(0.6)     # 守护已经空转：再给它一个轮询间隙看到 pause
        return self

    def __exit__(self, *a):
        try:
            os.remove(PAUSE_FILE)
        except OSError:
            pass
        return False


# ---------------------------------------------------------------- 小工具

def _cues_of(srt):
    """数 srt 里有多少条（空行分隔的块里，第 2 行是时间码那种）。"""
    try:
        with io.open(srt, encoding="utf-8-sig") as f:
            raw = f.read()
    except OSError:
        return 0
    n = 0
    for block in re.split(r"\r?\n\r?\n", raw.strip()):
        lines = [x for x in block.splitlines() if x.strip()]
        if len(lines) >= 2 and "-->" in lines[1]:
            n += 1
    return n


def _media_of(srt):
    """伴生文件里的 source 才是素材真名（22.srt 的素材可能叫 22.mp4）。"""
    try:
        with io.open(srt + ".speakers.json", encoding="utf-8") as f:
            d = json.load(f)
        src = str(d.get("source") or "").strip()
        if src:
            return src
    except (OSError, ValueError):
        pass
    return os.path.basename(srt)[:-4]


def _stamp(t):
    return time.strftime("%H:%M", time.localtime(t))


def _logline(msg):
    """往守护日志里记一行（和守护自己写的格式一致，方便一起看）。

    面板任务是独立的 pythonw 进程，看不到控制台，所以"导出成功"这件事只能
    落在日志里，出问题时才有据可查。
    """
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with io.open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def _cfg(name):
    try:
        with io.open(os.path.join(ROOT, name), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def open_text(path):
    """把文本文件直接打开给人看/改。

    点「导出文字」的人，下一步就是改字，所以导出完立刻把清单摊在屏幕上，
    省掉「自己去文件夹里翻」这一趟。优先走系统关联程序（装了 VSCode / Sublime
    的人会用自己顺手的编辑器），弹出失败再退回记事本。

    返回 True 表示已经叫起了打开动作（不保证窗口真的画出来了）。
    """
    if not path or not os.path.exists(path):
        return False
    try:
        os.startfile(path)                      # 只有 Windows 有
        return True
    except (AttributeError, OSError):
        pass
    try:
        subprocess.Popen(["notepad.exe", path])
        return True
    except Exception:
        return False


def _strip_on():
    """「去除标点」是不是勾着。

    面板勾选会先落一个 state\\strip.set，由守护消费后写进 config.json。
    守护没在跑时这个 .set 还留着，所以先看它、再看配置，保证面板一勾就生效。
    这里只读不删 —— 删了守护就收不到这次点击了。
    """
    p = os.path.join(STATE_DIR, "strip.set")
    try:
        if os.path.exists(p):
            with io.open(p, encoding="utf-8") as f:
                return f.read().strip() not in ("0", "", "false", "False")
    except OSError:
        pass
    return bool(_cfg("config.json").get("strip_punct", False))


def _numbering():
    """清单带不带编号：AI校正.json 的 manual_numbering，默认带。"""
    return bool(_cfg("AI校正.json").get("manual_numbering", True))


# ---------------------------------------------------------------- 三个任务

def do_export():
    """导出文字清单（.ai.txt）。srt 由守护在写入转录时自动出，这里不重复导。"""
    _pub("running", "正在读 Resolve 转录…")
    try:
        import srt_roundtrip as SR
        import aifix
    except Exception as e:
        _pub("error", "加载模块失败：%s" % e)
        return 1
    with _Pause():
        try:
            rows = SR.export_from_resolve(timeline=True, quiet=True)
        except SystemExit as e:
            _pub("error", str(e) or "导出失败")
            return 1
        except Exception as e:
            _pub("error", "导出失败：%s: %s" % (type(e).__name__, e))
            return 1
    if not rows:
        _pub("error", "没有导出任何文件")
        return 1
    srt, _side, _n, nm = rows[0]
    try:
        # 开关勾着：先把 srt 的文字也去掉标点，保证 srt / txt 是同一套文字
        if _strip_on():
            aifix.strip_srt_text(srt)
        cues = aifix.parse_raw(srt)
        segs = [{"text": c["text"]} for c in cues]
        text = aifix.build_list(segs, nm, plain=not _numbering(), strip=False)
        txt = aifix.list_path(nm, text)
        with io.open(txt, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(text)
        copied = aifix._to_clipboard(text)
    except Exception as e:
        _pub("error", "生成清单失败：%s: %s" % (type(e).__name__, e), srt=srt)
        return 1
    n = len(segs)
    try:
        with io.open(LAST_TXT, "w", encoding="utf-8") as f:
            json.dump({"txt": txt, "srt": srt, "media": nm, "cues": n}, f,
                      ensure_ascii=False)
    except OSError:
        pass
    _logline("面板导出文字：%s（%d 条）→ %s" % (os.path.basename(txt), n, txt))
    # 导出完直接把清单打开：面板上点「导出文字」的人，下一步就是改这份稿子
    opened = open_text(txt)
    extra = ""
    if len(rows) > 1:
        # 多素材时间线：面板一次只生成一份清单（last_txt 只记一条），
        # 提示里必须说清楚只导了第 1 个，否则用户会以为其余素材也导出了。
        extra = "（时间线上共 %d 个素材，本次仅导出第 1 个「%s」）" % (len(rows), nm)
    tail = ("（已打开）" if opened else "") + ("" if not copied else "（已复制）")
    _pub("ok", "已导出 %d 条 → %s%s%s"
         % (n, os.path.basename(txt), tail, extra),
         txt=txt, srt=srt, media=nm, cues=n, opened=opened)
    return 0


def _txt_pair():
    """→ (txt, srt)：上次导出的那份清单，和它的时间码来源。

    清单现在跟视频放一起，位置不固定，所以导出时把路径记进 state\\last_txt.json，
    导回直接读它，不去满盘找。
    """
    try:
        with io.open(LAST_TXT, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        raise SystemExit("还没有清单。先点「导出文字」。")
    txt = str(d.get("txt") or "")
    srt = str(d.get("srt") or "")
    if not txt or not os.path.exists(txt):
        raise SystemExit("清单不在了：%s（重新点「导出文字」）" % txt)
    if not srt or not os.path.exists(srt):
        raise SystemExit("找不到清单对应的时间码文件：%s" % srt)
    return txt, srt


def do_preview():
    try:
        import aifix
    except Exception as e:
        _pub("error", "加载 aifix 失败：%s" % e)
        return 1
    try:
        txt, srt = _txt_pair()
    except SystemExit as e:
        _pub("error", str(e) or "没有可导回的清单")
        return 1
    try:
        cues = aifix.parse_raw(srt)
        # ★ 用 aifix._read_text：它会依次试 utf-8-sig / utf-8 / gbk。
        #   面板这里以前只认 utf-8-sig —— 用户拿记事本把清单另存成
        #   ANSI(GBK)（Windows 记事本的默认）就读不出来，整条往返走不通。
        raw = aifix._read_text(txt)
        rows, err, _num = aifix._parse_list(raw)
    except Exception as e:
        _pub("error", "读清单失败：%s: %s" % (type(e).__name__, e))
        return 1
    if err:
        _pub("error", "清单读不了：%s" % err, txt=txt, srt=srt)
        return 1
    got = dict(rows)
    lack = [c["idx"] for c in cues if c["idx"] not in got]
    if lack or len(rows) != len(cues):
        _pub("error", "条数对不上：字幕 %d 条 / 清单 %d 行%s"
             % (len(cues), len(rows),
                ("，缺 " + "、".join(str(i) for i in lack[:8])) if lack else ""),
             txt=txt, srt=srt)
        return 1
    changed = []
    for c in cues:
        old = (got.get(c["idx"]) or "").replace("\n", " ").strip()
        new = c["text"].strip()
        if old != new:
            changed.append((c["idx"], old, new))
    diff = len(changed)
    media = _media_of(srt)
    msg = "将导回 %s · %d 条 · 改于 %s" % (
        os.path.basename(txt), len(cues), _stamp(os.path.getmtime(txt)))
    msg += ("（改了 %d 条）" % diff) if diff else "（未改动）"
    # ★ 把改动的条目摆出来（最多 5 条）：面板这边的人工闸只有这一行信息，
    #   只给个数字的话，用户没法判断自己是不是改错了行。
    #   用"；"分隔而不是换行 —— 面板是在一个单行标签里显示它的。
    for idx, old, new in changed[:5]:
        msg += "；%d: %s→%s" % (idx, old[:12] or "（空）", new[:12] or "（空）")
    if diff > 5:
        msg += "；…还有 %d 条" % (diff - 5)
    _pub("preview", msg, txt=txt, srt=srt, media=media, cues=len(cues))
    return 0


def do_apply():
    prev = _read_task()
    txt = str(prev.get("txt") or "")
    fresh = (prev.get("state") == "preview"
             and txt and os.path.exists(txt)
             and time.time() - int(prev.get("t") or 0) <= PREVIEW_TTL)
    if not fresh:
        rc = do_preview()
        if rc:
            return rc
        _pub("error", "请先看「将导回」那一行，再点一次确认")
        return 1

    try:
        import srt_roundtrip as SR
        import aifix
    except Exception as e:
        _pub("error", "加载模块失败：%s" % e)
        return 1
    srt = str(prev.get("srt") or (txt[:-len(".ai.txt")] + ".srt"))
    media = str(prev.get("media") or _media_of(srt))
    n = int(prev.get("cues") or 0)
    _pub("running", "正在写回 %s…" % os.path.basename(txt), txt=txt, srt=srt, media=media)
    with _Pause():
        try:
            # ★ max_ratio 要用用户配的值：以前这里不传，
            #   rebuild_from_list 永远用默认 0.5 —— 用户在 AI校正.json 里
            #   调过的"改动幅度上限"在面板这条路上根本不生效。
            out_srt, changed, bad, moved = aifix.rebuild_from_list(
                srt, txt, strip=_strip_on(),
                max_ratio=float(aifix.load_cfg().get("max_ratio", 0.5)))
            doc, rep = SR.import_srt(out_srt, out_srt + ".speakers.json", None,
                                     out_srt[:-4] + ".doc.json")
            ok = SR.apply_to_resolve(doc, media, rep["fps"], refresh_state=True)
        except SystemExit as e:
            _pub("error", str(e) or "导回失败", txt=txt, srt=srt, media=media)
            return 1
        except ValueError as e:
            _pub("error", str(e), txt=txt, srt=srt, media=media)
            return 1
        except Exception as e:
            _pub("error", "导回失败：%s: %s" % (type(e).__name__, e),
                 txt=txt, srt=srt, media=media)
            return 1
    if not ok:
        _pub("error", "写回 Resolve 失败（素材 %s 可能不在媒体池/时间线）" % media,
             txt=txt, srt=srt, media=media)
        return 1
    note = "" if not bad else "，%d 条没过闸按原文" % len(bad)
    if moved:
        note += "，%d 处段首标点已归位" % moved
    _pub("ok", "已导回 %s · 改 %d 条 → %s%s"
         % (os.path.basename(txt), len(changed), media, note),
         txt=txt, srt=srt, media=media, cues=n or len(changed))
    return 0


def do_dict():
    """打开纠正词典。文件不在就按模板建一份空的 —— 免得第一次点就吃一个错。"""
    try:
        import textfix
        path, created = textfix.ensure(DICT_FILE)
    except Exception as e:
        _pub("error", "准备词典文件失败：%s: %s" % (type(e).__name__, e))
        return 1
    if not os.path.exists(path):
        _pub("error", "找不到词典文件：%s" % path)
        return 1
    if not open_text(path):
        _pub("error", "打开词典失败：%s（可手动双击这个文件）" % path)
        return 1
    if created:
        _pub("ok", "已新建纠正词典并打开，写一行「错 = 对」保存即可")
    else:
        _pub("ok", "已打开纠正词典，改完保存即可（守护下一轮自动按新词典重写）")
    return 0


# ---------------------------------------------------------------- AI 配置

def _mask(key):
    key = str(key or "")
    if len(key) <= 8:
        return "" if not key else "已填"
    return "%s…%s" % (key[:4], key[-4:])


def do_aicfg():
    """把面板填的接口 / 模型 / Key 合并进 AI校正.json。

    Key 不走命令行（进程列表里能看到参数），面板先写 state\\ai_cfg.set，
    这里读完就删。`_说明`、`_参数说明` 这些注释键原样保留。
    """
    if not os.path.exists(AI_SET):
        _pub("error", "没有收到要保存的内容（%s）" % AI_SET)
        return 1
    try:
        with io.open(AI_SET, encoding="utf-8") as f:
            new = json.load(f)
    except (OSError, ValueError) as e:
        _pub("error", "读不到要保存的内容：%s" % e)
        return 1
    finally:
        try:
            os.remove(AI_SET)
        except OSError:
            pass

    base = str(new.get("base_url") or "").strip().rstrip("/")
    model = str(new.get("model") or "").strip()
    key = str(new.get("api_key") or "").strip()
    # 补充要求：面板会原样回填，所以「空」就是用户想清空，这里照办
    custom = str(new.get("custom_prompt") or "").strip()
    if len(custom) > 2000:
        custom = custom[:2000]
    if base and not re.match(r"^https?://", base):
        _pub("error", "接口地址要以 http:// 或 https:// 开头")
        return 1
    if base and not base.endswith("/v1") and "/v1/" not in base + "/":
        # 只提醒，不拦：有的服务商路径不是 /v1
        pass
    if not base:
        _pub("error", "接口地址不能为空")
        return 1
    if not model:
        _pub("error", "模型名不能为空")
        return 1

    try:
        with io.open(AI_CFG, encoding="utf-8-sig") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    cfg["base_url"] = base
    cfg["model"] = model
    if key:
        cfg["api_key"] = key
    if custom:
        cfg["custom_prompt"] = custom
    else:
        cfg.pop("custom_prompt", None)

    tmp = AI_CFG + ".tmp"
    try:
        with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(cfg, ensure_ascii=False, indent=1))
            f.write("\n")
        os.replace(tmp, AI_CFG)
    except OSError as e:
        _pub("error", "写 AI校正.json 失败：%s" % e)
        return 1

    _logline("面板保存 AI 配置：%s · %s · key %s · 补充要求 %s"
             % (base, model, _mask(cfg.get("api_key")) or "未填",
                ("%d 字" % len(custom)) if custom else "无"))
    msg = "已保存 · %s" % model
    if key:
        msg += " · Key %s" % _mask(key)
    if custom:
        msg += " · 补充要求 %d 字" % len(custom)
    _pub("ok", msg, base_url=base, model=model)
    return 0


def _ai_err(e, limit=140):
    """把接口异常压成一行：HTTP 4xx/5xx 只留状态码 + 常见原因 + 服务端理由。

    ★ 以前直接把 str(e) 塞进面板提示 —— urllib 的 HTTPError 字符串是
      "HTTP Error 401: Unauthorized"，而服务端返回的整段 JSON（含 Key 尾号）
      会跟着 exception 的 read() 内容一起上屏，一屏塞满还带敏感片段。
    """
    import json as _json
    import re as _re
    try:
        import urllib.error as _ue
    except Exception:
        _ue = None

    def _detail(raw):
        try:
            j = _json.loads(raw)
            return str(((j.get("error") or {}).get("message")
                        or j.get("message") or "")).strip()
        except Exception:
            return ""

    def _fmt(code, reason, detail):
        tip = {401: "（Key 无效或没权限）", 403: "（Key 没权限）",
               404: "（接口地址或模型名不对）", 429: "（限流或余额不足）"}.get(code, "")
        detail = _re.sub(r"sk-[A-Za-z0-9_\-]{4,}", "sk-***", detail or "")
        detail = _re.sub(r"\s*\(request_id:[^)]*\)", "", detail).strip()
        head = "HTTP %s" % code
        if reason:
            head += " " + reason
        return (head + tip + ("：" + detail if detail else ""))[:limit]

    if _ue is not None and isinstance(e, _ue.HTTPError):
        detail = ""
        try:
            detail = _detail(e.read().decode("utf-8", "replace"))
        except Exception:
            pass
        return _fmt(getattr(e, "code", 0), str(getattr(e, "reason", "") or ""), detail)

    # ★ aifix._post 会把 HTTPError 包成 RuntimeError("HTTP 401 {…}")，
    #   所以这里也要认这种字符串形态，否则整段 JSON 照样上屏。
    txt = str(e) or type(e).__name__
    m = _re.match(r"^HTTP\s+(\d{3})\s*(.*)$", txt, _re.S)
    if m:
        code = int(m.group(1))
        rest = m.group(2).strip()
        detail = _detail(rest) or rest[:80]
        return _fmt(code, "", detail)
    if "timed out" in txt.lower():
        txt = "超时（网络或代理太慢）"
    return txt[:limit]


def do_aitest():
    """发一条最小请求，验 key 和连通性。超时压到 15 秒，不让人干等。"""
    _pub("running", "正在测试接口…")
    try:
        import aifix
    except Exception as e:
        _pub("error", "加载 aifix 失败：%s" % e)
        return 1
    cfg = aifix.load_cfg()
    if not str(cfg.get("api_key") or "").strip():
        _pub("error", "还没填 API Key")
        return 1
    cfg["timeout"] = min(15, int(cfg.get("timeout") or 15))
    t0 = time.time()
    try:
        r = aifix._post(cfg, "1|你好世界")
    except Exception as e:
        _pub("error", "接口不通：%s" % _ai_err(e))
        return 1
    dt = time.time() - t0
    if not str(r or "").strip():
        _pub("error", "接口通了但没返回内容（检查模型名）")
        return 1
    _logline("面板测试 AI 接口：通了 · %.1fs · %s" % (dt, cfg.get("model")))
    _pub("ok", "通了 · %.1fs · %s" % (dt, cfg.get("model") or "—"))
    return 0


# ---------------------------------------------------------------- 入口

def main(argv):
    cmd = (argv[1] if len(argv) > 1 else "").strip().lower()
    table = {"export": do_export, "preview": do_preview,
             "apply": do_apply, "dict": do_dict,
             "aicfg": do_aicfg, "aitest": do_aitest}
    fn = table.get(cmd)
    if fn is None:
        _pub("error", "未知任务：%s" % (cmd or "（空）"))
        return 2
    try:
        return fn()
    except SystemExit as e:
        # ★ SystemExit 也要接住：面板任务是独立进程，它一退出，
        #   状态就永远停在"运行中"，用户以为卡死了。
        #   （面板任务里凡是可能碰 Resolve 的地方都可能抛它。）
        _pub("error", str(e) or "任务中断")
        return 1
    except Exception as e:                 # 兜底：绝不让面板一直显示「运行中」
        _pub("error", "任务异常：%s: %s" % (type(e).__name__, e))
        return 1
    finally:
        try:
            if os.path.exists(PAUSE_FILE):
                os.remove(PAUSE_FILE)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main(sys.argv))
