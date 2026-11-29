"""钉钉 Stream 通道：互动卡片 + 机器人消息。

配置示例：
  "channels": {
    "dingtalk_stream": {
      "use": "dingtalk_stream",
      "appKey": "ding...",
      "appSecret": "...",
      "agentId": "514...",
      "useridList": ["035..."],
      "conversationId": "cid...==",
      "cardTemplateId": "xxxx.schema",
      "cardFields": {
        "title": "title", "markdown": "markdown", "tips": "tips",
        "btn1Text": "btn1Text", ..., "btn1Visible": "btn1Visible", ...
      }
    }
  }

说明：
- 卡片通过 OpenAPI 创建 + 投放；回调走 Stream 长连接（callbackType=STREAM）。
- 机器人消息走 Stream 长连接，支持单聊和群里 @机器人。
- 没有安装 dingtalk-stream 时，通道会记警告并跳过，不影响其他通道启动。
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from .. import clock
from ..config import backup_rules, cron_matches, home_dir, load_json
from ..log import debug, exc, info, warn
from ..protocol import new_id, now_iso

try:  # 允许没装 SDK 的开发/测试环境正常导入
    import dingtalk_stream
    from dingtalk_stream import ChatbotHandler, ChatbotMessage, CallbackHandler
    from dingtalk_stream import CardCallbackMessage, DingTalkStreamClient
    from dingtalk_stream.credential import Credential
    from dingtalk_stream.frames import AckMessage
    _SDK_IMPORT_ERROR = ""
except Exception as e:  # pragma: no cover - 由运行环境决定
    dingtalk_stream = None
    ChatbotHandler = CallbackHandler = ChatbotMessage = None
    CardCallbackMessage = DingTalkStreamClient = Credential = None
    AckMessage = None
    _SDK_IMPORT_ERROR = str(e)

try:
    import requests
except Exception:  # pragma: no cover
    requests = None


HELP = """可用命令：
/status           查看任务统计
/rules            当前规则列表
/pending          查看待拍板
/jobs             最近任务
/job 任务ID        查看一条任务
/run 规则名        手动触发规则（规则要允许手动触发）
/stop 任务ID       停止任务
/retry 任务ID      重跑任务
/new 名称 | cron或manual | 提示词   新建规则
/new                                    私聊：开始一段新会话
/once 名称 | 提示词                  新建临时任务并立即跑
/answer 卡片ID 选项                 用文字拍板
/help             显示本帮助

直接发一句普通话，会交给 Agent 处理；私聊会延续同一会话，群聊按消息单独处理
也可以直接发：有哪些命令 / 帮助 / 菜单"""


def _text(value: Any, limit: int = 1600) -> str:
    s = str(value or "")
    return s if len(s) <= limit else s[:limit] + "…"


def _targets(spec: dict) -> tuple[str, list[str]]:
    """返回 (模式, 目标列表)：group 或 user。"""
    conv = str(spec.get("conversationId") or spec.get("conversation_id") or "").strip()
    if conv:
        return "group", [conv]
    raw = spec.get("useridList") or spec.get("userIds") or spec.get("userid") or []
    if isinstance(raw, str):
        raw = [x.strip() for x in re.split(r"[,，;；\s]+", raw) if x.strip()]
    return "user", [str(x).strip() for x in raw if str(x).strip()]


def _msg_route(msg) -> dict | None:
    """按收到的消息判断这次该回私聊还是回群。

    钉钉 conversationType：1=单聊，2=群聊。单聊的目标是发消息人的
    staffId（卡片投放 IM_ROBOT），群聊的目标是本次消息的 conversationId
    （卡片投放 IM_GROUP），不能用 config 里写死的群代替。
    """
    ctype = str(getattr(msg, "conversation_type", "") or "").strip().lower()
    conv = str(getattr(msg, "conversation_id", "") or "").strip()
    sender = str(getattr(msg, "sender_staff_id", "") or
                 getattr(msg, "sender_id", "") or "").strip()
    if ctype in ("2", "group", "groupchat", "chat", "group_chat"):
        return {"mode": "group", "id": conv, "conversationType": ctype} if conv else None
    if ctype in ("1", "single", "p2p", "private", "single_chat"):
        return {"mode": "user", "id": sender, "conversationType": ctype} if sender else None
    # 兼容个别客户端不带 conversationType：有群 conversationId 时按群，
    # 否则按发消息人私聊；两种都拿不到就不路由，回落到 config 目标。
    if conv and not sender:
        return {"mode": "group", "id": conv, "conversationType": ctype}
    if sender:
        return {"mode": "user", "id": sender, "conversationType": ctype}
    if conv:
        return {"mode": "group", "id": conv, "conversationType": ctype}
    return None


def _field_map(spec: dict) -> dict:
    default = {
        "title": "title", "markdown": "markdown", "tips": "tips",
    }
    for i in range(1, 6):
        default[f"btn{i}Text"] = f"btn{i}Text"
        default[f"btn{i}Visible"] = f"btn{i}Visible"
    m = dict(default)
    custom = spec.get("cardFields") or {}
    if isinstance(custom, dict):
        for k, v in custom.items():
            if str(v or "").strip():
                m[str(k)] = str(v)
    return m


def _card_data(card: dict, spec: dict, answered: bool = False) -> dict:
    """把内核卡片转成卡片模板的 cardParamMap。"""
    fields = _field_map(spec)
    title = _text(card.get("title") or "待拍板", 80)
    text = _text(card.get("text") or "", 2000)
    options = [str(o) for o in (card.get("options") or [])]
    data = {
        fields["title"]: title,
        fields["markdown"]: text,
        fields["tips"]: "已拍板，按钮已关闭" if answered else "请选择一项；点击后不可更改",
    }
    for i in range(1, 6):
        opt = options[i - 1] if i <= len(options) else ""
        data[fields[f"btn{i}Text"]] = opt or " "
        data[fields[f"btn{i}Visible"]] = "false" if answered or not opt else "true"
    return data


def _notice_card_data(text: str, spec: dict, title: str = "autoloop") -> dict:
    fields = _field_map(spec)
    return {
        fields["title"]: title,
        fields["markdown"]: _text(text, 2000),
        fields["tips"]: "",
        **{fields[f"btn{i}Text"]: " " for i in range(1, 6)},
        **{fields[f"btn{i}Visible"]: "false" for i in range(1, 6)},
    }


class Channel:
    def __init__(self, spec: dict, config=None, kernel=None):
        self.spec = spec or {}
        self.config = config
        self.kernel = kernel
        self.app_key = str(self.spec.get("appKey") or self.spec.get("app_key") or "").strip()
        self.app_secret = str(self.spec.get("appSecret") or self.spec.get("app_secret") or "").strip()
        self.agent_id = str(self.spec.get("agentId") or self.spec.get("agent_id") or "").strip()
        self.template_id = str(self.spec.get("cardTemplateId") or self.spec.get("card_template_id") or "").strip()
        self.card_fields = bool(self.spec.get("cardFields"))
        self.target_mode, self.targets = _targets(self.spec)
        self._job_routes: dict[str, dict] = {}
        self.client = None
        self._started = False
        self._lock = threading.Lock()
        self._thread = None

    # ---------- 生命周期 ----------
    def start(self):
        if self._started:
            return
        self._started = True
        if dingtalk_stream is None:
            warn("dingtalk_stream", "未安装 dingtalk-stream，Stream 通道不会连接",
                 error=_SDK_IMPORT_ERROR)
            return
        if not (self.app_key and self.app_secret):
            warn("dingtalk_stream", "缺少 appKey/appSecret，Stream 通道不会连接")
            return
        cred = Credential(self.app_key, self.app_secret)
        self.client = DingTalkStreamClient(cred)
        self.client.register_callback_handler(ChatbotMessage.TOPIC, _BotHandler(self))
        self.client.register_callback_handler(CallbackHandler.TOPIC_CARD_CALLBACK,
                                              _CardHandler(self))
        self._thread = threading.Thread(target=self._run, name="dingtalk-stream", daemon=True)
        self._thread.start()
        info("dingtalk_stream", "钉钉 Stream 长连接启动中", appKey=self.app_key,
             bot_topic=ChatbotMessage.TOPIC)

    def _run(self):
        try:
            if self.client is not None:
                self.client.start_forever()
        except Exception:
            exc("dingtalk_stream", "Stream 长连接异常退出")

    def stop(self):
        self._started = False

    # ---------- 发送 ----------
    def _delivery_for(self, notice: dict) -> tuple[str, list[str]]:
        """按任务来源选投放目标：私聊任务回发消息人，群任务回原群。

        任务上的 dingtalk_route 是创建任务时写入并持久化的，所以进程重启、
        答完卡片续跑也不会把私聊结果误发到 config 里的群。
        """
        job_id = str((notice or {}).get("job") or "")
        route = self._job_routes.get(job_id) if job_id else None
        if not route and job_id:
            jobs = getattr(self.kernel, "jobs", None) or {}
            job = jobs.get(job_id) if hasattr(jobs, "get") else None
            if job is not None:
                route = (getattr(job, "data", None) or {}).get("dingtalk_route")
                if not route:
                    root_id = str(getattr(job, "root_id", "") or "")
                    root = jobs.get(root_id) if root_id and hasattr(jobs, "get") else None
                    if root is not None:
                        route = (getattr(root, "data", None) or {}).get("dingtalk_route")
        if isinstance(route, dict):
            mode = str(route.get("mode") or route.get("type") or "").strip().lower()
            target = str(route.get("id") or route.get("target") or "").strip()
            if mode in ("user", "group") and target:
                return mode, [target]
        return self.target_mode, list(self.targets)

    def _chat_jobs_for(self, sender: str) -> list:
        """这个私聊用户之前的「钉钉对话」任务，按创建时间倒序。"""
        jobs = getattr(self.kernel, "jobs", None) or {}
        items = sorted(jobs.values(), key=lambda j: getattr(j, "created", ""),
                       reverse=True) if hasattr(jobs, "values") else []
        return [j for j in items
                if (getattr(j, "data", None) or {}).get("chat_sender") == sender]

    def _chat_session_for(self, sender: str) -> str:
        for job in self._chat_jobs_for(sender):
            data = getattr(job, "data", None) or {}
            if data.get("chat_closed"):
                continue
            session = str(data.get("chat_session") or "").strip()
            if session:
                return session
        return ""

    def _chat_busy_for(self, sender: str):
        for job in self._chat_jobs_for(sender):
            data = getattr(job, "data", None) or {}
            if data.get("chat_closed"):
                continue
            if getattr(job, "status", "") in ("queued", "running"):
                return job
        return None

    def _reset_chat_session(self, sender: str) -> int:
        """私聊 /new：封掉当前会话，下一条普通消息从零开始新建任务。"""
        reset = 0
        for job in self._chat_jobs_for(sender):
            data = dict(getattr(job, "data", None) or {})
            data["chat_closed"] = True
            # 保留原来的 session_id 供执行记录追溯；后续消息只看未封存的会话。
            job.data = data
            job.updated = now_iso()
            reset += 1
            save = getattr(self.kernel, "_save_job", None)
            if callable(save):
                try:
                    save(job, "chat:reset")
                except Exception:
                    pass
        return reset

    def send(self, notice: dict):
        if not self.template_id:
            warn("dingtalk_stream", "未配置 cardTemplateId，卡片不发送",
                 kind=(notice or {}).get("kind", "?"))
            return
        mode, targets = self._delivery_for(notice)
        card = (notice or {}).get("card")
        if card:
            # ask 卡片用内核 card_id 作为 outTrackId，回传时能直接找回来
            data = _card_data(card, self.spec)
            self._send_one(str(card.get("id") or new_id("card")), data,
                           mode=mode, targets=targets)
            return
        # 普通通知也发一张无按钮卡片；没有 card 的 notice 走文字兜底
        text = (notice or {}).get("text") or ""
        self._send_one(new_id("card"), _notice_card_data(text, self.spec,
                                                         title=(notice or {}).get("rule") or "autoloop"),
                       mode=mode, targets=targets)

    def _token(self) -> str:
        if self.client is None:
            return ""
        try:
            return str(self.client.get_access_token() or "")
        except Exception:
            exc("dingtalk_stream", "获取 access_token 失败")
            return ""

    def _send_one(self, card_id: str, card_data: dict,
                  mode: str | None = None, targets: list[str] | None = None):
        token = self._token()
        if not token or requests is None:
            warn("dingtalk_stream", "缺少 access_token 或 requests，卡片未发送", card=card_id)
            return
        mode = mode or self.target_mode
        targets = [str(t).strip() for t in (targets if targets is not None else self.targets)
                   if str(t).strip()]
        body = {
            "cardTemplateId": self.template_id,
            "outTrackId": card_id,
            "cardData": {"cardParamMap": card_data},
            "callbackType": "STREAM",
            "imGroupOpenSpaceModel": {"supportForward": True},
            "imRobotOpenSpaceModel": {"supportForward": True},
        }
        headers = {"x-acs-dingtalk-access-token": token,
                   "Content-Type": "application/json"}
        base = "https://api.dingtalk.com"
        try:
            r = requests.post(base + "/v1.0/card/instances", headers=headers,
                              json=body, timeout=15)
            r.raise_for_status()
        except Exception as e:
            warn("dingtalk_stream", "创建卡片失败", card=card_id, error=str(e),
                 status=getattr(getattr(e, "response", None), "status_code", ""))
            return
        if not targets:
            warn("dingtalk_stream", "没有可用的回复目标，卡片只创建未投放",
                 card=card_id, mode=mode)
        for target in targets:
            deliver = {"outTrackId": card_id, "userIdType": 1}
            if mode == "group":
                deliver["openSpaceId"] = f"dtv1.card//IM_GROUP.{target}"
                deliver["imGroupOpenDeliverModel"] = {"robotCode": self.app_key}
            else:
                deliver["openSpaceId"] = f"dtv1.card//IM_ROBOT.{target}"
                deliver["imRobotOpenDeliverModel"] = {"spaceType": "IM_ROBOT"}
            try:
                r = requests.post(base + "/v1.0/card/instances/deliver",
                                  headers=headers, json=deliver, timeout=15)
                r.raise_for_status()
            except Exception as e:
                warn("dingtalk_stream", "投放卡片失败", card=card_id, target=target,
                     mode=mode, error=str(e))

    def update_answered(self, card_id: str, card: dict):
        """拍板后把按钮隐藏；失败只记日志，不影响拍板结果。"""
        token = self._token()
        if not token or requests is None:
            return
        data = _card_data(card, self.spec, answered=True)
        try:
            r = requests.put("https://api.dingtalk.com/v1.0/card/instances",
                             headers={"x-acs-dingtalk-access-token": token,
                                      "Content-Type": "application/json"},
                             json={"outTrackId": card_id,
                                   "cardData": {"cardParamMap": data},
                                   "cardUpdateOptions": {"updateCardDataByKey": True}},
                             timeout=15)
            r.raise_for_status()
        except Exception as e:
            warn("dingtalk_stream", "更新已拍板卡片失败", card=card_id, error=str(e))


class _BotHandler(ChatbotHandler if ChatbotHandler else object):
    def __init__(self, channel: Channel):
        if ChatbotHandler:
            super().__init__()
        self.channel = channel

    async def process(self, message):
        try:
            data = message.data if isinstance(message.data, dict) else json.loads(message.data or "{}")
            msg = ChatbotMessage.from_dict(data)
            reply = self.channel._command(msg)
            if reply:
                self.reply_text(_text(reply, 1800), msg)
            return AckMessage.STATUS_OK, "OK"
        except Exception:
            exc("dingtalk_stream", "处理机器人消息失败")
            return AckMessage.STATUS_SYSTEM_EXCEPTION, "error"


class _CardHandler(CallbackHandler if CallbackHandler else object):
    def __init__(self, channel: Channel):
        if CallbackHandler:
            super().__init__()
        self.channel = channel

    async def process(self, message):
        try:
            data = message.data if isinstance(message.data, dict) else json.loads(message.data or "{}")
            content = data.get("content") or {}
            if isinstance(content, str):
                content = json.loads(content or "{}")
            private = content.get("cardPrivateData") or content.get("card_private_data") or content
            params = private.get("params") or content.get("params") or []
            choice = None
            if isinstance(params, dict):
                choice = params.get("choice")
            elif isinstance(params, list):
                for p in params:
                    if isinstance(p, dict) and p.get("name") == "choice":
                        choice = p.get("value")
                        break
            if choice is None:
                ids = private.get("actionIds") or content.get("actionIds") or []
                if isinstance(ids, str):
                    ids = [ids]
                if ids and isinstance(ids, list):
                    first = str(ids[0])
                    choice = first[4:] if first.startswith("opt_") else first
            card_id = str(data.get("outTrackId") or data.get("out_track_id") or "")
            user_id = str(data.get("userId") or data.get("user_id") or "")
            if card_id and choice is not None:
                self.channel.kernel.answer_card(
                    card_id, choice,
                    via={"by": f"钉钉:{user_id}" if user_id else "钉钉卡片", "ip": ""})
                c = self.channel.kernel.cards.get(card_id)
                if c is not None and getattr(c, "status", "") != "open":
                    self.channel.update_answered(card_id,
                                                 self.channel.kernel.card_view(c))
            return AckMessage.STATUS_OK, "OK"
        except Exception:
            exc("dingtalk_stream", "处理卡片回调失败")
            return AckMessage.STATUS_SYSTEM_EXCEPTION, "error"


def _parse_when(raw: str) -> dict:
    raw = str(raw or "").strip()
    if raw.lower() in ("manual", "once", "手动"):
        return {"manual": True}
    if raw.lower().startswith("cron:"):
        raw = raw[5:].strip()
    cron_matches(raw, clock.now())
    return {"cron": raw}


def _add_rule(channel: Channel, name: str, when: dict, prompt: str,
              enabled: bool = True) -> tuple[bool, str]:
    if not channel.kernel:
        return False, "内核未初始化"
    path = home_dir() / "rules.json"
    try:
        data = load_json(path) if path.exists() else {"rules": []}
    except Exception as e:
        return False, f"读取 rules.json 失败：{e}"
    rules = data.get("rules", [])
    if isinstance(rules, dict):
        rules = [{"name": n, **v} for n, v in rules.items()]
    if any(str(r.get("name")) == name for r in rules if isinstance(r, dict)):
        return False, f"规则「{name}」已存在，没有覆盖"
    rule = {"name": name, "when": when, "prompt": prompt, "enabled": bool(enabled)}
    agent = getattr(channel.config, "default_agent", lambda: "")()
    if agent:
        rule["agent"] = agent
    rules.append(rule)
    data["rules"] = rules
    try:
        if path.exists():
            backup_rules(home_dir(), keep=30, reason="dingtalk-new")
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        return False, f"写入 rules.json 失败：{e}"
    try:
        channel.kernel.reload_rules()
    except Exception:
        exc("dingtalk_stream", "规则已写入但热加载失败")
    return True, f"已创建规则「{name}」并启用"


def _fmt_job(job) -> str:
    data = getattr(job, "data", None) or {}
    chat = str(data.get("chat_session") or "").strip()
    lines = [f"{job.id} | {job.rule} | {job.status} | {clock.fmt(job.created)}"]
    if chat:
        lines.append(f"私聊会话 {chat}" + ("（已封存）" if data.get("chat_closed") else ""))
    elif data.get("chat_closed"):
        lines.append("私聊会话已封存")
    lines.append((job.error or job.reply or "")[:600])
    return "\n".join(lines)


def _rule_when_text(rule) -> str:
    """规则触发方式的一句话摘要；列表里不展开提示词正文。"""
    w = getattr(rule, "when", None)
    bits = []
    cron = str(getattr(w, "cron", "") or "").strip()
    if cron:
        bits.append(f"定时 {cron}")
    if getattr(w, "manual", False):
        bits.append("可手动")
    sources = getattr(w, "sources", None) or []
    if sources:
        bits.append("来源 " + ",".join(str(x) for x in sources))
    types = getattr(w, "types", None) or []
    if types:
        bits.append("类型 " + ",".join(str(x) for x in types))
    dirs = getattr(w, "dirs", None) or []
    if dirs:
        bits.append(f"目录 {len(dirs)} 个")
    interval = getattr(w, "interval", 0) or 0
    if interval:
        bits.append(f"间隔 {interval}s")
    return "；".join(bits) or "未配置"


def _fmt_rules(rules: dict) -> str:
    items = sorted(rules.values(), key=lambda r: str(getattr(r, "name", "")))
    if not items:
        return "当前没有规则"
    lines = [f"当前规则 {len(items)} 条："]
    for r in items[:25]:
        agent = str(getattr(r, "agent", "") or "默认")
        enabled = "启用" if getattr(r, "enabled", True) else "停用"
        lines.append(f"- {r.name} | {enabled} | {_rule_when_text(r)} | agent={agent}")
    if len(items) > 25:
        lines.append(f"……还有 {len(items) - 25} 条")
    return "\n".join(lines)


def _command(self, msg) -> str:
    text = str(getattr(getattr(msg, "text", None), "content", "") or "").strip()
    # 去掉开头的 @某人；群里常见“@机器人 /status”，
    # 也兼容没有空格、直接“@机器人/status”的客户端。
    text = re.sub(r"^(?:@[^\s/]+\s*)+", "", text).strip()
    sender = str(getattr(msg, "sender_staff_id", "") or getattr(msg, "sender_id", "") or "")
    route = _msg_route(msg)
    via = {"by": f"钉钉:{sender}" if sender else "钉钉", "ip": "", "route": route}
    if not text:
        return ""
    info("dingtalk_stream", "收到机器人命令", cmd=text.split(None, 1)[0][:40],
         conversation=str(getattr(msg, "conversation_type", "") or ""),
         reply_mode=(route or {}).get("mode", "-"))
    k = self.kernel
    if k is None:
        return "autoloop 内核未初始化"
    # 会写任务/改状态的命令只允许白名单用户；读命令群里谁都能用
    allowed = self.spec.get("allowedUserIds") or self.spec.get("useridList") or []
    if isinstance(allowed, str):
        allowed = [x.strip() for x in re.split(r"[,，;；\s]+", allowed) if x.strip()]

    if not text.startswith("/"):
        # 帮助词仍然只回菜单；其余普通文字转成一次性聊天任务，异步交给 Agent。
        if text.strip().lower() in {"help", "帮助", "命令", "菜单", "有哪些命令",
                                    "能做什么", "怎么用"}:
            return "你好，我是 autoloop。\n" + HELP
        if allowed and sender not in [str(x) for x in allowed]:
            return "没有权限：这个机器人只允许配置里的管理员 userid 发起任务"
        trigger_chat = getattr(k, "trigger_chat", None)
        if not callable(trigger_chat):
            return "当前 hub 版本不支持聊天任务，请升级到 0.6.38 以上"
        # 私聊按发送人串成一段会话：复用 iCode 的 session_id，不再每条消息
        # 都从零开一个新上下文。群聊仍按消息走一次性任务，避免多人串线。
        private = bool(route and route.get("mode") == "user" and sender)
        session = self._chat_session_for(sender) if private else ""
        reuse = ""
        if private:
            busy = self._chat_busy_for(sender)
            if busy is not None:
                return (f"上一条还在处理（任务 {busy.id}），等它完成再发。\n"
                        f"这个私聊会继续使用同一段上下文。")
            previous = self._chat_jobs_for(sender)
            if previous:
                prev = next((j for j in previous
                             if not (getattr(j, "data", None) or {}).get("chat_closed")),
                            None)
                if (prev is not None
                        and getattr(prev, "status", "") not in ("queued", "running", "waiting")
                        and not getattr(prev, "locked", False)):
                    reuse = str(getattr(prev, "id", "") or "")
        job = trigger_chat(text, via=via,
                           chat_sender=sender if private else "",
                           chat_session=session, reuse_job_id=reuse)
        if job is None:
            return f"没派出去：{getattr(k, 'last_dispatch_reason', '') or '未知原因'}"
        if route:
            self._job_routes[job.id] = route
        if private and reuse:
            mode = "继续同一私聊会话，任务 ID 保持不变"
        elif private and session:
            mode = "继续同一私聊会话"
        elif private:
            mode = "已建立私聊会话，后续消息会接着这个上下文"
        else:
            mode = ""
        return (f"已收到，交给 {job.agent} 处理（任务 {job.id}）。\n"
                f"跑完会把结果发回来；发 /job {job.id} 可看状态。"
                + (f"\n{mode}。" if mode else ""))
    parts = text.split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("/new", "/once", "/run", "/stop", "/retry", "/answer") \
            and allowed and sender not in [str(x) for x in allowed]:
        return "没有权限：这个命令只允许配置里的管理员 userid 使用"
    if cmd in ("/help", "/?", "/commands", "/cmd", "/h"):
        return HELP
    if cmd == "/status":
        s = k.status()
        c = s.get("job_status", {})
        return (f"规则 {len(s.get('rules') or [])} 条，任务 {s.get('jobs', 0)} 个\n"
                f"排队 {c.get('queued', 0)} / 运行 {c.get('running', 0)} / "
                f"等拍板 {c.get('waiting', 0)} / 完成 {c.get('done', 0)} / "
                f"失败 {c.get('failed', 0)}\n待拍板卡片 {s.get('open_cards', 0)} 张")
    if cmd in ("/rules", "/rule"):
        return _fmt_rules(k.rules)
    if cmd == "/pending":
        cards = k.open_cards()
        if not cards:
            return "当前没有待拍板卡片"
        lines = [f"待拍板 {len(cards)} 张："]
        for c in cards[:10]:
            opts = " / ".join(c.get("options") or []) or "（无选项）"
            lines.append(f"- {c.get('id')} | {c.get('title')} | {opts}")
        if len(cards) > 10:
            lines.append("……")
        return "\n".join(lines)
    if cmd == "/jobs":
        jobs = sorted(k.jobs.values(), key=lambda j: j.created, reverse=True)[:10]
        if not jobs:
            return "还没有任务"
        return "\n".join(f"- {j.id} | {j.rule} | {j.status}" for j in jobs)
    if cmd == "/job":
        job = k.jobs.get(arg.split()[0]) if arg else None
        return _fmt_job(job) if job else "任务不存在"
    if cmd == "/run":
        name = arg.strip()
        if not name:
            return "用法：/run <规则名>"
        made = k.trigger_manual(name, via=via)
        return f"已触发「{name}」" if made else (k.last_dispatch_reason or f"「{name}」不可触发")
    if cmd == "/stop":
        if not arg:
            return "用法：/stop <job_id>"
        info_out, err = k.stop_job(arg.split()[0])
        return f"已停止 {arg}（{info_out.get('status')}）" if not err else err
    if cmd == "/retry":
        if not arg:
            return "用法：/retry <job_id>"
        job, err = k.override_job(arg.split()[0], "requeue")
        return f"已重跑 {job.id}" if not err else err
    if cmd == "/answer":
        bits = arg.split()
        if len(bits) < 2:
            return "用法：/answer <card_id> <选项>"
        card_id = bits[0]
        k.answer_card(card_id, " ".join(bits[1:]),
                      via=via)
        c = k.cards.get(card_id)
        return (f"已记录 {card_id}" if c is not None and getattr(c, "status", "") != "open"
                else "卡片不存在、已关闭或选项无效")
    if cmd == "/new":
        private = bool(route and route.get("mode") == "user" and sender)
        if private and not arg:
            reset = self._reset_chat_session(sender)
            return (f"已切换到新会话（封存 {reset} 条旧会话记录）。\n"
                    "下一条普通消息会新建任务，不再带上一段上下文。")
        bits = [x.strip() for x in arg.split("|", 2)]
        if len(bits) < 3:
            return "用法：/new <名称> | <cron|manual> | <提示词>"
        name, when_raw, prompt = bits
        if not name or not prompt:
            return "名称和提示词不能为空"
        try:
            when = _parse_when(when_raw)
        except Exception as e:
            return f"触发时间无效：{e}"
        ok, msg = _add_rule(self, name, when, prompt, enabled=True)
        return msg
    if cmd == "/once":
        bits = [x.strip() for x in arg.split("|", 1)]
        if len(bits) < 2:
            return "用法：/once <名称> | <提示词>"
        name, prompt = bits
        ok, msg = _add_rule(self, name, {"manual": True}, prompt, enabled=True)
        if not ok:
            return msg
        made = k.trigger_manual(name, via=via)
        return (f"已创建并触发「{name}」" if made else
                f"{msg}，但触发失败：{k.last_dispatch_reason}")
    return "未知命令。\n" + HELP


Channel._command = _command
