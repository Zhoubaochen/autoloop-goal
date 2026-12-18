"""对话由谁理解：必须是下拉可选，且只列真正的对话 Agent。

历史坑：对话一直是「chat-agent」一个写死的名字，配置里被填成 opencode，
用户既不知道自己能换，也不知道现在是谁在答。
"""
from __future__ import annotations

import inspect
from pathlib import Path

from autoloop.factory import assistant as assistant_mod

TPL_DIR = Path(__file__).resolve().parents[1] / "autoloop" / "templates"


def _factory_html() -> str:
    return (TPL_DIR / "factory.html").read_text(encoding="utf-8")


def test_factory_page_has_agent_picker():
    html = _factory_html()
    assert 'id="chatAgent"' in html
    assert "function chatPickAgent(" in html
    assert "/factory/api/chat-agents" in html
    # 选过的要记住，刷新页面不回到默认
    assert "autoloop.chatAgent" in html


def test_chat_send_passes_agent():
    html = _factory_html()
    # 0.22.44 起首页也走流式接口，找那一段调用
    assert "streamAssistant({" in html
    seg = html.split("streamAssistant({", 1)[1].split("},ev=>", 1)[0]
    assert "agent:" in seg, "对话请求没带上 agent，后端只能按老逻辑自己猜"
    assert "S.chatAgentDefault" in seg, "没选过时要跟随配置里的默认 Agent"


def test_chat_page_has_agent_picker():
    html = (TPL_DIR / "chat.html").read_text(encoding="utf-8")
    assert 'id="chatAgent"' in html
    assert "/factory/api/chat-agents" in html
    assert "agent: agentValue()" in html


def _src(rel: str) -> str:
    """读源码文本：inspect.getsource 在整套跑时会被别处的同名模块干扰。"""
    return (Path(__file__).resolve().parents[1] / "autoloop" / "factory" / rel).read_text(encoding="utf-8")


def test_chat_agents_api_lists_only_chat_agents():
    src = _src("web.py")
    assert 'if (v or {}).get("chat") is True' in src, "下拉里会混进 form-check、factory-writer 这种流水线专用 Agent"
    assert '"labelEn"' in src


def test_assistant_rejects_unknown_agent():
    sig = inspect.signature(assistant_mod.ask_agent)
    assert "agent" in sig.parameters
    for fn in (assistant_mod.handle, assistant_mod._ask_guarded, assistant_mod._fix_project_id):
        assert "agent" in inspect.signature(fn).parameters, fn.__name__
    src = _src("assistant.py")
    assert "agent_unknown" in src


def test_handle_passes_agent_down():
    src = _src("assistant.py")
    assert "_fix_project_id(svc, plan, raw, pid, ticket_id, actor, agent=agent" in src

def test_loose_json_from_command_agents():
    """opencode 这类 CLI 会吐 {action:status,reply:ok}（键值都没引号）。"""
    plan = assistant_mod._plan_from("> build · deepseek\n{action:status,reply:ok}")
    assert plan is not None and plan["action"] == "status"
    assert "ok" in str(plan.get("reply") or "")


def test_strict_json_still_wins():
    plan = assistant_mod._plan_from('说明一下\n{"action":"status","reply":"ok"}')
    assert plan == {"action": "status", "reply": "ok"}
