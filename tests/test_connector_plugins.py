"""连接器是插件：目录一放就能用，主程序不用动。

锁四件事：
1. 默认用户目录 <home>/connector-plugins 里的一个文件夹 = 一个连接器类型；
2. config.json 的 connectorDirs 也能加目录（内网部署常用）；
3. 用户目录里的同名类型覆盖内置的（改内置连接器不用改程序代码，也不会被升级覆盖）；
4. 插件写坏了只有一个类型不可用，报错说清文件在哪，别的连接器照旧。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autoloop import connectors as c

FAKE = '''
TYPE = {
    "label": "Demo 库",
    "baseUrl": "https://demo.example.com",
    "auth": "token",
    "tokenHint": "演示用",
    "kinds": [{"id": "n", "label": "笔记"}],
}


def probe(ctx):
    return [{"key": "reach", "label": "连通", "ok": True,
             "detail": ctx.base_url(), "ms": 0}]


def search(ctx, kind, q, limit=20):
    rows = [("1", "第一条"), ("2", "第二条")]
    return [ctx.ref("n", k, label=t) for k, t in rows if not q or q in t][:limit]


def resolve(ctx, kind, key):
    return ctx.ref("n", key, label="笔记 " + key, desc=ctx.default_repo,
                   params={"key": key})


def detail(ctx, kind, key, with_comments=False):
    return {"ref": f"{ctx.id}:n:{key}", "label": "笔记 " + key, "url": "",
            "state": "", "labels": [], "body": "正文 " + key, "comments": []}
'''


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    c.clear_cache()
    c.reload_plugins()
    yield tmp_path
    c.reload_plugins()


def _write_plugin(root, name, code):
    folder = Path(root) / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "connector.py").write_text(code, encoding="utf-8")
    return folder


def test_user_dir_plugin_is_usable(home):
    """放一个文件夹就能新建这种连接器，四个动作都通。"""
    _write_plugin(home / "connector-plugins", "demo", FAKE)
    c.reload_plugins()

    assert "demo" in c.TYPES
    assert c.TYPES["demo"]["label"] == "Demo 库"
    assert [k["id"] for k in c.TYPES["demo"]["kinds"]] == ["n"]

    item = c.save_connector({"name": "演示库", "type": "demo", "defaultRepo": "BOOK"})
    cid = item["id"]

    steps = c.probe_connector(cid)["steps"]
    assert steps[0]["ok"] is True and steps[0]["detail"] == "https://demo.example.com"

    rows = c.search_objects(cid, "n", "第二")
    assert [r["key"] for r in rows] == ["2"]

    obj = c.resolve_ref(f"{cid}:n:7")
    assert obj["label"] == "笔记 7" and obj["params"]["key"] == "7"

    det = c.detail_ref(f"{cid}:n:7")
    assert det["body"] == "正文 7"


def test_dirs_come_from_config_file(home):
    """内网部署：config.json 里指一个目录就行，不用往程序目录塞东西。"""
    extra = home / "shared-plugins"
    _write_plugin(extra, "demo", FAKE)
    (home / "config.json").write_text(
        json.dumps({"connectorDirs": [str(extra)]}), encoding="utf-8")
    c.reload_plugins()

    assert "demo" in c.TYPES
    dirs = {d["dir"] for d in c.plugin_report()["dirs"]}
    assert str(extra) in dirs


def test_user_plugin_overrides_builtin(home):
    """同名类型以用户目录为准：想改内置连接器的行为，不用动主程序代码。"""
    custom = FAKE.replace('"label": "Demo 库"', '"label": "Gitee（我们自己的）"')
    custom = custom.replace('"kinds": [{"id": "n", "label": "笔记"}]',
                            '"kinds": [{"id": "i", "label": "Issue"}]')
    _write_plugin(home / "connector-plugins", "gitee", custom)
    c.reload_plugins()

    assert c.TYPES["gitee"]["label"] == "Gitee（我们自己的）"
    sources = {p["type"]: p["source"] for p in c.plugin_report()["plugins"]}
    assert sources["gitee"] == "user"
    assert sources["sqlite"] == "builtin"          # 别的内置类型不受影响


def test_broken_plugin_only_breaks_itself(home):
    _write_plugin(home / "connector-plugins", "demo", FAKE)
    _write_plugin(home / "connector-plugins", "broken", "TYPE = {\n")   # 语法错
    c.reload_plugins()

    assert "demo" in c.TYPES            # 好的还能用
    assert "broken" not in c.TYPES      # 坏的进不了类型列表
    bad = [p for p in c.plugin_report()["plugins"] if p["type"] == "broken"]
    assert bad and bad[0]["dir"].endswith("broken")

    with pytest.raises(c.ConnectorError) as err:
        c.save_connector({"name": "坏的", "type": "broken"})
    assert err.value.code == "connector_type_unknown"
    assert "加载失败" in err.value.hint          # 提示里点名哪个插件坏了


def test_plugin_exception_is_wrapped(home):
    """插件抛自己的异常，不能把主程序带崩，要翻成能说人话的机器码。"""
    boom = FAKE.replace("def resolve(ctx, kind, key):",
                        "def resolve(ctx, kind, key):\n    raise ValueError('插件自己炸了')")
    _write_plugin(home / "connector-plugins", "demo", boom)
    c.reload_plugins()
    item = c.save_connector({"name": "演示库", "type": "demo"})
    with pytest.raises(c.ConnectorError) as err:
        c.resolve_ref(f"{item['id']}:n:1")
    assert err.value.code == "connector_plugin_error"
    assert "插件自己炸了" in err.value.message


def test_reload_picks_up_new_plugin_without_restart(home):
    assert "demo" not in c.TYPES
    _write_plugin(home / "connector-plugins", "demo", FAKE)
    c.reload_plugins()
    assert "demo" in c.TYPES
