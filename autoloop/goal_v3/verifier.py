"""从已冻结的 checks 生成独立 verify.py。

生成物只依赖 Python 标准库，不导入 autoloop，也不读取 Agent 的回复：
- command：退出码为 0 才算通过
- metric：执行命令，取最后一个指标数值，与 target 里的比较符比较
- file：裸路径（不含空白和 shell 元字符）直接按“文件存在/非空”检查；
  含空白的值仍按 shell 命令执行，退出码为 0 视为成立
有依赖的检查，在前置检查未通过时记为 skipped，绝不把 skipped 当成通过。
"""

from __future__ import annotations

import json
from typing import Iterable


def _normalise_checks(checks: Iterable[dict]) -> list[dict]:
    out = []
    for index, item in enumerate(checks, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 条检查不是对象")
        cid = str(item.get("id") or f"C{index}").strip()
        kind = str(item.get("type") or "command").strip().lower()
        if kind not in {"command", "metric", "file"}:
            raise ValueError(f"{cid}: 不支持的检查类型 {kind}")
        cmd = str(item.get("cmd") or "").strip()
        target = str(item.get("target") or "").strip()
        description = str(item.get("description") or "").strip()
        if not cmd and kind != "metric":
            raise ValueError(f"{cid}: 检查命令不能为空")
        if not target:
            raise ValueError(f"{cid}: 通过条件不能为空")
        deps = item.get("dependsOn") or []
        if not isinstance(deps, list):
            raise ValueError(f"{cid}: dependsOn 必须是数组")
        out.append({
            "id": cid,
            "type": kind,
            "cmd": cmd,
            "target": target,
            "description": description,
            "dependsOn": [str(x) for x in deps],
        })
    if not out:
        raise ValueError("至少需要一条检查")
    return out


VERIFY_TEMPLATE = r'''#!/usr/bin/env python3
"""由 goal_v3 生成的独立验收脚本；不导入 Agent，也不读取 Agent 自述。

用法：python verify.py [evidence.json]
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

CHECKS = json.loads(__CHECKS_JSON__)
CWD = __CWD_REPR__
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("evidence.json")
TIMEOUT = __TIMEOUT__

# 通过条件的值层只认 code；历史数据里的中文文案在这里兼容。
_TARGET_ALIAS = {
    "exit0": "exit0", "exit 0": "exit0", "退出码 0": "exit0",
    "nonempty": "nonempty", "non-empty": "nonempty", "非空": "nonempty", "不为空": "nonempty",
    "exists": "exists", "存在即可": "exists",
}


def _target_code(target: str) -> str:
    text = str(target or "").strip()
    return _TARGET_ALIAS.get(text.lower(), text)


def _needs_nonempty(target: str) -> bool:
    # 旧数据/Agent 写的自然语言条件里也常带这几个词，一并认
    text = str(target or "")
    return (_target_code(text) == "nonempty"
            or "非空" in text or "不为空" in text or ">0" in text or "> 0" in text)


def _run(cmd: str) -> tuple[int, str, str, int]:
    started = time.monotonic()
    # Windows 的 cmd.exe 常把 python3 解析到应用商店占位符并返回 9009。
    if os.name == "nt" and re.match(r"^\s*python3(\s|$)", cmd):
        cmd = re.sub(r"^\s*python3", "python", cmd, count=1)
    try:
        proc = subprocess.run(
            cmd, shell=True, cwd=CWD, capture_output=True, text=True,
            timeout=TIMEOUT,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", int((time.monotonic() - started) * 1000)
    except subprocess.TimeoutExpired as exc:
        return 124, str(exc.stdout or ""), "检查命令超时", int((time.monotonic() - started) * 1000)
    except Exception as exc:  # noqa: BLE001 - 证据必须记录失败，不能吞
        return 125, "", f"{type(exc).__name__}: {exc}", int((time.monotonic() - started) * 1000)


def _tail(text: str, limit: int = 300) -> str:
    text = (text or "").strip()
    return text[-limit:]


def _is_bare_path(cmd: str) -> bool:
    """不含空白和 shell 元字符时按文件路径处理；其余仍按命令执行（兼容 test -f x）。"""
    if not cmd or cmd != cmd.strip():
        return False
    return not any(ch in cmd for ch in " \t\r\n|&;<>()$`\"'")

def _path_check(cmd: str, target: str) -> tuple[bool, str, str]:
    candidate = Path(cmd).expanduser()
    if not candidate.is_absolute():
        candidate = Path(CWD) / candidate
    try:
        if not candidate.is_file():
            return False, "不存在", ""
        size = candidate.stat().st_size
    except OSError as exc:
        return False, "读取失败: " + str(exc), ""
    need_nonempty = _needs_nonempty(target)
    if need_nonempty and size <= 0:
        return False, "文件为空", str(candidate)
    return True, "存在", f"{candidate} · {size} bytes"


def _split_file_paths(cmd: str) -> list[str]:
    """file 检查允许多个路径，用逗号/分号/换行分隔；路径本身不含这些分隔符。"""
    return [part.strip() for part in re.split(r"[,，;；\n]+", cmd) if part.strip()]


def _is_path_spec(cmd: str) -> bool:
    """单个或逗号/分号分隔的多个裸路径，按文件检查；其它仍按 shell 命令。"""
    paths = _split_file_paths(cmd)
    return bool(paths) and all(_is_bare_path(part) for part in paths)


def _path_check_many(cmd: str, target: str) -> tuple[bool, str, str]:
    paths = _split_file_paths(cmd)
    need_nonempty = _needs_nonempty(target)
    rows = []
    missing = []
    empty = []
    for part in paths:
        candidate = Path(part).expanduser()
        if not candidate.is_absolute():
            candidate = Path(CWD) / candidate
        try:
            if not candidate.is_file():
                missing.append(part)
                rows.append(f"{part}: 不存在")
                continue
            size = candidate.stat().st_size
        except OSError as exc:
            missing.append(part)
            rows.append(f"{part}: 读取失败 {exc}")
            continue
        if need_nonempty and size <= 0:
            empty.append(part)
            rows.append(f"{part}: 文件为空")
        else:
            rows.append(f"{part}: 存在 · {size} bytes")
    if missing:
        return False, f"{len(missing)}/{len(paths)} 个文件不存在: {', '.join(missing)}", "\n".join(rows)
    if empty:
        return False, f"{len(empty)}/{len(paths)} 个文件为空: {', '.join(empty)}", "\n".join(rows)
    observed = f"{len(paths)} 个文件都存在" + ("且非空" if need_nonempty else "")
    return True, observed, "\n".join(rows)


def _metric(text: str) -> float | None:
    # 优先取等号/冒号后面的指标值（p95=112ms），避免把 p95 里的 95 或摘要 hash 当值。
    preferred = re.search(
        r"(?:p95|p99|value|result|指标)?\s*[=:：]\s*(-?\d+(?:\.\d+)?)\s*(?:ms|s|%)?",
        text, re.I,
    )
    if preferred:
        return float(preferred.group(1))
    nums = re.findall(r"-?\d+(?:\.\d+)?", text)
    return float(nums[-1]) if nums else None


def _compare(value: float, target: str) -> tuple[bool, str]:
    m = re.match(r"\s*(<=|>=|<|>|==|=)\s*(-?\d+(?:\.\d+)?)", target)
    if not m:
        raise ValueError(f"无法解析通过条件: {target}")
    op = "==" if m.group(1) == "=" else m.group(1)
    expected = float(m.group(2))
    if op == "<":
        return value < expected, op
    if op == "<=":
        return value <= expected, op
    if op == ">":
        return value > expected, op
    if op == ">=":
        return value >= expected, op
    return value == expected, op


def _write_full_log(results: list, raws: dict) -> None:
    """把每条检查的完整输出写到 evidence 旁边的 checks.log。"""
    try:
        path = OUT.parent / "checks.log"
        with path.open("w", encoding="utf-8") as fh:
            for row in results:
                fh.write(f"===== {row['id']} {row['status']} · {row.get('observed','')}\n")
                body = raws.get(row["id"], "")
                fh.write(body if body else "(无输出)\n")
                fh.write("\n")
    except OSError:
        pass


def main() -> int:
    results = []
    raws = {}
    for check in CHECKS:
        cid = check["id"]
        failed_deps = [
            dep for dep in check.get("dependsOn") or []
            if next((r for r in results if r["id"] == dep), {}).get("status") != "pass"
        ]
        if failed_deps:
            results.append({
                "id": cid, "type": check["type"], "status": "skipped",
                "observed": "前置检查未通过: " + ", ".join(failed_deps),
                "command": check["cmd"], "duration_ms": 0,
            })
            continue
        if not check["cmd"]:
            # 没有命令的指标：数据来自事项台账（check.source），由 okr.build 按周期聚合。
            # 这里不判通过也不判失败，只留一条「该项不走命令验收」，避免把台账型 KR 判成没达成。
            results.append({
                "id": cid, "type": check["type"], "status": "skipped",
                "observed": "数据来自事项台账，不跑命令",
                "command": "", "duration_ms": 0, "pending_source": True,
            })
            continue
        if check["type"] == "file" and _is_path_spec(check["cmd"]):
            paths = _split_file_paths(check["cmd"])
            if len(paths) == 1:
                passed, observed, detail = _path_check(paths[0], check["target"])
            else:
                passed, observed, detail = _path_check_many(check["cmd"], check["target"])
            raws[cid] = detail or ""
            results.append({
                "id": cid, "type": "file",
                "status": "pass" if passed else "fail",
                "observed": observed, "command": check["cmd"],
                "duration_ms": 0, "stdout": detail, "stderr": "",
            })
            continue
        rc, stdout, stderr, took = _run(check["cmd"])
        raws[cid] = (stdout or "") + (stderr or "")
        observed = ""
        status = "fail"
        if check["type"] == "command":
            status = "pass" if rc == 0 else "fail"
            observed = f"退出码 {rc}"
        elif check["type"] == "file":
            exists = rc == 0
            status = "pass" if exists else "fail"
            observed = "存在" if exists else "不存在"
        else:
            value = _metric(stdout)
            if value is None:
                observed = "命令没有输出可解析的指标"
            else:
                try:
                    ok, op = _compare(value, check["target"])
                    status = "pass" if ok else "fail"
                    observed = f"{value:g} · 条件 {check['target']}"
                except ValueError as exc:
                    observed = str(exc)
        results.append({
            "id": cid, "type": check["type"], "status": status,
            "observed": observed, "command": check["cmd"],
            "duration_ms": took, "stdout": _tail(stdout), "stderr": _tail(stderr),
        })
    verdict = "met" if results and all(r["status"] == "pass" for r in results) else "not_met"
    pending = [r["id"] for r in results if r.get("pending_source")]
    if pending:
        reason = (f"{', '.join(pending)} 的数据来自事项台账，没跑命令验收；"
                  "达成与否看 KPI 当前值，不看这份结论。")
    else:
        reason = "检查全部通过。" if verdict == "met" else "至少一项检查未通过。"
    evidence = {
        "checks": results,
        # 留个执行者指纹：查「no module named」时先看这条命令到底跑在哪个 python 上
        "python": sys.executable,
        "virtual_env": os.environ.get("VIRTUAL_ENV", ""),
        "verdict": verdict,
        "reason": reason,
    }
    _write_full_log(results, raws)
    OUT.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def generate_verify_script(checks: Iterable[dict], cwd: str, timeout: int = 120) -> str:
    normalised = _normalise_checks(checks)
    checks_json = repr(json.dumps(normalised, ensure_ascii=False))
    return (VERIFY_TEMPLATE
            .replace("__CHECKS_JSON__", checks_json)
            .replace("__CWD_REPR__", repr(str(cwd)))
            .replace("__TIMEOUT__", str(max(10, int(timeout)))))
