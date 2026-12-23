"""跨服务频道的硬化：把「看着能用、出事才发现」的几个口子堵上。

每条对应一个真实会踩到的场景：
1. 拿着 abc 的邀请却自称 xyz@bot —— 冒充；
2. 一张邀请贴到两台机器 —— 两个同名 bot 同时答同一句话；
3. 积压超过一次能拉的量 —— 中间那段静默丢失；
4. 镜像里的时间全是「拉到的那一刻」；
5. 引用跨节点后对不上原话；
6. 同一张邀请粘两遍 —— 列表里长出两个一样的镜子；
7. 被请出去以后还能继续读 —— 踢人不干净；
8. 邀请链接被指向本机/元数据地址 —— SSRF。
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
    """A 那边真跑起来的服务：B 是用 urllib 过来的，绕不过真端口。"""

    def __init__(self, tmp_path: str):
        self.app = Flask(__name__)
        self.app.register_blueprint(bp)
        self.app.extensions["factory_service"] = FactoryService(tmp_path + "/f")
        self.app.extensions["factory_chats"] = ChatStore(tmp_path + "/chat.sqlite3")
        self.store = RoomStore(tmp_path + "/rooms.sqlite3")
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


def test_bot_name_is_bound_by_invite(home, tmp_path):
    """邀请上写的是 abc@bot，就不能用 xyz@bot 的身份混进来。"""
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        with pytest.raises(fed.FedError) as err:
            fed.join(b, _link(a, inv["code"]), "xyz@bot")
        assert err.value.code == "bot_mismatch"
        assert a.store.bots(rid) == []


def test_one_invite_serves_one_machine(home, tmp_path):
    """同一个 code 贴到第二台机器上要被挡住，否则两台同名 bot 会一起答。"""
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b1 = RoomStore(str(tmp_path / "B1" / "rooms.sqlite3"))
        fed.join(b1, _link(a, inv["code"]), "abc@bot")
        b2 = RoomStore(str(tmp_path / "B2" / "rooms.sqlite3"))
        with pytest.raises(fed.FedError) as err:
            fed.join(b2, _link(a, inv["code"]), "abc@bot")
        assert err.value.code == "invite_taken"


def test_backlog_bigger_than_one_batch_is_not_skipped(home, tmp_path):
    """250 条积压：一条都不能丢，顺序也要对。"""
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        mirror = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]
        for i in range(250):
            a.store.append(rid, "user", f"第{i}条", who="小王")
        fed.pull(b, b.get(mirror["id"]))
        got = [m["content"] for m in b.messages(mirror["id"]) if m["content"].startswith("第")]
        assert len(got) == 250
        assert got[0] == "第0条" and got[-1] == "第249条"
        # 光标追平，且没有跳号
        assert int(b.get(mirror["id"])["cursor"]) == int(a.store.messages(rid)[-1]["id"])


def test_mirror_keeps_source_time(home, tmp_path):
    """镜像里的时间要是对面发的那一刻，不是「我拉到的那一刻」。"""
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        a.store.append(rid, "user", "昨天的结论", who="小王", ts="2024-05-01T09:30:00")
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        mirror = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]
        row = [m for m in b.messages(mirror["id"]) if m["content"] == "昨天的结论"][0]
        assert row["ts"] == "2024-05-01T09:30:00"


def test_reply_chain_maps_to_local_message(home, tmp_path):
    """A 里「回某条」，到 B 的镜子里要指回本机那条，不能是个对不上的 id。"""
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        q = a.store.append(rid, "user", "接口为什么超时", who="小王")
        a.store.append(rid, "bot", "连接池太小", who="abc@bot", reply_to=int(q["id"]))
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        mirror = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]
        rows = b.messages(mirror["id"])
        asked = [m for m in rows if m["content"] == "接口为什么超时"][0]
        answer = [m for m in rows if m["content"] == "连接池太小"][0]
        assert int(answer["reply_to"]) == int(asked["id"])


def test_same_link_joined_twice_keeps_one_mirror(home, tmp_path):
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        a.store.append(rid, "user", "只有一条", who="小王")
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        first = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]["id"]
        second = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]["id"]
        assert first == second
        assert len(b.federated_rooms()) == 1
        hits = [m for m in b.messages(first) if m["content"] == "只有一条"]
        assert len(hits) == 1


def test_removed_bot_sees_it_and_stops(home, tmp_path):
    """被请出去：不能再拉，本地要留一句人话，输入框那边才知道传不过去。"""
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        mirror = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]
        # 踢人：成员删掉，邀请也得一起作废，否则旧 code 还能回来
        a.store.bot_leave(rid, "abc@bot")
        a.store.invite_revoke_bot(rid, "abc@bot")
        assert a.store.invites(rid) == []
        res = fed.pull(b, b.get(mirror["id"]))
        # 邀请被作废 → code_invalid；只删成员没撤邀请 → bot_removed。两种都算「断了」
        assert res.get("state") in ("bot_removed", "code_invalid")
        assert b.get(mirror["id"])["remote_state"] == "removed"
        said = [m for m in b.messages(mirror["id"]) if m["who"] == "系统"]
        assert said and "移出" in said[-1]["content"]


def test_link_rejects_internal_targets(home):
    """邀请链接是唯一让人手输地址的地方，不能变成打内网的跳板。"""
    with pytest.raises(ValueError) as err:
        fed.parse_link("http://169.254.169.254/latest/meta-data?c=inv-abc")
    assert "不能" in str(err.value)
    with pytest.raises(ValueError) as err2:
        fed.parse_link("http://user:pw@10.0.0.5:4200/factory/fed?c=inv-abc")
    assert "账号密码" in str(err2.value)
    base, code = fed.parse_link("http://10.0.0.5:4200/factory/fed?c=inv-abc")
    assert base == "http://10.0.0.5:4200" and code == "inv-abc"


def test_quote_crosses_the_wire(home, tmp_path):
    """A 里「引用某句」再到 B，引用框里还得是那句原话，id 要对上本机那条。"""
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        q = a.store.append(rid, "user", "接口为什么超时", who="小王")
        a.store.append(rid, "user", "刚才那句再解释下", who="小李",
                       meta=json.dumps({"quote": {"id": int(q["id"]), "by": "小王",
                                                  "text": "接口为什么超时"}},
                                       ensure_ascii=False))
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        mirror = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]
        rows = b.messages(mirror["id"])
        asked = [m for m in rows if m["content"] == "接口为什么超时"][0]
        quoted = [m for m in rows if m["content"] == "刚才那句再解释下"][0]
        got = json.loads(quoted["meta"])["quote"]
        assert got["text"] == "接口为什么超时"
        assert got["by"] == "小王"
        assert int(got["id"]) == int(asked["id"])


def test_channel_rename_follows(home, tmp_path):
    """A 改了频道名，B 的镜子跟着改，不能一直显示加入那天的名字。"""
    with Host(str(tmp_path / "A")) as a:
        rid = a.store.create("产品需求", "", by="小王")["id"]
        inv = a.store.invite(rid, bot="abc@bot", by="小王")
        b = RoomStore(str(tmp_path / "B" / "rooms.sqlite3"))
        mirror = fed.join(b, _link(a, inv["code"]), "abc@bot")["room"]
        a.store.update(rid, name="产品需求 v2")
        a.store.append(rid, "user", "换个名字", who="小王")
        fed.pull(b, b.get(mirror["id"]))
        assert b.get(mirror["id"])["name"] == "产品需求 v2"
