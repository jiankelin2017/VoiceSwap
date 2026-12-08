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
        if not any(w in (st.get("state") or "") for w in BUSY_WORDS):
            return True
        time.sleep(0.4)
    return False


class _Pause(object):
    """任务期间让守护跳过写入。退出时一定删掉，否则守护会一直不干活。"""

    def __enter__(self):
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            io.open(PAUSE_FILE, "w", encoding="utf-8").write(str(os.getpid()))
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
        raw = io.open(srt, encoding="utf-8-sig").read()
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
        d = json.load(io.open(srt + ".speakers.json", encoding="utf-8"))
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
    extra = "" if len(rows) == 1 else "（共 %d 个素材）" % len(rows)
    _pub("ok", "已导出 %d 条 → %s%s%s"
         % (n, os.path.basename(txt), "（已复制）" if copied else "", extra),
         txt=txt, srt=srt, media=nm, cues=n)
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
        raw = io.open(txt, encoding="utf-8-sig").read()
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
    diff = sum(1 for c in cues
               if (got.get(c["idx"]) or "").replace("\n", " ").strip() != c["text"].strip())
    media = _media_of(srt)
    msg = "将导回 %s · %d 条 · 改于 %s" % (
        os.path.basename(txt), len(cues), _stamp(os.path.getmtime(txt)))
    msg += ("（改了 %d 条）" % diff) if diff else "（未改动）"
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
            out_srt, changed, bad, moved = aifix.rebuild_from_list(
                srt, txt, strip=_strip_on())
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
    try:
        subprocess.Popen(["notepad.exe", path])
    except Exception as e:
        _pub("error", "打开记事本失败：%s: %s" % (type(e).__name__, e))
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
        _pub("error", "连不上：%s" % e)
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
