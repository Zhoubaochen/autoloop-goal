#!/usr/bin/env python3
"""人工接管型 fake agent。

用途：本机没有可用 iCode 额度时，让 autoloop 的 Job 不要调用真实 Agent，
而是把提示词落到磁盘，等人工（或外层助手）实际完成动作后，再交回一份回执。

工作方式：
- 启动后从 argv 最后一个参数读取提示词；
- 从 AGENT_AUTOLOOP_RECEIPT 推导 job_id，把提示词写到
  <cwd>/.autoloop/manual/<job_id>.prompt.txt；
- 轮询 <cwd>/.autoloop/manual/<job_id>.json；
- 读到 JSON 后写回 AGENT_AUTOLOOP_RECEIPT，并把同一份 JSON 打到 stdout，
  交给 autoloop 的正常协议解析；
- 超时仍没有收到人工回执，则退出 1，让 Job 标记失败，而不是假装完成。

人工回执 JSON 示例：
{
  "task_status": "done",
  "reply": "第 1 步完成：已核对公众号后台并写入基线文件。",
  "evidence": [
    {"type": "artifact", "ref": "data/baseline.md", "result": "记录当前粉丝数和历史阅读量"}
  ]
}

需要阻塞等待用户拍板时，可把 task_status 写成 "blocked"，并在 reply 里写清
等待什么；不要用 done 冒充完成。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

DEFAULT_TIMEOUT = 3500


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    prompt = sys.argv[-1] if len(sys.argv) > 1 else ""
    receipt_env = os.environ.get("AGENT_AUTOLOOP_RECEIPT", "").strip()
    if not receipt_env:
        print("fake agent 缺少 AGENT_AUTOLOOP_RECEIPT", file=sys.stderr)
        return 1

    receipt_path = Path(receipt_env)
    job_id = receipt_path.stem
    cwd = Path.cwd()
    manual_dir = Path(os.environ.get("AGENT_AUTOLOOP_MANUAL_DIR") or
                      (cwd / ".autoloop" / "manual")).expanduser()
    manual_dir.mkdir(parents=True, exist_ok=True)

    prompt_path = manual_dir / f"{job_id}.prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    control_path = manual_dir / f"{job_id}.json"

    try:
        timeout = int(os.environ.get("AGENT_AUTOLOOP_MANUAL_TIMEOUT", DEFAULT_TIMEOUT))
    except ValueError:
        timeout = DEFAULT_TIMEOUT
    deadline = time.time() + max(1, timeout)

    print(f"[fake-agent] 等待人工回执：{control_path}", file=sys.stderr, flush=True)
    while not control_path.exists():
        if time.time() >= deadline:
            data = {
                "task_status": "blocked",
                "reply": f"等待人工接管超时（>{timeout}s），提示词在 {prompt_path}",
                "evidence": [],
            }
            _write_json(receipt_path, data)
            print(json.dumps(data, ensure_ascii=False))
            return 1
        time.sleep(1)

    try:
        data = json.loads(control_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        data = {
            "task_status": "blocked",
            "reply": f"人工回执不是合法 JSON：{exc}",
            "evidence": [],
        }
        _write_json(receipt_path, data)
        print(json.dumps(data, ensure_ascii=False))
        return 1

    if not isinstance(data, dict):
        data = {
            "task_status": "blocked",
            "reply": "人工回执必须是 JSON 对象",
            "evidence": [],
        }
        _write_json(receipt_path, data)
        print(json.dumps(data, ensure_ascii=False))
        return 1

    _write_json(receipt_path, data)
    print(json.dumps(data, ensure_ascii=False), flush=True)

    ok = data.get("ok", True)
    if isinstance(ok, str):
        ok = ok.strip().lower() not in ("false", "0", "no", "failed", "error")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
