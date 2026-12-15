"""通信协议：事件、卡片、回执的数据结构与 Agent 协议块解析。

约定（与 Node 版一致）：
- 中台对 Agent 只有一个约定：在最后一条回复里交代结果。
- 需要请示时，在回复末尾附一段 ```agent-autoloop``` 代码块，内容是 JSON：
  {"ask":[...], "notice":[...], "resolve":[...], "later":[...], "events":[...]}
- 指令数据分离：事件里的外部文字只进 data 字段（资料），不拼进提示词；
  事件自带 cwd/agent/access 字段会被校验直接拒收。
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field

from .log import info, warn
from . import clock
from .prompts import DEFAULT_PROMPT_TEMPLATES, with_system_prompt

# 协议块：语言标记允许 agent-autoloop / agent_autoloop、大小写、可带 json 后缀
_PROTO_FENCE = r"```\s*agent[-_]autoloop(?:\s+json)?\s*\n?"
PROTO_BLOCK_RE = re.compile(_PROTO_FENCE + r"(\{.*?\})\s*```",
                            re.DOTALL | re.IGNORECASE)
_PROTO_MARK_RE = re.compile(r"```\s*agent[-_]autoloop", re.IGNORECASE)

MAX_HOPS = 8  # 跳数熔断上限，与原版一致

# 输出约定默认文本；系统参数页可改，但必须保留 agent-autoloop 标记。
AGENT_CONTRACT = DEFAULT_PROMPT_TEMPLATES["contract"]

CONTRACT_TAIL = """[最后提醒] 结尾要有 ```agent-autoloop 块，无事项写 {}。"""


def with_contract(prompt: str, has_contract: bool | None = None,
                  system_prompt: str = "", contract: str = "") -> str:
    """给提示词补上输出约定；用户自己写过 agent-autoloop 约定就不重复追加。

    放在**最前面**（长任务里模型最容易忘掉结尾的格式要求），并在任务之后再提醒
    一次——首尾各一次比只在末尾说一遍的遵从率高得多。
    管理员配置的系统提示词再放到最外层最前面；输出约定可由系统参数页改，
    但协议标记和末尾提醒仍由系统保证。
    """
    text = (prompt or "").rstrip()
    contract_text = (contract or "").strip() or AGENT_CONTRACT
    if has_contract is None:
        # 只认真正的围栏标记，不认正文里“agent-autoloop”这个词：
        # 证据/纪律说明里都会提到这个词，按词判会把输出约定整段丢掉。
        has_contract = bool(_PROTO_MARK_RE.search(text))
    if has_contract:
        body = text
    elif not text:
        body = contract_text
    else:
        body = f"{contract_text}\n\n[任务]\n{text}"
    if "agent-autoloop" not in body or CONTRACT_TAIL not in body:
        body = f"{body}\n\n{CONTRACT_TAIL}"
    return with_system_prompt(body, system_prompt)


# 格式修复轮：只让 Agent 把已有结论转成协议块，不重新干活
REPAIR_PROMPT = """只做格式转换，不要重新执行任务，不要调用任何工具，不要解释你在做什么。
下面 <结论> 里是那个 Agent 这一轮说的话。请从中提取信息，只输出一个 JSON 代码块，
语言标记写 agent-autoloop，格式照下面这个（没有的字段就省略）：

```agent-autoloop
{"ask": [{"title": "标题", "text": "说明", "options": ["选项1", "选项2"]}],
 "task_evidence": [{"claim": "结论", "type": "artifact", "ref": "文件路径", "result": "读到什么"}]}
```

要求：
- 除了这个代码块，不要输出任何一个字，不要写"好的""以下是"。
- 没有要请示的事、也没有要单独告知的事，就只输出一个空对象 {}。
- 不要用 ```json 作为语言标记。
- **如果 <结论> 里已经写了 task_evidence 或 evidence，必须原样保留，不能省略、不能改写 ref 路径、不能改类型。**

<结论>
{body}
</结论>"""


def now_iso() -> str:
    return clock.now_iso()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


@dataclass
class Event:
    """一条进入内核的标准事件。"""

    type: str                # 事件类型，如 demo.start / github.issues.opened / cron.daily
    source: str = "manual"   # 来源：manual / cron / http / github ...
    object: str = ""         # 对象标识（如仓库名、设备名），用于合并并发
    data: dict = field(default_factory=dict)   # 资料（外部文字只放这里）
    hop: int = 1             # 派发层数，用于跳数熔断
    id: str = field(default_factory=lambda: new_id("ev"))
    ts: str = field(default_factory=now_iso)

    @classmethod
    def from_dict(cls, d: dict) -> "Event":
        # 指令数据分离：事件声称的 cwd/agent/access 一律不信任，拒收
        for banned in ("cwd", "agent", "access", "skill"):
            if banned in d:
                raise ValueError(f"事件携带不被信任的字段: {banned}")
        return cls(
            type=str(d.get("type", "")).strip(),
            source=str(d.get("source", "manual")).strip() or "manual",
            object=str(d.get("object", "")).strip(),
            data=dict(d.get("data") or {}),
            hop=int(d.get("hop", 1)),
        )

    def to_dict(self) -> dict:
        return {"id": self.id, "type": self.type, "source": self.source,
                "object": self.object, "data": self.data, "hop": self.hop, "ts": self.ts}


@dataclass
class Ask:
    """一张需要用户拍板的卡片。"""

    title: str = ""
    text: str = ""
    options: list = field(default_factory=list)
    key: str = field(default_factory=lambda: new_id("ask"))


@dataclass
class Receipt:
    """Agent 一轮干完后的回执。"""

    job_id: str
    ok: bool = True
    reply: str = ""                    # Agent 的最后一条回复（交代结果）
    output: str = ""                   # Agent 这一轮的完整原始输出（日志/页面用）
    ask: list = field(default_factory=list)      # 需要用户拍板的问题
    notice: list = field(default_factory=list)   # 发给用户的普通通知
    resolve: list = field(default_factory=list)  # 关闭已解决卡片 [card_id]
    later: list = field(default_factory=list)    # 预约复查 [seconds]
    events: list = field(default_factory=list)   # 触发新事件 [Event dict]
    evidence: list = field(default_factory=list) # 自动化任务的执行证据
    error: str = ""
    source: str = ""                   # 结构化来源：file / block / repair / none
    session_id: str = ""               # iCode 等支持会话的 Agent 返回的会话 id

    def to_dict(self) -> dict:
        return {"job_id": self.job_id, "ok": self.ok, "reply": self.reply,
                "ask": self.ask, "notice": self.notice, "resolve": self.resolve,
                "later": self.later, "events": self.events,
                "evidence": self.evidence, "error": self.error,
                "session_id": self.session_id}


# 宽容解析：iCode 这类通用 Agent 经常写 ```json、中文引号、尾逗号，
# 甚至干脆不加围栏直接贴一个 JSON。全部认，别因为标记不对就把整轮结果丢了。
_JSON_FENCE = re.compile(r"```\s*(?:json)?\s*\n?\s*(\{.*?\})\s*```",
                         re.DOTALL | re.IGNORECASE)
_CN_PUNCT = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'",
                           "\u2019": "'", "\uff0c": ",", "\uff1a": ":"})
RECEIPT_KEYS = ("ask", "notice", "resolve", "later", "events", "reply")


def _clean_json(raw: str) -> str:
    """把最常见的 JSON 手误修掉（不改变语义）。"""
    t = raw.strip()
    if t.lower().startswith("json"):
        t = t[4:].strip()
    t = t.translate(_CN_PUNCT)
    t = re.sub(r"//[^\n]*", "", t)
    t = re.sub(r"/\*.*?\*/", "", t, flags=re.DOTALL)
    t = re.sub(r",\s*([}\]])", r"\1", t)      # 尾逗号
    return t


def _try_load(raw: str) -> dict | None:
    for cand in (raw, _clean_json(raw)):
        try:
            data = json.loads(cand)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _balanced_end(text: str, start: int) -> int:
    """找到从 start 的花括号开始的配对结尾位置（跳过字符串里的括号）。"""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    return -1


def _looks_receipt(d: dict) -> bool:
    return any(k in d for k in RECEIPT_KEYS)


def _iter_objects(text: str):
    """扫出文本里所有像 JSON 对象的片段（含没加围栏的）。"""
    out = []
    i = 0
    while True:
        i = text.find("{", i)
        if i < 0:
            break
        end = _balanced_end(text, i)
        if end > 0:
            obj = _try_load(text[i:end])
            if isinstance(obj, dict):
                out.append((i, end, obj))
        i += 1
    return out


def find_protocol_block(output: str) -> tuple[dict, int, int] | None:
    """找本轮回执：优先 agent-autoloop 块，其次 json 块，最后裸 JSON。

    返回 (数据, 起始位置, 结束位置)；找不到返回 None。位置用于从正文里剔除。
    """
    text = output or ""
    blocks = list(PROTO_BLOCK_RE.finditer(text))
    for m in reversed(blocks):
        raw = m.group(1)
        data = _try_load(raw)
        if data is not None:
            return data, m.start(), m.end()
        # 块找到了但 JSON 修不好：必须响一声，别让"写坏了"看起来像"没写"
        warn("protocol", "Agent 输出的协议块 JSON 非法，该块被忽略",
             raw=raw[:200])
    for m in reversed(list(_JSON_FENCE.finditer(text))):
        data = _try_load(m.group(1))
        if data is not None and _looks_receipt(data):
            info("protocol", "Agent 用 json 围栏代替了 agent-autoloop 围栏，已宽容解析")
            return data, m.start(), m.end()
    for st, en, obj in reversed(_iter_objects(text)):
        if _looks_receipt(obj):
            info("protocol", "Agent 的协议块没有围栏，按裸 JSON 解析")
            return obj, st, en
    if _PROTO_MARK_RE.search(text):
        m = _PROTO_MARK_RE.search(text)
        warn("protocol", "输出里有协议块标记，但没有可解析的 JSON（花括号/格式不完整）",
             preview=text[m.start():m.start() + 200])
    return None


def parse_protocol_block(output: str) -> dict | None:
    """从 Agent 输出里提取协议 JSON；找不到/写坏返回 None。"""
    found = find_protocol_block(output)
    return found[0] if found else None


def split_protocol_block(output: str) -> tuple[str, dict | None]:
    """拆出协议块与剩余正文。"""
    found = find_protocol_block(output)
    if not found:
        return output, None
    data, start, end = found
    cleaned = (output[:start] + output[end:]).rstrip()
    return cleaned, data


def receipt_from_dict(data: dict, reply: str, ok: bool = True,
                      job_id: str = "") -> Receipt:
    """从一份 JSON 对象（回执文件或协议块）构造回执，字段按类型清洗。

    这里只做类型整形；events 里的不可信字段由 Event.from_dict 在 ingest 时拒收。
    """
    r = Receipt(job_id=job_id, ok=ok, reply=(reply or "").strip())
    if not isinstance(data, dict):
        return r
    ask = data.get("ask")
    if isinstance(ask, (list, dict, str)):
        r.ask = ask if isinstance(ask, list) else [ask]
    notice = data.get("notice")
    if isinstance(notice, str):
        notice = [notice]
    if isinstance(notice, list):
        r.notice = [str(x) for x in notice if str(x).strip()]
    resolve = data.get("resolve")
    if isinstance(resolve, str):
        resolve = [resolve]
    if isinstance(resolve, list):
        r.resolve = [str(x) for x in resolve]
    later = data.get("later")
    if isinstance(later, (int, float)):
        later = [later]
    if isinstance(later, list):
        r.later = [x for x in later if isinstance(x, (int, float))]
    events = data.get("events")
    if isinstance(events, dict):
        events = [events]
    if isinstance(events, list):
        r.events = [x for x in events if isinstance(x, dict)]
    raw_ev = data.get("evidence") or data.get("task_evidence")
    if isinstance(raw_ev, dict):
        raw_ev = [raw_ev]
    if isinstance(raw_ev, list):
        r.evidence = [x for x in raw_ev if isinstance(x, dict)]
    if not r.reply and isinstance(data.get("reply"), str):
        r.reply = data["reply"].strip()
    return r


def build_receipt(job_id: str, output: str, exit_ok: bool = True) -> Receipt:
    """把 Agent 的完整输出转成回执。"""
    reply, block = split_protocol_block(output)
    if block is None and exit_ok and (output or "").strip():
        info("protocol", "Agent 未返回协议块，本轮按纯文本处理",
             chars=len(output or ""), preview=(output or "").strip()[:120])
    r = receipt_from_dict(block or {}, reply, ok=exit_ok, job_id=job_id)
    r.source = "block" if block is not None else "none"
    return r
