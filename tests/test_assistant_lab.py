"""会话里的目标和自动化：认动作、翻 cron、增删开关都要真的落到数据上。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from autoloop.factory import assistant, lab


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    (tmp_path / "rules.json").write_text(json.dumps({"rules": [
        {"name": "daily-check", "when": {"cron": "0 9 * * *", "manual": True},
         "to": "agent", "prompt": "检查构建", "enabled": True},
        {"name": "off-rule", "when": {"manual": True}, "to": "agent",
         "prompt": "手动那条", "enabled": False},
    ]}, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def test_detect_routes_to_goals_and_rules():
    cases = {
        "现在目标都有哪些": "goal_list",
        "把「周报」目标开工": "goal_run",
        "新建一个目标：把登录页改完": "goal_create",
        "给这个目标跑一下验收": "goal_verify",
        "这个目标验收通过，归档": "goal_approve",
        "把目标打回重跑": "goal_reject",
        "删掉那个目标": "goal_delete",
        "列出自动化规则": "rules_list",
        "新建一条自动化规则，每天九点检查构建": "rule_create",
        "把 daily-check 规则停用": "rule_disable",
        "启用 daily-check 规则": "rule_enable",
        "手动跑一下 daily-check 规则": "rule_run",
        "删掉 daily-check 这条规则": "rule_delete",
    }
    for text, want in cases.items():
        assert assistant.detect(text) == want, text


def test_goal_words_do_not_steal_ticket_actions():
    assert assistant.detect("把这单重新做需求分析") == "rewind"
    assert assistant.detect("通过这单的需求分析") == "approve"
    assert assistant.detect("停掉正在跑的那单") == "cancel"


def test_rules_list_reads_file(home):
    res = lab.rules_list()
    assert "daily-check" in res["reply"] and "off-rule" in res["reply"]
    assert "已停用" in res["reply"]


def test_rule_enable_disable_round_trip(home):
    lab.rule_toggle({"rule": "off-rule"}, "", True)
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    row = next(r for r in data["rules"] if r["name"] == "off-rule")
    assert row["enabled"] is True
    lab.rule_toggle({"rule": "off-rule"}, "", False)
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    assert next(r for r in data["rules"] if r["name"] == "off-rule")["enabled"] is False


def test_rule_delete_removes_only_target(home):
    lab.delete_rule("off-rule")
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    assert [r["name"] for r in data["rules"]] == ["daily-check"]


def test_rule_create_parses_daily_time(home):
    res = lab.rule_create({"commit": True, "rule": "build-watch"}, "新建规则：每天 9:30 检查构建失败并汇总")
    assert "build-watch" in res["reply"]
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    row = next(r for r in data["rules"] if r["name"] == "build-watch")
    assert row["when"]["cron"] == "30 9 * * *"
    assert row["when"]["manual"] is True


def test_rule_create_without_time_is_manual(home):
    lab.rule_create({"commit": True, "rule": "manual-one", "prompt": "我想起来才跑"}, "")
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    row = next(r for r in data["rules"] if r["name"] == "manual-one")
    assert "cron" not in row["when"] and row["when"]["manual"] is True


def test_rule_create_rejects_duplicate(home):
    with pytest.raises(Exception) as ei:
        lab.rule_create({"commit": True, "rule": "daily-check", "prompt": "重复"}, "")
    assert "已经有" in str(ei.value)


def test_rule_create_event_rule_keeps_when_and_agent(home, monkeypatch):
    """事件规则：sources/types/agent/cwd/notifyChat 都要原样落库，别退化成 manual。"""
    monkeypatch.setenv("AUTOLOOP_CHAT_ID", "cabc12345678")
    lab.rule_create({"commit": True, "rule": "网关告警", "prompt": "按 {data.级别} 汇总后出草案",
                     "when": {"sources": ["http"], "types": ["ops.alert"],
                              "objects": ["*"]},
                     "agent": "opencode", "cwd": r"D:\work",
                     "notifyChat": "$AUTOLOOP_CHAT_ID"}, "")
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    row = next(r for r in data["rules"] if r["name"] == "网关告警")
    assert row["when"] == {"sources": ["http"], "types": ["ops.alert"],
                           "objects": ["*"]}
    assert "manual" not in row["when"]
    assert row["agent"] == "opencode" and row["cwd"] == r"D:\work"
    assert row["notifyChat"] == "cabc12345678"  # 占位符换成真会话
    assert row["prompt"] == "按 {data.级别} 汇总后出草案"


def test_rule_create_event_rule_falls_back_to_chat_id(home, monkeypatch):
    monkeypatch.delenv("AUTOLOOP_CHAT_ID", raising=False)
    lab.rule_create({"commit": True, "rule": "无会话", "prompt": "P",
                     "when": {"sources": ["http"], "types": ["t"]}},
                    "", chat_id="cfallback01")
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    row = next(r for r in data["rules"] if r["name"] == "无会话")
    assert row["notifyChat"] == "cfallback01"


def test_cron_from_text():
    assert lab.cron_from_text("每天九点检查") == "0 9 * * *"
    assert lab.cron_from_text("每小时跑一次") == "0 * * * *"
    assert lab.cron_from_text("每30分钟看一下") == "*/30 * * * *"
    assert lab.cron_from_text("每周一 9:30 汇总") == "30 9 * * 1"
    assert lab.cron_from_text("想跑就跑") == ""


def test_rule_create_keeps_match_filter(home, monkeypatch):
    """「只处理 P0/P1」要落成 when.match，不是只写进 prompt 让模型自己记。"""
    monkeypatch.delenv("AUTOLOOP_CHAT_ID", raising=False)
    lab.rule_create({"commit": True, "rule": "只接P0", "prompt": "出草案",
                     "when": {"sources": ["http"], "types": ["ops.alert"],
                              "match": {"data.级别": ["P0", "P1"]}}}, "")
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    row = next(r for r in data["rules"] if r["name"] == "只接P0")
    assert row["when"]["match"] == {"data.级别": ["P0", "P1"]}
    assert row["when"]["types"] == ["ops.alert"]


def test_rule_create_falls_back_to_default_cwd(home, monkeypatch):
    """会话里选了工作目录，规则就默认跑在那儿，别让 Agent 自己编。"""
    monkeypatch.delenv("AUTOLOOP_CHAT_ID", raising=False)
    lab.rule_create({"commit": True, "rule": "用默认目录", "prompt": "P",
                     "when": {"sources": ["http"], "types": ["t"]}},
                    "", default_cwd=r"D:\repo\proj")
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    row = next(r for r in data["rules"] if r["name"] == "用默认目录")
    assert row["cwd"] == r"D:\repo\proj"


def test_rule_create_sets_fail_limit(home, monkeypatch):
    """会话里建的规则默认带止损，别等连续失败几十次还一直排期。"""
    monkeypatch.delenv("AUTOLOOP_CHAT_ID", raising=False)
    lab.rule_create({"commit": True, "rule": "带止损", "prompt": "P", "cron": "0 9 * * *"}, "")
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    row = next(r for r in data["rules"] if r["name"] == "带止损")
    assert row["failLimit"] == 3


def test_rule_update_match_is_incremental(home):
    """只加过滤条件时，原来的 sources/types 不能被顺手抹掉。"""
    lab.rule_create({"commit": True, "rule": "增量改", "prompt": "P",
                     "when": {"sources": ["http"], "types": ["ops.alert"]}}, "")
    lab.rule_update({"commit": True, "rule": "增量改",
                     "when": {"match": {"data.级别": ["P0"]}}}, "")
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    row = next(r for r in data["rules"] if r["name"] == "增量改")
    assert row["when"]["sources"] == ["http"]
    assert row["when"]["types"] == ["ops.alert"]
    assert row["when"]["match"] == {"data.级别": ["P0"]}


def test_rule_run_refuses_disabled(home):
    with pytest.raises(Exception) as ei:
        lab.rule_run({"rule": "off-rule"}, "")
    assert "停用" in str(ei.value)


def test_unknown_rule_name_is_reported(home):
    with pytest.raises(Exception) as ei:
        lab.rule_toggle({"rule": "nope"}, "", True)
    assert "没有叫" in str(ei.value)


class _GoalSvc:
    def __init__(self):
        self.calls = []
        self.rows = [{"id": "weekly-report", "title": "周报自动化", "status": "ready", "run_no": 0}]

    def list(self):
        return list(self.rows)

    def start_run(self, gid, body=None):
        self.calls.append(("run", gid))
        return {"run_no": 1}

    def start_verify(self, gid):
        self.calls.append(("verify", gid))

    def approve(self, gid, body=None):
        self.calls.append(("approve", gid, (body or {}).get("note")))

    def reject(self, gid, body=None):
        self.calls.append(("reject", gid, (body or {}).get("note")))

    def delete(self, gid):
        self.calls.append(("delete", gid))

    def create(self, body):
        self.calls.append(("create", body))
        return {"id": body["id"], "title": body["title"]}


def test_goal_run_by_title_fragment(monkeypatch):
    svc = _GoalSvc()
    monkeypatch.setattr(lab, "_goal_svc", lambda: svc)
    res = lab.goal_run({}, "把周报自动化开工")
    assert svc.calls == [("run", "weekly-report")]
    assert "周报自动化" in res["reply"]


def test_goal_ambiguous_does_not_guess(monkeypatch):
    svc = _GoalSvc()
    svc.rows.append({"id": "weekly-report-2", "title": "周报自动化第二版",
                     "status": "ready", "run_no": 0})
    monkeypatch.setattr(lab, "_goal_svc", lambda: svc)
    with pytest.raises(Exception) as ei:
        lab.goal_run({}, "把周报开工")
    assert "好几个" in str(ei.value)


def test_goal_create_uses_project_repo_as_cwd(tmp_path, monkeypatch):
    svc = _GoalSvc()
    monkeypatch.setattr(lab, "_goal_svc", lambda: svc)
    checks = [{"id": "C1", "type": "command", "cmd": "pytest -q", "target": "退出码 0"}]
    res = lab.goal_create({"title": "登录页改完", "outcome": "英文界面无中文",
                           "checks": checks}, "", str(tmp_path), "tester")
    body = svc.calls[0][1]
    assert body["cwd"] == str(tmp_path.resolve())
    assert body["title"] == "登录页改完"
    assert res["refresh"] is True


def test_goal_create_asks_for_check_then_completes(tmp_path, monkeypatch):
    svc = _GoalSvc()
    monkeypatch.setattr(lab, "_goal_svc", lambda: svc)
    with pytest.raises(Exception) as ei:
        lab.goal_create({}, "建个目标：把构建失败清零，说明是连续三天全绿",
                        str(tmp_path), "two-step")
    assert "还差一条" in str(ei.value)
    res = lab.goal_create({}, "检查命令是 pytest tests -q，通过条件是退出码 0",
                          str(tmp_path), "two-step")
    body = svc.calls[0][1]
    assert body["title"] == "把构建失败清零"
    assert body["outcome"] == "连续三天全绿"
    assert body["checks"][0]["cmd"] == "pytest tests -q"
    assert res["refresh"] is True


def test_goal_create_without_cwd_refuses(monkeypatch):
    monkeypatch.setattr(lab, "_goal_svc", lambda: _GoalSvc())
    with pytest.raises(Exception) as ei:
        lab.goal_create({"title": "x", "outcome": "y"}, "", "")
    assert "工作目录" in str(ei.value)


def test_lab_dispatch_has_no_silent_gap():
    """除了走确认流程的两个删除，其它动作都得有实现：要么返回结果，要么报错，不能返回 None。"""
    for act in lab.GOAL_RULES_ACTS - {"goal_delete", "rule_delete"}:
        try:
            res = lab.dispatch(act, {}, "")
        except Exception:
            continue
        assert isinstance(res, dict) and res.get("reply"), act


def test_delete_flow_asks_before_touching_data(home, monkeypatch):
    from autoloop.factory import assistant as asst
    called = []
    monkeypatch.setattr(lab, "delete_rule",
                        lambda name: (called.append(name),
                                      {"reply": "deleted", "actions": [], "refresh": True})[1])
    res = asst._exec(None, "rule_delete", "删掉 daily-check 规则", {}, "", "tester")
    assert res.get("_confirm") == "delete"
    assert called == []          # 只问，不动
    out = asst._run_delete(None, {"kind": "rule", "rule": "daily-check"}, "tester")
    assert called == ["daily-check"] and out["refresh"] is True

def test_rule_update_only_touches_given_fields(home):
    """改规则：只覆盖这次给的字段，事件条件原样保留。"""
    lab.rule_create({"commit": True, "rule": "告警入台账", "prompt": "按 {data.级别} 写台账",
                     "when": {"sources": ["http"], "types": ["ops.alert"]},
                     "agent": "opencode", "notifyChat": "cabc12345678"}, "")
    res = lab.dispatch("rule_update",
                       {"rule": "告警入台账", "commit": True,
                        "prompt": "只有 {data.级别} 是 P0/P1 才写台账"},
                       "把告警入台账规则改成只处理 P0/P1")
    assert "告警入台账" in res["reply"]
    row = [r for r in json.loads((home / "rules.json").read_text(encoding="utf-8"))["rules"]
           if r["name"] == "告警入台账"][0]
    assert "P0/P1" in row["prompt"]
    assert row["when"] == {"sources": ["http"], "types": ["ops.alert"]}
    assert row["agent"] == "opencode" and row["notifyChat"] == "cabc12345678"


def test_rule_update_requires_something_to_change(home):
    lab.rule_create({"commit": True, "rule": "空的改", "prompt": "p"}, "")
    with pytest.raises(Exception) as ei:
        lab.rule_update({"commit": True, "rule": "空的改"}, "")
    assert "没说清" in str(ei.value)

def test_cron_from_text_ignores_url_port(home):
    """URL 里的 127.0.0.1:18080 不能被读成 1:18。"""
    assert lab.cron_from_text("频道地址 http://127.0.0.1:18080/hook") == ""
    assert lab.cron_from_text("每天 9:30 汇总") == "30 9 * * *"


def test_event_rule_drops_cron(home):
    """事件规则不挂定时：到点那次没有 payload。"""
    lab.rule_create({"commit": True, "rule": "事件不挂定时", "prompt": "推 {data.客户名} 时发通知",
                     "when": {"sources": ["http"], "types": ["crm.inquiry"]},
                     "cron": "18 1 * * *"}, "")
    row = [r for r in json.loads((home / "rules.json").read_text(encoding="utf-8"))["rules"]
           if r["name"] == "事件不挂定时"][0]
    assert "cron" not in row["when"] and row["when"]["types"] == ["crm.inquiry"]
