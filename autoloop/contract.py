"""交付物与 KR 契约：路径、校验、hash、冻结规则。

本模块只做纯函数和确定性校验，不依赖 GoalManager / Kernel，便于单测。
v2 契约只在目标显式开启 ``contract_mode`` 时生效；旧目标继续走原有
KR 流程，迁移到新契约必须由人确认。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

ARTIFACT_ERRORS = ("ARTIFACT_MISSING", "ARTIFACT_EMPTY", "ARTIFACT_SYMLINK",
                   "ARTIFACT_DIRECTORY", "ARTIFACT_CHANGED")
MAX_REVIEW_ROUNDS = 5
MAX_CONTRACT_CHANGES = 3


def normalize_path(value) -> str:
    """交付文件路径：统一 /、去 ./、折叠 //；不解析绝对路径。"""
    text = str(value or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def path_error(value, workspace: str = "") -> tuple[str, str]:
    """返回 (错误码, 说明)；合法返回 ("", "")。"""
    raw = str(value or "").strip()
    path = normalize_path(raw)
    if not path:
        return "DELIV_EMPTY", "交付文件路径不能为空"
    lowered = path.lower()
    if "://" in lowered or lowered.startswith(("http:", "https:")):
        return "DELIV_URL", f"交付文件不能是 URL：{raw}"
    if path.startswith("/") or (len(path) > 1 and path[1] == ":") \
            or path.startswith("\\\\") or path.startswith("//"):
        return "DELIV_ABSOLUTE", f"交付文件必须是相对路径：{raw}"
    if path.endswith("/"):
        return "DELIV_DIRECTORY", f"交付文件不能以 / 结尾：{raw}"
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return "DELIV_TRAVERSAL", f"交付文件不能包含 ..：{raw}"
    if not workspace:
        return "", ""
    try:
        base = Path(workspace).resolve()
    except OSError:
        return "", ""
    target = base / path
    try:
        resolved = target.resolve()
    except OSError:
        return "", ""
    try:
        resolved.relative_to(base)
    except ValueError:
        return "DELIV_TRAVERSAL", f"交付文件逃出执行目录：{raw}"
    if target.is_symlink() or resolved.is_symlink():
        return "DELIV_SYMLINK", f"交付文件不能是符号链接：{raw}"
    if target.exists() and target.is_dir():
        return "DELIV_DIRECTORY", f"交付文件是目录：{raw}"
    return "", ""


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_hash(path: Path) -> str:
    """存在、普通文件、非符号链接、非空才返回 hash，否则返回 ""。"""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
            return ""
        return file_hash(path)
    except OSError:
        return ""


def artifact_error(path: Path) -> tuple[str, str]:
    """结构检查；返回 (错误码, 说明)，合法返回 ("", "")。"""
    try:
        if path.is_symlink():
            return "ARTIFACT_SYMLINK", f"是符号链接：{path}"
        if not path.exists():
            return "ARTIFACT_MISSING", f"文件不存在：{path}"
        if path.is_dir():
            return "ARTIFACT_DIRECTORY", f"是目录：{path}"
        if not path.is_file():
            return "ARTIFACT_MISSING", f"不是普通文件：{path}"
        if path.stat().st_size <= 0:
            return "ARTIFACT_EMPTY", f"文件为空：{path}"
    except OSError as e:
        return "ARTIFACT_MISSING", f"无法读取：{path}（{e}）"
    return "", ""


def conflict_pairs(goal, tasks) -> list[dict]:
    """确定性冲突候选：guard 被写、多个 KR 共管同一文件、任务共写。

    hard 会在确认时阻塞，除非人工逐条覆盖；warn 只提示。
    """
    pairs = []
    deliver = {normalize_path(x) for x in (goal.deliverable_requirements or [])}
    for kr in goal.krs:
        if not kr.process:
            for cover in kr.covers or []:
                deliver.add(normalize_path(cover))
    outputs = {}
    for task in tasks:
        for out in task.outputs or []:
            norm = normalize_path(out)
            deliver.add(norm)
            outputs.setdefault(norm, []).append(task)
    for kr in goal.krs:
        if kr.process:
            for guard in kr.guards or []:
                norm = normalize_path(guard)
                if norm in deliver:
                    pairs.append({
                        "id": stable_hash(["guard-written", kr.id, norm])[:12],
                        "severity": "hard", "kind": "guard_written",
                        "kr_id": kr.id, "path": norm,
                        "message": f"过程 KR「{kr.title}」的 guard 同时是本轮要写的交付文件",
                    })
        else:
            for cover in kr.covers or []:
                norm = normalize_path(cover)
                writers = outputs.get(norm) or []
                finals = [t for t in writers if norm in (t.final_outputs or [])]
                if writers and not finals:
                    pairs.append({
                        "id": stable_hash(["no-final", kr.id, norm])[:12],
                        "severity": "hard", "kind": "no_final_writer",
                        "kr_id": kr.id, "path": norm,
                        "message": f"{norm} 有任务写出，但没有唯一最终写入者",
                    })
    covers = {}
    for kr in goal.krs:
        if kr.process:
            continue
        for cover in kr.covers or []:
            covers.setdefault(normalize_path(cover), []).append(kr)
    for path, krs in covers.items():
        if len(krs) > 1:
            pairs.append({
                "id": stable_hash(["shared-kr", path])[:12],
                "severity": "warn", "kind": "shared_deliverable",
                "kr_id": "", "path": path,
                "message": f"{path} 被 {len(krs)} 条文件型 KR 共管，需逐条 KR 判定",
            })
    for path, writers in outputs.items():
        if len(writers) > 1:
            pairs.append({
                "id": stable_hash(["shared-writers", path])[:12],
                "severity": "warn", "kind": "shared_writers",
                "kr_id": "", "path": path,
                "message": f"{path} 有 {len(writers)} 个任务写出，最终写入者必须排在最后",
            })
    return pairs


def effective_hard(pairs: list[dict]) -> list[dict]:
    return [p for p in (pairs or [])
            if str(p.get("severity") or "") == "hard"
            and not (p.get("override") or {}).get("note")]


def merge_conflicts(base: list[dict], extra: list[dict]) -> list[dict]:
    seen, out = set(), []
    for pair in list(base or []) + list(extra or []):
        if not isinstance(pair, dict):
            continue
        pid = str(pair.get("id") or stable_hash([
            pair.get("kind"), pair.get("kr_id"), pair.get("path"),
            pair.get("message")])[:12])
        if pid in seen:
            continue
        seen.add(pid)
        out.append({
            "id": pid,
            "severity": "hard" if pair.get("severity") == "hard" else "warn",
            "kind": str(pair.get("kind") or "agent_candidate"),
            "kr_id": str(pair.get("kr_id") or ""),
            "path": normalize_path(pair.get("path")),
            "message": str(pair.get("message") or pair.get("reason") or "")[:500],
            "override": pair.get("override") or {},
        })
    return out


def contract_payload(goal) -> dict:
    return {
        "verification_only": bool(goal.verification_only),
        "deliverables": list(goal.deliverable_requirements or []),
        "krs": [{
            "id": kr.id, "title": kr.title, "target": kr.target,
            "process": bool(kr.process), "covers": list(kr.covers or []),
            "guards": list(kr.guards or []),
            "script_check": bool(kr.script_check),
            "agent_review": bool(kr.agent_review),
            "verify_command": kr.verify_command,
        } for kr in goal.krs],
    }


def stable_hash(payload) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def contract_hash(goal, plan: str = "") -> str:
    payload = {"contract": contract_payload(goal), "plan": plan}
    return stable_hash(payload)


def plan_payload(tasks, checkpoints=None):
    items = [{
        "seq": t.seq,
        "task_key": t.task_key or f"t{t.seq}",
        "title": t.title,
        "instruction": t.instruction,
        "acceptance": t.acceptance,
        "outputs": list(t.outputs or []),
        "final_outputs": list(t.final_outputs or []),
        "deps": list(t.deps or []),
    } for t in sorted(tasks, key=lambda x: x.seq)]
    cps = list(checkpoints or [])
    if not cps:
        return items
    return {
        "tasks": items,
        "checkpoints": [{
            "key": c.key, "title": c.title, "instruction": c.instruction,
            "anchor_type": c.anchor_type,
            "anchor_task_key": c.anchor_task_key,
            "after_sec": c.after_sec, "window_sec": c.window_sec,
            "kind": c.kind, "required": c.required,
            "artifact": c.artifact,
        } for c in sorted(cps, key=lambda x: x.key)],
    }


def plan_hash(tasks, checkpoints=None) -> str:
    return stable_hash(plan_payload(tasks, checkpoints))


def _issue(code: str, field: str, message: str) -> dict:
    return {"code": code, "field": field, "message": message}


def _reachable(tasks, start: int, target: int) -> bool:
    by_seq = {t.seq: t for t in tasks}
    stack, seen = [start], set()
    while stack:
        seq = stack.pop()
        if seq in seen:
            continue
        seen.add(seq)
        if seq == target:
            return True
        task = by_seq.get(seq)
        if task is None:
            continue
        stack.extend(task.deps or [])
    return False


_ACTIONS = {
    "DELIV_EMPTY": "把交付文件路径填成执行目录下的相对文件路径，例如 reports/week.md。",
    "DELIV_URL": "交付文件不能写 URL；改成执行目录下的相对文件路径。",
    "DELIV_ABSOLUTE": "把绝对路径改成执行目录下的相对路径，例如 reports/week.md。",
    "DELIV_DIRECTORY": "交付物要写具体文件名，不能以 / 结尾，也不能只写目录。",
    "DELIV_TRAVERSAL": "去掉路径里的 ..，交付文件必须落在执行目录内。",
    "DELIV_SYMLINK": "把符号链接换成执行目录里的普通文件，或改成真实文件路径。",
    "DELIV_DUPLICATE": "同一条交付文件只保留一次，删掉重复项。",
    "KR_UNBOUND": "给这条产出文件型 KR 绑定交付文件：在 KR 的 covers 里填至少一个路径；如果它其实是过程指标，就把 KR 改成过程指标。",
    "KR_PROCESS_CONFLICT": "过程指标不能绑定 covers、产出文件型 KR 不能配 guards；按 KR 类型清掉另一类字段。",
    "KR_CHECK_MISSING": "给这条 KR 至少开一种检查：勾脚本检查并填 verify_command，或勾 Agent 复核。",
    "DELIV_UNCOVERED": "把这个交付文件绑定到一条产出文件型 KR，或从交付物清单里删掉。",
    "KR_GUARD_UNKNOWN": "guards 指向的文件必须存在且是普通文件；补上文件，或从 guards 里删掉。",
    "VERIFICATION_ONLY_CONFLICT": "仅核验目标不能有交付物或任务 outputs；删掉这些产出声明，只保留核验任务。",
    "GOAL_NO_FILE_KR": "至少加一条产出文件型 KR，并给它绑定交付文件。",
    "TASK_OUTPUT_UNKNOWN": "任务只能声明已确认的交付文件：把这个路径补进目标交付物清单，或从任务 outputs 里删掉。",
    "TASK_OUTPUT_MISSING": "给这个交付文件安排产出任务：在某个任务的 outputs 里填该路径，并把其中一个任务设为 final_outputs。",
    "TASK_FINAL_WRITER_MISSING": "给这个交付文件指定唯一最终写入任务：在任务 final_outputs 里填该路径，且该路径必须同时在该任务 outputs 里。",
    "TASK_FINAL_WRITER_ORDER": "调整任务顺序和 deps：最终写入任务必须排在所有写入者之后，并直接或间接依赖它们。",
    "CONTRACT_CONFLICT": "到目标详情的契约冲突区处理 hard 冲突：改计划消除冲突，或逐条填写覆盖理由。",
}


def action_for(code: str) -> str:
    return _ACTIONS.get(code, "按提示修正对应字段后重新拆解或重新确认。")


def format_issues(issues: list[dict]) -> str:
    """把校验问题转成可执行步骤：先说改哪里，再说原因。"""
    steps = []
    for i, issue in enumerate(issues[:8], start=1):
        code = str(issue.get("code") or "")
        field = str(issue.get("field") or "")
        message = str(issue.get("message") or "")
        steps.append(
            f"{i}. {action_for(code)}\n"
            f"   改哪里：{field or '目标定义 / 计划'}\n"
            f"   原因：{message or code}"
        )
    if len(issues) > 8:
        steps.append(f"……还有 {len(issues) - 8} 项，先改完上面这些再重新校验。")
    return "校验未通过，按下面步骤处理：\n" + "\n".join(steps)


def validate(goal, tasks, stage: str = "confirm", workspace: str = "") -> list[dict]:
    """契约 + 计划校验。stage=create 只检查 KR 字段，不要求绑定/任务。"""
    issues: list[dict] = []
    deliver = [normalize_path(x) for x in (goal.deliverable_requirements or [])
               if str(x).strip()]
    # 路径
    seen_paths = set()
    for i, raw in enumerate(goal.deliverable_requirements or []):
        code, why = path_error(raw, workspace)
        field = f"deliverable:{i}:path"
        if code:
            issues.append(_issue(code, field, why))
            continue
        norm = normalize_path(raw)
        key = norm.casefold() if os.name == "nt" else norm
        if key in seen_paths:
            issues.append(_issue("DELIV_DUPLICATE", field, f"交付文件重复：{norm}"))
        seen_paths.add(key)

    # KR
    file_krs = []
    process_krs = []
    for i, kr in enumerate(goal.krs, start=1):
        idx = i
        if getattr(kr, "process", False):
            process_krs.append(kr)
            if kr.covers:
                issues.append(_issue("KR_PROCESS_CONFLICT", f"kr:{kr.id}:covers",
                                     f"KR{idx} 是过程指标，不能绑定 covers"))
        else:
            file_krs.append(kr)
            if kr.guards:
                issues.append(_issue("KR_PROCESS_CONFLICT", f"kr:{kr.id}:guards",
                                     f"KR{idx} 是产出文件型，不能配置 guards"))
            if stage == "confirm" and not kr.covers:
                issues.append(_issue("KR_UNBOUND", f"kr:{kr.id}:covers",
                                     f"KR{idx} 是产出文件型，计划确认前必须绑定交付文件"))
        if not kr.script_check and not kr.agent_review:
            issues.append(_issue("KR_CHECK_MISSING", f"kr:{kr.id}:check",
                                 f"KR{idx} 既没有脚本检查也没有 Agent 复核"))
        if kr.script_check and not str(kr.verify_command or "").strip():
            issues.append(_issue("KR_CHECK_MISSING", f"kr:{kr.id}:verify_command",
                                 f"KR{idx} 勾了脚本检查但没有命令"))
        for j, cover in enumerate(kr.covers or []):
            norm = normalize_path(cover)
            if norm not in deliver:
                issues.append(_issue("DELIV_UNCOVERED", f"kr:{kr.id}:covers:{j}",
                                     f"KR{idx} 绑定了未确认的交付文件：{cover}"))
        for j, guard in enumerate(kr.guards or []):
            code, why = path_error(guard, workspace)
            if code:
                issues.append(_issue("KR_GUARD_UNKNOWN", f"kr:{kr.id}:guards:{j}", why))
                continue
            norm = normalize_path(guard)
            if workspace:
                target = Path(workspace) / norm
                if not target.is_file() or target.is_symlink():
                    issues.append(_issue(
                        "KR_GUARD_UNKNOWN", f"kr:{kr.id}:guards:{j}",
                        f"guards 文件在确认时不存在或不是普通文件：{norm}"))

    if goal.verification_only:
        if deliver:
            issues.append(_issue("VERIFICATION_ONLY_CONFLICT", "deliverables",
                                 "仅核验目标不能有交付文件"))
        if any(kr.covers for kr in goal.krs):
            issues.append(_issue("VERIFICATION_ONLY_CONFLICT", "krs",
                                 "仅核验目标不能绑定产出文件"))
    elif not file_krs:
        issues.append(_issue("GOAL_NO_FILE_KR", "krs",
                             "普通目标至少要有 1 条产出文件型 KR"))

    if stage == "create":
        return issues

    # 覆盖
    for path in deliver:
        if not any(path in (kr.covers or []) for kr in file_krs):
            issues.append(_issue("DELIV_UNCOVERED", f"deliverable:{path}",
                                 f"交付文件没有文件型 KR 覆盖：{path}"))

    # 任务
    task_outputs = {}
    final_writers = {}
    for task in tasks:
        for j, out in enumerate(task.outputs or []):
            norm = normalize_path(out)
            if norm not in deliver:
                issues.append(_issue("TASK_OUTPUT_UNKNOWN", f"task:{task.task_key or task.seq}:outputs:{j}",
                                     f"任务声明了未确认的交付文件：{out}"))
            task_outputs.setdefault(norm, []).append(task)
        for j, out in enumerate(task.final_outputs or []):
            norm = normalize_path(out)
            if norm not in (task.outputs or []):
                issues.append(_issue("TASK_OUTPUT_UNKNOWN",
                                     f"task:{task.task_key or task.seq}:final_outputs:{j}",
                                     f"最终写入文件不在任务 outputs 里：{out}"))
            if norm in final_writers:
                issues.append(_issue("TASK_FINAL_WRITER_MISSING",
                                     f"task:{task.task_key or task.seq}:final_outputs",
                                     f"交付文件有多个最终写入者：{out}"))
            final_writers[norm] = task
    for path in deliver:
        writers = task_outputs.get(path) or []
        if not writers:
            issues.append(_issue("TASK_OUTPUT_MISSING", f"deliverable:{path}",
                                 f"交付文件没有产出任务：{path}"))
            continue
        final = final_writers.get(path)
        if final is None:
            issues.append(_issue("TASK_FINAL_WRITER_MISSING", f"deliverable:{path}",
                                 f"交付文件没有最终写入者：{path}"))
            continue
        if final not in writers:
            issues.append(_issue("TASK_FINAL_WRITER_MISSING", f"deliverable:{path}",
                                 f"最终写入者没有声明产出：{path}"))
        for writer in writers:
            if writer is final:
                continue
            if final.seq <= writer.seq or not _reachable(tasks, final.seq, writer.seq):
                issues.append(_issue(
                    "TASK_FINAL_WRITER_ORDER",
                    f"task:{final.task_key or final.seq}:final_outputs",
                    f"{path} 的最终写入者（步骤 {final.seq}）必须排在写入者"
                    f"（步骤 {writer.seq}）之后并依赖它"))
                break
    if goal.verification_only:
        for task in tasks:
            if task.outputs or task.final_outputs:
                issues.append(_issue("VERIFICATION_ONLY_CONFLICT",
                                     f"task:{task.task_key or task.seq}:outputs",
                                     "仅核验目标的任务不能有 outputs"))
    # DAG
    by_seq = {t.seq: t for t in tasks}
    for task in tasks:
        for dep in task.deps or []:
            if dep not in by_seq:
                issues.append(_issue("TASK_FINAL_WRITER_ORDER",
                                     f"task:{task.task_key or task.seq}:deps",
                                     f"依赖步骤 {dep} 不存在"))
            elif dep >= task.seq:
                issues.append(_issue("TASK_FINAL_WRITER_ORDER",
                                     f"task:{task.task_key or task.seq}:deps",
                                     f"依赖步骤 {dep} 必须排在自己前面"))
    return issues


def snapshot(goal, workspace: str) -> dict:
    """当前交付文件的 hash 清单；缺文件/空文件/目录/链接记为空。"""
    out = {}
    for raw in goal.deliverable_requirements or []:
        norm = normalize_path(raw)
        if not norm:
            continue
        try:
            base = Path(workspace).resolve()
            out[norm] = read_hash(base / norm)
        except OSError:
            out[norm] = ""
    return out


def baseline(goal, workspace: str) -> dict:
    return {path: {"baseline_hash": h, "baseline_mode": "initial",
                   "last_round_hash": "", "last_round_file_ok": False,
                   "last_round_error": "", "last_verified_hash": ""}
            for path, h in snapshot(goal, workspace).items()}


def artifact_verdict(state: dict, current: str, first_round: bool) -> tuple[str, str]:
    """根据 ArtifactState 和当前 hash 判定是否通过；返回 (错误码, 说明)。"""
    if not current:
        return "ARTIFACT_MISSING", "文件不存在、为空、是目录或符号链接"
    base = str(state.get("baseline_hash") or "")
    mode = state.get("baseline_mode") or "initial"
    last = str(state.get("last_round_hash") or "")
    last_error = str(state.get("last_round_error") or "")
    if first_round or not last:
        if mode == "revision":
            return "", ""
        if not base:
            return "", ""
        if current == base:
            return "ARTIFACT_STALE", "文件内容与契约确认时一致，本轮没有新版本"
        return "", ""
    if last_error == "ARTIFACT_STALE" or last_error == "stale":
        if current == last:
            return "ARTIFACT_STALE", "上一轮判定内容未变化，本轮仍未变化"
        return "", ""
    if state.get("last_round_file_ok"):
        return "", ""
    return "", ""


def contracts_equal(a: str, b: str) -> bool:
    return bool(a) and bool(b) and a == b
