#!/usr/bin/env python3
"""把 autoloop 对 iCode 的调用转到 mock-agent 上。

用法（参数对齐 iCode 的 run 子命令）：
    python scripts/mock_icode.py run "把 p95 降到 120ms" -a Code -C /path/to/work -q --json

默认从环境变量 MOCK_AGENT_URL 找服务（http://127.0.0.1:4198）。
--json 时只输出 {"session_id": "...", "result": "..."}，和真 iCode 一样；
不加 --json 时，边收边把 delta 打到 stdout，能看到流式效果。
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import platform
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse


def _sessions_root() -> Path:
    raw = (os.environ.get("CHRYS_SESSION_ROOT_DIR") or "").strip()
    if raw:
        root = Path(raw).expanduser()
    elif platform.system().lower() == "windows":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        root = Path(base) / "chrys"
    else:
        root = Path.home() / ".chrys"
    return root / "sessions"


def _short_id(session_id: str) -> str:
    return str(session_id or "").replace("-", "")[:12]


def _write_session(session_id: str, mutations: list[dict], cwd: str,
                   prompt: str = "", result_text: str = "") -> None:
    """按 iCode 的 session.json 形状落一轮：mutation 账本 + messages。"""
    if not session_id:
        return
    path = _sessions_root() / _short_id(session_id) / "session.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    data["meta"] = {"session_id": session_id}
    state = data.get("state")
    if not isinstance(state, dict):
        state = {}
    log = state.get("chrys_mutations")
    if not isinstance(log, dict):
        log = {}
    turns = log.get("turns")
    if not isinstance(turns, list):
        turns = []
    clean: list[dict] = []
    for i, item in enumerate(mutations):
        if not isinstance(item, dict):
            continue
        raw_path = str(item.get("path") or "").strip()
        if not raw_path:
            continue
        p = Path(raw_path)
        if not p.is_absolute():
            p = Path(cwd or os.getcwd()) / p
        call_id = str(item.get("tool_call_id") or f"mock_call_{i + 1}")
        clean.append({
            "path": str(p),
            "operation": str(item.get("operation") or "modify"),
            "source": str(item.get("source") or "write_file"),
            "tool_call_id": call_id,
            "timestamp": str(item.get("timestamp") or time.strftime("%Y-%m-%dT%H:%M:%S")),
        })
    turn_id = int(state.get("turn_counter") or 0) + 1
    turns.append({
        "turn_id": turn_id,
        "mutations": clean,
        "detection_truncated": False,
    })
    log["turns"] = turns
    log.setdefault("snapshots", {})
    state["chrys_mutations"] = log
    # 模拟 iCode 的 state.messages：用户提示词 → 每次 mutation 的 tool call/result → 最终回答。
    messages = state.get("messages")
    if not isinstance(messages, list):
        messages = []
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    if prompt:
        messages.append({
            "type": "message", "role": "user",
            "contents": [{"type": "text", "text": prompt, "additional_properties": {}}],
            "additional_properties": {"_chrys_created_at": now,
                                      "_chrys_timing": {"duration_ms": 0}},
        })
    for item in clean:
        call_id = item["tool_call_id"]
        tool = item["source"] if item["source"] in ("write_file", "edit_file", "shell") else "write_file"
        messages.append({
            "type": "message", "role": "assistant",
            "contents": [{
                "type": "function_call", "call_id": call_id, "name": tool,
                "arguments": json.dumps({"path": item["path"]}, ensure_ascii=False),
                "additional_properties": {"_chrys_timing": {
                    "started_at": now, "finished_at": now, "duration_ms": 0}},
            }],
            "additional_properties": {"_chrys_created_at": now,
                                      "_chrys_timing": {"duration_ms": 0}},
        })
        messages.append({
            "type": "message", "role": "tool",
            "contents": [{
                "type": "function_result", "call_id": call_id, "exception": None,
                "result": f"已写入 {item['path']}",
                "items": [{"type": "text", "text": f"已写入 {item['path']}",
                           "additional_properties": {}}],
                "additional_properties": {"_chrys_timing": {
                    "started_at": now, "finished_at": now, "duration_ms": 0}},
            }],
            "additional_properties": {},
        })
    if result_text:
        messages.append({
            "type": "message", "role": "assistant",
            "contents": [{"type": "text", "text": result_text, "additional_properties": {}}],
            "additional_properties": {"_chrys_created_at": now},
        })
    state["messages"] = messages
    data.setdefault("session_checkpoint_id", uuid.uuid4().hex)
    try:
        state["turn_counter"] = int(state.get("turn_counter") or 0) + 1
    except (TypeError, ValueError):
        state["turn_counter"] = 1
    data["state"] = state
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _run(args) -> int:
    url = urlparse(args.mock_url)
    host = url.hostname or "127.0.0.1"
    port = url.port or 4198
    prefix = url.path.rstrip("/")
    path = f"{prefix}/api/run"

    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    else:
        prompt = args.prompt or ""
    if not prompt.strip():
        print("mock_icode: prompt 为空", file=sys.stderr)
        return 2

    session_hint = args.session or os.environ.get("MOCK_SESSION_ID", "").strip()
    body = json.dumps({
        "prompt": prompt,
        "agent": args.agent,
        "cwd": args.cwd or "",
        "session_id": session_hint,
    }, ensure_ascii=False).encode("utf-8")
    conn = http.client.HTTPConnection(host, port, timeout=args.timeout)
    try:
        conn.request("POST", path, body=body,
                     headers={"Content-Type": "application/json",
                              "Accept": "application/x-ndjson"})
        resp = conn.getresponse()
        if resp.status != 200:
            detail = resp.read().decode("utf-8", "replace")
            print(f"mock_icode: mock-agent 返回 {resp.status}: {detail}", file=sys.stderr)
            return 2

        request_id = ""
        session_id = session_hint
        final_text = ""
        mutations: list[dict] = []
        while True:
            line = resp.readline()
            if not line:
                break
            try:
                event = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            kind = event.get("type")
            if kind == "start":
                request_id = str(event.get("request_id") or "")
                session_id = str(event.get("session_id") or session_id)
                if not args.quiet:
                    print(f"[mock] request={request_id} session={session_id}", file=sys.stderr)
            elif kind == "delta":
                text = str(event.get("text") or "")
                final_text += text
                if not args.json:
                    sys.stdout.write(text)
                    sys.stdout.flush()
            elif kind == "done":
                final_text = str(event.get("text") if event.get("text") is not None else final_text)
                session_id = str(event.get("session_id") or session_id)
                mutations = event.get("mutations") or []
                break
        if not request_id:
            print("mock_icode: mock-agent 没有返回 start 事件", file=sys.stderr)
            return 2
    except OSError as exc:
        print(f"mock_icode: 连不上 mock-agent {host}:{port}：{exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()

    if session_id:
        try:
            _write_session(session_id, mutations if isinstance(mutations, list) else [],
                           args.cwd, prompt=prompt, result_text=final_text)
        except OSError as exc:
            print(f"mock_icode: 写 session 失败：{exc}", file=sys.stderr)
    if args.json:
        print(json.dumps({"session_id": session_id, "result": final_text},
                         ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="iCode 兼容的 mock-agent 客户端")
    sub = p.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("prompt", nargs="?", default="")
    run.add_argument("-a", "--agent", default="Code")
    run.add_argument("-t", "--prompt-file", default="")
    run.add_argument("-C", "--cwd", default="")
    run.add_argument("-s", "--session", default="")
    run.add_argument("--json", action="store_true")
    run.add_argument("-q", "--quiet", action="store_true")
    run.add_argument("--mock-url",
                     default=os.environ.get("MOCK_AGENT_URL", "http://127.0.0.1:4198"))
    run.add_argument("--timeout", type=int,
                     default=int(os.environ.get("MOCK_AGENT_TIMEOUT", "3600")))
    args = p.parse_args(argv)
    if args.cmd != "run":
        return 2
    return _run(args)


if __name__ == "__main__":
    raise SystemExit(main())
