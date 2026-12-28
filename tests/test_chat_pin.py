"""钉住一句话：存储、历史排除、提示词注入。

钉住的语义是「这句每轮都必须带给 Agent、不被上下文压缩吃掉」，
所以三件事都要成立：存得住、不重复出现、两条路（意图识别 / 真干活）都带。
"""
from pathlib import Path

from autoloop.factory import assistant as A
from autoloop.factory.chats import ChatStore


def _store(tmp_path: Path) -> ChatStore:
    return ChatStore(tmp_path / "chat.sqlite3")


def _seed(st: ChatStore) -> tuple[str, int, int]:
    cid = st.create(title="t", agent="", actor="local")["id"]
    a = st.append(cid, "user", "报价一律按 A 表", "")["id"]
    st.append(cid, "bot", "好。", "")
    b = st.append(cid, "user", "第二句", "")["id"]
    return cid, a, b


def test_pin_roundtrip(tmp_path):
    st = _store(tmp_path)
    cid, a, b = _seed(st)
    assert [p["id"] for p in st.pinned(cid)] == []
    row = st.set_pin(cid, a, True)
    assert row and int(row.get("pin") or 0) == 1
    assert [p["id"] for p in st.pinned(cid)] == [a]
    # messages() 里也带着标记：页面靠它画「已钉住」
    flags = {m["id"]: int(m.get("pin") or 0) for m in st.messages(cid)}
    assert flags[a] == 1 and flags[b] == 0
    assert st.set_pin(cid, a, False)["pin"] == 0
    assert st.pinned(cid) == []


def test_pin_excluded_from_history(tmp_path):
    st = _store(tmp_path)
    cid, a, b = _seed(st)
    st.set_pin(cid, a, True)
    kept = " | ".join(str(r.get("content") or "") for r in st.history(cid, skip_ids={a}))
    assert "报价一律按 A 表" not in kept
    assert "第二句" in kept


def test_pins_block_kept_whole():
    pins = [{"id": 1, "role": "user", "content": "口径以 A 表为准", "by": "我"}]
    block = A._pins_block(pins)
    assert "【用户钉住的话】" in block and "口径以 A 表为准" in block
    # 长句不截断：钉住的就是要原样带到
    long = "很长的钉住内容" * 200
    assert long in A._pins_block([{"id": 2, "role": "user", "content": long}])
    assert A._pins_block([]) == ""


def test_pins_inject_into_both_prompts():
    pins = [{"id": 1, "role": "user", "content": "口径以 A 表为准", "by": "我"}]
    hist = [{"role": "user", "content": "旧问题"}, {"role": "bot", "content": "旧回答"}]
    intent = A._prompt("现在怎么样", "ctx", history=hist, pins=pins)
    task = A._task_prompt("现在怎么样", "ctx", history=hist, pins=pins)
    for text in (intent, task):
        assert "【用户钉住的话】" in text
        assert text.count("口径以 A 表为准") == 1
