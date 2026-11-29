"""文件证据校验：把内核的文件检查规则收敛成一条可执行命令。

用法：
  agent-autoloop verify-file --workspace /path/to/work --ref reports/a.md
  agent-autoloop verify-file --workspace /path/to/work --ref reports/a.md \
      --newer-than 2026-11-23T10:00:00+08:00

退出码：
  0  通过
  2  不通过（路径越界、不是普通文件、空文件、早于 --newer-than）

注意：这条命令只校验“文件真实存在且非空”；文件内容是否正确仍由
verify_command 或复核 Agent 判断。分析任务的“本轮新写”在内核里按
Job 开始时间精确判定；自检时可传 --newer-than 近似。
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path


def _parse_time(value: str) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise ValueError("时间为空")
    if text.startswith("@"):
        text = text[1:]
    if text.isdigit():
        return datetime.fromtimestamp(int(text), tz=timezone.utc).astimezone()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as e:
        raise ValueError(f"无法解析时间：{value}") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt


def check_file_evidence(workspace: str, ref: str, newer_than: str = "") -> tuple[bool, str, dict]:
    """按内核同一套规则检查一个文件证据。"""
    data = {"workspace": str(workspace or ""), "ref": str(ref or ""), "ok": False}
    if not str(workspace or "").strip():
        return False, "缺少执行目录", data
    if not str(ref or "").strip():
        return False, "缺少文件路径", data
    base = Path(workspace).expanduser().resolve()
    data["workspace"] = str(base)
    if not base.is_dir():
        return False, f"执行目录不存在：{base}", data

    path = Path(ref).expanduser()
    if not path.is_absolute():
        path = base / path
    try:
        path = path.resolve()
        path.relative_to(base)
    except ValueError:
        data["path"] = str(path)
        return False, f"路径不在执行目录内：{ref}", data
    except OSError as e:
        data["path"] = str(path)
        return False, f"路径不可读：{e}", data
    data["path"] = str(path)

    try:
        if not path.is_file():
            return False, f"不是普通文件或不存在：{ref}", data
        size = path.stat().st_size
        data["size"] = size
        if size <= 0:
            return False, f"文件为空：{ref}", data
        mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        data["mtime"] = mtime.isoformat()
        if newer_than:
            threshold = _parse_time(newer_than)
            if mtime < threshold:
                return False, (
                    f"文件早于指定时间：{ref}（mtime={mtime.isoformat()}，"
                    f"要求 >= {threshold.isoformat()}）"), data
    except OSError as e:
        return False, f"文件不可读：{e}", data
    data["ok"] = True
    return True, f"通过：{path}（{data.get('size', 0)} bytes）", data


def run_cli(args: argparse.Namespace) -> int:
    ok, detail, data = check_file_evidence(
        getattr(args, "workspace", ""), getattr(args, "ref", ""),
        getattr(args, "newer_than", ""))
    if getattr(args, "json", False):
        payload = dict(data, ok=ok, detail=detail)
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(("OK " if ok else "FAIL ") + detail)
    return 0 if ok else 2
