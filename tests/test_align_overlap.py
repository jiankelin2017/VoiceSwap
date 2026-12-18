# -*- coding: utf-8 -*-
"""结构对齐的写入合法性回归：短段拥挤 / 零时长段 / 真实逐字时间下的切点。

背景（2026-12-18 真机日志）：
  60fps 素材 196 段，对齐产出 92 段后写入被拒：
  「转录结构不合规：第 7 段 word 与前一个重叠/倒退；…」
  第 7 段只有 7 帧（00:01:58:43~00:01:58:50，官方 1 个词「是的」），
  对齐却塞进了 11 个词；同时官方第 159 段是零时长段（start==end）。

钉住的不变量：
  ① _quantize_words：段内帧数 < 词数时先合并相邻词，输出绝不允许
     零时长 / 重叠 / 越界，拼接文字一字不变。
  ② align：真实逐字时间覆盖时，块边界的强加成不能让短段吞掉大段文字。
  ③ align：官方零时长段原样保留，不把后续段顶到重叠。
  ④ validate：只放行「官方原样保留的零时长段」，正常段零时长词仍要拒。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.join(os.path.dirname(HERE), "core")
sys.path.insert(0, CORE)

import chain_align as CA      # noqa: E402
import transcription as TR    # noqa: E402

FPS = 60.0
fails = 0


def check(name, cond, detail=""):
    global fails
    print("  %-46s %s %s" % (name, "OK" if cond else "FAIL",
                              "" if cond else detail))
    if not cond:
        fails += 1


def fr(tc):
    return TR.tc_to_frame(tc, FPS)


def tc(sec):
    return CA.s2tc(sec, FPS)


def split_words(text, s, e, per=2):
    """按 per 字切词，词时间按字均分。"""
    n = len(text)
    if n <= 0:
        return []
    span = max(float(e) - float(s), 0.0)
    out, i = [], 0
    while i < n:
        k = min(per, n - i)
        out.append({"start": tc(s + span * i / n),
                    "end": tc(s + span * (i + k) / n),
                    "text": text[i:i + k]})
        i += k
    return out


def seg(text, a, b, words=None):
    return {"start": tc(a), "end": tc(b), "text": text,
            "words": split_words(text, a, b) if words is None else words}


def check_doc_valid(new_segs, label):
    """写出前的全部硬约束：词为正、单调不减、且通过 transcription.validate。"""
    prev = -1
    bad = []
    for i, sg in enumerate(new_segs):
        if CA.is_placeholder(sg.get("text")):
            continue
        sf, ef = fr(sg["start"]), fr(sg["end"])
        ws = sg.get("words") or []
        if sf == ef and all(fr(w["start"]) == fr(w["end"]) for w in ws):
            continue                     # 官方原样保留的零时长段（validate 放行）
        for w in ws:
            a, b = fr(w["start"]), fr(w["end"])
            if b <= a:
                bad.append("段%d 非正 %s-%s" % (i + 1, w["start"], w["end"]))
            if a < prev:
                bad.append("段%d 重叠/倒退 %s" % (i + 1, w["start"]))
            prev = max(prev, b)
    check(label + "：逐词正时长且不重叠", not bad, str(bad[:3]))
    issues = TR.validate({"language": "zh-CN", "segments": new_segs}, FPS)
    check(label + "：validate 通过", not issues, str(issues[:3]))


print("[1] _quantize_words：7 帧短段塞 11 个词 → 合并后合法")
lo_sec = CA.tc2s("00:01:58:43", FPS)
hi_sec = CA.tc2s("00:01:58:50", FPS)
texts = ["字", "打", "在", "公屏", "上，", "好", "不", "好？", "是的", "感谢", "你"]
words = []
for i, t in enumerate(texts):
    s = lo_sec + i * 0.02
    words.append({"start": tc(s), "end": tc(s + 0.03), "text": t})
want = "".join(texts)
res = CA._quantize_words(words, FPS, tc(lo_sec), tc(hi_sec))
check("返回词数 ≤ 段内帧数 7", 0 < len(res) <= 7, "实际 %d" % len(res))
check("拼接文字一字不变", "".join(w["text"] for w in res) == want,
      "".join(w["text"] for w in res))
ok = True
prev = fr(tc(lo_sec)) - 1
for w in res:
    a, b = fr(w["start"]), fr(w["end"])
    if not (a >= fr(tc(lo_sec)) and b <= fr(tc(hi_sec)) and b > a and a >= prev):
        ok = False
    prev = max(prev, b)
check("逐词正时长 / 不重叠 / 不越段界", ok,
      str([(w["start"], w["end"], w["text"]) for w in res]))
check("整段词都落在 7 帧窗口内",
      all(fr(w["start"]) >= 7123 and fr(w["end"]) <= 7130 for w in res))

print("\n[2] _quantize_words：正常宽松段保持逐词原样（不误合并）")
txt = "今天天气不错我们出去走走"
ws = [{"start": tc(10.0 + i * 0.2), "end": tc(10.0 + i * 0.2 + 0.15), "text": ch}
      for i, ch in enumerate(txt)]
res2 = CA._quantize_words(ws, FPS, tc(10.0), tc(15.0))
check("词数不变", len(res2) == len(txt), "%d vs %d" % (len(res2), len(txt)))
check("拼接文字不变", "".join(w["text"] for w in res2) == txt)

print("\n[3] align：真实逐字时间时，短官方段不被块边界强加成塞爆")
official = [
    seg("好的好的好的", 0.0, 2.0),
    seg("是的", 2.0, 2.0 + 7.0 / FPS),
    seg("(Music)", 2.0 + 7.0 / FPS, 3.0),
    seg("感谢你们大家", 3.0, 5.0),
]
our_text = "好的好的好的好的好的是的感谢你们大家"
# 一个我们自己的识别块从 0 持续到 5 秒；词时间真实：前 15 字靠近 0~2 秒，
# 「是的」贴着 2 秒，后面的「感谢…」从 3 秒起。块边界 5.0s 离官方 2.117s
# 超过 2 秒强加成曾经能拉过去的范围也会造成错切 —— 这里把块边界设在 3.5s
# 内验证短段不会吞进整块。
wlist = []
pieces = ["好的", "好的", "好的", "好的", "好的", "是的", "感谢", "你们", "大家"]
t_cursor = 0.0
for i, p in enumerate(pieces):
    if i < 5:
        a, b = i * 0.38, i * 0.38 + 0.3
    elif i == 5:
        a, b = 1.98, 2.02
    else:
        a, b = 3.0 + (i - 6) * 0.55, 3.0 + (i - 6) * 0.55 + 0.45
    for k, ch in enumerate(p):
        d = (b - a) / len(p)
        wlist.append((ch, a + k * d, a + (k + 1) * d))
# attach_words 的入参格式：块 (s,e,text) + 全局词 [(字, abs_s, abs_e)]
blocks = [(0.0, 3.6, our_text)]
wabs = [(ch, t, e) for ch, t, e in wlist]
our = CA.attach_words(blocks, wabs)
new, _rep, st = CA.align(official, our, FPS, strip=True)
check("走 borrow 模式并填入", st.get("mode") == "borrow" and st.get("filled", 0) > 0,
      str(st.get("mode")))
check("第 2 段（7 帧「是的」）词数 ≤ 7",
      len(new[1].get("words") or []) <= 7,
      "实际 %d：%s" % (len(new[1].get("words") or []),
                       [w["text"] for w in new[1].get("words") or []]))
check("第 1 段没有吞掉后面的「是的/感谢」",
      "感谢" not in new[0]["text"],
      "段1=%r" % new[0]["text"])
check_doc_valid(new, "短段对齐")
check("硬校验（段数/时间码/说话人）通过",
      CA.verify(official, new, FPS) == [], str(CA.verify(official, new, FPS)))

print("\n[4] align：官方零时长段原样保留，不顶坏后续段")
official2 = [
    seg("[Music]", 0.0, 2.0, words=[{"start": tc(0), "end": tc(2), "text": "[Music]"}]),
    seg("今天我们来聊一聊显卡", 2.0, 6.0),
    {"start": tc(6.0), "end": tc(6.0), "text": "唉",
     "words": [{"start": tc(6.0), "end": tc(6.0), "text": "唉"}]},
    seg("(Music)", 6.0, 7.0, words=[{"start": tc(6.0), "end": tc(7.0), "text": "(Music)"}]),
    seg("跑大模型会爆掉", 7.0, 10.0),
]
our2 = [(2.0, 6.0, "今天我们来聊一聊显卡", []),
        (6.0, 6.5, "唉", []),
        (7.0, 10.0, "跑大模型会爆掉", [])]
new2, rep2, st2 = CA.align(official2, our2, FPS, strip=True)
check("走 borrow 模式", st2.get("mode") == "borrow", str(st2.get("mode")))
check("零时长段原样保留",
      new2[2] == official2[2], str(new2[2]))
check("后续段照常换字",
      "跑大模型会爆掉" in (new2[4].get("text") or ""), str(new2[4].get("text")))
check("报告里标注零时长段", any("时长为 0" in x for x in rep2), str(rep2[:3]))
check_doc_valid(new2, "零时长段对齐")
check("硬校验通过", CA.verify(official2, new2, FPS) == [])

print("\n[5] validate：只放行零时长段里的官方零时长词")
bad_doc = {"segments": [
    {"start": tc(0), "end": tc(1), "text": "你好",
     "words": [{"start": tc(0.2), "end": tc(0.2), "text": "你"},
               {"start": tc(0.2), "end": tc(0.8), "text": "好"}]}]}
iss = TR.validate(bad_doc, FPS)
check("正常段里的零时长词仍被拒", any("时长非正" in x for x in iss), str(iss))
ok_doc = {"segments": [
    {"start": tc(0), "end": tc(0), "text": "唉",
     "words": [{"start": tc(0), "end": tc(0), "text": "唉"}]},
    {"start": tc(0), "end": tc(1), "text": "好",
     "words": [{"start": tc(0), "end": tc(1), "text": "好"}]}]}
iss2 = TR.validate(ok_doc, FPS)
check("零时长段里的官方零时长词放行", iss2 == [], str(iss2))

print("\n%s（%d 项失败）" % ("全部通过" if fails == 0 else "有失败", fails))
sys.exit(1 if fails else 0)
