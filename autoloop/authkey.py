"""主口令（hub 访问口令）只存哈希。

config.json 里放 `hub.accessTokenHash`，明文不落盘：

- 启动时把老的 `hub.accessToken`（明文）迁移成哈希，并把明文打印**一次**；
- `python -m autoloop key token`、页面「打开鉴权」生成口令时也是
  「生成明文 → 打印/回显一次 → 只存哈希」。

格式：`pbkdf2_sha256$<轮数>$<salt b64>$<hash b64>`。
口令本身是 32 字符随机串，熵足够，pbkdf2 主要是防止配置被拖走后重放。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from pathlib import Path

ROUNDS = 600_000
_SCHEME = "pbkdf2_sha256"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_token(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), salt, ROUNDS)
    return "%s$%d$%s$%s" % (_SCHEME, ROUNDS, _b64(salt), _b64(dk))


def is_hash(value) -> bool:
    parts = str(value or "").split("$")
    return len(parts) == 4 and parts[0] == _SCHEME and parts[1].isdigit()


def verify_token(raw: str, stored) -> bool:
    """明文口令是否等于这份哈希。参数不对一律当 False，不抛异常。"""
    raw = (raw or "").strip()
    if not raw or not is_hash(stored):
        return False
    try:
        _, rounds, salt_b, hash_b = str(stored).split("$")
        rounds = int(rounds)
        salt = _unb64(salt_b)
        want = _unb64(hash_b)
    except (TypeError, ValueError):
        return False
    if rounds < 10_000 or rounds > 2_000_000:
        return False
    got = hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), salt, rounds)
    return hmac.compare_digest(got, want)


def _write_config(home: Path, data: dict) -> None:
    path = home / "config.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def save_hash(home: Path, hub: dict, raw: str,
              require_auth: bool | None = None) -> dict:
    """把明文口令换成哈希写进 config.json 的 hub，返回新的 hub dict。

    只动 hub 这一块，agents / channels 等其它顶层键原样保留。
    """
    hub = dict(hub or {})
    hub.pop("accessToken", None)
    hub["accessTokenHash"] = hash_token(raw)
    if require_auth is not None:
        hub["requireAuth"] = bool(require_auth)
    path = home / "config.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data["hub"] = hub
    _write_config(home, data)
    return hub


def _write_hub(home: Path, hub: dict) -> None:
    path = home / "config.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data["hub"] = hub
    _write_config(home, data)


def migrate_plain(home: Path, hub: dict) -> tuple[str, dict]:
    """启动时调用一次：明文 accessToken -> 哈希。

    返回 (这次要打印出来的明文, 新的 hub)。没迁移就返回 ("", 原样 hub)。
    """
    hub = dict(hub or {})
    plain = str(hub.get("accessToken") or "").strip()
    if not plain:
        return "", hub
    if is_hash(plain):
        # 有人把哈希写进了 accessToken：搬到正确的位置，明文本来就不可知
        hub.pop("accessToken", None)
        hub.setdefault("accessTokenHash", plain)
        _write_hub(home, hub)
        return "", hub
    return plain, save_hash(home, hub, plain)
