"""软件工厂的 Flask 蓝图；只做 HTTP 装配，执行逻辑在 service。"""

from __future__ import annotations

import json
import os
import queue
import re
import secrets
import threading
import time
from pathlib import Path

from flask import (Blueprint, Response, current_app, jsonify, make_response,
                   render_template, request, send_file, stream_with_context)

from autoloop import __version__
from autoloop import attachments
from autoloop import audit
from autoloop import authkey
from autoloop import i18n
from autoloop.config import home_dir, load_json, load_rules, save_config_value
from autoloop.log import info as log_info
from autoloop.security import role_allows

from . import calendar_view, msg_en, session_state
from . import live
from . import attention
from . import todos as todo_store
from . import todo_sources as todo_src
from .chats import ChatStore
from . import recall
from .service import FactoryError, FactoryService, _TL
from ..connectors import ConnectorError
from ..identity import IdentityStore

bp = Blueprint("factory", __name__, url_prefix="/factory")
# 分享页不挂 /factory 前缀：链接要短、要好念，/s/<slug> 就够了。
share_bp = Blueprint("share", __name__)

# 正在跑的对话轮次：轮次号 → 取消开关。页面上点「终止」就 set 一下，Agent 进程会被收掉
_CHAT_CANCEL: dict[str, threading.Event] = {}
_CHAT_LOCK = threading.Lock()

# 回答不是一口气全推下去，而是一小块一小块发：看着像逐字生成，中途断了前面已经发出去的也还在
_CHUNK = 24


def _en() -> bool:
    return i18n.is_en()


def _tr_payload(payload: dict) -> dict:
    """英文界面：把盘上系统生成的状态话翻成英文（用户自己写的字段不碰）。"""
    if not _en():
        return payload
    try:
        return msg_en.deep(payload)
    except Exception:                      # 翻译出问题也不能弄坏接口
        current_app.logger.exception("工厂状态话翻译失败")
        return payload


def _svc() -> FactoryService:
    key = "factory_service"
    if key in current_app.extensions:
        return current_app.extensions[key]
    source = current_app.extensions.get("al_source")
    cfg = getattr(source, "config", None)
    agent_name = cfg.default_agent() if cfg else ""
    agents = getattr(cfg, "agents", {}) if cfg else {}
    agent_cfg = dict(agents.get(agent_name) or {}) if agent_name else {}
    timeout = int(agent_cfg.get("timeout") or 3600)
    try:
        max_runs = int(os.environ.get("AUTOLOOP_FACTORY_MAX_RUNS") or 0)
    except ValueError:
        max_runs = 0
    if max_runs <= 0:
        # 系统参数里的「工厂在跑轮次上限」，改完不用重启，下一次请求就生效
        max_runs = int(getattr(cfg, "factory_max_runs", 0) or 0)
    root = Path(current_app.config.get("FACTORY_HOME") or (home_dir() / "factory"))
    svc = FactoryService(
        root, agent_cfg=agent_cfg, agent_name=agent_name, timeout=timeout,
        check_timeout=int(getattr(cfg, "check_timeout", 300) or 300),
        python_venv=str(getattr(cfg, "python_venv", "") or ""),
        agents=dict(agents or {}), max_runs=max_runs,
    )
    current_app.extensions[key] = svc
    return svc


def _role() -> str:
    return str(request.environ.get("al_role") or "admin")


def _actor() -> str:
    """当前操作人：读全局认人结果（令牌持有人 > 会话持有人 > IP 昵称 > 本机）。

    以前读 X-Factory-Actor、缺省填 local，等于给所有操作安同一个名字，
    责任链从第一格就是假的。现在只有「没凭据、页面访问」时才采纳前端自称，
    而且只是署名——有令牌时令牌说了算，改不了自己叫什么。
    """
    who = request.environ.get("al_who") or {}
    by = str(who.get("by") or "").strip()
    if by and by not in ("页面操作", "未识别", "未登录"):
        return by[:64]
    raw = request.headers.get("X-Factory-Actor")
    if not raw:
        payload = request.get_json(silent=True)
        if isinstance(payload, dict):
            raw = payload.get("actor")
    if not raw:
        raw = request.args.get("actor")
    return str(raw or by or "未识别").strip()[:64] or "未识别"


def _ip() -> str:
    return str(request.remote_addr or "").strip()


def _ip_quiet() -> str:
    """在后台线程里取 IP：没有请求上下文时给空串，不抛。

    后台线程（这一轮的 work()）活在没有 request 的环境里，直接调 _ip() 会抛
    RuntimeError；一旦抛在 work() 开头，后面的 q.put(None) 就永远走不到，
    页面就会一直转圈。所以要么在请求里先取好，要么这里有兜底。
    """
    try:
        return _ip()
    except Exception:  # noqa: BLE001 - 取不到就是空，不影响这一轮
        return ""


def _actors() -> list[str]:
    """会话列表看得见谁：我现在叫什么 + 本机历史默认名。

    以前严格按「当前这个名字」等值过滤。名字一变（默认从 local 换成 IP 昵称、
    人把昵称改了、换了令牌持有人），昨天还是自己的会话今天就从列表里消失，
    看着像「发完一刷就没了」——其实数据一直在 chat.sqlite3 里，只是被自己筛掉。
    所以按「这个人认过的名字」取：当前名字 + local（老版本的默认归属）。

    认领 local 只在「没有凭据、就是本机这台机器」时生效：这时 local 和 IP 昵称
    本来就是同一个人先后用过的两个叫法。带令牌 / 会话票进来的是多人的场合，
    各看各的、互不认领，@会话 也不会因此变成越权读别人的会话。
    """
    out: list[str] = []
    cur = _actor()
    if cur:
        out.append(cur)
    who = request.environ.get("al_who") or {}
    if str(who.get("src") or "") not in ("token", "local-key", "session"):
        if "local" not in out:
            out.append("local")
    return out


def _identities() -> IdentityStore:
    key = "factory_identities"
    if key not in current_app.extensions:
        # 审计那边也会按 IP 认人，共用同一个实例，别开两个库各写各的
        shared = current_app.extensions.get("al_identities")
        current_app.extensions[key] = shared or IdentityStore(
            home_dir() / "chat-identities.sqlite3")
    return current_app.extensions[key]


def _who() -> dict:
    """当前这个请求说话的是谁：有令牌就用令牌持有人，没有才退到 IP 昵称。

    以前只按 IP 认人，多人共用一条邀请链接就全叫同一个名字，跟工单那边的
    提单人、审计里的操作人对不上。现在跟全站认人共用一份（al_who）：
    令牌 / 会话票来的名字由凭据决定，自己改不了；只有裸 IP 昵称允许改。
    """
    who = request.environ.get("al_who") or {}
    src = str(who.get("src") or "")
    by = str(who.get("by") or "").strip()
    ip = _ip()
    if src in ("token", "local-key", "session") and by:
        return {"ip": ip, "label": by, "alias": by, "note": "", "source": src,
                "isDefault": False, "canRename": False}
    try:
        rec = _identities().get(ip)
    except Exception:                     # 身份库坏了也不能让会话打不开
        rec = {"ip": ip, "alias": "", "note": "", "label": ip or "未知来源",
               "isDefault": True}
    rec["ip"] = ip
    rec["source"] = src or "ip"
    rec["canRename"] = True
    return rec


def _deny():
    return jsonify({"ok": False, "error": "当前角色没有这个操作权限"}), 403


def _error(exc: Exception):
    if isinstance(exc, FactoryError):
        body = exc.as_dict()
        if _en():
            body["error"] = msg_en.to_en(body.get("error") or "")
            body["hint"] = msg_en.to_en(body.get("hint") or "")
        return jsonify({"ok": False, **body}), exc.status
    if isinstance(exc, KeyError):
        message = str(exc.args[0]) if exc.args else "对象不存在"
        if _en():
            message = msg_en.to_en(message) or "Object not found"
            return jsonify({"ok": False, "code": "missing", "error": message,
                            "hint": "Refresh the list and try again"}), 404
        return jsonify({"ok": False, "code": "missing", "error": message,
                        "hint": "刷新列表后再试"}), 404
    text = str(exc)
    if _en():
        text = msg_en.to_en(text)
    return jsonify({"ok": False, "code": "invalid", "error": text, "hint": ""}), 400


@bp.errorhandler(FactoryError)
def _factory_error(exc: FactoryError):
    """FactoryError 就是「说得清为什么不行」的错，别让它变成 500。"""
    return _error(exc)


@bp.errorhandler(ConnectorError)
def _connector_error(exc):
    """连接器的错本来就带 code / hint（比如「现有的表：Sheet1」），别被兜底成一句 invalid。"""
    body = exc.as_dict()
    if _en():
        body["message"] = msg_en.to_en(body.get("message") or "")
        body["hint"] = msg_en.to_en(body.get("hint") or "")
    return jsonify(body), int(exc.status or 400)


@bp.before_request
def _guard():
    role = _role()
    if request.path in {"/factory", "/factory/", "/factory/chat", "/factory/chat/"}:
        if role not in ("admin", "operator", "reviewer", "viewer"):
            return _deny()
        return None
    if request.path.startswith("/factory/api/"):
        if not role_allows(role, request.method, request.path):
            return _deny()
    return None


@bp.get("/")
def page():
    resp = make_response(render_template("factory.html",
                                         current_role=_role(),
                                         version=__version__,
                                         ui_lang=i18n.get_language()))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@bp.get("/chat")
def chat_page():
    """会话：一句话操作全系统的入口页，动作仍走 /factory/api/assistant 白名单。"""
    resp = make_response(render_template("chat.html",
                                         current_role=_role(),
                                         version=__version__,
                                         ui_lang=i18n.get_language()))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@bp.get("/api/projects")
def api_projects():
    return jsonify(_tr_payload({"ok": True, "projects": _svc().list_projects()}))


@bp.get("/api/insights")
def api_insights():
    # 概览页的工厂度量：跨项目聚合
    try:
        data = _svc().insights()
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "insights": data}))


@bp.get("/api/users")
def api_users():
    users = _svc().list_users()
    if _en():
        users = msg_en.users_payload(users)
    return jsonify(_tr_payload({"ok": True, "users": users, "actor": _actor()}))


@bp.put("/api/users")
@bp.post("/api/users")
def api_save_users():
    payload = request.get_json(silent=True) or {}
    try:
        users = _svc().save_users(payload.get("users") if isinstance(payload, dict) else payload)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "users": users}))


@bp.post("/api/projects")
def api_create_project():
    body = request.get_json(silent=True) or {}
    try:
        _check_notify_chat(body)
        project = _svc().create_project(body, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "project": project}))


@bp.get("/api/projects/<pid>")
def api_project(pid: str):
    try:
        project = _svc().get_project(pid)
        store = _svc().store
        # 角标数字跟着项目详情一起回：前端不用再单开一个请求，也不会因为重绘
        # 把只用 DOM 写的数字冲掉
        waiting = len(attention.scan(store, pid))
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "project": project, "waiting": waiting,
                                "metrics": _svc().metrics(pid)}))


@bp.patch("/api/projects/<pid>")
@bp.put("/api/projects/<pid>")
def api_update_project(pid: str):
    body = request.get_json(silent=True) or {}
    try:
        _check_notify_chat(body)
        project = _svc().update_project(pid, body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "project": project}))


@bp.get("/api/projects/<pid>/attention")
def api_project_attention(pid: str):
    """这个项目现在有哪几件事在等人：只读，不动账本。

    带 pushed 标记，前端能区分「新的」和「早就提醒过的」，不用再自己算一遍。
    """
    try:
        project = _svc().get_project(pid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    items = attention.scan(_svc().store, pid)
    pushed = (attention.load_ledger(_svc().store, pid).get("pushed") or {})
    for item in items:
        item["pushed"] = item["fingerprint"] in pushed
    cid = str(project.get("notifyChat") or "").strip()
    return jsonify(_tr_payload({
        "ok": True, "items": items, "total": len(items),
        "fresh": sum(1 for it in items if not it["pushed"]),
        "notifyChat": cid,
        "chatOk": bool(cid) and _chats().exists(cid),
    }))


@bp.post("/api/projects/<pid>/attention/push")
def api_project_attention_push(pid: str):
    try:
        res = _attention_push(pid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **res}))


@bp.delete("/api/projects/<pid>")
def api_delete_project(pid: str):
    try:
        res = _svc().delete_project(pid, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **res}))


@bp.post("/api/projects/<pid>/tickets")
def api_create_ticket(pid: str):
    try:
        ticket = _svc().create_ticket(pid, request.get_json(silent=True) or {}, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "ticket": ticket}))


@bp.get("/api/projects/<pid>/tickets/<tid>")
def api_ticket(pid: str, tid: str):
    try:
        payload = _svc().get_ticket(pid, tid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **_tr_payload(payload)}))


@bp.get("/api/projects/<pid>/tickets/<tid>/prompts")
def api_ticket_prompts(pid: str, tid: str):
    """回看每轮实际发给 Agent 的提示词；?attempt=3 只看某一轮。"""
    try:
        payload = _svc().ticket_prompts(pid, tid, _attempt_arg())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **payload}))


@bp.get("/api/projects/<pid>/tickets/<tid>/outputs")
def api_ticket_outputs(pid: str, tid: str):
    """回看每轮各阶段的产出物（分析/方案/补丁/测试脚本/证据/复核）；?attempt=3 只看某一轮。"""
    try:
        payload = _svc().ticket_outputs(pid, tid, _attempt_arg())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **payload}))


@bp.get("/api/projects/<pid>/tickets/<tid>/tree")
def api_ticket_tree(pid: str, tid: str):
    """这一轮改了哪些文件、增删多少行。"""
    try:
        payload = _svc().ticket_tree(pid, tid, _attempt_arg())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **_tr_payload(payload)})


@bp.get("/api/projects/<pid>/tickets/<tid>/diff")
def api_ticket_diff(pid: str, tid: str):
    """单个文件的补丁；不传 path 给整份。"""
    try:
        payload = _svc().ticket_diff(pid, tid, str(request.args.get("path") or ""),
                                     _attempt_arg())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.get("/api/projects/<pid>/tickets/<tid>/file")
def api_ticket_file(pid: str, tid: str):
    """某个文件在该轮提交时的完整内容。"""
    try:
        payload = _svc().ticket_file(pid, tid, str(request.args.get("path") or ""),
                                     _attempt_arg())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.get("/api/projects/<pid>/tickets/<tid>/share")
def api_share_get(pid: str, tid: str):
    """这条工单的分享状态：开没开、链接是什么、别人能不能连到本机。"""
    try:
        return jsonify({"ok": True, **_share_state(_svc().share_info(pid, tid))})
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@bp.post("/api/projects/<pid>/tickets/<tid>/share")
def api_share_on(pid: str, tid: str):
    """生成（或取回）分享链接；重复点不会换链接。"""
    try:
        info = _svc().share_enable(pid, tid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    state = _share_state(info)
    log_info("factory", "生成了工单分享链接", ticket=tid, url=state.get("url", ""))
    return jsonify({"ok": True, **state})


@bp.delete("/api/projects/<pid>/tickets/<tid>/share")
def api_share_off(pid: str, tid: str):
    """撤下分享：清掉 slug，旧链接立刻失效。"""
    try:
        _svc().share_disable(pid, tid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "on": False, "url": ""})


@bp.get("/api/share/lan")
def api_share_lan_get():
    """内网访问能力：现在只听本机还是全网可达、有没有口令。"""
    return jsonify({"ok": True, **_lan_state()})


@bp.post("/api/share/lan")
def api_share_lan_set():
    """开/关内网访问：改 hub.host 并落盘，重启后生效。"""
    body = request.get_json(silent=True) or {}
    on = bool(body.get("on"))
    home = home_dir()
    try:
        data = load_json(home / "config.json") if (home / "config.json").exists() else {}
        hub = dict(data.get("hub") or {})
        hub["host"] = "0.0.0.0" if on else "127.0.0.1"
        token = ""
        if not on:
            # 改回只听本机就不必再拦口令，顺手把开关放下，省得用户又被登录页挡住
            hub["requireAuth"] = False
            save_config_value(home, "hub", hub)
        elif hub.get("requireAuth") and hub.get("accessTokenHash"):
            # 本来就用口令登录，沿用旧口令，只把监听地址改掉
            save_config_value(home, "hub", hub)
        else:
            # 之前是免口令的本机用法，那个哈希对应的明文谁也不知道。
            # 开内网等于把管理页暴露给全网，这里重新生成一个口令，明文只回这一次。
            token = secrets.token_urlsafe(24)
            authkey.save_hash(home, hub, token, require_auth=True)
    except Exception as exc:  # noqa: BLE001
        current_app.logger.exception("改内网访问开关失败")
        return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
    return jsonify({"ok": True, "on": on, "restart": True, "token": token,
                    **_lan_state()})


@share_bp.get("/s/<slug>")
def share_page(slug: str):
    """内网分享页：只读、单页、按 slug 查。撤下或写错都是 404。"""
    try:
        payload = _svc().share_payload(slug)
        body = render_template("share.html", gone=False, **payload)
        code = 200
    except FactoryError as exc:
        body = render_template("share.html", gone=True, message=exc.message,
                               hint=exc.hint, project={}, ticket={}, attempt={},
                               files=[], checks=[], ci={}, stat={})
        code = exc.status if exc.status in (404, 410) else 404
    resp = make_response(body, code)
    # 分享链接不进搜索引擎、不进缓存：撤掉之后不该还被人翻出来
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _chat_share_payload(slug: str) -> dict:
    """按分享串拼出只读页要的东西：标题、谁在说、时间、每一句。

    只读页不带输入框、不带动作按钮，也不需要登录：链接本身就是凭据。
    谁能看由「谁把链接发出去了」决定，系统只负责撤下即失效。
    """
    slug = str(slug or "").strip()
    if not slug:
        raise FactoryError("share_missing", "分享链接不完整", "让对方把整条链接发过来", 404)
    chats = _chats()
    cid = chats.by_slug(slug)
    chat = chats.get(cid) if cid else None
    if not chat:
        # 撤下、删会话、链接写错，都走这一条：不区分，免得凭链接探会话在不在
        raise FactoryError("share_gone", "这个分享已经撤下了",
                           "让发起的人再点一次「分享」拿新链接", 404)
    rows = chats.messages(cid) or []
    out = []
    for m in rows:
        role = str(m.get("role") or "")
        # 只读页不展示「动作 / 引用卡」这类结构化块，正文照原样保留
        out.append({"role": role, "by": str(m.get("by") or ""),
                    "ts": str(m.get("ts") or ""),
                    "dur": m.get("dur") or 0,
                    "text": str(m.get("content") or "")})
    return {"chat": {"id": cid, "title": str(chat.get("title") or ""),
                     "actor": str(chat.get("actor") or ""),
                     "created": str(chat.get("created") or ""),
                     "updated": str(chat.get("updated") or "")},
            "messages": out, "count": len(out)}


@share_bp.get("/s/c/<slug>")
def share_chat_page(slug: str):
    """会话只读分享页：单页、无输入框、无动作按钮。撤下或删掉会话都是 404。"""
    try:
        payload = _chat_share_payload(slug)
        body = render_template("share_chat.html", gone=False, **payload)
        code = 200
    except FactoryError as exc:
        body = render_template("share_chat.html", gone=True, message=exc.message,
                               hint=exc.hint, chat={}, messages=[], count=0)
        code = exc.status if exc.status in (404, 410) else 404
    resp = make_response(body, code)
    # 分享链接不进搜索引擎、不进缓存：撤掉之后不该还被人翻出来
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _slice_payload(slug: str) -> dict:
    """摘录分享：只把选中的那几条摆出来，标题带上「摘录」。

    跟整段分享读的是同一张消息表，所以被删掉的那条自然就不出现；一条都不剩
    就等于这个链接已经没内容可看，按失效处理——别给一个空页面让人猜。
    """
    slug = str(slug or "").strip()
    if not slug:
        raise FactoryError("share_missing", "分享链接不完整", "让对方把整条链接发过来", 404)
    chats = _chats()
    got = chats.slice_by_slug(slug)
    cid, ids = got["chat_id"], got["ids"]
    chat = chats.get(cid) if cid else None
    if not chat:
        raise FactoryError("share_gone", "这个摘录已经撤下了",
                           "让发起的人重新选几条再分享一次", 404)
    want = [int(x) for x in ids]
    rows = {int(m.get("id") or 0): m for m in (chats.messages(cid) or [])}
    out = []
    for mid in want:
        m = rows.get(mid)
        if not m:
            continue
        out.append({"role": str(m.get("role") or ""), "by": str(m.get("by") or ""),
                    "ts": str(m.get("ts") or ""), "dur": m.get("dur") or 0,
                    "text": str(m.get("content") or "")})
    if not out:
        raise FactoryError("share_gone", "这几句已经被删掉了",
                           "让发起的人重新选几条再分享一次", 404)
    title = str(chat.get("title") or "")
    return {"chat": {"id": cid, "title": (title + " · 摘录") if title else "会话摘录",
                     "actor": str(chat.get("actor") or ""),
                     "created": str(chat.get("created") or ""),
                     "updated": str(chat.get("updated") or ""),
                     "slice": True, "of": len(want)},
            "messages": out, "count": len(out)}


@share_bp.get("/s/m/<slug>")
def share_slice_page(slug: str):
    """摘录只读页：和整段分享同一个模板，只是内容少、标题带「摘录」。"""
    try:
        payload = _slice_payload(slug)
        body = render_template("share_chat.html", gone=False, **payload)
        code = 200
    except FactoryError as exc:
        body = render_template("share_chat.html", gone=True, message=exc.message,
                               hint=exc.hint, chat={}, messages=[], count=0)
        code = exc.status if exc.status in (404, 410) else 404
    resp = make_response(body, code)
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@bp.get("/api/projects/<pid>/artifacts")
def api_artifacts(pid: str):
    """这个项目里 Agent 产出的交付文档（html / md / 表格 / 图片）。"""
    from . import artifacts
    return jsonify({"ok": True, "dir": str(artifacts.folder(pid)),
                    "items": artifacts.listing(pid)})


@bp.post("/api/projects/<pid>/artifacts/share")
def api_artifact_share(pid: str):
    """收回 / 恢复一份交付物的分享链接。

    收回之后旧链接立刻失效（签名里带「第几版」，收回时版本 +1），恢复拿到的是新链接。
    """
    from . import artifacts
    payload = request.get_json(silent=True) or {}
    name = artifacts.safe_name(payload.get("name") or "")
    if not name:
        return _error(FactoryError("artifact_missing", "要收回哪一份得说清楚", "", 400))
    path = artifacts.resolve(pid, name)
    if not path:
        return _error(FactoryError("artifact_missing", "没有这份交付物",
                                   "可能已经被删了", 404))
    on = bool(payload.get("on", False))
    artifacts.set_share(pid, name, on)
    item = artifacts.describe(pid, path)
    return jsonify({"ok": True, "shared": bool(item.get("shared")),
                    "share": item.get("share") or "", "item": item})


@bp.post("/api/projects/<pid>/artifacts/save")
def api_artifact_save(pid: str):
    """在产物面板里直接改一份文本类交付物。

    为什么要有这个口子：面板是「看」的地方，看完发现一处要改，还得跑回磁盘/找 Agent 重写，
    看和改就断了。这里只允许改已经存在的文本文件（md / 表格 / html），
    返回改之前的全文，前端拿它做「撤销」——撤销就是把旧内容再写回去，不留影子副本。
    """
    from . import artifacts
    payload = request.get_json(silent=True) or {}
    name = payload.get("name") or ""
    path = artifacts.resolve(pid, name)
    if not path:
        return _error(FactoryError("artifact_missing", "没有这份交付物",
                                   "可能被删了，或者名字里带了路径", 404))
    if artifacts.kind_of(path) not in ("md", "sheet", "html"):
        return _error(FactoryError("artifact_not_editable", "这类文件不支持在页面上改",
                                   "图片、PDF 请改源文件", 400))
    text = payload.get("text")
    if not isinstance(text, str):
        return _error(FactoryError("artifact_bad_text", "改的内容要是文本", "", 400))
    raw = text.encode("utf-8")
    if len(raw) > artifacts.MAX_BYTES:
        return _error(FactoryError("artifact_too_big", "改完太大了，页面上存不了",
                                   f"上限 {artifacts.MAX_BYTES // 1024 // 1024}MB", 400))
    try:
        prev = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _error(FactoryError("artifact_missing", "读不到原文件", "", 404))
    tmp = path.with_name(path.name + ".part")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)         # 原子替换：写一半断了也不会把交付物弄坏
    except OSError as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return _error(FactoryError("artifact_write_failed", "保存失败", str(e), 500))
    return jsonify({"ok": True, "name": path.name, "size": len(raw), "prev": prev})


@bp.get("/api/projects/<pid>/artifacts/raw/<path:name>")
def api_artifact_raw(pid: str, name: str):
    """在项目里直接打开一份交付物。沙箱化：它读得到自己的样式脚本，调不动我们的接口。"""
    from . import artifacts
    path = artifacts.resolve(pid, name)
    if not path:
        return _error(FactoryError("artifact_missing", "没有这份交付物",
                                   "可能被删了，或者名字里带了路径", 404))
    try:
        if path.stat().st_size > artifacts.MAX_BYTES:
            return _error(FactoryError("artifact_too_big", "这份文件太大，不在这儿打开",
                                       "直接从数据目录里拿吧", 413))
    except OSError:
        return _error(FactoryError("artifact_missing", "读不到这份交付物", "", 404))
    resp = send_file(str(path), mimetype=artifacts.content_type(path),
                     as_attachment=False, download_name=path.name, conditional=True)
    resp.headers["Content-Security-Policy"] = "sandbox allow-scripts allow-popups"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@share_bp.get("/s/a/<pid>/<name>")
def share_artifact(pid: str, name: str):
    """把一份交付物发给别人：带签名的链接，不用登录，签名不对就是 404。"""
    from . import artifacts
    if not artifacts.share_state(pid, name)["on"]:
        # 收回过的链接单独给一句话：不然人以为是链接贴错了
        return make_response("这份分享已经被收回了", 404)
    if not artifacts.check(pid, name, request.args.get("t", "")):
        return make_response("这个链接不对，或者已经失效了", 404)
    path = artifacts.resolve(pid, name)
    if not path:
        return make_response("这份文件已经不在了", 404)
    try:
        if path.stat().st_size > artifacts.MAX_BYTES:
            return make_response("这份文件太大，发不了链接", 413)
        data = path.read_bytes()
    except OSError:
        return make_response("读不到这份文件", 404)
    resp = make_response(data)
    resp.headers["Content-Type"] = artifacts.content_type(path)
    if artifacts.kind_of(path) not in ("html", "pdf", "img"):
        resp.headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
    # 分享页同样沙箱：能自己渲染，但拿不到本站的身份和接口
    resp.headers["Content-Security-Policy"] = "sandbox allow-scripts allow-popups"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _bind_host() -> str:
    source = current_app.extensions.get("al_source")
    return str(getattr(source, "host", "") or "")


def _bind_port() -> int:
    source = current_app.extensions.get("al_source")
    try:
        return int(getattr(source, "port", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _lan_ip() -> str:
    """本机的局域网 IPv4；连不上外网也没关系，退化成 hostname 解析。"""
    import socket
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.25)
        s.connect(("8.8.8.8", 80))          # 不发包，只让系统挑默认出口网卡
        ip = str(s.getsockname()[0] or "")
        if ip and not ip.startswith(("127.", "0.0.0.0", "169.254.")):
            return ip
    except OSError:
        pass
    finally:
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip and not ip.startswith(("127.", "169.254.")):
                return ip
    except OSError:
        pass
    return ""


def _lan_state() -> dict:
    bind = _bind_host()
    lan = _lan_ip()
    guard = current_app.extensions.get("al_guard")
    loopback = bind in ("", "127.0.0.1", "localhost", "::1")
    # 配置里想开内网、但进程还听着回环：得重启才生效，界面要如实说清楚
    pending = False
    try:
        home = home_dir()
        cfg = load_json(home / "config.json") if (home / "config.json").exists() else {}
        want = str((cfg.get("hub") or {}).get("host") or "")
        want_lan = want not in ("", "127.0.0.1", "localhost", "::1")
        pending = want_lan != (not loopback)
    except Exception:                     # 读配置失败就当没有待生效的改动
        pending = False
    return {"bind": bind, "lan": lan, "loopback": loopback, "pending": pending,
            "port": _bind_port(),
            "tokenSet": bool(guard.has_token()) if guard is not None else False}


def _share_state(info: dict) -> dict:
    """把 slug 拼成能直接发出去的地址。只听本机时给不出对方能打开的链接。"""
    slug = str(info.get("slug") or "")
    state = _lan_state()
    url = ""
    if slug and not state["loopback"]:
        base = ""
        fn = current_app.extensions.get("al_link_base")
        if callable(fn):
            try:
                base = str(fn() or "").rstrip("/")
            except Exception:             # 算地址失败就退回当前请求的 host
                base = ""
        base = base or request.host_url.rstrip("/")
        url = f"{base}/s/{slug}"
    return {"on": bool(info.get("on")), "slug": slug, "at": info.get("at", ""),
            "url": url, **state}


@bp.get("/api/projects/<pid>/tickets/<tid>/gate-log")
def api_ticket_gate_log(pid: str, tid: str):
    """门禁某条检查的完整输出。"""
    try:
        payload = _svc().ticket_gate_log(pid, tid, _attempt_arg(),
                                         str(request.args.get("check") or ""))
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **_tr_payload(payload)})


@bp.get("/api/projects/<pid>/tickets/<tid>/run")
def api_ticket_run_status(pid: str, tid: str):
    """工单起服务的状态 + 日志尾巴。页面只轮询这个，不重绘整页。"""
    try:
        payload = _svc().run_status(pid, tid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **_tr_payload(payload)})


@bp.post("/api/projects/<pid>/tickets/<tid>/run")
def api_ticket_run_start(pid: str, tid: str):
    """起服务：端口被占自动往后找，命令和端口来自这条工单对应的工程。"""
    try:
        payload = _svc().run_start(pid, tid, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **_tr_payload(payload)})


@bp.post("/api/projects/<pid>/tickets/<tid>/run/stop")
def api_ticket_run_stop(pid: str, tid: str):
    try:
        payload = _svc().run_stop(pid, tid, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **_tr_payload(payload)})


@bp.post("/api/projects/<pid>/tickets/<tid>/checks/rerun")
def api_ticket_check_rerun(pid: str, tid: str):
    """只重跑一条门禁检查，结果回写到这一轮的门禁表。"""
    body = request.get_json(silent=True) or {}
    try:
        payload = _svc().rerun_check(pid, tid, str(body.get("check") or ""),
                                     _attempt_arg(), actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **_tr_payload(payload)})


@bp.post("/api/detect-workspaces")
def api_detect_workspaces():
    """读仓库认出工程清单，建项目时先看一眼再保存。"""
    body = request.get_json(silent=True) or {}
    try:
        payload = _svc().detect_workspaces(str(body.get("repo") or ""))
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


def _attempt_arg() -> int:
    raw = str(request.args.get("attempt") or "").strip()
    try:
        return max(0, int(raw)) if raw else 0
    except ValueError:
        return 0


@bp.get("/api/trash")
def api_trash_list():
    """回收站列表：删错了从这儿看还有没有救。"""
    try:
        items = _svc().store.list_trash()
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "items": items}))


@bp.post("/api/trash/<token>/restore")
def api_trash_restore(token: str):
    try:
        meta = _svc().restore_trash(token, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "restored": meta}))


@bp.patch("/api/projects/<pid>/tickets/<tid>")
@bp.put("/api/projects/<pid>/tickets/<tid>")
def api_update_ticket(pid: str, tid: str):
    try:
        ticket = _svc().update_ticket(pid, tid, request.get_json(silent=True) or {},
                                      actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "ticket": ticket}))


@bp.delete("/api/projects/<pid>/tickets/<tid>")
def api_delete_ticket(pid: str, tid: str):
    try:
        res = _svc().delete_ticket(pid, tid, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **res}))


@bp.get("/api/projects/<pid>/tickets/<tid>/attachments")
def api_ticket_attachments(pid: str, tid: str):
    """这条工单带了哪些资料（落在工单目录，不进仓库）。"""
    try:
        payload = _svc().ticket_attachments(pid, tid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **payload}))


@bp.post("/api/projects/<pid>/tickets/<tid>/attachments")
def api_ticket_attachments_add(pid: str, tid: str):
    # 全局 1 MB 上限是给 JSON 接口的硬闸门，附件按自己的口径单独放宽
    from .. import attachments as _att
    request.max_content_length = _att.MAX_TOTAL_BYTES + (1 << 20)
    request.max_form_memory_size = _att.MAX_TOTAL_BYTES + (1 << 20)
    uploads = [f for f in request.files.getlist("files") if f and f.filename]
    try:
        payload = _svc().add_ticket_attachments(pid, tid, uploads, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **payload}))


@bp.post("/api/projects/<pid>/tickets/<tid>/attachments/delete")
def api_ticket_attachment_delete(pid: str, tid: str):
    body = request.get_json(silent=True) or {}
    try:
        payload = _svc().remove_ticket_attachment(pid, tid, str(body.get("name") or ""),
                                                 actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **payload}))


@bp.get("/api/projects/<pid>/tickets/<tid>/attachments/<path:fname>")
def api_ticket_attachment_file(pid: str, tid: str, fname: str):
    """直接下载/预览一个附件。"""
    from flask import send_file
    try:
        svc = _svc()
        svc.ticket_attachments(pid, tid)        # 顺带校验工单存在
        folder = svc.store.attach_dir(pid, tid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    from ..attachments import is_partial, safe_file_name
    name = safe_file_name(fname)
    path = folder / name if name else None
    if not path or is_partial(name) or not path.is_file():
        return jsonify({"ok": False, "code": "attach_missing",
                        "error": "附件不在了", "hint": "刷新列表后再看"}), 404
    return send_file(path, as_attachment=False, download_name=name)


@bp.post("/api/projects/<pid>/tickets/<tid>/attempts")
def api_attempt(pid: str, tid: str):
    try:
        payload = _svc().start_attempt(pid, tid, request.get_json(silent=True) or {}, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **payload}))


@bp.get("/api/projects/<pid>/tickets/<tid>/precheck")
def api_precheck(pid: str, tid: str):
    try:
        rows = _svc().prechecks(pid, tid, _actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    rows = msg_en.precheck_rows(rows) if _en() else rows
    return jsonify(_tr_payload({"ok": True, "prechecks": rows, "actor": _actor()}))


@bp.post("/api/projects/<pid>/tickets/<tid>/review")
def api_human_review(pid: str, tid: str):
    payload = request.get_json(silent=True) or {}
    try:
        ticket = _svc().human_review(pid, tid, payload.get("decision") or "",
                                     payload.get("note") or "", actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "ticket": ticket}))


@bp.post("/api/projects/<pid>/tickets/<tid>/stage")
def api_stage_gate(pid: str, tid: str):
    payload = request.get_json(silent=True) or {}
    try:
        result = _svc().stage_gate(pid, tid, payload.get("action") or "",
                                   payload.get("note") or "", actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


@bp.patch("/api/projects/<pid>/tickets/<tid>/test-cases")
def api_save_test_cases(pid: str, tid: str):
    """人工修改测试用例内容（等复核时、或复核通过还没开跑时）。"""
    payload = request.get_json(silent=True) or {}
    try:
        result = _svc().save_test_cases(pid, tid, payload, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


@bp.post("/api/projects/<pid>/tickets/<tid>/notes")
def api_add_note(pid: str, tid: str):
    """人工补一条需求点；awaiting_gate 时补了就自动重跑这一阶段。"""
    payload = request.get_json(silent=True) or {}
    try:
        result = _svc().add_note(pid, tid, payload, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


@bp.get("/api/assistant/prompts")
def api_assistant_prompts():
    """首页对话框的快捷提示词：每条都对应一个真能执行的动作。"""
    from .assistant import prompt_templates
    rows = prompt_templates()
    if _en():
        rows = [{"label": msg_en.to_en(r.get("label")), "text": msg_en.to_en(r.get("text"))}
                for r in rows]
    return jsonify(_tr_payload({"ok": True, "prompts": rows}))


@bp.post("/api/assistant")
def api_assistant():
    """一句话操作：交给 Agent 理解，再由后端按白名单执行。

    payload.agent 指定用哪个 Agent 理解："" 表示不用 Agent、只按关键词识别；
    不传则沿用老行为（有 chat-agent 就用它，否则用默认 Agent）。
    """
    import os

    from .assistant import handle
    payload = request.get_json(silent=True) or {}
    # AUTOLOOP_ASSISTANT_RULES=1 时强制走关键词识别（排查用）
    env_rules = os.environ.get("AUTOLOOP_ASSISTANT_RULES", "") in {"1", "true", "yes"}
    picked = payload.get("agent", None)
    if picked is None:
        use_agent, agent = (not env_rules), ""
    else:
        picked = str(picked).strip()
        use_agent = bool(picked) and not env_rules
        agent = picked
    try:
        result = handle(_svc(), payload.get("text") or "",
                        payload.get("project") or "", actor=_actor(),
                        use_agent=use_agent, ticket_id=payload.get("ticket") or "",
                        agent=agent, scope=str(payload.get("chat") or ""),
                        actors=_actors())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


# ---------------- 会话记忆 ----------------
# 聊天记录单独一个 sqlite（home/chat.sqlite3）：它跟工单事实没有一致性要求，
# 混进 facts 只会让重放变慢；但关掉页面再回来，人说的话必须还在。
def _quote_meta(raw, store=None, cid: str = "") -> dict | None:
    """「引用某条消息」：只留画得出来的三样——哪条、谁说的、说了什么。

    整段正文不复制进来（正文在库里已经有），只留一小截给人看。前端传的 id 可能是
    别人会话里的编号，所以给了 store 就核对一下这条到底在不在同一段会话里，
    不在就退回「只记文字不记 id」，别让页面点过去跳到别人的消息上。
    """
    if not isinstance(raw, dict):
        return None
    try:
        mid = int(raw.get("id") or 0)
    except (TypeError, ValueError):
        mid = 0
    source = None
    if store is not None and mid:
        source = store.message(cid, mid)
        if not source:
            mid = 0
    text = " ".join(str(raw.get("text") or "").split())
    if not text and source:
        text = " ".join(str(source.get("content") or "").split())
    if not text and not mid:
        return None
    if not text:
        return None
    return {"id": mid, "by": " ".join(str(raw.get("by") or "").split())[:40],
            "text": text[:160]}


def _quotes_meta(raw, store=None, cid: str = "", limit: int = 6) -> list[dict]:
    """一次引用多条消息：前端可以传一条（对象）也可以传一组（数组）。

    只留画得出来的三样——哪条、谁说的、说了什么；一条都没有就返回空列表。
    上限 6 条：再多就不是「我说的是哪几句」，而是把半段会话塞进一句提问里。
    """
    items = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
    out: list[dict] = []
    seen: set = set()
    for item in items:
        one = _quote_meta(item, store, cid)
        if not one:
            continue
        key = (one.get("id") or 0, one.get("text") or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(one)
        if len(out) >= limit:
            break
    return out


def _meta_with(images: list | None = None, quote: dict | None = None,
               quotes: list | None = None) -> str:
    """消息 meta：图和引用都塞在这一个 JSON 里，老页面读到不认识的键会自己忽略。

    一条引用仍写成 quote（老消息、老页面照旧读得懂），多条才写 quotes。
    """
    box: dict = {}
    if images:
        box["images"] = images
    if quotes and len(quotes) > 1:
        box["quotes"] = list(quotes)
    elif quote:
        box["quote"] = quote
    return json.dumps(box, ensure_ascii=False) if box else ""


def _reply_meta(chats, cid: str, mid: int = 0, quote: dict | None = None) -> dict | None:
    """这条回答「冲着哪句话去的」：记下 id、谁问的、问的原话。

    多人挤在同一段会话里，光看回答根本分不清在答谁——文字里没有名字，时间顺序也
    可能被打断。所以不靠模型自己在正文里写 @，由系统在落库时把「谁问的、问的哪句」
    记下来：模型可以忘，记录不会。优先认这一轮实际落库的那条 user 消息；没有（编辑
    重发这类不重复落库的路径）就认用户手动引用的那条；再没有就取会话里最后一句人话。
    """
    source = None
    try:
        if mid:
            source = chats.message(cid, int(mid))
        if not source and quote and quote.get("id"):
            source = chats.message(cid, int(quote["id"]))
        if not source:
            for row in reversed(chats.messages(cid, limit=20)):
                if row.get("role") == "user":
                    source = row
                    break
    except Exception:  # noqa: BLE001 - 标不上发言人也不该让这句回答存不下来
        return None
    if not source:
        return None
    text = " ".join(str(source.get("content") or "").split())
    if not text:
        text = " ".join(str((quote or {}).get("text") or "").split())
    if not text:
        return None
    out = {"id": int(source.get("id") or 0),
           "by": str(source.get("by") or (quote or {}).get("by") or "").strip()[:40],
           "text": text[:160], "auto": True}
    return out if (out["id"] or out["by"]) else None


def _chats() -> ChatStore:
    key = "factory_chats"
    if key not in current_app.extensions:
        current_app.extensions[key] = ChatStore(home_dir() / "chat.sqlite3")
    return current_app.extensions[key]


def _check_notify_chat(body: dict) -> None:
    """项目上配的通知会话得真的存在，否则配完了永远推不出去，还要人去猜。"""
    if not isinstance(body, dict) or "notifyChat" not in body:
        return
    cid = str(body.get("notifyChat") or "").strip()
    if cid and not _chats().exists(cid):
        raise FactoryError("notify_chat_missing", f"会话「{cid}」不存在",
                           "从会话列表里重新选一个，或留空表示不推送", 400)


def _attention_push(pid: str) -> dict:
    """把「待你处理」里还没提醒过的推到项目配的会话；都提醒过就什么都不做。

    只推新的（账本里没指纹的），否则每扫一次就刷一遍墙，人很快就学会无视这个会话。
    """
    svc = _svc()
    project = svc.get_project(pid)
    cid = str(project.get("notifyChat") or "").strip()
    if not cid:
        raise FactoryError("notify_chat_empty", "这个项目还没选「待处理通知到哪个会话」",
                           "在项目设置里选一个会话，再来推", 400)
    chats = _chats()
    if not chats.exists(cid):
        raise FactoryError("notify_chat_missing", f"项目配的会话「{cid}」已经不在了",
                           "重新选一个会话，或把通知会话清空", 400)
    fresh, all_items = attention.pending(svc.store, pid)
    if not fresh:
        return {"pushed": 0, "total": len(all_items), "chat": cid,
                "reason": "没有新的待处理项"}
    text = attention.render(project, fresh, len(all_items))
    meta = chats.dumps_meta({"attention": {"project": pid, "n": len(fresh)}})
    saved = chats.append(cid, "bot", text, meta, by="attention")
    attention.mark_pushed(svc.store, pid, fresh)
    log_info("factory", "待处理已推送", project=pid, chat=cid, n=len(fresh))
    return {"pushed": len(fresh), "total": len(all_items), "chat": cid,
            "messageId": saved.get("id")}


_ATTENTION_TICKER: dict = {}


def _attention_tick_all() -> None:
    """给每个配了通知会话的项目推一次；单个项目出错不能挡住别的项目。"""
    svc = _svc()
    for project in svc.list_projects():
        if not str(project.get("notifyChat") or "").strip():
            continue
        try:
            _attention_push(str(project.get("id") or ""))
        except Exception:  # noqa: BLE001
            current_app.logger.exception("待处理推送失败 project=%s", project.get("id"))


def start_attention_ticker(app, interval: float = 60.0) -> None:
    """起一个守护线程，定期把「待你处理」推到项目配的会话。

    为什么不挂钩子：钩子只覆盖「这一轮跑完」这一个时刻。人手动点暂停造成的
    ``held``、服务重启后遗留的 ``ready_to_merge``、跨进程改过状态的工单，都不经过
    任何 hook。按时扫状态是唯一不漏的口径，重复由指纹账本挡。
    """
    if _ATTENTION_TICKER.get("thread"):
        return

    def loop():
        while True:
            time.sleep(interval)
            try:
                with app.app_context():
                    _attention_tick_all()
            except Exception:  # noqa: BLE001 - 后台线程不能因为一次失败就退出
                try:
                    app.logger.exception("待处理推送巡检异常")
                except Exception:  # noqa: BLE001
                    pass

    thread = threading.Thread(target=loop, name="attention-ticker", daemon=True)
    _ATTENTION_TICKER["thread"] = thread
    thread.start()


def _chatdocs():
    """会话附件：无状态模块，目录按会话 id 现算，不用挂扩展。"""
    from . import chatdocs
    return chatdocs


@bp.get("/api/chats")
def api_chats():
    """会话列表：默认只给活跃的最近 50 段。

    q=关键词 时标题和正文一起搜，归档的也算（搜历史时不该被归档挡住）；
    project=xxx 只看绑在这个项目上的；archived=1 只看归档的、archived=0 只看活跃的。
    counts 一直带回来：侧栏「已归档 · N」不用再发一次请求。
    """
    chats = _chats()
    q = str(request.args.get("q") or "").strip()
    project = request.args.get("project")
    if project is not None:
        project = str(project)
    raw_arc = str(request.args.get("archived") or "").strip().lower()
    if raw_arc in ("", "all"):
        # 搜索时两边都要看；不搜索时默认只看活跃的，归档的靠 archived=1 单独取
        archived = None if q else False
    else:
        archived = raw_arc not in ("0", "false", "no")
    names = _actors()
    rows = chats.list(actors=names, q=q, project=project, archived=archived,
                      limit=80 if q else 50)
    # 开着只读分享的会话在列表里留个记号：不然「分享过哪段」只能一段段点开看
    shared = chats.shared_map()
    for c in rows:
        c["share"] = bool(shared.get(str(c.get("id") or "")))
    return jsonify(_tr_payload({"ok": True, "chats": rows, "q": q,
                                "counts": chats.counts(actors=names)}))


@bp.get("/api/search")
def api_search():
    """一次搜索跨五类东西：会话 / 工单 / 目标 / 自动化 / 交付物。

    scope 空＝全找。命中片段在服务端截好（带前后文），高亮留给前端按同一个词再包。
    """
    from . import search

    q = str(request.args.get("q") or "")
    scope = str(request.args.get("scope") or "")
    try:
        data = search.run(_svc(), _chats(), q, scope)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **data}))


@bp.post("/api/chats/<cid>/archive")
def api_chat_archive(cid: str):
    """归档＝从活动列表收起来，还能搜到、点开看。on=false 是移回列表。"""
    payload = request.get_json(silent=True) or {}
    chats = _chats()
    if not chats.exists(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能已被删掉", 404))
    on = bool(payload.get("on", True))
    chats.set_archived(cid, on)
    return jsonify(_tr_payload({"ok": True, "archived": on, "chat": chats.get(cid),
                                "counts": chats.counts(actors=_actors())}))


def _chat_share_state(cid: str) -> dict:
    """这段会话的只读分享状态：开没开、链接是什么、别人现在能不能连到本机。

    跟工单分享的区别：工单分享在只听本机时干脆不给链接（拿到也打不开）；
    会话分享把链接照样给出来，同时用 loopback 标一句「现在别人打不开」，
    否则人点「复制链接」什么也没复制到，不知道是没开还是没网。
    """
    info = _chats().share(cid)
    state = _lan_state()
    url = ""
    if info["on"]:
        base = ""
        fn = current_app.extensions.get("al_link_base")
        if callable(fn):
            try:
                base = str(fn() or "").rstrip("/")
            except Exception:             # 算地址失败就退回当前请求的 host
                base = ""
        base = base or request.host_url.rstrip("/")
        url = f"{base}/s/c/{info['slug']}"
    return {"on": bool(info["on"]), "slug": info["slug"], "at": info["at"],
            "url": url, "loopback": state["loopback"], "lan": state["lan"],
            "port": state["port"]}


@bp.get("/api/chats/<cid>/share")
def api_chat_share_get(cid: str):
    """这段会话分享出去没有。列表项右侧那个小链接图标靠它。"""
    if not _chat_visible(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能已被删掉", 404))
    return jsonify(_tr_payload({"ok": True, **_chat_share_state(cid)}))


@bp.post("/api/chats/<cid>/share")
def api_chat_share_on(cid: str):
    """开通只读分享（或取回已有的那条链接）。点两次不会换链接。"""
    if not _chat_visible(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能已被删掉", 404))
    chats = _chats()
    chats.share_on(cid, secrets.token_urlsafe(9))
    state = _chat_share_state(cid)
    log_info("factory", "生成了会话分享链接", chat=str(cid), url=state.get("url", ""))
    return jsonify(_tr_payload({"ok": True, **state}))


@bp.delete("/api/chats/<cid>/share")
def api_chat_share_off(cid: str):
    """撤下分享：旧链接立刻 404。"""
    if not _chat_visible(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能已被删掉", 404))
    _chats().share_off(cid)
    return jsonify(_tr_payload({"ok": True, "on": False, "url": "", "slug": "", "at": ""}))


@bp.post("/api/chats/<cid>/share-slice")
def api_chat_share_slice(cid: str):
    """只分享选中的那几条：给「把这几句发给他看」，不是整段会话。

    每次都新建一条链接（不复用）：摘录是临时的一次性东西，选的内容不同就该是
    不同的地址；同一个地址第二次选的内容不一样，收到链接的人会看到和上次不一样的东西。
    """
    if not _chat_visible(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能已被删掉", 404))
    payload = request.get_json(silent=True) or {}
    raw = payload.get("ids") or []
    if not isinstance(raw, list) or not raw:
        return _error(FactoryError("slice_empty", "没选中任何一条", "先勾选几条再分享", 400))
    chats = _chats()
    # 只认这段会话里真有的 id：别人会话的编号、删掉的那条，一律跳过
    have = {int(m.get("id") or 0) for m in (chats.messages(cid) or [])}
    ids = [int(x) for x in raw if str(x).isdigit() and int(x) in have]
    if not ids:
        return _error(FactoryError("slice_empty", "选中的这几条已经不在了",
                                   "刷新一下会话再选", 404))
    slug = secrets.token_urlsafe(9)
    chats.share_slice(cid, ids, slug)
    # 地址算法跟整段分享完全一致：本机只监听时退回当前 host，别给一个打不开的域名
    base = ""
    fn = current_app.extensions.get("al_link_base")
    if callable(fn):
        try:
            base = str(fn() or "").rstrip("/")
        except Exception:
            base = ""
    base = base or request.host_url.rstrip("/")
    url = f"{base}/s/m/{slug}"
    log_info("factory", "生成了会话摘录分享链接", chat=str(cid), n=len(ids), url=url)
    return jsonify(_tr_payload({"ok": True, "slug": slug, "url": url,
                                "count": len(ids), "ids": ids}))


@bp.post("/api/chats")
def api_chat_create():
    payload = request.get_json(silent=True) or {}
    # parent：从某段会话里「发起子会话」时带上它。只认自己看得见的那段，
    # 否则等于让人靠 id 挂到别人的会话底下。
    parent = str(payload.get("parent") or "").strip()
    if parent and not _chat_visible(parent):
        parent = ""
    chat = _chats().create(title=str(payload.get("title") or ""),
                           agent=str(payload.get("agent") or ""), actor=_actor(),
                           project=str(payload.get("project") or ""),
                           goal_id=str(payload.get("goal") or ""), parent=parent)
    if parent:
        # 子会话第一次打开就能看见「我是从哪段来的」：标题里带上父会话的标题，
        # 列表里也能一眼分出这是分支出来的活。
        par = _chats().get(parent) or {}
        chat["parentTitle"] = str(par.get("title") or "")
        ptitle = chat["parentTitle"]
        if not str(payload.get("title") or "").strip():
            sub = (f"子会话 · {ptitle}" if not _en() else f"Sub-chat · {ptitle}")[:60]
            _chats().rename(chat["id"], sub)
            chat["title"] = sub
    return jsonify(_tr_payload({"ok": True, "chat": chat}))


@bp.post("/api/chats/<cid>/messages")
def api_chat_message(cid: str):
    """在会话里说一句，只落库、不叫 Agent。

    真实团队里大部分话是人和人说的：通知一声、补个背景、@某个同事。以前每句都进
    Agent，一段会话就成了「人机对讲」，人跟人说话还得对着一个机器讲。这里只管存，
    @Agent 的那句才走 /api/assistant/stream；存下来的内容仍是后续上下文的一部分
    （history 会带上，人多时连发言人一起带上）。
    """
    chats = _chats()
    if not chats.exists(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "刷新一下列表再进来", 404))
    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text") or "").strip()
    shots: list[dict] = []
    for item in (payload.get("images") or [])[:6]:
        if not isinstance(item, dict):
            continue
        try:
            shots.append(attachments.save_chat_image(
                cid, str(item.get("data") or ""), str(item.get("name") or "")))
        except (ValueError, OSError) as exc:
            return _error(FactoryError("bad_image", f"这张图没存下：{exc}",
                                       "支持 PNG / JPG / WebP / GIF / BMP，单张别超 20MB", 400))
    if not text and not shots:
        return _error(FactoryError("empty_message", "这句话是空的", "写点内容再发", 400))
    if not text:
        text = (f"（发了 {len(shots)} 张图，没写字）" if not _en()
                else f"(sent {len(shots)} image(s), no text)")
    quotes = _quotes_meta(payload.get("quotes") if payload.get("quotes") is not None
                          else payload.get("quote"), chats, cid)
    meta = _meta_with(([{"name": s["name"], "url": s["url"]} for s in shots] or None),
                      quotes[0] if quotes else None, quotes)
    # 气泡上挂的名字跟工单提单人、审计操作人同一个来源：有令牌就是令牌持有人，
    # 没令牌才轮到 IP 昵称。会话里谁说的，和「这单谁提的」对得上，事后才追得回人。
    row = chats.append(cid, "user", text, meta, by=_actor())
    return jsonify(_tr_payload({"ok": True, "id": row.get("id"), "ts": row.get("ts"),
                                "by": row.get("by")}))


@bp.get("/api/chats/<cid>")
def api_chat_get(cid: str):
    chats = _chats()
    chat = chats.get(cid)
    if not chat:
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能是换了机器或已被删掉", 404))
    # 上次走开超过半小时，这一段就算结束了：打开时顺手在后台把其中的稳定事实
    # 沉淀成长期记忆（抽完把水位推到最新一条，不会重复抽）。
    try:
        recall.kick_if_idle(_svc(), chats, cid)
    except Exception:  # noqa: BLE001
        pass
    return jsonify(_tr_payload({"ok": True, "chat": chat, "messages": chats.messages(cid),
                                "goal": _goal_card(chat.get("goal_id")),
                                "live": live.get(cid), "me": _who()}))


@bp.get("/api/projects/<pid>/tickets/<tid>/timeline")
def api_ticket_timeline(pid: str, tid: str):
    """这批改动碰的路径近 N 天发生过什么、上一个稳定版本是哪个。

    合并前和事故时是同一个接口：不传 window 就按路径是不是契约层自动定，
    传了 7/30/90/all 就按传的来（人临时想往回翻）。
    """
    try:
        attempt = max(0, int(request.args.get("attempt") or 0))
    except (TypeError, ValueError):
        attempt = 0
    raw = str(request.args.get("paths") or "").strip()
    paths = [p for p in re.split(r"[,\n;]+", raw) if p.strip()] if raw else []
    # 冷启要扫一遍 git 历史，十几秒；页面不等它，先回 pending，前端隔几秒再问一次。
    # 传 wait=1 就同步等（CLI、调试用）。
    wait = 45 if str(request.args.get("wait") or "") in {"1", "true"} else 0
    state = _svc().timeline_state(pid, tid, attempt=attempt,
                                  window=str(request.args.get("window") or ""),
                                  paths=paths, wait=wait)
    if state.get("pending"):
        return jsonify(_tr_payload({"ok": True, "pending": True, "text": state.get("text") or ""}))
    res = state.get("result") or {}
    if not res.get("ok") and state.get("text"):
        res = dict(res, text=state["text"])
    return jsonify(_tr_payload(res))


@bp.get("/api/chats/<cid>/peek")
def api_chat_peek(cid: str):
    """按需拉一眼某段会话的最近几条：给「引用了一段会话、想展开看看」用。

    引用卡默认只显示标题/条数/时间，正文一律走这里现拉、现算——
    不做定时轮询、不做自动跟随，谁想看谁点一下（刷新按钮也是打这个接口）。
    """
    row = _chat_visible(cid)
    if not row:
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能已被删掉或不在你名下", 404))
    try:
        limit = max(1, min(int(request.args.get("limit") or 20), 50))
    except (TypeError, ValueError):
        limit = 20
    rows = _chats().messages(cid, limit=limit) or []
    out = []
    for m in rows[-limit:]:
        # meta 一并带回去：引用来的这段里同样可能有「回复某条」、知识来源、附件图。
        # 不带的话，展开看到的就只剩光秃秃的一句话，跟原会话长得不一样。
        out.append({"id": int(m.get("id") or 0),
                    "role": str(m.get("role") or ""),
                    "text": str(m.get("content") or "")[:1200],
                    "meta": str(m.get("meta") or "")[:4000],
                    "by": str(m.get("by") or ""),
                    "at": str(m.get("ts") or "")})
    return jsonify(_tr_payload({"ok": True, "chat": str(cid),
                                # at 是「这一眼是什么时候看到的」，卡片上要标出来：
                                # 内容是快照，不是实时跟随
                                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "title": str(row.get("title") or ""),
                                "count": int(row.get("count") or 0),
                                "updated": str(row.get("updated") or ""),
                                "messages": out}))


def _goal_card(goal_id: str) -> dict | None:
    """把目标压成会话顶部那一行要的东西；取不到就当没钉。

    只读 goal.json，不跑 metric 取数：开会话时顺手打一次指标接口，等于每进一次页面
    就多一轮外部请求，而且指标可能几十秒不回。顶部只放「钉的是哪件事、现在什么状态」。
    """
    gid = str(goal_id or "").strip()
    if not gid:
        return None
    try:
        from autoloop.goal_v3.store import GoalStore
        goal = GoalStore(Path(current_app.config.get("GOAL_V3_HOME") or (home_dir() / "goal_v3"))).load(gid)
    except (OSError, ValueError, ImportError):
        goal = None
    if not goal:
        return None
    checks = goal.get("checks") if isinstance(goal.get("checks"), list) else []
    return {"id": str(goal.get("id") or gid), "title": str(goal.get("title") or ""),
            "outcome": str(goal.get("outcome") or ""), "status": str(goal.get("status") or ""),
            "checks": len(checks)}


@bp.get("/api/chats/<cid>/goal")
def api_chat_goal_get(cid: str):
    chat = _chats().get(cid)
    if not chat:
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能是换了机器或已被删掉", 404))
    gid = str(chat.get("goal_id") or "")
    return jsonify(_tr_payload({"ok": True, "goal_id": gid, "goal": _goal_card(gid)}))


@bp.post("/api/chats/<cid>/goal")
def api_chat_goal_set(cid: str):
    """钉 / 取消钉：{goal_id: "..."}，空串就是取消。"""
    chats = _chats()
    if not chats.get(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能是换了机器或已被删掉", 404))
    payload = request.get_json(silent=True) or {}
    gid = str(payload.get("goal_id") or "").strip()
    if gid and _goal_card(gid) is None:
        return _error(FactoryError("goal_unknown", "没有这个目标", "可能已被删掉，刷新一下目标列表", 404))
    chats.set_goal(cid, gid)
    return jsonify(_tr_payload({"ok": True, "goal_id": gid, "goal": _goal_card(gid)}))


@bp.get("/api/chats/<cid>/subs")
def api_chat_subs_get(cid: str):
    """这段会话订阅了哪几条自动化任务，以及能订的都有哪些。

    「能订的」＝ rules.json 里所有规则（停用的也列出来，但前端灰掉）：
    一条规则自己挂的归属会话是 notifyChat，那是任务归属；
    订阅是别的会话说「这条有动静我也想看见」，两边互不影响。
    """
    chats = _chats()
    if not chats.get(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能是换了机器或已被删掉", 404))
    mine = chats.subs(cid)
    rules = []
    try:
        for r in load_rules(home_dir() / "rules.json"):
            rules.append({"name": r.name,
                          "enabled": bool(getattr(r, "enabled", True)),
                          "notify_chat": str(getattr(r, "notify_chat", "") or "")})
    except Exception as exc:  # noqa: BLE001
        return _error(FactoryError("rules_unreadable", "读不到任务列表", str(exc)[:200], 500))
    return jsonify(_tr_payload({"ok": True, "subs": mine, "rules": rules}))


@bp.post("/api/chats/<cid>/subs")
def api_chat_subs_set(cid: str):
    """整组覆盖订阅：{rules: ["规则名", ...]}。

    只收当前真实存在的规则名（防止把已删除的规则写进来，那会永远收不到通知）；
    返回落库后的实际订阅，前端直接用它刷新，不用自己猜。
    """
    chats = _chats()
    if not chats.get(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能是换了机器或已被删掉", 404))
    payload = request.get_json(silent=True) or {}
    raw = payload.get("rules")
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        return _error(FactoryError("subs_bad", "订阅列表格式不对", "应该是一组规则名", 400))
    try:
        known = {r.name for r in load_rules(home_dir() / "rules.json")}
    except Exception as exc:  # noqa: BLE001
        return _error(FactoryError("rules_unreadable", "读不到任务列表", str(exc)[:200], 500))
    wanted = []
    dropped = []
    for name in raw:
        name = str(name or "").strip()
        if not name:
            continue
        if name in known:
            if name not in wanted:
                wanted.append(name)
        else:
            dropped.append(name)
    got = chats.set_subs(cid, wanted)
    return jsonify(_tr_payload({"ok": True, "subs": got, "dropped": dropped}))


@bp.post("/api/chats/<cid>/close")
def api_chat_close(cid: str):
    """手动「结束这一段」：不等 30 分钟，立刻抽一遍。"""
    chats = _chats()
    chat = chats.get(cid)
    if not chat:
        return _error(FactoryError("chat_unknown", "没有这段会话", "", 404))
    try:
        out = recall.extract(_svc(), chats, cid, agent=str(chat.get("agent") or ""),
                             pid=str(chat.get("project") or ""),
                             actor=str(chat.get("actor") or "local"), force=True)
    except Exception as exc:  # noqa: BLE001
        return _error(FactoryError("recall_failed", "这段没能抽成记忆",
                                   str(exc)[:200], 500))
    return jsonify(_tr_payload({"ok": bool(out.get("ok")), "items": out.get("items") or [],
                                "dropped": out.get("dropped") or [],
                                "skipped": out.get("skipped") or "",
                                "error": out.get("error") or ""}))


@bp.get("/api/chats/<cid>/recall")
def api_chat_recall_info(cid: str):
    """上次沉淀的结果：记了哪几条、哪条为什么没收（给记忆抽屉最后那行用）。"""
    chats = _chats()
    if not chats.get(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "", 404))
    return jsonify(_tr_payload({"ok": True, "info": chats.recall_info(cid)}))


@bp.get("/api/chats/<cid>/sync")
def api_chat_sync(cid: str):
    """增量同步：别人说的话、正在跑的那一轮进度。

    多人挤在同一段会话里时，页面靠它补齐自己没看到的部分；切走再回来也靠它
    把后台还在生成的回答接上——所以 live 里带的是已经生成的那段正文。
    """
    chats = _chats()
    if not chats.exists(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "", 404))
    try:
        after = int(request.args.get("after") or 0)
    except (TypeError, ValueError):
        after = 0
    rows = chats.messages(cid, after=after) if after > 0 else []
    return jsonify(_tr_payload({"ok": True, "messages": rows,
                                "last": chats.last_id(cid),
                                "live": live.get(cid)}))


@bp.get("/api/me")
def api_me():
    """我是谁：默认拿 IP 当昵称，允许自己起名和写备注（只影响显示）。"""
    return jsonify(_tr_payload({"ok": True, "me": _who()}))


@bp.post("/api/me")
@bp.put("/api/me")
def api_me_save():
    payload = request.get_json(silent=True) or {}
    try:
        rec = _identities().set(_ip(), alias=payload.get("alias"),
                                note=payload.get("note"))
    except ValueError as exc:
        return _error(FactoryError("no_ip", str(exc), "在浏览器里改名即可", 400))
    rec["ip"] = _ip()
    return jsonify(_tr_payload({"ok": True, "me": rec}))


@bp.patch("/api/chats/<cid>")
def api_chat_rename(cid: str):
    """改标题，或改这段会话的工作目录（project：工厂项目 id，空＝不绑定）。"""
    payload = request.get_json(silent=True) or {}
    chats = _chats()
    if not chats.exists(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "", 404))
    ok = True
    if "title" in payload:
        ok = chats.rename(cid, str(payload.get("title") or ""))
    if "project" in payload:
        ok = chats.set_project(cid, str(payload.get("project") or "")) and ok
    if not ok:
        return _error(FactoryError("chat_unknown", "没有这段会话", "", 404))
    return jsonify(_tr_payload({"ok": True, "chat": chats.get(cid)}))


@bp.delete("/api/chats/<cid>")
def api_chat_delete(cid: str):
    """会话不再支持删除，只能归档。

    多人共用一台机器时，「删除」删掉的是所有人能翻到的那份历史，而且不可逆；
    一个手滑就没了，还没法追。想让它从列表里消失用归档就够了——归档随时能移回来。
    接口留着只是为了给旧页面/旧脚本一句人话，不是留着让人删。
    """
    if not _chat_visible(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "", 404))
    log_info("factory", "有人尝试删除会话，已拦下", cid=cid)
    return _error(FactoryError(
        "chat_no_delete",
        "会话不能删",
        "不想看到它就归档，归档随时能移回列表",
        403,
    ))


@bp.get("/api/chat-files/<cid>/<path:name>")
def api_chat_file(cid: str, name: str):
    """会话里贴过的图片：原图回给页面 <img> 用（路径越界一律当没有）。"""
    target = attachments.chat_image_path(cid, name)
    if not target:
        return _error(FactoryError("file_unknown", "没有这张图片", "刷新一下页面再点", 404))
    resp = send_file(str(target), conditional=True)
    # 文件名带随机串、内容不会再变：让浏览器放心缓存
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@bp.get("/api/chats/<cid>/docs")
def api_chat_docs_list(cid: str):
    """这个会话传过哪些文件。md 是派生文件，跟原件分开列。"""
    try:
        files = _chatdocs().listing(cid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "files": files,
                                "dir": str(_chatdocs().folder(cid))}))


@bp.post("/api/chats/<cid>/docs")
def api_chat_docs_upload(cid: str):
    """上传附件：落会话目录，Office 文档顺手转 md。转不出来不影响原件。"""
    from .. import attachments as _att
    request.max_content_length = _att.MAX_TOTAL_BYTES + (1 << 20)
    request.max_form_memory_size = _att.MAX_TOTAL_BYTES + (1 << 20)
    uploads = [f for f in request.files.getlist("files") if f and f.filename]
    if not uploads:
        return _error(FactoryError("no_files", "没有选到文件", "重新选一次", 400))
    try:
        got = _chatdocs().save(cid, uploads)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **got}))


@bp.get("/api/chats/<cid>/docs/<path:name>/text")
def api_chat_doc_text(cid: str, name: str):
    """附件正文：能拿到 md 就给 md。页面点附件就是打开这里。"""
    try:
        text = _chatdocs().md_text(cid, name)
    except FileNotFoundError:
        return _error(FactoryError("doc_missing", "这个附件没有可读的正文",
                                   "可能是旧格式没转成 md，下载原件看看", 404))
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "name": name, "text": text}))


@bp.delete("/api/chats/<cid>/docs/<path:name>")
def api_chat_doc_delete(cid: str, name: str):
    try:
        gone = _chatdocs().remove(cid, name)
    except FileNotFoundError:
        return _error(FactoryError("doc_missing", "附件已经不在磁盘上了",
                                   "刷新一下列表", 404))
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "removed": gone}))


@bp.get("/api/chats/<cid>/docs/<path:name>/raw")
def api_chat_doc_raw(cid: str, name: str):
    """下载原件。目录由服务端自己算，前端不用猜会话目录名。"""
    from flask import send_file
    try:
        target = _chatdocs().raw_path(cid, name)
    except FileNotFoundError:
        return _error(FactoryError("doc_missing", "这个附件不在磁盘上了",
                                   "刷新一下列表", 404))
    return send_file(str(target), as_attachment=True, download_name=target.name)


@bp.patch("/api/chats/<cid>/messages/<int:mid>")
def api_chat_message_edit(cid: str, mid: int):
    """改一句已经发出去的话。改完页面会从这句往后重发，历史里不留旧版本。"""
    payload = request.get_json(silent=True) or {}
    content = str(payload.get("content") or "").strip()
    if not content:
        return _error(FactoryError("empty_message", "这句是空的，没改", "", 400))
    row = _chats().update_message(cid, mid, content)
    if not row:
        return _error(FactoryError("message_unknown", "没有这条消息", "刷新一下试试", 404))
    return jsonify(_tr_payload({"ok": True, "message": row}))


@bp.post("/api/chats/<cid>/messages/<int:mid>/pin")
def api_chat_pin(cid: str, mid: int):
    """钉住 / 取消钉住一句话。

    钉住的意思是「这句每轮都必须带给 Agent」，所以它不进历史压缩、也不受
    「只留最近 N 轮」影响：压缩是猜的，钉是人明确说的。
    """
    payload = request.get_json(silent=True) or {}
    on = payload.get("on", True) is not False
    row = _chats().set_pin(cid, mid, on)
    if not row:
        return _error(FactoryError("message_unknown", "没有这条消息", "刷新一下试试", 404))
    return jsonify(_tr_payload({"ok": True, "message": row,
                                "pinned": [p.get("id") for p in _chats().pinned(cid)]}))


@bp.post("/api/chats/<cid>/truncate")
def api_chat_truncate(cid: str):
    """从某条消息往后截断：重新生成回答、编辑后重发都先走这一步。"""
    payload = request.get_json(silent=True) or {}
    try:
        mid = int(payload.get("after") or 0)
    except (TypeError, ValueError):
        mid = 0
    if mid <= 0:
        # after=0 会变成「删掉这段会话的所有消息」，这个动作太容易误伤，直接拒
        return _error(FactoryError("bad_message_id", "after 得是消息 id", "从哪条往后截断，给个正数", 400))
    n = _chats().truncate_after(cid, mid, include=bool(payload.get("include")))
    return jsonify(_tr_payload({"ok": True, "deleted": n}))


_OP_ZH = {
    "projects_list": "查了项目清单",
    "issues_pull": "拉取了 issue",
    "issues_sync": "同步了 issue",
    "status": "查了状态",
    "create": "建了工单",
    "cancel": "撤了工单",
    "run": "发起了执行",
    "pause": "暂停了执行",
    "resume": "继续了执行",
    "note": "记了条备注",
    "rewind": "回退到前一步",
    "merge": "合并了",
    "delete": "删了",
    "approve": "确认了",
    "reject": "驳回了",
    "goal_create": "建了目标",
    "goal_update": "改了目标",
    "goal_delete": "删了目标",
    "rule_create": "加了自动化规则",
    "rule_update": "改了自动化规则",
    "rule_delete": "删了自动化规则",
    "todo_add": "记了条待办",
    "todo_list": "看了待办",
    "todo_done": "勾掉了一条待办",
    "todo_del": "删了条待办",
}


def _acts_line(acts):
    out = []
    for a in acts or []:
        op = str((a or {}).get("op") or "")
        name = _OP_ZH.get(op)
        if not name:
            continue
        out.append(name + ("（没成功）" if a.get("ok") is False else ""))
    return "，".join(out)


@bp.post("/api/assistant/stream")
def api_assistant_stream():
    """一句话操作（流式）：SSE 推进度、推回复分片，同时把这段对话记下来。"""
    import os

    from ..agent import AgentCancelled
    from . import assistant as _assistant
    from .assistant import handle, remember_pick

    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text") or "").strip()
    # 这一轮是从哪个 IP 来的：必须在请求里先取好。下面起的是后台线程，
    # 线程里没有 request，回头再调 _ip() 会直接抛（曾经把整条流卡死）
    client_ip = _ip()
    chats = _chats()
    cid = str(payload.get("chat") or "").strip()
    if not (cid and chats.exists(cid)):
        cid = chats.create(agent=str(payload.get("agent") or ""), actor=_actor())["id"]
    # 这段会话把 Agent 的干活目录绑在哪个工厂项目上：页面选了就以页面为准并记下来，
    # 没传就沿用这段会话上次选的（刷新、换人打开都还是同一个目录）。
    if payload.get("project", None) is not None:
        proj = str(payload.get("project") or "")
        chats.set_project(cid, proj)
    else:
        proj = str((chats.get(cid) or {}).get("project") or "")
    # 用户钉住的话：单独取一份交给 Agent，确保每轮都在，不被历史压缩吃掉。
    # 同时从 history 里排掉，免得同一句话在提示词里出现两遍。
    pins = chats.pinned(cid)
    history = chats.history(cid, skip_ids={p.get("id") for p in pins} if pins else None)
    # 粘贴的图片：先落盘再说话。Agent 收不到图（命令行 Agent 的提示词是纯文本），
    # 所以图存成文件，把路径写进这一轮的现场，让它自己去读。
    shots: list[dict] = []
    for item in (payload.get("images") or [])[:6]:
        if not isinstance(item, dict):
            continue
        try:
            shots.append(attachments.save_chat_image(
                cid, str(item.get("data") or ""), str(item.get("name") or "")))
        except ValueError as exc:
            return _error(FactoryError("bad_image", f"这张图没存下：{exc}",
                                       "支持 PNG / JPG / WebP / GIF / BMP，单张别超 20MB", 400))
        except OSError as exc:
            return _error(FactoryError("image_save_failed", f"图片存不下去了：{exc}",
                                       "看一下数据目录是不是写满了、或者没有写权限", 500))
    shot_meta = ([{"name": s["name"], "url": s["url"]} for s in shots] or None)
    # 说话的是谁：名字跟工单提单人同源（有令牌就是令牌持有人），别人在同一段
    # 会话里才分得清谁说的，也才和事后追责的那份名字对得上
    me = _who()
    by_name = _actor()
    # echo=False：这句已经在这段会话里了（编辑后重发、重新生成），别再存一遍
    echo = payload.get("echo", True) is not False
    # 引用消息：界面上是「回这几句」，Agent 那边得看见被引用的原文才知道在说哪句。
    # 支持一次引用多条（多选后一起引用），按原顺序摆在正文前面。
    quotes = _quotes_meta(payload.get("quotes") if payload.get("quotes") is not None
                          else payload.get("quote"), chats, cid)
    quote = quotes[0] if quotes else None
    ask = text if not quotes else (
        "".join(f"（引用{q['by'] or '上一条'}：{q['text']}）\n" for q in quotes) + text)
    # 每条消息都先检索一次，资料单独交给 handle 垫给 Agent——不拼进这句话里。
    # 拼进 text 的后果是：资料片段里的「待办」「删掉」会被意图识别当成用户说的话，
    # 于是「这张表里有谁」被当成「我要记待办」，秒回一句跟问题无关的帮助文案。
    # 三种情况不检索：这句话命中了工厂动作白名单（要干活）、带着 @ 对象引用（对象就是来源）、只贴了图。
    # 检索没有开关：每句话都查一次。有出处就把片段垫给 Agent、并在回答下标出来；
    # 没出处就明确告诉它「查过了、没有」，让它照答但标明是自己的推断。
    # 曾经做成「只答出处 / 有出处优先 / 不检索」三档，但这不是需要人每次决定的选项——
    # 留一个开关只会让人猜该开还是该关。
    kb_ctx = {"block": "", "cards": [], "worth": False, "miss": True,
              "top": 0.0, "n": 0, "route": "", "alias": []}
    if len(text) >= 4 and not shots:
        try:
            from .assistant import detect as _detect, has_ref as _has_ref
            if not _detect(text) and not _has_ref(text):
                kb_ctx = _kb().look(text, pid=proj)
                _note_kb(kb_ctx, text, cid)
        except Exception:  # noqa: BLE001 - 检索挂了不该让这句话发不出去
            kb_ctx = {"block": "", "cards": [], "worth": False, "miss": True,
                      "top": 0.0, "n": 0, "route": "", "alias": []}
    usermid = 0
    if (text or shots) and echo:
        # 只贴了图没写字也要留一条：否则历史里看不见这句，会话标题也永远是「新会话」
        body_text = text or ((f"（发了 {len(shots)} 张图，没写字）" if not _en()
                              else f"(sent {len(shots)} image(s), no text)") if shots else "")
        meta = _meta_with(shot_meta, quote, quotes)
        usermid = chats.append(cid, "user", body_text, meta, by=by_name).get("id") or 0
    elif history and not echo:
        # 编辑后重发、重新生成：这句已经在库里了，历史里最后一条就是它。
        # 再当「前文」交给 Agent，等于同一句在提示词里出现两遍（【用户原话】一次、
        # 【对话历史】一次），模型会以为人连着说了两遍。
        last = history[-1] if history else {}
        if str(last.get("role") or "") == "user" and \
                " ".join(str(last.get("content") or "").split()) == " ".join(text.split()):
            history = history[:-1]

    actor = _actor()
    # 归属名要在请求线程里算好：下面这段跑在后台线程，那儿没有 request 上下文
    names = _actors()
    env_rules = os.environ.get("AUTOLOOP_ASSISTANT_RULES", "") in {"1", "true", "yes"}
    picked = payload.get("agent", None)
    if picked is None:
        use_agent, agent = (not env_rules), ""
    else:
        picked = str(picked).strip()
        use_agent = bool(picked) and not env_rules
        agent = picked

    q: queue.Queue = queue.Queue()
    app = current_app._get_current_object()
    svc = _svc()
    # 这段会话上一句续到了 Agent 的哪个原生会话：同一个人、同一台 Agent 才继续用。
    # 换了 Agent（甚至是换了个模型）旧会话就是别人说的上下文，宁可重开也别串。
    sess = chats.session(cid)
    if sess["id"] and agent and sess["agent"] and sess["agent"] != agent:
        chats.set_session(cid, "", "")
        sess = {"id": "", "agent": ""}
    # 页面每轮带一个轮次号；点了「终止」就等于把这个号对应的开关举起来
    turn = str(payload.get("turn") or "").strip()
    cancel = threading.Event()
    if turn:
        with _CHAT_LOCK:
            _CHAT_CANCEL[turn] = cancel

    def emit(kind: str, data: dict) -> None:
        item = {"type": kind}
        item.update(data or {})
        if kind == "running":
            # 排到位置、真开始跑了才登记「这一段正在跑」：早登记会把正在跑的那一轮顶掉，
            # 人切走再回来看到的就成了排队中的那条，而不是真在干活的那条
            live.start(cid, turn=turn, by=by_name, ip=client_ip, agent=agent)
        if kind == "stage":
            # 进度也要落到内存里：人切走再回来，得能看见「还在读工单」而不是一片空白
            live.stage(cid, str((data or {}).get("text") or ""))
        q.put(item)

    def drop_turn() -> None:
        _TL.cancel = None
        live.finish(cid)
        if turn:
            with _CHAT_LOCK:
                _CHAT_CANCEL.pop(turn, None)

    def work() -> None:
        # 「这一轮是谁、在哪段会话、从哪个 IP 来的」先挂到线程上下文里：下面几层的
        # 调 Agent 会拿它写审计，一路传参会漏，而且改一次要动六七个签名。
        # 打标签本身绝不能让这一轮挂掉：挂在这儿，下面 _work 就不会跑，
        # q.put(None) 也走不到，页面永远转圈。
        try:
            audit.tag(cid=cid, actor=actor, ip=client_ip or _ip_quiet(),
                      via="chat", turn=turn)
        except Exception:  # noqa: BLE001
            pass
        try:
            _work()
        finally:
            audit.clear_tags()

    def _work() -> None:
        # 这一轮从进来到出答案用了多久：历史里要能看到当时花了多长时间
        started = time.time()
        # Agent 那层认的是线程局部的取消开关，这里挂上，终止才收得掉进程
        _TL.cancel = cancel
        try:
            with app.app_context():
                result = handle(svc, ask, proj, actor=actor,
                                use_agent=use_agent,
                                ticket_id=str(payload.get("ticket") or ""),
                                agent=agent, history=history, emit=emit, scope=cid,
                                refresh=bool(payload.get("refresh")),
                                images=[s["path"] for s in shots],
                                session_id=sess["id"],
                                context=str(kb_ctx.get("block") or ""),
                                cancel=cancel,
                                mode=str(payload.get("mode") or "queue"),
                                turn=turn, actors=names, pins=pins)
                sid = session_state.captured() or sess["id"]
                if sid and sid != sess["id"]:
                    chats.set_session(cid, sid, agent or sess["agent"])
        except _assistant.QueuedCancelled:
            # 排队里就被撤了：这一轮一个字都没生成，历史里写清「没跑」，别写成「已终止」
            msg = ("已取消，这条还没轮到就撤了，没有动过 Agent。"
                   if not _en() else "Cancelled before it started - the agent never ran.")
            stopped = chats.append(cid, "bot", msg, "", dur=round(time.time() - started, 2))
            q.put({"type": "stopped", "message": msg, "mid": stopped.get("id"),
                   "ts": stopped.get("ts"), "dur": stopped.get("dur"), "queued": True})
            drop_turn()
            q.put(None)
            return
        except AgentCancelled as exc:
            # 人点了终止：这轮不算回答，历史里只留一句「已终止」
            msg = "已终止这一轮。" + ("" if exc.confirmed else "（Agent 进程可能还没退干净）")
            stopped = chats.append(cid, "bot", msg, "", dur=time.time() - started)
            q.put({"type": "stopped", "message": msg, "mid": stopped.get("id"),
                   "ts": stopped.get("ts"), "dur": stopped.get("dur")})
            drop_turn()
            q.put(None)
            return
        except FactoryError as exc:
            msg = str(exc)
            hint = str(getattr(exc, "hint", "") or "")
            if exc.code in {"project_ambiguous", "project_not_found"}:
                # 就差一个项目名：把人这句记着，下一句只回项目名也能接着办
                try:
                    remember_pick(actor, cid, text)
                except Exception:  # noqa: BLE001 - 记不住不影响报错本身
                    pass
            # 错误码是给日志看的，别当小字挂到消息底下（not_understood 这种没人想看）
            failed = chats.append(cid, "bot", msg, "", dur=time.time() - started)
            q.put({"type": "error", "message": msg, "hint": hint, "code": exc.code,
                   "mid": failed.get("id"), "ts": failed.get("ts"), "dur": failed.get("dur")})
            drop_turn()
            q.put(None)
            return
        except Exception as exc:  # noqa: BLE001
            failed = chats.append(cid, "bot", f"出错了：{exc}", dur=time.time() - started)
            q.put({"type": "error", "message": f"出错了：{exc}",
                   "mid": failed.get("id"), "ts": failed.get("ts"), "dur": failed.get("dur")})
            drop_turn()
            q.put(None)
            return
        reply = str(result.get("reply") or result.get("message") or "(no reply)")
        if session_state.reopened():
            # 会话 id 在 Agent 那边没了、这轮是无 session 重跑的：说清楚，别让人以为
            # 上下文凭空接上了——它确实接上了，但是从会话记录里重新载入的。
            reply += ("\n\n" + ("(The agent no longer had the old native session, so this "
                                "round was reloaded from the chat history.)" if _en()
                      else "（Agent 那边已经没有上次的原生会话了，这一轮的上下文是从会话记录里重新载入的。）"))
        acts = result.get("actions") or []
        # 底下那行小字只说「做了什么」，不拼工单号/项目 id：那些在回复正文里已经有了
        meta = _acts_line(acts)
        # 引用快照：这一轮 @ 到哪些外部对象，只存 id/标题/链接这一层（会话里就渲染成
        # 一行可点链接）。正文不落库——要看内容由 Agent 按 skill 现取，避免把过时快照
        # 当成事实，也让历史消息保持一条轻量指针。
        snap: dict = {}
        try:
            from .. import connectors as _conn
            got_refs = _conn.find_refs(text) + _conn.find_refs(reply)
            # 人没有连接器那一套：名字就在成员表里，单独扫一遍，最后并进同一份快照
            people = _find_member_refs(text) + _find_member_refs(reply)
            people = [r for i, r in enumerate(people) if r not in people[:i]]
            if got_refs:
                raw = _conn.resolve_refs(list(dict.fromkeys(got_refs)))
                snap = {"ok": True, "errors": raw.get("errors") or [],
                        "objects": [{k: o.get(k) for k in
                                     ("ref", "connector", "kind", "key", "label", "url")}
                                    for o in (raw.get("objects") or [])]}
            if people:
                p_ok, p_bad = _resolve_member_refs(people)
                snap = snap or {"ok": True, "objects": [], "errors": []}
                snap["objects"] = (snap.get("objects") or []) + p_ok
                snap["errors"] = (snap.get("errors") or []) + p_bad
        except Exception:  # noqa: BLE001 - 取不到引用不该让这句话存不下来
            snap = {}
        # 这一句回答的是谁说、说的哪句：系统自己标，不指望模型在正文里写 @
        reply_to = _reply_meta(chats, cid, usermid, quote)
        box: dict = {"line": meta, "refs": snap}
        # 这一轮垫给 Agent 的资料，也挂在这条回答下面（前端默认折起来，点开才铺卡片）
        cards = kb_ctx.get("cards") or []
        if cards:
            box["kb"] = {"q": text, "cards": cards, "used": len(cards),
                         "worth": bool(kb_ctx.get("worth"))}
        if reply_to:
            box["reply"] = reply_to
        if (reply_to or cards or snap.get("objects") or snap.get("errors")):
            saved_meta = chats.dumps_meta(box)
        else:
            saved_meta = meta
        dur = round(time.time() - started, 2)
        saved = chats.append(cid, "bot", reply, saved_meta, dur=dur)
        # 一块一块往下发：跟真的逐字生成一样的观感，且失败时前面已经发出去的还在
        # 收尾一定要走 drop_turn：中途这里要是抛了，不 finally 就会永远停在「正在回答」
        try:
            for i in range(0, len(reply), _CHUNK):
                piece = reply[i:i + _CHUNK]
                live.append(cid, piece)          # 进内存：页面回来时先把这段画出来
                q.put({"type": "delta", "text": piece})
                time.sleep(0.02)
            q.put({"type": "done", "chat": cid, "meta": meta, "mid": saved.get("id"),
                   "dur": saved.get("dur"), "ts": saved.get("ts"),
                   "refs": snap, "reply": reply_to,
                   "kb": ({"q": text, "cards": cards,
                           "worth": bool(kb_ctx.get("worth")),
                           "miss": bool(kb_ctx.get("miss")),
                           "top": kb_ctx.get("top") or 0} if cards else None),
                   "kbm": {"q": text,
                           "worth": bool(kb_ctx.get("worth")),
                           "miss": bool(kb_ctx.get("miss")),
                           "n": kb_ctx.get("n") or 0},
                   "ticket": result.get("ticket") or "", "project": result.get("project") or "",
                   "actions": acts, "refresh": bool(result.get("refresh")),
                   "_via": result.get("_via") or "", "_confirm": bool(result.get("_confirm"))})
        finally:
            drop_turn()
            q.put(None)

    # 「这一段正在跑」的登记放在 emit("running") 那一下：排队中的这条先不算在跑，
    # 否则同一段会话里两条流会互相把对方的运行态顶掉
    threading.Thread(target=work, daemon=True).start()

    def gen():
        yield "data: " + json.dumps({"type": "chat", "chat": cid, "mid": usermid},
                                    ensure_ascii=False) + "\n\n"
        while True:
            item = q.get()
            if item is None:
                break
            yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"

    resp = Response(stream_with_context(gen()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@bp.post("/api/assistant/stop")
def api_assistant_stop():
    """终止正在跑的这一轮对话：把开关举起来，Agent 进程会被收掉，页面收到 stopped。"""
    from . import assistant as _assistant
    payload = request.get_json(silent=True) or {}
    turn = str(payload.get("turn") or "").strip()
    with _CHAT_LOCK:
        ev = _CHAT_CANCEL.get(turn) if turn else None
    if ev is None:
        # 已经跑完或页面重开过：不当错误，页面自己会把按钮复位
        return jsonify({"ok": True, "running": False})
    ev.set()
    # 排队中的那条在等槽位：叫醒一次，取消立刻生效，不用等下一次轮询
    _assistant.wake_waiters()
    return jsonify({"ok": True, "running": True})


@bp.post("/api/assistant/preempt")
def api_assistant_preempt():
    """「立即执行」：把正在跑的那一轮停掉，让刚发的这句马上接上。

    带上的 turn 是「我自己这一句」的号：排队那条刚好已经上位在跑时，要停的其实是
    前一轮，不是自己——所以 skip_turn 得传进去，否则点快一点就把自己那句掐了。
    不带 turn 也说停（另一个标签页在跑、这边不知道它的号），保持老行为。
    停完不在这里等——Agent 收进程要几秒，排在后面的那句会自己等到槽位空出来。
    """
    from .assistant import cancel_running, running

    payload = request.get_json(silent=True) or {}
    actor = _actor()
    was = running(actor)
    did = cancel_running(actor, skip_turn=str(payload.get("turn") or "")) if was else False
    return jsonify({"ok": True, "cancelled": did, "running": was})


@bp.get("/api/chat-agents")
def api_chat_agents():
    """对话框「由谁理解」的下拉：列出可用的 Agent，外加「不猜，按关键词」。"""
    svc = _svc()
    rows = [{"id": "", "label": "不用 Agent（按关键词识别）",
             "labelEn": "No agent (rule-based)"}]
    default = str(getattr(svc, "agent_name", "") or "")
    agents = dict(svc.agents or {})
    # 只列标了 chat 的；一个都没有就全列（老配置兼容）
    chatty = {k: v for k, v in agents.items() if (v or {}).get("chat") is True}
    pool = chatty or agents
    for name, cfg in sorted(pool.items()):
        rows.append({"id": name,
                     "label": str(cfg.get("label") or name),
                     "labelEn": str(cfg.get("labelEn") or cfg.get("label") or name),
                     "use": str(cfg.get("use") or "command")})
    # 默认谁答：优先 opencode，其次任何非 mock、非 icode 的真 Agent，最后才轮到 icode。
    # icode 在这台机器上一句常要五分钟、动辄 300s 超时，不适合当「随手问一句」的默认；
    # mockagent 是「挂起等人手工回一句」的装置，拿它当默认等于每句话都卡到超时。
    def _is_mock(name: str, cfg: dict) -> bool:
        cmd = " ".join(str(x) for x in ((cfg or {}).get("command") or []))
        return str((cfg or {}).get("adapter") or "") == "mock" or "mock" in name.lower() \
            or "mock_" in cmd or "mockagent" in cmd

    def _sig(name: str) -> str:
        cfg = pool[name] or {}
        cmd = " ".join(str(x) for x in (cfg.get("command") or []))
        return (name + " " + cmd + " " + str(cfg.get("adapter") or "")).lower()

    names = sorted(pool)
    real = [n for n in names if not _is_mock(n, pool[n])]
    honcho = [n for n in real if "opencode" in _sig(n)]
    light = [n for n in real if "icode" not in _sig(n)]
    if honcho:
        default = honcho[0]
    elif default in light:
        pass  # 流水线默认那个不是 icode、也不是 mock，就沿用它
    elif light:
        default = light[0]
    elif default in real:
        pass
    elif real:
        default = real[0]
    elif names:
        default = names[0]  # 只剩 mock 时也别把下拉弄空，至少人还能选
    return jsonify(_tr_payload({"ok": True, "agents": rows, "default": default}))


@bp.get("/api/capabilities")
def api_capabilities():
    """这台机器能干什么：动作、接口、技能、连接器，全部现算。

    给人看：浏览器打开 /factory/api/capabilities.md 是一份可读清单；
    给 Agent 看：这里返回 JSON，它自己取，不用谁背下来。
    """
    from . import capabilities as cap
    return jsonify({"ok": True, **cap.catalog()})


@bp.get("/api/capabilities.md")
def api_capabilities_md():
    """能力清单的可读版（Markdown）。"""
    from . import capabilities as cap
    body = cap.markdown()
    resp = make_response(body)
    resp.headers["Content-Type"] = "text/markdown; charset=utf-8"
    return resp


@bp.get("/api/memory")
def api_memory():
    """长期记忆：能看到的那些条（team + 我的 + 这个项目的），可选按词搜。"""
    from . import memory as mem
    actor = _actor()
    pid = str(request.args.get("project") or "")
    q = str(request.args.get("q") or "").strip()
    try:
        rows = mem.search(q, actor=actor, pid=pid) if q else mem.listing(actor=actor, pid=pid)
    except mem.MemoryError_ as exc:
        return jsonify({"ok": False, "code": exc.code, "message": exc.message}), 400
    return jsonify({"ok": True, "items": rows, "count": len(rows)})


@bp.get("/api/memory/files")
def api_memory_files():
    """全局记忆文件：这台机器常驻挂的那几份 md，附带「读到没有、多大」。"""
    from . import memory as mem
    paths = mem.global_files()
    return jsonify({"ok": True, "paths": paths, "items": mem.describe_files(paths)})


@bp.post("/api/memory/files")
def api_memory_files_write():
    """保存全局记忆文件清单。传 paths（数组）或 text（每行一个路径）。"""
    from . import memory as mem
    body = request.get_json(silent=True) or {}
    raw = body.get("paths")
    if raw is None:
        raw = str(body.get("text") or "").splitlines()
    if isinstance(raw, str):
        raw = raw.splitlines()
    if not isinstance(raw, list):
        return jsonify({"ok": False, "code": "bad_paths",
                        "message": "paths 要是数组，或者 text 里每行一个路径"}), 400
    paths = mem.set_global_files(raw)
    return jsonify({"ok": True, "paths": paths, "items": mem.describe_files(paths)})


@bp.get("/api/memory/files/candidates")
def api_memory_file_candidates():
    """能挂的 md 候选：数据目录里现成的那几份，省得让人凭记忆敲路径。"""
    from . import memory as mem
    cid = str(request.args.get("cid") or "")
    mounted = set(mem.global_files()) | set(mem.chat_files(cid)) if cid else set(mem.global_files())
    items = mem.candidate_files()
    for it in items:
        it["mounted"] = it["path"] in mounted
    return jsonify({"ok": True, "items": items})


@bp.get("/api/chats/<cid>/memory-files")
def api_chat_memory_files(cid: str):
    """这段会话额外挂的 md（叠加在全局之上，只影响这段）。"""
    from . import memory as mem
    chats = _chats()
    if not chats.exists(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "", 404))
    paths = mem.chat_files(cid)
    return jsonify({"ok": True, "paths": paths, "items": mem.describe_files(paths),
                    "global": mem.describe_files(mem.global_files())})


@bp.post("/api/chats/<cid>/memory-files")
def api_chat_memory_files_write(cid: str):
    """给这段会话挂 / 摘 md。传 paths（全量覆盖）或 add / remove（单个）。"""
    from . import memory as mem
    chats = _chats()
    if not chats.exists(cid):
        return _error(FactoryError("chat_unknown", "没有这段会话", "", 404))
    body = request.get_json(silent=True) or {}
    cur = mem.chat_files(cid)
    add = drop = ""
    if "paths" in body:
        raw = body.get("paths")
        if isinstance(raw, str):
            raw = raw.splitlines()
        paths = [str(x) for x in (raw or []) if str(x).strip()]
    else:
        add = str(body.get("add") or "").strip()
        drop = str(body.get("remove") or "").strip()
        paths = [p for p in cur if p != drop] if drop else list(cur)
        if add and add not in paths:
            paths.append(add)
    paths = mem.set_chat_files(cid, paths)
    # 界面要说清楚「到底挂上没有、读到没有」：只回 ok 的话，人看不出区别
    info = mem.file_info(add) if add else None
    if info is None:
        notice = "已更新"
    elif not info["exists"]:
        notice = "已记下 %s，但这个路径现在读不到（文件不存在）" % add
    elif not info["readable"]:
        notice = "已挂上 %s，但它不是能读的 .md / .txt" % add
    else:
        notice = "已挂上 %s（%s）" % (add, _size_text(info["size"]))
    return jsonify({"ok": True, "paths": paths, "items": mem.describe_files(paths),
                    "global": mem.describe_files(mem.global_files()),
                    "notice": notice, "added": info})


def _size_text(size: int) -> str:
    n = int(size or 0)
    if n >= 1024 * 1024:
        return "%.1f MB" % (n / 1024.0 / 1024.0)
    if n >= 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%d B" % n


@bp.get("/api/memory.md")
def api_memory_md():
    """记忆的可读版：按「关于你 / 这个项目 / 团队」分组。"""
    from . import memory as mem
    body = mem.markdown(actor=_actor(), pid=str(request.args.get("project") or ""))
    resp = make_response(body)
    resp.headers["Content-Type"] = "text/markdown; charset=utf-8"
    return resp


@bp.post("/api/memory")
def api_memory_write():
    """直接记一条 / 忘一条（页面用；对话里走 remember 动作是同一套存储）。"""
    from . import memory as mem
    body = request.get_json(silent=True) or {}
    act = str(body.get("act") or "remember").strip()
    actor = _actor()
    try:
        if act == "forget":
            row = mem.forget(str(body.get("key") or ""), str(body.get("scope") or ""),
                             actor=actor, pid=str(body.get("project") or ""))
            if not row:
                return jsonify({"ok": False, "code": "memory_missing",
                                "message": "没有这条记忆"}), 404
            return jsonify({"ok": True, "removed": row["id"]})
        # 谁拥有这条：me 是人，project 是项目 id，team 不用 owner。
        # 不能一律用 actor——那样项目记忆会记到人名下，换个人打开就看不见。
        sc = str(body.get("scope") or "me").strip().lower()
        if sc in ("project", "proj", "项目"):
            owner = str(body.get("project") or body.get("owner") or "")
        elif sc in ("team", "shared", "团队", "全局"):
            owner = ""
        else:
            owner = str(body.get("owner") or actor)
        # pinned 三态：不传就保持原样，传 true/false 才是明确要钉住或取消钉住
        pv = body.get("pinned")
        pinned = None if pv is None else bool(pv)
        row = mem.put(sc, owner, str(body.get("key") or ""), str(body.get("value") or ""),
                      actor=actor, pinned=pinned)
        return jsonify({"ok": True, "item": row})
    except mem.MemoryError_ as exc:
        return jsonify({"ok": False, "code": exc.code, "message": exc.message}), 400


def _goals_brief() -> list[dict]:
    """会话里 @目标 用的清单：只给编号、标题、状态，不带宽重字段。"""
    try:
        from autoloop.goal_v3.web import _svc as _goal_svc
        rows = _goal_svc().list()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for g in rows or []:
        if not isinstance(g, dict):
            continue
        if str(g.get("status") or "") == "archived":
            continue
        out.append({"id": str(g.get("id") or ""),
                    "label": str(g.get("title") or g.get("id") or ""),
                    "status": str(g.get("status") or "")})
    return out


def _todos_brief() -> list[dict]:
    """会话里 @待办 用的清单：只有个人待办，按日期近的在前。"""
    try:
        rows = todo_store.list_todos()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for t in rows:
        if t.get("done"):
            continue
        out.append({"id": t["id"], "label": t["title"],
                    "desc": t["date"] + (" " + t["time"] if t.get("time") else "")
                            + (" · " + todo_store.REPEAT_LABEL.get(t.get("repeat") or "none", "")
                               if (t.get("repeat") or "none") != "none" else "")})
    return out[:80]


def _chats_brief() -> list[dict]:
    """会话里 @会话 用的清单：最近聊过的几段，标题 + 条数 + 最后说话时间。

    跟左栏列表同一个判据（actor + 未归档优先），所以「这里能 @ 的」就是「左栏看得到的」。
    """
    try:
        rows = _chats().list(actors=_actors(), limit=30, archived=None)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in rows:
        cid = str(r.get("id") or "")
        if not cid:
            continue
        out.append({"id": cid,
                    "label": str(r.get("title") or cid),
                    "count": int(r.get("count") or 0),
                    "updated": str(r.get("updated") or ""),
                    "desc": "%d 条 · %s" % (int(r.get("count") or 0),
                                            str(r.get("updated") or ""))})
    return out


def _tasks_brief() -> list[dict]:
    """会话里 @任务 用的清单：规则名 + 下次执行时间。"""
    path = home_dir() / "rules.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    rules = raw.get("rules") if isinstance(raw, dict) else None
    if isinstance(rules, dict):
        rules = [{"name": n, **(v or {})} for n, v in rules.items()]
    out = []
    for r in rules or []:
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "").strip()
        if not name:
            continue
        when = r.get("when") if isinstance(r.get("when"), dict) else {}
        out.append({"id": name, "label": name,
                    "status": "" if r.get("enabled", True) else "停用",
                    "desc": str(when.get("cron") or "")})
    return out


def _members() -> list[dict]:
    """成员表原样读一份。@人、名字反查 id、引用解析都用它，只读不改。"""
    try:
        return _svc().store.load_users() or []
    except Exception:  # noqa: BLE001 - 成员表坏了不该让会话打不开
        return []


def _member_rows() -> list[dict]:
    """会话里 @人 用的清单：只给能认人的字段，邮箱用来区分同名。"""
    out = []
    for u in _members():
        uid = str(u.get("id") or "").strip()
        if not uid:
            continue
        out.append({"id": uid,
                    "label": str(u.get("name") or "").strip() or uid,
                    "desc": str(u.get("role") or ""),
                    "email": str(u.get("email") or "")})
    return out


# 句子里「@张三」这种人名：只认不带空格和冒号的一段，和连接器引用的写法不撞。
_MEMBER_TOKEN_RE = re.compile(r"@([^\s@:，。、；：！？,;!?]{1,32})")


def _find_member_refs(text: str) -> list[str]:
    """把 @张三 换成 member:<id>。

    人名是给人打的，id 是给机器认的：落库的永远是 id。两个人同名就直接不认——
    宁可这条引用没了，也不要指错人。
    """
    by_name: dict[str, list[str]] = {}
    for u in _members():
        nm = str(u.get("name") or "").strip()
        uid = str(u.get("id") or "").strip()
        if nm and uid:
            by_name.setdefault(nm, []).append(uid)
    out: list[str] = []
    for m in _MEMBER_TOKEN_RE.finditer(str(text or "")):
        ids = by_name.get(m.group(1)) or []
        if len(ids) == 1:
            ref = "member:" + ids[0]
            if ref not in out:
                out.append(ref)
    return out


def _resolve_member_refs(refs: list[str]) -> tuple[list[dict], list[dict]]:
    """member:<id> → 引用对象。被删掉的成员当成错误回去，别静默变成一句空话。"""
    users = {str(u.get("id") or ""): u for u in _members()}
    ok: list[dict] = []
    bad: list[dict] = []
    for ref in refs or []:
        raw = str(ref or "").strip()
        uid = raw.split(":", 1)[1] if ":" in raw else ""
        u = users.get(uid)
        if not u:
            bad.append({"ref": raw, "error": "member_missing",
                        "message": "这个成员不在了"})
            continue
        ok.append({"ref": raw, "connector": "member", "kind": "人", "key": uid,
                   "label": str(u.get("name") or uid), "url": ""})
    return ok, bad


@bp.get("/api/todos")
def api_todos():
    """个人待办：日历右侧那栏的东西。带 start/end 就只给这个区间。"""
    try:
        rows = todo_store.list_todos(request.args.get("start") or "",
                                     request.args.get("end") or "")
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "todos": rows}))


@bp.post("/api/todos")
def api_todo_add():
    try:
        row = todo_store.add_todo(request.get_json(silent=True) or {})
    except todo_store.TodoError as exc:
        return jsonify(exc.as_dict()), exc.status
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "todo": row})), 201


@bp.patch("/api/todos/<tid>")
@bp.put("/api/todos/<tid>")
def api_todo_update(tid: str):
    try:
        row = todo_store.update_todo(tid, request.get_json(silent=True) or {})
    except todo_store.TodoError as exc:
        return jsonify(exc.as_dict()), exc.status
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "todo": row}))


@bp.delete("/api/todos/<tid>")
def api_todo_delete(tid: str):
    try:
        todo_store.delete_todo(tid)
    except todo_store.TodoError as exc:
        return jsonify(exc.as_dict()), exc.status
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- 待办源
# 日历上的待办可以来自外部表格：WPS 数据表、Confluence 页面的第一张表。
# 这里只做配置和触发同步，真正读表还是走连接器实例（令牌在内核里，前端看不到）。

def _connector_options() -> list[dict]:
    """能当待办源用的连接器实例：类型加载成功、并且实现了 rows()。"""
    from .. import connectors as conn

    try:
        loaded = conn.plugins()
        out = []
        for c in conn.list_connectors():
            plugin = loaded.get(str(c.get("type") or ""))
            out.append({"id": c.get("id"), "name": c.get("name"),
                        "type": c.get("type"), "typeLabel": c.get("typeLabel"),
                        "canRows": bool(plugin and plugin.ok and plugin.fn("rows")),
                        # 这个连接器认哪些对象种类（Excel 目录是「工作表」，WPS 是「数据表」…）：
                        # 页面的「种类」下拉照这个来，别再写死 t/p
                        "kinds": conn.kinds_of(c),
                        "hasSecret": bool(c.get("hasSecret"))})
        return out
    except Exception:  # noqa: BLE001 - 连接器目录坏了不该把日历面板也拖死
        return []


@bp.get("/api/todo-sources")
def api_todo_sources():
    try:
        rows = todo_src.list_sources()
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "sources": rows,
                                "connectors": _connector_options()}))


@bp.post("/api/todo-sources")
def api_todo_source_save():
    body = request.get_json(silent=True) or {}
    try:
        row = todo_src.save_source(body, str(body.get("id") or ""))
    except todo_src.SourceError as exc:
        return jsonify(exc.as_dict()), exc.status
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "source": row}))


@bp.delete("/api/todo-sources/<sid>")
def api_todo_source_delete(sid: str):
    try:
        res = todo_src.delete_source(sid)
    except todo_src.SourceError as exc:
        return jsonify(exc.as_dict()), exc.status
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "removedTodos": res.get("removedTodos", 0)})


@bp.post("/api/todo-sources/preview")
def api_todo_source_preview():
    """存之前先读一眼：有哪些列、能对上几条待办。不落盘。"""
    body = request.get_json(silent=True) or {}
    try:
        res = todo_src.preview(body)
    except todo_src.SourceError as exc:
        return jsonify(exc.as_dict()), exc.status
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload(res))


@bp.post("/api/todo-sources/<sid>/sync")
def api_todo_source_sync(sid: str):
    try:
        res = todo_src.sync(sid)
    except todo_src.SourceError as exc:
        return jsonify(exc.as_dict()), exc.status
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload(res))


@bp.post("/api/todo-sources/sync")
def api_todo_sources_sync_all():
    try:
        res = todo_src.sync_all()
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload(res))


@bp.get("/api/calendar")
def api_calendar():
    """会话页日历视图的数据：目标截止 / 工单 / 自动化下次运行 / 个人待办，一条一条给。"""
    start = request.args.get("start") or ""
    end = request.args.get("end") or ""
    if not start or not end:
        today = clock_today()
        start = end = today
    try:
        payload = calendar_view.range_items(start, end)
    except ValueError as exc:
        return jsonify({"ok": False, "error": "bad_range", "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload(payload))


def clock_today() -> str:
    from autoloop import clock
    return clock.now().date().isoformat()


@bp.get("/api/chat-mentions")
def api_chat_mentions():
    """输入框里 @ 一下能引用的东西：目标、任务、项目；带 project 时给这个项目的工单；
    带 connector 时给这个连接器能引用的对象种类或具体对象。"""
    from .. import connectors as conn

    cid = (request.args.get("connector") or "").strip()
    if cid:
        kind = (request.args.get("kind") or "").strip()
        q = request.args.get("q") or ""
        try:
            cfg = conn.get_connector(cid, with_secret=True)
        except conn.ConnectorError as exc:
            return jsonify(exc.as_dict()), exc.status
        if not kind:
            return jsonify(_tr_payload({"ok": True, "connector": cid, "name": cfg.get("name"),
                                        "kinds": conn.kinds_of(cfg)}))
        try:
            rows, err = conn.search_objects(cid, kind, q, limit=20), None
        except conn.ConnectorError as exc:
            rows, err = [], exc
        payload = {"ok": True, "connector": cid, "kind": kind, "objects": rows}
        # 「地址填目录还是填单个文件」决定能选到哪些表，让插件自己说一句范围
        scope = conn.scope_desc(cid, kind)
        if scope:
            payload["scope"] = scope
        if not rows:
            # 空菜单最坑的是「不知道是没这个对象，还是连接器配错了」——把原因一起回去
            hint = conn.search_hint(cid, kind, q, err)
            if hint:
                payload["hint"] = hint
            if err is not None:
                payload["error"] = err.code
        return jsonify(_tr_payload(payload))

    pid = (request.args.get("project") or "").strip()
    svc = _svc()
    if pid:
        try:
            project = svc.store.load_project(pid)
        except Exception:  # noqa: BLE001
            project = None
        if not project:
            return jsonify({"ok": False, "error": "project_missing", "tickets": []})
        tickets = []
        for t in svc.store.list_tickets(pid) or []:
            tid = str(t.get("id") or "")
            if not tid:
                continue
            tickets.append({"id": tid,
                            "label": str(t.get("title") or tid),
                            "status": str(t.get("status") or ""),
                            "desc": tid})
        # 同一个项目下的看板：选中项目后除了工单，还能 @ 一张看板，
        # 让 Agent 直接改它的定义（改图型、换分组），不用人自己写 JSON。
        views = []
        try:
            from . import views as _v
            for v in _v.list_views(project=pid):
                vid = str(v.get("id") or "")
                if not vid:
                    continue
                views.append({"id": vid,
                              "label": str(v.get("name") or vid),
                              "matter": str(v.get("matter") or ""),
                              "chart": str(v.get("chart") or ""),
                              "desc": "%s · %s" % (v.get("matter") or "", v.get("chart") or "")})
        except Exception:  # noqa: BLE001 - views.json 读不出来不该把项目引用一起弄挂
            views = []
        return jsonify(_tr_payload({"ok": True, "tickets": tickets, "views": views}))

    projects = []
    for p in svc.store.list_projects() or []:
        projects.append({"id": str(p.get("id") or ""),
                         "label": str(p.get("name") or p.get("id") or ""),
                         "desc": str(p.get("agent") or "")})
    return jsonify(_tr_payload({"ok": True,
                                "goals": _goals_brief(),
                                "tasks": _tasks_brief(),
                                "todos": _todos_brief(),
                                "projects": projects,
                                "chats": _chats_brief(),
                                "members": _member_rows(),
                                "connectors": _connectors_brief()}))


@bp.get("/api/skills")
def api_skills():
    """会话里打 / 用的：Skill 目录下每个子目录算一个 skill。

    没配目录就回 `configured=false`，前端据此提示去系统参数填。
    """
    from .. import skills as sk
    from autoloop.config import Config

    try:
        dirpath = str(getattr(Config.load(home_dir() / "config.json"), "skill_dir", "") or "")
    except Exception:  # noqa: BLE001 - 配置读坏不该把会话的 / 菜单弄挂
        dirpath = ""
    root = sk.parse_dir(dirpath)
    if root is None:
        return jsonify({"ok": True, "configured": False, "dir": "",
                        "exists": False, "items": []})
    exists = root.is_dir()
    return jsonify({"ok": True, "configured": True, "dir": str(root),
                    "exists": exists,
                    "items": sk.list_skills(dirpath) if exists else []})


# 内部对象引用：@目标:xxx / @任务:xxx / @项目:xxx / @工单:xxx。
# 中文和英文界面插进输入框的 token 不一样（TOK 会跟着语言切），两边都认。
_INTERNAL_KINDS = {
    "目标": "goal", "goals": "goal",
    "任务": "task", "tasks": "task",
    "项目": "project", "projects": "project",
    "工单": "ticket", "tickets": "ticket",
    "待办": "todo", "todos": "todo",
    # 会话也能被 @：把「上次那段里得出的结论」指过来，而不是让人翻列表再复制粘贴
    "会话": "chat", "chats": "chat", "会话记录": "chat",
    # 人也能被 @：@张三 落到成员 id 上，派单、问「这单归谁」都靠它
    "人": "member", "成员": "member", "members": "member",
}
_INTERNAL_LABEL = {"goal": "目标", "task": "任务", "project": "项目", "ticket": "工单",
                   "todo": "待办", "chat": "会话", "member": "人"}


def _chat_visible(cid: str) -> dict | None:
    """这段会话当前操作人看不看得见：用跟左栏列表同一个判据，别让 @引用变成越权读别人会话。"""
    want = str(cid or "").strip()
    if not want:
        return None
    for row in _chats().list(actors=_actors(), limit=500, archived=None) or []:
        if str(row.get("id") or "") == want:
            return row
    return None


def _internal_ref_object(ref: str):
    """把 @项目:autoloop-ui 这种内部引用取成「标题 + 应用内链接」。

    会话里的引用行对内部对象也给一行：点一下直接跳到那个项目/工单/目标/自动化页面，
    省去从左边导航一层层点下去。找不到对象时不报错，退回到该类的列表页。
    """
    raw = str(ref or "").strip().lstrip("@")
    parts = raw.split(":")
    if len(parts) < 2:
        return None
    kind = _INTERNAL_KINDS.get(parts[0])
    if not kind:
        return None
    # @项目:<pid> 后面可能还带一个空的第三段（菜单里按了「接着挑工单」），把它当工单号
    key = ":".join(parts[1:]).strip(":")
    if not key:
        return None
    pid, tid, vkey = key, "", ""
    if kind == "project" and ":" in key:
        pid, rest = key.split(":", 1)
        # @项目:<pid>:v:<看板> 是「这个项目里的某张看板」，别当成工单号
        if rest.startswith("v:"):
            vkey = rest[2:]
        else:
            tid = rest
    elif kind == "ticket":
        # @工单:issue_X 只给单号，项目得自己找；写成 @工单:<pid>:<tid> 才带项目
        if ":" in key:
            pid, tid = key.split(":", 1)
            key = tid
        else:
            pid, tid = "", ""

    label, url = key, ""
    extra = {}
    try:
        svc = _svc()
        if kind == "project":
            project = svc.store.load_project(pid)
            if project:
                label = str(project.get("name") or pid)
                url = "/factory/#/p/" + pid
                if tid:
                    label = label + " / " + tid
                    url = url + "/t/" + tid
                elif vkey:
                    # 看板：指向项目页的看板屏，标题补上看板名
                    try:
                        from . import views as _v
                        hit = _v.find(project=pid, key=vkey)
                    except Exception:  # noqa: BLE001
                        hit = None
                    label = label + " / " + str((hit or {}).get("name") or vkey)
                    url = url + "/b"
            else:
                url = "/factory/"
        elif kind == "ticket":
            found = None
            if pid:
                found = (pid, svc.store.load_ticket(pid, key))
            else:
                for p in svc.store.list_projects() or []:
                    p_id = str(p.get("id") or "")
                    if not p_id:
                        continue
                    t = svc.store.load_ticket(p_id, key)
                    if t:
                        found = (p_id, t)
                        break
            if found and found[1]:
                label = str(found[1].get("title") or key)
                url = "/factory/#/p/" + found[0] + "/t/" + key
            else:
                url = "/factory/"
        elif kind == "goal":
            gid = key
            for g in _goals_brief():
                if key in (g.get("id"), g.get("label")):
                    gid = str(g.get("id") or key)
                    label = str(g.get("label") or key)
                    break
            url = "/v3/?goal=" + gid
        elif kind == "task":
            for r in _tasks_brief():
                if key in (r.get("id"), r.get("label")):
                    label = str(r.get("label") or key)
                    break
            url = "/?panel=rules"
        elif kind == "member":
            # 人只有名字，没有自己的页面：引用的价值在「指到谁」，所以链接留空，
            # 由会话自己决定要不要点开派单/提醒。查不到就把 missing 标出来，
            # 别让人以为这句 @ 还指着一个活人。
            for u in _members():
                if str(u.get("id") or "") == key:
                    label = str(u.get("name") or key)
                    extra = {"member": key, "role": str(u.get("role") or "")}
                    break
            else:
                extra = {"member": key, "missing": True}
            url = ""
        elif kind == "todo":
            # 待办是自己的东西：解析出来直接落回会话页日历，并选中那一天
            found = todo_store.get_todo(key)
            if found:
                label = found["title"]
                url = "/factory/chat#tab=cal&date=" + found["date"] + "&todo=" + found["id"]
            else:
                url = "/factory/chat#tab=cal"
        elif kind == "chat":
            # 会话引用只给「哪一段 + 多少条 + 什么时候」，正文按需再拉（peek 接口）。
            # 不把整段历史塞进引用行：一是会很重，二是正文应当由人点开才拉。
            row = _chat_visible(key)
            if row:
                label = str(row.get("title") or key)
                url = "/factory/chat?c=" + key
                extra = {"session": True, "chat": key,
                         "count": int(row.get("count") or 0),
                         "updated": str(row.get("updated") or "")}
            else:
                url = "/factory/chat"
    except Exception:  # noqa: BLE001 - 取不到就退回列表页，别把整行弄成错误
        url = {"goal": "/v3/", "task": "/?panel=rules",
               "todo": "/factory/chat#tab=cal", "chat": "/factory/chat",
               "member": ""}.get(kind, "/factory/")
    out = {"ref": raw, "connector": "internal", "kind": _INTERNAL_LABEL[kind],
           "key": key, "label": label, "url": url, "internal": True}
    out.update(extra)
    return out


@bp.post("/api/chat-mentions/resolve")
def api_chat_mentions_resolve():
    """把 @gitee:i:IL4HO7 这样的引用取成标准对象：会话里的引用行靠它拿标题和跳转链接。

    内部对象（目标 / 任务 / 项目 / 工单）在这里就地解析成应用内链接，外部对象交给连接器。
    """
    from .. import connectors as conn

    body = request.get_json(silent=True) or {}
    refs = body.get("refs")
    if not isinstance(refs, list):
        refs = [body.get("ref")] if body.get("ref") else []
    refs = [str(r) for r in refs if str(r or "").strip()][:12]
    if not refs:
        return jsonify({"ok": False, "error": "refs_empty", "message": "没有要解析的引用",
                        "objects": [], "errors": []}), 400
    # refresh=true 是「刷新卡片」：跳过缓存直接打接口
    refresh = bool(body.get("refresh")) or str(request.args.get("refresh") or "") in ("1", "true")
    outside = []
    inner = []
    for ref in refs:
        obj = _internal_ref_object(ref)
        if obj is not None:
            inner.append(obj)
        else:
            outside.append(ref)
    out = conn.resolve_refs(outside, refresh=refresh) if outside else {"ok": True, "objects": [], "errors": []}
    out["objects"] = inner + list(out.get("objects") or [])
    out["ok"] = True
    return jsonify(out)


@bp.post("/api/chat-mentions/detail")
def api_chat_mentions_detail():
    """取一条引用的正文（Confluence 页面还会给 bodyHtml）。

    会话页已经不再用它——会话只认 id、给链接，读正文由 skill / CLI 自己决定。
    留着是给外部调用方和排查用的：`POST {"ref": "gitee:i:IL4HO7"}`。
    """
    from .. import connectors as conn

    body = request.get_json(silent=True) or {}
    ref = str(body.get("ref") or "").strip()
    if not ref:
        return jsonify({"ok": False, "error": "ref_empty", "message": "没有要取正文的引用"}), 400
    try:
        det = conn.detail_ref(ref, refresh=bool(body.get("refresh")))
    except conn.ConnectorError as exc:
        return jsonify({"ok": False, **exc.as_dict()}), exc.status
    return jsonify({"ok": True, "detail": det})


def _connectors_brief() -> list[dict]:
    """会话 @ 菜单第一层要列出的连接器：只给开着的，带上能引用的种类。"""
    from .. import connectors as conn

    out = []
    try:
        items = conn.list_connectors()
    except Exception:  # noqa: BLE001 - 没配过连接器就是空列表
        return out
    for item in items:
        if not item.get("enabled", True):
            continue
        out.append({"id": item["id"], "name": item.get("name") or item["id"],
                    "type": item.get("type"), "kinds": conn.kinds_of(item)})
    return out


@bp.post("/api/projects/<pid>/tickets/<tid>/cancel")
def api_cancel(pid: str, tid: str):
    """强制终止正在跑的这一轮：Agent 进程被收掉，这轮作废。"""
    try:
        result = _svc().cancel_attempt(pid, tid, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


@bp.post("/api/projects/<pid>/tickets/<tid>/hold")
def api_hold(pid: str, tid: str):
    """暂停 / 恢复自动推进。"""
    payload = request.get_json(silent=True) or {}
    try:
        result = _svc().set_hold(pid, tid, bool(payload.get("hold")), actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


@bp.post("/api/projects/<pid>/tickets/<tid>/rewind")
def api_rewind(pid: str, tid: str):
    """把工单打回需求分析 / 方案设计段重做。"""
    payload = request.get_json(silent=True) or {}
    try:
        result = _svc().rewind(pid, tid, payload.get("stage") or "",
                               payload.get("note") or "", actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


@bp.post("/api/projects/<pid>/tickets/<tid>/sync-base")
def api_sync_base(pid: str, tid: str):
    """一键同步基线：把主仓库的基线拉进这张单的目录，并合进它自己的分支。"""
    try:
        result = _svc().sync_base(pid, tid, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


@bp.post("/api/projects/<pid>/tickets/<tid>/merge")
def api_merge(pid: str, tid: str):
    try:
        payload = _svc().merge(pid, tid, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **payload}))


@bp.get("/api/issue-sources")
def api_issue_sources():
    """项目编辑里的「工单源」下拉：注册了哪些源就返回哪些。

    `connectors` 是能直接当工单源用的连接器实例（插件实现了 issues()），
    选 connector 源时前端拿它做候选，省得人去记实例 id。
    """
    return jsonify(_tr_payload({"ok": True, "sources": _svc().issue_sources(),
                                "connectors": _svc().issue_connectors()}))


@bp.get("/api/projects/<pid>/issues")
def api_issues(pid: str):
    """远程 issue 列表（只读）；已导入的带 ticket 字段。

    source=all 表示把这个项目配的每个源都拉一遍，合并返回（每条带 source_key）。
    """
    try:
        payload = _svc().gitee_issues(pid, request.args.get("state") or "open",
                                      int(request.args.get("page") or 1),
                                      source=request.args.get("source") or "",
                                      key=request.args.get("key") or "")
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **payload}))


@bp.post("/api/projects/<pid>/issues/import")
def api_import_issues(pid: str):
    payload = request.get_json(silent=True) or {}
    try:
        numbers = payload.get("items") or payload.get("numbers") or []
        result = _svc().import_issues(pid, numbers,
                                      source=payload.get("source") or "",
                                      key=payload.get("key") or "",
                                      actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


@bp.post("/api/projects/<pid>/issues/sync")
def api_sync_issues(pid: str):
    payload = request.get_json(silent=True) or {}
    try:
        result = _svc().sync_all_issues(pid, force=bool(payload.get("force")),
                                        source=payload.get("source") or "",
                                        key=payload.get("key") or "",
                                        actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


@bp.post("/api/projects/<pid>/tickets/<tid>/issue-sync")
def api_sync_ticket_issue(pid: str, tid: str):
    payload = request.get_json(silent=True) or {}
    try:
        result = _svc().sync_issue(pid, tid, force=bool(payload.get("force")), actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


# ---------------- 会话里的知识检索 ----------------
# 为什么单开一组接口而不是塞进 assistant/stream：这条路不经过 Agent，纯检索，
# 秒级返回，Agent 挂了也能用。要生成式归纳时再让 Agent 拿着这些卡片去写。
def _kb():
    key = "factory_kb"
    if key not in current_app.extensions:
        from .kb import Knowledge
        inst = Knowledge(str(home_dir()))
        inst.warm_async()      # 预热放后台，第一次提问不用等 openpyxl 解析
        current_app.extensions[key] = inst
    return current_app.extensions[key]


def _note_kb(got: dict, text: str, cid: str) -> None:
    """把这次检索记一笔（零点击反馈的采集端）。任何失败都不影响对话。

    记两种：
    - serve：这次检索到底带出东西没有（带了多少、最高分多少）；
    - reask：同一段会话里，上一句问的和这句像是同一件事的另一种说法 —— 说明
      上一句没答到点上。这是最诚实的「这次检索失败了」信号，人不用点任何按钮。
    """
    try:
        from . import kb_feedback as fb
        home = home_dir()
        fb.log(home, {"kind": "serve", "q": text, "chat": cid,
                      "n": int(got.get("n") or 0), "top": float(got.get("top") or 0),
                      "route": got.get("route") or "",
                      "alias": got.get("alias") or [], "miss": bool(got.get("miss")),
                      "ids": (got.get("ids") or [])[:8]})
        rows = _chats().messages(cid, limit=4) or []
        prev = ""
        for r in reversed(rows):
            if str(r.get("role") or "") == "user" and str(r.get("content") or "").strip():
                prev = str(r.get("content") or "")
                break
        if prev and prev.strip() != text.strip():
            a, b = fb.tokens(prev), fb.tokens(text)
            if a and b:
                inter = len(a & b) / float(min(len(a), len(b)))
                # 0.3 以下当新问题，0.99 以上当原样重发（那不是换说法）
                if 0.3 <= inter < 0.99:
                    fb.log(home, {"kind": "reask", "q": text, "chat": cid,
                                  "prev": prev, "sim": round(inter, 3)})
    except Exception:      # noqa: BLE001
        pass


@bp.get("/api/kb/health")
def api_kb_health():
    return jsonify(_tr_payload({"ok": True, "kb": _kb().health()}))


@bp.post("/api/kb/reindex")
def api_kb_reindex():
    """手动重建索引：后台监听会自己重建，这里给一个能当场看到结果的入口。"""
    kb = _kb()
    counts = kb.reindex()
    return jsonify(_tr_payload({"ok": True, "counts": counts, "index": kb.stats()}))


@bp.post("/api/kb/sync")
def api_kb_sync():
    """让外部源跟真源对齐（增量）。千级页面要几十秒，所以扔后台，立刻回一句「已开始」。"""
    payload = request.get_json(silent=True) or {}
    force = bool(payload.get("force"))
    kb = _kb()
    rt = kb._ensure()
    if rt is None:
        return _error(FactoryError("kb_off", "知识索引没起来", kb.error or "看服务日志", 500))
    started = rt.sync_async(force=force)
    return jsonify(_tr_payload({"ok": True, "started": started, "force": force,
                                "index": kb.stats()}))


@bp.post("/api/kb/probe")
def api_kb_probe():
    """只问「有没有依据」，不出卡片、不落消息。

    会话页拿它决定这句话交给谁：知识库有把握就直接出卡；没把握就整句交给 Agent。
    检索是「加一份依据」，不是「能不能回答」的开关。
    """
    payload = request.get_json(silent=True) or {}
    q = str(payload.get("q") or "").strip()
    if not q:
        return _error(FactoryError("bad_request", "缺少 q", "带上要查的问题", 400))
    return jsonify(_tr_payload(_kb().probe(q, str(payload.get("project") or ""))))


@bp.post("/api/kb/ask")
def api_kb_ask():
    """会话里问一句：落两条消息（我问的 + 检索结果），返回卡片给前端就地渲染。"""
    payload = request.get_json(silent=True) or {}
    q = str(payload.get("q") or payload.get("text") or "").strip()
    if not q:
        return _error(FactoryError("kb_empty", "还没写要查什么", "在输入框里写一句，比如「分享链接是怎么作废的」", 400))
    chats = _chats()
    cid = str(payload.get("chat") or "").strip()
    if not (cid and chats.exists(cid)):
        cid = chats.create(agent="", actor=_actor(),
                           project=str(payload.get("project") or ""))["id"]
    me = _who()
    chats.append(cid, "user", q, "", by=_actor())
    got = _kb().ask(q, pid=str(payload.get("project") or ""))
    # 从「问知识库」入口进来的失败也要收得到，不然巡检只看会话那条路
    try:
        _note_kb({"n": len(got.get("cards") or []), "top": 0.0,
                  "route": got.get("route") or "", "mode": "ask",
                  "miss": not bool(got.get("cards"))}, q, cid)
    except Exception:      # noqa: BLE001
        pass
    meta = chats.dumps_meta({"line": got.get("line") or "",
                             "kb": {"q": q, "cards": got.get("cards") or [],
                                    "route": got.get("route") or "",
                                    "ms": got.get("ms") or 0}})
    saved = chats.append(cid, "bot", got.get("reply") or "", meta)
    return jsonify(_tr_payload({
        "ok": bool(got.get("ok")), "chat": cid, "reply": got.get("reply") or "",
        "cards": got.get("cards") or [], "route": got.get("route") or "",
        "ms": got.get("ms") or 0, "line": got.get("line") or "",
        "timings": got.get("timings") or {},
        "mid": saved.get("id"), "ts": saved.get("ts"),
    }))


@bp.post("/api/kb/feedback")
def api_kb_feedback():
    """卡片上点「没用」。一个字都不用打字，落一行日志就走。"""
    from . import kb_feedback as fb
    payload = request.get_json(silent=True) or {}
    q = str(payload.get("q") or "").strip()
    if not q:
        return _error(FactoryError("kb_empty", "不知道是哪一句", "带上被点没用的那句问话", 400))
    fb.log(home_dir(), {"kind": "useless", "q": q,
                        "chat": str(payload.get("chat") or ""),
                        "fp": str(payload.get("fp") or ""),
                        "why": str(payload.get("why") or "useless")[:120],
                        "ids": payload.get("ids") or []})
    return jsonify(_tr_payload({"ok": True}))


@bp.get("/api/kb/actions")
def api_kb_actions():
    """巡检产出的待拍板动作。空列表就是「最近没问题」，页面上什么都不显示。"""
    from . import kb_feedback as fb
    home = home_dir()
    if request.args.get("auto") in ("1", "true", "yes"):
        try:
            fb.expire(home)
            fb.scan_if_due(home, retriever=_kb()._ensure())
        except Exception:      # noqa: BLE001 - 巡检失败不能挡住页面
            pass
    items = fb.list_actions(home, status=str(request.args.get("status") or "pending"))
    return jsonify(_tr_payload({"ok": True, "actions": items, "n": len(items)}))


@bp.post("/api/kb/scan")
def api_kb_scan():
    """现在就跑一次巡检（也可给定时任务调）。不改任何东西，只产草稿。"""
    from . import kb_feedback as fb
    payload = request.get_json(silent=True) or {}
    try:
        got = fb.scan(home_dir(), retriever=_kb()._ensure(),
                      dry=bool(payload.get("dry")))
    except Exception as exc:      # noqa: BLE001
        return _error(FactoryError("kb_scan_failed", "巡检没跑起来", str(exc), 500))
    return jsonify(_tr_payload({"ok": True, **got}))


@bp.get("/api/kb/eval")
def api_kb_eval():
    """评测集：攒了哪些题、哪条还没打标、现在能跑出多少分。

    「进评测集」如果只有文件，就等于没有——这里把它变成能看见、能跑分的东西。
    """
    home = home_dir()
    path = Path(home) / "state" / "kb_eval" / "questions.jsonl"
    rows: list[dict] = []
    try:
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:      # noqa: BLE001
                    continue
                if isinstance(row, dict) and str(row.get("q") or "").strip():
                    rows.append(row)
    except Exception:      # noqa: BLE001
        rows = []
    labeled = [r for r in rows if [x for x in (r.get("expect") or []) if str(x).strip()]]
    return jsonify(_tr_payload({"ok": True, "path": str(path), "n": len(rows),
                                "labeled": len(labeled),
                                "rows": rows[-200:][::-1]}))


@bp.post("/api/kb/eval/label")
def api_kb_eval_label():
    """把一张卡片标成「这句话该搜到的」。不让人去翻 id、手改 jsonl。

    同一句话（按指纹）已经有一条题就补上 expect，没有就顺手建一条——
    这样评测集是「在正常用的时候顺手长出来的」，不是另开一摊活。
    """
    from . import kb_feedback as fb
    payload = request.get_json(silent=True) or {}
    q = str(payload.get("q") or "").strip()
    ids = [str(x).strip() for x in (payload.get("ids") or []) if str(x).strip()]
    if not q or not ids:
        return _error(FactoryError("kb_label_empty", "缺问题或答案 id", "", 400))
    fp = fb.fingerprint(q)
    path = Path(home_dir()) / "state" / "kb_eval" / "questions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:      # noqa: BLE001
                continue
    hit = None
    for row in rows:
        if str(row.get("fp") or "") == fp or str(row.get("q") or "") == q:
            hit = row
            break
    if hit is None:
        hit = {"q": q, "expect": [], "fp": fp,
               "note": "人点了「标答案」", "added": time.strftime("%Y-%m-%d %H:%M")}
        rows.append(hit)
    cur = [str(x) for x in (hit.get("expect") or [])]
    for i in ids:
        if i not in cur:
            cur.append(i)
    hit["expect"] = cur
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return jsonify(_tr_payload({"ok": True, "q": hit["q"], "expect": cur,
                                "n": len(rows)}))


@bp.post("/api/kb/eval/run")
def api_kb_eval_run():
    """现在跑一遍评测集，返回 recall@1 / recall@5 / MRR。只读，不改索引。"""
    home = home_dir()
    path = Path(home) / "state" / "kb_eval" / "questions.jsonl"
    rows: list[dict] = []
    try:
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        row = json.loads(line)
                        if isinstance(row, dict) and str(row.get("q") or "").strip():
                            rows.append(row)
                    except Exception:      # noqa: BLE001
                        continue
    except Exception:      # noqa: BLE001
        rows = []
    rt = _kb()._ensure()
    if rt is None or not rows:
        return jsonify(_tr_payload({"ok": True, "n": 0, "labeled": 0,
                                    "note": "还没有题目" if not rows else "索引没起来"}))
    hit1 = hit5 = 0
    rr = 0.0
    graded = 0
    misses = []
    for row in rows:
        want = {str(x).strip() for x in (row.get("expect") or []) if str(x).strip()}
        if not want:
            continue
        graded += 1
        try:
            res = rt.search(str(row["q"]), limit=10)
        except Exception:      # noqa: BLE001
            continue
        ids = [h.id for h in (res.get("hits") or [])]
        rank = 0
        for i, hid in enumerate(ids, 1):
            if hid in want:
                rank = i
                break
        if rank == 1:
            hit1 += 1
        if rank and rank <= 5:
            hit5 += 1
        rr += (1.0 / rank) if rank else 0.0
        if not rank:
            misses.append({"q": row["q"], "want": sorted(want), "got": ids[:3]})
    n = graded or 1
    return jsonify(_tr_payload({"ok": True, "n": len(rows), "labeled": graded,
                                "recall@1": round(hit1 / n, 3),
                                "recall@5": round(hit5 / n, 3),
                                "mrr": round(rr / n, 3),
                                "misses": misses[:5]}))


@bp.post("/api/kb/actions/<aid>/commit")
def api_kb_action_commit(aid: str):
    """批准：真的落到词表 / 待办 / 评测集。"""
    from . import kb_feedback as fb
    payload = request.get_json(silent=True) or {}
    try:
        act = fb.commit_action(home_dir(), aid, by=_actor(), values=payload.get("values") or {})
    except KeyError:
        return _error(FactoryError("kb_action_missing", "这条已经不在待办里了", "", 404))
    except ValueError as exc:
        return _error(FactoryError("kb_action_done", str(exc), "", 400))
    # 词表改了，检索要立刻用上新词，别等重启
    try:
        rt = _kb()._ensure()
        if rt is not None and hasattr(rt, "reload_terms"):
            rt.reload_terms()
    except Exception:      # noqa: BLE001
        pass
    return jsonify(_tr_payload({"ok": True, "action": act}))


@bp.post("/api/kb/actions/<aid>/drop")
def api_kb_action_drop(aid: str):
    """不采纳：这条不再提。"""
    from . import kb_feedback as fb
    try:
        act = fb.drop_action(home_dir(), aid, by=_actor())
    except KeyError:
        return _error(FactoryError("kb_action_missing", "这条已经不在待办里了", "", 404))
    return jsonify(_tr_payload({"ok": True, "action": act}))


@bp.get("/api/kb/doc")
def api_kb_doc():
    """点开一张卡片看全文。只读，不落库。"""
    doc_id = str(request.args.get("id") or "").strip()
    q = str(request.args.get("q") or "")
    if doc_id:
        try:
            from . import kb_feedback as _fb
            _fb.log(home_dir(), {"kind": "open", "q": q, "id": doc_id,
                                 "chat": str(request.args.get("chat") or "")})
        except Exception:      # noqa: BLE001
            pass
    got = _kb().doc(doc_id, q=q)
    if not got.get("ok"):
        return jsonify(_tr_payload({"ok": False, "error": got.get("error") or "取不到"})), 404
    return jsonify(_tr_payload({"ok": True, **got}))


@bp.get("/api/matter/list")
def api_matter_list():
    """已登记的事项台账：一类事一张表。页面拿它填「换成哪张表」，Agent 走 MCP 同名工具。"""
    from . import matters as _m
    items = _m.list_matters(with_rows=bool(request.args.get("rows")))
    return jsonify(_tr_payload({"ok": True, "store": str(_m.store_path()), "matters": items}))


@bp.post("/api/matter/append")
def api_matter_append():
    """会话里的表单点「确认写入」：直接落表，不再绕 Agent 一轮。

    写和 Agent 的 MCP 工具走的是同一个 `matters.append`，两条路必须一致——
    页面上改完的值就是最终值，不让它的理解再改一遍。
    """
    from . import matters as _m
    payload = request.get_json(silent=True) or {}
    matter = str(payload.get("matter") or "").strip()
    values = payload.get("values") or {}
    if not matter:
        return _error(FactoryError("matter_empty", "没说要记到哪类事项", "先选一个事项", 400))
    if not isinstance(values, dict) or not any(str(v).strip() for v in values.values()):
        return _error(FactoryError("matter_values", "表单是空的", "至少填一个字段", 400))
    try:
        got = _m.append(matter=matter, values=values, when=str(payload.get("when") or ""),
                        options=payload.get("options") if isinstance(payload.get("options"), dict) else None)
    except _m.MatterError as exc:
        return _error(FactoryError("matter_append_failed", str(exc),
                                   getattr(exc, "hint", ""), 400))
    return jsonify(_tr_payload(got))


@bp.get("/api/matter/drafts")
def api_matter_drafts():
    """还没批准写入的草案。会话页轮询这个，把新草案渲染成可编辑的批准卡。"""
    from . import matters as _m
    chat = str(request.args.get("chat") or "")
    items = _m.list_drafts(chat=chat)
    # 顺手带上「这个对象以前来过几次、后来怎么了」：人拍板时最想知道的是这个，
    # 而数据本来就在台账里，不该让他再去查一遍。查不到就留空，不编。
    for rec in items:
        if str(rec.get("kind") or "matter") != "matter":
            continue
        try:
            rec["history"] = _m.object_history(rec=rec)
        except Exception:      # noqa: BLE001 - 历史查不到不影响草案本身
            rec["history"] = ""
    return jsonify({"ok": True, "drafts": items})


@bp.post("/api/matter/draft/commit")
def api_matter_draft_commit():
    """批准：按（可能改过的）值落地。台账草案写进表，发送草案推到通道。"""
    from . import matters as _m
    payload = request.get_json(silent=True) or {}
    values = payload.get("values")
    draft_id = str(payload.get("id") or "")
    rec = _m.load_draft(draft_id=draft_id)
    if not rec:
        return _error(FactoryError("matter_commit_failed", "这份草案已经不在了",
                                   "可能已经批过或被退回；刷新一下看最新的", 400))
    if str(rec.get("kind") or "matter") == "notify":
        # 「发到通道」：正文可以是人改过的，通道用草案上记的那个。
        # 发出去就收不回来（群机器人没有撤回），所以这里不提供撤销，只报结果。
        text = ""
        if isinstance(values, dict):
            text = str(values.get("__text") or "").strip()
        text = text or str(rec.get("text") or "").strip()
        if not text:
            return _error(FactoryError("notify_empty", "正文是空的，没发",
                                       "写一点内容再点发送", 400))
        channel = str(rec.get("channel") or "")
        # 通道也可以直接写地址：会话说「发到这个 http://…」时，人不会先去 config.json
        # 注册一个通道名，裸 URL 就按通用 webhook 发。
        if channel.startswith(("http://", "https://")):
            from ..channels.webhook import Channel as _Webhook
            # payload 形状跟着地址走：钉钉/企微要 msgtype 包一层，Slack 和大多数
            # 自定义 webhook 只认 {"text": ...}。
            low = channel.lower()
            kind = ("dingtalk" if "dingtalk" in low else
                    "wecom" if "weixin" in low else
                    "slack" if "slack" in low else "slack")
            try:
                _Webhook({"url": channel, "kind": kind}, None).send(
                    {"kind": "notice", "text": text, "card": None})
            except Exception as exc:
                return _error(FactoryError("notify_failed", f"没发出去：{exc}",
                                           "检查这个地址能不能 POST、对方是否收 text 字段", 400))
            _m.drop_draft(draft_id=draft_id)
            return jsonify({"ok": True, "kind": "notify", "channel": channel,
                            "text": text, "sent": [{"channel": channel, "ok": True}],
                            "message": f"已发到 {channel}"})
        source = current_app.extensions.get("al_source")
        notifier = getattr(source, "notifier", None)
        if notifier is None:
            # factory 这边的 al_source 是 HttpSource，不是 hub；拿不到常驻实例就
            # 按当前 config.json 现造一个轻量的：webhook 通道是无状态的，发完即弃没问题。
            from ..channels import Notifier
            from ..config import home_dir, load_json

            class _Cfg:
                pass
            cfg = _Cfg()
            data = load_json(Path(home_dir()) / "config.json")
            cfg.channels = dict(data.get("channels") or {})
            cfg.notify = list(data.get("notify") or [])
            notifier = Notifier(cfg)
        results = notifier.deliver({"kind": "notice", "text": text, "card": None},
                                   names=[channel])
        ok = any(r.get("ok") for r in results)
        if not ok:
            err = next((r.get("error") for r in results if not r.get("ok")), "")
            return _error(FactoryError("notify_failed", f"没发出去：{err}",
                                       "检查通道配置里的 url 和网络", 400))
        _m.drop_draft(draft_id=draft_id)
        return jsonify({"ok": True, "kind": "notify", "channel": channel,
                        "text": text, "sent": results,
                        "message": f"已发到「{channel}」"})
    try:
        got = _m.commit_draft(draft_id=draft_id,
                              values=values if isinstance(values, dict) else None,
                              by=str(payload.get("by") or ""))
    except _m.MatterError as exc:
        return _error(FactoryError("matter_commit_failed", str(exc),
                                   getattr(exc, "hint", ""), 400))
    return jsonify(_tr_payload(got))


@bp.post("/api/matter/draft/drop")
def api_matter_draft_drop():
    """退回：这条不写了。草案删掉，表从头到尾没被碰过。"""
    from . import matters as _m
    payload = request.get_json(silent=True) or {}
    gone = _m.drop_draft(draft_id=str(payload.get("id") or ""))
    return jsonify({"ok": True, "dropped": bool(gone)})


@bp.get("/api/rule/drafts")
def api_rule_drafts():
    """还没确认的规则草案。会话页把它渲染成「四行 + 试一次 + 这样建」。"""
    from . import rule_draft as _rd
    chat = str(request.args.get("chat") or "")
    items = _rd.list_drafts(chat=chat)
    for rec in items:
        rec["human"] = _rd.human(rec.get("rule") or {})
    return jsonify({"ok": True, "drafts": items})


@bp.post("/api/rule/draft/preview")
def api_rule_draft_preview():
    """试一次：只算，不派活、不写表、不发消息。

    人在卡上改过提示词时，body 里带 rule 就按改过的判——试的是他眼前这一版。
    """
    from . import rule_draft as _rd
    payload = request.get_json(silent=True) or {}
    rule = payload.get("rule")
    if not isinstance(rule, dict):
        rec = _rd.load(str(payload.get("id") or ""))
        if not rec:
            return _error(FactoryError("rule_draft_gone", "这份草案已经不在了",
                                       "刷新一下看最新的", 400))
        rule = rec.get("rule") or {}
    sample = payload.get("sample")
    got = _rd.preview(rule, sample=sample if isinstance(sample, dict) else None)
    return jsonify(dict(got, ok=True))


@bp.post("/api/rule/draft/commit")
def api_rule_draft_commit():
    """这样建：写进 rules.json（写盘后内核会热重载）。"""
    from . import rule_draft as _rd
    payload = request.get_json(silent=True) or {}
    rule = payload.get("rule")
    try:
        got = _rd.commit(rid=str(payload.get("id") or ""),
                         rule=rule if isinstance(rule, dict) else None)
    except ValueError as exc:
        return _error(FactoryError("rule_commit_failed", str(exc),
                                   "改一下名字，或者先说「改一下 XX」", 400))
    return jsonify(dict(got, message=f"规则「{got.get('name')}」已生效"))


@bp.post("/api/rule/draft/drop")
def api_rule_draft_drop():
    """不要了：草案删掉，rules.json 从头到尾没被碰过。"""
    from . import rule_draft as _rd
    payload = request.get_json(silent=True) or {}
    return jsonify({"ok": True, "dropped": bool(_rd.drop(rid=str(payload.get("id") or "")))})


@bp.post("/api/matter/delete")
def api_matter_delete():
    """撤销刚写的那一行。"""
    from . import matters as _m
    payload = request.get_json(silent=True) or {}
    try:
        got = _m.delete_row(matter=str(payload.get("matter") or ""),
                            row=int(payload.get("row") or 0),
                            expect=str(payload.get("key") or ""))
    except _m.MatterError as exc:
        return _error(FactoryError("matter_delete_failed", str(exc),
                                   getattr(exc, "hint", ""), 400))
    return jsonify(_tr_payload(got))


@bp.post("/api/matter/schema")
def api_matter_schema():
    """改这张表的表头：加字段 / 改名 / 改类型 / 停用 / 真删列。

    表单卡右上角的「+ 字段」和 Excel 里手工改完表头后的「从表读回」都走这里。
    """
    from . import matters as _m
    payload = request.get_json(silent=True) or {}
    try:
        got = _m.set_fields(matter=str(payload.get("matter") or ""),
                            fields=payload.get("fields") or [],
                            drop=payload.get("drop") or [])
    except _m.MatterError as exc:
        return _error(FactoryError("matter_schema_failed", str(exc),
                                   getattr(exc, "hint", ""), 400))
    return jsonify(_tr_payload(got))


@bp.get("/api/matter/aggregate")
def api_matter_aggregate():
    """按周期把一张表压成指标序列：KR 取数、洞察出图都读这里。"""
    from . import matters as _m
    try:
        got = _m.aggregate(matter=str(request.args.get("matter") or ""),
                           agg=str(request.args.get("agg") or "count"),
                           period=str(request.args.get("period") or "month"),
                           field=str(request.args.get("field") or ""),
                           truthy=(str(request.args.get("truthy") or "").strip() or None),
                           date_field=str(request.args.get("date_field") or ""),
                           group_by=str(request.args.get("group_by") or ""))
    except _m.MatterError as exc:
        return _error(FactoryError("matter_aggregate_failed", str(exc),
                                   getattr(exc, "hint", ""), 400))
    return jsonify(_tr_payload(got))


# ---------- 看板：存「要什么视图」，每次打开现取数 ----------

@bp.get("/api/views")
def api_views_list():
    """列出看板。带 project 只返回钉在这个项目上的。"""
    from . import views as _v
    try:
        items = _v.list_views(project=str(request.args.get("project") or ""))
    except _v.ViewError as exc:
        return _error(FactoryError("views_read_failed", str(exc),
                                   getattr(exc, "hint", ""), 400))
    return jsonify({"views": items})


@bp.post("/api/views")
def api_views_save():
    """新建或改一张看板。带 id 是改，不带是建。"""
    from . import views as _v
    body = request.get_json(silent=True) or {}
    try:
        view = _v.upsert(view=dict(body))
    except _v.ViewError as exc:
        return _error(FactoryError("view_invalid", str(exc),
                                   getattr(exc, "hint", ""), 400))
    return jsonify({"view": view})


@bp.delete("/api/views/<vid>")
def api_views_delete(vid: str):
    from . import views as _v
    try:
        ok = _v.delete(vid=vid)
    except _v.ViewError as exc:
        return _error(FactoryError("views_write_failed", str(exc),
                                   getattr(exc, "hint", ""), 400))
    if not ok:
        return _error(FactoryError("view_missing", "没有这张看板，可能已经被删掉了",
                                   "刷新一下列表", 404))
    return jsonify({"ok": True})


@bp.get("/api/views/sources")
def api_views_sources():
    """新建看板时「读哪张表」的候选项：事项台账，或者连接器里的一张表。

    连接器只列有「种」的那个——没有种类说明它没有表可读（比如只实现了 issues 的）。
    """
    from . import matters as _m
    from .. import connectors as conn

    matters: list[str] = []
    try:
        for item in _m.list_matters():
            name = str((item or {}).get("matter") or "")
            if name:
                matters.append(name)
    except Exception:  # noqa: BLE001 - 还没登记过台账就是空列表
        matters = []
    groups = []
    for c in _connectors_brief():
        kinds = [{"id": str(k.get("id") or ""), "label": str(k.get("label") or k.get("id") or "")}
                 for k in (c.get("kinds") or []) if k.get("id")]
        if kinds:
            groups.append({"id": c["id"], "name": c.get("name") or c["id"], "kinds": kinds})
    return jsonify({"ok": True, "matters": matters, "connectors": groups})


@bp.get("/api/views/tables")
def api_views_tables():
    """某个连接器下能当数据源的表。

    表长什么样是插件的事（xlsx 是「文件::工作表」），这里只把插件自己 `search()`
    给的候选整理成下拉要的 value/label，不替它猜。
    """
    from .. import connectors as conn
    from urllib.parse import unquote

    cid = str(request.args.get("connector") or "")
    kind = str(request.args.get("kind") or "")
    if not cid:
        return _error(FactoryError("connector_missing", "先选一个连接器", "", 400))
    try:
        items = conn.plugin_call(cid, "search", kind, "", 200)
    except conn.ConnectorError as exc:
        return _error(FactoryError("view_tables_failed", str(exc),
                                   getattr(exc, "hint", ""), 400))
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        # 插件给的 key 就是「填进 rows() 的那串」原样（xlsx 是 文件::工作表），
        # 直接用它，别在这里按 ref 的编码规则再解一遍——ref 里带 %20，人读不懂。
        value = str(it.get("key") or "")
        if not value:
            bits = str(it.get("ref") or "").split(":", 3)
            value = unquote(bits[3]) if len(bits) == 4 else ""
        if not value:
            continue
        out.append({"value": value, "label": str(it.get("label") or value)})
    return jsonify({"ok": True, "tables": out, "kind": kind})


@bp.get("/api/views/<vid>/data")
def api_views_data(vid: str):
    """这张看板此刻的数据。页面每次打开都读这里，所以看板永远是实时的。"""
    from . import views as _v
    try:
        got = _v.data(vid=vid)
    except _v.ViewError as exc:
        return _error(FactoryError("view_data_failed", str(exc),
                                   getattr(exc, "hint", ""), 400))
    return jsonify(got)


def _kb_runner(agent: str = "", on_line=None):
    """给归纳用的一次性 Agent 调用：只写字，不给它工具，不许它动手改东西。

    为什么不复用 assistant.handle：那条路会解析 {action,args} 并按白名单执行，
    归纳只需要一段中文。这里直接调底层 _agent，拿到文本就回，动作面为零。
    """
    from pathlib import Path
    import tempfile

    svc = _svc()

    def run(prompt: str) -> str:
        scratch = Path(tempfile.gettempdir()) / "autoloop-kb"
        scratch.mkdir(parents=True, exist_ok=True)
        task = scratch / "prompt.txt"
        # 命令行 Agent 常把换行吃掉：落成文件，只让它读文件
        task.write_text(prompt, encoding="utf-8", newline="\n")
        shim = ("读取 %s 这个文件，严格按里面的要求回答，只输出答案正文。" % task)
        res = svc._agent(shim, str(scratch), "kb-sum-%d" % int(time.time() * 1000),
                         agent=agent or "", timeout=120, with_memory=False,
                         on_line=on_line)
        if not res.get("ok"):
            raise RuntimeError(str(res.get("error") or "Agent 调用失败")[:200])
        return str(res.get("output") or "")

    return run



@bp.post("/api/kb/sum")
def api_kb_sum():
    """把检索到的几条串成一段话（流式）。

    归纳要等 Agent 跑完才有字，十几到几十秒。所以拆成三段推：
    先推状态（还在读）、再推 Agent 的原始输出行（真在动，不是转圈）、
    最后按块推文字——和 assistant/stream 的观感保持一致。
    """
    payload = request.get_json(silent=True) or {}
    q = str(payload.get("q") or "").strip()
    if not q:
        return _error(FactoryError("kb_empty", "要归纳哪一句？", "先问一句再点归纳", 400))
    chats = _chats()
    cid = str(payload.get("chat") or "").strip()
    if not (cid and chats.exists(cid)):
        return _error(FactoryError("kb_no_chat", "这段会话还没建", "先在页面上发一句", 400))
    kb = _kb()
    box: queue.Queue = queue.Queue()
    # 服务实例和 app 都在请求里先抓住：后台线程里再摸 Flask 的 current_app 会炸
    app = current_app._get_current_object()
    run = _kb_runner(str(payload.get("agent") or ""),
                     on_line=lambda s: box.put({"type": "log", "line": str(s)[:140]}))

    def work() -> None:
        try:
            with app.app_context():
                res = kb.summarize(q, run, pid=str(payload.get("project") or ""))
        except Exception as exc:  # noqa: BLE001
            box.put({"type": "error", "message": str(exc)[:200]})
            return
        if not res.get("ok"):
            box.put({"type": "error", "message": str(res.get("error") or "归纳失败")})
            return
        box.put({"type": "_text", "res": res})

    threading.Thread(target=work, daemon=True).start()

    def gen():
        t0 = time.time()
        yield "data: " + json.dumps({"type": "start"}, ensure_ascii=False) + "\n\n"
        while True:
            try:
                item = box.get(timeout=15)
            except queue.Empty:
                yield "data: " + json.dumps(
                    {"type": "tick", "sec": round(time.time() - t0)}, ensure_ascii=False) + "\n\n"
                continue
            if item["type"] in {"log", "error"}:
                yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
                if item["type"] == "error":
                    return
                continue
            res = item["res"]
            text = str(res.get("text") or "")
            for i in range(0, len(text), _CHUNK):
                yield "data: " + json.dumps(
                    {"type": "delta", "text": text[i:i + _CHUNK]}, ensure_ascii=False) + "\n\n"
                time.sleep(0.02)
            cards = res.get("cards") or []
            # 只存一行小字和 sum 标记：卡片已经挂在上一轮那条消息上了，
            # 这里再存一份，那段会话刷新后就会看到两遍同样的卡片。
            meta = chats.dumps_meta({"line": "Agent 归纳 · 依据 %d 条 · %.1fs" %
                                             (len(cards), (res.get("ms") or 0) / 1000.0),
                                     "kb": {"q": q, "sum": 1, "ms": res.get("ms") or 0}})
            saved = chats.append(cid, "bot", text, meta)
            yield "data: " + json.dumps({"type": "done", "chat": cid, "mid": saved.get("id"),
                                         "ts": saved.get("ts"), "n": len(cards),
                                         "ms": res.get("ms") or 0},
                                        ensure_ascii=False) + "\n\n"
            return

    resp = Response(stream_with_context(gen()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp

