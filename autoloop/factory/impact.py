"""这批改动碰的 Python 模块，还有谁在用：只做 import 级，不做符号图。

为什么不做符号图（写在代码里免得下次有人又加）：
- 这个仓是 Flask + 模板，模块之间靠 import 串起来，符号级引用绝大多数是
  同模块内部调用，画出来是一片噪音；
- 真正想知道的是「我改了这文件，谁会被带着一起验」，import 边就能回答；
- `code-impact-analysis` 那套是给 C/C++/Java/SQL 的，在纯 Python 仓上会
  把 `from pathlib import ...` 当成读表，强行改造会把别的仓搞坏。

所以这里只做三件事，都在本仓内、都只读源码、都不落盘：
1. 改了哪些模块（路径 → 模块名）
2. 谁 import 了它们（文件 + 行号）
3. 有没有模板引用（render_template / include）

刻意不做：跨仓 import、三方库解析、类型推断、调用点（那不是 import 边）。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

# 扫的时候跳掉这些目录：都是生成物或别人的代码，扫进来只会让结论变噪
SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "env", "node_modules",
    "build", "dist", ".mypy_cache", ".pytest_cache", "site-packages", ".idea",
    ".tox", ".eggs", "impact-out",
}
MAX_FILES = 6000
MAX_HITS = 60

_FROM_RE = re.compile(r"^\s*from\s+(\.*)([\w.]*)\s+import\s*(.*)$")
_PLAIN_RE = re.compile(r"^\s*import\s+(.+)$")
_TEMPLATE_RE = re.compile(r"""render_template\(\s*['"]([\w./-]+\.html)['"]""")
_INCLUDE_RE = re.compile(r"""\{%-?\s*include\s+['"]([\w./-]+\.html)['"]""")


def module_of(rel_path: str) -> str:
    """仓库内路径 → 模块名。包里的 __init__.py 归一成包名。"""
    p = str(rel_path).replace("\\", "/").lstrip("/")
    if p.endswith(".py"):
        p = p[:-3]
    parts = [seg for seg in p.split("/") if seg and seg != "."]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _package_of(rel_path: str) -> str:
    return "/".join(rel_path.replace("\\", "/").split("/")[:-1]).replace("/", ".")


def _iter_py(repo: str):
    root = Path(repo)
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".egg")]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            full = Path(dirpath) / name
            try:
                rel = full.relative_to(root).as_posix()
            except ValueError:
                continue
            yield rel, full
            count += 1
            if count >= MAX_FILES:
                return


def _resolve(target: str, level: int, cur_pkg: str, known: set[str]) -> str:
    """把一条 import 解析成仓内的模块名；解析不出来就返回空串。

    level 是相对 import 的点数：`from . import x` 是 1，`from ..a import b` 是 2。
    cur_pkg 传「这个文件所在的包」（`pkg/mod.py` 与 `pkg/__init__.py` 都是 `pkg`），
    这样包内相对 import 一律 base = 包名，不用再分文件还是 __init__。
    """
    if level:
        base = [p for p in cur_pkg.split(".") if p]
        up = level - 1
        if up:
            base = base[: len(base) - up] if up <= len(base) else []
        parts = list(base) + ([target] if target else [])
        cand = ".".join(p for p in parts if p)
    else:
        cand = target
    while cand:
        if cand in known:
            return cand
        if "." not in cand:
            return ""
        # 相对/绝对 import 常指向模块里的成员，逐级退到包再试
        cand = cand.rsplit(".", 1)[0]
    return ""


def imports_of(text: str, cur_pkg: str, known: set[str]) -> list[tuple[str, int]]:
    """这段源码 import 了仓内哪些模块，各在第几行。

    按行正则读，不用 ast：这个仓里 service.py、webapp.py 这种几千行的文件
    ast.parse 一次要 0.8 秒，整仓扫一遍 15 秒，门禁里等不起；import 是行级
    语法，正则够用。代价是 importlib 动态导入看不见——本来也不打算看。
    """
    out: list[tuple[str, int]] = []
    for i, line in enumerate(text.splitlines(), 1):
        if "import" not in line:
            continue
        if line.lstrip().startswith("#"):
            continue
        m = _FROM_RE.match(line)
        if m:
            dots, module, names = m.group(1), m.group(2), m.group(3)
            level = len(dots)
            mod = _resolve(module, level, cur_pkg, known)
            if mod:
                out.append((mod, i))
            # `from pkg import sub` / `from . import sub` 里的 sub 也可能是模块
            for name in re.split(r"[,\s()\\]+", names):
                if not name:
                    continue
                child_target = (module + "." + name) if module else name
                child = _resolve(child_target, level, cur_pkg, known)
                if child and child != mod:
                    out.append((child, i))
            continue
        m = _PLAIN_RE.match(line)
        if m:
            for name in re.split(r"[,\s]+", m.group(1)):
                name = name.strip().strip(",")
                if not name or name == "as":
                    continue
                mod = _resolve(name, 0, cur_pkg, known)
                if mod:
                    out.append((mod, i))
    return out


# 反向边索引：一次扫全仓，按 目标模块 → 引用者 建表。同一分钟里会话和工单页
# 往往问同一批文件，扫全仓不必重做。不落盘，只留进程内。
# 为什么不按 mtime 判断失效：这台机器上 stat 351 个文件要 1–2 秒（杀软扫描），
# 光算指纹就比结论还贵。改成纯 TTL，改完代码想立刻看到新边就调 clear_cache()
# （真机验收、发版脚本里都会调）。
_EDGE_CACHE: dict[str, tuple[float, dict]] = {}
_EDGE_TTL = float(os.environ.get("AUTOLOOP_IMPACT_TTL") or 90.0)
_EDGE_MAX = 4


def reverse_edges(repo: str) -> dict:
    """扫一遍全仓，返回 import 反向边与模板引用索引。"""
    import time as _time

    key = os.path.normcase(os.path.abspath(str(repo)))
    now = _time.time()
    hit = _EDGE_CACHE.get(key)
    if hit and now - hit[0] < _EDGE_TTL:
        return hit[1]

    py_files: dict[str, Path] = {}
    for r, full in _iter_py(repo):
        py_files[r] = full
    importable = {r: f for r, f in py_files.items() if not r.startswith("tests/")}
    known = {module_of(r) for r in importable} - {""}

    edges: dict[str, list[dict]] = {}
    tpl: list[dict] = []
    for r, full in importable.items():
        try:
            text = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for mod, line in imports_of(text, _package_of(r), known):
            edges.setdefault(mod, []).append({"file": r, "line": line})
        if "render_template" in text:
            for i, line in enumerate(text.splitlines(), 1):
                for name in _TEMPLATE_RE.findall(line):
                    tpl.append({"file": r, "line": i, "stem": Path(name).stem,
                                "what": "render_template " + name})

    tdir = Path(repo) / "templates"
    if tdir.is_dir():
        for path in tdir.rglob("*.html"):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "include" not in text:
                continue
            rel = path.relative_to(Path(repo)).as_posix()
            for i, line in enumerate(text.splitlines(), 1):
                for name in _INCLUDE_RE.findall(line):
                    tpl.append({"file": rel, "line": i, "stem": Path(name).stem,
                                "what": "include " + name})

    data = {
        "edges": edges,
        "known": known,
        "pkg_of": {r: module_of(r) for r in importable},
        "templates": tpl,
    }
    if len(_EDGE_CACHE) >= _EDGE_MAX:
        _EDGE_CACHE.clear()
    _EDGE_CACHE[key] = (now, data)
    return data


def clear_cache() -> None:
    _EDGE_CACHE.clear()


def scan(repo: str, paths) -> dict:
    """改了这些文件，仓内还有谁会被带着一起看。"""
    rel = [str(p).replace("\\", "/").lstrip("/") for p in (paths or []) if str(p).strip()]
    if not rel or not Path(repo).is_dir():
        return {"ok": False, "error": "没有路径或仓库不存在", "modules": [], "hits": [],
                "templates": [], "summary": "没有可分析的路径。"}

    data = reverse_edges(repo)
    edges = data["edges"]
    pkg_of = data["pkg_of"]

    changed = {r: pkg_of[r] for r in rel if r in pkg_of}
    changed_mods = {m for m in changed.values() if m}

    hits: list[dict] = []
    if changed_mods:
        seen: set[tuple] = set()
        for mod in sorted(changed_mods):
            # 改的是包（__init__）时，引用包里任何子模块的文件都算受影响
            targets = [mod] + [m for m in edges if m.startswith(mod + ".")]
            for target in targets:
                for ref in edges.get(target, []):
                    if ref["file"] in changed:
                        continue  # 自己 import 自己不算调用方
                    k = (ref["file"], ref["line"])
                    if k in seen:
                        continue
                    seen.add(k)
                    hits.append({"file": ref["file"], "line": ref["line"], "module": target})
        hits.sort(key=lambda h: (h["file"], h["line"]))

    files = sorted({h["file"] for h in hits})
    stems = {Path(p).stem for p in rel}
    templates = [t for t in data["templates"] if t["stem"] in stems][:MAX_HITS]

    if not changed_mods:
        summary = "这次改的不是 Python 模块（%d 个文件），没有 import 边可查。" % len(rel)
    elif hits:
        shown = "、".join("%s:%d" % (h["file"], h["line"]) for h in hits[:5])
        more = " 等 %d 处" % len(hits) if len(hits) > 5 else ""
        summary = ("改了 %d 个模块，仓内 %d 个文件 import 了它们（%d 处）：%s%s。"
                   % (len(changed_mods), len(files), len(hits), shown, more))
    else:
        summary = ("改了 %d 个模块，仓内没有别的文件 import 它们——影响面只在这几个文件里。"
                   % len(changed_mods))
    if templates:
        summary += " 模板引用：%s。" % "、".join(
            sorted({t["file"] for t in templates})[:3])

    return {
        "ok": True,
        "modules": sorted(changed_mods),
        "hits": hits[:MAX_HITS],
        "files": files,
        "templates": templates,
        "summary": summary,
    }
