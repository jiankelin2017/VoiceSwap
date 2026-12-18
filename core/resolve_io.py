# -*- coding: utf-8 -*-
"""与 DaVinci Resolve 打交道的薄层（新项目独立实现，不 import 旧插件）。

只做三件事：
    connect()      连上正在运行的 Resolve
    ctx()          取 工程 / 时间线 / 媒体池
    media_file()   判断当前时间线能不能"直接拿素材文件跑识别"

为什么 media_file 有前提
------------------------
直接对素材文件跑 ASR，得到的时间是**素材源时间**。只有满足下面三条，
它才等于时间线时间，后面写转录/落字幕才对得上：
    ① 时间线上只有 1 个视频片段；
    ② 该片段从素材第 0 帧开始（GetSourceStartFrame() == 0）；
    ③ 速度 100%。
不满足就明确报错，不做猜测 —— 猜错的代价是整条时间轴错位。
"""
import os
import sys

def _default_api():
    pd = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    return os.path.join(pd, "Blackmagic Design", "DaVinci Resolve",
                        "Support", "Developer", "Scripting")


API = _default_api()
LIB_CANDIDATES = [
    r"D:\DaVinci Resolve\fusionscript.dll",
    r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll",
    r"C:\Program Files\Blackmagic Design\DaVinci Resolve\Fusion\fusionscript.dll",
    r"C:\Program Files\Blackmagic Design\DaVinci Resolve Studio\fusionscript.dll",
    r"D:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll",
]


LAST_ERROR = ""   # 上一次 connect() 失败的具体原因（给调用方写日志/状态用）


def resolve_running():
    """Resolve.exe 是否在进程表里。只用来区分"没开软件"和"软件拒绝脚本"。"""
    try:
        import subprocess
        # 守护跑在 pythonw（无控制台）里，tasklist 是控制台程序：
        # 不隐藏会每轮检测都闪一下黑窗口。跟 asr_engine.py 的 ffmpeg 调用保持一致。
        si, flags = None, 0
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0          # SW_HIDE
            flags = 0x08000000          # CREATE_NO_WINDOW
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Resolve.exe", "/NH"],
                           capture_output=True, timeout=10,
                           startupinfo=si, creationflags=flags)
    except Exception:
        return None            # 查不了就别下结论
    return b"Resolve.exe" in (r.stdout or b"")


def connect(log=print):
    """连上 Resolve。成功返回 app 对象；失败返回 None，并把原因写进 LAST_ERROR。

    失败分四档，原来一律记成"连不上"，排障时看不出是软件没开还是脚本被关：
      ① 脚本 API 目录 / fusionscript.dll 不在（安装位置不对或没装 Studio）
      ② 导入 DaVinciResolveScript 失败（API 与软件版本不匹配、位数不对）
      ③ scriptapp() 抛异常
      ④ scriptapp() 返回 None（Resolve 没运行，或外部脚本权限没开）
    """
    global LAST_ERROR
    LAST_ERROR = ""

    def fail(msg):
        global LAST_ERROR
        LAST_ERROR = msg
        log("连接 Resolve 失败：%s" % msg)
        return None

    # 优先尊重用户/安装器设置的环境变量，缺失或指向无效路径时才用探测值
    api_env = os.environ.get("RESOLVE_SCRIPT_API") or ""
    api = api_env if (api_env and os.path.isdir(api_env)) else API
    lib_env = os.environ.get("RESOLVE_SCRIPT_LIB") or ""
    lib = lib_env if (lib_env and os.path.exists(lib_env)) else next(
        (p for p in LIB_CANDIDATES if os.path.exists(p)), None)
    if not os.path.isdir(api):
        return fail("脚本 API 目录不存在：%s（Resolve 的「外部脚本」组件没装？）" % api)
    if not lib:
        return fail("找不到 fusionscript.dll（安装位置不在默认路径，"
                    "可用 RESOLVE_SCRIPT_LIB 指定）")
    if not (api_env and os.path.isdir(api_env)):
        os.environ["RESOLVE_SCRIPT_API"] = api
    if not (lib_env and os.path.exists(lib_env)):
        os.environ["RESOLVE_SCRIPT_LIB"] = lib
    mods = os.path.join(api, "Modules")
    if mods not in sys.path:
        sys.path.insert(0, mods)
    try:
        import DaVinciResolveScript as dvr
    except Exception as e:
        return fail("导入 DaVinciResolveScript 失败：%s: %s" % (type(e).__name__, e))
    try:
        rs = dvr.scriptapp("Resolve")
    except Exception as e:
        return fail("调用 scriptapp 抛异常：%s: %s" % (type(e).__name__, e))
    if rs is None:
        if resolve_running() is False:
            return fail("Resolve 没有运行")
        return fail("Resolve 在运行但拒绝了脚本连接（首选项 → 系统 → 常规 → "
                    "「外部脚本使用」要设为「本地」，改完必须重启 Resolve）")
    return rs


def ctx(rs):
    """返回 (project, timeline, mediaPool)；没打开时间线时 timeline 为 None。"""
    pm = rs.GetProjectManager()
    proj = pm.GetCurrentProject() if pm else None
    tl = proj.GetCurrentTimeline() if proj else None
    mp = proj.GetMediaPool() if proj else None
    return proj, tl, mp


def timeline_fps(tl):
    """时间线帧率（兼容 '29.97 DF' 这类带后缀的设置值）。"""
    try:
        raw = str(tl.GetSetting("timelineFrameRate") or "").strip()
        f = float(raw.split()[0]) if raw else 30.0
        return f if 1 < f < 240 else 30.0
    except Exception:
        return 30.0


def _track_clips(tl, kind):
    out = []
    try:
        n = tl.GetTrackCount(kind) or 0
    except Exception:
        n = 0
    for i in range(1, n + 1):
        try:
            items = tl.GetItemListInTrack(kind, i) or []
        except Exception:
            items = []
        for it in items:
            try:
                sp = it.GetSpeed()
                if isinstance(sp, dict):          # 21.x 返回 {'Percentage':..,'PitchCorrection':..}
                    sp = sp.get("Percentage", 100.0)
                speed = float(sp or 100.0)
            except Exception:
                speed = 100.0
            try:
                out.append({
                    "track": i,
                    "kind": kind,
                    "rec0": int(round(float(it.GetStart() or 0))),
                    "rec1": int(round(float(it.GetEnd() or 0))),
                    "src0": int(round(float(it.GetSourceStartFrame() or 0))),
                    "speed": speed,
                    "name": it.GetName() or "",
                    "item": it,
                })
            except Exception:
                continue
    return out


def video_clips(tl, kinds=("video",)):
    """时间线上所有视频片段（含 item 对象）；可传 kinds=("video","audio")。"""
    out = []
    for kind in kinds:
        out.extend(_track_clips(tl, kind))
    out.sort(key=lambda c: c["rec0"])
    return out


def media_clips(tl):
    """时间线上带媒体池项的视频+音频片段。

    · 跳过标题/生成器/调整层等取不到 MediaPoolItem 的片段；
    · 同一素材的链接音视频（时间范围相同）只留一条；
    · 纯音频时间线也能拿到素材。
    """
    out, seen = [], set()
    for c in video_clips(tl, kinds=("video", "audio")):
        try:
            mi = c["item"].GetMediaPoolItem()
        except Exception:
            mi = None
        if mi is None:
            continue
        try:
            uid = mi.GetUniqueId() or mi.GetName()
        except Exception:
            uid = c.get("name") or ""
        key = (uid, c["rec0"], c.get("rec1"), c["src0"])
        if key in seen:
            continue
        seen.add(key)
        c2 = dict(c)
        c2["media"] = mi
        out.append(c2)
    out.sort(key=lambda c: c["rec0"])
    return out


def source_file(tl, log=print):
    """当前时间线能不能用"素材文件跑识别"（剪过也没关系）。

    与 media_file 的区别：这里**不要求单片段** —— 转录是按【素材】存的，
    只要时间线上所有片段都来自同一个素材，一次识别就能覆盖。
    返回 (path, media_item, None) 或 (None, None, 原因)。
    """
    clips = media_clips(tl)
    if not clips:
        return None, None, "时间线上没有可用的音视频片段"
    first = None
    for c in clips:
        mi = c["media"]
        if first is None:
            first = mi
            continue
        same = False
        try:
            same = (mi.GetUniqueId() == first.GetUniqueId())
        except Exception:
            same = (mi.GetName() == first.GetName())
        if not same:
            return None, None, "时间线上有多个不同素材（一次识别只能覆盖一个）"
    try:
        path = first.GetClipProperty("File Path") or ""
    except Exception:
        path = ""
    if not path or not os.path.exists(path):
        return None, None, "取不到素材文件路径（或文件已移动）：%r" % (path,)
    return path, first, None


def media_file(tl, log=print):
    """当前时间线能不能直接跑素材文件？

    返回 (path, None) 或 (None, 原因)。
    """
    clips = media_clips(tl)
    if not clips:
        return None, "时间线上没有可用的音视频片段"
    if len(clips) > 1:
        return None, "时间线上有 %d 个音视频片段（先支持单片段）" % len(clips)
    c = clips[0]
    if c["src0"] != 0:
        return None, "片段从素材第 %d 帧开始（先支持从 0 帧开始）" % c["src0"]
    if abs(c["speed"] - 100.0) > 1e-3:
        return None, "片段是 %.2f%% 变速（先支持原速）" % c["speed"]
    try:
        mi = c["media"]
        path = mi.GetClipProperty("File Path") if mi else ""
    except Exception:
        path = ""
    if not path or not os.path.exists(path):
        return None, "取不到素材文件路径（或文件已移动）：%r" % (path,)
    return path, None

# ── 媒体池"监视文件夹"：放进去 = 让它后台转录 ─────────────────────────

def find_subfolder(folder, name, depth=0):
    """深度优先找同名子文件夹（最多 4 层，避免异常结构里死循环）。"""
    if folder is None or depth > 4:
        return None
    try:
        subs = folder.GetSubFolderList() or []
    except Exception:
        return None
    for f in subs:
        try:
            if (f.GetName() or "").strip() == name:
                return f
        except Exception:
            pass
    for f in subs:
        hit = find_subfolder(f, name, depth + 1)
        if hit is not None:
            return hit
    return None


def ensure_folder(mp, name):
    """确保工程里有这个文件夹；没有就建在根目录下。返回文件夹对象或 None。"""
    if not name:
        return None
    try:
        root = mp.GetRootFolder()
    except Exception:
        return None
    f = find_subfolder(root, name)
    if f is not None:
        return f
    try:
        return mp.AddSubFolder(root, name)
    except Exception:
        return None


def folder_clips(folder):
    """文件夹里的素材（含子文件夹），返回 [(media_item, file_path)]。"""
    out = []
    if folder is None:
        return out
    try:
        clips = folder.GetClipList() or []
    except Exception:
        clips = []
    for mi in clips:
        try:
            path = mi.GetClipProperty("File Path") or ""
        except Exception:
            path = ""
        out.append((mi, path))
    try:
        subs = folder.GetSubFolderList() or []
    except Exception:
        subs = []
    for f in subs:
        out.extend(folder_clips(f))
    return out