"""autoloop 这台机器到底能干什么：现算，不手抄。

为什么要现算：能力清单一旦靠人维护就会漂——新加了一个动作、一个接口，文档忘了改，
Agent 就会说「这个我做不了」，而用户知道其实能做。这里全部从代码本身长出来：

- 动作：读 `assistant._PLAN_ACTIONS` 与 `_ACTION_DOC`（planner 认得的那套动作名和说明）
- 接口：读当前 Flask app 的 `url_map`，只留 `/api/`（工厂那套）
- 技能：扫配置里的 skill 目录，读每个 SKILL.md 的 name/description
- 连接器：读 `connectors` 注册表

给三类人用：
1. 提示词：`digest()` 生成一段摘要在「系统现场」后面，Agent 一眼知道自己有什么手脚；
2. 想细看的 Agent / 人：`GET /factory/api/capabilities`（JSON）和 `.md`（可读）；
3. 一致性测试：新增动作却没写说明，测试直接红。
"""

from __future__ import annotations

import re
import time
from pathlib import Path

_DIGEST: tuple[float, str] | None = None

# 摘要里的条数上限：提示词是每一轮都要付一次钱的地方，宁可少列几条，
# 也别把 60 个接口全塞进去——详细清单有接口可查。
DIGEST_ACTION_LIMIT = 40
DIGEST_ENDPOINT_LIMIT = 10
DIGEST_SKILL_LIMIT = 8

_DOC_LINE = re.compile(r"^-\s+([a-z_,\s/]+?)：(.+)$")


def _actions() -> list[dict]:
    """planner 认得的动作 + 每个动作的一句说明（从 _ACTION_DOC 里逐行读出来）。"""
    from . import assistant as A

    docs: dict[str, str] = {}
    for line in (A._ACTION_DOC or "").splitlines():
        m = _DOC_LINE.match(line.strip())
        if not m:
            continue
        names = [n.strip() for n in m.group(1).split("/") if n.strip()]
        desc = m.group(2).strip()
        for n in names:
            docs[n] = desc
    out = []
    for name in sorted(A._PLAN_ACTIONS or []):
        out.append({
            "name": name,
            "doc": docs.get(name, ""),
            "documented": name in docs,
            "irreversible": name in getattr(A, "_RISKY_ACTS", set()),
            "can_chain": name not in getattr(A, "_CHAIN_FORBIDDEN", set()),
        })
    return out


def _endpoints(app=None) -> list[dict]:
    """工厂那套 HTTP 接口：从 url_map 现取，方法 + 路径 + 视图函数首行说明。"""
    if app is None:
        try:
            from flask import current_app
            app = current_app._get_current_object()
        except Exception:  # noqa: BLE001 - 不在请求里（比如跑规则）就没有接口清单
            return []
    out = []
    try:
        rules = sorted(app.url_map.iter_rules(), key=lambda r: str(r.rule))
    except Exception:  # noqa: BLE001
        return []
    for rule in rules:
        path = str(rule.rule)
        if "/api/" not in path or path.startswith("/api/static"):
            continue
        methods = sorted(m for m in (rule.methods or ()) if m not in ("HEAD", "OPTIONS"))
        if not methods:
            continue
        doc = ""
        fn = app.view_functions.get(rule.endpoint)
        if fn is not None:
            first = (fn.__doc__ or "").strip().splitlines()
            doc = first[0].strip() if first else ""
        out.append({"methods": methods, "path": str(rule.rule),
                    "endpoint": str(rule.endpoint), "doc": doc})
    return out


def _skills(skill_dir: str = "") -> list[dict]:
    """本机装了这个工具能读的技能：目录名 + SKILL.md 里的 description。"""
    try:
        from autoloop import skills as _sk
        if not skill_dir:
            from autoloop.config import Config, home_dir
            skill_dir = str(Config.load(home_dir() / "config.json").skill_dir or "")
        return [{"name": s.get("name") or "", "desc": _clean(s.get("desc"))}
                for s in _sk.list_skills(skill_dir) if s.get("name")]
    except Exception:  # noqa: BLE001 - 技能目录读不到不该让清单整块挂掉
        return []


def _connectors() -> list[dict]:
    try:
        from autoloop import connectors as C
        reg = C.plugins() or {}
        return [{"kind": str(k)} for k in sorted(reg)]
    except Exception:  # noqa: BLE001 - 连接器读不到当没有，别让清单报错
        return []


def _clean(s: object) -> str:
    return " ".join(str(s or "").split())[:120]


def catalog(app=None, skill_dir: str = "") -> dict:
    """完整清单（给接口用）。"""
    return {
        "actions": _actions(),
        "endpoints": _endpoints(app),
        "skills": _skills(skill_dir),
        "connectors": _connectors(),
    }


def digest(skill_dir: str = "") -> str:
    """一段给提示词用的摘要：动作、技能、连接器、接口，各自点到为止。

    每句话都要付一次 token，所以动作/技能/连接器那段带 60 秒缓存（只跟代码和
    技能目录变）；接口那段**每次现算**——它要看请求里的 `url_map`，缓存一份
    在线程里算出来的空清单会让 Agent 以为这台机器没有 HTTP 接口。
    """
    global _DIGEST
    now = time.time()
    if _DIGEST and now - _DIGEST[0] < 60:
        base = _DIGEST[1]
    else:
        base = _build_digest(skill_dir)
        _DIGEST = (now, base)
    eps = _endpoints_line()
    return base + ("\n" + eps if eps else "")


def _endpoints_line() -> str:
    eps = _endpoints()
    if not eps:
        return ""
    pick = eps[:DIGEST_ENDPOINT_LIMIT]
    tail = (f"……共 {len(eps)} 个，完整清单见 /factory/api/capabilities"
            if len(eps) > len(pick) else "")
    return "接口：" + "；".join(
        f"{'/'.join(e['methods'])} {e['path']}" for e in pick) + tail


def _build_digest(skill_dir: str = "") -> str:
    acts = _actions()
    undoc = [a["name"] for a in acts if not a["documented"]]
    lines = ["【这台机器能干什么】（现算自代码，不是你猜的）"]

    # 动作只列名字，不复述说明：说明就在上面的动作表里，写两遍纯烧 token。
    names = [a["name"] for a in acts]
    head = ("动作（共 %d 个，说明见上面的动作表）：" % len(names)) + "、".join(names)
    if len(head) > 600:  # 动作多到爆行时也要收住，别把整段预算吃光
        head = head[:600] + "……"
    lines.append(head)
    if undoc:
        lines.append("没写说明的动作（能用但没文档，别硬猜用途）：" + "、".join(undoc[:8]))

    sk = _skills(skill_dir)
    if sk:
        pick = sk[:DIGEST_SKILL_LIMIT]
        lines.append("技能（提示词里写 /名字 就能用它）：" + "；".join(
            f"{s['name']}" + (f"（{s['desc'][:24]}）" if s["desc"] else "") for s in pick)
            + (f"……共 {len(sk)} 个" if len(sk) > len(pick) else ""))

    conn = _connectors()
    if conn:
        lines.append("连接器：" + "、".join(c["kind"] for c in conn))
    return "\n".join(lines)


def markdown(app=None, skill_dir: str = "") -> str:
    """给人（和会读文件的 Agent）看的完整清单。"""
    cat = catalog(app, skill_dir)
    out = ["# autoloop 能力清单", "",
           "> 本文由代码现算，不是手写的；改了动作/接口这里跟着变。", ""]
    out.append(f"## 动作（{len(cat['actions'])}）")
    out.append("")
    for a in cat["actions"]:
        flag = "（不可逆，执行前问人）" if a["irreversible"] else ""
        out.append(f"- `{a['name']}` {flag}{a['doc'] or '**没有写说明**'}")
    out.append("")
    out.append(f"## 接口（{len(cat['endpoints'])}）")
    out.append("")
    for e in cat["endpoints"]:
        methods = "/".join(e["methods"])
        out.append(f"- `{methods} {e['path']}` {e['doc']}".rstrip())
    out.append("")
    out.append(f"## 技能（{len(cat['skills'])}）")
    out.append("")
    for s in cat["skills"]:
        out.append(f"- `/{s['name']}` {s['desc']}".rstrip())
    out.append("")
    out.append(f"## 连接器（{len(cat['connectors'])}）")
    out.append("")
    for c in cat["connectors"]:
        out.append(f"- `{c['kind']}`")
    out.append("")
    return "\n".join(out)
