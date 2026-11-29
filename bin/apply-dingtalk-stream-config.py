#!/usr/bin/env python3
"""把钉钉 Stream 配置片段合并进已有 config.json。

用法：
  python bin/apply-dingtalk-stream-config.py --config "C:\\...\\al-home\\config.json" \\
      --snippet "dingtalk-stream-config.private.json"

只合并 channels.dingtalk_stream，并把 "dingtalk_stream" 追加进 notify；
其他 channel、agents、sources、hub 配置原样保留。合并前自动备份原文件。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from datetime import datetime
from pathlib import Path


def default_config() -> Path:
    home = Path(os.environ.get("AGENT_AUTOLOOP_HOME") or (Path.home() / ".agent-autoloop"))
    return home / "config.json"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(default_config()), help="目标 config.json")
    ap.add_argument("--snippet", required=True, help="钉钉 Stream 配置片段")
    args = ap.parse_args()

    cfg_path = Path(args.config).expanduser()
    snip_path = Path(args.snippet).expanduser()
    if not cfg_path.exists():
        print(f"找不到配置文件：{cfg_path}")
        return 2
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    snip = json.loads(snip_path.read_text(encoding="utf-8"))
    stream = ((snip.get("channels") or {}).get("dingtalk_stream") or {})
    if not stream:
        print("片段里没有 channels.dingtalk_stream")
        return 2

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = cfg_path.with_name(cfg_path.name + f".bak-before-dingtalk-stream-{ts}")
    shutil.copy2(cfg_path, backup)

    cfg.setdefault("channels", {})["dingtalk_stream"] = stream
    notify = cfg.get("notify")
    if not isinstance(notify, list):
        notify = ["desktop"] if notify is None else [str(notify)]
    for name in (snip.get("notify") or ["dingtalk_stream"]):
        if name not in notify:
            notify.append(str(name))
    cfg["notify"] = notify

    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已合并：{cfg_path}")
    print(f"备份：{backup}")
    print("钉钉通道：", "已启用" if "dingtalk_stream" in notify else "未加入 notify")
    print("appKey：", stream.get("appKey", ""))
    print("cardTemplateId：", stream.get("cardTemplateId", ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
