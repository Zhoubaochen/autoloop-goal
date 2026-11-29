"""拍板准确性评分：接口、规则平均分和权限白名单。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Card, Kernel  # noqa: E402
from autoloop.security import GUEST_POST_PATHS  # noqa: E402
from autoloop.store import Store  # noqa: E402


class TestRatingApi(unittest.TestCase):
    def setUp(self):
        try:
            from flask import Flask  # noqa: F401
        except ImportError:
            self.skipTest("没装 flask，跳过评分接口用例")
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "rules.json").write_text(json.dumps({"rules": [
            {"name": "invoice-check", "when": {"manual": True},
             "prompt": "核对发票", "agent": "a"}
        ]}, ensure_ascii=False), encoding="utf-8")
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.store = Store(self.home / "rating.db")
        cfg = Config(agents={"a": {"use": "command", "command": ["python3", "-c", "print('ok')"],
                                   "timeout": 10}}, notify=[], env={})
        self.kernel = Kernel(cfg, self.store)
        self.kernel.reload_rules()

    def tearDown(self):
        self.store.close()
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self._tmp.cleanup()

    def _app(self):
        from autoloop.webapp import create_app

        class Src:
            def __init__(self, kernel):
                self.kernel = kernel

        return create_app(Src(self.kernel)).test_client()

    def _card(self):
        from autoloop.kernel import Job
        job = Job(id="job_rating", rule="invoice-check", agent="a", cwd="",
                  prompt="核对发票", event_id="e", etype="manual", object="o",
                  hop=1, status="waiting")
        self.kernel.jobs[job.id] = job
        card = Card(id="card_rating", job_id=job.id, title="确认入账", text="",
                    key="answer", options=["确认"])
        self.kernel.cards[card.id] = card
        return card

    def test_rating_endpoint_and_rule_average(self):
        card = self._card()
        client = self._app()
        r = client.post("/api/rating", json={
            "card_id": card.id, "score": 2, "suggestion": "补充审批人"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["rating"]["score"], 2)

        rules = client.get("/api/rules").get_json()["rules"]
        row = next(x for x in rules if x["name"] == "invoice-check")
        self.assertEqual(row["ratingAvg"], 2.0)
        self.assertEqual(row["ratingCount"], 1)

        # 再打一次高分，平均分按每次评分算
        r = client.post("/api/rating", json={"card_id": card.id, "score": 5})
        self.assertEqual(r.status_code, 200)
        rules = client.get("/api/rules").get_json()["rules"]
        row = next(x for x in rules if x["name"] == "invoice-check")
        self.assertEqual(row["ratingAvg"], 3.5)
        self.assertEqual(row["ratingCount"], 2)

        r = client.post("/api/rating", json={"card_id": card.id, "score": 9})
        self.assertEqual(r.status_code, 400)
        r = client.post("/api/rating", json={"card_id": "missing", "score": 5})
        self.assertEqual(r.status_code, 404)
        self.assertIn("/api/rating", GUEST_POST_PATHS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
