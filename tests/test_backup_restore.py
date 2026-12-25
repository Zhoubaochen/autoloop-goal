"""备份恢复端到端：备份出来必须带 WAL 里的数据、带工厂数据，恢复回去必须能读。

这一组测试针对的都是「以为备份了、其实恢复不了」的情况：
- WAL 里的最新事务没进包（拷文件方式）
- 工厂数据（项目/工单/附件）不在备份范围
- 恢复时旧的 -wal 留在原地，套到新库上把库读坏
- 恢复只覆盖、不删除，备份之后新增的数据变成幽灵
"""
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from autoloop import backup


def _make_db(home: Path, rows=(1,), keep_open=False):
    """造一个真在 WAL 模式下的库；keep_open=True 时数据只落在 -wal 里。"""
    conn = sqlite3.connect(str(home / "autoloop.db"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE facts(id INTEGER PRIMARY KEY, body TEXT)")
    for i in rows:
        conn.execute("INSERT INTO facts(body) VALUES(?)", (f"row{i}",))
    conn.commit()
    return conn


@pytest.fixture()
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    (h / "config.json").write_text('{"listen":"127.0.0.1"}', encoding="utf-8")
    (h / "rules.json").write_text("[]", encoding="utf-8")
    (h / "logs").mkdir()
    (h / "logs" / "hub.log").write_text("hello\n", encoding="utf-8")
    # 工厂数据：项目、工单、工作副本（应被排除）
    proj = h / "factory" / "p1"
    (proj / "tickets" / "t1").mkdir(parents=True)
    (proj / "project.json").write_text('{"id":"p1","name":"演示"}', encoding="utf-8")
    (proj / "tickets" / "t1" / "ticket.json").write_text('{"id":"t1"}', encoding="utf-8")
    (proj / "work").mkdir()
    (proj / "work" / "big.bin").write_bytes(b"x" * 2048)
    return h


def test_backup_includes_wal_data_and_factory(home):
    conn = _make_db(home, rows=(1, 2))
    try:
        z = backup.create(home)
    finally:
        conn.close()
    with zipfile.ZipFile(z) as zf:
        names = zf.namelist()
        raw = zf.read("autoloop.db")
    assert "factory/p1/project.json" in names
    assert "factory/p1/tickets/t1/ticket.json" in names
    assert not any("factory/p1/work/" in n for n in names), "工作副本不该进包"
    assert not any(n.endswith("-wal") for n in names), "不该把 wal 当独立文件打包"

    restored = home.parent / "probe.db"
    restored.write_bytes(raw)
    c = sqlite3.connect(str(restored))
    try:
        assert c.execute("SELECT count(*) FROM facts").fetchone()[0] == 2, "WAL 里的行必须进包"
    finally:
        c.close()


def test_restore_clears_stale_wal(home):
    """恢复时若旧 -wal 还在，SQLite 会拿旧日志套新库，直接把库读坏。"""
    conn = _make_db(home, rows=(1, 2, 3))
    z = backup.create(home)
    conn.close()

    # 模拟「恢复前服务被硬杀」：留一个和新库不匹配的 wal
    (home / "autoloop.db-wal").write_bytes(b"\x00" * 4096)
    (home / "autoloop.db-shm").write_bytes(b"\x00" * 4096)

    res = backup.restore(home, z, force=True)
    assert res["restored"] > 0
    assert not (home / "autoloop.db-wal").exists(), "旧 wal 必须清掉"
    c = sqlite3.connect(str(home / "autoloop.db"))
    try:
        assert c.execute("SELECT count(*) FROM facts").fetchone()[0] == 3
    finally:
        c.close()


def test_restore_brings_back_factory_data(home):
    z = backup.create(home)
    (home / "factory" / "p1" / "project.json").unlink()
    (home / "factory" / "p1" / "tickets" / "t1" / "ticket.json").unlink()

    res = backup.restore(home, z, force=True)
    assert json.loads((home / "factory" / "p1" / "project.json").read_text(encoding="utf-8"))["id"] == "p1"
    assert (home / "factory" / "p1" / "tickets" / "t1" / "ticket.json").is_file()
    assert res["leftovers"] == [] or all("p1" not in x for x in res["leftovers"])


def test_restore_reports_leftovers(home):
    """备份之后新造的东西不会被删掉，必须明说，别让人以为恢复没生效。"""
    z = backup.create(home)
    (home / "factory" / "p2").mkdir(parents=True)
    (home / "factory" / "p2" / "project.json").write_text('{"id":"p2"}', encoding="utf-8")

    res = backup.restore(home, z, force=True)
    assert any("p2" in x for x in res["leftovers"])
    assert (home / "factory" / "p2" / "project.json").is_file()


def test_stage_and_apply_pending(home):
    z = backup.create(home)
    res = backup.restore(home, z, force=True)  # 先确认包本身可用
    assert res["restored"] > 0

    (home / "factory" / "p1" / "project.json").write_text('{"id":"p1","name":"改坏了"}',
                                                          encoding="utf-8")
    pending = backup.stage(home, z, actor="admin")
    assert backup.read_pending(home)["sha256"] == pending["sha256"]

    applied = backup.apply_pending(home)
    assert applied["restored"] > 0
    assert backup.read_pending(home) is None, "应用完要清掉登记"
    name = json.loads((home / "factory" / "p1" / "project.json").read_text(encoding="utf-8"))["name"]
    assert name == "演示"


def test_pending_rejects_tampered_package(home):
    z = backup.create(home)
    backup.stage(home, z)
    # 登记之后再改包，必须拒绝，不能拿一个面目全非的包覆盖生产数据
    with z.open("ab") as f:
        f.write(b"tamper")
    with pytest.raises(ValueError):
        backup.apply_pending(home)


def test_rejects_bad_package(home, tmp_path):
    bogus = tmp_path / "bogus.zip"
    with zipfile.ZipFile(bogus, "w") as zf:
        zf.writestr("manifest.json", "{}")
    with pytest.raises(ValueError):
        backup.restore(home, bogus, force=True)


def test_restore_refuses_path_traversal(home, tmp_path):
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("manifest.json", json.dumps(
            {"version": "0.0.1", "files": [{"path": "../escaped.txt", "size": 1, "sha256": ""}]}))
        zf.writestr("../escaped.txt", "x")
    with pytest.raises(ValueError):
        backup.restore(home, evil, force=True)
    assert not (home.parent / "escaped.txt").exists()


# ---------------------------------------------------------------- 近期新增的数据别漏


def test_backup_includes_matter_ledger(home):
    """事项台账是用户一条条口述攒的事实，丢了没法重算：登记表和表本身都要进包。"""
    (home / "matters.json").write_text(
        '{"matters":[{"matter":"告警","sheet":"x"}]}', encoding="utf-8")
    sheets = home / "事项表格"
    (sheets / ".backup").mkdir(parents=True)
    (sheets / "运维台账.xlsx").write_bytes(b"PK\x03\x04fake-xlsx")
    (sheets / ".backup" / "运维台账-20261225-101500.xlsx").write_bytes(b"PK\x03\x04old")

    z = backup.create(home)
    with zipfile.ZipFile(z) as zf:
        names = zf.namelist()
    assert "matters.json" in names, "登记表没进包，恢复后一类事都对不上表"
    assert "事项表格/运维台账.xlsx" in names
    assert "事项表格/.backup/运维台账-20261225-101500.xlsx" in names, "删列前的副本也要留"


def _make_chat_db(home: Path, rows=(1,), keep_open=False):
    conn = sqlite3.connect(str(home / "chat.sqlite3"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, body TEXT)")
    for i in rows:
        conn.execute("INSERT INTO messages(body) VALUES(?)", (f"m{i}",))
    conn.commit()
    return conn


def test_backup_includes_connectors_and_plugin_code(home):
    """连接器实例（口令）和自写插件代码：丢了就得重配重写，必须在包里。"""
    (home / "connectors" / "gitee").mkdir(parents=True)
    (home / "connectors" / "gitee" / "connector.json").write_text(
        '{"id":"gitee","type":"gitee"}', encoding="utf-8")
    (home / "connectors" / "gitee" / "secret.json").write_text(
        '{"token":"tk"}', encoding="utf-8")
    plugin = home / "connector-plugins" / "jira"
    plugin.mkdir(parents=True)
    (plugin / "connector.py").write_text("TYPE = {}\n", encoding="utf-8")
    parked = home / "connector-plugins" / "_disabled" / "old"
    parked.mkdir(parents=True)
    (parked / "connector.py").write_text("TYPE = {}\n", encoding="utf-8")

    z = backup.create(home)
    with zipfile.ZipFile(z) as zf:
        names = zf.namelist()
    assert "connectors/gitee/connector.json" in names
    assert "connectors/gitee/secret.json" in names
    assert "connector-plugins/jira/connector.py" in names
    assert "connector-plugins/_disabled/old/connector.py" in names, "停用的插件也是自己的代码"

    # 删干净再恢复，必须原样回来
    import shutil
    shutil.rmtree(home / "connector-plugins")
    shutil.rmtree(home / "connectors")
    backup.restore(home, z, force=True)
    assert (home / "connectors" / "gitee" / "secret.json").is_file()
    assert (home / "connector-plugins" / "jira" / "connector.py").is_file()
    assert (home / "connector-plugins" / "_disabled" / "old" / "connector.py").is_file()


def test_backup_includes_chat_db_with_wal(home):
    """聊天记录单独一个库：以前没进备份范围，恢复完聊天全空。"""
    conn = _make_chat_db(home, rows=(1, 2))
    try:
        z = backup.create(home)
    finally:
        conn.close()
    with zipfile.ZipFile(z) as zf:
        names = zf.namelist()
        raw = zf.read("chat.sqlite3")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    assert "chat.sqlite3" in names
    assert not any(n.startswith("chat.sqlite3-") for n in names)
    assert manifest["dbs"] == ["autoloop.db", "chat.sqlite3"] or \
        "chat.sqlite3" in manifest["dbs"]

    probe = home.parent / "chat-probe.db"
    probe.write_bytes(raw)
    c = sqlite3.connect(str(probe))
    try:
        assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
    finally:
        c.close()


def test_restore_clears_stale_chat_wal(home):
    conn = _make_chat_db(home, rows=(1,))
    z = backup.create(home)
    conn.close()

    (home / "chat.sqlite3-wal").write_bytes(b"\x00" * 4096)
    backup.restore(home, z, force=True)
    assert not (home / "chat.sqlite3-wal").exists()
    c = sqlite3.connect(str(home / "chat.sqlite3"))
    try:
        assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    finally:
        c.close()


def test_inspect_says_what_is_inside(home):
    """恢复前先看一眼：包里有不有连接器/聊天库，人要能判断该不该恢复。"""
    (home / "connectors" / "gitee").mkdir(parents=True)
    (home / "connectors" / "gitee" / "connector.json").write_text("{}", encoding="utf-8")
    z = backup.create(home)
    info = backup.inspect(z)
    assert info["has_connectors"] is True
    assert info["has_plugins"] is False
    assert info["schema"] == backup.SCHEMA


def test_create_does_not_clobber_same_second_backup(home):
    """同一秒连备两次（或恢复前的自动备份撞上手动的）不能互相覆盖。"""
    z1 = backup.create(home)
    z2 = backup.create(home)
    assert z1 != z2
    assert z1.is_file() and z2.is_file()

