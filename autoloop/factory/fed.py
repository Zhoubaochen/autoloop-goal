"""跨服务的频道：A 的频道里坐着一个 B 家的 Agent。

两个服务各自跑着 autoloop，谁都不用对公网开管理口。做法很土但够用：
- A 发一张邀请（一串不可猜的 code，绑定这个频道 + 对方 bot 的名字）。
- B 拿着 code 去 A 的 `/factory/api/fed/handshake` 报到，然后**定时来拉**新消息。
- A 里的人 `@abc@bot 帮我看看` → B 拉到这句话，用本机 Agent 干完活，
  再 `POST /factory/api/fed/say` 把回答贴回 A（说话人就是 `abc@bot`）。

三点刻意的取舍：
1. **B 主动拉，A 不回调 B。** 回调要求 B 也能被 A 访问，内网里多半不通；
   轮询只要求 B 能连 A，A 那边一个入站口都不用开。
2. **B 侧是「镜子」**：本地只读地存一份消息，本地不另起自己的 Agent 在那儿搅局。
3. **code 就是凭据**，可以撤销、会过期；但它只对一条渠道生效（这个频道 + 这个 bot
   名字），拿到它既进不了管理页，也换不了别的频道。
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 6.0
UA = "autoloop-fed/1"


# ---------------- 两端共用的小工具 ----------------

def short_bot(bot: str) -> str:
    """`abc@bot` 的短名 `abc`：人写 @abc 也能叫到它，不用打全。"""
    name = str(bot or "").strip()
    return name.split("@", 1)[0] if "@" in name else name


def mentions(text: str, bot: str) -> bool:
    """这句话是不是在叫这个 bot。`@abc@bot` 和 `@abc` 都算。"""
    body = str(text or "")
    full = str(bot or "").strip()
    if not full:
        return False
    for token in {full, short_bot(full)}:
        if not token:
            continue
        if re.search(r"(?<![\w.])[@＠]\s*" + re.escape(token) + r"(?![\w.])", body, re.I):
            return True
    return False


def strip_mention(text: str, bot: str) -> str:
    """把称呼本身去掉，剩下的才是它要干的活。"""
    body = str(text or "")
    full = str(bot or "").strip()
    for token in sorted({full, short_bot(full)} - {""}, key=len, reverse=True):
        body = re.sub(r"(?<![\w.])[@＠]\s*" + re.escape(token) + r"(?![\w.])", " ", body,
                      flags=re.I)
    return " ".join(body.split())


def make_link(base: str, code: str) -> str:
    """给出去的那串地址：点开是 A 的频道页，粘到 B 里就能加入。"""
    base = str(base or "").rstrip("/")
    return base + "/factory/fed?c=" + urllib.parse.quote(str(code or ""))


def parse_link(raw: str) -> tuple[str, str]:
    """拆邀请链接 → (base, code)。只认 http(s)，受不了别的东西。

    这是唯一让人手输地址的地方，所以在这里挡住不该被请求的目标：
    带账号密码的 URL、`file:`、以及云主机元数据那种链路本地地址。
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("邀请链接是空的")
    if len(text) > 500:
        raise ValueError("这串太长了，不像是邀请链接")
    if "://" not in text:
        text = "http://" + text
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("这不像是邀请链接（要 http://地址/factory/fed?c=…）")
    qs = urllib.parse.parse_qs(parts.query or "")
    code = (qs.get("c") or qs.get("code") or [""])[0].strip()
    if not code:
        # 也允许直接把 code 贴在地址后面：…/factory/fed/<code>
        tail = parts.path.rstrip("/").rsplit("/", 1)[-1]
        code = tail if tail.startswith("inv-") else ""
    if not code:
        raise ValueError("链接里没有 code（应该是 …/factory/fed?c=inv-…）")
    # 先确认「这确实是张邀请」，再看它指向哪儿——否则把 bot 名字粘进来时
    # 会被当成带账号密码的 URL，报一句完全不相干的错
    if parts.username or parts.password:
        raise ValueError("链接里不该带账号密码")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ValueError("链接里没有主机地址")
    if host.startswith("169.254.") or host in ("metadata.google.internal",):
        raise ValueError("这个地址不能当频道用")
    return parts.scheme + "://" + parts.netloc, code


def _post(url: str, payload: dict, timeout: float = TIMEOUT) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            info = json.loads(body)
        except ValueError:
            info = {}
        raise FedError(info.get("error") or f"对面回 {exc.code}", info.get("hint") or "",
                       info.get("code") or "")


def _get(url: str, timeout: float = TIMEOUT) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            info = json.loads(body)
        except ValueError:
            info = {}
        raise FedError(info.get("error") or f"对面回 {exc.code}", info.get("hint") or "",
                       info.get("code") or "")


class FedError(Exception):
    def __init__(self, message: str, hint: str = "", code: str = ""):
        super().__init__(message)
        self.hint = hint
        self.code = str(code or "")


# ---------------- A 端：持有频道的那台 ----------------

def _meta_quote(meta_raw) -> dict:
    """从消息 meta 里抠出「引用」那一小段：跨节点也要能看到它在回哪句。"""
    raw = str(meta_raw or "")
    if raw[:1] != "{":
        return {}
    try:
        box = json.loads(raw)
    except ValueError:
        return {}
    q = box.get("quote")
    if not isinstance(q, dict):
        return {}
    text = " ".join(str(q.get("text") or "").split())[:160]
    if not text and not q.get("id"):
        return {}
    return {"id": int(q.get("id") or 0),
            "by": " ".join(str(q.get("by") or "").split())[:40], "text": text}


def host_messages(store, room: str, after: int = 0, limit: int = 200) -> dict:
    """从 after 往后给，按 id 顺序，一次最多 limit 条。

    以前是「取最新 N 条 + 光标跳到最大 id」：积压超过 N 条时中间那段永久丢失，
    而且两边都看不出来。现在取不完就把 truncated 标出来，光标停在最后一条，
    对面立刻再来一轮。
    """
    limit = max(1, int(limit or 200))
    rows = store.messages_after(room, after=int(after or 0), limit=limit)
    out = [{"id": int(r["id"]), "role": r.get("role") or "user",
            "who": r.get("who") or "", "content": r.get("content") or "",
            "ts": r.get("ts") or "", "reply_to": int(r.get("reply_to") or 0),
            "quote": _meta_quote(r.get("meta"))}
           for r in rows]
    cursor = int(out[-1].get("id") or 0) if out else int(after or 0)
    return {"messages": out, "cursor": cursor, "truncated": len(out) >= limit}


def host_say(store, room: str, bot: str, text: str, reply_to: int = 0) -> dict:
    """把 B 家 Agent 的回答贴回 A 的频道——说话人就是这个 bot 的名字。"""
    text = str(text or "").strip()
    if not text:
        raise FedError("回的内容是空的")
    if len(text) > 20000:
        raise FedError("这条太长了", "超过两万字，拆成几条发，或者放到文件里")
    msg = store.append(room, "bot", text, who=str(bot or "远端 Agent"),
                       meta=json.dumps({"fed": "in"}, ensure_ascii=False),
                       reply_to=int(reply_to or 0))
    return {"id": int(msg["id"]), "who": msg["who"], "ts": msg["ts"]}


# ---------------- B 端：把别人的频道挂过来 ----------------

def _fed_ids(store, rid: str) -> set[int]:
    """本地已经存过哪些「远端的消息 id」，防止拉两遍贴两遍。"""
    got = set()
    for row in store.messages(rid, limit=400):
        raw = str(row.get("meta") or "")
        if raw[:1] != "{":
            continue
        try:
            fid = json.loads(raw).get("fed_id")
        except ValueError:
            continue
        if fid:
            got.add(int(fid))
    return got


def _fed_map(store, rid: str) -> dict:
    """远端消息 id → 本机这条的 id：引用和串要对得上原话。"""
    got: dict = {}
    for row in store.messages(rid, limit=400):
        raw = str(row.get("meta") or "")
        if raw[:1] != "{":
            continue
        try:
            fid = json.loads(raw).get("fed_id")
        except ValueError:
            continue
        if fid:
            got[int(fid)] = int(row.get("id") or 0)
    return got


def _mirror_meta(fid: int, who: str, quote: dict | None = None,
                 qmap: dict | None = None) -> str:
    box: dict = {"fed_id": int(fid or 0), "fed_by": who or ""}
    if isinstance(quote, dict) and (quote.get("text") or quote.get("id")):
        q = {"id": int((qmap or {}).get(int(quote.get("id") or 0), 0)),
             "by": str(quote.get("by") or "")[:40],
             "text": str(quote.get("text") or "")[:160]}
        if q["id"] or q["text"]:
            box["quote"] = q
    return json.dumps(box, ensure_ascii=False)


def join(store, raw_link: str, bot: str) -> dict:
    """B 端加入：报到 → 建镜子频道（同一张邀请再粘一次就复用）→ 灌历史。

    报到时候带上本机身份（instance），一张邀请只认一台机器：
    否则同一个 code 贴到两台机器上，两台同名 bot 会同时答同一句话。
    """
    base, code = parse_link(raw_link)
    bot = str(bot or "").strip()
    if not bot:
        raise FedError("给自己起个名字", "比如 abc@bot，A 那边 @ 的就是它")
    info = _post(base + "/factory/api/fed/handshake",
                 {"code": code, "bot": bot, "url": base,
                  "instance": store.instance_id()})
    if not info.get("ok"):
        raise FedError(info.get("error") or "对面没答应", info.get("hint") or "")
    room = info.get("room") or {}
    name = str(room.get("name") or "远端频道")
    topic = str(room.get("topic") or "")
    old = store.federated_by(base, code, bot)
    if old:
        # 同一个频道同一张邀请：更新那间镜子，别在列表里长出第二个一模一样的
        store.update(str(old["id"]), name or None, topic)
        store.set_remote_state(str(old["id"]), "")
        link = store.get(str(old["id"])) or old
    else:
        link = store.link_remote(name, base, code, bot, topic,
                                 remote_project=str(room.get("project_name") or ""))
    rid = str(link["id"])
    fmap = _fed_map(store, rid)
    for m in info.get("messages") or []:
        fid = int(m.get("id") or 0)
        if fid and fid in fmap:
            continue
        row = store.append(rid, str(m.get("role") or "user"), str(m.get("content") or ""),
                           who=str(m.get("who") or ""),
                           meta=_mirror_meta(fid, m.get("who") or "", m.get("quote"), fmap),
                           ts=str(m.get("ts") or ""),
                           reply_to=fmap.get(int(m.get("reply_to") or 0), 0))
        if fid:
            fmap[fid] = int(row["id"])
    cur = int(info.get("cursor") or 0)
    if cur > int(link.get("cursor") or 0):
        store.set_cursor(rid, cur)
    return {"room": store.get(rid), "base": base, "bot": bot,
            "messages": len(info.get("messages") or [])}


def pull(store, room: dict) -> dict:
    """拉一次新消息，落本地；叫到我的那几条顺手排进队列。

    一次没拉完（对面还有积压）就接着拉，最多五轮——不然要等下一个轮询周期，
    消息多的时候看着像卡住了。
    """
    rid = str(room.get("id") or "")
    base = str(room.get("remote_url") or "").rstrip("/")
    code = str(room.get("remote_code") or "")
    bot = str(room.get("remote_bot") or "")
    if not base or not code:
        return {"added": 0, "queued": 0}
    if str(room.get("remote_state") or "") == "removed":
        return {"added": 0, "queued": 0, "state": "removed"}
    inst = store.instance_id()
    added = queued = 0
    for _ in range(5):
        cur_room = store.get(rid) or room
        after = int(cur_room.get("cursor") or 0)
        qs = urllib.parse.urlencode({"code": code, "after": after, "instance": inst})
        try:
            data = _get(base + "/factory/api/fed/pull?" + qs)
        except FedError as exc:
            # 被移出 / 频道被删 / 邀请被作废：这件事必须让人看见，不能静默地一直拉空
            if exc.code in ("bot_removed", "room_unknown", "code_invalid"):
                _mark_lost(store, rid, exc)
                return {"added": added, "queued": queued, "state": exc.code}
            return {"added": added, "queued": queued, "error": "unreachable"}
        except (OSError, ValueError):
            return {"added": added, "queued": queued, "error": "unreachable"}
        seen = _fed_ids(store, rid)
        fmap = _fed_map(store, rid)
        _sync_room_head(store, rid, data.get("room") or {})
        for m in data.get("messages") or []:
            fid = int(m.get("id") or 0)
            if not fid or fid in seen:
                continue
            # 这条是本机 bot 自己贴回 A 的回答，A 那边又原样返回来了：
            # 本地已经有一条，别再存一遍（同一个名字说两次，人会以为 Agent 答了两遍）
            if str(m.get("role") or "") == "bot" and str(m.get("who") or "") == bot:
                seen.add(fid)
                continue
            row = store.append(rid, str(m.get("role") or "user"), str(m.get("content") or ""),
                               who=str(m.get("who") or ""),
                               meta=_mirror_meta(fid, m.get("who") or "", m.get("quote"), fmap),
                               ts=str(m.get("ts") or ""),
                               reply_to=fmap.get(int(m.get("reply_to") or 0), 0))
            added += 1
            fmap[fid] = int(row["id"])
            text = str(m.get("content") or "")
            # A 里的人 @ 了我：排一条队，交给本机 Agent（回答会回传到 A）
            if str(m.get("role") or "") == "user" and mentions(text, bot):
                store.queue_add(rid, int(row["id"]), str(m.get("who") or "远端"),
                                strip_mention(text, bot), agent=bot)
                queued += 1
        cur = int(data.get("cursor") or 0)
        if cur > after:
            store.set_cursor(rid, cur)
        if not data.get("truncated"):
            break
    return {"added": added, "queued": queued}


def _sync_room_head(store, rid: str, head: dict) -> None:
    """对面改了频道名/主题，镜子跟着改——不然本地永远显示加入那天的名字。"""
    name = str(head.get("name") or "").strip()
    topic = str(head.get("topic") or "")
    cur = store.get(rid) or {}
    if not name or name == str(cur.get("name") or ""):
        if topic == str(cur.get("topic") or ""):
            return
    store.update(rid, name or None, topic)


_LOST_TEXT = {
    "bot_removed": "对面把你移出了这个频道，这里说的话传不过去了。",
    "code_invalid": "对面把这张邀请作废了（多半是把你移出了这个频道），这里说的话传不过去了。",
    "room_unknown": "对面这个频道已经删掉了，这里说的话传不过去了。",
}


def _mark_lost(store, rid: str, exc: Exception) -> None:
    """被移出 / 频道没了：在频道里留一句人话，并把镜子标成断了。"""
    cur = store.get(rid) or {}
    if str(cur.get("remote_state") or "") == "removed":
        return
    store.set_remote_state(rid, "removed")
    text = _LOST_TEXT.get(str(getattr(exc, "code", "") or ""), str(exc))
    store.append(rid, "bot", text, who="系统",
                 meta=json.dumps({"fed_sys": 1}, ensure_ascii=False))


def push_reply(store, room: dict, text: str, reply_to: int = 0) -> dict:
    """把本机 Agent 的回答贴回 A 的频道。"""
    base = str(room.get("remote_url") or "").rstrip("/")
    code = str(room.get("remote_code") or "")
    bot = str(room.get("remote_bot") or "")
    if not base or not code:
        raise FedError("这个频道没记着回去的路")
    res = _post(base + "/factory/api/fed/say",
                {"code": code, "bot": bot, "text": text,
                 "reply_to": int(reply_to or 0), "instance": store.instance_id()})
    if not res.get("ok"):
        raise FedError(res.get("error") or "对面没收下这条回答")
    return res


def sync_all(store) -> dict:
    """B 端轮询入口：所有镜子频道都拉一遍。"""
    total = {"added": 0, "queued": 0, "rooms": 0}
    for room in store.federated_rooms():
        res = pull(store, room)
        total["rooms"] += 1
        total["added"] += int(res.get("added") or 0)
        total["queued"] += int(res.get("queued") or 0)
    return total


class FedPoller:
    """跟着 RoomRunner 一起跑的同步线程：每隔几秒去对面拉一次。"""

    def __init__(self, store, interval: float = 3.0):
        self.store = store
        self.interval = interval
        self._stop = threading.Event()
        self._thread = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="fed-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                sync_all(self.store)
            except Exception:  # noqa: BLE001 - 同步失败不能把线程搞死
                pass
            self._stop.wait(self.interval)
