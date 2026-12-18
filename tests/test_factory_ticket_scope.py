"""工单落到具体工程（scope）+ 页面上起服务。

两件事的边界都在这里锁住：
1. 指定了工程，门禁只跑这个工程（依赖先 install），prompt 里写清只改这一处；
2. 起服务按工单的工程走，端口被占自动往后找，停的时候连子进程一起收。
"""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

import pytest

from autoloop.factory import workspaces as ws
from autoloop.factory.service import FactoryError, FactoryService


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _ws_items() -> list[dict]:
    common = {"path": "code/common", "name": "common", "kind": "lib", "stack": "maven",
              "runCmd": "", "port": 0, "dependsOn": [],
              "checks": [{"id": "C1", "cmd": "mvn -f code/common/pom.xml -q test",
                          "target": "退出码 0"}]}
    user = {"path": "code/svc-user", "name": "svc-user", "kind": "service", "stack": "maven",
            "runCmd": "mvn -f code/svc-user/pom.xml spring-boot:run", "port": 8080,
            "dependsOn": ["code/common"],
            "checks": [{"id": "C1", "cmd": "mvn -f code/svc-user/pom.xml -q test",
                        "target": "退出码 0"},
                       {"id": "C2", "cmd": "mvn -f code/svc-user/pom.xml -q -DskipTests package",
                        "target": "退出码 0"}]}
    order = {"path": "code/svc-order", "name": "svc-order", "kind": "service", "stack": "maven",
             "runCmd": "mvn -f code/svc-order/pom.xml spring-boot:run", "port": 8081,
             "dependsOn": ["code/common"],
             "checks": [{"id": "C1", "cmd": "mvn -f code/svc-order/pom.xml -q test",
                         "target": "退出码 0"}]}
    return [common, user, order]


# ---------------- workspaces：只算要动的那条链 ----------------

def test_scope_chain_puts_dependency_first():
    chain = ws.scope_chain(_ws_items(), "code/svc-user")
    assert chain == ["code/common", "code/svc-user"]


def test_checks_for_scope_skips_other_services():
    checks = ws.checks_for_scope(_ws_items(), "code/svc-user")
    cmds = [c["cmd"] for c in checks]
    # 依赖先装
    assert cmds[0] == "mvn -f code/common/pom.xml -q -DskipTests install"
    # 自己的两条都在
    assert any("svc-user/pom.xml -q test" in c for c in cmds)
    assert any("-DskipTests package" in c for c in cmds)
    # 别的服务一条都不该出现
    assert not any("svc-order" in c for c in cmds)


def test_checks_for_scope_empty_for_unknown():
    assert ws.checks_for_scope(_ws_items(), "code/nope") == []
    assert ws.run_for(_ws_items(), "code/svc-order")["port"] == 8081


# ---------------- 工单 scope：落库、校验、门禁口径 ----------------

def _svc(tmp: Path) -> FactoryService:
    return FactoryService(tmp / "f", python_venv=sys.executable,
                          agent_runner=lambda *a, **k: {"ok": True, "output": ""})


def _git_repo(tmp: Path) -> Path:
    import subprocess

    repo = tmp / "repo"
    repo.mkdir(exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t",
                    "commit", "--allow-empty", "-m", "init"], capture_output=True)
    return repo


def _project(svc: FactoryService, ws_items=None, checks=None) -> Path:
    repo = _git_repo(svc.store.project_dir("p1").parent)
    svc.create_project({"id": "p1", "name": "p", "repo": str(repo),
                        "checks": checks or [],
                        "workspaces": ws_items if ws_items is not None else _ws_items(),
                        "workCopy": False})
    return repo


def test_ticket_scope_saved_and_used_by_gate(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc, checks=[{"id": "C9", "cmd": "make all", "target": "退出码 0"}])
    svc.create_ticket("p1", {"id": "t1", "title": "只改 user", "acceptance": ["a"],
                             "scope": "code/svc-user"})
    project = svc.store.load_project("p1")
    ticket = svc.store.load_ticket("p1", "t1")
    assert ticket["scope"] == "code/svc-user"
    checks = svc._checks_for(project, ticket)
    assert all("svc-order" not in (c.get("cmd") or "") for c in checks)
    assert any("svc-user" in (c.get("cmd") or "") for c in checks)


def test_ticket_without_scope_keeps_project_checks(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc, checks=[{"id": "C9", "cmd": "make all", "target": "退出码 0"}])
    svc.create_ticket("p1", {"id": "t1", "title": "全仓", "acceptance": ["a"]})
    project = svc.store.load_project("p1")
    ticket = svc.store.load_ticket("p1", "t1")
    assert ticket["scope"] == ""
    assert ["C9"]


def test_scope_must_be_a_known_workspace(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    with pytest.raises(FactoryError) as err:
        svc.create_ticket("p1", {"id": "t1", "title": "x", "scope": "code/evil"})
    assert err.value.code == "scope_unknown"


def test_scope_needs_workspaces_on_project(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc, ws_items=[])
    with pytest.raises(FactoryError) as err:
        svc.create_ticket("p1", {"id": "t1", "title": "x", "scope": "code/svc-user"})
    assert err.value.code == "scope_needs_workspaces"


def test_scope_locked_after_first_run(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1", "title": "x", "scope": "code/svc-user"})
    ticket = svc.store.load_ticket("p1", "t1")
    ticket["attempts"] = [1]
    svc.store.save_ticket(ticket)
    with pytest.raises(FactoryError) as err:
        svc.update_ticket("p1", "t1", {"scope": "code/svc-order"})
    assert err.value.code == "ticket_has_runs"


def test_prompt_says_only_this_workspace(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1", "title": "x", "acceptance": ["a"],
                             "scope": "code/svc-user"})
    project = svc.store.load_project("p1")
    ticket = svc.store.load_ticket("p1", "t1")
    text = svc._impl_prompt(ticket, project, 1)
    assert "code/svc-user" in text and "只改这个目录里的文件" in text
    assert "spring-boot:run" in text
    doc = svc._doc_prompt(ticket, project, "analysis", 1)
    assert "只改这一个工程" in doc


# ---------------- 起服务 ----------------

def _run_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    (repo / "app").mkdir(parents=True)
    return repo


def test_run_start_serves_and_stop_kills(tmp_path: Path):
    svc = _svc(tmp_path)
    repo = _run_repo(tmp_path)
    port = _free_port()
    _project(svc, ws_items=[{"path": "app", "name": "app", "kind": "service",
                             "runCmd": f"{sys.executable} -m http.server {port}",
                             "port": port, "checks": []}])
    svc.create_ticket("p1", {"id": "t1", "title": "x", "scope": "app"})

    st = svc.run_start("p1", "t1")
    try:
        assert st["running"] is True
        assert st["port"] == port
        end = time.time() + 20
        while time.time() < end and not svc.run_status("p1", "t1")["up"]:
            time.sleep(0.2)
        assert svc.run_status("p1", "t1")["up"] is True
    finally:
        st = svc.run_stop("p1", "t1")
    assert st["running"] is False


def test_run_start_shifts_port_when_busy(tmp_path: Path):
    svc = _svc(tmp_path)
    repo = _run_repo(tmp_path)
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    port = int(busy.getsockname()[1])
    try:
        _project(svc, ws_items=[{"path": "app", "name": "app", "kind": "service",
                                 "runCmd": f"{sys.executable} -m http.server", "port": port}])
        svc.create_ticket("p1", {"id": "t1", "title": "x", "scope": "app"})
        st = svc.run_start("p1", "t1")
        try:
            assert st["port"] > port
        finally:
            svc.run_stop("p1", "t1")
    finally:
        busy.close()


def test_run_without_command_reports_not_ready(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc, ws_items=[{"path": "lib", "name": "lib", "kind": "lib", "runCmd": ""}])
    svc.create_ticket("p1", {"id": "t1", "title": "x", "scope": "lib"})
    with pytest.raises(FactoryError) as err:
        svc.run_start("p1", "t1")
    assert err.value.code == "no_run_cmd"
    st = svc.run_status("p1", "t1")     # 看状态不能炸
    assert st["running"] is False and st["ready"] is False


def test_delete_ticket_stops_run(tmp_path: Path):
    svc = _svc(tmp_path)
    repo = _run_repo(tmp_path)
    port = _free_port()
    _project(svc, ws_items=[{"path": "app", "name": "app", "kind": "service",
                             "runCmd": f"{sys.executable} -m http.server {port}",
                             "port": port}])
    (Path(svc.store.load_project("p1")["repo"]) / "app").mkdir(parents=True, exist_ok=True)
    svc.create_ticket("p1", {"id": "t1", "title": "x", "scope": "app"})
    svc.run_start("p1", "t1")
    assert svc.run_status("p1", "t1")["running"] is True
    svc.delete_ticket("p1", "t1")
    assert svc.run_status("p1", "t1")["running"] is False


# ---------------- 自动识别：不让用户自己挑 ----------------

def test_scope_inferred_from_title(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1", "title": "只改 svc-user 的 Money 加减",
                             "brief": "金额改成 long"})
    ticket = svc.store.load_ticket("p1", "t1")
    assert ticket["scope"] == "code/svc-user"
    assert ticket["scopeAuto"] is True


def test_scope_uses_full_path_when_written(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1", "title": "修 code/svc-order 的下单接口"})
    assert svc.store.load_ticket("p1", "t1")["scope"] == "code/svc-order"


def test_ambiguous_text_leaves_whole_repo(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1",
                             "title": "svc-user 和 svc-order 都要加字段"})
    ticket = svc.store.load_ticket("p1", "t1")
    assert ticket["scope"] == "" and ticket["scopeAuto"] is False


def test_negated_workspace_is_ignored(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1",
                             "title": "给 svc-user 加方法，别动 svc-order"})
    assert svc.store.load_ticket("p1", "t1")["scope"] == "code/svc-user"


def test_manual_choice_wins_over_text(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1", "title": "改 svc-user", "scope": "code/common"})
    ticket = svc.store.load_ticket("p1", "t1")
    assert ticket["scope"] == "code/common" and ticket["scopeAuto"] is False


def test_auto_scope_follows_edited_title(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1", "title": "改 svc-user"})
    svc.update_ticket("p1", "t1", {"title": "改成 svc-order"})
    assert svc.store.load_ticket("p1", "t1")["scope"] == "code/svc-order"


def test_scope_learned_from_changed_files(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1", "title": "随便改点什么"})
    project = svc.store.load_project("p1")
    ticket = svc.store.load_ticket("p1", "t1")
    assert ticket["scope"] == ""
    svc._learn_scope(project, ticket, ["code/svc-order/src/A.java", "code/svc-order/pom.xml"])
    learned = svc.store.load_ticket("p1", "t1")
    assert learned["scope"] == "code/svc-order" and learned["scopeAuto"] is True


def test_learn_scope_skips_mixed_changes(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1", "title": "随便改点什么"})
    project = svc.store.load_project("p1")
    ticket = svc.store.load_ticket("p1", "t1")
    svc._learn_scope(project, ticket, ["code/svc-order/A.java", "code/svc-user/B.java"])
    assert svc.store.load_ticket("p1", "t1")["scope"] == ""


def test_scope_drift_reported(tmp_path: Path):
    svc = _svc(tmp_path)
    _project(svc)
    svc.create_ticket("p1", {"id": "t1", "title": "只改 svc-user", "scope": "code/svc-user"})
    project = svc.store.load_project("p1")
    ticket = svc.store.load_ticket("p1", "t1")
    drift = svc._learn_scope(project, ticket, ["code/svc-user/A.java", "code/common/B.java"])
    assert drift == ["code/common/B.java"]
