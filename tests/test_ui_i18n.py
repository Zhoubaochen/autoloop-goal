"""英文界面兜底替换的回归：只翻文本节点/展示属性，脚本原样，且不重复翻。"""

from __future__ import annotations

import re

import pytest

from autoloop import i18n, ui_i18n

CJK = re.compile("[\u4e00-\u9fff]")


@pytest.fixture()
def en(monkeypatch):
    monkeypatch.setattr(i18n, "_language", "en")
    yield
    monkeypatch.setattr(i18n, "_language", "zh")


def test_translate_text_and_attr(en):
    html = '<div title="工作区"><span>工作区</span><input placeholder="搜索规则或执行编号"></div>'
    out = ui_i18n.apply(html)
    assert "Workspace" in out
    assert "Search rule or run id" in out
    assert not CJK.search(out)


def test_script_and_style_untouched(en):
    html = (
        "<style>.a{color:red}</style>"
        "<script>var x = '工作区'; if (a === '概览') {}</script>"
        "<p>工作区</p>"
    )
    out = ui_i18n.apply(html)
    assert "<style>.a{color:red}</style>" in out
    assert "var x = '工作区'; if (a === '概览') {}" in out
    assert "<p>Workspace</p>" in out


def test_idempotent(en):
    html = "<p>工作区</p><input placeholder='通知'>"
    once = ui_i18n.apply(html)
    twice = ui_i18n.apply(once)
    assert once == twice


def test_unknown_text_kept(en):
    html = "<p>这句没录入文案表</p>"
    assert ui_i18n.apply(html) == html


def test_missing_lists_untranslated(en):
    html = "<p>工作区</p><p>这句没录入文案表</p>"
    hits = ui_i18n.missing(html)
    assert "工作区" not in hits
    assert "这句没录入文案表" in hits


def test_zh_language_is_noop(monkeypatch):
    monkeypatch.setattr(i18n, "_language", "zh")
    html = "<p>工作区</p>"
    assert ui_i18n.apply(html) == html


def test_table_values_have_no_chinese():
    from autoloop.ui_text_en import EN

    bad = [zh for zh, value in EN.items() if CJK.search(value)]
    assert bad == []
