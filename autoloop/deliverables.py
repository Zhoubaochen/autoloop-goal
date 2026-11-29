"""从 iCode 会话的 mutation 账本里取「本轮确认交付」和「未归因变动」。

原则：
- 只信会话自己的 ``chrys_mutations``，不拿 git status 把工作区所有变化都算成交付物；
- PROVEN 且能对上 tool_call 的文件才进「确认交付」；
- ASSUMED、历史任务无本轮范围、执行后又被改动的文件放「未归因变动」；
- FOREIGN 不列；contested 也不确认。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import platform
from pathlib import Path
from typing import Any

SESSION_ROOT_ENV = "CHRYS_SESSION_ROOT_DIR"
MAX_DIFF_BYTES = 220 * 1024
MAX_DIFF_LINES = 160
MAX_ZIP_FILE_BYTES = 20 * 1024 * 1024
PROVEN = "proven"
ASSUMED = "assumed"
FOREIGN = "foreign"
CONTESTED = "contested"

SOURCE_LABEL = {
    "write_file": "write_file",
    "edit_file": "edit_file",
    "shell": "shell",
    "implicit": "implicit",
}
OP_LABEL = {
    "create": "新建",
    "modify": "修改",
    "delete": "删除",
    "move": "移动",
}


def _job_field(job, name: str, default=None):
    """Job 对象和测试里的 dict 都能读；详情里传的是真实 Job。"""
    if isinstance(job, dict):
        return job.get(name, default)
    return getattr(job, name, default)


def _platform_chrys_home() -> Path:
    if platform.system().lower() == "windows":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "chrys"
    return Path.home() / ".chrys"


def sessions_root() -> Path:
    """iCode 的 sessions 目录；支持 CHRYS_SESSION_ROOT_DIR 覆盖。"""
    raw = (os.environ.get(SESSION_ROOT_ENV) or "").strip()
    root = Path(raw).expanduser() if raw else _platform_chrys_home()
    return root / "sessions"


def session_short_id(session_id: str) -> str:
    return str(session_id or "").replace("-", "")[:12]


def session_dir(session_id: str) -> Path:
    return sessions_root() / session_short_id(session_id)


def _load_session(session_id: str) -> dict | None:
    if not session_id:
        return None
    path = session_dir(session_id) / "session.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def session_turn_info(session_id: str) -> dict:
    """当前会话的 mutation 周期数和类型；给 worker 记录运行前/后范围用。"""
    data = _load_session(session_id)
    if data is None:
        return {"exists": False, "count": 0, "kind": ""}
    state = data.get("state") or {}
    log = state.get("chrys_mutations") or {}
    if not isinstance(log, dict):
        return {"exists": True, "count": 0, "kind": ""}
    periods = log.get("turns")
    kind = "chat"
    if not isinstance(periods, list):
        periods = log.get("runs")
        kind = "workflow" if isinstance(periods, list) else ""
    if not isinstance(periods, list):
        periods = []
    return {"exists": True, "count": len(periods), "kind": kind}


def session_turn_count(session_id: str) -> int:
    return int(session_turn_info(session_id).get("count") or 0)


def _hash_file(path: str) -> str | None:
    try:
        p = Path(path)
        if not p.is_file() or p.is_symlink():
            return None
        digest = hashlib.sha256()
        with p.open("rb") as fh:
            for block in iter(lambda: fh.read(64 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return None


def _read_blob(sdir: Path, content_hash: str | None) -> bytes | None:
    if not content_hash:
        return None
    path = sdir / "mutations" / content_hash
    try:
        return path.read_bytes()
    except OSError:
        return None


def _text(data: bytes | None) -> tuple[str, bool]:
    if data is None:
        return "", False
    try:
        return data.decode("utf-8"), False
    except UnicodeDecodeError:
        return "", True


def _display_path(path: str, cwd: str) -> str:
    raw = os.path.normpath(os.path.abspath(path))
    if cwd:
        try:
            rel = os.path.relpath(raw, os.path.abspath(cwd))
            if rel != ".." and not rel.startswith(".." + os.sep):
                return rel.replace(os.sep, "/")
        except ValueError:
            pass
    return raw.replace(os.sep, "/")


def _format_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def _unified_diff(before: str, after: str, name: str):
    lines = list(difflib.unified_diff(
        before.splitlines(), after.splitlines(),
        fromfile="a/" + name, tofile="b/" + name, n=3, lineterm=""))
    # 不显示 ---/+++ 文件头，保留 @@ 段头
    if len(lines) >= 2 and lines[0].startswith("---") and lines[1].startswith("+++"):
        lines = lines[2:]
    added = sum(1 for x in lines if x.startswith("+") and not x.startswith("+++"))
    removed = sum(1 for x in lines if x.startswith("-") and not x.startswith("---"))
    truncated = len(lines) > MAX_DIFF_LINES
    return lines[:MAX_DIFF_LINES], added, removed, truncated


def _diff_for(item: dict, sdir: Path) -> tuple[list[dict], int, int, bool, str]:
    path = item["path"]
    before_hash, after_hash = item.get("before_hash"), item.get("after_hash")
    before_skip, after_skip = item.get("before_skip"), item.get("after_skip")
    if before_skip or after_skip:
        return [], 0, 0, False, "内容快照被策略跳过，无法生成 diff"
    before_bytes = _read_blob(sdir, before_hash)
    after_bytes = _read_blob(sdir, after_hash)
    # 新建没有 before blob；删除没有 after blob，都是合法的空侧
    if before_bytes is None and item.get("operation") != "create":
        return [], 0, 0, False, "缺少执行前内容快照"
    if after_bytes is None and item.get("operation") != "delete":
        return [], 0, 0, False, "缺少执行后内容快照"
    before, bad1 = _text(before_bytes if before_bytes is not None else b"")
    after, bad2 = _text(after_bytes if after_bytes is not None else b"")
    if bad1 or bad2:
        return [], 0, 0, False, "二进制或非 UTF-8 文件，不展示文本 diff"
    if len(before_bytes or b"") > MAX_DIFF_BYTES or len(after_bytes or b"") > MAX_DIFF_BYTES:
        return [], 0, 0, False, "文件过大，只核对 hash，不展示 diff"
    lines, added, removed, truncated = _unified_diff(before, after, item["display_path"])
    out = []
    for line in lines:
        if line.startswith("+"):
            k = "add"
        elif line.startswith("-"):
            k = "del"
        else:
            k = "ctx"
        out.append({"t": line, "k": k})
    return out, added, removed, truncated, ""


def _best_provenance(values: list[str]) -> str:
    vals = [x for x in values if x]
    if not vals:
        return ASSUMED
    if FOREIGN in vals:
        return FOREIGN
    if ASSUMED in vals:
        return ASSUMED
    return PROVEN


def _aggregate_mutations(mutations: list[dict]) -> dict[str, dict]:
    """同一路径的多条 mutation 折成一条；before 取最早，after 取最后。"""
    by_path: dict[str, dict] = {}
    for m in mutations:
        if not isinstance(m, dict):
            continue
        path = str(m.get("path") or "")
        if not path:
            continue
        op = str(m.get("operation") or "modify").lower()
        source = str(m.get("source") or "implicit").lower()
        prov = str(m.get("provenance") or (
            PROVEN if source in ("write_file", "edit_file") else ASSUMED)).lower()
        contested = bool(m.get("contested"))
        old_path = str(m.get("old_path") or "") or None
        row = by_path.get(path)
        if row is None:
            by_path[path] = {
                "path": path, "old_path": old_path, "operation": op,
                "first_operation": op, "source": source, "sources": [source],
                "provenance": prov, "provenances": [prov], "contested": contested,
                "tool_call_id": str(m.get("tool_call_id") or ""),
                "tool_operation_id": str(m.get("tool_operation_id") or ""),
                "before_hash": m.get("before_hash"), "after_hash": m.get("after_hash"),
                "before_skip": m.get("before_skip"), "after_skip": m.get("after_skip"),
                "settled": (m.get("settled") is not False),
                "rows": 1,
            }
            continue
        row["operation"] = op
        row["source"] = source
        row["sources"].append(source)
        row["provenances"].append(prov)
        row["provenance"] = _best_provenance(row["provenances"])
        row["contested"] = row["contested"] or contested
        row["tool_call_id"] = str(m.get("tool_call_id") or row["tool_call_id"])
        row["tool_operation_id"] = str(m.get("tool_operation_id") or row["tool_operation_id"])
        row["after_hash"] = m.get("after_hash")
        row["after_skip"] = m.get("after_skip")
        row["settled"] = row["settled"] and (m.get("settled") is not False)
        row["rows"] += 1
    return by_path


def _evaluate(row: dict, *, cwd: str, sdir: Path, scope_known: bool,
              truncated: bool, job_id: str, round_no: int, data: dict) -> tuple[dict | None, str]:
    """返回 (item, 'confirmed'|'pending'|'excluded')。"""
    path = row["path"]
    op = row["operation"]
    if row["first_operation"] == "create" and op not in ("delete", "move"):
        op = "create"
    display = _display_path(path, cwd)
    before_hash = row.get("before_hash")
    after_hash = row.get("after_hash")
    before_skip, after_skip = row.get("before_skip"), row.get("after_skip")
    same = bool(before_hash and after_hash and before_hash == after_hash and not row.get("old_path"))
    if same:
        return None, ""
    prov = row.get("provenance") or ASSUMED
    item = {
        "path": path, "display_path": display,
        "operation": op, "operation_label": OP_LABEL.get(op, op),
        "source": row.get("source") or "implicit",
        "source_label": SOURCE_LABEL.get(row.get("source") or "implicit", row.get("source")),
        "provenance": prov.upper(), "contested": bool(row.get("contested")),
        "tool_call_id": row.get("tool_call_id") or "",
        "job_id": job_id, "round": round_no, "cwd": cwd,
        "before_hash": before_hash, "after_hash": after_hash,
        "before_skip": before_skip or "", "after_skip": after_skip or "",
        "ext": (Path(path).suffix[1:].upper() if Path(path).suffix else "TXT"),
        "raw_mutations": int(row.get("rows") or 1),
        "verified": False, "verify_note": "",
        "diff": [], "added": 0, "removed": 0, "diff_note": "",
        "truncated": truncated,
    }
    item["diff"], item["added"], item["removed"], item["diff_truncated"], item["diff_note"] = _diff_for(item, sdir)
    size_bytes = 0
    after_bytes = _read_blob(sdir, after_hash)
    before_bytes = _read_blob(sdir, before_hash)
    if after_bytes is not None:
        size_bytes = len(after_bytes)
    elif before_bytes is not None:
        size_bytes = len(before_bytes)
    item["bytes"] = size_bytes
    item["size_text"] = _format_size(size_bytes)
    item["diff_text"] = ("+" if item["added"] else "") + str(item["added"]) + "  −" + str(item["removed"])

    # 1) 历史任务没有本轮范围，全部只作线索
    if not scope_known:
        item["verify_note"] = "历史任务未记录本轮变更范围，无法确认归属"
        return item, "pending"
    # 2) FOREIGN 直接排除；contested 不确认
    if prov == FOREIGN:
        return None, "excluded"
    if row.get("contested") or prov == CONTESTED:
        item["verify_note"] = "与其他会话的写入重叠，磁盘结果可能不是本轮的"
        return item, "pending"
    if prov != PROVEN:
        item["verify_note"] = "窗口内推断变动，未被本轮工具写入命中"
        return item, "pending"
    if not row.get("tool_call_id"):
        item["verify_note"] = "本会话写过，但没有可对应的 tool_call id"
        return item, "pending"
    if row.get("settled") is False and row.get("source") in ("write_file", "edit_file"):
        item["verify_note"] = "工具写入未完成，执行后内容可能不是最终状态"
        return item, "pending"

    # 3) 最终 hash / 存在性核对
    exists = os.path.isfile(path) and not os.path.islink(path)
    if op == "delete":
        if exists:
            item["verify_note"] = "执行后被重新创建，当前状态已不是本轮的删除结果"
            return item, "pending"
        item["verified"] = True
        item["verify_note"] = "文件已删除，与执行结束时一致"
        return item, "confirmed"
    if not exists:
        item["verify_note"] = "执行结束后文件被删除或移动，当前状态对不上"
        return item, "pending"
    if not after_hash or after_skip:
        item["verify_note"] = "没有执行结束后的内容 hash，无法核对当前状态"
        return item, "pending"
    if _hash_file(path) != after_hash:
        item["verify_note"] = "任务结束后文件又被改动，当前内容不是本轮结束时的版本"
        return item, "pending"
    item["verified"] = True
    item["verify_note"] = "当前文件 hash 与执行结束时一致"
    return item, "confirmed"


def _analyze_job(job: dict, round_no: int) -> dict:
    data = _job_field(job, "data", {}) or {}
    cwd = str(_job_field(job, "cwd", "") or "")
    job_id = str(_job_field(job, "id", "") or "")
    sid = str(data.get("icode_session") or data.get("chat_session") or "").strip()
    if not sid:
        return {"available": False, "reason": "没有绑定 iCode 会话",
                "confirmed": [], "pending": [], "excluded": 0,
                "session": None, "scope_known": False, "truncated": False}
    sdir = session_dir(sid)
    sess = _load_session(sid)
    if sess is None:
        return {"available": False, "reason": "iCode 会话文件不存在",
                "confirmed": [], "pending": [], "excluded": 0,
                "session": {"session_id": sid, "short": session_short_id(sid)},
                "scope_known": False, "truncated": False}
    state = sess.get("state") or {}
    log = state.get("chrys_mutations") or {}
    if not isinstance(log, dict):
        return {"available": False, "reason": "会话没有 mutation 账本",
                "confirmed": [], "pending": [], "excluded": 0,
                "session": {"session_id": sid, "short": session_short_id(sid)},
                "scope_known": False, "truncated": False}
    periods = log.get("turns")
    kind = "chat"
    if not isinstance(periods, list):
        periods = log.get("runs")
        kind = "workflow" if isinstance(periods, list) else "chat"
    if not isinstance(periods, list):
        periods = []

    turns = data.get("icode_session_turns")
    scope_known = (bool(data.get("icode_session"))
                   and isinstance(turns, list) and len(turns) == 2
                   and all(isinstance(x, int) for x in turns))
    if scope_known:
        start, end = max(0, int(turns[0])), max(0, int(turns[1]))
        selected = periods[start:end] if end >= start else []
    else:
        selected = periods
    truncated = any(bool(p.get("detection_truncated")) for p in selected if isinstance(p, dict))
    mutations: list[dict] = []
    for p in selected:
        if isinstance(p, dict):
            for m in (p.get("mutations") or []):
                if isinstance(m, dict):
                    mutations.append(m)
    rows = _aggregate_mutations(mutations)
    confirmed, pending, excluded = [], [], 0
    for row in rows.values():
        item, kind2 = _evaluate(row, cwd=cwd, sdir=sdir, scope_known=scope_known,
                               truncated=truncated, job_id=job_id, round_no=round_no,
                               data=data)
        if item is None:
            if kind2 == "excluded":
                excluded += 1
            continue
        item["round"] = round_no
        item["job_id"] = job_id
        if kind2 == "confirmed":
            confirmed.append(item)
        else:
            pending.append(item)
    return {
        "available": True, "reason": "",
        "confirmed": confirmed, "pending": pending, "excluded": excluded,
        "session": {
            "session_id": sid, "short": session_short_id(sid), "kind": kind,
            "turns": len(periods), "scope": list(turns) if scope_known else [],
            "scope_known": scope_known,
        },
        "scope_known": scope_known,
        "truncated": truncated,
    }


def collect_chain_deliverables(chain_jobs: list[dict]) -> dict:
    """把一条执行链上每一轮的交付物合并；同一路径不跨轮合并，保留轮次。"""
    confirmed: list[dict] = []
    pending: list[dict] = []
    excluded = 0
    sessions: list[dict] = []
    reasons: list[str] = []
    analyzed = False
    scope_known = True
    truncated = False
    for idx, job in enumerate(chain_jobs or [], 1):
        res = _analyze_job(job or {}, idx)
        if not res.get("available"):
            reasons.append(str(res.get("reason") or "无会话"))
            scope_known = False
            continue
        analyzed = True
        if res.get("session"):
            sessions.append(res["session"])
        scope_known = scope_known and bool(res.get("scope_known"))
        truncated = truncated or bool(res.get("truncated"))
        excluded += int(res.get("excluded") or 0)
        confirmed.extend(res.get("confirmed") or [])
        pending.extend(res.get("pending") or [])
    for i, item in enumerate(confirmed + pending, 1):
        item["key"] = f"{item.get('job_id')}:{item.get('path')}:{i}"
    total_bytes = sum(int(x.get("bytes") or 0) for x in confirmed)
    return {
        "available": analyzed,
        "reason": "" if analyzed else (reasons[0] if reasons else "没有 iCode 会话"),
        "confirmed": confirmed,
        "pending": pending,
        "excluded": excluded,
        "sessions": sessions,
        "scope_known": scope_known,
        "truncated": truncated,
        "counts": {"confirmed": len(confirmed), "pending": len(pending),
                   "excluded": excluded, "bytes": total_bytes,
                   "bytes_text": _format_size(total_bytes)},
    }


def manifest_payload(deliverables: dict) -> dict:
    """给下载用的稳定结构；不含 reasoning / 工具调用正文。"""
    confirmed = []
    for x in deliverables.get("confirmed") or []:
        confirmed.append({k: x.get(k) for k in (
            "display_path", "operation", "operation_label", "source", "provenance",
            "tool_call_id", "job_id", "round", "before_hash", "after_hash",
            "bytes", "added", "removed", "verified", "verify_note")})
    pending = []
    for x in deliverables.get("pending") or []:
        pending.append({k: x.get(k) for k in (
            "display_path", "operation", "operation_label", "source", "provenance",
            "job_id", "round", "verify_note", "bytes")})
    return {
        "counts": deliverables.get("counts") or {},
        "scope_known": deliverables.get("scope_known"),
        "truncated": deliverables.get("truncated"),
        "confirmed": confirmed,
        "pending": pending,
        "excluded": int(deliverables.get("excluded") or 0),
    }


def zip_payload(deliverables: dict) -> tuple[bytes, list[str]]:
    """只打确认交付、且仍在工作目录内的文件；外部路径不进 zip。"""
    import io
    import zipfile

    buf = io.BytesIO()
    skipped: list[str] = []
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("deliverables.json", json.dumps(manifest_payload(deliverables),
                                                   ensure_ascii=False, indent=2))
        for item in deliverables.get("confirmed") or []:
            raw = str(item.get("path") or "")
            display = str(item.get("display_path") or "")
            cwd = str(item.get("cwd") or "")
            p = Path(raw)
            if not cwd:
                skipped.append(display + "（任务未记录工作目录）")
                continue
            try:
                rel = os.path.relpath(os.path.abspath(raw), os.path.abspath(cwd))
                if rel == ".." or rel.startswith(".." + os.sep):
                    skipped.append(display + "（不在任务工作目录）")
                    continue
            except ValueError:
                skipped.append(display + "（工作目录不在同一盘）")
                continue
            if p.is_symlink() or not p.is_file():
                skipped.append(display + "（不是普通文件）")
                continue
            try:
                if p.stat().st_size > MAX_ZIP_FILE_BYTES:
                    skipped.append(display + "（超过 20 MB）")
                    continue
                arc = display.replace("\\", "/").lstrip("/")
                # 防止 ../ 进入 zip 条目名
                parts = [x for x in arc.split("/") if x not in ("", ".", "..")]
                arc = "/".join(parts) or p.name
                zf.write(p, arcname=arc)
            except OSError as e:
                skipped.append(display + f"（读取失败：{e}）")
    buf.seek(0)
    return buf.getvalue(), skipped
