"""技能端到端：完全照 skills/autoloop/SKILL.md 里的方法操作真实 hub。

模拟"对话 Agent 拿到技能后自己动手"：
  读 config 端口 -> /v1/health 探活 -> POST /api/rules -> GET 验证
  -> PUT 改 cron -> try（manual）-> DELETE -> 关 hub

运行：  python tests/smoke_skill.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 4184


def _req(url: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        payload = e.read().decode("utf-8")
        try:
            return e.code, json.loads(payload)
        except json.JSONDecodeError:
            return e.code, {"error": payload}


def main() -> int:
    try:
        import flask  # noqa: F401
    except ImportError:
        print("SKIP: 未安装 flask（pip install flask）")
        return 0

    home = Path(tempfile.mkdtemp()) / "skill-home"
    home.mkdir()
    (home / "rules.json").write_text(json.dumps({"rules": []}), encoding="utf-8")
    (home / "config.json").write_text(json.dumps({
        "agents": {"fake": {"use": "command",
                            "command": [sys.executable, "-c", "print('checked ok')"]}},
        "channels": {}, "notify": [],
        "hub": {"host": "127.0.0.1", "port": PORT},
    }), encoding="utf-8")

    env = dict(os.environ, AGENT_AUTOLOOP_HOME=str(home))
    proc = subprocess.Popen([sys.executable, "-m", "autoloop", "up"], cwd=str(ROOT),
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{PORT}"
    try:
        # 探活（技能里的第一步）
        for _ in range(20):
            try:
                code, body = _req(base + "/v1/health")
                if code == 200 and body.get("ok"):
                    break
            except Exception:
                time.sleep(0.5)
        else:
            raise AssertionError("hub 未在 10 秒内启动")

        # 读端口（技能里的方法）
        cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
        port = cfg["hub"]["port"]
        assert port == PORT

        # POST /api/rules（技能示例结构）
        rule = {
            "name": "daily-log-check",
            "when": {"cron": "0 9 * * 1-5", "manual": True},
            "to": "值班",
            "prompt": "检查 error 日志和告警，有问题发卡片",
            "cwd": str(home),
            "agent": "fake",
        }
        code, body = _req(base + "/api/rules", "POST", rule)
        assert code == 200 and body.get("ok"), f"POST 失败: {code} {body}"
        print("POST /api/rules OK")

        # 验证（技能要求建完必须读回）
        code, body = _req(base + "/api/rules")
        names = [r["name"] for r in body["rules"]]
        assert "daily-log-check" in names, f"读回失败: {body}"
        print("GET /api/rules 验证 OK")

        # 重名 409（技能的错误对照里有）
        code, body = _req(base + "/api/rules", "POST", rule)
        assert code == 409, f"重名应 409，实际 {code}"
        print("409 重名保护 OK")

        # PUT 改时间
        rule["when"]["cron"] = "30 18 * * 1-5"
        code, body = _req(base + "/api/rules/daily-log-check", "PUT", rule)
        assert code == 200 and body.get("ok"), f"PUT 失败: {body}"
        print("PUT /api/rules OK")

        # try 立即跑一次
        code, body = _req(base + "/api/rules/daily-log-check/try", "POST")
        assert code == 200 and body.get("jobs") >= 1, f"try 失败: {body}"
        print("POST /api/rules/<name>/try OK")

        # 等 worker 跑完，检查执行记录
        time.sleep(2.5)
        code, body = _req(base + "/api/jobs")
        assert body["total"] >= 1, f"执行记录为空: {body}"
        print("GET /api/jobs OK, total =", body["total"])

        # DELETE
        code, body = _req(base + "/api/rules/daily-log-check", "DELETE")
        assert code == 200, f"DELETE 失败: {body}"
        code, body = _req(base + "/api/rules")
        assert "daily-log-check" not in [r["name"] for r in body["rules"]], "删除后仍在列表"
        print("DELETE /api/rules OK")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    print("\nSKILL SMOKE PASS: 照 SKILL.md 操作真实 hub 全流程跑通")
    return 0


if __name__ == "__main__":
    sys.exit(main())
