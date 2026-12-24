"""索引生命周期：重复灌不能重复命中、内容改了就换掉、源里删了就消失、源变了会自己重建。

跑法：python -m pytest tests/test_knowledge_index_lifecycle.py -q
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

import pytest

from autoloop.factory.knowledge import Retriever
from autoloop.factory.knowledge.index import LocalIndex, build, fingerprint


def _write_todos(home: str, todos) -> str:
    p = os.path.join(home, "todos.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"todos": todos}, f, ensure_ascii=False)
    # mtime 精度在部分文件系统上只有 1 秒，显式推一下，指纹才会真的变
    t = time.time() + 2
    os.utime(p, (t, t))
    return p


@pytest.fixture()
def home(tmp_path):
    return str(tmp_path)


def test_add_twice_does_not_duplicate_hits(home):
    idx = LocalIndex(os.path.join(home, "k.sqlite3"))
    for _ in range(3):
        idx.add(id="todo:1", kind="todo", title="发布检查单", body="发布检查单 三条")
    idx.commit()
    hits = idx.search("发布检查单")
    assert len(hits) == 1
    assert idx.stats()["docs"] == 1


def test_add_twice_replaces_body(home):
    idx = LocalIndex(os.path.join(home, "k.sqlite3"))
    idx.add(id="todo:1", kind="todo", title="t", body="alpha specialize")
    idx.add(id="todo:1", kind="todo", title="t", body="omega rotated")
    idx.commit()
    assert not idx.search("alpha")
    assert idx.search("omega")


def test_build_prunes_todos_removed_from_source(home):
    _write_todos(home, [
        {"id": "t1", "title": "写周报", "date": "2026-12-24"},
        {"id": "t2", "title": "合并发布分支", "date": "2026-12-25"},
    ])
    idx = LocalIndex(os.path.join(home, "k.sqlite3"))
    counts = build(idx, home)
    assert counts["todo"] == 2
    assert idx.search("合并发布分支")

    _write_todos(home, [{"id": "t1", "title": "写周报", "date": "2026-12-24"}])
    counts = build(idx, home)
    assert counts["pruned"] == 1
    assert idx.stats()["docs"] == 1
    assert not idx.search("合并发布分支")


def test_build_replaces_changed_content(home):
    _write_todos(home, [{"id": "t1", "title": "写周报", "date": "2026-12-24"}])
    idx = LocalIndex(os.path.join(home, "k.sqlite3"))
    build(idx, home)
    assert idx.search("写周报")

    _write_todos(home, [{"id": "t1", "title": "写月报", "date": "2026-12-24"}])
    build(idx, home)
    assert idx.search("写月报")
    assert not idx.search("写周报")


def test_fingerprint_follows_mtime(home):
    p = _write_todos(home, [{"id": "t1", "title": "a"}])
    fp1 = fingerprint(home)
    _write_todos(home, [{"id": "t1", "title": "a"}, {"id": "t2", "title": "b"}])
    assert fingerprint(home) != fp1
    assert os.path.exists(p)


def test_old_index_db_gets_gen_column(home):
    path = os.path.join(home, "old.sqlite3")
    c = sqlite3.connect(path)
    c.execute("create table doc(id text primary key, kind text, pid text, title text,"
              " body text, ts text, source text, trusted text, url text)")
    c.execute("insert into doc(id,kind,title,body) values('todo:1','todo','legacy zeta','legacy zeta')")
    c.commit()
    c.close()
    idx = LocalIndex(path)  # 打开时就该迁移出 gen 列，不能炸
    cols = {r["name"] for r in idx.conn.execute("pragma table_info(doc)")}
    assert "gen" in cols
    # 老行 gen=0，第一次重建就会被回收
    _write_todos(home, [{"id": "t1", "title": "fresh kappa"}])
    counts = build(idx, home)
    assert counts["pruned"] == 1
    assert not idx.search("zeta")


def test_refresh_rebuilds_in_background(home):
    _write_todos(home, [{"id": "t1", "title": "写周报"}])
    rt = Retriever(home, watch=False)          # 空库，warm 里会建好
    assert rt.stats()["docs"] == 1
    _write_todos(home, [{"id": "t1", "title": "写周报"}, {"id": "t2", "title": "发布复盘"}])
    assert rt.stale() is True
    assert rt.refresh_if_stale() is True
    deadline = time.time() + 5
    while time.time() < deadline and rt.stats()["docs"] != 2:
        time.sleep(0.05)
    assert rt.stats()["docs"] == 2
    assert rt.stale() is False


def test_watcher_refreshes_without_any_query(home):
    """没人问、没人点：后台线程自己发现源变了就重建。"""
    _write_todos(home, [{"id": "t1", "title": "写周报"}])
    rt = Retriever(home, watch=False)
    rt.TICK = 0.1
    rt.QUIET = 0.2
    rt.start_watcher()
    _write_todos(home, [{"id": "t1", "title": "写周报"}, {"id": "t2", "title": "发布复盘"}])
    deadline = time.time() + 6
    while time.time() < deadline and rt.stats()["docs"] != 2:
        time.sleep(0.05)
    assert rt.stats()["docs"] == 2
    assert any(h.id == "todo:t2" for h in rt.search("发布复盘")["hits"])


def test_restart_catches_changes_made_while_down(home):
    _write_todos(home, [{"id": "t1", "title": "写周报"}])
    Retriever(home, watch=False)               # 建好索引，指纹落盘
    _write_todos(home, [{"id": "t1", "title": "写周报"}, {"id": "t2", "title": "发布复盘"}])
    rt2 = Retriever(home, watch=False)         # 模拟重启：warm 里对比盘上指纹，发现变了
    deadline = time.time() + 5
    while time.time() < deadline and rt2.stats()["docs"] != 2:
        time.sleep(0.05)
    assert rt2.stats()["docs"] == 2


def test_phrase_hit_does_not_starve_other_docs(home):
    """整串短语只命中一两条时，也要再按词并一轮。

    真实踩到的场景：问「epoch 作废是立即生效的吗」，wiki 正文写的是「…立即生效的」，
    短语一条都不中；两条会话消息一字不差，于是候选里只剩会话，文档页整批消失。
    """
    idx = LocalIndex(os.path.join(home, "k.sqlite3"))
    idx.add(id="chat:1", kind="chat", title="epoch 作废是立即生效的吗",
            body="epoch 作废是立即生效的吗", source="local")
    idx.add(id="chat:2", kind="chat", title="epoch 作废是立即生效的吗",
            body="epoch 作废是立即生效的吗", source="local")
    idx.add(id="wiki:p001", kind="wiki", title="交付物分享链接",
            body="epoch 作废是立即生效的，老链接当场失效", source="wiki")
    idx.commit()
    ids = [h.id for h in idx.search("epoch 作废是立即生效的吗", limit=8)]
    assert "wiki:p001" in ids, "短语命中了两条会话，文档不该因此被挤掉"


def test_trim_chat_limits_chat_flood():
    from autoloop.factory.knowledge.base import Hit, trim_chat
    hits = [Hit(id="chat:%d" % i, source="local", title="同一个问题 %d" % (i % 2),
                snippet="同一个问题", meta={"kind": "chat"}) for i in range(5)]
    hits.append(Hit(id="wiki:p1", source="wiki", title="文档", meta={"kind": "wiki"}))
    out = trim_chat(hits, keep=2)
    assert sum(1 for h in out if h.meta.get("kind") == "chat") == 2
    assert any(h.id == "wiki:p1" for h in out)
    # 只有会话可给时（纯上下文追问）一条都不裁
    only_chat = [h for h in hits if h.id.startswith("chat:")]
    assert len(trim_chat(only_chat, keep=2)) == len(only_chat)
