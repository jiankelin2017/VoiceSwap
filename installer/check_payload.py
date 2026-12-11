# -*- coding: utf-8 -*-
"""出包前校验 payload：它必须和源码逐字节一致，且不能带着已知的老 bug。

为什么要有这一步
----------------
payload/ 是每次 build.bat 从源码重建的，但它【不】进 git（.gitignore 里）——
所以它既可能漏拷某个文件，也可能带着上一版的旧代码。
真出过事：1.3.1.0 修好了 make_vbs() 的引号配对（开机自启 800A0401），
可发布包里内嵌的面板还是旧写法 —— 源码对了、产物没跟上，
守护进程的开机自启从来没成功过。

所以这里把两条钉成硬闸：
  ① payload 里的每个 .py 必须和源码逐字节一致；
  ② 几个"修过但产物没跟上"的关键点必须在产物里。

用法：py -3 check_payload.py [payload 目录]
退出码：0 = 通过；1 = 有问题（build.bat 会中止出包）
"""
import hashlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _digest(path):
    with open(path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


def check(payload):
    problems = []

    # ① 逐字节一致
    stale = []
    for sub in ("core", "scripts"):
        src_dir = os.path.join(ROOT, sub)
        dst_dir = os.path.join(payload, sub)
        if not os.path.isdir(src_dir):
            continue
        for fn in sorted(os.listdir(src_dir)):
            if not fn.endswith(".py"):
                continue
            # 研究用脚本：build.bat 故意把它们剔出包外，不算"缺失"
            if (sub, fn) in (("core", "dbcanary.py"), ("scripts", "canary.py")):
                continue
            src = os.path.join(src_dir, fn)
            dst = os.path.join(dst_dir, fn)
            if not os.path.exists(dst):
                stale.append("%s/%s 缺失" % (sub, fn))
            elif _digest(src) != _digest(dst):
                stale.append("%s/%s 与源码不一致" % (sub, fn))
    if stale:
        problems.append("payload 与源码不一致：%s" % "；".join(stale[:8]))

    # ② 关键修复必须在产物里
    lua = os.path.join(payload, "VoiceSwap.lua")
    if os.path.isfile(lua):
        with open(lua, encoding="utf-8") as f:
            src = f.read()
        if "Chr(34)" not in src:
            problems.append("payload/VoiceSwap.lua 里 make_vbs() 没有用 Chr(34)"
                            "（开机自启会 800A0401）")
        if 'Run """' in src:
            problems.append("payload/VoiceSwap.lua 里还有三连引号的旧写法"
                            "（开机自启会 800A0401）")
    else:
        problems.append("payload/VoiceSwap.lua 不存在")

    tr = os.path.join(payload, "core", "transcription.py")
    if os.path.isfile(tr):
        with open(tr, encoding="utf-8") as f:
            src = f.read()
        if "_userdict_words" not in src:
            problems.append("payload/core/transcription.py 少了 _userdict_words"
                            "（没有 jieba 时专有名词会被切碎）")
    else:
        problems.append("payload/core/transcription.py 不存在")

    # ③ 研究用脚本不该进包
    for bad in (os.path.join(payload, "core", "dbcanary.py"),
                os.path.join(payload, "scripts", "canary.py")):
        if os.path.exists(bad):
            problems.append("研究用脚本不该进包：%s" % bad)

    return problems


def main(argv):
    payload = argv[1] if len(argv) > 1 else os.path.join(HERE, "payload")
    if not os.path.isdir(payload):
        print("      payload 不存在：%s（先跑 build.bat 的 payload 步骤）" % payload)
        return 1
    problems = check(payload)
    if problems:
        print("      !! payload 校验不通过：")
        for p in problems:
            print("         - " + p)
        return 1
    print("      payload 校验通过（与源码一致，关键修复都在）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
