"""会话 / 频道可以选工厂项目，选了就用那个项目的目录当 Agent 的工作目录。

用户的拍板：「让用户选，没选用默认 workspace」。所以这里锁三件事——
没绑就落回 workspace；绑了就真的进那个目录；目录不在了要直说，不能偷偷在别处干活。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from autoloop.factory import assistant as A
from autoloop.factory.chats import ChatStore
from autoloop.factory.rooms import RoomStore
from autoloop.factory.service import FactoryError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "autoloop"
TPL = SRC / "templates"


# ---------- 会话侧存储 ----------
def _chats(tmp_path) -> ChatStore:
    return ChatStore(tmp_path / "chat.sqlite3")


def test_chat_remembers_its_project(tmp_path):
    st = _chats(tmp_path)
    chat = st.create(project="p1")
    assert chat["project"] == "p1"
    assert st.get(chat["id"])["project"] == "p1"
    assert st.list()[0]["project"] == "p1", "列表里看不到，左侧就没法标这个会话绑了哪"


def test_chat_project_can_be_cleared(tmp_path):
    st = _chats(tmp_path)
    chat = st.create(project="p1")
    assert st.set_project(chat["id"], "") is True
    assert st.get(chat["id"])["project"] == ""
    st.append(chat["id"], "user", "改绑之后再说话")
    assert st.get(chat["id"])["project"] == "", "挂消息不能把绑定顺手改回去"


def test_set_project_on_unknown_chat_is_false(tmp_path):
    assert _chats(tmp_path).set_project("nope", "p1") is False


# ---------- 频道侧存储 ----------
def _rooms(tmp_path) -> RoomStore:
    return RoomStore(tmp_path / "rooms.sqlite3")


def test_room_keeps_project_and_only_changes_it_when_asked(tmp_path):
    st = _rooms(tmp_path)
    rid = st.create("产品需求", project="p1")["id"]
    assert st.get(rid)["project"] == "p1"
    st.update(rid, "产品需求2")            # 没提 project：不动
    assert st.get(rid)["project"] == "p1"
    st.update(rid, project="")             # 明确传空：解绑
    assert st.get(rid)["project"] == ""


def test_old_room_table_gets_the_column(tmp_path):
    """老库没有 project 列，升级后必须能补上，否则一开页面就报 no such column。"""
    import sqlite3
    db = tmp_path / "rooms.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE rooms (id TEXT PRIMARY KEY, name TEXT, topic TEXT,"
                 " only_at INTEGER, created TEXT, by TEXT)")
    conn.execute("INSERT INTO rooms VALUES ('r1','老频道','',1,'2026-01-01','小周')")
    conn.commit()
    conn.close()
    st = _rooms(tmp_path)
    assert st.get("r1")["project"] == ""
    st.update("r1", project="p1")
    assert st.get("r1")["project"] == "p1"


# ---------- 真干活落在哪 ----------
class _Svc:
    def __init__(self, projects):
        self.projects = projects

    def get_project(self, pid):
        return self.projects.get(pid)


def test_no_project_falls_back_to_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    cwd = A._task_cwd(_Svc({}), "")
    assert Path(cwd) == tmp_path / "workspace"
    assert Path(cwd).is_dir()


def test_project_repo_is_the_working_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir()
    assert A._task_cwd(_Svc({"p1": {"name": "N", "repo": str(repo)}}), "p1") == str(repo)


@pytest.mark.parametrize("repo,code", [
    ("", "project_no_dir"),
    ("__gone__", "project_dir_missing"),
])
def test_broken_binding_says_so_instead_of_working_elsewhere(tmp_path, monkeypatch, repo, code):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    if repo == "__gone__":
        repo = str(tmp_path / "已删掉的目录")
    with pytest.raises(FactoryError) as err:
        A._task_cwd(_Svc({"p1": {"name": "N", "repo": repo}}), "p1")
    assert err.value.code == code


# ---------- 接口与页面 ----------
def test_web_wires_project_through():
    src = (SRC / "factory" / "web.py").read_text(encoding="utf-8")
    assert 'project=str(payload.get("project") or "")' in src, "新建会话/频道要能带项目"
    assert 'if "project" in payload:' in src, "改会话绑定不能要求必须带标题"
    assert "payload.get(\"project\", None) is not None" in src, "流式接口：页面选了就以页面为准"
    assert "chats.set_project(cid, proj)" in src


def test_agent_argv_follows_the_cwd_flag_of_each_cli():
    from autoloop import adapters
    from autoloop.agent import build_argv
    oc = adapters.ADAPTERS["opencode"]
    assert "--dir" in oc.command and "{cwd}" in oc.command

    from autoloop.agent import build_argv
    tmpl = ["icode", "run", "-C", "{cwd}", "-t"]
    assert build_argv(tmpl, "hi", cwd="/tmp/x") == ["icode", "run", "-C", "/tmp/x", "-t", "hi"]
    # cwd 为空时整对去掉，别留个空参数把命令顶坏
    assert build_argv(tmpl, "hi", cwd="") == ["icode", "run", "-t", "hi"]


def test_chat_page_has_the_folder_picker():
    html = (TPL / "chat.html").read_text(encoding="utf-8")
    assert 'id="workDir"' in html and 'id="rmWorkDir"' in html, "会话和频道各要一个下拉"
    assert "function mountWorkDir(" in html
    assert "/factory/api/projects" in html
    assert "project: S.project || ''" in html, "发消息要把选中的项目带上"
    assert "PATCH" in html and "{project: S.project}" in html, "选了要存到这段会话上"
    for word in ["目录：工作区", "目录："]:
        assert word in html


def test_no_leftover_hardcoded_empty_project():
    """前端曾经写死 project: ''，pid 永远是空，Agent 一直在默认工作区里干活。"""
    html = (TPL / "chat.html").read_text(encoding="utf-8")
    assert "project: '', ticket" not in html


def test_run_package_in_sync():
    """模板改了但运行包没同步，用户看到的还是旧页面。"""
    pkg = ROOT.parents[2] / "autoloop-goal-0.22.34" / "autoloop" / "templates" / "chat.html"
    if not pkg.exists():
        pytest.skip("没找到运行包")
    assert pkg.read_text(encoding="utf-8") == (TPL / "chat.html").read_text(encoding="utf-8")
