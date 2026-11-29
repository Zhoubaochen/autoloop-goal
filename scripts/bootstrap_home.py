#!/usr/bin/env python3
"""初始化社区版的数据目录（幂等）。

只补齐缺的字段：不覆盖已有的 agents 和 hub 密钥。
用法：
  python scripts/bootstrap_home.py --home /path/to/home --port 4177
"""
from __future__ import annotations

import argparse
import json
import secrets
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import authkey  # noqa: E402


def detect_agents() -> dict:
    agents = {}
    if shutil.which("claude"):
        agents["claude-code"] = {"adapter": "claude-code", "timeout": 3600}
    if shutil.which("codex"):
        agents["codex"] = {"adapter": "codex", "timeout": 3600}
    if shutil.which("icode"):
        agents["icode"] = {"use": "icode", "binary": "icode", "agent": "Code",
                           "quiet": True, "timeout": 600}
    if shutil.which("opencode"):
        agents["opencode"] = {"adapter": "opencode", "timeout": 3600}
    return agents


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", required=True)
    ap.add_argument("--port", type=int, default=4177)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()

    home = Path(args.home).expanduser().resolve()
    home.mkdir(parents=True, exist_ok=True)
    cfg_path = home / "config.json"
    data = {}
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except ValueError as e:
            print(f"config.json 不是有效 JSON，拒绝覆盖：{e}", file=sys.stderr)
            return 1
    if not isinstance(data, dict):
        print("config.json 顶层必须是对象", file=sys.stderr)
        return 1

    hub = data.get("hub")
    if not isinstance(hub, dict):
        hub = {}
    hub.setdefault("host", args.host)
    hub["port"] = int(hub.get("port") or args.port)
    data["hub"] = hub

    agents = data.get("agents")
    if not isinstance(agents, dict) or not agents:
        found = detect_agents()
        if found:
            data["agents"] = found
            print("已检测并写入 agents：" + "、".join(found))
        else:
            data.setdefault("agents", {})
            print("没检测到 claude / codex / icode / opencode；先保持 agents 为空，"
                  "装好 CLI 后在 /admin 或 config.json 里配置")

    data.setdefault("sources", {"http": {"use": "http"}})
    data.setdefault("channels", {})
    data.setdefault("notify", [])
    data.setdefault("protocol", {"mode": "auto"})
    data.setdefault("retentionDays", 30)
    data.setdefault("maxConcurrent", 2)
    data.setdefault("backupKeep", 30)
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        cfg_path.chmod(0o600)
    except OSError:
        pass
    print(f"配置已写入：{cfg_path}")

    # 社区版默认监听 0.0.0.0；没有口令时 HTTP 源会安全拒绝启动。
    # 首次安装生成一次主口令，明文只打印这一次，config 里只存哈希。
    hub_now = data.get("hub") or {}
    if not hub_now.get("accessTokenHash") and not hub_now.get("accessToken"):
        raw = secrets.token_urlsafe(24)
        authkey.save_hash(home, hub_now, raw, require_auth=True)
        print("")
        print("主口令（只显示这一次，请现在保存）：")
        print(raw)
        print("登录地址：/login；忘记可重跑：python -m autoloop key token")
    else:
        print("已有主口令，保持原样（没有重置）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
