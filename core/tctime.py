# -*- coding: utf-8 -*-
"""时间码/帧率换算（Resolve 官方时间码的统一样板）。

为什么单独成模块
----------------
工程里曾有三套时间码换算：transcription / chain_align / srt_roundtrip。
共同的问题：
  · Resolve 项目设置 timelineFrameRate 既可能是整数（25/30/60），也可能是
    NTSC 分数帧率（23.976/29.97/59.94），官方 interface 还支持 Drop-Frame
    （'29.97 DF'，时间码用分号分隔：HH:MM:SS;FF）；
  · 旧实现用 int(round(fps)) 当时基，既不能把 29.97 的真实秒换算成正确帧号，
    也不能解析/生成分号 Drop-Frame 时间码。
本模块只做纯换算，不依赖 Resolve 对象，方便所有入口共用与单测。
"""
import re

_NTSC_RATIO = 1000.0 / 1001.0
_NTSC_TOL = 0.015


def nominal_base(fps):
    """时间码字段使用的整数时基（23.976→24，29.97→30，59.94→60）。"""
    try:
        f = float(fps)
    except (TypeError, ValueError):
        f = 30.0
    if f <= 0:
        f = 30.0
    return max(1, int(round(f)))


def real_fps(fps):
    """一秒里实际有多少帧（23.976/29.97/59.94 按 1000/1001 精确处理）。"""
    try:
        f = float(fps)
    except (TypeError, ValueError):
        f = 30.0
    if f <= 0:
        f = 30.0
    base = nominal_base(f)
    ntsc = base * _NTSC_RATIO
    if abs(f - ntsc) <= _NTSC_TOL:
        return ntsc
    return f


def is_fractional(fps):
    """是否是 NTSC 分数帧率（时间码字段按整数时基、秒按 1000/1001）。"""
    try:
        f = float(fps)
    except (TypeError, ValueError):
        return False
    if f <= 0:
        return False
    base = nominal_base(f)
    return abs(f - base) > 1e-6 and abs(f - base * _NTSC_RATIO) <= _NTSC_TOL


def drop_frames_per_minute(fps):
    """29.97 DF / 59.94 DF 每分钟丢几帧；不支持丢帧的帧率返回 0。"""
    base = nominal_base(fps)
    if base % 30 != 0:
        return 0
    if abs(float(fps) - base) <= 1e-6:
        return 0
    if abs(float(fps) - base * _NTSC_RATIO) > _NTSC_TOL:
        # 普通自定义帧率（如 27.0）不当作 NTSC 丢帧
        if not is_fractional(fps):
            return 0
    return 2 * (base // 30)


def is_df_tc(tc):
    """时间码字符串是否带 Drop-Frame 分号（HH:MM:SS;FF）。"""
    return isinstance(tc, str) and ";" in tc


def tc_to_frame(tc, fps, drop_frame=None):
    """HH:MM:SS:FF / HH:MM:SS;FF → 从 0 起的整帧号（升序时间线坐标系）。

    失败返回 None。drop_frame=None 时按字符串里的分号自动判断。
    """
    if tc is None:
        return None
    s = str(tc).strip()
    if not s:
        return None
    df = is_df_tc(s) if drop_frame is None else bool(drop_frame)
    parts = re.split(r"[:;]", s)
    if len(parts) != 4:
        return None
    try:
        h, m, sec, f = [int(x) for x in parts]
    except (TypeError, ValueError):
        return None
    if h < 0 or m < 0 or m >= 60 or sec < 0 or sec >= 60 or f < 0:
        return None
    base = nominal_base(fps)
    if f >= base:
        return None
    if df:
        d = drop_frames_per_minute(fps)
        if d > 0:
            # 非整十分钟的第 0 秒不允许出现被丢掉的帧号 00..d-1
            if sec == 0 and f < d and (m % 10) != 0:
                return None
            total_min = h * 60 + m
            return (base * (h * 3600 + m * 60 + sec) + f
                    - d * (total_min - total_min // 10))
    return base * (h * 3600 + m * 60 + sec) + f


def frame_to_tc(frame, fps, drop_frame=False):
    """整帧号 → HH:MM:SS:FF（Drop-Frame 输出分号 HH:MM:SS;FF）。"""
    try:
        n = int(frame)
    except (TypeError, ValueError):
        n = 0
    if n < 0:
        n = 0
    base = nominal_base(fps)
    df = bool(drop_frame) and drop_frames_per_minute(fps) > 0
    if df:
        d = drop_frames_per_minute(fps)
        frames_per_min = base * 60 - d
        frames_per_10min = base * 600 - d * 9
        ten, rem = divmod(n, frames_per_10min)
        if rem < base * 60:
            mins = 0
            within = rem
        else:
            rem2 = rem - base * 60
            mins = 1 + rem2 // frames_per_min
            within = rem2 % frames_per_min
        total_min = ten * 10 + mins
        h, m = divmod(total_min, 60)
        sec, ff = divmod(within, base)
        if mins >= 1:
            ff += d
        return "%02d:%02d:%02d;%02d" % (h, m, sec, ff)
    total_sec, ff = divmod(n, base)
    sec = total_sec % 60
    total_min = total_sec // 60
    m = total_min % 60
    h = total_min // 60
    return "%02d:%02d:%02d:%02d" % (h, m, sec, ff)


def frame_to_seconds(frame, fps):
    """时间线帧号 → 素材真实秒数（29.97 按 29.97 秒算，不是 /30）。"""
    try:
        n = float(frame)
    except (TypeError, ValueError):
        n = 0.0
    return n / real_fps(fps)


def seconds_to_frame(sec, fps):
    """真实秒数 → 时间线整帧号。"""
    try:
        s = float(sec)
    except (TypeError, ValueError):
        s = 0.0
    return int(round(s * real_fps(fps)))


def tc_to_seconds(tc, fps, drop_frame=None):
    fr = tc_to_frame(tc, fps, drop_frame=drop_frame)
    if fr is None:
        return None
    return frame_to_seconds(fr, fps)


def seconds_to_tc(sec, fps, drop_frame=False):
    return frame_to_tc(seconds_to_frame(max(0.0, sec), fps), fps, drop_frame)
