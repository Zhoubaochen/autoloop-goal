"""v3 最小闭环：保存定义 → 跑一次 iCode → 读 session 变更 → 独立 verify → verdict。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from autoloop import clock
from autoloop import venv as _venv
from autoloop.agent import run_agent
from autoloop.deliverables import session_dir, session_turn_info
from autoloop.log import error, info, warn

from . import ledger as ledger_mod
from . import okr
from . import cond
from . import scripts
from .autoarchive import can_auto_archive
from .store import GoalStore
from .verifier import generate_verify_script

MAX_OUTPUT = 12000
MAX_CHANGES = 40
MAX_PROCESS = 60
MAX_PROCESS_TEXT = 600
OP_LABEL = {"create": "新建", "modify": "修改", "delete": "删除", "move": "移动"}


class GoalV3Service:
    def __init__(self, root: Path | str, agent_cfg: dict | None = None,
                 agent_name: str = "", timeout: int = 3600,
                 auto_archive: bool = False,
                 auto_archive_dirs: list | None = None,
                 python_venv: str = "",
                 check_timeout: int = 300):
        self.store = GoalStore(root)
        self.agent_cfg = dict(agent_cfg or {})
        self.agent_name = agent_name
        self.timeout = max(10, int(timeout or 3600))
        self.review_timeout = min(900, self.timeout)
        self.auto_archive = bool(auto_archive)
        self.auto_archive_dirs = [str(d) for d in (auto_archive_dirs or [])]
        self.python_venv = str(python_venv or "").strip()
        self.check_timeout = max(5, int(check_timeout or 300))
        self._lock = threading.RLock()
        self._threads: dict[tuple[str, int], threading.Thread] = {}
        self._verify_lock = threading.Lock()
        self._check_jobs: dict[str, dict] = {}
        self._draft_jobs: dict[str, dict] = {}
        self._script_jobs: dict[str, dict] = {}
        try:
            self.reap_orphan_runs()
        except Exception:  # 自愈失败不该挡住服务起来
            pass

    def reap_orphan_runs(self) -> list[str]:
        """新进程里不可能还有上一进程的执行在跑：把留在「执行中」的目标落成失败。"""
        cleaned = []
        for goal in self.store.list_goals():
            status = str(goal.get("status") or "")
            if status not in {"running", "verifying", "reviewing"}:
                continue
            gid = str(goal.get("id") or "")
            run_no = int(goal.get("run_no") or 0)
            if run_no:
                run = self.store.read_run(gid, run_no)
                if run and str(run.get("status") or "") in {"running", "verifying"}:
                    run["status"] = "failed"
                    run["error"] = "服务重启，本轮执行已中断（不是这条命令本身失败）"
                    run["ended_at"] = clock.now_iso()
                    self.store.save_run(gid, run_no, run)
            goal["status"] = "failed"
            self.store.save_goal(goal)
            cleaned.append(gid)
        return cleaned


    # ---------- 检查点的运行环境 ----------
    def set_check_timeout(self, seconds) -> int:
        self.check_timeout = max(5, int(seconds or 300))
        return self.check_timeout

    def set_python_venv(self, path: str) -> None:
        """系统参数里改了虚拟环境，运行中的服务立即跟着换，不用重启。"""
        self.python_venv = str(path or "").strip()
        _venv.configure(self.python_venv)

    def check_env(self) -> dict:
        """检查点命令的运行环境：配了虚拟环境就把它的 bin 放进 PATH 最前面。"""
        return _venv.resolve(self.python_venv)

    # ---------- 查询 ----------
    def list(self) -> list[dict]:
        return [self._summary(g) for g in self.store.list_goals()]

    def get(self, goal_id: str) -> dict:
        goal = self.store.load(goal_id)
        if goal is None:
            raise KeyError("目标不存在")
        return self.store.payload(goal)

    def runs(self, goal_id: str) -> list[dict]:
        if self.store.load(goal_id) is None:
            raise KeyError("目标不存在")
        return self.store.list_runs(goal_id)

    OKR_FILES = {"one-pager.md", "okr-tracking.csv"}

    def okr(self, goal_id: str, save: bool = False) -> dict:
        goal = self.store.load(goal_id)
        if goal is None:
            raise KeyError("目标不存在")
        model = okr.build(self.store, goal, clock.now_iso())
        out_dir = self.store.goal_dir(goal_id) / "okr"
        if save:
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "one-pager.md").write_text(okr.render_markdown(model), encoding="utf-8")
            (out_dir / "okr-tracking.csv").write_text(okr.render_csv(model), encoding="utf-8")
            info("goal_v3", "生成 OKR 一页纸", goal=goal_id,
                 krs=len(model["krs"]), follow=len(model["follow_ups"]))
        existing = out_dir / "one-pager.md"
        if existing.exists():
            model["attachment"] = {
                "dir": str(out_dir),
                "updated_at": _mtime_iso(existing),
                "files": sorted(p.name for p in out_dir.iterdir() if p.is_file()),
            }
        else:
            model["attachment"] = None
        return model

    def okr_file(self, goal_id: str, name: str) -> Path:
        if self.store.load(goal_id) is None:
            raise KeyError("目标不存在")
        if name not in self.OKR_FILES:
            raise KeyError("附件不存在")
        goal = self.store.load(goal_id)
        model = okr.build(self.store, goal, clock.now_iso())
        text = (okr.render_markdown(model) if name.endswith(".md")
                else okr.render_csv(model))
        path = self.store.goal_dir(goal_id) / "okr" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    # ---------- 行动台账 ----------
    def _ledger_path(self, goal_id: str) -> Path:
        return self.store.goal_dir(goal_id) / "ledger.json"

    def ledger(self, goal_id: str) -> dict:
        goal = self.store.load(goal_id)
        if goal is None:
            raise KeyError("目标不存在")
        return ledger_mod.collect(goal, self._ledger_path(goal_id), clock.now_iso())

    def ledger_add(self, goal_id: str, body: dict) -> dict:
        goal = self.store.load(goal_id)
        if goal is None:
            raise KeyError("目标不存在")
        entry = ledger_mod.add(goal, self._ledger_path(goal_id), body, clock.now_iso())
        info("goal_v3", "行动台账新增", goal=goal_id, entry=entry["id"], kr=entry["kr"])
        return entry

    def ledger_patch(self, goal_id: str, entry_id: str, body: dict) -> dict:
        if self.store.load(goal_id) is None:
            raise KeyError("目标不存在")
        return ledger_mod.patch(self._ledger_path(goal_id), entry_id, body, clock.now_iso())

    def ledger_remove(self, goal_id: str, entry_id: str) -> None:
        if self.store.load(goal_id) is None:
            raise KeyError("目标不存在")
        ledger_mod.remove(self._ledger_path(goal_id), entry_id)

    def _summary(self, goal: dict) -> dict:
        runs = self.store.list_runs(goal.get("id", ""))
        rejects = sum(
            1 for r in runs
            if r.get("status") == "rejected"
            or (r.get("review") or {}).get("status") == "rejected"
        )
        last = runs[-1] if runs else {}
        return {
            "id": goal.get("id"), "title": goal.get("title"),
            "status": goal.get("status"), "run_no": goal.get("run_no", 0),
            "updated_at": goal.get("updated_at"), "snapshot": goal.get("snapshot"),
            "contract": goal.get("contract") or GoalStore.contract_fingerprint(goal.get("checks")),
            "archived_at": goal.get("archived_at") or "",
            "reject_count": rejects,
            "last_run_at": last.get("started_at") or "",
            "verify_verdict": (last.get("verify") or {}).get("verdict") or "",
        }

    # ---------- 定义 ----------
    def create(self, body: dict) -> dict:
        with self._lock:
            goal = self.store.create_definition(body)
            info("goal_v3", "目标定义已保存", goal=goal["id"], snapshot=goal["snapshot"])
            return self.store.payload(goal)

    def save(self, goal_id: str, body: dict) -> dict:
        """改定义和检查：草稿、跑过一轮、运行中都能改。

        两个例外，都有具体理由，不是“限制多”：
        - 正在验收/复核（几十秒的窗口）：验收脚本此刻正在读，换掉就是半路换口径，
          结果会既不属于旧规则也不属于新规则；等这一轮结束再改。
        - 已归档：归档结论绑定的是当时那张契约，改了就无法解释“凭什么算达成”。
          要换口径请复制成新目标。

        口径变了怎么处理旧轮次（0.22.12 起）：
        - 非执行中改定义 → 旧轮次整段清掉（runs 目录删掉、run_no 归零、回到待执行）。
          旧判定绑的是旧契约，留着只会和现在的定义对不上账；不再自动复制副本。
        - 执行中改定义 → 不清轮次（那一轮还在跑），只按新检查重写本轮验收脚本，
          从本轮验收开始生效，并记一条修订。
        """
        with self._lock:
            goal = self.store.load(goal_id)
            if goal is None:
                raise KeyError("目标不存在")
            status = str(goal.get("status") or "")
            if status in {"verifying", "reviewing"}:
                raise ValueError("目标正在验收/复核，等这一轮结束再改（通常几十秒）")
            if status == "archived":
                raise ValueError("已归档的目标不能改定义；要换口径请复制成新目标")
            body = dict(body or {})
            body["id"] = goal_id
            # 复用 create 的校验，但落盘后保持创建时间
            tmp = self.store.normalise_checks(body.get("checks"))
            body["checks"] = tmp
            old = goal
            # 删除旧目录再重建会丢 created_at；这里直接重算定义字段
            from .store import GoalStore, MAX_OUTCOME, MAX_TITLE
            title = str(body.get("title") or "").strip()
            outcome = str(body.get("outcome") or "").strip()
            cwd = str(body.get("cwd") or "").strip()
            if not title or len(title) > MAX_TITLE:
                raise ValueError("目标名称不能为空且不能超过 {} 字".format(MAX_TITLE))
            if not outcome or len(outcome) > MAX_OUTCOME:
                raise ValueError("目标说明不能为空且不能超过 {} 字".format(MAX_OUTCOME))
            p = Path(cwd).expanduser()
            if not p.is_absolute() or not p.is_dir():
                raise ValueError("工作目录必须是已存在的绝对路径")
            goal = dict(old)
            running = status == "running"
            goal.update({"title": title, "outcome": outcome,
                         "cwd": str(p.resolve()), "checks": tmp,
                         "autoArchive": bool(body.get("autoArchive", old.get("autoArchive"))),
                         "updated_at": clock.now_iso(),
                         # 运行中保持运行中：不要把正在跑的目标打回待执行，
                         # 否则页面会显示可再次「开始执行」，实际并存两条进度。
                         "status": "running" if running else "ready"})
            goal["snapshot"] = GoalStore.snapshot(goal)
            goal["contract"] = GoalStore.contract_fingerprint(goal["checks"])
            self.store._atomic_write(self.store.snapshot_path(goal_id), {
                "id": goal["id"], "title": goal["title"], "outcome": goal["outcome"],
                "cwd": goal["cwd"], "checks": goal["checks"], "contract": goal["contract"],
                "snapshot": goal["snapshot"], "created_at": goal["created_at"],
            })
            changes = []
            if old.get("title") != goal["title"]:
                changes.append("目标名称")
            if old.get("outcome") != goal["outcome"]:
                changes.append("目标说明")
            if old.get("cwd") != goal["cwd"]:
                changes.append("工作目录")
            if self.store.normalise_checks(old.get("checks")) != tmp:
                changes.append("检查规则")
            if bool(old.get("autoArchive")) != goal["autoArchive"]:
                changes.append("自动归档")
            if changes:
                goal.setdefault("revisions", []).append({
                    "at": goal["updated_at"], "fields": changes,
                    "status": status or "draft", "run": int(goal.get("run_no") or 0),
                })
            # 非执行中改口径：旧轮次整段清掉，run_no 归零，回到待执行
            cleared_runs = 0
            if changes and not running and int(goal.get("run_no") or 0) > 0:
                cleared_runs = self.store.clear_runs(goal_id)
                goal["run_no"] = 0
                goal["status"] = "ready"
                goal.pop("evidence", None)
                info("goal_v3", "调整定义已清空旧轮次", goal=goal_id, cleared=cleared_runs)
            # 运行中改检查：本轮验收脚本必须按新规则重写，否则这一轮会拿旧脚本判
            if running and int(goal.get("run_no") or 0) and changes:
                try:
                    script = generate_verify_script(goal["checks"], goal["cwd"],
                                                    timeout=self.check_timeout)
                    self.store.run_dir(goal_id, int(goal["run_no"])).mkdir(
                        parents=True, exist_ok=True)
                    self.store._atomic_write(
                        self.store.verify_path(goal_id, int(goal["run_no"])), script)
                except ValueError as exc:
                    raise ValueError("新的检查规则无法生成验收脚本：{}".format(exc)) from exc
                snap_path = self.store.snapshot_path(goal_id, int(goal["run_no"]))
                if snap_path.exists():
                    try:
                        snap = json.loads(snap_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        snap = {}
                    if isinstance(snap, dict):
                        snap.update({
                            "checks": goal["checks"], "title": goal["title"],
                            "outcome": goal["outcome"], "cwd": goal["cwd"],
                            "adjusted_at": goal["updated_at"],
                        })
                        self.store._atomic_write(snap_path, snap)
            self.store.save_goal(goal)
            payload = self.store.payload(goal)
            payload["cleared_runs"] = cleared_runs
            return payload

    def copy(self, goal_id: str, body: dict | None = None) -> dict:
        """复制目标定义，生成一个未运行的新目标。"""
        with self._lock:
            source = self.store.load(goal_id)
            if source is None:
                raise KeyError("目标不存在")
            body = dict(body or {})
            requested = str(body.get("id") or "").strip()
            if requested:
                new_id = requested
            else:
                base = f"{goal_id}-copy"
                new_id = base
                index = 2
                while self.store.load(new_id) is not None:
                    new_id = f"{base}-{index}"
                    index += 1
            title = str(body.get("title") or "").strip()
            if not title:
                title = str(source.get("title") or "") + "（副本）"
            title = title[:120]
            payload = {
                "id": new_id,
                "title": title,
                "outcome": source.get("outcome") or "",
                "cwd": source.get("cwd") or "",
                "checks": source.get("checks") or [],
            }
            goal = self.store.create_definition(payload)
            info("goal_v3", "复制目标", source=goal_id, goal=goal["id"])
            return self.store.payload(goal)

    def delete(self, goal_id: str) -> dict:
        """删除目标及其全部轮次记录；运行中的目标不允许删除。"""
        with self._lock:
            goal = self.store.load(goal_id)
            if goal is None:
                raise KeyError("目标不存在")
            if goal.get("status") in {"running", "verifying", "reviewing"}:
                raise ValueError("目标正在执行或验收，不能删除")
            thread = self._threads.get((goal_id, int(goal.get("run_no") or 0)))
            if thread is not None and thread.is_alive():
                raise ValueError("目标仍有后台线程在运行，不能删除")
            shutil.rmtree(self.store.goal_dir(goal_id))
            info("goal_v3", "删除目标", goal=goal_id)
            return {"id": goal_id, "deleted": True}

    # ---------- 执行 ----------
    def start_run(self, goal_id: str, body: dict | None = None) -> dict:
        with self._lock:
            goal = self.store.load(goal_id)
            if goal is None:
                raise KeyError("目标不存在")
            if goal.get("status") in {"running", "verifying", "reviewing"}:
                raise ValueError("目标正在执行或复核，不能重复启动")
            if goal.get("status") not in {"ready", "not_met", "failed", "rejected"}:
                raise ValueError("只有已保存、上一轮未通过、被打回或执行失败的目标可以开始执行")
            run_no = int(goal.get("run_no") or 0) + 1
            run_dir = self.store.run_dir(goal_id, run_no)
            run_dir.mkdir(parents=True, exist_ok=True)
            note = self._note(body or {})
            from_run = int(goal.get("run_no") or 0)
            if goal.get("status") == "rejected":
                rejection = dict(goal.get("reject") or {})
                from_run = int(rejection.get("run") or from_run)
                if not note:
                    note = str(rejection.get("note") or "").strip()
                    if not note and from_run:
                        prior = self.store.read_run(goal_id, from_run) or {}
                        note = str((prior.get("review") or {}).get("user_note") or "").strip()
            feedback = None
            if note:
                feedback = {
                    "from_run": from_run,
                    "note": note[:1000],
                    "decided_at": clock.now_iso(),
                    "source": "user_retry",
                }
            snapshot = {
                "id": goal["id"], "title": goal["title"], "outcome": goal["outcome"],
                "cwd": goal["cwd"], "checks": goal["checks"],
                "snapshot": goal["snapshot"], "created_at": goal["created_at"],
                "run": run_no, "started_at": clock.now_iso(),
            }
            if feedback:
                snapshot["feedback"] = feedback
            self.store._atomic_write(self.store.snapshot_path(goal_id, run_no), snapshot)
            try:
                script = generate_verify_script(goal["checks"], goal["cwd"], timeout=self.check_timeout)
            except ValueError as exc:
                raise ValueError("验收脚本生成失败：{}".format(exc)) from exc
            self.store._atomic_write(self.store.verify_path(goal_id, run_no), script)
            run = {
                "run": run_no, "status": "running",
                "started_at": clock.now_iso(), "ended_at": "",
                "duration_sec": 0, "session": "", "turns": 0, "session_kind": "",
                "changes": [], "process": [], "output": "", "error": "",
                "agent": self.agent_name, "agent_type": "Code",
                "feedback": feedback,
                "verify": {"status": "idle", "verdict": "", "reason": ""},
                "review": {"status": "not_run", "verdict": "", "report": "",
                           "session": "", "requested_at": "", "finished_at": "",
                           "error": "", "user_note": "", "decided_at": ""},
            }
            goal.update({"status": "running", "run_no": run_no,
                         "updated_at": run["started_at"]})
            self.store.save_run(goal_id, run_no, run)
            self.store.save_goal(goal)
            thread = threading.Thread(
                target=self._run_job,
                args=(goal_id, run_no, dict(goal), dict(run), feedback),
                daemon=True, name=f"goal-v3-{goal_id}-{run_no}",
            )
            self._threads[(goal_id, run_no)] = thread
            thread.start()
            info("goal_v3", "开始执行", goal=goal_id, run=run_no,
                 agent=self.agent_name, cwd=goal["cwd"])
            return self.store.payload(goal)

    def _run_job(self, goal_id: str, run_no: int, goal: dict, run: dict,
                 feedback: dict | None = None) -> None:
        started = time.monotonic()
        prompt = self._prompt(goal, feedback)
        # 说明里 @ 到的连接器：地址和凭据交给子进程，skill 才动得了手（不进提示词）
        try:
            from .. import prompt_refs as _refs
            ref_env = _refs.env_of(str(goal.get("outcome") or ""))
        except Exception:  # noqa: BLE001
            ref_env = {}
        try:
            receipt = run_agent(
                self.agent_cfg, prompt, cwd=goal["cwd"],
                timeout=self.timeout, job_id=f"goalv3_{goal_id}_{run_no}",
                agent_type=str(goal.get("agentType") or "Code"),
                capture_session=True, allow_repair=False,
                extra_env=ref_env or None,
            )
            output = str(getattr(receipt, "output", "") or "")[:MAX_OUTPUT]
            error_text = str(getattr(receipt, "error", "") or "")
            session = str(getattr(receipt, "session_id", "") or "").strip()
            changes, turns, kind = self._session_changes(session, goal["cwd"])
            process = self._session_process(session)
            ok = bool(getattr(receipt, "ok", False)) and not error_text
            run.update({
                "status": "executed" if ok else "failed",
                "ended_at": clock.now_iso(),
                "duration_sec": round(time.monotonic() - started, 1),
                "session": session, "turns": turns, "session_kind": kind,
                "changes": changes, "process": process,
                "output": output, "error": error_text,
            })
            goal_status = "executed" if ok else "failed"
            if not ok and not error_text:
                error_text = "Agent 执行失败，未返回可用结果"
            if not ok:
                warn("goal_v3", "执行失败", goal=goal_id, run=run_no, error=error_text[:300])
            else:
                info("goal_v3", "执行完成", goal=goal_id, run=run_no,
                     session=session or "-", changes=len(changes))
        except Exception as exc:  # noqa: BLE001 - 线程异常要落盘，不能静默
            run.update({
                "status": "failed", "ended_at": clock.now_iso(),
                "duration_sec": round(time.monotonic() - started, 1),
                "error": f"{type(exc).__name__}: {exc}",
            })
            goal_status = "failed"
            error("goal_v3", "执行线程异常", goal=goal_id, run=run_no,
                  error=f"{type(exc).__name__}: {exc}")
        with self._lock:
            current = self.store.load(goal_id)
            if current:
                current.update({"status": goal_status, "updated_at": clock.now_iso()})
                self.store.save_goal(current)
            self.store.save_run(goal_id, run_no, run)

    def _prompt(self, goal: dict, feedback: dict | None = None) -> str:
        run_no = int(goal.get("run_no") or 0)
        previous = None
        if run_no > 1:
            try:
                previous = self.store.read_run(goal["id"], run_no - 1)
            except Exception:  # noqa: BLE001 - 历史缺失不能阻断本轮
                previous = None
        lines = [
            f"你在执行一个已经冻结的目标。本轮是第 {run_no} 轮。",
            "只执行目标，不要修改验收规则，也不要把“已完成”或“自检通过”当成系统验收通过。",
            "",
            f"目标：{goal['title']}",
            f"说明：{goal['outcome']}",
            f"工作目录：{goal['cwd']}",
        ]
        # 目标说明里 @ 的外部对象、点的 skill：执行这一刻展开成现场。
        # 说明随时可以改，展开结果不落库，每轮重新取一次。
        try:
            from .. import prompt_refs as _refs
            block, _ref_env = _refs.collect(str(goal.get("outcome") or ""))
            if block:
                lines += ["", block]
        except Exception:  # noqa: BLE001 - 连接器/skill 挂了也不该让这轮跑不动
            pass
        lines += [
            "",
            "开始前先做三件事：",
            "1. 读工作目录现状、上一轮交付物、生成脚本和验收脚本；",
            "2. 从验收脚本提取全部硬断言，逐条映射到本轮交付内容；",
            "3. 写出本轮改动点，再动手，不要凭记忆重做整份产物。",
        ]
        if previous:
            verdict = str((previous.get("verify") or {}).get("verdict") or "未验收")
            status = str(previous.get("status") or "未知")
            lines += ["", f"上一轮（第 {run_no - 1} 轮）：执行 {status}，脚本验收 {verdict}。"]
            changes = previous.get("changes") or []
            if changes:
                names = []
                for ch in changes[:8]:
                    path = str(ch.get("path") or "")
                    names.append(f"{ch.get('op') or '修改'} {Path(path).name if path else '未知文件'}")
                lines.append("上一轮变更：" + "；".join(names) + "。")
            verify = previous.get("verify") or {}
            reason = str(verify.get("reason") or "").strip()
            if reason:
                lines.append(f"上一轮验收说明：{reason[:300]}")
            failed = [c for c in (verify.get("checks") or [])
                      if str(c.get("status") or "") != "pass"]
            if failed:
                lines.append("上一轮未通过项：")
                for c in failed[:3]:
                    detail = str(c.get("observed") or c.get("stdout") or c.get("stderr") or "").strip()
                    lines.append(f"- {c.get('id') or '检查'} {detail[:300]}")
            error_text = str(previous.get("error") or "").strip()
            if error_text:
                lines.append(f"上一轮执行错误：{error_text[:300]}")
            output_text = str(previous.get("output") or "").strip()
            if output_text:
                lines.append(f"上一轮交付说明：{output_text[:400]}")
        if feedback and str(feedback.get("note") or "").strip():
            retry_note = str(feedback.get("source") or "") == "user_retry"
            lines += [
                "",
                f"上一轮（第 {feedback.get('from_run') or '?'} 轮）结束后，用户补充了下一轮必须处理的原因。"
                if retry_note else
                f"上一轮（第 {feedback.get('from_run') or '?'} 轮）交付后已被用户打回。",
                "用户补充原因：" if retry_note else "用户打回原因：",
                str(feedback["note"]).strip(),
                "这一轮必须针对上述原因修正，并逐条回应；保留已经满足的部分，不要为了重做而重做，也不要忽略这条反馈。",
            ]
        lines += ["", "验收条件（由独立脚本检查，不由你判定）："]
        for c in goal["checks"]:
            lines.append(f"- {c['id']} [{c['type']}] {c['cmd']} 通过条件：{c['target']}")
        lines += [
            "",
            "注意：验收脚本只定义最低通过线，不是目标本身；不要为了过脚本保留过时内容，也不要修改 check_*、证据或验收规则。",
            "",
            "完成后按三段汇报：",
            "1. 改了哪些文件与具体位置；",
            "2. 如何逐条对应验收条件和用户打回原因；",
            "3. 仍存在的风险或未覆盖项。",
            "你可以自检，但不得声称系统验收通过；复核和归档都由用户决定。",
        ]
        return "\n".join(lines)

    def _session_process(self, session_id: str) -> list[dict]:
        """从 iCode 的 session.json 读当前最后一轮的执行过程。

        只取可观测的 tool call / tool result / assistant 文本；不展示
        text_reasoning（思维链），也不把不存在的过程补出来。
        """
        if not session_id:
            return []
        path = session_dir(session_id) / "session.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        state = data.get("state") or {}
        messages = state.get("messages")
        if not isinstance(messages, list):
            return []
        start = 0
        for i, msg in enumerate(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                start = i
        items: list[dict] = []
        calls: dict[str, dict] = {}

        def add(item: dict) -> None:
            if len(items) < MAX_PROCESS:
                items.append(item)

        for msg in messages[start:]:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "")
            props = msg.get("additional_properties") or {}
            timing = props.get("_chrys_timing") or {}
            contents = msg.get("contents") or []
            for c in contents:
                if not isinstance(c, dict):
                    continue
                ctype = str(c.get("type") or "")
                if role == "assistant" and ctype == "function_call":
                    # 真实 iCode 把工具调用耗时放在 content.additional_properties._chrys_timing；
                    # 消息级的 _chrys_timing 是整次请求耗时，不能拿来当工具耗时。
                    cprops = c.get("additional_properties") or {}
                    ct = cprops.get("_chrys_timing") or timing
                    item = {
                        "kind": "tool",
                        "name": str(c.get("name") or "tool"),
                        "args": str(c.get("arguments") or "{}")[:MAX_PROCESS_TEXT],
                        "call_id": str(c.get("call_id") or ""),
                        "status": "running",
                        "result": "",
                        "at": str(ct.get("started_at") or props.get("_chrys_created_at") or ""),
                        "duration_ms": int(ct.get("duration_ms") or 0),
                    }
                    calls[item["call_id"]] = item
                    add(item)
                elif role == "tool" and ctype == "function_result":
                    call_id = str(c.get("call_id") or "")
                    item = calls.get(call_id)
                    if item is None:
                        item = {"kind": "tool", "name": "tool", "args": "{}",
                                "call_id": call_id, "status": "ok", "result": "",
                                "at": "", "duration_ms": 0}
                        calls[call_id] = item
                        add(item)
                    cprops = c.get("additional_properties") or {}
                    rt = cprops.get("_chrys_timing") or {}
                    try:
                        rd = int(rt.get("duration_ms") or 0)
                    except (TypeError, ValueError):
                        rd = 0
                    if rd:
                        item["duration_ms"] = max(int(item.get("duration_ms") or 0), rd)
                    detail = str(c.get("exception") or c.get("result") or "")
                    err = bool(c.get("exception")) or detail.lstrip().startswith(
                        ("Error:", "Invalid", "Exception")) or bool(cprops.get("failed"))
                    item["status"] = "error" if err else "ok"
                    item["result"] = detail[:MAX_PROCESS_TEXT]
                elif role == "assistant" and ctype == "text":
                    text = str(c.get("text") or "").strip()
                    if text:
                        add({
                            "kind": "text", "name": "", "args": "", "call_id": "",
                            "status": "ok", "result": text[:MAX_PROCESS_TEXT],
                            "at": str(props.get("_chrys_created_at") or ""),
                            "duration_ms": 0,
                        })
        return items

    def _session_changes(self, session_id: str, cwd: str) -> tuple[list[dict], int, str]:
        if not session_id:
            return [], 0, ""
        info = session_turn_info(session_id)
        if not info.get("exists"):
            return [], 0, ""
        turns = int(info.get("count") or 0)
        kind = str(info.get("kind") or "")
        path = session_dir(session_id) / "session.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return [], turns, kind
        state = data.get("state") or {}
        log = state.get("chrys_mutations") or {}
        periods = log.get("turns")
        if not isinstance(periods, list):
            periods = log.get("runs")
        if not isinstance(periods, list) or not periods:
            return [], turns, kind
        # 本轮新建 session 时最后一条 turn 就是本次运行；复用会话时也只读最后一轮。
        selected = periods[-1] if isinstance(periods[-1], dict) else {}
        mutations = selected.get("mutations") or []
        if not isinstance(mutations, list):
            return [], turns, kind
        seen: dict[str, dict] = {}
        for m in mutations:
            if not isinstance(m, dict):
                continue
            raw_path = str(m.get("path") or "").strip()
            if not raw_path:
                continue
            rel = raw_path
            try:
                rel = os.path.relpath(raw_path, cwd)
                if rel.startswith(".."):
                    rel = raw_path
            except ValueError:
                rel = raw_path
            key = rel
            if key in seen:
                continue
            seen[key] = {
                "path": rel,
                "op": OP_LABEL.get(str(m.get("operation") or ""), str(m.get("operation") or "")),
                "source": str(m.get("source") or ""),
                "tool": str(m.get("tool_call_id") or m.get("tool_operation_id") or ""),
                "at": str(m.get("t_start") or m.get("timestamp") or ""),
            }
            if len(seen) >= MAX_CHANGES:
                break
        return list(seen.values()), turns, kind

    # ---------- Agent 生成验收脚本 ----------
    @staticmethod
    def _safe_script_name(raw: str) -> str:
        name = str(raw or "").strip()
        if not name:
            raise ValueError("脚本文件名不能为空")
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$", name):
            raise ValueError("脚本文件名只能使用字母、数字、下划线、点和短横线，且不能带目录")
        if name in {".", ".."} or Path(name).name != name:
            raise ValueError("脚本文件名不能带路径")
        return name

    def _gen_payload(self, job_id: str) -> dict:
        job = self._check_jobs.get(job_id)
        if not job:
            raise KeyError("生成任务不存在")
        return {k: job.get(k) for k in ("id", "status", "result", "error", "raw")}

    def start_check_generation(self, body: dict) -> dict:
        body = body or {}
        description = str(body.get("description") or "").strip()
        if not description:
            raise ValueError("请先用自然语言描述验收规则")
        if len(description) > 3000:
            raise ValueError("验收规则描述不能超过 3000 字")
        language = str(body.get("language") or "python").strip().lower()
        if language not in {"python", "shell"}:
            raise ValueError("脚本语言只支持 python 或 shell")
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id, "status": "running", "result": None,
            "error": "", "raw": "", "created_at": clock.now_iso(),
            "language": language,
        }
        with self._lock:
            # 只保留最近 20 个内存任务，避免长期运行后无限增长。
            if len(self._check_jobs) >= 20:
                for old in list(self._check_jobs)[:len(self._check_jobs) - 19]:
                    self._check_jobs.pop(old, None)
            self._check_jobs[job_id] = job
        thread = threading.Thread(
            target=self._generate_check_job, args=(job_id, dict(body)),
            daemon=True, name=f"goal-v3-gen-{job_id}",
        )
        self._threads[(f"gen_{job_id}", 0)] = thread
        thread.start()
        return self._gen_payload(job_id)

    def get_check_generation(self, job_id: str) -> dict:
        return self._gen_payload(job_id)

    def _generate_check_job(self, job_id: str, body: dict) -> None:
        description = str(body.get("description") or "").strip()
        title = str(body.get("title") or "").strip()
        outcome = str(body.get("outcome") or "").strip()
        cwd = str(body.get("cwd") or "").strip()
        checks = body.get("checks") or []
        language = str(body.get("language") or "python").strip().lower()
        if language not in {"python", "shell"}:
            language = "python"
        lang_name = "Python" if language == "python" else "Shell"
        ext = ".py" if language == "python" else ".sh"
        runner = ("python" if __import__("os").name == "nt" else "python3") if language == "python" else "bash"
        prompt = "\n".join([
            "你是验收脚本生成器。根据目标上下文和用户对验收规则的自然语言描述，",
            f"生成一个可在目标工作目录运行的 {lang_name} 验收脚本，并给出检查命令和通过条件。",
            "",
            f"目标名称：{title or '（未填写）'}",
            f"目标说明：{outcome or '（未填写）'}",
            f"工作目录：{cwd or '（未填写）'}",
            f"脚本语言：{lang_name}（文件名必须以 {ext} 结尾，命令用 {runner} 运行）",
            "已有检查：",
            *[f"- {c.get('id') if isinstance(c, dict) else ''} {c.get('cmd') if isinstance(c, dict) else c}" for c in checks[:10]],
            "",
            f"用户的验收规则描述：{description}",
            "",
            "生成前先只读扫描工作目录，识别真实交付物和已有产物，不要凭文件名假设。",
            "只输出一个 JSON 对象，不要 Markdown、不要解释、不要围栏。字段如下：",
            f'{{"filename":"verify_check{ext}","command":"{runner} verify_check{ext}","target":"退出码 0","script":"完整 {lang_name} 脚本内容","notes":"一句话说明"}}',
            "约束：filename 只能是单层文件名，不能包含 /、.. 或空格；script 必须完整可运行；",
            "脚本必须验证实际文件：至少覆盖存在且非空、目标要求的关键内容/结构/数量；不能只检查文件存在或只靠退出码。",
            "脚本只做验收，只读，不修改被验收的交付物；每项断言失败时打印具体差异；不要凭猜测编数据。",
        ])
        raw = ""
        try:
            receipt = run_agent(
                self.agent_cfg, prompt, cwd=cwd or None,
                timeout=self.review_timeout,
                job_id=f"goalv3_gen_{job_id}",
                agent_type="Code", capture_session=True, allow_repair=False,
            )
            raw = str(getattr(receipt, "output", "") or "").strip()
            if not bool(getattr(receipt, "ok", False)) or getattr(receipt, "error", ""):
                raise RuntimeError(str(getattr(receipt, "error", "") or "Agent 未返回可用结果"))
            result = self._parse_suggestion(raw, language)
            with self._lock:
                job = self._check_jobs.get(job_id)
                if job:
                    job.update({"status": "done", "result": result, "raw": raw[:MAX_OUTPUT]})
            info("goal_v3", "验收脚本建议已生成", job=job_id,
                 filename=result.get("filename"))
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                job = self._check_jobs.get(job_id)
                if job:
                    job.update({
                        "status": "failed", "error": f"{type(exc).__name__}: {exc}",
                        "raw": raw[:MAX_OUTPUT],
                    })
            warn("goal_v3", "验收脚本生成失败", job=job_id,
                 error=f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _parse_suggestion(raw: str, language: str = "python") -> dict:
        text = str(raw or "").strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text).strip()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("Agent 没有返回 JSON 建议")
        data = json.loads(text[start:end + 1])
        if not isinstance(data, dict):
            raise ValueError("Agent 建议不是对象")
        language = language if language in {"python", "shell"} else "python"
        suffix = ".py" if language == "python" else ".sh"
        runner = "python3" if language == "python" else "bash"
        default_name = "verify_check" + suffix
        filename = GoalV3Service._safe_script_name(str(data.get("filename") or default_name))
        if not Path(filename).suffix:
            filename += suffix
        if not filename.lower().endswith(suffix):
            raise ValueError(f"{'Python' if language == 'python' else 'Shell'} 脚本文件名必须以 {suffix} 结尾")
        script = str(data.get("script") or "").strip()
        if not script:
            raise ValueError("Agent 没有返回脚本内容")
        command = str(data.get("command") or f"{runner} {filename}").strip()[:1000]
        target = str(data.get("target") or "退出码 0").strip()[:300]
        if not command or not target:
            raise ValueError("Agent 没有返回检查命令或通过条件")
        return {"filename": filename, "command": command, "target": target,
                "script": script[:50000], "notes": str(data.get("notes") or "").strip()[:500],
                "language": language}

    def create_check_script(self, body: dict) -> dict:
        body = body or {}
        cwd_raw = str(body.get("cwd") or "").strip()
        if not cwd_raw:
            raise ValueError("工作目录不能为空")
        cwd = Path(cwd_raw).expanduser()
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError("工作目录必须是已存在的绝对路径")
        language = str(body.get("language") or "python").strip().lower()
        if language not in {"python", "shell"}:
            raise ValueError("脚本语言只支持 python 或 shell")
        suffix = ".py" if language == "python" else ".sh"
        filename = self._safe_script_name(str(body.get("filename") or ""))
        if not filename.lower().endswith(suffix):
            raise ValueError(f"{'Python' if language == 'python' else 'Shell'} 脚本文件名必须以 {suffix} 结尾")
        script = str(body.get("script") or "")
        if not script.strip():
            raise ValueError("脚本内容不能为空")
        if len(script) > 50000:
            raise ValueError("脚本内容过长")
        target = cwd / filename
        if target.is_symlink() or target.exists():
            raise ValueError("同名脚本已存在，请改一个文件名")
        try:
            target.write_text(script.rstrip() + "\n", encoding="utf-8")
            if filename.endswith(".sh"):
                target.chmod(0o755)
        except OSError as exc:
            raise ValueError(f"写入脚本失败：{exc}") from exc
        info("goal_v3", "验收脚本已创建", path=str(target))
        return {"path": str(target), "filename": filename, "language": language}

    def test_check(self, body: dict) -> dict:
        """手动试跑一条验收命令；只做预检，不写正式 evidence。"""
        body = body or {}
        cwd_raw = str(body.get("cwd") or "").strip()
        if not cwd_raw:
            raise ValueError("请先填写工作目录")
        cwd = Path(cwd_raw).expanduser()
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError("工作目录必须是已存在的绝对路径")
        kind = str(body.get("type") or "command").strip().lower()
        cmd = str(body.get("cmd") or "").strip()
        target = str(body.get("target") or "").strip()
        if not cmd:
            raise ValueError("检查命令不能为空")
        started = time.monotonic()
        if kind == "file":
            parts = [part.strip() for part in re.split(r"[,，;；\n]+", cmd) if part.strip()]
            if not parts:
                raise ValueError("文件路径不能为空")
            need_nonempty = cond.is_nonempty(target)
            rows, missing, empty = [], [], []
            for part in parts:
                path = Path(part).expanduser()
                if not path.is_absolute():
                    path = (cwd / path).resolve()
                try:
                    exists = path.is_file()
                    size = path.stat().st_size if exists else 0
                except OSError:
                    exists = False
                    size = 0
                if not exists:
                    missing.append(part)
                    rows.append(f"{part}: 不存在")
                elif need_nonempty and size <= 0:
                    empty.append(part)
                    rows.append(f"{part}: 文件为空")
                else:
                    rows.append(f"{part}: 存在 · {size} bytes")
            ok = not missing and not empty
            if missing:
                observed = f"{len(missing)}/{len(parts)} 个文件不存在: {', '.join(missing)}"
            elif empty:
                observed = f"{len(empty)}/{len(parts)} 个文件为空: {', '.join(empty)}"
            else:
                observed = f"{len(parts)} 个文件都存在" + ("且非空" if need_nonempty else "")
            return {
                "ok": ok, "kind": "file", "cmd": cmd, "target": target,
                "exit_code": None, "stdout": observed + "\n" + "\n".join(rows),
                "stderr": "", "duration_ms": round((time.monotonic() - started) * 1000),
            }
        if kind not in {"command", "metric"}:
            raise ValueError("不支持手动试跑的检查类型")
        runner = self.check_env()
        if runner["error"]:
            raise ValueError(runner["error"])
        if runner["venv"] and kind == "command":
            pass
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=str(cwd), capture_output=True,
                text=True, timeout=self.check_timeout, env=runner["env"],
            )
            stdout = (proc.stdout or "")[:6000]
            stderr = (proc.stderr or "")[:6000]
            return {
                "ok": proc.returncode == 0, "kind": kind, "cmd": cmd, "target": target,
                "exit_code": proc.returncode, "stdout": stdout, "stderr": stderr,
                "python": runner["python"], "venv": runner["venv"],
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False, "kind": kind, "cmd": cmd, "target": target,
                "exit_code": -1, "stdout": (exc.stdout or "")[:6000] if isinstance(exc.stdout, str) else "",
                "stderr": f"命令超时（>{self.check_timeout}s，可在系统参数里调整「检查点超时」）",
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
        except OSError as exc:
            raise ValueError(f"命令启动失败：{exc}") from exc

    # ---------- 检查点命令 / 脚本：只读查看 + Agent 按自然语言改 ----------
    def _check_of(self, goal_id: str, check_id: str) -> tuple[dict, dict]:
        payload = self.get(goal_id)
        goal = payload.get("goal") or {}
        cid = str(check_id or "").strip()
        for check in goal.get("checks") or []:
            if str(check.get("id") or "").strip() == cid:
                return goal, check
        raise KeyError(f"检查点 {cid or '（空）'} 不存在")

    def set_check_source(self, goal_id: str, check_id: str, body: dict | None = None) -> dict:
        """给一个指标检查点选数据源，或者解除。

        只支持「事项台账」这一种：目标只是台账的消费者，台账不知道自己被谁引用，
        所以删目标、换季度都不用回头改表。`kind` 传空表示解除引用。
        """
        from ..factory import matters as _m
        body = body or {}
        with self._lock:
            goal = self.store.load(goal_id)
            if goal is None:
                raise KeyError("目标不存在")
            cid = str(check_id or "").strip()
            check = next((c for c in goal.get("checks") or []
                          if str(c.get("id") or "").strip() == cid), None)
            if check is None:
                raise KeyError(f"检查点 {cid or '（空）'} 不存在")
            kind = str(body.get("kind") or "").strip()
            if not kind:
                check.pop("source", None)
                goal["updated_at"] = clock.now_iso()
                self.store.save_goal(goal)
                info("goal_v3", "解除数据源", goal=goal_id, check=cid)
                return self.store.payload(goal)
            if kind != "matter":
                raise ValueError(f"不认识的数据源类型：{kind}；目前只支持事项台账")
            name = str(body.get("matter") or "").strip()
            if not name:
                raise ValueError("要选一个事项表，否则算不出值")
            known = [str(x.get("matter") or "") for x in _m.list_matters()]
            if name not in known:
                raise ValueError(
                    f"没登记过事项「{name}」；现有的是：{'、'.join(known) or '（还没有）'}。"
                    "先在会话里说一句「记一条到…」，让 Agent 把表建出来")
            agg = str(body.get("agg") or "count").strip().lower()
            if agg not in ("count", "ratio", "sum", "avg"):
                raise ValueError(f"不支持的算法：{agg}；只能 count / ratio / sum / avg")
            period = str(body.get("period") or "month").strip().lower()
            if period not in ("month", "week", "day"):
                raise ValueError(f"不支持的周期：{period}；只能 month / week / day")
            field = str(body.get("field") or "").strip()
            if agg in ("ratio", "sum", "avg") and not field:
                raise ValueError("占比 / 求和 / 均值要说清按哪一列算")
            source: dict = {"kind": "matter", "matter": name, "agg": agg, "period": period}
            if field:
                source["field"] = field
            truthy = [str(x) for x in (body.get("truthy") or []) if str(x).strip()]
            if truthy:
                source["true"] = truthy
            check["source"] = source
            goal["updated_at"] = clock.now_iso()
            self.store.save_goal(goal)
            info("goal_v3", "设置数据源", goal=goal_id, check=cid, matter=name,
                 agg=agg, period=period)
            return self.store.payload(goal)

    def check_source(self, goal_id: str, check_id: str) -> dict:
        """返回一条检查点命令的可读内容；页面只读，改内容交给 Agent。"""
        goal, check = self._check_of(goal_id, check_id)
        cmd = str(check.get("cmd") or "").strip()
        cwd = str(goal.get("cwd") or "").strip()
        source = scripts.read_source(cmd, cwd)
        if source.get("kind") == "file" and source.get("exists"):
            source["language"] = scripts.script_language(source.get("rel") or source.get("path"))
        else:
            source["language"] = "text"
        return {
            "ok": True,
            "goal": goal_id,
            "check": {
                "id": str(check.get("id") or ""),
                "type": str(check.get("type") or "command"),
                "cmd": cmd,
                "target": str(check.get("target") or ""),
                "description": str(check.get("description") or ""),
            },
            "source": source,
        }

    def _script_job_payload(self, job_id: str) -> dict:
        job = self._script_jobs.get(job_id)
        if not job:
            raise KeyError("脚本修改任务不存在")
        return {k: job.get(k) for k in ("id", "status", "check", "result", "error")}

    def get_script_edit(self, job_id: str) -> dict:
        return self._script_job_payload(job_id)

    def start_script_edit(self, goal_id: str, check_id: str, body: dict) -> dict:
        """让 Agent 按自然语言指令改脚本；页面本身没有任何写入入口。"""
        body = body or {}
        instruction = str(body.get("instruction") or "").strip()
        if not instruction:
            raise ValueError("请先用自然语言说明要改脚本的哪一部分")
        if len(instruction) > 2000:
            raise ValueError("修改说明不能超过 2000 字，请拆成几次")
        goal, check = self._check_of(goal_id, check_id)
        cmd = str(check.get("cmd") or "").strip()
        cwd = str(goal.get("cwd") or "").strip()
        source = scripts.read_source(cmd, cwd)
        if source.get("kind") != "file":
            raise ValueError("这条检查命令没有指向脚本文件，没有可改的脚本内容")
        if not source.get("exists"):
            raise ValueError(f"脚本文件不存在，无法修改：{source.get('rel') or source.get('path')}")
        job_id = uuid.uuid4().hex[:12]
        job = {"id": job_id, "status": "running", "check": str(check.get("id") or ""),
               "goal": goal_id, "result": None, "error": "", "created_at": clock.now_iso()}
        with self._lock:
            if len(self._script_jobs) >= 20:
                for old in list(self._script_jobs)[:len(self._script_jobs) - 19]:
                    self._script_jobs.pop(old, None)
            self._script_jobs[job_id] = job
        thread = threading.Thread(
            target=self._script_edit_job,
            args=(job_id, goal_id, check_id, instruction, source),
            daemon=True, name=f"goal-v3-script-{job_id}",
        )
        self._threads[(f"script_{job_id}", 0)] = thread
        thread.start()
        return self._script_job_payload(job_id)

    def _script_edit_job(self, job_id: str, goal_id: str, check_id: str,
                         instruction: str, source: dict) -> None:
        cwd = str(source.get("cwd") or "")
        rel = str(source.get("rel") or source.get("path") or "")
        target = Path(str(source.get("path") or ""))
        broken = ""
        try:
            before = str(source.get("content") or "")
            before_sha = scripts.sha16(target)
            prompt = "\n".join([
                "你在目标工作目录里修改一个验收脚本，只改这一处，别扩散。",
                "",
                f"工作目录：{cwd}",
                f"要改的脚本：{rel}（检查点命令是：{source.get('cmd')}）",
                f"用户对脚本的修改要求：{instruction}",
                "",
                "现有脚本内容（可能只给了前若干行，改动前请自己把文件完整读一遍）：",
                *[f"{i + 1:>4}| {line}" for i, line in enumerate(before.splitlines()[:400])],
                "",
                "约束：",
                f"- 只改 {rel} 这一个文件；不要新建、删除或改写其他文件，尤其不许动被验收的交付物。",
                f"- 改完后这条命令 `{source.get('cmd')}` 仍要能跑通，且保持原有输出格式（通过/失败信息要能被人看懂）。",
                "- 不许为了跑通而放宽验收标准、写死数据或跳过断言；改的是脚本实现，不是判定口径。",
                "- 改完在目录里跑一次这条命令确认能跑（不要求它一定通过，但不能因为你的改动崩掉）。",
                "- 最后用 3~6 行中文说明你具体改了哪几处、为什么。",
            ])
            receipt = run_agent(
                self.agent_cfg, prompt, cwd=cwd or None,
                timeout=self.review_timeout,
                job_id=f"goalv3_script_{job_id}",
                agent_type="Code", capture_session=True, allow_repair=False,
            )
            output = str(getattr(receipt, "output", "") or "").strip()
            after_sha = scripts.sha16(target)
            after = ""
            if target.is_file():
                after = target.read_text(encoding="utf-8", errors="replace")
            changed = bool(after_sha) and after_sha != before_sha
            result = {
                "changed": changed,
                "rel": rel,
                "path": str(target),
                "before_sha": before_sha,
                "after_sha": after_sha,
                "diff": scripts.unified_diff(before, after, rel) if changed else "",
                "output": output[:MAX_OUTPUT],
                "ok": bool(getattr(receipt, "ok", False)),
                "error": str(getattr(receipt, "error", "") or ""),
            }
            if not changed:
                broken = "Agent 跑完了，但脚本内容没有变化（可能已经改成你想要的样子，也可能没改对）"
            with self._lock:
                job = self._script_jobs.get(job_id)
                if job:
                    job.update({"status": "done", "result": result,
                                "error": "" if changed else broken})
            info("goal_v3", "检查点脚本修改完成", job=job_id, check=check_id,
                 changed=changed, rel=rel)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                job = self._script_jobs.get(job_id)
                if job:
                    job.update({"status": "failed",
                                "error": f"{type(exc).__name__}: {exc}"})
            warn("goal_v3", "检查点脚本修改失败", job=job_id, check=check_id,
                 error=f"{type(exc).__name__}: {exc}")

    # ---------- 验收 ----------
    # ---------- Agent 起草：OKR 一页纸 / 行动台账 ----------
    def _draft_new(self, kind: str, goal_id: str) -> dict:
        job_id = uuid.uuid4().hex[:12]
        job = {"id": job_id, "kind": kind, "goal": goal_id, "status": "running",
               "result": None, "error": "", "raw": "", "created_at": clock.now_iso()}
        with self._lock:
            if len(self._draft_jobs) >= 20:
                for old in list(self._draft_jobs)[:len(self._draft_jobs) - 19]:
                    self._draft_jobs.pop(old, None)
            self._draft_jobs[job_id] = job
        return job

    def _draft_payload(self, job_id: str) -> dict:
        job = self._draft_jobs.get(job_id)
        if not job:
            raise KeyError("起草任务不存在")
        return {k: job.get(k) for k in ("id", "kind", "goal", "status", "result", "error")}

    def get_draft(self, job_id: str) -> dict:
        return self._draft_payload(job_id)

    @staticmethod
    def _parse_json_object(raw: str) -> dict:
        text = str(raw or "").strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text).strip()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("Agent 没有返回 JSON 草稿")
        data = json.loads(text[start:end + 1])
        if not isinstance(data, dict):
            raise ValueError("Agent 草稿不是对象")
        return data

    def _draft_worker(self, job_id: str, goal: dict, prompt: str, validate) -> None:
        raw = ""
        try:
            receipt = run_agent(
                self.agent_cfg, prompt, cwd=goal.get("cwd") or None,
                timeout=self.review_timeout, job_id=f"goalv3_draft_{job_id}",
                agent_type="Code", capture_session=False, allow_repair=False,
            )
            raw = str(getattr(receipt, "output", "") or "").strip()
            if not bool(getattr(receipt, "ok", False)) or getattr(receipt, "error", ""):
                raise RuntimeError(str(getattr(receipt, "error", "") or "Agent 未返回可用结果"))
            result = validate(self._parse_json_object(raw))
            with self._lock:
                job = self._draft_jobs.get(job_id)
                if job:
                    job.update({"status": "done", "result": result, "raw": raw[:MAX_OUTPUT]})
            info("goal_v3", "Agent 草稿已生成", job=job_id, kind=(self._draft_jobs.get(job_id) or {}).get("kind"))
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                job = self._draft_jobs.get(job_id)
                if job:
                    job.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}",
                                "raw": raw[:MAX_OUTPUT]})
            warn("goal_v3", "Agent 草稿生成失败", job=job_id, error=f"{type(exc).__name__}: {exc}")

    def _okr_lines(self, goal: dict) -> list[str]:
        lines = [f"目标名称：{goal.get('title') or '（未填）'}",
                 f"目标说明：{goal.get('outcome') or '（未填）'}",
                 "指标类检查（就是 KR）："]
        for c in goal.get("checks") or []:
            if c.get("type") != "metric":
                continue
            lines.append(
                "- {}｜{}｜目标 {}｜单位 {}｜护栏 {}".format(
                    c.get("id"), c.get("description") or c.get("cmd"),
                    c.get("target") or "（空）", c.get("unit") or "（空）",
                    c.get("guardrail") or "（空）",
                )
            )
        return lines

    def start_okr_draft(self, goal_id: str) -> dict:
        goal = self.store.load(goal_id)
        if goal is None:
            raise KeyError("目标不存在")
        metric = [c for c in goal.get("checks") or [] if c.get("type") == "metric"]
        if not metric:
            raise ValueError("这个目标没有指标类检查，先加一条数值型 KR 再起草")
        model = self.okr(goal_id)
        hist = [f"- {r['id']}：当前 {r.get('current_text') or '—'}，"
                f"状态 {r.get('status')}，最近 {r.get('trace') or '—'}"
                for r in model.get("krs") or []]
        prompt = "\n".join([
            "你在帮一个运维团队写 OKR 一页纸的「文字部分」。数值和进度由系统算，你只改口径描述，不要编数。",
            "",
            *self._okr_lines(goal),
            "最近几轮读数：", *hist,
            "",
            "任务：",
            "1) 把目标说明改写成一句 O（结果导向，不要行动清单，别超过 120 字）；",
            "2) 给每条 KR 一个短名称（不超过 24 字，写清楚量什么，不要带数字）；",
            "3) 目标值原样保留或按现有采集口径收紧（必须是比较式，如 <= 9、>= 95）；",
            "4) 单位按实际采集口径填（如 条/天、%、ms），不要把单位写进目标值；",
            "5) 每条 KR 给一条护栏条件（防作弊，具体可判定，一句话，不超过 60 字）。",
            "",
            "只输出一个 JSON 对象，不要 Markdown、不要解释：",
            '{"outcome":"一句话 O","krs":[{"id":"C2","title":"日均 ERROR 条数","target":"<= 9","unit":"条/天","guardrail":"不许把告警阈值调宽或加屏蔽关键词"}]}',
            "要求：id 只能用上面列出的指标 id；krs 数量与指标条数一致；不确定的字段留空字符串，不要猜。",
        ])
        job = self._draft_new("okr", goal_id)
        validate = lambda data: self._validate_okr_draft(data, goal)  # noqa: E731
        thread = threading.Thread(target=self._draft_worker,
                                  args=(job["id"], goal, prompt, validate),
                                  daemon=True, name=f"goal-v3-okr-draft-{job['id']}")
        self._threads[(f"draft_{job['id']}", 0)] = thread
        thread.start()
        return self._draft_payload(job["id"])

    def _validate_okr_draft(self, data: dict, goal: dict) -> dict:
        metric_ids = {c["id"] for c in goal.get("checks") or [] if c.get("type") == "metric"}
        krs = data.get("krs")
        if not isinstance(krs, list) or not krs:
            raise ValueError("Agent 没有给出 KR 建议")
        out = []
        for item in krs:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip()
            if cid not in metric_ids:
                raise ValueError(f"{cid or '（空）'}: 不是这个目标的指标类 KR")
            title = str(item.get("title") or item.get("description") or "").strip()[:120]
            if not title:
                raise ValueError(f"{cid}: KR 名称不能为空")
            target = str(item.get("target") or "").strip()
            if target and not re.match(r"^(<=|>=|<|>|==)\s*-?\d+(?:\.\d+)?$", target):
                raise ValueError(f"{cid}: 目标值要写成 <= 9 这种比较式")
            out.append({
                "id": cid, "title": title, "target": target,
                "unit": str(item.get("unit") or "").strip()[:12],
                "guardrail": str(item.get("guardrail") or "").strip()[:300],
            })
        if not out:
            raise ValueError("Agent 没有给出可用的 KR 建议")
        return {"outcome": str(data.get("outcome") or "").strip()[:3000], "krs": out}

    def apply_okr_draft(self, goal_id: str, body: dict) -> dict:
        body = body or {}
        goal = self.store.load(goal_id)
        if goal is None:
            raise KeyError("目标不存在")
        draft = self._validate_okr_draft(
            body.get("draft") if isinstance(body.get("draft"), dict) else body, goal)
        # 0.22.12 起不再自动复制副本：就地改，旧轮次由 save() 清掉
        checks = []
        picked = {k["id"]: k for k in draft["krs"]}
        for c in goal.get("checks") or []:
            c2 = dict(c)
            item = picked.get(c2.get("id"))
            if item:
                c2["description"] = item["title"]
                if item["target"]:
                    c2["target"] = item["target"]
                c2["unit"] = item["unit"]
                c2["guardrail"] = item["guardrail"]
            checks.append(c2)
        payload = self.save(goal_id, {
            "title": goal.get("title"), "outcome": draft["outcome"] or goal.get("outcome"),
            "cwd": goal.get("cwd"), "checks": checks,
            "autoArchive": goal.get("autoArchive"),
        })
        info("goal_v3", "OKR 草稿已应用", goal=goal_id, cleared=payload.get("cleared_runs", 0))
        return {"goal": payload["goal"], "forked": False, "from": goal_id,
                "cleared_runs": payload.get("cleared_runs", 0)}

    def start_ledger_draft(self, goal_id: str) -> dict:
        goal = self.store.load(goal_id)
        if goal is None:
            raise KeyError("目标不存在")
        data = self.ledger(goal_id)
        recent = [(e.get("week"), e.get("action"), e.get("status"), e.get("evidence"))
                  for e in (data.get("entries") or [])][-8:]
        model = self.okr(goal_id)
        recent_lines = [f"- {w}｜{a}｜{s}｜证据 {e or '无'}" for (w, a, s, e) in recent]
        gaps = [f"- {r['id']}：{r.get('gap_text') or '—'}（{r.get('status')}）"
                for r in model.get("krs") or []]
        prompt = "\n".join([
            "你在给一个运维团队补「行动台账」的下一周行动建议。台账一行=一周一个动作，要能动一个具体的数。",
            "",
            *self._okr_lines(goal),
            "各 KR 现在离目标还差多少：", *gaps,
            "",
            "最近几周已经做过的事（不要重复）：",
            *(recent_lines or ["（台账还是空的）"]),
            "",
            "给出 3 条下一周可以落地的动作，只输出 JSON：",
            '{"actions":[{"action":"拆 top20 告警源，合并同类规则","kr":"C2","hypothesis":"2 周内日均 36 → 28 条","owner":"待指派","evidence":"合并后的规则清单 + 下一轮采集","metric":"待下一轮采集","blocker":""}]}',
            "要求：kr 必须是上面的指标 id；hypothesis 要写「做什么 → 哪个数动多少」并带具体数字区间；",
            "evidence 必须是别人能核对的产物（清单/提交/某一轮验收），不能写「已完成」；",
            "blocker 写卡在谁那儿，没有就留空；不要编造已经发生的数字。",
        ])
        job = self._draft_new("ledger", goal_id)
        validate = self._validate_ledger_draft
        thread = threading.Thread(target=self._draft_worker,
                                  args=(job["id"], goal, prompt, validate),
                                  daemon=True, name=f"goal-v3-ledger-draft-{job['id']}")
        self._threads[(f"draft_{job['id']}", 0)] = thread
        thread.start()
        return self._draft_payload(job["id"])

    def _validate_ledger_draft(self, data: dict) -> dict:
        actions = data.get("actions")
        if not isinstance(actions, list) or not actions:
            raise ValueError("Agent 没有给出行动建议")
        out = []
        for item in actions[:5]:
            if not isinstance(item, dict):
                continue
            action = str(item.get("action") or "").strip()
            if not action:
                continue
            out.append({
                "action": action[:400],
                "kr": str(item.get("kr") or "").strip()[:40],
                "hypothesis": str(item.get("hypothesis") or "").strip()[:400],
                "owner": str(item.get("owner") or "").strip()[:40],
                "evidence": str(item.get("evidence") or "").strip()[:400],
                "metric": str(item.get("metric") or "").strip()[:120],
                "blocker": str(item.get("blocker") or "").strip()[:200],
                "memo": str(item.get("memo") or "").strip()[:300],
            })
        if not out:
            raise ValueError("Agent 没有给出可用的行动建议")
        return {"actions": out}

    def start_verify(self, goal_id: str) -> dict:
        with self._lock:
            goal = self.store.load(goal_id)
            if goal is None:
                raise KeyError("目标不存在")
            if goal.get("status") in {"running", "verifying"}:
                raise ValueError("目标正在执行或验收，不能重复启动")
            if goal.get("status") != "executed":
                raise ValueError("只有已执行的目标可以验收")
            run_no = int(goal.get("run_no") or 0)
            run = self.store.read_run(goal_id, run_no)
            if run is None:
                raise ValueError("找不到本轮执行记录")
            run["status"] = "verifying"
            run["verify"] = {"status": "running", "verdict": "", "reason": ""}
            goal.update({"status": "verifying", "updated_at": clock.now_iso()})
            self.store.save_run(goal_id, run_no, run)
            self.store.save_goal(goal)
            thread = threading.Thread(target=self._verify_job, args=(goal_id, run_no),
                                      daemon=True, name=f"goal-v3-verify-{goal_id}-{run_no}")
            self._threads[(goal_id, run_no)] = thread
            thread.start()
            return self.store.payload(goal)

    def _verify_job(self, goal_id: str, run_no: int) -> None:
        run_dir = self.store.run_dir(goal_id, run_no)
        verify_path = self.store.verify_path(goal_id, run_no)
        evidence_path = self.store.evidence_path(goal_id, run_no)
        started = time.monotonic()
        proc = None
        n_checks = len((self.store.load(goal_id) or {}).get("checks") or [])
        runner = self.check_env()
        try:
            if runner["error"]:
                raise RuntimeError(runner["error"])
            proc = subprocess.run(
                [runner["python"], str(verify_path), str(evidence_path)],
                cwd=str(run_dir), capture_output=True, text=True,
                timeout=self.check_timeout * max(1, n_checks) + 60,
                env=runner["env"],
            )
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout or "验收脚本退出码非零").strip()[:500])
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            evidence = {
                "checks": [], "verdict": "not_met",
                "reason": f"验收脚本执行失败：{type(exc).__name__}: {exc}",
                "error": str(exc),
            }
            try:
                self.store._atomic_write(evidence_path, evidence)
            except OSError:
                pass
        with self._lock:
            current = self.store.load(goal_id)
            run = self.store.read_run(goal_id, run_no) or {}
            verdict = str(evidence.get("verdict") or "not_met")
            if verdict not in {"met", "not_met"}:
                verdict = "not_met"
            # 自动归档准入只在这里判一次：页面看到的「为什么没自动归档」
            # 就是同一段话，避免两处逻辑说不一样。
            eligible, why = can_auto_archive(current or {}, self.auto_archive,
                                             self.auto_archive_dirs)
            auto = verdict == "met" and eligible
            run.update({
                "status": "verified",
                "verify": {
                    "status": "done", "verdict": verdict,
                    "reason": str(evidence.get("reason") or ""),
                    "duration_sec": round(time.monotonic() - started, 1),
                    "checks": evidence.get("checks") or [],
                    "evidence": "evidence.json",
                    "script": "verify.py",
                    "stdout": (proc.stdout or "")[:2000] if proc else "",
                    "stderr": (proc.stderr or "")[:2000] if proc else "",
                    "auto_archive": {"eligible": bool(eligible),
                                     "reason": why, "applied": auto},
                },
            })
            self.store.save_run(goal_id, run_no, run)
            next_status = "awaiting_user" if verdict == "met" else "not_met"
            if current:
                if auto:
                    decided = clock.now_iso()
                    review = dict(run.get("review") or {})
                    review.update({
                        "status": "auto_approved", "verdict": "approved",
                        "user_note": "", "decided_at": decided,
                        "decided_with_report": bool(str(review.get("report") or "").strip()),
                        "decided_by": "auto", "auto_reason": why or "满足自动归档三闸",
                    })
                    run["review"] = review
                    run["status"] = "archived"
                    self.store.save_run(goal_id, run_no, run)
                    next_status = "archived"
                    current.update({
                        "status": "archived", "archived_at": decided,
                        "updated_at": decided,
                        "archive": {"run": run_no, "decided_at": decided,
                                    "user_note": "", "review_status": review["status"],
                                    "has_review_report": review["decided_with_report"],
                                    "decided_by": "auto",
                                    "reason": why or "满足自动归档三闸"},
                    })
                else:
                    current.update({"status": next_status, "updated_at": clock.now_iso()})
                self.store.save_goal(current)
                if auto:
                    info("goal_v3", "自动归档", goal=goal_id, run=run_no,
                         reason=why or "满足自动归档三闸")
            info("goal_v3", "验收完成", goal=goal_id, run=run_no,
                 verdict=verdict, next=next_status,
                 auto_archive=auto, blocked_by=why if verdict == "met" and not auto else "")

    # ---------- 可选 Agent 复核 + 用户拍板 ----------
    def _review_prompt(self, goal: dict, evidence: dict, run: dict) -> str:
        def cut(text: object, limit: int = 400) -> str:
            value = str(text or "").strip()
            return value[:limit] + ("…" if len(value) > limit else "")

        lines = [
            "你是一名独立复核员，不是执行者，也不是最终拍板人。",
            "脚本结果为 met 只是必要条件，不是归档理由。你的任务不是复述脚本，而是找脚本没覆盖的缺口。",
            "请只读复核：允许列目录、读取文件和只读检查命令；禁止修改或写入目标目录，禁止运行会改文件的命令。",
            "不要把执行者的自述当作证据；只以脚本证据和工作目录里的实际产物为准。",
            "",
            f"目标：{goal['title']}",
            f"说明：{goal['outcome']}",
            f"工作目录：{goal['cwd']}",
        ]
        feedback = run.get("feedback") or {}
        if str(feedback.get("note") or "").strip():
            lines += [
                "",
                "用户上一轮打回原因：",
                str(feedback["note"]).strip(),
                "复核时必须判断这条是否已落实，并引用页号、标题或原文片段。",
            ]
        lines += ["", "验收定义（用于判断脚本证据是否覆盖目标）："]
        for c in goal.get("checks") or []:
            lines.append(f"- {c.get('id')} [{c.get('type')}] {c.get('cmd')} 通过条件：{c.get('target')}")
        lines += ["", "脚本自动验收证据："]
        for c in evidence.get("checks") or []:
            lines.append(f"- {c.get('id')} [{c.get('status')}] {c.get('observed') or ''}")
            if c.get("stdout"):
                lines.append(f"  stdout: {cut(c.get('stdout'))}")
            if c.get("stderr"):
                lines.append(f"  stderr: {cut(c.get('stderr'))}")
        changes = run.get("changes") or []
        if changes:
            lines += ["", "脚本记录的交付变更："]
            for ch in changes[:20]:
                lines.append(f"- {ch.get('op')} {ch.get('path')} ({ch.get('source')})")
        lines += [
            "",
            "复核要求：",
            "1. 必须实际只读打开交付物，不能只复述 stdout；至少核对：文件能打开、目标要求的结构/数量/指定内容、用户打回原因是否落实、验收规则是否被改动。",
            "2. 每条核对项都要给出页号、标题或原文片段；没有实际核对就写“未核对”，不能猜。",
            "3. 结论只能三选一：建议归档 / 有风险 / 证据不足。证据不足时明确缺什么，不要硬下结论。",
            "4. 按五段输出：结论、已核对项、证据缺口、未覆盖风险、最小下一步。",
            "5. 纯文本，12 行以内，不要 JSON，不要代码块，不要寒暄。",
        ]
        return "\n".join(lines)

    def start_review(self, goal_id: str) -> dict:
        with self._lock:
            goal = self.store.load(goal_id)
            if goal is None:
                raise KeyError("目标不存在")
            if goal.get("status") not in {"awaiting_user", "met"}:
                raise ValueError("只有脚本验收通过、等待用户确认的目标可以发起 Agent 复核")
            run_no = int(goal.get("run_no") or 0)
            run = self.store.read_run(goal_id, run_no)
            if run is None:
                raise ValueError("找不到本轮执行记录")
            verify = run.get("verify") or {}
            if verify.get("verdict") != "met":
                raise ValueError("脚本验收尚未通过，不能发起 Agent 复核")
            review = dict(run.get("review") or {})
            review.update({
                "status": "running", "verdict": "", "report": "", "session": "",
                "requested_at": clock.now_iso(), "finished_at": "", "error": "",
            })
            run["review"] = review
            self.store.save_run(goal_id, run_no, run)
            goal.update({"status": "reviewing", "updated_at": clock.now_iso()})
            self.store.save_goal(goal)
            thread = threading.Thread(
                target=self._review_job, args=(goal_id, run_no, dict(goal), dict(run)),
                daemon=True, name=f"goal-v3-review-{goal_id}-{run_no}",
            )
            self._threads[(goal_id, run_no)] = thread
            thread.start()
            info("goal_v3", "发起 Agent 复核", goal=goal_id, run=run_no)
            return self.store.payload(goal)

    def _review_job(self, goal_id: str, run_no: int, goal: dict, run: dict) -> None:
        started = time.monotonic()
        run_dir = self.store.run_dir(goal_id, run_no)
        review = dict(run.get("review") or {})
        try:
            evidence = json.loads(self.store.evidence_path(goal_id, run_no).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            evidence = {"checks": [], "verdict": "met", "reason": "evidence.json 缺失"}
        prompt = self._review_prompt(goal, evidence, run)
        report = ""
        error_text = ""
        try:
            receipt = run_agent(
                self.agent_cfg, prompt, cwd=goal["cwd"],
                timeout=self.review_timeout,
                job_id=f"goalv3_review_{goal_id}_{run_no}",
                agent_type=str(goal.get("agentType") or "Code"),
                capture_session=True, allow_repair=False,
            )
            report = str(getattr(receipt, "output", "") or "").strip()[:MAX_OUTPUT]
            error_text = str(getattr(receipt, "error", "") or "")
            session = str(getattr(receipt, "session_id", "") or "").strip()
            ok = bool(getattr(receipt, "ok", False)) and not error_text and bool(report)
            if not ok and not error_text:
                error_text = "复核 Agent 未返回可用报告"
            review.update({
                "status": "done" if ok else "failed",
                "verdict": "", "report": report, "session": session,
                "finished_at": clock.now_iso(), "error": error_text,
                "duration_sec": round(time.monotonic() - started, 1),
            })
            if ok:
                self.store._atomic_write(run_dir / "review.md", report + "\n")
                info("goal_v3", "Agent 复核完成", goal=goal_id, run=run_no,
                     chars=len(report))
            else:
                warn("goal_v3", "Agent 复核失败", goal=goal_id, run=run_no,
                     error=error_text[:300])
        except Exception as exc:  # noqa: BLE001
            review.update({
                "status": "failed", "verdict": "", "report": report, "session": "",
                "finished_at": clock.now_iso(),
                "error": f"{type(exc).__name__}: {exc}",
                "duration_sec": round(time.monotonic() - started, 1),
            })
            error("goal_v3", "Agent 复核线程异常", goal=goal_id, run=run_no,
                  error=f"{type(exc).__name__}: {exc}")
        with self._lock:
            current_run = self.store.read_run(goal_id, run_no) or {}
            current_run["review"] = review
            self.store.save_run(goal_id, run_no, current_run)
            current = self.store.load(goal_id)
            if current:
                current.update({"status": "awaiting_user", "updated_at": clock.now_iso()})
                self.store.save_goal(current)

    @staticmethod
    def _note(body: dict) -> str:
        return str((body or {}).get("note") or "").strip()[:1000]

    def approve(self, goal_id: str, body: dict | None = None) -> dict:
        """用户拍板：脚本通过后由用户确认，才把目标归档。"""
        with self._lock:
            goal = self.store.load(goal_id)
            if goal is None:
                raise KeyError("目标不存在")
            if goal.get("status") not in {"awaiting_user", "met"}:
                raise ValueError("只有脚本验收通过、等待用户确认的目标可以归档")
            run_no = int(goal.get("run_no") or 0)
            run = self.store.read_run(goal_id, run_no)
            if run is None:
                raise ValueError("找不到本轮执行记录")
            if (run.get("verify") or {}).get("verdict") != "met":
                raise ValueError("脚本验收尚未通过，不能归档")
            review = dict(run.get("review") or {})
            note = self._note(body or {})
            review.update({
                "status": "approved", "verdict": "approved",
                "user_note": note, "decided_at": clock.now_iso(),
                "decided_with_report": bool(str(review.get("report") or "").strip()),
                "decided_by": "user",
            })
            run["review"] = review
            run["status"] = "archived"
            self.store.save_run(goal_id, run_no, run)
            goal.update({
                "status": "archived", "archived_at": clock.now_iso(),
                "updated_at": clock.now_iso(),
                "archive": {
                    "run": run_no, "decided_at": review["decided_at"],
                    "user_note": note, "review_status": review.get("status"),
                    "has_review_report": review.get("decided_with_report", False),
                    # 归档记录里钉住契约指纹：事后能核对当初批的是哪张契约
                    "contract": goal.get("contract") or GoalStore.contract_fingerprint(goal.get("checks")),
                },
            })
            self.store.save_goal(goal)
            info("goal_v3", "用户确认归档", goal=goal_id, run=run_no,
                 reviewed=review.get("decided_with_report", False))
            return self.store.payload(goal)

    def reject(self, goal_id: str, body: dict | None = None) -> dict:
        """用户拍板打回；脚本通过但用户不认可，保留证据并允许再跑。"""
        with self._lock:
            goal = self.store.load(goal_id)
            if goal is None:
                raise KeyError("目标不存在")
            if goal.get("status") not in {"awaiting_user", "met"}:
                # 自动归档给的是「免人工」不是「免复核」：事后发现不对，
                # 当事人必须还能打回，否则自动化就变成不可撤销的错误。
                auto_archived = (goal.get("status") == "archived"
                                 and (goal.get("archive") or {}).get("decided_by") == "auto")
                if not auto_archived:
                    raise ValueError("只有脚本验收通过、等待用户确认的目标可以打回")
            run_no = int(goal.get("run_no") or 0)
            run = self.store.read_run(goal_id, run_no)
            if run is None:
                raise ValueError("找不到本轮执行记录")
            note = self._note(body or {})
            if not note:
                raise ValueError("打回需要填写原因")
            review = dict(run.get("review") or {})
            review.update({
                "status": "rejected", "verdict": "rejected",
                "user_note": note, "decided_at": clock.now_iso(),
                "decided_with_report": bool(str(review.get("report") or "").strip()),
                "decided_by": "user",
            })
            run["review"] = review
            self.store.save_run(goal_id, run_no, run)
            goal.update({
                "status": "rejected", "rejected_at": clock.now_iso(),
                "updated_at": clock.now_iso(),
                "reject": {"run": run_no, "note": note, "decided_at": review["decided_at"]},
            })
            self.store.save_goal(goal)
            info("goal_v3", "用户打回", goal=goal_id, run=run_no)
            return self.store.payload(goal)


def _mtime_iso(path: Path) -> str:
    from datetime import datetime, timezone
    try:
        ts = path.stat().st_mtime
    except OSError:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
