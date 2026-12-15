"""检查行必须带上单位与护栏条件，否则编辑一次目标就会把这两个字段抹掉。"""
import re
from pathlib import Path

from autoloop.goal_v3.store import GoalStore

TPL = Path(__file__).resolve().parents[1] / "autoloop" / "templates" / "goal_v3.html"


def test_normalise_keeps_unit_and_guardrail():
    out = GoalStore.normalise_checks([{
        "id": "C2", "type": "metric", "cmd": "echo 10.4", "target": "<= 9",
        "description": "日均 ERROR", "dependsOn": [],
        "unit": "条/天", "guardrail": "不许把告警阈值调宽",
    }])
    assert out[0]["unit"] == "条/天"
    assert out[0]["guardrail"] == "不许把告警阈值调宽"


def test_normalise_drops_overlong():
    out = GoalStore.normalise_checks([{
        "id": "C1", "type": "metric", "cmd": "echo 1", "target": "<= 1",
        "unit": "u" * 30, "guardrail": "g" * 400,
    }])
    assert len(out[0]["unit"]) == 12
    assert len(out[0]["guardrail"]) == 300


def test_form_row_has_unit_and_guardrail_inputs():
    src = TPL.read_text(encoding="utf-8")
    assert 'aria-label="单位"' in src
    assert 'aria-label="护栏条件"' in src
    # 表单提交必须带上这两个键
    body = re.search(r"function collectChecks\(\).*?\n\}", src, re.S).group(0)
    assert "unit:" in body and "guardrail:" in body


def test_detail_table_shows_guardrail():
    src = TPL.read_text(encoding="utf-8")
    assert "<th>护栏条件</th>" in src
