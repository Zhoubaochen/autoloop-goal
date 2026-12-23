"""跨服务的频道：A 的频道里坐着一个 B 家的 Agent。

用户的原话是「跑两个服务，A 复制邀请链接，B 粘上去就能看到 A 的消息，
B 的 agent 用 abc@bot 这个名字在频道里，被 @ 就由 B 回答」。

所以这几条必须成立：
1. B 粘一条链接就能加入，能看到 A 的历史消息；
2. A 里的人 @abc@bot，B 拉到之后会排一条队（真的由 B 的 Agent 干）；
3. B 的回答贴回 A，说话人是 abc@bot，且挂在那句原话下面；
4. 拉两遍不会重复；邀请撤销/过期立刻进不去。
"""

from __future__ import annotations

import json
import threading

import pytest
from flask import Flask
from werkzeug.serving import make_server

from autoloop.factory import fed
from autoloop.factory.chats import ChatStore
from autoloop.factory.rooms import RoomStore
from autoloop.factory.service import FactoryService
from autoloop.factory.web import bp


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


class Host:
    """A 那边真的跑起来的服务：B 是用 urllib 过来的，绕不过真端口。"""

    def __init__(self, tmp_path: str):
        self.app = Flask(__name__)
        self.app.register_blueprint(bp)
        self.app.extensions["factory_service"] = FactoryService(tmp_path + "/f")
        self.app.extensions["factory_chats"] = ChatStore(tmp_path + "/chat.sqlite3")
        self.store = RoomStore(tmp_path + "/rooms.sqlite3")
        # 让请求处理用的就是我们手里这个 store，不然两边看的数据不是一份
        self.app.extensions["factory_rooms"] = self.store
        self.srv = make_server("127.0.0.1", 0, self.app)
        self.port = self.srv.server_port
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()


def _link(host: Host, code: str) -> str:
    return fed.make_link(host.base, code)


def test_join_pull_and_reply_back(home, tmp_path):
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "帮我看接口", by="小王")["id"]
        a.store.append(rid, "user", "这里接口老是超时，谁看下", who="小王")
        inv = a.store.invite(rid, bot="abc@bot", by="小王")

        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        got = fed.join(b, _link(a, inv["code"]), "abc@bot")
        mirror = got["room"]
        assert mirror["id"].startswith("f")
        assert int(mirror["federated"]) == 1
        # 加入时就把历史灌进来了
        names = [m["content"] for m in b.messages(mirror["id"])]
        assert "这里接口老是超时，谁看下" in names

        # A 里的人 @ 它：B 拉到之后要排一条队，交给本机 Agent
        row = a.store.append(rid, "user", "@abc@bot 帮我把超时日志翻出来", who="小李")
        res = fed.pull(b, mirror)
        assert res["added"] == 1 and res["queued"] == 1
        q = b.queue_list(mirror["id"], live_only=True)
        assert len(q) == 1
        assert "abc@bot" not in q[0]["text"]          # 称呼已经摘掉
        assert "翻出来" in q[0]["text"]

        # 再拉一遍：同一条不能又贴一遍
        assert fed.pull(b, mirror)["added"] == 0

        # B 的 Agent 答完，回答贴回 A：说话人是 abc@bot，挂在那句原话下
        reply = "超时是连接池 5 个太小，我调到 20 了。"
        fed.push_reply(b, mirror, reply, reply_to=int(row["id"]))
        msgs = a.store.messages(rid)
        last = msgs[-1]
        assert last["content"] == reply
        assert last["who"] == "abc@bot"
        assert int(last["reply_to"]) == int(row["id"])

        # A 那边也认这个 bot 是频道成员
        assert [x["name"] for x in a.store.bots(rid)] == ["abc@bot"]


def test_self_reply_not_echoed_back(home, tmp_path):
    """B 自己贴回 A 的回答，会被 A 的 pull 原样返回；本地不能再存一遍。"""
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        mirror = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]

        fed.push_reply(b, mirror, "已经处理好了", reply_to=0)
        b.append(mirror["id"], "bot", "已经处理好了", who="abc@bot")
        got = fed.pull(b, mirror)
        assert got["added"] == 0
        said = [m["content"] for m in b.messages(mirror["id"]) if m["content"] == "已经处理好了"]
        assert len(said) == 1


def test_revoked_invite_cannot_join(home, tmp_path):
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        a.store.invite_revoke(inv["code"])
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        with pytest.raises(fed.FedError) as err:
            fed.join(b, _link(a, inv["code"]), "abc@bot")
        assert "邀请" in str(err.value)


def test_expired_invite_cannot_join(home, tmp_path):
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王", hours=1)
        # 把过期时间拨到过去，模拟「放了三天才想起来用」
        a.store._conn.execute("UPDATE room_invites SET expires='2000-01-01T00:00:00' "
                              "WHERE code=?", (inv["code"],))
        a.store._conn.commit()
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        with pytest.raises(fed.FedError):
            fed.join(b, _link(a, inv["code"]), "abc@bot")


def test_bad_link_is_explained(home):
    with pytest.raises(ValueError) as err:
        fed.parse_link("abc@bot")
    assert "code" in str(err.value)
    with pytest.raises(ValueError) as err2:
        fed.parse_link("")
    assert "邀请链接" in str(err2.value)


def test_mentions_full_and_short_name():
    assert fed.mentions("@abc@bot 看下", "abc@bot")
    assert fed.mentions("@abc 看下", "abc@bot")
    assert fed.mentions("＠abc 看下", "abc@bot")      # 全角 @
    assert not fed.mentions("@abcd 看下", "abc@bot")  # 前缀相同不算
    assert not fed.mentions("abc@bot 看下", "abc@bot")  # 没有 @ 不算
    assert fed.strip_mention("@abc@bot 帮我看下", "abc@bot") == "帮我看下"


def test_invite_link_contains_code_and_room_page(home, tmp_path):
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        a.store.append(rid, "user", "有个事", who="小王")
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        link = _link(a, inv["code"])
        base, code = fed.parse_link(link)
        assert code == inv["code"] and base == a.base
        # 链接点开是一张说明页：谁点都不会 404
        resp = a.app.test_client().get(f"/factory/fed?c={inv['code']}")
        assert resp.status_code == 200
        assert "abc@bot" in resp.get_data(as_text=True)


def test_fed_api_does_not_need_passcode(home, tmp_path):
    """A 开了口令也拦不住 B：fed 那几个接口凭的是 code，不是会话。"""
    from autoloop.security import FED_PREFIX, Guard

    g = Guard(bind_host="0.0.0.0", port=4200, require_auth=True)
    assert g.check("POST", FED_PREFIX + "handshake", {"Host": "10.0.0.9:4200"},
                   remote="10.0.0.5") is None
    # 别的东西照旧要口令
    blocked = g.check("GET", "/factory/api/rooms", {"Host": "10.0.0.9:4200"},
                      remote="10.0.0.5")
    assert blocked and blocked[0] == 401


def test_mirror_room_listed_with_flag(home, tmp_path):
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        mirror = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]
        row = [r for r in b.list() if r["id"] == mirror["id"]][0]
        assert int(row["federated"]) == 1
        assert b.federated_rooms() and b.federated_rooms()[0]["id"] == mirror["id"]


def test_cursor_advances_so_pull_is_idempotent(home, tmp_path):
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        mirror = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]
        for i in range(3):
            a.store.append(rid, "user", f"第{i}条", who="小王")
        assert fed.pull(b, mirror)["added"] == 3
        got = b.get(mirror["id"])
        assert int(got["cursor"]) > 0
        assert fed.pull(b, b.get(mirror["id"]))["added"] == 0

        # 元信息里记着对面那条的 id，回帖才对得上
        rows = [m for m in b.messages(mirror["id"]) if m["content"] == "第2条"]
        assert json.loads(rows[0]["meta"])["fed_id"] > 0
