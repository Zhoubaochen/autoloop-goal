"""验收：单元测试覆盖率超过 80%。

只读取数，不修改被验收的交付物。取数优先级：
1. 已有 coverage.json（coverage json 的输出，读 totals.percent_covered）
2. 已有 coverage.xml（读根节点 line-rate）
3. 现场跑一次 pytest + coverage，报告写到临时目录，不落仓库
三条都拿不到就明确失败，并打印缺什么，不猜数字。

退出码 0 = 覆盖率 > 80（严格大于）；1 = 不达标或取不到数。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

THRESHOLD = 80.0
ROOT = Path.cwd()


def say(msg: str) -> None:
    print(msg)


def from_json() -> float | None:
    for name in ("coverage.json", ".coverage.json"):
        p = ROOT / name
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            pct = float(data["totals"]["percent_covered"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            say("coverage.json 读不动：%s" % exc)
            continue
        say("取自 %s：覆盖率 %.2f%%" % (name, pct))
        return pct
    return None


def from_xml() -> float | None:
    p = ROOT / "coverage.xml"
    if not p.is_file():
        return None
    try:
        root = ET.parse(p).getroot()
        rate = float(root.get("line-rate") or "")
    except (OSError, ValueError, ET.ParseError) as exc:
        say("coverage.xml 读不动：%s" % exc)
        return None
    pct = rate * 100.0
    say("取自 coverage.xml：覆盖率 %.2f%%" % pct)
    return pct


def from_run() -> float | None:
    try:
        import coverage  # noqa: F401
        import pytest  # noqa: F401
    except ImportError as exc:
        say("现场跑不起来：%s（需要 pytest 与 coverage / pytest-cov）" % exc)
        return None
    if not (ROOT / "tests").is_dir():
        say("现场跑不起来：没有 tests 目录")
        return None
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "coverage.json"
        cmd = [sys.executable, "-m", "pytest", "tests", "-q",
               "--cov=autoloop", "--cov-report=json:%s" % report]
        env = dict(os.environ, COVERAGE_FILE=str(Path(tmp) / ".coverage"))
        try:
            proc = subprocess.run(cmd, cwd=str(ROOT), env=env, timeout=240,
                                  capture_output=True, text=True, encoding="utf-8",
                                  errors="replace")
        except subprocess.TimeoutExpired:
            say("现场跑超时（240s），本次不判定")
            return None
        tail = (proc.stdout or "").strip().splitlines()[-3:]
        for line in tail:
            say("pytest: " + line)
        if not report.is_file():
            say("现场跑完没有生成 coverage.json（rc=%s）" % proc.returncode)
            return None
        try:
            pct = float(json.loads(report.read_text(encoding="utf-8"))["totals"]["percent_covered"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            say("现场报告读不动：%s" % exc)
            return None
    say("现场跑出覆盖率 %.2f%%（报告写在临时目录，未落仓库）" % pct)
    return pct


def main() -> int:
    say("工作目录：%s" % ROOT)
    say("阈值：覆盖率 > %.1f%%（严格大于）" % THRESHOLD)
    pct = from_json()
    if pct is None:
        pct = from_xml()
    if pct is None:
        pct = from_run()
    if pct is None:
        say("失败：没有任何可用的覆盖率数据。")
        say("补数方式：在本目录跑 python -m pytest tests --cov=autoloop --cov-report=json:coverage.json")
        return 1
    if pct <= THRESHOLD:
        say("不达标记：实际 %.2f%% ≤ 阈值 %.1f%%（差 %.2f 个百分点）"
            % (pct, THRESHOLD, THRESHOLD - pct))
        return 1
    say("通过：实际 %.2f%% > 阈值 %.1f%%" % (pct, THRESHOLD))
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    raise SystemExit(main())
