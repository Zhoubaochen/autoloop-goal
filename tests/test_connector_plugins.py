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


# ---------------------------------------------------------------- 管理端导入代码


def _zip_bytes(files: dict[str, str]) -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def test_import_zip_installs_and_loads(home):
    """人在管理端传一个 zip：装进用户插件目录，立刻能选到这种类型。"""
    data = _zip_bytes({"demo/connector.py": FAKE, "demo/NOTES.md": "顺手带的说明"})
    res = c.installed_report(c.install_plugin_zip(data, "demo.zip"))

    assert [p["type"] for p in res["plugins"]] == ["demo"]
    assert res["plugins"][0]["ok"] is True
    installed = home / "connector-plugins" / "demo"
    assert (installed / "connector.py").is_file()
    assert (installed / "NOTES.md").is_file()      # 同目录的附带文件一起过去
    assert "demo" in c.TYPES


def test_import_zip_with_wrapper_dir_and_root_entry(home):
    """GitHub 那种套一层的 zip 认得出来；只有根目录一个 connector.py 就用包名当类型名。"""
    nested = _zip_bytes({"demo-main/demo/connector.py": FAKE})
    res = c.install_plugin_zip(nested, "whatever.zip")
    assert [x["type"] for x in res["installed"]] == ["demo"]

    flat = _zip_bytes({"connector.py": FAKE.replace('"label": "Demo 库"',
                                                    '"label": "单文件包"')})
    res = c.install_plugin_zip(flat, "jira-conn.zip")
    assert [x["type"] for x in res["installed"]] == ["jira-conn"]
    c.reload_plugins()
    assert c.TYPES["jira-conn"]["label"] == "单文件包"


def test_import_overwrites_same_type(home):
    """同名再导一次就是升级：覆盖旧代码，并且明确告诉人覆盖了。"""
    _write_plugin(home / "connector-plugins", "demo", FAKE)
    data = _zip_bytes({"demo/connector.py": FAKE.replace("Demo 库", "Demo 库 v2")})
    res = c.install_plugin_zip(data, "demo.zip")
    assert res["installed"][0]["replaced"] is True
    c.reload_plugins()
    assert c.TYPES["demo"]["label"] == "Demo 库 v2"


def test_import_from_local_dir(home):
    """本机已经写好一个目录：指一下路径就装进去（直接给目录，或给上一层）。"""
    src = _write_plugin(home / "mine", "demo", FAKE)
    res = c.install_plugin_path(str(src))
    assert [x["type"] for x in res["installed"]] == ["demo"]
    assert (home / "connector-plugins" / "demo" / "connector.py").is_file()

    parent = home / "more"
    _write_plugin(parent, "alpha", FAKE)
    _write_plugin(parent, "beta", FAKE)
    res = c.install_plugin_path(str(parent))
    assert [x["type"] for x in res["installed"]] == ["alpha", "beta"]


def test_import_rejects_bad_packages(home):
    """路径穿越和“包里没有 connector.py”都要挡在门外，别把别人的文件写到别处。"""
    evil = _zip_bytes({"../evil/connector.py": FAKE})
    with pytest.raises(c.ConnectorError) as err:
        c.install_plugin_zip(evil, "evil.zip")
    assert err.value.code == "connector_plugin_bad_package"

    with pytest.raises(c.ConnectorError) as err:
        c.install_plugin_zip(_zip_bytes({"demo/readme.md": "没代码"}), "empty.zip")
    assert "connector.py" in err.value.message

    with pytest.raises(c.ConnectorError) as err:
        c.install_plugin_path(str(home))          # 空目录，里面没有插件
    assert err.value.code == "connector_plugin_bad_package"


# ---------------------------------------------------------------- 停用 / 删除 / 版本 / 自检


def test_disable_hides_plugin_but_keeps_code(home):
    """停用只挪目录，代码还在——用户改了一半想先关掉，不能让他丢东西。"""
    _write_plugin(home / "connector-plugins", "demo", FAKE)
    c.reload_plugins()
    assert "demo" in c.TYPES

    c.set_plugin_enabled("demo", False)
    assert "demo" not in c.TYPES
    assert [d["type"] for d in c.plugin_report()["disabled"]] == ["demo"]
    parked = home / "connector-plugins" / c.DISABLED_DIRNAME / "demo" / "connector.py"
    assert parked.is_file()

    c.set_plugin_enabled("demo", True)
    assert "demo" in c.TYPES
    assert c.plugin_report()["disabled"] == []


def test_remove_deletes_user_plugin_but_not_builtin(home):
    _write_plugin(home / "connector-plugins", "demo", FAKE)
    c.reload_plugins()
    c.remove_plugin("demo")
    assert "demo" not in c.TYPES
    assert not (home / "connector-plugins" / "demo").exists()

    with pytest.raises(c.ConnectorError) as err:
        c.remove_plugin("gitee")              # 内置的随程序走，不许删
    assert err.value.code == "connector_plugin_builtin"
    assert (c.BUILTIN_DIR / "gitee" / "connector.py").is_file()


def test_version_and_needs_are_reported_not_blocking(home):
    """版本对不上只提示不拦：插件写高了也不能让人直接没得用。"""
    older = FAKE.replace('"kinds"', '"version": "9.9.9", "needs": "99.0.0",\n    "kinds"')
    _write_plugin(home / "connector-plugins", "demo", older)
    c.reload_plugins()

    assert "demo" in c.TYPES                      # 照样能用
    plugin = c.plugins()["demo"]
    assert plugin.ok and "99.0.0" in plugin.warn
    row = [p for p in c.plugin_report()["plugins"] if p["type"] == "demo"][0]
    assert row["version"] == "9.9.9" and row["needs"] == "99.0.0"
    assert c.version_problem("0.0.1", "") == ""   # 比程序老的插件不提示


def test_doctor_reports_plugin_and_instance_problems(home):
    """自检要把「插件缺函数」「实例指向没加载的类型」「没配口令」都说出来。"""
    half = FAKE.replace("def detail(ctx, kind, key, with_comments=False):",
                        "def _detail(ctx, kind, key, with_comments=False):")
    _write_plugin(home / "connector-plugins", "demo", half)
    c.reload_plugins()
    item = c.save_connector({"name": "演示库", "type": "demo"})
    assert item["hasSecret"] is False

    d = c.doctor()
    assert d["ok"] is False
    row = [p for p in d["plugins"] if p["type"] == "demo"][0]
    assert any("detail" in x for x in row["issues"])
    inst = [x for x in d["connectors"] if x["id"] == item["id"]][0]
    assert any("口令" in x for x in inst["issues"])


def test_http_retries_429_then_gives_up(home, monkeypatch):
    """限流要自己退避重试，重试完还给限制就报成「限流」而不是笼统的 HTTP 错误。"""
    import io
    import urllib.error

    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests",
                                     {"Retry-After": "0"}, io.BytesIO(b"slow down"))

    monkeypatch.setattr(c.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(c, "RETRY_MAX_WAIT", 0.01)
    with pytest.raises(c.ConnectorError) as err:
        c._http("https://demo.example.com/x")
    assert err.value.code == "connector_rate_limited"
    assert calls["n"] == c.RETRIES + 1        # 第一次 + 重试次数


def test_http_retry_succeeds_after_503(home, monkeypatch):
    import io
    import urllib.error

    state = {"n": 0}

    class Resp:
        headers = {"Content-Type": "application/json"}

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        state["n"] += 1
        if state["n"] == 1:
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b""))
        return Resp()

    monkeypatch.setattr(c.urllib.request, "urlopen", fake_urlopen)
    data, _ = c._http("https://demo.example.com/x")
    assert data == {"ok": True} and state["n"] == 2


def test_template_is_not_loaded(home):
    """connectors/_template 是骨架，不是连接器：以下划线开头，扫目录时跳过。"""
    assert "_template" not in c.plugins()
    assert (c.BUILTIN_DIR / "_template" / "connector.py").is_file()

