"""上下文预算：估算、压缩、配置读取。"""
from __future__ import annotations

import json
import time

from autoloop import context_budget as cb


def test_estimate_counts_cjk_per_char():
    assert cb.estimate("中文四个字") == 5
    assert cb.estimate("a" * 400) == 100
    assert cb.estimate("") == 0


def test_compress_keeps_short_prompt_untouched():
    text = "短提示词，别动它。"
    assert cb.compress(text, window=128000, ratio=75) == text


def test_compress_cuts_middle_and_keeps_head_tail():
    head = "头：这是规则，必须留下。\n" + "A" * 3000
    tail = "B" * 3000 + "\n尾：这是这次要干的活，必须留下。"
    body = head + "中间废话" * 40000 + tail
    out = cb.compress(body, window=2000, ratio=50)
    assert len(out) < len(body)
    assert out.startswith("头：这是规则")
    assert out.endswith("必须留下。")
    assert "上下文超了上限" in out


def test_compress_turns_keeps_recent_and_digests_old():
    turns = [{"role": "user" if i % 2 == 0 else "assistant",
              "content": f"第{i}轮说的话"} for i in range(30)]
    kept, digest = cb.compress_turns(turns, keep=12)
    assert len(kept) == 12
    assert kept[0]["content"] == "第18轮说的话"
    assert "更早的 18 轮" in digest
    assert "第0轮说的话" in digest


def test_compress_turns_short_history_untouched():
    turns = [{"role": "user", "content": "一句话"}]
    kept, digest = cb.compress_turns(turns)
    assert kept == turns and digest == ""


def test_window_and_ratio_reads_config_with_bounds(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps(
        {"agentContextWindow": 64000, "agentCompressAt": 60}), encoding="utf-8")
    assert cb.window_and_ratio(tmp_path) == (64000, 60)

    (tmp_path / "config.json").write_text(json.dumps(
        {"agentContextWindow": 1, "agentCompressAt": 300}), encoding="utf-8")
    time.sleep(0.01)
    window, ratio = cb.window_and_ratio(tmp_path)
    assert window == cb.WINDOW_MIN          # 太小夹到下限
    assert ratio == cb.RATIO_MAX            # 超范围夹到 95


def test_window_and_ratio_missing_file_falls_back(tmp_path):
    assert cb.window_and_ratio(tmp_path) == (cb.DEFAULT_WINDOW, cb.DEFAULT_RATIO)


def test_report_flags_over_budget():
    text = "字" * 5000
    rep = cb.report(text, window=4000, ratio=50)
    assert rep["over"] is True
    assert rep["limit"] == 2000
    assert rep["over_by"] == rep["tokens"] - 2000


def test_config_loads_new_fields(tmp_path):
    from autoloop.config import Config

    (tmp_path / "config.json").write_text(json.dumps({
        "agents": {}, "agentContextWindow": 32000, "agentCompressAt": 80,
    }), encoding="utf-8")
    cfg = Config.load(tmp_path / "config.json")
    assert cfg.agent_context_window == 32000
    assert cfg.agent_compress_at == 80
