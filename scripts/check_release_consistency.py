#!/usr/bin/env python3
"""发布一致性检查：版本、发布包、测试日志必须是同一套事实。

用法（项目根目录）：
    python scripts/check_release_consistency.py --root .
    python scripts/check_release_consistency.py --root .. --json

退出码：0 = 通过；1 = 有阻塞项。只读，不修改文件。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

VERSION_RE = re.compile(r"0\.\d+\.\d+")


def version_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def read_current(root: Path) -> tuple[str | None, str]:
    path = root / "CURRENT-VERSION.txt"
    if not path.exists():
        return None, "缺少 CURRENT-VERSION.txt"
    m = re.search(r"当前维护版本[：:]\s*(0\.\d+\.\d+)", _read_text(path))
    if not m:
        return None, "CURRENT-VERSION.txt 没有“当前维护版本：x.y.z”"
    return m.group(1), ""


def read_source_version(source: Path) -> tuple[str | None, str]:
    version_file = source / "VERSION"
    if version_file.exists():
        text = _read_text(version_file).strip()
        m = VERSION_RE.search(text)
        if m:
            return m.group(0), ""
    init = source / "autoloop" / "__init__.py"
    if init.exists():
        m = re.search(r'__version__\s*=\s*"(0\.\d+\.\d+)"', _read_text(init))
        if m:
            return m.group(1), ""
    return None, f"源码缺少 VERSION 或 __init__.py 版本：{source}"


def latest_source(root: Path) -> tuple[str | None, Path | None, str]:
    candidates = []
    for d in root.iterdir():
        if not d.is_dir():
            continue
        m = re.match(r"agent-autoloop-py-v(0\.\d+\.\d+)$", d.name)
        if m:
            candidates.append((version_key(m.group(1)), m.group(1), d))
    if not candidates:
        return None, None, "没有 agent-autoloop-py-v* 源码目录"
    _, v, d = max(candidates, key=lambda x: x[0])
    return v, d, ""


def read_changelog_top(source: Path) -> tuple[str | None, str]:
    path = source / "CHANGELOG.md"
    if not path.exists():
        return None, f"缺少 CHANGELOG.md：{path}"
    for line in _read_text(path).splitlines():
        m = re.match(r"##\s*(0\.\d+\.\d+)", line)
        if m:
            return m.group(1), ""
    return None, f"{path} 没有版本标题"


def read_readme_version(source: Path) -> tuple[str | None, str]:
    path = source / "README.md"
    if not path.exists():
        return None, f"缺少 README.md：{path}"
    m = re.search(r"当前版本\s*\*\*(0\.\d+\.\d+)\*\*", _read_text(path))
    if not m:
        return None, "README.md 没有“当前版本 **x.y.z**”"
    return m.group(1), ""


def read_test_summary(source: Path) -> tuple[dict | None, str]:
    log = source / "full-test.log"
    if not log.exists():
        return None, "缺少 full-test.log"
    text = _read_text(log)
    ran = re.search(r"Ran\s+(\d+)\s+tests", text)
    if not ran:
        return None, "full-test.log 没有“Ran N tests”"
    failed = re.search(
        r"FAILED\s*\(\s*failures=(\d+),\s*errors=(\d+),\s*skipped=(\d+)\s*\)",
        text,
    )
    skipped = re.search(r"skipped=(\d+)", text)
    if failed:
        return {
            "ran": int(ran.group(1)),
            "failures": int(failed.group(1)),
            "errors": int(failed.group(2)),
            "skipped": int(failed.group(3)),
            "ok": False,
        }, ""
    if re.search(r"^\s*OK\s*$", text, re.MULTILINE):
        return {
            "ran": int(ran.group(1)),
            "failures": 0,
            "errors": 0,
            "skipped": int(skipped.group(1)) if skipped else 0,
            "ok": True,
        }, ""
    return None, "full-test.log 既没有 OK 也没有 FAILED 汇总"


def check(root: Path) -> dict:
    reasons: list[str] = []
    if not (root / "CURRENT-VERSION.txt").exists() and (root.parent / "CURRENT-VERSION.txt").exists():
        root = root.parent
        reasons.append(f"已从源码目录上溯到项目根：{root}")

    current, err = read_current(root)
    if err:
        reasons.append(err)
    source_version, source_dir, err = latest_source(root)
    if err:
        reasons.append(err)

    zip_name = f"agent-autoloop-py-v{source_version}.zip" if source_version else ""
    zip_path = root / zip_name if zip_name else None
    if zip_path is not None and not zip_path.exists():
        reasons.append(f"缺少发布包 {zip_name}")
    if zip_path is not None and zip_path.exists():
        if zip_path.stat().st_size <= 0:
            reasons.append(f"发布包为空：{zip_name}")

    internal = {}
    if source_dir is not None:
        v, err = read_source_version(source_dir)
        internal["source"] = v
        if err:
            reasons.append(err)
        changelog, err = read_changelog_top(source_dir)
        internal["changelog"] = changelog
        if err:
            reasons.append(err)
        readme, err = read_readme_version(source_dir)
        internal["readme"] = readme
        if err:
            reasons.append(err)
        test, err = read_test_summary(source_dir)
        internal["test"] = test
        if err:
            reasons.append(err)
        elif test and not test["ok"]:
            reasons.append(
                f"full-test.log 非全绿：ran={test['ran']} failures={test['failures']} "
                f"errors={test['errors']} skipped={test['skipped']}"
            )

    expected = {k: v for k, v in {
        "current": current,
        "source_dir": source_version,
        "VERSION": internal.get("source"),
        "CHANGELOG": internal.get("changelog"),
        "README": internal.get("readme"),
    }.items() if v}
    if len(set(expected.values())) > 1:
        reasons.append("版本事实不一致：" + " / ".join(f"{k}={v}" for k, v in expected.items()))

    return {
        "ok": not reasons,
        "root": str(root),
        "current_version": current,
        "source_version": source_version,
        "source_dir": str(source_dir) if source_dir else None,
        "zip": str(zip_path) if zip_path else None,
        "zip_exists": bool(zip_path and zip_path.exists()),
        "test_summary": internal.get("test"),
        "versions": expected,
        "reasons": reasons,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".", help="项目根目录或源码目录")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    result = check(Path(args.root).resolve())
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"root: {result['root']}")
        print("versions: " + " / ".join(f"{k}={v}" for k, v in result["versions"].items()))
        print(f"zip: {result['zip']} exists={result['zip_exists']}")
        print(f"tests: {result['test_summary']}")
        if result["ok"]:
            print("PASS: 发布事实一致")
        else:
            print("FAIL:")
            for r in result["reasons"]:
                print(f"  - {r}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
