"""行动台账：按周记「这周准备动哪个数、动了什么、动完数变没变」。

栏位对齐《行动台账》样板表（每周一行）：
- 检查周（周一）：`week`，`YYYY-MM-DD`；
- 行动：`action`；
- 对应 KR：`kr`；
- 假设（做什么 → 哪个数动多少）：`hypothesis`；
- 负责人：`owner`；
- 本周证据（可验证的动作）：`evidence`；
- 指标变化：`metric`；
- 状态：`status`（`planned/doing/done/blocked` → 未开始/进行中/已完成/卡住）；
- 空置周数：`idle_weeks`，没有证据时从那一周数到本周，有证据即归零，只算不填；
- 下周阻塞（卡在谁那儿）：`blocker`。

两个写入方：
- 人：页面直接填，落在 `<goal>/ledger.json`；
- Agent：每轮在自己工作目录里 append 一行 JSON 到 `ledger.jsonl`（只追加，不改历史），
  这里读出来合并展示，标为「Agent 提交」，人不能改它，只能看。

旧字段（`at` / `did` / `result` / `next` / `actor`）仍然认：读到时自动映射到新栏位，历史数据不用迁。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

STATUS = ("planned", "doing", "done", "blocked")
STATUS_TEXT = {"planned": "未开始", "doing": "进行中", "done": "已完成", "blocked": "卡住"}
MAX_ACTION = 2000
MAX_ENTRIES = 500
AGENT_FILE = "ledger.jsonl"


def _today(now_iso: str) -> date:
    raw = (now_iso or "").replace("Z", "")[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return date.today()


def _monday(value: str, fallback: date) -> str:
    """把任意日期吸到那一周的周一；填不出日期就用本周一。"""
    text = (value or "").strip()[:10]
    try:
        day = date.fromisoformat(text)
    except ValueError:
        day = fallback
    return (day - timedelta(days=day.weekday())).isoformat()


def _idle(week: str, evidence: str, now_iso: str) -> int:
    """空置周数：那一周之后一直没交证据就算累积，交了证据就归零。"""
    if evidence:
        return 0
    try:
        w = date.fromisoformat(week)
    except ValueError:
        return 0
    weeks = (_today(now_iso) - w).days // 7
    return max(0, weeks)


def _clean(entry: dict, seq: int, now_iso: str, source: str) -> dict:
    # 新栏位优先，旧栏位兜底
    action = str(entry.get("action") or entry.get("did") or entry.get("text") or "").strip()[:MAX_ACTION]
    if not action:
        raise ValueError("「行动」不能为空")
    status = str(entry.get("status") or "planned").strip().lower()
    if status not in STATUS:
        status = "planned"
    evidence = str(entry.get("evidence") or entry.get("result") or "").strip()[:600]
    week = _monday(str(entry.get("week") or entry.get("at") or ""), _today(now_iso))
    return {
        "id": str(entry.get("id") or f"h{seq}"),
        "role": "agent" if source == "agent" else "human",
        "week": week,
        "action": action,
        "kr": str(entry.get("kr") or "").strip()[:16],
        "hypothesis": str(entry.get("hypothesis") or "").strip()[:300],
        "owner": _owner(entry, source),
        "evidence": evidence,
        "metric": str(entry.get("metric") or entry.get("delta") or "").strip()[:200],
        "status": status,
        "idle_weeks": _idle(week, evidence, now_iso),
        "blocker": str(entry.get("blocker") or entry.get("next") or "").strip()[:300],
        "at": str(entry.get("at") or "").strip()[:16],
    }


def _owner(entry: dict, source: str) -> str:
    """负责人：没指派就是空串（"待指派"只做展示，不存成数据）。"""
    raw = str(entry.get("owner") or entry.get("actor") or ("Agent" if source == "agent" else "")).strip()
    return ("" if raw == "待指派" else raw)[:40]


def _load_manual(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    entries = data.get("entries")
    if not isinstance(entries, list):
        entries = []
    return {"seq": int(data.get("seq") or 0), "entries": [e for e in entries if isinstance(e, dict)]}


def _save_manual(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _load_agent(cwd: str, now_iso: str) -> list[dict]:
    """Agent 只能追加，不能改，所以这里读到坏行就跳过并保留其余。"""
    if not cwd:
        return []
    path = Path(cwd) / AGENT_FILE
    if not path.is_file():
        return []
    out = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for index, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        raw.setdefault("id", f"a{index}")
        try:
            out.append(_clean(raw, index, now_iso, "agent"))
        except ValueError:
            continue
    return out


def collect(goal: dict, manual_path: Path, now_iso: str = "") -> dict:
    data = _load_manual(manual_path)
    rows = []
    for raw in data["entries"]:
        try:
            rows.append(_clean(raw, data["seq"], now_iso, "human"))
        except ValueError:
            continue
    rows += _load_agent(str(goal.get("cwd") or ""), now_iso)
    rows.sort(key=lambda e: (e["week"], e["id"]), reverse=True)
    weeks: dict[str, dict] = {}
    for r in rows:
        w = weeks.setdefault(r["week"], {"week": r["week"], "total": 0, "done": 0, "doing": 0, "blocked": 0, "planned": 0})
        w["total"] += 1
        w[r["status"]] += 1
    return {
        "entries": rows,
        "seq": data["seq"],
        "weeks": sorted(weeks.values(), key=lambda w: w["week"], reverse=True),
        "manual_path": str(manual_path),
        "agent_path": str(Path(str(goal.get("cwd") or "")) / AGENT_FILE),
        "agent_file_exists": Path(str(goal.get("cwd") or ""), AGENT_FILE).is_file() if goal.get("cwd") else False,
        "counts": {
            "total": len(rows),
            "human": sum(1 for r in rows if r["role"] == "human"),
            "agent": sum(1 for r in rows if r["role"] == "agent"),
            "planned": sum(1 for r in rows if r["status"] == "planned"),
            "doing": sum(1 for r in rows if r["status"] == "doing"),
            "done": sum(1 for r in rows if r["status"] == "done"),
            "blocked": sum(1 for r in rows if r["status"] == "blocked"),
            "idle": sum(1 for r in rows if r["idle_weeks"] > 0),
        },
    }


def add(goal: dict, manual_path: Path, body: dict, now_iso: str) -> dict:
    data = _load_manual(manual_path)
    if len(data["entries"]) >= MAX_ENTRIES:
        raise ValueError(f"台账最多 {MAX_ENTRIES} 条")
    data["seq"] = int(data["seq"]) + 1
    entry = _clean({**body, "id": f"h{data['seq']}"}, data["seq"], now_iso, "human")
    if not entry["at"]:
        entry["at"] = (now_iso or "").replace("Z", "")[:16]
    data["entries"].append(entry)
    _save_manual(manual_path, data)
    return entry


def patch(manual_path: Path, entry_id: str, body: dict, now_iso: str = "") -> dict:
    data = _load_manual(manual_path)
    for entry in data["entries"]:
        if entry.get("id") == entry_id:
            merged = dict(entry)
            for key in ("week", "action", "kr", "hypothesis", "owner", "evidence", "metric", "status", "blocker"):
                if key in body:
                    merged[key] = body[key]
            entry.clear()
            entry.update(_clean(merged, data["seq"], now_iso, "human"))
            _save_manual(manual_path, data)
            return entry
    raise KeyError("记录不存在或由 Agent 提交，不能改")


def remove(manual_path: Path, entry_id: str) -> None:
    data = _load_manual(manual_path)
    keep = [e for e in data["entries"] if e.get("id") != entry_id]
    if len(keep) == len(data["entries"]):
        raise KeyError("记录不存在或由 Agent 提交，不能删")
    data["entries"] = keep
    _save_manual(manual_path, data)
