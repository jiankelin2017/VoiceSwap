# -*- coding: utf-8 -*-
"""#4 / #6 的离线自检：断句质量统计、写入后结构衰减度量。

不连 Resolve、不跑模型。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "core"))

import chain_align as CA      # noqa: E402
import transcription as TR    # noqa: E402

FPS = 25


def split_words(text, s, e, per=2):
    """按 per 字切"词" —— 夹具要像真实 Resolve 输出（实测 词/字 0.64~0.72）。"""
    n = len(text)
    if n <= 0:
        return []
    span = max(float(e) - float(s), 1e-3)
    out, i = [], 0
    while i < n:
        k = min(per, n - i)
        a = s + span * i / n
        b = s + span * (i + k) / n
        out.append({"start": CA.s2tc(a, FPS), "end": CA.s2tc(b, FPS),
                    "text": text[i:i + k]})
        i += k
    return out


def mk(s, e, text, speaker=""):
    d = {"start": CA.s2tc(s, FPS), "end": CA.s2tc(e, FPS), "text": text,
         "words": split_words(text, s, e)}
    if speaker:
        d["speaker"] = speaker
    return d


def check(name, cond, detail=""):
    print("%-50s %s %s" % (name, "OK" if cond else "FAIL", detail))
    return 0 if cond else 1


fails = 0

# ── #4-1：borrow 模式下超长段必须被统计出来（fat / max_chars）────────
#   构造：3 段各 3 秒（均 3s、均 14.7 字、最长词 3s → 结构判定"可用"），
#   但第 3 段有 40 字 → 应该报 fat=1。
official = [mk(0.0, 3.0, "一二"),
            mk(3.0, 6.0, "三四"),
            mk(6.0, 9.0, "五六七八" * 10)]
our = [(0.0, 3.0, "一二", []), (3.0, 6.0, "三四", []),
       (6.0, 9.0, "五六七八" * 10, [])]
new, _, st = CA.align(official, our, FPS, strip=True)
print("\n[#4-1] borrow 模式 + 一段 40 字")
print("  mode=%s fat=%s max_chars=%s mute=%s"
      % (st.get("mode"), st.get("fat"), st.get("max_chars"), st.get("mute")))
fails += check("  走 borrow 模式", st.get("mode") == "borrow",
               str(st.get("mode")))
fails += check("  统计出超长段（fat>=1）", st.get("fat", 0) >= 1,
               "fat=%s max=%s" % (st.get("fat"), st.get("max_chars")))
fails += check("  max_chars 反映真实最长段（切点会挪 1-2 字，容差）",
               st.get("max_chars", 0) >= 35,
               "max_chars=%s" % st.get("max_chars"))

# ── #4-2：正常短段 → fat 为 0 ────────────────────────────────────────
official2 = [mk(0.0, 2.0, "今天天气不错"), mk(2.0, 4.0, "我们出去走走")]
our2 = [(0.0, 2.0, "今天天气不错", []), (2.0, 4.0, "我们出去走走", [])]
_, _, st2 = CA.align(official2, our2, FPS, strip=True)
print("\n[#4-2] 正常短段")
print("  mode=%s fat=%s max_chars=%s" % (st2.get("mode"), st2.get("fat"),
                                        st2.get("max_chars")))
fails += check("  无超长段", st2.get("fat") == 0)
fails += check("  最长段 6 字", st2.get("max_chars") == 6,
               "实际 %s" % st2.get("max_chars"))

# ── #6-1：模拟 Resolve 重排（4 段合成 2 段）─────────────────────────
w = [mk(0.0, 5.0, "一二", "S1"), mk(5.0, 10.0, "三四", "S1"),
     mk(10.0, 15.0, "五六", "S2"), mk(15.0, 20.0, "七八", "S2")]
r = [mk(0.0, 10.0, "一二三四", "S1"), mk(10.0, 20.0, "五六七八", "S2")]
mm = TR.measure_struct({"segments": w}, {"segments": r}, FPS)
print("\n[#6-1] 4 段 → 2 段（同 speaker 合并）")
print("  写入 %d 段/%d 词 → 回读 %d 段/%d 词  存活 %d  冲突 %d"
      % (mm["w_segs"], mm["w_words"], mm["r_segs"], mm["r_words"],
         mm["spk_alive"], mm["spk_clash"]))
fails += check("  段数对", mm["w_segs"] == 4 and mm["r_segs"] == 2)
fails += check("  说话人存活 2 段", mm["spk_alive"] == 2,
               "实际 %s" % mm["spk_alive"])
fails += check("  无冲突", mm["spk_clash"] == 0)

# ── #6-2：合并跨了两个说话人 → 冲突必须被抓到 ────────────────────────
r2 = [mk(0.0, 20.0, "一二三四五六七八", "S1")]
mm2 = TR.measure_struct({"segments": w}, {"segments": r2}, FPS)
print("\n[#6-2] 4 段 → 1 段（跨两个说话人）")
print("  存活 %d  冲突 %d" % (mm2["spk_alive"], mm2["spk_clash"]))
fails += check("  冲突被识别（1 段）", mm2["spk_clash"] == 1,
               "实际 %s" % mm2["spk_clash"])

# ── #6-3：空输入不炸、给 -1 ──────────────────────────────────────────
mm3 = TR.measure_struct({"segments": []}, {"segments": []}, FPS)
fails += check("空输入返回 -1 而不是抛异常",
               mm3["w_words"] == -1 and mm3["spk_alive"] == -1, str(mm3))
mm4 = TR.measure_struct(None, None, FPS)
fails += check("None 输入也不炸", mm4["w_segs"] == 0, str(mm4))

print("\n%s（%d 项失败）" % ("全部通过" if fails == 0 else "有失败", fails))
sys.exit(1 if fails else 0)
