"""一段会话「结束」之后，把里面值得留下的事折成长期记忆。

会话本来没有「结束」这个事件：切走、关页面、重启都不产生信号。所以这里用最朴素
也最可靠的锚：**30 分钟没人说话，就当这一段结束了**。下次打开这段会话时顺手做两件事——
把这段时间里的消息交给 Agent 抽一遍稳定事实，写进 memory.sqlite3；然后记下已经处理
到哪条，避免重复抽。

为什么放在「下次进来」而不是「到点就抽」：
- 到点要有定时器，进程睡了就漏；进程重启还要补，复杂度全在调度上。
- 人不在的时候抽出来的东西没人看，抽错也不知道。
- 放在打开时做，天然只有「人回来了」才付一次 Agent 调用的钱。

为什么不抽全部历史：一段会话可以很长，前面几段早就抽过了。用 seg_end_id 记住水位，
每次只抽水位之后的。没水位之后的消息就什么都不做。
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from tempfile import gettempdir

from . import memory as mem

# 多久没人说话算「这一段结束了」。30 分钟：够人去看个会、吃个饭，回来说「继续」
# 仍是同一段；真走开了再回来，前面那段就该沉淀下来，别指望模型还记着。
IDLE_SEC = 30 * 60

# 一次最多喂多少条消息：太长会把命令行 Agent 的窗口撑爆，抽出来的反而更糊。
MAX_MSGS = 60

# 一段会话最多抽几条：记忆是「以后都用得上」，不是会议纪要。
# 宁可只留 1 条真的会用到的，也不要凑 8 条把提示词撑满——那等于没记。
MAX_ITEMS = 5

# 这些词开头的「事实」基本都是一次性的进度汇报，不是以后要复用的约定。
_TRANSIENT = ("本次", "这次", "刚刚", "刚才", "上一轮", "上文", "上面说的", "当前正在")

# 太空的 key：写进记忆也不会有人拿它查东西，只会占预算。
_TOO_VAGUE = {"备注", "说明", "其他", "杂项", "记录", "总结", "会话", "对话", "结论", "信息"}

# 「非必要不新增」的三道门槛：来回太少、问的太少、话太短，就不值得叫一次 Agent。
MIN_MSGS = 4
MIN_ASKED = 2
MIN_CHARS = 120


def _ts(text: str) -> float:
    try:
        return time.mktime(time.strptime(str(text), "%Y-%m-%dT%H:%M:%S"))
    except Exception:  # noqa: BLE001
        return 0.0


def _refs_of(meta) -> list[str]:
    """这条消息 @ 过哪些外部对象（工单、目标、gitee issue…）。

    消息正文里只有一个 @gitee:i:IL4HO7 这样的指针，光看正文抽不出「这个项目在做什么」。
    引用快照存在 meta.refs.objects 里，把标题拿出来补进记录。
    """
    if isinstance(meta, str):
        body = meta.strip()
        if not body.startswith("{"):
            return []
        try:
            meta = json.loads(body)
        except Exception:  # noqa: BLE001
            return []
    if not isinstance(meta, dict):
        return []
    objs = ((meta.get("refs") or {}).get("objects") or [])
    out = []
    for o in objs:
        if not isinstance(o, dict):
            continue
        label = str(o.get("label") or "").strip()
        kind = str(o.get("kind") or "").strip()
        key = str(o.get("key") or "").strip()
        title = label or key
        if not title:
            continue
        if kind and kind not in title:
            title = f"{kind} {title}"
        out.append(title[:60])
        if len(out) >= 3:
            break
    return out


def _transcript(msgs: list[dict]) -> str:
    out = []
    for m in msgs:
        who = "我" if m.get("role") == "user" else "你"
        body = " ".join(str(m.get("content") or "").split())
        if not body:
            continue
        refs = _refs_of(m.get("meta"))
        if refs:
            body += f"（这条 @ 了：{'、'.join(refs)}）"
        out.append(f"{who}：{body[:400]}")
    return "\n".join(out)


def _english() -> bool:
    """界面语言是英文时，抽出来的记忆也用英文写——不然英文界面的抽屉里全是中文。"""
    try:
        from .. import i18n
        return bool(i18n.is_en())
    except Exception:  # noqa: BLE001
        return False


def _prompt(transcript: str, has_project: bool, english: bool = False) -> str:
    scopes = "me" if not has_project else "me / project / team"
    lang = ("\n界面语言是英文：key 和 value 一律用英文写，别写中文。\n"
            if english else "")
    return f"""下面是一段会话记录（我=人，你=助手）。任务是：判断里面有没有**以后还会用到**的稳定事实。

先记住默认答案是空的。大多数会话聊完就完了，什么都不该记——问一句话、改个文件、看个状态、
跑一次测试，都属于「聊完就完了」。**宁可不记，也不许塞。** 没有就输出 {{"items":[]}}。

够格写进记忆的只有这几类：
- 人的长期偏好与称呼：怎么叫他、喜欢什么风格、常用哪个命令/分支/工具
- 项目约定：目录、跑法、测试命令、分支名、端口、部署地址
- 踩过的坑和结论：某件事为什么不行、最后怎么解决的
- 明确做过的决定：走 A 不走 B，以及原因

一律不要：
- 一次性的进度、临时状态、这次的具体问题、寒暄
- 「已经完成/正在做/接下来要」这类流水账
- 只在这一次有效的东西（「现在跑一下测试」）
- 助手自己的猜测、没被确认的方案、没有定论的可能性
- 带指代、离开上下文就读不懂的话（「这次」「刚才」「上面说的」）
- 换个人看了不知道在说什么的缩写

每条都要能独立读懂，像写给三天后的自己。key 不超过 12 个字，value 一句话说清、
写具体值（命令、路径、端口、名字），不要写「按之前说的做」。

输出**只有**一个 JSON，不要解释：
{{"items":[{{"scope":"me|project|team","key":"不超过12个字","value":"不超过80个字"}}]}}

scope：me=只跟这个人有关；project=跟这个项目有关；team=所有人共用（机器地址、公共约定）。
这次可用的 scope：{scopes}。最多 {MAX_ITEMS} 条，通常 0–2 条。没有值得记的就输出 {{"items":[]}}。
{lang}
会话记录：
{transcript}
"""


def _parse_items(output: str) -> list[dict]:
    """从 Agent 的回话里挖出 items。模型爱加 ```json 围栏和前面一段话，都容忍。"""
    text = str(output or "").strip()
    if not text:
        return []
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    box = None
    # 先整段当 JSON 试：有的模型规规矩矩只给一个 {"items":[...]}
    for candidate in (text, text[text.find("{"): text.rfind("}") + 1] if "{" in text else ""):
        if not candidate:
            continue
        try:
            got = json.loads(candidate)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(got, list):
            box = {"items": got}
            break
        if isinstance(got, dict):
            box = got
            break
    if box is None:
        # 最后按「数组」再抠一遍：模型可能前面说一句话，然后直接给 [{...}]
        s2, e2 = text.find("["), text.rfind("]")
        if s2 >= 0 and e2 > s2:
            try:
                box = {"items": json.loads(text[s2:e2 + 1])}
            except Exception:  # noqa: BLE001
                box = None
    if box is None:
        return []
    if isinstance(box, dict) and "items" not in box and ("key" in box or "value" in box):
        box = {"items": [box]}          # 模型直接给了一条，没套 items
    items = box.get("items") if isinstance(box, dict) else box
    if not isinstance(items, list):
        return []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        key = str(it.get("key") or "").strip()
        val = str(it.get("value") or "").strip()
        scope = str(it.get("scope") or "me").strip().lower()
        if not key or not val:
            continue
        if scope not in ("me", "project", "team"):
            scope = "me"
        out.append({"scope": scope, "key": key, "value": val})
    return out[:MAX_ITEMS]


def _worth(item: dict, existing: list[dict]) -> tuple[bool, str]:
    """这条值不值得进记忆库。返回 (要不要, 不要的原因)。

    模型再听话也会漏，这里是最后一道闸：太空的 key、带指代的说法、和已有记忆一模一样的，
    一律不收。宁可这次什么都没记，也不要把记忆库变成流水账。
    """
    key = str(item.get("key") or "").strip()
    val = str(item.get("value") or "").strip()
    if len(key) < 2 or len(key) > 20:
        return False, "key_too_long"
    if key in _TOO_VAGUE:
        return False, "key_vague"
    if len(val) < 4:
        return False, "value_too_short"
    for word in _TRANSIENT:
        if val.startswith(word) or word in val[:12]:
            return False, "value_transient"
    for row in existing:
        same_key = str(row.get("key") or "") == key
        same_val = " ".join(str(row.get("value") or "").split()) == " ".join(val.split())
        # 一字不差：已经有了，不要重复记
        if same_key and same_val:
            return False, "already_known"
    return True, ""


def window(store, cid: str, idle: float = IDLE_SEC) -> dict | None:
    """这段会话是不是「已经安静了 idle 秒，且有还没抽过的消息」。

    返回 {messages, end_id, end_ts}；不该抽就返回 None。
    三个条件缺一不可：有消息、最后一句已经够久、水位之后还有新消息。
    """
    msgs = store.messages(cid)
    if not msgs:
        return None
    last = msgs[-1]
    if time.time() - _ts(last.get("ts") or "") < float(idle):
        return None
    water = store.seg_end_id(cid)
    fresh = [m for m in msgs if int(m.get("id") or 0) > water]
    if not fresh:
        return None
    return {"messages": fresh[-MAX_MSGS:], "end_id": int(last.get("id") or 0),
            "end_ts": str(last.get("ts") or "")}


def extract(svc, store, cid: str, agent: str = "", pid: str = "",
            actor: str = "local", idle: float = IDLE_SEC,
            force: bool = False) -> dict:
    """抽一遍并写进记忆。force=True 时不看是否够安静（页面上手动点「结束」用）。"""
    out = _extract(svc, store, cid, agent=agent, pid=pid, actor=actor,
                   idle=idle, force=force)
    # 结果落回会话：抽屉里能看到「上次沉淀记了几条、哪条为什么没记」，
    # 不用为了查这个去翻后台日志。
    try:
        store.set_recall_info(cid, {"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                    "items": out.get("items") or [],
                                    "dropped": out.get("dropped") or [],
                                    "skipped": out.get("skipped") or "",
                                    "error": out.get("error") or ""})
    except Exception:  # noqa: BLE001 - 记不下这个不该影响抽取本身
        pass
    return out


def _extract(svc, store, cid: str, agent: str = "", pid: str = "",
             actor: str = "local", idle: float = IDLE_SEC,
             force: bool = False) -> dict:
    win = window(store, cid, idle=0 if force else idle)
    if not win:
        return {"ok": True, "skipped": "还没安静下来，或者没有新消息", "items": []}
    chat = store.get(cid) or {}
    pid = pid or str(chat.get("project") or "")
    text = _transcript(win["messages"])
    if not text.strip():
        store.mark_seg_end(cid, win["end_id"])
        return {"ok": True, "skipped": "这一段没有文字", "items": []}
    # 「非必要不新增」的前置闸：一两句问答、几个字的来回，根本不用叫 Agent 去想。
    # 省一次调用，也省得它硬凑出一条「这里没什么可记的结论」。人手动点也一样——
    # 一句话的会话不是一段，点了也不该从里面挖东西。
    asked = [m for m in win["messages"] if m.get("role") == "user"]
    if len(win["messages"]) < MIN_MSGS or len(asked) < MIN_ASKED or len(text) < MIN_CHARS:
        store.mark_seg_end(cid, win["end_id"])
        return {"ok": True, "skipped": "这段太短，没必要抽", "items": []}

    scratch = Path(gettempdir()) / "autoloop-recall"
    scratch.mkdir(parents=True, exist_ok=True)
    task = scratch / f"prompt-{uuid.uuid4().hex[:8]}.txt"
    task.write_text(_prompt(text, bool(pid), _english()), encoding="utf-8")
    shim = (f"读取 {task} 这个文件，按里面的要求从会话记录里抽事实，"
            "只输出 JSON，不要任何解释。")
    res = svc._agent(shim, str(scratch), f"recall-{int(time.time() * 1000)}",
                     agent=agent or None, timeout=180)
    if not res.get("ok"):
        # 抽不出来不算失败：下次打开还会再试。水位不动。
        return {"ok": False, "error": str(res.get("error") or "Agent 调用失败")[:200],
                "items": []}

    saved = []
    dropped = []
    try:
        known = mem.listing(pid=pid, actor=actor)
    except Exception:  # noqa: BLE001
        known = []
    for it in _parse_items(res.get("output") or ""):
        sc, key, val = it["scope"], it["key"], it["value"]
        if sc == "project" and not pid:
            continue          # 没项目的会话不该往项目档里写
        ok, why = _worth(it, known)
        if not ok:
            dropped.append({"key": key, "why": why})
            continue
        try:
            row = mem.put(sc, pid if sc == "project" else actor, key, val, actor=actor)
        except Exception:     # noqa: BLE001
            continue
        known.append({"key": row.get("key"), "value": row.get("value")})
        saved.append({"scope": row.get("scope"), "key": row.get("key"),
                      "value": row.get("value")})
    store.mark_seg_end(cid, win["end_id"])
    return {"ok": True, "items": saved, "dropped": dropped, "end_id": win["end_id"]}


def kick(svc, store, cid: str, agent: str = "", pid: str = "",
         actor: str = "local") -> bool:
    """后台跑一次 extract。同一段会话同一时间只跑一份。

    锁落在库里（recall_claims）而不是进程里：多 worker 跑同一个库时，进程内的 set
    谁也不知道谁，同一段会被抽两遍，记忆库里就多出一条措辞略异的重复条目。
    """
    win = window(store, cid)
    if not win:
        return False
    try:
        got = store.claim_recall(cid, win["end_id"])
    except Exception:  # noqa: BLE001 - 抢锁失败就当作别人在抽
        return False
    if not got:
        return False

    def run():
        try:
            extract(svc, store, cid, agent=agent, pid=pid, actor=actor)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                store.release_recall(cid, win["end_id"])
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=run, name=f"recall-{cid}", daemon=True).start()
    return True


def kick_if_idle(svc, store, cid: str) -> bool:
    """页面打开一段会话时调它：够安静就顺手把上一段沉淀掉。"""
    chat = store.get(cid) or {}
    if not window(store, cid):
        return False
    return kick(svc, store, cid, agent=str(chat.get("agent") or ""),
                pid=str(chat.get("project") or ""), actor=str(chat.get("actor") or "local"))
