"""外部待办源：把 WPS 表格 / Confluence 页面里的表格当成待办来源，同步进来。

自己不在日历里凭空造数据，只做三件事：
1. 存「源」的配置：用哪个连接器实例、读哪个对象（数据表 / 页面）、哪一列是什么；
2. 借连接器的 `rows()` 把表读成 `{columns, rows:[{id, cells}]}`；
3. 按列映射翻成待办，交给 `todos.upsert_external` 做增 / 改 / 删。

配置文件是数据目录下的 `todo_sources.json`，跟 `todos.json` 平级。
同步是单向的：源怎么改，日历就跟着怎么变；源里删掉的行，本地也跟着消失。
本地在日历上勾掉一条同步来的待办，只影响日历，不会写回源——要回写那是另一件事。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from datetime import date, datetime
from pathlib import Path

from autoloop import clock
from autoloop.config import home_dir

from . import todos as todo_store

KIND_LABEL = {"t": "数据表", "p": "页面", "s": "空间"}
LIMIT = 500                      # 一次最多拉这么多行，够日历用；再多就该拆分源了
SAMPLE = 5                       # 试读时给几行样例
DEFAULT_DONE = ["已完成", "完成", "已关闭", "关闭", "done", "closed", "true", "是", "✓"]
DATE_FIELDS = ("title", "date", "time", "note", "done")

_D = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
_D_SHORT = re.compile(r"^(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?$")
_D_COMPACT = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_T = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{1,2})")


class SourceError(Exception):
    """待办源操作失败：机器码 + 一句人话 + 怎么办，路由直接翻译。"""

    def __init__(self, code: str, message: str, hint: str = "", status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.status = status

    def as_dict(self) -> dict:
        out = {"ok": False, "error": self.code, "message": self.message}
        if self.hint:
            out["hint"] = self.hint
        return out


# ---------------------------------------------------------------- 存取

def path() -> Path:
    return home_dir() / "todo_sources.json"


def _write(data: dict) -> None:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        for attempt in range(5):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _row(raw: dict) -> dict:
    mapping = raw.get("mapping") if isinstance(raw.get("mapping"), dict) else {}
    return {
        "id": str(raw.get("id") or ""),
        "label": str(raw.get("label") or "").strip(),
        "connector": str(raw.get("connector") or "").strip(),
        "kind": str(raw.get("kind") or "t").strip() or "t",
        "object": str(raw.get("object") or "").strip(),
        "mapping": {k: str(mapping.get(k) or "").strip() for k in DATE_FIELDS},
        "doneValues": [str(x).strip() for x in (raw.get("doneValues") or []) if str(x).strip()],
        "enabled": bool(raw.get("enabled", True)),
        "lastSync": raw.get("lastSync") if isinstance(raw.get("lastSync"), dict) else {},
        "created_at": str(raw.get("created_at") or ""),
    }


def list_sources() -> list[dict]:
    try:
        raw = json.loads(path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 文件坏了不能把日历整页弄挂
        return []
    rows = raw.get("sources") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return []
    out = [_row(r) for r in rows if isinstance(r, dict)]
    return [r for r in out if r["id"]]


def get_source(sid: str) -> dict | None:
    key = str(sid or "").strip()
    for r in list_sources():
        if r["id"] == key:
            return r
    return None


def _save_all(rows: list[dict]) -> None:
    _write({"sources": rows})


def _clean(payload: dict, sid: str = "", strict: bool = True) -> dict:
    """校验并补默认值。strict=False 给试读用：还没拿到列名时标题/日期当然选不出来。"""
    payload = payload if isinstance(payload, dict) else {}
    cid = str(payload.get("connector") or "").strip()
    if not cid:
        raise SourceError("source_need_connector", "得先选一个连接器实例",
                          "数据源是借连接器读的：先在「系统参数 → 连接器」里配好 WPS 或 Confluence")
    obj = str(payload.get("object") or "").strip()
    if not obj:
        raise SourceError("source_need_object", "还得填读哪个对象",
                          "WPS 填数据表名，Confluence 填页面 ID 或标题")
    mapping = payload.get("mapping") if isinstance(payload.get("mapping"), dict) else {}
    mapped = {k: str(mapping.get(k) or "").strip() for k in DATE_FIELDS}
    if strict and not mapped["title"]:
        raise SourceError("source_need_title", "「标题」列必须选", "待办没标题在日历上没法看")
    if strict and not mapped["date"]:
        raise SourceError("source_need_date", "「日期」列必须选",
                          "日历靠这一列决定落在哪天；没有日期列就没法上日历")
    done_values = payload.get("doneValues")
    if isinstance(done_values, str):
        done_values = re.split(r"[,，;；\s]+", done_values)
    done_values = [str(x).strip() for x in (done_values or []) if str(x).strip()]
    return {
        "id": str(sid or "").strip() or "ts_" + uuid.uuid4().hex[:10],
        "label": str(payload.get("label") or "").strip() or obj,
        "connector": cid,
        "kind": str(payload.get("kind") or "t").strip() or "t",
        "object": obj,
        "mapping": mapped,
        "doneValues": done_values or list(DEFAULT_DONE),
        "enabled": bool(payload.get("enabled", True)),
        "lastSync": payload.get("lastSync") if isinstance(payload.get("lastSync"), dict) else {},
        "created_at": str(payload.get("created_at") or "") or clock.now_iso(),
    }


def save_source(payload: dict, sid: str = "") -> dict:
    payload = payload if isinstance(payload, dict) else {}
    key = str(sid or payload.get("id") or "").strip()
    rows = list_sources()
    old = next((r for r in rows if r["id"] == key), None) if key else None
    if key and old is None:
        raise SourceError("source_missing", f"没有这个待办源：{key}", status=404)
    if old:
        merged = {**old, **payload}
        if "lastSync" not in payload:
            merged["lastSync"] = old.get("lastSync") or {}
        row = _clean(merged, key)
        rows = [row if r["id"] == key else r for r in rows]
    else:
        row = _clean(payload)
        rows.append(row)
    _save_all(rows)
    return row


def delete_source(sid: str) -> dict:
    """删源：连它同步进来的待办一起清掉，否则日历上会留下一批没人管的孤儿。"""
    key = str(sid or "").strip()
    rows = list_sources()
    hit = next((r for r in rows if r["id"] == key), None)
    if hit is None:
        raise SourceError("source_missing", f"没有这个待办源：{key}", status=404)
    _save_all([r for r in rows if r["id"] != key])
    dropped = _drop_local(key)
    return {"ok": True, "removedTodos": dropped}


def _drop_local(source_id: str) -> int:
    rows = todo_store._load()
    keep = [r for r in rows if r.get("source") != source_id]
    n = len(rows) - len(keep)
    if n:
        todo_store._save(keep)
    return n


# ---------------------------------------------------------------- 读表

def _pull(cfg: dict) -> dict:
    """借连接器把表读成 {columns, rows}；连接器的错误原样带上怎么改。"""
    from .. import connectors as conn

    try:
        raw = conn.plugin_call(cfg["connector"], "rows", cfg["kind"], cfg["object"], LIMIT)
    except conn.ConnectorError as exc:
        raise SourceError(exc.code, exc.message, exc.hint, exc.status or 502) from exc
    except Exception as exc:  # noqa: BLE001 - 插件怎么炸都不能把日历带崩
        raise SourceError("source_fetch_failed", f"读表失败：{type(exc).__name__}: {exc}"[:300],
                          "看一眼连接器是不是还能用（系统参数 → 连接器 → 自检）", 502) from exc
    if not isinstance(raw, dict):
        raise SourceError("source_bad_payload", "连接器没按约定返回表格",
                          "这个连接器类型可能没实现 rows()", 502)
    rows = [r for r in (raw.get("rows") or []) if isinstance(r, dict)]
    cols = [str(c) for c in (raw.get("columns") or []) if str(c).strip()]
    if not cols:
        seen: list[str] = []
        for r in rows:
            for k in (r.get("cells") or {}):
                if k not in seen:
                    seen.append(str(k))
        cols = seen
    return {"columns": cols, "rows": rows, "source": str(raw.get("source") or ""),
            "tables": [t for t in (raw.get("tables") or []) if isinstance(t, dict)]}


# ---------------------------------------------------------------- 单元格 → 待办

def _cell(cells: dict, col: str) -> str:
    if not col:
        return ""
    value = cells.get(col)
    if value is None:
        # 列名对不上时（表头改过一个字）按包含关系再找一次，别让人重选一遍
        for k, v in cells.items():
            if str(k).strip() == col.strip():
                return "" if v is None else str(v)
        for k, v in cells.items():
            if col.strip() and col.strip() in str(k):
                return "" if v is None else str(v)
        return ""
    if isinstance(value, bool):
        return "true" if value else ""
    if isinstance(value, (list, tuple)):
        return "、".join(str(x) for x in value)
    if isinstance(value, dict):
        for k in ("text", "name", "value", "title"):
            if value.get(k) not in (None, ""):
                return str(value.get(k))
        return "、".join(str(v) for v in value.values() if v not in (None, ""))
    return str(value)


def parse_day(text) -> str:
    """把各种写法的日期读成 YYYY-MM-DD，读不出来给空串（这条就跳过）。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    m = _D.search(raw)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = _D_COMPACT.match(raw)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            m = _D_SHORT.match(raw)
            if not m:
                # 时间戳：秒（10 位）或毫秒（13 位）
                if re.fullmatch(r"\d{10}|\d{13}", raw):
                    ts = int(raw) / (1000 if len(raw) == 13 else 1)
                    try:
                        return datetime.fromtimestamp(ts).date().isoformat()
                    except (OverflowError, OSError, ValueError):
                        return ""
                try:                      # 最后交给标准库，ISO 带 T 的也能吃
                    return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()
                except ValueError:
                    return ""
            y, mo, d = date.today().year, int(m.group(1)), int(m.group(2))
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return ""


def parse_time(text) -> str:
    """从同一格子里抠 HH:MM；「全天」「上午」这种没有具体点数的一律当空。"""
    m = _T.search(str(text or ""))
    if not m:
        return ""
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return ""
    return f"{h:02d}:{mi:02d}"


def _is_done(text, values: list[str]) -> bool:
    low = str(text or "").strip().lower()
    if not low:
        return False
    return any(low == str(v).strip().lower() for v in values)


def _map_rows(cfg: dict, raw: dict) -> tuple[list[dict], int]:
    """把表里的行翻成待办条目；返回（条目, 因为没日期被跳过的行数）。"""
    mapping = cfg["mapping"]
    if not mapping.get("date"):
        return [], 0          # 试读阶段还没选日期列，不算「跳过」
    done_values = cfg.get("doneValues") or list(DEFAULT_DONE)
    items: list[dict] = []
    skipped = 0
    for idx, r in enumerate(raw.get("rows") or []):
        cells = r.get("cells") if isinstance(r.get("cells"), dict) else {}
        day_text = _cell(cells, mapping["date"])
        day = parse_day(day_text)
        if not day:
            skipped += 1
            continue
        title = _cell(cells, mapping["title"]).strip()
        if not title:
            skipped += 1
            continue
        ext = str(r.get("id") or "").strip() or f"r{idx}"
        items.append({
            "ext_id": ext,
            "title": title,
            "date": day,
            "time": parse_time(day_text) or parse_time(_cell(cells, mapping.get("time") or "")),
            "note": _cell(cells, mapping.get("note") or ""),
            "done": _is_done(_cell(cells, mapping.get("done") or ""), done_values),
        })
    return items, skipped


# ---------------------------------------------------------------- 试读 / 同步

def preview(payload: dict) -> dict:
    """存之前先看一眼：这份配置读出来的是哪几列、前几行长什么样。"""
    cfg = _clean({**(payload or {}), "id": "ts_preview"},
                 str((payload or {}).get("id") or ""), strict=False)
    raw = _pull(cfg)
    items, skipped = _map_rows(cfg, raw)
    sample = []
    for r in (raw.get("rows") or [])[:SAMPLE]:
        cells = r.get("cells") if isinstance(r.get("cells"), dict) else {}
        sample.append({str(k): _cell(cells, str(k))[:80] for k in list(cells)[:12]})
    return {"ok": True, "columns": raw["columns"], "sample": sample,
            "source": raw.get("source") or "", "tables": raw.get("tables") or [],
            "rows": len(raw.get("rows") or []), "mapped": len(items), "skipped": skipped}


def sync(sid: str) -> dict:
    cfg = get_source(sid)
    if cfg is None:
        raise SourceError("source_missing", f"没有这个待办源：{sid}", status=404)
    if not cfg["enabled"]:
        raise SourceError("source_disabled", f"这个源已停用：{cfg['label']}", "先启用再同步")
    raw = _pull(cfg)
    items, skipped = _map_rows(cfg, raw)
    stats = todo_store.upsert_external(cfg["id"], items)
    result = {"ok": True, "source": cfg["id"], "label": cfg["label"],
              **stats, "skipped": skipped, "rows": len(raw.get("rows") or []),
              "at": clock.now_iso()}
    rows = list_sources()
    for r in rows:
        if r["id"] == cfg["id"]:
            r["lastSync"] = {"at": result["at"], "stats": stats,
                             "skipped": skipped, "error": ""}
    _save_all(rows)
    return result


def sync_all() -> dict:
    """给「同步全部」用：一个源失败不影响别的，失败原因一条条带回去。"""
    out = []
    for cfg in list_sources():
        if not cfg["enabled"]:
            continue
        try:
            out.append(sync(cfg["id"]))
        except SourceError as exc:
            rows = list_sources()
            for r in rows:
                if r["id"] == cfg["id"]:
                    r["lastSync"] = {"at": clock.now_iso(), "stats": {}, "error": exc.message}
            _save_all(rows)
            out.append({"ok": False, "source": cfg["id"], "label": cfg["label"],
                        "error": exc.code, "message": exc.message})
    return {"ok": True, "results": out}
