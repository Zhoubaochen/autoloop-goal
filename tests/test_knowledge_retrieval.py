"""知识检索的回归测试：锁住分流、表头匹配、状态过滤和整体召回率。

跑法：python -m pytest tests/test_knowledge_retrieval.py -q
依赖 work/knowledge/fixtures 下的造数产物（scripts/make_fixtures.py 生成并已入库）。
"""
from __future__ import annotations

import json
import os

import pytest

from autoloop.factory.knowledge import Retriever, route
from autoloop.factory.knowledge.base import cover
from autoloop.factory.knowledge.retrieve import rewrite

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FX = os.path.join(ROOT, "knowledge", "fixtures")


@pytest.fixture(scope="module")
def kb(tmp_path_factory):
    home = str(tmp_path_factory.mktemp("home"))
    return Retriever(home, fixtures=FX)


def test_route_split():
    assert route("知识检索谁负责") == "status"
    assert route("分享链接是怎么作废的") == "define"
    assert route("分享链接签名函数在哪") == "code"
    assert route("刚才那条待办") == "context"


def test_rewrite_strips_question_frame():
    assert "意思" not in rewrite("epoch 是什么意思")
    assert rewrite("epoch 是什么意思").strip() == "epoch"


def test_cover_rejects_scattered_chars():
    """单字都出现但连不成词，不能算命中（阈值附近，只看相对高低）。"""
    scattered = "日 历 是 空 的 白 色 问 题 后 来 定 了 位"
    assert cover("日历空白的问题后来怎么定位的", scattered) <= 0.5
    assert cover("日历空白的问题后来怎么定位的", "日历整页空白，问题已定位") >= 0.8


def test_excel_matches_header_words(kb):
    """「风险」只在表头里，数据行也要能被它检索到。"""
    hits = kb.search("哪些模块风险是高", limit=5)["hits"]
    assert any(h.source == "excel" for h in hits)
    assert any("风险" in (h.snippet or "") or h.meta.get("sheet") for h in hits)


def test_excel_person_question(kb):
    """按人问「手上有什么活」应落到排期表里这个人的行。"""
    hits = kb.search("王博手上有什么活", limit=3)["hits"]
    assert hits and hits[0].source == "excel"
    assert "王博" in hits[0].snippet


def test_issue_state_is_a_filter_not_a_keyword(kb):
    hits = kb.search("哪些 issue 还没关闭", limit=6)["hits"]
    assert len([h for h in hits if h.source == "gitee"]) >= 3


def test_gold_set_recall(kb):
    with open(os.path.join(FX, "goldset.json"), encoding="utf-8") as f:
        items = [g for g in json.load(f)["items"] if g["expect"]]
    hit5 = 0
    for g in items:
        ids = [h.id for h in kb.search(g["q"], limit=5)["hits"]]
        hit5 += any(x in ids for x in g["expect"])
    recall = hit5 / len(items)
    assert recall >= 0.9, "Recall@5 掉到 %.2f，达不到上线门槛" % recall
