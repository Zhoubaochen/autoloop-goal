"""上下文预算：别让多轮交互把 Agent 的上下文撑爆。

两件事：
1. `estimate()` 粗估 token（中文按字算、英文按 4 字符 1 个），不需要真 tokenizer；
2. `compress()` / `compress_turns()` 在超过「上下文大小 × 压缩阈值」时把中间那段收起来，
   留头（规则、现场说明）和尾（这次要干的活），中间插一行说明省了多少。

参数来自系统参数（`config.json` 的 `agentContextWindow` / `agentCompressAt`），
本模块自己读、带 mtime 缓存：调用方在热点路径上，别每次都解析一遍配置。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

DEFAULT_WINDOW = 128000      # 默认上下文大小（token）
DEFAULT_RATIO = 75           # 默认压缩阈值（百分比）：用到窗口的 75% 就该压
WINDOW_MIN, WINDOW_MAX = 2000, 2_000_000
RATIO_MIN, RATIO_MAX = 10, 95

# 头部保留比例、尾部保留比例（中间才是被压掉的）
KEEP_HEAD = 0.35
KEEP_TAIL = 0.45

_LOCK = threading.Lock()
_CACHE: dict = {"key": None, "value": (DEFAULT_WINDOW, DEFAULT_RATIO)}


def _cjk(ch: str) -> bool:
    o = ord(ch)
    return (0x2E80 <= o <= 0x9FFF) or (0xF900 <= o <= 0xFAFF) or (0xFF00 <= o <= 0xFFEF)


def estimate(text: str) -> int:
    """粗估 token：中日韩字符 1 字 ≈ 1 token，其余按 4 字符 1 token。"""
    s = str(text or "")
    if not s:
        return 0
    cjk = sum(1 for ch in s if _cjk(ch))
    return cjk + (len(s) - cjk + 3) // 4


def window_and_ratio(home: Path | str | None = None) -> tuple[int, int]:
    """读系统参数里的（上下文大小, 阈值%）。读不到就用默认值，绝不抛。"""
    if home is None:
        try:
            from .config import home_dir
            home = home_dir()
        except Exception:  # noqa: BLE001 - 取不到 home 就按默认来
            return DEFAULT_WINDOW, DEFAULT_RATIO
    path = Path(home) / "config.json"
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return DEFAULT_WINDOW, DEFAULT_RATIO
    with _LOCK:
        if _CACHE["key"] == key:
            return _CACHE["value"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 配置坏了不该让 Agent 调不起来
        data = {}
    window = _as_int(data.get("agentContextWindow"), DEFAULT_WINDOW, WINDOW_MIN, WINDOW_MAX)
    ratio = _as_int(data.get("agentCompressAt"), DEFAULT_RATIO, RATIO_MIN, RATIO_MAX)
    value = (window, ratio)
    with _LOCK:
        _CACHE["key"] = key
        _CACHE["value"] = value
    return value


def _as_int(raw, default: int, lo: int, hi: int) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def limit_tokens(window: int, ratio: int) -> int:
    """阈值百分比 → 最多允许多少 token。"""
    pct = max(RATIO_MIN, min(RATIO_MAX, int(ratio or DEFAULT_RATIO)))
    return max(1, int(window * pct / 100.0))


def _chars_budget(tokens: int) -> int:
    # 中文 1 字 1 token，英文 4 字符 1 token；按 1.2 折算成字符数留点余量
    return max(200, int(tokens * 1.2))


def _marker(dropped_chars: int, tokens: int, limit: int) -> str:
    return (f"\n\n…（上下文超了上限，中间 {dropped_chars} 字已压缩掉："
            f"原文约 {tokens} token，上限 {limit} token。需要这段细节，就说一句让我重读。）\n\n")


def compress(text: str, window: int | None = None, ratio: int | None = None,
             keep_head: float = KEEP_HEAD, keep_tail: float = KEEP_TAIL) -> str:
    """超过预算就把中间收起来，留头和尾。没超就原样返回。"""
    body = str(text or "")
    if not body:
        return body
    if window is None or ratio is None:
        w, r = window_and_ratio()
        window = window or w
        ratio = r if ratio is None else ratio
    limit = limit_tokens(window, ratio)
    used = estimate(body)
    if used <= limit:
        return body
    budget = _chars_budget(limit)
    head = int(budget * max(0.05, min(0.7, keep_head)))
    tail = int(budget * max(0.05, min(0.8, keep_tail)))
    if head + tail >= len(body):
        return body
    dropped = len(body) - head - tail
    return body[:head] + _marker(dropped, used, limit) + body[-tail:]


def compress_turns(turns: list, window: int | None = None, ratio: int | None = None,
                   keep: int = 12) -> tuple[list, str]:
    """压历史对话：留最近 keep 轮，更早的收成一行摘要。

    返回 (保留下来的轮次, 摘要行)。摘要行可直接放进提示词；没有压缩需求时返回空串。
    """
    rows = [h for h in (turns or []) if str(h.get("content") or "").strip()]
    if len(rows) <= keep:
        return rows, ""
    old, keep_rows = rows[:-keep], rows[-keep:]
    bits = []
    for h in old:
        said = " ".join(str(h.get("content") or "").split())
        if not said:
            continue
        bits.append(("用户：" if h.get("role") == "user" else "系统：") + said[:60])
        if len(bits) >= 12:
            break
    head = f"更早的 {len(old)} 轮只留要点（原文已压缩）：\n"
    return keep_rows, head + "\n".join("- " + b for b in bits)


def report(text: str, window: int | None = None, ratio: int | None = None) -> dict:
    """给页面/日志看的诊断：估算多少 token、上限多少、会不会压。"""
    if window is None or ratio is None:
        w, r = window_and_ratio()
        window = window or w
        ratio = r if ratio is None else ratio
    used = estimate(text)
    limit = limit_tokens(window, ratio)
    return {"tokens": used, "limit": limit, "window": window, "ratio": ratio,
            "over": used > limit,
            "over_by": max(0, used - limit)}
