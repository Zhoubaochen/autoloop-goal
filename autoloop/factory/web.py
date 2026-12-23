"""软件工厂的 Flask 蓝图；只做 HTTP 装配，执行逻辑在 service。"""

from __future__ import annotations

import json
import os
import queue
import secrets
import threading
import time
from pathlib import Path

from flask import (Blueprint, Response, current_app, jsonify, make_response,
                   render_template, request, send_file, stream_with_context)

from autoloop import __version__
from autoloop import attachments
from autoloop import authkey
from autoloop import i18n
from autoloop.config import home_dir, load_json, save_config_value
from autoloop.log import info as log_info
from autoloop.security import role_allows

from . import calendar_view, msg_en
from . import live
from . import todos as todo_store
from . import todo_sources as todo_src
from .chats import ChatStore
from .service import FactoryError, FactoryService, _TL
from ..connectors import ConnectorError
from ..identity import IdentityStore

bp = Blueprint("factory", __name__, url_prefix="/factory")
# 分享页不挂 /factory 前缀：链接要短、要好念，/s/<slug> 就够了。
share_bp = Blueprint("share", __name__)

# 正在跑的对话轮次：轮次号 → 取消开关。页面上点「终止」就 set 一下，Agent 进程会被收掉
_CHAT_CANCEL: dict[str, threading.Event] = {}
_CHAT_LOCK = threading.Lock()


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
    """当前操作人。多机多人时由前端带 X-Factory-Actor，缺省是 local（单机兼容）。"""
    raw = request.headers.get("X-Factory-Actor")
    if not raw:
        payload = request.get_json(silent=True)
        if isinstance(payload, dict):
            raw = payload.get("actor")
    if not raw:
        raw = request.args.get("actor")
    return str(raw or "local").strip()[:64] or "local"


def _ip() -> str:
    return str(request.remote_addr or "").strip()


def _identities() -> IdentityStore:
    key = "factory_identities"
    if key not in current_app.extensions:
        # 审计那边也会按 IP 认人，共用同一个实例，别开两个库各写各的
        shared = current_app.extensions.get("al_identities")
        current_app.extensions[key] = shared or IdentityStore(
            home_dir() / "chat-identities.sqlite3")
    return current_app.extensions[key]


def _who() -> dict:
    """当前这个请求说话的是谁：IP 兜底，允许起个昵称、加条备注。

    命名按 IP 不按账号，因为很多人共用一条邀请链接；权限另行判定，昵称只影响显示。
    """
    ip = _ip()
    try:
        rec = _identities().get(ip)
    except Exception:                     # 身份库坏了也不能让会话打不开
        rec = {"ip": ip, "alias": "", "note": "", "label": ip or "未知来源",
               "isDefault": True}
    rec["ip"] = ip
    return rec


def _project_name(pid) -> str:
    """频道绑的项目叫什么名。跨机器只送这个名字过去：路径在对面没意义。"""
    key = str(pid or "").strip()
    if not key:
        return ""
    try:
        return str((_svc().get_project(key) or {}).get("name") or key)
    except Exception:  # noqa: BLE001 - 项目读不到就退回 id，别把邀请搞失败
        return key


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
    # 跨服务那几个接口：来的不是人，是另一台机器的服务，没有口令也没有角色。
    # 凭据是请求体里的邀请码，由端点自己校验，这里不能按「人要什么角色」拦。
    if (request.path or "").startswith("/factory/api/fed/"):
        return None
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
    try:
        project = _svc().create_project(request.get_json(silent=True) or {}, actor=_actor())
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "project": project}))


@bp.get("/api/projects/<pid>")
def api_project(pid: str):
    try:
        project = _svc().get_project(pid)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "project": project,
                                "metrics": _svc().metrics(pid)}))


@bp.patch("/api/projects/<pid>")
@bp.put("/api/projects/<pid>")
def api_update_project(pid: str):
    try:
        project = _svc().update_project(pid, request.get_json(silent=True) or {})
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, "project": project}))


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
        ticket = _svc().update_ticket(pid, tid, request.get_json(silent=True) or {})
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
                        agent=agent, scope=str(payload.get("chat") or ""))
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(_tr_payload({"ok": True, **result}))


# ---------------- 会话记忆 ----------------
# 聊天记录单独一个 sqlite（home/chat.sqlite3）：它跟工单事实没有一致性要求，
# 混进 facts 只会让重放变慢；但关掉页面再回来，人说的话必须还在。
def _quote_meta(raw, store=None, cid: str = "") -> dict | None:
    """「引用某条消息」：只留画得出来的三样——哪条、谁说的、说了什么。

    整段正文不复制进来（正文在库里已经有），只留一小截给人看。前端传的 id 可能是
    别人会话里的编号，所以给了 store 就核对一下这条到底在不在同一段会话/频道里，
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


def _meta_with(images: list | None = None, quote: dict | None = None) -> str:
    """消息 meta：图和引用都塞在这一个 JSON 里，老页面读到不认识的键会自己忽略。"""
    box: dict = {}
    if images:
        box["images"] = images
    if quote:
        box["quote"] = quote
    return json.dumps(box, ensure_ascii=False) if box else ""


def _chats() -> ChatStore:
    key = "factory_chats"
    if key not in current_app.extensions:
        current_app.extensions[key] = ChatStore(home_dir() / "chat.sqlite3")
    return current_app.extensions[key]


@bp.get("/api/chats")
def api_chats():
    chats = _chats()
    return jsonify(_tr_payload({"ok": True, "chats": chats.list(actor=_actor())}))


@bp.post("/api/chats")
def api_chat_create():
    payload = request.get_json(silent=True) or {}
    chat = _chats().create(title=str(payload.get("title") or ""),
                           agent=str(payload.get("agent") or ""), actor=_actor(),
                           project=str(payload.get("project") or ""))
    return jsonify(_tr_payload({"ok": True, "chat": chat}))


@bp.get("/api/chats/<cid>")
def api_chat_get(cid: str):
    chats = _chats()
    chat = chats.get(cid)
    if not chat:
        return _error(FactoryError("chat_unknown", "没有这段会话", "可能是换了机器或已被删掉", 404))
    return jsonify(_tr_payload({"ok": True, "chat": chat, "messages": chats.messages(cid),
                                "live": live.get(cid), "me": _who()}))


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
    ok = _chats().delete(cid)
    # 会话删了，它贴过的图片也别留在盘上
    if ok:
        try:
            attachments.clear_chat_images(cid)
        except Exception:  # noqa: BLE001 - 清不掉不影响删会话本身
            pass
    return jsonify(_tr_payload({"ok": bool(ok)}))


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


# ---------------- 频道 ----------------
# 频道是公开房间：一堆人 + 一个 Agent。只有 @Agent 才让它动手，动起来之后排一条队，
# 一个跑完再跑下一个，结果贴回原来那句话下面。
def _rooms():
    from .rooms import RoomStore
    key = "factory_rooms"
    if key not in current_app.extensions:
        current_app.extensions[key] = RoomStore(home_dir() / "rooms.sqlite3")
    return current_app.extensions[key]


def _room_runner():
    """一条守护线程跑队列；第一次有人用频道时才起，不用的人不占资源。"""
    from .rooms import RoomRunner
    key = "factory_room_runner"
    if key not in current_app.extensions:
        runner = RoomRunner(_rooms(), _svc, app=current_app._get_current_object())
        runner.start()
        current_app.extensions[key] = runner
    _fed_poller()
    return current_app.extensions[key]


# 每个邀请码上次来拉的时间：轮询密集时挡一下，别让远端把本机的库刷爆
_FED_PULL_AT: dict = {}
# 每个镜像频道上次手动同步的时间：页面多开时别把同一份拉取放大成好几份
_FED_SYNC_AT: dict = {}


def _fed_poller():
    """跨服务频道的同步线程：本地挂了别人的频道，就定时去对面拉新消息。"""
    from .fed import FedPoller
    key = "factory_fed_poller"
    if key not in current_app.extensions:
        poller = FedPoller(_rooms())
        poller.start()
        current_app.extensions[key] = poller
    return current_app.extensions[key]


def _base_url() -> str:
    """给出去的邀请链接用哪个地址：跟工厂分享链接同一个口径（publicUrl → 当前域名 → 局域网 IP）。"""
    fn = current_app.extensions.get("al_link_base")
    if callable(fn):
        try:
            got = str(fn() or "").strip()
            if got:
                return got.rstrip("/")
        except Exception:  # noqa: BLE001 - 取不到就退回当前域名
            pass
    return request.host_url.rstrip("/")


def _room_or_error(rid: str):
    room = _rooms().get(rid)
    if not room:
        raise FactoryError("room_unknown", "没有这个频道", "可能是删掉了，刷新一下列表", 404)
    return room


@bp.get("/api/rooms")
def api_rooms():
    # 打开频道页就算「有人在用频道」：顺手把跨服务的同步线程拉起来
    try:
        _fed_poller()
    except Exception:  # noqa: BLE001 - 起不来不能挡住列频道
        pass
    return jsonify(_tr_payload({"ok": True, "rooms": _rooms().list()}))


@bp.post("/api/rooms")
def api_room_create():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    if not name:
        return _error(FactoryError("bad_room_name", "频道得有个名字", "起个短名字，比如「产品需求」", 400))
    room = _rooms().create(name, str(payload.get("topic") or ""),
                           by=str(_who().get("label") or ""),
                           only_at=payload.get("only_at", True) is not False,
                           project=str(payload.get("project") or ""))
    _room_runner()
    return jsonify(_tr_payload({"ok": True, "room": room}))


@bp.patch("/api/rooms/<rid>")
@bp.put("/api/rooms/<rid>")
def api_room_update(rid: str):
    _room_or_error(rid)
    payload = request.get_json(silent=True) or {}
    only = payload.get("only_at", None)
    # project 不传＝不动；传空串＝解绑回到默认工作区
    room = _rooms().update(rid, payload.get("name"), payload.get("topic"),
                           None if only is None else bool(only),
                           payload.get("project"))
    return jsonify(_tr_payload({"ok": True, "room": room}))


@bp.delete("/api/rooms/<rid>")
def api_room_delete(rid: str):
    _room_or_error(rid)
    ok = _rooms().delete(rid)
    return jsonify(_tr_payload({"ok": bool(ok)}))


def _bots_state(store, rid: str) -> list[dict]:
    """远端 bot 名单 + 还在不在线：看着是「远端」，其实那台机器早就关了，很误导人。"""
    now = time.time()
    out = []
    for b in store.bots(rid):
        row = dict(b)
        online = False
        seen = str(row.get("seen") or "")
        if seen:
            try:
                online = (now - time.mktime(time.strptime(seen, "%Y-%m-%dT%H:%M:%S"))) < 90
            except ValueError:
                online = False
        row["online"] = online
        out.append(row)
    return out


@bp.get("/api/rooms/<rid>")
def api_room_get(rid: str):
    """房间现状：消息（可增量）、队列、我是谁。页面靠它轮询，别人说的话也能补上。"""
    room = _room_or_error(rid)
    store = _rooms()
    try:
        after = int(request.args.get("after") or 0)
    except (TypeError, ValueError):
        after = 0
    rows = store.messages(rid, after=after) if after > 0 else store.messages(rid, limit=300)
    me = _who()
    # 回应、置顶连着消息一起给：页面重画时不用再多问一次
    mine = str(me.get("label") or "")
    reacts = store.reacts_of(rid, [int(r["id"]) for r in rows], mine)
    return jsonify(_tr_payload({"ok": True, "room": room, "messages": rows,
                                "reacts": reacts, "pins": store.pins(rid),
                                "bots": _bots_state(store, rid),
                                "people": store.people(rid),
                                "members": store.members(rid),
                                "queue": store.queue_list(rid, live_only=True),
                                "me": me}))


@bp.post("/api/rooms/<rid>/join")
def api_room_join(rid: str):
    """打开频道就算进来了：成员名单靠这个，不光靠「谁发过言」。"""
    _room_or_error(rid)
    who = str(_who().get("label") or "").strip()
    if not who:
        return jsonify(_tr_payload({"ok": True, "members": _rooms().members(rid)}))
    store = _rooms()
    store.join(rid, who)
    return jsonify(_tr_payload({"ok": True, "members": store.members(rid),
                                "bots": store.bots(rid)}))


@bp.post("/api/rooms/<rid>/messages")
def api_room_say(rid: str):
    """在频道里说话。带 @Agent 就进队列，不带就只是聊天——不进队列、不扣额度。"""
    from .rooms import AT_AGENT
    room = _room_or_error(rid)
    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text") or "").strip()
    if not text:
        return _error(FactoryError("empty_message", "这句是空的", "写点什么再发", 400))
    store = _rooms()
    who = str(_who().get("label") or "有人")
    # 引用某条消息：存下「回的是哪句」，@Agent 时也把被引用的原文带给它
    quote = _quote_meta(payload.get("quote"), store, rid)
    meta = _meta_with(None, quote)
    # 在某条串里说话：记下根消息号，回答也落回同一条串
    try:
        root = int(payload.get("thread") or 0)
    except (TypeError, ValueError):
        root = 0
    if root and store.message(rid, root):
        box = json.loads(meta) if meta else {}
        box["thread"] = root
        meta = json.dumps(box, ensure_ascii=False)
    msg = store.append(rid, "user", text, who=who, meta=meta)
    queued = None
    # only_at 关掉的频道：不带 @ 也让它动手（老用法，给「一个人用」的房间留个后门）
    asked = bool(AT_AGENT.search(text)) or not int(room.get("only_at") or 0)
    if asked:
        _room_runner()
        # 这个频道是本机 Agent 在干；镜子频道走的是 fed.pull 那条路，署远端 bot 的名字
        queued = store.queue_add(rid, int(msg.get("id") or 0), who, text, agent="Agent")
        # 前面还有几条：0 就是「轮到它了」
        queued["position"] = store.queue_position(int(queued["id"]))
    return jsonify(_tr_payload({"ok": True, "message": msg, "queued": queued}))


@bp.post("/api/rooms/<rid>/say-remote")
def api_room_say_remote(rid: str):
    """在镜子频道里说一句：落本地，同时贴到对面那台机器的频道里。

    盖的名字是这个镜子对的 bot（`abc@bot`）——A 那边只认这张脸。
    """
    room = _room_or_error(rid)
    if not int(room.get("federated") or 0):
        return _error(FactoryError("not_federated", "这个频道就在本机",
                                   "直接在本机频道里说话就行", 400))
    if str(room.get("remote_state") or "") == "removed":
        return _error(FactoryError("bot_removed", "对面已经把这个频道收回了",
                                   "这里说的话传不过去，重新让对面邀请一次", 409))
    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text") or "").strip()
    if not text:
        return _error(FactoryError("empty_message", "这句是空的", "写点什么再发", 400))
    if len(text) > 8000:
        return _error(FactoryError("too_long", "这条太长了（超过 8000 字）",
                                   "拆成几条发，或者发文件", 413))
    store = _rooms()
    bot = str(room.get("remote_bot") or "").strip() or "远端"
    from . import fed
    try:
        res = fed.push_reply(store, room, text)
    except fed.FedError as exc:
        return _error(FactoryError("fed_say_failed", str(exc), exc.hint, 400))
    except OSError as exc:
        return _error(FactoryError("fed_unreachable", f"对面连不上：{exc}",
                                   "确认对面那台机器的服务还开着", 502))
    meta = json.dumps({"fed_id": int(res.get("id") or 0), "fed_out": 1,
                       "fed_by": bot}, ensure_ascii=False)
    msg = store.append(rid, "bot", text, who=bot, meta=meta)
    return jsonify(_tr_payload({"ok": True, "message": msg,
                                "remote_id": int(res.get("id") or 0)}))


@bp.post("/api/rooms/<rid>/messages/<int:mid>/reacts")
def api_room_react(rid: str, mid: int):
    """给一条消息表态：看过 / 已办 / 想法。同一个人再点一次就是撤掉。"""
    _room_or_error(rid)
    store = _rooms()
    if not store.message(rid, mid):
        return _error(FactoryError("message_unknown", "没有这条消息", "刷新一下频道", 404))
    payload = request.get_json(silent=True) or {}
    kind = str(payload.get("kind") or "").strip()
    if not kind:
        return _error(FactoryError("kind_required", "没说是哪种回应", "点图标就行", 400))
    who = str(_who().get("label") or "有人")
    rows = store.react(rid, mid, who, kind)
    return jsonify(_tr_payload({"ok": True, "msg": mid, "reacts": rows}))


@bp.post("/api/rooms/<rid>/pins")
def api_room_pin(rid: str):
    """把一条钉到频道头上：置顶只存「哪条被谁钉的」，正文还在消息里。"""
    _room_or_error(rid)
    store = _rooms()
    payload = request.get_json(silent=True) or {}
    try:
        mid = int(payload.get("mid") or 0)
    except (TypeError, ValueError):
        mid = 0
    if not mid or not store.message(rid, mid):
        return _error(FactoryError("message_unknown", "没有这条消息", "刷新一下频道", 404))
    store.pin(rid, mid, str(_who().get("label") or ""))
    return jsonify(_tr_payload({"ok": True, "pins": store.pins(rid)}))


@bp.delete("/api/rooms/<rid>/pins/<int:mid>")
def api_room_unpin(rid: str, mid: int):
    _room_or_error(rid)
    store = _rooms()
    ok = store.unpin(rid, mid)
    return jsonify(_tr_payload({"ok": bool(ok), "pins": store.pins(rid)}))


@bp.post("/api/rooms/queue/<int:qid>/cancel")
def api_room_queue_cancel(qid: int):
    """撤掉一条还没开跑的。跑起来的那条不在这儿撤（那是 Agent 的终止）。"""
    ok = _rooms().queue_cancel(qid)
    if not ok:
        return _error(FactoryError("queue_not_cancellable", "这条已经跑起来了，撤不掉",
                                   "等它跑完，或者去系统参数里停掉 Agent", 409))
    return jsonify(_tr_payload({"ok": True}))


# ---------------- 跨服务的频道：把别的机器上的 bot 拉进来 ----------------
@bp.get("/fed")
def fed_landing():
    """邀请链接点开落在这儿：只告诉人「这串要粘到对方那边」，不放频道内容。"""
    from markupsafe import escape
    from . import fed
    code = str(request.args.get("c") or request.args.get("code") or "").strip()
    rec = _rooms().invite_get(code) if code else None
    room = _rooms().get(str(rec["room"])) if rec else None
    if not rec or not room:
        body = ("<p>这张邀请已经失效了：可能过期，也可能被撤销。</p>"
                "<p>让对方在那个频道里重新点一次「邀请别的机器」。</p>")
        head = "邀请失效"
    else:
        body = ("<p>频道：<b># %s</b>　以 <b>@%s</b> 的身份加入</p>"
                "<p>把这整串复制给对方，在他那台机器的 <b>频道 → 加入别人的频道</b> 里粘上：</p>"
                "<p><code>%s</code></p>"
                "<p>他加入之后，这里的人 <b>@%s</b> 就是在给那台机器的 Agent 派活。</p>") % (
                    escape(room.get("name") or ""), escape(rec.get("bot") or ""),
                    escape(fed.make_link(_base_url(), code)), escape(rec.get("bot") or ""))
        head = "把这条发给对方那台机器"
    html = ("<!doctype html><meta charset='utf-8'><title>" + head + "</title>"
            "<style>body{font:14px/1.7 -apple-system,'Segoe UI','Microsoft YaHei',sans-serif;"
            "max-width:560px;margin:64px auto;padding:0 20px;color:#1d2733}"
            "code{display:block;padding:10px 12px;background:#f6f8fa;border:1px solid #e3e8ee;"
            "border-radius:8px;word-break:break-all;font-size:12.5px}h2{font-size:16px}</style>"
            "<h2>" + head + "</h2>" + body)
    return html
@bp.post("/api/rooms/<rid>/invite")
def api_room_invite(rid: str):
    """发一张邀请：别的机器的 Agent 凭这串加入这个频道，用 bot 这个名字说话。"""
    _room_or_error(rid)
    payload = request.get_json(silent=True) or {}
    bot = str(payload.get("bot") or "").strip() or "abc@bot"
    if "@" not in bot:
        return _error(FactoryError("bad_bot_name", "bot 名字建议写成 abc@bot",
                                   "带上 @bot，别人 @ 的时候不会跟人名混", 400))
    try:
        hours = int(payload.get("hours") or 72)
    except (TypeError, ValueError):
        hours = 72
    rec = _rooms().invite(rid, bot=bot, by=str(_who().get("label") or ""), hours=hours)
    from .fed import make_link
    return jsonify(_tr_payload({"ok": True, "code": rec["code"], "bot": rec["bot"],
                                "expires": rec["expires"],
                                "link": make_link(_base_url(), rec["code"])}))


@bp.get("/api/rooms/<rid>/invite")
def api_room_invites(rid: str):
    _room_or_error(rid)
    store = _rooms()
    from .fed import make_link
    base = _base_url()
    rows = [{"code": r["code"], "bot": r.get("bot") or "", "expires": r.get("expires") or "",
             "link": make_link(base, r["code"])} for r in store.invites(rid)]
    return jsonify(_tr_payload({"ok": True, "invites": rows, "bots": store.bots(rid)}))


@bp.delete("/api/rooms/<rid>/invite/<code>")
def api_room_invite_revoke(rid: str, code: str):
    _room_or_error(rid)
    ok = _rooms().invite_revoke(code)
    return jsonify(_tr_payload({"ok": bool(ok)}))


@bp.delete("/api/rooms/<rid>/bots/<name>")
def api_room_bot_remove(rid: str, name: str):
    """把一个远端 bot 请出去：它手上的 code 一起作废，频道里也不再显示它。"""
    _room_or_error(rid)
    store = _rooms()
    ok = store.bot_leave(rid, name)
    # 只删成员不撤邀请，等于「请出去以后还能自己回来」——踢人要踢干净
    store.invite_revoke_bot(rid, name)
    return jsonify(_tr_payload({"ok": bool(ok), "bots": store.bots(rid)}))


def _invite_or_error():
    """从请求里取 code 并换成邀请记录：这是 fed 那几个接口唯一的口令。"""
    payload = request.get_json(silent=True) or {}
    code = str(payload.get("code") or request.args.get("code") or "").strip()
    if not code:
        raise FactoryError("code_required", "没带邀请码", "用频道页发的那种邀请链接", 400)
    inv = _rooms().invite_get(code)
    if not inv:
        raise FactoryError("code_invalid", "邀请码无效或已过期",
                           "让对面重新发一张邀请链接", 401)
    return inv


@bp.post("/api/fed/handshake")
def api_fed_handshake():
    """B 端来报到：验证 code，登记这个 bot 是频道成员，把最近的消息给它。"""
    inv = _invite_or_error()
    payload = request.get_json(silent=True) or {}
    inst = str(payload.get("instance") or "").strip()
    if not _invite_claim(inv, inst):
        return _error(FactoryError("invite_taken", "这张邀请已经被另一台机器用了",
                                   "让对面再发一张新的邀请链接，一张邀请只给一台机器", 409))
    # bot 名字以邀请为准：请求体里自报的名字只能用来核对，不能用来改名。
    # 否则拿着 abc 的 code 就能以 xyz@bot 的身份替别人说话。
    bot = _bot_from_invite(inv, payload.get("bot"))
    store = _rooms()
    rid = str(inv["room"])
    room = store.get(rid)
    if not room:
        return _error(FactoryError("room_unknown", "这个频道已经不在了", "让对面重新建", 404))
    store.bot_join(rid, bot, url=str(payload.get("url") or ""), invite=str(inv["code"]))
    from . import fed
    got = fed.host_messages(store, rid, after=0, limit=60)
    # 只带项目名字过去，不带路径：路径在这台机器上有意义，在那台机器上没有。
    # B 那边要靠这个名字告诉人「对面在哪个项目里干活，这台机器上没有」。
    return jsonify(_tr_payload({"ok": True, "bot": bot,
                                "room": {"id": rid, "name": room.get("name"),
                                         "topic": room.get("topic") or "",
                                         "project_name": _project_name(room.get("project"))},
                                "messages": got["messages"], "cursor": got["cursor"]}))


def _invite_claim(inv: dict, instance: str) -> bool:
    """一张邀请只认一台机器（老邀请没带 instance 的照旧放行）。"""
    if not str(instance or "").strip():
        return True
    return _rooms().invite_claim(str(inv.get("code") or ""), instance) == "ok"


def _bot_from_invite(inv: dict, asked) -> str:
    """凭证上写的是谁，就只能是誰。请求体里的名字只能对上，不能改。"""
    bound = str(inv.get("bot") or "").strip()
    want = str(asked or "").strip()
    if bound and want and want != bound:
        raise FactoryError("bot_mismatch",
                           f"这张邀请是给 {bound} 的，不能说成 {want}",
                           "用邀请上写的那个名字，或者让对面重新发一张", 403)
    bot = bound or want
    if not bot:
        raise FactoryError("bot_required", "没说自己是哪个 bot", "比如 abc@bot", 400)
    return bot[:40]


def _fed_pull_gap(code: str, gap: float = 1.5) -> bool:
    """同一个 code 太频繁地拉就挡一下。

    只挡「上次拉空了还接着来」的那种空转：上次有货说明对面在追积压，放行。
    """
    now = time.time()
    last, had = _FED_PULL_AT.get(code) or (0.0, 0)
    return not (now - last < gap and int(had or 0) == 0)


def _fed_pull_note(code: str, count: int) -> None:
    _FED_PULL_AT[code] = (time.time(), int(count or 0))


@bp.get("/api/fed/pull")
def api_fed_pull():
    """B 端来拉新消息。只给这个频道的消息，别的什么都给不了。"""
    inv = _invite_or_error()
    if not _invite_claim(inv, str(request.args.get("instance") or "").strip()):
        return _error(FactoryError("invite_taken", "这张邀请已经被另一台机器用了",
                                   "让对面再发一张新的邀请链接", 409))
    try:
        after = int(request.args.get("after") or 0)
    except (TypeError, ValueError):
        after = 0
    rid = str(inv["room"])
    bot = str(inv.get("bot") or "").strip()
    store = _rooms()
    room = store.get(rid)
    if not room:
        return _error(FactoryError("room_unknown", "这个频道已经不在了", "让对面重新建", 404))
    # 被请出去了：还留着 code 也不能再读这个频道的消息
    if bot and not any(str(b.get("name") or "") == bot for b in store.bots(rid)):
        return _error(FactoryError("bot_removed", f"你（{bot}）已经被移出这个频道",
                                   "让频道里的人重新邀请一次", 403))
    if not _fed_pull_gap(str(inv["code"])):
        return jsonify(_tr_payload({"ok": True, "messages": [], "cursor": after,
                                    "truncated": False, "throttled": True,
                                    "room": {"name": room.get("name"),
                                             "topic": room.get("topic") or ""}}))
    store.bot_touch(rid, bot)
    from . import fed
    got = fed.host_messages(store, rid, after=after)
    _fed_pull_note(str(inv["code"]), len(got.get("messages") or []))
    return jsonify(_tr_payload({"ok": True, "room": {"name": room.get("name"),
                                                     "topic": room.get("topic") or ""},
                                **got}))


@bp.post("/api/fed/say")
def api_fed_say():
    """B 端把回答贴回来：这条消息在 A 这边的作者就是这个 bot。"""
    inv = _invite_or_error()
    payload = request.get_json(silent=True) or {}
    if not _invite_claim(inv, str(payload.get("instance") or "").strip()):
        return _error(FactoryError("invite_taken", "这张邀请已经被另一台机器用了",
                                   "让对面再发一张新的邀请链接", 409))
    bot = _bot_from_invite(inv, payload.get("bot"))
    store = _rooms()
    rid = str(inv["room"])
    if not store.get(rid):
        return _error(FactoryError("room_unknown", "这个频道已经不在了", "让对面重新建", 404))
    if bot and not any(str(b.get("name") or "") == bot for b in store.bots(rid)):
        return _error(FactoryError("bot_removed", f"你（{bot}）已经被移出这个频道",
                                   "让频道里的人重新邀请一次", 403))
    from . import fed
    try:
        got = fed.host_say(store, rid, bot, str(payload.get("text") or ""),
                          reply_to=int(payload.get("reply_to") or 0))
    except fed.FedError as exc:
        return _error(FactoryError("fed_say_failed", str(exc), exc.hint, 400))
    store.bot_touch(rid, bot)
    return jsonify(_tr_payload({"ok": True, **got}))


@bp.post("/api/rooms/join-remote")
def api_room_join_remote():
    """B 端加入：粘一条邀请链接，本机就把那个频道挂过来（只读镜像 + 可被 @ 干活）。"""
    payload = request.get_json(silent=True) or {}
    link = str(payload.get("link") or "").strip()
    bot = str(payload.get("bot") or "").strip()
    from . import fed
    if not bot:
        return _error(FactoryError("bot_required", "给自己起个名字",
                                   "比如 abc@bot，对面 @ 的就是这个名字", 400))
    if "@" not in bot:
        return _error(FactoryError("bad_bot_name", "bot 名字建议写成 abc@bot",
                                   "带上 @bot，别人 @ 的时候不会跟人名混", 400))
    try:
        got = fed.join(_rooms(), link, bot)
    except fed.FedError as exc:
        # 对面说的是什么错，就照原样转出去：冒充 / 邀请被别的机器用了，得能分开看
        code = str(getattr(exc, "code", "") or "") or "fed_join_failed"
        status = 409 if code == "invite_taken" else 403 if code == "bot_mismatch" else 400
        return _error(FactoryError(code, str(exc), exc.hint, status))
    except ValueError as exc:
        return _error(FactoryError("bad_link", str(exc), "复制整条邀请链接过来", 400))
    except OSError as exc:
        return _error(FactoryError("fed_unreachable", f"连不上对面：{exc}",
                                   "确认对面服务在跑、地址和端口对得上、防火墙放过", 502))
    _room_runner()
    return jsonify(_tr_payload({"ok": True, "room": got["room"], "bot": got["bot"],
                                "base": got["base"], "messages": got["messages"]}))


@bp.post("/api/rooms/<rid>/fed-sync")
def api_room_fed_sync(rid: str):
    """手动催一次同步（页面点刷新时用，别等轮询）。

    页面每 2.5 秒会 tick 一次；三个标签页开着就是三份并发拉取。
    这里按房间挡到 2 秒一次，多的直接回「刚同步过」。
    """
    room = _room_or_error(rid)
    if not int(room.get("federated") or 0):
        return jsonify(_tr_payload({"ok": True, "added": 0, "queued": 0}))
    now = time.time()
    if now - float(_FED_SYNC_AT.get(rid) or 0) < 2.0:
        return jsonify(_tr_payload({"ok": True, "added": 0, "queued": 0, "throttled": True}))
    _FED_SYNC_AT[rid] = now
    from . import fed
    got = fed.pull(_rooms(), room)
    _room_runner()
    return jsonify(_tr_payload({"ok": True, **got}))


# 回复已经拿全了，但一次性塞给页面就是「卡三十秒然后哗一下出现」。

# 这里按小块推下去，页面边收边显示；阶段和 Agent 的原始输出行也一起推。
_CHUNK = 24

# 消息底下那行小字给人看，不是给日志看：op 名一律翻成人话，认不出来的不显示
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
    from .assistant import handle, remember_pick

    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text") or "").strip()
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
    history = chats.history(cid)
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
    # 说话的是谁：昵称存进消息里，别人在同一段会话里才分得清谁说的
    me = _who()
    by_name = str(me.get("label") or "")
    # echo=False：这句已经在这段会话里了（编辑后重发、重新生成），别再存一遍
    echo = payload.get("echo", True) is not False
    # 引用某条消息：界面上是「回它这句」，Agent 那边得看见被引用的原文才知道在说哪句
    quote = _quote_meta(payload.get("quote"), chats, cid)
    # 引用了哪句就把它摆在这句话前面：只把「你说的是哪句」交给 Agent，落库的仍是原话
    ask = text if not quote else (f"（引用{quote['by'] or '上一条'}：{quote['text']}）\n{text}")
    usermid = 0
    if (text or shots) and echo:
        # 只贴了图没写字也要留一条：否则历史里看不见这句，会话标题也永远是「新会话」
        body_text = text or ((f"（发了 {len(shots)} 张图，没写字）" if not _en()
                              else f"(sent {len(shots)} image(s), no text)") if shots else "")
        meta = _meta_with(shot_meta, quote)
        usermid = chats.append(cid, "user", body_text, meta, by=by_name).get("id") or 0

    actor = _actor()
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
    # 页面每轮带一个轮次号；点了「终止」就等于把这个号对应的开关举起来
    turn = str(payload.get("turn") or "").strip()
    cancel = threading.Event()
    if turn:
        with _CHAT_LOCK:
            _CHAT_CANCEL[turn] = cancel

    def emit(kind: str, data: dict) -> None:
        item = {"type": kind}
        item.update(data or {})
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
                                images=[s["path"] for s in shots])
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
            if got_refs:
                raw = _conn.resolve_refs(list(dict.fromkeys(got_refs)))
                snap = {"ok": True, "errors": raw.get("errors") or [],
                        "objects": [{k: o.get(k) for k in
                                     ("ref", "connector", "kind", "key", "label", "url")}
                                    for o in (raw.get("objects") or [])]}
        except Exception:  # noqa: BLE001 - 取不到引用不该让这句话存不下来
            snap = {}
        saved_meta = (chats.dumps_meta({"line": meta, "refs": snap})
                      if (snap.get("objects") or snap.get("errors")) else meta)
        dur = round(time.time() - started, 2)
        saved = chats.append(cid, "bot", reply, saved_meta, dur=dur)
        # 一块一块往下发：跟真的逐字生成一样的观感，且失败时前面已经发出去的还在
        for i in range(0, len(reply), _CHUNK):
            piece = reply[i:i + _CHUNK]
            live.append(cid, piece)          # 进内存：页面回来时先把这段画出来
            q.put({"type": "delta", "text": piece})
            time.sleep(0.02)
        q.put({"type": "done", "chat": cid, "meta": meta, "mid": saved.get("id"),
               "dur": saved.get("dur"), "ts": saved.get("ts"),
               "refs": snap,
               "ticket": result.get("ticket") or "", "project": result.get("project") or "",
               "actions": acts, "refresh": bool(result.get("refresh")),
               "_via": result.get("_via") or "", "_confirm": bool(result.get("_confirm"))})
        drop_turn()
        q.put(None)

    # 先登记「这一段正在跑」：页面切走再回来，靠这条把后台这一轮接上
    live.start(cid, turn=turn, by=by_name, ip=_ip(), agent=agent)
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
    payload = request.get_json(silent=True) or {}
    turn = str(payload.get("turn") or "").strip()
    with _CHAT_LOCK:
        ev = _CHAT_CANCEL.get(turn) if turn else None
    if ev is None:
        # 已经跑完或页面重开过：不当错误，页面自己会把按钮复位
        return jsonify({"ok": True, "running": False})
    ev.set()
    return jsonify({"ok": True, "running": True})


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
        return jsonify(_tr_payload({"ok": True, "tickets": tickets}))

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
}
_INTERNAL_LABEL = {"goal": "目标", "task": "任务", "project": "项目", "ticket": "工单",
                   "todo": "待办"}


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
    pid, tid = key, ""
    if kind == "project" and ":" in key:
        pid, tid = key.split(":", 1)
    elif kind == "ticket":
        # @工单:issue_X 只给单号，项目得自己找；写成 @工单:<pid>:<tid> 才带项目
        if ":" in key:
            pid, tid = key.split(":", 1)
            key = tid
        else:
            pid, tid = "", ""

    label, url = key, ""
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
        elif kind == "todo":
            # 待办是自己的东西：解析出来直接落回会话页日历，并选中那一天
            found = todo_store.get_todo(key)
            if found:
                label = found["title"]
                url = "/factory/chat#tab=cal&date=" + found["date"] + "&todo=" + found["id"]
            else:
                url = "/factory/chat#tab=cal"
    except Exception:  # noqa: BLE001 - 取不到就退回列表页，别把整行弄成错误
        url = {"goal": "/v3/", "task": "/?panel=rules",
               "todo": "/factory/chat#tab=cal"}.get(kind, "/factory/")
    return {"ref": raw, "connector": "internal", "kind": _INTERNAL_LABEL[kind],
            "key": key, "label": label, "url": url, "internal": True}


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
