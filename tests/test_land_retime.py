# -*- coding: utf-8 -*-
"""落轨（land）与重计时（retime）的离线自检。

这两条链路要连 Resolve 才跑得起来，但它们真正的契约【不需要 Resolve】就能测：
  · 导入失败时不能把用户原来那轨字幕清空（破坏性动作必须放在最后）
  · Resolve 吞掉个别字幕时必须报出来，不能让人以为全上去了
  · 别的字幕轨的启用状态必须还原
  · 重计时的映射（源时间 → 时间线时间、剪断取最长段、落在空隙里丢弃）

做法：写一套够用的假时间线 / 假媒体池，把调用顺序记下来。

跑法：py -3 tests/test_land_retime.py
"""
import io
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CORE = os.path.join(ROOT, "core")
if not os.path.isdir(CORE):
    for name in ("01_核心", "01_core"):
        p = os.path.join(ROOT, name)
        if os.path.isdir(p):
            CORE = p
            break
    else:
        CORE = os.path.realpath(os.path.join(ROOT, "c"))
sys.path.insert(0, CORE)

import land as LAND          # noqa: E402
import retime as RETIME       # noqa: E402


class FakeItem(object):
    def __init__(self, start=0):
        self._start = start

    def GetStart(self):
        return self._start


class FakeTL(object):
    """够 land() 用的一条假时间线：记调用顺序。"""

    def __init__(self, names=None, items=None):
        self.names = list(names or ["VoiceSwap"])
        self.start_frame = 0
        self.items = {}
        for i, v in enumerate(items or [[]], 1):
            self.items[i] = list(v)
        self.enabled = {}
        for i in range(1, len(self.names) + 1):
            self.enabled[i] = True
        self.log = []
        self.moved = None
        self.delete_fails = False
        self.delete_noop = False
        self.move_fails = False

    def _rec(self, what):
        self.log.append(what)

    def GetTrackCount(self, kind):
        return len(self.names)

    def GetTrackName(self, kind, i):
        return self.names[i - 1]

    def AddTrack(self, kind):
        self.names.append("")
        self.enabled[len(self.names)] = True
        self.items.setdefault(len(self.names), [])
        return len(self.names)

    def SetTrackName(self, kind, i, name):
        self.names[i - 1] = name

    def GetIsTrackEnabled(self, kind, i):
        return self.enabled.get(i, True)

    def SetTrackEnable(self, kind, i, v):
        self.enabled[i] = v
        self._rec("SetTrackEnable:%d:%s" % (i, v))

    def GetItemListInTrack(self, kind, i):
        return list(self.items.get(i, []))

    def DeleteClips(self, clips, ripple):
        self._rec("DeleteClips")
        if self.delete_fails:
            raise RuntimeError("删不掉")
        if self.delete_noop:
            return True          # 不抛异常，但也没删掉
        for tr, lst in list(self.items.items()):
            self.items[tr] = [x for x in lst if x not in clips]

    def GetStartTimecode(self):
        return "01:00:00:00"

    def GetStartFrame(self):
        return self.start_frame

    def SetCurrentTimecode(self, tc):
        self._rec("SetCurrentTimecode")

    def GetCurrentTimecode(self):
        return "01:00:00:00"

    def MoveItems(self, items, d):
        self._rec("MoveItems")
        self.moved = d
        return not self.move_fails


class FakeMP(object):
    """假媒体池：ImportMedia 可以故意失败，AppendToTimeline 可以少落几条。"""

    def __init__(self, tl, fail_import=False, place=3):
        self.tl = tl
        self.fail_import = fail_import
        self.place = place

    def ImportMedia(self, paths):
        self.tl._rec("ImportMedia")
        if self.fail_import:
            return []
        return ["media-item"]

    def AppendToTimeline(self, items):
        self.tl._rec("AppendToTimeline")
        lst = self.tl.items.setdefault(1, [])
        for k in range(self.place):
            lst.append(FakeItem(k * 30))
        return [object() for _ in range(self.place)]


def t_land(fails, tmp):
    srt = os.path.join(tmp, "x.srt")
    with io.open(srt, "w", encoding="utf-8", newline="") as f:
        f.write("1\n00:00:00,000 --> 00:00:01,000\n甲\n")

    # ── ① 导入失败：原来那轨字幕不能被清空 ──
    tl = FakeTL(names=["VoiceSwap"], items=[[FakeItem(0), FakeItem(30)]])
    mp = FakeMP(tl, fail_import=True)
    res = LAND.land(mp, tl, srt, expect=2)
    if res.get("ok"):
        fails.append("导入失败了却报告成功")
    if "DeleteClips" in tl.log:
        fails.append("导入失败前就把旧字幕删了（用户原来的字幕没了）")
    if len(tl.GetItemListInTrack("subtitle", 1)) != 2:
        fails.append("导入失败后旧字幕被清空了：%d 条"
                     % len(tl.GetItemListInTrack("subtitle", 1)))

    # ── ② 顺序：先导入，后清旧 ──
    tl = FakeTL(names=["VoiceSwap"], items=[[FakeItem(0)]])
    mp = FakeMP(tl, place=2)
    res = LAND.land(mp, tl, srt, expect=2)
    if "ImportMedia" not in tl.log or "DeleteClips" not in tl.log:
        fails.append("落轨没有走完导入/清旧两步：%r" % tl.log)
    elif tl.log.index("ImportMedia") > tl.log.index("DeleteClips"):
        fails.append("清旧字幕排在导入前面了（导入失败就会丢字幕）")

    # ── ③ 少落了几条要报出来 ──
    tl = FakeTL(names=["VoiceSwap"])
    mp = FakeMP(tl, place=1)
    res = LAND.land(mp, tl, srt, expect=3)
    if not res.get("ok"):
        fails.append("落了 1 条却报告失败")
    if res.get("short") != 2:
        fails.append("少落 2 条没有报出来（short=%r）" % res.get("short"))

    # ── ③′ 清旧字幕失败：必须中止，不能带着旧字幕继续追加 ──
    tl = FakeTL(names=["VoiceSwap"], items=[[FakeItem(0), FakeItem(30)]])
    tl.delete_fails = True
    mp = FakeMP(tl, place=2)
    res = LAND.land(mp, tl, srt, expect=2)
    if res.get("ok"):
        fails.append("清旧字幕失败了却报告成功")
    if "AppendToTimeline" in tl.log:
        fails.append("清旧失败后还在追加（新旧字幕会叠在一起）")
    if len(tl.GetItemListInTrack("subtitle", 1)) != 2:
        fails.append("清旧失败后旧字幕被动过：%d 条"
                     % len(tl.GetItemListInTrack("subtitle", 1)))

    # ── ③″ DeleteClips 不报错但没删干净 → 也要中止 ──
    tl = FakeTL(names=["VoiceSwap"], items=[[FakeItem(0), FakeItem(30)]])
    tl.delete_noop = True
    mp = FakeMP(tl, place=2)
    res = LAND.land(mp, tl, srt, expect=2)
    if res.get("ok") or "AppendToTimeline" in tl.log:
        fails.append("旧字幕没清干净却继续落轨了")

    # ── ④ 别的字幕轨的启用状态要还原 ──
    tl = FakeTL(names=["VoiceSwap", "字幕2"], items=[[], []])
    tl.enabled[2] = False
    mp = FakeMP(tl, place=1)
    LAND.land(mp, tl, srt, expect=1)
    if tl.enabled.get(2) is not False:
        fails.append("别的字幕轨的启用状态没有还原：%r" % tl.enabled)
    if tl.enabled.get(1) is not True:
        fails.append("目标字幕轨没有保持启用：%r" % tl.enabled)

    # ── ⑤ 没有 VoiceSwap 轨时要新建 ──
    tl = FakeTL(names=["字幕A"], items=[[]])
    mp = FakeMP(tl, place=1)
    res = LAND.land(mp, tl, srt, expect=1)
    if res.get("track") != 2:
        fails.append("没有 VoiceSwap 轨时没有新建：track=%r" % res.get("track"))
    if tl.names[1] != LAND.TRACK_NAME:
        fails.append("新建的轨没有命名为 VoiceSwap：%r" % tl.names)

    # ── ⑥ 非零时间线起点：落点必须是「起点 + SRT 首条」 ──
    tl = FakeTL(names=["VoiceSwap"])
    tl.start_frame = 90000
    if LAND.absolute_first_frame(tl, 12) != 90012:
        fails.append("非零起点没有加时间线起点：%r"
                     % LAND.absolute_first_frame(tl, 12))
    tl.start_frame = 0
    if LAND.absolute_first_frame(tl, 12) != 12:
        fails.append("零起点被多加/少加：%r"
                     % LAND.absolute_first_frame(tl, 12))

    # ── ⑦ 平移失败不能报成成功 ──
    class MP100(FakeMP):
        def AppendToTimeline(self, items):
            lst = self.tl.items.setdefault(1, [])
            lst.append(FakeItem(100))
            return [object()]

    tl = FakeTL(names=["VoiceSwap"])
    tl.move_fails = True
    res = LAND.land(MP100(tl), tl, srt, first_frame=0, expect=1)
    if res.get("shift_ok") is not False or not res.get("shift_err"):
        fails.append("MoveItems 失败没有报出来：%r" % res)


def t_retime(fails, tmp):
    fps = 30.0
    clips = [{"rec0": 0, "rec1": 100, "src0": 0, "speed": 1.0}]

    # 一条老老实实的字幕：源时间 → 时间线时间，1:1
    rec, src, stats = RETIME.retime_cues([(10, 20, "甲")], clips, fps)
    if rec != [(10, 20, "甲")]:
        fails.append("1:1 映射错了：%r" % (rec,))
    if src != [(10, 20, "甲")]:
        fails.append("源时间没原样返回：%r" % (src,))
    if stats["kept"] != 1 or stats["dropped"] != 0:
        fails.append("统计不对：%r" % (stats,))

    # 落在被剪掉的空隙里 → 丢弃
    two = [{"rec0": 0, "rec1": 50, "src0": 0, "speed": 1.0},
           {"rec0": 100, "rec1": 150, "src0": 100, "speed": 1.0}]
    rec, src, stats = RETIME.retime_cues([(60, 70, "空隙")], two, fps)
    if rec or stats["dropped"] != 1:
        fails.append("落在空隙里的字幕没有被丢弃：%r %r" % (rec, stats))

    # 被剪成两半 → 取时间线上最长的那段
    cut = [{"rec0": 0, "rec1": 100, "src0": 0, "speed": 1.0},
           {"rec0": 100, "rec1": 200, "src0": 1000, "speed": 1.0}]
    rec, src, stats = RETIME.retime_cues([(50, 1080, "被剪断")], cut, fps)
    if rec != [(100, 180, "被剪断")]:
        fails.append("剪断后没有取最长的一段：%r" % (rec,))
    if src != [(1000, 1080, "被剪断")]:
        fails.append("剪断后返回的源时间不对：%r" % (src,))
    if stats["split"] != 1:
        fails.append("剪断没有计数：%r" % (stats,))

    # 时间码与条数
    out = os.path.join(tmp, "r.srt")
    n = RETIME.write_srt([(0, 30, "甲"), (30, 60, "乙")], out, fps)
    if n != 2:
        fails.append("写出的条数不对：%d" % n)
    raw = io.open(out, encoding="utf-8").read()
    if "00:00:00,000 --> 00:00:01,000" not in raw:
        fails.append("时间码不对：\n%s" % raw)
    if "00:00:01,000 --> 00:00:02,000" not in raw:
        fails.append("第二条时间码不对：\n%s" % raw)
    leftovers = [f for f in os.listdir(tmp) if f.endswith(".tmp")]
    if leftovers:
        fails.append("写完留下了临时文件：%r" % leftovers)


def main():
    fails = []
    tmp = tempfile.mkdtemp(prefix="vs-land-")
    try:
        t_land(fails, tmp)
        t_retime(fails, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if fails:
        print("!!! 落轨/重计时 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 落轨/重计时：导入顺序 / 少落报错 / 轨状态还原 / 源时间映射")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)
