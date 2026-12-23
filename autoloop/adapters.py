"""标准 Agent 适配器：Claude Code / Codex / iCode / OpenCode。

不是「换一个 command 字符串」：每个适配器声明自己的非交互参数、工作目录方式、
输出协议和是否支持会话续跑。`auto` 配置可以直接写 `"adapter": "claude-code"`，
`agent.py` 会按这里生成 argv；老配置的 `command` 数组继续原样工作。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Adapter:
    key: str
    label: str
    description: str
    command: list[str]
    prompt_mode: str = "argv"          # argv / stdin / file
    session_support: bool = False
    output: str = "text"               # text / json
    docs: str = ""
    aliases: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        return {
            "key": self.key, "label": self.label, "description": self.description,
            "command": list(self.command), "promptMode": self.prompt_mode,
            "sessionSupport": self.session_support, "output": self.output,
            "docs": self.docs,
        }


ADAPTERS: dict[str, Adapter] = {
    "claude-code": Adapter(
        key="claude-code",
        label="Claude Code",
        description="Anthropic Claude Code CLI，非交互 print 模式",
        command=["claude", "-p", "{prompt}", "--output-format", "text"],
        prompt_mode="argv",
        session_support=True,
        output="text",
        docs="依赖 `claude` 命令已登录；工作目录由进程 cwd 决定。",
        aliases=("claude", "claude_code", "claude-code"),
    ),
    "codex": Adapter(
        key="codex",
        label="Codex CLI",
        description="OpenAI Codex CLI，exec 非交互模式",
        command=["codex", "exec", "--skip-git-repo-check", "{prompt}"],
        prompt_mode="argv",
        session_support=False,
        output="text",
        docs="依赖 `codex` 命令已登录；非 git 目录需要 --skip-git-repo-check。",
        aliases=("codex-cli",),
    ),
    "icode": Adapter(
        key="icode",
        label="华为 iCode",
        description="iCode run 非交互模式，支持角色（Code/Explore/General/QA）",
        command=["icode", "run", "{prompt}", "-a", "{agent}", "-q"],
        prompt_mode="argv",
        session_support=True,
        output="text",
        docs="沿用现有 `use: icode` 逻辑；长提示词会落成 -t 文件。",
        aliases=("i-code",),
    ),
    "opencode": Adapter(
        key="opencode",
        label="OpenCode",
        description="OpenCode CLI run 模式",
        # opencode run 用 --dir 指定工作目录（进程 cwd 也会生效，但 --dir 更明确，
        # 尤其接 --attach 连远端 server 时只有它说了算）
        command=["opencode", "run", "--dir", "{cwd}", "{prompt}"],
        prompt_mode="argv",
        session_support=False,
        output="text",
        docs="依赖 `opencode` 命令；工作目录走 `--dir`，可在 config 里覆盖 command。",
        aliases=("open-code",),
    ),
}


def normalise(name: str) -> str:
    key = str(name or "").strip().lower()
    if key in ADAPTERS:
        return key
    for adapter in ADAPTERS.values():
        if key in adapter.aliases:
            return adapter.key
    return ""


def get(name: str) -> Adapter | None:
    return ADAPTERS.get(normalise(name))


def command_for(cfg: dict) -> list[str]:
    """配置里显式 command 优先，否则按 adapter / use 取预设。"""
    raw = (cfg or {}).get("command")
    if isinstance(raw, list) and raw:
        return [str(x) for x in raw]
    name = normalise((cfg or {}).get("adapter") or (cfg or {}).get("use") or "")
    if name == "icode":
        return []          # iCode 仍走 agent.py 的专用分支（-t / -s / -C）
    adapter = ADAPTERS.get(name)
    if adapter:
        cmd = list(adapter.command)
        agent_type = str((cfg or {}).get("agent") or "Code")
        return [part.replace("{agent}", agent_type) for part in cmd]
    return []


def doctor(cfg: dict) -> dict:
    """检查一个 agents 配置是否能启动：命令存在、适配器识别、工作目录可用。"""
    name = normalise((cfg or {}).get("adapter") or (cfg or {}).get("use") or "")
    explicit = (cfg or {}).get("command")
    command = command_for(cfg)
    if name == "icode":
        binary = str((cfg or {}).get("binary") or "icode")
        command = [binary]
    elif isinstance(explicit, list) and explicit:
        command = [str(explicit[0])]
    exe = command[0] if command else ""
    found = shutil.which(exe) if exe else ""
    return {
        "adapter": name or ("custom" if command else ""),
        "label": ADAPTERS[name].label if name in ADAPTERS else "自定义命令",
        "executable": exe,
        "path": found,
        "ok": bool(found),
        "error": "" if found else (f"找不到可执行文件 {exe}" if exe else "没有配置 adapter 或 command"),
    }


def listing() -> list[dict]:
    return [a.to_dict() for a in ADAPTERS.values()]
