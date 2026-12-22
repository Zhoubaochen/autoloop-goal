"""拍板事件流的单测：过滤、溢出、通知翻译、SSE 帧。

不起服务、不连网，只测总线本身——它错了，监听器收到什么都是错的。
"""

from itertools import islice
from types import SimpleNamespace

from autoloop import watch


def teardown_function(_func=None):
    """每个用例后把订阅清干净，避免互相影响。"""
    for sid in list(getattr(watch, "_subs", {}).keys()):
        watch.unsubscribe(sid)


def _drain(sub):
    out = []
    while True:
        try:
            out.append(sub.q.get_nowait())
        except Exception:
            return out


def test_只把事件发给关注它的订阅者():
    _, a = watch.subscribe(["周报提醒"])
    _, b = watch.subscribe(["发布巡检"])
    _, all_ = watch.subscribe()
    watch.publish({"type": "ask", "rule": "周报提醒", "card": "c1"})
    assert [e["card"] for e in _drain(a)] == ["c1"]
    assert _drain(b) == []
    assert [e["card"] for e in _drain(all_)] == ["c1"]


def test_没有订阅任何任务就等于全都要():
    _, sub = watch.subscribe([])
    assert sub.wants("随便哪个") is True
    _, one = watch.subscribe(["周报提醒"])
    assert one.wants("周报提醒") is True
    assert one.wants("别的任务") is False


def test_序号按订阅者各自递增():
    _, sub = watch.subscribe()
    watch.publish({"type": "ask", "rule": "r1"})
    watch.publish({"type": "ask", "rule": "r2"})
    assert [e["seq"] for e in _drain(sub)] == [1, 2]


def test_积压超上限丢最旧的并记数():
    _, sub = watch.subscribe()
    for i in range(watch.MAX_PENDING + 3):
        watch.publish({"type": "ask", "rule": "r", "card": "c%d" % i})
    got = _drain(sub)
    assert len(got) == watch.MAX_PENDING
    assert got[-1]["card"] == "c%d" % (watch.MAX_PENDING + 2)   # 最新的还在
    assert sub.dropped == 3                                     # 旧的丢了 3 条


def test_取消订阅后不再收到():
    sid, sub = watch.subscribe()
    watch.unsubscribe(sid)
    assert watch.publish({"type": "ask", "rule": "r"}) == 0
    assert _drain(sub) == []


def test_拍板通知翻成事件():
    ev = watch.event_from_notice({
        "kind": "ask", "rule": "周报提醒", "job": "job-1",
        "card": {"id": "card-1", "title": "要发这封邮件吗", "text": "发不发",
                 "options": ["发", "不发"]},
    })
    assert ev["type"] == "ask"
    assert ev["rule"] == "周报提醒"
    assert ev["card"] == "card-1"
    assert ev["options"] == ["发", "不发"]
    assert ev["at"]


def test_拍板结果也能进流():
    ev = watch.event_from_notice({"kind": "answer", "rule": "发布巡检",
                                  "job": "job-2", "text": "收到你的选择：继续"})
    assert ev["type"] == "answer"
    assert "继续" in ev["text"]


def test_结果通知不进拍板流():
    """普通结果通知不算拍板，别拿它去打扰人。"""
    assert watch.event_from_notice({"kind": "notice", "text": "跑完了"}) is None
    assert watch.event_from_notice({"kind": "event", "type": "tick"}) is None
    assert watch.publish_notice({"kind": "notice", "text": "跑完了"}) == 0


def test_SSE帧带retry心跳和数据():
    _, sub = watch.subscribe()
    gen = watch.frames(sub, heartbeat=0.01)
    assert next(gen).startswith("retry: ")
    assert next(gen).startswith(": hello")
    watch.publish({"type": "ask", "rule": "r", "card": "c9"})
    frame = next(gen)
    assert frame.startswith("id: 1\ndata: ")
    assert '"card": "c9"' in frame
    assert frame.endswith("\n\n")
    # 没有事件时靠心跳保活，客户端据此判断连接没死
    assert next(gen).startswith(": ping")


def test_漏事件会补一条gap():
    _, sub = watch.subscribe()
    sub.q = sub.q.__class__(maxsize=1)          # 用小队列制造溢出
    watch.publish({"type": "ask", "rule": "r", "card": "a"})
    watch.publish({"type": "ask", "rule": "r", "card": "b"})
    gen = watch.frames(sub, heartbeat=0.01)
    list(islice(gen, 2))                        # 跳过 retry/hello
    assert '"card": "b"' in next(gen)
    assert '"type": "gap"' in next(gen)


def test_任务清单按名字排序并说明触发方式():
    # 真实环境里 rule.when 是 config.When（dataclass），不是 dict
    from autoloop.config import When
    rules = {
        "周报提醒": SimpleNamespace(enabled=True, agent="mockagent",
                                when=When(cron="0 18 * * 5")),
        "会议提醒": SimpleNamespace(enabled=False, agent="",
                                when=When(dirs=["/tmp"], manual=True)),
    }
    out = watch.list_rules(SimpleNamespace(rules=rules))
    # 按码位排序（不引拼音库），只要稳定就行
    assert [r["name"] for r in out] == ["会议提醒", "周报提醒"]
    by_name = {r["name"]: r for r in out}
    assert by_name["周报提醒"]["when"] == "定时 0 18 * * 5"
    assert by_name["周报提醒"]["enabled"] is True
    assert by_name["会议提醒"]["when"] == "文件变化、可手动"
    assert by_name["会议提醒"]["enabled"] is False


def test_空的when不会印出一坨repr():
    from autoloop.config import When
    assert watch._when_text(When()) == ""
    assert watch._when_text(When(interval=60)) == ""
    assert watch._when_text(None) == ""
    assert watch._when_text({"cron": "0 9 * * 1-5"}) == "定时 0 9 * * 1-5"
