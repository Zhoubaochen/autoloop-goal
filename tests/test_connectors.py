"""连接器：配置存盘、令牌打码、引用解析、检索降级。

这些点错了，界面上就是「配了但用不了」或者「令牌明文露出来」，
所以在没有网络的测试里把存储和解析都锁住，网络部分用假的 http 顶上。
"""
from __future__ import annotations

import json

import pytest

from autoloop import connectors as c


def _gitee():
    """连接器已经是插件：改内部函数得按插件模块改。"""
    return c.plugins()["gitee"].module


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    c.clear_cache()          # 缓存是进程级的，上一个用例的假数据别漏到下一个
    return tmp_path


def test_create_lists_and_masks_token(home):
    item = c.save_connector({"name": "Gitee 主仓", "type": "gitee",
                             "defaultRepo": "autoloop_goal/autoloop",
                             "token": "abcdef12345678"})
    assert item["id"] == "gitee"
    assert item["hasSecret"] is True
    assert item["secretHint"].endswith("5678")
    assert "token" not in item
    # 明文只落在 secret.json，权限尽量收紧
    raw = json.loads((home / "connectors" / "gitee" / "secret.json").read_text(encoding="utf-8"))
    assert raw["token"] == "abcdef12345678"
    assert json.loads((home / "connectors" / "gitee" / "connector.json").read_text(encoding="utf-8"))[
        "defaultRepo"] == "autoloop_goal/autoloop"
    # 列表里也不许出现明文
    assert "abcdef12345678" not in json.dumps(c.list_connectors(), ensure_ascii=False)


def test_ids_unique_and_update_keeps_secret(home):
    c.save_connector({"name": "主仓", "type": "gitee"})
    second = c.save_connector({"name": "主仓", "type": "gitee"})
    assert second["id"] == "gitee2"
    c.save_connector({"id": "gitee", "name": "主仓", "type": "gitee", "token": "tok-123456"}, "gitee")
    again = c.save_connector({"name": "改名了"}, "gitee")
    assert again["name"] == "改名了"
    assert again["hasSecret"] is True          # 没给新令牌就保留旧的
    c.save_connector({"clearSecret": True}, "gitee")
    assert c.get_connector("gitee")["hasSecret"] is False


def test_unknown_type_rejected(home):
    with pytest.raises(c.ConnectorError) as err:
        c.save_connector({"name": "x", "type": "nope"})
    assert err.value.code == "connector_type_unknown"


def test_kinds_follow_config(home):
    c.save_connector({"name": "主仓", "type": "gitee", "kinds": ["i"]})
    kinds = c.kinds_of(c.get_connector("gitee", with_secret=True))
    assert [k["id"] for k in kinds] == ["i"]


def test_resolve_refs_reports_bad_refs(home, monkeypatch):
    c.save_connector({"name": "主仓", "type": "gitee", "defaultRepo": "o/r"})

    class Fake(c.ConnectorError):
        pass

    def fake_resolve(ref, refresh=False):
        if ref.endswith("NOPE"):
            raise c.ConnectorError("connector_not_found", "对象或地址不存在（HTTP 404）",
                                   "检查地址、仓库名、编号", 404)
        return c.make_ref("gitee", "i", "IL4HO7", label="#IL4HO7 连接器",
                          desc="open", url="https://gitee.com/o/r/issues/IL4HO7",
                          params={"repo": "o/r", "number": "IL4HO7"})

    monkeypatch.setattr(c, "resolve_ref", fake_resolve)
    out = c.resolve_refs(["gitee:i:IL4HO7", "gitee:i:NOPE"])
    assert [o["key"] for o in out["objects"]] == ["IL4HO7"]
    assert out["errors"][0]["error"] == "connector_not_found"


def test_find_refs_only_known_connectors(home):
    c.save_connector({"name": "主仓", "type": "gitee"})
    text = "@gitee:i:IL4HO7 和 @gitee:p:o/r 还有 @nope:i:X"
    assert c.find_refs(text) == ["gitee:i:IL4HO7", "gitee:p:o/r"]


def test_search_without_repo_says_what_to_fix(home):
    c.save_connector({"name": "主仓", "type": "gitee"})
    with pytest.raises(c.ConnectorError) as err:
        c.search_objects("gitee", "i", "")
    assert err.value.code == "connector_need_repo"
    assert err.value.hint


def test_search_maps_gitee_issue_to_object(home, monkeypatch):
    c.save_connector({"name": "主仓", "type": "gitee", "defaultRepo": "o/r"})
    payload = [{"number": "IL4HO7", "title": "连接器", "state": "open",
                "assignee": {"login": "zhou"}, "updated_at": "2026-12-20T10:00:00+08:00",
                "html_url": "https://gitee.com/o/r/issues/IL4HO7"},
               {"number": "PR1", "title": "pr", "pull_request": {"id": 1}}]
    monkeypatch.setattr(_gitee(), "_api", lambda cfg, path, params=None, token=None: (payload, {}))
    rows = c.search_objects("gitee", "i", "")
    assert len(rows) == 1                      # PR 不算 issue
    obj = rows[0]
    assert obj["ref"] == "gitee:i:IL4HO7"
    assert obj["desc"].startswith("open · zhou")
    assert obj["params"] == {"repo": "o/r", "number": "IL4HO7"}


def test_probe_reports_steps_and_skips(home, monkeypatch):
    c.save_connector({"name": "主仓", "type": "gitee"})

    def boom(cfg, path, params=None, token=None):
        raise c.ConnectorError("connector_unreachable", "连不上：URLError", "检查网络或代理")

    monkeypatch.setattr(_gitee(), "_api", boom)
    result = c.probe_connector("gitee")
    assert result["ok"] is False
    assert result["steps"][0]["ok"] is False
    assert result["steps"][1]["ok"] is None    # 连不上就别再假装跑过认证
    assert result["steps"][1]["detail"] == "未执行"
    saved = c.get_connector("gitee")
    assert saved["lastProbe"]["ok"] is False


def test_detail_returns_body_and_comments(home, monkeypatch):
    c.save_connector({"name": "主仓", "type": "gitee", "defaultRepo": "o/r"})
    issue = {"number": "IL4I3Y", "title": "[功能建议] 加文件树", "state": "open",
             "body": "现在看不到改了哪些文件，希望页面上能看目录树。",
             "labels": [{"name": "enhancement"}],
             "html_url": "https://gitee.com/o/r/issues/IL4I3Y"}
    comments = [{"user": {"login": "zhou"}, "created_at": "2026-12-20T10:00:00+08:00",
                 "body": "第一版不做编辑"}]

    def fake(cfg, path, params=None, token=None):
        return (comments if path.endswith("/comments") else issue), {}

    monkeypatch.setattr(_gitee(), "_api", fake)
    det = c.detail_ref("gitee:i:IL4I3Y", with_comments=True)
    assert "目录树" in det["body"]
    assert det["labels"] == ["enhancement"]
    assert det["comments"][0]["user"] == "zhou"


def test_context_lines_carry_body_so_agent_need_not_guess(home, monkeypatch):
    """mode=body 时引用现场必须带正文：只给标题，Agent 只能回「我这只有标题」。"""
    (home / "config.json").write_text(
        json.dumps({"connectorCtx": {"mode": "body"}}), encoding="utf-8")
    c.save_connector({"name": "主仓", "type": "gitee", "defaultRepo": "o/r"})
    issue = {"number": "IL4I3Y", "title": "加文件树", "state": "open",
             "body": "希望直接在页面看到 git 目录和 diff", "labels": [],
             "html_url": "https://gitee.com/o/r/issues/IL4I3Y"}
    monkeypatch.setattr(_gitee(), "_api", lambda cfg, path, params=None, token=None: (issue, {}))
    lines = c.context_lines("看下 @gitee:i:IL4I3Y 说了啥")
    joined = "\n".join(lines)
    assert "希望直接在页面看到 git 目录和 diff" in joined
    assert "autoloop.cli connector get" in joined


def test_context_lines_default_is_id_only(home, monkeypatch):
    """默认 list 档：一次正文接口都不打，只给身份证 + 怎么自己取。"""
    c.save_connector({"name": "主仓", "type": "gitee", "defaultRepo": "o/r"})
    issue = {"number": "IL4I3Y", "title": "加文件树", "state": "open",
             "body": "希望直接在页面看到 git 目录和 diff", "labels": [],
             "html_url": "https://gitee.com/o/r/issues/IL4I3Y"}
    calls = []

    def fake(cfg, path, params=None, token=None):
        calls.append(path)
        return (issue, {})

    monkeypatch.setattr(_gitee(), "_api", fake)
    joined = "\n".join(c.context_lines("看下 @gitee:i:IL4I3Y 说了啥"))
    assert "「#IL4I3Y 加文件树」" in joined                # 标题还在，模型认得出是什么
    assert "希望直接在页面看到 git 目录和 diff" not in joined  # 正文没进上下文
    assert not any("/issues/IL4I3Y" == p.rstrip("/") for p in calls)  # 也没去取正文
    assert "connector get" in joined
    # 一条引用 + 一行 skill 指针（`connector skill` 命令 + 凭据变量名），仍是几百字的量级
    assert "connector skill" in joined
    assert len(joined) < 500


def test_context_lines_never_dump_a_long_body(home, monkeypatch):
    """长正文（wiki 页、长 Issue）不许整篇进上下文：只给长度和怎么自己取。"""
    (home / "config.json").write_text(
        json.dumps({"connectorCtx": {"mode": "body"}}), encoding="utf-8")
    c.save_connector({"name": "主仓", "type": "gitee", "defaultRepo": "o/r"})
    long_body = "这是一段很长的正文。" * 300          # 3000 字
    issue = {"number": "IL4I3Y", "title": "长文", "state": "open", "body": long_body,
             "labels": [], "html_url": "https://gitee.com/o/r/issues/IL4I3Y"}
    monkeypatch.setattr(_gitee(), "_api", lambda cfg, path, params=None, token=None: (issue, {}))
    joined = "\n".join(c.context_lines("@gitee:i:IL4I3Y 总结一下"))

    assert "这是一段很长的正文。这是一段很长" not in joined     # 正文一个字都没塞进去
    assert "长没放进上下文" in joined
    assert "connector get gitee:i:IL4I3Y" in joined             # 告诉 Agent 自己去取
    assert len(joined) < 600                                    # 整段现场仍然很小


def test_context_lines_skip_body_it_already_gave(home, monkeypatch):
    """同一句里的同一引用第二次出现，正文不再重复占预算。"""
    (home / "config.json").write_text(
        json.dumps({"connectorCtx": {"mode": "body"}}), encoding="utf-8")
    c.save_connector({"name": "主仓", "type": "gitee", "defaultRepo": "o/r"})
    issue = {"number": "IL4I3Y", "title": "加文件树", "state": "open",
             "body": "正文在这里", "labels": [],
             "html_url": "https://gitee.com/o/r/issues/IL4I3Y"}
    monkeypatch.setattr(_gitee(), "_api", lambda cfg, path, params=None, token=None: (issue, {}))
    first = "\n".join(c.context_lines("@gitee:i:IL4I3Y 看看"))
    second = "\n".join(c.context_lines("@gitee:i:IL4I3Y 再看看"))
    assert "正文在这里" in first
    assert "正文在这里" not in second
    assert "之前给过" in second


def test_context_lines_budget_is_configurable(home, monkeypatch):
    """引用一多就按总字数收口：放不下的只留 id，逼 Agent 自己去取。"""
    (home / "config.json").write_text(
        json.dumps({"connectorCtx": {"mode": "body", "chars": 220, "bodyChars": 60}}),
        encoding="utf-8")
    c.save_connector({"name": "主仓", "type": "gitee", "defaultRepo": "o/r"})

    def fake(cfg, path, params=None, token=None):
        num = path.rstrip("/").split("/")[-1]
        return ({"number": num, "title": "第 " + num + " 条", "state": "open",
                 "body": "正文" * 40, "labels": ["bug", "p0"],
                 "html_url": "https://gitee.com/o/r/issues/" + num}, {})

    monkeypatch.setattr(_gitee(), "_api", fake)
    joined = "\n".join(c.context_lines("@gitee:i:1 @gitee:i:2 @gitee:i:3"))
    assert "只留 id" in joined
    assert len(joined) < 700


# ---------------------------------------------------------------- SQLite
#
# 拿真库做，不用假连接：只读、取表、取行数、写被拒，这几条必须是真的。

def _make_db(path):
    import sqlite3
    conn = sqlite3.connect(str(path))
    conn.execute("create table notes(id integer primary key, title text, body text)")
    conn.executemany("insert into notes(title, body) values(?, ?)",
                     [("一", "第一条"), ("二", "第二条"), ("三", None)])
    conn.execute("create table tags(name text)")
    conn.commit()
    conn.close()
    return path


def test_sqlite_probe_search_resolve_detail(home):
    db = _make_db(home / "proj.db")
    item = c.save_connector({"name": "本项目库", "type": "sqlite", "baseUrl": str(db)})
    assert item["auth"] == "none"

    steps = c.probe_connector(item["id"])["steps"]
    assert all(s["ok"] is not False for s in steps), steps
    by = {s["key"]: s for s in steps}
    assert by["read"]["ok"] is True and "2 张表" in by["read"]["detail"]
    assert by["write"]["ok"] is True          # 写入被拒才算过

    refs = c.search_objects(item["id"], "t", "", 20)
    assert {r["key"] for r in refs} == {"notes", "tags"}
    assert [r for r in refs if r["key"] == "notes"][0]["desc"] == "3 行"

    one = c.resolve_ref(f"{item['id']}:t:notes")
    assert one["label"] == "notes"
    assert "3 行" in one["desc"] and "3 列" in one["desc"]
    assert one["params"]["columns"] == ["id", "title", "body"]

    det = c.detail_ref(f"{item['id']}:t:notes")
    assert "create table notes" in det["body"].lower()
    assert "title=一" in det["body"]
    assert "body=NULL" in det["body"]


def test_sqlite_is_read_only_and_missing_table_fails(home):
    db = _make_db(home / "proj.db")
    item = c.save_connector({"name": "库", "type": "sqlite", "baseUrl": str(db)})

    with pytest.raises(c.ConnectorError) as err:
        c.resolve_ref(f"{item['id']}:t:根本没有")
    assert err.value.code == "connector_not_found"

    # 写语句也进不去：连接是 mode=ro
    with pytest.raises(Exception):
        conn = c._sqlite_open(c.get_connector(item["id"], with_secret=True))
        try:
            conn.execute("insert into tags values('x')")
        finally:
            conn.close()


def test_sqlite_empty_path_and_missing_file(home):
    item = c.save_connector({"name": "空", "type": "sqlite"})
    with pytest.raises(c.ConnectorError) as err:
        c.search_objects(item["id"], "t", "", 10)
    assert err.value.code == "connector_path_empty"

    ghost = c.save_connector({"name": "鬼", "type": "sqlite", "baseUrl": str(home / "no.db")})
    with pytest.raises(c.ConnectorError) as err:
        c.search_objects(ghost["id"], "t", "", 10)
    assert err.value.code == "connector_not_found"


def test_unknown_connector_in_ref_gets_told_instead_of_silence(home):
    """@conf:p:101 这种把**类型名**当实例 id 写的引用，以前被无声丢掉。"""
    c.save_connector({"name": "Gitee 主仓", "type": "gitee"})
    assert c.find_refs("@conf:p:101 看这个页面") == []
    assert c.unknown_refs("@conf:p:101 看这个页面") == ["conf"]
    lines = c.context_lines("@conf:p:101 看这个页面")
    assert len(lines) == 1
    assert "conf" in lines[0] and "实例 id" in lines[0]
    # 认得的 id 不进 unknown；纯文本也不报
    assert c.unknown_refs("@gitee:i:IL4HO7") == []
    assert c.unknown_refs("没有引用的一句话") == []
    assert c.context_lines("没有引用的一句话") == []
