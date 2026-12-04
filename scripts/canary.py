# -*- coding: utf-8 -*-
"""C 方案：转录格式探针（记录基线 / 换版本后检查格式有没有变）。

    python canary.py --record     # 用固定内容写入 → 抓 DB 里的 blob → 存基线
    python canary.py --check      # 再抓一次，和基线比对

它不会尝试写数据库；只用官方 API 写一份固定转录，然后看 Resolve 落盘后的字节。
所以"格式变了"能第一时间发现，而工程不会有任何风险。
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# 程序目录：标准安装是 <根>\core，开发布局是 c 这个 junction（多半指向 01_核心）
_ROOT = os.path.dirname(HERE)
CORE = next((os.path.realpath(os.path.join(_ROOT, n)) for n in ("core", "c")
             if os.path.isdir(os.path.join(_ROOT, n))),
            os.path.join(_ROOT, "core"))
sys.path.insert(0, CORE)

import resolve_io  # noqa: E402
import dbcanary  # noqa: E402


def log(msg):
    print("%s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def main():
    ap = argparse.ArgumentParser(description="转录格式探针")
    ap.add_argument("--record", action="store_true", help="记录基线")
    ap.add_argument("--check", action="store_true", help="与基线比对")
    args = ap.parse_args()
    if not (args.record or args.check):
        ap.print_help()
        return 2

    rs = resolve_io.connect(log=log)
    if not rs:
        return 3
    res = dbcanary.run(rs, record=args.record)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    if not res.get("ok"):
        return 4
    if args.record:
        log("基线已写入：%s" % res.get("baseline"))
        return 0
    if res.get("same_bytes"):
        log("字节完全一致 → 格式没变（版本 %s → %s）"
            % (res.get("version_base"), res.get("version_now")))
        return 0
    if res.get("same_struct"):
        log("结构一致、字节不同（可能有时间戳/排序差异）→ 格式大概率没变")
        return 0
    log("!! 结构变了：head/zstd/tail 与基线不同 → 格式可能已随版本失效")
    return 5


if __name__ == "__main__":
    sys.exit(main())
