"""外部源进索引：按源分代、增量覆盖不见新代、别源不受牵连、千级页面翻页、同步后不再现查。

跑法：python -m pytest tests/test_knowledge_external_index.py -q

这几条锁的是「wiki 上千页」这个前提下的行为：
- 全量同步一次几十秒，之后只能增量（write_docs），不能每次都整源换代；
- 但换代回收必须只回收自己那一源，否则本地几百条会话会跟着 wiki 一起被清；
- 同步过的源不能再在提问路径上打 HTTP，否则真源一挂就问不出东西。
"""
from __future__ import annotations

import os
import sys
import threading
import time

import pytest
from werkzeug.serving import make_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import confluence_mock  # noqa: E402
from autoloop.factory.knowledge import Retriever  # noqa: E402
from autoloop.factory.knowledge.index import LocalIndex, replace_source, write_docs  # noqa: E402

FX = os.path.join(ROOT, "knowledge", "fixtures", "wiki")
TOKEN = "unit-token"


@pytest.fixture()
def idx(tmp_path):
    return LocalIndex(os.path.join(str(tmp_path), "k.sqlite3"))


@pytest.fixture(scope="module")
def server():
    app = confluence_mock.create_app(FX, TOKEN)
    srv = make_server("127.0.0.1", 0, app)
    port = srv.socket.getsockname()[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d/wiki" % port
    srv.shutdown()


def _doc(did, title, body):
    return {"id": did, "kind": "wiki", "title": title, "body": body,
            "url": "http://x/" + did}


def test_write_docs_is_incremental_and_keeps_gen(idx):
    """增量只动这一条：条数不变、内容换新、同源其它行不换代。"""
    res = replace_source(idx, [_doc("wiki:a", "alpha", "alpha one"),
                              _doc("wiki:b", "beta", "beta one")], "wiki")
    assert res["docs"] == 2 and res["gen"] >= 1

    n = write_docs(idx, [_doc("wiki:a", "alpha", "alpha two")], "wiki")
    assert n == 1
    assert idx.count_source("wiki") == 2          # 没有多出一条
    assert idx.search("two"), "改过的正文要能查到"
    assert idx.count_source("wiki") == 2, "改一条不该多出一条"
    assert idx.search("beta"), "没改的行要还在"


def test_replace_source_prunes_only_its_own_source(idx):
    """整源换代只回收这一源：本地会话不能被 wiki 换代带走。"""
    idx.add(id="chat:1", kind="chat", title="聊过", body="聊过分享链接")
    idx.commit()
    replace_source(idx, [_doc("wiki:a", "alpha", "alpha"), _doc("wiki:b", "beta", "beta")], "wiki")
    replace_source(idx, [_doc("wiki:a", "alpha", "alpha v2")], "wiki")
    assert idx.count_source("wiki") == 1
    assert idx.count_source("local") == 1
    assert idx.search("分享链接"), "本地行必须活着"


def test_delete_source_drops_only_that_source(idx):
    idx.add(id="chat:1", kind="chat", title="聊过", body="聊过分享链接")
    idx.commit()
    replace_source(idx, [_doc("wiki:a", "alpha", "alpha")], "wiki")
    assert idx.delete_source("wiki") == 1
    assert idx.count_source("wiki") == 0
    assert idx.search("分享链接")


def test_iter_pages_walks_every_page(server):
    """千级页面靠 /content/search 翻页拿全量，不能只取第一页。"""
    from autoloop.factory.knowledge.sources import ConfluenceSource
    src = ConfluenceSource(server, token=TOKEN)
    docs = src.iter_pages(page_size=3)
    ids = [d["id"] for d in docs]
    assert len(ids) == 10 and len(set(ids)) == 10
    assert all(d["body"] and d["url"] for d in docs)
    # 保险丝：翻页死循环时不能把线程钉死
    capped = src.iter_pages(page_size=3, max_pages=1)
    assert len(capped) <= 3 and "上限" in src.last_error


def test_iter_pages_since_only_returns_changed(server):
    from autoloop.factory.knowledge.sources import ConfluenceSource
    src = ConfluenceSource(server, token=TOKEN)
    assert src.iter_pages(since="2099-01-01") == []
    assert len(src.iter_pages(since="2000-01-01")) == 10


class _FakeWiki:
    """假外部源：有 iter_pages（说明它可索引），也能记被实时查了几次。"""

    def __init__(self):
        self.live = 0

    def iter_pages(self, since="", page_size=100, max_pages=0):
        return [{"id": "wiki:p1", "kind": "wiki", "title": "epoch 作废",
                 "body": "epoch 作废是立即生效的", "url": "http://w/p1"}]

    def search(self, q, limit=8, since="", min_cover=0.5):
        self.live += 1
        return []

    def describe(self, ext_id):
        return {}

    def health(self):
        return {"ok": True}


def test_synced_source_is_not_queried_live(tmp_path):
    rt = Retriever(str(tmp_path), watch=False)
    fake = _FakeWiki()
    rt.sources["wiki"] = fake
    res = rt.sync_external()
    assert res["wiki"]["docs"] == 1 and res["wiki"]["first"] is True
    assert rt.synced("wiki")
    assert rt.index.count_source("wiki") == 1

    got = rt.search("epoch 作废")
    assert fake.live == 0, "已索引的源不该再在提问路径上打外部接口"
    assert any(h.id == "wiki:p1" for h in got["hits"]), "索引里的 wiki 页要能被召回"

    # 增量第二轮：不换代，还是那一条
    again = rt.sync_external()
    assert again["wiki"]["first"] is False
    assert rt.index.count_source("wiki") == 1


def test_search_dedupes_same_id(tmp_path):
    rt = Retriever(str(tmp_path), watch=False)
    rt.sources["wiki"] = _FakeWiki()
    rt.sync_external()
    rt.sources["wiki"].search = lambda q, limit=8, since="", min_cover=0.5: []
    got = rt.search("epoch 作废")
    ids = [h.id for h in got["hits"]]
    assert len(ids) == len(set(ids))


class _SlowWiki:
    """慢源：两条线程同时同步时，故意让第一轮还没写完就被第二轮进来。"""

    def __init__(self, n=30):
        self.n = n

    def iter_pages(self, since="", page_size=100, max_pages=0):
        time.sleep(0.05)
        return [{"id": "wiki:p%02d" % i, "kind": "wiki", "title": "页 %d" % i,
                 "body": "第 %d 页 正文" % i, "url": "http://w/p%d" % i}
                for i in range(self.n)]

    def search(self, q, limit=8, since="", min_cover=0.5):
        return []

    def describe(self, ext_id):
        return {}

    def health(self):
        return {"ok": True}


def test_concurrent_sync_does_not_lose_rows(tmp_path):
    """启动时后台会同步一次，用户此时点「重建」又同步一次。

    两轮 replace_source 交错时，后一轮的 drop_older 会把前一轮刚写的整代删掉，
    千级 wiki 会凭空少掉一两百页（实测 1200 页只剩 1056）。同步必须串行。
    """
    rt = Retriever(str(tmp_path), watch=False)
    rt.sources["wiki"] = _SlowWiki(30)
    out = []
    th = threading.Thread(target=lambda: out.append(rt.sync_external(force=True)))
    th.start()
    out.append(rt.sync_external(force=True))
    th.join(10)
    assert len(out) == 2
    assert rt.index.count_source("wiki") == 30
