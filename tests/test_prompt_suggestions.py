"""0.15.4 提示词智能优化：建议持久化、Agent 整合、采纳与权限边界。"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import tokens  # noqa: E402
from autoloop.agent import build_merge_prompt  # noqa: E402
from autoloop.authkey import hash_token  # noqa: E402
from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Card, Job, Kernel  # noqa: E402
from autoloop.security import GUEST_POST_PATHS, admin_only  # noqa: E402
from autoloop.store import Store  # noqa: E402

MAIN = "main-token-32-chars-abcdefghijkl"
GUEST = "guest-token-32-chars-abcdefghij"


class TestPromptSuggestions(unittest.TestCase):
    def setUp(self):
        try:
            from flask import Flask  # noqa: F401
        except ImportError:
            self.skipTest("没装 flask，跳过提示词建议接口用例")
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "rules.json").write_text(json.dumps({"rules": [
            {"name": "refund", "when": {"manual": True},
             "prompt": "按订单金额判断退款。", "agent": "a",
             "visibility": "public"},
            {"name": "weekly", "when": {"cron": "0 9 * * 1"},
             "prompt": "汇总周报。", "agent": "a"},
        ]}, ensure_ascii=False), encoding="utf-8")
        self._old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.store = Store(self.home / "suggest.db")
        self.cfg = Config(agents={
            "a": {"use": "command", "command": ["python3", "-c", "print('新提示词')"],
                  "timeout": 10},
        }, notify=[], env={})
        self.kernel = Kernel(self.cfg, self.store)
        self.kernel.reload_rules()

    def tearDown(self):
        self.store.close()
        if self._old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self._old
        self._tmp.cleanup()

    def _app(self, guest=False):
        from autoloop.webapp import create_app

        cfg = copy.copy(self.cfg)
        if guest:
            tokens.create(self.home, "访客", 1)
            store = json.loads((self.home / "tokens.json").read_text("utf-8"))
            store["tokens"][0]["tokenHash"] = hash_token(GUEST)
            store["tokens"][0]["tokenHint"] = GUEST[:8]
            (self.home / "tokens.json").write_text(json.dumps(store), encoding="utf-8")
            cfg.require_auth = True

        class Src:
            def __init__(self, kernel, config):
                self.kernel = kernel
                self.config = config
                self.host = "127.0.0.1"
                self.port = 4329
                self.source_key = ""
                self.owner_key = ""
                self.access_token_hash = hash_token(MAIN) if guest else ""
                self.cli_key = ""

        return create_app(Src(self.kernel, cfg)).test_client()

    def _card(self):
        job = Job(id="job_sug", rule="refund", agent="a", cwd="",
                  prompt="按订单金额判断退款。", event_id="e", etype="manual",
                  object="order-1", hop=1, status="waiting")
        self.kernel.jobs[job.id] = job
        card = Card(id="card_sug", job_id=job.id, title="退款金额对吗",
                    text="", key="answer", options=["对", "不对"])
        self.kernel.cards[card.id] = card
        return card

    def test_admin_can_delete_suggestion_without_losing_rating(self):
        card = self._card()
        c = self._app()
        r = c.post("/api/rating", json={
            "card_id": card.id, "score": 2,
            "issue": "没有说明优惠券是否抵扣",
            "suggestion": "退款按实付金额计算。"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        item = c.get("/api/rules/refund/prompt-suggestions").get_json()["suggestions"][0]
        d = c.post("/api/rules/refund/prompt-suggestions/delete",
                   json={"suggestion_ids": [item["id"]]})
        self.assertEqual(d.status_code, 200, d.get_data(as_text=True))
        self.assertEqual(d.get_json()["deleted"], 1)
        self.assertEqual(d.get_json()["count"], 0)
        self.assertEqual(c.get("/api/rules/refund/prompt-suggestions")
                         .get_json()["suggestions"], [])
        row = next(x for x in c.get("/api/rules").get_json()["rules"]
                   if x["name"] == "refund")
        self.assertEqual(row["promptSuggestionCount"], 0)
        self.assertEqual(row["ratingCount"], 1, "删建议不能把评分次数一起删掉")
        all_items = self.kernel.prompt_suggestions(rule="refund", status=None)
        self.assertEqual(all_items[0]["status"], "deleted")

        guest = self._app(guest=True)
        g = guest.post("/api/rules/refund/prompt-suggestions/delete",
                       headers={"Authorization": "Bearer " + GUEST},
                       json={"suggestion_ids": [item["id"]]})
        self.assertEqual(g.status_code, 403)

    def test_suggestion_merge_adopt_and_disappear(self):
        card = self._card()
        c = self._app()
        r = c.post("/api/rating", json={
            "card_id": card.id, "score": 2,
            "issue": "没有说明优惠券是否抵扣",
            "suggestion": "退款按实付金额计算，并说明优惠券抵扣。"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

        sug = c.get("/api/rules/refund/prompt-suggestions")
        self.assertEqual(sug.status_code, 200, sug.get_data(as_text=True))
        data = sug.get_json()
        self.assertEqual(data["count"], 1)
        item = data["suggestions"][0]
        self.assertEqual(item["rule"], "refund")
        self.assertEqual(item["status"], "pending")
        self.assertIn("优惠券", item["issue"])

        merged = c.post("/api/rules/refund/prompt-merge", json={
            "agent": "a", "suggestion_ids": [item["id"]]})
        self.assertEqual(merged.status_code, 200, merged.get_data(as_text=True))
        m = merged.get_json()
        self.assertEqual(m["current"], "按订单金额判断退款。")
        self.assertEqual(m["merged"], "新提示词")

        adopt = c.post("/api/rules/refund/prompt-adopt", json={
            "prompt": m["merged"], "expected_prompt": m["current"],
            "suggestion_ids": [item["id"]]})
        self.assertEqual(adopt.status_code, 200, adopt.get_data(as_text=True))
        a = adopt.get_json()
        self.assertEqual(a["adopted"], 1)
        rules = c.get("/api/rules").get_json()["rules"]
        row = next(x for x in rules if x["name"] == "refund")
        self.assertEqual(row["prompt"], "新提示词")
        self.assertEqual(row["promptSuggestionCount"], 0)

        sug2 = c.get("/api/rules/refund/prompt-suggestions").get_json()
        self.assertEqual(sug2["count"], 0)
        self.assertEqual(sug2["suggestions"], [])

    def test_expected_prompt_conflict_is_rejected(self):
        card = self._card()
        c = self._app()
        c.post("/api/rating", json={"card_id": card.id, "score": 2,
                                    "suggestion": "补充优惠券口径"})
        item = c.get("/api/rules/refund/prompt-suggestions").get_json()["suggestions"][0]
        # 模拟整合期间别人改过规则
        data = json.loads((self.home / "rules.json").read_text("utf-8"))
        data["rules"][0]["prompt"] = "已经被人改过。"
        (self.home / "rules.json").write_text(json.dumps(data, ensure_ascii=False),
                                             encoding="utf-8")
        self.kernel.reload_rules()
        r = c.post("/api/rules/refund/prompt-adopt", json={
            "prompt": "新提示词", "expected_prompt": "按订单金额判断退款。",
            "suggestion_ids": [item["id"]]})
        self.assertEqual(r.status_code, 409, r.get_data(as_text=True))

    def test_merge_prompt_carries_current_and_each_feedback(self):
        text = build_merge_prompt("refund", "按订单金额判断退款。", [
            {"source": "拍板反馈 2/5", "issue": "没有算优惠券",
             "suggestion": "退款按实付金额计算。"},
            {"source": "临时口令用户", "issue": "没写人工复核条件",
             "optimized": "需要人工复核时写清触发条件。"},
        ])
        self.assertIn("按订单金额判断退款。", text)
        self.assertIn("没有算优惠券", text)
        self.assertIn("退款按实付金额计算。", text)
        self.assertIn("没写人工复核条件", text)
        self.assertIn("需要人工复核时写清触发条件。", text)
        self.assertIn("只输出合并后的提示词正文", text)

    def test_guest_can_optimize_but_cannot_see_or_adopt(self):
        self.assertIn("/api/prompt/optimize", GUEST_POST_PATHS)
        self.assertFalse(admin_only("POST", "/api/prompt/optimize"))
        # /api/rules 前缀对 guest 是只读开放的，建议列表接口自己再校验 admin
        self.assertFalse(admin_only("GET", "/api/rules/refund/prompt-suggestions"))
        self.assertTrue(admin_only("POST", "/api/rules/refund/prompt-merge"))
        self.assertTrue(admin_only("POST", "/api/rules/refund/prompt-adopt"))

        self._card()
        c = self._app(guest=True)
        h = {"Authorization": "Bearer " + GUEST}
        self.assertEqual(c.get("/api/rules/refund/prompt-suggestions",
                               headers=h).status_code, 403)
        self.assertEqual(c.post("/api/rules/refund/prompt-merge", headers=h,
                                json={"suggestion_ids": ["x"]}).status_code, 403)
        self.assertEqual(c.post("/api/rules/refund/prompt-adopt", headers=h,
                                json={"prompt": "x"}).status_code, 403)
        ok = c.post("/api/prompt/optimize", headers=h, json={
            "rule": "refund", "issue": "退款金额被算成订单总额"})
        self.assertEqual(ok.status_code, 200, ok.get_data(as_text=True))
        self.assertEqual(ok.get_json()["merged"], "新提示词")

    def test_guest_optimized_result_is_labelled_and_pending(self):
        card = self._card()
        entry = self.kernel.rate_card(
            card.id, 2, "", via={"role": "guest", "by": "访客甲"},
            issue="退款金额被算成订单总额", optimized="退款按实付金额计算。",
            source="optimizer")
        self.assertTrue(entry["optimizer"])
        self.assertEqual(entry["role"], "guest")
        self.assertIn("临时口令用户", entry["source"])
        self.assertEqual(entry["status"], "pending")
        items = self.kernel.prompt_suggestions(rule="refund")
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["optimizer"])
        self.assertEqual(items[0]["text"], "退款按实付金额计算。")
        self.assertEqual(self.kernel.prompt_suggestion_counts(), {"refund": 1})
        changed = self.kernel.mark_prompt_suggestions([items[0]["id"]])
        self.assertEqual(changed, 1)
        self.assertEqual(self.kernel.prompt_suggestions(rule="refund"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
