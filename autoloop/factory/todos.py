"""个人待办：会话日历里自己记的事，跟工单、目标、自动化规则分开存。

存在数据目录的 `todos.json` 里（跟 rules.json 平级），一条一个 dict：
`{id, title, date, time, note, done, created_at, done_at}`。

日期只认本地日期 `YYYY-MM-DD`，时间可空（空就是「这天要做，不定点」）。
不引入数据库是故意的：待办是随手记的东西，坏了也好手工改回来。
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

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^\d{2}:\d{2}$")
TITLE_MAX = 200
NOTE_MAX = 2000


class TodoError(Exception):
    """待办操作失败：带机器码和一句人话，路由直接 translate 成响应。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def as_dict(self) -> dict:
        return {"ok": False, "error": self.code, "message": self.message}


def path() -> Path:
    return home_dir() / "todos.json"


def _atomic_write(target: Path, data: dict) -> None:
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


def _load() -> list[dict]:
    f = path()
    try:
        raw = json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 文件坏/不存在都当空的，不能把日历整页弄挂
        return []
    rows = raw.get("todos") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return []
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        tid = str(r.get("id") or "").strip()
        title = str(r.get("title") or "").strip()
        day = str(r.get("date") or "").strip()
        if not tid or not title or not DATE_RE.match(day):
            continue
        out.append({"id": tid,
                    "title": title,
                    "date": day,
                    "time": str(r.get("time") or "").strip(),
                    "note": str(r.get("note") or ""),
                    "done": bool(r.get("done")),
                    "created_at": str(r.get("created_at") or ""),
                    "done_at": str(r.get("done_at") or "")})
    return out


def _save(rows: list[dict]) -> None:
    _atomic_write(path(), {"todos": rows})


def _clean_date(value, field: str = "date") -> str:
    text = str(value or "").strip()
    if not DATE_RE.match(text):
        raise TodoError("bad_date", f"{field} 要写成 2026-12-22 这种格式，收到：{text or '空'}")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise TodoError("bad_date", f"{field} 不是有效日期：{text}") from exc
    return text


def _clean_time(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if not TIME_RE.match(text):
        raise TodoError("bad_time", f"时间要写成 09:30 这种格式，收到：{text}")
    try:
        datetime.strptime(text, "%H:%M")
    except ValueError as exc:
        raise TodoError("bad_time", f"时间不是有效的点分：{text}") from exc
    return text


def _clean_title(value) -> str:
    title = str(value or "").strip()
    if not title:
        raise TodoError("title_empty", "待办得有个标题")
    if len(title) > TITLE_MAX:
        raise TodoError("title_too_long", f"标题最多 {TITLE_MAX} 个字")
    return title


def _sort_key(row: dict):
    return (row.get("date") or "", row.get("time") or "", row.get("created_at") or "")


def list_todos(start: str = "", end: str = "") -> list[dict]:
    """按日期区间取待办（含端点）；不传区间就是全部。"""
    lo = str(start or "").strip()
    hi = str(end or "").strip()
    rows = [r for r in _load()
            if (not lo or r["date"] >= lo) and (not hi or r["date"] <= hi)]
    rows.sort(key=_sort_key)
    return rows


def get_todo(tid: str) -> dict | None:
    key = str(tid or "").strip()
    for r in _load():
        if r["id"] == key:
            return r
    return None


def add_todo(payload: dict) -> dict:
    payload = payload if isinstance(payload, dict) else {}
    row = {"id": "td_" + uuid.uuid4().hex[:10],
           "title": _clean_title(payload.get("title")),
           "date": _clean_date(payload.get("date") or date.today().isoformat()),
           "time": _clean_time(payload.get("time")),
           "note": str(payload.get("note") or "")[:NOTE_MAX],
           "done": False,
           "created_at": clock.now_iso(),
           "done_at": ""}
    rows = _load()
    rows.append(row)
    _save(rows)
    return row


def update_todo(tid: str, payload: dict) -> dict:
    key = str(tid or "").strip()
    payload = payload if isinstance(payload, dict) else {}
    rows = _load()
    for row in rows:
        if row["id"] != key:
            continue
        if "title" in payload:
            row["title"] = _clean_title(payload.get("title"))
        if "date" in payload:
            row["date"] = _clean_date(payload.get("date"))
        if "time" in payload:
            row["time"] = _clean_time(payload.get("time"))
        if "note" in payload:
            row["note"] = str(payload.get("note") or "")[:NOTE_MAX]
        if "done" in payload:
            want = bool(payload.get("done"))
            if want != row["done"]:
                row["done"] = want
                row["done_at"] = clock.now_iso() if want else ""
        _save(rows)
        return row
    raise TodoError("todo_missing", f"没有这条待办：{key}", status=404)


def delete_todo(tid: str) -> bool:
    key = str(tid or "").strip()
    rows = _load()
    keep = [r for r in rows if r["id"] != key]
    if len(keep) == len(rows):
        raise TodoError("todo_missing", f"没有这条待办：{key}", status=404)
    _save(keep)
    return True
