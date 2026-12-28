from __future__ import annotations

import threading
import time

import pytest

from autoloop.factory.assistant import (QueuedCancelled, _title_and_brief, detect, handle,
                                        prompt_templates)
from autoloop.factory.service import FactoryError, FactoryService


def _svc(tmp_path, runner=None):
    from autoloop.factory import assistant as A
    A._PENDING.clear()
    svc = FactoryService(tmp_path / "f", agent_runner=runner or (lambda prompt, cwd, job_id, cancel=None: {"ok": True, "output": "# 需求分析\n- x"}))
    svc.store.save_project({"id": "p1", "name": "演示项目", "repo": "", "baseBranch": "main", "budget": 3})
    svc.store.save_ticket({"id": "t_100", "project": "p1", "title": "导出对话记录", "brief": "b",
                           "acceptance": ["a"], "status": "awaiting_gate", "stage": "analysis",
                           "attempt": 1, "attempts": [1], "gate": {"stage": "analysis"},
                           "created_at": "2026-12-16T10:00:00+08:00"})
    return svc


@pytest.mark.parametrize("text,act", [
    ("停掉正在跑的那单", "cancel"),
    ("现在有哪些在跑、哪些卡住了", "status"),
    ("给导出功能建个工单，要求能选时间范围", "create"),
    ("把卡住的那单再跑一轮", "run"),
    ("通过这单的需求分析，进方案设计", "approve"),
    ("把这单打回需求分析，理由：边界没写清", "reject"),
    ("同步一下 gitee 上的 issue", "issues_sync"),
    ("暂停自动推进", "pause"),
    ("恢复自动推进", "resume"),
])
def test_detect_actions(text, act):
    assert detect(text) == act


def test_detect_unknown():
    assert detect("今天天气怎么样") == ""


def test_title_and_brief():
    title, brief, acc = _title_and_brief("给导出功能建个工单：加上时间范围，要求能选起止日期")
    assert title == "导出功能"
    assert "时间范围" in brief
    assert any("时间" in a or "日期" in a for a in acc)


def test_status_answer(tmp_path):
    svc = _svc(tmp_path)
    res = handle(svc, "现在有哪些在跑、哪些卡住了")
    assert "共 1 单" in res["reply"]
    assert "待你复核 1" in res["reply"]


def test_unknown_gets_examples(tmp_path):
    svc = _svc(tmp_path)
    with pytest.raises(FactoryError) as e:
        handle(svc, "今天天气怎么样")
    assert e.value.code == "not_understood"
    assert "建个工单" in e.value.hint


def test_budget_command_explains_removal(tmp_path):
    svc = _svc(tmp_path)
    res = handle(svc, "演示项目预算改成10")
    assert "预算限制已经去掉" in res["reply"]
    assert svc.store.load_project("p1")["budget"] == 3, "不该再改项目字段"


def test_ref_name_is_not_read_as_intent(tmp_path):
    """引用的表名里带「待办」不算人在问记待办：拿掉 @引用 之后再认动作。"""
    from autoloop.factory.assistant import _plain

    assert _plain("@xls:s:周会待办.xlsx::待办") == ""
    assert _plain("@待办:td_ab12cd 这条啥时候到期") == "这条啥时候到期"

    svc = _svc(tmp_path)
    with pytest.raises(FactoryError) as e:
        # 这句里有「什么」和表名里的「待办」，但人问的是表的内容，不是能不能记待办
        handle(svc, "@xls:s:周会待办.xlsx::待办 这张表里都有谁、各自负责什么？", use_agent=False)
    assert e.value.code == "not_understood"


def test_ref_keeps_agent_text_intact(tmp_path):
    """引用只影响关键词识别，交给 Agent 的那句话里原样保留。"""
    seen = {}

    def runner(prompt, cwd, job_id, cancel=None):
        seen["prompt"] = prompt
        return {"ok": True, "output": '{"action": "status", "args": {}, "reply": ""}'}

    svc = _svc(tmp_path, runner)
    handle(svc, "@xls:s:周会待办.xlsx::待办 这张表里有几个人", use_agent=True)
    import re
    from pathlib import Path
    m = re.search(r"([A-Za-z]:\\[^\s]+prompt\.txt)", seen["prompt"])
    body = Path(m.group(1)).read_text(encoding="utf-8") if m else seen["prompt"]
    assert "@xls:s:周会待办.xlsx::待办" in body


@pytest.mark.parametrize("text,act", [
    ("不通过这单的需求分析，退回重做", "reject"),
    ("别合并，先等等", ""),
    ("先不合并", ""),
    ("别停，继续跑", "run"),
    ("不要终止这一轮", ""),
])
def test_negated_phrases_are_not_inverted(text, act):
    assert detect(text) == act


def test_create_does_not_autostart(tmp_path):
    svc = _svc(tmp_path)
    res = handle(svc, "给导出功能建个工单，要求能选时间范围")
    tid = res["ticket"]
    t = svc.store.load_ticket("p1", tid)
    assert t["title"] and "导出功能" in t["title"]
    # 建单跟页面一致：只建不跑，开工要人再说一句
    assert t["status"] == "queued"
    assert t["attempts"] == []
    assert "还没开工" in res["reply"]


def test_agent_plan_drives_the_action(tmp_path):
    """真正干活的是 Agent 给的计划：这句话里没有「通过」两个字，也照样能过闸门。"""
    def runner(prompt, cwd, job_id, cancel=None):
        import pathlib
        real = pathlib.Path(cwd) / "prompt.txt"
        assert real.exists(), "多行提示词应该落成文件再交给 Agent"
        text = real.read_text(encoding="utf-8")
        assert "【用户原话】" in text and "t_100" in text, "提示词里得带现场"
        return {"ok": True, "output": '```json\n{"action":"approve","project":"p1",'
                                      '"ticket":"t_100","stage":"analysis","reply":"过了需求分析"}\n```'}
    svc = _svc(tmp_path, runner)
    res = handle(svc, "嗯就这样吧，往下走", "p1", use_agent=True)
    assert res["_via"] == "agent"
    assert res["reply"].startswith("过了需求分析")
    assert svc.store.load_ticket("p1", "t_100")["stage"] == "design"


def test_agent_plan_none_does_not_touch_anything(tmp_path):
    def runner(prompt, cwd, job_id, cancel=None):
        return {"ok": True, "output": '{"action":"none","reply":"没说要动哪条工单"}'}
    svc = _svc(tmp_path, runner)
    res = handle(svc, "随便聊聊", "p1", use_agent=True)
    assert res["_via"] == "agent"
    assert res["reply"] == "没说要动哪条工单"
    assert res["refresh"] is False
    assert svc.store.load_ticket("p1", "t_100")["status"] == "awaiting_gate"


def test_agent_broken_falls_back_to_keywords(tmp_path):
    def runner(prompt, cwd, job_id, cancel=None):
        return {"ok": False, "error": "timeout"}
    svc = _svc(tmp_path, runner)
    res = handle(svc, "通过这单的需求分析", "p1", use_agent=True)
    assert res["ticket"] == "t_100"
    assert "Agent 没接上" in res["reply"], "兜底了就得说清楚，别装成 Agent 干的"


def test_agent_rejects_made_up_action(tmp_path):
    def runner(prompt, cwd, job_id, cancel=None):
        return {"ok": True, "output": '{"action":"drop_database","ticket":"t_100"}'}
    svc = _svc(tmp_path, runner)
    with pytest.raises(FactoryError) as e:
        handle(svc, "全都删了", "p1", use_agent=True)
    assert e.value.code == "agent_bad_action"


def test_selected_project_beats_agent_guess(tmp_path):
    """下拉框里选定的项目优先：Agent 猜成别的项目也不能跑偏。"""
    def runner(prompt, cwd, job_id, cancel=None):
        import pathlib
        real = pathlib.Path(cwd) / "prompt.txt"
        assert "下拉框" in real.read_text(encoding="utf-8"), "提示词里要说清项目是用户在下拉框选的"
        return {"ok": True, "output": '{"action":"pause","project":"p1","ticket":"t_200","reply":"暂停了"}'}
    svc = _svc(tmp_path, runner)
    svc.store.save_project({"id": "p2", "name": "第二个项目", "repo": "", "baseBranch": "main"})
    svc.store.save_ticket({"id": "t_200", "project": "p2", "title": "补日志", "brief": "b",
                           "acceptance": ["a"], "status": "blocked", "stage": "dev", "attempt": 1,
                           "attempts": [1], "created_at": "2026-12-16T10:00:00+08:00"})
    res = handle(svc, "暂停这单自动推进", "p2", use_agent=True)
    assert res["_via"] == "agent"
    assert svc.store.load_ticket("p2", "t_200").get("hold") is True
    assert not svc.store.load_ticket("p1", "t_100").get("hold")


def test_delete_project_needs_confirmation(tmp_path):
    """一句「删了」只问不删；回「确认删除」才真删。"""
    svc = _svc(tmp_path)
    res = handle(svc, "把演示项目删了")
    assert res["_confirm"] == "delete"
    assert "确认删除" in res["reply"]
    assert svc.store.load_project("p1") is not None, "没确认前不许动数据"
    done = handle(svc, "确认删除")
    assert svc.store.load_project("p1") is None
    assert "已删掉项目 p1" in done["reply"]


def test_delete_ticket_two_step_cancel(tmp_path):
    svc = _svc(tmp_path)
    ask = handle(svc, "把 t_100 这单删了")
    assert "t_100" in ask["reply"] and "确认删除" in ask["reply"]
    assert svc.store.load_ticket("p1", "t_100") is not None
    no = handle(svc, "算了")
    assert "不删了" in no["reply"]
    assert svc.store.load_ticket("p1", "t_100") is not None


def test_delete_confirmation_expires(tmp_path):
    """问完不回答就作废：过期的「确认」不能把很久以前的删除指令执行掉。"""
    from autoloop.factory import assistant as A
    svc = _svc(tmp_path)
    handle(svc, "把演示项目删了")
    A._PENDING[A._pkey("local")]["at"] -= 400
    res = handle(svc, "确认删除")
    assert svc.store.load_project("p1") is not None
    assert res.get("refresh") is not True


def test_answer_with_project_name_continues_previous_request(tmp_path):
    """问「给导出功能建个工单」没说项目，人接着只回「p1」：要接上那句，别当成听不懂。"""
    from autoloop.factory import assistant as A
    svc = _svc(tmp_path)
    svc.store.save_project({"id": "p2", "name": "另一个", "repo": "", "baseBranch": "main"})
    with pytest.raises(FactoryError):
        handle(svc, "给导出功能建个工单，要求能选时间范围", scope="c1")
    A.remember_pick("local", "c1", "给导出功能建个工单，要求能选时间范围")
    res = handle(svc, "p1", scope="c1")
    assert "没认出" not in res["reply"]
    assert "导出功能" in res["reply"] or "已建" in res["reply"]


def test_bare_confirm_without_pending_does_not_guess(tmp_path):
    """光说「确认删除」但这会儿没有待确认的事（比如服务重启过）：不许拿它去猜着删东西。"""
    svc = _svc(tmp_path)
    res = handle(svc, "确认删除")
    assert "没有等你确认" in res["reply"]
    assert res.get("_via") == "confirm_none"
    assert svc.store.load_project("p1") is not None


def test_pending_is_scoped_per_chat(tmp_path):
    """A 会话挂起的「确认删除」，不能被 B 会话的一句「确认删除」代答掉。"""
    from autoloop.factory import assistant as A
    svc = _svc(tmp_path)
    handle(svc, "把演示项目删了", scope="chatA")
    res = handle(svc, "确认删除", scope="chatB")
    assert "没有等你确认" in res["reply"]
    assert svc.store.load_project("p1") is not None
    # 回到原会话，这句才算数
    res = handle(svc, "确认删除", scope="chatA")
    assert "删" in res["reply"]
    assert svc.store.load_project("p1") is None


def test_agent_says_none_on_delete_still_asks(tmp_path):
    """Agent 回 none 想自己「帮」着删，也只能进确认流程。"""
    def runner(prompt, cwd, job_id, cancel=None):
        return {"ok": True, "output": '{"action":"none","reply":"好的，我这就帮你删掉"}'}
    svc = _svc(tmp_path, runner)
    res = handle(svc, "把这个项目删了", "p1", use_agent=True)
    assert "我这就帮你删" not in res["reply"]
    assert "确认删除" in res["reply"]
    assert svc.store.load_project("p1") is not None


def test_agent_display_name_project_is_corrected(tmp_path):
    """Agent 把项目写成显示名：带真 id 纠正一次，纠正不过来就报错，不按名字猜。"""
    def runner(prompt, cwd, job_id, cancel=None):
        import pathlib
        text = (pathlib.Path(cwd) / "prompt.txt").read_text(encoding="utf-8")
        if "上一次的回复不合格" in text:
            return {"ok": True, "output": '{"action":"status","project":"p1","reply":"查过了"}'}
        return {"ok": True, "output": '{"action":"status","project":"演示项目","reply":"查过了"}'}
    svc = _svc(tmp_path, runner)
    res = handle(svc, "看看这项目状态", use_agent=True)
    assert res["_via"] == "agent"
    assert "共 1 单" in res["reply"]


def test_agent_display_name_twice_errors(tmp_path):
    def runner(prompt, cwd, job_id, cancel=None):
        return {"ok": True, "output": '{"action":"status","project":"演示项目","reply":"查过了"}'}
    svc = _svc(tmp_path, runner)
    with pytest.raises(FactoryError) as e:
        handle(svc, "看看这项目状态", use_agent=True)
    assert e.value.code == "project_id_unknown"


def test_display_name_in_text_is_not_guessed(tmp_path):
    """两个项目时，只报显示名不报 id 要报歧义，别猜。"""
    svc = _svc(tmp_path)
    svc.store.save_project({"id": "p2", "name": "演示项目", "repo": "", "baseBranch": "main"})
    with pytest.raises(FactoryError) as e:
        handle(svc, "演示项目那单再跑一轮")
    assert e.value.code == "project_ambiguous"
    assert "p1" in e.value.hint and "p2" in e.value.hint


def test_unknown_project_name_says_not_found(tmp_path):
    """说了个不存在的项目：直接说没找到，别含糊成「没说是哪个项目」。"""
    svc = _svc(tmp_path)
    svc.store.save_project({"id": "p2", "name": "另一个", "repo": "", "baseBranch": "main"})
    with pytest.raises(FactoryError) as e:
        handle(svc, "把 zzz 这个项目删了")
    assert e.value.code == "project_not_found"
    assert "zzz" in str(e.value)
    assert "p1" in e.value.hint


def test_second_sentence_queues_instead_of_rejected(tmp_path):
    """上一句还在跑时再发一句：排在后面等，不报错也不丢，跑完自动接上。

    以前这里是 429 chat_busy：人被打断一次就得重打一遍，还得自己记着说到哪。
    """
    started = threading.Event()
    seen = []

    def runner(prompt, cwd, job_id, cancel=None):
        seen.append(prompt)
        started.set()
        time.sleep(0.5)
        return {"ok": True, "output": '{"action":"status","project":"p1","reply":"查过了"}'}

    svc = _svc(tmp_path, runner)
    got = {}
    notes = []

    def first():
        got["first"] = handle(svc, "看看状态", "p1", use_agent=True)

    t = threading.Thread(target=first)
    t.start()
    assert started.wait(3)
    # 第二句不该抛 chat_busy，而是排队等；位次要能推给页面
    got["second"] = handle(svc, "再看看一次状态", "p1", use_agent=True,
                           emit=lambda k, d: notes.append((k, d)))
    t.join(10)
    assert got["first"]["reply"] and got["second"]["reply"]
    # 两句是串着跑的，没有叠在一起起进程
    assert len(seen) == 2
    assert any(k == "queued" and int(d.get("position") or 0) >= 2 for k, d in notes)


def test_preempt_stops_the_turn_in_flight(tmp_path):
    """「立即执行」：把正在跑的那一轮停掉（举 cancel 旗），后来的那句再上位。"""
    from autoloop.factory import assistant as A

    started = threading.Event()
    ev = threading.Event()
    ok = {}

    def runner(prompt, cwd, job_id, cancel=None):
        started.set()
        time.sleep(0.6)
        return {"ok": True, "output": '{"action":"status","project":"p1","reply":"查过了"}'}

    svc = _svc(tmp_path, runner)

    def run_first():
        ok["first"] = handle(svc, "看看状态", "p1", use_agent=True, cancel=ev)

    t = threading.Thread(target=run_first)
    t.start()
    assert started.wait(3)
    assert A.running("local") is True
    assert A.cancel_running("local") is True
    assert ev.is_set(), "立即执行要举的是正在跑那一轮的取消开关"
    assert A.cancel_running("nobody") is False, "没人在跑时不该乱举旗"
    t.join(10)


def test_preempt_spares_the_turn_already_running(tmp_path):
    """点「立即执行」时那句可能已经上位在跑：这时候要停的是前一轮，不是自己。"""
    from autoloop.factory import assistant as A

    started = threading.Event()
    ev = threading.Event()

    def runner(prompt, cwd, job_id, cancel=None):
        started.set()
        time.sleep(0.6)
        return {"ok": True, "output": '{"action":"status","project":"p1","reply":"查过了"}'}

    svc = _svc(tmp_path, runner)
    t = threading.Thread(target=lambda: handle(svc, "看看状态", "p1", use_agent=True,
                                               cancel=ev, turn="t9"))
    t.start()
    assert started.wait(3)
    assert A.cancel_running("local", skip_turn="t9") is False, "别把自己这一轮掐掉"
    assert not ev.is_set()
    assert A.cancel_running("local", skip_turn="t1") is True, "要停的是别人那一轮"
    assert ev.is_set()
    t.join(10)


def test_cancel_while_queued_does_not_run(tmp_path):
    """排队期间人点了终止：排到了也别白跑一轮，直接当取消。"""
    started = threading.Event()

    def runner(prompt, cwd, job_id, cancel=None):
        started.set()
        time.sleep(0.4)
        return {"ok": True, "output": '{"action":"status","project":"p1","reply":"查过了"}'}

    svc = _svc(tmp_path, runner)
    t = threading.Thread(target=lambda: handle(svc, "看看状态", "p1", use_agent=True))
    t.start()
    assert started.wait(3)
    gone = threading.Event()
    gone.set()
    # 排队里被撤：抛 QueuedCancelled（这一轮压根没跑），不是「跑到一半被打断」的 AgentCancelled，
    # 也不是以前那种报错——那条会让人以为 Agent 干了活又被停。
    with pytest.raises(QueuedCancelled):
        handle(svc, "这句不要了", "p1", use_agent=True, cancel=gone)
    t.join(10)


def test_prompt_templates_are_actionable():
    chips = prompt_templates()
    assert len(chips) >= 6
    for c in chips:
        assert c["label"] and c["text"]
        assert detect(c["text"]), f"快捷提示词「{c['label']}」认不出动作：{c['text']}"


