"""知识检索的失败信号采集与巡检。

为什么要有这个
--------------
检索好不好，不能靠"我觉得顺了"判断。但也不能让人去打分——没人会天天点五星。
这里只采三类**零点击**信号，全部由系统在背后记：

1. `serve`：每次真的检索了（带没带出东西、最高分多少）；
2. `open`：点开了一条参考来源的全文（说明这条有用）；
3. 失败：卡片上点「没用」（`useless`），或者 60 秒内换个说法重问同一件事（`reask`）。

巡检（`scan`）把同一句话的多次记录归成一个**指纹**，再分到三条出口之一：

- `doc`  缺文档：宽松检索也捞不到任何东西 → 该把这个知识写下来（出待办）
- `term` 缺词：宽松检索有像样的候选，只是字面对不上 → 加一条词表映射（可直接批）
- `eval` 有命中但被点「没用」/被重问 → 这条进了评测集，以后改检索拿它当尺子

**门控**：同一指纹至少出现 2 次才算数；一次巡检最多 3 条；没有动作就一个字都不发。
不调排序权重、不自动改词表、不做在线学习——巡检只产草稿，落不落地由人点。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional

STATE_FILE = "kb_feedback.json"
DIR_NAME = "kb_feedback"
ACTIONS_DIR = "kb_actions"
EVAL_DIR = "kb_eval"
MIN_HITS = 2          # 同一指纹至少出现几次才值得提
MAX_ACTIONS = 3       # 一次巡检最多提几条
QUIET_DAYS = 7        # pending 超过几天自动过期（不打扰人清垃圾）
REASK_WINDOW = 60     # 秒：这么短时间内换说法重问，算上一次没答好

_STOP_CHAR = set("的了呢吗吧啊是在和与或就都也还很太我你他她它这那哪个要会能"
                 "一下请问帮我看看么什怎为如何呀嘛哦吧呗把给对从向被让")
_STOP_WORD = ("怎么", "什么", "为什么", "如何", "哪些", "哪个", "请问", "帮我",
              "能不能", "可以吗", "有没有", "是不是", "这个", "那个", "一下")


def _norm(q: str) -> str:
    text = str(q or "").lower()
    for w in _STOP_WORD:
        text = text.replace(w, " ")
    text = re.sub(r"[？?。！!，,、；;：:（）()\[\]【】\"'“”‘’\s]+", " ", text)
    return " ".join(t for t in text.split() if t)


def tokens(q: str) -> set:
    """字面指纹的原料：中文按二字滑窗，英文/数字按词。

    中文没有空格，切成整句做指纹等于没切——"分享链接怎么作废" 和
    "分享链接作废流程" 是同一件事，必须靠共享的二字片段认出来。
    """
    out = set()
    for seg in _norm(q).split(" "):
        if not seg:
            continue
        if re.search(r"[a-z0-9]", seg) and not re.search(r"[\u4e00-\u9fff]", seg):
            out.add(seg)
            continue
        chars = [c for c in seg if c not in _STOP_CHAR]
        if len(chars) == 1:
            out.add(chars[0])
        for i in range(len(chars) - 1):
            out.add(chars[i] + chars[i + 1])
    return out


def fingerprint(q: str) -> str:
    """同一句话的稳定标识。换了几个字就不是同一个指纹——那交给 scan 的聚类处理。"""
    tk = sorted(tokens(q))
    if not tk:
        tk = [str(q or "").strip()]
    return hashlib.md5("|".join(tk)[:400].encode("utf-8")).hexdigest()[:12]


def alike(a: set, b: set, thr: float = 0.5) -> bool:
    """两句话是不是在问同一件事：共享二字片段的比例。"""
    if not a or not b:
        return False
    inter = len(a & b)
    if not inter:
        return False
    return inter / float(min(len(a), len(b))) >= thr


def _dir(home) -> Path:
    p = Path(home) / "state" / DIR_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def week_key(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-W%W", time.localtime(ts or time.time()))


def log(home, rec: dict) -> None:
    """追加一条事件。写日志失败一律吞掉——记录问题不能反过来搞坏检索。"""
    try:
        rec = dict(rec or {})
        rec.setdefault("t", time.strftime("%Y-%m-%dT%H:%M:%S"))
        rec.setdefault("ts", int(time.time()))
        path = _dir(home) / ("kb_feedback-%s.jsonl" % week_key())
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:      # noqa: BLE001
        pass


def _read(home) -> List[dict]:
    out: List[dict] = []
    for p in sorted(_dir(home).glob("kb_feedback-*.jsonl")):
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:      # noqa: BLE001
                    continue
                if isinstance(rec, dict):
                    # 指纹在读取时补：写入端只管记，指纹算法改了也不会让旧日志作废
                    if not str(rec.get("fp") or "").strip():
                        rec["fp"] = fingerprint(rec.get("q") or "")
                    out.append(rec)
        except Exception:      # noqa: BLE001
            continue
    return out


# ---------------------------------------------------------------- 状态

def _state_path(home) -> Path:
    return Path(home) / "state" / STATE_FILE


def load_state(home) -> dict:
    try:
        got = json.loads(_state_path(home).read_text(encoding="utf-8") or "{}")
        return got if isinstance(got, dict) else {}
    except Exception:      # noqa: BLE001
        return {}


def save_state(home, state: dict) -> None:
    p = _state_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


# ---------------------------------------------------------------- 动作

def _actions_dir(home) -> Path:
    p = Path(home) / "state" / ACTIONS_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p


def list_actions(home, status: str = "pending") -> List[dict]:
    out: List[dict] = []
    for p in sorted(_actions_dir(home).glob("ka_*.json")):
        try:
            got = json.loads(p.read_text(encoding="utf-8"))
        except Exception:      # noqa: BLE001
            continue
        if not isinstance(got, dict):
            continue
        if status and got.get("status") != status:
            continue
        out.append(got)
    out.sort(key=lambda a: a.get("ts") or 0, reverse=True)
    return out


def load_action(home, aid: str) -> Optional[dict]:
    p = _actions_dir(home) / ("%s.json" % str(aid or "").strip())
    try:
        got = json.loads(p.read_text(encoding="utf-8"))
        return got if isinstance(got, dict) else None
    except Exception:      # noqa: BLE001
        return None


def _save_action(home, act: dict) -> dict:
    act.setdefault("ts", int(time.time()))
    act.setdefault("status", "pending")
    p = _actions_dir(home) / ("%s.json" % act["id"])
    p.write_text(json.dumps(act, ensure_ascii=False, indent=2), encoding="utf-8")
    return act


# ---------------------------------------------------------------- 巡检

def classify(best_n: int, best_top: float, loose_n: int, has_negative: bool) -> str:
    """一个指纹该走哪条出口。纯函数，便于单测。

    best_* 来自「真检索」里最好的一次；loose_n 是放宽门槛后还能捞到几条。
    """
    if has_negative and best_n > 0:
        return "eval"          # 有命中但人觉得没用 → 拿它当评测题
    # 命中本身就是 0 的时候，"人换了说法重问"只能说明库里没有，不能赖打分
    if best_n <= 0:
        return "term" if loose_n > 0 else "doc"
    if best_top < 0.6:
        return "term" if loose_n > 0 else "doc"
    return "eval"


def scan(home, retriever=None, now: Optional[float] = None, dry: bool = False) -> dict:
    """把日志归成指纹、分出口、产草稿。返回 {'actions': [...], 'stats': {...}}。"""
    now = now or time.time()
    state = load_state(home)
    done = set(state.get("done_fp") or [])
    proposed = set(state.get("proposed_fp") or [])
    recs = _read(home)

    groups: Dict[str, dict] = {}
    for rec in recs:
        fp = rec.get("fp") or ""
        if not fp:
            continue
        g = groups.setdefault(fp, {"fp": fp, "q": rec.get("q") or "", "qs": [],
                                   "n": 0, "best_n": 0, "best_top": 0.0,
                                   "neg": False, "open": 0, "serves": 0,
                                   "last": 0.0, "route": "", "chat": ""})
        kind = rec.get("kind") or "serve"
        if rec.get("q") and rec["q"] not in g["qs"]:
            g["qs"].append(rec["q"])
        g["n"] += 1
        g["last"] = max(g["last"], float(rec.get("ts") or 0))
        if kind == "serve":
            g["serves"] += 1
            g["best_n"] = max(g["best_n"], int(rec.get("n") or 0))
            g["best_top"] = max(g["best_top"], float(rec.get("top") or 0))
            g["route"] = rec.get("route") or g["route"]
            g["chat"] = rec.get("chat") or g["chat"]
        elif kind == "open":
            g["open"] += 1
        elif kind in ("useless", "reask"):
            g["neg"] = True
            g["chat"] = rec.get("chat") or g["chat"]

    # 同一件事换个说法，指纹就不同。先把意思相近的桶并起来，否则
    # "分享链接怎么作废" 和 "分享链接作废流程" 各算 1 次，永远凑不够 MIN_HITS。
    groups = _merge_groups(groups)

    picks: List[dict] = []
    for fp, g in groups.items():
        if fp in done or fp in proposed:
            continue
        # 被点开看过、又没有负面信号的，说明检索够用，不用管
        if g["open"] > 0 and not g["neg"]:
            continue
        if g["n"] < MIN_HITS:
            continue
        loose_n, loose_samples = 0, []
        if retriever is not None and g["best_n"] <= 0:
            try:
                loose_n, loose_samples = _loose(retriever, g["qs"][:1] or [""])
            except Exception:      # noqa: BLE001
                loose_n = 0
        kind = classify(g["best_n"], g["best_top"], loose_n, g["neg"])
        picks.append({**g, "kind": kind, "loose_n": loose_n,
                      "loose": loose_samples[:3]})

    picks.sort(key=lambda x: (-int(x["neg"]), -x["n"], -x["best_top"]))
    picks = picks[:MAX_ACTIONS]

    made: List[dict] = []
    for i, g in enumerate(picks):
        act_id = "ka_%s_%d" % (g["fp"], int(now))
        act = {
            "id": act_id, "fp": g["fp"], "kind": g["kind"],
            "q": g["qs"][0] if g["qs"] else g["q"],
            "samples": g["qs"][:3], "count": g["n"],
            "best_n": g["best_n"], "best_top": g["best_top"],
            "route": g["route"], "chat": g["chat"],
            "loose": g["loose"], "status": "pending",
            "title": _title(g), "why": _why(g), "hint": _hint(g),
        }
        if not dry:
            _save_action(home, act)
        made.append(act)

    if not dry:
        state["proposed_fp"] = sorted(proposed | {a["fp"] for a in made})
        state["last_scan"] = int(now)
        save_state(home, state)
    return {"actions": made, "stats": {"groups": len(groups), "picked": len(made),
                                       "records": len(recs)}}


def _merge_groups(groups: Dict[str, dict]) -> Dict[str, dict]:
    """把问法相近的桶并成一个（保留记录数最多的那个指纹作代表）。"""
    clusters: List[dict] = []
    for fp, g in sorted(groups.items(), key=lambda kv: -kv[1]["n"]):
        tk = set(g.get("tk") or tokens(g.get("q") or ""))
        g = dict(g, tk=tk)
        hit = None
        for c in clusters:
            if alike(tk, c["tk"]):
                hit = c
                break
        if hit is None:
            clusters.append(g)
            continue
        hit["n"] += g["n"]
        hit["serves"] += g["serves"]
        hit["open"] += g["open"]
        hit["neg"] = hit["neg"] or g["neg"]
        hit["best_n"] = max(hit["best_n"], g["best_n"])
        hit["best_top"] = max(hit["best_top"], g["best_top"])
        hit["last"] = max(hit["last"], g["last"])
        for q in g["qs"]:
            if q not in hit["qs"]:
                hit["qs"].append(q)
        hit.setdefault("fps", [hit["fp"]]).append(g["fp"])
        hit["tk"] = hit["tk"] | tk
    return {c["fp"]: c for c in clusters}


def _loose(retriever, qs: List[str]) -> tuple:
    """放宽门槛再搜一遍：只为分清「缺文档」还是「缺词」。"""
    n, samples = 0, []
    for q in qs:
        if not q:
            continue
        try:
            res = retriever.search(q, limit=6)
        except Exception:      # noqa: BLE001
            continue
        for h in (res.get("hits") or []):
            if float(getattr(h, "score", 0) or 0) >= 0.45 and str(h.meta.get("kind") or "") != "chat":
                n += 1
                if len(samples) < 3:
                    samples.append({"title": h.title, "id": h.id,
                                    "score": round(float(h.score or 0), 3)})
    return n, samples


def _title(g: dict) -> str:
    q = (g["qs"][0] if g["qs"] else g["q"]) or ""
    q = q if len(q) <= 28 else q[:28] + "…"
    kind = g["kind"]
    head = {"doc": "知识库缺这块内容", "term": "检索搜不到这个说法",
            "eval": "检索命中了但没答到点上"}[kind]
    return "%s：%s" % (head, q)


def _why(g: dict) -> str:
    if g["kind"] == "doc":
        return "这句话被问过 %d 次，严格和放宽检索都没捞到东西——是没写下来，不是搜不到。" % g["n"]
    if g["kind"] == "term":
        return ("这句话被问过 %d 次，严格检索 0 条，但放宽后能找到 %d 条相近的（%s）——"
                "是说法对不上，加一条词表映射就通。"
                % (g["n"], g["loose_n"], "、".join(x["title"] for x in g["loose"][:2])))
    return "这句话被问过 %d 次，检索给了结果但被点了「没用」或马上换了说法重问——拿它当尺子。" % g["n"]


def _hint(g: dict) -> str:
    if g["kind"] == "term":
        return "批准后会写进 kb_terms.json，下次同样的说法就能搜到。"
    if g["kind"] == "doc":
        return "批准后落一条待办：把这块知识写进对应的文档或表格。"
    return "批准后进评测集，以后改检索都拿它对比，防止越改越差。"


def commit_action(home, aid: str, by: str = "", values: Optional[dict] = None) -> dict:
    """批准一条动作：真的落到词表 / 待办 / 评测集。"""
    act = load_action(home, aid or "")
    if not act:
        raise KeyError("动作不存在")
    if act.get("status") != "pending":
        raise ValueError("这条已经处理过了")
    values = values if isinstance(values, dict) else {}
    kind = act.get("kind")
    result: dict = {}

    if kind == "term":
        from .knowledge import terms as terms_mod
        word = str(values.get("word") or act.get("q") or "").strip()
        aliases = values.get("aliases")
        if not aliases:
            aliases = [x["title"] for x in (act.get("loose") or [])][:3]
        if isinstance(aliases, str):
            aliases = [a.strip() for a in re.split(r"[,，、\s]+", aliases) if a.strip()]
        terms_mod.add(home, word, aliases or [])
        result = {"word": word, "aliases": aliases}

    elif kind == "doc":
        from . import todos as todos_mod
        title = str(values.get("title") or act.get("title") or "").strip()
        todo = todos_mod.add_todo({"title": title or "补一块缺的文档",
                                   "note": "知识检索没命中：「%s」" % (act.get("q") or ""),
                                   "source": "kb_feedback"})
        result = {"todo": todo}

    else:      # eval
        d = Path(home) / "state" / EVAL_DIR
        d.mkdir(parents=True, exist_ok=True)
        row = {"q": act.get("q") or "", "expect": [], "fp": act.get("fp"),
               "note": "由检索失败自动进集，等人工标 expect",
               "added": time.strftime("%Y-%m-%d %H:%M")}
        with (d / "questions.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        result = {"eval": row}

    act["status"] = "committed"
    act["done_at"] = int(time.time())
    act["by"] = by or ""
    act["result"] = result
    _save_action(home, act)
    _mark_done(home, act.get("fp"), drop=False)
    return act


def drop_action(home, aid: str, by: str = "") -> dict:
    act = load_action(home, aid or "")
    if not act:
        raise KeyError("动作不存在")
    act["status"] = "dropped"
    act["done_at"] = int(time.time())
    act["by"] = by or ""
    _save_action(home, act)
    _mark_done(home, act.get("fp"), drop=True)
    return act


def _mark_done(home, fp: str, drop: bool) -> None:
    if not fp:
        return
    state = load_state(home)
    done = set(state.get("done_fp") or [])
    if drop:
        # 丢了就不再提；但要留个痕，免得以后又冒出来
        done.add(fp)
    else:
        done.add(fp)
    state["done_fp"] = sorted(done)
    proposed = [x for x in (state.get("proposed_fp") or []) if x != fp]
    state["proposed_fp"] = proposed
    save_state(home, state)


def expire(home, days: int = QUIET_DAYS, now: Optional[float] = None) -> int:
    """没人理的 pending 自动过期，不让箱子里堆垃圾。"""
    now = now or time.time()
    n = 0
    for act in list_actions(home):
        if (now - float(act.get("ts") or 0)) > days * 86400:
            act["status"] = "expired"
            act["done_at"] = int(now)
            _save_action(home, act)
            _mark_done(home, act.get("fp"), drop=True)
            n += 1
    return n


def scan_if_due(home, retriever=None, interval_days: int = 7) -> dict:
    """一周一次就够。没有新记录或者还没到期，什么都不做也不发消息。"""
    state = load_state(home)
    now = time.time()
    last = float(state.get("last_scan") or 0)
    if last and (now - last) < interval_days * 86400:
        return {"due": False, "actions": []}
    recs = _read(home)
    if len(recs) <= int(state.get("seen_records") or 0):
        return {"due": False, "actions": []}
    got = scan(home, retriever=retriever, now=now)
    state = load_state(home)
    state["seen_records"] = len(recs)
    save_state(home, state)
    return {"due": True, **got}
