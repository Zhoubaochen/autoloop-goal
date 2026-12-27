"""会话里 Agent 生成给人看的交付文档：html / md / 表格 / 图片。

为什么要有这个：Agent 在会话里写完东西，常常落在一个谁都找不着的地方——它自己挑的文件名、
某次临时目录、或者干脆只在回复里贴一段文本。人回头想再看一眼「上周让它做的那个看板」，
只能翻聊天记录。

约定很简单：每个工厂项目一个目录 ``<home>/artifacts/<pid>/``，Agent 要产出文档就往里写，
这里负责列出来、安全地读出来、给一个能发出去的链接。目录之外的文件一律不认，路径里带
``..`` 的也一律不认。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import re
import time
from pathlib import Path

from autoloop.config import home_dir

# 只认这些人能直接看的类型：能打开、能另存、能发出去。
KINDS = {
    ".html": "html", ".htm": "html",
    ".md": "md", ".markdown": "md", ".txt": "md",
    ".csv": "sheet", ".tsv": "sheet", ".xls": "sheet", ".xlsx": "sheet",
    ".pdf": "pdf",
    ".png": "img", ".jpg": "img", ".jpeg": "img", ".gif": "img", ".svg": "img", ".webp": "img",
}
MAX_BYTES = 12 * 1024 * 1024
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_H1_RE = re.compile(r"^\s*#\s+(.+)$", re.M)
_BAD = re.compile(r"[\\/]|\.\.|^\.+$")


def safe_pid(pid: str) -> str:
    return re.sub(r"[^0-9A-Za-z_-]", "", str(pid or "")) or "default"


def root(pid: str) -> Path:
    """项目交付物的根目录（不创建）。"""
    return home_dir() / "artifacts" / safe_pid(pid)


def folder(pid: str) -> Path:
    """项目交付物目录，用之前先建好——不然 Agent 写文件会失败。"""
    p = root(pid)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p


def safe_name(name: str) -> str:
    """只取最后一段文件名，把 path traversal 掐死在这一层。"""
    leaf = str(name or "").replace("\\", "/").split("/")[-1].strip()
    if not leaf or _BAD.search(leaf):
        return ""
    return leaf


def resolve(pid: str, name: str) -> Path | None:
    leaf = safe_name(name)
    if not leaf:
        return None
    p = (root(pid) / leaf)
    try:
        p = p.resolve()
        base = root(pid).resolve()
    except OSError:
        return None
    if base not in p.parents:
        return None
    return p if p.is_file() else None


def kind_of(path: Path) -> str:
    return KINDS.get(path.suffix.lower(), "")


def title_of(path: Path, kind: str = "") -> str:
    """列表里显示什么标题：html 取 <title>，md 取第一个 # 标题，其余用文件名。"""
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:8000]
    except OSError:
        return path.name
    if kind == "html":
        m = _TITLE_RE.search(head)
        if m:
            return re.sub(r"\s+", " ", m.group(1)).strip()[:80] or path.name
    if kind == "md":
        m = _H1_RE.search(head)
        if m:
            return m.group(1).strip()[:80] or path.name
    return path.name


def _salt() -> bytes:
    """分享链接的签名盐：第一次用的时候生成，存在数据目录里。"""
    p = home_dir() / ".artifact-salt"
    try:
        if p.is_file():
            data = p.read_bytes().strip()
            if data:
                return data
    except OSError:
        pass
    data = os.urandom(16).hex().encode("ascii")
    try:
        p.write_bytes(data)
    except OSError:
        pass
    return data


# 分享状态：谁收回了自己的链接，不能只靠签名——签名是确定性的，签出去的链接永远有效。
# 所以每个文件带一个「第几版」：收回时版本 +1，旧链接立刻对不上；再发就是新链接。
_SHARES = ".shares.json"


def _shares_file() -> Path:
    return home_dir() / "artifacts" / _SHARES


def _load_shares() -> dict:
    try:
        raw = _shares_file().read_text(encoding="utf-8")
        data = json.loads(raw or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_shares(data: dict) -> None:
    p = _shares_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def share_state(pid: str, name: str) -> dict:
    """这份文件现在还能不能对外分享，以及它是第几版链接。"""
    rec = (_load_shares().get(safe_pid(pid)) or {}).get(safe_name(name)) or {}
    if not isinstance(rec, dict):
        rec = {}
    return {"on": bool(rec.get("on", True)), "epoch": int(rec.get("epoch") or 0)}


def set_share(pid: str, name: str, on: bool) -> dict:
    """收回 / 恢复分享。收回时把版本往前推一格：已经发出去的旧链接一律作废。"""
    pid_key, leaf = safe_pid(pid), safe_name(name)
    if not leaf:
        return {"on": False, "epoch": 0}
    data = _load_shares()
    per = data.get(pid_key)
    per = per if isinstance(per, dict) else {}
    cur = share_state(pid, leaf)
    epoch = cur["epoch"]
    if not on and cur["on"]:
        epoch += 1          # 收回那一刻换版：老链接失效，恢复后拿到的也是新链接
    per[leaf] = {"on": bool(on), "epoch": epoch}
    data[pid_key] = per
    _save_shares(data)
    return {"on": bool(on), "epoch": epoch}


def token(pid: str, name: str) -> str:
    """确定性签名：同一个文件、同一版链接就是同一个串，不用建表，也不用清理。"""
    epoch = share_state(pid, name)["epoch"]
    msg = f"{safe_pid(pid)}/{safe_name(name)}#{epoch}".encode("utf-8")
    return hmac.new(_salt(), msg, hashlib.sha256).hexdigest()[:24]


def check(pid: str, name: str, given: str) -> bool:
    if not given or not share_state(pid, name)["on"]:
        return False
    return hmac.compare_digest(token(pid, name), str(given))


def share_path(pid: str, name: str) -> str:
    from urllib.parse import quote
    return f"/s/a/{safe_pid(pid)}/{quote(safe_name(name))}?t={token(pid, name)}"


def describe(pid: str, path: Path) -> dict:
    kind = kind_of(path)
    try:
        st = path.stat()
    except OSError:
        return {}
    shared = share_state(pid, path.name)["on"]
    return {
        "name": path.name,
        "kind": kind,
        "size": int(st.st_size),
        "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
        "title": title_of(path, kind),
        "huge": st.st_size > MAX_BYTES,
        "url": f"/factory/api/projects/{safe_pid(pid)}/artifacts/raw/{path.name}",
        "shared": shared,
        # 收回之后就不给链接了：界面上也就没有「复制」可点
        "share": share_path(pid, path.name) if shared else "",
    }


def listing(pid: str, limit: int = 200) -> list[dict]:
    base = root(pid)
    if not base.is_dir():
        return []
    out: list[dict] = []
    for p in sorted(base.iterdir(), key=lambda x: x.stat().st_mtime if x.exists() else 0,
                    reverse=True):
        if not p.is_file() or not kind_of(p) or p.name.startswith("."):
            continue
        item = describe(pid, p)
        if item:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def content_type(path: Path) -> str:
    ctype = mimetypes.guess_type(str(path))[0] or ""
    if path.suffix.lower() in (".md", ".markdown"):
        return "text/plain; charset=utf-8"   # 原文给人看，不搞渲染
    if ctype.startswith("text/") or ctype in ("application/json",):
        return (ctype or "text/plain").split(";")[0] + "; charset=utf-8"
    return ctype or "application/octet-stream"


def prompt_lines(pid: str) -> list[str]:
    """写进提示词的「交付物约定」：目录在哪、什么风格、链接怎么给。"""
    p = folder(pid)
    sp = safe_pid(pid)
    return [
        "（交付物：要产出一份能给人看的东西——报告、表格、可视化单页——就写到下面这个目录，",
        f"文件名说清内容；目录是 {p} 。这些文件会出现在工厂项目卡片的「交付物」里，人会去点开、",
        "拿链接发给别人，所以不要写到别处，也不要只在回复里贴一大段正文。）",
        "回复里说清「产出了什么」之后，必须把打不开的路径换成能点的链接：",
        f"/factory/api/projects/{sp}/artifacts/raw/<文件名>（相对本机 AutoLoop 站点，"
        "浏览器里就是 http://127.0.0.1:4200 加这个路径）。"
        "只报本机文件路径等于没给，人要的是双击能打开的东西；会话会在回复下面自动补卡片，"
        "但正文里带上链接仍然要有。",
        "可视化单页用一段 html 自包含（样式和脚本内联，不引外网 CDN），按 Slack 卡片那套排版：",
        "浅灰底、白卡片、12px 圆角、左侧一条 4px 主色竖条，卡片头是标题和一句摘要，",
        "下面是 2–4 个数字块（大号数字 + 小标签），再往下是要点列表；一屏能看完，不要做成长报告。",
    ]
