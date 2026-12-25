"""用户写在提示词框里的 `@连接器` / `/skill`，到了执行时刻要变成「现场」。

会话页早就这么做（`factory/assistant.py::_gather_ctx`），但另外三条链路以前
只把它们当普通字符串：工厂工单的说明/验收条件、规则任务的提示词、目标的说明，
`@gitee:i:IL4HO7` 和 `/autoloop` 原样进了提示词，Agent 只能猜。

这里把同一套展开抽出来给三条链路共用，做三类引用：

- `@连接器实例:种类:对象id`：给 id、标题、直达链接，外加「改动该走哪个 skill、
  凭据在哪个环境变量」——正文和大纲一律不塞，那属于「需要时才取」的东西，
  塞进来既撑爆窗口，也容易把一份过时快照当成事实；
- `@项目:<pid>:v:<看板>`：给这张看板的 id 和当前定义（数据源、图型、算法、
  分组），并说明改它要带上 id；只给名字的话「改成折线」改哪张全靠猜；
- `/skill`：给 skill 目录和 SKILL.md 正文，因为用户点名的就是「照这套规矩干」。

展开时刻是**发提示词之前**，不是落库时：周期规则今天跑和下周跑，@ 到的
对象可能已经变了；存成快照比不解析更糟。

任何一步出错都只降级（少一行说明），绝不让这句话失败。
"""
from __future__ import annotations

SENTINEL = "[引用对象]"


def default_skill_dir() -> str:
    """当前配置里的 skill 目录；读不到就当没配（`/xxx` 会安静跳过）。"""
    try:
        from .config import Config, home_dir
        return str(Config.load(home_dir() / "config.json").skill_dir or "")
    except Exception:  # noqa: BLE001 - 配置读不到不该让提示词失败
        return ""


def env_of(text: str) -> dict[str, str]:
    """这段文字 @ 到的连接器要给子进程的环境变量（地址 + 凭据）。

    只认已配置的实例 id，所以对整段成品提示词反查也是安全的：普通文本里
    出现 `@foo:bar` 不会命中，除非那真的是一个连接器实例。
    """
    try:
        from . import connectors as _conn
        return _conn.env_for(str(text or ""))
    except Exception:  # noqa: BLE001
        return {}


def collect(text: str, skill_dir: str | None = None) -> tuple[str, dict[str, str]]:
    """扫一段用户写的话，返回 (要追加进提示词的块, 要注入的环境变量)。

    没有引用就返回 `("", {})`：调用方据此判断「不用动提示词」，不必自己判空。
    """
    raw = str(text or "")
    if not raw.strip():
        return "", {}
    if SENTINEL in raw:                 # 已经展开过（重试/续跑会带着块回来）
        return "", env_of(raw)
    lines: list[str] = []
    try:
        from . import connectors as _conn
        lines.extend(_conn.context_lines(raw))
    except Exception:  # noqa: BLE001 - 连接器全挂了也只是少一段说明
        pass
    try:
        from .factory import views as _views
        got = _views.ref_lines(raw)
        if got:
            lines.extend(["", "这条提示词 @ 到了这些看板（改它们就按下面的 id 传字段）："])
            lines.extend(got)
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import skills as _sk
        where = default_skill_dir() if skill_dir is None else skill_dir
        got = _sk.context_lines(raw, where)
        if got:
            lines.extend(["", "用户还点名了这些技能，照它们的要求做："])
            lines.extend(got)
    except Exception:  # noqa: BLE001
        pass
    if not lines:
        return "", {}
    head = (f"{SENTINEL}（用户提示词里 @ 了外部对象 / 点了技能，下面是这一刻"
            "取到的现场；对象内容自己按 skill 去取，别凭标题猜正文）")
    return "\n".join([head] + lines), env_of(raw)


def attach(prompt: str, text: str, skill_dir: str | None = None) -> str:
    """把 `text` 里的引用展开后接在 `prompt` 后面；没有引用就原样返回。"""
    block, _env = collect(text, skill_dir)
    if not block:
        return prompt
    return (prompt.rstrip() + "\n\n" + block) if prompt.strip() else block
