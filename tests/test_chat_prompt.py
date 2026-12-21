"""会话提示词：reply 要按 Markdown 排版，代码块不能被解析前弄坏。

这两条错了，页面上的富文本就是白做的：回答照样是一坨纯文字，或者
Agent 贴的 ```python 在解析阶段被剥掉，渲染出来只剩裸代码。
"""
from __future__ import annotations

from autoloop.factory import assistant as A


def test_prompt_asks_for_markdown_reply():
    p = A._prompt("看一下这个报错", "（还没有任何项目）")
    assert "reply 怎么排版" in p
    assert "Markdown" in p
    assert "一两句能说完" in p                     # 短答别硬加标题
    assert "\\n" in p                             # JSON 字符串里换行要转义


def test_plan_keeps_code_fences_inside_reply():
    raw = '```json\n{"action":"none","reply":"这样跑：\\n```python\\nprint(1)\\n```"}\n```'
    plan = A._plan_from(raw)
    assert plan and plan["action"] == "none"
    assert "```python" in plan["reply"] and "print(1)" in plan["reply"]


def test_plan_still_parses_plain_json_with_fence():
    plan = A._plan_from('```json\n{"action":"status","reply":"查一下"}\n```')
    assert plan and plan["action"] == "status"
