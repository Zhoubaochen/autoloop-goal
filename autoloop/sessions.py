"""登录会话与一次性邀请码。

为什么单独有这个模块：Cookie 里不能放口令本体。

业界做法（OWASP Session Management Cheat Sheet / ASVS V3.2、V3.3、V3.4）：
session id 由服务端生成（≥128 bit 熵）、服务端保存 `{id -> 身份}`、Cookie 只带这个不透明 id；
登录成功后换一个新的 id；有绝对超时；登出即销毁。这样浏览器里躺着的只是一张随时
可作废的「票据」，不是能直接拿去 curl 的口令。

两点取舍，写在这里免得以后踩：

* 表在内存里，**服务重启所有人重新登录**。宁可掉线，也不把凭据长期留在浏览器里；
  要持久化得引入 Redis/SQLite，那是另一个量级的事。
* 会话只记 `role` 和它绑定的凭据哈希：主口令换了、或某条临时令牌被置失效，
  对应会话在下一次请求就算失效（不用等过期）。
"""

from __future__ import annotations

import secrets
import threading
import time

# 会话绝对有效期：7 天（业界高敏后台常见 4 小时～7 天，这里是个人管理台取宽的一端）
SESSION_TTL = 7 * 86400
# 内存里最多留多少个会话，超了按创建时间淘汰最老的（防有人疯狂登录撑爆内存）
MAX_SESSIONS = 2000
# 一次性邀请码：默认 5 分钟内有效，用一次立即作废
CODE_TTL = 300
CODE_TTL_MIN = 60             # 页面/接口允许的最短有效期
# 多人链接（发群里那种）：默认 30 分钟、有效期内不限次数
CODE_TTL_MULTI = 1800
MAX_CODE_TTL = 24 * 3600      # 最长 24 小时
MAX_CODE_USES = 100           # 限次模式最多 100 次；0 = 不限
UNLIMITED = -1                # 内部用 -1 表示不限，免得和「剩 0 次」混在一起


def _now() -> float:
    return time.time()


class SessionStore:
    """sid -> {role, tokenHash, createdAt, expiresAt}。"""

    def __init__(self, ttl: int = SESSION_TTL):
        self.ttl = int(ttl)
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}

    def _sweep(self) -> None:
        now = _now()
        dead = [k for k, v in self._items.items() if v["expiresAt"] <= now]
        for k in dead:
            self._items.pop(k, None)

    def create(self, role: str, token_hash: str = "", holder: str = "") -> str:
        sid = secrets.token_urlsafe(32)
        now = _now()
        with self._lock:
            self._sweep()
            if len(self._items) >= MAX_SESSIONS:
                oldest = sorted(self._items.items(), key=lambda kv: kv[1]["createdAt"])
                for k, _ in oldest[: max(1, len(oldest) // 4)]:
                    self._items.pop(k, None)
            self._items[sid] = {"role": role, "tokenHash": token_hash,
                                "holder": str(holder or ""),
                                "createdAt": now, "expiresAt": now + self.ttl}
        return sid

    def get(self, sid: str) -> dict | None:
        if not sid:
            return None
        with self._lock:
            rec = self._items.get(sid)
            if not rec:
                return None
            if rec["expiresAt"] <= _now():
                self._items.pop(sid, None)
                return None
            return dict(rec)

    def drop(self, sid: str) -> None:
        with self._lock:
            self._items.pop(sid or "", None)

    def drop_token(self, token_hash: str) -> None:
        """某条令牌失效时，把绑在它上面的会话一并踢掉（不等过期）。"""
        if not token_hash:
            return
        with self._lock:
            for k, v in list(self._items.items()):
                if v.get("tokenHash") == token_hash:
                    self._items.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def count(self) -> int:
        with self._lock:
            return len(self._items)


class CodeStore:
    """邀请码：发给别人点一下就能进，令牌本体不出现在 URL。

    默认一次一发（发完即废）；也可以建「多人链接」：有效期内按次数用，
    `uses=0` 表示不限次数。无论哪种，都只绑定到某一条令牌 —— 那条令牌一置失效，
    用它换出来的所有会话一起作废。
    """

    def __init__(self, ttl: int = CODE_TTL):
        self.ttl = int(ttl)
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}

    def create(self, role: str, token_hash: str = "", ttl: int | None = None,
               uses: int | None = None, holder: str = "") -> str:
        code = secrets.token_urlsafe(24)
        now = _now()
        life = int(ttl if ttl is not None else self.ttl)
        life = max(60, min(life, MAX_CODE_TTL))
        left = 1 if uses is None else int(uses)
        left = UNLIMITED if left <= 0 else min(left, MAX_CODE_USES)
        with self._lock:
            self._items = {k: v for k, v in self._items.items()
                           if v["expiresAt"] > now and v["usesLeft"] != 0}
            self._items[code] = {"role": role, "tokenHash": token_hash,
                                 "holder": str(holder or ""),
                                 "createdAt": now, "expiresAt": now + life,
                                 "usesLeft": left, "used": 0}
        return code

    def peek(self, code: str) -> dict | None:
        """只查不改（用于判断这个码是否还活着）。"""
        if not code:
            return None
        with self._lock:
            rec = self._items.get(code)
            if not rec:
                return None
            if rec["expiresAt"] <= _now():
                self._items.pop(code, None)
                return None
            return dict(rec)

    def consume(self, code: str) -> dict | None:
        """用掉一次：限次的减一、用完即删；不限次的原样留着只记次数。"""
        if not code:
            return None
        with self._lock:
            rec = self._items.get(code)
            if not rec:
                return None
            if rec["expiresAt"] <= _now():
                self._items.pop(code, None)
                return None
            rec["used"] += 1
            taken = dict(rec)
            if rec["usesLeft"] != UNLIMITED:
                rec["usesLeft"] -= 1
                if rec["usesLeft"] <= 0:
                    self._items.pop(code, None)
        return taken

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def drop(self, code: str) -> None:
        with self._lock:
            self._items.pop(code or "", None)

    def drop_token(self, token_hash: str) -> None:
        """某条令牌失效时，把它名下的邀请链接一并作废（否则链接还能继续换票）。"""
        if not token_hash:
            return
        with self._lock:
            for k, v in list(self._items.items()):
                if v.get("tokenHash") == token_hash:
                    self._items.pop(k, None)
