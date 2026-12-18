# -*- coding: utf-8 -*-
"""把一份 SRT（时间线时间）落到 Resolve 的字幕轨上。

为什么要自己落
--------------
Resolve 的「从转录生成字幕」在中文上按 **UTF-8 字节**数算"每行字符最大值"
（中文 1 字 = 3 字节，所以设 8 只出 2 个字，设 24 才出 8 个字），混了英文数字
还会更乱。落轨这个动作本身用官方通道（导 SRT → AppendToTimeline），只是
**切行规则由我们自己算**，按字符数，8 就是 8。

轨道约定
--------
用一条名为 `VoiceSwap` 的专用字幕轨：
    · 没有就新建一条；
    · 有就清空它自己的条目再落（可反复执行）；
    · 不碰你手工建的字幕轨，落完把它们的启用状态还原。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

TRACK_NAME = "VoiceSwap"


def absolute_first_frame(tl, cue_first=0):
    """SRT 是 0 基的；时间线起点非 0 时要加上 Timeline.GetStartFrame()。

    ★ 2026-12-13 真机测得：01:00:00:00 的时间线上，AppendToTimeline 可能把
      SRT 追加到时间线末尾（90000+300+12），也可能落在起点+12；不管哪种，
      最后都要把首条搬到「时间线起点 + SRT 首条」这个绝对帧上，否则字幕
      会整体偏一小时。调用方传 first_frame 时也必须是绝对帧。
    """
    try:
        base = int(tl.GetStartFrame() or 0)
    except Exception:
        base = 0
    try:
        return base + int(cue_first or 0)
    except (TypeError, ValueError):
        return base


def _sub_tracks(tl):
    try:
        return tl.GetTrackCount("subtitle") or 0
    except Exception:
        return 0


def _ensure_track(tl, log=print):
    """返回 (轨号, 是否新建)。优先复用名为 VoiceSwap 的轨。"""
    n = _sub_tracks(tl)
    for i in range(1, n + 1):
        try:
            if (tl.GetTrackName("subtitle", i) or "") == TRACK_NAME:
                return i, False
        except Exception:
            continue
    try:
        tl.AddTrack("subtitle")
    except Exception as e:
        log("[land] 新建字幕轨失败：%s" % e)
        return 0, False
    n2 = _sub_tracks(tl)
    if n2 <= n:
        return 0, False
    try:
        named = tl.SetTrackName("subtitle", n2, TRACK_NAME)
        if named is False:
            log("[land] ⚠ 字幕轨命名返回 False（S%d 仍会落字幕，但下次可能新建重复轨）" % n2)
    except Exception as e:
        log("[land] 字幕轨命名失败：%s（S%d 仍会落字幕）" % (e, n2))
    return n2, True


def _pool_item_by_path(mp, path):
    """按磁盘路径找媒体池里已存在的项（ImportMedia 对已存在路径返回 []）。"""
    target = os.path.normcase(os.path.abspath(path))
    base = os.path.basename(path)
    try:
        root = mp.GetRootFolder()
    except Exception:
        return None
    if root is None:
        return None
    stack = [root]
    while stack:
        folder = stack.pop()
        if folder is None:
            continue
        try:
            clips = folder.GetClipList() or []
        except Exception:
            clips = []
        for mi in clips:
            try:
                p = str(mi.GetClipProperty("File Path") or "").strip()
            except Exception:
                p = ""
            if p:
                try:
                    if os.path.normcase(os.path.abspath(p)) == target:
                        return mi
                except Exception:
                    pass
            else:
                try:
                    if (mi.GetName() or "") == base:
                        return mi
                except Exception:
                    pass
        try:
            stack.extend(folder.GetSubFolderList() or [])
        except Exception:
            pass
    return None


def land(mp, tl, srt_path, first_frame=0, log=print, expect=0):
    """把 SRT 落到 VoiceSwap 轨。返回 dict：ok/placed/track/total/err/short。

    ★ 落点校正：Resolve 的 AppendToTimeline 对字幕有时会**追加到时间线末尾**
      （而不是按 SRT 时间码从 0 铺开）。所以落完检查首条位置，偏了就用
      MoveItems 把整条轨平移回 `first_frame`。
    ★ expect：调用方知道 SRT 有多少条。Resolve 会吞掉个别字幕（零长/重叠
      的条目，v1.28 实测 2169 条只落上 2168 条），少落了几条要报出来，
      不能让人以为全上去了。
    """
    out = {"ok": False, "placed": 0, "track": 0, "total": 0, "err": "",
           "short": 0}
    if not os.path.exists(srt_path):
        out["err"] = "找不到 SRT：%s" % srt_path
        return out

    target, created = _ensure_track(tl, log)
    if not target:
        out["err"] = "字幕轨创建失败"
        return out
    out["track"] = target
    log("[land] 目标字幕轨 S%d（%s）" % (target, "新建" if created else "复用"))

    # 快照所有字幕轨的启用态
    n = _sub_tracks(tl)
    before = {}
    for i in range(1, n + 1):
        try:
            before[i] = bool(tl.GetIsTrackEnabled("subtitle", i))
        except Exception:
            before[i] = True

    prev_tc = None
    try:
        # 只启用目标轨：AppendToTimeline 才会落进它
        for i in range(1, n + 1):
            try:
                tl.SetTrackEnable("subtitle", i, i == target)
            except Exception:
                pass

        # 播放头钉在时间线起点：Resolve 按 SRT 内部时间码铺开。
        # ★ 21.2.2 实测：recordFrame 对导入的 SRT 字幕项无效（传 86400 /
        #   86400+120 / 不传，落点完全相同）；播放头在 21.2.2 也不再影响
        #   落点，但仍移回起点以兼容旧版。因此 land 的 Append + 首条检查 +
        #   MoveItems 校正不能简化成 recordFrame。
        import time as _t
        try:
            prev_tc = tl.GetCurrentTimecode()
        except Exception:
            prev_tc = None
        try:
            start_tc = tl.GetStartTimecode()
            tl.SetCurrentTimecode(start_tc)
            _t.sleep(0.15)
            now_tc = tl.GetCurrentTimecode()
            log("[land] 播放头：%s（起点 %s）" % (now_tc, start_tc))
        except Exception as e:
            log("[land] 播放头定位失败：%s" % e)

        # ★ 先导入、后清旧。
        #   原来是"先删旧字幕、再导入" —— 导入失败时用户原来那轨字幕
        #   已经没了（轨子被清空，而新的一条也没落上）。
        #   导入成功再清：失败就保持原样，破坏性动作放在最后一步。
        # ★ 导入时临时切回原媒体池文件夹：ImportMedia 会导入到"当前文件夹"，
        #   如果用户正好停在监视文件夹里，SRT 会被丢进去当素材扫描。
        cur_folder = None
        try:
            cur_folder = mp.GetCurrentFolder()
        except Exception:
            cur_folder = None
        try:
            got = mp.ImportMedia([srt_path]) or []
        except Exception:
            got = []
        finally:
            if cur_folder is not None:
                try:
                    mp.SetCurrentFolder(cur_folder)
                except Exception:
                    pass
        # 已存在于媒体池的 SRT 路径 ImportMedia 会返回 []：按 File Path 复用现有项
        item = got[0] if got else _pool_item_by_path(mp, srt_path)
        if item is None:
            out["err"] = "SRT 导入媒体池失败（原来的字幕没动）"
            return out

        old = tl.GetItemListInTrack("subtitle", target) or []
        if old:
            try:
                tl.DeleteClips(old, False)
            except Exception as e:
                # ★ 清不掉旧字幕就【中止】落轨。
                #   接着往下追加的话，新旧两套字幕会叠在同一轨上，
                #   条数反而比 SRT 还多 —— "少落了几条"的检查也就
                #   看不出来了（total > expect，永远不告警）。
                out["err"] = ("清旧字幕失败，已中止落轨（原来的字幕没动）：%s" % e)
                log("[land] " + out["err"])
                return out
            still = tl.GetItemListInTrack("subtitle", target) or []
            if still:
                # DeleteClips 有时不抛异常、只是没删干净
                out["err"] = ("旧字幕没清干净（还剩 %d 条），已中止落轨" % len(still))
                log("[land] " + out["err"])
                return out

        added = mp.AppendToTimeline([{"mediaPoolItem": item}]) or []
        out["placed"] = len(added)
        out["total"] = len(tl.GetItemListInTrack("subtitle", target) or [])
        out["ok"] = out["total"] > 0
        if not out["ok"]:
            out["err"] = "字幕条数为 0"
        elif expect and out["total"] < expect:
            # ★ Resolve 会吞掉个别字幕（零长/重叠的条目）。
            #   以前这里一声不吭，用户以为全上去了。
            out["short"] = expect - out["total"]
            log("[land] ⚠ SRT %d 条 → 落轨 %d 条，丢了 %d 条"
                % (expect, out["total"], out["short"]))

        # 落点校正：首条不在 first_frame 就整体平移（first_frame 是绝对帧）
        out["expected_first"] = int(first_frame)
        items = tl.GetItemListInTrack("subtitle", target) or []
        if items:
            first = int(round(float(items[0].GetStart())))
            if abs(first - first_frame) > 2:
                moved = False
                try:
                    moved = bool(tl.MoveItems(items, {"startFrame": first_frame}))
                    log("[land] 落点偏移 %d 帧，整体平移到 %d：%s"
                        % (first - first_frame, first_frame, moved))
                except Exception as e:
                    log("[land] 平移失败（字幕会整体偏移 %d 帧）：%s" % (first, e))
                if not moved:
                    out["shift_err"] = ("MoveItems 到 %d 失败，字幕仍在 %d"
                                        % (first_frame, first))
                items = tl.GetItemListInTrack("subtitle", target) or []
                out["total"] = len(items)
            if items:
                actual = int(round(float(items[0].GetStart())))
                out["first"] = actual
                out["shift_ok"] = abs(actual - int(first_frame)) <= 2
                if not out["shift_ok"] and not out.get("shift_err"):
                    out["shift_err"] = ("落点仍偏 %d 帧（期望 %d，实际 %d）"
                                        % (actual - int(first_frame),
                                           int(first_frame), actual))
                if out["shift_ok"]:
                    out["shifted_to"] = actual
                if out.get("shift_err"):
                    log("[land] ⚠ " + out["shift_err"])
    finally:
        # 还原其它轨的启用状态（目标轨保持启用）
        for i, v in before.items():
            if i == target:
                continue
            try:
                tl.SetTrackEnable("subtitle", i, v)
            except Exception:
                pass
        # 还原落轨前的播放头位置（Playhead 只是临时钉到起点）
        if prev_tc is not None:
            try:
                tl.SetCurrentTimecode(prev_tc)
            except Exception:
                pass
    return out
