"""会话能终止：点一下，Agent 被收掉，历史里落一句「已终止」。

要有这个，跑偏的一轮只能干等它自己跑完；终止之后也不许再冒出 done/error。
"""
from __future__ import annotations

import json
import threading

from flask import Flask

from autoloop.agent import AgentCancelled
from autoloop.factory.chats import ChatStore
from autoloop.factory.service import FactoryService
from autoloop.factory.web import bp


def _app(tmp_path, runner):
    svc = FactoryService(tmp_path / "f", agent_runner=runner)
    svc.agents = {"slow": {"plainPrompt": True, "timeout": 60}}
    svc.agent_name = "slow"
    app = Flask(__name__)
    app.register_blueprint(bp)
    app.extensions["factory_service"] = svc
    app.extensions["factory_chats"] = ChatStore(tmp_path / "chat.sqlite3")
    return app


def _run(app, turn, events, box):
    with app.test_client() as c:
        r = c.post("/factory/api/assistant/stream",
                   json={"text": "看看现在有什么项目", "agent": "slow",
                         "chat": "", "turn": turn, "echo": True})
        for line in r.get_data(as_text=True).split("\n\n"):
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    box["done"].set()


def test_stop_kills_agent_and_records_it(tmp_path):
    seen = {}

    def runner(prompt, cwd, job_id, cancel=None):
        seen["cancel"] = cancel
        for _ in range(200):  # 20 秒内等不到终止就当它没生效
            if cancel is not None and cancel.is_set():
                raise AgentCancelled("用户手动停止", confirmed=True)
            threading.Event().wait(0.1)
        return {"ok": True, "output": '{"action":"none","reply":"太慢了"}'}

    app = _app(tmp_path, runner)
    events, box = [], {"done": threading.Event()}
    th = threading.Thread(target=_run, args=(app, "turn-1", events, box), daemon=True)
    th.start()
    for _ in range(100):
        if seen.get("cancel"):
            break
        threading.Event().wait(0.05)

    with app.test_client() as c:
        got = c.post("/factory/api/assistant/stop", json={"turn": "turn-1"}).get_json()
    assert got["running"] is True, "这轮还在跑，终止该说在跑"
    assert th.join(timeout=15) is None or box["done"].wait(10)

    kinds = [e["type"] for e in events]
    assert "stopped" in kinds, f"终止后该有 stopped 事件，实际：{kinds}"
    assert "done" not in kinds and "error" not in kinds, f"终止了还往下走：{kinds}"
    stopped = [e for e in events if e["type"] == "stopped"][0]
    assert "已终止" in stopped["message"]

    # 历史里只剩用户那句 + 一句已终止，别留着「真正跑了」的回复
    cid = [e["chat"] for e in events if e["type"] == "chat"][0]
    with app.test_client() as c:
        msgs = c.get(f"/factory/api/chats/{cid}").get_json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "bot"]
    assert "已终止" in msgs[-1]["content"]

    # 再点一次：这轮已经没了，接口不报错
    with app.test_client() as c:
        again = c.post("/factory/api/assistant/stop", json={"turn": "turn-1"}).get_json()
    assert again == {"ok": True, "running": False}
