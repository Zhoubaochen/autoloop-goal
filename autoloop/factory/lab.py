"""会话里操作「目标」和「自动化」。

工厂那套动作在 assistant.py 里，这里补上另外两块：目标（goal_v3）和自动化规则
（rules.json）。会话页要能替代页面上的按钮，所以这里一律调既有服务/既有文件，
不自己造新的数据结构和执行路径。

三条底线，和 assistant.py 一致：
  1. 只做页面上真有的动作，不偷偷多给能力（系统参数仍然不可改）。
  2. 认不出来就说认不出来，不猜着执行。
  3. 删除这类不可逆动作，先把「要删哪个」摆出来问人。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from . import rule_draft
from .service import FactoryError


def _direct(args: dict) -> bool:
    """人说了「不用给我看，直接建」才走这条：跳过草案一步到位。

    默认一律出草案——规则是长期跑的东西，写错一行台账只错一行，
    写错一条规则是每天错一次，所以默认让人看一眼。
    """
    return str((args or {}).get("commit") or (args or {}).get("direct")
               or "").strip().lower() in ("1", "true", "yes", "y", "on")


def _draft_view(rec: dict) -> dict:
    """会话页要的那点东西：四行人话 + 原始规则 + 动作类型。

    `before` 只在「改已有规则」的草案里有：卡上能说清改的是哪条、原来长什么样。
    """
    rule = rec.get("rule") or {}
    return {"draft_id": rec.get("draft_id"), "action": rec.get("action"),
            "name": rec.get("name"), "human": rule_draft.human(rule),
            "rule": rule, "before": rec.get("before") or {},
            "created": rec.get("created")}


def _l(zh: str, en: str) -> str:
    try:
        from autoloop import i18n
        return en if i18n.is_en() else zh
    except Exception:  # noqa: BLE001
        return zh


# ---------- 目标 ----------

def _goal_svc():
    """复用目标页那套服务：同一个 home、同一份配置、同一把锁。"""
    from ..goal_v3.web import _svc
    return _svc()


def goals_summary(limit: int = 20) -> list[dict]:
    try:
        rows = _goal_svc().list() or []
    except Exception:  # noqa: BLE001 - 目标没起来不该让会话崩
        return []
    out = []
    for g in rows[:limit]:
        out.append({"id": str(g.get("id") or ""), "title": str(g.get("title") or ""),
                    "status": str(g.get("status") or ""),
                    "run_no": int(g.get("run_no") or 0)})
    return out


def _find_goal(args: dict, raw: str) -> dict:
    svc = _goal_svc()
    rows = svc.list() or []
    want = str((args or {}).get("goal") or (args or {}).get("goal_id") or "").strip()
    if want:
        for g in rows:
            if str(g.get("id")) == want:
                return g
        raise FactoryError("goal_missing", f"没有 id 为「{want}」的目标",
                           "现有目标：" + ("、".join(str(g.get("id")) for g in rows[:8])
                                          or "一个都没有"))
    # 标题片段命中：先说完整标题，再用标题里的两字片段兜一次；命中多条不猜
    text = str(raw or "")
    hits = [g for g in rows if str(g.get("title") or "") and str(g.get("title")) in text]
    if not hits:
        def _overlap(title: str) -> bool:
            t = str(title or "")
            return any(t[i:i + 2] in text for i in range(max(0, len(t) - 1)))
        hits = [g for g in rows if _overlap(g.get("title") or "")]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise FactoryError("goal_ambiguous", "这句话对上了好几个目标",
                           "带上目标 id 再说：" + "、".join(str(g.get("id")) for g in hits[:5]))
    if len(rows) == 1:
        return rows[0]
    if not rows:
        raise FactoryError("goal_missing", "现在一个目标都没有", "先说清要建什么目标，我建好再开工")
    raise FactoryError("goal_ambiguous", "没说是哪个目标",
                       "带上目标 id 再说，现有：" + "、".join(str(g.get("id")) for g in rows[:8]))


def _goal_id(title: str) -> str:
    # 目标 id 只认 ASCII：中文标题没法当目录名，用 ascii 片段 + 时间，缺了就 goal
    base = re.sub(r"[^0-9A-Za-z]+", "-", str(title or "")).strip("-")[:24] or "goal"
    return f"{base}-{time.strftime('%m%d%H%M%S')}"


def _split_goal_text(raw: str) -> tuple[str, str]:
    """从一句话里拆出目标名和验收口径：「建个目标：X，说明是 Y」。"""
    t = str(raw or "").strip().rstrip("。")
    m = re.search(r"目标\s*[：:]?\s*(.+)$", t)
    body = m.group(1) if m else t
    parts = re.split(r"[，,；;]\s*(?:说明|要求|验收(?:标准)?)\s*[是为：:]?\s*", body, maxsplit=1)
    title = parts[0].strip(" 「」\"'“”")
    outcome = parts[1].strip(" 「」\"'“”") if len(parts) > 1 else title
    return title, outcome


_DRAFTS: dict[str, dict] = {}


def _parse_check(raw: str) -> dict | None:
    """从「检查命令是 npm test，通过条件是退出码 0」里拆一条检查出来。"""
    m = re.search(r"检查(?:命令|脚本)\s*[是为：:]?\s*(.+?)"
                  r"(?:[，,；;]\s*通过条件\s*[是为：:]?\s*(.+))?$", str(raw or "").strip())
    if not m:
        return None
    cmd = m.group(1).strip(" 「」\"'“”。")
    target = (m.group(2) or "退出码 0").strip(" 「」\"'“”。")
    return {"id": "C1", "type": "command", "cmd": cmd, "target": target}


def goal_create(args: dict, raw: str, default_cwd: str = "", actor: str = "local") -> dict:
    svc = _goal_svc()
    draft = _DRAFTS.pop(actor or "local", {}) or {}
    title = str((args or {}).get("title") or draft.get("title") or "").strip()
    outcome = str((args or {}).get("outcome") or (args or {}).get("brief")
                  or draft.get("outcome") or "").strip()
    if not title:
        title, fallback_outcome = _split_goal_text(raw)
        outcome = outcome or fallback_outcome
    cwd = str((args or {}).get("cwd") or draft.get("cwd") or default_cwd or "").strip()
    if not title:
        raise FactoryError("goal_no_title", "没听出这个目标叫什么",
                           "例如：建个目标「本周把登录页改完」，说明是……")
    if not outcome:
        outcome = title
    if not cwd or not Path(cwd).expanduser().is_dir():
        raise FactoryError("goal_no_cwd", "目标得有个已存在的工作目录才能跑",
                           "在工厂项目里建目标时我会用它配置的仓库；直接建目标请带上绝对路径")
    checks = (args or {}).get("checks") or []
    if not checks:
        one = _parse_check(raw)
        checks = [one] if one else []
    if not checks:
        # 目标没有检查就没法判定「算不算达成」：先把已经说清的部分记下来，问那一句
        _DRAFTS[actor or "local"] = {"title": title, "outcome": outcome, "cwd": cwd}
        raise FactoryError(
            "goal_need_check",
            f"目标「{title}」还差一条能判定的检查",
            "再说一句「检查命令是 npm test，通过条件是退出码 0」，我就把它建起来；"
            "已经有命令的话直接说那条命令也行")
    body = {"id": _goal_id(title), "title": title[:80], "outcome": outcome[:2000],
            "cwd": str(Path(cwd).expanduser().resolve()), "checks": checks}
    payload = svc.create(body)
    goal = payload.get("goal") if isinstance(payload, dict) else None
    goal = goal or {"id": body["id"], "title": body["title"]}
    return {"reply": _l(f"目标「{goal.get('title')}」建好了（{goal.get('id')}），要开工就说「跑这个目标」。",
                        f"Goal “{goal.get('title')}” created ({goal.get('id')}). Say run it to start."),
            "actions": [{"op": "goal_create", "ok": True, "goal": goal.get("id")}],
            "refresh": True, "goal": goal.get("id")}


def goal_run(args: dict, raw: str) -> dict:
    g = _find_goal(args, raw)
    got = _goal_svc().start_run(str(g.get("id")), {}) or {}
    run_no = (got.get("goal") or {}).get("run_no") or (got.get("run") or {}).get("run_no") \
        or got.get("run_no") or 1
    return {"reply": _l(f"目标「{g.get('title')}」开始跑了（第 {run_no} 轮），跑完我会把证据摆出来。",
                        f"Goal “{g.get('title')}” started (run {run_no})."),
            "actions": [{"op": "goal_run", "ok": True, "goal": g.get("id")}],
            "refresh": True, "goal": str(g.get("id"))}


def goal_verify(args: dict, raw: str) -> dict:
    g = _find_goal(args, raw)
    _goal_svc().start_verify(str(g.get("id")))
    return {"reply": _l(f"开始验收目标「{g.get('title')}」，脚本跑完会给出判定。",
                        f"Verifying goal “{g.get('title')}”."),
            "actions": [{"op": "goal_verify", "ok": True}], "refresh": True,
            "goal": str(g.get("id"))}


def goal_decide(args: dict, raw: str, ok: bool) -> dict:
    g = _find_goal(args, raw)
    note = str((args or {}).get("note") or "").strip()
    svc = _goal_svc()
    body = {"note": note}
    try:
        svc.approve(str(g.get("id")), body) if ok else svc.reject(str(g.get("id")), body)
    except (KeyError, ValueError) as exc:
        raise FactoryError("goal_not_decidable", str(exc),
                           "只有验收通过、在等你拍板的目标能通过或打回")
    note_suffix = f"（{note}）" if note else ""
    if ok:
        reply = _l(f"目标「{g.get('title')}」已通过并归档。{note_suffix}",
                   f"Goal “{g.get('title')}” approved and archived. {note_suffix}")
    else:
        reply = _l(f"目标「{g.get('title')}」已打回重跑。{note_suffix}",
                   f"Goal “{g.get('title')}” rejected — it goes back for another run. {note_suffix}")
    return {"reply": reply,
            "actions": [{"op": "goal_approve" if ok else "goal_reject", "ok": True}],
            "refresh": True, "goal": str(g.get("id"))}


def goal_delete(args: dict, raw: str) -> dict:
    g = _find_goal(args, raw)
    _goal_svc().delete(str(g.get("id")))
    return {"reply": _l(f"目标「{g.get('title')}」已删除，跑过的轮次和证据也一起清掉了。",
                        f"Goal “{g.get('title')}” deleted."),
            "actions": [{"op": "goal_delete", "ok": True}], "refresh": True}


def goal_lookup(args: dict, raw: str) -> dict:
    """删除第一步用：只查清楚要删哪个，不动数据。"""
    g = _find_goal(args, raw)
    return {"id": str(g.get("id")), "title": str(g.get("title") or "")}


def delete_goal(goal_id: str) -> dict:
    _goal_svc().delete(goal_id)
    return {"reply": _l("目标已删除，跑过的轮次和证据也一起清掉了。",
                        "Goal deleted, together with its runs and evidence."),
            "actions": [{"op": "goal_delete", "ok": True}], "refresh": True}


# ---------- 自动化规则 ----------

def _rules_path() -> Path:
    from ..config import home_dir
    return Path(home_dir()) / "rules.json"


def _read_rules() -> dict:
    path = _rules_path()
    if not path.exists():
        return {"rules": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise FactoryError("rules_unreadable", f"rules.json 读不出来：{exc}",
                           "先修好这个文件再用会话改规则")
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise FactoryError("rules_unreadable", "rules.json 结构不对",
                           "顶层要是 {\"rules\": [...]}")
    return data


def _write_rules(data: dict) -> None:
    path = _rules_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    _reload_kernel()


def _reload_kernel() -> None:
    from flask import current_app, has_app_context
    if not has_app_context():
        return
    src = current_app.extensions.get("al_source")
    kernel = getattr(src, "kernel", None)
    if kernel is not None:
        try:
            kernel.reload_rules()
        except Exception:  # noqa: BLE001 - 重载失败不该把已经落盘的改动回滚
            pass


def rules_summary(limit: int = 30) -> list[dict]:
    try:
        data = _read_rules()
    except FactoryError:
        return []
    out = []
    for r in data["rules"][:limit]:
        if not isinstance(r, dict):
            continue
        when = r.get("when") if isinstance(r.get("when"), dict) else {}
        out.append({"name": str(r.get("name") or ""),
                    "enabled": bool(r.get("enabled", True)),
                    "cron": str(when.get("cron") or ""),
                    "manual": bool(when.get("manual")),
                    "prompt": str(r.get("prompt") or "")[:120]})
    return out


def rules_list(args: dict | None = None, raw: str = "") -> dict:
    rows = rules_summary()
    if not rows:
        return {"reply": _l("现在一条自动化规则都没有。", "There are no automation rules yet."),
                "actions": [], "refresh": False}
    lines = []
    for r in rows[:12]:
        trig = r["cron"] or (_l("仅手动", "manual only"))
        lines.append(f"- {r['name']}（{trig}，{'启用' if r['enabled'] else '已停用'}）")
    return {"reply": _l("现在的自动化规则：\n", "Automation rules:\n") + "\n".join(lines),
            "actions": [], "refresh": False}


def _find_rule(args: dict, raw: str) -> dict:
    data = _read_rules()
    rows = [r for r in data["rules"] if isinstance(r, dict)]
    want = str((args or {}).get("rule") or "").strip()
    if want:
        for r in rows:
            if str(r.get("name")) == want:
                return r
        raise FactoryError("rule_missing", f"没有叫「{want}」的规则",
                           "现有：" + "、".join(str(r.get("name")) for r in rows[:8]))
    text = str(raw or "")
    hit = [r for r in rows if str(r.get("name") or "") and str(r.get("name")) in text]
    if len(hit) == 1:
        return hit[0]
    if len(hit) > 1:
        raise FactoryError("rule_ambiguous", "这句话对上了好几条规则",
                           "带上规则名再说：" + "、".join(str(r.get("name")) for r in hit[:5]))
    raise FactoryError("rule_ambiguous", "没说是哪条规则",
                       "带上规则名再说，现有：" + ("、".join(str(r.get("name")) for r in rows[:8]) or "一条都没有"))


def _slug(text: str) -> str:
    s = re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5]+", "-", str(text or "")).strip("-").lower()
    return (s[:32] or f"rule-{int(time.time())}")


_RULE_NAME_RE = re.compile(
    r"(?:名字\s*(?:就)?(?:叫|是|为)?|名称\s*(?:就)?(?:叫|是|为)?|就叫|名为|名称是)\s*"
    r"[「“\"'《]?([^」”\"'》，,。；;\s]{2,24})[」”\"'》]?")
# 名字太长时在这些动词处断开：后面那段是「往哪儿送」，不该进名字
_NAME_CUT = ("发到", "发去", "丢到", "推给", "送到", "通知给")


def _shorten_name(text: str) -> str:
    """名字收着点长度，但别在字中间切出半个词（「发到这个会话」被切成「发到这个会」）。"""
    if len(text) <= 20:
        return text
    for verb in _NAME_CUT:
        i = text.find(verb)
        if i >= 6:
            return text[:i]
    return text[:20]


def _auto_rule_name(prompt: str) -> str:
    """没给名字就用「这条规则要干什么」当名字：只剥掉开头的时间说法，别把正事也删了。"""
    text = str(prompt or "").strip()
    # 人特意点了名的（「名字就叫 昨日告警日报」），就用他给的那个名字：
    # 起名这个动作本身就是他要这个名字出现在列表里，自动生成的再像也不该覆盖它。
    for m in _RULE_NAME_RE.finditer(text):
        cand = m.group(1).strip()
        if cand in ("什么", "啥", "规则", "自动化", "这个"):
            continue
        return _slug(cand)[:24].strip("-") or f"rule-{int(time.time())}"
    text = re.sub(r"^(?:每天|每小时|每\s*\d+\s*分钟|每周[一二三四五六日天])"
                  r"(?:\s*\d{1,2}\s*[点:：]\s*\d{0,2})?", "", text)
    text = re.sub(r"^[，,、:：\s]+", "", text)
    text = re.sub(r"^(?:帮我|定时|定期|看一下|查一下|检查一下|跑一下)", "", text).strip()
    # 「http 推来 ops.alert 时，只处理 P0 的，把告警写进台账」——名字该是那句「把…做什么」，
    # 不是前半个条件。条件句写进名字，人回头看列表时分不清哪条是哪条。
    m = re.search(r"[，,]\s*把([^，,。；;]{2,18})", text)
    if m:
        text = m.group(1)
    return _slug(_shorten_name(text or prompt))[:20].strip("-") or f"rule-{int(time.time())}"


_HTTP_SRC_RE = re.compile(r"\b(?:http|webhook)\b|推送|推来|回调|打过来的", re.I)
# 事件类型形如 ops.alert / github.issues.opened；排除文件名、域名这类同形的东西
_EVT_TYPE_RE = re.compile(r"\b([a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+)\b", re.I)
_EVT_TYPE_NOT = {"py", "json", "md", "txt", "com", "cn", "org", "html", "js",
                 "log", "db", "ps1", "sh", "yaml", "yml", "xlsx", "csv"}
# 过滤条件只认明写了字段路径的写法：data.级别 是 P0 或 P1
_MATCH_TXT_RE = re.compile(
    r"(data\.[A-Za-z0-9_\u4e00-\u9fff]+)\s*(?:是|为|等于|==|=)\s*"
    r"([A-Za-z0-9_.\-\u4e00-\u9fff]+(?:\s*(?:或|、|,|，|/|和|与)\s*[A-Za-z0-9_.\-\u4e00-\u9fff]+)*)")


def _when_from_text(text: str) -> dict:
    """Agent 没接上（或没填 when）时，从这句原话里认出触发条件。

    只认两种确定性写法：形如 `ops.alert` 的事件类型、明写了字段路径的过滤条件
    （「data.级别 是 P0 或 P1」）。「只处理重要的」这种交给 Agent 判断，不猜——
    猜错的过滤条件比没有更糟：它会静默挡掉本来该处理的事件，而且没人知道。
    """
    t = str(text or "")
    out: dict[str, Any] = {}
    if _HTTP_SRC_RE.search(t):
        out["sources"] = ["http"]
    for m in _EVT_TYPE_RE.finditer(t):
        cand = m.group(1)
        if cand.rsplit(".", 1)[-1].lower() in _EVT_TYPE_NOT:
            continue
        out["types"] = [cand]
        break
    mm = _MATCH_TXT_RE.search(t)
    if mm:
        vals = [v.strip() for v in re.split(r"\s*(?:或|、|,|，|/|和|与)\s*", mm.group(2))
                if v.strip()]
        if vals:
            out["match"] = {mm.group(1): vals}
    return out


_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

def _cn_int(raw: str) -> int:
    t = str(raw or "").strip()
    if t.isdigit():
        return int(t)
    if t == "十":
        return 10
    if t.startswith("十"):
        return 10 + _CN_NUM.get(t[1:], 0)
    if "十" in t:
        a, b = t.split("十", 1)
        return _CN_NUM.get(a, 0) * 10 + (_CN_NUM.get(b, 0) if b else 0)
    return _CN_NUM.get(t, -1)


_URL_RE = re.compile(r"\b[a-zA-Z][\w+.\-]*://\S+")


def cron_from_text(text: str) -> str:
    """把「每天 9 点」「每小时」「每 30 分钟」「每周一 9:30」翻成 cron；认不出返回空。"""
    t = str(text or "")
    # 先剥掉 URL：payload 示例里的 http://127.0.0.1:18080 会被 "1:18" 这种组合
    # 读成 1:18，凭空给事件规则挂上一条每日定时。
    t = _URL_RE.sub(" ", t)
    m = re.search(r"每(?:隔)?\s*([0-9]+|[一二两三四五六七八九十]+)\s*分钟", t)
    if m:
        n = _cn_int(m.group(1))
        if 1 <= n <= 59:
            return f"*/{n} * * * *"
    if re.search(r"每(?:隔)?\s*(?:一?小时|1\s*小时)", t):
        return "0 * * * *"
    week = re.search(r"每(?:周|星期)([一二三四五六日天])", t)
    wmap = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 0, "天": 0}
    hour_min = re.search(r"(\d{1,2}|[一二两三四五六七八九十]+)\s*[点:：]\s*(\d{1,2})?", t)
    hh, mm = 9, 0
    if hour_min:
        hh = _cn_int(hour_min.group(1))
        mm = int(hour_min.group(2) or 0)
    if week:
        wd = wmap.get(week.group(1))
        if wd is None or not (0 <= hh <= 23):
            return ""
        return f"{mm} {hh} * * {wd}"
    if re.search(r"每天", t) or hour_min:
        if 0 <= hh <= 23:
            return f"{mm} {hh} * * *"
    return ""


def _clean_match(raw) -> dict:
    """会话里说的过滤条件（「只处理 P0/P1」）归一成 {"data.级别": ["P0","P1"]}。

    键原样保留（type / object / source / data.字段 / 裸字段名都认），值统一成
    字符串数组。空值项丢掉：写了空列表等于没写这一条。
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in raw.items():
        key = str(k or "").strip()
        if not key:
            continue
        vals = [str(x).strip()
                for x in (v if isinstance(v, (list, tuple)) else [v]) if str(x).strip()]
        if vals:
            out[key] = vals
    return out


def rule_create(args: dict, raw: str, chat_id: str = "", default_cwd: str = "") -> dict:
    args = args or {}
    prompt = str(args.get("prompt") or args.get("text") or "").strip()
    if not prompt:
        # Agent 没给 prompt 时，把「：」后面那段当提示词：人往往就是这么说出来的
        m = re.search(r"[：:]\s*(.+)$", str(raw or ""))
        prompt = m.group(1).strip() if m else ""
    if not prompt:
        raise FactoryError("rule_no_prompt", "没听出这条自动化任务要干什么",
                           "例如：每工作日九点检查一次构建失败，有就汇总给我")
    name = str(args.get("rule") or args.get("name") or "").strip() \
        or _auto_rule_name(prompt)
    data = _read_rules()
    # 重名不在这里拦：草案阶段撞名是常事（人忘了自己建过），直接报错会连卡都不给，
    # 只剩一行冷冰冰的「已经有叫…的规则了」。草案照出，把撞名提示写在回复里，
    # 真正落盘时（_direct / 卡上「这样建」）再拦一次——那时才该阻止。
    dup = any(isinstance(r, dict) and str(r.get("name")) == name for r in data["rules"])
    # 触发条件：写了 when（外部事件推送）就按它来，其次 cron，都没有才是「只手动」。
    # 只认这几个键，别的字段不进规则文件，跟页面表单能填的保持一套。
    raw_when = args.get("when") if isinstance(args.get("when"), dict) else {}
    if not (raw_when.get("sources") or raw_when.get("types")):
        # Agent 没填触发条件（或者干脆没接上、这句是按关键词兜底认出来的）时，
        # 从原话里再认一遍：认不出就还是手动规则，绝不给个假的触发条件。
        guess = _when_from_text(prompt + " " + str(raw or ""))
        if guess:
            raw_when = {**guess, **raw_when}
    srcs = [str(s).strip() for s in (raw_when.get("sources") or []) if str(s).strip()]
    types = [str(t).strip() for t in (raw_when.get("types") or []) if str(t).strip()]
    objects = [str(o).strip() for o in (raw_when.get("objects") or []) if str(o).strip()]
    cron = str(args.get("cron") or "").strip() or cron_from_text(prompt + " " + raw)
    if cron and (srcs or types):
        # 事件规则不挂定时：到点那次没有 payload，prompt 里的 {data.x} 全渲染成空，
        # 等于喂给 agent 一条空通知。真要「另外每天再汇总一次」就单建一条定时规则。
        cron = ""
    when: dict[str, Any] = {}
    if srcs:
        when["sources"] = srcs
    if types:
        when["types"] = types
    if objects:
        when["objects"] = objects
    match = _clean_match(raw_when.get("match"))
    if match:
        # 确定性前置过滤：不匹配连 agent 都不起。写在这儿而不是 prompt 里，
        # 是因为「只处理 P0」交给模型每次读懂，等于把硬条件交给概率。
        when["match"] = match
    if cron:
        when["cron"] = cron
    if not when:
        when["manual"] = True
    elif cron and not srcs:
        # 定时规则一直带 manual：页面上还能「跑一下」，这一条别动
        when["manual"] = True
    rule: dict[str, Any] = {"name": name, "when": when, "to": "agent",
                            "prompt": prompt, "enabled": True,
                            # 会话里建的规则默认带止损：agent 起不来/一直失败时别无限排期
                            "failLimit": 3}
    # 跑在哪个 agent / 哪个目录 / 草案落到哪段会话。Agent 常把会话 id 写成
    # $AUTOLOOP_CHAT_ID 这种占位，这里就按当前进程的环境变量取真值。
    for key in ("agent", "cwd", "notifyChat"):
        val = str(args.get(key) or "").strip()
        if val.upper().lstrip("$").strip("{}") == "AUTOLOOP_CHAT_ID":
            val = (os.environ.get("AUTOLOOP_CHAT_ID") or "").strip() or chat_id
        if val:
            rule[key] = val
    if not rule.get("notifyChat") and chat_id:
        rule["notifyChat"] = chat_id
    if not rule.get("cwd") and default_cwd:
        # 会话里选了工作目录，规则就默认跑在那儿：目录决定它能看见哪些文件，
        # 让 Agent 自己编一个（上一轮编到了 Temp 下的残留目录）等于让规则跑错现场。
        rule["cwd"] = default_cwd
    if types or "http" in srcs:
        what = "、".join(types) or "外部事件"
        trig = _l(f"外部推 {what} 时跑", f"runs when {what} is pushed in")
    elif cron:
        # cron 用反引号包住：`*/2 * * * *` 直接写会被当成 markdown 强调，显示成 /2 * * *。
        trig = _l(f"按 `{cron}` 定时跑", "scheduled by " + cron)
    else:
        trig = _l("只在你点/说的时候跑", "manual only")

    if _direct(args):
        if dup:
            raise FactoryError("rule_exists", f"已经有叫「{name}」的规则了",
                               "换个名字，或者直接说「跑一下 XX 规则」")
        data["rules"].append(rule)
        _write_rules(data)
        return {"reply": _l(f"自动化规则「{name}」建好了，{trig}。要立刻试一次就说「跑一下 {name}」。",
                            f"Rule “{name}” created ({trig})."),
                "actions": [{"op": "rule_create", "ok": True, "rule": name}], "refresh": True}

    # 回执里说触发条件时说全（含 match 过滤）：只说「外部推 ops.alert 时跑」会让人以为全量都进，
    # 而实际只处理 P0/P1——这类半句话最容易让人以为建对了。
    said_when = rule_draft.human(rule).get("when") or trig
    if dup:
        # 已经有同名规则：这句话的意思多半是「把它改成这样」，不是再造一份同名的
        # （规则文件里名字就是主键，同名两份根本分不开）。所以这张卡一出生就是「改它」，
        # 不给人一张看着像新建、点下去才被拦回来的卡——那等于让人白点一次。
        # 以旧规则为底再盖上新草案：id/enabled/上次跑过 这些没在卡上的东西不能丢。
        orig = next(r for r in data["rules"]
                    if isinstance(r, dict) and str(r.get("name")) == name)
        merged = {**orig, **rule}
        draft = rule_draft.save(merged, "update", chat=chat_id, before=orig)
        return {"reply": _l(
            f"已经有叫「{name}」的规则了，所以这张卡不是新建、是改它：下面四行写的是改完的样子，"
            f"点「就这么改」就把原来那条换成这样，不会多出一条。想另起一条新的，给它换个名字再说一遍。",
            f"A rule named “{name}” already exists, so this card edits it rather than adding a second one: "
            "“Apply it” replaces the old one. Want a separate rule? Give it another name."),
            "actions": [{"op": "rule_create", "ok": True, "rule": name,
                         "draft": draft["draft_id"], "pending": True, "action": "update"}],
            "refresh": True, "ruleDraft": _draft_view(draft)}

    draft = rule_draft.save(rule, "create", chat=chat_id)
    return {"reply": _l(f"规则「{name}」我拟好了：{said_when}。草案摆在会话下面——四行对不对你看一眼，"
                        "要改哪句直接说；「试一次」只算不落地；点「这样建」才真生效。",
                        f"Rule “{name}” drafted ({said_when}). It sits below the chat — fix anything by "
                        "saying it, “Try once” changes nothing, “Build it” saves it."),
            "actions": [{"op": "rule_create", "ok": True, "rule": name,
                         "draft": draft["draft_id"], "pending": True}],
            "refresh": True, "ruleDraft": _draft_view(draft)}


def rule_update(args: dict, raw: str, chat_id: str = "") -> dict:
    """改已有规则：只覆盖这次给了的字段，没给的保持原样。

    会话里「把 X 规则改成只处理 P0」这种话必须落到这里——走 rule_create 会因重名
    被拒，走 task 会跑去改代码，都不对。
    """
    args = args or {}
    r = _find_rule(args, raw)
    name = str(r.get("name"))
    data = _read_rules()
    row = None
    for it in data["rules"]:
        if isinstance(it, dict) and str(it.get("name")) == name:
            # 改在副本上：还没确认之前，rules.json 里的这条不能动
            row = json.loads(json.dumps(it, ensure_ascii=False))
            break
    if row is None:
        raise FactoryError("rule_missing", f"没有叫「{name}」的规则",
                           "先说「有哪些自动化规则」看清楚名字")
    orig = json.loads(json.dumps(row, ensure_ascii=False))
    changed = []
    prompt = str(args.get("prompt") or args.get("text") or "").strip()
    if prompt:
        row["prompt"] = prompt
        changed.append(_l("提示词", "prompt"))
    raw_when = args.get("when") if isinstance(args.get("when"), dict) else None
    cron = str(args.get("cron") or "").strip()
    if raw_when is not None or cron:
        # 增量改，不从零重建：说「再加一条只处理 P0 的条件」时，原来的
        # sources/types 必须留着，否则一句话把触发范围也一起抹了。
        when: dict[str, Any] = dict(row.get("when") or {})
        if raw_when:
            for key in ("sources", "types", "objects"):
                if key not in raw_when:
                    continue
                vals = [str(v).strip() for v in (raw_when.get(key) or []) if str(v).strip()]
                if vals:
                    when[key] = vals
                else:
                    when.pop(key, None)     # 明确给空数组 = 这一条不要了
            if "match" in raw_when:
                m = _clean_match(raw_when.get("match"))
                if m:
                    when["match"] = m
                else:
                    when.pop("match", None)
            cron = cron or str(raw_when.get("cron") or "").strip()
        if cron:
            when["cron"] = cron
            when.pop("manual", None)
        if not when:
            when["manual"] = True
        row["when"] = when
        changed.append(_l("触发条件", "trigger"))
    for key in ("agent", "cwd", "notifyChat"):
        val = str(args.get(key) or "").strip()
        if val:
            row[key] = val
            changed.append(key)
    if not changed:
        raise FactoryError("rule_no_change", "没说清要改哪一项",
                           "例如：把「告警入台账」的提示词改成只处理 P0/P1")

    if _direct(args):
        for i, it in enumerate(data["rules"]):
            if isinstance(it, dict) and str(it.get("name")) == name:
                data["rules"][i] = row
                break
        _write_rules(data)
        return {"reply": _l(f"规则「{name}」改好了（动的是：{'、'.join(changed)}）。",
                            f"Rule “{name}” updated ({', '.join(changed)})."),
                "actions": [{"op": "rule_update", "ok": True, "rule": name}], "refresh": True}

    chat_id = chat_id or (os.environ.get("AUTOLOOP_CHAT_ID") or "").strip()
    draft = rule_draft.save(row, "update", chat=chat_id, before=orig)
    return {"reply": _l(f"规则「{name}」的改法我拟好了（动的是：{'、'.join(changed)}），"
                        "草案在会话下面——看着不对就说「再改成…」，对就点「这样建」。",
                        f"Update for “{name}” drafted ({', '.join(changed)}). "
                        "Review it below; say what else to change, or hit “Build it”."),
            "actions": [{"op": "rule_update", "ok": True, "rule": name,
                         "draft": draft["draft_id"], "pending": True}],
            "refresh": True, "ruleDraft": _draft_view(draft)}


def rule_toggle(args: dict, raw: str, enabled: bool) -> dict:
    r = _find_rule(args, raw)
    name = str(r.get("name"))
    data = _read_rules()
    for row in data["rules"]:
        if isinstance(row, dict) and str(row.get("name")) == name:
            row["enabled"] = bool(enabled)
            break
    _write_rules(data)
    return {"reply": (_l(f"规则「{name}」已启用，下一次到点就会执行。",
                         f"Rule “{name}” enabled — it will run at the next scheduled time.")
                      if enabled else
                      _l(f"规则「{name}」已停用，不再排期，配置和记录都留着。",
                         f"Rule “{name}” disabled — no more scheduling, config and history kept.")),
            "actions": [{"op": "rule_toggle", "ok": True}], "refresh": True}


def rule_delete(args: dict, raw: str) -> dict:
    r = _find_rule(args, raw)
    return delete_rule(str(r.get("name")))


def rule_lookup(args: dict, raw: str) -> str:
    return str(_find_rule(args, raw).get("name"))


def delete_rule(name: str) -> dict:
    data = _read_rules()
    data["rules"] = [row for row in data["rules"]
                     if not (isinstance(row, dict) and str(row.get("name")) == name)]
    _write_rules(data)
    return {"reply": _l(f"规则「{name}」已删除。", f"Rule “{name}” deleted."),
            "actions": [{"op": "rule_delete", "ok": True}], "refresh": True}


def rule_run(args: dict, raw: str) -> dict:
    r = _find_rule(args, raw)
    name = str(r.get("name"))
    if not bool(r.get("enabled", True)):
        raise FactoryError("rule_disabled", f"规则「{name}」现在是停用的",
                           "先启用再跑，否则跑了也不进排期")
    from flask import current_app, has_app_context
    if not has_app_context():
        raise FactoryError("rule_no_kernel", "现在拿不到自动化内核", "等服务起完再试")
    kernel = getattr(current_app.extensions.get("al_source"), "kernel", None)
    if kernel is None:
        raise FactoryError("rule_no_kernel", "现在拿不到自动化内核", "等服务起完再试")
    job = kernel.trigger_manual(name)
    return {"reply": _l(f"规则「{name}」已经手动跑起来了（任务 {job}）。",
                        f"Rule “{name}” started manually (job {job})."),
            "actions": [{"op": "rule_run", "ok": True}], "refresh": True}


# ---------- 给 Agent 的现场 ----------

def context_lines(limit_goals: int = 10, limit_rules: int = 10) -> list[str]:
    lines = []
    goals = goals_summary(limit_goals)
    if goals:
        lines.append("现有目标（id｜名称｜状态）：")
        for g in goals:
            lines.append(f"  目标 {g['id']}｜{g['title']}｜{g['status']}（第 {g['run_no']} 轮）")
    rules = rules_summary(limit_rules)
    if rules:
        lines.append("现有自动化规则（名字｜触发｜状态）：")
        for r in rules:
            lines.append(f"  规则 {r['name']}｜{r['cron'] or '仅手动'}｜"
                         f"{'启用' if r['enabled'] else '停用'}")
    return lines


def dispatch(act: str, args: dict, raw: str, default_cwd: str = "", actor: str = "local",
             scope: str = "") -> dict | None:
    """执行目标/自动化动作；不是这两类返回 None。

    scope 是当前这段会话的 id：在这里建/改的规则，结果默认就落回这段会话。
    以前只能靠 AUTOLOOP_CHAT_ID 环境变量，只有 agent 子进程才有；按关键词兜底
    那条路（agent 没接上时）拿不到，建出来的规则跑完没人看得见。
    """
    if act == "goal_list":
        rows = goals_summary()
        if not rows:
            return {"reply": _l("现在一个目标都没有。", "There are no goals yet."),
                    "actions": [], "refresh": False}
        body = "\n".join(f"- {g['id']}｜{g['title']}｜{g['status']}（第 {g['run_no']} 轮）"
                         for g in rows)
        return {"reply": _l("现在的目标：\n", "Goals:\n") + body, "actions": [], "refresh": False}
    if act == "goal_create":
        return goal_create(args, raw, default_cwd, actor)
    if act == "goal_run":
        return goal_run(args, raw)
    if act == "goal_verify":
        return goal_verify(args, raw)
    if act == "goal_approve":
        return goal_decide(args, raw, True)
    if act == "goal_reject":
        return goal_decide(args, raw, False)
    if act == "goal_delete":
        return goal_delete(args, raw)
    if act == "rules_list":
        return rules_list(args, raw)
    if act == "rule_create":
        # 当前会话就是这条规则的归宿：草案落哪儿、默认跑在哪个目录，都从这儿取。
        # 让 Agent 自己填这两项，它就会编一个目录、或干脆不填归属。
        return rule_create(args, raw,
                           chat_id=(scope or os.environ.get("AUTOLOOP_CHAT_ID")
                                    or "").strip(),
                           default_cwd=default_cwd)
    if act == "rule_update":
        return rule_update(args, raw,
                           chat_id=(scope or os.environ.get("AUTOLOOP_CHAT_ID")
                                    or "").strip())
    if act == "rule_enable":
        return rule_toggle(args, raw, True)
    if act == "rule_disable":
        return rule_toggle(args, raw, False)
    if act == "rule_run":
        return rule_run(args, raw)
    if act == "rule_delete":
        return rule_delete(args, raw)
    return None


GOAL_RULES_ACTS = {
    "goal_list", "goal_create", "goal_run", "goal_verify", "goal_approve",
    "goal_reject", "goal_delete",
    "rules_list", "rule_create", "rule_update", "rule_enable", "rule_disable", "rule_run",
    "rule_delete",
}
