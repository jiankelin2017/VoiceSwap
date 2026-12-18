# -*- coding: utf-8 -*-
"""等官方转录（daemon._chain_ready）离线自检。

覆盖 P0：
  · 等待期间使用 Project.GetTranscribeAudioStatus()（状态/百分比/片段/剩余时间进状态串）
  · 官方任务仍在跑（Analyzing 等）时，字数暂时不变也不当完成
  · 超时后清掉 _CHAIN 状态，下一轮重新计时（不会永久卡在"等官方转录超时"）
  · 已稳定的状态不受等官方超时约束
  · API 缺失/异常时退回旧行为（只看字数稳定）
"""
import os
import sys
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
daemon.log = lambda m: None


class FakeMedia:
    def __init__(self, tr=None, fail=False):
        self.tr = tr or {}
        self.fail = fail

    def GetTranscription(self, nested=False):
        if self.fail:
            raise RuntimeError("读不到")
        return self.tr


class FakeProj:
    def __init__(self, status=None):
        self.status = status

    def GetTranscribeAudioStatus(self):
        if self.status is None:
            raise RuntimeError("没有状态")
        return self.status


class OldProj:
    pass


def doc(text="甲"):
    return {"segments": [{
        "start": "00:00:01:00", "end": "00:00:02:00", "text": text,
        "words": [{"start": "00:00:01:00", "end": "00:00:02:00", "text": text}]}]}


def main():
    fails = []
    cfg = {"chain_settle_rounds": 2, "chain_timeout_sec": 60}
    daemon._CHAIN.clear()

    # ① 还没有转录 + 官方任务在跑：状态/百分比/片段/ETA/错误要进说明
    m = FakeMedia({})
    p = FakeProj({"JobStatus": "Analyzing", "CompletionPercentage": 42,
                  "CurrentClipIndex": 1, "TotalClips": 2,
                  "EstimatedTimeRemaining": 30})
    ok, why = daemon._chain_ready(m, "m://1", cfg, proj=p)
    if ok:
        fails.append("没有转录却判就绪")
    for tok in ("Analyzing", "42%", "片段 1/2", "剩余约 30 秒"):
        if tok not in why:
            fails.append("状态说明缺少 %s：%r" % (tok, why))

    # ② 字数不变但官方仍在 Analyzing：不能判完成
    daemon._CHAIN.clear()
    m = FakeMedia(doc("甲"))
    p = FakeProj({"JobStatus": "Analyzing", "CompletionPercentage": 80})
    ok1, why1 = daemon._chain_ready(m, "m://2", cfg, proj=p)
    ok2, why2 = daemon._chain_ready(m, "m://2", cfg, proj=p)
    if ok1 or ok2:
        fails.append("官方任务仍在跑时不应就绪：%r / %r" % (why1, why2))
    if "Analyzing" not in why2:
        fails.append("运行中说明缺少状态：%r" % (why2,))
    p.status = {"JobStatus": "Complete"}
    ok3, why3 = daemon._chain_ready(m, "m://2", cfg, proj=p)
    if not ok3 or "已完成" not in why3:
        fails.append("任务结束后应就绪：%r" % (why3,))

    # ③ 已 settled：即使 first 很旧也不报超时、不丢状态
    daemon._CHAIN["m://3"] = {"n": 1, "rounds": 9, "first": time.time() - 99999,
                             "settled": True}
    ok, why = daemon._chain_ready(FakeMedia(doc("甲")), "m://3", cfg,
                                  proj=FakeProj({"JobStatus": "Analyzing"}))
    if not ok or "已完成" not in why:
        fails.append("已稳定状态不应被超时挡住：%r" % (why,))

    # ④ 超时：清掉 _CHAIN，下一轮重新计时（不会立刻再次超时）
    daemon._CHAIN.clear()
    cfg_to = {"chain_settle_rounds": 2, "chain_timeout_sec": 10}
    m = FakeMedia(doc("甲乙"))
    p = FakeProj({"JobStatus": "Complete"})
    daemon._CHAIN["m://4"] = {"n": 2, "rounds": 0, "first": time.time() - 100}
    ok, why = daemon._chain_ready(m, "m://4", cfg_to, proj=p)
    if ok or "超时" not in why:
        fails.append("超时应报超时：%r" % (why,))
    if "m://4" in daemon._CHAIN:
        fails.append("超时后 _CHAIN 没清掉（会永久超时）")
    ok2, why2 = daemon._chain_ready(m, "m://4", cfg_to, proj=p)
    if ok2 or "超时" in why2:
        fails.append("超时后的下一轮应重新计时，不该立刻超时：%r" % (why2,))
    if "m://4" not in daemon._CHAIN:
        fails.append("重新计时后应重新写入 _CHAIN")

    # ⑤ 状态里带 Error / 已取消：没转录时提示"未产出"
    daemon._CHAIN.clear()
    p = FakeProj({"JobStatus": "Cancelled", "Error": "boom"})
    ok, why = daemon._chain_ready(FakeMedia({}), "m://5", cfg, proj=p)
    if ok or "未产出" not in why or "boom" not in why:
        fails.append("取消/错误状态提示不对：%r" % (why,))

    # ⑥ API 缺失：退回旧行为（字数稳定 N 轮即可）
    daemon._CHAIN.clear()
    cfg1 = {"chain_settle_rounds": 1, "chain_timeout_sec": 60}
    m = FakeMedia(doc("甲"))
    ok1, why1 = daemon._chain_ready(m, "m://6", cfg1, proj=OldProj())
    ok2, why2 = daemon._chain_ready(m, "m://6", cfg1, proj=OldProj())
    if ok1:
        fails.append("第一轮就判就绪（还没等稳定）：%r" % (why1,))
    if not ok2:
        fails.append("旧 API 路径第二轮应就绪：%r" % (why2,))

    # ⑦ 读转录异常
    ok, why = daemon._chain_ready(FakeMedia(fail=True), "m://7", cfg, proj=p)
    if ok or "读转录失败" not in why:
        fails.append("读转录异常提示不对：%r" % (why,))

    if fails:
        print("!!! 等官方转录自检 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 等官方转录：状态接入 / 运行中不判完成 / 超时清理 / 旧 API 回退")
    return 0


if __name__ == "__main__":
    sys.exit(main())
