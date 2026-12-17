"""测试公共装置。

以前 `/api/mock/*` 那几条用例要人先手动把 `scripts/mock_agent.py` 起在
127.0.0.1:4198，忘了起就是一片 503，噪音盖住真回归。这里在会话级自动拉起
（端口已经有人占着就直接复用，绝不起第二份——用户明确不允许并发多份），
会话结束再收掉。

关掉自动拉起：`AUTOLOOP_NO_MOCK_AGENT=1`。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MOCK_AGENT = ROOT / "scripts" / "mock_agent.py"
MOCK_HOST = "127.0.0.1"
MOCK_PORT = int(os.environ.get("MOCK_AGENT_PORT", "4198"))


def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((host, port)) == 0


def _healthy(host: str, port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=1.5) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
        return bool(body.get("ok", True))
    except (urllib.error.URLError, ValueError, OSError):
        return False


@pytest.fixture(scope="session", autouse=True)
def mock_agent():
    """保证 4198 上有一个可用的 mock agent；已经在跑就不动它。"""
    if os.environ.get("AUTOLOOP_NO_MOCK_AGENT"):
        yield None
        return
    proc = None
    if not (_port_open(MOCK_HOST, MOCK_PORT) and _healthy(MOCK_HOST, MOCK_PORT)):
        if not MOCK_AGENT.is_file():
            yield None
            return
        proc = subprocess.Popen(
            [sys.executable, str(MOCK_AGENT), "--host", MOCK_HOST, "--port", str(MOCK_PORT)],
            cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if _healthy(MOCK_HOST, MOCK_PORT):
                break
            if proc.poll() is not None:
                proc = None
                break
            time.sleep(0.15)
    try:
        yield proc
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
