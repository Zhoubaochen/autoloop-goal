"""when.match：进规则前的确定性过滤。

为什么要这层：把「只处理 P0/P1」写在 prompt 里，是让模型每次自己读懂——
判错了没人知道，而且不匹配的事件也要白跑一轮 agent。写成 match 就在入口判完。
之所以还要断言「原因」非空：过滤必须可解释，否则人就看不见它挡掉了什么。
"""
from __future__ import annotations

import pytest

from autoloop.config import Rule, When, _rule_match
from autoloop.protocol import Event


def _rule(**match) -> Rule:
    # 走真实加载路径的归一（_rule_match）：值必须是列表，否则 verdict 里会按
    # 字符串逐字符迭代，测出来的行为线上永远不会出现。
    return Rule(name="告警入台账", to="agent", prompt="p",
                when=When(sources=["http"], types=["ops.alert"],
                          match=_rule_match("告警入台账", match)))


def _event(level: str = "P0", **data) -> Event:
    payload = {"级别": level, **data}
    return Event(type="ops.alert", source="http", object="gw-2", data=payload)


def test_match_hit_lets_event_through():
    ok, why = _rule(**{"data.级别": ["P0", "P1"]}).verdict(_event("P1"))
    assert ok is True and why == ""


def test_match_miss_blocks_with_explained_reason():
    ok, why = _rule(**{"data.级别": ["P0", "P1"]}).verdict(_event("P2"))
    assert ok is False
    # 原因要写清「要求什么、这次是什么」，否则人无法判断它是不是判错了
    assert "级别" in why and "P2" in why and "P0" in why


def test_match_missing_field_is_blocked_and_says_so():
    ev = Event(type="ops.alert", source="http", object="gw-2", data={})
    ok, why = _rule(**{"data.级别": ["P0"]}).verdict(ev)
    assert ok is False and "没有" in why


def test_match_accepts_bare_field_name():
    """人一般写「级别」而不是「data.级别」，两种都得认。"""
    ok, _ = _rule(**{"级别": ["P0"]}).verdict(_event("P0"))
    assert ok is True


def test_match_supports_nested_path_and_glob():
    ev = Event(type="ops.alert", source="http", object="gw-2",
               data={"source": {"svc": "payment-api"}})
    assert _rule(**{"data.source.svc": ["payment-*"]}).verdict(ev)[0] is True
    assert _rule(**{"data.source.svc": ["order-*"]}).verdict(ev)[0] is False


def test_match_on_object_and_type():
    ev = _event("P0")
    assert _rule(object="gw-*").verdict(ev)[0] is True
    assert _rule(type="ops.alert").verdict(ev)[0] is True
    assert _rule(type="crm.inquiry").verdict(ev)[0] is False


def test_no_match_means_no_extra_filter():
    """没写 match 就是不过滤，配置写错的地方不能凭空挡事件。"""
    ok, why = _rule().verdict(_event("P9"))
    assert ok is True and why == ""


def test_rule_match_rejects_bad_shape():
    with pytest.raises(ValueError):
        _rule_match("坏规则", ["data.级别"])      # 应该是对象
