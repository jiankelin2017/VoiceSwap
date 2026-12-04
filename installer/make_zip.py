# -*- coding: utf-8 -*-
"""把 installer/ 和 payload/ 打成一个免安装 zip（不需要 PyInstaller / Inno Setup）。

产物：dist/VoiceSwap-v<版本>.zip
版本号取自 VoiceSwap.iss 的 MyAppVersion，避免两处各写一个数字。
解压后双击「install.bat」即可（会调 install.py 下载模型并部署）。
"""
import os
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DIST = os.path.join(HERE, "dist")


def app_version():
    """从 Inno 脚本里读 MyAppVersion，读不到就退回 0.0.0（只影响文件名）。"""
    iss = os.path.join(HERE, "VoiceSwap.iss")
    try:
        with open(iss, encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if s.startswith("#define MyAppVersion") and '"' in s:
                    return s.split('"')[1]
    except OSError:
        pass
    return "0.0.0"


OUT = os.path.join(DIST, "VoiceSwap-v%s.zip" % app_version())

FILES = [
    ("install.py", "install.py"),
    ("install.bat", "install.bat"),
    ("uninstall.bat", "uninstall.bat"),
]


def main():
    os.makedirs(DIST, exist_ok=True)
    if os.path.exists(OUT):
        os.remove(OUT)
    added = 0
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for rel, arc in FILES:
            p = os.path.join(HERE, rel)
            if os.path.isfile(p):
                z.write(p, arc)
                added += 1
        payload = os.path.join(HERE, "payload")
        for dirpath, _dirs, names in os.walk(payload):
            for fn in names:
                full = os.path.join(dirpath, fn)
                arc = os.path.relpath(full, HERE)
                z.write(full, arc)
                added += 1
        for extra in ("README.md",):
            p = os.path.join(ROOT, extra)
            if os.path.isfile(p):
                z.write(p, extra)
                added += 1
    size = os.path.getsize(OUT)
    print("打包完成：%s（%d 个文件，%.1f MB）" % (OUT, added, size / 1024.0 / 1024.0))
    print("模型不在这里面——第一次运行安装器时会下载（约 3.2 GB）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
