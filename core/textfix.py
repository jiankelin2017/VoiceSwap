# -*- coding: utf-8 -*-
"""纠正词典：把识别出来的错字换成对字，时间轴一个字都不动。

为什么单独一层
--------------
ASR 的错字是"听着像、模型听错"，模型改不了就只能改字。这一层放在
**识别之后、建 doc / 对齐官方结构之前**，一次修正对两种模式、SRT 导出、
面板显示同时生效；而且只改文字，段边界、说话人、词槽时间一律不碰。

词典格式（一行一条，UTF-8，记事本可直接改）
------------------------------------------
    某错字 = 某药材
    示例文本 → 一圈出边
    呃 =                 ← 右边留空 = 把这个词删掉
    # 井号开头是注释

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
# 分隔符 = → -> Tab 都认；按第一个分隔符切，右边可以再带等号。
# 右边留空 = 把这个词删掉。# 开头是注释。
# 例（去掉行首 # 才生效）：
# 某药山 = 某药材
# 示例文本 → 一圈出边
# 呃 =
#
# 改完保存即可：守护下一轮自动按新词典重写文字，不用重跑识别。
"""

_SEPS = ("->", "→", "=", "\t")
_CACHE = {}          # abspath -> (mtime, size, Rules)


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


def parse(text, path=""):
    pairs, problems = [], []
    for i, line in enumerate(text.splitlines(), 1):
        s = line.strip().lstrip("\ufeff")
        if not s or s.startswith("#"):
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
    return Rules(pairs, problems, path)


def load(path=None):
    """读词典（按 mtime+size 缓存，改完立刻生效，不用重启守护）。"""
    p = find_dict(path)
    try:
        st = os.stat(p)
        key = (int(st.st_mtime), st.st_size)
    except OSError:
        return Rules([], [], p)
    hit = _CACHE.get(p)
    if hit and hit[0] == key[0] and hit[1] == key[1]:
        return hit[2]
    try:
        with io.open(p, "r", encoding="utf-8-sig") as f:
            rules = parse(f.read(), p)
    except (OSError, UnicodeDecodeError) as e:
        rules = Rules([], ["词典读不出来（%s），本轮不修正" % e], p)
    _CACHE[p] = (key[0], key[1], rules)
    return rules


def sig(path=None):
    """词典签名：进状态指纹用，词典一改，已有素材会按新词典重写一遍。

    ★ 空词典一律算 "d0"：文件不存在、或者文件里没有一条有效词条，
      都跟"没有词典"是同一件事。以前建一个空文件，签名就从 d0 变成
      d<时间>-<大小>，所有已有素材都被判成"设置改了" → 白跑一次 ASR。
    """
    p = find_dict(path)
    try:
        st = os.stat(p)
    except OSError:
        return "d0"
    if not len(load(p)):
        return "d0"
    return "d%d-%d" % (int(st.st_mtime), st.st_size)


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
    a = ap.parse_args()
    rules = load(a.dict or None)
    print("词典：%s（%d 条）" % (rules.path, len(rules)))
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
