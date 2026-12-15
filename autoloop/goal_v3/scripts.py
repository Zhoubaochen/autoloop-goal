"""检查点命令的只读解析：认命令 / 认脚本文件 / 读内容 / 算 diff。

页面只能「看」，不能改脚本内容；改内容由 Agent 按自然语言执行，本模块只负责
把命令拆解清楚、把文件内容安全地读出来（限制在目标工作目录内 + 限长）。
"""

from __future__ import annotations

import difflib
import hashlib
import os
from pathlib import Path

MAX_BYTES = 200_000
MAX_LINES = 4000

SCRIPT_SUFFIXES = {
    ".py", ".pyw", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd",
    ".js", ".mjs", ".rb", ".pl",
}

RUNNERS = {
    "python", "python.exe", "python3", "python3.exe", "py", "py.exe",
    "bash", "sh", "zsh", "pwsh", "pwsh.exe", "powershell", "powershell.exe",
    "node", "node.exe", "ruby", "perl", "perl.exe",
}


def split_command(cmd: str) -> list[str]:
    """按空格拆命令行，尊重引号（Windows 路径常带空格）。"""
    text = str(cmd or "").strip()
    if not text:
        return []
    out: list[str] = []
    buf: list[str] = []
    quote = ""
    for ch in text:
        if quote:
            if ch == quote:
                quote = ""
            else:
                buf.append(ch)
        elif ch in "'\"":
            quote = ch
        elif ch.isspace():
            if buf:
                out.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


def _is_script_name(token: str) -> bool:
    name = Path(str(token).replace("\\", "/")).name.lower()
    return any(name.endswith(suffix) for suffix in SCRIPT_SUFFIXES)


def script_token(cmd: str) -> str:
    """从检查命令里认出被执行的脚本文件（相对或绝对路径），认不出返回空串。

    覆盖三种常见写法：
      1. ``scripts/verify_check.py --cov``          → 第 1 个 token 本身就是脚本
      2. ``python verify_check.py``                 → runner 之后的 token
      3. ``"C:\\...\\.venv\\Scripts\\python.exe" verify.py`` → runner 带绝对路径
    """
    tokens = split_command(cmd)
    if not tokens:
        return ""
    head = tokens[0]
    head_name = Path(head.replace("\\", "/")).name.lower()
    if _is_script_name(head):
        return head
    if head_name in RUNNERS and len(tokens) > 1:
        for tok in tokens[1:]:
            if tok.startswith("-"):
                continue
            if _is_script_name(tok):
                return tok
            break
    return ""


def _within(cwd: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(cwd.resolve())
        return True
    except (ValueError, OSError):
        return False


def resolve_script(cmd: str, cwd: str | Path) -> tuple[Path | None, str, str]:
    """返回 (绝对路径, 相对路径, 拒绝原因)。只在目标工作目录内认脚本。"""
    token = script_token(cmd)
    if not token:
        return None, "", ""
    base = Path(str(cwd or ".").strip() or ".").expanduser()
    raw = Path(token).expanduser()
    target = raw if raw.is_absolute() else (base / raw)
    if not _within(base, target):
        return None, "", "脚本不在目标工作目录内，页面不展示、也不允许 Agent 改动"
    try:
        rel = target.resolve().relative_to(base.resolve()).as_posix()
    except (ValueError, OSError):
        rel = token.replace("\\", "/")
    return target, rel, ""


def read_source(cmd: str, cwd: str | Path) -> dict:
    """只读地取出一份检查点命令/脚本的可展示内容。

    kind=command：只有命令行本身；kind=file：脚本路径 + 内容（截断到限长）。
    ``editable`` 明确写出页面不可改内容、只有 Agent 可以按自然语言改。
    """
    text = str(cmd or "").strip()
    base = str(cwd or "").strip()
    path, rel, denied = resolve_script(text, base)
    payload: dict = {
        "cmd": text,
        "cwd": base,
        "argv": split_command(text),
        "kind": "command" if path is None else "file",
        "path": "",
        "rel": "",
        "exists": False,
        "size": 0,
        "mtime": "",
        "sha256": "",
        "lines": 0,
        "content": "",
        "truncated": False,
        "note": "",
        "editable": {
            "page": False,
            "agent": path is not None,
            "pageReason": "脚本内容只能查看；要改由 Agent 按自然语言指令执行",
            "agentReason": "在目标工作目录内改这个脚本" if path is not None else "",
        },
    }
    if path is None:
        payload["note"] = denied or ("没有指向脚本文件，这里只展示命令本身" if text else "这条检查还没有命令")
        return payload

    payload["path"] = str(path)
    payload["rel"] = rel or path.name
    if not path.is_file():
        payload["note"] = "命令指向的脚本文件当前不存在（可能还没生成、或已被删除）"
        return payload

    payload["exists"] = True
    try:
        stat = path.stat()
        payload["size"] = int(stat.st_size)
        payload["mtime"] = _iso(stat.st_mtime)
        blob = path.read_bytes()
        payload["sha256"] = hashlib.sha256(blob).hexdigest()[:16]
        text_body = blob[:MAX_BYTES].decode("utf-8", errors="replace")
        lines = text_body.splitlines()
        if len(lines) > MAX_LINES:
            text_body = "\n".join(lines[:MAX_LINES])
            payload["truncated"] = True
            payload["note"] = f"文件较大，只展示前 {MAX_LINES} 行"
        payload["content"] = text_body
        payload["lines"] = len(text_body.splitlines())
    except OSError as exc:
        payload["exists"] = False
        payload["note"] = f"读取失败：{exc}"
    return payload


def _iso(ts: float) -> str:
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def sha16(path: Path | str) -> str:
    p = Path(path)
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


def unified_diff(before: str, after: str, rel: str, context: int = 3) -> str:
    diff = difflib.unified_diff(
        str(before or "").splitlines(), str(after or "").splitlines(),
        fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm="", n=context,
    )
    text = "\n".join(diff)
    return text[:6000]


def script_language(rel: str) -> str:
    suffix = os.path.splitext(str(rel or ""))[1].lower()
    return {
        ".py": "python", ".pyw": "python", ".sh": "shell", ".bash": "shell",
        ".zsh": "shell", ".ps1": "powershell", ".bat": "batch", ".cmd": "batch",
        ".js": "javascript", ".mjs": "javascript", ".rb": "ruby", ".pl": "perl",
    }.get(suffix, "text")
