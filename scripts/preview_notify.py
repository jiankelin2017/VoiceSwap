# -*- coding: utf-8 -*-
"""预览转录结束卡片：成功一张、失败一张，各停几秒。

用途：改了配色/版式之后，双击 预览通知.bat 就能在你自己桌面上看真实效果
（不用等真的转完一条素材）。

为什么不直接在 bat 里写中文：cmd 解析批处理时用的是 OEM 代码页，
中文容易变乱码。这里由 Python 设环境变量传给 PowerShell，全程 Unicode。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# notify.py 不在脚本同目录：它在 core/（实机叫 01_核心），脚本在 scripts/（02_脚本）。
# 以前这里只加了脚本自己的目录，一 import 就 ModuleNotFoundError，
# 「预览通知.bat」根本跑不起来。现在挨个目录找。
_HERE = os.path.dirname(os.path.abspath(__file__))
for _cand in (os.path.join(_HERE, "..", "core"),
              os.path.join(_HERE, "..", "01_核心"),
              os.path.join(_HERE, "..", "c"),
              os.path.dirname(_HERE),
              _HERE):
    if os.path.isfile(os.path.join(_cand, "notify.py")):
        sys.path.insert(0, os.path.abspath(_cand))
        break

import notify  # noqa: E402

CASES = [
    ("done", "22.mp4", "转录成功", "", 5000),
    ("fail", "访谈正片_第03段_调色版.mp4", "转录失败",
     "对齐失败：第 8 段词时长非正，已保留官方原文", 7000),
]


def main():
    for kind, title, status, detail, ms in CASES:
        print("→ %s  %s  %s" % (kind, title, status))
        notify._card(kind, title, status, detail, ms=ms)
    print("预览结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
