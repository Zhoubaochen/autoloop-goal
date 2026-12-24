"""真 HTTP 的 Confluence 适配器：拿本地 mock 当被试，验 401、分页、宏、表格。

跑法：python -m pytest tests/test_confluence_source.py -q
mock 在进程内起一个 werkzeug server（端口 0），不依赖外部进程。
"""
from __future__ import annotations

import os
import sys
import threading

import pytest
from werkzeug.serving import make_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import confluence_mock  # noqa: E402
from autoloop.factory.knowledge.sources import ConfluenceSource, storage_to_text  # noqa: E402

FX = os.path.join(ROOT, "knowledge", "fixtures", "wiki")
TOKEN = "unit-token"


@pytest.fixture(scope="module")
def server():
    app = confluence_mock.create_app(FX, TOKEN)
    srv = make_server("127.0.0.1", 0, app)
    port = srv.socket.getsockname()[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield "http://127.0.0.1:%d/wiki" % port
    srv.shutdown()


def test_macro_and_table_become_text():
    html = ('<p>正文</p>'
            '<ac:structured-macro ac:name="warning"><ac:parameter ac:name="title">注意</ac:parameter>'
            '<ac:rich-text-body><p>宏里的正文</p></ac:rich-text-body></ac:structured-macro>'
            '<ac:structured-macro ac:name="code"><ac:plain-text-body><![CDATA[tar -a -c -f out.zip]]>'
            '</ac:plain-text-body></ac:structured-macro>'
            '<table><tbody><tr><th>字段</th><th>规则</th></tr>'
            '<tr><td>time_end</td><td>必须晚于开始</td></tr></tbody></table>')
    txt = storage_to_text(html)
    assert "注意" in txt                 # 宏标题不能丢
    assert "宏里的正文" in txt            # 宏正文不能丢
    assert "tar -a -c -f out.zip" in txt  # code 宏里的命令要能检索到
    assert "time_end | 必须晚于开始" in txt  # 表格按行摊平，行列关系还在


def test_search_hits_page(server):
    src = ConfluenceSource(server, token=TOKEN)
    hits = src.search("epoch 作废")
    assert hits, "mock 里 p001 就是讲 epoch 作废的"
    assert hits[0].id == "wiki:p001"
    assert hits[0].url.startswith("http")
    assert src.health()["ok"] is True


def test_fetch_returns_macro_and_table_text(server):
    src = ConfluenceSource(server, token=TOKEN)
    body = src.fetch("p001")
    assert "epoch 作废是立即生效的" in body   # warning 宏的标题
    assert "签名作用域" in body              # 表格单元格
    assert "|" in body


def test_bad_token_fails_softly(server):
    src = ConfluenceSource(server, token="wrong")
    assert src.search("epoch") == []         # 不炸，返回空
    assert src.last_error.startswith("HTTP 401")
    assert src.health()["ok"] is False


def test_space_filter_and_paging(server):
    src = ConfluenceSource(server, token=TOKEN, space="PROD")
    hits = src.search("工单状态机", limit=5)
    assert hits and all(h.meta["space"] == "PROD" for h in hits)
    src2 = ConfluenceSource(server, token=TOKEN)
    assert len(src2.search("待办", limit=2)) <= 2


def test_text_search_is_token_or_never_substring(server):
    """text ~ 必须是「分词 + 任一词命中」的 Lucene 语义，不能是整串 substring。

    这条是回归锁：一开始 mock 用 `q in body` 实现，问句里带「哪些/里」就永远
    匹配不到任何页，gold set Recall@5 从 100% 假跌到 63%；改成严格 AND 又会
    被虚词筛掉正确的页（p009 正文只有「记录/审计/路径」，没有「字段」二字）。
    """
    src = ConfluenceSource(server, token=TOKEN)
    hits = src.search("审计里记录哪些字段")
    assert "wiki:p009" in [h.id for h in hits], "p009 正文没有『字段』二字，也必须能召回"

    # 整串 substring 会在这里返回空；分词 OR 至少能捞到沾边的页
    assert confluence_mock._text_match("zip 打包 正斜杠", "zip 打包要用正斜杠") is True
    # 完全无关的问句不该被塞回来
    assert confluence_mock._text_match("火星基地选址", "zip 打包要用正斜杠") is False


def test_describe_gives_title_and_url(server):
    """「看全文」要能给外部源条目补标题和链接：它们不在本地索引里，
    doc 接口只查索引会拿到 title=wiki:p008、url 空，卡片就点不开原文。"""
    src = ConfluenceSource(server, token=TOKEN)
    assert src.fetch("p008")                       # 只取正文
    meta = src.describe("p008")
    assert meta.get("title") and "打包" in meta["title"]
    assert meta["url"].startswith(server) and "/pages/p008" in meta["url"]

    # 没取过正文也能直接问
    fresh = ConfluenceSource(server, token=TOKEN)
    assert fresh.describe("p002")["title"]
    # 错 token 时不炸，只是补不上
    assert ConfluenceSource(server, token="bad").describe("p002") == {}


def test_cql_rejects_unknown_clause():
    with pytest.raises(confluence_mock.CqlError):
        confluence_mock.parse_cql('type = page and creator = "x"')


def test_spaces_scope_limits_cql_and_pages(server):
    """按空间圈范围：只同步白名单里的空间，没配就是整站（谨慎用）。

    上万页的站点上全量拉一遍既慢又占盘，而且大部分空间跟这个团队的问题无关；
    范围必须写在 CQL 里下推给服务端，不能拉回来再在本地过滤（那样流量照付）。
    """
    one = ConfluenceSource(server, token=TOKEN, spaces=["PROD"])
    assert 'space = "PROD"' in one._cql("")
    docs = one.iter_pages(page_size=50)
    assert docs and all(d["pid"] == "PROD" for d in docs), "越界页不该被拉进来"

    two = ConfluenceSource(server, token=TOKEN, spaces=["PROD", "ENG"])
    cql = two._cql("")
    assert 'space in ("PROD", "ENG")' in cql
    spaces = {d["pid"] for d in two.iter_pages(page_size=50)}
    assert spaces == {"PROD", "ENG"}, "白名单里的空间都要拉到"

    # 兼容老配置：只给 space 一个值时等价于 spaces=[space]
    legacy = ConfluenceSource(server, token=TOKEN, space="ENG")
    assert legacy.spaces == ["ENG"] and 'space = "ENG"' in legacy._cql("")


def test_index_body_is_capped_full_text_on_demand(server):
    """进索引的正文要有上限，读原文靠 fetch。

    索引里 4KB 正文不是白给的：实测 1000 页 4KB 正文要 35 MB 索引、写入 67ms/页，
    1 万页就是 350 MB 加十来分钟。找得到不靠全文，读全文走「看全文」。
    """
    src = ConfluenceSource(server, token=TOKEN, space="PROD", body_cap=40)
    docs = src.iter_pages(page_size=50)
    assert docs and all(len(d["body"]) <= 40 for d in docs)
    full = src.fetch(docs[0]["id"].split(":", 1)[1])
    assert len(full) > 40, "索引截断不能影响看全文"

    whole = ConfluenceSource(server, token=TOKEN, space="PROD", body_cap=0)
    assert any(len(d["body"]) > 40 for d in whole.iter_pages(page_size=50))

