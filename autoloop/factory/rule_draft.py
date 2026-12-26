"""规则的「写前批准」。

会话里说一句话，agent 不是直接往 rules.json 里写一条规则，而是先拟一条冻成草案：
人看得见四个槽位（什么时候 / 干什么 / 结果去 哪儿 / 要不要我先看），能当场改，
能「试一次」（不派活、不写表、不发消息），点「这样建」才真的落库。

为什么规则比台账更该多这一步：台账写错一行只是错一行，规则写错是每天错一次。
而「改规则」以前只能再说一句话——说漏一个条件，规则就带着错的条件跑一整天。

对外只有六个动作：save / list_drafts / load / drop / commit / preview，
加一个 human() 把规则翻成三行人话。存储是 state/rule_drafts/<id>.json，
和事项草案一个套路：pending 落文件、批准才生效、退回就删文件。
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


def _l(zh: str, en: str) -> str:
    try:
        from autoloop import i18n
        return en if i18n.is_en() else zh
    except Exception:  # noqa: BLE001
        return zh


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _home(home=None) -> Path:
    if home:
        return Path(home)
    from ..config import home_dir
    return Path(home_dir())


def drafts_dir(home=None) -> Path:
    return _home(home) / "state" / "rule_drafts"


def _path(home, rid: str) -> Path:
    return drafts_dir(home) / f"{rid}.json"


def _write(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------- 人话 ----------

def human(rule: dict) -> dict:
    """把一条规则翻成四行人话——卡片上就显示这四行，不显示 when/sources/types 这些词。"""
    when = rule.get("when") if isinstance(rule.get("when"), dict) else {}
    cron = str(when.get("cron") or "").strip()
    srcs = [str(s).strip() for s in (when.get("sources") or []) if str(s).strip()]
    types = [str(t).strip() for t in (when.get("types") or []) if str(t).strip()]
    match = when.get("match") if isinstance(when.get("match"), dict) else {}
    manual = bool(when.get("manual"))

    if cron and types:
        when_text = _l(f"每 {cron} 跑一次，只看 {('、'.join(types))} 这类事",
                       f"every {cron}, only {', '.join(types)}")
    elif cron:
        when_text = _l(f"按 {cron} 定时跑", f"scheduled: {cron}")
    elif srcs or types:
        what = "、".join(types) or _l("外部事件", "external events")
        who = "、".join(srcs) or _l("外部", "external")
        when_text = _l(f"{who} 推来 {what} 时跑", f"runs when {what} arrives from {who}")
    elif manual:
        when_text = _l("只在你点的时候跑", "manual only")
    else:
        when_text = _l("还没说什么时候跑", "no trigger yet")

    if match:
        bits = []
        for k, v in match.items():
            vals = [str(x) for x in (v if isinstance(v, (list, tuple)) else [v]) if str(x).strip()]
            if vals:
                bits.append(f"{k} 是 {'/'.join(vals)}")
        if bits:
            when_text += _l("，只有 " + "、".join(bits) + " 才动",
                            ", only when " + ", ".join(bits))

    prompt = str(rule.get("prompt") or "").strip()
    do_text = prompt.splitlines()[0][:120] if prompt else _l("还没说要干什么", "nothing to do yet")

    chat = str(rule.get("notifyChat") or "").strip()
    if chat:
        to_text = _l(f"结果进会话 {chat}", f"reports into chat {chat}")
    else:
        to_text = _l("没有指定落到哪段会话", "no chat set")

    return {"when": when_text, "do": do_text, "to": to_text,
            "confirm": True}


# ---------- 存取 ----------

def save(rule: dict, action: str = "create", chat: str = "", by: str = "",
         before: dict | None = None, home=None) -> dict:
    """把拟好的规则冻成待确认草案。校验不在这里做——草案本来就是「还没定」的东西，
    真正的校验发生在 commit（那时才写 rules.json）。"""
    rec = {
        "draft": True, "kind": "rule",
        "draft_id": "r" + uuid.uuid4().hex[:12],
        "action": action if action == "update" else "create",
        "name": str(rule.get("name") or ""),
        "rule": rule,
        "before": before or {},
        "chat": str(chat or ""), "by": str(by or ""),
        "created": _now(), "status": "pending",
    }
    # 同一段会话里，同一条规则的旧草案直接作废：人说「不对，改成…」之后，
    # 还留着一张旧的待确认卡，等于让人在两张卡里猜哪张算数。
    for old in list_drafts(home, chat=rec["chat"], limit=0):
        if str(old.get("name") or "") == rec["name"]:
            drop(home, str(old.get("draft_id") or ""))
    _write(_path(home, rec["draft_id"]), rec)
    return rec


def load(home=None, rid: str = "") -> dict | None:
    path = _path(home, str(rid or ""))
    if not path.is_file():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return rec if isinstance(rec, dict) else None


def list_drafts(home=None, chat: str = "", limit: int = 20) -> list[dict]:
    """还没确认的规则草案，新的在前。给了 chat 就只列这个会话的。"""
    base = drafts_dir(home)
    if not base.is_dir():
        return []
    out = []
    for p in base.glob("*.json"):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict) or rec.get("status") != "pending":
            continue
        if chat and (rec.get("chat") or "") != chat:
            continue
        out.append(rec)
    out.sort(key=lambda r: str(r.get("created") or ""), reverse=True)
    return out[:limit] if limit else out


def drop(home=None, rid: str = "") -> bool:
    try:
        _path(home, str(rid or "")).unlink()
        return True
    except OSError:
        return False


def commit(home=None, rid: str = "", rule: dict | None = None) -> dict:
    """人点了「这样建」：把（可能被改过的）规则写进 rules.json。

    `rule` 给了就用它（人在卡上改过槽位），没给就用草案里那份原样。
    """
    rec = load(home, rid)
    if not rec:
        raise ValueError("这份规则草案已经不在了（可能已经建过或退回了）")
    row = dict(rule or rec.get("rule") or {})
    name = str(row.get("name") or rec.get("name") or "").strip()
    if not name:
        raise ValueError("规则没有名字")
    row["name"] = name

    from .lab import _read_rules, _write_rules      # 延迟 import：lab 顶层反向依赖本模块
    data = _read_rules()
    rows = [r for r in (data.get("rules") or []) if isinstance(r, dict)]
    idx = next((i for i, r in enumerate(rows) if str(r.get("name")) == name), None)

    action = str(rec.get("action") or "create")
    if action == "update":
        if idx is None:
            raise ValueError(f"要改的规则「{name}」已经不在了")
        rows[idx] = row
    else:
        if idx is not None:
            raise ValueError(f"已经有叫「{name}」的规则了；要改它就说「改一下 {name}」")
        rows.append(row)
    data["rules"] = rows
    _write_rules(data)
    rec["status"] = "committed"
    path = _path(home, rec["draft_id"])
    try:
        _write(path.with_suffix(".done.json"), rec)
        path.unlink()
    except OSError:
        pass
    return {"ok": True, "name": name, "action": action}


# ---------- 试一次 ----------

def preview(rule: dict, sample: dict | None = None, home=None) -> dict:
    """不派活、不写表、不发消息，只把「真来一条这样的事件会发生什么」算给人看。

    三件事：这条规则合不合法；用样例事件判一遍会不会命中、为什么；渲染出来的提示词。
    警告只报能确定的问题（目录不存在、事项/会话找不到、样例里没有的条件字段），
    猜出来的提醒比没有更糟。
    """
    from ..config import load_rules
    from ..protocol import Event

    row = dict(rule or {})
    warnings: list[str] = []
    out: dict[str, Any] = {"ok": False, "matched": None, "why": "",
                           "prompt": "", "warnings": warnings, "human": human(row)}

    cwd = str(row.get("cwd") or "").strip()
    if not cwd:
        warnings.append(_l("没指定执行目录：Agent 会在默认目录里干活，可能看不到你要的文件",
                           "no working dir: the agent may not find your files"))
    elif not os.path.isdir(cwd):
        warnings.append(_l(f"执行目录不存在：{cwd}", f"working dir missing: {cwd}"))

    # 用真的 load_rules 校验：语法错、when 缺项、cron 不合法，都会在这一步露出来
    try:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rules.json"
            p.write_text(json.dumps({"rules": [row]}, ensure_ascii=False), encoding="utf-8")
            rules = load_rules(p)
    except Exception as exc:  # noqa: BLE001
        warnings.append(_l(f"这条规则本身有问题：{exc}", f"invalid rule: {exc}"))
        return out
    if not rules:
        warnings.append(_l("规则里读不出东西", "rule is empty"))
        return out
    r = rules[0]

    if not str(rule.get("notifyChat") or "").strip():
        warnings.append(_l("没说结果落到哪段会话：跑完你在这儿看不到",
                           "no chat set: you will not see the result here"))

    if not sample:
        out["ok"] = not warnings
        return out

    ev = Event.from_dict(sample)
    hit, why = r.verdict(ev)
    out["matched"] = bool(hit)
    out["why"] = why or (_l("会处理", "will handle") if hit else _l("不处理（不是这条规则管的事）", "not this rule's business"))
    try:
        out["prompt"] = r.prompt_text(ev.type, ev.object, ev.data)
    except Exception as exc:  # noqa: BLE001
        warnings.append(_l(f"提示词渲染失败：{exc}", f"prompt render failed: {exc}"))
    # 规则要求的条件字段，样例里没有 → 这条事件一定会被挡（人常把字段名写错）
    when = rule.get("when") or {}
    match = when.get("match") if isinstance(when.get("match"), dict) else {}
    if match:
        from ..config import _event_value
        for key in match:
            if _event_value(ev, key) is None:
                warnings.append(_l(f"条件里写了「{key}」，但这条事件里没有这个字段——真来的时候会被一律挡掉",
                                   f"condition uses “{key}” but the sample has no such field"))
    out["ok"] = not warnings
    return out
