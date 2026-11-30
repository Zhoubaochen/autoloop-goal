"""访问令牌：给别人的独立入口，能记持有人、能设有效期、能一键失效。

和 config.json 里的 `hub.accessTokenHash` 不是一回事：那个是「主机主口令」，改它要重启；
这里是运行时表（`tokens.json`），页面新建即生效、失效即生效，不用重启也不碰配置。

一条记录（**不存明文**，和主口令一样只存哈希）：
    {"id": "a1b2c3d4", "tokenHash": "pbkdf2_sha256$…", "tokenHint": "abcd1234",
     "holder": "张三",
     "createdAt": "2026-11-06 23:58:01", "expiresAt": "2026-12-06 23:58:01" | None,
     "revokedAt": "2026-11-07 09:00:00" | None}

`tokenHint` 是明文前 8 位，只用来在页面上认出「哪一条」以及校验时快速跳过不匹配的记录。
明文只在生成的那一刻返回一次（`create()` 的第二个返回值），之后拿不回来。

`expiresAt=None` 表示永久；`revokedAt` 一旦写了就永久失效（要恢复就新建一条）。
老版本留下的明文记录（有 `token` 字段）在读取时自动换成哈希，对方的令牌继续有效。
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from .authkey import hash_token

TIME_FMT = "%Y-%m-%d %H:%M:%S"
HINT_LEN = 8
MAX_DAYS = 3650
_TOKEN_FILE = "tokens.json"
_lock = threading.Lock()
# 使用情况：访客可能一次刷新打十几个接口，不能每个请求都重写 tokens.json。
# 内存里按 30 秒聚合一次再落盘；进程内列表能立刻看到，重启最多丢一个窗口。
_pending: dict[tuple[str, str], dict] = {}
_flushed: dict[tuple[str, str], float] = {}
TOUCH_WINDOW = 30.0


def tokens_path(home) -> Path:
    return Path(home) / _TOKEN_FILE


def _now() -> datetime:
    return datetime.now()


def _fmt(dt: datetime) -> str:
    return dt.strftime(TIME_FMT)


def _parse(text) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.strptime(str(text), TIME_FMT)
    except ValueError:
        return None


def load(home) -> list[dict]:
    """读令牌表；老版本留下的明文 `token` 字段在这里换成哈希（对方不用重拿）。"""
    p = tokens_path(home)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    items = data.get("tokens") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    out, migrated = [], False
    for raw in items:
        if not isinstance(raw, dict):
            continue
        rec = dict(raw)
        plain = rec.pop("token", None)
        if plain:
            rec["tokenHash"] = rec.get("tokenHash") or hash_token(str(plain))
            rec["tokenHint"] = rec.get("tokenHint") or str(plain)[:HINT_LEN]
            migrated = True
        out.append(rec)
    if migrated:
        try:
            _save(home, out)
        except OSError:
            pass
    return out


def _save(home, items: list[dict]):
    p = tokens_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"tokens": items}, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, p)


def status(rec: dict, now: datetime | None = None) -> str:
    """active / revoked / expired"""
    now = now or _now()
    if rec.get("revokedAt"):
        return "revoked"
    exp = _parse(rec.get("expiresAt"))
    if exp and now >= exp:
        return "expired"
    return "active"


def valid(home) -> list[dict]:
    """当前真正能用的令牌（给 Guard 校验用）：含 tokenHash / tokenHint，没有明文。

    失效/过期的直接不给出去——拿着旧快照判权限的漏洞就出在这一步。
    """
    now = _now()
    out = []
    for r in load(home):
        if status(r, now) != "active":
            continue
        h = str(r.get("tokenHash") or "")
        if not h:
            continue
        out.append({"id": r.get("id", ""),
                    "tokenHash": h,
                    "tokenHint": str(r.get("tokenHint") or ""),
                    "holder": r.get("holder", "")})
    return out


def ever(home) -> bool:
    """发过令牌没有（失效/过期也算）。

    用来守住「令牌全部失效也不退回免登录」：只要这个主人发过令牌，
    就继续要求口令，否则一失效果真把门敞开。
    """
    return bool(load(home))


def create(home, holder: str, days: int) -> tuple[dict, str]:
    """新建一条，返回 (落盘记录, 明文)。明文只在这一刻存在，不写盘也不进日志。"""
    holder = (holder or "").strip()
    if not holder:
        raise ValueError("持有人不能为空")
    days = int(days or 0)
    if days < 0 or days > MAX_DAYS:
        raise ValueError(f"有效期要落在 0（永久）到 {MAX_DAYS} 天之间")
    now = _now()
    raw = secrets.token_urlsafe(24)
    rec = {
        "id": secrets.token_hex(4),
        "tokenHash": hash_token(raw),
        "tokenHint": raw[:HINT_LEN],
        "holder": holder[:40],
        "createdAt": _fmt(now),
        "expiresAt": _fmt(now + timedelta(days=days)) if days else None,
        "revokedAt": None,
        "lastUsedAt": None,
        "lastIp": "",
        "useCount": 0,
    }
    with _lock:
        items = load(home)
        items.append(rec)
        _save(home, items)
    return rec, raw


def revoke(home, tid: str) -> dict | None:
    with _lock:
        items = load(home)
        for rec in items:
            if rec.get("id") == tid:
                if not rec.get("revokedAt"):
                    rec["revokedAt"] = _fmt(_now())
                    _save(home, items)
                return rec
    return None


def renew(home, tid: str, days: int) -> dict | None:
    """续期：有效期从**现在**起重算 +days 天（0 = 永久）。

    - 过期（expired）的可以续，续完立刻恢复生效（明文还在对方手里，不用重发）；
    - 已置失效（revoked）的不给续——失效是终态，要恢复只能重新生成，
      否则「置失效」就不算数了。
    """
    days = int(days or 0)
    if days < 0 or days > MAX_DAYS:
        raise ValueError(f"有效期要落在 0（永久）到 {MAX_DAYS} 天之间")
    with _lock:
        items = load(home)
        for rec in items:
            if rec.get("id") == tid:
                if rec.get("revokedAt"):
                    raise ValueError("这条令牌已置为失效，不能续期，只能重新生成")
                now = _now()
                rec["expiresAt"] = _fmt(now + timedelta(days=days)) if days else None
                _save(home, items)
                return rec
    return None


def left_days(rec: dict, now: datetime | None = None) -> int | None:
    """剩几天，永久返回 None；已过期返回 0 或负数。"""
    exp = _parse(rec.get("expiresAt"))
    if not exp:
        return None
    now = now or _now()
    return (exp - now).days


def touch(home, tid: str, ip: str = "") -> None:
    """记一次使用：内存先聚合，最多每 30 秒落盘一次。"""
    tid = str(tid or "").strip()
    if not tid:
        return
    key = (str(Path(home).resolve()).lower(), tid)
    now = _now()
    with _lock:
        items = load(home)
        rec = next((r for r in items if str(r.get("id") or "") == tid), None)
        if rec is None:
            return
        p = _pending.setdefault(key, {"n": 0, "lastAt": None, "lastIp": ""})
        p["n"] = int(p.get("n") or 0) + 1
        p["lastAt"] = _fmt(now)
        if ip:
            p["lastIp"] = str(ip)[:64]
        last = _flushed.get(key, 0.0)
        if time.time() - last < TOUCH_WINDOW:
            return
        rec["useCount"] = int(rec.get("useCount") or 0) + int(p.get("n") or 0)
        rec["lastUsedAt"] = p.get("lastAt")
        rec["lastIp"] = p.get("lastIp") or rec.get("lastIp") or ""
        try:
            _save(home, items)
        except OSError:
            return
        _pending[key] = {"n": 0, "lastAt": None, "lastIp": ""}
        _flushed[key] = time.time()


def touch_hash(home, token_hash: str, ip: str = "") -> None:
    """邀请码换会话票时只知道令牌哈希，按哈希找到记录再记一次使用。"""
    token_hash = str(token_hash or "").strip()
    if not token_hash:
        return
    for rec in load(home):
        if str(rec.get("tokenHash") or "") == token_hash:
            touch(home, str(rec.get("id") or ""), ip)
            return


def listing(home) -> list[dict]:
    """给页面用的视图：带 status 与剩余天数，最新建的排前面。

    不含 tokenHash，也不含明文——页面只能看到前 8 位提示，认人靠持有人和有效期。
    """
    now = _now()
    out = []
    for rec in load(home):
        key = (str(Path(home).resolve()).lower(), str(rec.get("id") or ""))
        p = _pending.get(key) or {}
        last_used = p.get("lastAt") or rec.get("lastUsedAt")
        last_ip = p.get("lastIp") or rec.get("lastIp") or ""
        use_count = int(rec.get("useCount") or 0) + int(p.get("n") or 0)
        out.append({
            "id": rec.get("id", ""),
            "tokenHint": str(rec.get("tokenHint") or ""),
            "holder": rec.get("holder", ""),
            "createdAt": rec.get("createdAt", ""),
            "expiresAt": rec.get("expiresAt"),
            "revokedAt": rec.get("revokedAt"),
            "status": status(rec, now),
            "leftDays": left_days(rec, now),
            "lastUsedAt": last_used,
            "lastIp": last_ip,
            "useCount": use_count,
        })
    out.sort(key=lambda x: x.get("createdAt") or "", reverse=True)
    return out
