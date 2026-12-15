"""本地发布闸门的取数脚本：每条子命令只打印一个数字，供 autoloop 的 metric 检查读。

用法（cwd 必须是仓库根）：
    python scripts/release_gate.py version    # 版本号四处一致 -> 1/0
    python scripts/release_gate.py defects    # 未关闭 P0 条数
    python scripts/release_gate.py notes      # RELEASE.md 非空 -> 1/0
"""
from __future__ import annotations

import csv
import pathlib
import sys


def _read(p: str) -> str:
    return pathlib.Path(p).read_text(encoding="utf-8")


def version() -> None:
    v = _read("VERSION").strip()
    ok = all([
        ('__version__ = "%s"' % v) in _read("autoloop/__init__.py"),
        ("当前版本 **%s**" % v) in _read("README.md"),
        ("## %s —" % v) in _read("CHANGELOG.md"),
    ])
    print(1 if ok else 0)


def defects() -> None:
    rows = list(csv.DictReader(open("defects.csv", encoding="utf-8")))
    print(sum(1 for r in rows if r["severity"] == "P0" and r["status"] != "closed"))


def notes() -> None:
    p = pathlib.Path("RELEASE.md")
    print(1 if p.exists() and p.read_text(encoding="utf-8").strip() else 0)


if __name__ == "__main__":
    cmds = {"version": version, "defects": defects, "notes": notes}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        sys.stderr.write("用法: python scripts/release_gate.py [version|defects|notes]\n")
        raise SystemExit(2)
    cmds[sys.argv[1]]()
