"""配置与规则：加载 rules.json / config.json，校验，cron 匹配。

目录约定（可用环境变量 AGENT_AUTOLOOP_HOME 覆盖）：
  ~/.agent-autoloop/
    rules.json      # 规则：when -> to/agent/cwd/prompt ...
    config.json     # agents / channels / sources / hub / keys
    autoloop.db     # 事实日志（SQLite，自动创建）
    plugins/        # 第三方插件目录
    state/          # 运行时文件（如 pid）
"""

from __future__ import annotations

import json
import sqlite3
import os
import re
from dataclasses import dataclass, field

from .textsafety import clean_external
from .prompts import (DEFAULT_SYSTEM_PROMPT, MAX_SYSTEM_PROMPT,
                      default_prompt_templates, normalize_prompt_templates)
from datetime import datetime, timedelta
from . import clock
from .log import warn
from pathlib import Path


def home_dir() -> Path:
    env = os.environ.get("AGENT_AUTOLOOP_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".agent-autoloop"


# 数据目录里这些文件含口令哈希、令牌哈希、事件源签名密钥，或含「明文口令只打印一次」
# 那行日志——默认 umask 下是 644，同机其他用户能读。启动时统一收紧到 600。
_PRIVATE_FILES = ("config.json", "tokens.json", "rules.json",
                  "hub.out.log", "hub.err.log", "out.log", "err.log")


def harden_files(home: Path | None = None) -> list[str]:
    """把数据目录里的敏感文件改成 600，返回实际改过的文件名。

    Windows 上 os.chmod 对 ACL 基本没作用，直接跳过（那边靠单用户环境）。
    失败不抛异常：只是权限收紧，改不动不该拦着服务启动。
    """
    if os.name == "nt":
        return []
    base = Path(home) if home else home_dir()
    changed = []
    for name in _PRIVATE_FILES:
        p = base / name
        try:
            if not p.is_file():
                continue
            mode = p.stat().st_mode & 0o777
            if mode & 0o077:
                os.chmod(p, 0o600)
                changed.append(str(p))
        except OSError:
            continue
    return changed


# ---------------- 提示词占位符：外部值一律净化 ----------------
# type/object/changed 与 data 字段全部来自外部事件，不能原样拼进指令：
# 折成单行（防伪造新指令）、去掉控制字符、拆掉 agent-autoloop 协议围栏、限长。
_FENCE = "```agent-autoloop"
_PLACE_LIMIT = {"type": 80, "object": 200, "changed": 20, "field": 500}
_PLACE_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# 事件 data 里按字段取值：{data.部门}、{data.ticket_id}。
# 只认显式写出来的字段名，不做「整包塞进去」——提示词里引了哪个字段是看得见的，
# 外部多塞的字段不会自己混进来。
_DATA_FIELD = re.compile(r"\{data\.([A-Za-z0-9_\u4e00-\u9fff]{1,32})\}")


def _clean_placeholder(value, limit: int) -> str:
    # 统一走 textsafety：控制符/零宽/双向符/换行/协议围栏都在这层处理掉
    return clean_external(value, limit)


def _glob_match(text: str, pattern: str) -> bool:
    """简易通配：* 匹配任意字符（不跨段）"""
    if pattern.endswith("*"):
        return text.startswith(pattern[:-1])
    return text == pattern


def _event_value(event, key: str):
    """按 when.match 的键从事件里取值：type / object / source / data.字段 / 裸字段名。

    取不到返回 None（区分「没有这个字段」和「字段是空串」——两种情况都算不命中，
    但说明写起来不一样，人要能看懂为什么没处理）。
    """
    k = str(key or "").strip()
    if not k:
        return None
    if k == "type":
        return getattr(event, "type", None)
    if k == "object":
        return getattr(event, "object", None)
    if k == "source":
        return getattr(event, "source", "") or ""
    if k.startswith("data."):
        cur = getattr(event, "data", None)
        parts = [p for p in k[5:].split(".") if p]
        for part in parts:
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur
    data = getattr(event, "data", None)
    if isinstance(data, dict) and k in data:
        return data[k]      # 裸字段名也认：人一般就写「级别」而不是「data.级别」
    return None


def _rule_match(name: str, raw) -> dict:
    """when.match：进规则前的确定性过滤。

    值可以是字符串（等值 / 尾部 * 通配）或字符串数组（命中任一）。写错直接报错——
    静默忽略等于过滤条件凭空消失，比配错更危险。空值项丢掉：写了空列表等于没写。
    """
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            f"规则 {name}: when.match 应该是对象，例如 {{\"data.级别\": [\"P0\", \"P1\"]}}")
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


# ---------------- cron 匹配（标准 5 段：分 时 日 月 周） ----------------
# 每段支持：*  */n  n  n-m  n-m/s  n/s 及逗号列表（与 crontab 一致）

_CRON_PART = re.compile(r"^(\*|\d+)(?:-(\d+))?(?:/(\d+))?$")


def _cron_part_ok(spec: str, value: int) -> bool:
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        m = _CRON_PART.match(part)
        if not m:
            raise ValueError(f"非法 cron 字段: {part!r}")
        start, end, step = m.group(1), m.group(2), m.group(3)
        step = int(step) if step else 1
        if end is None:
            lo = hi = 0 if start == "*" else int(start)
            if start == "*":
                hi = 59
        else:
            lo, hi = int(start), int(end)
            if start == "*":
                lo = 0
        if lo <= value <= hi and (value - lo) % step == 0:
            return True
    return False


def cron_matches(expr: str, dt: datetime) -> bool:
    """匹配 5 段 cron（分钟 小时 日 月 星期）。无效表达式抛 ValueError。"""
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"cron 需要 5 段（分 时 日 月 周），收到: {expr!r}")
    minute, hour, day, month, weekday = parts
    return (
        _cron_part_ok(minute, dt.minute)
        and _cron_part_ok(hour, dt.hour)
        and _cron_part_ok(day, dt.day)
        and _cron_part_ok(month, dt.month)
        and _cron_part_ok(weekday, dt.isoweekday() % 7)   # 0=周日，与 crontab 一致
    )


def next_cron_time(expr: str, after: datetime | None = None, days: int = 400):
    """下一次会命中这条 cron 的时间（本地时区，含 tzinfo）；永远不命中返回 None。

    只按「分钟」推进：先算好这组表达式允许的分钟/小时，再一天一天往后找，
    普通表达式当天就能找到，2 月 29 日这种最坏也只在 400 天内兜一圈，不会卡住页面。
    """
    after = after or clock.now()
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"cron 需要 5 段（分 时 月 日 周），收到: {expr!r}")
    minute, hour, day, month, weekday = parts
    mins = [m for m in range(60) if _cron_part_ok(minute, m)]
    hrs = [h for h in range(24) if _cron_part_ok(hour, h)]
    if not mins or not hrs:
        return None
    start = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    day0 = start.date()
    for i in range(max(1, int(days))):
        d = day0 + timedelta(days=i)
        if not _cron_part_ok(month, d.month):
            continue
        if not _cron_part_ok(day, d.day):
            continue
        if not _cron_part_ok(weekday, d.isoweekday() % 7):   # 0=周日
            continue
        for h in hrs:
            for mi in mins:
                dt = datetime(d.year, d.month, d.day, h, mi, tzinfo=after.tzinfo)
                if dt >= start:
                    return dt
    return None


def upcoming_cron_times(expr: str, count: int = 5, after: datetime | None = None,
                        days: int = 800):
    """接下来的 N 次命中时间（页面「接下来 5 次」预览用）。

    坏表达式照旧抛 ValueError；永远不命中（比如 2 月 30 日）返回空列表。
    """
    out = []
    cur = after or clock.now()
    for _ in range(max(1, int(count))):
        dt = next_cron_time(expr, after=cur, days=days)
        if dt is None:
            break
        out.append(dt)
        cur = dt
    return out


# ---------------- 规则 ----------------

def normalize_rule_dirs(value) -> list[str]:
    """规则里的监控目录：数组 / 换行串都认，去空去重，保留用户顺序。"""
    if value in (None, ""):
        return []
    if isinstance(value, (list, tuple)):
        items = [str(x) for x in value]
    else:
        items = str(value).replace("\r", "\n").split("\n")
    out: list[str] = []
    seen = set()
    for it in items:
        d = it.strip()
        if not d or d in seen:
            continue
        seen.add(d)
        out.append(d)
    return out


def normalize_archive_dirs(value) -> list[str]:
    """自动归档白名单：只认绝对路径，去空去重、去掉结尾斜杠。

    相对路径一律丢弃而不是补成当前目录——白名单差一个层级就变成"整个盘都允许
    自动归档"，宁可让用户看着列表是空的。
    """
    if value in (None, ""):
        return []
    items = [str(x) for x in value] if isinstance(value, (list, tuple)) \
        else str(value).replace("\r", "\n").split("\n")
    out: list[str] = []
    for it in items:
        d = it.strip()
        if not d or not os.path.isabs(os.path.expanduser(d)):
            continue
        d = d.rstrip("/\\") or d
        if d not in out:
            out.append(d)
    return out


def path_under(path: str, root: str) -> bool:
    """path 是否在 root 目录里（含 root 自身）。Windows 下不区分大小写和斜杠。"""
    try:
        p = os.path.abspath(os.path.expanduser(str(path)))
        r = os.path.abspath(os.path.expanduser(str(root)))
    except (OSError, ValueError):
        return False
    if os.name == "nt":
        p, r = p.lower(), r.lower()
    p = p.replace("/", os.sep) if os.sep == "\\" and "/" in p else p
    r = r.replace("/", os.sep) if os.sep == "\\" and "/" in r else r
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


@dataclass
class When:
    cron: str | None = None        # "分 时 日 月 周"
    sources: list = field(default_factory=list)   # 事件来源白名单
    types: list = field(default_factory=list)     # 事件类型匹配（支持 * 通配）
    objects: list = field(default_factory=list)   # 处理对象匹配（支持 * 通配；空 = 不限制）
    manual: bool = False           # 是否可由 try 手动触发
    dirs: list = field(default_factory=list)      # 本规则只认这些目录（空 = 用全局监控目录）
    interval: int = 0              # 本规则要求的扫描间隔（0 = 用全局），目前取所有规则里最小的
    # 进规则前的确定性过滤：{"data.级别": ["P0","P1"]}。不匹配连 agent 都不起，
    # 省的不只是钱——「只处理 P0」这种话从「模型每次读懂」变成「代码保证」。
    match: dict = field(default_factory=dict)

    def matches(self, source: str, etype: str) -> bool:
        # 注意：manual 只表示「允许 try 手动触发」，与事件匹配无关。
        # 早期这里写了 if self.manual: return False，导致勾了「允许手动」
        # 的定时规则连自己的 cron 事件都收不到（只跑一次就没了）。
        if self.sources and source not in self.sources:
            return False
        if self.types:
            return any(_glob_match(etype, t) for t in self.types)
        return bool(self.sources)  # 只写了来源就当全部类型


# 华为 iCode 的 -a 只认这四种角色：
#   Code    写代码/改文件（默认）
#   Explore 只读探查、搜代码，不动文件
#   General 通用问答/整理，不碰代码
#   QA      跑测试、查质量
ICODE_AGENTS = ("Code", "Explore", "General", "QA")
_ICODE_ALIAS = {a.lower(): a for a in ICODE_AGENTS}
_ICODE_ALIAS.update({"codex": "Code", "explorer": "Explore",
                     "test": "QA", "review": "QA"})


def normalize_icode_agent(value: str) -> str:
    """把用户写的角色名规范成 iCode 的四种之一；认不出来返回空串（交给上层报错）。"""
    v = str(value or "").strip()
    if not v:
        return ""
    return _ICODE_ALIAS.get(v.lower(), "")


@dataclass
class Rule:
    name: str
    when: When
    to: str                 # 要发给谁的描述（仅展示/通知）
    agent: str = ""         # agents 配置里的名字，空 = 默认 agent
    cwd: str = ""           # Agent 工作目录（规则作者写，可信）；iCode 会同时用它做 -C
    agent_type: str = ""    # iCode 角色（Code/Explore/General/QA），空 = 用 agent 配置的默认
    prompt: str = ""        # 提示词模板；{prompt} 之外支持 {type} {object} {changed} {data.字段}
    skill: str = ""         # 技能/说明文件路径，内容拼进提示词
    parallel: int = 1       # 同一对象的并发上限
    ask_first: bool = False  # 先问再做（后续保留）
    enabled: bool = True    # 停用的规则不排期、不收事件、也不能试跑（配置还在）
    retry: int = 0           # 失败后自动重试几次（0 = 不重试）
    retry_delay: int = 60    # 两次重试之间隔多久（秒）
    fail_limit: int = 0      # 连续失败几次自动置为无效并通知（0 = 不自动停用）
    require_evidence: bool = False  # 完成结果必须带可核对证据，否则判失败重试
    attach_dir: str = ""     # 附件目录（页面上传时定下，随规则存；空 = 按 cwd 推导）
    # 跑完把话带进哪条会话（团队共用会话时，别人也能看到「有事要拍板 / 已经有结果」）
    notify_chat: str = ""
    # 哪几种节点往会话里写：ask 待拍板 / done 跑完 / fail 失败 / skip 没处理；
    # 空串 = 全都不写
    notify_on: str = "ask,done,fail,skip"

    def prompt_text(self, etype: str, obj: str, data=None) -> str:
        """事件占位符：{type} 事件类型、{object} 对象、{changed} 变更种类、{data.字段} 事件里的字段。

        这些值都来自外部事件，替换前统一净化（折成单行、去控制符、拆协议围栏、限长）：
        即使规则没配类型/对象范围，这些值也只能当资料，不能伪造出一条新指令。
        changed 来自事件 data（文件源给 created/modified/deleted），其它源留空。
        {data.字段} 只取提示词里写明的那个字段，取不到就替换成空，不会留一个占位符让模型自己猜。
        """
        changed = ""
        text = self.prompt
        if isinstance(data, dict):
            changed = data.get("changed") or data.get("action") or ""

            def _one(m):
                val = data.get(m.group(1))
                if val is None:
                    return ""
                if isinstance(val, (dict, list)):
                    val = json.dumps(val, ensure_ascii=False)
                return _clean_placeholder(str(val), _PLACE_LIMIT["field"])

            text = _DATA_FIELD.sub(_one, text)
        text = text.replace("{type}", _clean_placeholder(etype, _PLACE_LIMIT["type"]))
        text = text.replace("{object}", _clean_placeholder(obj, _PLACE_LIMIT["object"]))
        return text.replace("{changed}", _clean_placeholder(changed, _PLACE_LIMIT["changed"]))

    def verdict(self, event) -> tuple[bool, str]:
        """这条规则要不要处理该事件；不要的话给出能直接写进会话的原因。

        返回 (要不要处理, 原因)。原因只在「确实做了判断」时给——比如 match 不命中
        说清要求什么、这次是什么。原因要能让人一眼判断「它是不是判错了」，
        否则过滤就成了黑箱（人连「这东西来过」都不知道）。
        """
        w = self.when
        if w.match:
            for key, wants in w.match.items():
                got = _event_value(event, key)
                if got is None:
                    return False, f"事件里没有「{key}」这一项，规则要求它是 {'/'.join(wants)}"
                text = (json.dumps(got, ensure_ascii=False)
                        if isinstance(got, (dict, list)) else str(got))
                if not text.strip():
                    return False, f"事件里「{key}」是空的，规则要求它是 {'/'.join(wants)}"
                if not any(_glob_match(text, p) for p in wants):
                    return False, f"「{key}」是「{text}」，规则只要 {'/'.join(wants)}"
        if w.cron and event.source == "cron":
            return event.object == self.name, ""
        if w.sources and event.source not in w.sources:
            return False, ""      # 来源不对属于「这条规则本来就不管」，不逐条打扰人
        # 文件变化必须由规则自己声明目录；没填的一条文件事件都不接，不再退回「全局目录」
        if event.source == "filewatch":
            if not w.dirs:
                return False, ""
            if not any(path_under(event.object, d) for d in w.dirs):
                return False, ""
        if w.objects and not any(_glob_match(event.object, p) for p in w.objects):
            # 规则声明了对象范围：范围外的事件一律不处理（外部不能借 object 塞任意内容）
            return False, ""
        if w.types:
            # 类型不匹配只说明「这条规则不管这一类事」——是分工，不是筛选条件，
            # 不逐条记「我没处理」，否则一条事件会把所有规则都刷一遍记录。
            return any(_glob_match(event.type, t) for t in w.types), ""
        return bool(w.sources), ""

    def matches_event(self, event) -> bool:
        return self.verdict(event)[0]


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        raise ValueError(f"配置文件解析失败 {path}: {e}")
    if not isinstance(data, dict):
        raise ValueError(f"配置文件应为 JSON 对象: {path}")
    return data


def _rule_interval(raw) -> int:
    """规则自带的扫描间隔：0 = 跟全局走。写错不挡住启动，按 0 处理。"""
    try:
        return max(0, min(3600, int(raw or 0)))
    except (TypeError, ValueError):
        return 0


NOTIFY_ON_KINDS = ("ask", "done", "fail", "skip")


def _rule_notify_on(raw) -> str:
    """哪几种节点往会话里写：ask 待拍板 / done 跑完 / fail 失败 / skip 没处理。

    skip 也要默认写：条件挡掉、agent 判断不用动手，这些「什么都没发生」恰恰
    是人最查不出来的——事该写没写，只有会话里留一行他才看得见。
    没配就是四种都写（默认「有事就进会话」）；明确写 none/off/0 表示一条都不写。
    认不出来的词直接丢掉，不因为写错一个词就静默变成全不写。
    """
    text = str(raw or "").strip().lower()
    if not text:
        return ",".join(NOTIFY_ON_KINDS)
    if text in ("none", "off", "0", "false", "no"):
        return ""
    picked = [k for k in NOTIFY_ON_KINDS if k in text]
    return ",".join(picked)


def _rule_agent_type(name: str, raw) -> str:
    """规则里的 iCode 角色：允许空；写了就必须是四种之一，写错直接报错别偷偷降级。"""
    v = str(raw or "").strip()
    if not v:
        return ""
    at = normalize_icode_agent(v)
    if not at:
        raise ValueError(
            f"规则 {name}: agentType 只能是 {' / '.join(ICODE_AGENTS)} 之一，当前是 {v!r}")
    return at


def load_rules(path: Path) -> list[Rule]:
    data = load_json(path)
    raw_rules = data.get("rules", [])
    if isinstance(raw_rules, dict):      # 兼容 {name: rule} 写法
        raw_rules = [{"name": n, **v} for n, v in raw_rules.items()]
    rules: list[Rule] = []
    for i, rr in enumerate(raw_rules or []):
        if not isinstance(rr, dict):
            raise ValueError(f"第 {i + 1} 条规则不是对象")
        name = str(rr.get("name") or f"rule_{i + 1}")
        when = rr.get("when", {}) or {}
        if not isinstance(when, dict):
            raise ValueError(f"规则 {name}: when 应为对象")
        w = When(
            cron=when.get("cron"),
            sources=[str(s) for s in (when.get("sources") or [])],
            types=[str(t) for t in (when.get("types") or [])],
            objects=[str(o) for o in (when.get("objects") or [])],
            manual=bool(when.get("manual", False)),
            dirs=normalize_rule_dirs(when.get("dirs")),
            interval=_rule_interval(when.get("interval")),
            match=_rule_match(name, when.get("match")),
        )
        if not (w.cron or w.sources or w.manual):
            raise ValueError(f"规则 {name}: when 里至少要给 cron / sources / manual 之一")
        if w.cron:
            cron_matches(w.cron, clock.now())  # 预校验语法
        rules.append(Rule(
            name=name, when=w,
            to=str(rr.get("to") or "agent"),
            agent=str(rr.get("agent") or ""),
            cwd=str(rr.get("cwd") or ""),
            agent_type=_rule_agent_type(name, rr.get("agentType") or rr.get("agent_type") or ""),
            prompt=str(rr.get("prompt") or ""),
            skill=str(rr.get("skill") or ""),
            attach_dir=str(rr.get("attachDir") or ""),
            parallel=int(rr.get("parallel") or 1),
            ask_first=bool(rr.get("askFirst", False)),
            enabled=bool(rr.get("enabled", True)) if "enabled" in rr
            else not bool(rr.get("disabled", False)),
            retry=max(0, min(RETRY_LIMIT, int(rr.get("retry") or 0))),
            retry_delay=max(0, min(RETRY_DELAY_LIMIT,
                                int(rr.get("retryDelay") or DEFAULT_RETRY_DELAY))),
            fail_limit=max(0, min(FAIL_LIMIT_MAX, int(rr.get("failLimit") or 0))),
            require_evidence=bool(rr.get("requireEvidence")
                                  or rr.get("require_evidence") or False),
            notify_chat=str(rr.get("notifyChat") or rr.get("notify_chat") or "").strip(),
            notify_on=_rule_notify_on(rr.get("notifyOn") or rr.get("notify_on")),
        ))
    return rules


RETRY_LIMIT = 5             # 一条规则失败后最多重试几次（页面能选到 5）
DEFAULT_RETRY_DELAY = 60    # 默认重试间隔（秒）
RETRY_DELAY_LIMIT = 3600    # 重试间隔上限（秒）
FAIL_LIMIT_MAX = 50         # 连续失败自动停用的次数上限

BACKUP_KEEP = 30            # 自动备份保留多少份（按时间倒序，多的删掉）
BACKUP_KEEP_LIMIT = 365     # 页面上能调到的上限
DEFAULT_MAX_CONCURRENT = 2  # 全局同时跑几个 agent 子进程（页面可改，1..8）
MAX_CONCURRENT_LIMIT = 8
DEFAULT_RETENTION_DAYS = 30 # 执行记录保留天数，超过的启动时清掉（0 = 不清理）
DEFAULT_AGENT_TIMEOUT = 3600  # 单个任务的 agent 执行上限（秒），默认 1 小时
AGENT_TIMEOUT_MAX = 86400   # 页面上允许调到 1 天
LOG_LEVELS = ("debug", "info", "warn", "error", "off")


def backups_dir(home: Path | None = None) -> Path:
    return (home or home_dir()) / "state" / "backups"


def backup_rules(home: Path | None = None, keep: int = BACKUP_KEEP,
                 reason: str = "auto") -> Path | None:
    """把规则整份复制到 state/backups/，重启就备份一次，方便回滚。

    只备份 rules.json（定时任务）；没有这个文件（还没建过规则）就跳过，
    不在备份目录里堆空文件。分不清哪份新哪份旧时，文件名里的时间就是依据。
    """
    home = home or home_dir()
    src = home / "rules.json"
    if not src.exists():
        return None
    bdir = backups_dir(home)
    try:
        bdir.mkdir(parents=True, exist_ok=True)
        ts = clock.now().strftime("%Y%m%d-%H%M%S")
        dst = bdir / f"rules-{ts}-{reason}.json"
        if dst.exists():                       # 同一秒内重复备份（重启很快再重启）
            dst = bdir / f"rules-{ts}-{reason}-1.json"
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    except OSError as e:
        warn("config", "备份定时任务失败（不影响启动）", error=str(e))
        return None
    # 只留最近 keep 份：备份是兜底用的，不是日志，堆太多会占满磁盘
    try:
        olds = sorted(bdir.glob("rules-*.json"))
        for f in olds[:-keep] if keep > 0 else []:
            f.unlink()
    except OSError:
        pass
    return dst


def backup_state(home: Path | None = None, store=None, keep: int = BACKUP_KEEP,
                 reason: str = "auto") -> Path | None:
    """把 SQLite 里的完整状态备份一份，目标、任务、Job、卡片都在内。

    只有存在目标事实时才备份，避免没有目标也堆空库。保留份数和规则备份一致。
    """
    home = home or home_dir()
    if store is None or store.count_facts("goal") == 0:
        return None
    bdir = backups_dir(home)
    try:
        bdir.mkdir(parents=True, exist_ok=True)
        ts = clock.now().strftime("%Y%m%d-%H%M%S")
        dst = bdir / f"state-{ts}-{reason}.db"
        if dst.exists():
            dst = bdir / f"state-{ts}-{reason}-1.db"
        store.backup_to(dst)
    except (OSError, sqlite3.Error) as e:
        warn("config", "备份目标与执行状态失败（不影响启动）", error=str(e))
        return None
    try:
        olds = sorted(bdir.glob("state-*.db"))
        for f in olds[:-keep] if keep > 0 else []:
            f.unlink()
    except OSError:
        pass
    return dst


def _purge_by_created(store, cutoff_iso: str) -> int:
    """按「任务创建时间」清，而不是按事实记录时间。

    一个任务的 fact 会随每次状态变化追加好几条；如果只看记录时间，
    30 天前创建、后来又被改过状态的任务会永远留着（看着像没清理）。
    所以先算出每条链最新一次创建时间，**整条链一起删**，链上卡片/回答一并删。
    """
    facts = store.all_facts()
    job_created: dict[str, str] = {}
    job_root: dict[str, str] = {}
    for f in facts:
        p = f["payload"] or {}
        if f["kind"] != "job":
            continue
        jid = str(p.get("id") or "")
        if not jid:
            continue
        ts = str(p.get("created") or f["ts"] or "")
        if jid not in job_created or ts < job_created[jid]:
            job_created[jid] = ts
        job_root[jid] = str(p.get("root_id") or jid)
    chain_time: dict[str, str] = {}
    for jid, ts in job_created.items():
        r = job_root[jid]
        chain_time[r] = max(chain_time.get(r, ""), ts)

    dead = {jid for jid, _ in job_created.items()
            if chain_time[job_root[jid]] < cutoff_iso}
    if not dead:
        dead_ids: list[int] = []
    else:
        dead_ids = []
        for f in facts:
            p = f["payload"] or {}
            jid = str(p.get("id") or "")
            ref = str(p.get("job_id") or "")
            if f["kind"] == "job" and jid in dead:
                dead_ids.append(f["id"])
            elif ref and ref in dead:          # 卡片/回答/later 等挂在任务上的
                dead_ids.append(f["id"])
            elif jid and jid in dead and f["kind"] != "event":
                dead_ids.append(f["id"])
    # 触发事件单独按时间清（不带任务归属，留太久纯属占地方）
    for f in facts:
        if f["kind"] == "event" and str(f["ts"] or "") < cutoff_iso:
            dead_ids.append(f["id"])
    return store.purge_ids(dead_ids)


def cleanup_old(home: Path | None = None, days: int = DEFAULT_RETENTION_DAYS,
                store=None) -> dict:
    """清理超过 days 天的执行记录：事实日志里的任务/卡片/事件 + 响应/回执文件。

    为什么要清：facts 表是只追加的，iCode 每个任务都往里写，一天几十条，
    跑半年就有几万条，页面加载和重放都会变慢。保留 30 天够回溯了。
    days <= 0 表示不清理（用户想全留就配 0）。
    """
    home = home or home_dir()
    out = {"days": days, "facts": 0, "files": 0, "cutoff": ""}
    if days <= 0:
        return out
    try:
        cutoff = clock.now() - timedelta(days=int(days))
        out["cutoff"] = cutoff.isoformat(timespec="milliseconds")
        own = store is None
        if own:
            db = home / "autoloop.db"
            if not db.exists():
                return out
            from .store import Store     # 延迟导入：store 也导入 log，别在模块层成环
            store = Store(db)
        try:
            out["facts"] = _purge_by_created(store, out["cutoff"])
        finally:
            if own:
                store.close()
        cutoff_ts = cutoff.timestamp()
        for sub, pattern in (("state/responses", "*.txt"),
                             ("state/console", "*.log"),
                             ("state/receipts", "*.json")):
            folder = home / sub
            if not folder.exists():
                continue
            for f in folder.glob(pattern):
                try:
                    if f.stat().st_mtime < cutoff_ts:
                        f.unlink()
                        out["files"] += 1
                except OSError as e:
                    warn("config", "清理旧文件失败（跳过这个文件）",
                         path=str(f), error=str(e))
    except Exception as e:
        # 清理是维护动作，任何时候都不能把启动挡住
        warn("config", "清理过期执行记录失败（不影响启动）", error=str(e))
    return out


# ---------------- 全局配置 ----------------

def _max_concurrent(value) -> int:
    """并发数校验：不写用默认；写了必须是 1..8 的整数，写错直接报错别静默降级。"""
    if value is None or value == "":
        return DEFAULT_MAX_CONCURRENT
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"config.json: maxConcurrent 应为整数，当前是 {value!r}")
    if n < 1 or n > MAX_CONCURRENT_LIMIT:
        raise ValueError(
            f"config.json: maxConcurrent 只能是 1..{MAX_CONCURRENT_LIMIT}，当前是 {n}")
    return n


def _backup_keep(value) -> int:
    """备份份数校验：不写用默认；写错就退回默认，不让一个数字挡住服务启动。"""
    if value is None or value == "":
        return BACKUP_KEEP
    try:
        n = int(value)
    except (TypeError, ValueError):
        return BACKUP_KEEP
    return max(1, min(n, BACKUP_KEEP_LIMIT))


def _log_level(value) -> str:
    """日志级别：不写 = 空的（沿用环境变量），写了必须是已知级别。"""
    s = str(value or "").strip().lower()
    return s if s in LOG_LEVELS else ""


def _require_auth(value, has_token: bool) -> bool:
    """hub.requireAuth：不写就跟着「有没有配主口令」走，老配置行为不变。

    写错不挡住启动：认不出的值退回默认，别让一个配置字面把服务锁死在门外。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
    return has_token


def set_rule_enabled(home: Path, name: str, enabled: bool) -> bool:
    """把 rules.json 里某条规则的开关写盘（内核连败自动停用也走这里）。

    只改 `enabled`，其它字段和文件顺序原样保留；找不到规则返回 False。
    写临时文件再替换，避免和页面同时写时留下半截 JSON。
    """
    path = home / "rules.json"
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False
    rules = data.get("rules")
    if isinstance(rules, dict):
        rules = [{"name": n, **v} for n, v in rules.items()]
        data["rules"] = rules
    hit = False
    for rr in rules or []:
        if isinstance(rr, dict) and str(rr.get("name")) == name:
            rr["enabled"] = bool(enabled)
            rr.pop("disabled", None)
            hit = True
    if not hit:
        return False
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(path)
    return True


def save_config_value(home: Path, key: str, value) -> dict:
    """只改顶层一个键，其它内容原样保留；写临时文件再替换，避免写坏配置。"""
    return save_config_values(home, {key: value})


def save_config_values(home: Path, values: dict) -> dict:
    """一次原子写入多个顶层键，避免「保存一半」把配置写成两套状态。"""
    path = home / "config.json"
    data = load_json(path) if path.exists() else {}
    for key, value in (values or {}).items():
        data[key] = value
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return data


def save_filewatch(home: Path, spec) -> dict:
    """写 config.json 里的 sources.filewatch（页面「文件监控」用）。

    spec 为 None / 空字典时把这个块删掉；其它 sources（http / plugin）原样保留。
    """
    path = home / "config.json"
    data = load_json(path) if path.exists() else {}
    sources = data.get("sources")
    if not isinstance(sources, dict):
        sources = {}
        data["sources"] = sources
    if spec:
        sources["filewatch"] = {"use": "filewatch", **spec}
    else:
        sources.pop("filewatch", None)
        if not sources:
            data.pop("sources", None)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return data


def save_agents_timeout(home: Path, seconds: int) -> dict:
    """给所有已配置 agent 写同一个 timeout。

    timeout 在 agents.<name> 里，是嵌套键，save_config_value 只管顶层，所以单独写一个。
    只动 timeout 这一项，command / agent 等其它字段原样保留。
    """
    path = home / "config.json"
    data = load_json(path) if path.exists() else {}
    agents = data.get("agents")
    if isinstance(agents, dict):
        for name, a in list(agents.items()):
            if isinstance(a, dict):
                a["timeout"] = int(seconds)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return data


def _ever_tokens(home) -> bool:
    """发过临时令牌没有（失效/过期也算）。

    `requireAuth` 没在 config 里写死时，默认值要认这条：只要发过令牌，
    这个主人就是「配过口令」的人，不能因为令牌全失效就退回本机免登录。
    """
    try:
        from . import tokens as token_store
        return token_store.ever(home)
    except Exception:
        return False


CHECK_TIMEOUT_DEFAULT = 300
CHECK_TIMEOUT_MIN = 5
CHECK_TIMEOUT_MAX = 86400


def _check_timeout(value) -> int:
    """单条检查点的超时秒数：跑一次脚本可能不止 30 秒，所以可配。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return CHECK_TIMEOUT_DEFAULT
    if n <= 0:
        return CHECK_TIMEOUT_DEFAULT
    return max(CHECK_TIMEOUT_MIN, min(CHECK_TIMEOUT_MAX, n))


FACTORY_MAX_RUNS_DEFAULT = 5
FACTORY_MAX_RUNS_MIN = 1
FACTORY_MAX_RUNS_MAX = 16

AGENT_CONTEXT_WINDOW_DEFAULT = 128000   # Agent 上下文大小（token）
AGENT_CONTEXT_WINDOW_MIN = 2000
AGENT_CONTEXT_WINDOW_MAX = 2_000_000
AGENT_COMPRESS_AT_DEFAULT = 75          # 压缩阈值（百分比）：用到窗口的这个比例就开始压
AGENT_COMPRESS_AT_MIN = 10
AGENT_COMPRESS_AT_MAX = 95


def _agent_context_window(value) -> int:
    """上下文大小：填 0 或乱写就回默认值，别让一个数字把 Agent 卡死。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return AGENT_CONTEXT_WINDOW_DEFAULT
    if n <= 0:
        return AGENT_CONTEXT_WINDOW_DEFAULT
    return max(AGENT_CONTEXT_WINDOW_MIN, min(AGENT_CONTEXT_WINDOW_MAX, n))


def _agent_compress_at(value) -> int:
    """压缩阈值百分比：10～95 之间，超范围夹住。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return AGENT_COMPRESS_AT_DEFAULT
    if n <= 0:
        return AGENT_COMPRESS_AT_DEFAULT
    return max(AGENT_COMPRESS_AT_MIN, min(AGENT_COMPRESS_AT_MAX, n))


def _factory_max_runs(value) -> int:
    """软件工厂同时在跑的轮次上限：默认 5，超出范围就夹住，别让一个手抖的数字把工厂锁死。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return FACTORY_MAX_RUNS_DEFAULT
    if n <= 0:
        return FACTORY_MAX_RUNS_DEFAULT
    return max(FACTORY_MAX_RUNS_MIN, min(FACTORY_MAX_RUNS_MAX, n))


def _python_venv(value) -> str:
    """检查点虚拟环境目录：只做形状校验，存在性在保存时和启动时验。"""
    text = str(value or "").strip()
    if not text:
        return ""
    return str(Path(text).expanduser())


def _skill_dir(value) -> str:
    """Skill 目录：同样只做形状校验，存不存在由页面提示、由读取那步兜底。"""
    text = str(value or "").strip()
    if not text:
        return ""
    return str(Path(text).expanduser())


@dataclass
class Config:
    agents: dict = field(default_factory=dict)       # name -> {use, command, timeout}
    default_agent_name: str = ""                     # 默认 Agent；空 = 取第一个
    channels: dict = field(default_factory=dict)     # name -> {use, ...}
    sources: dict = field(default_factory=dict)      # name -> {use, ...}
    hub: dict = field(default_factory=dict)          # {listen, publicUrl, keys}
    notify: list = field(default_factory=list)       # 要通知的通道名
    env: dict = field(default_factory=dict)          # 额外环境变量
    protocol: dict = field(default_factory=dict)     # 回执策略 {mode: auto|strict|off}
    notify_result: bool = True    # 成功后把正文结论当通知发出
    notify_answer: bool = True    # 用户答完卡片后发一条「已收到」通知（确认回复生效）
    notify_link: bool = True      # 通知里带可以点开的链接（D-Bus 按钮 / 正文 URLs）
    retention_days: int = DEFAULT_RETENTION_DAYS   # 执行记录保留天数，0 = 永不清理
    max_concurrent: int = DEFAULT_MAX_CONCURRENT   # 全局并发：同时跑几个 agent 子进程
    backup_keep: int = BACKUP_KEEP                 # 自动备份保留几份
    log_level: str = ""                            # 日志级别，空 = 沿用环境变量/info
    negative_options: list = field(default_factory=list)  # 自定义「否定」选项词（叠加内置词表）
    require_auth: bool = True                      # hub.requireAuth：是否要求访问口令
    review_agent: str = ""      # 目标复核专用 Agent；空 = 用 default_agent
    review_readonly: bool = True  # 复核 Job 是否在临时只读副本里跑
    auto_archive: bool = False  # 是否允许「脚本 met 即归档」；默认关闭
    auto_archive_dirs: list = field(default_factory=list)  # 允许自动归档的工作目录白名单
    python_venv: str = ""  # 检查点（verify.py 里的命令）默认使用的虚拟环境目录
    skill_dir: str = ""    # Skill 目录：会话里打 / 能列出它下面的子目录
    check_timeout: int = CHECK_TIMEOUT_DEFAULT  # 单条检查命令的超时秒数（试跑与正式验收共用）
    factory_max_runs: int = FACTORY_MAX_RUNS_DEFAULT  # 软件工厂同时在跑的轮次上限
    system_prompt: str = DEFAULT_SYSTEM_PROMPT  # 全局系统提示词，放在所有任务最前面
    prompt_templates: dict = field(default_factory=default_prompt_templates)  # 四段可维护任务模板
    agent_context_window: int = AGENT_CONTEXT_WINDOW_DEFAULT  # Agent 上下文大小（token）
    agent_compress_at: int = AGENT_COMPRESS_AT_DEFAULT  # 压缩阈值：用到窗口的这个百分比就压
    language: str = "zh"  # 管理端与运行日志默认语言：zh / en（启动时读取）

    def default_agent(self) -> str:
        name = str(self.default_agent_name or "").strip()
        if name and name in self.agents:
            return name
        return next(iter(self.agents.keys()), "")

    def reviewer_agent(self) -> str:
        name = str(self.review_agent or "").strip()
        return name if name in self.agents else self.default_agent()

    @classmethod
    def load(cls, path: Path) -> "Config":
        data = load_json(path)
        agents = data.get("agents", {}) or {}
        if not isinstance(agents, dict):
            raise ValueError("config.json: agents 应为对象")
        for name, a in agents.items():
            if not isinstance(a, dict):
                raise ValueError(f"config.json: agents.{name} 应为对象")
            use = str(a.get("use") or "command").lower()
            adapter = str(a.get("adapter") or "").strip()
            if adapter:
                from . import adapters as adapter_registry
                if not adapter_registry.get(adapter):
                    raise ValueError(
                        f"config.json: agents.{name}.adapter 不认识 {adapter!r}，"
                        "可选 claude-code / codex / icode / opencode")
            if use not in ("command", "icode"):
                raise ValueError(
                    f"config.json: agents.{name} 的 use 只能是 command 或 icode，当前是 {use!r}")
            if use == "command" and not adapter and not a.get("command"):
                raise ValueError(f"config.json: agents.{name} 缺少 command 数组"
                                 "（用 iCode 可以改写成 \"use\": \"icode\"，"
                                 "或用标准适配器写 \"adapter\": \"claude-code\"）")
            if a.get("agent") and not normalize_icode_agent(a.get("agent")):
                raise ValueError(
                    f"config.json: agents.{name}.agent 只能是 {' / '.join(ICODE_AGENTS)} 之一，"
                    f"当前是 {a.get('agent')!r}")
        hub = dict(data.get("hub", {}) or {})
        ui = data.get("ui", {}) if isinstance(data.get("ui"), dict) else {}
        language = str(ui.get("language") or data.get("language") or "zh").strip().lower()
        if language not in ("zh", "en"):
            raise ValueError("config.json: language 只能是 zh 或 en")
        prompt_templates = normalize_prompt_templates(data.get("promptTemplates", None))
        raw_system = data.get("systemPrompt", None)
        if raw_system is None:
            system_prompt = DEFAULT_SYSTEM_PROMPT
        else:
            system_prompt = str(raw_system or "").strip()[:MAX_SYSTEM_PROMPT]
        cfg = cls(
            agents=agents,
            default_agent_name=str(data.get("defaultAgent") or "").strip(),
            channels=dict(data.get("channels", {}) or {}),
            sources=dict(data.get("sources", {}) or {}),
            hub=hub,
            notify=[str(n) for n in data.get("notify", []) or []],
            env=dict(data.get("env", {}) or {}),
            protocol=dict(data.get("protocol", {}) or {}),
            notify_result=bool(data.get("notifyResult", True)),
            notify_answer=bool(data.get("notifyAnswer", True)),
            notify_link=bool(data.get("notifyLink", True)),
            retention_days=int(data.get("retentionDays", DEFAULT_RETENTION_DAYS)),
            max_concurrent=_max_concurrent(data.get("maxConcurrent")),
            backup_keep=_backup_keep(data.get("backupKeep")),
            log_level=_log_level(data.get("logLevel")),
            negative_options=[str(x) for x in (data.get("negativeOptions") or [])
                              if str(x).strip()],
            require_auth=_require_auth(hub.get("requireAuth"),
                                       bool(hub.get("accessTokenHash")
                                            or hub.get("accessToken"))
                                       or _ever_tokens(path.parent)),
            review_agent=str(data.get("reviewAgent") or "").strip(),
            review_readonly=bool(data.get("reviewReadonly", True)),
            auto_archive=bool(data.get("autoArchive", False)),
            auto_archive_dirs=normalize_archive_dirs(data.get("autoArchiveDirs")),
            python_venv=_python_venv(data.get("pythonVenv")),
            skill_dir=_skill_dir(data.get("skillDir")),
            check_timeout=_check_timeout(data.get("checkTimeout")),
            factory_max_runs=_factory_max_runs(data.get("factoryMaxRuns")),
            system_prompt=system_prompt,
            prompt_templates=prompt_templates,
            agent_context_window=_agent_context_window(data.get("agentContextWindow")),
            agent_compress_at=_agent_compress_at(data.get("agentCompressAt")),
            language=language,
        )
        from . import venv as _venv
        _venv.configure(cfg.python_venv)
        return cfg
