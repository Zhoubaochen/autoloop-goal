"""频道：一堆人 + 一个 Agent 的公开房间。

用户原话：「把多人聊天提到频道的 tab」「在频道里的时候只有主动 @agent 才响应」
「多个会话自动排队」「排队的消息在右侧提示一下排上了就行了」。
"""

from __future__ import annotations

from autoloop.factory.rooms import AT_AGENT, RoomStore, _clean


def _store(tmp_path) -> RoomStore:
    return RoomStore(tmp_path / "rooms.sqlite3")


def test_at_agent_counts_as_calling_it():
    assert AT_AGENT.search("@Agent 帮我拆一下需求")
    assert AT_AGENT.search("@agent")
    assert AT_AGENT.search("＠Agent 在吗")  # 全角 @
    assert AT_AGENT.search("@助手 看下这个")
    assert not AT_AGENT.search("大家好，今天先对齐一下")
    assert not AT_AGENT.search("email@agent.com 是别人的")  # 邮箱里的 @agent 不叫人
    assert not AT_AGENT.search("艾特 agent 不算")


def test_clean_strips_the_handle_only():
    assert _clean("@Agent 拆需求") == "拆需求"
    assert _clean("  小周：@Agent   把这个  拆成三条 ") == "小周： 把这个 拆成三条"
    assert _clean("纯聊天") == "纯聊天"


def test_rooms_are_flat_and_independent(tmp_path):
    st = _store(tmp_path)
    a = st.create("产品需求", "拆需求、排期", by="小周")
    b = st.create("值班", "", by="小李")
    assert a["id"] != b["id"]
    assert a["only_at"] == 1
    st.update(b["id"], only_at=False)
    assert st.get(b["id"])["only_at"] == 0
    st.append(a["id"], "user", "只有 A 里的话", who="小周")
    assert st.messages(b["id"]) == []  # 两个频道互不串
    assert [r["name"] for r in st.list()][0] == "产品需求"  # 有消息的排前面
    st.delete(a["id"])
    assert st.get(a["id"]) is None
    assert st.messages(a["id"]) == []  # 删房间顺手清消息


def test_queue_is_serial_and_fifo(tmp_path):
    st = _store(tmp_path)
    rid = st.create("频道")["id"]
    m1 = st.append(rid, "user", "@Agent 一", who="A")
    m2 = st.append(rid, "user", "@Agent 二", who="B")
    q1 = st.queue_add(rid, m1["id"], "A", "@Agent 一")
    q2 = st.queue_add(rid, m2["id"], "B", "@Agent 二")
    assert st.queue_position(q1["id"]) == 0
    assert st.queue_position(q2["id"]) == 1  # 前面还有一条

    assert st.queue_claim()["id"] == q1["id"]
    assert st.queue_claim() is None  # 一次只跑一条，第二条得等
    st.queue_finish(q1["id"], "done")
    assert st.queue_claim()["id"] == q2["id"]
    st.queue_finish(q2["id"], "done")
    assert st.queue_claim() is None
    assert [q["status"] for q in st.queue_list(rid)] == ["done", "done"]


def test_queue_cancel_only_touches_waiting_ones(tmp_path):
    st = _store(tmp_path)
    rid = st.create("频道")["id"]
    q1 = st.queue_add(rid, 1, "A", "@Agent 一")
    q2 = st.queue_add(rid, 2, "B", "@Agent 二")
    st.queue_claim()  # q1 跑起来了
    assert st.queue_cancel(q1["id"]) is False  # 跑起来的不能从队列撤
    assert st.queue_cancel(q2["id"]) is True
    assert st.queue_item(q2["id"])["status"] == "cancelled"
    assert len(st.queue_list(rid, live_only=True)) == 1


def test_reply_hangs_under_the_question(tmp_path):
    st = _store(tmp_path)
    rid = st.create("频道")["id"]
    ask = st.append(rid, "user", "@Agent 拆需求", who="小周")
    st.append(rid, "bot", "拆成三条了", who="Agent", reply_to=ask["id"], qid=7)
    rows = st.messages(rid)
    assert rows[1]["reply_to"] == ask["id"]
    assert rows[1]["qid"] == 7
    # 只取新增的：轮询要能只要 after 之后的部分
    assert [r["id"] for r in st.messages(rid, after=ask["id"])] == [rows[1]["id"]]


def test_history_is_what_the_agent_remembers(tmp_path):
    st = _store(tmp_path)
    rid = st.create("频道")["id"]
    st.append(rid, "user", "先看这块", who="小周")
    st.append(rid, "bot", "看完了", who="Agent")
    assert st.history(rid) == [{"role": "user", "content": "先看这块"},
                               {"role": "bot", "content": "看完了"}]


def test_restart_clears_zombie_running(tmp_path):
    """进程被杀时正在跑的那条会永远停在 running，起服务时必须清掉，否则整个队列卡死。"""
    st = _store(tmp_path)
    rid = st.create("频道")["id"]
    msg = st.append(rid, "user", "@Agent 跑个长任务", who="小周")
    q = st.queue_add(rid, msg["id"], "小周", "@Agent 跑个长任务")
    st.queue_claim()
    assert st.queue_item(q["id"])["status"] == "running"
    assert st.queue_claim() is None            # 正在跑，别人等着
    assert st.reset_stale() == 1
    assert st.queue_item(q["id"])["status"] == "error"
    assert st.queue_item(q["id"])["error"]      # 带上原因，不吞
