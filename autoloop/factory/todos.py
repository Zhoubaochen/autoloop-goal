"""个人待办：会话日历里自己记的事，跟工单、目标、自动化规则分开存。

存在数据目录的 `todos.json` 里（跟 rules.json 平级），一条一个 dict：
`{id, title, date, time, time_end, repeat, until, note, done, created_at, done_at}`。

`time` 是开始时间，`time_end` 是结束时间（都可空）：只有 `time` 就是「这个点开始办」，
两个都有就是一段「09:30–11:00」的占用，日历上按区间显示。

`date` 是起点（第一次落在哪天），`repeat` 是重复粒度：
`none|daily|weekly|biweekly|monthly|yearly`；`until` 是重复到哪天为止，
留空表示不设终止（日历只看当前区间，所以不需要真的生成无限多条）。

日期只认本地日期 `YYYY-MM-DD`，时间可空（空就是「这天要做，不定点」）。
不引入数据库是故意的：待办是随手记的东西，坏了也好手工改回来。
"""

from __future__ import annotations

import calendar as _calendar
import json
import os
import re
import tempfile
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from autoloop import clock
from autoloop.config import home_dir

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^\d{2}:\d{2}$")
TITLE_MAX = 200
NOTE_MAX = 2000

# 重复粒度：界面上的选择项就是这套，存的就是这些英文词
REPEATS = ("none", "daily", "weekly", "biweekly", "monthly", "yearly")
REPEAT_LABEL = {
    "none": "仅一次",
    "daily": "每天",
    "weekly": "每周",
    "biweekly": "每两周",
    "monthly": "每月",
    "yearly": "每年",
}
MAX_OCCURRENCES = 400   # 一条待办在一个区间里最多展开这么多天，防手滑写坏数据把页面拖死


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
                    # 存量数据没有 time_end：空就是「只有开始、没有结束」
                    "time_end": str(r.get("time_end") or "").strip(),
                    "repeat": _repeat_or_none(r.get("repeat")),
                    "until": str(r.get("until") or "").strip(),
                    # 单次完成：重复待办里已经勾掉的那几天，系列本身还活着
                    "skip": _skip_or_empty(r.get("skip")),
                    "note": str(r.get("note") or ""),
                    "done": bool(r.get("done")),
                    # 外部待办源同步来的行：记着是哪条源、源里的哪一行，同步时才对得上号
                    "source": str(r.get("source") or "").strip(),
                    "ext_id": str(r.get("ext_id") or "").strip(),
                    "synced_at": str(r.get("synced_at") or ""),
                    "created_at": str(r.get("created_at") or ""),
                    "done_at": str(r.get("done_at") or "")})
    return out


def _skip_or_empty(value) -> list[str]:
    """存量数据没有 skip 字段；坏值一律当空，别让日历整页挂掉。"""
    if not isinstance(value, list):
        return []
    return sorted({str(x).strip() for x in value if DATE_RE.match(str(x).strip())})


def _clean_skip(value) -> list[str]:
    """单次完成的那天清单：只认 YYYY-MM-DD，去重排序，坏值报错。"""
    if value is None or value == "":
        return []
    if not isinstance(value, list):
        raise TodoError("bad_skip", "skip 要是一个日期数组，比如 [\"2026-12-29\"]")
    out = []
    for item in value:
        out.append(_clean_date(item, "skip"))
    return sorted(set(out))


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


def _clean_time_end(value, start: str = "") -> str:
    """结束时间可空；填了必须晚于开始时间，否则这条在日历上是一段反向的区间。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if not TIME_RE.match(text):
        raise TodoError("bad_time_end", f"结束时间要写成 11:00 这种格式，收到：{text}")
    try:
        datetime.strptime(text, "%H:%M")
    except ValueError as exc:
        raise TodoError("bad_time_end", f"结束时间不是有效的点分：{text}") from exc
    if not start:
        raise TodoError("bad_time_end", "填了结束时间就得有开始时间，先把开始时间补上")
    if text <= start:
        raise TodoError("bad_time_end", f"结束时间要晚于开始时间（{start}），收到：{text}")
    return text


def _clean_title(value) -> str:
    title = str(value or "").strip()
    if not title:
        raise TodoError("title_empty", "待办得有个标题")
    if len(title) > TITLE_MAX:
        raise TodoError("title_too_long", f"标题最多 {TITLE_MAX} 个字")
    return title


def _repeat_or_none(value) -> str:
    text = str(value or "").strip().lower()
    return text if text in REPEATS else "none"


def _clean_repeat(value) -> str:
    text = str(value or "").strip().lower() or "none"
    if text not in REPEATS:
        raise TodoError("bad_repeat",
                        f"重复方式只支持 {'、'.join(REPEATS)}，收到：{text}")
    return text


def _clean_until(value, start: str) -> str:
    """结束日期可空；填了必须不早于起点，否则这条待办永远看不见。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if not DATE_RE.match(text):
        raise TodoError("bad_until", f"结束日期要写成 2026-12-31 这种格式，收到：{text}")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise TodoError("bad_until", f"结束日期不是有效日期：{text}") from exc
    if start and text < start:
        raise TodoError("bad_until", f"结束日期不能早于开始日期（{start}）")
    return text


def _raw_days(row: dict, lo: date, hi: date) -> list[date]:
    """这条待办在 [lo, hi] 里按规则要落在哪些天（还没扣掉单次完成的）。"""
    try:
        first = datetime.strptime(row["date"], "%Y-%m-%d").date()
    except Exception:  # noqa: BLE001 - 存量数据坏了就当一次性，别抛
        return []
    until = None
    raw_until = str(row.get("until") or "").strip()
    if raw_until:
        try:
            until = datetime.strptime(raw_until, "%Y-%m-%d").date()
        except ValueError:
            until = None
    end = min(hi, until) if until else hi
    if end < lo or first > end:
        return []
    repeat = _repeat_or_none(row.get("repeat"))

    if repeat == "none":
        return [first] if lo <= first <= end else []

    out: list[date] = []

    step = {"daily": 1, "weekly": 7, "biweekly": 14}.get(repeat)
    if step:
        # 从起点按步长跳，先直接跳到区间附近，别一天天爬
        offset = max(0, (lo - first).days)
        k = (offset + step - 1) // step
        cur = first + timedelta(days=k * step)
        while cur <= end and len(out) < MAX_OCCURRENCES:
            out.append(cur)
            cur += timedelta(days=step)
        return out

    if repeat == "monthly":
        y, m = first.year, first.month
        while len(out) < MAX_OCCURRENCES:
            last = _calendar.monthrange(y, m)[1]
            if first.day <= last:                 # 31 号遇上小月就跳过这个月
                try:
                    cur = date(y, m, first.day)
                except ValueError:
                    cur = None
                if cur and lo <= cur <= end:
                    out.append(cur)
            if date(y, m, 1) > end:
                break
            m += 1
            if m > 12:
                m, y = 1, y + 1
        return out

    if repeat == "yearly":
        y = first.year
        while len(out) < MAX_OCCURRENCES:
            try:
                cur = date(y, first.month, first.day)   # 2/29 遇上平年就跳过
            except ValueError:
                cur = None
            if cur and lo <= cur <= end:
                out.append(cur)
            if date(y, 1, 1) > end:
                break
            y += 1
        return out

    return out


def _series_days(row: dict, lo: date, hi: date) -> list[date]:
    """规则落点再扣掉「单次完成」的那几天。

    重复待办勾一次只该消失这一次，系列得接着往下走；被勾掉的日子记在 skip 里，
    展开时跳过。整条停掉才用 done（那是另一回事）。
    """
    skip = set(_skip_or_empty(row.get("skip")))
    days = _raw_days(row, lo, hi)
    if not skip:
        return days
    return [d for d in days if d.isoformat() not in skip]


def next_occurrences(row: dict, start: str = "", count: int = 2) -> list[str]:
    """从 start（默认今天）往后数几次落点。

    「勾掉这一次」要落在哪一天就靠它：今天在系列里就勾今天，否则勾下一次；
    返回的第二个值拿来说「下一次是 X」。
    """
    base = str(start or "").strip() or date.today().isoformat()
    try:
        lo = datetime.strptime(base, "%Y-%m-%d").date()
    except ValueError:
        lo = date.today()
    days = _series_days(row, lo, lo + timedelta(days=800))
    return [d.isoformat() for d in days[:count]]


def expand(start: str = "", end: str = "") -> list[dict]:
    """区间展开：重复待办会按每条命中返回一份（id 不变、date 换成命中那天）。

    已经被勾掉的这一次照样列出来（带 skipped=True），日历上留一条划线灰字——
    「做过的那次」得看得见，不能勾完就从世界上消失。
    """
    lo_text = str(start or "").strip()
    hi_text = str(end or "").strip()
    if not lo_text or not hi_text:
        return [{**r, "on": r["date"], "skipped": False} for r in list_todos()]
    lo = datetime.strptime(lo_text, "%Y-%m-%d").date()
    hi = datetime.strptime(hi_text, "%Y-%m-%d").date()
    out = []
    for row in _load():
        skip = set(_skip_or_empty(row.get("skip")))
        for day in _raw_days(row, lo, hi):
            key = day.isoformat()
            out.append({**row, "on": key, "skipped": key in skip})
    return out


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
    start = _clean_date(payload.get("date") or date.today().isoformat())
    rows = _load()
    # 撤销删除时把原 id 带回来：会话里 @待办:<id> 的引用才不会断
    keep_id = str(payload.get("id") or "").strip()
    if not (re.match(r"^td_[0-9a-zA-Z]{4,32}$", keep_id) and
            not any(r["id"] == keep_id for r in rows)):
        keep_id = "td_" + uuid.uuid4().hex[:10]
    tm = _clean_time(payload.get("time"))
    row = {"id": keep_id,
           "title": _clean_title(payload.get("title")),
           "date": start,
           "time": tm,
           "time_end": _clean_time_end(payload.get("time_end"), tm),
           "repeat": _clean_repeat(payload.get("repeat")),
           "until": _clean_until(payload.get("until"), start),
           "skip": _clean_skip(payload.get("skip")),
           "note": str(payload.get("note") or "")[:NOTE_MAX],
           "done": bool(payload.get("done")),
           "source": str(payload.get("source") or "").strip(),
           "ext_id": str(payload.get("ext_id") or "").strip(),
           "synced_at": str(payload.get("synced_at") or ""),
           "created_at": clock.now_iso(),
           "done_at": clock.now_iso() if payload.get("done") else ""}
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
        if "time" in payload or "time_end" in payload:
            # 起止是一段区间，得一起判：只改开始时间时，原有的结束时间不能落到它前面
            new_time = (_clean_time(payload.get("time")) if "time" in payload
                        else str(row.get("time") or ""))
            new_end = (_clean_time_end(payload.get("time_end"), new_time) if "time_end" in payload
                       else _clean_time_end(row.get("time_end"), new_time))
            row["time"] = new_time
            row["time_end"] = new_end
        if "repeat" in payload:
            row["repeat"] = _clean_repeat(payload.get("repeat"))
        if "until" in payload:
            row["until"] = _clean_until(payload.get("until"), row.get("date") or "")
        elif row.get("until"):
            # 改了起点而结束日没跟着来：结束日若落到新起点之前就报错，别留一条永远看不见的待办
            row["until"] = _clean_until(row["until"], row.get("date") or "")
        if "skip" in payload:
            # 单次完成：整组替换（前端手里握着旧表，撤掉某天就把它从数组里去掉）
            row["skip"] = _clean_skip(payload.get("skip"))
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


def upsert_external(source: str, items: list[dict]) -> dict:
    """外部待办源同步：把「这个源」在本地的那批待办整组对齐。

    items 每条要有 ext_id / title / date，可选 time / note / done。三条规则：
    源里有本地没有 → 新增；两边都有 → 标题/日期/时间/备注/完成跟着源走（本地 id 不动，
    会话里 @待办:<id> 的引用才不断）；本地有源里没了 → 删掉，源是唯一真相。
    """
    src = str(source or "").strip()
    if not src:
        raise TodoError("bad_source", "同步得带上是哪个待办源")
    rows = _load()
    mine = {r["ext_id"]: r for r in rows if r.get("source") == src and r.get("ext_id")}
    now = clock.now_iso()
    seen: set[str] = set()
    stats = {"added": 0, "updated": 0, "unchanged": 0, "removed": 0}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        ext = str(item.get("ext_id") or "").strip()
        if not ext or ext in seen:
            continue
        seen.add(ext)
        title = _clean_title(item.get("title"))
        day = _clean_date(item.get("date"))
        tm = _clean_time(item.get("time"))
        # 外部表里带「结束时间」列才填；带了但不合法就整条不同步，别偷偷丢掉这半段
        tm_end = _clean_time_end(item.get("time_end") if item.get("time_end") else "", tm)
        note = str(item.get("note") or "")[:NOTE_MAX]
        done = bool(item.get("done"))
        row = mine.get(ext)
        if row is None:
            rows.append({"id": "td_" + uuid.uuid4().hex[:10], "title": title, "date": day,
                         "time": tm, "time_end": tm_end, "repeat": "none", "until": "", "skip": [],
                         "note": note, "done": done, "source": src, "ext_id": ext,
                         "synced_at": now, "created_at": now,
                         "done_at": now if done else ""})
            stats["added"] += 1
            continue
        changed = False
        if row["title"] != title:
            row["title"] = title
            changed = True
        if row["date"] != day:
            row["date"] = day
            changed = True
        if row.get("time", "") != tm:
            row["time"] = tm
            changed = True
        if str(row.get("time_end") or "") != tm_end:
            row["time_end"] = tm_end
            changed = True
        if row.get("note", "") != note:
            row["note"] = note
            changed = True
        if row["done"] != done:
            row["done"] = done
            row["done_at"] = now if done else ""
            changed = True
        row["synced_at"] = now
        stats["updated" if changed else "unchanged"] += 1
    keep = []
    for r in rows:
        if r.get("source") == src and r.get("ext_id") and r["ext_id"] not in seen:
            stats["removed"] += 1
            continue
        keep.append(r)
    _save(keep)
    return stats


def delete_todo(tid: str) -> bool:
    key = str(tid or "").strip()
    rows = _load()
    keep = [r for r in rows if r["id"] != key]
    if len(keep) == len(rows):
        raise TodoError("todo_missing", f"没有这条待办：{key}", status=404)
    _save(keep)
    return True
