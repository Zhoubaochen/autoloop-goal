"""SQLite：把项目自己的库接进来，一张表/视图就是一条对象。

一律 mode=ro 只读打开，只跑 SELECT——写不进这个文件。
连接器的「地址」就是库文件路径，相对路径按数据目录算。
"""

import os
import re
import sqlite3
import time
import urllib.parse
from pathlib import Path

TYPE = {
    "label": "SQLite",
    "host": "",
    "baseUrl": "",
    "auth": "none",
    "tokenHint": "只读打开（mode=ro），只跑 SELECT，写一律拒绝",
    "kinds": [
        {"id": "t", "label": "表"},
        {"id": "v", "label": "视图"},
    ],
    # 表单按类型换标签：这个类型的「地址」是文件路径，没有仓库也没有令牌
    "fields": {
        "baseUrl": {"label": "数据库文件", "placeholder": "C:\\path\\to\\your.sqlite3"},
        "defaultRepo": {"hidden": True},
        "token": {"hidden": True},
    },
}

ROWS = 5          # 正文里给几行样例
CELL = 60         # 单元格截断，免得太宽把提示词撑爆


def _file(ctx) -> Path:
    raw = str(ctx.cfg.get("baseUrl") or "").strip()
    if raw.startswith("file:"):
        raw = urllib.parse.unquote(urllib.parse.urlparse(raw).path)
        if re.match(r"^/[A-Za-z]:", raw):   # file:///C:/x → C:/x
            raw = raw[1:]
    raw = os.path.expanduser(raw)
    if not raw:
        raise ctx.error("connector_path_empty", "还没填数据库文件",
                        "在连接器里填 .sqlite3 文件的路径，例如 C:\\path\\x.sqlite3")
    p = Path(raw)
    if not p.is_absolute():
        p = ctx.home / p
    return p


def _open(ctx):
    p = _file(ctx)
    if not p.is_file():
        raise ctx.error("connector_not_found", f"找不到数据库文件：{p}",
                        "确认路径写对了，且文件是 .sqlite3 / .db", 404)
    try:
        conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise ctx.error("connector_sqlite_open", f"打不开这个库：{exc}",
                        "确认它是 SQLite 库、当前账号有读权限") from exc
    conn.row_factory = sqlite3.Row
    return conn


def _qident(name):
    return '"' + str(name).replace('"', '""') + '"'


def _objects(conn):
    rows = conn.execute(
        "select name, type, sql from sqlite_master "
        "where type in ('table','view') and name not like 'sqlite_%' "
        "order by type, name").fetchall()
    return [dict(r) for r in rows]


def _cell(v):
    if v is None:
        return "NULL"
    s = str(v).replace("\n", " ⏎ ")
    return s[:CELL] + ("…" if len(s) > CELL else "")


def probe(ctx):
    steps = []

    def step(key, label, ok, detail, ms=0):
        steps.append({"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms})

    t0 = time.time()
    try:
        p = _file(ctx)
    except Exception as exc:  # noqa: BLE001
        step("path", "文件", False, getattr(exc, "message", str(exc)))
        return steps
    if not p.is_file():
        step("path", "文件", False, f"没有这个文件：{p}")
        return steps
    step("path", "文件", True, f"{p.name} · {max(1, round(p.stat().st_size / 1024))} KB",
         int((time.time() - t0) * 1000))

    t0 = time.time()
    try:
        conn = _open(ctx)
    except Exception as exc:  # noqa: BLE001
        msg = getattr(exc, "message", str(exc))
        hint = getattr(exc, "hint", "")
        step("open", "打开", False, msg + ("｜" + hint if hint else ""))
        step("read", "读表", None, "未执行")
        step("write", "写保护", None, "未执行")
        return steps
    try:
        step("open", "打开", True, "只读打开（mode=ro）", int((time.time() - t0) * 1000))

        t0 = time.time()
        try:
            ver = conn.execute("select sqlite_version()").fetchone()[0]
            objs = _objects(conn)
            tables = [o for o in objs if o["type"] == "table"]
            views = [o for o in objs if o["type"] == "view"]
            sample = tables[0]["name"] if tables else ""
            step("read", "读表", True,
                 f"SQLite {ver} · {len(tables)} 张表 / {len(views)} 个视图"
                 + (f"，样例：{sample}" if sample else ""),
                 int((time.time() - t0) * 1000))
        except Exception as exc:  # noqa: BLE001 - 读不动就是坏库
            step("read", "读表", False, str(exc)[:160])

        t0 = time.time()
        try:
            conn.execute("create table _probe_write(x integer)")
            step("write", "写保护", False, "这个库能被写进去，只读没生效")
        except Exception:  # noqa: BLE001 - 写失败才是对的
            step("write", "写保护", True, "写入被拒绝（只读连接）",
                 int((time.time() - t0) * 1000))
    finally:
        conn.close()
    return steps


def search(ctx, kind, q, limit=20):
    want = "view" if kind == "v" else "table"
    ql = str(q or "").strip().lower()
    conn = _open(ctx)
    try:
        objs = [o for o in _objects(conn) if o["type"] == want]
        if ql:
            objs = [o for o in objs if ql in o["name"].lower()]
        out = []
        for o in objs[:limit]:
            try:
                n = conn.execute(f"select count(*) from {_qident(o['name'])}").fetchone()[0]
                desc = f"{n} 行"
            except Exception:  # noqa: BLE001 - 个别表算不动不影响别的
                n, desc = None, "行数没算出来"
            out.append(ctx.ref(kind, o["name"], label=o["name"], desc=desc,
                               params={"table": o["name"], "rows": n}))
        return out
    finally:
        conn.close()


def resolve(ctx, kind, key):
    name = str(key or "").strip()
    conn = _open(ctx)
    try:
        row = conn.execute(
            "select name, type from sqlite_master where name=? and type in ('table','view')",
            (name,)).fetchone()
        if not row:
            raise ctx.error("connector_not_found", f"库里没有 {name}",
                            f"先看有哪些表：@{ctx.id}:t: 后面不写内容会列出全部", 404)
        try:
            n = conn.execute(f"select count(*) from {_qident(name)}").fetchone()[0]
        except Exception:  # noqa: BLE001
            n = None
        cols = [str(r["name"]) for r in conn.execute(f"pragma table_info({_qident(name)})")]
        what = "视图" if row["type"] == "view" else "表"
        return ctx.ref(kind, name, label=name,
                       desc=f"{what} · {n if n is not None else '?'} 行 · {len(cols)} 列",
                       params={"table": name, "rows": n, "columns": cols})
    finally:
        conn.close()


def detail(ctx, kind, key, with_comments=False):
    name = str(key or "").strip()
    conn = _open(ctx)
    try:
        row = conn.execute("select sql from sqlite_master where name=? and type in ('table','view')",
                           (name,)).fetchone()
        if not row:
            raise ctx.error("connector_not_found", f"库里没有 {name}",
                            f"先看有哪些表：@{ctx.id}:t: 后面不写内容会列出全部", 404)
        cols = [str(r["name"]) for r in conn.execute(f"pragma table_info({_qident(name)})")]
        lines = [f"列（{len(cols)}）：" + "、".join(cols)]
        ddl = str(row["sql"] or "").strip()
        if ddl:
            lines.append("结构：" + re.sub(r"\s+", " ", ddl)[:600])
        try:
            rows = conn.execute(
                f"select * from {_qident(name)} limit {ROWS}").fetchall()
            if rows:
                lines.append(f"前 {len(rows)} 行：")
                for r in rows:
                    d = dict(r)
                    lines.append("  " + " | ".join(f"{k}={_cell(v)}" for k, v in d.items()))
            else:
                lines.append("这张表没有数据")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"取样例失败：{str(exc)[:120]}")
        return {"ref": f"{ctx.id}:{kind}:{name}", "label": name, "url": "", "state": "",
                "labels": [], "body": "\n".join(lines), "comments": []}
    finally:
        conn.close()
