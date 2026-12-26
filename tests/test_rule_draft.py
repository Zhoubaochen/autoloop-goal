"""规则的写前批准：会话里说一句 → 出草案 → 人改/试一次 → 点「这样建」才落 rules.json。

这组用例守的是三条底线：
1. 说「建一条规则」不写盘，只出草案（rules.json 一个字节都不能变）；
2. 试一次是纯计算：不派 job、不写表、不发消息，只回答「会处理 / 不会动 / 为什么」；
3. 点「这样建」才写，写完内核立刻按新规则跑。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from autoloop.factory import lab, rule_draft


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    (tmp_path / "rules.json").write_text(json.dumps({"rules": [
        {"name": "告警入台账", "when": {"sources": ["http"], "types": ["ops.alert"]},
         "to": "agent", "prompt": "收到告警：{data.级别}", "enabled": True},
    ]}, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def _rules(home: Path) -> list[dict]:
    return json.loads((home / "rules.json").read_text(encoding="utf-8"))["rules"]


def test_create_only_drafts_and_leaves_rules_untouched(home):
    before = (home / "rules.json").read_text(encoding="utf-8")
    got = lab.rule_create({"name": "每日日报", "prompt": "每天汇总昨天的提交",
                           "cron": "0 9 * * *"}, "建一条每天九点出日报的规则")
    assert "ruleDraft" in got
    view = got["ruleDraft"]
    assert view["action"] == "create"
    assert view["draft_id"].startswith("r")
    # 四行人话都得有内容，不能有一格是空的
    for slot in ("when", "do", "to"):
        assert view["human"][slot], slot
    assert (home / "rules.json").read_text(encoding="utf-8") == before
    assert [r["name"] for r in _rules(home)] == ["告警入台账"]
    # 草案落在待确认目录里，能从接口列出来
    listed = rule_draft.list_drafts(home=home)
    assert [r["name"] for r in listed] == ["每日日报"]


def test_update_drafts_and_keeps_before(home):
    got = lab.rule_update({"rule": "告警入台账", "prompt": "只处理 P0：{data.级别}"}, "改一下告警那条")
    assert got["ruleDraft"]["action"] == "update"
    assert "只处理 P0" in (got["ruleDraft"]["rule"].get("prompt") or "")
    assert _rules(home)[0]["prompt"] == "收到告警：{data.级别}"      # 原规则没被动
    rec = rule_draft.list_drafts(home=home)[0]
    assert rec["before"]["prompt"] == "收到告警：{data.级别}"        # 「原来是」留住了


def test_commit_writes_and_hot_reloads(home):
    got = lab.rule_create({"name": "每日日报", "prompt": "汇总昨天的提交",
                           "cron": "0 9 * * *"}, "建一条日报规则")
    rid = got["ruleDraft"]["draft_id"]
    out = rule_draft.commit(home=home, rid=rid)
    assert out["ok"] and out["name"] == "每日日报"
    assert [r["name"] for r in _rules(home)] == ["告警入台账", "每日日报"]
    assert rule_draft.list_drafts(home=home) == []


def test_create_with_existing_name_becomes_an_edit(home):
    """同名不是「建了再说」：规则名就是主键，同名两份分不开。
    所以草案一出生就是「改它」——卡上写明改的是哪条，点下去替换，不会多出一条。"""
    from autoloop.factory.service import FactoryError
    got = lab.rule_create({"name": "告警入台账", "prompt": "重复的",
                           "when": {"sources": ["http"], "types": ["ops.alert"]}},
                          "再建一条同名规则")
    assert got["ruleDraft"]["action"] == "update"
    assert "不是新建、是改它" in got["reply"]
    assert got["ruleDraft"]["before"]["name"] == "告警入台账"
    # 旧规则里卡上没有的字段（id/enabled）得跟着保住，不能因为「改一下」就丢掉
    rec = rule_draft.load(home=home, rid=got["ruleDraft"]["draft_id"])
    assert rec["rule"].get("id") == rec["before"].get("id")
    out = rule_draft.commit(home=home, rid=got["ruleDraft"]["draft_id"])
    assert out["ok"] and out["action"] == "update"
    names = [r["name"] for r in _rules(home)]
    assert names == ["告警入台账"]                     # 只有一条，没有新增副本
    assert _rules(home)[0]["prompt"] == "重复的"        # 内容换成了新说法
    # 直建路径仍然拒绝同名：那是脚本式的、没有「给人看一眼」的机会
    with pytest.raises(FactoryError):
        lab.rule_create({"name": "告警入台账", "prompt": "直建同名", "commit": True}, "直接建")


def test_commit_rejects_name_clash_at_write_time(home):
    """建草案时还没这个名字，等到点「这样建」时别人已经建了——这一步必须拦住。"""
    got = lab.rule_create({"name": "新规则 X", "prompt": "干点活", "cron": "0 9 * * *"}, "建 X")
    rid = got["ruleDraft"]["draft_id"]
    data = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    data["rules"].append({"name": "新规则 X", "when": {"manual": True}, "to": "agent", "prompt": "x"})
    (home / "rules.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        rule_draft.commit(home=home, rid=rid)


def test_direct_flag_skips_draft(home):
    got = lab.rule_create({"name": "直建", "prompt": "手动跑", "commit": True}, "不用给我看，直接建")
    assert "ruleDraft" not in got
    assert [r["name"] for r in _rules(home)] == ["告警入台账", "直建"]


def test_same_rule_replaces_older_draft_in_same_chat(home):
    lab.rule_create({"name": "日报", "prompt": "第一版", "cron": "0 9 * * *"}, "建日报",
                    chat_id="c1")
    lab.rule_create({"name": "日报", "prompt": "第二版", "cron": "0 10 * * *"}, "不要第一版，改成十点",
                    chat_id="c1")
    listed = rule_draft.list_drafts(home=home, chat="c1")
    assert len(listed) == 1
    assert listed[0]["rule"]["prompt"] == "第二版"


def test_rule_name_uses_the_name_people_gave(home):
    """人自己点了名就用他给的名字；没点名才自动起，且不许切成半个词。"""
    got = lab.rule_create({"prompt": "每天 9 点把昨天没处理的告警汇总成一句话发到这个会话，"
                                     "名字就叫「昨日告警日报」"}, "建日报")
    assert got["ruleDraft"]["name"] == "昨日告警日报"
    # 没点名、又很长：在「发到」处断开，不能切出「发到这个会」
    auto = lab.rule_create({"prompt": "每天 9 点把昨天没处理的告警汇总成一句话发到这个会话"}, "建日报")
    picked = auto["ruleDraft"]["name"]
    assert picked.endswith("一句话") and len(picked) <= 20


def test_drop_leaves_no_trace(home):
    before = (home / "rules.json").read_text(encoding="utf-8")
    got = lab.rule_create({"name": "临时", "prompt": "算了", "cron": "0 9 * * *"}, "建个临时的")
    assert rule_draft.drop(home=home, rid=got["ruleDraft"]["draft_id"]) is True
    assert rule_draft.list_drafts(home=home) == []
    assert (home / "rules.json").read_text(encoding="utf-8") == before


def test_preview_matches_and_explains(home):
    rule = {"name": "P0 告警", "to": "agent", "prompt": "处理 {data.级别}",
            "when": {"sources": ["http"], "types": ["ops.alert"],
                     "match": {"data.级别": ["P0", "P1"]}}}
    hit = rule_draft.preview(rule, sample={"source": "http", "type": "ops.alert",
                                           "object": "gw-1", "data": {"级别": "P0"}})
    assert hit["matched"] is True
    assert hit["prompt"] == "处理 P0"
    miss = rule_draft.preview(rule, sample={"source": "http", "type": "ops.alert",
                                            "object": "gw-2", "data": {"级别": "P3"}})
    assert miss["matched"] is False
    assert "P0" in miss["why"] or "P1" in miss["why"]
    # 条件里写了字段、样例里却没有：一定要点出来，否则真来的时候会被一律挡掉
    gap = rule_draft.preview(rule, sample={"source": "http", "type": "ops.alert",
                                           "object": "gw-3", "data": {}})
    assert gap["matched"] is False
    assert any("data.级别" in w for w in gap["warnings"])


def test_preview_flags_broken_rule_and_missing_dir(home):
    bad = rule_draft.preview({"name": "没触发", "to": "agent", "prompt": "x", "when": {}})
    assert bad["ok"] is False
    assert bad["warnings"]
    warn = rule_draft.preview({"name": "目录不在", "to": "agent", "prompt": "x",
                               "when": {"cron": "0 9 * * *"},
                               "cwd": str(home / "nope")})
    assert any("目录" in w for w in warn["warnings"])


def test_words_alone_produce_a_real_trigger(home):
    """Agent 没接上、只能按关键词认的时候，建出来的规则也得真有触发条件。

    否则人看着「规则建好了」，实际是条只能手动跑的规则，事件来了它一动不动。
    """
    got = lab.rule_create({}, "新建一条自动化规则：http 推来 ops.alert 时，"
                              "只处理 data.级别 是 P0 或 P1 的，把告警写进台账「告警」")
    rule = got["ruleDraft"]["rule"]
    assert rule["when"]["sources"] == ["http"]
    assert rule["when"]["types"] == ["ops.alert"]
    assert rule["when"]["match"] == {"data.级别": ["P0", "P1"]}
    # 名字该是那句「干什么」，不是半截条件
    assert "告警" in got["ruleDraft"]["name"] or "台账" in got["ruleDraft"]["name"]
    assert "http" not in got["ruleDraft"]["name"].lower()


def test_filename_is_not_mistaken_for_event_type(home):
    """「读 logs/app.log」里的 app.log 不是事件类型——认错了规则就永远不触发。"""
    got = lab.rule_create({"prompt": "每天九点读 logs/app.log 汇总"}, "每天九点汇总日志")
    rule = got["ruleDraft"]["rule"]
    assert "types" not in (rule.get("when") or {})
    assert rule["when"].get("cron") == "0 9 * * *"


def test_dispatch_carries_chat_into_rule(home):
    """会话里建的规则，结果必须落回这段会话。

    以前只有 agent 子进程的环境变量能给出会话 id；关键词兜底这条路拿不到，
    建出来的规则跑完谁也不知道。
    """
    got = lab.dispatch("rule_create", {"prompt": "每天九点出日报"}, "建个日报规则",
                       scope="cb2cbffd0d290")
    assert got["ruleDraft"]["rule"]["notifyChat"] == "cb2cbffd0d290"
    assert "cb2cbffd0d290" in got["ruleDraft"]["human"]["to"]
