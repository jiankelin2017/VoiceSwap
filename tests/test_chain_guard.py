# -*- coding: utf-8 -*-
"""对齐链路的三道闸：非语音标记认全 / 结构不可用就不写 / 静音段幻听剔除。

不连 Resolve、不跑模型。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "core"))

import chain_align as CA  # noqa: E402

FPS = 25
fails = 0


def check(name, ok, detail=""):
    global fails
    print("  %-42s %s %s" % (name, "OK" if ok else "FAIL", detail))
    if not ok:
        fails += 1


def words_of(text, s, e, per=2):
    """按 per 字切词，时间按字数摊 —— 贴近真实 Resolve 的词/字比。"""
    n = len(text)
    if not n:
        return []
    span = max(float(e) - float(s), 1e-3)
    out, i = [], 0
    while i < n:
        k = min(per, n - i)
        out.append({"start": CA.s2tc(s + span * i / n, FPS),
                    "end": CA.s2tc(s + span * (i + k) / n, FPS),
                    "text": text[i:i + k]})
        i += k
    return out


def seg(text, a, b, speaker=""):
    d = {"start": CA.s2tc(a, FPS), "end": CA.s2tc(b, FPS), "text": text,
         "words": words_of(text, a, b)}
    if speaker:
        d["speaker"] = speaker
    return d


print("[1] is_placeholder 认全官方非语音标记")
YES = ["(...)", "[Music]", "(Music)", "(singing in foreign language)",
       "[Applause]", "♪", "  ", "(...)(...)"]
NO = ["示例", "（笑）好的", "(...)\n好的", "Music"]
for t in YES:
    check("占位：%r" % (t,), CA.is_placeholder(t) is True)
for t in NO:
    check("有声：%r" % (t,), CA.is_placeholder(t) is False)

print("\n[2] 结构不可用（词槽严重不足的形状）→ 一个字都不写")
bad = [{"start": CA.s2tc(0, FPS), "end": CA.s2tc(212, FPS),
        "text": "啊" * 228,
        "words": [{"start": CA.s2tc(0, FPS), "end": CA.s2tc(70, FPS), "text": "啊"},
                  {"start": CA.s2tc(70, FPS), "end": CA.s2tc(140, FPS), "text": "啊"},
                  {"start": CA.s2tc(140, FPS), "end": CA.s2tc(212, FPS), "text": "啊"}]}]
ours = [(0.0, 1.0, "这是我们的识别结果", [])]
new_segs, rep, st = CA.align(bad, ours, FPS, strip=True)
check("不产出任何段", new_segs == [], repr(new_segs)[:40])
check("mode = refuse", st.get("mode") == "refuse", st.get("mode"))
check("报告说明不写", any("不写" in x for x in rep), rep[:1])

print("\n[3] 官方结构可用时，静音段整段的幻听字被剔除")
official = [seg("[Music]", 0.0, 30.0),
            seg("你好世界", 30.0, 40.0)]
our_mix = [(2.0, 3.0, "啊", []),          # 整段落在音乐里 → 幻听
           (30.5, 35.0, "你好世界", [])]
new3, rep3, st3 = CA.align(official, our_mix, FPS, strip=True)
check("静音段原样保留", new3[0]["text"] == "[Music]", new3[0]["text"])
check("幻听字没写进正文", "啊" not in new3[1]["text"], new3[1]["text"])
check("有声段文字正确", new3[1]["text"] == "你好世界", new3[1]["text"])
check("统计 mute_segs = 1", st3.get("mute_segs") == 1, st3.get("mute_segs"))
check("统计 mute_chars = 1", st3.get("mute_chars") == 1, st3.get("mute_chars"))
check("段数与官方一致", len(new3) == len(official), len(new3))

print("\n[4] 半段压线的识别段不被误删")
official4 = [seg("(Music)", 0.0, 10.0), seg("说话内容", 10.0, 20.0)]
our4 = [(9.8, 12.0, "说话内容", [])]      # 起点在音乐段内、跨到有声段
new4, _, st4 = CA.align(official4, our4, FPS, strip=True)
check("跨线的不删", st4.get("mute_segs") == 0, st4.get("mute_segs"))
check("文字保留", "说话内容" in new4[1]["text"], new4[1]["text"])

print("\n[5] align_own / verify_own 已彻底删除")
check("没有 align_own", not hasattr(CA, "align_own"))
check("没有 verify_own", not hasattr(CA, "verify_own"))
check("verify 还在（borrow 校验）", hasattr(CA, "verify"))

print("\n%s（%d 项失败）" % ("全部通过" if fails == 0 else "有失败", fails))
sys.exit(1 if fails else 0)
