"""连接器与 skill 的分工：连接器只认对象，写操作靠 skill + 环境变量里的凭据。

这里锁三件事：
1. 超时放宽到 30s（内网 wiki 十几秒才回是常态）；
2. 实例/类型上配的 skill 能被解析出来，路径找得到；
3. @ 到的连接器会把凭据放进环境变量，但**不**写进给 Agent 的上下文。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from autoloop import cli
from autoloop import connectors as C

HOME_ENV = ("AGENT_AUTOLOOP_HOME",)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    for key in ("AUTOLOOP_CONNECTOR_DIRS",):
        monkeypatch.delenv(key, raising=False)
    C.clear_cache()
    C.reload_plugins()
    yield tmp_path
    C.clear_cache()
    C.reload_plugins()


def _mk(home: Path, cid: str, typ: str = "gitee", **extra) -> None:
    d = home / "connectors" / cid
    d.mkdir(parents=True, exist_ok=True)
    cfg = {"id": cid, "name": cid, "type": typ, "baseUrl": "https://gitee.com/api/v5",
           "kinds": ["i"], "enabled": True}
    cfg.update(extra)
    (d / "connector.json").write_text(__import__("json").dumps(cfg), encoding="utf-8")
    (d / "secret.json").write_text('{"token": "SECRET123"}', encoding="utf-8")


def test_timeout_is_30_seconds():
    assert C.TIMEOUT == 30.0


def test_skill_name_from_type_meta(home):
    _mk(home, "gitee")
    pub = C.get_connector("gitee")
    assert pub["skill"] == "gitee"
    # 随程序发布的 gitee 插件自带 SKILL.md，应该找得到
    assert pub["skillFile"].endswith("SKILL.md")
    assert Path(pub["skillFile"]).is_file()


def test_instance_can_override_skill(home):
    # 实例配了就用实例的；配的名字找不到文件时要能看出「配了但缺文件」，不能静默回退到类型默认
    _mk(home, "gitee2", skill="my-wiki")
    pub = C.get_connector("gitee2")
    assert pub["skill"] == "my-wiki"
    assert pub["skillFile"] == ""


def test_skill_falls_back_to_type_default(home):
    _mk(home, "gitee3", skill="")
    assert C.get_connector("gitee3")["skill"] == "gitee"


def test_env_for_carries_credentials_out_of_prompt(home):
    _mk(home, "gitee")
    env = C.env_for("看下 @gitee:i:IL4HO7 怎么回事")
    assert env["AUTOLOOP_CONN_GITEE_BASE"] == "https://gitee.com/api/v5"
    assert env["AUTOLOOP_CONN_GITEE_TOKEN"] == "SECRET123"
    # 没引用就不给
    assert C.env_for("普通一句话") == {}


def test_context_lines_points_to_skill_and_env_but_hides_token(home, monkeypatch):
    _mk(home, "gitee")

    def fake_resolve(ref, refresh=False):
        return {"ref": ref, "connector": "gitee", "kind": "i", "key": "IL4HO7",
                "label": "加文件树", "desc": "", "url": "https://gitee.com/x/y/issues/1",
                "params": {}}

    monkeypatch.setattr(C, "resolve_ref", fake_resolve)
    monkeypatch.setattr(C, "outline_ref", lambda *a, **k: {})
    monkeypatch.setattr(C, "detail_ref", lambda *a, **k: {})
    text = "\n".join(C.context_lines("看下 @gitee:i:IL4HO7"))
    assert "connector skill gitee" in text          # 告诉 Agent 手册怎么取
    assert "skill「gitee」" in text
    assert "AUTOLOOP_CONN_GITEE_BASE" in text
    assert "AUTOLOOP_CONN_GITEE_TOKEN" in text
    # 令牌本身一个字都不能出现在上下文里
    assert "SECRET123" not in text
    # 手册正文也不塞进来：一行指针，几十字
    assert "凭据从环境变量拿" not in text
    assert len(text) < 700


def test_cli_skill_prints_manual(home, capsys):
    _mk(home, "gitee")
    assert cli.main(["connector", "skill", "gitee"]) == 0
    out = capsys.readouterr().out
    assert "skill「gitee」" in out
    assert "凭据从环境变量拿" in out
    assert "SECRET123" not in out


def test_cli_skill_reports_missing_skill(home, capsys):
    _mk(home, "gitee2", skill="my-wiki")
    assert cli.main(["connector", "skill", "gitee2"]) == 1
    assert "没找到" in capsys.readouterr().err


def test_skill_can_live_in_user_skill_dir(home):
    # 候选列表里会列出 skill 目录里的 skill，查找范围必须一致：
    # 否则表单能选、保存后行上却显示「文件缺失」，等于骗人
    sd = home / "skills"
    (sd / "wiki-ops").mkdir(parents=True)
    (sd / "wiki-ops" / "SKILL.md").write_text("---\nname: wiki-ops\ndescription: 改 wiki\n---\n正文\n",
                                              encoding="utf-8")
    (home / "config.json").write_text('{"skillDir": "%s"}' % str(sd).replace("\\", "\\\\"), encoding="utf-8")
    _mk(home, "wiki", typ="confluence", skill="wiki-ops")
    pub = C.get_connector("wiki")
    assert pub["skill"] == "wiki-ops"
    assert Path(pub["skillFile"]).is_file()
    names = [s["name"] for s in C.available_skills()]
    assert "wiki-ops" in names
    # 名字打错仍然老实报缺失，不能因为 skill 目录里有一堆东西就蒙对
    _mk(home, "wiki2", typ="confluence", skill="wiki-opss")
    assert C.get_connector("wiki2")["skillFile"] == ""
