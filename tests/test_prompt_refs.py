"""提示词里的 @连接器 / /skill 在非会话页也要生效。

会话页一直能解析，但工厂工单、规则任务、目标说明这几处以前只是字符串：
`@gitee:i:IL4HO7` 和 `/autoloop` 原样进了提示词。这里锁三件事——

1. 展开只做 `@连接器:种类:id` 和 `/skill` 两类，别的 @ 不动；
2. 会话页同样的口径：只给 id/标题/链接 + skill 正文，正文和大纲不进上下文；
3. 展开发生在执行时、且只扫用户写的那几段，系统模板里的 `/路径` 不能被当成 skill。
"""
from __future__ import annotations

import pytest

from autoloop import connectors as c
from autoloop import prompt_refs as pr
from autoloop.factory.service import FactoryService

SKILL_BODY = """---
description: 把页面改成新的口径
---

# autoloop

改页面时先读 ledger.css，只改文案不动布局。
"""


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path))
    c.clear_cache()
    return tmp_path


@pytest.fixture()
def skills(tmp_path):
    root = tmp_path / "skills"
    (root / "autoloop").mkdir(parents=True)
    (root / "autoloop" / "SKILL.md").write_text(SKILL_BODY, encoding="utf-8")
    return root


def _fake_object(ref, refresh=False):
    return {"ref": ref, "label": "修掉 release 页空指针", "url": "https://gitee.com/a/b/issues/7"}


def test_no_ref_means_no_change():
    """没写引用就别动提示词——空块比一段废话强。"""
    assert pr.collect("") == ("", {})
    assert pr.collect("把发布页的空指针修掉") == ("", {})
    assert pr.attach("原文", "把发布页的空指针修掉") == "原文"


def test_skill_expands_to_body(tmp_path, skills):
    block, env = pr.collect("照 /autoloop 把文案改一遍", skill_dir=str(skills))
    assert "autoloop" in block
    assert "只改文案不动布局" in block        # SKILL.md 正文要进去，Agent 才知道规矩
    assert env == {}


def test_connector_ref_gives_link_not_body(home, monkeypatch):
    """@ 连接器只给 id + 标题 + 直达链接，正文让 Agent 按 skill 自己去取。"""
    c.save_connector({"name": "Gitee 主仓", "type": "gitee",
                      "defaultRepo": "autoloop_goal/autoloop",
                      "token": "tok-abcdef123456"})
    monkeypatch.setattr(c, "resolve_ref", _fake_object)
    block, env = pr.collect("把 @gitee:i:IL4HO7 修掉")
    assert "@gitee:i:IL4HO7" in block
    assert "修掉 release 页空指针" in block
    assert "https://gitee.com/a/b/issues/7" in block
    # 正文不能进提示词，只留一句"自己去取"
    assert "connector get" in block
    # 凭据只走环境变量：能注入子进程，但绝不能出现在提示词里
    assert env.get("AUTOLOOP_CONN_GITEE_BASE")
    assert "tok-abcdef123456" not in block


def test_unknown_connector_is_reported_not_silent(home):
    """@ 了一个不存在的实例：要说清楚现有实例是谁，否则人只会觉得「@ 了没反应」。"""
    block, _env = pr.collect("看下 @repp:r:1 这个仓库")
    assert "不是已配置的连接器" in block


def test_expand_is_idempotent(home, skills):
    """重试/续跑会带着上一次展开的块回来，不能再套一层。"""
    first, _ = pr.collect("照 /autoloop 改", skill_dir=str(skills))
    assert pr.SENTINEL in first
    again, _ = pr.collect(first, skill_dir=str(skills))
    assert pr.SENTINEL not in again


def test_system_paths_are_not_skills(tmp_path, skills, monkeypatch):
    """系统模板里的 `/opt/...`、`/api/...` 不能被当成 skill 引用——它们没有行首空白后的 /。"""
    monkeypatch.setattr("autoloop.skills.used", lambda text: [])
    block, _ = pr.collect("cd /opt/app && curl /api/health", skill_dir=str(skills))
    assert block == ""


def test_factory_agent_prompt_carries_block(tmp_path, home):
    """工单里写的引用展开后，要真的落到每个阶段的提示词前面。"""
    from autoloop.factory import service as _svc

    seen = {}

    def runner(prompt, cwd, job_id, **kw):
        seen["prompt"] = prompt
        return {"ok": True, "output": "done"}

    svc = FactoryService(tmp_path / "f", agent_runner=runner)
    _svc._TL.ref_block = "[引用对象] 用户 @ 了 gitee:i:7"
    _svc._TL.ref_env = {"GITEE_BASE": "https://gitee.com"}
    svc._agent("阶段提示词", str(tmp_path), "job1")
    assert seen["prompt"].startswith("[引用对象]")
    assert seen["prompt"].endswith("阶段提示词")

    # 没有引用时不能给提示词加空行，否则契约块的位置会飘
    _svc._TL.ref_block, _svc._TL.ref_env = "", {}
    svc._agent("阶段提示词", str(tmp_path), "job2")
    assert seen["prompt"] == "阶段提示词"
