"""软件工厂的执行编排：工单 → 改动 → 分支提交（PR）→ 门禁 → 复核 → 合并。

三条环路（借鉴 Tessl 的描述，各自独立）：
1. 实现环：Agent 在仓库里改代码，改完由本模块提交到 factory/<工单>-<第N次> 分支
2. 门禁环：用 goal_v3 同一套 checks 生成独立的 verify.py，在仓库根跑，产出 evidence
3. 复核环：把 diff + 验收条件交给 Agent 复核，只接受结构化 verdict；复核打回就再跑一次实现
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from autoloop import clock
from autoloop.log import error, info, warn

from ..goal_v3.store import GoalStore
from ..goal_v3.verifier import generate_verify_script
from . import attach, gitops, history, impact, issues, sources
from .sources.base import person_name
from .store import FactoryStore

RUNNING_STATUS = {"implementing", "ci_running", "reviewing"}
# 排队等空闲槽位：已经点了开工，但机器同时在跑的轮次已经到了上限。
WAITING_STATUS = "waiting"
# 同时跑几轮默认 5，可在「系统」页的系统参数里调；上限 16 防止把机器拖死（每个轮次是一个命令行 Agent 进程）。
DEFAULT_MAX_RUNS = 5
MAX_RUNS_LIMIT = 16
# 心跳每隔多久写一次；超过这个秒数的轮次算「没人管了」，可以被巡检收掉
HEARTBEAT_SEC = 10
HEARTBEAT_FRESH_SEC = 60


MAX_PROMPT_DIFF = 20000
DEFAULT_BUDGET = 10

# 流水线阶段：前两段只出文档、必须人工复核；开发段自动带 Agent 代码复核；
# 测试段跑项目门禁脚本；文档保鲜段在测试通过后按本轮 diff 同步文档与注释；
# 合并段由人拍板。GATE_STAGES 里的阶段过了不自动往下走。
STAGES = ("analysis", "design", "dev", "test", "docs", "merge")
STAGE_LABEL = {
    "analysis": "需求分析", "design": "方案设计",
    "dev": "开发", "test": "测试", "docs": "文档保鲜", "merge": "合并",
}
GATE_STAGES = {"analysis", "design"}
# 测试段分两步：先出用例清单等人复核（gate 里用这个假阶段名），过了才让 Agent 照单执行
TEST_CASE_GATE = "test_cases"
MAX_CASES = 60
# 只出文档、不开分支的两段。文档保鲜段要真改文件，不能算进来。
DOC_STAGES = {"analysis", "design"}
DOC_FRESH_STAGE = "docs"
# 没配 docPaths 时，默认认为 docs/ 与 README 需要保鲜
DEFAULT_DOC_PATHS = ["docs", "README.md"]


def next_stage(stage: str) -> str:
    try:
        i = STAGES.index(stage)
    except ValueError:
        return "analysis"
    return STAGES[i + 1] if i + 1 < len(STAGES) else "merge"

# 合并被拦时的文案：code -> (一句话原因, 下一步)
MERGE_BLOCKERS = {
    "gate_failed": ("本轮门禁没过，没有可合并的提交", "先看这一轮的门禁输出改代码，再跑一轮"),
    "agent_review_rejected": ("这一轮的 Agent 复核没通过", "按复核意见改说明或代码，再跑一轮"),
    "round_superseded": ("可合并的提交已经被更新的一轮覆盖", "以最新一轮为准，看它是否通过"),
    "files_overlap": ("与还没合并的工单改了同一个文件", "先合其中一条，或让后一条在合并后的基线上重跑"),
    "repo_dirty": ("仓库有未提交改动", "在仓库里 git commit 或 git stash 后再合并"),
    "base_advanced": ("基线已经前进，这一轮不在最新基线上", "在这条工单上「再跑一轮」，让它在最新基线上重做"),
    "merge_not_author": ("你不是这单的作者，也不是 owner", "让作者或 owner 合并；需要你也能合就把角色提到 owner"),
    "merge_need_review": ("本项目要求他人复核，这单还没有他人批准", "让另一位成员在这一轮上点「批准」，或关掉项目的这个开关"),
    "approval_stale": ("批准绑在旧一轮上，已失效", "让复核人在最新一轮上重新批准"),
    "approval_by_author": ("作者自己批准不算", "让另一位成员批准"),
    "ticket_running": ("这一轮还在跑，不能合并", "先在页面上「强制终止」，或等这一轮结束再合并"),
    "timeline_pending": ("这批文件的近况还没算出来，门禁这一行不能空着",
                        "等十几秒再点一次合并（第一次要扫 git 历史，之后走缓存）"),
}


def _now() -> str:
    return clock.now_iso()


def _age_sec(iso: str) -> float:
    """从落盘的 ISO 时间算已经过了多少秒；算不出来就当 0。"""
    text = str(iso or "").strip()
    if not text:
        return 0.0
    try:
        from datetime import datetime
        return max(0.0, (datetime.now().astimezone() - datetime.fromisoformat(text)).total_seconds())
    except Exception:  # noqa: BLE001 - 只是估算时长，解析不出来不算错
        return 0.0


def _parse_json_object(raw: str) -> dict:
    """从 Agent 回复里抠出第一个 JSON 对象；抠不出来抛 ValueError。"""
    text = str(raw or "")
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        data = json.loads(text[start:i + 1])
                    except ValueError:
                        break
                    if isinstance(data, dict):
                        return data
                    break
        start = text.find("{", start + 1)
    raise ValueError("复核回复里没有可解析的 JSON")


class FactoryError(ValueError):
    """带机器码与下一步建议的错误，前端按 code 决定展示方式。

    继承 ValueError 是为了兼容早期调用方与测试对 ValueError 的断言。
    """

    def __init__(self, code: str, message: str, hint: str = "", status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.status = status

    def as_dict(self) -> dict:
        return {"code": self.code, "error": self.message, "hint": self.hint}


def _err(code: str, message: str, hint: str = "", status: int = 400) -> FactoryError:
    return FactoryError(code, message, hint, status)


def _normalise_source(value) -> str:
    """工单源名统一成小写并校验已注册；空值等于 gitee（老项目没有这个字段）。"""
    name = str(value or "").strip().lower() or "gitee"
    if name not in sources.names():
        raise _err("issue_source_unknown",
                   f"没有这个工单源：{name}",
                   "可用的是：" + "、".join(sources.names()))
    return name


def _source_key(name: str, repo: str) -> str:
    """一个项目能配多个源，每个源要有个稳定名字。

    key 由「源名 + 地址」算出来，不按顺序编号：改配置、调顺序都不会让老工单
    找不到自己的源（工单里记着这个 key）。
    """
    raw = f"{str(name or '').strip().lower()}|{str(repo or '').strip().lower()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def _normalise_sources(value) -> list:
    """项目的多源配置：`[{source, repo, token, label}]`，同一源可以配多条（比如两张表）。

    返回去重后的列表，每项带稳定 key；空列表表示没配过，读的时候回落到老字段。
    """
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    out, seen = [], set()
    for item in value:
        if not isinstance(item, dict):
            continue
        source = _normalise_source(item.get("source"))
        repo = str(item.get("repo") or "").strip()
        token = str(item.get("token") or "").strip()
        key = str(item.get("key") or "").strip() or _source_key(source, repo)
        if key in seen:
            continue
        seen.add(key)
        out.append({"key": key, "source": source, "repo": repo, "token": token,
                    "label": str(item.get("label") or "").strip()[:40]})
    return out


def _num(value, default: float = 0.0) -> float:
    """盘上的数字字段可能是人手改坏的字符串：算不动就当 0，别让统计整页 500。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _dict(value) -> dict:
    """ci/review/merge 这类字段被写成字符串时按空处理，别让 .get 抛 AttributeError。"""
    return value if isinstance(value, dict) else {}


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# git diff --stat 的尾巴长得像「 3 files changed, 40 insertions(+), 5 deletions(-)」，
# 少了某一段也照样能取到别的项。
_STAT_FILES = re.compile(r"(\d+)\s+file(?:\(s\)|s)?\s+changed")
_STAT_ADD = re.compile(r"(\d+)\s+insertions?\(\+\)")
_STAT_DEL = re.compile(r"(\d+)\s+deletions?\(-\)")


def _parse_diffstat(text) -> tuple[int, int, int]:
    """把 --stat 文本拆成 (文件数, 加行, 减行)；解析不出来都给 0。"""
    body = str(text or "")

    def grab(rx) -> int:
        hit = rx.search(body)
        return _int(hit.group(1)) if hit else 0

    return grab(_STAT_FILES), grab(_STAT_ADD), grab(_STAT_DEL)



def _split_patch(patch: str) -> list[str]:
    """按 git diff 的文件边界切段。"""
    if not patch.strip():
        return []
    out: list[str] = []
    chunk: list[str] = []
    for line in patch.splitlines(keepends=True):
        if line.startswith("diff --git ") and chunk:
            out.append("".join(chunk))
            chunk = []
        chunk.append(line)
    if chunk:
        out.append("".join(chunk))
    return out


def _patch_file(section: str) -> dict | None:
    """从一段补丁里取路径与增删行数。"""
    head = section.splitlines()[:1]
    if not head:
        return None
    match = re.match(r"diff --git a/(.+?) b/(.+)$", head[0])
    if not match:
        return None
    path = match.group(2).strip()
    add = sum(1 for line in section.splitlines()
              if line.startswith("+") and not line.startswith("+++"))
    dele = sum(1 for line in section.splitlines()
               if line.startswith("-") and not line.startswith("---"))
    if "new file mode" in section:
        status = "added"
    elif "deleted file mode" in section:
        status = "deleted"
    else:
        status = "modified"
    return {"path": path, "add": add, "del": dele, "status": status}


def _normalise_refs(raw) -> list[str]:
    """参考材料：仓库内的相对目录/文件。给了就默认不全量扫仓库，让 Agent 只读这些。"""
    out: list[str] = []
    if isinstance(raw, str):
        raw = [x for x in raw.replace("，", ",").split(",")]
    if not isinstance(raw, list):
        return out
    for item in raw:
        raw_path = str(item or "").strip().replace("\\", "/")
        # 绝对路径必须在这一步拦掉：先 strip("/") 会把 /etc/passwd 变成 etc/passwd
        if raw_path.startswith("/") or ":" in raw_path[:3]:
            continue
        path = raw_path.strip("/")
        if not path or len(path) > 200:
            continue
        if any(part in {"..", ""} for part in path.split("/")):
            continue
        if path not in out:
            out.append(path)
    return out[:20]


def _normalise_doc_paths(raw) -> list[str]:
    """文档保鲜目录：仓库内相对路径，规则同参考材料；空值回落到默认的 docs + README。"""
    return _normalise_refs(raw) or list(DEFAULT_DOC_PATHS)


def _normalise_workspaces(raw) -> list[dict]:
    """项目里的工程清单：脏数据一律丢掉，不让它进到页面上。"""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        raw_path = str(item.get("path") or "").strip().replace("\\", "/")
        if raw_path.startswith("/") or ":" in raw_path[:3]:
            continue
        path = raw_path.strip("/")
        if not path or path.startswith("..") or "/../" in path or ":" in path[:3]:
            continue
        if any(part in {"..", ""} for part in path.split("/")):
            continue
        checks = []
        for i, check in enumerate(item.get("checks") or [], 1):
            if not isinstance(check, dict):
                continue
            cmd = str(check.get("cmd") or "").strip()
            if not cmd:
                continue
            checks.append({"id": str(check.get("id") or f"C{i}"),
                           "type": str(check.get("type") or "command"),
                           "cmd": cmd,
                           "target": str(check.get("target") or "退出码 0")})
        out.append({
            "path": path,
            "name": str(item.get("name") or path.split("/")[-1])[:80],
            "kind": str(item.get("kind") or "unknown")[:20],
            "stack": str(item.get("stack") or "")[:20],
            "group": str(item.get("group") or "")[:120],
            "artifact": str(item.get("artifact") or "")[:120],
            "runCmd": str(item.get("runCmd") or "")[:500],
            "port": _int(item.get("port") or 0),
            "checks": checks,
            "dependsOn": [str(d) for d in (item.get("dependsOn") or []) if isinstance(d, str)],
            "source": str(item.get("source") or "user")[:10],
        })
    return out


# 本进程里「正在跑」的轮次。键是 (root, 项目, 工单) → 线程。
# 进程活着时线程也就活着；进程一死这张表跟着消失，正好用来判断盘上的
# implementing / running 是「真在跑」还是「上一进程留下的尸体」。
_LIVE_RUNS: dict[tuple[str, str, str], threading.Thread] = {}
# 人工「强制终止」用的取消开关，键与 _LIVE_RUNS 相同。
# 置位后该轮 Agent 进程连同子进程一起被收掉，这一轮作废。
_CANCEL: dict[tuple[str, str, str], threading.Event] = {}
# 取消开关跟着线程走：_agent() 里不用每次传参，本轮所有 Agent 调用都吃同一个开关
_TL = threading.local()


def artifacts_block(pid: str) -> str:
    """交付物纪律：成品文档落在项目 artifacts 目录，另附能点开的链接。

    放在这里而不是各个阶段里：工单有六段还带复核，每段抄一遍必然漏一处；而且
    提示词存档（_save_prompt）与实际发给 Agent 的必须是同一份，只有共用这个函数
    才能保证页面上看到的指令就是 Agent 收到的那份。

    读不出来就返回空串——交代不清交付物落在哪，比让整轮跑不起来要好。
    """
    pid = str(pid or "").strip()
    if not pid:
        return ""
    try:
        from . import artifacts as _art
        return "\n".join(_art.prompt_lines(pid)) + "\n\n"
    except Exception:  # noqa: BLE001 - artifacts 目录读不出来不该拖垮这一轮
        return ""


class FactoryService:
    def __init__(self, root: Path | str, agent_cfg: dict | None = None,
                 agent_name: str = "", timeout: int = 3600,
                 check_timeout: int = 300, python_venv: str = "",
                 agent_runner: Callable[..., Any] | None = None,
                 agents: dict | None = None, max_runs: int = 0):
        self.store = FactoryStore(root)
        self.max_runs = min(MAX_RUNS_LIMIT, max(1, _int(max_runs)) if max_runs else _int(DEFAULT_MAX_RUNS))
        self.agent_cfg = dict(agent_cfg or {})
        self.agent_name = agent_name or "mockagent"
        # 整张 Agent 表：项目可以指定用哪个 Agent（工厂默认取 home 的默认 Agent）
        self.agents = {str(k): dict(v or {}) for k, v in (agents or {}).items()}
        self.timeout = int(timeout or 3600)
        self.check_timeout = int(check_timeout or 300)
        self.python_venv = str(python_venv or "")
        self._runner = agent_runner
        self._lock = threading.RLock()
        self._threads: dict[tuple[str, str], threading.Thread] = {}
        try:
            self.recover_interrupted()
        except Exception as exc:  # noqa: BLE001 - 收拾残局失败不能挡住服务起来
            warn("factory", "重启巡检没跑完", error=f"{type(exc).__name__}: {exc}")

    # ---------------- 重启巡检 ----------------
    def _live(self, pid: str, tid: str) -> bool:
        thread = _LIVE_RUNS.get((str(self.store.root), pid, tid))
        return bool(thread and thread.is_alive())

    # ---------------- 心跳与跨进程取消 ----------------
    def _hb_path(self, pid: str, tid: str, n: int) -> Path:
        return self.store.attempt_dir(pid, tid, n) / "heartbeat.json"

    def _cancel_flag_path(self, pid: str, tid: str, n: int) -> Path:
        return self.store.attempt_dir(pid, tid, n) / "cancel.request"

    def _heartbeat(self, pid: str, tid: str, n: int, stage: str = "") -> None:
        """写一次心跳：别的进程/重启后的巡检靠它区分「真在跑」和「上一进程的尸检」。"""
        try:
            self.store.write_text(self._hb_path(pid, tid, n), json.dumps(
                {"at": _now(), "ts": time.time(), "pid": os.getpid(),
                 "stage": stage, "ticket": tid}, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001 - 心跳写失败不能影响这一轮
            warn("factory", "心跳写失败", ticket=tid, attempt=n,
                 detail=f"{type(exc).__name__}: {exc}")

    def heartbeat_age(self, pid: str, tid: str, n: int) -> float:
        """上次心跳距今多少秒；读不出来就是无穷大。"""
        try:
            data = json.loads(self._hb_path(pid, tid, n).read_text(encoding="utf-8"))
            return max(0.0, time.time() - float(data.get("ts") or 0))
        except (OSError, ValueError, TypeError):
            return float("inf")

    def _alive(self, pid: str, tid: str, n: int = 0, fresh: float = HEARTBEAT_FRESH_SEC) -> bool:
        """这一轮是不是还有活的执行者：本进程线程活着，或心跳还没过期。"""
        if self._live(pid, tid):
            return True
        return n > 0 and self.heartbeat_age(pid, tid, n) <= fresh

    def _cancel_requested(self, pid: str, tid: str, n: int) -> bool:
        try:
            return self._cancel_flag_path(pid, tid, n).is_file()
        except OSError:
            return False

    # ---------------- 并发槽位与排队 ----------------
    def _active_runs(self) -> int:
        """本服务里真在跑的轮次数（线程活着才算，不算盘上的状态）。"""
        root = str(self.store.root)
        return sum(1 for (r, _p, _t), th in list(_LIVE_RUNS.items())
                   if r == root and th.is_alive())

    def _project_busy(self, pid: str, tid: str = "") -> str:
        """这个项目里还有没有别的工单在跑（返回那条工单 id）。

        一个项目只有一份工作区：用户仓库原地，或唯一一份工作副本。两轮并行会互相
        把对方的分支 checkout 掉、把对方的改动 commit 走，所以项目维度必须串行。
        判活要连同心跳一起看——盘上写着 implementing 但心跳早断的，是上一进程的
        尸体，不能一直占着项目。
        """
        project = self.store.load_project(pid)
        me = self.store.load_ticket(pid, tid) if tid else None
        mine_own = self._own_work(project, me) if (project and me) else None
        if mine_own:
            # 自己有独立目录，谁的目录都不抢
            return ""
        for ticket in self.store.list_tickets(pid):
            other = str(ticket.get("id") or "")
            if not other or other == tid:
                continue
            # 对方用独立目录就不算抢工作区：各写各的
            if project and self._own_work(project, ticket):
                continue
            if str(ticket.get("status") or "") not in RUNNING_STATUS:
                continue
            n = _int(ticket.get("attempt") or 0)
            if self._alive(pid, other, n):
                return other
            # 活着这件事说不清时宁可放行：真卡住的是死轮次，巡检会收掉
        return ""


    def queue_rows(self) -> list[dict]:
        """排队队列：所有 waiting 的工单，按排进来的时间先来先跑。"""
        rows = []
        for project in self.store.list_projects():
            pid = str(project.get("id") or "")
            for ticket in self.store.list_tickets(pid):
                if ticket.get("status") != WAITING_STATUS:
                    continue
                wait = ticket.get("waiting") if isinstance(ticket.get("waiting"), dict) else {}
                rows.append({"project": pid, "ticket": str(ticket.get("id") or ""),
                             "title": str(ticket.get("title") or ""),
                             "at": str(wait.get("at") or ticket.get("updated_at") or ""),
                             "actor": str(wait.get("actor") or ""),
                             "note": str(wait.get("note") or "")})
        rows.sort(key=lambda x: (x["at"], x["project"], x["ticket"]))
        return rows

    def queue_positions(self) -> dict[tuple[str, str], int]:
        return {(r["project"], r["ticket"]): i + 1 for i, r in enumerate(self.queue_rows())}

    def _queue_ticket(self, pid: str, ticket: dict, actor: str, note: str,
                      kind: str = "cap") -> dict:
        """没空槽位：工单挂到队尾，盘上落 waiting，页面显示「排队中 第 N 位」。

        kind 说明为什么排：`cap` 是全局名额满了，`project` 是同一个项目还有单在跑
        （一个项目只有一份工作区）。页面按它换说法，不靠猜 note 里写了什么。
        """
        ticket["status"] = WAITING_STATUS
        ticket["waiting"] = {"at": _now(), "actor": actor, "note": note, "kind": kind}
        ticket["updated_at"] = _now()
        self.store.save_ticket(ticket)
        pos = self.queue_positions().get((pid, ticket.get("id") or ""), 0)
        active = self._active_runs()
        info("factory", "排队等槽位", project=pid, ticket=ticket.get("id"), position=pos,
             active=active, cap=self.max_runs, kind=kind)
        return {"ticket": ticket, "attempt": {}, "queued": True, "queue_pos": pos,
                "running": active, "cap": self.max_runs, "reason": note, "kind": kind}

    def _pop_queue(self, row: dict | None = None) -> dict | None:
        """取队头，并把它从队列里摘掉（状态先改成 queued，交给 start_attempt 正常开工）。"""
        rows = [row] if row else self.queue_rows()
        for item in rows:
            ticket = self.store.load_ticket(item["project"], item["ticket"])
            if not ticket or ticket.get("status") != WAITING_STATUS:
                continue
            ticket["status"] = "queued"
            ticket.pop("waiting", None)
            ticket["updated_at"] = _now()
            self.store.save_ticket(ticket)
            return item
        return None

    def dispatch_queue(self, actor: str = "factory") -> list[dict]:
        """有空槽位就把队头放出来跑；一轮跑完、被终止、或服务刚起来时都调一次。

        排队有两个维度，都得遵守：全局槽位（机器资源）、项目串行（每个项目只有
        一份工作区）。同项目后面排着的单不能插队，但也不能因为项目忙就把整个队列
        停住——所以这里逐条看，跳过项目忙的，接着看下一条。
        """
        started: list[dict] = []
        with self._lock:
            for row in self.queue_rows():
                if self._active_runs() >= self.max_runs:
                    break
                if self._project_busy(row["project"], row["ticket"]):
                    continue
                picked = self._pop_queue(row)
                if not picked:
                    continue
                try:
                    res = self.start_attempt(picked["project"], picked["ticket"],
                                             {"note": picked.get("note") or "排队轮到，自动开工"},
                                             actor=actor)
                except FactoryError as exc:
                    warn("factory", "排队的工单没开起来", project=picked["project"],
                         ticket=picked["ticket"], error=exc.message)
                    ticket = self.store.load_ticket(picked["project"], picked["ticket"])
                    if ticket:
                        ticket["status"] = "blocked"
                        ticket["blocked"] = f"排队轮到但没开起来：{exc.message}"
                        ticket["updated_at"] = _now()
                        self.store.save_ticket(ticket)
                    continue
                if res.get("queued"):
                    # 并发口径刚被别的线程用掉了：这一条重新挂回队里，别丢掉
                    continue
                started.append({"project": picked["project"], "ticket": picked["ticket"],
                                "attempt": (res.get("attempt") or {}).get("attempt")})
        return started


    def recover_interrupted(self) -> list[dict]:
        """服务重启后收拾上一进程留下的「跑到一半」工单。

        工单状态和 attempt 是落盘的，跑动本身只是内存里的线程；进程一死线程就没了，
        但盘上还写着 implementing / running。以前这种工单会永远卡住：页面一直显示
        「Agent 在改」，接口一律回 ticket_running，只能手改 JSON 才救得回来。
        这里把没有活线程的跑动状态降级成 blocked，attempt 收尾成 failed，页面就能
        直接点「再跑一轮」重来。
        """
        fixed: list[dict] = []
        for project in self.store.list_projects():
            pid = str(project.get("id") or "")
            if not pid:
                continue
            for ticket in self.store.list_tickets(pid):
                tid = str(ticket.get("id") or "")
                if not tid or ticket.get("status") not in RUNNING_STATUS:
                    continue
                if self._live(pid, tid):
                    continue  # 同进程里真在跑，别动它
                # 心跳还新鲜：多半是另一个进程（多 worker / 另一个服务实例）在跑，
                # 收掉它等于把人家正干的活判死。宁可不动，等它自己收尾。
                hb_n = _int(ticket.get("attempt") or 0)
                if hb_n and self.heartbeat_age(pid, tid, hb_n) <= HEARTBEAT_FRESH_SEC:
                    info("factory", "巡检跳过：有别的进程在跑", project=pid, ticket=tid,
                         attempt=hb_n)
                    continue
                try:
                    n = _int(ticket.get("attempt") or 0)
                    if not n:
                        # attempts 里可能是轮次号（int），也可能是完整的轮次对象
                        nums: list[int] = []
                        for a in ticket.get("attempts") or []:
                            if isinstance(a, dict):
                                nums.append(_int(a.get("attempt") or 0))
                            else:
                                nums.append(_int(a or 0))
                        n = max(nums) if nums else 0
                    attempt = self.store.read_attempt(pid, tid, n) if n else None
                    where = STAGE_LABEL.get(str(ticket.get("stage") or ""), "当前阶段")
                    reason = (f"服务重启，第 {n} 轮「{where}」被中断，这轮结果已丢失"
                              if n else "服务重启，工单被中断")
                except Exception as exc:  # noqa: BLE001 - 单条工单脏数据不能拖垮整轮巡检
                    warn("factory", "重启巡检：这条工单读不出来", project=pid, ticket=tid,
                         error=f"{type(exc).__name__}: {exc}")
                    continue
                try:
                    with self._lock:
                        ticket = self.store.load_ticket(pid, tid) or ticket
                        if attempt:
                            attempt["status"] = "failed"
                            attempt["ended_at"] = _now()
                            attempt["error"] = "服务重启时这轮还在跑，结果已丢失"
                            attempt["error_code"] = "service_restart"
                            attempt["error_hint"] = "服务重启时这轮还在跑；点「再跑一轮」重来"
                            if not attempt.get("duration_sec"):
                                attempt["duration_sec"] = round(_age_sec(attempt.get("started_at")), 1)
                            self.store.save_attempt(pid, tid, n, attempt)
                        ticket["status"] = "blocked"
                        ticket["blocked"] = reason
                        ticket["updated_at"] = _now()
                        self.store.save_ticket(ticket)
                except Exception as exc:  # noqa: BLE001 - 一条写不进去也要把剩下的收拾掉
                    warn("factory", "重启巡检：这条工单没改成", project=pid, ticket=tid,
                         error=f"{type(exc).__name__}: {exc}")
                    continue
                fixed.append({"project": pid, "ticket": tid, "attempt": n})
                warn("factory", "重启巡检：标记中断", project=pid, ticket=tid,
                     attempt=n, stage=str(ticket.get("stage") or ""))
        # 上一次进程里排着队的工单，重启后槽位是空的，接着往下跑
        try:
            started = self.dispatch_queue(actor="factory-restart")
            if started:
                info("factory", "重启后继续排队", started=len(started))
        except Exception as exc:  # noqa: BLE001
            warn("factory", "重启后队列没放出来", error=f"{type(exc).__name__}: {exc}")
        return fixed

    # ---------------- 成员 ----------------
    def list_users(self) -> list[dict]:
        return self.store.load_users()

    def save_users(self, users: list[dict]) -> list[dict]:
        clean: list[dict] = []
        seen: set[str] = set()
        for row in users or []:
            if not isinstance(row, dict):
                raise _err("user_invalid", "成员必须是对象", "每行写 id / name / email / role")
            uid = str(row.get("id") or "").strip()
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", uid):
                raise _err("user_invalid", f"成员 id「{uid}」不合法",
                           "用字母数字，允许 _ . -，长度 1–64")
            if uid in seen:
                raise _err("user_duplicated", f"成员 id「{uid}」重复", "同一个人只留一行")
            seen.add(uid)
            role = str(row.get("role") or "member").strip().lower()
            clean.append({
                "id": uid,
                "name": str(row.get("name") or uid).strip()[:40],
                "email": str(row.get("email") or "").strip()[:120],
                "role": role if role == "owner" else "member",
            })
        if not clean:
            raise _err("user_empty", "至少要留一个成员", "留一个 owner，否则没人能合并")
        if not any(u["role"] == "owner" for u in clean):
            clean[0]["role"] = "owner"
        return self.store.save_users(clean)

    def actor_info(self, actor: str) -> dict:
        actor = str(actor or "local").strip() or "local"
        for user in self.store.load_users():
            if user["id"] == actor:
                return user
        return {"id": actor, "name": actor, "email": "", "role": "member"}

    def is_owner(self, actor: str) -> bool:
        return self.actor_info(actor)["role"] == "owner"

    # ---------------- Agent 调用 ----------------
    def _stage_round(self, pid: str, tid: str, stage: str, n: int) -> int:
        """这一轮是「这个阶段」的第几轮。

        工单的 attempt 是全局流水号，拿去跟 Agent 说「第 N 次尝试」会让人以为
        是这一段重做了 N 遍——退回重做、跨阶段续跑都会让全局号虚高。
        """
        rows = [a for a in self.store.list_attempts(pid, tid)
                if str(a.get("stage") or "") == str(stage)
                and _int(a.get("attempt") or 0) <= int(n)]
        return len(rows) or 1

    def _save_prompt(self, pid: str, tid: str, n: int, label: str, prompt: str,
                     agent: str, cwd: str) -> None:
        """把实际发给 Agent 的提示词原样落盘，方便事后排查；失败不影响执行。"""
        prompt = artifacts_block(pid) + prompt   # 存档要和真正发出去的一致
        try:
            folder = self.store.attempt_dir(pid, tid, n) / "prompts"
            folder.mkdir(parents=True, exist_ok=True)
            name = "".join(ch for ch in str(label or "") if ch.isalnum() or ch in "_-") or "prompt"
            self.store.write_text(folder / f"{name}.md", prompt)
            index = folder / "index.json"
            rows: list = []
            if index.is_file():
                try:
                    rows = list(json.loads(index.read_text(encoding="utf-8")) or [])
                except ValueError:
                    rows = []
            rows = [r for r in rows if str(r.get("label") or "") != name]
            rows.append({"label": name, "at": clock.now_iso(), "agent": agent or "",
                         "cwd": cwd or "", "chars": len(prompt),
                         "bytes": len(prompt.encode("utf-8"))})
            self.store.write_text(index, json.dumps(rows, ensure_ascii=False, indent=2))
        except Exception as exc:  # noqa: BLE001 - 留证失败不能拖垮流水线
            warn("factory", "提示词留证失败", ticket=tid, attempt=n, label=label,
                 detail=str(exc)[:200])

    # ---------------- 工单附件 ----------------
    def ticket_attachments(self, pid: str, tid: str) -> dict:
        """这条工单带了哪些资料：磁盘实况，不做索引。"""
        if not self.store.load_ticket(pid, tid):
            raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后再选", 404)
        return {"dir": str(attach.folder(self.store, pid, tid)),
                "attachments": attach.listing(self.store, pid, tid)}

    def add_ticket_attachments(self, pid: str, tid: str, uploads: list,
                               actor: str = "local") -> dict:
        ticket = self.store.load_ticket(pid, tid)
        if not ticket:
            raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后再选", 404)
        if not uploads:
            raise _err("no_files", "没收到文件", "选好文件再点上传", 400)
        try:
            result = attach.save(self.store, pid, tid, uploads)
        except OSError as exc:
            raise _err("attach_write_failed", f"附件写盘失败：{exc}",
                       "检查系统盘空间和目录权限", 500) from exc
        if result["saved"]:
            info("factory", "工单收到附件", project=pid, ticket=tid,
                 files=result["saved"], actor=actor)
        return result

    def remove_ticket_attachment(self, pid: str, tid: str, name: str,
                                 actor: str = "local") -> dict:
        if not self.store.load_ticket(pid, tid):
            raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后再选", 404)
        if not str(name or "").strip():
            raise _err("no_files", "没说删哪个附件", "刷新列表后再删", 400)
        try:
            attach.remove(self.store, pid, tid, name)
        except FileNotFoundError as exc:
            raise _err("attach_missing", f"附件「{name}」不在了", "刷新列表后再看",
                       404) from exc
        except OSError as exc:
            raise _err("attach_write_failed", f"删除失败：{exc}", "过一会儿再试", 500) from exc
        return {"dir": str(attach.folder(self.store, pid, tid)),
                "attachments": attach.listing(self.store, pid, tid)}

    def _attach_note(self, pid: str, tid: str) -> str:
        """提示词尾部的附件事实；没附件就不加，异常也不拦执行。"""
        try:
            text = attach.note(self.store, pid, tid)
        except Exception as exc:  # noqa: BLE001 - 附件坏了不能拦执行
            warn("factory", "附件提示词生成失败", ticket=tid,
                 detail=f"{type(exc).__name__}: {exc}")
            return ""
        return ("\n\n" + text) if text else ""

    # 轮次目录里这些是运行态东西，不算「产物」，不给看
    _OUTPUT_SKIP = {"heartbeat.json", "cancel.request", "attempt.json"}
    _OUTPUT_MAX = 400_000

    def ticket_outputs(self, pid: str, tid: str, attempt: int = 0) -> dict:
        """回读每轮各阶段的产出物：分析/方案 Markdown、diff、测试脚本、证据、复核意见。

        以前这些只落在 attempts/<n>/ 里，页面上只有「看提示词」，跑完等于什么都看不见。
        """
        rounds = []
        for row in self.store.list_attempts(pid, tid):
            n = _int(row.get("attempt") or 0)
            if attempt and n != attempt:
                continue
            folder = self.store.attempt_dir(pid, tid, n)
            if not folder.is_dir():
                continue
            files = []
            for path in sorted(folder.iterdir()):
                if (not path.is_file() or path.name in self._OUTPUT_SKIP
                        or path.name.startswith(".")):
                    continue
                try:
                    raw = path.read_bytes()
                except OSError:
                    continue
                if b"\x00" in raw[:4096]:      # 二进制的不往页面上塞
                    continue
                text = raw.decode("utf-8", errors="replace")
                files.append({"name": path.name, "size": len(raw),
                              "text": text[:self._OUTPUT_MAX],
                              "truncated": len(text) > self._OUTPUT_MAX})
            if files:
                rounds.append({"attempt": n, "stage": str(row.get("stage") or ""),
                               "status": str(row.get("status") or ""),
                               "items": files})
        return {"outputs": rounds}

    # ---------------- 起服务：改完在这儿跑一下 ----------------
    # 进程只活在当前服务进程里（页面就是入口，重启就没了），满足「改完点开看看」，
    # 不做通用进程托管——那会退化成半个 IDE。
    _RUNS: dict[str, dict] = {}
    _RUNS_LOCK = threading.Lock()
    RUN_IDLE_SEC = 1800
    RUN_TAIL = 200

    @staticmethod
    def _port_free(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", int(port)))
            except OSError:
                return False
        return True

    @staticmethod
    def _port_open(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.4)
            return sock.connect_ex(("127.0.0.1", int(port))) == 0

    @staticmethod
    def _port_from_log(text: str, want: int) -> int:
        """从日志里认出进程真正监听的端口。

        端口是靠环境变量给的，但命令不一定会用（`python -m http.server` 就不看
        PORT）；日志里的端口才是真的，认出来才能给出能点开的地址。
        """
        pats = [r"Tomcat started on port\(s\)?:\s*(\d+)",
                r"Serving HTTP on \S+ port (\d+)",
                r"Listening on[^\n]*?:(\d+)",
                r"https?://[\w.]+:(\d+)",
                r"port[=: ](\d{2,5})"]
        for pat in pats:
            found = re.findall(pat, text)
            if found:
                port = _int(found[-1])
                if 1 < port < 65536:
                    return port
        return want

    def _run_dir(self, pid: str, tid: str) -> Path:
        return self.store.project_dir(pid) / "tickets" / str(tid) / "run"

    def _run_target(self, pid: str, tid: str) -> dict:
        """这条工单要起哪个服务：工单指定了工程就用它，没指定就挑第一个能起的。"""
        from . import workspaces as ws

        project = self.store.load_project(pid)
        ticket = self.store.load_ticket(pid, tid)
        if not project or not ticket:
            raise _err("ticket_missing", "工单不存在", "刷新列表后再试", 404)
        items = project.get("workspaces") or []
        item = self._ticket_ws(project, ticket) or ws.run_for(items, "")
        if not item or not item.get("runCmd"):
            raise _err("no_run_cmd", "这个工程没配启动命令，起不了服务",
                       "在项目设置里给工程补一条启动命令（比如 mvn spring-boot:run）")
        return {"project": project, "ticket": ticket, "ws": item,
                "cmd": str(item.get("runCmd") or ""), "port": _int(item.get("port"))}

    def run_start(self, pid: str, tid: str, actor: str = "local") -> dict:
        """起服务：端口被占就往后找，找到能用的再起。"""
        with self._RUNS_LOCK:
            cur = self._RUNS.get(f"{pid}/{tid}")
            if cur and cur["proc"].poll() is None:
                return self.run_status(pid, tid)
        target = self._run_target(pid, tid)
        if target["ticket"].get("status") in RUNNING_STATUS:
            raise _err("ticket_running", "这一轮还在跑，等它结束再起服务",
                       "Agent 正在改文件，这时候起的服务读到的是半截代码")
        repo = self._repo_for(target["project"], target["ticket"])
        base = target["port"] or 8080
        port = 0
        for delta in range(0, 31):
            if self._port_free(base + delta):
                port = base + delta
                break
        if not port:
            raise _err("port_busy", f"{base}–{base + 30} 都被占了",
                       "先停掉占端口的进程，或在项目设置里改这个工程的端口")
        folder = self._run_dir(pid, tid)
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "run.log"
        env = dict(os.environ)
        # 端口用环境变量传：Spring Boot 认 SERVER_PORT，Node 认 PORT
        env.update({"PORT": str(port), "SERVER_PORT": str(port)})
        kwargs = {}
        if os.name != "nt":
            kwargs["start_new_session"] = True   # 单独进程组，停的时候能连子进程一起收
        try:
            with open(log, "wb") as fh:
                fh.write(f"$ {target['cmd']}\n# cwd={repo} port={port}\n".encode("utf-8"))
                fh.flush()
                proc = subprocess.Popen(target["cmd"], shell=True, cwd=repo,
                                        stdout=fh, stderr=subprocess.STDOUT,
                                        env=env, **kwargs)
        except OSError as exc:
            raise _err("run_failed", f"起不来：{exc}",
                       "看这条启动命令能不能在终端里单独跑通") from exc
        with self._RUNS_LOCK:
            self._RUNS[f"{pid}/{tid}"] = {
                "proc": proc, "port": port, "log": str(log), "cmd": target["cmd"],
                "ws": target["ws"].get("path") or "", "started": time.time(),
                "seen": time.time(), "repo": repo}
        info("factory", "服务已启动", project=pid, ticket=tid, port=port)
        return self.run_status(pid, tid)

    def run_status(self, pid: str, tid: str) -> dict:
        """服务状态 + 日志尾巴。前端只轮询这一个接口，不重绘整页。"""
        key = f"{pid}/{tid}"
        target = None
        try:
            target = self._run_target(pid, tid)
        except Exception:  # noqa: BLE001  没配启动命令也要能看状态，不能炸页面
            target = None
        with self._RUNS_LOCK:
            cur = self._RUNS.get(key)
            if cur:
                cur["seen"] = time.time()
        if not cur:
            ws = (target or {}).get("ws") or {}
            return {"running": False, "none": True, "port": 0, "url": "", "log": "",
                    "cmd": (target or {}).get("cmd") or "",
                    "workspace": ws.get("path") or "",
                    "ready": bool(target), "err": ""}
        proc = cur["proc"]
        code = proc.poll()
        if code is None and time.time() - cur.get("seen", 0) > self.RUN_IDLE_SEC:
            self._stop_run(key, reason="idle")
            code = proc.poll()
        text = ""
        try:
            size = os.path.getsize(cur["log"])
            with open(cur["log"], "rb") as fh:
                fh.seek(max(0, size - 200_000))
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            pass
        lines = text.splitlines()[-self.RUN_TAIL:]
        port = int(cur["port"])
        running = code is None
        # 进程可能没按环境变量起，日志里说的端口才算数
        real = self._port_from_log(text, port)
        if real != port:
            port = real
            if running:
                cur["port"] = port
        return {"running": running, "exitCode": code, "port": port,
                "url": f"http://127.0.0.1:{port}" if running else "",
                "up": running and self._port_open(port),
                "cmd": cur["cmd"], "workspace": cur.get("ws") or "",
                "startedAt": int(cur.get("started") or 0), "ready": True,
                "lines": len(lines), "log": "\n".join(lines), "err": ""}

    def _stop_run(self, key: str, reason: str = "") -> bool:
        with self._RUNS_LOCK:
            cur = self._RUNS.pop(key, None)
        if not cur:
            return False
        proc = cur["proc"]
        if proc.poll() is not None:
            return True
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, timeout=10)
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                if os.name == "nt":
                    proc.kill()
                else:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                pass
        if reason:
            info("factory", "服务已停止", reason=reason, key=key)
        return True

    def run_stop(self, pid: str, tid: str, actor: str = "local") -> dict:
        self._stop_run(f"{pid}/{tid}", reason="manual")
        return self.run_status(pid, tid)

    # ---------------- 代码视图：不打开 IDE 也能看完改动 ----------------
    _CODE_MAX = 512 * 1024
    _SECRET_NAMES = {".env", ".env.local", ".npmrc", ".netrc", ".git-credentials"}

    def detect_workspaces(self, repo: str) -> dict:
        """读仓库认出工程清单。只读文件，不执行命令，不写盘。"""
        from . import workspaces as ws

        path = str(repo or "").strip()
        if not path:
            raise _err("repo_empty", "仓库路径不能为空", "先填仓库路径再识别")
        root = Path(path).expanduser()
        if not root.is_dir():
            raise _err("repo_missing", f"「{path}」不存在或不是目录",
                       "确认路径（要绝对路径）再试", 404)
        data = ws.detect(str(root))
        data["checks"] = ws.checks_for(data["workspaces"])
        return data

    # ---------------- 工单落在哪个工程 ----------------
    @staticmethod
    def _normalise_scope(project: dict, raw) -> str:
        """工单作用域：空 = 整个仓库；否则必须是项目工程表里已有的路径。

        不让工单随便写路径：写错了门禁会对着一个空目录跑，看起来「通过」。
        """
        from . import workspaces as ws

        path = str(raw or "").strip().replace("\\", "/").strip("/")
        if path in {"", "."}:
            return ""
        items = project.get("workspaces") or []
        if not items:
            raise _err("scope_needs_workspaces", "这个项目还没识别工程，不能只改某个工程",
                       "先在项目设置里点「识别工程」，再回来看这条工单")
        if not ws.find(items, path):
            raise _err("scope_unknown", f"工程「{path}」不在项目工程表里",
                       "从下拉里选一个已识别的工程，或选「整个仓库」")
        return path

    def _resolve_scope(self, project: dict, raw, text: str = "") -> tuple[str, bool]:
        """工单作用域：返回 (路径, 是否自动识别)。

        不传或传 auto 就按标题+说明自己认；认得准就直接收敛，认不准回整个仓库。
        没人愿意为了「只改一个工程」在表单里挑一遍——认出来才是默认体验。
        """
        from . import workspaces as ws

        value = str(raw or "").strip()
        if value in {"", "auto"}:
            guess = ws.infer_scope(project.get("workspaces") or [], text)
            return guess, bool(guess)
        return self._normalise_scope(project, value), False

    def _learn_scope(self, project: dict, ticket: dict, files: list) -> list:
        """从这一轮真的改了哪些文件反推工程，返回落在指定工程之外的文件。

        文字认不准时这是最硬的证据：改的文件全在一个工程里，就把范围定下来，
        下一轮门禁、起服务都只针对它。
        """
        items = project.get("workspaces") or []
        norm = [str(f).replace("\\", "/") for f in (files or [])]
        if not items or not norm:
            return []
        scope = str(ticket.get("scope") or "").strip()
        inside = lambda f, p: bool(p) and (f == p or f.startswith(p + "/"))  # noqa: E731
        if scope:
            return [f for f in norm if not inside(f, scope)]
        owners = set()
        for f in norm:
            best = ""
            for it in items:
                path = str(it.get("path") or "").strip("/")
                if inside(f, path) and len(path) > len(best):
                    best = path
            owners.add(best)
        if len(owners) == 1 and "" not in owners:
            only = owners.pop()
            ticket["scope"] = only
            ticket["scopeAuto"] = True
            with self._lock:
                self.store.save_ticket(ticket)
            info("factory", "按改动文件认出工程", project=project.get("id"), scope=only)
        return []

    @staticmethod
    def _ticket_ws(project: dict, ticket: dict) -> dict:
        from . import workspaces as ws

        return ws.find(project.get("workspaces") or [], ticket.get("scope") or "") or {}

    def _checks_for(self, project: dict, ticket: dict | None = None) -> list[dict]:
        """这条工单该跑哪些门禁：指定了工程就只跑那个工程（+依赖），否则用项目全量。"""
        from . import workspaces as ws

        scope = str((ticket or {}).get("scope") or "").strip()
        items = project.get("workspaces") or []
        if scope and items:
            scoped = ws.checks_for_scope(items, scope)
            if scoped:
                return scoped
        return project.get("checks") or []

    def _scope_block(self, project: dict, ticket: dict) -> str:
        """提示词里讲清「只动这个工程」：不说清，Agent 会顺手把别的服务也改了。"""
        scope = str(ticket.get("scope") or "").strip()
        if not scope:
            return ""
        item = self._ticket_ws(project, ticket)
        if not item:
            return ""
        deps = item.get("dependsOn") or []
        lines = [f"\n本次只改这一个工程：{scope}（{item.get('name') or ''} · {item.get('stack') or ''}）。",
                 f"只改这个目录里的文件；同仓其他工程、公共模块不要顺手改。"
                 f"确实必须动公共模块时，停下来在说明里写清改哪里、为什么，不要自己动手。"]
        if deps:
            lines.append(f"它依赖：{', '.join(deps)}（这些会被先装好，不需要你改）。")
        if item.get("runCmd"):
            port = item.get("port") or ""
            lines.append(f"本工程启动命令：{item['runCmd']}"
                         + (f"，端口 {port}。" if port else "。"))
        return "\n".join(lines) + "\n"

    def _pick_attempt_row(self, pid: str, tid: str, attempt: int) -> dict:
        rows = self.store.list_attempts(pid, tid)
        if not rows:
            raise _err("no_attempt", "这张工单还没跑过，没有代码可看", "先开工再来看", 404)
        if attempt:
            rows = [r for r in rows if _int(r.get("attempt")) == attempt]
            if not rows:
                raise _err("attempt_missing", f"没有第 {attempt} 轮", "刷新之后再试", 404)
        return rows[-1]

    def _view_repo(self, project: dict, ticket: dict) -> str:
        """看代码用的仓库：优先工单自己的副本，没有就退回基线仓。"""
        work = self._work_path(project, ticket)
        if gitops.is_repo(work):
            return work
        repo = str(project.get("repo") or "")
        if gitops.is_repo(repo):
            return repo
        raise _err("repo_missing", "仓库不可用，看不了代码",
                   "先在详情页点「复制」把工作副本建出来", 404)

    def _ticket_changed_files(self, pid: str, tid: str, attempt: int = 0) -> list[str]:
        """这张单真改过哪些文件：从最近一轮往回找第一个有改动的轮次。

        不能只看最后一轮——后面几轮常常是「方案设计」「门禁」这类没动代码的轮次，
        changes 是空的，照着最后一轮取会得出「这张单没改过文件」的错误结论。
        """
        try:
            rows = self.store.list_attempts(pid, tid) or []
        except Exception:  # noqa: BLE001
            return []
        if attempt:
            # 指定了轮次就优先那一轮；那一轮没动文件（合并轮、方案轮）就退回全单，
            # 否则「第 11 轮合并」这种最常被点开的轮次永远查不出东西
            picked = [r for r in rows if _int(r.get("attempt")) == attempt]
            files = [str(p) for r in picked for p in (r.get("changes") or [])
                     if isinstance(p, str)]
            if files:
                return files
        for row in reversed(rows):
            files = [str(p) for p in (row.get("changes") or []) if isinstance(p, str)]
            if files:
                return files
        return []

    def ticket_timeline(self, pid: str, tid: str = "", attempt: int = 0,
                        window: str = "", paths: list[str] | None = None) -> dict:
        """这条工单碰的路径的近况：最近改过什么、上一个稳定点在哪。

        合并前看它、出事故看它，都是同一份计算——不预建索引，现查 git。
        没传 paths 时取最近一轮真改过的文件；一轮都没有就直说没得追。
        """
        project = self.store.load_project(pid)
        if not project:
            raise _err("project_missing", "项目不存在", "刷新列表", 404)
        ticket = None
        if tid:
            ticket = self.store.load_ticket(pid, tid)
            if not ticket:
                raise _err("ticket_missing", "工单不存在", "刷新列表", 404)
        rel = [str(p) for p in (paths or []) if str(p).strip()]
        if not rel and ticket:
            rel = self._ticket_changed_files(pid, tid, attempt)
        rel = history.normalize_paths(rel)
        if not rel:
            return {"ok": True, "repo": "", "paths": [], "window": window or "30",
                    "autoWindow": False, "text": "这张单还没改过文件，没有可追溯的路径。",
                    "history": {}, "rollback": {}}
        repo = self._view_repo(project, ticket) if ticket else str(project.get("repo") or "")
        win = str(window or "").strip() or history.auto_window(rel)
        # 注意：history.timeline 命中缓存时返回的是同一个 dict，就地改 text 会
        # 让每次调用都往前再拼一遍（真机验收时确实叠出了三行同样的结论）。
        out = dict(history.timeline(repo, rel, window=win))
        out["autoWindow"] = not str(window or "").strip()
        # 影响面只做 import 级，和 git 历史拼在同一段文本里：门禁上是一行字，
        # 不是第二个入口。查不到就当没查到，不编。
        try:
            out["impact"] = impact.scan(repo, rel)
        except Exception as exc:  # 扫描出错不该让整条时间轴崩掉
            out["impact"] = {"ok": False, "summary": "", "error": str(exc)[:200]}
        impact_text = (out.get("impact") or {}).get("summary") or ""
        if impact_text:
            out["text"] = impact_text + "\n" + (out.get("text") or "")
        return out

    # ---- 时间轴的非阻塞版：冷启十几秒，不能让门禁卡和页面等它 ----
    _TL_BUSY: dict[tuple, Any] = {}

    def timeline_state(self, pid: str, tid: str = "", attempt: int = 0, window: str = "",
                       paths: list[str] | None = None, wait: float = 0) -> dict:
        """算过就直接给；没算过就起个后台线程，先回 pending。

        wait>0 表示最多等这么多秒（合并前的门禁会等一轮，人点合并本来就是
        有意的动作）；不要结果就 wait=0，页面和预检都走这条，先给骨架。
        """
        key = (pid, tid, int(attempt or 0), str(window or ""), tuple(paths or []))
        fut = self._TL_BUSY.get(key)
        if fut is None:
            import concurrent.futures as _cf

            # 表满先清一遍：算完的结果留着复用，但也不能无限长
            if len(self._TL_BUSY) >= 48:
                self._TL_BUSY.clear()
            # 用同一个线程池，别每次请求都新建一个（会漏线程）
            pool = getattr(self, "_TL_POOL", None)
            if pool is None:
                pool = _cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="tl")
                self._TL_POOL = pool
            fut = pool.submit(self.ticket_timeline, pid, tid, attempt, window, paths)
            self._TL_BUSY[key] = fut

        def _settle() -> dict:
            # 算完的结果留在表里（不 pop）：预检和页面会反复问同一批文件，
            # 每次重算一遍 git 就成了「每次都要等十几秒」。到 TTL 或表满再清。
            try:
                return {"ok": True, "pending": False, "result": fut.result(), "text": ""}
            except Exception as exc:  # 算不出来就说算不出来，别回一个空对象
                return {"ok": False, "pending": False,
                        "result": {"ok": False, "error": str(exc)[:300],
                                   "text": "这批文件的近况算不出来：%s" % str(exc)[:200]},
                        "text": "这批文件的近况算不出来：%s" % str(exc)[:200]}

        if fut.done():
            return _settle()
        if wait:
            try:
                fut.result(timeout=float(wait))
            except Exception:
                pass
            if fut.done():
                return _settle()
        return {"ok": True, "pending": True, "result": None,
                "text": "这批文件的近况还在算（冷启十几秒），算完自动出来。"}

    @staticmethod
    def _safe_path(raw: str) -> str:
        """只接受仓库内的相对路径：绝对路径、..、盘符、反斜杠一律拒。"""
        path = str(raw or "").strip().replace("\\", "/")
        if not path or path.startswith("/") or ":" in path[:3]:
            raise _err("path_invalid", "文件路径不合法", "传仓库内的相对路径", 400)
        parts = [p for p in path.split("/") if p not in {"", "."}]
        if any(p == ".." for p in parts) or not parts:
            raise _err("path_invalid", "文件路径不合法", "不能包含 ..", 400)
        return "/".join(parts)

    def ticket_tree(self, pid: str, tid: str, attempt: int = 0) -> dict:
        """这一轮改了哪些文件、每个文件增删多少行。数据来自落盘的 diff.patch。"""
        project = self.store.load_project(pid)
        ticket = self.store.load_ticket(pid, tid)
        if not project or not ticket:
            raise _err("ticket_missing", "工单不存在", "刷新列表", 404)
        row = self._pick_attempt_row(pid, tid, attempt)
        n = _int(row.get("attempt"))
        folder = self.store.attempt_dir(pid, tid, n)
        patch = ""
        try:
            patch = (folder / "diff.patch").read_text(encoding="utf-8", errors="replace")
        except OSError:
            patch = ""
        files = []
        for section in _split_patch(patch):
            info = _patch_file(section)
            if info:
                files.append(info)
        if not files:
            # 没有补丁（分析/设计段）就退回 attempt 里记的改动清单
            for path in row.get("changes") or []:
                if isinstance(path, str):
                    files.append({"path": path, "add": 0, "del": 0, "status": "modified"})
        return {"attempt": n, "stage": str(row.get("stage") or ""),
                "commit": str(row.get("commit") or ""),
                "stat": str(row.get("diffstat") or ""),
                "files": files}

    def ticket_diff(self, pid: str, tid: str, path: str, attempt: int = 0) -> dict:
        """单个文件的补丁片段。"""
        row = self._pick_attempt_row(pid, tid, attempt)
        n = _int(row.get("attempt"))
        clean = self._safe_path(path) if path else ""
        folder = self.store.attempt_dir(pid, tid, n)
        try:
            patch = (folder / "diff.patch").read_text(encoding="utf-8", errors="replace")
        except OSError:
            patch = ""
        if not patch:
            raise _err("no_patch", f"第 {n} 轮没有补丁（{row.get('stage')} 段）",
                       "文档段本来就不改代码", 404)
        if not clean:
            return {"attempt": n, "path": "", "text": patch[:200000],
                    "truncated": len(patch) > 200000}
        for section in _split_patch(patch):
            info = _patch_file(section)
            if info and info["path"] == clean:
                return {"attempt": n, "path": clean, "text": section,
                        "truncated": False, **info}
        raise _err("file_not_in_diff", f"这一轮没改过 {clean}", "看看左边的文件列表", 404)

    def ticket_file(self, pid: str, tid: str, path: str, attempt: int = 0) -> dict:
        """某个文件在该轮提交时的完整内容：diff 看不过瘾时能上下翻全文。"""
        project = self.store.load_project(pid)
        ticket = self.store.load_ticket(pid, tid)
        if not project or not ticket:
            raise _err("ticket_missing", "工单不存在", "刷新列表", 404)
        row = self._pick_attempt_row(pid, tid, attempt)
        n = _int(row.get("attempt"))
        clean = self._safe_path(path)
        commit = str(row.get("commit") or "")
        repo = self._view_repo(project, ticket)
        text = ""
        marker = "commit"
        if commit and gitops.commit_exists(repo, commit):
            proc = subprocess.run(["git", "-C", repo, "show", f"{commit}:{clean}"],
                                  capture_output=True, text=True, timeout=60,
                                  encoding="utf-8", errors="replace")
            if proc.returncode != 0:
                raise _err("file_missing", f"这次提交里没有 {clean}",
                           "文件可能被删了，或路径写错", 404)
            text = proc.stdout
        else:
            base = str(row.get("base_sha") or "")
            marker = "base"
            if not base:
                raise _err("no_commit", f"第 {n} 轮还没有提交", "等这一轮跑完再看", 404)
            proc = subprocess.run(["git", "-C", repo, "show", f"{base}:{clean}"],
                                  capture_output=True, text=True, timeout=60,
                                  encoding="utf-8", errors="replace")
            if proc.returncode != 0:
                raise _err("file_missing", f"基线里没有 {clean}", "路径写错了吧", 404)
            text = proc.stdout
        if "\x00" in text[:4096]:
            raise _err("binary_file", f"{clean} 是二进制文件", "二进制不预览", 415)
        if clean.split("/")[-1] in self._SECRET_NAMES:
            text = "\n".join(
                line.split("=")[0] + "=******" if "=" in line else line
                for line in text.splitlines())
        truncated = len(text) > self._CODE_MAX
        return {"attempt": n, "path": clean, "commit": commit, "ref": marker,
                "text": text[:self._CODE_MAX], "truncated": truncated,
                "lines": text[:self._CODE_MAX].count("\n") + 1}

    # ---------------- 内网分享 ----------------
    # 分享页只读、单一工单、靠随机 slug 当钥匙。撤下就是清掉 slug，旧链接立刻 404。
    SHARE_PATCH_MAX = 120 * 1024      # 单个文件补丁展示上限
    SHARE_TOTAL_MAX = 400 * 1024      # 整页补丁总量上限，超了就不再展开后面的

    def _share_index(self) -> dict:
        """slug → (pid, tid)。进程内缓存，撤下/新建时局部更新，找不到就重建一次。"""
        idx = getattr(self, "_share_map", None)
        return idx if isinstance(idx, dict) else {}

    def _share_rebuild(self) -> dict:
        idx: dict[str, tuple[str, str]] = {}
        for project in self.store.list_projects():
            pid = str(project.get("id") or "")
            if not pid:
                continue
            for ticket in self.store.list_tickets(pid):
                slug = str((ticket.get("share") or {}).get("slug") or "")
                if slug:
                    idx[slug] = (pid, str(ticket.get("id") or ""))
        self._share_map = idx
        return idx

    def _share_put(self, slug: str, pid: str, tid: str) -> None:
        idx = self._share_index()
        if not isinstance(getattr(self, "_share_map", None), dict):
            self._share_map = idx
        self._share_map[slug] = (pid, tid)

    def _share_drop(self, slug: str) -> None:
        idx = self._share_index()
        if isinstance(getattr(self, "_share_map", None), dict):
            self._share_map.pop(slug, None)

    def share_info(self, pid: str, tid: str) -> dict:
        ticket = self.store.load_ticket(pid, tid)
        if not ticket:
            raise _err("ticket_missing", "工单不存在", "刷新列表", 404)
        share = dict(ticket.get("share") or {})
        return {"on": bool(share.get("slug")), "slug": str(share.get("slug") or ""),
                "at": str(share.get("at") or "")}

    def share_enable(self, pid: str, tid: str) -> dict:
        """生成分享链接；已经有就原样返回，重复点是幂等的。"""
        ticket = self.store.load_ticket(pid, tid)
        if not ticket:
            raise _err("ticket_missing", "工单不存在", "刷新列表", 404)
        share = dict(ticket.get("share") or {})
        if not share.get("slug"):
            share = {"slug": secrets.token_urlsafe(9), "at": clock.now_iso()}
            ticket["share"] = share
            self.store.save_ticket(ticket)
            self._share_put(share["slug"], pid, tid)
        return {"on": True, "slug": share["slug"], "at": share.get("at", "")}

    def share_disable(self, pid: str, tid: str) -> dict:
        ticket = self.store.load_ticket(pid, tid)
        if not ticket:
            raise _err("ticket_missing", "工单不存在", "刷新列表", 404)
        old = dict(ticket.get("share") or {})
        if ticket.pop("share", None) is not None:
            self.store.save_ticket(ticket)
        if old.get("slug"):
            self._share_drop(old["slug"])
        return {"on": False}

    def share_payload(self, slug: str) -> dict:
        """按 slug 找工单并拼出分享页要的全部内容；找不到/已撤下都是 404。"""
        slug = str(slug or "").strip()
        if not slug:
            raise _err("share_missing", "分享链接不完整", "让同事把整条链接发过来", 404)
        hit = self._share_index().get(slug)
        if not hit:
            hit = self._share_rebuild().get(slug)
        if not hit:
            raise _err("share_gone", "这个分享页已经撤下了", "让同事在工单里重新生成一条", 404)
        pid, tid = hit
        project = self.store.load_project(pid)
        ticket = self.store.load_ticket(pid, tid)
        if not project or not ticket:
            raise _err("share_gone", "这个分享页已经撤下了", "让同事在工单里重新生成一条", 404)
        return self._share_build(project, ticket)

    def _share_build(self, project: dict, ticket: dict) -> dict:
        pid = str(project.get("id") or "")
        tid = str(ticket.get("id") or "")
        rows = self.store.list_attempts(pid, tid)
        # 取「最近一次真的改了代码」的那轮：最后一轮常常是测试/文档段，没有补丁，
        # 分享出去给同事看的时候光看到「没改代码」没有意义。
        patch, row = "", rows[-1] if rows else {}
        for cand in reversed(rows):
            n0 = _int(cand.get("attempt"))
            if not n0:
                continue
            try:
                text = (self.store.attempt_dir(pid, tid, n0) / "diff.patch").read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            if text.strip():
                patch, row = text, cand
                break
        last = row
        n = _int(last.get("attempt"))
        files: list[dict] = []
        budget = self.SHARE_TOTAL_MAX
        if n:
            for section in _split_patch(patch):
                info = _patch_file(section)
                if not info:
                    continue
                cut = min(self.SHARE_PATCH_MAX, max(0, budget))
                info["patch"] = section[:cut]
                info["truncated"] = len(section) > cut
                budget -= len(info["patch"])
                files.append(info)
            if not files:
                for path in last.get("changes") or []:
                    if isinstance(path, str):
                        files.append({"path": path, "add": 0, "del": 0,
                                      "status": "modified", "patch": "",
                                      "truncated": False})
        # 门禁结果取最近一次真跑过检查的轮次：改代码那轮可能还没跑门禁，
        # 而门禁一般在后一轮（测试段）落结果。
        ci_row = {}
        for cand in reversed(rows):
            if (cand.get("ci") or {}).get("checks"):
                ci_row = cand
                break
        ci = dict((ci_row or last).get("ci") or {})
        checks = [c for c in (ci.get("checks") or []) if isinstance(c, dict)]
        status = str(ticket.get("status") or "")
        return {
            "project": {"id": pid, "name": str(project.get("name") or pid),
                        "repo": str(project.get("repo") or "")},
            "ticket": {"id": tid, "title": str(ticket.get("title") or ""),
                       "brief": str(ticket.get("brief") or ""),
                       "acceptance": [str(x) for x in (ticket.get("acceptance") or [])],
                       "status": status,
                       "status_label": self._STATUS_LABEL.get(status, status or "未开工"),
                       "author": str(ticket.get("author") or ""),
                       "created_at": str(ticket.get("created_at") or ""),
                       "merge": dict(ticket.get("merge") or {})},
            "attempt": {"attempt": n, "stage": str(last.get("stage") or ""),
                        "commit": str(last.get("commit") or ""),
                        "branch": str(last.get("branch") or ""),
                        "base": str(last.get("base") or ""),
                        "started_at": str(last.get("started_at") or ""),
                        "ended_at": str(last.get("ended_at") or ""),
                        "duration_sec": last.get("duration_sec") or 0,
                        "rounds": len(rows)},
            "files": files,
            "checks": checks,
            "ci": {"status": str(ci.get("status") or ""),
                   "verdict": str(ci.get("verdict") or "")},
            "stat": {"files": len(files),
                     "add": sum(_int(f.get("add")) for f in files),
                     "del": sum(_int(f.get("del")) for f in files)},
            "at": str((ticket.get("share") or {}).get("at") or ""),
        }

    def ticket_gate_log(self, pid: str, tid: str, attempt: int = 0,
                        check: str = "") -> dict:
        """门禁的完整输出：卡片上只放一行观测，真要排查得能翻全文。"""
        row = self._pick_attempt_row(pid, tid, attempt)
        n = _int(row.get("attempt"))
        folder = self.store.attempt_dir(pid, tid, n)
        text, source = "", ""
        # 重跑过的话，这一条的旧日志已经过时了：直接给重跑那份，
        # 否则点完「重跑」再打开日志，看到的还是上一轮的结果，像是没生效。
        if check:
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(check))
            fresh = folder / "rerun" / f"{safe}.log"
            if fresh.is_file():
                body = fresh.read_text(encoding="utf-8", errors="replace")
                status = ""
                for row_ci in ((row.get("ci") or {}).get("checks") or []):
                    if str(row_ci.get("id")) == str(check):
                        status = str(row_ci.get("status") or "")
                        break
                return {"attempt": n, "check": check, "source": "rerun",
                        "sections": [{"id": str(check), "status": status}],
                        "text": body[:400_000], "truncated": len(body) > 400_000}
        for name in ("checks.log", "verify.log"):
            try:
                text = (folder / name).read_text(encoding="utf-8", errors="replace")
                source = name
                break
            except OSError:
                continue
        if not text:
            raise _err("no_gate_log", f"第 {n} 轮没有门禁日志",
                       "这一轮没跑门禁，或门禁还没结束", 404)
        sections = []
        cur = None
        for line in text.splitlines(True):
            if line.startswith("===== "):
                head = line[6:].strip().split()
                cid = head[0] if head else "?"
                status = head[1] if len(head) > 1 else ""
                cur = {"id": cid, "status": status, "body": ""}
                sections.append(cur)
            if cur is not None:
                cur["body"] += line
            elif not sections:
                sections.append({"id": "", "status": "", "body": line})
        picked = [s for s in sections if s["id"] == check] if check else sections
        body = "".join(s["body"] for s in picked) if check else text
        limit = 400_000
        return {"attempt": n, "check": check, "source": source,
                "sections": [{"id": s["id"], "status": s["status"]} for s in sections if s["id"]],
                "text": body[:limit], "truncated": len(body) > limit}

    def rerun_check(self, pid: str, tid: str, check_id: str, attempt: int = 0,
                    actor: str = "local") -> dict:
        """只重跑一条门禁检查：改一个文件不用再从头跑一整轮。

        跑的是当前工作副本里的代码，结果直接回写到这一轮的门禁表——真变红了就是变红了，
        不能只在日志里留个记录、表上还显示旧的 pass。
        """
        project = self.store.load_project(pid)
        ticket = self.store.load_ticket(pid, tid)
        if not project or not ticket:
            raise _err("ticket_missing", "项目或工单不存在", "刷新列表后再试", 404)
        if ticket.get("status") in RUNNING_STATUS:
            raise _err("ticket_running", "这一轮还在跑，等它结束再单独跑检查",
                       "Agent 正在写文件，现在跑出来的是半截代码")
        cid = str(check_id or "").strip()
        if not cid:
            raise _err("check_empty", "没说重跑哪一条检查", "从门禁表里点")
        row = self._pick_attempt_row(pid, tid, attempt)
        n = _int(row.get("attempt"))
        checks = self._checks_for(project, ticket)
        target = next((c for c in checks if str(c.get("id")) == cid), None)
        if not target or not target.get("cmd"):
            raise _err("check_missing", f"第 {n} 轮没有编号为 {cid} 的检查",
                       "刷新页面，按当前工程的作用域重新看门禁表", 404)
        repo = self._view_repo(project, ticket)
        cmd = str(target["cmd"])
        started = time.monotonic()
        try:
            proc = subprocess.run(cmd, shell=True, cwd=repo, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace",
                                  timeout=self.check_timeout)
            code = proc.returncode
            out = (proc.stdout or "") + (proc.stderr or "")
        except subprocess.TimeoutExpired as exc:
            code = -1
            out = ((exc.stdout or "") if isinstance(exc.stdout, str) else "") + \
                  ((exc.stderr or "") if isinstance(exc.stderr, str) else "")
            out += f"\n重跑超时（>{self.check_timeout}s）"
        except OSError as exc:
            raise _err("check_run_failed", f"命令起不来：{exc}",
                       "确认这条检查能在终端里单独跑通") from exc
        duration = round(time.monotonic() - started, 1)
        status = "pass" if code == 0 else "fail"
        folder = self.store.attempt_dir(pid, tid, n)
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", cid)
        self.store.write_text(folder / "rerun" / f"{safe}.log",
                              f"$ {cmd}\n# cwd={repo} exit={code} {duration}s\n"
                              + out[-2_000_000:])
        with self._lock:
            fresh = self.store.read_attempt(pid, tid, n) or {}
            ci = dict(fresh.get("ci") or {})
            rows = [dict(r) for r in (ci.get("checks") or [])]
            hit = next((r for r in rows if str(r.get("id")) == cid), None)
            # 没有输出的检查（test -f、grep -q 这类）以前会把 observed 洗成空，
            # 表上就只剩一个红色状态、看不到到底怎么判的；退回退出码口径。
            lines = [x for x in (out or "").strip().splitlines() if x.strip()]
            observed = lines[-1].strip()[:200] if lines else f"退出码 {code}"
            if hit is None:
                rows.append({"id": cid, "status": status, "observed": observed})
            else:
                hit["status"] = status
                hit["observed"] = observed
            ci["checks"] = rows
            failed = [r["id"] for r in rows if r.get("status") != "pass"]
            ci["status"] = "pass" if rows and not failed else "fail"
            if failed:
                ci["verdict"] = "重跑未通过: " + ", ".join(failed)
            else:
                ci["verdict"] = f"{len(rows)} 条检查全部通过"
            ci["rerunAt"] = _now()
            fresh["ci"] = ci
            runs = list(fresh.get("reruns") or [])
            runs.append({"id": cid, "status": status, "exitCode": code,
                         "duration": duration, "at": _now(), "by": actor})
            fresh["reruns"] = runs[-20:]
            self.store.save_attempt(pid, tid, n, fresh)
            # 门禁状态跟工单状态不能各说各的：重跑把它跑红了，工单就不能还挂着「可合并」
            # （合并接口本身也会拦，但看板和详情页会先把人骗过去）。
            live = self.store.load_ticket(pid, tid) or {}
            tstatus = str(live.get("status") or "")
            if failed and tstatus == "ready_to_merge":
                live["status"] = "gate_failed"
                self.store.save_ticket(live)
            elif not failed and tstatus == "gate_failed":
                live["status"] = "ready_to_merge"
                self.store.save_ticket(live)
        info("factory", "单条检查已重跑", project=pid, ticket=tid, attempt=n,
             check=cid, status=status)
        return {"attempt": n, "check": cid, "status": status, "exitCode": code,
                "duration": duration, "output": out[-4000:],
                "ci": ci}

    def ticket_prompts(self, pid: str, tid: str, attempt: int = 0) -> dict:
        """回读每轮发给 Agent 的提示词；attempt=0 表示全部轮次。"""
        rounds = []
        for row in self.store.list_attempts(pid, tid):
            n = _int(row.get("attempt") or 0)
            if attempt and n != attempt:
                continue
            folder = self.store.attempt_dir(pid, tid, n) / "prompts"
            if not folder.is_dir():
                continue
            meta: dict = {}
            index = folder / "index.json"
            if index.is_file():
                try:
                    meta = {str(r.get("label") or ""): r
                            for r in (json.loads(index.read_text(encoding="utf-8")) or [])}
                except ValueError:
                    meta = {}
            items = []
            for path in sorted(folder.glob("*.md")):
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                info = dict(meta.get(path.stem) or {})
                info.pop("label", None)
                info.update({"label": path.stem, "text": text[:200000]})
                items.append(info)
            if items:
                rounds.append({"attempt": n, "stage": str(row.get("stage") or ""),
                               "status": str(row.get("status") or ""), "items": items})
        return {"prompts": rounds}

    def _agent(self, prompt: str, cwd: str, job_id: str, agent: str = "",
               timeout: int = 0, on_line=None, extra_env: dict | None = None,
               session_id: str = "", with_memory: bool = True) -> dict:
        # 这一轮挂的是哪张工单/哪次执行：审计里「调 Agent」那条要能对回到具体对象
        from .. import audit
        _tags = {"job": job_id}
        if "via" not in audit.tags_now():
            _tags["via"] = "factory"
        audit.tag(**_tags)
        cancel = getattr(_TL, "cancel", None)
        # 工单说明/验收条件里 @ 的外部对象、点的 skill：这一轮开跑前展开一次，
        # 后续每个阶段的 Agent 调用都带着同一份现场（同一轮里对象不该漂）。
        block = getattr(_TL, "ref_block", "")
        if block:
            prompt = block + "\n\n" + prompt
        ref_env = getattr(_TL, "ref_env", None)
        if ref_env:
            extra_env = {**(extra_env or {}), **ref_env}
        # 交付物纪律：这一轮产出的成品文档（报告、表格、可视化单页）要落在项目
        # 的 artifacts 目录，不能散在工作区某个临时位置——散出去人回头就找不着了。
        # 放在这个唯一出口而不是各个阶段里，是因为阶段有六段还带复核，每段抄一遍
        # 必然漏；项目号挂在 _TL 上，调用点一个都不用改。
        prompt = artifacts_block(getattr(_TL, "artifacts_pid", "")) + prompt
        if self._runner is not None:
            try:
                res = self._runner(prompt, cwd, job_id, cancel=cancel)
            except TypeError:
                res = self._runner(prompt, cwd, job_id)
            return dict(res or {})
        cfg = self.agents.get(agent) or self.agent_cfg
        from ..agent import run_agent  # 延迟导入，测试可以换成假 runner
        receipt = run_agent(cfg, prompt, cwd=cwd, timeout=int(timeout or self.timeout),
                            job_id=job_id, agent_type="Code",
                            cancel=cancel, extra_env=extra_env,
                            capture_session=True, session_id=session_id or "",
                            allow_repair=False,
                            on_line=on_line, with_memory=with_memory)
        return {
            "ok": bool(getattr(receipt, "ok", False)),
            "output": str(getattr(receipt, "output", "") or ""),
            "error": str(getattr(receipt, "error", "") or ""),
            "session": str(getattr(receipt, "session_id", "") or ""),
        }

    def _python(self) -> str:
        raw = str(self.python_venv or "").strip()
        if not raw:
            return "python"
        # 系统参数里的 pythonVenv 是「虚拟环境目录」，不是可执行文件；两种都接受
        folder = Path(raw)
        if folder.is_dir():
            for rel in ("Scripts/python.exe", "Scripts/python", "bin/python", "bin/python3"):
                candidate = folder / rel
                if candidate.exists():
                    return str(candidate)
            return "python"
        return raw

    # ---------------- 项目 ----------------
    def create_project(self, body: dict, actor: str = "local") -> dict:
        pid = str(body.get("id") or "").strip()
        self.store.project_dir(pid)
        if self.store.load_project(pid):
            raise _err("project_exists", f"项目 id「{pid}」已存在",
                       "换一个 id，或直接编辑已有项目", 409)
        name = str(body.get("name") or "").strip() or pid
        repo = str(body.get("repo") or "").strip()
        if not repo:
            raise _err("repo_empty", "仓库路径不能为空",
                       "填一个绝对路径，例如 C:\\work\\my-repo 或 /srv/my-repo")
        if not gitops.is_repo(repo):
            raise _err("repo_invalid", f"「{repo}」不是 git 仓库",
                       "先在那个目录 git init 并至少提交一次，再回来登记")
        repo_abs = str(Path(repo).expanduser().resolve())
        base = str(body.get("baseBranch") or "").strip() or gitops.current_branch(repo_abs)
        checks = GoalStore.normalise_checks(body.get("checks")) if body.get("checks") else []
        workspaces = _normalise_workspaces(body.get("workspaces"))
        refs = _normalise_refs(body.get("refPaths"))
        ref_note = str(body.get("refNote") or "").strip()[:4000]
        agent = str(body.get("agent") or "").strip()
        if agent and agent not in self.agents and agent != self.agent_name:
            raise _err("agent_unknown", f"没有这个 Agent：{agent}",
                       f"可用的是：{', '.join(sorted(self.agents)) or self.agent_name}")
        review_agent = str(body.get("reviewAgent") or "").strip()
        if review_agent and review_agent not in self.agents and review_agent != self.agent_name:
            raise _err("agent_unknown", f"没有这个复核 Agent：{review_agent}",
                       "复核 Agent 要在系统里配过；留空表示跟实现用同一个")
        now = _now()
        # 多源配置：新前端提交 issueSources；老前端只提交单源三个字段，这里统一成一条
        src_rows = _normalise_sources(body.get("issueSources"))
        if not src_rows and (body.get("issueRepo") or body.get("issueSource") or body.get("issueToken")):
            src_rows = _normalise_sources([{"source": body.get("issueSource"),
                                            "repo": body.get("issueRepo"),
                                            "token": body.get("issueToken")}])
        project = {
            "id": pid, "name": name, "repo": repo_abs, "baseBranch": base,
            "checks": checks,
            "workspaces": workspaces,
            "refPaths": refs, "refNote": ref_note,
            # 文档保鲜段只允许改这些目录/文件；空值回落到 docs + README
            "docPaths": _normalise_doc_paths(body.get("docPaths")),
            # requireReview 是「Agent 复核」（机器复核），requireHumanReview 是「他人复核」（第二个人）
            "requireReview": bool(body.get("requireReview", True)),
            "requireHumanReview": bool(body.get("requireHumanReview", False)),
            "owner": actor,
            "agent": agent,
            "reviewAgent": review_agent,
            # 默认在工作副本里干活：直接动用户仓库的话，任何未提交改动都会把工单卡死在
            # repo_dirty，而且工厂的 checkout/commit 会跟用户自己的操作打架。
            "workCopy": bool(body.get("workCopy", True)),
            # 一个项目能配多个工单源；单源的老字段留着，agent 提示词和老脚本还在读
            "issueSources": src_rows,
            "issueRepo": src_rows[0]["repo"] if src_rows else "",
            "issueSource": src_rows[0]["source"] if src_rows else "gitee",
            "issueToken": src_rows[0]["token"] if src_rows else "",
            # 待你处理的工单推到哪个会话；空 = 不推
            "notifyChat": str(body.get("notifyChat") or "").strip(),
            "created_at": now, "updated_at": now,
        }
        return self.store.save_project(project)

    def update_project(self, pid: str, body: dict) -> dict:
        """改项目配置；仓库与基线在跑动期间不许改，避免半路换轨道。"""
        project = self.store.load_project(pid)
        if not project:
            raise _err("project_missing", f"项目「{pid}」不存在", "刷新列表后再选", 404)
        running = [t["id"] for t in self.store.list_tickets(pid)
                   if t.get("status") in {"implementing", "ci_running", "reviewing"}]
        agent = str(body.get("agent") or "").strip()
        if agent and agent not in self.agents and agent != self.agent_name:
            raise _err("agent_unknown", f"没有这个 Agent：{agent}",
                       f"可用的是：{', '.join(sorted(self.agents)) or self.agent_name}")
        patch: dict = {}
        if "name" in body:
            patch["name"] = str(body.get("name") or "").strip() or pid
        if "repo" in body:
            repo = str(body.get("repo") or "").strip()
            if running:
                raise _err("project_running", "有工单正在跑，不能换仓库",
                           f"等这些工单结束再改：{', '.join(running)}")
            if not repo:
                raise _err("repo_empty", "仓库路径不能为空", "填一个绝对路径")
            if not gitops.is_repo(repo):
                raise _err("repo_invalid", f"「{repo}」不是 git 仓库", "先 git init 并提交一次")
            patch["repo"] = str(Path(repo).expanduser().resolve())
        if "baseBranch" in body:
            if running:
                raise _err("project_running", "有工单正在跑，不能换基线分支",
                           f"等这些工单结束再改：{', '.join(running)}")
            base = str(body.get("baseBranch") or "").strip()
            patch["baseBranch"] = base or gitops.current_branch(patch.get("repo") or project["repo"])
        if "requireReview" in body:
            patch["requireReview"] = bool(body.get("requireReview"))
        if "requireHumanReview" in body:
            # 只影响之后的合并判定，不改写已经发生的批准记录
            patch["requireHumanReview"] = bool(body.get("requireHumanReview"))
        if "agent" in body:
            patch["agent"] = agent
        if "reviewAgent" in body:
            review_agent = str(body.get("reviewAgent") or "").strip()
            if review_agent and review_agent not in self.agents and review_agent != self.agent_name:
                raise _err("agent_unknown", f"没有这个复核 Agent：{review_agent}",
                           "复核 Agent 要在系统里配过；留空表示跟实现用同一个")
            patch["reviewAgent"] = review_agent
        if any(k in body for k in ("issueSources", "issueSource", "issueRepo", "issueToken")):
            if "issueSources" in body:
                rows = _normalise_sources(body.get("issueSources"))
            else:
                # 老前端只改单源三个字段：当成「只留这一条」处理
                rows = _normalise_sources([{"source": body.get("issueSource"),
                                            "repo": body.get("issueRepo"),
                                            "token": body.get("issueToken")}])
            patch["issueSources"] = rows
            patch["issueSource"] = rows[0]["source"] if rows else "gitee"
            patch["issueRepo"] = rows[0]["repo"] if rows else ""
            patch["issueToken"] = rows[0]["token"] if rows else ""
        if "workCopy" in body:
            if running:
                raise _err("project_running", "有工单正在跑，不能切工作副本",
                           f"等这些工单结束再改：{', '.join(running)}")
            patch["workCopy"] = bool(body.get("workCopy"))
        if "checks" in body:
            raw = body.get("checks") or []
            patch["checks"] = GoalStore.normalise_checks(raw) if raw else []
        if "workspaces" in body:
            patch["workspaces"] = _normalise_workspaces(body.get("workspaces"))
        if "refPaths" in body:
            patch["refPaths"] = _normalise_refs(body.get("refPaths"))
        if "refNote" in body:
            patch["refNote"] = str(body.get("refNote") or "").strip()[:4000]
        if "docPaths" in body:
            # 传空等于「回到默认」，不然前端没带这个字段就把配置清了
            patch["docPaths"] = _normalise_doc_paths(body.get("docPaths"))
        if "notifyChat" in body:
            # 只是记一个会话 id；这个会话存不存在由 web 层在保存前校验，
            # 因为 FactoryService 不持有 ChatStore。
            patch["notifyChat"] = str(body.get("notifyChat") or "").strip()
        project.update(patch)
        project["updated_at"] = _now()
        info("factory", "项目已更新", project=pid, fields=",".join(sorted(patch)))
        return self.store.save_project(project)

    def delete_project(self, pid: str, actor: str = "local") -> dict:
        """删项目：连带工单和轮次记录一起删；仓库和已建分支不动，只在库里留痕。"""
        # 和「开工」抢同一把锁：否则刚检查完没有在跑的单，另一边正好开工，
        # 就会一边删目录一边往里写 attempt，结果是删到一半失败、留下半拉项目。
        with self._lock:
            project = self.store.load_project(pid)
            if not project:
                raise _err("project_missing", f"项目「{pid}」不存在", "刷新列表后再试", 404)
            running = [t["id"] for t in self.store.list_tickets(pid) if self._live(pid, t["id"])]
            if running:
                raise _err("project_running", "还有工单在跑，不能删项目",
                           f"先在这些工单上点「强制终止」：{', '.join(running)}")
            tickets = [t["id"] for t in self.store.list_tickets(pid)]
            try:
                token = self.store.move_to_trash("project", pid)
                ok = True
            except OSError:
                ok = False
                token = ""
            if not ok:
                raise _err("delete_failed", "项目目录没删掉", "可能是文件被占用，重试一次")
        # 项目没了，挂在这个项目上的记忆也该跟着走：留着就是一堆指向不存在项目的条目，
        # 下次有人建同名项目时还会被翻出来误导人。
        cleared = 0
        try:
            from . import memory as _mem
            cleared = _mem.clear_scope("project", pid)
        except Exception:  # noqa: BLE001 - 记忆清不掉不该让删项目失败
            pass
        info("factory", "项目已删除", project=pid, tickets=len(tickets), trash=token,
             memory=cleared, actor=actor)
        return {"project": pid, "tickets": len(tickets), "trash": token, "memory": cleared}

    def delete_ticket(self, pid: str, tid: str, actor: str = "local") -> dict:
        """删工单：json 和轮次记录一起删；在跑就先让人终止，别留孤儿进程。"""
        with self._lock:
            ticket = self.store.load_ticket(pid, tid)
            if not ticket:
                raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后再试", 404)
            if self._live(pid, tid):
                raise _err("ticket_running", "这单还在跑，不能删",
                           "先在页面上点「强制终止」，等它停下来再删")
            self._stop_run(f"{pid}/{tid}", reason="ticket_deleted")
            try:
                token = self.store.move_to_trash("ticket", pid, tid)
                ok = True
            except OSError:
                ok = False
                token = ""
            if not ok:
                raise _err("delete_failed", "工单文件没删掉", "可能是文件被占用，重试一次")
            # 独享目录跟着工单一起走：否则删一单就留一份几十兆的废目录在工厂里
            project = self.store.load_project(pid)
            if self._own_work(project, ticket):
                shutil.rmtree(self.store.project_dir(pid) / f"work-{self._work_key(ticket)}",
                              ignore_errors=True)
        info("factory", "工单已删除", project=pid, ticket=tid, trash=token, actor=actor)
        return {"project": pid, "ticket": tid, "trash": token}

    def restore_trash(self, token: str, actor: str = "local") -> dict:
        """撤销删除：把回收站里的项目/工单挪回原处。"""
        with self._lock:
            meta = self.store.read_trash(token)
            if not meta:
                raise _err("trash_missing", "回收站里没有这一项", "可能已经恢复过，刷新列表看看", 404)
            try:
                out = self.store.restore_trash(token)
            except FileExistsError as exc:
                raise _err("trash_conflict", str(exc), "同名的已经在了，不会覆盖", 409) from exc
            except OSError as exc:
                raise _err("restore_failed", "恢复失败：文件被占用", str(exc)) from exc
        info("factory", "已撤销删除", kind=out.get("kind"), pid=out.get("pid"),
             tid=out.get("tid"), actor=actor)
        return out

    def list_projects(self) -> list[dict]:
        """列表页要显示每条工单数，所以顺带带上工单摘要，别让前端数 0。"""
        pos = self.queue_positions()
        out = []
        for project in self.store.list_projects():
            item = dict(project)
            tickets = self.store.list_tickets(item["id"])
            avg = self._avg_attempt_sec(tickets, item["id"])
            item["tickets"] = [
                self._queue_pos(self._ticket_summary(t, self.store.list_attempts(item["id"], t["id"])),
                                item["id"], pos, avg)
                for t in tickets
            ]
            out.append(item)
        return out

    def get_project(self, pid: str) -> dict:
        project = self.store.load_project(pid)
        if not project:
            raise _err("project_missing", f"项目「{pid}」不存在", "刷新后再选", 404)
        pos = self.queue_positions()
        tickets = self.store.list_tickets(pid)
        avg = self._avg_attempt_sec(tickets, pid)
        project["tickets"] = [
            self._queue_pos(self._ticket_summary(t, self.store.list_attempts(pid, t["id"])), pid, pos, avg)
            for t in tickets
        ]
        return project

    def _avg_attempt_sec(self, tickets: list[dict], pid: str) -> int:
        """排队预估用：本项目最近跑完的轮次平均耗时，没数据就按 4 分钟算。"""
        spans = []
        for t in tickets:
            for a in self.store.list_attempts(pid, t.get("id") or ""):
                sec = _num(a.get("duration_sec"))
                if sec and sec > 5:
                    spans.append(sec)
        spans = spans[-12:]
        if not spans:
            return 240
        return int(sum(spans) / len(spans))

    @staticmethod
    def _queue_pos(summary: dict, pid: str, positions: dict, avg_sec: int = 0) -> dict:
        if summary.get("status") == WAITING_STATUS:
            pos = positions.get((pid, summary.get("id") or ""), 0)
            summary["queue_pos"] = pos
            # 前面还有几个人 × 平均一轮多久；只给量级，不承诺精确时刻
            if pos > 0:
                summary["queue_eta_sec"] = int(pos * (avg_sec or 240))
        return summary

    # ---------------- 工单 ----------------
    @staticmethod
    def _ticket_summary(ticket: dict, attempts: list[dict] | None = None) -> dict:
        attempts = attempts or []
        last = attempts[-1] if attempts else {}
        return {
            # 手改/老版本/半截写入的工单可能缺字段：缺了也给个能渲染的值，别让整页 500
            "id": str(ticket.get("id") or ""), "project": str(ticket.get("project") or ""),
            "title": str(ticket.get("title") or "（无标题）"),
            "status": ticket.get("status") or "queued",
            "stage": ticket.get("stage") or "analysis",
            "stage_label": STAGE_LABEL.get(ticket.get("stage") or "analysis"),
            "gate": ticket.get("gate") or {},
            "stages": ticket.get("stages") or [],
            # 测试用例清单：等复核时前端要能编辑，跑完要能看到每条结果
            "testCases": ticket.get("testCases") or {},
            "author": ticket.get("author") or "local",
            # 负责人 / 源头 issue 状态：issue 工单由同步写入，人工工单可手填
            "assignee": str(ticket.get("assignee") or ""),
            "issueState": str(ticket.get("issueState") or ""),
            "attempts": len(attempts),
            "pr": ticket.get("pr") or {},
            "ci": (last.get("ci") or {}),
            "review": (last.get("review") or {}),
            "human_review": ticket.get("human_review") or {},
            "merge": ticket.get("merge") or {},
            "blocked": ticket.get("blocked") or "",
            # 排队原因要带出去：以前只给位次，用户看不出是等槽位还是等同一个项目的上一单
            "waiting": ticket.get("waiting") or {},
            "source": FactoryService._source_summary(ticket),
            "ownWork": bool(ticket.get("ownWork")),
            "updated_at": ticket.get("updated_at") or "",
            "duration_sec": sum(_num(a.get("duration_sec")) for a in attempts),
        }

    # ---------------- 工单来源（人工 / Gitee issue） ----------------
    @staticmethod
    def _source_summary(ticket: dict) -> dict:
        src = ticket.get("source") if isinstance(ticket.get("source"), dict) else {}
        if str(src.get("kind") or "") != "issue":
            return {"kind": "manual"}
        issue = src.get("issue") if isinstance(src.get("issue"), dict) else {}
        return {
            "kind": "issue",
            "provider": str(src.get("provider") or "gitee"),
            # 列表里要能看出这条是从哪个源来的（同类型两个源要区分）
            "key": str(src.get("key") or ""),
            "source_label": str(src.get("source_label") or ""),
            "number": str(issue.get("number") or "").strip(),
            "url": str(issue.get("url") or ""),
            "state": str(issue.get("state") or ""),
            "state_text": str(issue.get("state_text") or issue.get("state") or ""),
            "assignee": str(issue.get("assignee") or ""),
            "issue_updated_at": str(issue.get("issue_updated_at") or ""),
            "synced_at": str(issue.get("synced_at") or ""),
        }

    @staticmethod
    def _source_from_body(body: dict, existing: dict | None = None) -> dict:
        """人工工单 source 只有 kind=manual；issue 工单把同步锚点一起落盘。"""
        src = body.get("source")
        if not isinstance(src, dict) or str(src.get("kind") or "") != "issue":
            if existing and (existing.get("source") or {}).get("kind") == "issue":
                return existing["source"]
            return {"kind": "manual"}
        issue = src.get("issue") if isinstance(src.get("issue"), dict) else {}
        number = str(issue.get("number") or src.get("issueNumber") or "").strip().lstrip("#")
        if not number:
            raise _err("issue_number_invalid", "issue 工单必须带编号",
                       "填 # 后面的编号，例如 IL32YO")
        base = dict(existing or {})
        base_issue = base.get("issue") if isinstance(base.get("issue"), dict) else {}
        merged_issue = dict(base_issue)
        merged_issue.update({
            "number": number,
            "url": str(issue.get("url") or merged_issue.get("url") or "")[:300],
            "state": str(issue.get("state") or merged_issue.get("state") or "")[:12],
            "state_text": str(issue.get("state_text") or issue.get("state")
                               or merged_issue.get("state_text") or "")[:24],
            "assignee": person_name(issue.get("assignee") or merged_issue.get("assignee") or "")[:120],
            "issue_updated_at": str(issue.get("updated_at") or merged_issue.get("issue_updated_at") or "")[:40],
            "synced_at": str(issue.get("synced_at") or _now())[:40],
            "synced_title": str(issue.get("synced_title") or issue.get("title") or merged_issue.get("synced_title") or "")[:200],
            "synced_brief_sha": str(issue.get("body_sha") or merged_issue.get("synced_brief_sha") or "")[:40],
        })
        # 一个项目能配多个源：工单要记住自己来自哪个源（key 稳定）+ 那个源在人眼里的名字，
        # 否则同类型两个源（两张表）就没法区分，同步也会串源
        out = {"kind": "issue",
               "provider": str(src.get("provider") or base.get("provider") or "gitee"),
               "issue": merged_issue}
        key = str(src.get("key") or base.get("key") or "")[:16]
        label = str(src.get("source_label") or base.get("source_label") or "")[:60]
        if key:
            out["key"] = key
        if label:
            out["source_label"] = label
        return out

    def create_ticket(self, pid: str, body: dict, actor: str = "local") -> dict:
        project = self.store.load_project(pid)
        if not project:
            raise _err("project_missing", f"项目「{pid}」不存在", "刷新列表后再选", 404)
        title = str(body.get("title") or "").strip()
        if not title:
            raise _err("ticket_title_empty", "工单标题不能为空", "一句话写清这次要改什么")
        tid = str(body.get("id") or "").strip()
        if not tid:
            # 自动 id：同一秒里连着建多张（脚本批量导入/手快连点）不能互相撞车
            stamp = int(time.time())
            tid = f"t_{stamp}"
            k = 2
            while self.store.load_ticket(pid, tid):
                tid = f"t_{stamp}_{k}"
                k += 1
        if self.store.load_ticket(pid, tid):
            raise _err("ticket_exists", f"工单 id「{tid}」已存在", "换一个 id，或直接编辑已有工单", 409)
        acceptance = body.get("acceptance") or []
        if not isinstance(acceptance, list):
            raise _err("acceptance_invalid", "验收条件必须是数组", "一行一条，由门禁脚本判定")
        source = self._source_from_body(body)
        if source["kind"] == "issue":
            number = source["issue"]["number"]
            for other in self.store.list_tickets(pid):
                other_issue = ((other.get("source") or {}).get("issue") or {})
                if str(other_issue.get("number") or "").strip() == number:
                    raise _err("issue_imported", f"#{number} 已经导入过（工单 {other['id']}）",
                               "直接在那条工单上点同步，不要重复建单", 409)
        brief = str(body.get("brief") or "").strip()[:4000]
        scope, scope_auto = self._resolve_scope(project, body.get("scope"),
                                                f"{title} {brief}")
        # 负责人 / issue 状态：来源同步来的两个只读字段，人工工单留空
        src_issue = (source.get("issue") or {}) if source.get("kind") == "issue" else {}
        ticket = {
            "id": tid, "project": pid, "title": title[:200],
            "brief": brief,
            "acceptance": [str(x).strip()[:400] for x in acceptance if str(x).strip()],
            "status": "queued", "attempts": [], "pr": {}, "blocked": "",
            "stage": "analysis", "gate": {}, "stages": [],
            "author": actor, "human_review": {}, "merge": {}, "source": source,
            "assignee": "", "transfers": [],
            "issueState": str(body.get("issueState") or src_issue.get("state_text")
                              or src_issue.get("state") or "").strip()[:24],
            "ownWork": bool(body.get("ownWork", False)),
            # 只改哪个工程：空 = 整个仓库；自动认出来的标 scopeAuto
            "scope": scope, "scopeAuto": scope_auto,
            "created_at": _now(), "updated_at": _now(),
        }
        # 派单链从这里开始：author 是提单人（谁提谁负责，之后不改），
        # assignee 是跟进人，可以换，但每换一次都要在 transfers 里留一行。
        first = person_name(body.get("assignee") or src_issue.get("assignee") or "")[:120]
        if first and first != str(actor or ""):
            self._log_transfer(ticket, "", first, str(actor or ""),
                               "建单时指定跟进人",
                               "source" if src_issue else "local")
        return self.store.save_ticket(ticket)

    def update_ticket(self, pid: str, tid: str, body: dict,
                      actor: str = "local") -> dict:
        """改工单内容；跑动中不许改，已合并的只留档不改验收口径。"""
        project = self.store.load_project(pid)
        ticket = self.store.load_ticket(pid, tid)
        if not project or not ticket:
            raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后再选", 404)
        if ticket.get("status") in {"implementing", "ci_running", "reviewing"}:
            raise _err("ticket_running", "这条工单正在跑，先等本轮结束再改",
                       "跑动中改说明会让 Agent 的目标和门禁口径对不上")
        if ticket.get("status") == "merged":
            raise _err("ticket_merged", "已合并的工单只留档，不能再改",
                       "要调整就新建一条工单，历史记录才能对得上")
        if "title" in body:
            title = str(body.get("title") or "").strip()
            if not title:
                raise _err("ticket_title_empty", "工单标题不能为空", "一句话写清这次要改什么")
            ticket["title"] = title[:200]
        if "brief" in body:
            ticket["brief"] = str(body.get("brief") or "").strip()[:4000]
        if "acceptance" in body:
            acceptance = body.get("acceptance") or []
            if not isinstance(acceptance, list):
                raise _err("acceptance_invalid", "验收条件必须是数组", "一行一条")
            ticket["acceptance"] = [str(x).strip()[:400] for x in acceptance if str(x).strip()]
        if "ownWork" in body:
            if ticket.get("attempts"):
                raise _err("ticket_has_runs", "这单已经跑过，不能再切目录",
                           "换目录等于把历史轮次留在旧地方；要隔离就新建一条工单")
            ticket["ownWork"] = bool(body.get("ownWork"))
        # 派单：任何单都能派（含从 issue 同步来的），但换一次人就在 transfers 里留一行。
        # issue 单的 assignee 也不再被源站无痕覆盖——源站改人算一次「源站转派」，同样留痕。
        manual = str((ticket.get("source") or {}).get("kind") or "") != "issue"
        if "assignee" in body:
            to = person_name(body.get("assignee") or "")[:120]
            cur = str(ticket.get("assignee") or "")
            if to != cur:
                self._log_transfer(ticket, cur, to, actor,
                                   str(body.get("transferNote") or ""), "local")
        if manual and "issueState" in body:
            ticket["issueState"] = str(body.get("issueState") or "").strip()[:24]
        if "planDate" in body:
            # 计划的哪一天动这单：日历按它排，没填就退回创建日。
            # 这是本地排期，不是源站字段，同步 issue 不会覆盖它。
            raw = str(body.get("planDate") or "").strip()
            if raw:
                from datetime import datetime as _dt  # 本模块的 datetime 是局部导入，这里单独取
                try:
                    if not re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
                        raise ValueError(raw)
                    _dt.strptime(raw, "%Y-%m-%d")
                except ValueError:
                    raise _err("plan_date_invalid", "计划日要写成 2026-12-22 这种格式",
                               "不想排了就把计划日清空，日历会退回按创建日显示")
                ticket["planDate"] = raw
            else:
                ticket.pop("planDate", None)
        if "scope" in body:
            if ticket.get("attempts"):
                raise _err("ticket_has_runs", "这单已经跑过，不能再换工程",
                           "换工程等于要让历史轮次的门禁口径变一次；要换就新建一条工单")
            scope, auto = self._resolve_scope(project, body.get("scope"),
                                              f"{ticket['title']} {ticket.get('brief') or ''}")
            ticket["scope"], ticket["scopeAuto"] = scope, auto
        elif ticket.get("scopeAuto") and not ticket.get("attempts"):
            # 自动认的，标题/说明一改就重新认一遍，别拿着旧判断
            scope, auto = self._resolve_scope(
                project, "auto", f"{ticket['title']} {ticket.get('brief') or ''}")
            ticket["scope"], ticket["scopeAuto"] = scope, auto
        if "status" in body and str(body.get("status") or "") == "queued":
            # 允许把「待改」的工单收回队列，等于手工清除阻塞结论
            ticket["blocked"] = ""
            ticket["status"] = "queued"
        ticket["updated_at"] = _now()
        info("factory", "工单已更新", project=pid, ticket=tid)
        return self.store.save_ticket(ticket)

    def add_note(self, pid: str, tid: str, body: dict, actor: str = "local") -> dict:
        """人工在工单上补一条需求点。

        复核分析/设计时最常发生的事是「这份文档方向对，但少了 X」，以前只能
        退回重做，退回理由跟着 gate 走，下一轮就看不见了。现在补的需求点落成
        addendum 列表，从下一轮开始一起进 prompt，并且能直接触发重跑。
        """
        text = str((body or {}).get("text") or "").strip()
        if not text:
            raise _err("note_empty", "补充的需求点不能为空", "一句话写清还缺什么，比如「还要支持批量导入」")
        with self._lock:
            project = self.store.load_project(pid)
            ticket = self.store.load_ticket(pid, tid)
            if not project or not ticket:
                raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后再选", 404)
            if ticket.get("status") in {"implementing", "ci_running", "reviewing"}:
                raise _err("ticket_running", "这条工单正在跑，等本轮结束再补需求",
                           "跑动中改口径会让 Agent 的目标和验收条件对不上")
            if ticket.get("status") == "merged":
                raise _err("ticket_merged", "已合并的工单只留档，不能再补需求", "要加需求就新建一条工单")
            notes = list(ticket.get("addendum") or [])
            notes.append({"text": text[:2000], "at": _now(), "by": actor,
                          "stage": str(ticket.get("stage") or "")})
            ticket["addendum"] = notes[-50:]
            rerun = bool((body or {}).get("rerun", False))
            if ticket.get("status") == "awaiting_gate":
                # 产物按旧口径出的，补了需求就要重新出，把闸门收回自己手里
                ticket["gate"] = {}
                ticket["status"] = "queued"
                self._mark_stage(ticket, str(ticket.get("stage") or ""), "changes_requested", 0,
                                 by=actor)
            ticket["updated_at"] = _now()
            self.store.save_ticket(ticket)
            info("factory", "补了需求点", project=pid, ticket=tid)
        if rerun and ticket.get("status") == "queued":
            started = self.start_attempt(pid, tid, {"note": "补了需求点，按新口径重跑"}, actor=actor)
            return {"ticket": started["ticket"], "attempt": started["attempt"], "addendum": notes}
        return {"ticket": ticket, "addendum": notes}

    def get_ticket(self, pid: str, tid: str) -> dict:
        ticket = self.store.load_ticket(pid, tid)
        if not ticket:
            raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后再选", 404)
        attempts = self.store.list_attempts(pid, tid)
        # 把真实 patch 带进响应，前端才不会拿文件名冒充 diff。
        for item in attempts:
            patch = ""
            try:
                path = self.store.attempt_dir(pid, tid, item["attempt"]) / "diff.patch"
                if path.exists():
                    patch = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                patch = ""
            item["patch"] = patch[:8000]
            item["patch_truncated"] = len(patch) > 8000
        project = self.store.load_project(pid) or {}
        ticket["work"] = self.work_info(project, ticket)
        return {"ticket": ticket, "attempts": attempts}

    # ---------------- issue 来源（可插拔） ----------------
    def _issue_source(self, project: dict, source: str = "") -> str:
        """认项目用哪个工单源；不填就是 gitee，填了不存在的名字直接报错。"""
        name = str(source or project.get("issueSource") or "gitee").strip().lower() or "gitee"
        sources.get(name)  # 未知源在这里抛 issue_source_unknown
        return name

    def issue_sources(self) -> list:
        """给前端下拉用。"""
        return sources.available()

    @staticmethod
    def issue_connectors() -> list:
        """能当工单源用的连接器实例，给项目设置里的候选。

        只列出插件真的实现了 `issues()` 的：列出来却拉不到东西，比不列更糟。
        """
        out = []
        try:
            from .. import connectors as _conn
            plugs = _conn.plugins()
            for cfg in _conn.list_connectors():
                plugin = plugs.get(str(cfg.get("type") or ""))
                if plugin is None or not plugin.ok or plugin.fn("issues") is None:
                    continue
                out.append({"id": cfg.get("id") or "", "name": cfg.get("name") or "",
                            "type": cfg.get("type") or "", "label": plugin.label,
                            "repo": cfg.get("defaultRepo") or ""})
        except Exception:  # noqa: BLE001 - 连接器模块有问题不该让项目表单打不开
            return []
        return out


    def project_sources(self, project: dict) -> list:
        """项目配了哪些工单源（一个项目可以配多个）。

        新配置读 `issueSources`；老项目只有 `issueSource`/`issueRepo`/`issueToken`，
        当成唯一一条读，key 现算——升级后不用手改项目，老工单也能对上自己的源。
        """
        stored = _normalise_sources(project.get("issueSources"))
        if stored:
            return stored
        source = _normalise_source(project.get("issueSource"))
        repo = str(project.get("issueRepo") or "").strip()
        token = str(project.get("issueToken") or "").strip()
        return [{"key": _source_key(source, repo), "source": source, "repo": repo,
                 "token": token, "label": ""}]

    def _pick_source(self, project: dict, source: str = "", key: str = "") -> dict:
        """按 key（优先）或源名挑一条配置；都没给就用第一条。"""
        rows = self.project_sources(project)
        key = str(key or "").strip()
        if key:
            hit = next((r for r in rows if r["key"] == key), None)
            if not hit:
                raise _err("issue_source_missing", f"项目里已经没有这个工单源（{key}）",
                           "这条工单记的源被删或换掉了：在项目设置的「工单源」里把它加回来，"
                           "或者改指到现有的源（换成连接器后重新导入这条 issue 会自动认）")
            return hit
        name = str(source or "").strip().lower()
        if name and name != "all":
            hit = next((r for r in rows if r["source"] == name), None)
            if not hit:
                have = "、".join(r["source"] for r in rows) or "一个都没有"
                raise _err("issue_source_missing", f"项目里没有 {name} 这类源（现有：{have}）",
                           f"这条工单是从 {name} 那类源建的，项目里的源被换掉了。"
                           f"要么在「工单源」里加回 {name}，要么把这条工单改指到现有的源")
            return hit
        if not rows:
            raise _err("issue_source_missing", "项目还没配工单源", "先在项目设置里加一个源")
        return rows[0]

    def _issue_ctx(self, project: dict, source: str = "", key: str = "") -> dict:
        cfg = self._pick_source(project, source, key)
        name = cfg["source"]
        try:
            ctx = sources.get(name).resolve(project.get("repo") or "",
                                            cfg.get("repo") or "",
                                            cfg.get("token") or "")
        except issues.IssueError as exc:
            raise _err(exc.code, exc.message,
                       exc.hint or "给这个仓库配一个对应的 remote，或在项目设置里给这个源填上地址",
                       exc.status) from exc
        ctx["key"] = cfg["key"]
        ctx["label"] = self._source_label(cfg, ctx)
        return ctx

    @staticmethod
    def _source_label(cfg: dict, ctx: dict | None = None) -> str:
        """源在界面上的名字：项目里起了名就用名字，否则「源名 · 位置」。"""
        if str(cfg.get("label") or "").strip():
            return cfg["label"]
        ctx = ctx or {}
        provider = str(ctx.get("provider") or cfg.get("source") or "")
        where = str(ctx.get("repo_path") or cfg.get("repo") or "")
        suffix = Path(where).suffix.lower() if where else ""
        if provider == "excel" or suffix in {".xlsx", ".xlsm", ".csv"}:
            where = Path(where).name if where else ""
        return f"{provider} · {where}" if where else provider

    def _issue_ctxs(self, project: dict, source: str = "", key: str = "") -> list:
        """要扫哪些源：指定了就是一条，选 all 就是项目里全部。

        单个源坏了不挡住别的源：每条带 error 字段，拉列表时一并报给前端。
        """
        selector = str(source or "").strip().lower()
        if selector == "all":
            rows = self.project_sources(project)
            if not rows:
                raise _err("issue_source_missing", "项目还没配工单源", "先在项目设置里加一个源")
        else:
            rows = [self._pick_source(project, source, key)]
        out = []
        for cfg in rows:
            item = {"cfg": cfg}
            try:
                ctx = sources.get(cfg["source"]).resolve(
                    project.get("repo") or "", cfg.get("repo") or "", cfg.get("token") or "")
                ctx["key"] = cfg["key"]
                ctx["label"] = self._source_label(cfg, ctx)
                item["ctx"] = ctx
            except issues.IssueError as exc:
                item["error"] = {"key": cfg["key"], "source": cfg["source"],
                                 "label": self._source_label(cfg),
                                 "code": exc.code, "message": exc.message, "hint": exc.hint or ""}
            out.append(item)
        if len(out) == 1 and "error" in out[0]:
            err = out[0]["error"]
            raise _err(err["code"], err["message"],
                       err.get("hint") or "给这个源填对地址再试", 400)
        return out

    @staticmethod
    def _sha_text(text: str) -> str:
        return hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _issue_body(raw: dict) -> str:
        """远程正文统一成 LF 再落进工单，避免 CRLF 让 sha 对不上。"""
        return str((raw or {}).get("body") or "").replace("\r\n", "\n").replace("\r", "\n").strip()[:4000]

    def gitee_issues(self, pid: str, state: str = "open", page: int = 1,
                     source: str = "", key: str = "") -> dict:
        """远程 issue 列表；方法名沿用老名。

        source 传 "all" 就把项目里配的每个源都扫一遍，合并成一个列表
        （每条带 source_key / source_label，方便勾选和导入时分清来自哪个源）。
        """
        project = self.store.load_project(pid)
        if not project:
            raise _err("project_missing", f"项目「{pid}」不存在", "刷新列表后再选", 404)
        ctxs = self._issue_ctxs(project, source, key)
        imported = {}
        for ticket in self.store.list_tickets(pid):
            meta = (((ticket.get("source") or {}).get("issue")) or {})
            number = str(meta.get("number") or "").strip()
            if number:
                imported[(str(meta.get("key") or ""), number)] = ticket["id"]
                imported.setdefault(("*", number), ticket["id"])

        items, errors, per_source = [], [], []
        all_mode = str(source or "").strip().lower() == "all"
        for item in ctxs:
            if "error" in item:
                errors.append(item["error"])
                continue
            ctx = item["ctx"]
            try:
                rows, total = issues.list_issues(ctx, state=state, page=1 if all_mode else page)
            except issues.IssueError as exc:
                errors.append({"key": ctx["key"], "source": ctx.get("provider") or "",
                               "label": ctx.get("label") or "", "code": exc.code,
                               "message": exc.message, "hint": exc.hint or ""})
                continue
            for row in rows:
                row["source_key"] = ctx["key"]
                row["source_label"] = ctx.get("label") or ""
                row["ticket"] = (imported.get((ctx["key"], row["number"]))
                                 or imported.get(("*", row["number"]), ""))
            items.extend(rows)
            per_source.append({"key": ctx["key"], "source": ctx.get("provider") or "",
                               "label": ctx.get("label") or "", "count": total,
                               "repo": ctx.get("repo_path") or ""})
        if all_mode:
            items.sort(key=lambda x: (x.get("updated_at") or ""), reverse=True)
        first = ctxs[0].get("ctx") or {}
        return {"repo": first.get("repo_path") or "", "source": first.get("provider") or "gitee",
                "state": state, "page": page, "count": sum(x["count"] for x in per_source),
                "issues": items, "sources": per_source, "errors": errors,
                "all": all_mode, "key": first.get("key") or ""}

    def import_issues(self, pid: str, numbers: list, actor: str = "local",
                      source: str = "", key: str = "") -> dict:
        """按编号把 issue 导成工单；同源已存在的跳过，换源同号直接报错。

        numbers 里每项可以是编号字符串，也可以是 `{"number", "key"|"source"}`——
        「全部源」一起拉的时候，勾中的每条都得带上它自己的源，否则会导到错的源上。
        """
        project = self.store.load_project(pid)
        if not project:
            raise _err("project_missing", f"项目「{pid}」不存在", "刷新列表后再选", 404)
        wanted: list[dict] = []
        for raw in numbers or []:
            if isinstance(raw, dict):
                number = str(raw.get("number") or "").strip().lstrip("#").strip()
                cfg = self._pick_source(project, raw.get("source") or source,
                                        raw.get("key") or key)
            else:
                number = str(raw or "").strip().lstrip("#").strip()
                cfg = self._pick_source(project, source, key)
            if not number:
                raise _err("issue_number_invalid", f"「{raw}」不是 issue 编号",
                           "填 # 后面的编号")
            same = [w for w in wanted if w["number"] == number]
            if same:
                if same[0]["key"] != cfg["key"]:
                    raise _err("issue_id_conflict",
                               f"编号 {number} 在两个源里都有，会撞成同一条工单",
                               "先只导一个源里的这条")
                continue
            wanted.append({"number": number, "key": cfg["key"], "cfg": cfg})
        if not wanted:
            raise _err("issue_numbers_empty", "没选要导入的 issue", "在列表里勾一条")
        created, skipped = [], []
        for item in wanted:
            number = item["number"]
            ctx = self._issue_ctx(project, key=item["key"])
            # ctx 里没写 provider（老源/自定义源）就按配置里的源名算，别让同源重复导入误判成撞号
            provider = ctx.get("provider") or item["cfg"].get("source") or ""
            label = ctx.get("label") or ""
            tid = f"issue_{number}"
            existing = None
            for t in self.store.list_tickets(pid):
                meta = (((t.get("source") or {}).get("issue")) or {})
                if str(meta.get("number") or "").strip() == number:
                    existing = t
                    break
            existing = existing or self.store.load_ticket(pid, tid)
            if existing:
                old_src = existing.get("source") if isinstance(existing.get("source"), dict) else {}
                old_key = str(old_src.get("key") or "")
                old_provider = str(old_src.get("provider") or "")
                # 有 key 就比 key；老工单没 key 就比源名，源名也空当同源（不清空重建，免得重复导入报错）
                same = (old_key == item["key"]) if old_key else (not old_provider or old_provider == provider)
                # 同一个号能从两个源来（GitHub 是纯数字，Gitee 是 IL47E8 这类）：
                # 已存在但源不同就是撞 id，不能静默跳过，得让人处理
                if not same:
                    raise _err("issue_id_conflict",
                               f"工单 {tid} 已存在且来自 {old_provider}，{provider} 同号会撞",
                               "换一个 issue，或先把那条老工单归档/改名")
                skipped.append({"number": number, "key": item["key"], "reason": "already",
                                "ticket": existing["id"]})
                continue
            try:
                raw = issues.get_issue(ctx, number)
            except issues.IssueError as exc:
                raise _err(exc.code, exc.message, exc.hint or "", exc.status) from exc
            ticket = self.create_ticket(pid, {
                "id": tid,
                "title": raw["title"] or f"issue #{number}",
                "brief": self._issue_body(raw),
                "acceptance": [],
                "source": {"kind": "issue", "provider": provider,
                           "key": item["key"], "source_label": label,
                           "issue": {
                               "number": number,
                               "url": raw["url"],
                               "state": raw["state"],
                               "state_text": raw.get("state_text") or raw["state"],
                               "assignee": raw.get("assignee") or "",
                               "updated_at": raw["updated_at"],
                               "synced_title": raw["title"],
                               "body_sha": self._sha_text(self._issue_body(raw)),
                           }},
            }, actor=actor)
            created.append(ticket["id"])
        info("factory", "导入 issue", project=pid, created=",".join(created) or "-",
             skipped=len(skipped))
        return {"created": created, "skipped": skipped}

    def sync_issue(self, pid: str, tid: str, force: bool = False,
                   actor: str = "local") -> dict:
        """把远程 issue 的标题与正文刷回工单；本地改过就默认不覆盖。"""
        project = self.store.load_project(pid)
        ticket = self.store.load_ticket(pid, tid)
        if not project or not ticket:
            raise _err("ticket_missing", "项目或工单不存在", "刷新列表后再选", 404)
        source = ticket.get("source") if isinstance(ticket.get("source"), dict) else {}
        issue_meta = source.get("issue") if isinstance(source.get("issue"), dict) else {}
        if str(source.get("kind") or "") != "issue" or not issue_meta.get("number"):
            raise _err("ticket_not_issue", "这条工单不是 issue 来源", "人工工单没有可同步的内容")
        status = ticket.get("status")
        if status in RUNNING_STATUS:
            raise _err("ticket_running", "这条工单正在跑，不能改内容",
                       "等本轮出结果再同步", 409)
        # 已合并的单也要跟着源更新：源上补了描述、改了标题，这里留档的内容就是过期的。
        # 归档单没人再改（update_ticket 拒改），所以不用做本地改动保护。
        archived = status == "merged"
        number = str(issue_meta["number"]).strip()
        # 用工单自己的来源同步：项目后来加/换了源，也不该把老工单串到别的源上去。
        # 先按工单记的 key 找；项目改过配置导致 key 对不上时，再按源名找第一条（老工单没 key）。
        own_source = str(source.get("provider") or "gitee")
        own_key = str(source.get("key") or "")
        try:
            ctx = self._issue_ctx(project, own_source, own_key)
        except FactoryError as exc:
            if exc.code == "issue_source_missing" and own_key:
                ctx = self._issue_ctx(project, own_source)
            else:
                raise
        try:
            raw = issues.get_issue(ctx, number)
        except issues.IssueError as exc:
            raise _err(exc.code, exc.message, exc.hint or "", exc.status) from exc

        anchor_title = str(issue_meta.get("synced_title") or "")
        anchor_sha = str(issue_meta.get("synced_brief_sha") or "")
        local_title = str(ticket.get("title") or "")
        local_brief = str(ticket.get("brief") or "")
        edited = ((anchor_title and local_title != anchor_title)
                  or (anchor_sha and self._sha_text(local_brief) != anchor_sha))
        if archived:
            edited = False          # 归档单没人能改，本地差异不算冲突
        remote_title = raw["title"] or local_title
        remote_brief = self._issue_body(raw)
        touched = []
        if remote_title != local_title:
            touched.append("title")
        if remote_brief != local_brief:
            touched.append("brief")
        meta_patch = {
            "number": number,
            "url": raw["url"] or str(issue_meta.get("url") or ""),
            "state": raw["state"],
            "state_text": str(raw.get("state_text") or raw["state"])[:24],
            "assignee": person_name(raw.get("assignee") or "")[:120],
            "issue_updated_at": raw["updated_at"],
        }
        # 负责人 / issue 状态跟源站走，不受本地改过标题的影响：它们不在工单里编辑，
        # 覆盖了也不会冲掉人的改动，所以不参与冲突判定。
        src_fields = []
        src_assignee = str(meta_patch["assignee"] or "")
        if src_assignee != str(ticket.get("srcAssignee") or ""):
            # 源站当前负责人另存一份，页面上能看出「两边不是一个人」
            ticket["srcAssignee"] = src_assignee
        if src_assignee != str(ticket.get("assignee") or ""):
            local_taken = any(str(r.get("source") or "") == "local"
                              for r in (ticket.get("transfers") or []))
            if not local_taken:
                # 本地没派过单：跟着源站走，但这是负责人变了，同样留一行
                self._log_transfer(ticket, str(ticket.get("assignee") or ""), src_assignee,
                                   "源站同步", "源站 issue 负责人变更", "source")
                src_fields.append("assignee")
        if meta_patch["state_text"] and meta_patch["state_text"] != str(ticket.get("issueState") or ""):
            ticket["issueState"] = meta_patch["state_text"]
            src_fields.append("issueState")
        if touched and edited and not force:
            # 标题/正文有本地改动就不覆盖，但负责人与状态是源的字段，照样落盘
            meta_patch["synced_at"] = _now()
            issue_meta.update(meta_patch)
            ticket["source"] = {"kind": "issue", "provider": own_source,
                                "key": ctx.get("key") or own_key,
                                "source_label": ctx.get("label") or str(source.get("source_label") or ""),
                                "issue": issue_meta}
            saved = self.store.save_ticket(ticket)
            return {"ticket": saved, "skipped": True, "conflict": True,
                    "fields": touched, "source_fields": src_fields, "issue": raw,
                    "message": "工单标题或说明被本地改过，没有覆盖"}
        if touched and (force or not edited):
            ticket["title"] = remote_title[:200]
            ticket["brief"] = remote_brief
            meta_patch["synced_title"] = remote_title[:200]
            meta_patch["synced_brief_sha"] = self._sha_text(remote_brief)
        elif not touched:
            meta_patch["synced_title"] = remote_title[:200]
            meta_patch["synced_brief_sha"] = self._sha_text(local_brief)
        meta_patch["synced_at"] = _now()
        issue_meta.update(meta_patch)
        ticket["source"] = {"kind": "issue", "provider": own_source,
                            "key": ctx.get("key") or own_key,
                            "source_label": ctx.get("label") or str(source.get("source_label") or ""),
                            "issue": issue_meta}
        changed = touched + src_fields
        if changed:
            ticket["updated_at"] = _now()
        saved = self.store.save_ticket(ticket)
        if changed:
            info("factory", "同步 issue", project=pid, ticket=tid, number=number,
                 fields=",".join(changed), actor=actor)
        return {"ticket": saved, "conflict": False, "skipped": not changed,
                "fields": changed, "issue": raw}

    def sync_all_issues(self, pid: str, force: bool = False, actor: str = "local",
                        source: str = "", key: str = "") -> dict:
        """把 issue 来源的工单刷一遍；单条失败不影响其它条。

        source 传 "all"（或不传）就按项目里所有源各同步自己那些工单；
        传了某个源（key 或源名）就只同步这个源来的工单。
        """
        project = self.store.load_project(pid)
        if not project:
            raise _err("project_missing", f"项目「{pid}」不存在", "刷新列表后再选", 404)
        want_key = want_provider = ""
        if str(source or "").strip().lower() != "all" and (key or source):
            cfg = self._pick_source(project, source, key)
            want_key, want_provider = cfg["key"], cfg["source"]
        rows = []
        for ticket in self.store.list_tickets(pid):
            src = ticket.get("source") if isinstance(ticket.get("source"), dict) else {}
            if str(src.get("kind") or "") != "issue":
                continue
            if want_key:
                t_key = str(src.get("key") or "")
                t_provider = str(src.get("provider") or "")
                if (t_key != want_key) if t_key else (t_provider != want_provider):
                    continue
            title = str(ticket.get("title") or ticket["id"])
            skey = str(src.get("key") or "")
            slabel = str(src.get("source_label") or src.get("provider") or "")
            try:
                result = self.sync_issue(pid, ticket["id"], force=force, actor=actor)
            except FactoryError as exc:
                rows.append({"ticket": ticket["id"], "title": title, "key": skey, "source_label": slabel,
                             "outcome": "failed", "error": exc.code,
                             "conflict": False, "fields": [],
                             "message": exc.message or exc.code,
                             "hint": exc.hint or ""})
                continue
            conflict = bool(result.get("conflict"))
            # 负责人/issue 状态也是源字段，算进「变了什么」里，不然只刷这两个字段的单会被报成没变化
            fields = list(result.get("fields") or []) + list(result.get("source_fields") or [])
            if conflict:
                outcome = "conflict"
            elif fields:
                outcome = "updated"
            else:
                outcome = "unchanged"
            rows.append({"ticket": ticket["id"], "title": title, "key": skey, "source_label": slabel,
                         "outcome": outcome, "conflict": conflict,
                         "fields": fields, "error": "",
                         "message": result.get("message") or ""})
        def _count(name: str) -> int:
            return sum(1 for r in rows if r.get("outcome") == name)

        # conflicts 是老字段名（前端与老脚本都在读），新代码看 results[].outcome
        return {"results": rows, "total": len(rows),
                "updated": _count("updated"), "unchanged": _count("unchanged"),
                "conflicts": _count("conflict"), "skipped": _count("skipped"),
                "failed": _count("failed")}

    # ---------------- 尝试 ----------------
    @staticmethod
    def _workcopy(project: dict) -> bool:
        """工作副本开关。老项目没有这个字段时按「开」处理，跟新建时的默认值一致；
        否则 _repo_for 用副本、merge 却不推回主仓库，合并结果就只躺在副本里了。"""
        raw = project.get("workCopy", True)
        if isinstance(raw, str):
            return raw.strip().lower() not in ("0", "false", "no", "")
        return bool(raw)

    @staticmethod
    def _own_work(project: dict, ticket: dict | None) -> bool:
        """这张工单是否用自己的一份目录。

        项目关掉工作副本时一律在原仓库干活，独享目录没有意义（也复制不出第二份）。
        """
        if not ticket or not FactoryService._workcopy(project):
            return False
        raw = ticket.get("ownWork", False)
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on")
        return bool(raw)

    @staticmethod
    def _work_key(ticket: dict) -> str:
        """目录名只留安全字符：工单 id 是人填的，别让它拼出 ../

        净化会撞车：`a/b` 和 `a_b` 净化后都是 `a_b`，两张单就会共用同一个目录，
        正是这个功能要避免的事。被改过或截断过 id 的，再拼一段原 id 的短哈希。
        """
        tid = str(ticket.get("id") or "")
        key = re.sub(r"[^A-Za-z0-9_.-]", "_", tid)[:60] or "t"
        if key != tid or key in (".", ".."):
            key += "-" + hashlib.sha1(tid.encode("utf-8")).hexdigest()[:6]
        return key

    _copy_locks: dict[str, threading.Lock] = {}
    _copy_locks_guard = threading.Lock()

    @classmethod
    def _copy_lock(cls, path: str) -> threading.Lock:
        with cls._copy_locks_guard:
            lock = cls._copy_locks.get(path)
            if lock is None:
                lock = cls._copy_locks[path] = threading.Lock()
            return lock

    def _ensure_copy(self, main: str, work: str, base: str) -> str:
        """把工作副本建出来，只建一次。

        两个坑：开工和合并可能同时进来，一起 clone 到同一路径会有一个失败；进程在
        clone 中途挂掉会留下半个目录，之后 `is_repo` 永远 False，这条单就再也起不来。
        所以先 clone 到 `<work>.building`，成了再改名就位——改名是原子的，谁先到谁算。
        """
        if gitops.is_repo(work):
            return work
        with self._copy_lock(work):
            if gitops.is_repo(work):
                return work
            staging = work + ".building"
            shutil.rmtree(staging, ignore_errors=True)
            try:
                gitops.make_shared_copy(main, staging, base)
            except gitops.GitError:
                shutil.rmtree(staging, ignore_errors=True)
                raise
            if Path(work).exists():
                # 别的进程刚刚建好了，用它那份
                shutil.rmtree(staging, ignore_errors=True)
                if gitops.is_repo(work):
                    return work
                raise gitops.GitError(
                    f"{work} 已存在但不是 git 仓库，先把它删掉或改名")
            try:
                os.replace(staging, work)
            except OSError as exc:
                shutil.rmtree(staging, ignore_errors=True)
                raise gitops.GitError(f"工作副本就位失败：{exc}") from exc
        return work

    def _work_path(self, project: dict, ticket: dict | None = None) -> str:
        """这条工单干活用的目录路径，只算不建。"""
        if self._own_work(project, ticket):
            return str(self.store.project_dir(project["id"]) / f"work-{self._work_key(ticket)}")
        return str(self.store.project_dir(project["id"]) / "work")

    def work_info(self, project: dict, ticket: dict | None = None) -> dict:
        """工单的目录情况：路径、有没有建、是否脏、基线落后几个提交。

        落后多少是拿副本里的基线指向和主仓库当前基线的头比，不 fetch——页面每几秒
        刷一次，不能每次都去戳一遍远端。
        """
        user_repo = not self._workcopy(project) or not str(project.get("repo") or "")
        info = {"dir": str(project.get("repo") or ""), "own": False, "exists": False,
                "dirty": False, "behind": 0, "base": str(project.get("baseBranch") or ""),
                "branch": "", "userRepo": user_repo}
        if user_repo:
            info["exists"] = bool(info["dir"]) and Path(info["dir"]).is_dir()
            return info
        work = self._work_path(project, ticket)
        info["dir"] = work
        info["own"] = self._own_work(project, ticket)
        info["exists"] = gitops.is_repo(work)
        if not info["exists"]:
            return info
        try:
            info["dirty"] = not gitops.is_clean(work)
            info["branch"] = gitops.current_branch(work)
            base = info["base"] or gitops.current_branch(str(project["repo"]))
            info["base"] = base
            local = gitops.head_sha(work, f"refs/heads/{base}")
            main = gitops.head_sha(str(project["repo"]), f"refs/heads/{base}")
            info["behind"] = gitops.behind_count(work, local, main) if local != main else 0
        except gitops.GitError:
            pass
        return info

    def sync_base(self, pid: str, tid: str, actor: str = "local") -> dict:
        """一键同步基线：把主仓库的基线拉进这张单的目录，并合进它自己的分支。

        只在工作区干净时动手——有未提交改动就报错，不覆盖任何东西。合不动（冲突）
        就把合并 abort 掉，让这单保持原样，由人去解。
        """
        project = self.store.load_project(pid)
        ticket = self.store.load_ticket(pid, tid)
        if not project or not ticket:
            raise _err("ticket_missing", "项目或工单不存在", "刷新页面后再试", 404)
        if not self._workcopy(project):
            raise _err("no_workcopy", "这个项目没开工作副本，直接在原仓库干活",
                       "项目设置里打开工作副本后才能单独同步", 409)
        if str(ticket.get("status") or "") in {"implementing", "ci_running", "reviewing"}:
            raise _err("ticket_running", "这条工单正在跑，先等它跑完",
                       "跑的过程中动工作区会把这一轮搞坏", 409)
        main = str(project.get("repo") or "")
        if not main:
            raise _err("repo_empty", "项目没配仓库路径", "先在项目设置里填仓库")
        work = self._work_path(project, ticket)
        created = False
        if not gitops.is_repo(work):
            work = self._repo_for(project, ticket)
            created = True
        if not gitops.is_clean(work):
            raise _err("work_dirty", "工作目录有未提交改动，同步会被拦下",
                       "先 commit 或 stash，再点同步；工厂不会覆盖你的改动", 409)
        base = str(project.get("baseBranch") or "") or gitops.current_branch(main)
        before = gitops.head_sha(work, f"refs/heads/{base}") if gitops.branch_exists(work, base) else ""
        main_sha = gitops.head_sha(main, f"refs/heads/{base}")
        behind = gitops.behind_count(work, before, main_sha) if before else 0
        gitops.fetch(work)
        gitops.sync_work_copy(work, base)
        merged, merged_into, conflict = False, "", False
        branch = str((ticket.get("pr") or {}).get("branch") or "")
        if branch and gitops.branch_exists(work, branch) and not gitops.is_ancestor(
                work, f"refs/heads/{base}", f"refs/heads/{branch}"):
            back = gitops.current_branch(work)
            gitops.checkout(work, branch)
            merged = gitops.merge_ref(work, base)
            if not merged:
                conflict = True
                gitops.checkout(work, back)
            else:
                merged_into = branch
                if back and back != branch:
                    gitops.checkout(work, back)
        state = self.work_info(project, ticket)
        if conflict:
            raise _err("base_conflict", f"基线进不去「{branch}」：和这张单的改动冲突",
                       "在工单目录里手工 git merge 解掉冲突，再点同步", 409)
        info("factory", "同步基线", project=pid, ticket=tid, behind=behind,
             merged=merged_into or "", by=actor)
        return {"behind": behind, "merged": merged, "merged_into": merged_into,
                "created": created, "work": state}

    def _repo_for(self, project: dict, ticket: dict | None = None) -> str:
        """这条项目（或这张工单）干活用的仓库目录。

        默认在工厂目录里用 `git clone --shared` 建一份工作副本（对象库和主仓库共用，
        历史不复制、建一次几秒）：工厂要 checkout / commit / 丢脏改动，这些动作放在
        用户仓库里会跟人自己的操作打架，一个未提交改动就能把工单卡死在 repo_dirty。
        项目显式关掉 workCopy 才原地在用户仓库里干活。
        """
        main = str(project["repo"])
        if not main:
            # 老数据里可能有没填仓库的项目（只跑文档段的也有）：没什么可复制的
            return main
        if not self._workcopy(project):
            return main
        base = str(project.get("baseBranch") or "") or gitops.current_branch(main)
        if self._own_work(project, ticket):
            # 这张工单自己一份目录：改动、分支、未提交文件都不跟同项目别的工单共用
            work = str(self.store.project_dir(project["id"]) / f"work-{self._work_key(ticket)}")
        else:
            work = str(self.store.project_dir(project["id"]) / "work")
        work = self._ensure_copy(main, work, base)
        try:
            gitops.sync_work_copy(work, base)
        except gitops.GitError:
            # 同步失败不致命：本轮照旧在副本里干活，合并时再处理
            pass
        return work

    def start_attempt(self, pid: str, tid: str, body: dict | None = None,
                      actor: str = "local") -> dict:
        with self._lock:
            project = self.store.load_project(pid)
            ticket = self.store.load_ticket(pid, tid)
            if not project or not ticket:
                raise _err("ticket_missing", "项目或工单不存在", "刷新列表后再选", 404)
            if ticket["status"] in {"implementing", "ci_running", "reviewing"}:
                raise _err("ticket_running", "这条工单正在跑，不能重复启动",
                           "等本轮出结果，页面每 2 秒会自动刷新状态", 409)
            if ticket["status"] == "merged":
                raise _err("ticket_merged", "已合并的工单不能再跑", "要再改就新建一条工单")
            if ticket["status"] == "awaiting_gate":
                gate = ticket.get("gate") or {}
                label = STAGE_LABEL.get(str(gate.get("stage") or ticket.get("stage") or ""), "当前阶段")
                raise _err("gate_pending", f"「{label}」的产物还在等人工复核",
                           "在详情页上点「通过继续」或「退回重做」，复核完工厂才会往下跑", 409)
            # 老工单没有 stage 字段：没跑过的从需求分析起步，跑过的按开发段接上，
            # 不把它们硬塞回分析段（那等于让历史改动重新解释一遍）。
            stage = str(ticket.get("stage") or "").strip()
            if stage not in STAGES:
                stage = "dev" if ticket.get("attempts") else "analysis"
                ticket["stage"] = stage
            note = ""
            if isinstance(body, dict):
                note = str(body.get("note") or "").strip()[:1000]
                if body.get("resume"):
                    ticket["hold"] = False
                    ticket["hold_at"] = ""
            # 槽位满了就排队，不再硬起新线程：三个命令行 Agent 一起跑会把机器拖死。
            if self._active_runs() >= self.max_runs:
                return self._queue_ticket(pid, ticket, actor, note, kind="cap")
            # 项目维度串行：一个项目只有一份工作区（用户仓库原地或唯一一份工作副本），
            # 两轮并行会互相把对方的分支 checkout 掉、把对方的改动 commit 走。宁可排。
            busy = self._project_busy(pid, tid)
            if busy:
                return self._queue_ticket(
                    pid, ticket, actor,
                    note or f"同项目还有工单「{busy}」在跑，等它跑完再进来（项目只有一份工作区）",
                    kind="project")
            n = len(ticket.get("attempts") or []) + 1
            attempt = {
                "attempt": n, "status": "running", "started_at": _now(),
                "ended_at": "", "duration_sec": 0, "branch": f"factory/{tid}-{n}",
                "base": str(project.get("baseBranch") or ""),
                "note": note, "changes": [], "commit": "", "error": "",
                "stage": stage, "artifact": "",
                # 谁触发了这一轮；说明快照的指纹用来判断「本轮跑的是哪一版说明」
                "actor": actor, "doc_sha": self._doc_sha(ticket),
                "ci": {"status": "idle", "verdict": "", "checks": []},
                "review": {"status": "not_run", "verdict": "", "comments": []},
            }
            self.store.save_attempt(pid, tid, n, attempt)
            # 上一轮的取消请求不能带进新一轮
            try:
                self._cancel_flag_path(pid, tid, n).unlink(missing_ok=True)
            except OSError:
                pass
            ticket["attempts"] = [a.get("attempt") for a in self.store.list_attempts(pid, tid)]
            if not ticket.get("author"):
                ticket["author"] = actor
            ticket["status"] = "implementing"
            ticket["blocked"] = ""
            self.store.save_ticket(ticket)
            thread = threading.Thread(
                target=self._attempt_job, args=(pid, tid, n, dict(project)),
                daemon=True, name=f"factory-{tid}-{n}")
            self._threads[(pid, tid)] = thread
            key = (str(self.store.root), pid, tid)
            _LIVE_RUNS[key] = thread
            _CANCEL[key] = threading.Event()
            thread.start()
            info("factory", "开工", project=pid, ticket=tid, attempt=n)
            return {"ticket": ticket, "attempt": attempt}

    def _attempt_job(self, pid: str, tid: str, n: int, project: dict) -> None:
        started = time.monotonic()
        key = (str(self.store.root), pid, tid)
        cancel = _CANCEL.get(key) or threading.Event()
        _TL.cancel = cancel  # 本轮所有 _agent() 调用共用这一个取消开关
        _TL.artifacts_pid = pid  # 交付物落在这个项目的 artifacts 目录下
        attempt = self.store.read_attempt(pid, tid, n) or {}
        status = "changes_requested"
        repo = str(project.get("repo") or "")
        stage = str(attempt.get("stage") or "analysis")
        ticket_stage = stage  # 本轮结束后工单该停在哪个阶段（可能因测试失败回退）
        gate_stage = stage    # 写进 ticket.gate 的阶段名：测试用例这一步用 test_cases
        auto_next = ""
        # 心跳：让别的进程（以及重启后的巡检）看得出这一轮是真在跑还是尸体；
        # 顺带把「跨进程终止」的请求文件翻译成本进程的取消开关。
        hb_stop = threading.Event()
        self._heartbeat(pid, tid, n, stage)

        def _beat() -> None:
            while not hb_stop.is_set():
                if self._cancel_requested(pid, tid, n):
                    cancel.set()
                self._heartbeat(pid, tid, n, stage)
                if hb_stop.wait(HEARTBEAT_SEC):
                    break

        hb = threading.Thread(target=_beat, daemon=True, name=f"factory-hb-{tid}-{n}")
        hb.start()
        try:
            project = self.store.load_project(pid) or project
            ticket = self.store.load_ticket(pid, tid) or {}
            # 工单里人写的那几段（说明、验收条件、追加备注）才是「用户提示词」：
            # 这里 @ 的连接器对象、点的 skill 在这一轮开跑前展开一次，交给
            # `_agent()` 统一前置到每个阶段的提示词上。别的字段（系统模板、
            # 指令白名单）不扫，免得把普通文本里的 `/路径` 当成 skill。
            try:
                from .. import prompt_refs as _refs
                said = "\n".join(
                    [str(ticket.get("title") or ""), str(ticket.get("brief") or "")]
                    + [str(x) for x in (ticket.get("acceptance") or [])]
                    + [str(x.get("text") or "") for x in (ticket.get("addendum") or [])])
                _TL.ref_block, _TL.ref_env = _refs.collect(said)
            except Exception as exc:  # noqa: BLE001 - 展开失败只是少一段说明
                _TL.ref_block, _TL.ref_env = "", {}
                warn("factory", "工单里的引用没展开", project=pid, ticket=tid,
                     error=f"{type(exc).__name__}: {exc}")
            repo = self._repo_for(project, ticket)
            base = project.get("baseBranch") or ""
            if repo and not Path(repo).is_dir():
                raise _err("repo_missing", f"仓库目录不在了：{repo}",
                           "项目里的仓库路径被删/被移走了，在项目设置里改成存在的仓库再跑")
            if stage not in STAGES:
                stage = "dev"
                attempt["stage"] = stage

            if stage in DOC_STAGES:
                # 文档阶段只读仓库：不开分支、不落提交，产物是一份给人复核的 Markdown
                doc_prompt = (self._doc_prompt(ticket, project, stage, n)
                              + self._attach_note(pid, tid))
                self._save_prompt(pid, tid, n, stage, doc_prompt,
                                  project.get("agent") or "", repo)
                result = self._agent(
                    doc_prompt, repo,
                    f"factory_{tid}_{stage}_{n}", agent=project.get("agent") or "")
                attempt["agent_ok"] = bool(result.get("ok"))
                attempt["agent_error"] = result.get("error") or ""
                attempt["agent_output"] = str(result.get("output") or "")[:2000]
                text = self._artifact_text(str(result.get("output") or ""))
                if not text.strip():
                    raise _err("artifact_empty",
                               f"Agent 没产出{STAGE_LABEL[stage]}文档",
                               "先确认执行 Agent 能读到仓库；或在工单说明里把要分析的点写具体")
                attempt["artifact"] = text[:20000]
                self.store.write_text(
                    self.store.attempt_dir(pid, tid, n) / f"{stage}.md", text)
                status = "awaiting_gate"
            elif stage == "test":
                cases = ticket.get("testCases") or {}
                prev = self._prev_dev(pid, tid, n)
                # 复核绑在具体提交上：开发段重做出了新提交，旧用例就得重出
                approved = (str(cases.get("status") or "") == "approved" and prev
                            and str(cases.get("commit") or "") == str(prev.get("commit") or ""))
                if not approved:
                    # 测试先出用例清单，人看过（可改）再让 Agent 照着执行
                    self._cases_stage(pid, tid, n, project, ticket, attempt)
                    status = "awaiting_gate"
                    gate_stage = TEST_CASE_GATE
                elif self._test_stage(pid, tid, n, project, ticket, attempt, repo, base) == "passed":
                    # 测试过了不直接进合并：先让文档保鲜段把文档补齐
                    status = "passed"
                    auto_next = DOC_FRESH_STAGE
                else:
                    status = "changes_requested"
                    ticket_stage = "dev"  # 测试戳穿了实现，下一轮回开发段重做
            elif stage == DOC_FRESH_STAGE:
                # 测试已过、还没合并：按本轮 diff 同步文档与注释，越界就退回开发段
                if self._docs_stage(pid, tid, n, project, ticket, attempt, repo, base) == "passed":
                    status = "ready_to_merge"
                else:
                    status = "changes_requested"
                    ticket_stage = "dev"
            else:
                if self._dev_stage(pid, tid, n, project, ticket, attempt, repo, base) == "passed":
                    status = "passed"
                    auto_next = "test"
                else:
                    status = "changes_requested"
        except Exception as exc:  # noqa: BLE001 - 线程异常必须落盘
            status = "blocked"
            if isinstance(exc, FactoryError):
                attempt["error"] = exc.message
                attempt["error_code"] = exc.code
                attempt["error_hint"] = exc.hint
            else:
                attempt["error"] = f"{type(exc).__name__}: {exc}"
                attempt["error_code"] = "unexpected"
                attempt["error_hint"] = "把这条 error 原文贴给维护者；先在仓库里手动跑一遍 git 命令，确认工作区可用"
            error("factory", "尝试失败", project=pid, ticket=tid, attempt=n,
                  error=attempt["error"][:300])
        if cancel.is_set():
            # 人按了「强制终止」：这一轮不管跑到哪都作废，不能把半截结果当通过
            status = "cancelled"
            auto_next = ""
            attempt["error"] = "被人工强制终止，这一轮作废"
            attempt["error_code"] = "cancelled"
            attempt["error_hint"] = "要接着做就点「再跑一轮」；这轮已产出的东西不算数"
        hb_stop.set()
        try:
            self._cancel_flag_path(pid, tid, n).unlink(missing_ok=True)
        except OSError:
            pass
        attempt.update({
            "status": status, "ended_at": _now(),
            "duration_sec": round(time.monotonic() - started, 1),
        })
        # 工作区回到基线分支，避免下一条工单误以为在工厂分支上工作。
        # 直接 checkout：脏工作区时 git 自己会拒绝，不必先跑一次 git status（大仓库很贵）。
        try:
            base = str(project.get("baseBranch") or "")
            if base and repo and gitops.current_branch(repo) != base:
                gitops.checkout(repo, base)
        except Exception:  # noqa: BLE001 - 收尾失败不影响本轮结论
            pass
        with self._lock:
            self.store.save_attempt(pid, tid, n, attempt)
            ticket = self.store.load_ticket(pid, tid)
            hold = bool((ticket or {}).get("hold"))
            if ticket:
                ticket["stage"] = ticket_stage
                if status == "cancelled":
                    ticket["gate"] = {}
                    self._mark_stage(ticket, stage, "blocked", n)
                    ticket["status"] = "blocked"
                    ticket["blocked"] = (f"第 {n} 轮「{STAGE_LABEL.get(stage, stage)}」"
                                         f"被人工强制终止，这轮结果作废")
                elif status == "awaiting_gate":
                    ticket["gate"] = {"stage": gate_stage, "status": "pending", "attempt": n,
                                      "at": _now(), "by": "", "note": ""}
                    self._mark_stage(ticket, stage, "awaiting_gate", n)
                    ticket["status"] = "awaiting_gate"
                elif auto_next:
                    self._mark_stage(ticket, stage, "passed", n)
                    ticket["gate"] = {}
                    ticket["stage"] = auto_next
                    # 人按了「暂停自动推进」：停在下一段门口等人点「继续」
                    ticket["status"] = "held" if hold else "queued"
                elif status == "ready_to_merge":
                    self._mark_stage(ticket, stage, "passed", n)
                    ticket["gate"] = {}
                    ticket["stage"] = "merge"
                    ticket["status"] = "ready_to_merge"
                else:
                    self._mark_stage(ticket, stage,
                                     "changes_requested" if status == "changes_requested" else "blocked", n)
                    ticket["stage"] = ticket_stage
                    ticket["status"] = status
                    if status == "blocked":
                        ticket["blocked"] = attempt.get("error") or attempt.get("blocked_reason") or ""
                ticket["updated_at"] = _now()
                self.store.save_ticket(ticket)
        info("factory", "尝试结束", project=pid, ticket=tid, attempt=n,
              stage=stage, status=status)
        if auto_next and not hold:
            # 开发过了自动进测试：这一段不需要人拍板，让流水线自己往下走
            try:
                self.start_attempt(pid, tid, {"note": f"{STAGE_LABEL[stage]}通过，自动进入{STAGE_LABEL[auto_next]}"},
                                   actor="factory")
            except FactoryError as exc:
                warn("factory", "下一段没跑起来", project=pid, ticket=tid,
                     stage=auto_next, error=exc.message)
        _TL.cancel = None
        _TL.ref_block, _TL.ref_env = "", {}   # 本轮现场不能泄漏到下一张工单
        _TL.artifacts_pid = ""                # 同上：线程池复用时不带上一个项目
        if _LIVE_RUNS.get(key) is threading.current_thread():
            _LIVE_RUNS.pop(key, None)
            _CANCEL.pop(key, None)
            # 槽位空出来了：把队头放出来跑（放在 finally 末尾，跑完这一轮才轮下一个）
            try:
                self.dispatch_queue()
            except Exception as exc:  # noqa: BLE001 - 放不出来也不能把这轮的收尾搞坏
                warn("factory", "队头没放出来", error=f"{type(exc).__name__}: {exc}")

    def cancel_attempt(self, pid: str, tid: str, actor: str = "local") -> dict:
        """强制终止正在跑的这一轮：杀掉 Agent 进程，这轮结果作废，工单回到 blocked。

        为什么要单独一个开关而不是直接改盘上的状态：Agent 进程还活着的时候改状态，
        它跑完会把自己的结论（可能还是「通过」）写回去，人看到的就是「终止了又自己
        通过」。这里先把取消开关举起来，Agent 被收掉后线程收尾时只能落 cancelled。
        """
        key = (str(self.store.root), pid, tid)
        thread = None
        n = 0
        stage = ""
        with self._lock:
            project = self.store.load_project(pid)
            ticket = self.store.load_ticket(pid, tid)
            if not project or not ticket:
                raise _err("ticket_missing", "项目或工单不存在", "刷新列表后再选", 404)
            if ticket.get("status") == WAITING_STATUS:
                # 还在排队、没真跑：直接从队里撤下来，回到「未开工」
                ticket["status"] = "queued"
                ticket.pop("waiting", None)
                ticket["updated_at"] = _now()
                self.store.save_ticket(ticket)
                info("factory", "已撤出排队", project=pid, ticket=tid, actor=actor)
                return {"ticket": ticket, "canceled": True, "attempt": {}, "from_queue": True}
            if ticket.get("status") not in RUNNING_STATUS:
                raise _err("not_running", "这条工单现在没在跑，不需要终止",
                           "要看当前状态就刷新页面", 409)
            ev = _CANCEL.get(key)
            n = _int(ticket.get("attempt") or 0) or len(ticket.get("attempts") or [])
            stage = str(ticket.get("stage") or "")
            if ev is None:
                # 不是本进程起的轮次：可能是另一个进程（多 worker）在跑，也可能是上一进程
                # 被杀留下的残局。心跳还新鲜就是前者——写个取消请求文件，让对方自己收手。
                if n > 0 and self.heartbeat_age(pid, tid, n) <= HEARTBEAT_FRESH_SEC:
                    try:
                        self.store.write_text(self._cancel_flag_path(pid, tid, n),
                                              json.dumps({"at": _now(), "by": actor}))
                    except OSError as exc:
                        raise _err("cancel_failed", f"终止请求没写进去：{exc}",
                                   "过一会儿再点一次", 500) from exc
                    info("factory", "跨进程终止：已写取消请求", project=pid, ticket=tid,
                         attempt=n, actor=actor)
                    return {"ticket": ticket, "canceled": False, "pending": True,
                            "attempt": {"attempt": n},
                            "hint": "那一轮跑在别的进程里，已经通知它收手；几秒后刷新看状态"}
                raise _err("not_running", "这条工单没有在本服务进程里跑",
                           "它可能是上次服务被杀留下的，点「再跑一轮」会重新开工", 409)
            ev.set()
            thread = _LIVE_RUNS.get(key)
        info("factory", "人工强制终止", project=pid, ticket=tid, attempt=n, stage=stage,
             actor=actor)
        if thread is not None:
            # 等线程收尾；Agent 进程可能卡在系统调用里，等不到就用下面的兜底直接落盘
            thread.join(timeout=8)
        with self._lock:
            ticket = self.store.load_ticket(pid, tid) or {}
            attempt = self.store.read_attempt(pid, tid, n) or {}
            still = ticket.get("status") in RUNNING_STATUS
            if still:
                ticket["status"] = "blocked"
                ticket["blocked"] = (f"第 {n} 轮「{STAGE_LABEL.get(stage, stage)}」"
                                     f"被人工强制终止，这轮结果作废")
                ticket["gate"] = {}
                self._mark_stage(ticket, stage if stage in STAGES else "dev", "blocked", n)
                ticket["updated_at"] = _now()
                self.store.save_ticket(ticket)
                if attempt:
                    attempt.update({"status": "cancelled", "ended_at": _now(),
                                    "error": "被人工强制终止，这一轮作废",
                                    "error_code": "cancelled",
                                    "error_hint": "要接着做就点「再跑一轮」；这轮已产出的东西不算数"})
                    self.store.save_attempt(pid, tid, n, attempt)
            # 这一轮被收掉了，槽位空出来，队头可以进来了
            try:
                self.dispatch_queue()
            except Exception as exc:  # noqa: BLE001
                warn("factory", "队头没放出来", error=f"{type(exc).__name__}: {exc}")
            return {"ticket": ticket, "canceled": True,
                    "attempt": self.store.read_attempt(pid, tid, n) or attempt}

    # ---------------- 各阶段 ----------------
    def _dev_stage(self, pid: str, tid: str, n: int, project: dict, ticket: dict,
                   attempt: dict, repo: str, base: str) -> str:
        if not gitops.is_clean(repo):
            raise _err("repo_dirty", "仓库有未提交改动，工厂不会覆盖你的工作区",
                       "先在仓库里 git commit 或 git stash，再点「再跑一轮」")
        base_sha = gitops.head_sha(repo, base)
        # 上一轮已经提交、但这张工单还没合并时，新分支从上一轮的提交接上，
        # 而不是从基线重开——否则复核退回一次，前面做好的改动就全丢了。
        # 只认「有提交」的轮次：测试段那轮没有 commit，不能拿它当续跑起点
        rewind_at = str((ticket.get("rewind") or {}).get("at") or "")
        prev_runs = [a for a in self.store.list_attempts(pid, tid)
                     if _int(a.get("attempt") or 0) < n and str(a.get("commit") or "")
                     and str(a.get("started_at") or "") > rewind_at]
        prev_commit = str((prev_runs[-1] if prev_runs else {}).get("commit") or "")
        start_sha = prev_commit if gitops.commit_exists(repo, prev_commit) else base_sha
        gitops.create_branch(repo, attempt["branch"], start_sha)
        attempt["base_sha"] = base_sha
        attempt["start_sha"] = start_sha
        attempt["continued_from"] = start_sha if start_sha != base_sha else ""

        dev_prompt = (self._impl_prompt(ticket, project, n, attempt["continued_from"], repo)
                      + self._attach_note(pid, tid))
        self._save_prompt(pid, tid, n, "dev", dev_prompt, project.get("agent") or "", repo)
        result = self._agent(
            dev_prompt, repo,
            f"factory_{tid}_{n}", agent=project.get("agent") or "")
        attempt["agent_ok"] = bool(result.get("ok"))
        attempt["agent_error"] = result.get("error") or ""
        attempt["agent_output"] = str(result.get("output") or "")[:2000]

        files = gitops.changed_files(repo)
        attempt["changes"] = files
        # 改了哪些文件是最硬的证据：没定工程就按它定，定了就看看有没有越界
        attempt["scopeDrift"] = self._learn_scope(project, ticket, files)
        ticket = self.store.load_ticket(pid, tid) or ticket
        if not result.get("ok") and not files:
            raise _err("agent_failed",
                       f"Agent 执行失败：{str(result.get('error') or '未知错误')[:200]}",
                       "先在本机手动跑一次这个 Agent，确认它能读到仓库；再检查项目的执行 Agent 配置")
        if not files:
            raise _err("agent_noop", "Agent 本轮没有改动任何文件，所以没有产生 PR",
                       "在工单说明里写清要改哪个文件、改成什么样；或把执行 Agent 换成另一个再试")
        attempt["commit"] = gitops.add_all_commit(repo, f"factory: {ticket.get('title')} (#{tid} r{n})")
        patch, stat = gitops.collect_changes(repo, base_sha)
        self.store.write_text(self.store.attempt_dir(pid, tid, n) / "diff.patch", patch)
        attempt["diffstat"] = stat[:2000]
        attempt["artifact"] = (
            f"提交 {str(attempt['commit'])[:7]} · {len(files)} 个文件\n"
            + "\n".join(f"- {f}" for f in files[:40])
            + "\n\n" + str(result.get("output") or "")[:2000]
        )

        with self._lock:
            ticket = self.store.load_ticket(pid, tid) or ticket
            ticket["status"] = "reviewing"
            ticket["pr"] = {"branch": attempt["branch"], "base": base, "base_sha": base_sha,
                            "head_sha": attempt["commit"], "files": len(files)}
            self.store.save_ticket(ticket)

        review = {"status": "not_run", "verdict": "", "comments": []}
        if project.get("requireReview", True):
            review = self._review(project, ticket, patch, repo, pid, tid, n)
        else:
            review = {"status": "skipped", "verdict": "approve",
                      "comments": ["项目关闭了 Agent 复核，提交后直接进测试段"]}
        attempt["review"] = review
        self.store.save_attempt(pid, tid, n, attempt)
        if review.get("verdict") == "approve":
            return "passed"
        attempt["blocked_reason"] = f"代码复核未通过（{review.get('status')}）"
        return "changes_requested"

    # ---------------- 测试用例：先出清单，人改完再执行 ----------------
    @staticmethod
    def _parse_json_list(text: str) -> list:
        """从 Agent 回复里抠出 JSON 数组；模型爱加寒暄和 ``` 围栏，这里容错。"""
        raw = str(text or "")
        blocks = re.findall(r"```[a-zA-Z]*\n([\s\S]*?)```", raw)
        for chunk in [*blocks, raw]:
            start, end = chunk.find("["), chunk.rfind("]")
            if start < 0 or end <= start:
                continue
            try:
                data = json.loads(chunk[start:end + 1])
            except ValueError:
                continue
            if isinstance(data, list):
                return data
        return []

    @staticmethod
    def _norm_cases(items: list) -> list[dict]:
        out: list[dict] = []
        for item in items[:MAX_CASES]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("name") or "").strip()[:120]
            if not title:
                continue
            steps = item.get("steps")
            if isinstance(steps, str):
                steps = [x.strip() for x in steps.splitlines() if x.strip()]
            steps = [str(x)[:300] for x in (steps or [])][:12]
            out.append({
                "id": f"C{len(out) + 1}", "title": title, "steps": steps,
                "expect": str(item.get("expect") or item.get("expected") or "")[:300],
            })
        return out

    def _cases_prompt(self, ticket: dict, project: dict, patch: str, why: str) -> str:
        ac = "\n".join(f"- {x}" for x in (ticket.get("acceptance") or [])) or "- （无显式验收条件）"
        design = self._stage_doc(ticket, "design")
        design = design[:6000] if design else "（没有方案设计文档）"
        prev = ""
        cases = ticket.get("testCases") or {}
        if cases.get("status") == "rejected" and cases.get("note"):
            prev = f"\n上一版用例被退回的理由（必须处理）：\n- {cases['note']}\n"
        return (
            f"你在一个软件工厂里做「测试」的准备步骤：先写用例清单，人工复核通过后才会照着执行。\n"
            f"仓库：{project.get('repo')}（基线分支 {project.get('baseBranch')}）。\n"
            f"{self._scope_block(project, ticket)}\n"
            f"工单：{ticket['title']}\n{ticket.get('brief') or ''}\n\n"
            f"验收条件：\n{ac}\n{self._ref_block(project)}{prev}{why}\n"
            f"方案设计里的测试点：\n{design}\n\n"
            f"本轮待测改动的 diff（最多 {MAX_PROMPT_DIFF} 字符）：\n{patch[:MAX_PROMPT_DIFF] or '（没有 diff）'}\n\n"
            "只输出一个 JSON 数组，不要寒暄、不要解释、不要 Markdown 围栏。每个元素：\n"
            '{"title": "一句话说测什么", "steps": ["按顺序的操作步骤，能照着做"], "expect": "可观察的预期结果"}\n'
            "要求：\n"
            "- 5 到 10 条，覆盖验收条件的每一条；只测这次改动碰到的行为，不做回归大扫除\n"
            "- 步骤写具体到能执行（跑什么命令、点哪里、输入什么），别写「验证功能正常」这种空话\n"
            "- 预期结果写成可判断真假的现象或断言，能被一条命令或一次观察确认"
        )

    def _prev_dev(self, pid: str, tid: str, n: int) -> dict | None:
        """本轮要测的那次开发提交：最近一轮带 commit 的轮次。"""
        for a in reversed(self.store.list_attempts(pid, tid)):
            if _int(a.get("attempt") or 0) < n and a.get("commit") and a.get("branch"):
                return a
        return None

    def _cases_stage(self, pid: str, tid: str, n: int, project: dict,
                     ticket: dict, attempt: dict) -> None:
        """测试前的用例清单：只读仓库，不跑门禁、不改文件。"""
        prev = self._prev_dev(pid, tid, n)
        if not prev:
            raise _err("no_dev_commit", "还没有可测的提交", "先在「开发」段跑一轮，产出提交再测")
        repo = str(self._repo_for(project, ticket) or project.get("repo") or "")
        patch = ""
        try:
            patch = gitops.diff_range(repo, str(prev.get("base_sha") or ""),
                                      str(prev.get("commit") or "")) or ""
        except Exception:  # noqa: BLE001 - 拿不到 diff 也要能出用例
            patch = ""
        why = ""
        found = re.search(r"原因[:：]\s*(.+)", str(attempt.get("note") or ""))
        if found:
            why = f"这次为什么要重跑测试：{found.group(1).strip()}\n"
        prompt = self._cases_prompt(ticket, project, patch, why)
        self._save_prompt(pid, tid, n, "test_cases", prompt, project.get("agent") or "", repo)
        result = self._agent(prompt, repo, f"factory_{tid}_cases_{n}",
                             agent=project.get("agent") or "")
        attempt["agent_ok"] = bool(result.get("ok"))
        attempt["agent_error"] = result.get("error") or ""
        cases = self._norm_cases(self._parse_json_list(str(result.get("output") or "")))
        if not cases:
            raise _err("cases_empty", "Agent 没给出可用的用例清单",
                       "确认执行 Agent 能读仓库；或在工单说明里把要测的行为写具体，再重跑一轮")
        attempt["cases"] = cases
        attempt["tested_from"] = _int(prev.get("attempt") or 0)
        # 不在这一轮写 commit/branch：这一轮只是在读代码出清单，写了会被当成「有提交的轮次」，
        # 后面执行用例时会拿一个不存在于仓库的分支去 checkout。
        lines = [f"待测提交 {str(prev.get('commit') or '')[:7]}（来自第 {attempt['tested_from']} 轮开发）", "",
                 f"用例清单 · {len(cases)} 条（等人工复核）"]
        for c in cases:
            lines.append(f"\n{c['id']} · {c['title']}")
            for i, st in enumerate(c["steps"], 1):
                lines.append(f"  {i}. {st}")
            if c["expect"]:
                lines.append(f"  预期：{c['expect']}")
        attempt["artifact"] = "\n".join(lines)[:20000]
        self.store.write_text(self.store.attempt_dir(pid, tid, n) / "test-cases.json",
                              json.dumps(cases, ensure_ascii=False, indent=2))
        with self._lock:
            tk = self.store.load_ticket(pid, tid) or ticket
            tk["testCases"] = {"status": "pending", "attempt": n, "at": _now(),
                               "by": "", "note": "", "cases": cases,
                               "commit": str(prev.get("commit") or ""),
                               "tested_from": attempt["tested_from"]}
            self.store.save_ticket(tk)

    def _run_cases(self, pid: str, tid: str, n: int, project: dict, ticket: dict,
                   attempt: dict, repo: str) -> list[dict]:
        """复核通过后，让 Agent 照清单一条条执行，给出每条的真假。"""
        cases = (ticket.get("testCases") or {}).get("cases") or attempt.get("cases") or []
        if not cases:
            return []
        body = json.dumps([{"id": c["id"], "title": c["title"],
                            "steps": c["steps"], "expect": c["expect"]} for c in cases],
                          ensure_ascii=False, indent=2)
        prompt = (
            f"你在一个软件工厂里做「测试」：按人工复核过的用例清单，在当前仓库里逐条执行。\n"
            f"仓库：{project.get('repo')}；当前在分支 {gitops.current_branch(repo)}，"
            f"待测提交 {str(attempt.get('commit') or '')[:7]}。\n"
            f"{self._scope_block(project, ticket)}\n"
            f"工单：{ticket['title']}\n{ticket.get('brief') or ''}\n\n"
            f"用例清单：\n{body}\n\n"
            "要求：\n"
            "- 逐条真跑：该跑命令就跑命令，该读代码就按步骤核对，不要只看代码猜结论\n"
            "- 不要改仓库里的任何文件，不要 commit、不要 push；需要临时文件就放到 /tmp 或系统临时目录\n"
            "- 只输出一个 JSON 数组，不要寒暄、不要 Markdown 围栏，元素形如\n"
            '{"id": "C1", "status": "pass 或 fail", "note": "怎么验的 + 看到的现象，失败时写清实际结果"}'
        )
        self._save_prompt(pid, tid, n, "test_run", prompt, project.get("agent") or "", repo)
        result = self._agent(prompt, repo, f"factory_{tid}_testexec_{n}",
                             agent=project.get("agent") or "")
        raw = str(result.get("output") or "")
        got = {}
        for item in self._parse_json_list(raw):
            if not isinstance(item, dict):
                continue
            key = str(item.get("id") or "").strip()
            state = str(item.get("status") or item.get("result") or "").strip().lower()
            if state in {"pass", "passed", "ok", "true", "通过"}:
                state = "pass"
            elif state in {"fail", "failed", "false", "不通过", "失败"}:
                state = "fail"
            else:
                state = "unknown"
            got[key] = {"status": state, "note": str(item.get("note") or item.get("detail") or "")[:600]}
        rows = []
        for c in cases:
            hit = got.get(c["id"]) or next(
                (v for k, v in got.items() if k and k.upper() == c["id"].upper()), None)
            rows.append({**c, **({"status": hit["status"], "note": hit["note"]} if hit else
                                 {"status": "unknown", "note": "Agent 没给这条结论"})})
        # 一条结论都没解析出来时不能当通过：全部标成未验证，下一轮重做
        if not got:
            why = ("执行 Agent 出错：" + str(result.get("error") or "")[:200]) if not result.get("ok") \
                else "Agent 没按格式回结果"
            rows = [{**c, "status": "unknown", "note": why} for c in cases]
        attempt["caseResults"] = rows
        return rows

    def _test_stage(self, pid: str, tid: str, n: int, project: dict, ticket: dict,
                    attempt: dict, repo: str, base: str) -> str:
        prev = self._prev_dev(pid, tid, n)
        if not prev:
            raise _err("no_dev_commit", "还没有可测的提交", "先在「开发」段跑一轮，产出提交再测")
        if not gitops.is_clean(repo):
            raise _err("repo_dirty", "仓库有未提交改动，工厂不会覆盖你的工作区",
                       "先在仓库里 git commit 或 git stash，再重跑测试段")
        branch = str(prev.get("branch") or "")
        gitops.checkout(repo, branch)
        attempt["branch"] = branch
        attempt["commit"] = str(prev.get("commit") or "")
        attempt["base_sha"] = str(prev.get("base_sha") or "")
        attempt["tested_from"] = _int(prev.get("attempt") or 0)
        with self._lock:
            ticket = self.store.load_ticket(pid, tid) or ticket
            ticket["status"] = "ci_running"
            ticket["stage"] = "test"
            self.store.save_ticket(ticket)

        # 先按人工复核过的用例逐条执行，再跑门禁：两条都要过才算测试通过
        case_rows = self._run_cases(pid, tid, n, project, ticket, attempt, repo)
        with self._lock:
            tk = self.store.load_ticket(pid, tid) or ticket
            tc = dict(tk.get("testCases") or {})
            if case_rows:
                tc["cases"] = [{k: c[k] for k in ("id", "title", "steps", "expect")} for c in case_rows]
                tc["lastResults"] = [{k: c.get(k) for k in ("id", "title", "status", "note")} for c in case_rows]
                tc["ranAttempt"] = n
                tk["testCases"] = tc
                self.store.save_ticket(tk)

        ci = self._ci(project, attempt, n, repo, pid, tid)
        attempt["ci"] = ci
        rows = ci.get("checks") or []
        lines = [f"待测提交 {attempt['commit'][:7]}（来自第 {attempt['tested_from']} 轮开发）"]
        if case_rows:
            ok = sum(1 for c in case_rows if c.get("status") == "pass")
            bad = [c for c in case_rows if c.get("status") != "pass"]
            lines.append(f"用例执行：{len(case_rows)} 条，通过 {ok}，未通过 {len(bad)}")
            for c in case_rows:
                lines.append(f"- {c['id']} · {c.get('status')} · {c['title']}"
                             + (f" · {c.get('note')}" if c.get("note") else ""))
            lines.append("")
        lines.append(f"门禁结论：{ci.get('status')} {ci.get('verdict') or ''}".strip())
        for r in rows:
            lines.append(f"- {r.get('id')} · {r.get('status')} · {str(r.get('detail') or '')[:120]}")
        attempt["artifact"] = "\n".join(lines)[:20000]
        self.store.write_text(self.store.attempt_dir(pid, tid, n) / "test.md", attempt["artifact"])
        self.store.save_attempt(pid, tid, n, attempt)
        case_bad = [c for c in case_rows if c.get("status") != "pass"]
        if ci.get("status") in {"pass", "none"} and not case_bad:
            return "passed"
        if case_bad:
            attempt["blocked_reason"] = ("测试用例没过：" +
                                         "、".join(f"{c['id']} {c['title']}" for c in case_bad[:3]))
        else:
            attempt["blocked_reason"] = f"测试未通过：{ci.get('verdict') or ci.get('status')}"
        return "changes_requested"

    # ---------------- 文档保鲜 ----------------
    DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")
    COMMENT_PREFIXES = ("#", "//", "/*", "*", "<!--", "-->", '"""', "'''")

    @staticmethod
    def _is_doc_file(path: str, doc_paths: list[str]) -> bool:
        p = str(path or "").replace("\\", "/").lstrip("./")
        for d in doc_paths:
            d = str(d or "").replace("\\", "/").strip("/")
            if d and (p == d or p.startswith(d + "/")):
                return True
        return p.lower().endswith(FactoryService.DOC_SUFFIXES)

    @staticmethod
    def _patch_chunks(patch: str) -> dict[str, list[str]]:
        """把一整份 diff 按文件切开，键是 b 侧路径。"""
        chunks: dict[str, list[str]] = {}
        cur = ""
        for line in (patch or "").splitlines():
            if line.startswith("diff --git "):
                parts = line.split()
                cur = parts[-1][2:] if len(parts) >= 4 and parts[-1].startswith("b/") else ""
                if cur:
                    chunks[cur] = []
            elif cur:
                chunks[cur].append(line)
        return chunks

    def _docs_scope_check(self, files: list[str], doc_paths: list[str],
                          patch: str) -> tuple[bool, str, list[str]]:
        """只看这一轮会不会把业务代码改了：文档文件放行，其余文件只允许动注释。"""
        chunks = self._patch_chunks(patch)
        bad: list[str] = []
        for path in files:
            if self._is_doc_file(path, doc_paths):
                continue
            lines = chunks.get(str(path).replace("\\", "/"), [])
            if not lines:
                # 拿不到 diff 就不敢放行：宁可退回让人看一眼
                bad.append(f"{path}（没有可核对的 diff）")
                continue
            for line in lines:
                if line.startswith(("+++", "---", "@@")):
                    continue
                if not line or line[0] not in "+-":
                    continue
                body = line[1:].strip()
                if not body or body.startswith(self.COMMENT_PREFIXES):
                    continue
                bad.append(f"{path}: {body[:120]}")
                break
        if bad:
            return False, "这些改动不是文档，也不是注释", bad[:20]
        return True, "", []

    def _docs_prompt(self, ticket: dict, project: dict, n: int, patch: str,
                     repo_dir: str = "") -> str:
        doc_paths = _normalise_doc_paths(project.get("docPaths"))
        allowed = "\n".join(f"- {p}" for p in doc_paths)
        if len(patch) > MAX_PROMPT_DIFF:
            patch = patch[:MAX_PROMPT_DIFF] + "\n…（diff 过长已截断）"
        design = self._stage_doc(ticket, "design")
        design_block = f"\n已通过人工复核的方案设计：\n{design[:3000]}\n" if design else ""
        work_dir = repo_dir or project["repo"]
        where = f"仓库：{work_dir}（分支上已经有这一轮做好的改动）。\n"
        if os.path.abspath(work_dir) != os.path.abspath(str(project["repo"])):
            where += (f"这是工厂的工作副本（主仓库 {project['repo']} 的一份克隆），"
                      "只在这个目录里改。\n")
        return (
            f"你在一个软件工厂里做「文档保鲜」，这是本段第 "
            f"{self._stage_round(ticket['project'], ticket['id'], DOC_FRESH_STAGE, n)} 轮"
            f"（工单累计第 {n} 次）。代码已经改完、门禁已通过，"
            "现在只做一件事：让文档和注释跟上这次改动。\n"
            f"{where}\n"
            f"工单：{ticket['title']}\n{ticket.get('brief') or ''}\n\n"
            f"允许改的路径（只能改这些）：\n{allowed}\n"
            "其余位置只允许改注释和 docstring，不许动任何一行逻辑。\n"
            "禁止：改业务逻辑、改测试、改门禁脚本、动依赖和配置、执行 git 命令、"
            "把没做的事写成已完成。\n"
            f"{self._ref_block(project)}{self._addendum_block(ticket)}{design_block}\n"
            f"本轮代码改动：\n```diff\n{patch}\n```\n\n"
            "先按上面的 diff 判断哪些文档真的被这次改动影响，再改文件；"
            "判断没影响就一个文件都别改。改完用固定几节说明：\n"
            "## 改了哪些文档\n每条写路径与改了什么。\n"
            "## 每条改动的依据\n对应 diff 里的哪处改动。\n"
            "## 顺手改的注释\n改了哪些文件的注释；没有就写「无」。\n"
            "## 判断为不需要改的地方及理由\n避免下一轮重复判断。\n"
            "## 遗留问题\n文档里已经对不上、但本轮不适合改的点；没有就写「无」。"
        )

    def _docs_stage(self, pid: str, tid: str, n: int, project: dict, ticket: dict,
                    attempt: dict, repo: str, base: str) -> str:
        prev = self._prev_dev(pid, tid, n)
        if not prev:
            raise _err("no_dev_commit", "还没有可保鲜的提交",
                       "先在「开发」段跑一轮，产出提交再做文档保鲜")
        if not gitops.is_clean(repo):
            raise _err("repo_dirty", "仓库有未提交改动，工厂不会覆盖你的工作区",
                       "先在仓库里 git commit 或 git stash，再重跑文档保鲜")
        branch = str(prev.get("branch") or "")
        gitops.checkout(repo, branch)
        attempt["branch"] = branch
        attempt["commit"] = str(prev.get("commit") or "")
        attempt["base_sha"] = str(prev.get("base_sha") or "")
        attempt["docs_from"] = _int(prev.get("attempt") or 0)
        with self._lock:
            ticket = self.store.load_ticket(pid, tid) or ticket
            ticket["status"] = "implementing"
            ticket["stage"] = DOC_FRESH_STAGE
            self.store.save_ticket(ticket)

        before = gitops.head_sha(repo, branch)
        attempt["docs_before"] = before
        # 给 Agent 看的是「这一轮已经改了什么」，不是全部历史
        try:
            code_patch = gitops.diff_patch(repo, str(attempt["base_sha"] or before))
        except Exception:  # noqa: BLE001 - 拿不到 diff 也要让这段能跑，提示词里会说明
            code_patch = ""
        prompt = (self._docs_prompt(ticket, project, n, code_patch, repo)
                  + self._attach_note(pid, tid))
        self._save_prompt(pid, tid, n, DOC_FRESH_STAGE, prompt,
                          project.get("agent") or "", repo)
        result = self._agent(prompt, repo, f"factory_{tid}_{DOC_FRESH_STAGE}_{n}",
                             agent=project.get("agent") or "")
        attempt["agent_ok"] = bool(result.get("ok"))
        attempt["agent_error"] = result.get("error") or ""
        attempt["agent_output"] = str(result.get("output") or "")[:2000]
        note = self._artifact_text(str(result.get("output") or ""))

        files = gitops.changed_files(repo)
        attempt["changes"] = files
        doc_paths = _normalise_doc_paths(project.get("docPaths"))
        folder = self.store.attempt_dir(pid, tid, n)
        if not files:
            # 没有文档需要改不算失败：但要说清为什么，别让「啥也没干」混过去
            attempt["artifact"] = ("本轮没有文档需要更新（Agent 未改动任何文件）\n\n"
                                   + note)[:20000]
            self.store.write_text(folder / "docs.md", attempt["artifact"])
            self.store.save_attempt(pid, tid, n, attempt)
            return "passed"

        check_patch = gitops.diff_worktree(repo, before)
        ok, reason, bad = self._docs_scope_check(files, doc_paths, check_patch)
        if not ok:
            attempt["docs_patch"] = bad
            attempt["blocked_reason"] = f"文档保鲜越界：{reason}"
            attempt["artifact"] = (
                f"{reason}\n" + "\n".join(f"- {x}" for x in bad)
                + f"\n\n允许改的路径：{', '.join(doc_paths)}\n\n" + note
            )[:20000]
            self.store.write_text(folder / "docs.md", attempt["artifact"])
            self.store.write_text(folder / "docs_scope.patch", check_patch[:400_000])
            self.store.save_attempt(pid, tid, n, attempt)
            return "changes_requested"

        attempt["commit"] = gitops.add_all_commit(
            repo, f"factory: docs refresh (#{tid} r{n})")
        patch, stat = gitops.collect_changes(repo, str(attempt["base_sha"] or before))
        self.store.write_text(folder / "docs.patch", patch[:400_000])
        attempt["diffstat"] = stat[:2000]
        attempt["artifact"] = (
            f"文档保鲜提交 {str(attempt['commit'])[:7]} · {len(files)} 个文件\n"
            + "\n".join(f"- {f}" for f in files[:40])
            + "\n\n" + note
        )[:20000]
        self.store.write_text(folder / "docs.md", attempt["artifact"])
        self.store.save_attempt(pid, tid, n, attempt)
        return "passed"

    # ---------------- 人工复核（分析与设计段的闸门） ----------------
    @staticmethod
    def _log_transfer(ticket: dict, frm: str, to: str, by: str,
                      note: str = "", source: str = "local") -> None:
        """派单留一行：谁把单从谁手里交给了谁、为什么。

        只存最终 assignee 的话，事后只看到「这单是某人的」，说不清是「一开始就是他」
        还是「被人转过来的」。转派本身就是一次责任交接，得留链。
        """
        rows = list(ticket.get("transfers") or [])
        rows.append({"at": _now(), "from": str(frm or ""), "to": str(to or ""),
                     "by": str(by or ""), "note": str(note or "")[:200],
                     "source": str(source or "local")})
        ticket["transfers"] = rows[-200:]
        ticket["assignee"] = str(to or "")

    @staticmethod
    def _mark_stage(ticket: dict, stage: str, state: str, attempt: int = 0,
                    by: str = "") -> None:
        rows = [r for r in (ticket.get("stages") or []) if r.get("stage") != stage]
        row = {"stage": stage, "state": state, "attempt": attempt, "at": _now()}
        # 谁在这一段做的决定：门禁通过/退回都记人名，账本才追得回人
        if by:
            row["by"] = by
        rows.append(row)
        order = {s: i for i, s in enumerate(STAGES)}
        rows.sort(key=lambda r: order.get(str(r.get("stage")), 99))
        ticket["stages"] = rows

    def stage_gate(self, pid: str, tid: str, action: str, note: str = "",
                   actor: str = "local") -> dict:
        """分析/设计段的闸门：通过就往下走，退回就重做这一阶段。"""
        with self._lock:
            ticket = self.store.load_ticket(pid, tid)
            if not ticket:
                raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后重试", 404)
            if ticket.get("status") != "awaiting_gate":
                raise _err("gate_not_pending", "当前没有等人工复核的产物",
                           "先让这一阶段跑一轮，产物出来才会出现复核按钮", 409)
            gate = ticket.get("gate") or {}
            stage = str(gate.get("stage") or ticket.get("stage") or "analysis")
            act = str(action or "").strip()
            if act not in {"approve", "reject"}:
                raise _err("gate_action_invalid", "复核动作只能是 approve 或 reject",
                           "点「通过继续」或「退回重做」")
            text = str(note or "").strip()[:1000]
            if act == "reject" and not text:
                raise _err("gate_note_empty", "退回必须写清哪里不行",
                           "把要改的点写进退回理由，下一轮 Agent 会照着改")
            if stage == TEST_CASE_GATE:
                # 测试用例复核：通过就照这份清单执行，退回就重出清单
                ticket["testCases"] = {**(ticket.get("testCases") or {}),
                                       "status": "approved" if act == "approve" else "rejected",
                                       "note": text, "by": actor, "at": _now()}
                ticket["gate"] = {**gate, "status": "approved" if act == "approve" else "rejected",
                                  "note": text, "at": _now(), "by": actor}
                self._mark_stage(ticket, "test",
                                 "approved" if act == "approve" else "rejected",
                                 _int(gate.get("attempt") or 0), by=actor)
                ticket["stage"] = "test"
                ticket["status"] = "queued"
                ticket["blocked"] = ""
                ticket["updated_at"] = _now()
                self.store.save_ticket(ticket)
            else:
                ticket["gate"] = {**gate, "status": "approved" if act == "approve" else "rejected",
                                  "note": text, "at": _now(), "by": actor}
                self._mark_stage(ticket, stage, "approved" if act == "approve" else "rejected",
                                 _int(gate.get("attempt") or 0), by=actor)
                nxt = ""
                if act == "approve":
                    nxt = next_stage(stage)
                    ticket["stage"] = nxt
                ticket["status"] = "queued"
                ticket["blocked"] = ""
                ticket["updated_at"] = _now()
                self.store.save_ticket(ticket)
        # 两种结论都往下走：通过进下一段，退回就在本段按理由重做，不用人再点一次
        if stage == TEST_CASE_GATE:
            note2 = ("测试用例复核通过，按这份清单执行" if act == "approve"
                     else f"测试用例被退回，按意见重出清单：{text}")
        else:
            note2 = (f"{STAGE_LABEL.get(stage, stage)}复核通过，"
                     f"进入{STAGE_LABEL.get(next_stage(stage), '')}"
                     if act == "approve" else
                     f"{STAGE_LABEL.get(stage, stage)}被退回，按复核意见重做")
        try:
            self.start_attempt(pid, tid, {"note": note2}, actor=actor)
        except FactoryError as exc:
            warn("factory", "复核后没跑起来", project=pid, ticket=tid,
                 stage=("test" if stage == TEST_CASE_GATE else stage), error=exc.message)
        info("factory", "阶段复核", project=pid, ticket=tid, stage=stage, action=act, actor=actor)
        return self.get_ticket(pid, tid)

    def save_test_cases(self, pid: str, tid: str, body: dict,
                        actor: str = "local") -> dict:
        """人工改用例内容：等复核时改，复核通过、还没开跑前也能改最后一版。"""
        rows = body.get("cases")
        if not isinstance(rows, list):
            raise _err("cases_invalid", "用例要传一个数组", "刷新页面后重新编辑")
        cleaned = []
        for i, row in enumerate(rows[:MAX_CASES]):
            if not isinstance(row, dict):
                raise _err("cases_invalid", "用例必须是对象数组", "刷新页面后重新编辑")
            title = str(row.get("title") or "").strip()[:120]
            if not title:
                raise _err("case_title_empty", f"第 {i + 1} 条用例没有标题",
                           "标题一句话说清测什么，空标题的用例没法执行")
            steps = row.get("steps")
            if isinstance(steps, str):
                steps = [x.strip() for x in steps.splitlines() if x.strip()]
            steps = [str(x)[:300] for x in (steps or []) if str(x).strip()][:12]
            cleaned.append({"id": f"C{i + 1}", "title": title, "steps": steps,
                            "expect": str(row.get("expect") or "")[:300]})
        if not cleaned:
            raise _err("cases_empty", "用例不能全删", "至少留一条要验的行为")
        with self._lock:
            ticket = self.store.load_ticket(pid, tid)
            if not ticket:
                raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后重试", 404)
            if ticket.get("status") in RUNNING_STATUS:
                raise _err("ticket_running", "这一轮正在跑，跑完再改用例",
                           "等这一轮出结果，或先强制终止", 409)
            cases = dict(ticket.get("testCases") or {})
            if not cases.get("cases"):
                raise _err("cases_none", "这条工单还没有用例可改",
                           "先跑一轮测试段，让它先出用例清单")
            cases["cases"] = cleaned
            cases["edited_by"] = actor
            cases["edited_at"] = _now()
            ticket["testCases"] = cases
            ticket["updated_at"] = _now()
            self.store.save_ticket(ticket)
        info("factory", "改用例", project=pid, ticket=tid, count=len(cleaned), actor=actor)
        return self.get_ticket(pid, tid)

    def set_hold(self, pid: str, tid: str, hold: bool, actor: str = "local") -> dict:
        """人工暂停自动推进：开发段过了不再自动进测试，等人点「继续」。"""
        with self._lock:
            ticket = self.store.load_ticket(pid, tid)
            if not ticket:
                raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后重试", 404)
            if ticket.get("status") == "merged":
                raise _err("ticket_merged", "这条工单已经合并了", "合并后的工单不用再暂停")
            ticket["hold"] = bool(hold)
            ticket["hold_at"] = _now() if hold else ""
            ticket["hold_by"] = actor if hold else ""
            ticket["updated_at"] = _now()
            self.store.save_ticket(ticket)
        info("factory", "暂停开关", project=pid, ticket=tid, hold=bool(hold), actor=actor)
        return self.get_ticket(pid, tid)

    def rewind(self, pid: str, tid: str, target: str, note: str = "",
               actor: str = "local") -> dict:
        """把工单打回需求分析/方案设计段重来：开发或测试中发现方案要调时用。

        历史提交不删，但下一轮开发从基线重做，不再从上一轮提交续跑，
        免得基于已经作废的方案继续往上叠代码。
        """
        tgt = str(target or "").strip()
        if tgt not in {"analysis", "design"}:
            raise _err("rewind_stage_invalid", "只能打回需求分析或方案设计",
                       "点「打回需求分析」或「打回方案设计」")
        text = str(note or "").strip()[:1000]
        if not text:
            raise _err("rewind_note_empty", "打回必须写清为什么要重来",
                       "把要调整的点写进理由，下一轮会照着改")
        with self._lock:
            ticket = self.store.load_ticket(pid, tid)
            if not ticket:
                raise _err("ticket_missing", f"工单「{tid}」不存在", "刷新列表后重试", 404)
            if ticket.get("status") in {"implementing", "ci_running", "reviewing"}:
                raise _err("ticket_running", "这条工单正在跑，等这一轮出结果再打回",
                           "本轮结束后状态会变，再点打回", 409)
            if ticket.get("status") == "merged":
                raise _err("ticket_merged", "已合并的工单不能打回", "要改就新建一条工单")
            frm = str(ticket.get("stage") or "")
            ticket["rewind"] = {"at": _now(), "from": frm, "to": tgt, "by": actor, "note": text}
            keep = []
            for st in (ticket.get("stages") or []):
                k = str(st.get("stage") or "")
                if k in STAGES and STAGES.index(k) <= STAGES.index(tgt):
                    keep.append(st)
            ticket["stages"] = keep
            self._mark_stage(ticket, tgt, "rewound", by=actor)
            ticket["stage"] = tgt
            ticket["status"] = "queued"
            ticket["blocked"] = ""
            ticket["gate"] = {}
            ticket["pr"] = {}
            ticket["updated_at"] = _now()
        self.store.save_ticket(ticket)
        try:
            self.start_attempt(
                pid, tid,
                {"note": f"被人工从{STAGE_LABEL.get(frm, frm)}打回，重做{STAGE_LABEL[tgt]}：{text}"},
                actor=actor)
        except FactoryError as exc:
            warn("factory", "打回后没跑起来", project=pid, ticket=tid, error=exc.message)
        info("factory", "打回重做", project=pid, ticket=tid, frm=frm, to=tgt, actor=actor)
        return self.get_ticket(pid, tid)

    # ---------------- 文档阶段 prompt ----------------
    @staticmethod
    def _artifact_text(raw: str) -> str:
        text = (raw or "").strip()
        blocks = re.findall(r"```[a-zA-Z]*\n([\s\S]*?)```", text)
        if blocks:
            longest = max(blocks, key=len).strip()
            if len(longest) * 3 >= len(text):
                text = longest
        return text.strip()

    def _stage_doc(self, ticket: dict, stage: str) -> str:
        for a in reversed(self.store.list_attempts(ticket["project"], ticket["id"])):
            if a.get("stage") == stage and a.get("artifact"):
                return str(a["artifact"])
        return ""

    def _addendum_block(self, ticket: dict) -> str:
        """人工补的需求点：复核阶段临时补的，必须和原说明同样算数。"""
        rows = ticket.get("addendum") or []
        if not rows:
            return ""
        lines = [f"- {r.get('text')}" for r in rows if isinstance(r, dict) and r.get("text")]
        if not lines:
            return ""
        return ("\n人工补充的需求点（后补的，优先于上面原文，必须处理）：\n"
                + "\n".join(lines) + "\n")

    @staticmethod
    def _ref_block(project: dict) -> str:
        """把项目的参考材料和提示词拼成一段，三处 prompt 共用。"""
        paths = [p for p in (project.get("refPaths") or []) if p]
        note = str(project.get("refNote") or "").strip()
        if not paths and not note:
            return ""
        lines = ["\n参考材料（先读这些，不要全仓扫）："]
        lines += [f"- {p}" for p in paths]
        if note:
            lines += ["这样用它们：" + note]
        return "\n".join(lines) + "\n"

    def _doc_prompt(self, ticket: dict, project: dict, stage: str, n: int) -> str:
        ac = "\n".join(f"- {x}" for x in (ticket.get("acceptance") or [])) or "- （无显式验收条件）"
        gate = ticket.get("gate") or {}
        prev_note = ""
        if (gate.get("status") == "rejected" and gate.get("note")
                and str(gate.get("stage") or stage) == stage):
            prev_note = f"\n上一版被退回的理由（必须处理）：\n- {gate['note']}\n"
        rw = ticket.get("rewind") or {}
        rw_note = ""
        # 被人工从开发/测试段打回这一段时，把打回理由放进参考信息
        if str(rw.get("to") or "") == stage and rw.get("note"):
            rw_note = f"\n人工打回的理由（必须处理）：\n- {rw['note']}\n"
        head = (
            f"你在一个软件工厂里做「{STAGE_LABEL[stage]}」，"
            f"这是本段第 {self._stage_round(ticket['project'], ticket['id'], stage, n)} 轮"
            f"（工单累计第 {n} 次）。\n"
            f"仓库：{project.get('repo')}（基线分支 {project.get('baseBranch')}）。\n"
            f"{self._scope_block(project, ticket)}\n"
            f"工单：{ticket['title']}\n{ticket.get('brief') or ''}\n\n"
            f"验收条件：\n{ac}\n{self._ref_block(project)}{self._addendum_block(ticket)}{prev_note}{rw_note}\n"
        )
        tail = ("\n只输出这份文档本身（Markdown），不要寒暄、不要复述任务、不要改代码、"
                "不要执行 git 命令。文档会被人工复核，写不实的内容会被退回。")
        if stage == "analysis":
            return head + (
                "输出需求分析，固定这几节：\n"
                "## 要做什么\n一句话说清这次改动的目标，以及从哪个行为上能看出来。\n"
                "## 不做什么\n明确排除的相邻需求，防止后面顺手扩大范围。\n"
                "## 影响面\n列出会碰到的文件、模块、接口、数据结构；不存在的文件也要说清新建在哪。\n"
                "## 验收怎么落地\n逐条把验收条件对应到可观察的现象或可跑的脚本。\n"
                "## 风险与待澄清\n会导致回滚或需要人拍板的点；没有就写「无」。"
            ) + tail
        analysis = self._stage_doc(ticket, "analysis")
        return head + (
            f"上一阶段的需求分析：\n{analysis or '（没有可用的分析文档，按工单原文设计）'}\n\n"
            "输出方案设计，固定这几节：\n"
            "## 改动清单\n按文件列，每行「路径 — 改什么」，只列真正要动的文件。\n"
            "## 关键实现\n每处改法的要点，涉及已有函数就写函数名和所在行附近的位置。\n"
            "## 接口与数据变化\n新增/修改的接口、字段、返回结构；没有就写「无」。\n"
            "## 测试点\n能被独立脚本验证的具体断言，一条一行。\n"
            "## 风险与回滚\n最坏情况怎么退回去。"
        ) + tail

    # ---------------- 门禁 ----------------
    def _ci(self, project: dict, attempt: dict, n: int, repo: str,
            pid: str, tid: str) -> dict:
        checks = self._checks_for(project, self.store.load_ticket(pid, tid) or {})
        if not checks:
            return {"status": "none", "verdict": "", "checks": [],
                    "note": "项目没有配置门禁检查，跳过"}
        folder = self.store.attempt_dir(pid, tid, n)
        script = generate_verify_script(checks, repo, timeout=self.check_timeout)
        self.store.write_text(folder / "verify.py", script)
        evidence_path = folder / "evidence.json"
        started = time.monotonic()
        try:
            proc = subprocess.run(
                [self._python(), str(folder / "verify.py"), str(evidence_path)],
                cwd=repo, capture_output=True, text=True,
                timeout=self.check_timeout + 30, encoding="utf-8", errors="replace",
            )
            code = proc.returncode
            full = (proc.stdout or "") + (proc.stderr or "")
            # 完整输出落盘：卡片里只放尾巴，真要排查得能翻全文
            self.store.write_text(folder / "verify.log", full[-4_000_000:])
            tail = full[-1500:]
        except subprocess.TimeoutExpired:
            return {"status": "fail", "verdict": f"门禁超时（>{self.check_timeout}s）",
                    "checks": [], "duration_sec": round(time.monotonic() - started, 1)}
        except OSError as exc:
            return {"status": "fail", "verdict": f"门禁无法执行：{exc}", "checks": [],
                    "duration_sec": round(time.monotonic() - started, 1)}
        rows = []
        try:
            data = json.loads(evidence_path.read_text(encoding="utf-8"))
            for row in data.get("checks") or []:
                rows.append({"id": row.get("id"), "status": row.get("status"),
                             "observed": str(row.get("observed") or "")[:200]})
        except (OSError, ValueError, TypeError):
            data = None
        # verify.py 自己总是 exit 0，判定必须看证据里的每一条检查，不能看退出码——
        # 否则门禁永远是 pass，工单会带着坏改动进入复核。
        if data is None:
            return {"status": "fail", "verdict": "门禁没有落下证据（脚本未产出 evidence.json）",
                    "checks": [], "output": tail,
                    "duration_sec": round(time.monotonic() - started, 1)}
        failed = [r["id"] for r in rows if r.get("status") != "pass"]
        passed = bool(rows) and not failed and data.get("verdict") == "met"
        if passed:
            verdict = f"{len(rows)} 条检查全部通过"
            if code != 0:
                verdict = f"{len(rows)} 条检查通过（脚本退出码 {code}）"
        else:
            verdict = "未通过: " + (", ".join(failed) or "证据为空")
        return {"status": "pass" if passed else "fail", "verdict": verdict,
                "checks": rows, "output": tail,
                "duration_sec": round(time.monotonic() - started, 1)}

    # ---------------- 复核 ----------------
    def _review(self, project: dict, ticket: dict, patch: str, repo: str,
                pid: str, tid: str, n: int) -> dict:
        prompt = self._review_prompt(ticket, project, patch) + self._attach_note(pid, tid)
        # 复核用自己的 Agent（项目里配了 reviewAgent 就用它）：同一个 Agent 给自己打分
        # 天然偏通过，换一个能真的拦东西；没配就沿用实现 Agent。
        reviewer = str(project.get("reviewAgent") or project.get("agent") or "")
        self._save_prompt(pid, tid, n, "review", prompt, reviewer, repo)
        result = self._agent(prompt, repo, f"factory_review_{tid}_{n}", agent=reviewer)
        raw = str(result.get("output") or "")
        try:
            data = _parse_json_object(raw)
        except ValueError:
            return {"status": "unparsed", "verdict": "request_changes",
                    "comments": ["复核回复无法解析成 JSON，按未通过处理"],
                    "raw": raw[:2000]}
        verdict = str(data.get("verdict") or "").strip().lower()
        comments = data.get("comments") or []
        if verdict not in {"approve", "request_changes"}:
            return {"status": "unparsed", "verdict": "request_changes",
                    "comments": ["verdict 只能是 approve / request_changes"], "raw": raw[:2000]}
        return {"status": "done", "verdict": verdict,
                "comments": [str(c)[:500] for c in comments if str(c).strip()][:20],
                "raw": raw[:2000]}

    # ---------------- 他人复核 ----------------
    @staticmethod
    def _doc_sha(ticket: dict) -> str:
        raw = json.dumps({"brief": ticket.get("brief") or "",
                          "acceptance": ticket.get("acceptance") or []},
                         ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    def human_review(self, pid: str, tid: str, decision: str, note: str = "",
                     actor: str = "local") -> dict:
        """记一条人工复核结论；批准绑在当前轮 head_sha 上。"""
        with self._lock:
            project = self.store.load_project(pid)
            ticket = self.store.load_ticket(pid, tid)
            if not project or not ticket:
                raise _err("ticket_missing", "项目或工单不存在", "刷新列表后再选", 404)
            decision = str(decision or "").strip()
            if decision not in {"approve", "request_changes"}:
                raise _err("review_decision_invalid", "复核结论只能是 approve 或 request_changes",
                           "换一个结论，或先看这一轮的 diff")
            if ticket.get("status") == "merged":
                raise _err("ticket_merged", "已合并的工单不能再复核", "要改就新建一条工单")
            author = ticket.get("author") or "local"
            if decision == "approve" and actor == author:
                raise _err("approval_by_author", "作者不能给自己批准",
                           "让另一位成员在这一轮上点批准；或把项目的「要求他人复核」关掉")
            head = str((ticket.get("pr") or {}).get("head_sha") or "")
            if not head:
                raise _err("ticket_no_round", "这条工单还没有可复核的提交", "先跑一轮再复核")
            ticket["human_review"] = {
                "reviewer": actor, "decision": decision, "head_sha": head,
                "at": _now(), "note": str(note or "").strip()[:500],
            }
            attempts = self.store.list_attempts(pid, tid)
            last = attempts[-1] if attempts else {}
            if decision == "request_changes":
                ticket["status"] = "changes_requested"
                ticket["blocked"] = "他人复核打回"
            else:
                ci_ok = (last.get("ci") or {}).get("status") == "pass"
                agent_ok = (not project.get("requireReview", True)) or \
                           (last.get("review") or {}).get("verdict") == "approve"
                if ci_ok and agent_ok and ticket.get("status") in {"changes_requested", "ready_to_merge"}:
                    ticket["status"] = "ready_to_merge"
                    ticket["blocked"] = ""
            self.store.save_ticket(ticket)
            info("factory", "他人复核", project=pid, ticket=tid,
                 reviewer=actor, decision=decision)
            return ticket

    # ---------------- 合并预检 ----------------
    def prechecks(self, pid: str, tid: str, actor: str = "local") -> list[dict]:
        """合并前的七条预检；每条都是能落到具体原因的事实，不是汇总文案。"""
        project = self.store.load_project(pid)
        ticket = self.store.load_ticket(pid, tid)
        if not project or not ticket:
            raise _err("ticket_missing", "项目或工单不存在", "刷新列表后再选", 404)
        attempts = self.store.list_attempts(pid, tid)
        last = attempts[-1] if attempts else {}
        pr = ticket.get("pr") or {}
        rows: list[dict] = []

        def row(key: str, label: str, value: str, ok: bool = True,
                code: str = "", skip: bool = False) -> None:
            rows.append({"key": key, "label": label, "value": value,
                         "ok": bool(ok), "skip": bool(skip), "code": code})

        # 0 还在跑：有轮次没结束就不许合并，否则两个动作会互相覆写状态
        if ticket.get("status") in {"implementing", "ci_running", "reviewing"}:
            row("running", "当前轮", "第 %s 轮还在跑" % (last.get("attempt") or "?"),
                False, "ticket_running")
        else:
            row("running", "当前轮", "没有在跑的轮次")

        # 1 门禁
        # 门禁结论只挂在跑检查的那一轮上，文档保鲜段不跑检查也没提交检查结果，
        # 所以要回过头找最近一次真正出了门禁结论的轮次，不能只看最后一轮
        gate_round = {}
        for a in reversed(attempts):
            if (a.get("ci") or {}).get("status") in {"pass", "fail", "error"}:
                gate_round = a
                break
        ci = gate_round.get("ci") or {}
        if not attempts:
            row("gate", "门禁", "还没有跑过任何一轮", False, "gate_failed")
        elif ci.get("status") == "pass":
            row("gate", "门禁", str(ci.get("verdict") or "通过"))
        else:
            row("gate", "门禁", str(ci.get("verdict") or "未通过"), False, "gate_failed")

        # 2 当前轮：可合并的那个提交还在最新一轮上
        head = str(last.get("commit") or "")
        if head and str(pr.get("head_sha") or "") == head:
            row("round", "当前轮", f"第 {last.get('attempt')} 次 · {head[:7]}")
        else:
            row("round", "当前轮", "可合并的提交已被更新的一轮覆盖", False, "round_superseded")

        # 2.5 Agent 复核（机器复核，项目开关决定做不做）
        # 复核结论挂在开发段那一轮上，测试段没有 review，所以取最近一次有结论的
        reviewed = {}
        for a in reversed(attempts):
            if (a.get("review") or {}).get("verdict"):
                reviewed = a
                break
        if not project.get("requireReview", True):
            row("agent_review", "Agent 复核", "本项目不做 Agent 复核", skip=True)
        elif not reviewed:
            row("agent_review", "Agent 复核", "还没有复核结论", False, "agent_review_rejected")
        else:
            agent = reviewed.get("review") or {}
            if agent.get("verdict") == "approve":
                row("agent_review", "Agent 复核", f"approve（第 {reviewed.get('attempt')} 轮）")
            else:
                row("agent_review", "Agent 复核",
                    f"{agent.get('status') or '未复核'} · 未通过", False, "agent_review_rejected")

        # 3 与更早的未合并工单文件重叠：只拦后建的那条，先合先建的，避免互锁
        # 改了哪些文件只有开发段知道，测试段不带 changes，所以要找最近一轮有改动的
        code_round = {}
        for a in reversed(attempts):
            if a.get("changes"):
                code_round = a
                break
        mine = {str(p).replace("\\", "/") for p in (code_round.get("changes") or [])}
        mine_key = (str(ticket.get("created_at") or ""), str(ticket["id"]))
        others: dict[str, str] = {}
        for other in self.store.list_tickets(pid):
            if other["id"] == tid or other.get("status") == "merged":
                continue
            other_key = (str(other.get("created_at") or ""), str(other["id"]))
            if other_key >= mine_key:
                continue
            other_attempts = self.store.list_attempts(pid, other["id"])
            if not other_attempts:
                continue
            other_changes: list = []
            for a in reversed(other_attempts):
                if a.get("changes"):
                    other_changes = list(a["changes"])
                    break
            for path in other_changes:
                others.setdefault(str(path).replace("\\", "/"), other["id"])
        clash = sorted(mine & set(others))
        if clash:
            row("overlap", "文件重叠",
                f"与更早的 {others[clash[0]]} 都改了 {clash[0]}", False, "files_overlap")
        else:
            row("overlap", "文件重叠", "与更早的未合并工单没有同文件")

        # 4 主仓库干净
        repo = str(project.get("repo") or "")
        try:
            clean = gitops.is_clean(repo)
            detail = "" if clean else gitops.changed_files(repo)[:3]
        except gitops.GitError:
            clean = False
            detail = "仓库不可读"
        row("dirty", "主仓库", "干净" if clean else f"有未提交改动 {detail if isinstance(detail, str) else '、'.join(detail)}",
            clean, "" if clean else "repo_dirty")

        # 5 基线没前进
        base = str(project.get("baseBranch") or "")
        base_sha = str(last.get("base_sha") or "")
        try:
            now_sha = gitops.head_sha(repo, base) if base else ""
        except gitops.GitError:
            now_sha = ""
        if base_sha and now_sha and now_sha == base_sha:
            row("base", "基线", f"{base} 未前进")
        elif not base_sha:
            row("base", "基线", "这一轮没有记录基线", False, "base_advanced")
        elif now_sha and gitops.is_ancestor(repo, base_sha, now_sha):
            # 工单开着的时候基线前进了：本轮基线还是它的祖先，合并时 git 会把新基线一起带进来
            row("base", "基线", f"{base} 前进到 {now_sha[:7]}，本轮 {base_sha[:7]} 是它的祖先，合并会带上新基线")
        else:
            row("base", "基线", f"{base} 已前进 {now_sha[:7]}，本轮基于 {base_sha[:7]}", False, "base_advanced")

        # 6 权限
        author = ticket.get("author") or "local"
        allowed = actor == author or self.is_owner(actor)
        row("role", "权限", f"{self.actor_info(actor)['name']} 可合并" if allowed
            else f"{self.actor_info(actor)['name']} 既不是作者也不是 owner",
            allowed, "" if allowed else "merge_not_author")

        # 7 他人复核（可选规则）
        author_name = self.actor_info(author)["name"]
        if not project.get("requireHumanReview"):
            row("human_review", "复核", "本项目不要求复核", skip=True)
        else:
            rec = ticket.get("human_review") or {}
            rv = str(rec.get("reviewer") or "")
            if not rec:
                row("human_review", "复核", "缺他人批准", False, "merge_need_review")
            elif rec.get("decision") != "approve":
                row("human_review", "复核", f"{self.actor_info(rv)['name']} 打回", False, "merge_need_review")
            elif rv == author:
                row("human_review", "复核", f"{author_name} 自己批准不算", False, "approval_by_author")
            elif str(rec.get("head_sha") or "") != head:
                row("human_review", "复核",
                    f"审批过期 · 批准绑在 {str(rec.get('head_sha') or '')[:7]}", False, "approval_stale")
            else:
                row("human_review", "复核",
                    f"{self.actor_info(rv)['name']} 批准 · {head[:7]}")

        # 8/9 两条必答项：这批文件的近况、会影响谁。都是自动填的，人只确认或改。
        # 不能跳过——门禁上必须出现，算不出来就写「算不出来」，不写「无」。
        # 冷启要十几秒，所以这里不等：没算完就起后台算，先给 pending 行。
        state = self.timeline_state(pid, tid)
        res = state.get("result") or {}
        if state.get("pending"):
            row("history", "这批文件的近况", state.get("text") or "正在算", False, "timeline_pending")
            row("impact", "会影响谁", "跟着上一条一起出", False, "timeline_pending")
        elif not res.get("ok"):
            row("history", "这批文件的近况", str(res.get("error") or "算不出来"), False, "timeline_pending")
            row("impact", "会影响谁", "算不出来就说算不出来，别当没有", False, "timeline_pending")
        else:
            hist = res.get("history") or {}
            first = (hist.get("summary") or "").split("\n")[0] or "这批文件在窗口内没有提交记录"
            row("history", "这批文件的近况", first)
            imp = (res.get("impact") or {})
            row("impact", "会影响谁", imp.get("summary") or "这段改动没有可查的 import 关系")
        return rows

    # ---------------- 合并 ----------------
    def merge(self, pid: str, tid: str, actor: str = "local") -> dict:
        with self._lock:
            project = self.store.load_project(pid)
            ticket = self.store.load_ticket(pid, tid)
            if not project or not ticket:
                raise _err("ticket_missing", "项目或工单不存在", "刷新列表后再选", 404)
            if ticket.get("status") == "merged":
                raise _err("ticket_merged", "这条工单已经合并过了", "要改就新建一条工单", 409)
            rows = self.prechecks(pid, tid, actor)
            bad = [r for r in rows if not r["ok"] and not r["skip"]]
            if bad and bad[0]["code"] == "timeline_pending":
                # 合并是人的主动动作，值得等这一轮：算完再判，别让人白点一次
                self.timeline_state(pid, tid, wait=45)
                rows = self.prechecks(pid, tid, actor)
                bad = [r for r in rows if not r["ok"] and not r["skip"]]
            if bad:
                code = bad[0]["code"] or "merge_not_ready"
                message, hint = MERGE_BLOCKERS.get(code, (bad[0]["label"] + " 未通过", ""))
                raise _err(code, f"{bad[0]['value']}：{message}", hint, 409)
            pr = ticket.get("pr") or {}
            repo = self._repo_for(project, ticket)
            sha = gitops.merge_into_base(repo, pr["base"], pr["branch"])
            merged = {"sha": sha, "at": _now(), "branch": pr["branch"],
                      "base": pr["base"], "head_sha": pr.get("head_sha") or "",
                      "by": actor}
            if self._workcopy(project):
                # 合并发生在工作副本里，把基线推回主仓库，主仓库那边才算真的落地
                try:
                    gitops.push_back(repo, pr["base"])
                except gitops.GitError as exc:
                    merged["push_error"] = str(exc)[:200]
                    warn = merged["push_error"]
                    info("factory", "推回主仓库失败", project=pid, ticket=tid, error=warn[:200])
            ticket["status"] = "merged"
            ticket["stage"] = "merge"
            self._mark_stage(ticket, "merge", "merged", by=actor)
            ticket["merge"] = merged
            self.store.save_ticket(ticket)
            info("factory", "已合并", project=pid, ticket=tid, sha=sha[:8], by=actor)
            out = {"ticket": ticket, "sha": sha}
            if merged.get("push_error"):
                out["warn"] = f"合并完成，但基线没推回主仓库：{merged['push_error']}"
            return out

    # ---------------- 指标 ----------------
    def metrics(self, pid: str) -> dict:
        tickets = self.store.list_tickets(pid)
        attempts = []
        for t in tickets:
            attempts.extend(self.store.list_attempts(pid, t["id"]))
        done = [a for a in attempts if a.get("ended_at")]
        total = len(attempts)
        merged = len([t for t in tickets if t.get("status") == "merged"])
        return {
            "tickets": len(tickets), "merged": merged,
            "attempts": total,
            "running": self._active_runs(), "cap": self.max_runs,
            "queued": len([t for t in tickets if t.get("status") == WAITING_STATUS]),
            "attemptsPerTicket": round(total / len(tickets), 2) if tickets else 0,
            "avgAttemptSec": round(sum(_num(a.get("duration_sec")) for a in done) / len(done), 1) if done else 0,
            "firstPassRate": round(len([a for a in attempts if a.get("status") == "ready_to_merge" and a.get("attempt") == 1]) / max(1, len([t for t in tickets if t.get("status") in {"merged", "ready_to_merge"}])) , 2),
            "ciFails": len([a for a in attempts if _dict(a.get("ci")).get("status") == "fail"]),
            "reviewRejects": len([a for a in attempts
                                  if _dict(a.get("review")).get("verdict") == "request_changes"]),
        }

    # ---------------- 概览页洞察 ----------------
    # 工单来源的显示名：provider 有值按 provider，没值就按 kind，都没有算手工建的
    _SRC_LABEL = {"gitee": "Gitee", "github": "GitHub",
                  "excel": "Excel", "manual": "手工"}
    _STATUS_LABEL = {"merged": "已合并", "ready_to_merge": "待合并", "running": "进行中",
                     "queued": "排队", "awaiting_gate": "等拍板", "blocked": "阻塞",
                     "failed": "失败", "rejected": "已打回"}

    def insights(self) -> dict:
        """概览页的工厂度量：跨项目聚合，只读盘上的工单与轮次。"""
        tickets: list[dict] = []
        pairs: list[tuple[dict, dict]] = []
        for p in self.store.list_projects():
            pid = str(p.get("id") or "")
            for t in self.store.list_tickets(pid):
                tickets.append(t)
                for a in self.store.list_attempts(pid, t.get("id") or ""):
                    pairs.append((t, a))

        # 来源分布
        src: dict[str, int] = {}
        for t in tickets:
            s = _dict(t.get("source"))
            key = str(s.get("provider") or s.get("kind") or "").strip().lower() or "manual"
            src[key] = src.get(key, 0) + 1
        sources = [{"key": k, "label": self._SRC_LABEL.get(k, k), "n": v}
                   for k, v in sorted(src.items(), key=lambda kv: -kv[1])]

        # 状态分布
        st: dict[str, int] = {}
        for t in tickets:
            k = str(t.get("status") or "queued")
            st[k] = st.get(k, 0) + 1
        statuses = [{"key": k, "label": self._STATUS_LABEL.get(k, k), "n": v}
                    for k, v in sorted(st.items(), key=lambda kv: -kv[1])]

        # 每次开发轮改了多少行：diffstat 里解析
        devs = []
        for t, a in pairs:
            if a.get("stage") != "dev":
                continue
            files, add, dele = _parse_diffstat(a.get("diffstat"))
            if not (files or add or dele):
                continue
            devs.append({"tid": str(t.get("id") or ""), "title": str(t.get("title") or ""),
                         "n": _int(a.get("attempt")), "files": files,
                         "add": add, "del": dele,
                         "at": str(a.get("ended_at") or a.get("started_at") or "")})
        devs.sort(key=lambda d: d["at"])
        cnt = len(devs) or 1
        diff = {
            "rounds": len(devs),
            "avgAdd": round(sum(d["add"] for d in devs) / cnt),
            "avgDel": round(sum(d["del"] for d in devs) / cnt),
            "avgFiles": round(sum(d["files"] for d in devs) / cnt, 1),
            "totalAdd": sum(d["add"] for d in devs),
            "totalDel": sum(d["del"] for d in devs),
            "recent": devs[-8:],
        }

        # 各段平均耗时（分钟）
        spans: dict[str, list[float]] = {}
        for _, a in pairs:
            sec = _num(a.get("duration_sec"))
            if sec <= 5:
                continue
            stage = "test" if a.get("stage") in {"test", "test_cases"} else str(a.get("stage") or "")
            if stage:
                spans.setdefault(stage, []).append(sec)
        stages = [{"stage": s, "label": STAGE_LABEL.get(s, s),
                   "min": round(sum(v) / len(v) / 60, 1), "n": len(v)}
                  for s, v in spans.items() if s in STAGES]
        stages.sort(key=lambda r: STAGES.index(r["stage"]))

        # 返工：CI 没过、复核打回、用例被退回、平均跑几轮
        ci_fails = len([a for _, a in pairs if _dict(a.get("ci")).get("status") == "fail"])
        review_rejects = len([a for _, a in pairs
                              if _dict(a.get("review")).get("verdict") == "request_changes"])
        case_rejects = len([t for t in tickets
                            if _dict(t.get("testCases")).get("status") == "rejected"])
        merged = len([t for t in tickets if t.get("status") == "merged"])
        rework = {
            "rounds": len(pairs), "perTicket": round(len(pairs) / len(tickets), 2) if tickets else 0,
            "ciFails": ci_fails, "reviewRejects": review_rejects, "caseRejects": case_rejects,
            "redo": round((len(pairs) - len(tickets)) / len(pairs) * 100) if pairs else 0,
        }
        return {"tickets": len(tickets), "merged": merged, "sources": sources,
                "statuses": statuses, "diff": diff, "stages": stages, "rework": rework}

    # ---------------- 提示词 ----------------
    def _impl_prompt(self, ticket: dict, project: dict, n: int,
                     continued_from: str = "", repo_dir: str = "") -> str:
        ac = "\n".join(f"- {x}" for x in (ticket.get("acceptance") or [])) or "- （无显式验收条件）"
        prev = ""
        for a in reversed(self.store.list_attempts(ticket["project"], ticket["id"])):
            if a.get("attempt") == n:
                continue
            comments = (a.get("review") or {}).get("comments") or []
            if comments:
                prev = "\n上一轮复核意见（必须逐条处理）：\n" + "\n".join(f"- {c}" for c in comments)
                break
        cont = ""
        if continued_from:
            cont = (
                f"\n本轮接着上一轮做：分支上已经有你上一轮提交的改动（{continued_from[:7]}），"
                "它们还没合并。不要删掉重做，只补这一轮要改的部分；"
                "改之前先把现有代码读一遍。\n"
            )
        design = self._stage_doc(ticket, "design")
        design_block = ""
        if design:
            design_block = (
                f"\n已通过人工复核的方案设计（照着做）：\n{design[:4000]}\n"
                "实现必须与这份设计对得上；确实要偏离时，在最后的说明里讲清为什么。\n"
            )
        # 实际干活的目录：开了工作副本时是副本，跟 project['repo'] 不是同一个路径。
        # 提示词里必须写真实目录，否则 Agent 会跑去改用户的主仓库。
        work_dir = repo_dir or project["repo"]
        where = f"仓库：{work_dir}（基线分支 {project.get('baseBranch')}）。\n"
        if os.path.abspath(work_dir) != os.path.abspath(str(project["repo"])):
            where += (f"这是工厂的工作副本（主仓库 {project['repo']} 的一份克隆，"
                      "改动合并时会推回主仓库）；只在这个目录里改。\n")
        return (
            f"你在一个软件工厂里执行工单，当前是「开发」段，这是本段第 "
            f"{self._stage_round(ticket['project'], ticket['id'], 'dev', n)} 轮"
            f"（工单累计第 {n} 次）。\n"
            f"{where}{cont}\n"
            f"{self._scope_block(project, ticket)}\n"
            f"工单：{ticket['title']}\n{ticket.get('brief') or ''}\n\n"
            f"验收条件（由独立脚本判定，不要自己宣称通过）：\n{ac}\n"
            f"{self._ref_block(project)}{self._addendum_block(ticket)}{design_block}{prev}\n"
            "只改仓库里的代码来满足工单，不要执行 git 命令（提交和开分支由工厂负责），"
            "不要改门禁脚本，不要伪造日志或结果。完成后用三句话说明改了哪些文件、"
            "如何对应验收条件、还有什么风险。"
        )

    def _review_prompt(self, ticket: dict, project: dict, patch: str) -> str:
        if len(patch) > MAX_PROMPT_DIFF:
            patch = patch[:MAX_PROMPT_DIFF] + "\n…（diff 过长已截断）"
        return (
            "你是这次变更的复核人。只做代码复核，不改代码。\n\n"
            f"工单：{ticket['title']}\n{ticket.get('brief') or ''}\n"
            f"验收条件：\n" + "\n".join(f"- {x}" for x in (ticket.get("acceptance") or [])) + "\n"
            + self._addendum_block(ticket) + "\n"
            f"变更 diff：\n```diff\n{patch}\n```\n\n"
            "只输出一个 JSON 对象，不要别的文字：\n"
            '{"verdict": "approve" 或 "request_changes", "comments": ["具体问题或证据"]}\n'
            "有真实缺陷、会骗过门禁的空实现、或与验收条件不符时必须 request_changes。"
        )

