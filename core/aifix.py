# -*- coding: utf-8 -*-
"""AI 校正：导出 SRT → 调模型只改文字 → 校验 → 人工确认 → 写回 Resolve。

为什么敢让模型改
----------------
时间轴和说话人的真相在伴生文件 `<名字>.srt.speakers.json` 里，SRT 只是
文字的载体。所以模型**根本接触不到时间码**：我们只把文字发出去，拿回来的
也只有文字，重建 SRT 时时间码行原样照抄。就算模型胡写，时间轴也不会坏。

三道闸
------
1. 条数闸：发出去几条，就必须回来几条，缺一条都不写回；
2. 长度闸：每条改完和原文长度差超过 max_ratio（默认 50%，且至少允许 6 字）
   就判为"模型在重写而不是校对"，该条退回原文；
3. 人工闸：先把差异列出来给你看，按 y 才写。--yes 可以跳过（脚本用）。

失败时的行为
------------
任何一个闸没过 → 不写回，Resolve 里保持原样。绝不"部分写回"。

用法
----
    python aifix.py run                     # 用 output\\字幕 里最新的 srt
    python aifix.py run --srt X.srt --limit 20
    python aifix.py run --mock --yes        # 不联网，用本地规则造改动（验证链路用）
    python aifix.py check                   # 只看配置和连通性
"""
import argparse
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

SRT_DIR = os.path.join(ROOT, "output", "字幕")
CFG_PATH = os.path.join(ROOT, "AI校正.json")

DEFAULT_CFG = {
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-chat",
    "api_key": "",
    "temperature": 0.1,
    "timeout": 120,
    "chunk_chars": 900,
    "chunk_cues": 40,
    "max_ratio": 0.5,
    "max_fail_ratio": 0.3,
    "add_punct": False,
    "custom_prompt": "",
}

SYSTEM_BASE = (
    "你是中文影视字幕校对员。用户给你若干条语音识别（ASR）出来的字幕，"
    "格式是「编号|文字」。你只做两件事：\n"
    "1. 改错别字、同音字、明显的识别错误（人名、地名、术语、专有名词优先）；\n"
    "2. 删掉多余的口头填充词（嗯、啊、那个、就是说），删完句子要通顺。\n"
)
SYSTEM_PUNCT = (
    "3. 补上必要的标点，或删掉不该有的标点。\n"
)
SYSTEM_NOPUNCT = (
    "3. 这一批字幕**本身就不带标点**（是工程的既定风格），所以不要加任何标点；"
    "原文里如果有标点，可以删掉。\n"
)
SYSTEM_TAIL = (
    "硬性要求：\n"
    "- 条数必须完全一致：给几条就回几条，编号原样保留，不能少、不能多、不能合并、不能拆分；\n"
    "- 不要改语序、不要改写句子、不要润色文风，只改字；\n"
    "- 每条改完长度和原文相差不要超过一半；\n"
    "- 只输出一个 JSON 对象，键是编号字符串，值是改好的文字，"
    "不要解释、不要 markdown 代码块。不需要改的条目原样输出。"
)


CUSTOM_HEAD = (
    "\n\n补充要求（用户自己写的，优先于上面的一般规则；"
    "但如果和「条数一致」「不改语序」「只输出 JSON」冲突，以那三条为准）：\n"
)
CUSTOM_MAX = 2000


def system_prompt(cfg):
    s = (SYSTEM_BASE + (SYSTEM_PUNCT if cfg.get("add_punct") else SYSTEM_NOPUNCT)
         + SYSTEM_TAIL)
    extra = str(cfg.get("custom_prompt") or "").strip()
    if extra:
        s += CUSTOM_HEAD + extra[:CUSTOM_MAX]
    return s


# ---------------------------------------------------------------- 配置

def load_cfg():
    cfg = dict(DEFAULT_CFG)
    if os.path.exists(CFG_PATH):
        try:
            with io.open(CFG_PATH, encoding="utf-8-sig") as f:
                cfg.update(json.load(f) or {})
        except (OSError, ValueError) as e:
            print("配置文件读不了（%s），按默认值来：%s" % (e, CFG_PATH))
    # 环境变量优先，方便临时换 key 而不动文件
    for env, key in (("VOICESWAP_AI_KEY", "api_key"),
                     ("VOICESWAP_AI_BASE", "base_url"),
                     ("VOICESWAP_AI_MODEL", "model")):
        v = os.environ.get(env)
        if v:
            cfg[key] = v
    return cfg


def write_cfg_template():
    if os.path.exists(CFG_PATH):
        return False
    with io.open(CFG_PATH, "w", encoding="utf-8") as f:
        f.write(json.dumps(DEFAULT_CFG, ensure_ascii=False, indent=1))
    return True


# ---------------------------------------------------------------- SRT 读写

def _read_text(path):
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            with io.open(path, encoding=enc) as f:
                return f.read()
        except (UnicodeDecodeError, LookupError):
            continue
    with io.open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def parse_raw(path):
    """→ [{"idx": int, "tc": "00:00:01,000 --> 00:00:02,000", "text": str}]

    和 transcription.parse_srt 的区别：这里**保留时间码原文**，因为写回时
    要逐字节照抄，不能过一遍帧号换算（那会引入 ±1 帧误差）。
    """
    raw = _read_text(path).replace("\r\n", "\n").replace("\r", "\n")
    blocks, cur = [], []
    for line in raw.split("\n"):
        if line.strip() == "":
            if cur:
                blocks.append(cur)
                cur = []
        else:
            cur.append(line)
    if cur:
        blocks.append(cur)

    cues = []
    for b in blocks:
        ti = None
        for i, l in enumerate(b):
            if "-->" in l:
                ti = i
                break
        if ti is None:
            continue
        idx = 0
        if ti > 0 and b[ti - 1].strip().isdigit():
            idx = int(b[ti - 1].strip())
        text = "\n".join(b[ti + 1:]).strip()
        cues.append({"idx": idx or (len(cues) + 1),
                     "tc": b[ti].strip(),
                     "text": text})
    return cues


def build_srt(cues, out_path):
    """按标准 SRT 写：条与条之间必须有一个空行，否则整份会被当成一条。"""
    blocks = []
    for c in cues:
        blocks.append("%d\n%s\n%s" % (c["idx"], c["tc"], c["text"]))
    with io.open(out_path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("\n\n".join(blocks) + "\n")
    return out_path


def _is_placeholder(t):
    t = (t or "").strip()
    return t.startswith("（") and t.endswith("）")


# ---------------------------------------------------------------- 分块与调用

def chunk(cues, max_chars, max_cues):
    out, cur, n = [], [], 0
    for c in cues:
        L = len(c["text"])
        if cur and (n + L > max_chars or len(cur) >= max_cues):
            out.append(cur)
            cur, n = [], 0
        cur.append(c)
        n += L
    if cur:
        out.append(cur)
    return out


def _post(cfg, user, tries=2):
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system_prompt(cfg)},
                     {"role": "user", "content": user}],
        "temperature": float(cfg.get("temperature", 0.1)),
        "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + str(cfg.get("api_key") or ""),
    })
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=float(cfg.get("timeout", 120))) as r:
                data = json.loads(r.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            last = "HTTP %s %s" % (e.code, detail)
            if e.code in (401, 403):
                break                      # key 不对，重试没意义
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, e)
        if i + 1 < tries:
            time.sleep(2)
    raise RuntimeError(last or "调用失败")


def parse_reply(raw):
    """模型回复 → {编号: 文字}。先按 JSON，再按「编号|文字」兜底。"""
    s = (raw or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s).strip()
    a, b = s.find("{"), s.rfind("}")
    if a >= 0 and b > a:
        try:
            obj = json.loads(s[a:b + 1])
            out = {}
            for k, v in obj.items():
                try:
                    out[int(str(k).strip())] = str(v)
                except (TypeError, ValueError):
                    continue
            if out:
                return out
        except ValueError:
            pass
    out = {}
    for line in s.splitlines():
        m = re.match(r"^\s*(\d+)\s*[|｜:：]\s*(.+?)\s*$", line)
        if m:
            out[int(m.group(1))] = m.group(2)
    return out


def _check(orig, new, max_ratio):
    """(能不能用, 原因)。"""
    new = (new or "").strip().replace("\n", " ")
    if not new:
        return False, "返回空"
    if new == orig.strip():
        return True, ""
    lim = max(6, int(len(orig) * float(max_ratio)))
    if abs(len(new) - len(orig)) > lim:
        return False, "长度差太多（%d → %d）" % (len(orig), len(new))
    return True, ""


def mock_apply(cues, cfg):
    """离线造改动：把纠正词典**反向**用一遍（对 → 错）。

    只为验证「导出 → 校验 → diff → 写回」这条链路，结果别真的用。
    """
    rules = []
    dp = os.path.join(ROOT, "纠正词典.txt")
    if os.path.exists(dp):
        with io.open(dp, encoding="utf-8-sig") as f:
            lines = f.readlines()
        for line in lines:
            line = line.split("#")[0].strip()
            if not line:
                continue
            for sep in ("=", "→"):
                if sep in line:
                    a, b = line.split(sep, 1)
                    a, b = a.strip(), b.strip()
                    if a and b:
                        rules.append((b, a))   # 反向
                    break
    out = {}
    for c in cues:
        t = c["text"]
        for a, b in rules:
            t = t.replace(a, b)
        out[c["idx"]] = t
    return out


# ---------------------------------------------------------------- 守护内联调用

def _skip_ai(t):
    """这段文字不送模型。

    两类要排除：Resolve 的官方静音标记 `(...)`（改了会破坏结构），
    以及面板占位「（识别中…）」。都是"不是人说的话"，没有校正的意义。
    """
    t = (t or "").strip()
    if not t:
        return True
    if t == "(...)":
        return True
    if t.startswith("（") and t.endswith("）"):
        return True
    return False


def fix_blocks(blocks, dc=None):
    """给守护进程用：就地校正 [(start, end, text)]，返回 (新 blocks, 一句话)。

    和命令行那条路的区别
    --------------------
    这里不碰 SRT、不碰 Resolve，只在内存里换字；失败**一律回落原 blocks**。
    原因：守护是在出片链路上，卡住或写坏比不改严重得多。

    仍然走同样三道闸（条数 / 长度 / 整体失败率），闸门参数读 AI校正.json。
    dc 是守护的 config.json：只用来判断"工程是否不带标点"。
    """
    if not blocks:
        return blocks, ""
    acfg = load_cfg()
    if not str(acfg.get("api_key") or "").strip():
        return blocks, "跳过（没配 api_key，填 AI校正.json 或设 VOICESWAP_AI_KEY）"
    if dc is not None:
        # ★ 标点策略跟工程风格走：工程要标点（strip_punct=false）就要求模型
        #   保留/修正标点，只有工程本身不带标点才让它全删。
        #   以前只在 strip_punct=true 时强制 False，而 AI校正.json 默认
        #   add_punct=false，于是「要标点」的工程被模型整批删标点
        #   （实测 42 条全被删成无标点，转录面板变成一堵字墙）。
        acfg["add_punct"] = not bool(dc.get("strip_punct"))

    # 占位段（"(...)" 之类）不送模型：那是静音标记，改了会破坏结构
    cues = [{"idx": i, "text": str(t)}
            for i, (_s, _e, t) in enumerate(blocks, 1) if not _skip_ai(t)]
    if not cues:
        return blocks, "跳过（没有可校正的文字）"

    parts = chunk(cues, int(acfg.get("chunk_chars", 900)), int(acfg.get("chunk_cues", 40)))
    newmap, failed = {}, []
    for i, part in enumerate(parts, 1):
        user = "\n".join("%d|%s" % (c["idx"], c["text"]) for c in part)
        try:
            got = parse_reply(_post(acfg, user))
        except Exception as e:
            return blocks, "跳过（第 %d/%d 块请求失败：%s），本轮用词典结果" % (
                i, len(parts), e)
        for c in part:
            if c["idx"] not in got:
                failed.append((c["idx"], "模型没返回这一条"))
                continue
            ok, why = _check(c["text"], got[c["idx"]], acfg.get("max_ratio", 0.5))
            if not ok:
                failed.append((c["idx"], why))
                continue
            newmap[c["idx"]] = (got[c["idx"]] or "").strip().replace("\n", " ")

    if not newmap:
        if failed:
            return blocks, "跳过（%d 条全部没过闸，例：#%s %s），本轮用词典结果" % (
                len(failed), failed[0][0], failed[0][1])
        return blocks, "跳过（模型一条都没返回），本轮用词典结果"
    bad_ratio = len(failed) / float(len(cues))
    if bad_ratio > float(acfg.get("max_fail_ratio", 0.3)):
        return blocks, "跳过（%d/%d 条没过闸，占 %.0f%%，超过上限），本轮用词典结果" % (
            len(failed), len(cues), bad_ratio * 100)

    changed = 0
    out = []
    for i, (s, e, t) in enumerate(blocks, 1):
        nv = newmap.get(i)
        if nv is None or nv == str(t):
            out.append((s, e, t))
            continue
        changed += 1
        out.append((s, e, nv))
    if not changed:
        return blocks, "模型一个字都没改"
    return out, "改 %d 处 / %d 条（%d 条没过闸）" % (changed, len(cues), len(failed))


# ---------------------------------------------------------------- 主流程

def newest_srt():
    os.makedirs(SRT_DIR, exist_ok=True)
    cands = [p for p in os.listdir(SRT_DIR)
             if p.lower().endswith(".srt") and not p.startswith("_")
             and not p.lower().endswith(".ai.srt")]
    if not cands:
        raise SystemExit("没有找到 srt：%s 里是空的。先跑「导出字幕」。" % SRT_DIR)
    cands = [os.path.join(SRT_DIR, p) for p in cands]
    cands.sort(key=os.path.getmtime, reverse=True)
    if len(cands) > 1:
        print("目录里有 %d 个 srt，用最新的：%s" % (len(cands), os.path.basename(cands[0])))
    return cands[0]


def run(args):
    cfg = load_cfg()
    if write_cfg_template():
        print("已生成配置模板：%s" % CFG_PATH)
    if not args.mock and not args.dry_run and not str(cfg.get("api_key") or "").strip():
        print("还没配 API key。打开这个文件填进去：")
        print("  %s" % CFG_PATH)
        print('  "api_key": "sk-..."')
        print("也可以用环境变量 VOICESWAP_AI_KEY 临时给。")
        print()
        print("只想验证流程不联网：加 --mock")
        return 2

    srt = args.srt or newest_srt()
    if not os.path.exists(srt):
        raise SystemExit("srt 不存在：%s" % srt)
    cues = parse_raw(srt)
    if not cues:
        raise SystemExit("这个 srt 里没解析出字幕：%s" % srt)
    if args.limit:
        cues = cues[:args.limit]
    side = srt + ".speakers.json"
    media = ""
    if os.path.exists(side):
        try:
            with io.open(side, encoding="utf-8") as f:
                media = (json.load(f).get("source") or "")
        except Exception:
            media = ""
    if not media:
        media = os.path.basename(srt)[:-4]
    total_chars = sum(len(c["text"]) for c in cues)

    print("源文件：%s" % srt)
    print("%d 条 / %d 字 / 素材 %s" % (len(cues), total_chars, media))
    print("模型：%s%s" % (cfg["model"], "（MOCK 离线）" if args.mock else ""))
    print()

    parts = chunk(cues, int(cfg.get("chunk_chars", 900)), int(cfg.get("chunk_cues", 40)))
    print("分 %d 块送出去。" % len(parts))

    newmap, failed = {}, []
    for i, part in enumerate(parts, 1):
        if args.mock:
            got = mock_apply(part, cfg)
        else:
            user = "\n".join("%d|%s" % (c["idx"], c["text"]) for c in part)
            if args.dry_run:
                print("  [%d/%d] 不发请求，只显示会送出去的内容：" % (i, len(parts)))
                print("    " + user.replace("\n", "\n    ")[:600])
                got = {}
            else:
                print("  [%d/%d] %d 条 %d 字…" % (i, len(parts), len(part),
                                                 sum(len(c["text"]) for c in part)),
                      end="")
                sys.stdout.flush()
                try:
                    raw = _post(cfg, user)
                    got = parse_reply(raw)
                    print(" 回来 %d 条" % len(got))
                except Exception as e:
                    print(" 失败：%s" % e)
                    failed.append((i, str(e)))
                    continue

        for c in part:
            if c["idx"] not in got:
                failed.append((c["idx"], "模型没返回这一条"))
                continue
            ok, why = _check(c["text"], got[c["idx"]], cfg.get("max_ratio", 0.5))
            if not ok:
                failed.append((c["idx"], why))
                continue
            newmap[c["idx"]] = (got[c["idx"]] or "").strip().replace("\n", " ")

    if args.dry_run:
        print("\n（--dry-run：没发请求，也没写任何文件）")
        return 0

    # 闸门
    if not newmap:
        print("\n一条都没回来，不写回。")
        for k, v in failed[:8]:
            print("  #%s %s" % (k, v))
        return 1
    bad_ratio = len(failed) / float(len(cues))
    print()
    print("改好 %d 条 / 有 %d 条没过闸（占 %.0f%%）"
          % (len(newmap), len(failed), bad_ratio * 100))
    if bad_ratio > float(cfg.get("max_fail_ratio", 0.3)):
        print("没过闸的比例超过 %.0f%%，判定模型不可靠，**不写回**。"
              % (float(cfg.get("max_fail_ratio", 0.3)) * 100))
        for k, v in failed[:10]:
            print("  #%s %s" % (k, v))
        print("\n可以换模型、调低 temperature，或只跑一部分：--limit 20")
        return 1

    # 差异报告
    changed = []
    for c in cues:
        nv = newmap.get(c["idx"])
        if nv is None or nv == c["text"]:
            continue
        changed.append((c["idx"], c["text"], nv))
    if not changed:
        print("\n模型一个字都没改。不写回。")
        return 0

    report = os.path.join(SRT_DIR, "_AI差异.txt")
    with io.open(report, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("共 %d 条，改动 %d 条\r\n\r\n" % (len(cues), len(changed)))
        for idx, old, new in changed:
            f.write("#%d\r\n  原：%s\r\n  新：%s\r\n\r\n" % (idx, old, new))
    print("\n改动 %d 条：" % len(changed))
    for idx, old, new in changed[:args.show]:
        print("  #%d" % idx)
        print("    原：%s" % old)
        print("    新：%s" % new)
    if len(changed) > args.show:
        print("  …还有 %d 条，完整列表：%s" % (len(changed) - args.show, report))

    # 生成新 srt：时间码行逐字节照抄
    out_srt = os.path.join(os.path.dirname(srt),
                           os.path.splitext(os.path.basename(srt))[0] + ".ai.srt")
    merged = [{"idx": c["idx"], "tc": c["tc"],
               "text": newmap.get(c["idx"], c["text"])} for c in cues]
    build_srt(merged, out_srt)
    print("\n已生成：%s" % out_srt)
    if os.path.exists(side):
        import shutil
        shutil.copy2(side, out_srt + ".speakers.json")
        print("伴生文件已复制（时间轴/说话人原样沿用）")

    # 校验时间码一个都没动
    a = [c["tc"] for c in cues]
    b = [c["tc"] for c in parse_raw(out_srt)]
    if a != b:
        print("内部错误：时间码被改了，放弃写回。")
        return 1
    print("时间码校验：%d 条全部一致 ✓" % len(a))

    if args.no_apply:
        print("\n（--no-apply：只生成了文件，没写 Resolve）")
        print("要写回，双击「导回字幕.bat」，或去掉 --no-apply 再跑一次。")
        return 0

    if not args.yes:
        print()
        try:
            ans = input("写回 Resolve 吗？文字会替换成上面这份（y/N）：").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans = ""
        if ans not in ("y", "yes", "是"):
            print("已取消，Resolve 里没动。改好的文件还在：%s" % out_srt)
            return 0

    print()
    import srt_roundtrip as RT
    try:
        doc, rep = RT.import_srt(out_srt, out_srt + ".speakers.json", None,
                                 out_srt[:-4] + ".doc.json")
    except ValueError as e:
        # ★ 时间码对不上这类问题要给人话，不要一屏 traceback
        print("没写回 Resolve：%s" % e)
        return 1
    print("SRT %d 条 / 伴生 %d 段 / 条数一致 %s" % (rep["cues"], rep["side"],
                                                rep["same_count"]))
    ok = RT.apply_to_resolve(doc, media, rep["fps"], refresh_state=True)
    if ok:
        print("\n完成。Resolve 里已经是校正后的文字。")
        print("不满意想退回：双击「导回字幕.bat」用原 srt 再写一次（原 srt 没动过）。")
    return 0 if ok else 1


# ---------------------------------------------------------------- 手工搬运
# Resolve 的转录面板是**只读**的：能全选复制，不能粘贴。所以"AI 改完直接
# 粘回 Resolve"这条路在终点就没有入口。唯一可行的是把文字搬进一个 txt，
# 改完再让程序写回去 —— 下面两个阶段就是这件事。
#
#   第 1 步：从 Resolve 读转录 → 每段一行「编号|文字」→ 写 txt → 打开记事本
#   第 2 步：读 txt → 按编号回填 → 校验 → 写回 Resolve
#
# 两阶段靠"txt 内容是否还等于刚导出的那份"来判断，不用记状态文件：
# 内容没变 = 你还没改，再导一次；内容变了 = 改完了，走回填。

def _target(media="", timeline=False):
    """→ (mp, tl, clip, fps, segs, 素材名)"""
    import srt_roundtrip as RT
    import transcription as TR
    proj, mp, tl = RT._connect()
    if media:
        clip = RT._find_media(mp, media)
        if clip is None:
            raise SystemExit("媒体池里找不到素材：%s" % media)
    else:
        clips = TR.timeline_clips(tl) or TR.timeline_clips(tl, kinds=("audio",))
        if not clips:
            raise SystemExit("当前时间线上没有片段，也没有指定 --media。")
        clip = clips[0]["item"].GetMediaPoolItem()
        if clip is None:
            raise SystemExit("时间线片段没有关联素材。")
    name = clip.GetName()
    segs = (clip.GetTranscription() or {}).get("segments") or []
    if not segs:
        raise SystemExit("%s 还没有转录。等它转完再来。" % name)
    return mp, tl, clip, RT._tr_fps(clip, tl), segs, name


def _parse_list(raw):
    """→ ([(序号, 文字)], 错误说明, 是否带编号)

    认三种回来方式：全带编号、全不带编号（按行序）、混合（拒收）。
    混合必须拒 —— 一半有锚点一半没有，配对逻辑就是猜。
    """
    lines = [l.rstrip() for l in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
             if l.strip() and not l.lstrip().startswith("#")]
    if not lines:
        return [], "清单是空的。", False
    pat = re.compile(r"^\s*(\d+)\s*[|｜]\s*(.*)$")
    hits = [pat.match(l) for l in lines]
    has = [h for h in hits if h]
    if has and len(has) != len(hits):
        miss = len(hits) - len(has)
        return [], ("有 %d 行没有编号、%d 行有编号，格式混在一起没法配对。\n"
                    "要么全部保留「编号|文字」，要么全部去掉编号。"
                    % (miss, len(has))), False
    if has:
        rows = [(int(h.group(1)), h.group(2).strip()) for h in has]
        return rows, "", True
    rows = [(i, l.strip()) for i, l in enumerate(lines, 1)]
    return rows, "", False


def _to_clipboard(text):
    """把文本塞进剪贴板（纯 ctypes，无编码问题，也不依赖任何库）。

    64 位下必须显式声明 argtypes/restype，否则句柄会被当 32 位整数截断，
    GlobalLock 直接返回 0 —— 看起来像"没权限"，其实是签名没对。
    """
    try:
        import ctypes
        from ctypes import wintypes
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002
        k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = ctypes.c_void_p
        k.GlobalLock.argtypes = [ctypes.c_void_p]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [ctypes.c_void_p]
        k.GlobalUnlock.restype = wintypes.BOOL
        u.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        u.SetClipboardData.restype = ctypes.c_void_p

        buf = text.encode("utf-16-le") + b"\x00\x00"   # 末尾双字节 0 收尾
        for _ in range(6):
            if u.OpenClipboard(None):
                break
            time.sleep(0.1)
        else:
            return False
        try:
            u.EmptyClipboard()
            h = k.GlobalAlloc(GMEM_MOVEABLE, len(buf))
            if not h:
                return False
            p = k.GlobalLock(h)
            if not p:
                return False
            ctypes.memmove(p, buf, len(buf))
            k.GlobalUnlock(h)
            return bool(u.SetClipboardData(CF_UNICODETEXT, h))
        finally:
            u.CloseClipboard()
    except Exception:
        return False


def _note(plain, name="", n=0):
    """清单开头的说明。两种模式只差"有没有编号"，回来时靠 # 行过滤。"""
    head = "# VoiceSwap 校正清单"
    if name:
        head += " · %s" % name
    if n:
        head += " · %d 条" % n
    if plain:
        return (head + "\n"
                "# 这份是给AI 看的清单，下面每行是一段字幕（没有编号）。\n"
                "# 一行一段：不许合并、不许拆分，行数必须和下面完全一样。\n"
                "# 根据前后文校正错别字\n"
                "# 只改文字；改完把全文存回本文件（UTF-8）。")
    return (head + "\n"
            "# 这份是给AI 看的清单，下面每行是「编号|文字」。\n"
            "# 只改竖线后面的字；编号、行数、顺序一律不动；不要合并、不要拆分。\n"
            "# 根据前后文校正错别字\n"
            "# 改完把全文存回本文件（UTF-8）。")


def _strip_notes(raw):
    """去掉 # 开头的说明行 —— 给 AI 的清单里带说明，回来时要能忽略。"""
    return "\n".join(l for l in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                     if l.strip() and not l.lstrip().startswith("#"))


def _strip_punct(text):
    """去掉标点。复用 transcription 那一套（和写回 Resolve 时同一张表）。"""
    try:
        import transcription as TR
        return TR.strip_punctuation(text)
    except Exception:
        return text


# 标点闸只数这些：中文全角 + 常见半角。引号括号不算（它们常被成对删改）
_PUNCT_CHARS = "，。？！、；：…—,.?!;:"


# 只由这些字符组成的段 = 静音/占位标记，不能去标点（去了就成空行）
# ★ 把"去掉标点后会变成空串"的那些标点也算进来：
#   以前 "！？；：" 不在里面，"！" 这种整段只有一句感叹号的字幕
#   会被去标点清成空串 → parse_srt 把空文本的条目整条丢掉 →
#   条数对不上 → 整份写回被拒（错误信息还指不到真因）。
#   和静音标记 "(...)" 一样处理：只由标点组成的段原样留着。
_MARK_ONLY = "()（）[]【】{}…⋯.。,，、！？；：!?;: \t　-—~～"


def _only_marks(t):
    t = (t or "").strip()
    return _is_placeholder(t) or (t != "" and all(ch in _MARK_ONLY for ch in t))


def build_list(segs, name="", plain=False, strip=False):
    """→ 清单全文（标题 + 说明 + 正文）。segs 只要带 text 即可。

    strip=True 时逐条去标点 —— 面板上「去除标点」勾着，txt 里也不该有标点，
    和字幕保持一致。
    """
    rows = []
    for s in segs:
        t = (s.get("text") or "").replace("\n", " ")
        # 静音标记 "(...)" 不能去标点：去了就变成空行，回填会被当成"整行被清空"
        rows.append(_strip_punct(t) if (strip and not _only_marks(t)) else t)
    body = ("\n".join(rows) if plain
            else "\n".join("%d|%s" % (i, t) for i, t in enumerate(rows, 1)))
    # 说明和正文之间空两行：一眼能看出哪儿是说明、哪儿是正文
    return _note(plain, name, len(rows)) + "\n\n\n" + body + "\n"


def strip_srt_text(srt_path):
    """把一份 srt 的文字逐条去标点（时间码原样）。静音标记不动。

    开关勾着的时候，导出的 srt 和 txt 必须是同一套文字，否则回填会满屏"改动"。
    """
    cues = parse_raw(srt_path)
    if not cues:
        return 0
    n = 0
    for c in cues:
        if _only_marks(c["text"]):
            continue
        t = _strip_punct(c["text"])
        if t != c["text"]:
            c["text"] = t
            n += 1
    if n:
        build_srt(cues, srt_path)
    return n


_LEAD_PUNCT = "，。？！、；：…,.?!;:"


def _shift_lead_punct(cues, texts):
    """把段首标点挪到上一段末尾。返回挪动次数（原地改 texts）。

    为什么会有段首标点：Resolve 按**词边界**分段，句末那个字连同标点被划进
    下一段，于是出现「？这个某药材呢…」。字幕里这很难看，写回前挪回去。
    三条不做：静音段不参与、上一段已经以标点结尾就不动（否则出现「。？」）、
    整段只有标点也不动（那是占位，挪了就空）。
    """
    moved = 0
    for k in range(1, len(cues)):
        cur, prev = cues[k], cues[k - 1]
        t = texts[cur["idx"]]
        p = texts[prev["idx"]]
        if _only_marks(t) or _only_marks(p):
            continue
        if p and p[-1] in _LEAD_PUNCT:
            continue
        n = 0
        while n < len(t) and t[n] in _LEAD_PUNCT:
            n += 1
        if n == 0 or n >= len(t):
            continue
        texts[prev["idx"]] = p + t[:n]
        texts[cur["idx"]] = t[n:]
        moved += 1
    return moved


def rebuild_from_list(srt_path, txt_path, strip=False, max_ratio=0.5):
    """用清单里的**文字** + srt 里的**时间码**重建一份 .ai.srt。

    时间码逐字节照抄（不经过帧号换算），所以模型怎么改都不会动时间轴。
    返回 (out_srt, changed[(idx, old, new)], bad[(idx, why)], 段首标点归位次数)；
    任何一条硬闸没过就抛 ValueError，调用方不写回。
    """
    import shutil

    cues = parse_raw(srt_path)
    if not cues:
        raise ValueError("srt 是空的：%s" % srt_path)
    raw = _read_text(txt_path)
    rows, err, numbered = _parse_list(raw)
    if err:
        raise ValueError("清单读不了：%s" % err)

    got = dict(rows)
    want = [c["idx"] for c in cues]
    want_set = set(want)
    lack = [i for i in want if i not in got]
    extra = [i for i in got if i not in want_set]
    # ★ 编号重复也要拦：dict(rows) 会把重复的编号压成一个，于是
    #   "编号集合相同、但行数不同"的情况能混过条数闸 ——
    #   用户复制一行改字（想新增一条），实际是把原条覆盖了，
    #   而"清单 7 行 / 字幕 6 条"这条提示永远打不出来。
    counts = {}
    for idx, _t in rows:
        counts[idx] = counts.get(idx, 0) + 1
    dup = sorted(i for i, c in counts.items() if c > 1)
    if lack or extra or dup or len(rows) != len(cues):
        msg = "条数对不上：字幕 %d 条，清单 %d 行" % (len(cues), len(rows))
        if lack:
            msg += "；缺 %s" % "、".join(str(i) for i in lack[:12])
        if extra:
            msg += "；多 %s" % "、".join(str(i) for i in extra[:12])
        if dup:
            msg += "；编号重复 %s" % "、".join(str(i) for i in dup[:12])
        raise ValueError(msg)

    fixed, bad = {}, []
    for c in cues:
        i = c["idx"]
        old = c["text"]
        new = (got.get(i) or "").replace("\n", " ").strip()
        if not new:
            bad.append((i, "整行被清空"))
            fixed[i] = old
            continue
        ok, why = _check(old, new, max_ratio)
        fixed[i] = new if ok else old
        if not ok:
            bad.append((i, why))

    # 标点闸：开关是「保留标点」时，回来整份一个标点都没有 = 模型把标点吃了
    #   "(...)" 这类静音标记本身带点号，不能算进标点数，否则闸永远不触发
    if not strip:
        po = sum(c["text"].count(ch) for c in cues
                 if not _only_marks(c["text"]) for ch in _PUNCT_CHARS)
        pn = sum(fixed[c["idx"]].count(ch) for c in cues
                 if not _only_marks(c["text"]) for ch in _PUNCT_CHARS)
        if po > 0 and pn == 0:
            raise ValueError("标点全丢了（原文 %d 个，回来 0 个）。"
                             "当前是「保留标点」，这份不能用" % po)

    # 段首标点归位：Resolve 按词边界分段，句末标点常被划进下一段的开头
    moved = _shift_lead_punct(cues, fixed)

    merged = [{"idx": c["idx"], "tc": c["tc"], "text": fixed[c["idx"]]} for c in cues]
    out_srt = os.path.splitext(srt_path)[0] + ".ai.srt"
    build_srt(merged, out_srt)
    side = srt_path + ".speakers.json"
    if os.path.exists(side):
        shutil.copy2(side, out_srt + ".speakers.json")

    changed = [(c["idx"], c["text"], fixed[c["idx"]])
               for c in cues if fixed[c["idx"]] != c["text"]]
    return out_srt, changed, bad, moved


def _proj_strip():
    """工程是不是「去除标点」：先看面板刚落的 strip.set，再看 config.json。

    面板勾选先写 state\\strip.set，守护消费后才写进 config.json；守护没在跑时
    只看配置会读到旧值，所以两边都看。
    """
    p = os.path.join(ROOT, "state", "strip.set")
    try:
        if os.path.exists(p):
            with io.open(p, encoding="utf-8") as f:
                return f.read().strip() not in ("0", "", "false", "False")
    except OSError:
        pass
    try:
        with io.open(os.path.join(ROOT, "config.json"), encoding="utf-8-sig") as f:
            return bool(json.load(f).get("strip_punct"))
    except Exception:
        return False


def list_path(media_name, content=None):
    """清单落在哪儿：视频同目录的 <素材>.txt（目录不可写就退回 output\\字幕）。

    content 给定时用来判断"这份还没改过"：内容一样就直接覆盖同一个文件，
    不留 (1)(2) 的垃圾；内容不一样（你可能正在改）→ 让路，另起一个。
    """
    base = os.path.splitext(os.path.basename(media_name or ""))[0] or "清单"
    out_dir = ""
    try:
        import srt_roundtrip as RT
        p = RT.media_file(media_name)
        if p:
            d = os.path.dirname(p)
            if d and os.path.isdir(d) and os.access(d, os.W_OK):
                out_dir = d
    except (Exception, SystemExit):
        # ★ 连不上 Resolve 时 media_file 里的 _connect() 抛 SystemExit，
        #   只接 Exception 接不住 —— 它会一路穿到面板任务里，
        #   任务就没了、状态永远停在"运行中"。
        pass
    if not out_dir:
        out_dir = SRT_DIR
    os.makedirs(out_dir, exist_ok=True)
    want = _strip_notes(content).strip() if content is not None else None
    # 先看 <素材>.txt，再看已经存在的 (1)(2)……：任何一份内容与本次一致就复用它。
    # 只比第一个的话，第二次导出会一路 (1)(2)(3) 涨下去。
    cands = [os.path.join(out_dir, base + ".txt")]
    k = 1
    while True:
        p = os.path.join(out_dir, "%s(%d).txt" % (base, k))
        if not os.path.exists(p):
            break
        cands.append(p)
        k += 1
    for p in cands:
        if not os.path.exists(p):
            return p
        if want is None:
            continue
        try:
            if _strip_notes(_read_text(p)).strip() == want:
                return p
        except OSError:
            pass
    # 全都改过：用第一个没被占用的编号
    for p in cands:
        if not os.path.exists(p):
            return p
    return os.path.join(out_dir, "%s(%d).txt" % (base, k))


def _list_dir(media_name):
    """清单所在目录：视频同目录（不可写就退回 output\字幕）。"""
    base = os.path.splitext(os.path.basename(media_name or ""))[0] or "清单"
    out_dir = ""
    try:
        import srt_roundtrip as RT
        p = RT.media_file(media_name)
        if p:
            d = os.path.dirname(p)
            if d and os.path.isdir(d) and os.access(d, os.W_OK):
                out_dir = d
    except (Exception, SystemExit):
        pass
    if not out_dir:
        out_dir = SRT_DIR
    return base, out_dir


def _existing_lists(media_name):
    """已经存在的清单文件（按修改时间从新到旧）。

    ★ 为什么不能拿 list_path() 代替：它的语义是"找下一个【可写】的文件名"，
      content=None 时**必然**返回一个还不存在的路径。用它去找"用户改过的那份"
      永远找不到 —— 于是第 2 步（把改好的字写回 Resolve）永远走不到，
      每次都判成"没改过"、重新导出并另起一个 (1).txt。
    """
    base, out_dir = _list_dir(media_name)
    out = []
    # ★ 扫描目录，不要按 1、2、3 顺推。
    #   顺推遇到缺号就停：a.txt + a(2).txt（没有 a(1).txt）会把 a(2).txt
    #   漏掉 —— 用户改过的正好是 a(2).txt 时，回填这一步永远走不到。
    #   只认死两种名字：base.txt 和 base(k).txt。
    #   用过的清单改名成 _base.已用HHMM.txt，形态对不上，不会被误认。
    try:
        names = os.listdir(out_dir)
    except OSError:
        names = []
    pat = re.compile(r"^%s\((\d+)\)\.txt$" % re.escape(base))
    for nm in names:
        if nm == base + ".txt" or pat.match(nm):
            p = os.path.join(out_dir, nm)
            if os.path.isfile(p):
                out.append(p)
    try:
        out.sort(key=lambda x: os.path.getmtime(x), reverse=True)
    except OSError:
        pass
    return out


def _pick_edited(name, clean):
    """挑出"用户改过的那份"清单 → (用的那份, 跳过的其它份)。

    ★ 判定按【修改时间】从新到旧：改过的文件 mtime 一定是最新的，
      所以第一份"内容与本次导出不同"的就是用户动过的那份。
    ★ 为什么要把跳过的也返回：目录里同时存在多份改过的清单时，
      默默拿一份旧的去写 Resolve，出来的文字会让人以为程序改坏了。
      列出来让人看见，比猜对重要。
    """
    txt, others = "", []
    clean_body = _strip_notes(clean).strip()
    for p in _existing_lists(name):
        try:
            r = _read_text(p)
        except OSError:
            continue
        body = _strip_notes(r).strip()
        if not body or body == clean_body:
            continue                      # 没改过 = 和本次导出内容一样
        if txt:
            others.append(p)
        else:
            txt = p
    return txt, others


def _print_step1(txt, segs, name, plain, copied):
    """第 1 步的窗口提示：清单已就位，去网页 AI 改，改完存回本文件。"""
    print("=" * 66)
    print(" 第 1 步 / 共 2 步：把清单交给 AI 改")
    print("=" * 66)
    print("素材 %s    %d 条    %d 字    %s"
          % (name, len(segs), sum(len(s.get("text") or "") for s in segs),
             "纯文字（按行序配对）" if plain else "带编号"))
    print()
    print("清单文件：%s" % txt)
    print("            （已经弹出来了，现在不用管它）")
    print()
    if copied:
        print(">>> 清单已复制到剪贴板。去网页 AI，直接 Ctrl+V 粘贴。")
    else:
        print(">>> 打开刚才弹出的记事本，Ctrl+A 全选、Ctrl+C 复制。")
    print()
    print("粘的时候把下面这段一起给 AI（照抄即可）：")
    print("-" * 66)
    print("只做中文校对：改错别字、同音字、明显识别错误（人名、地名、")
    print("术语、典籍名优先），删多余口头词。不要改写句子、不要润色。")
    if plain:
        print("一行就是一段，不许合并、不许拆分，返回的行数必须和原文完全一致。")
        print("不要自己加编号或序号，不要加标题，不要解释。")
    else:
        print("每行开头的「数字|」是行号锚点，必须原样保留：不许改数字、")
        print("不许删、不许重排、不许自己重新编号；只改竖线后面的文字。")
        print("条数必须完全一致，不许合并、不许拆分。")
    print("没有把握的专有名词保留原文，在末尾用「#待核实：」开头列出。")
    print("形如 (...) 的是静音段，原样保留，不要删也不要补内容。")
    print("-" * 66)
    print()
    print("=" * 66)
    print(" 第 2 步 / 共 2 步：把 AI 改好的贴回来")
    print("=" * 66)
    print("1. AI 返回后，Ctrl+A 全选、Ctrl+C 复制它给的全文")
    print("2. 切到刚才弹出的记事本，Ctrl+A 全选、Ctrl+V 覆盖、Ctrl+S 保存")
    print("3. 关掉记事本，回来再双击一次 AI校正.bat")
    print()
    print("（保存别选 UTF-16，UTF-8 或 ANSI 都行。黑窗口看完按任意键关掉。）")
    return 0


def _apply_from_txt(txt, segs, fps, name, args, cfg, strip):
    """第 2 步：清单 → 校验 → 写回。

    校验和重建全部交给 rebuild_from_list —— 和面板「导回文字」是同一份实现，
    所以条数闸、长度闸、标点闸、段首标点归位四条两边完全一致。
    """
    import srt_roundtrip as RT

    base = os.path.splitext(name)[0]
    os.makedirs(SRT_DIR, exist_ok=True)
    # 骨架：时间码 / speaker / 词槽都从 Resolve 现取，清单里只有文字
    skel = os.path.join(SRT_DIR, "_%s.base.srt" % base)
    srt, _side, n = RT.export_doc({"segments": segs}, skel, fps, source=name)

    print("=" * 66)
    print(" 第 2 步 / 共 2 步：校验并写回 Resolve")
    print("=" * 66)
    try:
        out_srt, changed, bad, moved = rebuild_from_list(
            srt, txt, strip=strip, max_ratio=cfg.get("max_ratio", 0.5))
    except ValueError as e:
        print("没写回 Resolve：%s" % e)
        print("\n把 %s 改成和原来一样的条数，再双击一次。" % txt)
        return 1

    print("清单 %d 条 ✓   条数一致 ✓   时间码 %d 条逐字节未动 ✓" % (n, n))
    if moved:
        print("段首标点归位 %d 处 ✓" % moved)
    if bad:
        print("有 %d 条没过闸（按原文保留）：" % len(bad))
        for i, why in bad[:8]:
            print("  #%d %s" % (i, why))
    if not changed and not bad:
        print("\n和原文一模一样，没有要改的。Resolve 没动。")
        return 0

    diff_path = os.path.join(SRT_DIR, "_AI差异.txt")
    with io.open(diff_path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("共 %d 条，改动 %d 条\r\n\r\n" % (len(segs), len(changed)))
        for i, old, new in changed:
            f.write("#%d\r\n  原：%s\r\n  新：%s\r\n\r\n" % (i, old, new))
    print("\n改动 %d 条：" % len(changed))
    for i, old, new in changed[:args.show]:
        print("  #%d" % i)
        print("    原：%s" % old)
        print("    新：%s" % new)
    if len(changed) > args.show:
        print("  …还有 %d 条，完整列表：%s" % (len(changed) - args.show, diff_path))

    if not args.yes:
        print()
        try:
            ans = input("写回 Resolve 吗？文字会换成上面这份（y/N）：").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans = ""
        if ans not in ("y", "yes", "是"):
            print("已取消，Resolve 里没动。改好的文件留着：%s" % out_srt)
            return 0

    try:
        doc, rep = RT.import_srt(out_srt, out_srt + ".speakers.json", None,
                                 out_srt[:-4] + ".doc.json")
    except ValueError as e:
        # ★ 时间码对不上这类问题要给人话，不要一屏 traceback
        print("没写回 Resolve：%s" % e)
        return 1
    print("SRT %d 条 / 伴生 %d 段 / 条数一致 %s"
          % (rep["cues"], rep["side"], rep["same_count"]))
    ok = RT.apply_to_resolve(doc, name, rep["fps"], refresh_state=True)
    if ok:
        # 清单用完改名，免得下次双击又被当成"改完了"重复写一遍
        used = os.path.join(os.path.dirname(txt), "_%s.已用%s.txt"
                            % (base, time.strftime("%H%M")))
        try:
            os.replace(txt, used)
        except OSError:
            pass
        print("\n完成。Resolve 里已是校正后的文字（说话人/时间轴未动）。")
        print("下一次双击会重新导出新清单。")
    return 0 if ok else 1


def manual(args):
    """两阶段：清单没改 → 导出；改过 → 校验写回。

    和面板「导出文字 / 导回文字」共用 build_list / rebuild_from_list，
    所以标点闸、段首标点归位、条数闸两边一模一样 —— 只有入口不同。
    """
    cfg = load_cfg()
    mp, tl, clip, fps, segs, name = _target(args.media, args.timeline)
    if args.plain:
        plain = True
    elif args.number:
        plain = False
    else:
        plain = not bool(cfg.get("manual_numbering", True))
    strip = _proj_strip()
    clean = build_list(segs, name, plain=plain, strip=strip)
    # ★ 找"用户改过的那份清单"：按修改时间从新到旧，取第一份内容与本次
    #   导出不同、且非空的。内容与 clean 相同 = 没改过 = 重新导出。
    txt, others = _pick_edited(name, clean)
    if others:
        print("另外还有 %d 份改过的清单，本次用最近改动的这份：" % len(others))
        print("  用：%s" % txt)
        for p in others:
            print("  跳过：%s" % p)
    # 比较时去掉 # 说明行：原样没改就重新导出，改过就走回填
    if args.force_export or not txt:
        txt = list_path(name, clean)
        with io.open(txt, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(clean)
        copied = _to_clipboard(clean)
        try:
            import subprocess
            subprocess.Popen(["notepad.exe", txt])
        except Exception:
            pass
        return _print_step1(txt, segs, name, plain, copied)
    return _apply_from_txt(txt, segs, fps, name, args, cfg, strip)


def check():
    cfg = load_cfg()
    print("配置文件：%s %s" % (CFG_PATH, "" if os.path.exists(CFG_PATH) else "（不存在）"))
    print("  base_url = %s" % cfg["base_url"])
    print("  model    = %s" % cfg["model"])
    k = str(cfg.get("api_key") or "")
    print("  api_key  = %s" % (("已填（%s…%s，%d 位）" % (k[:4], k[-4:], len(k)))
                               if len(k) > 8 else "没填"))
    print("  timeout  = %ss / 每块 %s 字 %s 条"
          % (cfg["timeout"], cfg["chunk_chars"], cfg["chunk_cues"]))
    if len(k) > 8:
        print("\n发一个最小请求试连通…")
        try:
            r = _post(cfg, "1|你好世界")
            print("  通了，回复：%s" % (r or "")[:120].replace("\n", " "))
        except Exception as e:
            print("  失败：%s" % e)
            return 1
    else:
        print("\n没填 key，只看了配置。填好后跑 python aifix.py check 验连通。")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="跑一遍校正")
    r.add_argument("--srt", default="", help="默认取 output\\字幕 里最新的")
    r.add_argument("--limit", type=int, default=0, help="只处理前 N 条（试水用）")
    r.add_argument("--yes", action="store_true", help="不问，直接写回")
    r.add_argument("--no-apply", action="store_true", help="只生成文件，不写 Resolve")
    r.add_argument("--mock", action="store_true", help="不联网，本地造改动（验证链路）")
    r.add_argument("--dry-run", action="store_true", help="只显示会送出去什么，不发请求")
    r.add_argument("--show", type=int, default=12, help="控制台最多显示几条改动")
    sub.add_parser("check", help="看配置与连通性")
    m = sub.add_parser("manual", help="手工搬运：导出清单 / 回填（不用 key）")
    m.add_argument("--media", default="", help="素材名；不给就用当前时间线第一个片段")
    m.add_argument("--timeline", action="store_true", help="明确走当前时间线")
    m.add_argument("--yes", action="store_true", help="不问，直接写回")
    m.add_argument("--force-export", action="store_true", help="不管清单改没改，重新导出")
    m.add_argument("--plain", action="store_true", help="清单不带编号（一行一段，按行序配对）")
    m.add_argument("--number", action="store_true", help="清单带编号（默认）")
    m.add_argument("--show", type=int, default=12, help="控制台最多显示几条改动")
    a = ap.parse_args()
    if a.cmd == "check":
        return check()
    if a.cmd == "run":
        return run(a)
    if a.cmd == "manual":
        return manual(a)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
