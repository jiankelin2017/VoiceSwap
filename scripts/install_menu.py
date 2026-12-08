# -*- coding: utf-8 -*-
"""把 Resolve 面板脚本装进/移出 Fusion 的脚本菜单。

为什么不让 bat 自己 copy
------------------------
目标文件名是中文（菜单项名 = 文件名），而 cmd.exe 读 UTF-8 批处理时按字节
计位、按字符解释，正文里一旦有中文就会**错位读行**，把一行 echo 拆成两半
去执行（实测报 `'英文菜单名.bat' 不是内部或外部命令`）。所以 bat 保持纯
ASCII 只做启动器，中文文件名和中文提示都在这里处理。

用法
----
    python install_menu.py install     # 装中文名：转写替换.lua
    python install_menu.py revert      # 还原英文名：VoiceSwap.lua
    python install_menu.py status      # 只看现在装的是什么
"""
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)          # 解开 junction 后就是安装/开发根目录

MENU_CN = "转写替换.lua"
MENU_EN = "VoiceSwap.lua"
LEGACY_DIRS = ("VoiceSwap", "TextCut")
LEGACY_FILES = ("VoiceSwap.lua", "TextCut.lua",
                "VoiceSwap自动替换.lua", "VoiceSwap控制台.lua")


def util_dir():
    pd = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    return os.path.join(pd, "Blackmagic Design", "DaVinci Resolve",
                        "Fusion", "Scripts", "Utility")



def _set_lua_root(lua, root):
    """把面板里的 ROOT 常量换成实际安装目录。

    只认 local ROOT = os.getenv("VOICESWAP_HOME") or "..." 那一行，
    整行重写：重复调用幂等（做字符串前缀替换会越替越长）。
    """
    bs = chr(92)
    lit = root.replace(bs, bs + bs)
    marker = 'local ROOT = os.getenv("VOICESWAP_HOME") or "'
    out = []
    hit = False
    for line in lua.splitlines(True):
        i = line.find(marker)
        if i >= 0:
            j = line.find('"', i + len(marker))
            if j >= 0:
                line = line[:i + len(marker)] + lit + line[j:]
                hit = True
        out.append(line)
    if not hit:
        print("  !! VoiceSwap.lua 里没找到 ROOT 定义，面板可能指向旧路径")
    return "".join(out)
def src_lua():
    for p in (os.path.join(ROOT, "VoiceSwap.lua"),
              os.path.join(ROOT, "ui", "VoiceSwap.lua")):
        if os.path.isfile(p):
            return p
    return None


def install_root():
    """面板该指向的运行根目录（state / logs / config.json 所在的那个）。

    装好的布局：<root>/02_脚本/install_menu.py 或 <root>/s/install_menu.py
    → 上一级就是 <root>，而 <root> 里躺着 VoiceSwap.lua，据此判定。

    仓库布局：<repo>/scripts/install_menu.py —— 仓库不是运行根，
    这种情况下返回 None：不替换，交给面板自己的默认路径。
    """
    cand = os.path.dirname(HERE)
    if not os.path.isfile(os.path.join(cand, "VoiceSwap.lua")):
        return None
    # 安装目录含中文时，安装器会建一个纯 ASCII 联接，面板要用那个入口
    link = "D:" + chr(92) + "VoiceSwapLink"
    if os.path.isdir(link):
        try:
            same = os.path.realpath(link).lower() == os.path.realpath(cand).lower()
        except OSError:
            same = False
        if same:
            return link
    return cand


def clean_legacy(util, keep=""):
    """删掉历史入口，免得菜单里出现两项（或两层同名）。"""
    removed = []
    for d in LEGACY_DIRS:
        p = os.path.join(util, d)
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
            removed.append(d + os.sep)
    # ★ 中英文两个菜单名互为"另一个入口"，切换时必须把另一个删掉，
    #   否则菜单里会同时出现「VoiceSwap」和「转写替换」两项。
    cands = tuple(LEGACY_FILES) + (MENU_CN, MENU_EN)
    for fn in cands:
        if fn == keep:
            continue
        p = os.path.join(util, fn)
        if os.path.isfile(p):
            try:
                os.remove(p)
                removed.append(fn)
            except OSError:
                pass
    return removed


def do(target, keep="", verb="已安装"):
    src = src_lua()
    if not src:
        print("找不到源文件：%s" % os.path.join(ROOT, "VoiceSwap.lua"))
        print("请把这个 bat 放在 VoiceSwap.lua 所在的同一个文件夹里。")
        return 1
    util = util_dir()
    try:
        os.makedirs(util, exist_ok=True)
    except OSError as e:
        print("创建目录失败：%s" % util)
        print("  %s" % e)
        print("请右键本文件，选「以管理员身份运行」。")
        return 1
    dst = os.path.join(util, target)
    try:
        # ★ 面板里 ROOT 写死默认安装路径，这里按实际安装目录替换：
        #   装到非默认目录时，面板不该再去读一个根本不存在的 D:\VoiceSwap。
        #   （安装器 install.py 里也做同样的替换，幂等。）
        with open(src, encoding="utf-8") as f:
            lua = f.read()
        root = install_root()
        if root:
            lua = _set_lua_root(lua, root)
        with open(dst, "w", encoding="utf-8", newline="\n") as f:
            f.write(lua)
    except OSError as e:
        print("复制失败：%s" % e)
        print("请右键本文件，选「以管理员身份运行」。")
        return 1
    gone = clean_legacy(util, keep=target)
    print("%s：%s" % (verb, dst))
    print("文件大小：%d 字节" % os.path.getsize(dst))
    if gone:
        print("已清理旧入口：%s" % "、".join(gone))
    print()
    print("菜单位置：工作区 - 脚本 - %s" % os.path.splitext(target)[0])
    print("Resolve 正在运行的话，要重启 Resolve 才会加载新面板。")
    return 0


def status():
    util = util_dir()
    print("脚本菜单目录：%s" % util)
    if not os.path.isdir(util):
        print("  目录不存在（Resolve 没装，或还没装过面板）")
        return 0
    hits = []
    for fn in sorted(os.listdir(util)):
        p = os.path.join(util, fn)
        if os.path.isdir(p):
            hits.append("[目录] " + fn + "（菜单里会显示成子菜单）")
        elif fn.lower().endswith(".lua"):
            hits.append("[脚本] " + fn)
    if not hits:
        print("  空的：还没装面板")
    else:
        for h in hits:
            print("  " + h)
    print()
    print("菜单项名 = 文件名（去掉 .lua）；装多个会显示成多项。")
    return 0


def main():
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "install").lower()
    if cmd == "install":
        rc = do(MENU_CN)
        if rc == 0:
            print()
            print("名字显示成乱码的话，双击 还原英文菜单名.bat 一键还原。")
        return rc
    if cmd == "revert":
        rc = do(MENU_EN, verb="已还原")
        if rc == 0:
            print()
            print("已还原英文名，重启 Resolve 后菜单显示 VoiceSwap。")
        return rc
    if cmd == "status":
        return status()
    print("用法：install_menu.py [install|revert|status]")
    return 2


if __name__ == "__main__":
    sys.exit(main())
