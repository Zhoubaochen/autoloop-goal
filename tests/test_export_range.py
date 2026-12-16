from __future__ import annotations

import re
from datetime import date, datetime, time

from autoloop.exportmd import filter_conversations


def _conv(title, ts):
    return {"title": title, "created_at": ts}


def test_range_same_day_inclusive():
    rows = [
        _conv("导出 A", "2026-12-01T00:00:00"),
        _conv("导出 B", "2026-12-01T23:59:59"),
        _conv("导出 C", "2026-12-02T00:00:00"),
    ]
    out = filter_conversations(rows, start="2026-12-01", end="2026-12-01")
    assert [r["title"] for r in out] == ["导出 A", "导出 B"]


def test_start_only_and_end_only():
    rows = [
        _conv("晨会", "2026-11-30T09:00:00"),
        _conv("周会", "2026-12-02T09:00:00"),
        _conv("复盘", "2026-12-05T09:00:00"),
    ]
    assert [r["title"] for r in filter_conversations(rows, start="2026-12-01")] == ["周会", "复盘"]
    assert [r["title"] for r in filter_conversations(rows, end="2026-12-02")] == ["晨会", "周会"]


def test_title_substring_case_insensitive():
    rows = [_conv("Export Notes", "2026-12-01T10:00:00"), _conv("周会", "2026-12-01T11:00:00")]
    assert [r["title"] for r in filter_conversations(rows, title="EXPORT")] == ["Export Notes"]
    assert [r["title"] for r in filter_conversations(rows, title="")] == ["Export Notes", "周会"]


def test_range_and_title_intersect():
    rows = [
        _conv("导出 A", "2026-11-20T10:00:00"),
        _conv("导出 B", "2026-12-01T10:00:00"),
        _conv("周会", "2026-12-01T11:00:00"),
    ]
    out = filter_conversations(rows, start="2026-12-01", title="导出")
    assert [r["title"] for r in out] == ["导出 B"]


def test_no_match_returns_empty():
    rows = [_conv("周会", "2026-12-01T11:00:00")]
    assert filter_conversations(rows, title="根本不存在") == []


def test_bad_date_raises_value_error():
    import pytest
    with pytest.raises(ValueError):
        filter_conversations([], start="2026-13-01")


def test_filter_does_not_mutate_input():
    rows = [_conv("导出 A", "2026-12-01T10:00:00"), _conv("周会", "2026-12-02T10:00:00")]
    out = filter_conversations(rows, start="2026-12-01")
    assert rows == [_conv("导出 A", "2026-12-01T10:00:00"), _conv("周会", "2026-12-02T10:00:00")]
    assert len(out) == 2
