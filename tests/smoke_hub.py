"""Hub 冒烟：验证常驻服务 + HTTP 事件入口全链路（无需 iCode）。

流程：启动 hub -> /v1/health -> POST /v1/events -> 卡片产生 -> POST /v1/answer
     -> POST /v1/reload 热重载
运行：  python tests/smoke_hub.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASK_SCRIPT = (
    "print('活干完了，请拍板'); "
    "print('```agent-autoloop'); "
    "print('{\"ask\":[{\"title\":\"继续吗\",\"text\":\"下一步\","
    "\"options\":[\"继续\",\"停止\"]}]}'); "
    "print('```')"
)


def post(url: str, body: dict, token: str = "") -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def get(url: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def main() -> int:
    home = Path(tempfile.mkdtemp()) / "hub-home"
    home.mkdir()
    (home / "rules.json").write_text(json.dumps({
        "rules": [{
            "name": "on-http",
            "when": {"sources": ["http"], "types": ["demo.run"]},
            "to": "tester",
            "agent": "fake",
            "prompt": "处理 {object}",
            "parallel": 1,
        }]
    }), encoding="utf-8")
    (home / "config.json").write_text(json.dumps({
        "agents": {"fake": {"use": "command",
                            "command": [sys.executable, "-c", ASK_SCRIPT]}},
        "sources": {"http": {"use": "http"}},
        "channels": {},
        "notify": [],
        "hub": {"host": "127.0.0.1", "port": 4179},
    }), encoding="utf-8")
    env = {**os.environ, "AGENT_AUTOLOOP_HOME": str(home)}

    proc = subprocess.Popen([sys.executable, "-m", "autoloop", "up"],
                            cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = "http://127.0.0.1:4179"
    try:
        for _ in range(40):
            try:
                code, _ = get(base + "/v1/health")
                if code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        code, body = get(base + "/v1/health")
        assert code == 200, f"health 失败: {code}"
        print("health OK")

        code, body = post(base + "/v1/events",
                          {"type": "demo.run", "object": "obj-1",
                           "data": {"note": "外部资料，不拼 prompt"}})
        assert code == 200 and body.get("jobs") == 1, f"事件失败: {code} {body}"
        print("POST /v1/events OK, jobs =", body["jobs"])

        time.sleep(2.5)  # 等 worker 跑完出卡片
        code, body = get(base + "/v1/state")
        assert code == 200, f"state 失败: {code}"
        cards = body["open_cards"]
        assert cards and cards[0]["title"] == "继续吗", f"应有卡片: {body}"
        print("卡片已产生:", cards[0]["id"])

        card_id = cards[0]["id"]
        code, body = post(base + "/v1/answer", {"card_id": card_id, "answer": "0"})
        assert code == 200 and body.get("ok"), f"answer 失败: {code} {body}"
        print("POST /v1/answer OK, job =", body.get("job_id"))

        time.sleep(2.5)
        code, body = get(base + "/v1/state")
        assert code == 200 and body["open_cards"], "续跑后应仍有卡片"
        card_id2 = body["open_cards"][0]["id"]
        print("续跑卡片 OK:", card_id2)

        # 本地回复页：GET /reply 应包含待拍板卡片和按钮
        try:
            with urllib.request.urlopen(base + "/reply", timeout=5) as resp:
                page_html = resp.read().decode("utf-8")
        except Exception as e:
            raise AssertionError(f"GET /reply 失败: {e}")
        assert "待拍板" in page_html, "回复页应显示待拍板"
        assert 'data-choice="0"' in page_html, "回复页应含选项按钮"
        print("GET /reply 回复页 OK（含卡片按钮）")

        # 回复页里点按钮 = 调 GET /v1/answer?card=&choice=
        code, body = get(base + f"/v1/answer?card={card_id2}&choice=0")
        assert code == 200 and body.get("ok"), f"页面按钮回答失败: {code} {body}"
        print("回复页按钮回答 OK, job =", body.get("job_id"))

        # 热重载：加一条规则（模拟 CLI add 后的 POST /v1/reload）
        rules = json.loads((home / "rules.json").read_text(encoding="utf-8"))
        rules["rules"].append({
            "name": "hot-added", "when": {"cron": "0 6 * * *"},
            "to": "t", "agent": "fake", "prompt": "hot"})
        (home / "rules.json").write_text(
            json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
        code, body = post(base + "/v1/reload", {})
        assert code == 200 and "hot-added" in body.get("rules", []), \
            f"reload 失败: {code} {body}"
        print("POST /v1/reload OK, 热重载生效:", body["rules"])

        print("\nHUB SMOKE PASS: HTTP 事件入口 + 热重载全链路跑通")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
