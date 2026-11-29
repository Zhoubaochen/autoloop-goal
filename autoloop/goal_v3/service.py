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
from autoloop.agent import run_agent
from autoloop.deliverables import session_dir, session_turn_info
from autoloop.log import error, info, warn

from .store import GoalStore
from .verifier import generate_verify_script

MAX_OUTPUT = 12000
MAX_CHANGES = 40
MAX_PROCESS = 60
MAX_PROCESS_TEXT = 600
OP_LABEL = {"create": "新建", "modify": "修改", "delete": "删除", "move": "移动"}


class GoalV3Service:
    def __init__(self, root: Path | str, agent_cfg: dict | None = None,
                 agent_name: str = "", timeout: int = 3600):
        self.store = GoalStore(root)
        self.agent_cfg = dict(agent_cfg or {})
        self.agent_name = agent_name
        self.timeout = max(10, int(timeout or 3600))
        self.review_timeout = min(900, self.timeout)
        self._lock = threading.RLock()
        self._threads: dict[tuple[str, int], threading.Thread] = {}
        self._verify_lock = threading.Lock()
        self._check_jobs: dict[str, dict] = {}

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
        """只允许未运行过的目标改定义；已跑过的目标必须复制新目标。"""
        with self._lock:
            goal = self.store.load(goal_id)
            if goal is None:
                raise KeyError("目标不存在")
            if goal.get("run_no"):
                raise ValueError("已经执行过的目标不能改定义；请复制新目标")
            if goal.get("status") == "running":
                raise ValueError("目标正在执行，不能改定义")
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
            goal.update({"title": title, "outcome": outcome,
                         "cwd": str(p.resolve()), "checks": tmp,
                         "updated_at": clock.now_iso(), "status": "ready"})
            goal["snapshot"] = GoalStore.snapshot(goal)
            self.store._atomic_write(self.store.snapshot_path(goal_id), {
                "id": goal["id"], "title": goal["title"], "outcome": goal["outcome"],
                "cwd": goal["cwd"], "checks": goal["checks"],
                "snapshot": goal["snapshot"], "created_at": goal["created_at"],
            })
            self.store.save_goal(goal)
            return self.store.payload(goal)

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
                script = generate_verify_script(goal["checks"], goal["cwd"], timeout=120)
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
        try:
            receipt = run_agent(
                self.agent_cfg, prompt, cwd=goal["cwd"],
                timeout=self.timeout, job_id=f"goalv3_{goal_id}_{run_no}",
                agent_type=str(goal.get("agentType") or "Code"),
                capture_session=True, allow_repair=False,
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
            need_nonempty = any(word in target for word in ("非空", "不为空", ">0", "> 0"))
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
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=str(cwd), capture_output=True,
                text=True, timeout=30,
            )
            stdout = (proc.stdout or "")[:6000]
            stderr = (proc.stderr or "")[:6000]
            return {
                "ok": proc.returncode == 0, "kind": kind, "cmd": cmd, "target": target,
                "exit_code": proc.returncode, "stdout": stdout, "stderr": stderr,
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False, "kind": kind, "cmd": cmd, "target": target,
                "exit_code": -1, "stdout": (exc.stdout or "")[:6000] if isinstance(exc.stdout, str) else "",
                "stderr": "命令超时（>30s）",
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
        except OSError as exc:
            raise ValueError(f"命令启动失败：{exc}") from exc

    # ---------- 验收 ----------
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
        try:
            proc = subprocess.run(
                [sys.executable, str(verify_path), str(evidence_path)],
                cwd=str(run_dir), capture_output=True, text=True, timeout=300,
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
            run = self.store.read_run(goal_id, run_no) or {}
            verdict = str(evidence.get("verdict") or "not_met")
            if verdict not in {"met", "not_met"}:
                verdict = "not_met"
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
                },
            })
            self.store.save_run(goal_id, run_no, run)
            current = self.store.load(goal_id)
            if current:
                # 脚本 met 只是“可交人工拍板”，不是最终完成；只有用户确认才归档。
                next_status = "awaiting_user" if verdict == "met" else "not_met"
                current.update({"status": next_status, "updated_at": clock.now_iso()})
                self.store.save_goal(current)
            info("goal_v3", "验收完成", goal=goal_id, run=run_no,
                 verdict=verdict, next="awaiting_user" if verdict == "met" else "not_met")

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

