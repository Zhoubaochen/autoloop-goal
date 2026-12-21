"""Skill 目录：一个目录，底下每个子目录是一个 skill（目录名就是 skill 名）。

会话里打 `/` 就能选：选中插一句 `/名字`，后端在提问前把这个 skill 的
`SKILL.md` 说明和开头一段正文写进现场，Agent 才知道要照哪套规矩做。

这里只做「读目录、列名字、取正文」三件事，落盘配置在 `config.py`，接口在
`webapp.py` / `factory/web.py`。
"""
from __future__ import annotations

import re
from pathlib import Path

SKILL_FILE = "SKILL.md"
DESC_LIMIT = 160          # 菜单上那一行说明，太长会把列表撑变形
BODY_LIMIT = 6000         # 塞进提示词的正文上限，免得一句话把上下文吃满
LIST_LIMIT = 200          # 一个目录最多列这么多，再多就是选错了目录

# `/名字`：前面必须是行首或空白，免得把 http://a/b 这种 URL 当 skill
_USE = re.compile(r"(?:^|(?<=\s))/([^\s/]+)")


def parse_dir(value) -> Path | None:
    """配置里的目录：空 = 没配；`~` 展开；相对路径按数据目录算的是调用方的事。"""
    text = str(value or "").strip()
    if not text:
        return None
    return Path(text).expanduser()


def _read_desc(folder: Path) -> str:
    """取 SKILL.md frontmatter 里的 description，没有就取正文第一行。"""
    path = folder / SKILL_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            m = re.match(r"\s*description\s*:\s*(.+)$", line)
            if m:
                return m.group(1).strip().strip("\"'")[:DESC_LIMIT]
    for line in lines:
        s = line.strip().lstrip("#").strip()
        if s and s != "---":
            return s[:DESC_LIMIT]
    return ""


def list_skills(dirpath) -> list[dict]:
    """列出目录下的子目录（= skill）。不是目录、或者配的目录不存在，回空列表。"""
    root = parse_dir(dirpath)
    if root is None or not root.is_dir():
        return []
    out = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for item in entries:
        if len(out) >= LIST_LIMIT:
            break
        if not item.is_dir() or item.name.startswith((".", "_")):
            continue
        out.append({"name": item.name, "desc": _read_desc(item),
                    "hasSkill": (item / SKILL_FILE).is_file()})
    return out


def used(text: str) -> list[str]:
    """这句话里 `/名字` 引用了哪些 skill（去重，保持出现顺序）。"""
    seen, out = set(), []
    for m in _USE.finditer(str(text or "")):
        name = m.group(1)
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _body(folder: Path) -> str:
    try:
        return (folder / SKILL_FILE).read_text(encoding="utf-8")[:BODY_LIMIT]
    except OSError:
        return ""


def resolve(name: str, dirpath) -> Path | None:
    """按名字找 skill 目录：配的 skill 目录优先，再退到连接器自带的 skill。

    连接器可以把自己的 SKILL.md 放在插件目录里（`connectors/gitee/SKILL.md`），
    装插件就等于装了操作手册，用户不必再往 skill 目录里复制一份。
    """
    name = str(name or "").strip()
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    root = parse_dir(dirpath)
    if root is not None:
        folder = root / name
        # 目录在就算找到了：可能只是还没写 SKILL.md，交给调用方降级说明
        if folder.is_dir():
            return folder
    try:
        from . import connectors as _conn
        path = _conn.skill_file(name)
    except Exception:  # noqa: BLE001 - 连接器挂了不影响 skill 目录里的那些
        path = None
    return path.parent if path else None


def body(name: str, dirpath) -> str:
    """skill 正文（截断）；找不到就是空串。"""
    folder = resolve(name, dirpath)
    return _body(folder) if folder else ""


def context_lines(text: str, dirpath) -> list[str]:
    """给 Agent 的现场：这句里点名的 skill 是谁、在哪、要求什么。"""
    names = used(text)
    if not names:
        return []
    # 没配 skill 目录、连接器里也没有这个 skill：当成普通斜杠文本，别多嘴
    quiet_miss = parse_dir(dirpath) is None
    lines: list[str] = []
    for name in names:
        folder = resolve(name, dirpath)
        if folder is None:
            if quiet_miss:
                continue
            lines.append(f"用了 /{name}，但 skill 目录里没有这个目录，连接器目录里也没找到，"
                         "忽略这条引用")
            continue
        if not (folder / SKILL_FILE).is_file():
            lines.append(f"用了 /{name}：目录 {folder} 里没有 {SKILL_FILE}，只能按目录名理解")
            continue
        lines.append(f"用户点名用 skill「{name}」，目录：{folder}。以下是要照做的内容：")
        lines.append(_body(folder).strip())
    return lines
