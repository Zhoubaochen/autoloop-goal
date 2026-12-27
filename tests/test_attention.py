"""待你处理（attention）：判据、指纹、账本去重。

这几条用例只碰纯逻辑和本地目录，不启服务、不跑 Agent：判据错了就是提醒错人，
值得单独钉住。
"""

from __future__ import annotations

import json
from pathlib import Path

from autoloop.factory import attention
from autoloop.factory.store import FactoryStore

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "autoloop" / "factory"
TPL = ROOT / "autoloop" / "templates"

PID = "proj"


def _store(tmp_path) -> FactoryStore:
    store = FactoryStore(tmp_path)
    store.project_dir(PID).mkdir(parents=True, exist_ok=True)
    return store


def _ticket(store, tid: str, status: str, **extra) -> None:
    ticket = {"id": tid, "project": PID, "title": f"工单 {tid}", "status": status,
              "stage": "dev", "attempts": [], "blocked": "", "gate": {},
              "updated_at": extra.pop("updated_at", "2026-12-27T10:00:00"), **extra}
    store.save_ticket(ticket)


def test_only_waiting_statuses_count(tmp_path):
    store = _store(tmp_path)
    _ticket(store, "t1", "ready_to_merge")
    _ticket(store, "t2", "blocked", blocked="门禁没通过")
    # 机器在跑的和已经结束的都不该出现在「待你处理」里
    _ticket(store, "t3", "implementing")
    _ticket(store, "t4", "merged")
    _ticket(store, "t5", "queued")

    items = attention.scan(store, PID)
    assert [it["ticket"] for it in items] == ["t2", "t1"]


def test_blocked_comes_first(tmp_path):
    store = _store(tmp_path)
    _ticket(store, "a", "held")
    _ticket(store, "b", "changes_requested")
    _ticket(store, "c", "ready_to_merge")
    _ticket(store, "d", "blocked")

    assert [it["ticket"] for it in attention.scan(store, PID)] == ["d", "c", "b", "a"]


def test_fingerprint_moves_when_progress_changes(tmp_path):
    store = _store(tmp_path)
    _ticket(store, "t1", "blocked", blocked="第一次挂在网络")
    first = attention.scan(store, PID)[0]["fingerprint"]

    # 再跑一轮又挂了，但原因变了：这是新信息，得重新提醒
    _ticket(store, "t1", "blocked", blocked="第二次挂在权限",
            attempts=[{"n": 1, "status": "blocked"}, {"n": 2, "status": "blocked"}])
    second = attention.scan(store, PID)[0]["fingerprint"]
    assert first != second


def test_fingerprint_stable_when_nothing_changed(tmp_path):
    store = _store(tmp_path)
    _ticket(store, "t1", "blocked", blocked="同一个原因")
    assert (attention.scan(store, PID)[0]["fingerprint"]
            == attention.scan(store, PID)[0]["fingerprint"])


def test_pending_drops_after_mark(tmp_path):
    store = _store(tmp_path)
    _ticket(store, "t1", "ready_to_merge")
    _ticket(store, "t2", "blocked", blocked="挂了")

    fresh, all_items = attention.pending(store, PID)
    assert len(fresh) == 2 and len(all_items) == 2

    attention.mark_pushed(store, PID, fresh)
    fresh2, all2 = attention.pending(store, PID)
    assert fresh2 == [] and len(all2) == 2


def test_ledger_forgets_items_no_longer_waiting(tmp_path):
    store = _store(tmp_path)
    _ticket(store, "t1", "blocked", blocked="挂了")
    fresh, _ = attention.pending(store, PID)
    attention.mark_pushed(store, PID, fresh)
    assert attention.load_ledger(store, PID)["pushed"]

    # 工单被人工处理掉了：旧指纹没有留下的价值
    _ticket(store, "t1", "merged")
    attention.mark_pushed(store, PID, [])
    assert attention.load_ledger(store, PID)["pushed"] == {}


def test_ledger_survives_garbage_file(tmp_path):
    store = _store(tmp_path)
    (store.project_dir(PID) / attention.LEDGER).write_text("not json", encoding="utf-8")
    assert attention.load_ledger(store, PID) == {"pushed": {}}


def test_render_lists_each_item_with_reason(tmp_path):
    store = _store(tmp_path)
    _ticket(store, "t1", "blocked", blocked="门禁 3 没通过")
    _ticket(store, "t2", "ready_to_merge")
    items = attention.scan(store, PID)

    text = attention.render({"id": PID, "name": "示例项目"}, items, len(items))
    assert "示例项目" in text
    assert "待你处理 2 件" in text
    assert "#t1" in text and "门禁 3 没通过" in text
    assert "#t2" in text


def test_scan_ignores_other_projects(tmp_path):
    store = _store(tmp_path)
    other = "other"
    store.project_dir(other)
    store.save_ticket({"id": "x", "project": other, "title": "别人的单",
                       "status": "blocked", "attempts": [], "blocked": "挂了"})
    _ticket(store, "t1", "ready_to_merge")

    assert [it["ticket"] for it in attention.scan(store, PID)] == ["t1"]


def test_project_keeps_notify_chat(tmp_path):
    """字段落在 project.json 上，读回来还是那个会话 id。"""
    store = _store(tmp_path)
    store.save_project({"id": PID, "name": "示例", "notifyChat": "cb2cbffd0d290"})
    raw = json.loads((store.project_dir(PID) / "project.json").read_text(encoding="utf-8"))
    assert raw["notifyChat"] == "cb2cbffd0d290"
    assert store.load_project(PID)["notifyChat"] == "cb2cbffd0d290"


# ---------- 接线：接口、后台巡检、页面入口 ----------
def test_web_wires_attention():
    src = (SRC / "web.py").read_text(encoding="utf-8")
    assert '/api/projects/<pid>/attention"' in src
    assert '/api/projects/<pid>/attention/push' in src
    assert 'start_attention_ticker' in src
    # 项目详情要带上角标用的计数，页面才不用单开一次请求
    assert '"waiting": waiting' in src
    # 配了不存在的会话必须当场拒绝，否则配完永远推不出去
    assert 'notify_chat_missing' in src

    boot = (ROOT / "autoloop" / "webapp.py").read_text(encoding="utf-8")
    assert "start_attention_ticker(app)" in boot


def test_page_exposes_attention_ui():
    html = (TPL / "factory.html").read_text(encoding="utf-8")
    for key in ['id="pNotifyChat"', 'id="attBtn"',
                'id="attMask"', 'id="attList"', 'id="attPush"']:
        assert key in html, key
    # 角标数字跟着项目详情回来，不额外开接口；整页重绘后仍要显示
    assert "paintAttBadge" in html
    assert "S.waiting" in html
    assert "loadNotifyChats" in html
    # 浮层按两态分组渲染；数到 0 时按钮压暗，跟「还没读到」分开
    assert "attRows" in html and ".btn.zero" in html


def test_chat_page_shows_waiting_badge():
    """会话页也要能看见所属项目的待处理：项目页有、会话页没有，人在会话里就不知道有人在等。"""
    html = (TPL / "chat.html").read_text(encoding="utf-8")
    for key in ['id="attBtn"', 'id="attCount"', "/attention'", "loadAtt", "attRowsHtml"]:
        assert key in html, key
    # 没挂项目的会话不显示这颗按钮；0 要压暗，跟「还没读到」分开
    assert "if (!S.project) { attBtn.hidden = true;" in html
    assert "classList.toggle('zero'" in html
    # 数字和项目页同源：都读 /api/projects/<pid>/attention，不另起一套判据
    assert "/factory/api/projects/' + encodeURIComponent(pid) + '/attention'" in html


def test_chat_list_can_group_by_project():
    """左栏会话一多，按天翻找不回「那个项目」说过什么：要有按项目分组的排法。"""
    html = (TPL / "chat.html").read_text(encoding="utf-8")
    assert 'data-g="time"' in html and 'data-g="proj"' in html
    assert "ch-pgroup" in html
    assert "ensureProjNames" in html
    # 未挂项目的一律收到最后，别夹在项目中间打断视线
    assert "concat([''])" in html
    # 选过的排法记在本地，下次进来不用再点一次
    assert "localStorage.setItem('autoloop.chatGroup'" in html


def test_group_heads_can_fold_and_rail_can_collapse():
    """一屏放不下时，整组不看比逐条翻过去快；左栏本身也要能整个收起来让给正文。"""
    html = (TPL / "chat.html").read_text(encoding="utf-8")
    # 组头可点：带折叠态、带条数，收起后仍知道里面有几条
    assert "function groupHead(" in html and "ch-foldable" in html
    assert "autoloop.chFold" in html, "收起状态要记住"
    assert "toggleFold" in html and "folded(" in html
    # 按项目、按日期两种分组都要能收，键分开记，别互相串
    assert "'p:' + (k || '_none')" in html
    assert "'t:' + key" in html
    # 左栏整体收起 + 正文里留个把手，否则收了找不回来
    assert 'id="chRailMin"' in html and 'id="chRailOpen"' in html
    assert "autoloop.railOff" in html
    assert ".sr-mask[hidden]{display:none}" in html, "浮层关不掉的老问题别复现"


# ---------- 两态：动手 / 点头 ----------
def test_each_waiting_status_maps_to_one_of_two_kinds(tmp_path):
    store = _store(tmp_path)
    for i, status in enumerate(attention.WAITING):
        _ticket(store, f"t{i}", status)
    items = attention.scan(store, PID)

    kinds = {it["status"]: it["kind"] for it in items}
    assert kinds["blocked"] == "act" and kinds["changes_requested"] == "act"
    assert kinds["ready_to_merge"] == "nod" and kinds["awaiting_gate"] == "nod"
    assert kinds["held"] == "nod"
    # 五种状态一个不丢，且每种都带人话标签
    assert set(kinds) == set(attention.WAITING)
    for it in items:
        assert it["kindText"] in ("等你动手", "等你点头")


def test_render_groups_act_before_nod(tmp_path):
    """要动手的排在点头前面；编号跨组连续，别出现两个 1.。"""
    store = _store(tmp_path)
    _ticket(store, "t1", "ready_to_merge")
    _ticket(store, "t2", "blocked", blocked="门禁没过")
    items = attention.scan(store, PID)

    text = attention.render({"id": PID, "name": "示例项目"}, items, len(items))
    assert text.index("等你动手") < text.index("等你点头")
    assert "1. [卡住了] #t2" in text
    assert "2. [门禁全绿] #t1" in text

