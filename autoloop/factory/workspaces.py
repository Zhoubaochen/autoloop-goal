"""认出仓库里有哪些「工程」，并且给每个工程配好怎么跑、怎么验。

一个 git 根下面可能并排好几个独立工程（`code/svc-user`、`code/common`…），
也可能是一棵 aggregator 带一堆 module；工单要落到具体工程上，所以先得把这些
工程、它们之间的依赖、构建顺序都摸清楚。

只读文件、不执行任何命令——识别过程本身不能有副作用。
"""

from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

SKIP_DIRS = {".git", ".idea", ".vscode", "node_modules", "target", "build",
             "dist", "out", "__pycache__", ".gradle", ".mvn", "venv", ".venv"}

MAX_DEPTH = 5
MAX_POMS = 200


def _text(node, tag: str) -> str:
    """按本地名找子节点文本，忽略 maven 的 xmlns。"""
    for child in node:
        if child.tag.split("}")[-1] == tag:
            return (child.text or "").strip()
    return ""


def _child(node, tag: str):
    for child in node:
        if child.tag.split("}")[-1] == tag:
            return child
    return None


def _pom_info(path: Path) -> dict | None:
    """解析一个 pom，拿 artifact/依赖/模块/插件这些够用的信息。"""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None
    packaging = _text(root, "packaging") or "jar"
    parent = _child(root, "parent")
    group = _text(root, "groupId") or (_text(parent, "groupId") if parent is not None else "")
    artifact = _text(root, "artifactId")
    modules = []
    node = _child(root, "modules")
    for m in (list(node) if node is not None else []):
        if m.tag.split("}")[-1] == "module" and (m.text or "").strip():
            modules.append(m.text.strip())
    deps = []
    deps_node = _child(root, "dependencies")
    if deps_node is not None:
        for dep in deps_node:
            if dep.tag.split("}")[-1] != "dependency":
                continue
            g, a = _text(dep, "groupId"), _text(dep, "artifactId")
            if g and a:
                deps.append(f"{g}:{a}")
    raw = path.read_text(encoding="utf-8", errors="replace")
    return {
        "packaging": packaging,
        "group": group,
        "artifact": artifact,
        "modules": modules,
        "deps": deps,
        "springBoot": "spring-boot-maven-plugin" in raw or "<artifactId>spring-boot" in raw,
        "raw": raw,
    }


def _main_class(workdir: Path) -> str:
    """在 src/main/java 里找带 main 的类，拼出全限定名。"""
    root = workdir / "src" / "main" / "java"
    if not root.is_dir():
        return ""
    for path in root.rglob("*.java"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "static void main(" not in text:
            continue
        pkg = ""
        for line in text.splitlines():
            m = re.match(r"\s*package\s+([\w.]+)\s*;", line)
            if m:
                pkg = m.group(1)
                break
        stem = path.stem
        return f"{pkg}.{stem}" if pkg else stem
    return ""


def _server_port(workdir: Path) -> int:
    """application.properties / yml 里写死的端口；没有就 0（让用户填）。"""
    for name in ("application.properties", "application.yml", "application.yaml"):
        for base in ("src/main/resources", "src/test/resources"):
            path = workdir / base / name
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m = re.search(r"(?:server\.port|port)\s*[:=]\s*(\d+)", text)
            if m:
                return int(m.group(1))
    return 0


def _mvn(path: Path) -> str:
    """统一用 -f 指到具体 pom，从仓库根执行，不 cd。"""
    return f"mvn -f {path.as_posix()}"


def _maven_workspace(repo: Path, pom: Path, info: dict) -> dict:
    rel = pom.parent.relative_to(repo).as_posix()
    workdir = pom.parent
    kind = "lib"
    run_cmd = ""
    port = 0
    main_class = _main_class(workdir)
    if info["springBoot"]:
        kind = "service"
        run_cmd = f"{_mvn(pom.relative_to(repo))} spring-boot:run"
        port = _server_port(workdir) or 8080
    elif main_class:
        kind = "service"
        run_cmd = (f"{_mvn(pom.relative_to(repo))} compile exec:java "
                   f"-Dexec.mainClass={main_class}")
        port = _server_port(workdir) or 8080
    elif info["packaging"] == "war":
        kind = "web"
    checks = [{"id": "C1", "type": "command",
               "cmd": f"{_mvn(pom.relative_to(repo))} -q test", "target": "退出码 0"}]
    if kind in {"service", "web"}:
        checks.append({"id": "C2", "type": "command",
                       "cmd": f"{_mvn(pom.relative_to(repo))} -q -DskipTests package",
                       "target": "退出码 0"})
    return {
        "path": rel,
        "name": info["artifact"] or workdir.name,
        "kind": kind,
        "stack": "maven",
        "group": info["group"],
        "artifact": info["artifact"],
        "runCmd": run_cmd,
        "port": port,
        "checks": checks,
        "dependsOn": [],
        "source": "rule",
    }


def _node_workspace(repo: Path, pkg: Path) -> dict:
    rel = pkg.parent.relative_to(repo).as_posix()
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        data = {}
    scripts = data.get("scripts") or {}
    script = next((s for s in ("dev", "start", "serve") if s in scripts), "")
    return {
        "path": rel or ".",
        "name": str(data.get("name") or pkg.parent.name),
        "kind": "service" if script else "lib",
        "stack": "node",
        "runCmd": f"npm --prefix {rel} run {script}" if script else "",
        "port": 0,
        "checks": ([{"id": "C1", "type": "command",
                     "cmd": f"npm --prefix {rel} run build", "target": "退出码 0"}]
                   if "build" in scripts else []),
        "dependsOn": [],
        "source": "rule",
    }


def _py_meta(manifest: Path) -> dict:
    """读 pyproject.toml / setup.py 里的名字，读不出来就用目录名。"""
    name = ""
    text = ""
    try:
        text = manifest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    if manifest.name == "pyproject.toml" and text:
        data = None
        try:
            import tomllib  # py3.11+
            data = tomllib.loads(text)
        except Exception:
            data = None
        if isinstance(data, dict):
            name = str(((data.get("project") or {}).get("name")) or "").strip()
            if not name:
                name = str(((data.get("tool") or {}).get("poetry") or {}).get("name") or "").strip()
        if not name:
            m = re.search(r'^name\s*=\s*"([^"]+)"', text, re.M)
            name = m.group(1) if m else ""
    elif manifest.name == "setup.py" and text:
        m = re.search(r"""name\s*=\s*['"]([^'"]+)['"]""", text)
        name = m.group(1) if m else ""
    return {"name": name or manifest.parent.name}


def _py_workspace(repo: Path, manifest: Path) -> dict:
    """Python 工程：有 __main__.py 才算能起服务，其余按库处理。"""
    rel = manifest.parent.relative_to(repo).as_posix()
    workdir = manifest.parent
    meta = _py_meta(manifest)
    run_cmd = ""
    kind = "lib"
    main_pkg = ""
    if manifest.name == "pyproject.toml" or manifest.name == "setup.py":
        for entry in sorted(workdir.glob("*/__main__.py")) + sorted(workdir.glob("__main__.py")):
            main_pkg = entry.parent.name if entry.parent != workdir else workdir.name
            break
    if main_pkg:
        kind = "service"
        run_cmd = f"python -m {main_pkg}"
    checks = []
    if (workdir / "tests").is_dir() or (workdir / "test").is_dir():
        checks.append({"id": "C1", "type": "command",
                       "cmd": "python -m pytest -q", "target": "退出码 0"})
    return {
        "path": rel or ".",
        "name": meta["name"],
        "kind": kind,
        "stack": "python",
        "runCmd": run_cmd,
        "port": 0,
        "checks": checks,
        "dependsOn": [],
        "source": "rule",
    }


def _bare_python(root: Path) -> dict | None:
    """没有清单文件的裸 Python 仓：requirements.txt 或根下带 __init__.py 的包目录。

    这种仓没有「可起的服务」概念，只给一条 pytest 门禁，启动命令留空让人填。
    """
    has_req = (root / "requirements.txt").is_file()
    pkg = None
    try:
        for child in sorted(root.iterdir()):
            if child.is_dir() and (child / "__init__.py").is_file():
                pkg = child.name
                break
    except OSError:
        pass
    if not (has_req or pkg):
        return None
    checks = []
    if (root / "tests").is_dir() or (root / "test").is_dir():
        checks.append({"id": "C1", "type": "command",
                       "cmd": "python -m pytest -q", "target": "退出码 0"})
    return {
        "path": ".",
        "name": root.name,
        "kind": "lib",
        "stack": "python",
        "runCmd": "",
        "port": 0,
        "checks": checks,
        "dependsOn": [],
        "source": "rule",
    }


def _walk(repo: Path) -> list[Path]:
    """找出所有工程清单文件，深度和数量都设上限，别把大仓扫穿。"""
    found: list[Path] = []
    base_depth = len(repo.parts)
    for root, dirs, files in os.walk(repo):
        root_path = Path(root)
        depth = len(root_path.parts) - base_depth
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        if depth >= MAX_DEPTH:
            dirs[:] = []
        for name in ("pom.xml", "package.json", "pyproject.toml", "setup.py"):
            if name not in files:
                continue
            # 一个目录里有 pyproject.toml 就不再拿 setup.py 重复算一个工程
            if name == "setup.py" and "pyproject.toml" in files:
                continue
            found.append(root_path / name)
            if len(found) >= MAX_POMS:
                return found
    return found


def _prune_aggregators(items: list[dict]) -> list[dict]:
    """aggregator 的模块不再单独列成工程，否则一个仓能刷出几十个「工程」。"""
    dirs = {it["path"] for it in items}
    drop = set()
    for it in items:
        if it.get("packaging") != "pom" or not it.get("modules"):
            continue
        base = Path(it["path"]).as_posix()
        base = "" if base in {".", ""} else base
        for module in it["modules"]:
            target = (Path(base) / module).as_posix() if base else module
            if target in dirs:
                drop.add(target)
    return [it for it in items if it["path"] not in drop]


def _link_deps(items: list[dict]) -> None:
    """同仓内 group:artifact 对得上的，记一条依赖边，用来排构建顺序。"""
    key = {}
    for it in items:
        if it.get("group") and it.get("artifact"):
            key[f"{it['group']}:{it['artifact']}"] = it["path"]
    for it in items:
        for dep in it.get("_deps") or []:
            target = key.get(dep)
            if target and target != it["path"]:
                it["dependsOn"].append(target)


def build_order(items: list[dict]) -> list[str]:
    """拓扑序：被依赖的先装。有环就按原顺序排，不报错。"""
    paths = [it["path"] for it in items]
    edges = {it["path"]: [d for d in it.get("dependsOn") or [] if d in paths] for it in items}
    out: list[str] = []
    seen: set[str] = set()
    temp: set[str] = set()

    def visit(node: str) -> None:
        if node in seen:
            return
        if node in temp:
            return
        temp.add(node)
        for dep in edges.get(node, []):
            visit(dep)
        temp.discard(node)
        seen.add(node)
        out.append(node)

    for path in paths:
        visit(path)
    return out


def detect(repo: str, limit: int = MAX_POMS) -> dict:
    """扫一个仓库，返回工程清单 + 构建顺序 + 说明。"""
    root = Path(repo).expanduser()
    if not root.is_dir():
        return {"workspaces": [], "order": [], "notes": ["仓库路径不存在或不是目录"]}
    notes: list[str] = []
    items: list[dict] = []
    for path in _walk(root)[:limit]:
        if path.name == "pom.xml":
            info = _pom_info(path)
            if not info:
                notes.append(f"{path.relative_to(root).as_posix()} 解析失败，跳过")
                continue
            item = _maven_workspace(root, path, info)
            item["packaging"] = info["packaging"]
            item["modules"] = info["modules"]
            item["_deps"] = info["deps"]
            items.append(item)
        else:
            pkg = path.parent
            if any(part in SKIP_DIRS for part in pkg.relative_to(root).parts):
                continue
            if path.name in {"pyproject.toml", "setup.py"}:
                item = _py_workspace(root, path)
            else:
                item = _node_workspace(root, path)
            if item["path"] == ".":
                item["path"] = "."
            items.append(item)

    items = _prune_aggregators(items)
    _link_deps(items)
    for it in items:
        it.pop("_deps", None)
        it.pop("modules", None)
    order = build_order(items)
    if not items:
        bare = _bare_python(root)
        if bare:
            items = [bare]
            order = [bare["path"]]
            notes.append("没有工程清单，按根目录的 Python 仓处理（requirements.txt / 包目录）")
        else:
            notes.append(f"扫了 {MAX_DEPTH} 层目录，没有 pom.xml、package.json、pyproject.toml、setup.py"
                         f"（跳过 .git、node_modules 这类目录）")
    return {"workspaces": items, "order": order, "notes": notes}


def checks_for(items: list[dict]) -> list[dict]:
    """把各工程的检查合并成一组门禁检查，id 不重复。

    先按构建顺序把「被依赖的库」装一遍：独立工程之间靠 ~/.m2 的 SNAPSHOT 互相
    找对象，不先装，服务工程的门禁必然报「Could not find artifact」。
    """
    out: list[dict] = []
    depended = {dep for it in items for dep in it.get("dependsOn") or []}
    for path in build_order(items):
        it = next((x for x in items if x["path"] == path), None)
        if not it or it.get("stack") != "maven" or path not in depended:
            continue
        out.append({"id": f"{path}::install".replace("/", "-"), "type": "command",
                    "cmd": f"mvn -f {path}/pom.xml -q -DskipTests install",
                    "target": "退出码 0"})
    for it in items:
        for check in it.get("checks") or []:
            cid = f"{it['path']}::{check.get('id') or 'C1'}".replace("/", "-")
            if it["path"] in {".", ""}:
                cid = check.get("id") or "C1"
            out.append({"id": cid, "type": check.get("type") or "command",
                        "cmd": check.get("cmd") or "", "target": check.get("target") or "退出码 0"})
    return out


def find(items: list[dict], scope: str) -> dict | None:
    """按路径找工程；scope 为空/`.` 表示整个仓库，返回 None。"""
    want = str(scope or "").strip().strip("/")
    if want in {"", "."}:
        return None
    for it in items:
        if str(it.get("path") or "").strip("/") == want:
            return it
    return None


def scope_chain(items: list[dict], scope: str) -> list[str]:
    """一个工程要跑起来，需要先构建谁：它自己和它的传递依赖，按构建顺序排。"""
    me = find(items, scope)
    if not me:
        return []
    want: set[str] = {me["path"]}
    stack = [me["path"]]
    by_path = {it["path"]: it for it in items}
    while stack:
        cur = stack.pop()
        for dep in (by_path.get(cur) or {}).get("dependsOn") or []:
            if dep not in want and dep in by_path:
                want.add(dep)
                stack.append(dep)
    return [p for p in build_order(items) if p in want]


def checks_for_scope(items: list[dict], scope: str) -> list[dict]:
    """只给这一条工单要动的工程算门禁：

    依赖链上的库先 install（否则服务工程找不到 SNAPSHOT），再跑选中工程自己的
    检查；同仓别的服务一概不碰——知道只改一个工程还全量编译，纯浪费。
    """
    chain = scope_chain(items, scope)
    if not chain:
        return []
    picked = [it for it in items if it["path"] in chain]
    out: list[dict] = []
    me = find(items, scope) or {}
    for path in chain:
        it = next((x for x in picked if x["path"] == path), None)
        if not it:
            continue
        if it is not me and it.get("stack") == "maven" and it.get("kind") != "service":
            out.append({"id": f"{path}::install".replace("/", "-"), "type": "command",
                        "cmd": f"mvn -f {path}/pom.xml -q -DskipTests install",
                        "target": "退出码 0"})
        for check in it.get("checks") or []:
            cid = f"{path}::{check.get('id') or 'C1'}".replace("/", "-")
            out.append({"id": cid, "type": check.get("type") or "command",
                        "cmd": check.get("cmd") or "", "target": check.get("target") or "退出码 0"})
    return out


def run_for(items: list[dict], scope: str) -> dict:
    """这条工单该起哪个服务：给了工程就用它，没给就用第一个能起的。"""
    me = find(items, scope)
    if me:
        return me if me.get("runCmd") else {}
    for it in items:
        if it.get("runCmd"):
            return it
    return {}


NEGATIONS = ("别动", "不要动", "不用动", "别改", "不要改", "不改", "别碰", "不要碰",
             "不需要", "先不动", "不涉及", "无关")


def _negated(text: str, index: int) -> bool:
    """这个 token 是不是在否定句里（「别动 svc-order」）。只看前面 8 个字。"""
    head = text[max(0, index - 8):index]
    return any(word in head for word in NEGATIONS)


def _count_token(text: str, token: str) -> int:
    """按词边界数 token，并跳过被否定的出现：`svc-user` 不该被 `svc-usersx` 命中。"""
    import re as _re

    if not token:
        return 0
    pattern = r"(?<![0-9a-z_-])" + _re.escape(token) + r"(?![0-9a-z_-])"
    return sum(1 for m in _re.finditer(pattern, text) if not _negated(text, m.start()))


def infer_scope(items: list[dict], text: str) -> str:
    """从工单标题/说明里认出要改哪个工程；认不准就不猜（返回空 = 整个仓库）。

    分值：写全路径最强，其次是工程名 / artifact / 目录名。两个工程打平说明这句
    话同时命中了两个，宁可不猜——猜错会把门禁缩到错的工程上，比全量跑更糟。
    """
    raw = str(text or "")
    if not raw.strip() or not items:
        return ""
    low = raw.lower()
    scored: list[tuple[int, str]] = []
    for it in items:
        path = str(it.get("path") or "").strip("/")
        score = 0
        if len(path) >= 3 and _count_token(low, path.lower()):
            score = 100 + len(path)
        for raw_token in (it.get("name"), it.get("artifact"),
                          path.rsplit("/", 1)[-1] if path else ""):
            token = str(raw_token or "").strip().lower()
            if len(token) < 3:
                continue
            hit = _count_token(low, token)
            if hit:
                score = max(score, 60 + len(token) * 2 + (hit - 1))
        if score:
            scored.append((score, path))
    if not scored:
        return ""
    scored.sort(reverse=True)
    # 同时点到两个工程（"svc-user 和 svc-order 都要动" / "别动 svc-order"）一律不猜：
    # 分不清就该按整仓跑，猜错会把门禁缩到错的工程上，比全量跑更糟。
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 10:
        return ""
    return scored[0][1]
