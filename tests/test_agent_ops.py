"""通用 Agent 异步操作：先受理后查询，不许让 HTTP 等 Agent。"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import webapp  # noqa: E402


class AgentOpsTest(unittest.TestCase):
    def test_start_returns_immediately_and_done_has_result(self):
        release = threading.Event()

        def work():
            release.wait(2)
            return {"ok": True, "text": "done"}

        t0 = time.monotonic()
        op = webapp._async_op_start("test_kind", "k1", work)
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(op["state"], "running")
        with self.assertRaises(ValueError):
            webapp._async_op_start("test_kind", "k1", work)
        release.set()
        deadline = time.time() + 2
        while time.time() < deadline:
            rec = webapp._ASYNC_OPS[op["id"]]
            if rec["state"] != "running":
                break
            time.sleep(0.01)
        self.assertEqual(rec["state"], "done")
        self.assertEqual(rec["result"]["text"], "done")

    def test_failure_is_reported_not_raised_in_thread(self):
        def boom():
            raise ValueError("Agent 没配置")

        op = webapp._async_op_start("test_fail", "k2", boom)
        deadline = time.time() + 2
        while time.time() < deadline:
            rec = webapp._ASYNC_OPS[op["id"]]
            if rec["state"] != "running":
                break
            time.sleep(0.01)
        self.assertEqual(rec["state"], "failed")
        self.assertIn("Agent 没配置", rec["error"])


if __name__ == "__main__":
    unittest.main()
