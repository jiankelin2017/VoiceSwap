# -*- coding: utf-8 -*-
"""面板 ↔ 守护 ↔ 任务 的静态契约自检。

面板跑在 Resolve 里（这里没有 Resolve），所以这一组用"读源码"的方式钉住
契约：面板写的 .set 守护认、面板读的状态守护发、面板显示的"忙/闲"判定
和守护发布的状态词对得上。

顺带做一次【Lua 块结构差分检查】：拿 git 里的旧版和新版分别数一遍
function/if/for/do 与 end/until，差值必须一致 ——
这样改面板时手滑多写/少写一个 end 会被当场抓住。

跑法：py -3 tests/test_panel_contract.py
"""
import io
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CORE = os.path.join(ROOT, "core")
if not os.path.isdir(CORE):
    for name in ("01_核心", "01_core"):
        p = os.path.join(ROOT, name)
        if os.path.isdir(p):
            CORE = p
            break
    else:
        CORE = os.path.realpath(os.path.join(ROOT, "c"))
sys.path.insert(0, CORE)

LUA = os.path.join(ROOT, "ui", "VoiceSwap.lua")

# 守护发布的"这一轮已经结束"的状态词（daemon.py 里 _pub 的 state）
DAEMON_IDLE = ["已写入", "写入失败", "官方已转写",
               "官方未产出转录", "对齐失败，保留官方原文",
               "无语音", "已停止", "待命"]


def lua_blocks(src):
    """按栈匹配 Lua 的块开合。返回 (没闭合的块数, 还在等 do 的循环数)。

    ★ 必须用栈，不能简单地数关键字：
      "for ... do" 跨行写的时候，for 和 do 落在两行，
      简单计数会把 do 当成独立的一块、凭空多算一个开。
    """
    # 去注释与字符串，避免注释里的关键字干扰计数
    src = re.sub(r"--\[\[[\s\S]*?\]\]", " ", src)
    src = re.sub(r"--[^\n]*", " ", src)
    src = re.sub(r"\[\[[\s\S]*?\]\]", " ", src)
    src = re.sub(r'"(\\.|[^"\\])*"', '""', src)
    src = re.sub(r"'(\\.|[^'\\])*'", "''", src)
    stack, await_do = [], 0
    for m in re.finditer(r"\b(function|if|for|while|repeat|do|end|until)\b", src):
        w = m.group(1)
        if w in ("function", "if", "repeat"):
            stack.append(w)
        elif w in ("for", "while"):
            stack.append(w)
            await_do += 1
        elif w == "do":
            if await_do > 0:
                await_do -= 1        # for/while 自带的 do，不另开一块
            else:
                stack.append("do")
        else:                        # end / until
            if stack:
                stack.pop()
    return len(stack), await_do


def main():
    fails = []
    lua = io.open(LUA, encoding="utf-8").read()

    # ── ① Lua 块结构：与 git 里的旧版差分一致 ──
    try:
        old = subprocess.run(["git", "show", "HEAD:ui/VoiceSwap.lua"],
                             cwd=ROOT, capture_output=True).stdout.decode("utf-8", "replace")
    except Exception:
        old = None
    if old:
        o1, c1 = lua_blocks(old)
        o2, c2 = lua_blocks(lua)
        if (o1, c1) != (o2, c2):
            fails.append("Lua 块结构不平衡：旧版 %r，新版 %r"
                         % ((o1, c1), (o2, c2)))
    if o2 or c2:
        fails.append("Lua 块结构不平衡：未闭合 %d 块 / 等 do %d"
                     % (o2, c2))

    # ── ② 忙/闲判定：终态必须先排除 ──
    if "IDLE_STATES" not in lua:
        fails.append("面板没有终态白名单（“已写入”会被当成忙）")
    else:
        for w in DAEMON_IDLE:
            if w not in lua:
                fails.append("面板终态名单里没有“%s”" % w)
    if "IDLE_PREFIX" not in lua:
        fails.append("面板没有终态前缀列表")

    # ── ③ 去标点开关要走 pending（不然会弹回来） ──
    if 'pending_get("strip_punct")' not in lua:
        fails.append("面板的「去除标点」没走 pending_get（点一下就弹回来）")
    if 'pending_clear("strip_punct"' not in lua:
        fails.append("面板的「去除标点」没有 pending_clear")

    # ── ④ 监视文件夹名长度要和守护一致 ──
    if "#v > 64" not in lua:
        fails.append("面板没有文件夹名长度上限（守护拒绝 >64 字的名字）")

    # ── ⑤ 任务状态：未知值不能当成成功 ──
    if 't.state == "ok"' not in lua:
        fails.append("面板没有显式匹配 ok 状态（未知状态会被当成绿色对勾）")

    # ── ⑥ ai_cfg.set 要原子写 ──
    if 'write_flag("ai_cfg.set"' not in lua:
        fails.append("ai_cfg.set 没走 write_flag（非原子写）")

    # ── ⑦ 自动启动脚本：引号用 Chr(34) 且不能有三连引号 ──
    if "Chr(34)" not in lua:
        fails.append("面板的 make_vbs 没用 Chr(34) 拼引号")
    if 'Run """' in lua:
        fails.append("面板的 make_vbs 还有三连引号（800A0401 的老写法）")

    # ── ⑧ 导回的有效期要和 taskrun 一致（显示和点击两处都要一致） ──
    import taskrun
    ttl = int(getattr(taskrun, "PREVIEW_TTL", 0) or 0)
    pat = "(os.time() - (tonumber(t.t) or 0)) <= %d" % ttl
    if ttl <= 0 or lua.count(pat) < 2:
        fails.append("面板的导回有效期不是 %d 秒（按钮显示与点击判定要一致）" % ttl)
    if "(tonumber(t.t) or 0)) <= 120" in lua:
        fails.append("面板还残留 120 秒的旧导回有效期（点击会只重跑预览）")

    # ── ⑨ taskrun：忙闲判定不能把「已写入」当忙 ──
    tr = io.open(os.path.join(CORE, "taskrun.py"), encoding="utf-8").read()
    if "def _is_busy(" not in tr:
        fails.append("taskrun 没有 _is_busy（「已写入」会让每次面板任务白等 25 秒）")
    else:
        for w in DAEMON_IDLE:
            if w not in tr:
                fails.append("taskrun 的终态名单里没有“%s”" % w)

    # ── ⑩ taskrun：清单要能读 GBK（记事本另存 ANSI） ──
    if "aifix._read_text(txt)" not in tr:
        fails.append("taskrun 的清单读取未用 aifix._read_text（ANSI/GBK 清单读不出来）")

    # ── ⑪ taskrun：应该用用户配的 max_ratio ──
    if "max_ratio=" not in tr:
        fails.append("taskrun 的导回没传 max_ratio（用户配的「改动幅度上限」不生效）")

    # ── ⑫ taskrun：SystemExit 也要接住（否则面板永远停在「运行中」） ──
    if "except SystemExit as e:" not in tr:
        fails.append("taskrun.main 没有接 SystemExit（任务会永远停在「运行中」）")

    # ── ⑬ 多素材时间线：只导第一份时必须说清楚 ──
    if "（共 %d 个素材）" in tr:
        fails.append("taskrun 导出多素材时间线时仍只提示总数（看起来像全导了）")
    if "本次仅导出第 1 个" not in tr:
        fails.append("taskrun 导出提示没有说明只导出第一份素材")

    if fails:
        print("!!! 面板契约 %d 处不符合预期 !!!" % len(fails))
        for f in fails:
            print("  - " + f)
        return 1
    print("PASS 面板契约：忙闲判定 / pending / 长度上限 / 状态显示 / 原子写 / VBS / 任务异常")
    return 0


if __name__ == "__main__":
    sys.exit(main())
