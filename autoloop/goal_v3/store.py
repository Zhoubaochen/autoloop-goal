"""v3 的文件存储：一个目标一个目录，快照和证据都落在 run 目录里。

不写 SQLite，也不读 v1/v2 的表；这样 v3 可以独立回滚，旧目标的历史不会被新语义解释。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from autoloop import clock

GOAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_CHECKS = 20
MAX_TITLE = 120
MAX_OUTCOME = 2000
VALID_TYPES = {"command", "metric", "file"}
VALID_STATUS = {
    "ready", "running", "executed", "verifying", "awaiting_user", "reviewing",
    "archived", "rejected", "met", "not_met", "failed",
}


class GoalStore:
    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)

    # ---------- 基础读写 ----------
    def goal_dir(self, goal_id: str) -> Path:
        if not GOAL_ID_RE.match(str(goal_id or "")):
            raise ValueError("目标 id 只能使用字母、数字、下划线、点和短横线，且不超过 64 位")
        return self.root / goal_id

    def goal_path(self, goal_id: str) -> Path:
        return self.goal_dir(goal_id) / "goal.json"

    def run_dir(self, goal_id: str, run_no: int) -> Path:
        return self.goal_dir(goal_id) / "runs" / str(int(run_no))

    def snapshot_path(self, goal_id: str, run_no: int | None = None) -> Path:
        if run_no is None:
            return self.goal_dir(goal_id) / "goal.snapshot.json"
        return self.run_dir(goal_id, run_no) / "goal.snapshot.json"

    def evidence_path(self, goal_id: str, run_no: int) -> Path:
        return self.run_dir(goal_id, run_no) / "evidence.json"

    def verify_path(self, goal_id: str, run_no: int) -> Path:
        return self.run_dir(goal_id, run_no) / "verify.py"

    @staticmethod
    def _atomic_write(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(data, ensure_ascii=False, indent=2) if not isinstance(data, str) else data
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass

    def save_goal(self, goal: dict) -> dict:
        self._atomic_write(self.goal_path(goal["id"]), goal)
        return goal

    def load(self, goal_id: str) -> dict | None:
        path = self.goal_path(goal_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    def list_goals(self) -> list[dict]:
        if not self.root.is_dir():
            return []
        out = []
        for p in sorted(self.root.iterdir(), key=lambda x: x.name):
            if not p.is_dir() or not GOAL_ID_RE.match(p.name):
                continue
            goal = self.load(p.name)
            if goal:
                out.append(goal)
        out.sort(key=lambda g: str(g.get("updated_at") or ""), reverse=True)
        return out

    # ---------- 运行记录 ----------
    def read_run(self, goal_id: str, run_no: int) -> dict | None:
        path = self.run_dir(goal_id, run_no) / "run.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    def save_run(self, goal_id: str, run_no: int, run: dict) -> dict:
        self._atomic_write(self.run_dir(goal_id, run_no) / "run.json", run)
        return run

    def clear_runs(self, goal_id: str) -> int:
        """删掉这个目标的全部轮次目录（run.json / evidence.json / verify.py / 快照）。

        改口径后旧轮次的判定绑的是旧契约，留着会和现在的定义对不上账，
        所以调整定义时整段清掉、run_no 归零，而不是复制一个新目标。
        返回被清掉的轮次数。
        """
        runs_dir = self.goal_dir(goal_id) / "runs"
        if not runs_dir.is_dir():
            return 0
        nums = [p for p in runs_dir.iterdir() if p.is_dir() and p.name.isdigit()]
        shutil.rmtree(runs_dir)
        return len(nums)

    def latest_run_no(self, goal_id: str) -> int:
        runs = self.goal_dir(goal_id) / "runs"
        if not runs.is_dir():
            return 0
        nums = [int(p.name) for p in runs.iterdir() if p.is_dir() and p.name.isdigit()]
        return max(nums) if nums else 0

    def list_runs(self, goal_id: str) -> list[dict]:
        """返回所有轮次的轻量摘要，供详情页展示多轮执行和打回历史。"""
        runs_dir = self.goal_dir(goal_id) / "runs"
        if not runs_dir.is_dir():
            return []
        out = []
        for p in sorted(runs_dir.iterdir(), key=lambda x: int(x.name) if x.name.isdigit() else -1):
            if not p.is_dir() or not p.name.isdigit():
                continue
            run = self.read_run(goal_id, int(p.name))
            if not run:
                continue
            verify = run.get("verify") or {}
            review = run.get("review") or {}
            feedback = run.get("feedback") or {}
            out.append({
                "run": int(p.name),
                "status": run.get("status") or "",
                "started_at": run.get("started_at") or "",
                "ended_at": run.get("ended_at") or "",
                "duration_sec": run.get("duration_sec") or 0,
                "agent_type": run.get("agent_type") or "",
                "session": run.get("session") or "",
                "turns": run.get("turns") or 0,
                "changes": len(run.get("changes") or []),
                "verify": {
                    "status": verify.get("status") or "",
                    "verdict": verify.get("verdict") or "",
                    "reason": verify.get("reason") or "",
                },
                "review": {
                    "status": review.get("status") or "not_run",
                    "verdict": review.get("verdict") or "",
                    "user_note": review.get("user_note") or "",
                    "decided_at": review.get("decided_at") or "",
                    "decided_with_report": bool(review.get("decided_with_report")),
                    "error": review.get("error") or "",
                },
                "feedback": {
                    "from_run": feedback.get("from_run") or 0,
                    "note": feedback.get("note") or "",
                },
                "error": run.get("error") or "",
            })
        return out

    # ---------- 定义 ----------
    @staticmethod
    def snapshot(goal: dict) -> str:
        frozen = {
            "id": goal["id"],
            "title": goal["title"],
            "outcome": goal["outcome"],
            "cwd": goal["cwd"],
            "checks": goal["checks"],
        }
        raw = json.dumps(frozen, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def contract_fingerprint(checks: Any) -> str:
        """契约指纹：只对验收检查本身做哈希。

        `snapshot` 混了 id/title/cwd，改个名字就变，没法拿来比契约；这个指纹不看
        标题和工作目录，同一条检查表在任何目标里指纹都相同，人可以把两次归档的
        契约放在一起核对。
        """
        try:
            body = GoalStore.normalise_checks(checks)
        except ValueError:
            body = checks if isinstance(checks, list) else []
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def normalise_checks(checks: Any) -> list[dict]:
        if not isinstance(checks, list) or not checks:
            raise ValueError("至少需要一条检查")
        if len(checks) > MAX_CHECKS:
            raise ValueError(f"最多 {MAX_CHECKS} 条检查")
        out = []
        seen = set()
        for index, item in enumerate(checks, 1):
            if not isinstance(item, dict):
                raise ValueError(f"第 {index} 条检查不是对象")
            cid = str(item.get("id") or f"C{index}").strip()
            if not re.match(r"^[A-Za-z][0-9]{1,3}$", cid):
                raise ValueError(f"检查编号不合法: {cid}")
            if cid in seen:
                raise ValueError(f"检查编号重复: {cid}")
            seen.add(cid)
            kind = str(item.get("type") or "command").strip().lower()
            if kind not in VALID_TYPES:
                raise ValueError(f"{cid}: 不支持的检查类型 {kind}")
            cmd = str(item.get("cmd") or "").strip()
            target = str(item.get("target") or "").strip()
            # metric 允许没有命令：这类指标的数据来自事项台账（check.source），
            # 由 okr.build 按周期聚合，不走命令验收。command / file 仍然必须给命令。
            if not cmd and kind != "metric":
                raise ValueError(f"{cid}: 检查命令不能为空")
            if not target:
                raise ValueError(f"{cid}: 通过条件不能为空")
            desc = str(item.get("description") or "").strip()
            if len(desc) > 3000:
                raise ValueError(f"{cid}: 规则含义不能超过 3000 字")
            deps = item.get("dependsOn") or []
            if not isinstance(deps, list):
                raise ValueError(f"{cid}: dependsOn 必须是数组")
            deps = [str(x).strip() for x in deps if str(x).strip()]
            unit = str(item.get("unit") or "").strip()[:12]
            guard = str(item.get("guardrail") or "").strip()[:300]
            out.append({"id": cid, "type": kind, "cmd": cmd,
                        "target": target, "description": desc, "dependsOn": deps,
                        "unit": unit, "guardrail": guard})
        known = {c["id"] for c in out}
        for c in out:
            missing = [d for d in c["dependsOn"] if d not in known]
            if missing:
                raise ValueError(f"{c['id']}: 依赖的检查不存在 {missing}")
            if c["id"] in c["dependsOn"]:
                raise ValueError(f"{c['id']}: 不能依赖自己")
        # 简单环检测
        graph = {c["id"]: c["dependsOn"] for c in out}

        def visit(node: str, path: set[str]) -> None:
            if node in path:
                raise ValueError(f"检查依赖成环: {node}")
            path.add(node)
            for dep in graph.get(node, []):
                visit(dep, path)
            path.remove(node)

        for cid in graph:
            visit(cid, set())
        return out

    def create_definition(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("请求体必须是对象")
        goal_id = str(data.get("id") or "").strip()
        self.goal_dir(goal_id)  # 校验 id
        if self.load(goal_id) is not None:
            raise ValueError("目标 id 已存在")
        title = str(data.get("title") or "").strip()
        outcome = str(data.get("outcome") or "").strip()
        cwd = str(data.get("cwd") or "").strip()
        if not title:
            raise ValueError("目标名称不能为空")
        if len(title) > MAX_TITLE:
            raise ValueError(f"目标名称不能超过 {MAX_TITLE} 字")
        if not outcome:
            raise ValueError("目标说明不能为空")
        if len(outcome) > MAX_OUTCOME:
            raise ValueError(f"目标说明不能超过 {MAX_OUTCOME} 字")
        if not cwd:
            raise ValueError("工作目录不能为空")
        cwd_path = Path(cwd).expanduser()
        if not cwd_path.is_absolute() or not cwd_path.is_dir():
            raise ValueError("工作目录必须是已存在的绝对路径")
        checks = self.normalise_checks(data.get("checks"))
        now = clock.now_iso()
        goal = {
            "id": goal_id,
            "title": title,
            "outcome": outcome,
            "cwd": str(cwd_path.resolve()),
            "checks": checks,
            "autoArchive": bool(data.get("autoArchive")),
            "created_at": now,
            "updated_at": now,
            "status": "ready",
            "snapshot": "",
            "contract": "",
            "run_no": 0,
        }
        goal["snapshot"] = self.snapshot(goal)
        goal["contract"] = self.contract_fingerprint(goal["checks"])
        self._atomic_write(self.snapshot_path(goal_id), {
            "id": goal["id"], "title": goal["title"], "outcome": goal["outcome"],
            "cwd": goal["cwd"], "checks": goal["checks"], "snapshot": goal["snapshot"],
            "contract": goal["contract"],
            "created_at": goal["created_at"],
        })
        return self.save_goal(goal)

    def payload(self, goal: dict) -> dict:
        # 老目标没有 contract 字段：只补在返回体里，不回写盘
        if not goal.get("contract"):
            goal["contract"] = self.contract_fingerprint(goal.get("checks"))
        run_no = self.latest_run_no(goal["id"])
        run = self.read_run(goal["id"], run_no) if run_no else None
        evidence = None
        if run_no:
            try:
                evidence = json.loads(self.evidence_path(goal["id"], run_no).read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                evidence = None
        return {
            "goal": goal,
            "run": run,
            "evidence": evidence,
        }
