#!/usr/bin/env python3
r"""按 iCode 自己的机制跑一遍：profile → skills → memory → MCP，全程不花 token。

为什么要有这个：AutoLoop 原来自己把 skill 正文、长期记忆、连接器结果拼进提示词，
判断「agent 到底会不会加载、加载成什么样」只能靠肉眼和真模型试。iCode 这套机制
（agent profile / skills.paths / memory.files / tools.mcp）全是本地加载，不需要模型。
把它的加载器直接调一遍，就能在没有 token 的机器上验证：

- profile 里声明的字段有没有被正确解析（含 mcp 的 stdio/env/prefix）
- skills 目录里的 SKILL.md 是否够格被识别（frontmatter 校验、两层扫描）
- memory 文件是否真能读进来、吃多少 token、有没有超 35k 上限被跳过
- MCP server 能不能被 iCode 的连接器连上、列出哪些工具

必须用 iCode 自己的解释器跑（装了 chrys 的那个）：

    & "$env:APPDATA\uv\tools\icode-tui\Scripts\python.exe" scripts/mock_mech.py --agent Code
    & "...\python.exe" scripts/mock_mech.py --profile D:\tmp\probe.yaml --cwd D:\work --json

退出码：0 全部正常；1 有失败项（profile 读不了、skill 校验不过、mcp 连不上）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path


def _imports():
    """chrys 不在 PYTHONPATH 时给出可操作的报错，而不是一屏 traceback。"""
    try:
        from chrys.service.context.memory_loader import (MemoryConfig,
                                                         load_memory_content)
        from chrys.service.mcp.adapter import MCPAdapter
        from chrys.service.profiles.agents.loader import load_profile_from_yaml
        from chrys.service.skills.loader import discover_file_skills
    except ImportError as exc:  # pragma: no cover - 环境不对才走这里
        print(f"mock_mech: 找不到 chrys（{exc}）。请用 iCode 自带解释器：\n"
              r'  %APPDATA%\uv\tools\icode-tui\Scripts\python.exe', file=sys.stderr)
        raise SystemExit(2)
    return MemoryConfig, load_memory_content, MCPAdapter, load_profile_from_yaml, discover_file_skills


def _user_skill_dirs() -> list[str]:
    """iCode 的三处用户级 skill 目录（跟源码里 skills.md 写的一致）。"""
    out = []
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    out.append(str(Path(appdata) / "chrys" / "skills"))
    out.append(str(Path.home() / ".agents" / "skills"))
    return out


def _profile_path(agent: str, explicit: str) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "chrys" / "agents" / f"{agent}.yaml"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="用 iCode 的加载器验一遍技能/记忆/MCP（不需要模型）")
    p.add_argument("--agent", default="Code", help="内置智能体名，对应 %%APPDATA%%\\chrys\\agents\\<名字>.yaml")
    p.add_argument("--profile", default="", help="直接指定 agent profile 的 yaml 路径")
    p.add_argument("--cwd", default="", help="工作目录：相对路径的 skills/memory 按它解析，MCP 的 cwd 也用它")
    p.add_argument("--json", action="store_true", help="只输出 JSON")
    args = p.parse_args(argv)

    MemoryConfig, load_memory_content, MCPAdapter, load_profile_from_yaml, discover_file_skills = _imports()

    cwd = str(Path(args.cwd).expanduser().resolve()) if args.cwd else os.getcwd()
    path = _profile_path(args.agent, args.profile)
    report: dict = {"profile": str(path), "cwd": cwd, "ok": True, "problems": []}

    if not path.is_file():
        print(f"mock_mech: 找不到 profile {path}", file=sys.stderr)
        return 2
    prof = load_profile_from_yaml(path)
    report["agent"] = {"name": getattr(prof, "name", ""),
                       "display": getattr(prof, "display_name", "")}

    # ---- skills ----
    skill_cfg = getattr(prof, "skills", None)
    declared = list(getattr(skill_cfg, "paths", []) or [])
    roots: list[str] = []
    for raw in declared:
        cand = Path(raw).expanduser()
        if not cand.is_absolute():
            cand = Path(cwd) / cand
        roots.append(str(cand))
    if getattr(skill_cfg, "auto_load_user_agents_skills", True):
        roots.extend(_user_skill_dirs())
    if getattr(skill_cfg, "auto_load_cwd_agents_skills", True):
        roots.append(str(Path(cwd) / ".agents" / "skills"))
    seen, uniq = set(), []
    for r in roots:
        if r not in seen:
            seen.add(r)
            uniq.append(r)
    exts = tuple(getattr(skill_cfg, "script_extensions", [".py", ".sh", ".ps1"]) or [])
    skills, failures = discover_file_skills(
        uniq, script_extensions=exts,
        script_filter=None, resource_filter=None)
    report["skills"] = {
        "roots": uniq,
        "loaded": [{"name": s.name, "description": (s.description or "")[:120],
                    "dir": getattr(s, "directory", "") or getattr(s, "path", "")}
                   for s in skills],
        "failed": [{"dir": getattr(f, "directory", ""), "reason": str(getattr(f, "reason", f))}
                   for f in failures],
    }
    if failures:
        report["ok"] = False
        report["problems"].append(f"{len(failures)} 个 skill 没通过校验")

    # ---- memory ----
    mem_cfg = getattr(prof, "memory", None)
    files = list(getattr(mem_cfg, "files", []) or [])
    folders = list(getattr(mem_cfg, "folders", []) or [])
    content = load_memory_content(MemoryConfig(files=files, folders=folders), cwd)
    report["memory"] = {
        "files": files, "folders": folders,
        "loaded": list(content.loaded_files),
        "missing": list(content.missing_paths),
        "skipped": list(content.skipped_files),
        "tokens": content.token_count,
        "truncated": bool(content.truncated),
    }
    if content.missing_paths:
        report["problems"].append(f"记忆文件缺失 {len(content.missing_paths)} 个")
    if content.truncated:
        report["problems"].append("记忆超过 35000 token，后面的被跳过")

    # ---- mcp ----
    tools_cfg = getattr(prof, "tools", None)
    servers = list(getattr(tools_cfg, "mcp", []) or [])
    mcp_out = []
    adapter = MCPAdapter(session_id="mock-mech", stdio_cwd=cwd)
    for srv in servers:
        item = {"name": getattr(srv, "name", ""),
                "transport": getattr(srv, "transport", ""),
                "enabled": bool(getattr(srv, "enabled", True))}
        if not item["enabled"]:
            item["skipped"] = "disabled"
            mcp_out.append(item)
            continue
        try:
            rep = asyncio.run(adapter.test_connection(srv))
            item.update({
                "ok": True,
                "server": f"{rep.server_title or rep.server_name} {rep.server_version or ''}".strip(),
                "protocol": rep.protocol_version,
                "capabilities": list(rep.capabilities),
                "cwd": rep.effective_cwd,
                "tools": [{"name": n, "desc": (d or "")[:80]} for n, d in rep.tools],
            })
        except Exception as exc:  # noqa: BLE001 - 连不上要把原因原样报出来
            item.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            report["ok"] = False
            report["problems"].append(f"MCP {item['name']} 连不上：{exc}")
        mcp_out.append(item)
    report["mcp"] = mcp_out

    # ---- compaction（只报配置，不触发：它按模型窗口自动跑）----
    comp = getattr(prof, "compaction", None)
    report["compaction"] = {
        "last_words_max_output_tokens": getattr(comp, "last_words_max_output_tokens", None),
        "side_call_budget": getattr(comp, "phase4_side_call_token_budget", None),
        "has_template": bool(getattr(comp, "last_words_template", "") or ""),
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"profile : {report['profile']}  ({report['agent']['name']})")
        print(f"cwd     : {cwd}")
        print(f"skills  : {len(report['skills']['loaded'])} 个加载"
              + (f"，{len(report['skills']['failed'])} 个失败" if report["skills"]["failed"] else ""))
        for s in report["skills"]["loaded"]:
            print(f"          - {s['name']}  {s['description'][:60]}")
        for f in report["skills"]["failed"]:
            print(f"          ! {f['dir']}: {f['reason']}")
        m = report["memory"]
        print(f"memory  : {len(m['loaded'])} 个文件，{m['tokens']} token"
              + (f"，缺 {len(m['missing'])}" if m["missing"] else "")
              + ("，已截断" if m["truncated"] else ""))
        for f in m["loaded"]:
            print(f"          - {f}")
        for item in report["mcp"]:
            if item.get("skipped"):
                print(f"mcp     : {item['name']} （{item['skipped']}）")
            elif item.get("ok"):
                names = ", ".join(t["name"] for t in item["tools"]) or "（没有工具）"
                print(f"mcp     : {item['name']} ✓ {item['server']} / {item['protocol']} → {names}")
            else:
                print(f"mcp     : {item['name']} ✗ {item['error']}")
        c = report["compaction"]
        print(f"压缩    : LastWords {c['last_words_max_output_tokens']} token，"
              f"模板{'有' if c['has_template'] else '无'}（触发由模型窗口自动决定）")
        print("结论    : " + ("全部通过" if report["ok"] else "；".join(report["problems"])))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
