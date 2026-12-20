"""Skill 目录：列子目录、认 `/名字`、把 SKILL.md 塞进现场。

这几步错一处，界面上就是「打了 / 什么都没出来」或者「选了个不存在的名字，
Agent 却硬说自己在按它做」——所以分三种情况各锁一条。
"""
from __future__ import annotations

from autoloop import skills as s


def _make(root, name, text=None):
    folder = root / name
    folder.mkdir(parents=True)
    if text is not None:
        (folder / "SKILL.md").write_text(text, encoding="utf-8")
    return folder


def test_parse_dir_blank_and_tilde(monkeypatch):
    assert s.parse_dir("") is None
    assert s.parse_dir("   ") is None
    assert str(s.parse_dir("~/skills")).endswith("skills")


def test_list_only_subdirs_and_read_desc(tmp_path):
    _make(tmp_path, "review", "---\nname: review\ndescription: 代码复审的口径\n---\n正文")
    _make(tmp_path, "nodeploy", "# 发布前检查\n第二行")
    _make(tmp_path, "_private", "x")          # 下划线开头不露
    _make(tmp_path, ".git", "x")
    (tmp_path / "notes.md").write_text("不是目录", encoding="utf-8")

    rows = s.list_skills(str(tmp_path))
    assert [r["name"] for r in rows] == ["nodeploy", "review"]
    assert rows[1]["desc"] == "代码复审的口径"
    assert rows[0]["desc"] == "发布前检查"
    assert all(r["hasSkill"] for r in rows)
    assert s.list_skills("") == []
    assert s.list_skills(str(tmp_path / "nope")) == []


def test_used_ignores_urls_and_dedupes():
    assert s.used("用 /review 看下这个") == ["review"]
    assert s.used("/review 再 /deploy") == ["review", "deploy"]
    assert s.used("/review 和 /review") == ["review"]
    assert s.used("看 https://a.example/x/y") == []      # URL 里的斜杠不算
    assert s.used("40/60 分") == []
    assert s.used("") == []


def test_context_lines_hit_miss_dir_and_no_skill_file(tmp_path):
    body = "按这个口径做：\n1. 先跑测试\n"
    _make(tmp_path, "review", "---\ndescription: 复审\n---\n" + body)
    _make(tmp_path, "bare")                    # 有目录没 SKILL.md

    lines = s.context_lines("用 /review 过一遍", str(tmp_path))
    assert any("review" in x and "要照做的内容" in x for x in lines)
    assert any("先跑测试" in x for x in lines)

    # 目录里有但没 SKILL.md：降级，不炸
    lines = s.context_lines("/bare", str(tmp_path))
    assert lines and "没有 SKILL.md" in lines[0]

    # 点了个不存在的名字：照实说，不编
    lines = s.context_lines("/nope", str(tmp_path))
    assert lines and "没有这个目录" in lines[0]

    # 没配目录 / 没点名：什么都不塞
    assert s.context_lines("用 /review", "") == []
    assert s.context_lines("普通一句话", str(tmp_path)) == []
