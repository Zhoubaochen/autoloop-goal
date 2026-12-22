#!/usr/bin/env python3
"""打发布包：只收白名单文件，自动排除缓存/日志/测试产物，并检查体积。

`tests/` 不进包：发布包是给人装起来用的，151 个测试文件占了整个包一半的条目，
谁也不会解个包去跑 pytest。要跑测试请用源码仓。
"""
from __future__ import annotations

import fnmatch
import os
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOP_LEVEL = {
    "autoloop", "bin", "skills", "scripts", "examples", "docs",
    "AGENTS.md", "README.md", "CHANGELOG.md", "VERSION", "requirements.txt",
    "autoloop.sh", "autoloop.bat", "autoloop.ps1",
    ".gitignore", ".gitattributes",
}
SKIP_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".venv", "venv", "htmlcov",
    ".idea", ".vscode", "node_modules", "demo",
}
SKIP_FILE_PATTERNS = (
    "*.pyc", "*.pyo", "*.log", "*.zip", "*.tar.gz", ".coverage",
    ".DS_Store", "chaos-report*", "*.db", "*.sqlite", "*.sqlite3",
    "config.json", "hub.pid",
)
MAX_BYTES = 2_000_000
# 去掉 tests 之后是 169 个文件、1.78 MB，其中 666 KB 是 docs 里的界面截图（README 引用的那几张），
# CHANGELOG 占 153 KB。220 条 / 2 MB 是「确认没混进产物」的哨兵，不是体积目标。
MAX_FILES = 220
SKIP_REL = set()


def should_skip(rel: Path) -> bool:
    if rel.as_posix() in SKIP_REL:
        return True
    if any(part in SKIP_DIRS for part in rel.parts):
        return True
    return any(fnmatch.fnmatch(rel.name, pat) for pat in SKIP_FILE_PATTERNS)


def iter_files():
    for top in sorted(TOP_LEVEL):
        path = ROOT / top
        if not path.exists():
            continue
        if path.is_file():
            if not should_skip(Path(top)):
                yield path, Path(top)
            continue
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                full = Path(dirpath) / name
                rel = full.relative_to(ROOT)
                if not should_skip(rel):
                    yield full, rel


def main() -> int:
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    out = ROOT.parent / ("agent-autoloop-py-v%s.zip" % version)
    files = list(iter_files())
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for full, rel in files:
            zf.write(full, rel.as_posix())
    size = out.stat().st_size
    print("package: %s" % out)
    print("files: %d / size: %.1f KB" % (len(files), size / 1024.0))
    if len(files) > MAX_FILES:
        print("FAIL: 文件数超过 %d，先确认有没有把测试产物带进来" % MAX_FILES)
        return 1
    if size > MAX_BYTES:
        print("FAIL: 包超过 %.1f MB，先删构建产物、过期文档或测试截图" % (MAX_BYTES / 1_000_000.0))
        return 1
    biggest = sorted(((full.stat().st_size, rel) for full, rel in files), reverse=True)[:5]
    for n, rel in biggest:
        print("  %7.1f KB  %s" % (n / 1024.0, rel))
    return 0


if __name__ == "__main__":
    sys.exit(main())
