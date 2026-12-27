"""时间轴接进工厂之后：这条工单碰过的路径，最近发生过什么。

锁四件事：
1. 接口能按工单查出来，返回的是真 git 数据（不是占位）
2. 没传 window 时按路径是不是契约层自动定，契约层退回全史
3. 传了 window 就以人传的为准，并且标出这次不是自动定的
4. 这张单还没改过文件时，说清楚「没得追」，不是抛错误
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from flask import Flask

from autoloop.factory import history
from autoloop.factory.service import FactoryService
from autoloop.factory.web import bp

ROOT = Path(__file__).resolve().parents[1]
GIT = "git"


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    run_env = dict(os.environ)
    run_env.update({
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    })
    if env:
        run_env.update(env)
    out = subprocess.run([GIT, "-C", str(repo), *args], check=True,
                         capture_output=True, text=True, env=run_env)
    return out.stdout


@pytest.fixture()
def repo(tmp_path):
    """一个真仓库：src/app.py 改过两次，api/x.py 只动过一次。"""
    d = tmp_path / "repo"
    d.mkdir()
    _git(d, "init", "-q", "-b", "main")
    (d / "api").mkdir()
    (d / "src").mkdir()
    (d / "src" / "app.py").write_text("a = 1\n", encoding="utf-8")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "0.22.1: 起头", env={"GIT_AUTHOR_DATE": "2026-12-01T10:00:00+08:00",
                                              "GIT_COMMITTER_DATE": "2026-12-01T10:00:00+08:00"})
    (d / "api" / "x.py").write_text("b = 2\n", encoding="utf-8")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "0.22.2: 加接口", env={"GIT_AUTHOR_DATE": "2026-12-02T10:00:00+08:00",
                                              "GIT_COMMITTER_DATE": "2026-12-02T10:00:00+08:00"})
    (d / "src" / "app.py").write_text("a = 3\n", encoding="utf-8")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "0.22.3: 改实现", env={"GIT_AUTHOR_DATE": "2026-12-03T10:00:00+08:00",
                                              "GIT_COMMITTER_DATE": "2026-12-03T10:00:00+08:00"})
    return d


@pytest.fixture()
def app(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    history.clear_cache()
    application = Flask(__name__)
    application.register_blueprint(bp)
    svc = FactoryService(tmp_path / "f")
    svc.create_project({"id": "p1", "name": "p1", "repo": str(repo)})
    ticket = svc.create_ticket("p1", {"title": "改 src/app.py", "brief": "x"})
    application.extensions["factory_service"] = svc
    application.extensions["tid"] = ticket.get("id") or ticket.get("ticket", {}).get("id")
    return application


def _get(app, tid=None, query=""):
    tid = tid or app.extensions["tid"]
    url = f"/factory/api/projects/p1/tickets/{tid}/timeline"
    if query:
        url += "?" + query
    resp = app.test_client().get(url)
    return resp.status_code, json.loads(resp.data.decode("utf-8"))


def test_route_returns_real_git_history(app):
    code, body = _get(app, query="paths=src/app.py")
    assert code == 200, body
    assert body["ok"] is True
    # 首行必须是判断句，不是裸列表
    assert body["text"].splitlines()[0].startswith("近")
    assert "2" in body["text"].splitlines()[0] or "次" in body["text"].splitlines()[0]
    # 这个仓没有 tag，回滚点只能从提交信息里的版本号来
    assert body["rollback"].get("kind") in {"tag", "version", "commit-message", "none"}


def test_contract_path_gets_full_history(app):
    code, body = _get(app, query="paths=api/x.py")
    assert code == 200, body
    # api/ 算契约层：默认不限天数
    assert body["autoWindow"] is True
    assert body["window"] == "all"
    assert body["history"]["days"] is None


def test_explicit_window_wins(app):
    code, body = _get(app, query="paths=src/app.py&window=7")
    assert code == 200, body
    assert body["autoWindow"] is False
    assert body["window"] == "7"
    assert body["history"]["days"] == 7


def test_falls_back_to_last_round_that_changed_files(app, monkeypatch):
    """最后一轮常常是方案/门禁轮，changes 是空的——不能因此说这张单没改过文件。"""
    svc = app.extensions["factory_service"]
    rows = [{"attempt": 1, "changes": ["src/app.py"]},
            {"attempt": 2, "changes": [], "stage": "design"}]
    monkeypatch.setattr(svc.store, "list_attempts", lambda pid, tid: rows)
    out = svc.ticket_timeline("p1", app.extensions["tid"])
    assert out["paths"] == ["src/app.py"]
    assert out["text"].splitlines()[0].startswith("近")


def test_assistant_routes_timeline_questions(app):
    """会话里问「最近改过什么」必须落到 timeline，不能被查状态/跑一轮抢走。"""
    from autoloop.factory.assistant import detect, handle
    for text in ("这单改的文件最近改过什么",
                 "上一个能用的版本是哪个",
                 "这段路径的历史是什么样的"):
        assert detect(text) == "timeline", text
    svc = app.extensions["factory_service"]
    out = handle(svc, "这段文件最近改过什么",
                 pid="p1", actor="local", ticket_id=app.extensions["tid"])
    reply = str(out.get("reply") or "")
    # 这张单没跑过轮次：说清没得追，而不是报错或胡编
    assert "没有可追溯的路径" in reply or "追不了" in reply


def test_assistant_timeline_with_paths(app):
    from autoloop.factory.assistant import _exec
    out = _exec(app.extensions["factory_service"], "timeline",
                "src/app.py 最近改过什么", {"paths": ["src/app.py"]},
                "p1", "local")
    assert "近" in str(out.get("reply") or "")

    code, body = _get(app)
    assert code == 200, body
    assert body["paths"] == []
    assert "没有可追溯的路径" in body["text"]
