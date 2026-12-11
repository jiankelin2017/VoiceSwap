# -*- coding: utf-8 -*-
"""字幕往返自检：时间码逐字节保留 + 三道闸不许被绕过。

这条链路上写回 Resolve 是【不可撤销】的，所以闸门必须真的拦得住：
  · 条数闸：编号重复 / 缺行 / 多行，一律拒收
  · 时间闸：SRT 的时间码与伴生文件对不上（调换/重排过），拒收
  · 结构闸：降级路径（没有伴生文件）也要产出合法 doc，不能一写就"时间码非法"

跑法：py -3 tests/test_roundtrip.py
"""
import io
import json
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

import aifix  # noqa: E402
import srt_roundtrip as SR  # noqa: E402
import transcription as TR  # noqa: E402

FPS = 30.0

DOC = {
    "language": "zh-CN",
    "segments": [
        {"start": "00:00:01:00", "end": "00:00:02:00", "text": "第一句",
         "speaker": "Speaker 1",
         "words": [{"start": "00:00:01:00", "end": "00:00:02:00", "text": "第一句"}]},
        {"start": "00:00:03:00", "end": "00:00:04:00", "text": "第二句",
         "speaker": "Speaker 2",
         "words": [{"start": "00:00:03:00", "end": "00:00:04:00", "text": "第二句"}]},
        {"start": "00:00:05:00", "end": "00:00:06:00", "text": "第三句",
         "speaker": "Speaker 1",
         "words": [{"start": "00:00:05:00", "end": "00:00:06:00", "text": "第三句"}]},
    ],
}


def _tc_lines(path):
    """srt 里的时间码行（逐字节）。"""
    out = []
    with io.open(path, encoding="utf-8-sig") as f:
        for line in f:
            if "-->" in line:
                out.append(line.rstrip("\r\n"))
    return out


def main():
    fails = []
    tmp = tempfile.mkdtemp(prefix="vs-rt-")
    try:
        srt = os.path.join(tmp, "a.srt")
        _srt_path, side, n = SR.export_doc(DOC, srt, FPS)
        if n != 3:
            fails.append("导出段数不对：%d" % n)

        # ── ① 完整回端：时间码逐字节保留 ──
        doc2, rep = SR.import_srt(srt, side, FPS)
        if not rep.get("same_count"):
            fails.append("同条数时应走“用伴生的原始时间码”路径")
        for i, (x, y) in enumerate(zip(DOC["segments"], doc2["segments"])):
            if x["start"] != y["start"] or x["end"] != y["end"]:
                fails.append("第 %d 段时间码不是原样：%s-%s → %s-%s"
                             % (i + 1, x["start"], x["end"], y["start"], y["end"]))
        if [s.get("speaker") for s in doc2["segments"]] != ["Speaker 1", "Speaker 2", "Speaker 1"]:
            fails.append("说话人标签丢了：%r"
                         % [s.get("speaker") for s in doc2["segments"]])

        # ── ② 清单往返：时间码逐字节照抄 ──
        segs = [{"text": s["text"]} for s in DOC["segments"]]
        manifest = aifix.build_list(segs, "素材", plain=False, strip=False)
        txt = os.path.join(tmp, "a.ai.txt")
        with io.open(txt, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(manifest)
        out_srt, changed, bad, moved = aifix.rebuild_from_list(srt, txt, strip=False)
        if _tc_lines(out_srt) != _tc_lines(srt):
            fails.append("重建后的时间码不是逐字节照抄")
        if len(changed) != 0:
            fails.append("原样回填又报了改动：%r" % (changed,))

        # ── ③ 条数闸：编号重复必须拒收 ──
        rows, err, numbered = aifix._parse_list(
            "1|第一句\n2|第二句\n2|新增的一行\n3|第三句\n")
        if not err:
            try:
                aifix.rebuild_from_list(srt, txt, strip=False)
                # 上面用的是正常清单，这里单独测重复编号
                dup = os.path.join(tmp, "dup.ai.txt")
                with io.open(dup, "w", encoding="utf-8", newline="\r\n") as f:
                    f.write("1|第一句\n2|第二句\n2|新增的一行\n3|第三句\n")
                aifix.rebuild_from_list(srt, dup, strip=False)
                fails.append("编号重复没被拒收")
            except ValueError:
                pass

        # 缺行 / 多行 也要拒收
        for bad_txt, why in (("1|第一句\n2|第二句\n", "缺行"),
                             ("1|第一句\n2|第二句\n3|第三句\n4|第四句\n",
                              "多行")):
            p = os.path.join(tmp, "bad.ai.txt")
            with io.open(p, "w", encoding="utf-8", newline="\r\n") as f:
                f.write(bad_txt)
            try:
                aifix.rebuild_from_list(srt, p, strip=False)
                fails.append("条数闸没拦下（%s）" % why)
            except ValueError:
                pass

        # ── ④ 时间闸：SRT 块被调换必须拒收 ──
        raw = io.open(srt, encoding="utf-8-sig").read()
        blocks = [b for b in raw.strip().split("\n\n") if b.strip()]
        swapped = os.path.join(tmp, "swap.srt")
        with io.open(swapped, "w", encoding="utf-8", newline="\r\n") as f:
            f.write("\n\n".join([blocks[2], blocks[1], blocks[0]]) + "\n")
        try:
            SR.import_srt(swapped, side, FPS)
            fails.append("SRT 块被调换后应拒绝写回（文字会静默错位）")
        except ValueError:
            pass

        # ── ⑤ 降级路径：没伴生文件也要能写 ──
        doc3, rep3 = SR.import_srt(srt, os.path.join(tmp, "nope.speakers.json"), FPS)
        issues = TR.validate(doc3, FPS)
        if issues:
            fails.append("降级路径产出的 doc 不合规：%r" % (issues[:3],))
        if len(doc3.get("segments") or []) != 3:
            fails.append("降级路径段数不对：%d" % len(doc3.get("segments") or []))

        # ── ⑥ 去标点不能把整段清空 ──
        p2 = os.path.join(tmp, "mark.srt")
        with io.open(p2, "w", encoding="utf-8", newline="\r\n") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\n！\n\n"
                    "2\n00:00:03,000 --> 00:00:04,000\n真正的话\n")
        aifix.strip_srt_text(p2)
        cues = aifix.parse_raw(p2)
        if len(cues) != 2:
            fails.append("去标点后条目数不对（整段被清空丢了）：%d" % len(cues))
        elif not cues[0]["text"].strip():
            fails.append("整段只有「！」的子题被去清了")

        # ── ⑦ 第 2 步要找得到“用户改过的那份” ──
        lists = aifix._existing_lists("素材")
        if not isinstance(lists, list):
            fails.append("_existing_lists 没返回列表")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if fails:
        print("!!! 往返 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 往返：时间码照抄 / 条数闸 / 时间闸 / 降级路径 / 去标点")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback
        traceback.print_exc()
        print("!!! 往返自检本身抛异常了（上面是 traceback）")
        sys.exit(3)
