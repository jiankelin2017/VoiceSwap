# -*- coding: utf-8 -*-
"""转录结束通知：右下角卡片 + 提示音。三个模式共用。

设计原则
--------
**通知失败绝不能影响转录。** 每个动作都单独 try，异常只写日志。

卡片（notify_card.ps1，PowerShell + WinForms 自绘）
--------------------------------------------------
Windows 通知中心（Toast）的背景色由系统决定，改不了，做不出达芬奇那种
深炭灰 + 橙的观感。所以这里改成自绘一张无边框卡片：

    深炭灰底 #1A1A1C / 左侧 4px 强调条（成功橙 #FF8A00，失败红 #E5484D）
    第一行 = 片头名称（白色粗体）
    第二行 = 转录成功 / 转录失败
    第三行 = 失败原因（灰色小字，只有失败才有）

卡片重写了 ShowWithoutActivation，**不抢焦点**，剪辑时按键仍然进 Resolve；
点一下立刻关掉，否则到时自己消失（成功 4.5 秒、失败 8 秒）。
自绘失败（极少数机器禁了 PowerShell）时退回原来的系统 Toast，不会没有提示。

三个开关（config.json）
----------------------
    notify_toast  转录结束弹卡片（默认 true）
    notify_sound  提示音（默认 true）
    notify_quiet  批量时攒到本轮结束只弹/响一次（默认 true）

声音
----
成功两声上行（880→1320Hz），失败两声下行（440→330Hz）。下行更"沉"，
剪辑时不用看屏幕也能听出是失败了 —— 失败比成功重要，要能分辨。

为什么失败也要弹窗而不是只变色
------------------------------
失败意味着文字没写进去。等剪到那一段才发现，返工成本远高于当时看一眼。
所以失败卡片是红条 + 灰色原因行 + 下行音，成功只有橙条 + 上行音。
"""
import os
import subprocess
import threading
import time

_here = os.path.dirname(os.path.abspath(__file__))
CARD_PS1 = os.path.join(_here, "notify_card.ps1")

_lock = threading.Lock()
# 攒批用：记名字，这样"只完成一个"时卡片标题能显示片头名称，
# 而不是笼统的"1 个素材已处理"。
_pending = {"done": [], "fail": []}

# 同一件事只提醒一次：同一个素材 + 同一个原因，在 notify_dedup_sec 内不重复弹。
# 守护失败后会重试，没有这层的话每轮（10 秒）都弹一次，用户会被烦死。
_DEDUP = {}
_DEDUP_SEC = 600

# 同时弹出多张卡片时往上叠，避免互相盖住
_SLOTS = []

# 攒批时失败原因会被丢掉，这里留最后一条，汇总卡上还能看到为什么失败
_LAST_DETAIL = [""]


def _dedup_hit(kind, name, detail, cfg):
    """同一条提醒是否刚发过。返回 True = 别再发。"""
    sec = float(cfg.get("notify_dedup_sec", _DEDUP_SEC) or _DEDUP_SEC)
    if sec <= 0:
        return False
    key = (kind, name or "", (detail or "")[:80])
    now = time.time()
    with _lock:
        last = _DEDUP.get(key)
        if last is not None and now - last < sec:
            return True
        _DEDUP[key] = now
        # 顺手清掉过期项，别让它无限长
        for k in [k for k, v in _DEDUP.items() if now - v > sec]:
            _DEDUP.pop(k, None)
    return False


def _log(msg):
    try:
        import daemon
        daemon.log(msg)
    except Exception:
        pass


# ---------------------------------------------------------------- 弹窗

_PS = r'''
$ErrorActionPreference = "Stop"
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(
    [Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$texts = $tpl.GetElementsByTagName("text")
$texts.Item(0).AppendChild($tpl.CreateTextNode(__TITLE__)) > $null
$texts.Item(1).AppendChild($tpl.CreateTextNode(__BODY__)) > $null
$aumid = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($aumid)
$notifier.Show([Windows.UI.Notifications.ToastNotification]::new($tpl))
'''


def _ps_str(s):
    """转成 PowerShell 单引号字符串，内部单引号翻倍。"""
    return "'" + str(s).replace("'", "''") + "'"


def _toast(title, body):
    """右下角弹窗。失败静默（可能被系统策略禁用了通知）。"""
    script = _PS.replace("__TITLE__", _ps_str(title)).replace("__BODY__", _ps_str(body))
    si, flags = None, 0
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0                 # SW_HIDE
        flags = 0x08000000                 # CREATE_NO_WINDOW
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                        "-WindowStyle", "Hidden", "-Command", script],
                       capture_output=True, timeout=15,
                       startupinfo=si, creationflags=flags)
    except Exception as e:
        _log("弹窗失败（不影响转录）：%s" % e)


def _toast_async(title, body):
    """兜底用：自绘卡片起不来时才走系统 Toast。"""
    threading.Thread(target=_toast, args=(title, body), daemon=True).start()


# ---------------------------------------------------------------- 自绘卡片

def _next_slot():
    """给卡片分配一个层号：最近 8 秒内已经弹过几张，就往上叠几层。"""
    now = time.time()
    with _lock:
        _SLOTS[:] = [t for t in _SLOTS if now - t < 8.0]
        slot = len(_SLOTS)
        _SLOTS.append(now)
    return min(slot, 2)


def _card(kind, title, status, detail="", ms=None):
    """右下角自绘卡片。返回 True = 已经在显示；False = 起不来（调用方退回 Toast）。"""
    if not os.path.isfile(CARD_PS1):
        return False
    if ms is None:
        ms = 8000 if kind == "fail" else 4500
    env = dict(os.environ)
    env.update({"VS_TITLE": str(title or "VoiceSwap"),
                "VS_STATUS": str(status),
                "VS_KIND": "fail" if kind == "fail" else "done",
                "VS_DETAIL": str(detail or ""),
                "VS_MS": str(ms),
                "VS_SLOT": str(_next_slot())})
    si, flags = None, 0
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0                 # SW_HIDE
        flags = 0x08000000                 # CREATE_NO_WINDOW
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-WindowStyle", "Hidden", "-File", CARD_PS1]
    try:
        p = subprocess.Popen(cmd, env=env, startupinfo=si, creationflags=flags,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        _log("卡片启动失败（不影响转录）：%s" % e)
        return False
    try:
        rc = p.wait(timeout=2.5)
    except subprocess.TimeoutExpired:
        return True                        # 还在跑 = 卡片正显示着
    if rc != 0:
        _log("卡片进程异常退出（rc=%s），改用系统通知" % rc)
        return False
    return True


def _show(kind, title, status, detail=""):
    """先试自绘卡片，起不来就退回系统 Toast —— 宁可丑，不能没有提示。"""
    if _card(kind, title, status, detail):
        return
    body = status + (("，" + detail) if detail else "")
    _toast_async(title, body)


# ---------------------------------------------------------------- 声音

def _beep(kind):
    def _run():
        try:
            import winsound
            if kind == "done":
                winsound.Beep(880, 110)
                winsound.Beep(1320, 150)
            else:
                winsound.Beep(440, 260)
                winsound.Beep(330, 320)
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


# ---------------------------------------------------------------- 对外

def notify(kind, cfg, media=None, name="", detail="", quiet=None):
    """kind: "done" / "fail"。quiet=True 时只累计，等 flush() 一起报。

    media 参数留着给调用方传，但这里不再改素材颜色 —— 通知走弹窗，
    不碰媒体池的显示状态（用户的 clip_color 归用户自己管）。

    ★ 去重：同一个素材 + 同一个原因，notify_dedup_sec（默认 600 秒）内只发一次。
      守护失败后会重试，不去重的话每轮都弹一遍。
    """
    want_toast = bool(cfg.get("notify_toast", True))
    want_sound = bool(cfg.get("notify_sound", True))
    if not want_toast and not want_sound:
        return False
    if _dedup_hit(kind, name, detail, cfg):
        return False
    batch_quiet = cfg.get("notify_quiet", True) if quiet is None else quiet
    if batch_quiet:
        # ★ 弹窗和提示音要分开累计：以前关掉弹窗就在这里提前 return，
        #   默认 notify_quiet=true 时既没弹窗也没声音，「只响铃不弹窗」直接失效。
        with _lock:
            _pending[kind].append(name or "")
            if kind == "fail":
                _LAST_DETAIL[0] = detail or ""
        return True
    if want_sound:
        _beep(kind)
    if want_toast:
        # 格式固定：标题 = 片头名称，副标题 = 转录成功 / 转录失败，原因只在失败时作第三行
        _show(kind, name or "VoiceSwap", "转录成功" if kind == "done" else "转录失败",
              detail if kind == "fail" else "")
    return True


def flush(cfg):
    """本轮结束调用：只弹一次。

    只完成一个素材时，卡片标题仍然显示它的片头名称（不做"1 个素材已处理"这种
    笼统说法）；多个才合并成一张汇总卡，避免刷屏。
    """
    with _lock:
        d, f = list(_pending["done"]), list(_pending["fail"])
        _pending["done"] = []
        _pending["fail"] = []
    total = len(d) + len(f)
    if not total:
        return
    if total == 1:
        name = (d or f)[0] or "VoiceSwap"
        kind = "done" if d else "fail"
        detail = ""
        if kind == "fail":
            detail = _LAST_DETAIL[0] if _LAST_DETAIL[0] else ""
        if cfg.get("notify_toast", True):
            _show(kind, name, "转录成功" if kind == "done" else "转录失败", detail)
        if cfg.get("notify_sound", True):
            _beep(kind)
        _log("本轮结束：1 个%s" % ("完成" if kind == "done" else "失败"))
        return

    if f:
        status = "转录成功 %d 个，转录失败 %d 个" % (len(d), len(f))
        if cfg.get("notify_toast", True):
            _show("fail", "本轮 %d 个素材" % total, status,
                  _LAST_DETAIL[0] if _LAST_DETAIL[0] else "")
        if cfg.get("notify_sound", True):
            _beep("fail")
        _log("本轮结束：%d 个完成，%d 个失败" % (len(d), len(f)))
    else:
        if cfg.get("notify_toast", True):
            _show("done", "本轮 %d 个素材" % total, "全部转录成功")
        if cfg.get("notify_sound", True):
            _beep("done")
        _log("本轮结束：%d 个完成" % total)
