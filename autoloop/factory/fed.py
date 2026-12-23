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
    """拆邀请链接 → (base, code)。只认 http(s)，受不了别的东西。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("邀请链接是空的")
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
        raise FedError(info.get("error") or f"对面回 {exc.code}", info.get("hint") or "")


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
        raise FedError(info.get("error") or f"对面回 {exc.code}", info.get("hint") or "")


class FedError(Exception):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


# ---------------- A 端：持有频道的那台 ----------------

def host_messages(store, room: str, after: int = 0, limit: int = 200) -> dict:
    rows = store.messages(room, after=int(after or 0), limit=int(limit or 200))
    out = [{"id": int(r["id"]), "role": r.get("role") or "user",
            "who": r.get("who") or "", "content": r.get("content") or "",
            "ts": r.get("ts") or ""} for r in rows]
    cursor = max([m["id"] for m in out], default=int(after or 0))
    return {"messages": out, "cursor": cursor}


def host_say(store, room: str, bot: str, text: str, reply_to: int = 0) -> dict:
    """把 B 家 Agent 的回答贴回 A 的频道——说话人就是这个 bot 的名字。"""
    text = str(text or "").strip()
    if not text:
        raise FedError("回的内容是空的")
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


def join(store, raw_link: str, bot: str) -> dict:
    """B 端加入：报到 → 建镜子频道 → 灌最近这段历史。"""
    base, code = parse_link(raw_link)
    bot = str(bot or "").strip()
    if not bot:
        raise FedError("给自己起个名字", "比如 abc@bot，A 那边 @ 的就是它")
    info = _post(base + "/factory/api/fed/handshake",
                 {"code": code, "bot": bot, "url": base})
    if not info.get("ok"):
        raise FedError(info.get("error") or "对面没答应", info.get("hint") or "")
    room = info.get("room") or {}
    link = store.link_remote(str(room.get("name") or "远端频道"), base, code, bot,
                             str(room.get("topic") or ""))
    rid = str(link["id"])
    for m in info.get("messages") or []:
        meta = json.dumps({"fed_id": int(m.get("id") or 0),
                           "fed_by": m.get("who") or ""}, ensure_ascii=False)
        store.append(rid, str(m.get("role") or "user"), str(m.get("content") or ""),
                     who=str(m.get("who") or ""), meta=meta)
    store.set_cursor(rid, int(info.get("cursor") or 0))
    return {"room": store.get(rid), "base": base, "bot": bot,
            "messages": len(info.get("messages") or [])}


def pull(store, room: dict) -> dict:
    """拉一次新消息，落本地；叫到我的那几条顺手排进队列。"""
    rid = str(room.get("id") or "")
    base = str(room.get("remote_url") or "").rstrip("/")
    code = str(room.get("remote_code") or "")
    bot = str(room.get("remote_bot") or "")
    after = int(room.get("cursor") or 0)
    if not base or not code:
        return {"added": 0, "queued": 0}
    qs = urllib.parse.urlencode({"code": code, "after": after})
    try:
        data = _get(base + "/factory/api/fed/pull?" + qs)
    except (FedError, OSError, ValueError):
        # 对面没开、网断了：下次再来，不能把同步线程搞死
        return {"added": 0, "queued": 0, "error": "unreachable"}
    seen = _fed_ids(store, rid)
    added = queued = 0
    for m in data.get("messages") or []:
        fid = int(m.get("id") or 0)
        if not fid or fid in seen:
            continue
        # 这条是本机 bot 自己贴回 A 的回答，A 那边又原样返回来了：
        # 本地已经有一条，别再存一遍（同一个名字说两次，人会以为 Agent 答了两遍）
        if str(m.get("role") or "") == "bot" and str(m.get("who") or "") == bot:
            continue
        meta = json.dumps({"fed_id": fid, "fed_by": m.get("who") or ""}, ensure_ascii=False)
        row = store.append(rid, str(m.get("role") or "user"), str(m.get("content") or ""),
                           who=str(m.get("who") or ""), meta=meta)
        added += 1
        text = str(m.get("content") or "")
        # A 里的人 @ 了我：排一条队，交给本机 Agent（回答会回传到 A）
        if str(m.get("role") or "") == "user" and mentions(text, bot):
            store.queue_add(rid, int(row["id"]), str(m.get("who") or "远端"),
                            strip_mention(text, bot))
            queued += 1
    cur = int(data.get("cursor") or 0)
    if cur > after:
        store.set_cursor(rid, cur)
    return {"added": added, "queued": queued}


def push_reply(store, room: dict, text: str, reply_to: int = 0) -> dict:
    """把本机 Agent 的回答贴回 A 的频道。"""
    base = str(room.get("remote_url") or "").rstrip("/")
    code = str(room.get("remote_code") or "")
    bot = str(room.get("remote_bot") or "")
    if not base or not code:
        raise FedError("这个频道没记着回去的路")
    res = _post(base + "/factory/api/fed/say",
                {"code": code, "bot": bot, "text": text, "reply_to": int(reply_to or 0)})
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
