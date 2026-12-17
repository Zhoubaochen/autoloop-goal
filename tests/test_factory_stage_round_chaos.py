"""阶段轮次的混沌测试：脏 attempt、重复流水号、并发读写、垃圾参数。

0.22.30 把「第几轮」从工单全局改成按阶段算，`_stage_round()` 是新加的一段
计数逻辑，最怕两种情况：attempt.json 被写坏（count 少算/多算）和并发时读到
半截数据。这里把这层压一遍，保证坏数据下仍给出一个能用、不为 0 的轮次。
"""

from __future__ import annotations

import json
import random
import threading
import time

import pytest

from autoloop.factory.service import FactoryService

STAGES = ["analysis", "design", "dev", "test", "review"]


def _svc(tmp_path, runner=None):
    return FactoryService(
        tmp_path / "f",
        agent_runner=runner or (lambda p, cwd, j, cancel=None: {"ok": True, "output": "x"}),
    )


def _project(svc, pid="p1"):
    svc.store.save_project({"id": pid, "name": pid, "repo": "", "baseBranch": "main"})


def _ticket(svc, tid="t_100", pid="p1"):
    svc.store.save_ticket({"id": tid, "project": pid, "title": "轮次", "brief": "",
                           "acceptance": [], "status": "queued", "stage": "dev"})


def _attempt(svc, n, stage, attempt=None, pid="p1", tid="t_100", **extra):
    body = {"attempt": n if attempt is None else attempt, "stage": stage,
            "status": "done", "startedAt": "", "endedAt": ""}
    body.update(extra)
    svc._save_attempt(pid, tid, n, body) if hasattr(svc, "_save_attempt") else svc.store.save_attempt(pid, tid, n, body)


def _bruteforce(rows, stage, n):
    hit = [r for r in rows
           if str(r.get("stage") or "") == str(stage)
           and int(r.get("attempt") or 0) <= int(n)]
    return len(hit) or 1


@pytest.mark.parametrize("seed", range(6))
def test_stage_round_matches_bruteforce_on_random_data(tmp_path, seed):
    """随机造几百组 attempt（含重复号、跳号、脏 stage），计数必须和暴力口径一致。"""
    rnd = random.Random(seed)
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc)
    rows = []
    for i in range(1, 26):
        stage = rnd.choice(STAGES + [None, "", "bogus", 123])
        attempt = rnd.choice([i, i, max(0, i - 1), i * 2])
        _attempt(svc, i, stage, attempt=attempt)
        rows.append({"stage": stage, "attempt": attempt})
    for _ in range(40):
        stage = rnd.choice(STAGES + [None, "", "bogus"])
        n = rnd.choice([0, 1, 5, 13, 25, 999])
        assert svc._stage_round("p1", "t_100", stage, n) == _bruteforce(rows, stage, n)


def test_stage_round_never_returns_zero(tmp_path):
    """没跑过的段也不能是 0——提示词里写「第 0 轮」比写错还糟。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc)
    for stage in STAGES + [None, "", "不存在"]:
        assert svc._stage_round("p1", "t_100", stage, 1) >= 1
    assert svc._stage_round("p1", "没有这个工单", "dev", 3) == 1


def test_stage_round_with_garbage_attempt_json(tmp_path):
    """attempt.json 被写成数组/字符串/缺字段/坏字符串数字，都不能抛。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc)
    _attempt(svc, 1, "dev")
    bad = [
        ["not", "a", "dict"],
        "纯字符串",
        {"stage": ["dev"], "attempt": 2},
        {"stage": "dev", "attempt": "abc"},
        {"stage": "dev", "attempt": None},
        {"attempt": 3},
        {"stage": "dev", "attempt": 1e309 if False else "999999999999999999999"},
    ]
    for i, body in enumerate(bad, start=2):
        d = svc.store.attempt_dir("p1", "t_100", i)
        d.mkdir(parents=True, exist_ok=True)
        (d / "attempt.json").write_text(json.dumps(body), encoding="utf-8")
    # 坏 json 文本
    d20 = svc.store.attempt_dir("p1", "t_100", 20)
    d20.mkdir(parents=True, exist_ok=True)
    (d20 / "attempt.json").write_text("{", encoding="utf-8")
    assert svc._stage_round("p1", "t_100", "dev", 100) >= 1


def test_prompts_and_outputs_survive_bogus_attempt_param(tmp_path):
    """URL 上 ?attempt=-1 / 99 / 1e9 这类值不能把接口打 500。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc)
    _attempt(svc, 1, "dev")
    for bad in (-1, 0, 99, 10 ** 9, 2 ** 62):
        assert "prompts" in svc.ticket_prompts("p1", "t_100", bad)
        assert "outputs" in svc.ticket_outputs("p1", "t_100", bad)


def test_stage_round_under_concurrent_writes(tmp_path):
    """一边写 attempt 一边算轮次：不抛异常，结果单调不减。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc)
    stop = threading.Event()
    errors = []

    def writer():
        i = 0
        while not stop.is_set() and i < 30:
            i += 1
            try:
                _attempt(svc, i, "dev" if i % 2 else "test")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

    def reader():
        last = 0
        while not stop.is_set():
            try:
                v = svc._stage_round("p1", "t_100", "dev", 10 ** 6)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
                return
            assert v >= last
            last = v
            time.sleep(0.002)

    ts = [threading.Thread(target=writer)] + [threading.Thread(target=reader) for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts[:-1]:
        t.join(30)
    stop.set()
    for t in ts:
        t.join(30)
    assert not errors, errors


def test_stage_round_ignores_attempts_newer_than_current(tmp_path):
    """回退重做时，比本轮晚的 attempt 不能算进本段轮次。"""
    svc = _svc(tmp_path)
    _project(svc)
    _ticket(svc)
    for n in range(1, 7):
        _attempt(svc, n, "dev")
    assert svc._stage_round("p1", "t_100", "dev", 3) == 3
    assert svc._stage_round("p1", "t_100", "dev", 99) == 6
    assert svc._stage_round("p1", "t_100", "review", 99) == 1
