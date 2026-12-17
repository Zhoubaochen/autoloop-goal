"""系统参数里的「工厂在跑轮次上限」：默认值 5、范围夹取、保存后热生效。

口径对齐处：factory/service.py DEFAULT_MAX_RUNS、config.py FACTORY_MAX_RUNS_*、
webapp.py 的 GET/POST /api/config。任何一处改了默认值或范围，这里会先红。
"""
import json
import os
import tempfile
import unittest
from pathlib import Path


def _write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class FactorySystemParamsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.tmp / "work").mkdir()
        _write(self.home / "config.json", {
            "agents": {"fake": {"use": "icode", "binary": [], "timeout": 30}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4188},
        })
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)

        from autoloop import config as cfgmod
        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app
        self.cfgmod = cfgmod
        self.config = Config.load(self.home / "config.json")
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.kernel.reload_rules()
        self.source = HttpSource(self.kernel, self.config, {})
        self.app = create_app(self.source)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        try:
            self.kernel.stop()
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home

    def _saved(self, key):
        data = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        return data.get(key)

    def test_default_is_five_everywhere(self):
        from autoloop.factory.service import DEFAULT_MAX_RUNS, MAX_RUNS_LIMIT, FactoryService
        self.assertEqual(DEFAULT_MAX_RUNS, 5)
        self.assertEqual(self.cfgmod.FACTORY_MAX_RUNS_DEFAULT, 5)
        # 配置层与 service 层的上限必须是同一个数，否则界面上能选的值会被服务端悄悄夹掉
        self.assertEqual(MAX_RUNS_LIMIT, self.cfgmod.FACTORY_MAX_RUNS_MAX)
        self.assertEqual(FactoryService(self.tmp / "f1").max_runs, 5)
        # 传 0 / 负数都是「没给」，回落默认
        self.assertEqual(FactoryService(self.tmp / "f2", max_runs=0).max_runs, 5)
        # 超上限夹到 16，不给无限
        self.assertEqual(FactoryService(self.tmp / "f3", max_runs=999).max_runs, 16)

    def test_config_get_exposes_limit_with_bounds(self):
        data = self.client.get("/api/config").get_json() or {}
        self.assertEqual(data.get("factoryMaxRuns"), 5)
        self.assertEqual(data.get("factoryMaxRunsMin"), 1)
        self.assertEqual(data.get("factoryMaxRunsMax"), 16)

    def test_config_roundtrip_persists_and_clamps(self):
        for n in (1, 3, 5, 16):
            resp = self.client.post("/api/config", json={"factoryMaxRuns": n})
            self.assertEqual(resp.status_code, 200, n)
            self.assertEqual(self._saved("factoryMaxRuns"), n)
            self.assertEqual(self.config.factory_max_runs, n)
            self.assertEqual(self.client.get("/api/config").get_json()["factoryMaxRuns"], n)

    def test_bad_values_are_rejected_not_500(self):
        for bad in (0, -1, 17, 999, "abc", None, [1], {"n": 1}):
            resp = self.client.post("/api/config", json={"factoryMaxRuns": bad})
            self.assertIn(resp.status_code, (400, 422), bad)
            self.assertLess(resp.status_code, 500, bad)
        # 拒绝的请求不许写盘
        self.assertIsNone(self._saved("factoryMaxRuns"))

    def test_saved_value_changes_next_dispatch_without_restart(self):
        """上限保存后直接改活着的 service，不用重启服务。"""
        from autoloop.factory.service import FactoryService
        svc = FactoryService(self.home / "fac", max_runs=5)
        self.app.extensions["factory_service"] = svc
        self.client.post("/api/config", json={"factoryMaxRuns": 2})
        self.assertEqual(svc.max_runs, 2)
        self.client.post("/api/config", json={"factoryMaxRuns": 9})
        self.assertEqual(svc.max_runs, 9)


if __name__ == "__main__":
    unittest.main()
