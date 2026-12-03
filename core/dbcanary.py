# -*- coding: utf-8 -*-
"""C 方案的"格式探针"：验证转录在 Project.db 里的二进制格式会不会随版本变。

为什么不做写入器
----------------
写入要复刻 Resolve 的私有序列化（BlobData 头 + zstd 段 + 长度前缀），
一次 Resolve 升级就可能全废，而且写坏=工程打不开。
你的目标是"验证会不会跟随版本失效"，那只需要能**稳定地读出同一份内容并比对字节**。

做法（金丝雀）
--------------
1. 用官方 API 写入一份**固定内容**的转录（canary）；
2. 保存工程，等 DB 落盘；
3. 在 Project.db 里找出包含 canary 文本的那个 blob；
4. 记录长度 / 头 / zstd 帧偏移 / sha256 作为基线；
5. 换版本后跑 --check，同一份 canary 产出不同字节 → 格式变了。

注意：会临时改写并恢复你的转录（原内容会备份到 state/）。
"""
import hashlib
import json
import os
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import resolve_io  # noqa: E402
import transcription as TR  # noqa: E402

BASE = os.path.join(ROOT, "state", "format_baseline.json")
CANARY_A = "金丝雀甲甲"
CANARY_B = "金丝雀乙乙"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def canary_doc():
    def seg(a, b, t):
        return {"start": a, "end": b, "text": t,
                "words": [{"start": a, "end": b, "text": t}]}
    return {"language": "zh-CN",
            "segments": [seg("00:00:00:00", "00:00:02:00", CANARY_A),
                         seg("00:00:03:00", "00:00:05:00", CANARY_B)]}


def find_project_db(project_name):
    """按工程名找 Project.db（先找当前用户的工程库）。"""
    roots = []
    home = os.path.expanduser("~")
    roots.append(os.path.join(home, "Resolve Project Library"))
    # dblist.conf 里可能还有别的库
    try:
        conf = os.path.join(os.environ["APPDATA"],
                            r"Blackmagic Design\DaVinci Resolve\Preferences\dblist.conf")
        with open(conf, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                parts = ln.strip().split(":")
                if len(parts) >= 2 and parts[-1].upper() == "DISK":
                    p = parts[1].strip()
                    if p and p not in roots:
                        roots.append(p)
    except OSError:
        pass
    for root in roots:
        base = os.path.join(root, "Resolve Projects", "Users")
        if not os.path.isdir(base):
            continue
        for user in os.listdir(base):
            p = os.path.join(base, user, "Projects", project_name, "Project.db")
            if os.path.exists(p):
                return p
    return None


def find_canary_blob(db_path, needles):
    """在 DB 的所有二进制列里找含 canary 文本的 blob。"""
    con = sqlite3.connect("file:" + db_path.replace("\\", "/") + "?mode=ro", uri=True)
    cur = con.cursor()
    tabs = [r[0] for r in cur.execute("select name from sqlite_master where type='table'")]
    want = [n.encode("utf-8") for n in needles]
    hits = []
    for t in tabs:
        cols = [c[1] for c in cur.execute('pragma table_info("%s")' % t)]
        rows, names = None, None
        for sql, nm in (('select rowid, * from "%s"' % t, ["rowid"] + cols),
                        ('select * from "%s"' % t, cols)):
            try:
                rows = cur.execute(sql).fetchall()
                names = nm
                break
            except Exception:
                continue
        if rows is None:
            continue
        for r in rows:
            for name, v in zip(names, r):
                if isinstance(v, bytes) and len(v) >= 32:
                    data = v
                elif isinstance(v, str) and len(v) >= 8:
                    data = v.encode("utf-8")
                else:
                    continue
                if all(w in data for w in want):
                    rid = r[0] if names and names[0] == "rowid" else None
                    hits.append({"table": t, "column": name, "rowid": rid,
                                 "blob": data})
    con.close()
    # 优先要真正的二进制 blob（转录就存在 BtLockableBlob 里）
    for h in hits:
        if h["table"] == "BtLockableBlob":
            return h
    return hits[0] if hits else None


def features(blob):
    zs = []
    i = 0
    while True:
        j = blob.find(ZSTD_MAGIC, i)
        if j < 0:
            break
        zs.append(j)
        i = j + 1
    return {
        "len": len(blob),
        "sha256": hashlib.sha256(blob).hexdigest(),
        "head_hex": blob[:48].hex(),
        "tail_hex": blob[-16:].hex(),
        "zstd_at": zs,
    }


def resolve_version(rs):
    for fn in ("GetVersionString", "GetVersion"):
        try:
            f = getattr(rs, fn, None)
            if f:
                v = f()
                if v:
                    return str(v)
        except Exception:
            pass
    return "?"


def run(rs, record):
    pm = rs.GetProjectManager()
    proj = pm.GetCurrentProject()
    if not proj:
        return {"ok": False, "err": "没有打开的工程"}
    name = proj.GetName()
    db = find_project_db(name)
    if not db:
        return {"ok": False, "err": "找不到工程数据库：%s" % name}
    tl = proj.GetCurrentTimeline()
    if not tl:
        return {"ok": False, "err": "没有打开的时间线"}
    media = TR.timeline_clips(tl)[0]["item"].GetMediaPoolItem()
    orig = media.GetTranscription() or {}
    os.makedirs(os.path.dirname(BASE), exist_ok=True)
    bak = os.path.join(ROOT, "state", "canary_orig.json")
    with open(bak, "w", encoding="utf-8") as f:
        json.dump(orig, f, ensure_ascii=False)

    try:
        media.SetTranscription(canary_doc())
        pm.SaveProject()
        time.sleep(2.5)
        hit = find_canary_blob(db, [CANARY_A])
        if not hit:
            return {"ok": False, "err": "DB 里没找到 canary 转录"}
        f = features(hit["blob"])
        f["table"] = hit["table"]
        f["column"] = hit["column"]
        f["version"] = resolve_version(rs)
        f["t"] = int(time.time())
        f["project"] = name
    finally:
        media.SetTranscription(orig)
        pm.SaveProject()
        time.sleep(1.0)

    if record:
        with open(BASE, "w", encoding="utf-8") as fh:
            json.dump(f, fh, ensure_ascii=False, indent=1)
        return {"ok": True, "recorded": True, "features": f, "baseline": BASE}

    # 对比
    try:
        with open(BASE, "r", encoding="utf-8") as fh:
            base = json.load(fh)
    except (OSError, ValueError):
        return {"ok": True, "recorded": False, "features": f,
                "note": "没有基线，先跑 --record"}
    same_struct = (base.get("head_hex") == f["head_hex"]
                   and base.get("zstd_at") == f["zstd_at"]
                   and base.get("tail_hex") == f["tail_hex"])
    same_bytes = base.get("sha256") == f["sha256"]
    return {"ok": True, "recorded": False, "features": f, "baseline": base,
            "same_bytes": same_bytes, "same_struct": same_struct,
            "version_now": f["version"], "version_base": base.get("version")}
