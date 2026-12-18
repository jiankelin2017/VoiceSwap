# -*- coding: utf-8 -*-
"""语言与转录结构兼容性回归（离线自检）。

钉住四类兼容场景：
  1. 英文 / 中英混排：分词与正文不能吃空格；英文按词而不是 2 字碎片；
     小数点/版本号里的点号不能当句号删掉。
  2. 结构判据：英文正常转录（如 "Hello everyone"）不能被词/字比误拒；
     真正的词级缺失仍要拒。
  3. 无词时间：21.2.2 契约允许 word 省略 start/end；对齐不能 KeyError，
     有逐字时间用逐字时间、没有就退回段内均分。
  4. 说话人 / 静音标记 / 零时长段：原样保留，硬校验通过。
"""
import os
import sys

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

import chain_align as CA  # noqa: E402
import transcription as TR  # noqa: E402

FPS = 25
fails = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  " + str(detail)))
    if not cond:
        fails.append(name)


def tc(sec):
    return CA.s2tc(sec, FPS)


def seg(text, a, b, speaker="", words=None):
    d = {"start": tc(a), "end": tc(b), "text": text}
    if words is not None:
        d["words"] = words
    if speaker:
        d["speaker"] = speaker
    return d


def main():
    print("[1] 分词保留空白，英文/混排按词切分")
    en = "Hello, world! This is a test."
    toks = TR.split_tokens(en)
    check("英文分词拼回原文", "".join(toks) == en, toks)
    check("英文按空格成词", toks == ["Hello,", " world!", " This", " is", " a", " test."], toks)
    mix = "你好 world 测试。"
    t2 = TR.split_tokens(mix)
    check("中英混排拼回原文", "".join(t2) == mix, t2)
    check("中英混排不吞空格", " world" in t2 and " 测试。" in t2, t2)

    print("[2] build_doc：英文正文/词保留空格，结构校验通过")
    check("English → doc.language en-US", TR.doc_language("English") == "en-US", TR.doc_language("English"))
    check("Chinese/Auto/空 → zh-CN", TR.doc_language("Chinese") == "zh-CN"
          and TR.doc_language("Auto") == "zh-CN" and TR.doc_language("") == "zh-CN",
          (TR.doc_language("Chinese"), TR.doc_language("Auto"), TR.doc_language("")))
    check("未知语言不抛异常", TR.doc_language("nonsense") == "zh-CN", TR.doc_language("nonsense"))
    doc = TR.build_doc([(0, 50, en)], FPS, language=TR.doc_language("English"))
    s0 = doc["segments"][0]
    check("正文保留英文空格", s0["text"] == en, repr(s0["text"]))
    check("中文分词语义不变", TR.split_tokens("好，走吧。") == ["好，", "走", "吧。"])
    check("词拼接 = 正文", "".join(w["text"] for w in s0["words"]) == s0["text"],
          [w["text"] for w in s0["words"]])
    check("validate 通过", TR.validate(doc, FPS) == [], TR.validate(doc, FPS))
    doc_strip = TR.build_doc([(0, 50, en)], FPS, strip_punct=True)
    check("去标点后不产生空气词",
          all(w["text"].strip() for w in doc_strip["segments"][0]["words"]),
          [w["text"] for w in doc_strip["segments"][0]["words"]])
    check("去标点后 validate 通过", TR.validate(doc_strip, FPS) == [], TR.validate(doc_strip, FPS))

    print("[3] 正文清洗：保留空格与小数点，只去句号")
    raw = "Version 1.2 is out. OK"
    out = CA.clean_out(raw)
    check("空格与小数保留", out == "Version 1.2 is out OK", repr(out))
    check("中文句号仍去掉", CA.clean_out("你好。世界") == "你好世界")
    ot, ob = CA._clean_timed("Hi 3.5. ok", [float(i) for i in range(11)])
    check("带时间清洗与 clean_out 一致", ot == CA.clean_out("Hi 3.5. ok") and len(ob) == len(ot) + 1,
          (ot, ob))

    print("[4] 结构判据：英文短句不误拒，词级缺失仍拒")
    good_en = [seg("Hello everyone", 0.0, 2.0,
                   words=[{"start": tc(0.0), "end": tc(1.0), "text": "Hello"},
                          {"start": tc(1.0), "end": tc(2.0), "text": " everyone"}])]
    u, why, m = CA.struct_quality(good_en, FPS)
    check("英文短句可用", u is True, why)
    check("英文按语言无关字量计比", m.get("char_units", 0) > 0 and m.get("word_char_ratio", 0) >= 0.2, m)
    bad_en = [seg("x" * 200, 0.0, 4.0,
                  words=[{"start": tc(0.0), "end": tc(4.0), "text": "x" * 200}])]
    u2, why2, _m2 = CA.struct_quality(bad_en, FPS)
    check("英文词级缺失仍拒绝", u2 is False and "词/字" in why2, why2)

    print("[5] 英文对齐：正文与词保留空格，英文词不被切成 2 字碎片")
    off_words = [
        {"start": tc(0.0), "end": tc(0.5), "text": "Hello"},
        {"start": tc(0.5), "end": tc(1.0), "text": " world,"},
        {"start": tc(1.0), "end": tc(1.4), "text": " this"},
        {"start": tc(1.4), "end": tc(1.7), "text": " is"},
        {"start": tc(1.7), "end": tc(1.9), "text": " a"},
        {"start": tc(1.9), "end": tc(4.0), "text": " test."},
    ]
    eng = seg("Hello world, this is a test.", 0.0, 4.0, "Speaker 1", words=off_words)
    new, rep, st = CA.align([eng], [(0.0, 4.0, "Hello world, this is a test.", [])], FPS)
    check("英文走 borrow", st.get("mode") == "borrow", st.get("mode"))
    check("英文正文保留空格且去句号",
          new and new[0]["text"] == "Hello world, this is a test",
          new[0]["text"] if new else None)
    check("英文词拼接 = 正文",
          new and "".join(w["text"] for w in new[0]["words"]) == new[0]["text"],
          [w["text"] for w in new[0]["words"]] if new else None)
    check("英文词是词不是 2 字碎片",
          new and " ".join(w["text"] for w in new[0]["words"]).find("Hello") >= 0
          and not any(w["text"] in ("He", "ll", " w", "or") for w in new[0]["words"]),
          [w["text"] for w in new[0]["words"]] if new else None)
    check("英文对齐后 validate 通过",
          new and TR.validate({"language": "en-US", "segments": new}, FPS) == [],
          TR.validate({"language": "en-US", "segments": new}, FPS) if new else None)
    check("英文对齐保留说话人", new and new[0].get("speaker") == "Speaker 1",
          new[0].get("speaker") if new else None)

    print("[6] 无词时间：官方 word 省略 start/end 不崩，退回段内均分/逐字时间")
    notime = dict(eng)
    notime["words"] = [{"text": w["text"]} for w in off_words]
    u3, why3, m3 = CA.struct_quality([notime], FPS)
    check("省略词时间仍按词数判可用", u3 is True, why3)
    ok_nt = None
    try:
        nt, rep_nt, st_nt = CA.align([notime], [(0.0, 4.0, "Hello world, this is a test.", [])], FPS)
        ok_nt = bool(nt) and nt[0]["text"] == "Hello world, this is a test"
        check("无词时间对齐成功", ok_nt, (st_nt.get("mode"), nt[0]["text"] if nt else None))
        check("无词时间输出 structure 合法",
              bool(nt) and TR.validate({"language": "en-US", "segments": nt}, FPS) == [],
              TR.validate({"language": "en-US", "segments": nt}, FPS) if nt else None)
    except Exception as e:
        check("无词时间对齐成功", False, "%s: %s" % (type(e).__name__, e))
    # 有我们自己的逐字时间时仍优先用真实时间
    ours_times = [("Hello", 0.0, 0.6), (" world", 0.6, 1.1), (" this", 1.1, 1.5),
                  (" is", 1.5, 1.8), (" a", 1.8, 2.1), (" test", 2.1, 2.8)]
    nt2, rep2, st2 = CA.align([notime], [(0.0, 3.0, "Hello world, this is a test", ours_times)], FPS)
    check("无词时间 + 逐字时间：timed_segs>0", st2.get("timed_segs", 0) > 0, st2.get("timed_segs"))
    check("无词时间 + 逐字时间：正文保留空格",
          nt2 and nt2[0]["text"] == "Hello world, this is a test",
          nt2[0]["text"] if nt2 else None)

    print("[7] 静音段 / 零时长段 / 说话人结构原样保留")
    off7 = [
        seg("(Music)", 0.0, 1.0, "Speaker 1", words=[{"text": "(Music)"}]),
        seg("Hello", 1.0, 2.0, "Speaker 2", words=[{"start": tc(1.0), "end": tc(2.0), "text": "Hello"}]),
        seg("Zero", 2.0, 2.0, "Speaker 2", words=[{"start": tc(2.0), "end": tc(2.0), "text": "Zero"}]),
        seg("World", 2.0, 3.0, "Speaker 1", words=[{"start": tc(2.0), "end": tc(3.0), "text": "World"}]),
    ]
    ours7 = [(1.0, 2.0, "Hello", []), (2.0, 3.0, "World", [])]
    n7, r7, s7 = CA.align(off7, ours7, FPS)
    check("段数保持 4", len(n7) == 4, len(n7))
    check("静音段原样保留", n7 and n7[0]["text"] == "(Music)" and n7[0].get("speaker") == "Speaker 1",
          n7[0] if n7 else None)
    check("零时长段原样保留", n7 and n7[2]["start"] == n7[2]["end"] == tc(2.0),
          n7[2] if len(n7) > 2 else None)
    check("逐段说话人未变",
          [x.get("speaker") for x in n7] == ["Speaker 1", "Speaker 2", "Speaker 2", "Speaker 1"],
          [x.get("speaker") for x in n7])
    check("硬校验通过", not CA.verify(off7, n7, FPS), CA.verify(off7, n7, FPS))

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
