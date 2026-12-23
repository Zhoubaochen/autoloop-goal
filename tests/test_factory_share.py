"""内网分享页：slug 生成/撤下、页面内容、免口令访问的边界。

判定口径：
- 分享页只认 GET/HEAD（写操作仍然要口令）
- slug 随机、撤销后旧链接立刻 404
- 链接地址只在「不是只听本机」时才算得出来
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import pytest

from autoloop.factory.service import FactoryError, FactoryService


# ---------- 造一个跑得完的工单 ----------
def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                           "-c", "user.email=t@t.t", *args],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


def _repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def _runner(prompt, cwd, job_id, cancel=None):
    if job_id.startswith("factory_review_"):
        return {"ok": True, "output": json.dumps({"verdict": "approve", "comments": []})}
    if "_analysis_" in job_id or "_design_" in job_id:
        return {"ok": True, "output": "- 改 app.py\n"}
    Path(cwd, "app.py").write_text("print('v2')\nprint('more')\n", encoding="utf-8")
    return {"ok": True, "output": "改了 app.py"}


def _svc(tmp: Path) -> FactoryService:
    return FactoryService(tmp / "factory", python_venv=sys.executable,
                          agent_runner=_runner)


def _wait(svc: FactoryService, tid: str, timeout: float = 60.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        t = svc.get_ticket("p1", tid)["ticket"]
        if t["status"] not in {"implementing", "ci_running", "reviewing", "queued"}:
            return t
        time.sleep(0.1)
    raise AssertionError("超时")


def _done_ticket(tmp: Path) -> FactoryService:
    repo = _repo(tmp)
    svc = _svc(tmp)
    svc.create_project({"id": "p1", "name": "演示项目", "repo": str(repo),
                        "checks": [{"id": "C1", "type": "command", "cmd": "true",
                                    "target": "退出码 0"}],
                        "workCopy": False})
    svc.create_ticket("p1", {"id": "t1", "title": "改 app", "brief": "把 v1 改成 v2",
                             "acceptance": ["跑得起来"]})
    svc.start_attempt("p1", "t1")
    _wait(svc, "t1")
    svc.stage_gate("p1", "t1", "approve", note="ok")
    _wait(svc, "t1")
    svc.stage_gate("p1", "t1", "approve", note="ok")
    _wait(svc, "t1")
    return svc


def _stamp_ci(svc: FactoryService) -> None:
    """给「改了代码那轮」补一条门禁结果：分享页的门禁区块读的就是 ci.checks。"""
    for row in svc.store.list_attempts("p1", "t1"):
        if row.get("stage") == "dev" and (row.get("ci") or {}).get("checks"):
            return
        if row.get("stage") == "dev":
            n = int(row["attempt"])
            row["ci"] = {"status": "pass", "verdict": "1 条检查全部通过",
                         "checks": [{"id": "C1", "status": "pass",
                                     "observed": "退出码 0"}]}
            svc.store.save_attempt("p1", "t1", n, row)
            return


# ---------- service 层 ----------
def test_share_enable_is_idempotent(tmp_path: Path):
    svc = _done_ticket(tmp_path)
    first = svc.share_enable("p1", "t1")
    second = svc.share_enable("p1", "t1")
    assert first["on"] and first["slug"]
    assert first["slug"] == second["slug"], "重复点不该换链接"
    assert len(first["slug"]) >= 10, "slug 要够长，猜不到"


def test_share_payload_has_ticket_files_and_checks(tmp_path: Path):
    svc = _done_ticket(tmp_path)
    _stamp_ci(svc)
    slug = svc.share_enable("p1", "t1")["slug"]
    got = svc.share_payload(slug)
    assert got["ticket"]["title"] == "改 app"
    assert got["ticket"]["acceptance"] == ["跑得起来"]
    assert got["project"]["name"] == "演示项目"
    assert [f["path"] for f in got["files"]] == ["app.py"]
    assert "print('v2')" in got["files"][0]["patch"]
    assert got["stat"]["files"] == 1
    assert got["stat"]["add"] >= 2
    assert got["attempt"]["attempt"] >= 1
    assert got["checks"] and got["checks"][0]["id"] == "C1"


def test_share_disable_kills_the_link(tmp_path: Path):
    svc = _done_ticket(tmp_path)
    slug = svc.share_enable("p1", "t1")["slug"]
    svc.share_disable("p1", "t1")
    assert svc.share_info("p1", "t1")["on"] is False
    with pytest.raises(FactoryError) as err:
        svc.share_payload(slug)
    assert err.value.code == "share_gone"
    assert err.value.status == 404


def test_unknown_slug_is_404(tmp_path: Path):
    svc = _done_ticket(tmp_path)
    with pytest.raises(FactoryError) as err:
        svc.share_payload("nope-nope-nope")
    assert err.value.code == "share_gone"


def test_share_survives_service_restart(tmp_path: Path):
    """slug 落在工单文件里：服务重启后旧链接还能开。"""
    svc = _done_ticket(tmp_path)
    slug = svc.share_enable("p1", "t1")["slug"]
    again = FactoryService(tmp_path / "factory", python_venv=sys.executable)
    assert again.share_payload(slug)["ticket"]["title"] == "改 app"


# ---------- 鉴权边界 ----------
def test_guard_lets_share_page_through_but_not_writes():
    from autoloop.authkey import hash_token
    from autoloop.security import Guard

    guard = Guard("127.0.0.1", 4189, hash_token("secret"), require_auth=True)
    host = {"Host": "127.0.0.1:4189"}
    assert guard.check("GET", "/s/abc123", host) is None, "看分享页不该要口令"
    assert guard.check("HEAD", "/s/abc123", host) is None
    bad = guard.check("POST", "/s/abc123", {**host, "Origin": "http://127.0.0.1:4189"})
    assert bad and bad[0] == 401, "分享前缀不能变成写操作的免检通道"
    assert guard.check("GET", "/factory/", host)[0] == 401, "管理页照旧要口令"


# ---------- HTTP：不带口令也能打开 ----------
class ShareWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.svc = _done_ticket(self.tmp)

        from autoloop.authkey import hash_token
        config = {
            "agents": {}, "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4189, "requireAuth": True,
                    "accessTokenHash": hash_token("secret")},
        }
        (self.home / "config.json").write_text(json.dumps(config, ensure_ascii=False),
                                               encoding="utf-8")

        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app

        self.config = Config.load(self.home / "config.json")
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.source = HttpSource(self.kernel, self.config, {})
        self.app = create_app(self.source)
        self.app.config["TESTING"] = True
        self.app.config["FACTORY_HOME"] = str(self.tmp / "factory")
        self.client = self.app.test_client()
        # 这组用例讲的是「别人从内网进来」的边界。test_client 默认来源是 127.0.0.1，
        # 而本机回环现在免口令（0.22.83），不显式标成内网 IP 就测不到口令那一路。
        self.client.environ_base["REMOTE_ADDR"] = "192.168.1.20"
        self.auth = {"Authorization": "Bearer secret"}

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_share_page_opens_without_token(self):
        r = self.client.post("/factory/api/projects/p1/tickets/t1/share",
                             headers=self.auth)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:400])
        slug = r.get_json()["slug"]
        page = self.client.get(f"/s/{slug}")      # 故意不带口令
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertIn("改 app", body)
        self.assertIn("app.py", body)
        self.assertIn("noindex", page.headers.get("X-Robots-Tag", ""))

    def test_management_page_still_needs_token(self):
        self.assertEqual(self.client.get("/factory/").status_code, 401)

    def test_share_api_needs_admin(self):
        self.assertEqual(self.client.post("/factory/api/projects/p1/tickets/t1/share")
                         .status_code, 401)

    def test_revoked_link_is_404(self):
        slug = self.client.post("/factory/api/projects/p1/tickets/t1/share",
                                headers=self.auth).get_json()["slug"]
        self.client.delete("/factory/api/projects/p1/tickets/t1/share",
                           headers=self.auth)
        page = self.client.get(f"/s/{slug}")
        self.assertEqual(page.status_code, 404)
        self.assertIn("已经失效", page.get_data(as_text=True))

    def test_lan_state_reports_loopback(self):
        got = self.client.get("/factory/api/share/lan", headers=self.auth).get_json()
        self.assertTrue(got["loopback"], "测试环境只听本机，不该说自己能内网访问")
        self.assertEqual(got["url"] if "url" in got else "", "")
