"""会话里的 @：目标 / 任务 / 项目 / 工单都能查到。

这个清单要是空的或形状不对，输入框的 @ 菜单就是个摆设；
带 project 时要能列出这个项目的工单，才能接着往下引。
"""
from __future__ import annotations

import subprocess

from flask import Flask

from autoloop.factory.chats import ChatStore
from autoloop.factory.service import FactoryService
from autoloop.factory.web import bp


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.t", *args],
                   check=True, capture_output=True)


def _app(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    svc = FactoryService(tmp_path / "f")
    app = Flask(__name__)
    app.register_blueprint(bp)
    app.extensions["factory_service"] = svc
    app.extensions["factory_chats"] = ChatStore(tmp_path / "chat.sqlite3")
    return app, svc, repo


def test_mentions_lists_projects_and_tickets(tmp_path):
    app, svc, repo = _app(tmp_path)
    svc.create_project({"id": "p1", "name": "演示项目",
                        "repo": str(repo)})
    svc.create_ticket("p1", {"title": "把输入框加上 @ 引用"})

    with app.test_client() as c:
        d = c.get("/factory/api/chat-mentions").get_json()
        assert d["ok"] is True
        assert [p["id"] for p in d["projects"]] == ["p1"]
        assert d["projects"][0]["label"] == "演示项目"
        # 目标/任务允许为空（本机没配），但键必须在，前端按这个键取
        assert isinstance(d["goals"], list) and isinstance(d["tasks"], list)

        d = c.get("/factory/api/chat-mentions?project=p1").get_json()
        assert d["ok"] is True
        assert d["tickets"][0]["label"] == "把输入框加上 @ 引用"
        assert d["tickets"][0]["id"].startswith("t_")

        bad = c.get("/factory/api/chat-mentions?project=missing").get_json()
        assert bad["ok"] is False and bad["tickets"] == []


def test_resolve_internal_refs_to_app_links(tmp_path):
    """@项目 / @工单 这些内部引用要解析成应用内链接，别当成外部连接器。"""
    app, svc, repo = _app(tmp_path)
    svc.create_project({"id": "p1", "name": "演示项目", "repo": str(repo)})
    t = svc.create_ticket("p1", {"title": "把输入框加上 @ 引用"})

    with app.test_client() as c:
        d = c.post("/factory/api/chat-mentions/resolve",
                   json={"refs": ["项目:p1", "工单:" + t["id"]]}).get_json()
        assert d["ok"] is True and d["errors"] == []
        objs = {o["ref"]: o for o in d["objects"]}
        proj = objs["项目:p1"]
        assert proj["connector"] == "internal" and proj["internal"] is True
        assert proj["kind"] == "项目" and proj["label"] == "演示项目"
        assert proj["url"] == "/factory/#/p/p1"
        tick = objs["工单:" + t["id"]]
        assert tick["label"] == "把输入框加上 @ 引用"
        # 只给单号也要能找到所属项目，链接里必须带 pid
        assert tick["url"] == "/factory/#/p/p1/t/" + t["id"]


def test_resolve_unknown_internal_ref_falls_back_to_list(tmp_path):
    """内部对象被删了也别报错：退回到列表页，少一行跳转总比整行变报错强。"""
    app, svc, repo = _app(tmp_path)
    with app.test_client() as c:
        d = c.post("/factory/api/chat-mentions/resolve",
                   json={"refs": ["项目:gone"]}).get_json()
        objs = d["objects"]
        assert len(objs) == 1 and objs[0]["internal"] is True
        assert objs[0]["url"] == "/factory/"
