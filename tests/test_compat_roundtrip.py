# -*- coding: utf-8 -*-
"""兼容修复回归：SRT 往返 DF / 语言、同名素材、落轨幂等、守护设置与能力检查。"""
import io
import json
import os
import shutil
import sys
import tempfile
import time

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

import daemon  # noqa: E402
import land as LAND  # noqa: E402
import srt_roundtrip as SR  # noqa: E402
import transcription as TR  # noqa: E402

daemon.log = lambda m: None
fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  " + str(detail)))
    if not cond:
        fails.append(name)


class FakeClip(object):
    def __init__(self, name):
        self.name = name

    def GetName(self):
        return self.name


class FakeFolder(object):
    def __init__(self, clips):
        self.clips = clips

    def GetClipList(self):
        return list(self.clips)

    def GetSubFolderList(self):
        return []


class FakePool(object):
    def __init__(self, clips):
        self.root = FakeFolder(clips)

    def GetRootFolder(self):
        return self.root


class FakeTLFps(object):
    def GetSetting(self, key):
        return "29.97 DF" if key == "timelineFrameRate" else ""


class FakeItem(object):
    def __init__(self, start):
        self._start = start

    def GetStart(self):
        return self._start


class FakeTL(object):
    def __init__(self, name="VoiceSwap"):
        self.names = [name]
        self.items = {1: []}
        self.enabled = {1: True}
        self.cur_tc = "01:00:00:00"
        self.log = []

    def GetTrackCount(self, kind):
        return len(self.names)

    def GetTrackName(self, kind, i):
        return self.names[i - 1]

    def AddTrack(self, kind):
        self.names.append("")
        self.enabled[len(self.names)] = True
        self.items[len(self.names)] = []
        return len(self.names)

    def SetTrackName(self, kind, i, name):
        self.names[i - 1] = name
        return True

    def GetIsTrackEnabled(self, kind, i):
        return self.enabled.get(i, True)

    def SetTrackEnable(self, kind, i, v):
        self.enabled[i] = v

    def GetItemListInTrack(self, kind, i):
        return list(self.items.get(i, []))

    def DeleteClips(self, clips, ripple):
        self.log.append("DeleteClips")
        for tr in self.items:
            self.items[tr] = [x for x in self.items[tr] if x not in clips]

    def GetStartTimecode(self):
        return "00:00:00:00"

    def GetStartFrame(self):
        return 0

    def SetCurrentTimecode(self, tc):
        self.log.append("SetCurrentTimecode:" + tc)
        self.cur_tc = tc

    def GetCurrentTimecode(self):
        return self.cur_tc

    def MoveItems(self, items, d):
        return True


class FakePoolLand(object):
    def __init__(self, tl, existing):
        self.tl = tl
        self.existing = existing
        self.folder = "watch_folder"
        self.folder_calls = []
        self.appended = None

    def ImportMedia(self, paths):
        self.tl.log.append("ImportMedia")
        return []                       # 模拟路径已存在：幂等返回空

    def GetRootFolder(self):
        return FakeFolder([self.existing])

    def GetCurrentFolder(self):
        return self.folder

    def SetCurrentFolder(self, f):
        self.folder_calls.append(f)
        self.folder = f

    def AppendToTimeline(self, items):
        self.tl.log.append("AppendToTimeline")
        self.appended = items
        self.tl.items[1] = [FakeItem(0), FakeItem(30)]
        return [object(), object()]


class ExistingSrt(object):
    def __init__(self, path):
        self.path = path

    def GetClipProperty(self, key):
        return self.path if key == "File Path" else ""

    def GetName(self):
        return os.path.basename(self.path)


def main():
    tmp = tempfile.mkdtemp(prefix="vs-compat-")
    try:
        print("[1] SRT 往返：29.97 DF 时间码 / 语言保存 / 无伴生省略语言")
        FPS = 29.97
        doc_df = {
            "language": "en-US",
            "segments": [
                {"start": "00:00:01;00", "end": "00:00:02;00", "text": "Hello",
                 "speaker": "Speaker 1",
                 "words": [{"start": "00:00:01;00", "end": "00:00:02;00", "text": "Hello"}]},
                {"start": "00:00:03;00", "end": "00:00:04;00", "text": "World",
                 "speaker": "Speaker 2",
                 "words": [{"start": "00:00:03;00", "end": "00:00:04;00", "text": "World"}]},
            ],
        }
        srt = os.path.join(tmp, "df.srt")
        srt_path, side, n = SR.export_doc(doc_df, srt, FPS)
        check("导出段数 2", n == 2, n)
        with io.open(side, encoding="utf-8") as f:
            side_obj = json.load(f)
        check("伴生记录 drop_frame=True", side_obj.get("drop_frame") is True, side_obj.get("drop_frame"))
        check("伴生 language 保留 en-US", side_obj.get("language") == "en-US", side_obj.get("language"))
        raw = io.open(srt_path, encoding="utf-8-sig").read()
        check("DF 29.97 SRT 毫秒按真实帧率换算",
              "00:00:01,001 --> 00:00:02,002" in raw, raw.splitlines()[:3])
        doc2, rep = SR.import_srt(srt_path, side, None)
        check("导回同条数走原始时间码", rep.get("same_count") is True, rep)
        check("导回保持 DF 时间码",
              [s["start"] for s in doc2["segments"]] == ["00:00:01;00", "00:00:03;00"],
              [s["start"] for s in doc2["segments"]])
        check("导回保持说话人",
              [s.get("speaker") for s in doc2["segments"]] == ["Speaker 1", "Speaker 2"],
              [s.get("speaker") for s in doc2["segments"]])
        check("导回保持语言 en-US", doc2.get("language") == "en-US", doc2.get("language"))
        check("导回 doc 结构合规",
              TR.validate(doc2, FPS, drop_frame=True) == [],
              TR.validate(doc2, FPS, drop_frame=True))

        doc3, rep3 = SR.import_srt(srt_path, os.path.join(tmp, "missing.speakers.json"), FPS)
        check("无伴生时不写 language（保留 Resolve 当前语言）",
              "language" not in doc3, doc3.get("language"))
        check("无伴生降级路径结构合规",
              TR.validate(doc3, FPS) == [], TR.validate(doc3, FPS))

        print("[2] 时间线帧率解析与同名素材保护")
        check("_tr_fps 支持带 DF 后缀", abs(SR._tr_fps(FakeClip("x"), FakeTLFps()) - 29.97) < 1e-6,
              SR._tr_fps(FakeClip("x"), FakeTLFps()))
        pool = FakePool([FakeClip("22.mp4"), FakeClip("22.mp4")])
        clip, merr = SR._find_media_ex(pool, "22.mp4")
        check("同名素材拒绝猜测", clip is None and "2 个同名" in merr, merr)
        check("_find_media 同名返回 None", SR._find_media(pool, "22.mp4") is None)
        pool2 = FakePool([FakeClip("22.mp4"), FakeClip("22.mov")])
        clip2, merr2 = SR._find_media_ex(pool2, "22.mp4")
        check("唯一精确名优先返回", clip2 is not None and clip2.GetName() == "22.mp4", merr2)
        clip3, merr3 = SR._find_media_ex(pool2, "22")
        check("去扩展名后重名也拒绝猜测", clip3 is None and merr3, merr3)

        print("[3] 落轨：已存在 SRT 复用媒体池项 + 还原当前文件夹")
        sp = os.path.join(tmp, "land.srt")
        with io.open(sp, "w", encoding="utf-8", newline="") as f:
            f.write("1\n00:00:00,000 --> 00:00:01,000\n甲\n")
        tl = FakeTL()
        exist = ExistingSrt(sp)
        mp = FakePoolLand(tl, exist)
        res = LAND.land(mp, tl, sp, expect=2)
        check("ImportMedia 返回 [] 时仍落轨成功", res.get("ok") is True, res)
        check("复用同路径已有媒体项",
              mp.appended and mp.appended[0]["mediaPoolItem"] is exist, mp.appended)
        check("导入后还原当前媒体池文件夹", mp.folder == "watch_folder" and mp.folder_calls,
              (mp.folder, mp.folder_calls))
        check("落轨后播放头还原到原位置", tl.cur_tc == "01:00:00:00", tl.cur_tc)

        print("[4] 守护设置读写：优先 GetSettings/SetSettings，兼容单数")
        class PluralProj(object):
            def __init__(self):
                self.d = {"speakerDetection": "1"}
                self.sets = 0

            def GetName(self):
                return "P1"

            def GetSettings(self):
                return dict(self.d)

            def SetSettings(self, kv):
                self.sets += 1
                self.d.update(kv)
                return True

        class SingularProj(object):
            def __init__(self):
                self.d = {"speakerDetection": "1"}
                self.sets = 0

            def GetName(self):
                return "P2"

            def GetSetting(self, k):
                return self.d.get(k)

            def SetSetting(self, k, v):
                self.sets += 1
                self.d[k] = v
                return True

        p1 = PluralProj()
        check("复数接口可读", daemon._get_project_setting(p1, "speakerDetection") == "1")
        daemon._SD_SEEN.update({"key": None, "orig": None, "project": None})
        daemon._guard_speaker_detection(p1)
        check("复数接口可写关闭说话人检测", p1.d["speakerDetection"] == "0", p1.d)
        daemon._restore_speaker_detection(p1)
        check("切回原生模式可恢复用户原设置", p1.d["speakerDetection"] == "1", p1.d)
        p2 = SingularProj()
        check("单数接口可读", daemon._get_project_setting(p2, "speakerDetection") == "1")
        daemon._SD_SEEN.update({"key": None, "orig": None, "project": None})
        daemon._guard_speaker_detection(p2)
        check("单数接口可写", p2.d["speakerDetection"] == "0", p2.d)

        class FailProj(PluralProj):
            def SetSettings(self, kv):
                self.sets += 1
                raise RuntimeError("denied")

            def SetSetting(self, k, v):
                self.sets += 1
                return False

        pf = FailProj()
        daemon._SD_SEEN.update({"key": None, "orig": None, "project": None})
        daemon._guard_speaker_detection(pf)
        daemon._guard_speaker_detection(pf)
        check("写入失败不永久缓存（会重试）",
              pf.sets >= 4 and daemon._SD_SEEN.get("key") is None,
              (pf.sets, daemon._SD_SEEN))
        daemon._SD_SEEN.update({"key": None, "orig": None, "project": None})

        print("[5] 能力前置检查：免费版 / 旧版提前拒绝")
        class RSFree(object):
            def IsStudio(self):
                return False

        class RSOld(object):
            def IsStudio(self):
                return True

            def GetVersionString(self):
                return "20.2.1.0001"

        class RSNew(object):
            def IsStudio(self):
                return True

            def GetVersionString(self):
                return "21.2.2.9"

        class RSNone(object):
            pass

        ok_f, why_f = daemon._check_resolve_caps(RSFree())
        check("免费版被拒", not ok_f and "Studio" in why_f, why_f)
        ok_o, why_o = daemon._check_resolve_caps(RSOld())
        check("旧版本被拒", not ok_o and "21.1.2" in why_o, why_o)
        check("21.2.2 通过", daemon._check_resolve_caps(RSNew())[0] is True)
        check("无能力接口时放行（兼容假对象/旧桥）",
              daemon._check_resolve_caps(RSNone())[0] is True)

        print("[6] 官方就绪判定：文字变化时 old settled 作废")
        class FM(object):
            def __init__(self, d):
                self.d = d

            def GetTranscription(self):
                return self.d

        class FP(object):
            def GetTranscribeAudioStatus(self):
                return {"JobStatus": "Analyzing"}

        def mdoc(text):
            return {"segments": [{
                "start": "00:00:01:00", "end": "00:00:02:00", "text": text,
                "words": [{"start": "00:00:01:00", "end": "00:00:02:00", "text": text}]}]}

        daemon._CHAIN.clear()
        daemon._CHAIN["m://x"] = {"n": 1, "rounds": 9, "first": time.time() - 99,
                                  "settled": True, "sig": "old-sig",
                                  "job_seq": daemon._JOB_SEQ[0]}
        ok, why = daemon._chain_ready(FM(mdoc("乙")), "m://x",
                                      {"chain_settle_rounds": 2, "chain_timeout_sec": 60},
                                      proj=FP())
        check("文字变化后 settled 作废，不误判就绪", not ok, why)
        check("settled 标记已重置", not daemon._CHAIN.get("m://x", {}).get("settled"),
              daemon._CHAIN.get("m://x"))
        daemon._CHAIN.clear()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print("失败 %d 项：" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("全部通过 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
