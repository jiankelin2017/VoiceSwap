# -*- coding: utf-8 -*-
"""1.3.6.4 逐字时间接线：attach_words / _char_anchors / _word_spans(our_times) / align。

背景
----
1.3.6.3 解决了「粗剪粒度」：每词 2 字，选中「测试」只剪 0.4 秒。但词的时间
还是「官方词槽 → 我们的字」等比换算 + 吸附，误差 0.2~0.4 秒，表现就是
用户说的「个别字幕和下面的时间轴对不上」。

根因在 daemon.py:706：
    our = [(float(s), float(e), t, []) for s, e, t in blocks]
                                      ↑ 第四个字段恒空
我们自己的逐字时间（对齐器给的，精确到字）在这一步被整体丢掉。

本文件钉死四件事：
  1. attach_words()  按时间窗把全局词时间切进块里，相对时间正确
  2. _char_anchors() 逐字时间 → 采样点，坏数据要返回 None
  3. _word_spans()   有 our_times 时用真实时间，不再吸附
  4. align()         端到端：our_segs 带上词时间后 timed_segs > 0，时间对得上
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CORE = os.path.join(ROOT, "core")
for p in (ROOT, CORE):
    if p not in sys.path:
        sys.path.insert(0, p)

import chain_align as CA

FPS = 25.0
fails = 0


def check(name, cond, extra=""):
    global fails
    print("  %-48s %s %s" % (name, "OK" if cond else "FAIL", extra if not cond else ""))
    if not cond:
        fails += 1
    return 0 if cond else 1


def tc(sec):
    return CA.s2tc(sec, FPS)


def s(t):
    return CA.tc2s(t, FPS)


print("[1] attach_words：按文字对位，转成块内相对时间")
blocks = [(0.0, 2.0, "示例既是"), (2.0, 4.0, "处理的")]
wabs = [("示例", 0.0, 0.7), ("既是", 0.7, 1.5),
        ("处理", 2.0, 2.8), ("的", 2.8, 3.2)]
our = CA.attach_words(blocks, wabs)
check("块数不变", len(our) == 2, str(len(our)))
check("每块都是 4 元组", all(len(x) == 4 for x in our))
check("块 0 拿到 2 个词片段", len(our[0][3]) == 2, str(our[0][3]))
check("块 0 第一段是「示例」且从 0 起",
      our[0][3][0][0] == "示例" and abs(our[0][3][0][1]) < 1e-6, str(our[0][3][0]))
check("块 0 第二段「既是」接在 0.70",
      our[0][3][1][0] == "既是" and abs(our[0][3][1][1] - 0.70) < 1e-6,
      str(our[0][3][1]))
check("块 1 相对时间重新归零",
      abs(our[1][3][0][1]) < 1e-6, str(our[1][3][0]))
check("块 1 第二段「的」用词的真实起止（2.8~3.2 → 0.80~1.20）",
      our[1][3][1][0] == "的" and abs(our[1][3][1][1] - 0.80) < 0.02,
      str(our[1][3][1]))
check("每块拼起来 = 块文字",
      all("".join(p for p, _a, _b in x[3]) == x[2] for x in our),
      str([("".join(p for p, _a, _b in x[3]), x[2]) for x in our]))
check("时间都落在块内",
      all(0 <= a < b <= e - st + 1e-6
          for st, e, _t, ws in our for _w, a, b in ws))

print("\n[2] attach_words：块从词中间开始时按块边界裁剪")
our2 = CA.attach_words([(0.5, 2.0, "既是")], wabs)
check("文字对上了", len(our2[0][3]) == 1, str(our2[0][3]))
check("起止被裁到块内（0.20~1.00）",
      abs(our2[0][3][0][1] - 0.20) < 0.02 and abs(our2[0][3][0][2] - 1.00) < 0.02,
      str(our2[0][3][0]))
check("拼起来 = 块文字", "".join(p for p, _a, _b in our2[0][3]) == "既是")
our2b = CA.attach_words([(4.5, 5.0, "完全对不上")], wabs)
check("文字对不上 → 空列表（宁可不用）", our2b[0][3] == [], str(our2b[0][3]))

print("\n[3] attach_words：没有词时间时退回空列表（不炸）")
our3 = CA.attach_words(blocks, None)
check("仍返回 4 元组", all(len(x) == 4 for x in our3))
check("第 4 项是空列表", all(x[3] == [] for x in our3))
our4 = CA.attach_words([], wabs)
check("空块表返回空", our4 == [])

print("\n[4] _stream_bounds：逐字【边界】时间（长度 = 字数 + 1）")
# 两个词：示例(0.0~0.8) 既是(1.0~1.4)，中间 0.2 秒停顿
bt, real = CA._stream_bounds(0.0, 2.0, "示例既是",
                             [("示例", 0.0, 0.8), ("既是", 1.0, 1.4)], True)
check("用上了词时间", real is True)
check("长度 = 字数 + 1", len(bt) == 5, str(len(bt)))
check("第 0 个边界 = 词起点 0.0", abs(bt[0] - 0.0) < 1e-6, str(bt))
check("第 2 个边界 = 第二个词起点 1.0（不是中点插值）",
      abs(bt[2] - 1.0) < 1e-6, str(bt))
check("最后一个边界 = 词终点 1.4", abs(bt[4] - 1.4) < 1e-6, str(bt))
check("边界单调不减", all(bt[i] <= bt[i + 1] for i in range(len(bt) - 1)))
bt2, real2 = CA._stream_bounds(0.0, 2.0, "对不上", [("示例", 0.0, 0.8)], True)
check("文字对不上 → real=False", real2 is False)
check("退回均分也仍是 字数+1", len(bt2) == 4, str(len(bt2)))

print("\n[5] _seg_char_times：带标点的正文也能对上边界")
arr = CA._seg_char_times(0.0, 2.0, "示例，既是",
                         [("示例", 0.0, 0.8), ("既是", 1.0, 1.4)], True)
check("长度 = len(text)+1（标点算位）", len(arr) == 6, str(len(arr) if arr else 0))
check("逗号位置的边界 = 后面那个字的边界",
      abs(arr[2] - arr[3]) < 1e-6, str(arr))
check("整体单调不减", all(arr[i] <= arr[i + 1] for i in range(len(arr) - 1)))
check("没有词时间 → None（不返回假时间）",
      CA._seg_char_times(0.0, 2.0, "示例", [], True) is None)

print("\n[6] _word_spans：有 our_times（边界数组）就用真实边界，不吸附")
TEXT = "示例既是处理的"
# 边界时间（长度 = 7 字 + 1）：
#   示例 b0~b2 = 0.0/0.4/0.8（b2 被下一个词的起点 1.0 取代，中间有 0.2s 停顿）
#   既是 b2~b4 = 1.0/1.2/1.4  处理的 b4~b7 = 1.5/1.67/1.83/2.0
ct = [0.0, 0.4, 1.0, 1.2, 1.5, 1.667, 1.833, 2.0]
ws = CA._word_spans(TEXT, FPS, tc(0.0), tc(2.0), words=None, our_times=ct)
check("词不为空", len(ws) > 0, str(len(ws)))
check("拼接不变", "".join(w["text"] for w in ws) == TEXT,
      "".join(w["text"] for w in ws))
check("「处理」整词没被劈开", any("处理" in w["text"] for w in ws),
      str([w["text"] for w in ws]))
zhi = [w for w in ws if "处理" in w["text"]][0]
check("「处理」起点 = 边界 1.50s（精确，不是中点插值 0.90）",
      abs(s(zhi["start"]) - 1.50) < 0.05, "%.2f vs 1.50" % s(zhi["start"]))
ji = [w for w in ws if w["text"] == "既"][0]
check("「既」起点 = 边界 1.00s（「既是」被 jieba 拆成 既/是）",
      abs(s(ji["start"]) - 1.00) < 0.05, "%.2f vs 1.00" % s(ji["start"]))
check("时间单调递增",
      all(s(ws[i]["start"]) <= s(ws[i + 1]["start"]) for i in range(len(ws) - 1)))

print("\n[7] _word_spans：没有 our_times 时退回官方词槽（行为不变）")
off_words = [{"start": tc(0.0), "end": tc(0.5), "text": "事例"},
             {"start": tc(0.5), "end": tc(1.0), "text": "既是"},
             {"start": tc(1.0), "end": tc(2.0), "text": "处理的"}]
ws2 = CA._word_spans(TEXT, FPS, tc(0.0), tc(2.0), words=off_words, our_times=None)
check("仍能出词", len(ws2) > 0)
check("拼接不变", "".join(w["text"] for w in ws2) == TEXT)
check("时间落在段内",
      all(0 <= s(w["start"]) <= s(w["end"]) <= 2.0 + 1e-6 for w in ws2))

print("\n[8] remap_words 透传 our_times")
w1 = CA.remap_words(None, TEXT, FPS, seg_start=tc(0.0), seg_end=tc(2.0),
                    word_level=True, our_times=ct)
w2 = CA.remap_words(None, TEXT, FPS, seg_start=tc(0.0), seg_end=tc(2.0),
                    word_level=True, our_times=None)
check("两种来源都能落帧且单调",
      all(s(x["start"]) < s(x["end"]) for x in w1 + w2))

print("\n[9] align 端到端：our_segs 带上词时间 → timed_segs > 0")
official = {
    "language": "zh-CN",
    "segments": [
        {"start": tc(0.0), "end": tc(4.0),
         "text": "事例既是处理的也是测试的",
         "words": [{"start": tc(0.0), "end": tc(0.8), "text": "事例"},
                   {"start": tc(0.8), "end": tc(1.6), "text": "既是"},
                   {"start": tc(1.6), "end": tc(2.6), "text": "处理的"},
                   {"start": tc(2.6), "end": tc(3.2), "text": "也是"},
                   {"start": tc(3.2), "end": tc(4.0), "text": "测试的"}]},
    ],
}
TXT = "示例既是处理的，也是测试的"
rel = [("示例", 0.0, 0.8), ("既是", 0.8, 1.6), ("处理", 1.6, 2.6),
       ("的", 2.6, 3.2), ("也是", 3.2, 3.6), ("测试", 3.6, 4.0),
       ("的", 4.0, 4.0 + 0.01)]
our_segs = [(0.0, 4.05, TXT, rel)]
new, rep, st = CA.align(official["segments"], our_segs, FPS)
check("段数 1→1", len(new) == 1, str(len(new)))
check("timed_segs = 1（用上了逐字时间）", st.get("timed_segs") == 1,
      str(st.get("timed_segs")))
check("our_words 记到了", st.get("our_words") == len(rel), str(st.get("our_words")))
check("校验通过（时间码/说话人未变）",
      CA.verify(official["segments"], new, FPS) == [],
      str(CA.verify(official["segments"], new, FPS)))
check("正文带逗号、没句号", "，" in new[0]["text"] and "。" not in new[0]["text"],
      new[0]["text"])
check("词拼接 = 正文", "".join(w["text"] for w in new[0]["words"]) == new[0]["text"],
      "".join(w["text"] for w in new[0]["words"]))
yy = [w for w in new[0]["words"] if "测试" in w["text"]]
check("「测试」还在（没被劈开）", len(yy) == 1, str([w["text"] for w in new[0]["words"]]))
if yy:
    check("「测试」起点贴合我们给的时间 3.6s（±0.15s）",
          abs(s(yy[0]["start"]) - 3.6) < 0.15, "%.2f vs 3.60" % s(yy[0]["start"]))
check("报告里有 [时间] 行", any(x.startswith("[时间]") for x in rep), str(rep[:3]))

print("\n[10] 反证：不给词时间时 timed_segs = 0（退回官方词槽）")
new2, rep2, st2 = CA.align(official["segments"], [(0.0, 4.0, TXT, [])], FPS)
check("timed_segs = 0", st2.get("timed_segs") == 0, str(st2.get("timed_segs")))
check("仍然能出段", len(new2) == 1 and new2[0]["words"])
check("报告里给出降级提示",
      any("退回官方词槽" in x for x in rep2), str(rep2[:3]))

print("\n全部%s（%d 项失败）" % ("通过" if not fails else "失败", fails))
sys.exit(1 if fails else 0)
