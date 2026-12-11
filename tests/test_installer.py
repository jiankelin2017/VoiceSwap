# -*- coding: utf-8 -*-
"""安装器自检：开机自启脚本要能编译、开机自启要装得上、运行时依赖不能漏。

为什么有这一组
--------------
1.3.1.0 修过一次开机自启：生成的 VBScript 引号配对错位（"语句未结束"
800A0401），脚本在**编译阶段**就失败，守护进程从来没自启成功过。
引号改用 Chr(34) 拼接之后还要钉住两件事：

  · 生成的脚本在【非 ASCII 安装目录】下也要装得上、也要是纯 ASCII；
    Resolve 和开机自启都走 Windows 的 ANSI 通道，中文路径会被拆成乱码。
  · 写文件时不能把 \r\n 变成 \r\r\n（Windows 文本模式会再翻一次）。

2. jieba 是转录分词用的依赖：以前没写进安装清单，装好的机器上永远退成
   单字切分，Resolve 里按词搜索就废了。这里把它钉住，防止再漏。
"""
import ast
import importlib.util
import io
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALLER = os.path.join(ROOT, "installer", "install.py")


def _load_installer():
    """按文件路径装 installer 模块（它不是包，不能直接 import）。"""
    spec = importlib.util.spec_from_file_location("vs_installer", INSTALLER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def vbs_strings_ok(src):
    """按 VBScript 的规则扫一遍字符串：字符串内两个引号 = 一个引号字符。

    返回 (是否闭合, 错误说明)。这是 1.3.1.0 那次引号配对错误的检测器。
    """
    i, n = 0, len(src)
    in_str = False
    while i < n:
        ch = src[i]
        if in_str:
            if ch == '"':
                if i + 1 < n and src[i + 1] == '"':
                    i += 2          # 转义引号，字符串还没结束
                    continue
                in_str = False
            i += 1
            continue
        if ch == "'":                 # 注释到行尾
            while i < n and src[i] not in "\r\n":
                i += 1
            continue
        if ch == '"':
            in_str = True
        i += 1
    return (not in_str), ("" if not in_str else "字符串没闭合")


def main():
    fails = []
    tmp = tempfile.mkdtemp(prefix="vs-inst-")
    appdata = os.path.join(tmp, "appdata")
    startup = os.path.join(appdata, r"Microsoft\Windows\Start Menu\Programs\Startup")
    os.makedirs(startup)
    old_appdata = os.environ.get("APPDATA")
    old_link = None
    try:
        inst = _load_installer()
        old_link = inst.ASCII_LINK
        inst.ASCII_LINK = os.path.join(tmp, "VoiceSwapLink")

        # ① 非 ASCII 安装目录：安装器会建纯 ASCII 联接，自启必须走联接
        base = os.path.join(tmp, "插件VoiceSwap")
        os.makedirs(os.path.join(base, "runtime"))
        with io.open(os.path.join(base, "runtime", "pythonw.exe"), "wb"):
            pass
        os.makedirs(os.path.join(base, "c"))
        with io.open(os.path.join(base, "c", "daemon.py"), "w", encoding="utf-8"):
            pass
        os.environ["APPDATA"] = appdata

        alias = inst.ensure_ascii_link(base)
        if alias == base:
            fails.append("非 ASCII 安装目录应建出 ASCII 联接")
        try:
            ok = inst.install_autostart(base, alias)
        except Exception as e:
            ok = False
            fails.append("非 ASCII 目录下 install_autostart 抛异常：%s: %s"
                         % (type(e).__name__, e))
        if not ok:
            fails.append("非 ASCII 目录下开机自启没装上")

        vbs_path = os.path.join(startup, "VoiceSwapDaemon.vbs")
        if not os.path.isfile(vbs_path):
            fails.append("没生成 VoiceSwapDaemon.vbs")
        else:
            with io.open(vbs_path, "rb") as f:
                raw = f.read()
            try:
                src = raw.decode("ascii")
            except UnicodeDecodeError:
                src = raw.decode("utf-8", "replace")
                fails.append("自启脚本不是纯 ASCII（含非 ASCII 字符）")
            if b"\r\r\n" in raw:
                fails.append("自启脚本行尾被写成 \\r\\r\\n（Windows 文本模式多翻了一次）")
            if not raw.endswith(b"\r\n"):
                fails.append("自启脚本应以 CRLF 结尾")
            closed, why = vbs_strings_ok(src)
            if not closed:
                fails.append("自启脚本字符串%s：%r" % (why, src))
            if "Chr(34)" not in src:
                fails.append("自启脚本应该用 Chr(34) 拼引号")
            # 脚本里只能出现 ASCII 联接路径，不能出现中文真实路径
            if "插件VoiceSwap" in src:
                fails.append("自启脚本里带了中文真实路径（ANSI 通道会拆成乱码）")

        # ② jieba 必须在运行时依赖清单里，且装完后的导入校验要查它
        if "jieba" not in inst.RUNTIME_PKGS:
            fails.append("RUNTIME_PKGS 里没有 jieba（分词会退成单字）")
        with io.open(INSTALLER, encoding="utf-8") as f:
            src = f.read()
        if "imageio_ffmpeg,jieba" not in src.replace(" ", "").replace("\n", ""):
            fails.append("装完后的导入校验没有查 jieba")

        # ③ 安装器本体必须是合法 Python（1.3.1.0 的验证方式）
        try:
            ast.parse(src)
        except SyntaxError as e:
            fails.append("install.py 不是合法 Python：%s" % e)

    finally:
        if old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = old_appdata
        if old_link is not None:
            inst.ASCII_LINK = old_link
        shutil.rmtree(tmp, ignore_errors=True)

    if fails:
        print("!!! 安装器 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 安装器：自启脚本可编译 / 非 ASCII 目录能装 / 纯 ASCII / jieba 在依赖里")
    return 0


if __name__ == "__main__":
    sys.exit(main())
