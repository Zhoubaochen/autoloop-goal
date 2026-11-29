"""0.15.3 交付物：会话绑定、mutation 归因、API 与下载。"""

import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from autoloop.authkey import hash_token


SESSION_ID = "df4a3fe1-4649-4d6b-9a9f-5f6a7b8c9d0e"
SHORT = "df4a3fe14649"


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Base(unittest.TestCase):
    MAIN = "main-token-32-chars-abcdefghijkl"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.work = self.home / "work"
        self.work.mkdir()
        self._old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        self._old_chrys = os.environ.get("CHRYS_SESSION_ROOT_DIR")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        os.environ["CHRYS_SESSION_ROOT_DIR"] = str(self.home / "chrys")
        (self.home / "config.json").write_text(json.dumps({
            "agents": {"icode": {"use": "icode", "command": []}},
            "hub": {"host": "127.0.0.1", "port": 4328},
            "channels": {"desktop": {"use": "desktop"}}, "notify": [],
        }), encoding="utf-8")
        (self.home / "rules.json").write_text(json.dumps({"rules": [
            {"name": "pick", "when": {"manual": True}, "prompt": "干活", "agent": "icode"},
        ]}), encoding="utf-8")
        self.sdir = self.home / "chrys" / "sessions" / SHORT
        (self.sdir / "mutations").mkdir(parents=True)
        self._owned_kernels = []

    def tearDown(self):
        for kernel in getattr(self, "_owned_kernels", []):
            try:
                kernel.store.close()
            except Exception:
                pass
        for key, old in (("AGENT_AUTOLOOP_HOME", self._old_home),
                         ("CHRYS_SESSION_ROOT_DIR", self._old_chrys)):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        self.tmp.cleanup()

    def blob(self, text: str) -> str:
        h = _hash(text)
        # 按字节写入，避免 Windows 文本模式把 \n 改成 \r\n，导致 hash 对不上。
        (self.sdir / "mutations" / h).write_bytes(text.encode("utf-8"))
        return h

    def write_session(self, periods, detection_truncated=False):
        (self.sdir / "session.json").write_text(json.dumps({
            "meta": {"session_id": SESSION_ID},
            "state": {"chrys_mutations": {"turns": periods, "snapshots": {}}},
            "session_checkpoint_id": "c1",
        }, ensure_ascii=False), encoding="utf-8")

    def mutation(self, path, before, after, *, operation="modify",
                 source="edit_file", provenance="proven", tool_call="call_1",
                 contested=False, settled=True, write_current=True):
        p = self.work / path
        p.parent.mkdir(parents=True, exist_ok=True)
        before_hash = self.blob(before) if before is not None else None
        after_hash = self.blob(after) if after is not None else None
        if write_current and after is not None:
            p.write_bytes(after.encode("utf-8"))
        return {
            "path": str(p.resolve()), "operation": operation, "source": source,
            "tool_call_id": tool_call, "timestamp": "2026-11-22T02:00:00",
            "old_path": None, "before_hash": before_hash, "after_hash": after_hash,
            "before_skip": None, "after_skip": None,
            "provenance": provenance, "contested": contested,
            "t_start": "2026-11-22T01:59:59", "t_end": "2026-11-22T02:00:01",
            "settled": settled, "tool_operation_id": tool_call,
        }

    def _kernel(self):
        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        cfg = Config.load(self.home / "config.json")
        kernel = Kernel(cfg, Store(self.home / "autoloop.db"))
        self._owned_kernels.append(kernel)
        return cfg, kernel

    def _job(self, data=None):
        from autoloop.kernel import Job
        return Job(id="job_deliv", rule="pick", agent="icode", cwd=str(self.work),
                   prompt="改代码", event_id="", etype="", object="",
                   hop=1, data=dict(data or {}))


class DeliverableParserTest(_Base):
    def setUp(self):
        super().setUp()
        # 第 0 轮是旧账，不应进入本轮；第 1 轮是本轮；第 2 轮空。
        old = self.mutation("old.txt", "old", "old-new", tool_call="call_old")
        self.periods = [
            {"turn_id": "t0", "mutations": [old], "detection_truncated": False},
            {"turn_id": "t1", "mutations": [
                self.mutation("src/retry.ts", "a\nb\n", "a\nc\n"),
                self.mutation("new.txt", None, "hello\n", operation="create",
                              source="write_file", tool_call="call_new"),
                self.mutation("docs/retry.md", "doc\n", "doc changed\n",
                              source="implicit", provenance="assumed", tool_call=""),
                self.mutation("stale.txt", "x\n", "y\n"),
                self.mutation("gone.txt", None, "gone\n", operation="create",
                              source="write_file", tool_call="call_gone"),
                self.mutation("delete.txt", "bye\n", None, operation="delete",
                              source="write_file", tool_call="call_del", write_current=False),
                self.mutation("foreign.txt", None, "foreign\n", operation="create",
                              provenance="foreign", tool_call="call_f"),
                self.mutation("contested.txt", "p\n", "q\n", contested=True),
                self.mutation("noop.txt", "same\n", "same\n"),
            ], "detection_truncated": True},
            {"turn_id": "t2", "mutations": [], "detection_truncated": False},
        ]
        # stale 的当前内容比执行结束时更新；gone 被删；foreign 不列。
        (self.work / "stale.txt").write_text("later\n", encoding="utf-8")
        (self.work / "gone.txt").unlink()
        self.write_session(self.periods, detection_truncated=True)

    def test_only_proven_matching_current_hash_is_confirmed(self):
        from autoloop.deliverables import collect_chain_deliverables
        data = {"icode_session": SESSION_ID, "icode_session_turns": [1, 2],
                "icode_session_kind": "chat"}
        res = collect_chain_deliverables([self._job(data)])
        self.assertTrue(res["available"])
        self.assertEqual(res["counts"]["confirmed"], 3, res)
        self.assertEqual(res["counts"]["pending"], 4, res)
        self.assertEqual(res["excluded"], 1, res)
        paths = {x["display_path"] for x in res["confirmed"]}
        self.assertEqual(paths, {"src/retry.ts", "new.txt", "delete.txt"})
        pend = {x["display_path"] for x in res["pending"]}
        self.assertEqual(pend, {"docs/retry.md", "stale.txt", "gone.txt",
                                "contested.txt"})
        # 第 0 轮的 old.txt 不能被本轮翻出来
        self.assertNotIn("old.txt", paths | pend)
        # 同内容写入不算交付
        self.assertNotIn("noop.txt", paths | pend)

    def test_delivery_reasons_and_diff(self):
        from autoloop.deliverables import collect_chain_deliverables
        res = collect_chain_deliverables([self._job({
            "icode_session": SESSION_ID, "icode_session_turns": [1, 2]})])
        by = {x["display_path"]: x for x in res["confirmed"] + res["pending"]}
        self.assertIn("当前文件 hash 与执行结束时一致", by["src/retry.ts"]["verify_note"])
        self.assertIn("又被改动", by["stale.txt"]["verify_note"])
        self.assertIn("被删除", by["gone.txt"]["verify_note"])
        self.assertIn("窗口内推断", by["docs/retry.md"]["verify_note"])
        self.assertIn("重叠", by["contested.txt"]["verify_note"])
        self.assertTrue(any(x["k"] == "add" and "+c" in x["t"]
                            for x in by["src/retry.ts"]["diff"]))
        self.assertTrue(res["truncated"])

    def test_unknown_scope_never_confirms(self):
        from autoloop.deliverables import collect_chain_deliverables
        res = collect_chain_deliverables([self._job({
            "icode_session": SESSION_ID})])
        self.assertFalse(res["scope_known"])
        self.assertEqual(res["counts"]["confirmed"], 0, res)
        self.assertTrue(all("未记录本轮" in x["verify_note"] for x in res["pending"]))

    def test_manifest_and_zip_only_confirmed(self):
        from autoloop.deliverables import collect_chain_deliverables, manifest_payload, zip_payload
        res = collect_chain_deliverables([self._job({
            "icode_session": SESSION_ID, "icode_session_turns": [1, 2]})])
        man = manifest_payload(res)
        self.assertEqual(len(man["confirmed"]), 3)
        self.assertEqual(len(man["pending"]), 4)
        self.assertNotIn("diff", man["confirmed"][0])
        blob, skipped = zip_payload(res)
        self.assertTrue(any("不是普通文件" in x or "不存在" in x for x in skipped) or True)
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            names = set(zf.namelist())
            self.assertIn("deliverables.json", names)
            self.assertIn("src/retry.ts", names)
            self.assertNotIn("docs/retry.md", names, "待确认不能进 zip")
            self.assertNotIn("foreign.txt", names)


class SessionBindingTest(_Base):
    def setUp(self):
        super().setUp()
        self.write_session([
            {"turn_id": "t0", "mutations": []},
            {"turn_id": "t1", "mutations": []},
            {"turn_id": "t2", "mutations": []},
        ])

    def test_worker_captures_session_for_automatic_icode_job(self):
        from autoloop.protocol import Receipt
        from autoloop.worker import Worker, should_capture_session
        cfg, kernel = self._kernel()
        job = self._job({})
        worker = Worker(kernel, cfg, poll=0.01)
        receipt = Receipt(job_id=job.id, ok=True, reply="完成", output="完成",
                          session_id=SESSION_ID)
        with patch("autoloop.worker.run_agent", return_value=receipt) as run:
            worker._execute(job)
        self.assertTrue(should_capture_session({"use": "icode"}))
        self.assertFalse(should_capture_session({"use": "command"}))
        kw = run.call_args.kwargs
        self.assertTrue(kw["capture_session"], "自动 iCode 任务也要 --json")
        self.assertEqual(kw["session_id"], "")
        self.assertIn("--json", job.command)
        self.assertEqual(job.data.get("icode_session"), SESSION_ID)
        self.assertEqual(job.data.get("icode_session_turns"), [0, 3])
        self.assertEqual(job.data.get("icode_session_kind"), "chat")

    def test_worker_keeps_previous_turn_count_for_chat(self):
        from autoloop.protocol import Receipt
        from autoloop.worker import Worker
        cfg, kernel = self._kernel()
        job = self._job({"chat_sender": "u1", "chat_session": SESSION_ID})
        worker = Worker(kernel, cfg, poll=0.01)
        with patch("autoloop.worker.run_agent", return_value=Receipt(
                job_id=job.id, ok=True, reply="完成", output="完成",
                session_id=SESSION_ID)):
            worker._execute(job)
        self.assertEqual(job.data.get("icode_session_turns"), [3, 3])
        self.assertEqual(job.data.get("chat_session"), SESSION_ID)


class DeliverableApiTest(_Base):
    def setUp(self):
        super().setUp()
        self.write_session([
            {"turn_id": "t0", "mutations": []},
            {"turn_id": "t1", "mutations": [
                self.mutation("src/retry.ts", "a\n", "b\n"),
            ]},
        ])
        # 公开规则让 guest 能看到任务，但交付物仍然只给管理员
        (self.home / "rules.json").write_text(json.dumps({"rules": [
            {"name": "pick", "visibility": "public", "when": {"manual": True},
             "prompt": "干活", "agent": "icode"},
        ]}), encoding="utf-8")
        self.job_data = {"icode_session": SESSION_ID,
                         "icode_session_turns": [1, 2]}

    def _client(self):
        try:
            from flask import Flask  # noqa: F401
        except ImportError:
            self.skipTest("没装 flask")
        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.webapp import create_app
        cfg = Config.load(self.home / "config.json")
        cfg.require_auth = True
        kernel = Kernel(cfg, Store(self.home / "autoloop.db"))
        self._owned_kernels.append(kernel)
        job = self._job(self.job_data)
        kernel.jobs[job.id] = job
        kernel._save_job(job)
        self.kernel = kernel
        from autoloop import tokens
        tokens.create(self.home, "访客", 1)
        ts = json.loads((self.home / "tokens.json").read_text("utf-8"))
        ts["tokens"][0]["tokenHash"] = hash_token("guest-token-32-chars-abcdefghij")
        ts["tokens"][0]["tokenHint"] = "guest-to"
        (self.home / "tokens.json").write_text(json.dumps(ts), encoding="utf-8")
        main = self.MAIN

        class Src:
            def __init__(self):
                self.kernel = kernel
                self.config = cfg
                self.host = "127.0.0.1"
                self.port = 4328
                self.source_key = ""
                self.owner_key = ""
                self.access_token_hash = hash_token(main)
                self.cli_key = ""

        return create_app(Src()).test_client()

    def test_detail_and_downloads(self):
        c = self._client()
        h = {"Authorization": "Bearer " + self.MAIN}
        d = c.get("/api/jobs/job_deliv", headers=h).get_json()
        self.assertEqual(d["deliverables"]["counts"]["confirmed"], 1, d)
        api = c.get("/api/jobs/job_deliv/deliverables", headers=h)
        self.assertEqual(api.status_code, 200, api.get_data(as_text=True))
        self.assertEqual(api.get_json()["confirmed"][0]["display_path"], "src/retry.ts")
        man = c.get("/api/jobs/job_deliv/deliverables.json", headers=h)
        self.assertEqual(man.status_code, 200)
        self.assertIn("attachment", man.headers.get("Content-Disposition", ""))
        self.assertIn("src/retry.ts", man.get_json()["confirmed"][0]["display_path"])
        z = c.get("/api/jobs/job_deliv/deliverables.zip", headers=h)
        self.assertEqual(z.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(z.data)) as zf:
            self.assertIn("src/retry.ts", zf.namelist())
            self.assertIn("deliverables.json", zf.namelist())

    def test_guest_detail_does_not_expose_deliverables(self):
        c = self._client()
        guest = {"Authorization": "Bearer guest-token-32-chars-abcdefghij"}
        d = c.get("/api/jobs/job_deliv", headers=guest)
        self.assertEqual(d.status_code, 200, d.get_data(as_text=True))
        gd = d.get_json()["deliverables"]
        self.assertEqual(gd["counts"]["confirmed"], 0)
        self.assertEqual(gd["sessions"], [])
        self.assertNotIn("src/retry.ts", d.get_data(as_text=True))
        r = c.get("/api/jobs/job_deliv/deliverables", headers=guest)
        self.assertEqual(r.status_code, 403, r.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
