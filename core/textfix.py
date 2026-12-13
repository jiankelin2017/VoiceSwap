# -*- coding: utf-8 -*-
"""纠正词典：把识别出来的错字换成对字，时间轴一个字都不动。

为什么单独一层
--------------
ASR 的错字是"听着像、模型听错"，模型改不了就只能改字。这一层放在
**识别之后、建 doc / 对齐官方结构之前**，一次修正对两种模式、SRT 导出、
面板显示同时生效；而且只改文字，段边界、说话人、词槽时间一律不碰。

词典格式（一行一条，UTF-8，记事本可直接改）
------------------------------------------
    [医药]                       ← 分组标记（单独一行）
    某错字 = 某药材
    示例文本 → 一圈出边
    呃 =                         ← 右边留空 = 把这个词删掉
    # 井号开头是注释

分组
----
不带分组标记的词条属于「默认」组，**始终生效**（通用词条不该因为选了领域就失效）。
其余分组由 config.json 的 `dict_groups` 选择：

    "dict_groups": []            → 全部启用（默认）
    "dict_groups": ["医药"]       → 默认 + 医药
    "dict_groups": ["医药","政务"] → 默认 + 医药 + 政务

分组选择会进状态指纹：切了领域，已有素材会按新设置重写一遍。
命令行可以查/试：`python textfix.py --list-groups`、`--groups 医药 --text "..."`。

分隔符认 = 、 → 、 -> 和 Tab；按**第一个**分隔符切，所以右边可以再带等号。
匹配是**一次扫描、长的优先**：A→B 之后不会再把 B 拿去匹配别的规则，
不会出现"改完又被改回去"。

用法
----
    python textfix.py --dict 纠正词典.txt --text "某错字的功效"
"""
import io
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
NAME = "纠正词典.txt"

# 空词典模板：装机器时、或文件被误删时按它重建。
# 全是注释、没有词条 —— 里面的示例是注释，不会真去替换用户的文字。
TEMPLATE = """# 纠正词典：一行一条「错 = 对」，只换字，不动时间轴。
# 分隔符 = → -> Tab；右边留空 = 删词；# 开头是注释。
# [组名] 单独一行 = 分组；不带标记的进「默认」组（始终生效）。
# 其他组用 config.json 的 dict_groups 开关，改完自动生效。
# 只加本机模型实际吐出来的错法。
# 例：错字 = 正确写法
#
"""

_SEPS = ("->", "→", "=", "\t")
_GROUP_RE = re.compile(r"^\[(.+?)\]$")     # [组名] 单独一行 = 分组标记
DEFAULT_GROUP = "默认"
_CACHE = {}          # abspath -> (mtime, size, groups_key, Rules)


def norm_groups(groups):
    """把配置里的 dict_groups 归一成 (启用集合 or None)。

    None / 空 → 全部启用（向后兼容：老 config 没有这个键）。
    非空     → 默认组 + 列出的组。默认组始终生效，通用词条不该因为选了领域就失效。
    """
    if groups is None:
        return None
    if isinstance(groups, str):
        groups = [groups]
    if not isinstance(groups, (list, tuple, set, frozenset)):
        # 配置被手改坏（数字/对象/字典）：当作「没选」，不要抛异常。
        # 这里抛 TypeError 会让 statefile.sig → daemon 主循环直接崩。
        return None
    picked = []
    for g in groups or []:
        g = str(g).strip()
        if g and g not in picked:
            picked.append(g)
    if not picked:
        return None
    picked.append(DEFAULT_GROUP)
    return frozenset(picked)


def groups_key(groups):
    """给缓存/签名用的稳定串：全部启用给空串。"""
    g = norm_groups(groups)
    if g is None:
        return ""
    return ",".join(sorted(x for x in g if x != DEFAULT_GROUP))


def find_dict(path=None):
    """找词典文件：显式路径 → 项目根目录 → 核心目录。"""
    if path:
        return path
    for p in (os.path.join(ROOT, NAME), os.path.join(HERE, NAME)):
        if os.path.exists(p):
            return p
    return os.path.join(ROOT, NAME)


def ensure(path=None):
    """确保词典文件在；不在就按模板建一份空的。

    返回 (路径, 是否新建)。**只在缺文件时建**：用户写过的内容一律不碰，
    免得重装、或多点一次「编辑词典」就把人家写的词条抹掉。
    """
    p = find_dict(path)
    if os.path.exists(p):
        return p, False
    try:
        with io.open(p, "w", encoding="utf-8") as f:
            f.write(TEMPLATE)
    except OSError:
        return p, False
    return p, True


class Rules:
    """一份编译好的词典。空词典是假值，调用方可以 `if rules:` 跳过。"""

    def __init__(self, pairs, problems, path=""):
        self.path = path
        self.pairs = pairs
        self.problems = problems
        # ★ 早退路径（文件不存在 / 读失败）不经过 parse()，这两个属性必须在这里
        #   就有默认值，否则调用方访问 .groups/.enabled 会 AttributeError。
        self.groups = [DEFAULT_GROUP]
        self.enabled = None
        self._map, self._pat = {}, None
        if pairs:
            # 长的优先：否则「某药」会先把「某药材」吃掉一半
            ordered = sorted(pairs, key=lambda p: -len(p[0]))
            self._map = dict(ordered)
            self._pat = re.compile("|".join(re.escape(w) for w, _ in ordered))

    def __bool__(self):
        return self._pat is not None

    def __len__(self):
        return len(self.pairs)

    def apply(self, text):
        """返回 (新文字, [(错, 对), ...])。"""
        if not self._pat or not text:
            return text, []
        hits = []

        def _sub(m):
            w = m.group(0)
            r = self._map.get(w, w)
            hits.append((w, r))
            return r

        return self._pat.sub(_sub, text), hits


def parse(text, path="", groups=None):
    """解析词典。`[组名]` 开启一个新分组；不带标记的词条属于「默认」。

    groups 见 norm_groups()：None = 全部启用，非空 = 默认组 + 列出的组。
    被关掉的分组**静默跳过**（不报 problems，否则切一次领域就一堆噪音）。
    """
    enabled = norm_groups(groups)
    pairs, problems = [], []
    all_groups, cur = [], DEFAULT_GROUP
    for i, line in enumerate(text.splitlines(), 1):
        s = line.strip().lstrip("\ufeff")
        if not s or s.startswith("#"):
            continue
        m = _GROUP_RE.match(s)
        if m:
            cur = m.group(1).strip() or DEFAULT_GROUP
            if cur not in all_groups:
                all_groups.append(cur)
            continue
        if enabled is not None and cur not in enabled:
            continue
        cut = -1
        sep = ""
        for sp in _SEPS:
            k = s.find(sp)
            if k >= 0 and (cut < 0 or k < cut):
                cut, sep = k, sp
        if cut < 0:
            problems.append("第 %d 行没有分隔符，已忽略：%s" % (i, s))
            continue
        wrong = s[:cut].strip()
        right = s[cut + len(sep):].strip()
        if not wrong:
            problems.append("第 %d 行左边是空的，已忽略" % i)
            continue
        if wrong == right:
            problems.append("第 %d 行左右一样，已忽略：%s" % (i, wrong))
            continue
        pairs.append((wrong, right))
    rules = Rules(pairs, problems, path)
    if DEFAULT_GROUP not in all_groups:
        all_groups.insert(0, DEFAULT_GROUP)
    rules.groups = all_groups
    rules.enabled = enabled
    return rules


def load(path=None, groups=None):
    """读词典（按 mtime+size+分组选择缓存，改完立刻生效，不用重启守护）。"""
    p = find_dict(path)
    gk = groups_key(groups)
    try:
        st = os.stat(p)
        key = (int(st.st_mtime), st.st_size)
    except OSError:
        return Rules([], [], p)
    hit = _CACHE.get(p)
    if hit and hit[0] == key[0] and hit[1] == key[1] and hit[2] == gk:
        return hit[3]
    try:
        with io.open(p, "r", encoding="utf-8-sig") as f:
            rules = parse(f.read(), p, groups)
    except (OSError, UnicodeDecodeError) as e:
        rules = Rules([], ["词典读不出来（%s），本轮不修正" % e], p)
    _CACHE[p] = (key[0], key[1], gk, rules)
    return rules


def sig(path=None, groups=None):
    """词典签名：进状态指纹用，词典一改、或切换分组，已有素材按新设置重写一遍。

    ★ 空词典一律算 "d0"：文件不存在、或者文件里没有一条有效词条，
      都跟"没有词典"是同一件事。以前建一个空文件，签名就从 d0 变成
      d<时间>-<大小>，所有已有素材都被判成"设置改了" → 白跑一次 ASR。
    ★ 分组选择也进签名：切了领域要重做，否则旧文字还按旧分组留着。
    """
    p = find_dict(path)
    gk = groups_key(groups)
    suffix = ("|g" + gk) if gk else ""
    try:
        st = os.stat(p)
    except OSError:
        return "d0" + suffix
    if not len(load(p, groups)):
        return "d0" + suffix
    return "d%d-%d" % (int(st.st_mtime), st.st_size) + suffix


def apply_blocks(blocks, rules):
    """[(start, end, text)] → 修正后的同结构列表 + 命中明细。

    只动第三个元素（文字），时间和顺序原样带走。
    """
    if not rules:
        return blocks, {}
    out, tally = [], {}
    for item in blocks:
        try:
            s, e, t = item[0], item[1], item[2]
        except (TypeError, IndexError):
            out.append(item)
            continue
        t2, hits = rules.apply(t)
        for w, r in hits:
            tally[(w, r)] = tally.get((w, r), 0) + 1
        out.append((s, e, t2) + tuple(item[3:]))
    return out, tally


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--dict", default="")
    ap.add_argument("--text", default="")
    ap.add_argument("--groups", default="",
                    help="只启用这些分组，逗号分隔（默认组始终启用）；留空=全部")
    ap.add_argument("--list-groups", action="store_true", help="只列出分组")
    a = ap.parse_args()
    picked = [g.strip() for g in a.groups.split(",") if g.strip()]
    rules = load(a.dict or None, picked)
    if a.list_groups:
        base = load(a.dict or None, None)
        print("词典：%s" % rules.path)
        for g in base.groups:
            on = (rules.enabled is None) or (g in rules.enabled)
            print("  [%s] %s" % (g, "启用" if on else "关闭"))
        return 0
    print("词典：%s（%d 条）" % (rules.path, len(rules)))
    if rules.enabled is not None:
        print("启用分组：%s" % "、".join(sorted(rules.enabled)))
    for p in rules.problems:
        print("  ! " + p)
    if a.text:
        new, hits = rules.apply(a.text)
        print("原文：" + a.text)
        print("改后：" + new)
        print("命中：%s" % ("、".join("%s→%s" % h for h in hits) or "无"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
