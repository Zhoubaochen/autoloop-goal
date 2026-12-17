#!/usr/bin/env python3
"""一条命令把该跑的都跑一遍：`python scripts/check.py`。

跑之前要先把该装的东西说清楚：它只做检查，不改代码、不下载依赖。

    python scripts/check.py            # 全跑
    python scripts/check.py --fast     # 跳过慢的那批（端到端 / 工厂流程）

分三段：
  1. 单测：tests/ 全量（mock agent 由 tests/conftest.py 自动拉起，不需要手动起服务）
  2. JS 语法：模板里的内联脚本 + static/js 下的文件，用 node --check
  3. 文档一致性：版本号三处、CHANGELOG、README

任何一段红了就返回非 0，方便挂 CI 或 pre-commit。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(label: str, cmd: list[str], cwd: Path | None = None) -> bool:
    print(f"\n== {label} ==")
    print("   " + " ".join(cmd))
    proc = subprocess.run(cmd, cwd=str(cwd or ROOT))
    ok = proc.returncode == 0
    print(f"   {'OK' if ok else 'FAILED'}（退出码 {proc.returncode}）")
    return ok


def check_pytest(fast: bool) -> bool:
    cmd = [sys.executable, "-m", "pytest", "tests", "-q"]
    if fast:
        # 端到端和工厂全流程最慢，赶时间就跳过
        cmd += ["-k", "not slow and not e2e"]
    env_note = os.environ.get("AUTOLOOP_NO_MOCK_AGENT")
    if env_note:
        print("   （AUTOLOOP_NO_MOCK_AGENT 已设：不会自动拉起 mock agent，"
              "/api/mock/* 那几条会红）")
    return _run("单测", cmd)


def _inline_scripts(html: str) -> list[str]:
    out = []
    for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I):
        body = m.group(1).strip()
        if body:
            out.append(body)
    return out


def _neutralise_jinja(code: str) -> str:
    """模板里有 Jinja 占位符（`{{ x|tojson }}`），直接喂给 node 会语法错。

    换成同样长度的占位标识（`null` / 空语句），只为过语法关，不执行。
    """
    code = re.sub(r"\{\{.*?\}\}", "null", code, flags=re.S)
    code = re.sub(r"\{%.*?%\}", "", code, flags=re.S)
    code = re.sub(r"\{#.*?#\}", "", code, flags=re.S)
    return code


def check_js() -> bool:
    node = shutil.which("node")
    if not node:
        print("\n== JS 语法 ==\n   skipped（没装 node）")
        return True
    ok = True
    files = sorted((ROOT / "autoloop" / "static" / "js").glob("*.js"))
    for f in files:
        ok = _run(f"JS 语法 · {f.name}", [node, "--check", str(f)]) and ok
    templates = sorted((ROOT / "autoloop" / "templates").glob("*.html"))
    with tempfile.TemporaryDirectory() as tmp:
        for tpl in templates:
            blocks = _inline_scripts(tpl.read_text(encoding="utf-8"))
            if not blocks:
                continue
            for i, body in enumerate(blocks):
                tmpjs = Path(tmp) / f"{tpl.stem}_{i}.js"
                tmpjs.write_text(_neutralise_jinja(body), encoding="utf-8")
                ok = _run(f"JS 语法 · {tpl.name} 第 {i + 1} 段", [node, "--check", str(tmpjs)]) and ok
    return ok


def check_docs() -> bool:
    """版本号三处必须一致，且 CHANGELOG 顶上有这个版本。"""
    print("\n== 文档一致性 ==")
    ver = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    problems = []
    init = (ROOT / "autoloop" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', init)
    if not m or m.group(1) != ver:
        problems.append(f"autoloop/__init__.py 的 __version__ 是 {m.group(1) if m else '缺失'}，VERSION 是 {ver}")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    if ver not in readme[:3000]:
        problems.append(f"README 首屏没写当前版本 {ver}")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    head = changelog[:4000]
    if ver not in head:
        problems.append(f"CHANGELOG 顶部没有 {ver}")
    if problems:
        for p in problems:
            print(f"   ✗ {p}")
        return False
    print(f"   版本 {ver}：VERSION / __init__ / README / CHANGELOG 一致")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="autoloop 统一自检")
    parser.add_argument("--fast", action="store_true", help="跳过慢测试")
    parser.add_argument("--only", choices=["pytest", "js", "docs"], help="只跑一段")
    args = parser.parse_args(argv)

    os.environ.setdefault("PYTHONPATH", str(ROOT))
    results: dict[str, bool] = {}
    if args.only in (None, "pytest"):
        results["pytest"] = check_pytest(args.fast)
    if args.only in (None, "js"):
        results["js"] = check_js()
    if args.only in (None, "docs"):
        results["docs"] = check_docs()

    print("\n== 汇总 ==")
    for name, ok in results.items():
        print(f"   {name}: {'通过' if ok else '失败'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
