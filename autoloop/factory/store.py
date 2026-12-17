"""工厂的文件存储：一个项目一个目录，一条工单一个 JSON，尝试和产物落在 attempts/N。

沿用 goal_v3 的做法（不入 SQLite），这样工厂可以独立回滚，旧工单不会被新语义改写。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from autoloop import clock

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

TICKET_STATUS = {
    "queued",           # 已登记，未开始
    "implementing",     # Agent 正在改
    "ci_running",       # 改动已提交到分支，跑门禁
    "reviewing",        # 跑复核
    "changes_requested",# 复核或门禁打回，可再跑一轮
    "ready_to_merge",   # 门禁 + 复核都过，等人拍板合并
    "merged",           # 已合入基线
    "blocked",          # 预算用尽或被硬拦
}


class FactoryStore:
    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)

    # ---------- 路径 ----------
    def project_dir(self, pid: str) -> Path:
        if not ID_RE.match(str(pid or "")):
            raise ValueError("项目 id 只能使用字母、数字、下划线、点和短横线")
        return self.root / pid

    def project_path(self, pid: str) -> Path:
        return self.project_dir(pid) / "project.json"

    def ticket_path(self, pid: str, tid: str) -> Path:
        if not ID_RE.match(str(tid or "")):
            raise ValueError("工单 id 不合法")
        return self.project_dir(pid) / "tickets" / f"{tid}.json"

    def attempt_dir(self, pid: str, tid: str, n: int) -> Path:
        return self.project_dir(pid) / "tickets" / tid / "attempts" / str(int(n))

    def attach_dir(self, pid: str, tid: str) -> Path:
        """工单附件目录：跟轮次记录同级，删工单时一起清掉，不落进用户仓库。"""
        if not ID_RE.match(str(tid or "")):
            raise ValueError("工单 id 不合法")
        return self.project_dir(pid) / "tickets" / tid / "attachments"

    # ---------- 原子写 ----------
    @staticmethod
    def _atomic_write(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            # Windows 上目标文件可能被别的线程/杀软短暂打开，replace 会报 WinError 5；
            # 重试几次比整轮流水线失败更合适。
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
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

    def write_text(self, path: Path, text: str) -> None:
        self._atomic_write(path, text)

    # ---------- 成员 ----------
    def users_path(self) -> Path:
        return self.root / "users.json"

    def load_users(self) -> list[dict]:
        """成员表：{id, name, email, role}，role 只有 owner / member。

        多机部署时用 email 对齐同一个人，授权判断只认 role，不认 email。
        """
        try:
            data = json.loads(self.users_path().read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return [{"id": "local", "name": "本地", "email": "", "role": "owner"}]
        rows = data.get("users") if isinstance(data, dict) else data
        out = []
        for row in (rows or []):
            if not isinstance(row, dict):
                continue
            uid = str(row.get("id") or "").strip()
            if not ID_RE.match(uid):
                continue
            role = str(row.get("role") or "member").strip().lower()
            out.append({
                "id": uid,
                "name": str(row.get("name") or uid).strip()[:40],
                "email": str(row.get("email") or "").strip()[:120],
                "role": role if role in {"owner", "member"} else "member",
            })
        return out or [{"id": "local", "name": "本地", "email": "", "role": "owner"}]

    def save_users(self, users: list[dict]) -> list[dict]:
        self._atomic_write(self.users_path(), {"users": users})
        return users

    # ---------- 项目 ----------
    def save_project(self, project: dict) -> dict:
        self._atomic_write(self.project_path(project["id"]), project)
        return project

    @staticmethod
    def _read_json(path: Path) -> dict | None:
        """读 JSON：Windows 上可能正好撞上 os.replace，open 会短暂报 WinError 5/32。

        重试几次比把「工单不存在」抛给页面更合适；文件真不存在时第一次就返回 None。
        """
        for attempt in range(6):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except OSError:
                if not path.exists():
                    return None
                if attempt == 5:
                    return None
                time.sleep(0.02 * (attempt + 1))
                continue
            except (ValueError, TypeError):
                return None
            return data if isinstance(data, dict) else None
        return None

    def load_project(self, pid: str) -> dict | None:
        return self._read_json(self.project_path(pid))

    def list_projects(self) -> list[dict]:
        out = []
        for p in sorted(self.root.iterdir(), key=lambda x: x.name):
            if not p.is_dir() or not ID_RE.match(p.name):
                continue
            project = self.load_project(p.name)
            if project:
                out.append(project)
        out.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return out

    # ---------- 工单 ----------
    def save_ticket(self, ticket: dict) -> dict:
        ticket["updated_at"] = clock.now_iso()
        self._atomic_write(self.ticket_path(ticket["project"], ticket["id"]), ticket)
        return ticket

    def load_ticket(self, pid: str, tid: str) -> dict | None:
        return self._read_json(self.ticket_path(pid, tid))

    def list_tickets(self, pid: str) -> list[dict]:
        folder = self.project_dir(pid) / "tickets"
        if not folder.is_dir():
            return []
        out = []
        for p in sorted(folder.glob("*.json")):
            t = self.load_ticket(pid, p.stem)
            if t:
                out.append(t)
        out.sort(key=lambda t: str(t.get("created_at") or ""), reverse=True)
        return out

    # ---------- 删除 ----------
    def delete_ticket(self, pid: str, tid: str) -> bool:
        """删工单：json 和它的轮次记录一起清掉，别留半截。"""
        removed = False
        f = self.ticket_path(pid, tid)
        if f.exists():
            f.unlink()
            removed = True
        folder = self.project_dir(pid) / "tickets" / tid
        if folder.is_dir():
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
            removed = True
        return removed

    def delete_project(self, pid: str) -> bool:
        """删项目：整个项目目录（含所有工单与轮次记录）一起删。"""
        folder = self.project_dir(pid)
        if not folder.is_dir():
            return False
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
        return not folder.exists()

    # ---------- 回收站 ----------
    # 删错了能拉回来：整块挪进 trash/，manifest 记清原位置，恢复就是挪回去。
    def trash_root(self) -> Path:
        path = self.root / "trash"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def move_to_trash(self, kind: str, pid: str, tid: str = "") -> str:
        """把项目或工单整块挪进回收站，返回 token（目录名）。"""
        import shutil

        stamp = time.strftime("%Y%m%d-%H%M%S")
        base = f"{stamp}-{kind}-{pid}" + (f"-{tid}" if tid else "")
        token, n = base, 1
        while (self.trash_root() / token).exists():
            n += 1
            token = f"{base}-{n}"
        target = self.trash_root() / token
        target.mkdir(parents=True)
        item = {"kind": kind, "pid": pid, "tid": tid, "at": clock.now_iso()}
        if kind == "project":
            src = self.project_dir(pid)
            if not src.is_dir():
                raise FileNotFoundError(f"项目目录不存在：{src}")
            shutil.move(str(src), str(target / "project"))
            item["name"] = pid
        elif kind == "ticket":
            src_file = self.ticket_path(pid, tid)
            src_dir = self.project_dir(pid) / "tickets" / tid
            if not src_file.exists() and not src_dir.is_dir():
                raise FileNotFoundError(f"工单不存在：{pid}/{tid}")
            box = target / "ticket"
            box.mkdir()
            if src_file.exists():
                shutil.move(str(src_file), str(box / src_file.name))
            if src_dir.is_dir():
                shutil.move(str(src_dir), str(box / tid))
            item["name"] = tid
        else:
            raise ValueError("未知的回收站类型")
        (target / "manifest.json").write_text(
            json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
        return token

    def read_trash(self, token: str) -> dict | None:
        if not re.match(r"^[A-Za-z0-9_.-]{1,120}$", str(token or "")):
            return None
        path = self.trash_root() / token / "manifest.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return None

    def restore_trash(self, token: str) -> dict:
        """把回收站里的东西挪回原处；目标已存在就不覆盖。"""
        import shutil

        meta = self.read_trash(token)
        if not meta:
            raise FileNotFoundError("回收站里没有这一项（可能已经恢复或已过期清理）")
        box = self.trash_root() / token
        kind, pid, tid = meta.get("kind"), str(meta.get("pid") or ""), str(meta.get("tid") or "")
        if kind == "project":
            dest = self.project_dir(pid)
            if dest.exists():
                raise FileExistsError(f"项目「{pid}」已经存在，不覆盖")
            shutil.move(str(box / "project"), str(dest))
        elif kind == "ticket":
            pdir = self.project_dir(pid)
            dest_file = self.ticket_path(pid, tid)
            dest_dir = pdir / "tickets" / tid
            if dest_file.exists() or dest_dir.is_dir():
                raise FileExistsError(f"工单「{tid}」已经存在，不覆盖")
            pdir.joinpath("tickets").mkdir(parents=True, exist_ok=True)
            src_file = box / "ticket" / dest_file.name
            if src_file.exists():
                shutil.move(str(src_file), str(dest_file))
            src_dir = box / "ticket" / tid
            if src_dir.is_dir():
                shutil.move(str(src_dir), str(dest_dir))
        else:
            raise ValueError("回收站条目类型不对")
        shutil.rmtree(box, ignore_errors=True)
        return meta

    def list_trash(self, limit: int = 20) -> list[dict]:
        out = []
        for folder in sorted(self.trash_root().iterdir(), reverse=True):
            if not folder.is_dir():
                continue
            meta = self.read_trash(folder.name)
            if meta:
                out.append({**meta, "token": folder.name})
            if len(out) >= limit:
                break
        return out

    # ---------- 尝试 ----------
    def save_attempt(self, pid: str, tid: str, n: int, attempt: dict) -> dict:
        self._atomic_write(self.attempt_dir(pid, tid, n) / "attempt.json", attempt)
        return attempt

    def read_attempt(self, pid: str, tid: str, n: int) -> dict | None:
        try:
            data = json.loads((self.attempt_dir(pid, tid, n) / "attempt.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    def list_attempts(self, pid: str, tid: str) -> list[dict]:
        folder = self.project_dir(pid) / "tickets" / tid / "attempts"
        if not folder.is_dir():
            return []
        out = []
        for p in sorted(folder.iterdir(), key=lambda x: int(x.name) if x.name.isdigit() else -1):
            if p.is_dir() and p.name.isdigit():
                a = self.read_attempt(pid, tid, int(p.name))
                if a:
                    out.append(a)
        return out
