"""统一日志：级别 / 时间 / 模块名 / 结构化上下文 / 异常堆栈。

目标：出错时能一眼看出"哪个环节、哪个任务、什么原因"，而不是一句"失败"。

用法：
    from .log import info, warn, error, exc, debug
    info("hub", "已启动", port=4177, rules=3)
    error("agent", "退出码非零", job=job.id, code=3)
    exc("worker", "任务执行异常", job=job.id)      # 自动附 traceback

级别控制（默认 info）：
    AGENT_AUTOLOOP_LOG=debug|info|warn|error|off
日志文件（可选，自动追加，便于 systemd 收集）：
    AGENT_AUTOLOOP_LOG_FILE=/var/log/agent-autoloop.log
"""

from __future__ import annotations

import os
import sys
import threading
import traceback
from datetime import datetime

from . import clock
from . import i18n

_LEVELS = {"debug": 10, "info": 20, "warn": 30, "warning": 30,
           "error": 40, "off": 100}
_TAGS = {10: "DEBUG", 20: "INFO", 30: "WARN", 40: "ERROR"}

_level = _LEVELS.get((os.environ.get("AGENT_AUTOLOOP_LOG") or "info").lower(), 20)
_file = None
_lock = threading.Lock()

_path = os.environ.get("AGENT_AUTOLOOP_LOG_FILE") or ""
if _path:
    try:
        _file = open(_path, "a", encoding="utf-8")
    except OSError:
        _file = None


def set_level(name: str) -> None:
    global _level
    _level = _LEVELS.get(str(name).lower(), 20)


def get_level() -> str:
    for k, v in _LEVELS.items():
        if v == _level and k != "warning":
            return k
    return "info"


def _fmt_kv(kv: dict) -> str:
    if not kv:
        return ""
    parts = []
    for k, v in kv.items():
        text = i18n.translate_value(str(v)).replace("\n", " ")
        if len(text) > 300:
            text = text[:300] + "…"
        parts.append(f"{k}={text}")
    return " " + " ".join(parts)


def _emit(level: int, mod: str, msg: str, kv: dict, with_tb: bool = False) -> None:
    if level < _level:
        return
    ts = clock.stamp()
    msg = i18n.translate_log(msg)
    line = f"{ts} [{_TAGS.get(level, 'INFO')}] {mod} {msg}{_fmt_kv(kv)}"
    if with_tb:
        tb = traceback.format_exc().rstrip()
        if tb and "NoneType: None" not in tb:
            line += "\n" + tb
    with _lock:
        try:
            print(line, file=sys.stderr, flush=True)
        except Exception:
            pass
        if _file is not None:
            try:
                _file.write(line + "\n")
                _file.flush()
            except Exception:
                pass


def debug(mod: str, msg: str, **kv) -> None:
    _emit(10, mod, msg, kv)


def info(mod: str, msg: str, **kv) -> None:
    _emit(20, mod, msg, kv)


def warn(mod: str, msg: str, **kv) -> None:
    _emit(30, mod, msg, kv, with_tb=False)


def error(mod: str, msg: str, **kv) -> None:
    _emit(40, mod, msg, kv, with_tb=False)


def exc(mod: str, msg: str, **kv) -> None:
    """记录异常（含 traceback），在 except 块里调用。"""
    _emit(40, mod, msg, kv, with_tb=True)


def tail(text: str, lines: int = 12, chars: int = 800) -> str:
    """取输出的尾部用于错误信息（stderr 关键内容通常在最后）。"""
    if not text:
        return ""
    out = "\n".join(text.strip().splitlines()[-lines:])
    return out[-chars:]
