"""按 IP 认人：默认拿 IP 当昵称，允许自己起个名字、加条备注。

为什么按 IP 而不是账号：这套东西是内网小团队在用，很多人走的是同一条邀请
链接、甚至同一个令牌，账号层面区分不出「谁在说话」。IP 是现成的、不用登录
就能拿到的身份，够用且不用改鉴权。

两点边界，写清楚免得误会：
- IP 会变（DHCP、换网卡、走代理）。所以它只是「显示名」的来源，不是权限。
  权限仍然只看角色（admin/operator/...），换个 IP 不会多出权限。
- 昵称和备注存在本地 sqlite，只有本机管理员能看到，不上报任何地方。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS identities (
  ip      TEXT PRIMARY KEY,
  alias   TEXT,
  note    TEXT,
  updated TEXT
);
"""

MAX_ALIAS = 24
MAX_NOTE = 120


def _clean(text: str, limit: int) -> str:
    """去掉控制符和多余空白：昵称会直接画到页面上，不能带换行和制表。"""
    s = "".join(ch for ch in str(text or "") if ch == " " or ch.isprintable())
    s = " ".join(s.split())
    return s[:limit]


def default_name(ip: str) -> str:
    """没起名字时显示什么：本机叫「本机」，其余就叫 IP。"""
    ip = str(ip or "").strip()
    if ip in ("127.0.0.1", "::1", "localhost"):
        return "本机"
    return ip or "未知来源"


class IdentityStore:
    def __init__(self, db_path: Path | str):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def get(self, ip: str) -> dict:
        ip = str(ip or "").strip()
        with self._lock:
            row = self._conn.execute(
                "SELECT ip,alias,note,updated FROM identities WHERE ip=?", (ip,)).fetchone()
        rec = dict(row) if row else {"ip": ip, "alias": "", "note": "", "updated": ""}
        rec["label"] = rec.get("alias") or default_name(ip)
        rec["isDefault"] = not bool(rec.get("alias"))
        return rec

    def set(self, ip: str, alias: str = None, note: str = None) -> dict:
        ip = str(ip or "").strip()
        if not ip:
            raise ValueError("没有来源 IP，改不了昵称")
        cur = self.get(ip)
        if alias is None:
            a = cur.get("alias") or ""
        else:
            a = _clean(alias, MAX_ALIAS)
        if note is None:
            n = cur.get("note") or ""
        else:
            n = _clean(note, MAX_NOTE)
        with self._lock:
            self._conn.execute(
                "INSERT INTO identities (ip,alias,note,updated) VALUES (?,?,?,?) "
                "ON CONFLICT(ip) DO UPDATE SET alias=excluded.alias, note=excluded.note, "
                "updated=excluded.updated",
                (ip, a, n, time.strftime("%Y-%m-%dT%H:%M:%S")))
            self._conn.commit()
        return self.get(ip)
