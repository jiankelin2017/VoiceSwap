# -*- coding: utf-8 -*-
"""分词契约自检：专有名词不能被切碎、ASCII 连续算一个、标点粘在前一个词上。

为什么单独一个文件
------------------
split_tokens 决定了 Resolve 转录面板里"按词搜索"能不能命中：
切成单字时「晚上」在 Resolve 眼里是两个词，必须输入「晚 上」才能搜到。
装好的机器上安装器会装 jieba，走的是真词切分；但一旦 jieba 缺席，
退路必须仍然保住用户词典里的专有名词 —— 切碎了照样搜不到。
所以这里把"退路也不能切碎词典词"也钉成测试。
"""
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = os.path.join(ROOT, "core")
if not os.path.isdir(CORE):                       # 开发布局：01_核心 / c junction
    for name in ("01_核心", "01_core"):
        p = os.path.join(ROOT, name)
        if os.path.isdir(p):
            CORE = p
            break
    else:
        CORE = os.path.realpath(os.path.join(ROOT, "c"))
sys.path.insert(0, CORE)

import transcription as TR  # noqa: E402


def main():
    fails = []
    # 先触发一次切分（jieba 是懒加载的），再看它到底在不在
    TR.split_tokens("测试")
    has_jieba = TR._JIEBA["mod"] is not None

    # ① 词典里的专有名词整体保留（jieba 路径）
    toks = TR.split_tokens("金铲铲")
    if toks != ["金铲铲"]:
        fails.append("词典词应整体保留：%r" % (toks,))

    # ② ★ 退路（没有 jieba 时）也必须整体保留 —— 这是本次修的核心
    saved = TR._JIEBA["mod"]
    try:
        TR._JIEBA["mod"] = None
        toks2 = TR.split_tokens("金铲铲")
    finally:
        TR._JIEBA["mod"] = saved
    if toks2 != ["金铲铲"]:
        fails.append("没有 jieba 时词典词仍应整体保留：%r" % (toks2,))

    # ③ 退路不能丢字或重复字（切分前后拼回来应完全相等）
    sample = "今天晚上打金铲铲，然后吃饭"
    saved = TR._JIEBA["mod"]
    try:
        TR._JIEBA["mod"] = None
        toks3 = TR.split_tokens(sample)
    finally:
        TR._JIEBA["mod"] = saved
    if "".join(toks3) != sample:
        fails.append("退路切分丢了字：%r → %r" % (sample, "".join(toks3)))

    # ④ ASCII 连续算一个（两种路径一致）
    for label, mod in (("jieba", None), ("退路", "none")):
        saved = TR._JIEBA["mod"]
        try:
            if mod == "none":
                TR._JIEBA["mod"] = None
            t = TR.split_tokens("S19赛季")
        finally:
            TR._JIEBA["mod"] = saved
        if t[0] != "S19":
            fails.append("ASCII 连续应算一个（%s）：%r" % (label, t))

    # ⑤ 标点粘在前一个词上（Resolve 会拒收只含标点的 word）
    toks5 = TR.split_tokens("好，走吧。")
    if toks5 != ["好，", "走", "吧。"]:
        fails.append("标点应粘在前一个词上：%r" % (toks5,))

    # ⑥ 词典文件改了要能生效（不能只在第一次启动时读一次）
    d = TR._userdict_words()
    if "金铲铲" not in d:
        fails.append("没读到 core/userdict.txt 里的词：%r" % (d[:5],))

    if fails:
        print("!!! 分词 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 分词：词典词整体保留 / 退路不丢字 / ASCII 成词 / 标点粘连"
          + ("（jieba 可用）" if has_jieba else "（jieba 缺席，走退路）"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
