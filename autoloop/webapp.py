"""Flask Web 端：定时任务管理 + 执行记录查看 + 待拍板处理。

设计：
- 前端单页（templates/index.html），纯内联 CSS/JS，无 CDN，内网可用
- API 走 JSON；规则增删改直接读写 rules.json 并热重载内核（立即生效）
- 保留原有 /v1/* 端点（飞书/钉钉链接、外部事件入口继续可用）
- 需要 flask + werkzeug；没装时 sources/http.py 自动回退标准库实现

路由：
  GET    /                        管理页面
  GET    /api/state               状态摘要 + 待拍板卡片
  GET    /api/rules               规则列表
  POST   /api/rules               新增规则
  PUT    /api/rules/<name>        更新规则
  DELETE /api/rules/<name>        删除规则
  POST   /api/rules/<name>/enabled 启用 / 置为无效（不执行）
  POST   /api/rules/<name>/pin    置顶 / 取消置顶（置顶的排在最前面）
  POST   /api/rules/order         拖拽排序（整表顺序一次写盘）
  POST   /api/rules/<name>/copy   复制一条规则（副本默认停用）
  POST   /api/rules/draft         对话式写提示词（调一次 Agent）
  POST   /api/rules/<name>/try    试跑（manual 规则）
  GET    /api/jobs                执行记录（?status= &rule= &limit=）
  GET    /api/jobs/<id>           任务详情 + 事实链
  GET    /api/jobs/<id>/export.md 导出这一轮的 Agent 响应（Markdown 文件）
  POST   /api/answer              回答卡片
  GET    /api/mock/requests       mock-agent 待处理请求（代理）
  POST   /api/mock/requests/<id>/respond 回复 mock-agent 请求（代理）
  GET    /api/mock/health         mock-agent 健康状态（代理）
"""

from __future__ import annotations

import copy
import io
import json
import mimetypes
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import timedelta
from urllib.parse import quote, urlsplit, urlunsplit
from . import clock
from pathlib import Path

try:
    from flask import (Flask, jsonify, redirect, render_template, request,
                       Response, send_file, make_response, stream_with_context)
    from werkzeug.exceptions import HTTPException
except ImportError as e:  # pragma: no cover - 由调用方降级
    raise ImportError("需要 flask：pip install flask") from e

from . import __version__
from . import audit
from . import authkey
from . import identity as identity_store
from . import i18n
from . import ui_i18n
from . import watch
from .agent import (CommandAgentError, console_path, draft_prompt, merge_prompt,
                    response_path)
from .prompts import (DEFAULT_PROMPT_TEMPLATES, DEFAULT_SYSTEM_PROMPT,
                      MAX_PROMPT_TEMPLATE, MAX_SYSTEM_PROMPT,
                      PROMPT_TEMPLATE_NAMES, PROMPT_TEMPLATE_REQUIRED,
                      PROMPT_TEMPLATE_TOKENS, default_prompt_templates,
                      validate_prompt_template)
from .deliverables import (collect_chain_deliverables, manifest_payload,
                           zip_payload)
from .errors import actionable as _actionable
from .cron_suggest import inspect_cron, suggest_cron
from . import attachments
from .config import (AGENT_TIMEOUT_MAX, BACKUP_KEEP, BACKUP_KEEP_LIMIT, save_filewatch,
                     CHECK_TIMEOUT_MAX, CHECK_TIMEOUT_MIN,
                     FACTORY_MAX_RUNS_DEFAULT, FACTORY_MAX_RUNS_MAX, FACTORY_MAX_RUNS_MIN,
                     AGENT_CONTEXT_WINDOW_DEFAULT, AGENT_CONTEXT_WINDOW_MIN, AGENT_CONTEXT_WINDOW_MAX,
                     AGENT_COMPRESS_AT_DEFAULT, AGENT_COMPRESS_AT_MIN, AGENT_COMPRESS_AT_MAX,
                     DEFAULT_RETRY_DELAY, FAIL_LIMIT_MAX, RETRY_DELAY_LIMIT,
                     RETRY_LIMIT,
                     DEFAULT_AGENT_TIMEOUT, ICODE_AGENTS, LOG_LEVELS,
                     MAX_CONCURRENT_LIMIT, _max_concurrent, cron_matches,
                     home_dir, next_cron_time, normalize_icode_agent,
                     upcoming_cron_times,
                     save_agents_timeout, save_config_value, save_config_values, load_json,
                     normalize_rule_dirs)
from .sources.filewatch import parse_dirs as filewatch_parse_dirs
from .ingress import check_event_fields, parse_ips
from .kernel import NEGATIVE_WORDS, ORIGIN_LABEL, TRIGGER_LABEL
from .log import exc, info, set_level, warn
from .ratelimit import Limiter
from .security import (COOKIE, SID_COOKIE, Guard, admin_only, gen_token,
                       role_allows, safe_next)
from .textsafety import clean_external
from .sessions import (CODE_TTL, CODE_TTL_MIN, CODE_TTL_MULTI,
                       MAX_CODE_TTL, MAX_CODE_USES,
                       CodeStore, SessionStore)
from . import exportmd
from . import demo_systems
from . import skills as _skills
from .protocol import now_iso
from .platform import open_path as open_local_path, open_url as open_local_url
from . import tokens as token_store
from . import backup as backup_store
from . import adapters as adapter_registry
from . import goal_templates


# 邀请码是 secrets.token_urlsafe(24)，固定 32 位；比这短的一律不当邀请码。
# 会话 id 只有十几位，靠长度就能分开，见 invite_code_of 与 _guard_request。
_INVITE_CODE_MIN = 24


def invite_code_of(args) -> str:
    """从 URL 参数里认出邀请码；认不出就当没有。

    以前只要有 `c` 就当邀请码：用 `?c=<会话id>` 分享一段对话的人会被
    判成「邀请链接已失效」直接拦到口令页。会话 id 短、邀请码长，按长度分即可。
    """
    code = str((args.get("c") if args is not None else "") or "").strip()
    return code if len(code) >= _INVITE_CODE_MIN else ""


def _is_loopback_host(host: str) -> bool:
    host = (host or "").strip().strip("[]").lower()
    return (not host or host == "localhost" or host == "::1"
            or host.startswith("127."))


def _skill_dir_info(dirpath: str) -> dict:
    """给页面一句实话：配了没、目录还在不在、读到几个 skill。"""
    path = _skills.parse_dir(dirpath)
    if path is None:
        return {"set": False, "exists": False, "count": 0}
    try:
        exists = path.is_dir()
    except OSError:
        exists = False
    return {"set": True, "exists": exists, "path": str(path),
            "count": len(_skills.list_skills(dirpath)) if exists else 0}


def _fix_mojibake(text: str) -> str:
    """老接口 GET 传中文时，若客户端没做 URL 编码，服务端会拿到乱码。

    回复页输入框、手敲的 curl、老脚本都可能踩到：把 latin-1 误解码的串按 UTF-8 还原；
    还原失败就原样返回（正常 UTF-8 文本 encode("latin-1") 会直接失败，不会误伤）。
    """
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text
from .log import exc, info

def _agent_sec(row, now):
    """请求 Agent → 拿到响应的秒数；旧记录没这个字段就给 None（不瞎算）。"""
    run = row.get("run_sec")
    try:
        if run is not None and float(run) >= 0:
            return float(run)
    except (TypeError, ValueError):
        pass
    # 正在跑的这一轮：从交给 Agent 那一刻算到现在
    if row.get("status") == "running":
        started = clock.parse(row.get("started"))
        if started is not None:
            return max(0.0, (now - started).total_seconds())
    return None


def _dur_text(sec):
    """把秒数说成人话；None 表示时间没解析出来（不编数字）。"""
    if sec is None:
        return "-"
    sec = int(round(sec))
    if sec < 0:
        sec = 0
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        m, s2 = divmod(sec, 60)
        return f"{m} 分 {s2} 秒" if s2 else f"{m} 分"
    if sec < 86400:
        h, rest = divmod(sec, 3600)
        m = rest // 60
        return f"{h} 小时 {m} 分" if m else f"{h} 小时"
    d, rest = divmod(sec, 86400)
    h = rest // 3600
    return f"{d} 天 {h} 小时" if h else f"{d} 天"


def _read_rules_file(path: Path) -> dict:
    if not path.exists():
        return {"rules": []}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("rules.json 应为 JSON 对象")
    rules = raw.get("rules", [])
    if isinstance(rules, dict):  # 兼容 {name: rule}
        rules = [{"name": n, **(v if isinstance(v, dict) else {})}
                 for n, v in rules.items()]
    elif not isinstance(rules, list):  # {"rules": null} 等坏数据按空表处理，别让规则页 500
        rules = []
    raw["rules"] = rules
    return raw


def _write_rules_file(path: Path, data: dict):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _rule_visibility(rule: dict) -> str:
    """规则的查看范围；老规则没这个字段时默认私有，不意外放开。"""
    if not isinstance(rule, dict):
        return "private"
    return "public" if str(rule.get("visibility") or "").strip().lower() == "public" \
        else "private"


def _rule_visible_to(rule: dict, role: str) -> bool:
    """主口令看全部；临时口令只看 public 规则。"""
    return role == "admin" or _rule_visibility(rule) == "public"


def _is_en() -> bool:
    """当前界面语言是不是英文；取不到就当中文。"""
    try:
        return str(i18n.get_language()).lower().startswith("en")
    except Exception:  # noqa: BLE001
        return False


def _login_page(next_path: str, err: str) -> str:
    """没口令就只看得到这一页：不暴露任务内容，也不暴露口令本身。"""
    import html as _h
    nxt = _h.escape(safe_next(next_path), quote=True)
    msg = f'<p class="err">{_h.escape(err)}</p>' if err else ""
    en = _is_en()
    if en:
        hint = ('config.json only keeps a hash of the token '
                '(<code>hub.accessTokenHash</code>); the plaintext was printed once when it was '
                'created. To reset it: <code>python -m autoloop key token</code>.<br>'
                'If you were given an invite link, just open it — no need to type anything here. '
                'Single-use links last 5 minutes; multi-use links can be reused for 30 minutes.')
    else:
        hint = ('口令在 config.json 里只有哈希（<code>hub.accessTokenHash</code>），'
                '明文只在生成时打印过一次；忘了就重设：<code>python -m autoloop key token</code>。<br>'
                '拿到的是「邀请链接」就直接点开，不用在这里输入；单人链接 5 分钟有效、只能用一次，'
                '多人链接 30 分钟内可反复用。')
    return f"""<!doctype html>
<html lang="{'en' if en else 'zh-CN'}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{'agent-autoloop · Access token required' if en else 'agent-autoloop · 需要口令'}</title>
<style>
  body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
    background:#f1f5f9;font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
    color:#0f172a}}
  .box{{width:340px;background:#fff;border:1px solid #e2e8f0;border-radius:14px;
    padding:26px 26px 22px;box-shadow:0 8px 24px rgba(15,23,42,.06)}}
  h1{{font-size:17px;margin:0 0 4px}}
  .sub{{color:#64748b;font-size:12px;margin:0 0 18px}}
  input{{width:100%;box-sizing:border-box;padding:9px 11px;border:1px solid #cbd5e1;
    border-radius:8px;font-size:13px;outline:none}}
  input:focus{{border-color:#2563eb}}
  button{{width:100%;margin-top:12px;padding:9px;border:0;border-radius:8px;
    background:#2563eb;color:#fff;font-size:13px;cursor:pointer}}
  .err{{color:#b91c1c;font-size:12px;margin:8px 0 0}}
  .hint{{color:#94a3b8;font-size:11px;margin:16px 0 0;line-height:1.7}}
</style></head>
<body><div class="box">
  <h1>agent-autoloop</h1>
  <p class="sub">{'This console is protected by an access token. Enter it to continue.' if en else '这个管理台开了访问口令，输入后即可进入'}</p>
  <form method="post" action="/login">
    <input type="hidden" name="next" value="{nxt}">
    <input name="token" autofocus autocomplete="off" spellcheck="false" placeholder="{'Access token' if en else '访问口令'}">
    <button type="submit">{'Enter' if en else '进入'}</button>
  </form>
  {msg}
  <p class="hint">{hint}</p>
</div></body></html>"""


def _login_response(body, status=200):
    """登录页专用响应：Referrer-Policy 用 same-origin，不能用 no-referrer。

    实测（Chromium 非回环 HTTP）：响应带 `Referrer-Policy: no-referrer` 时，
    登录表单 POST 会发 `Origin: null`，守卫会按跨站请求 403；改成 same-origin
    后 Origin 正常是本站地址。登录页本身没有口令，不需要 no-referrer。
    """
    return Response(body, status, mimetype="text/html",
                    headers={"Referrer-Policy": "same-origin"})


def _deny_page() -> str:
    """临时令牌想进管理员页面时看到的提示（不是登录页，他已经登录了）。"""
    en = _is_en()
    tpl = """<!doctype html>
<html lang="__LANG__"><head><meta charset="utf-8">
<title>__TITLE__</title>
<style>
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
    background:#f1f5f9;font:14px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
    color:#0f172a}
  .box{width:360px;background:#fff;border:1px solid #e2e8f0;border-radius:14px;
    padding:26px;text-align:center;box-shadow:0 8px 24px rgba(15,23,42,.06)}
  h1{font-size:17px;margin:0 0 8px}
  p{color:#64748b;font-size:13px;margin:0 0 18px}
  a{display:inline-block;padding:8px 16px;border-radius:8px;background:#2563eb;
    color:#fff;font-size:13px;text-decoration:none}
</style></head><body><div class="box">
  <h1>__H1__</h1>
  <p>__P__</p>
  <a href="/">__LINK__</a>
</div></body></html>"""
    if en:
        vals = ("en", "agent-autoloop · Main token required", "This page needs the main token",
                "You are signed in with a temporary token, which can only view tasks and answer prompts.<br>"
                "To change settings or issue tokens, sign in with the main token.",
                "Back to overview")
    else:
        vals = ("zh-CN", "agent-autoloop · 需要主口令", "这一页需要主口令",
                "你现在用的是临时令牌，只能查看任务和回答拍板。<br>要改参数、发令牌，请换用主机主口令登录。",
                "回到概览")
    for key, val in zip(("__LANG__", "__TITLE__", "__H1__", "__P__", "__LINK__"), vals):
        tpl = tpl.replace(key, val)
    return tpl


def _agent_timeout(cfg) -> int:
    """页面上的「单任务超时」：统一展示一个值，取第一个已配置 agent 的 timeout。"""
    for a in (getattr(cfg, "agents", {}) or {}).values():
        if not isinstance(a, dict):
            continue
        try:
            return int(a.get("timeout", DEFAULT_AGENT_TIMEOUT))
        except (TypeError, ValueError):
            continue
    return DEFAULT_AGENT_TIMEOUT


def _split_agent_command(raw) -> list[str]:
    """页面里命令按「一行一个参数」填，避免 Windows 路径里的空格被拆坏。"""
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    return [line.strip() for line in text.split("\n") if line.strip()]


def _agent_spec_from_body(body: dict) -> dict:
    """校验并归一化一个 Agent 配置；不写盘，也不改动传入对象。"""
    body = body if isinstance(body, dict) else {}
    name = str(body.get("name") or "").strip()
    if not name or not re.fullmatch(r"[\w.-]{1,40}", name, re.UNICODE):
        raise ValueError("Agent 名称只能包含字母、数字、下划线、点或短横线，长度 1–40")
    adapter = adapter_registry.normalise(body.get("adapter") or "")
    raw_use = str(body.get("use") or "command").strip().lower()
    if raw_use not in ("command", "icode"):
        raise ValueError("use 只能是 command 或 icode")
    use = "icode" if adapter == "icode" or raw_use == "icode" else "command"
    if body.get("adapter") and not adapter:
        raise ValueError("适配器不认识；可选 claude-code / codex / icode / opencode")
    command = _split_agent_command(body.get("command"))
    if use == "command" and not adapter and not command:
        raise ValueError("自定义 Agent 需要命令；也可以直接选一个标准适配器")
    spec = {"use": use}
    if adapter:
        spec["adapter"] = adapter
    if command:
        spec["command"] = command
    if body.get("agent") is not None and str(body.get("agent")).strip():
        agent = normalize_icode_agent(body.get("agent"))
        if not agent:
            raise ValueError("iCode Agent 只能是 " + " / ".join(ICODE_AGENTS) + " 之一")
        spec["agent"] = agent
    timeout = body.get("timeout")
    if timeout not in (None, ""):
        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            raise ValueError("超时要填整数秒")
        if timeout < 10 or timeout > AGENT_TIMEOUT_MAX:
            raise ValueError(f"超时要在 10 到 {AGENT_TIMEOUT_MAX} 秒之间")
        spec["timeout"] = timeout
    return {"name": name, "spec": spec}


def _channel_spec_from_body(body: dict) -> tuple[str, dict]:
    """校验一个通知通道；只开放页面能完整管理的 desktop / webhook / feishu。"""
    body = body if isinstance(body, dict) else {}
    name = str(body.get("name") or "").strip()
    if not name or not re.fullmatch(r"[\w.-]{1,40}", name, re.UNICODE):
        raise ValueError("通道名称只能包含字母、数字、下划线、点或短横线，长度 1–40")
    use = str(body.get("use") or "webhook").strip().lower()
    if use not in ("desktop", "webhook", "feishu"):
        raise ValueError("通道类型只能是 desktop / webhook / feishu")
    if use == "desktop":
        return name, {"use": "desktop"}
    url = str(body.get("url") or body.get("webhook") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("Webhook 地址要以 http:// 或 https:// 开头")
    if use == "feishu":
        return name, {"use": "feishu", "webhook": url}
    kind = str(body.get("kind") or "dingtalk").strip().lower()
    if kind not in ("dingtalk", "wecom", "slack", "discord"):
        raise ValueError("Webhook 类型只能是 dingtalk / wecom / slack / discord")
    return name, {"use": "webhook", "kind": kind, "url": url}


def _validate_rule(body: dict) -> dict:
    """校验并规范化一条规则（前端提交的表单结构）。"""
    if not isinstance(body, dict):
        raise ValueError("规则应为 JSON 对象")
    name = str(body.get("name") or "").strip() or "未命名任务"
    when = body.get("when") or {}
    if not isinstance(when, dict):
        raise ValueError("触发条件（when）应为对象，例如 {\"cron\": \"0 9 * * *\"}")
    cron = str(when.get("cron") or "").strip()
    sources = [str(s) for s in (when.get("sources") or []) if str(s).strip()]
    # 事件类型白名单（_glob_match 支持 *）：文件变化可以只接 created / modified
    types = [str(t) for t in (when.get("types") or []) if str(t).strip()]
    # 处理对象白名单（支持 * 通配）：规则声明的范围之外的事件不处理，外部不能借 object 注入
    objects = [str(o).strip() for o in (when.get("objects") or []) if str(o).strip()]
    # 规则自己的监控目录：填了就只认这些目录（空 = 跟随全局文件监控）
    rule_dirs = normalize_rule_dirs(when.get("dirs"))
    if rule_dirs and "filewatch" not in sources:
        raise ValueError("填了「本规则的监控目录」就要用文件变化触发（sources 里要有 filewatch）")
    if "filewatch" in sources and not rule_dirs:
        raise ValueError("「文件变化」规则必须填自己的监控目录，不能留空；"
                         "留空会接所有文件，已禁止")
    missing = [d for d in rule_dirs if not Path(d).expanduser().is_dir()]
    if missing:
        raise ValueError("监控目录不存在：" + "、".join(missing) + "（先建好目录再保存）")
    try:
        rule_interval = int(when.get("interval") or 0)
    except (TypeError, ValueError):
        raise ValueError("扫描间隔应为整数（秒，0 = 跟全局）")
    manual = bool(when.get("manual", False))
    if not (cron or sources or manual):
        # 什么都没选时默认「只手动」：保存成功但不会自动跑，避免逼用户先猜一个触发方式。
        manual = True
    # 事件字段只在外部推送触发时才有值。只手动的规则引用了 {data.x} 一定是配错了，
    # 存下去只会跑出空值，不如当场说清该怎么改。
    if manual and not (cron or sources) and "{data." in str(body.get("prompt") or ""):
        raise ValueError("这条规则现在是「只手动」，手动跑的时候没有事件字段，"
                         "{data.…} 会全部是空。要接外部推送，when 写成 "
                         '{"sources":["http"],"types":["事件名"]}')
    if cron:
        cron_matches(cron, clock.now())  # 预校验语法
    visibility = str(body.get("visibility") or "private").strip().lower()
    if visibility not in ("private", "public"):
        raise ValueError("visibility（允许查看范围）只能是 private 或 public")
    # 前置过滤条件：页面不填就空着。这里必须原样接住——表单保存一次就把
    # 人在会话里配好的 match 抹掉，等于悄悄放宽规则范围。
    raw_match = when.get("match") if isinstance(when.get("match"), dict) else {}
    match: dict[str, list[str]] = {}
    for k, v in raw_match.items():
        key = str(k or "").strip()
        vals = [str(x).strip()
                for x in (v if isinstance(v, (list, tuple)) else [v]) if str(x).strip()]
        if key and vals:
            match[key] = vals
    rule = {
        "name": name,
        "when": {k: v for k, v in {
            "cron": cron or None,
            "sources": sources,
            "types": types,
            "objects": objects,
            "match": match,
            "dirs": rule_dirs,
            "interval": rule_interval if rule_interval > 0 else None,
            "manual": manual or None,
        }.items() if v},
        "to": str(body.get("to") or "agent"),
        "prompt": str(body.get("prompt") or ""),
        "visibility": visibility,
    }
    for key in ("agent", "cwd", "skill"):
        v = str(body.get(key) or "").strip()
        if v:
            rule[key] = v
    # iCode 角色：写了就必须是四种之一，写错直接 400，别悄悄换成 Code
    raw_at = str(body.get("agentType") or body.get("agent_type") or "").strip()
    if raw_at:
        at = normalize_icode_agent(raw_at)
        if not at:
            raise ValueError(f"agentType 只能是 {ICODE_AGENTS[0]} / {ICODE_AGENTS[1]} / "
                             f"{ICODE_AGENTS[2]} / {ICODE_AGENTS[3]} 之一，当前是 {raw_at!r}")
        rule["agentType"] = at
    try:
        parallel = int(body.get("parallel") or 1)
    except (TypeError, ValueError):
        raise ValueError("parallel 应为整数")
    if parallel > 1:
        rule["parallel"] = parallel
    # 失败重试 / 连败自动停用：0 之外才写进文件，老规则的 rules.json 不被塞满默认值
    for key, rng, label in (("retry", (0, RETRY_LIMIT), "retry（失败重试次数）"),
                            ("retryDelay", (0, RETRY_DELAY_LIMIT), "retryDelay（重试间隔秒）"),
                            ("failLimit", (0, FAIL_LIMIT_MAX), "failLimit（连续失败停用阈值）")):
        raw = body.get(key)
        if raw in (None, ""):
            continue
        try:
            v = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{label} 应为整数")
        if v and not (rng[0] <= v <= rng[1]):
            raise ValueError(f"{label} 超出范围：{rng[0]}–{rng[1]}，当前 {v}")
        if v:
            rule[key] = v
    # 执行证据硬门禁：只有显式打开才写，老规则不被塞默认字段
    if bool(body.get("requireEvidence", False)):
        rule["requireEvidence"] = True
    # 跑完/待拍板时把话带到哪条会话：空就不写，别给老规则塞字段
    notify_chat = str(body.get("notifyChat") or body.get("notify_chat") or "").strip()
    if not notify_chat:
        # 在会话里建规则时，当前会话 id 就在环境里：替调用方兜一层，
        # 免得每个入口都要自己记得传（漏传会被下面的校验直接挡掉）。
        notify_chat = str(os.environ.get("AUTOLOOP_CHAT_ID") or "").strip()
    if notify_chat:
        rule["notifyChat"] = notify_chat
        notify_on = str(body.get("notifyOn") or body.get("notify_on") or "").strip()
        if notify_on:
            rule["notifyOn"] = notify_on
    # 事件规则必须指定归属会话：规则跑出来的草案按 chat 归到会话里，
    # 没归属就没人看得见、也没法批准，等于白跑。这里挡住，别让废规则落库。
    if sources and not notify_chat:
        raise ValueError("事件规则要指定 notifyChat（草案落到哪段会话）。"
                         "页面里选一段会话；在会话里配时填环境变量 AUTOLOOP_CHAT_ID 的值")
    # 停用（置为无效）状态：不写就当启用；编辑时页面没带这个字段由调用方保留旧值
    rule["enabled"] = bool(body.get("enabled", True))
    return rule


def _token_alive(token_hash: str) -> bool:
    """这条令牌现在还有效吗（邀请链接换票前先问一句，免得给失效令牌发票）。"""
    if not token_hash:
        return False
    for it in token_store.valid(home_dir()):
        if it.get("tokenHash") == token_hash:
            return True
    return False


def filewatch_without_dirs(rule: dict) -> bool:
    """这条规则是不是「文件变化但没配目录」——这种规则已不允许保存/启用。"""
    when = rule.get("when") if isinstance(rule, dict) else None
    if not isinstance(when, dict):
        return False
    return ("filewatch" in (when.get("sources") or [])
            and not (when.get("dirs") or []))


def copy_rule_dict(rules: list, name: str, new_name: str | None = None) -> dict:
    """按已有规则造一条副本：副本一律 `enabled: false`。

    new_name 为空时自动 `-副本` 去重；传了就用用户填的名字，重名/跟原规则同名直接拒绝。
    """
    src = next((r for r in rules
                if isinstance(r, dict) and str(r.get("name")) == name), None)
    if src is None:
        raise KeyError(name)
    if filewatch_without_dirs(src):
        raise ValueError("这条规则是「文件变化」但没配目录，先编辑补上目录再复制")
    names = {str(r.get("name")) for r in rules if isinstance(r, dict)}
    picked = str(new_name or "").strip()
    if picked:
        if picked == name:
            raise ValueError("新规则名不能和原规则同名")
        if picked in names:
            raise ValueError(f"规则 {picked} 已存在")
        final_name = picked
    else:
        base = f"{name}-副本"
        final_name, i = base, 2
        while final_name in names:
            final_name, i = f"{base}{i}", i + 1
    rule = copy.deepcopy(src)        # 嵌套的 when 也要独立，别让副本改动串到原规则
    rule["name"] = final_name
    rule["enabled"] = False          # 复制出来先不启用，改完再点启用
    rule.pop("pinned", None)         # 副本不跟着置顶，免得复制一下就窜到列表最上面
    return rule

_ASYNC_OPS: dict[str, dict] = {}
_ASYNC_LOCK = threading.Lock()


def _async_op_start(kind: str, key: str, fn) -> dict:
    with _ASYNC_LOCK:
        for old in _ASYNC_OPS.values():
            if old.get("kind") == kind and old.get("key") == key and old.get("state") == "running":
                raise ValueError("同一个 Agent 任务还在处理；等它回来再试")
    op_id = "aop_" + secrets.token_hex(8)
    rec = {"id": op_id, "kind": kind, "key": key, "state": "running",
           "started": clock.now_iso(), "finished": "", "error": "", "result": None}
    with _ASYNC_LOCK:
        _ASYNC_OPS[op_id] = rec
        if len(_ASYNC_OPS) > 80:
            for k in sorted(_ASYNC_OPS, key=lambda x: _ASYNC_OPS[x].get("started") or "")[:20]:
                if _ASYNC_OPS[k].get("state") != "running":
                    _ASYNC_OPS.pop(k, None)

    def run():
        try:
            result = fn()
            rec.update({"state": "done", "result": result,
                        "finished": clock.now_iso()})
        except Exception as e:  # noqa: BLE001 - 结果要回给页面
            rec.update({"state": "failed", "error": _actionable(str(e)),
                        "finished": clock.now_iso()})

    threading.Thread(target=run, name="agent-op-%s" % op_id, daemon=True).start()
    return dict(rec)


def _mock_base_url() -> str:
    """mock-agent 地址；只给本地仿真用，默认和 mock_icode 保持一致。"""
    return (os.environ.get("MOCK_AGENT_URL") or "http://127.0.0.1:4198").rstrip("/")


def _mock_proxy(method: str, path: str, body: dict | None = None,
                timeout: float = 4.0) -> tuple[int, dict]:
    """用标准库转发到 mock-agent；不依赖 requests，也不把 mock 地址暴露给页面。"""
    url = _mock_base_url() + path
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 503, {"ok": False, "error": f"mock-agent 未连接：{exc}"}
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return status, {"ok": False, "error": "mock-agent 返回的不是 JSON"}
    if not isinstance(value, dict):
        return status, {"ok": False, "error": "mock-agent 返回格式不对"}
    return status, value


def create_app(source) -> Flask:
    """source: HttpSource 实例（提供 kernel / source_key / owner_key）。"""
    pkg_dir = Path(__file__).resolve().parent
    app = Flask(__name__, template_folder=str(pkg_dir / "templates"))
    app.json.ensure_ascii = False
    # 请求体上限 1 MB（跟 nginx 默认 client_max_body_size 一致），超大直接 413
    app.config["MAX_CONTENT_LENGTH"] = 1 << 20

    rules_path = home_dir() / "rules.json"

    # ---------------- 访问控制（陌生人连上端口也进不来） ----------------
    hub_cfg = {}
    try:
        hub_cfg = dict(getattr(getattr(source, "config", None), "hub", None) or {})
    except Exception:
        hub_cfg = {}
    extra_hosts = []
    if hub_cfg.get("publicUrl"):
        try:
            host = urlsplit(str(hub_cfg["publicUrl"])).hostname or ""
            extra_hosts.append(host)
        except ValueError:
            pass
    https_only = bool(hub_cfg.get("httpsOnly"))

    def _lan_ipv4() -> str:
        """本机默认路由出口的 IPv4（跳过回环/169.254 链路本地，取不到返回空）。"""
        def usable(ip: str) -> bool:
            return bool(ip) and not (ip.startswith("127.")
                                     or ip.startswith("169.254.")
                                     or ip == "0.0.0.0")

        def rank(ip: str) -> int:
            # 家庭/办公局域网优先；172.16/12 次之；公网出口再次；CGNAT 最后
            if ip.startswith("192.168.") or ip.startswith("10."):
                return 0
            try:
                first, second = ip.split(".")[:2]
                if int(first) == 172 and 16 <= int(second) <= 31:
                    return 1
            except (ValueError, TypeError):
                pass
            if ip.startswith("100.64."):
                return 3
            return 2

        cands = set()
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.25)
            # UDP connect 不会真的发包，只让系统选默认出口网卡
            s.connect(("8.8.8.8", 80))
            cands.add(str(s.getsockname()[0] or ""))
        except OSError:
            pass
        finally:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None,
                                           socket.AF_INET):
                cands.add(str(info[4][0] or ""))
        except OSError:
            pass
        # Linux/Unix：hostname 常常只解析到 127/169.254，真正的网卡地址要用 ioctl 读
        try:
            import fcntl
            import struct
            for _, name in socket.if_nameindex():
                if name == "lo":
                    continue
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    raw = fcntl.ioctl(s.fileno(), 0x8915,
                                      struct.pack("256s", name[:15].encode()))
                    cands.add(socket.inet_ntoa(raw[20:24]))
                finally:
                    s.close()
        except (ImportError, OSError, ValueError):
            pass
        good = [ip for ip in cands if usable(ip)]
        if not good:
            return ""
        return min(good, key=lambda ip: (rank(ip), ip))

    def _link_base_url() -> str:
        """邀请链接的对外地址：publicUrl 优先，回环地址自动换成本机局域网 IP。"""
        configured = str(hub_cfg.get("publicUrl") or "").strip().rstrip("/")
        if configured:
            try:
                host = urlsplit(configured).hostname or ""
            except ValueError:
                host = ""
            if host and not _is_loopback_host(host):
                return configured
        current = request.host_url.rstrip("/")
        try:
            parts = urlsplit(current)
            cur_host = parts.hostname or ""
            cur_port = parts.port
        except ValueError:
            parts = urlsplit(current)
            cur_host, cur_port = "", None
        if cur_host and not _is_loopback_host(cur_host):
            return current
        lan = _lan_ipv4()
        if lan:
            netloc = lan + (":" + str(cur_port) if cur_port else "")
            return urlunsplit((parts.scheme or request.scheme, netloc, "", "", ""))
        return configured or current

    # 工厂的分享链接也要用同一个「对外地址」口径，放在 extensions 里共用
    app.extensions["al_link_base"] = _link_base_url

    # 会话票（Cookie 里只有 sid，不存口令）与一次性邀请码，都在内存里
    sessions = SessionStore()
    codes = CodeStore()
    # 登录失败限速（5 分钟 20 次）与「带凭据但没通过」的限速（5 分钟 200 次）
    login_limiter = Limiter(limit=20, window=300)
    probe_limiter = Limiter(limit=200, window=300)

    def _record_token_use(tid: str) -> None:
        """同一个请求里 Guard 可能多次判角色，使用次数只记一次。"""
        try:
            if request.environ.get("_al_token_used") == tid:
                return
            request.environ["_al_token_used"] = tid
            token_store.touch(home_dir(), tid, request.remote_addr or "")
        except (RuntimeError, AttributeError):
            return

    guard = Guard(getattr(source, "host", "127.0.0.1"),
                  getattr(source, "port", 4177),
                  getattr(source, "access_token_hash", ""),
                  tuple(extra_hosts),
                  token_provider=lambda: token_store.valid(home_dir()),
                  require_auth=bool(getattr(getattr(source, "config", None),
                                            "require_auth", True)),
                  local_key=getattr(source, "cli_key", ""),
                  token_ever_provider=lambda: token_store.ever(home_dir()),
                  session_reader=sessions.get,
                  source_key=getattr(source, "source_key", ""),
                  usage_recorder=_record_token_use)
    app.extensions["al_guard"] = guard
    app.extensions["al_sessions"] = sessions
    app.extensions["al_source"] = source
    # 审计：谁从哪个 IP、动了什么东西。出事时这是唯一能回查的东西，所以写盘、不留内存
    audit_log = audit.AuditLog(home_dir() / "audit.sqlite3")
    app.extensions["al_audit"] = audit_log
    # Agent 层离 web 很远，给它一个模块级入口：调 Agent 时自己把请求/响应记进来
    audit.bind(audit_log)
    # 按 IP 起的昵称：审计和会话共用一份，别开两个库各写各的
    identities = identity_store.IdentityStore(home_dir() / "chat-identities.sqlite3")
    app.extensions["al_identities"] = identities

    @app.before_request
    def _audit_stamp():
        request.environ["_al_t0"] = time.time()

    def _audit_who() -> str:
        """谁在动：直接取全局认人结果，不再自己拼第二遍。

        只用于记账，不参与鉴权——换个 IP 不会多出权限。
        """
        try:
            by = str((_requester() or {}).get("by") or "")
        except Exception:  # noqa: BLE001 - 记账不能把请求搞挂
            by = ""
        return by or "未登录"

    def _audit_request(resp):
        path = request.path or ""
        # 静态资源、图标、长连接心跳都不算「有人动了东西」，记下来只会把有用的信息淹掉
        if (path.startswith("/static/") or path == "/favicon.ico"
                or path.startswith("/api/watch/events")
                # 打 @ 时每敲一下都会解析引用，纯查不改；记下来一天几百条，没信息量
                or path.startswith(("/factory/api/chat-mentions",
                                    "/api/chat-mentions"))
                # 审计页自己读数据不算「有人来过」：翻一次页就写一条，看的人越多表越脏
                or path == "/api/admin/audit"):
            return resp
        method = request.method.upper()
        status = int(getattr(resp, "status_code", 200) or 200)
        change = method not in ("GET", "HEAD", "OPTIONS")
        denied = status in (401, 403)
        # 只看「有人动了东西」：翻页面这种纯读不记，否则一天几百条，真正要看的那几条被淹掉
        if not (change or denied):
            return resp
        kind = "denied" if denied else "change"
        action, target = audit.describe(method, path)
        if denied and method in ("GET", "HEAD"):
            # 纯读本来不记，被拦下来的访问还是要留：那是真有人摸门
            action = "访问被拦下"
        t0 = float(request.environ.get("_al_t0") or 0)
        ms = int((time.time() - t0) * 1000) if t0 else 0
        audit_log.record(ip=str(request.remote_addr or "-"), actor=_audit_who(),
                         role=str(request.environ.get("al_role") or ""),
                         method=method, path=path, action=action, target=target,
                         status=status, ms=ms,
                         ua=str(request.headers.get("User-Agent") or "")[:200],
                         kind=kind)
        return resp

    app.after_request(_audit_request)

    def _client_key() -> str:
        # 本机/反代场景几乎都是 127.0.0.1；不信任 X-Forwarded-For（伪造了就绕过限速）
        return request.remote_addr or "-"

    def _int_arg(name: str, default: int, low: int, high: int) -> int:
        """query 里的整数参数：解析失败用默认值，超出范围夹到边界。"""
        try:
            v = int(request.args.get(name, default) or default)
        except (TypeError, ValueError):
            v = default
        return max(low, min(v, high))

    def _via_https() -> bool:
        """这次请求是不是走的 HTTPS：直连 TLS，或来自本机反代的 X-Forwarded-Proto。"""
        if request.is_secure:
            return True
        proto = (request.headers.get("X-Forwarded-Proto") or "").strip().lower()
        if proto == "https" and (request.remote_addr or "") in ("127.0.0.1", "::1"):
            return True
        return False

    def _cookie_kwargs() -> dict:
        return {"httponly": True, "samesite": "Strict", "path": "/",
                "max_age": sessions.ttl, "secure": _via_https()}

    def _set_sid(resp, sid: str):
        resp.set_cookie(SID_COOKIE, sid, **_cookie_kwargs())
        # 老版本 Cookie 里是口令本体，顺手清掉
        resp.delete_cookie(COOKIE, path="/")
        return resp

    def _holder_of(token_hash: str) -> str:
        """令牌哈希 → 持有人名。主口令/本机密钥算「管理员」，认不出就空。

        用令牌表反查（不是听客户端报的），所以访客改不了自己显示的名字。
        """
        if not token_hash:
            return ""
        if token_hash == "local-key":
            return "管理员"
        try:
            for rec in token_store.load(home_dir()):
                if str(rec.get("tokenHash") or "") == token_hash:
                    return str(rec.get("holder") or "")
        except Exception:
            return ""
        return ""

    def _requester() -> dict:
        """这一请求是谁、从哪个 IP 发起的。**全系统只在这里认人一次。**

        优先级：令牌持有人 > 会话持有人 > 这个 IP 自己起过的名字 > 本机 / 页面操作。
        IP 昵称只在没有凭据时才用——它只是显示名，不是身份（IP 会变、会多人共用）。
        算完缓存在 request.environ["al_who"]，工单责任链、审计、派单读的都是这一份。
        """
        cached = request.environ.get("al_who")
        if cached:
            return dict(cached)
        holder = ""
        src = ""
        tok = guard.token_from(request.headers)
        if tok:
            matched = guard.matched_hash(tok)
            holder = _holder_of(matched)
            if holder:
                src = "local-key" if matched == "local-key" else "token"
            elif guard.role_of(tok) == "admin":
                holder, src = "管理员", "local-key"
        if not holder:
            sid = guard.sid_from(request.headers)
            if sid:
                holder = str((sessions.get(sid) or {}).get("holder") or "")
                if holder:
                    src = "session"
        ip = str(request.remote_addr or "")
        if not holder:
            # 没凭据才看 IP 昵称：那是这个地址自己起过的名字，不是通行证
            try:
                rec = identities.get(ip)
                if not rec.get("isDefault") and rec.get("label"):
                    holder, src = str(rec["label"]), "ip"
            except Exception:  # noqa: BLE001 - 昵称库坏了不能挡住认人
                pass
        if not holder:
            if ip in ("127.0.0.1", "::1", ""):
                holder, src = "本机", "local"
            else:
                holder, src = "页面操作", "anon"
        # src 说清这个名字是怎么来的：token / local-key / session 是凭据（不可自改），
        # ip 是自己起的显示名，local / anon 是没认出来。会话页靠它决定能不能改名。
        who = {"ip": ip, "by": holder, "role": str(request.environ.get("al_role") or ""),
               "src": src}
        request.environ["al_who"] = who
        return dict(who)

    def _too_many(wait: int):
        msg = "尝试太频繁，请 %d 秒后再试" % wait
        if request.path.startswith(("/api/", "/v1/")):
            r = jsonify({"ok": False, "error": msg})
        else:
            r = _login_response(_login_page("/", msg), 429)
        r.headers["Retry-After"] = str(wait)
        return r

    @app.before_request
    def _guard_request():
        # 0) 只接受 HTTPS（hub.httpsOnly=true 时，防「口令明文过网」）
        if https_only and not _via_https() \
                and not request.path.startswith("/favicon.ico"):
            warn("webapp", "拒绝了非 HTTPS 请求", path=request.path,
                 remote=request.remote_addr)
            return jsonify({"ok": False,
                            "error": "hub.httpsOnly=true：请通过 HTTPS 访问"
                                     "（或在本机配好反代）"}), 403
        # 1) 一次性邀请码：换一张会话票就作废，URL 里不出现令牌本体
        #    只认得出「像邀请码」的 c（见 invite_code_of）：会话 id 也走 ?c=，
        #    不能把分享会话的链接当成过期邀请码拦掉。
        code = invite_code_of(request.args)
        if request.method == "GET" and code:
            if not guard.host_ok(request.headers.get("Host", "")):
                return jsonify({"ok": False, "error": "Host 不在白名单"}), 403
            rec = codes.peek(code)
            if rec and not _token_alive(rec.get("tokenHash", "")):
                # 令牌已经被置失效/过期：链接一并作废，不许再换票
                codes.drop_token(rec.get("tokenHash", ""))
                rec = None
            elif rec:
                rec = codes.consume(code)
            if rec:
                holder = _holder_of(rec.get("tokenHash", "")) or rec.get("holder", "")
                sid = sessions.create(rec["role"], rec.get("tokenHash", ""), holder)
                rest = {k: v for k, v in request.args.items() if k != "c"}
                target = request.path
                if rest:
                    from urllib.parse import urlencode
                    target += "?" + urlencode(rest)
                info("webapp", "邀请链接已使用", role=rec["role"], holder=holder)
                return _set_sid(redirect(target, code=302), sid)
            warn("webapp", "邀请链接无效或已过期", remote=request.remote_addr)
            return _login_response(_login_page("/", "这个邀请链接已失效或已经用过"), 401)
        # 2) 判定本请求（Host / 同源 / 凭据）
        verdict = guard.check(request.method, request.path, request.headers,
                              request.args, remote=request.remote_addr or "")
        if verdict is not None:
            code, why = verdict
            if code == 401:
                key = _client_key()
                if request.method == "POST" and request.path == "/login":
                    wait = login_limiter.retry_after(key)
                    if wait:
                        return _too_many(wait)
                elif guard.token_from(request.headers, request.args):
                    # 带了凭据但没通过：有人在拿错口令刷，压一下
                    wait = probe_limiter.fail(key)
                    if wait:
                        return _too_many(wait)
                if request.method == "GET" \
                        and not request.path.startswith(("/api/", "/v1/")):
                    qs = request.query_string.decode("utf-8", "ignore")
                    return _login_response(
                        _login_page(request.path + ("?" + qs if qs else ""), ""), 401)
                return jsonify({"ok": False, "error": why}), 401
            warn("webapp", "请求被拒", path=request.path,
                 method=request.method, why=why,
                 host=request.headers.get("Host"),
                 origin=request.headers.get("Origin"),
                 referer=request.headers.get("Referer"),
                 site=request.headers.get("Sec-Fetch-Site"))
            return jsonify({"ok": False, "error": why}), 403
        # 3) 老 Cookie（口令本体）平滑换成会话票：升级后第一次访问不用重新登录
        if request.method == "GET" \
                and not request.path.startswith(("/api/", "/v1/")):
            old = guard.cookie_value(request.headers, COOKIE)
            if old and not guard.sid_from(request.headers):
                role = guard.role_of(old)
                if role:
                    th = guard.matched_hash(old)
                    holder = _holder_of(th)
                    sid = sessions.create(role, th, holder)
                    rest = {k: v for k, v in request.args.items() if k != "c"}
                    target = request.path
                    if rest:
                        from urllib.parse import urlencode
                        target += "?" + urlencode(rest)
                    return _set_sid(redirect(target, code=302), sid)
        # 认出来的人分两种：主口令 = 管理员；临时令牌 = 只能看和回答问题
        who = guard.identity(request.headers, request.args, request.remote_addr or "")
        if who != "admin" and request.path == "/v1/events" and guard.source_key \
                and guard.token_from(request.headers) == guard.source_key:
            who = "admin"      # 仅限事件入口：sourceKey 只换「能投事件」，不换其它权限
        request.environ["al_role"] = who
        # 认人只算一次并缓存：工单责任链、审计、派单读的都是这一份，
        # 缺省不再伪装成 local（那等于给所有人安同一个名字）
        try:
            _requester()
        except Exception:  # noqa: BLE001 - 认人失败不能把请求挡在门外
            app.logger.exception("认人失败，这次请求按未识别处理")
        if who != "admin" and admin_only(request.method, request.path):
            if not role_allows(who, request.method, request.path):
                if request.path.startswith(("/api/", "/v1/", "/v3/api/")):
                    return jsonify({"ok": False,
                                    "error": "当前角色没有这个操作权限"}), 403
                return Response(_deny_page(), 403, mimetype="text/html")
        return None

    @app.after_request
    def _localize_html(resp):
        """英文界面：把模板里写死的中文文案换成英文（只动文本节点和展示属性）。"""
        try:
            if resp.mimetype == "text/html" and i18n.is_en():
                body = resp.get_data()
                text = body.decode("utf-8", "replace")
                new = ui_i18n.apply(text)
                if new != text:
                    resp.set_data(new.encode("utf-8"))
        except Exception:                     # 兜底：翻译出问题也不能弄坏页面
            app.logger.exception("英文界面文案替换失败")
        return resp

    @app.after_request
    def _security_headers(resp):
        # 业界标准的一组安全头（OWASP Secure Headers）：挡点击劫持、MIME 嗅探、
        # Referer 泄露口令、以及不让浏览器缓存带凭据的页面
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        # 概览页 embed=1 是给系统参数页用 iframe 内嵌的，只有它放开「同站点可框」，
        # 其余页面照旧禁框，免得整站失去点击劫持防护
        framed = request.path == "/" and bool(request.args.get("embed"))
        resp.headers.setdefault("X-Frame-Options",
                                "SAMEORIGIN" if framed else "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; frame-ancestors "
            + ("'self'" if framed else "'none'") + "; base-uri 'none'; "
            "form-action 'self'")
        resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    @app.get("/login")
    def login_get():
        return _login_response(_login_page("/", ""))

    @app.post("/login")
    def login_post():
        got = (request.form.get("token") or "").strip()
        want = request.form.get("next") or "/"
        if not guard.auth_required:
            return redirect(safe_next(want), code=302)
        key = _client_key()
        wait = login_limiter.retry_after(key)
        if wait:
            return _too_many(wait)
        role = guard.role_of(got)
        if not role:
            wait = login_limiter.fail(key)
            if wait:
                return _too_many(wait)
            return _login_response(_login_page(safe_next(want), "口令不对"), 401)
        login_limiter.reset(key)
        th = guard.matched_hash(got)
        holder = _holder_of(th)
        sid = sessions.create(role, th, holder)
        info("webapp", "登录成功", role=role, holder=holder,
             remote=request.remote_addr)
        return _set_sid(redirect(safe_next(want), code=302), sid)

    @app.post("/logout")
    def logout():
        sid = guard.sid_from(request.headers)
        sessions.drop(sid)
        resp = redirect("/login", code=302)
        resp.delete_cookie(SID_COOKIE, path="/")
        resp.delete_cookie(COOKIE, path="/")
        return resp

    def filewatch_scan_plan():
        """把「全局目录 + 各规则自己的目录」并成实际要扫的范围。

        规则可以只盯自己的目录，但扫描线程只有一个，所以取并集；
        间隔取所有值里最小的那个（规则填 0 表示跟全局）。
        """
        base = dict((getattr(source.kernel.config, "sources", {}) or {}).get("filewatch") or {})
        if not base:
            for name, one in (getattr(source.kernel.config, "sources", {}) or {}).items():
                if isinstance(one, dict) and str(one.get("use") or "").lower() == "filewatch":
                    base = dict(one)
                    break
        dirs = filewatch_parse_dirs(base)
        interval = float(base.get("interval") or 5)
        etype = str(base.get("types") or "file.changed")
        enabled = bool(base.get("enabled", True))
        own: list[str] = []
        rules_src = getattr(source.kernel, "rules", None)
        if isinstance(rules_src, dict):
            rules_iter = list(rules_src.values())
        else:
            rules_iter = list(getattr(source.kernel.config, "rules", []) or [])
        for r in rules_iter:
            w = getattr(r, "when", None)
            if not getattr(r, "enabled", True) or w is None:
                continue
            if "filewatch" not in (w.sources or []):
                continue
            for d in getattr(w, "dirs", []) or []:
                if d not in dirs and d not in own:
                    own.append(d)
            iv = int(getattr(w, "interval", 0) or 0)
            if iv > 0:
                interval = min(interval, float(iv))
        return dirs + own, interval, etype, enabled

    def resync_filewatch():
        """规则里加/删改目录后，把扫描范围同步过去，不然新目录永远等不到事件。"""
        hub_obj = getattr(source, "hub", None)
        if hub_obj is None or not hasattr(hub_obj, "apply_filewatch"):
            return
        all_dirs, interval, etype, enabled = filewatch_scan_plan()
        spec = {"dirs": all_dirs, "interval": interval, "types": etype,
                "enabled": enabled} if (all_dirs and enabled) else None
        try:
            cur = hub_obj.filewatch_status()
        except Exception:
            cur = {}
        want = filewatch_parse_dirs(spec) if spec else []
        if list(cur.get("dirs") or []) == list(want) and \
                float(cur.get("interval") or 0) == float(interval):
            return                      # 范围和间隔都没变，别白重启扫描线程
        try:
            hub_obj.apply_filewatch(spec)
            info("webapp", "文件监控扫描范围已按规则同步",
                 dirs=len(want), interval=interval)
        except Exception as e:
            warn("webapp", "按规则同步文件监控失败（规则已保存）", error=str(e))

    def reload_kernel():
        try:
            source.kernel.reload_rules()
        except ValueError as e:
            # 写入前的校验通常已覆盖；这里失败说明 rules.json 被外部改坏了
            error("webapp", "热重载规则失败，运行中的规则集未更新", error=str(e))
        resync_filewatch()

    def _role() -> str:
        """当前请求的权限：主口令 admin；临时口令 guest；本机免登录也是 admin。"""
        return str(request.environ.get("al_role") or "admin")

    def _public_rule_names() -> set[str]:
        data = _read_rules_file(rules_path)
        return {str(r.get("name")) for r in data.get("rules", [])
                if isinstance(r, dict) and _rule_visibility(r) == "public"}

    def _can_see_rule(name: str) -> bool:
        if _role() == "admin":
            return True
        return bool(name) and name in _public_rule_names()

    def _can_see_job(job) -> bool:
        """临时口令能看 public 规则的产物。"""
        if _role() == "admin":
            return True
        if job is None:
            return False
        return _can_see_rule(getattr(job, "rule", ""))

    def _decorate_rule(rule, kernel=None, summaries=None, now=None):
        """给规则补页面要用的派生字段，并明确 visibility 默认值。"""
        if not isinstance(rule, dict):
            return rule
        r = dict(rule)
        r["pinned"] = bool(r.get("pinned", False))
        if "enabled" in r:
            r["enabled"] = bool(r["enabled"])
        else:
            r["enabled"] = not bool(r.get("disabled", False))
        r["retry"] = int(r.get("retry") or 0)
        r["retryDelay"] = int(r.get("retryDelay") or DEFAULT_RETRY_DELAY)
        r["failLimit"] = int(r.get("failLimit") or 0)
        r["requireEvidence"] = bool(r.get("requireEvidence", False))
        streak = getattr(kernel, "_fail_streak", None) if kernel else None
        r["failStreak"] = int((streak or {}).get(r.get("name"), 0))
        summary = (summaries or {}).get(r.get("name")) or {}
        r["ratingAvg"] = summary.get("avg")
        r["ratingCount"] = int(summary.get("count") or 0)
        if kernel is not None and hasattr(kernel, "prompt_suggestions"):
            r["promptSuggestionCount"] = len(kernel.prompt_suggestions(rule=r.get("name")))
        else:
            r["promptSuggestionCount"] = 0
        cron = str((r.get("when") or {}).get("cron") or "").strip()
        r["nextRun"] = ""
        r["missedToday"] = 0
        r["missedTimes"] = []
        if cron and r["enabled"]:
            try:
                nxt = next_cron_time(cron, now or clock.now())
                r["nextRun"] = nxt.isoformat(timespec="minutes") if nxt else ""
            except ValueError:
                r["nextRun"] = ""      # 语法坏了：规则自己会打 WARN，页面显示「—」
            if kernel is not None and _role() == "admin" and hasattr(kernel, "cron_missed_today"):
                miss = kernel.cron_missed_today(r.get("name"), cron, now=now)
                r["missedToday"] = int(miss.get("count") or 0)
                r["missedTimes"] = list(miss.get("times") or [])
        r["visibility"] = _rule_visibility(r)
        return r

    def _public_view_of_rule(rule: dict) -> dict:
        """临时口令看到的公开规则：去掉本机目录/技能路径这类内部信息。"""
        r = dict(rule)
        r.pop("cwd", None)
        r.pop("skill", None)
        when = dict(r.get("when") or {})
        if when.get("dirs"):
            when["dirs"] = []          # 只告诉「有没有目录」，不暴露本机路径
            when["dirsConfigured"] = True
        r["when"] = when
        return r

    # ---------------- 页面 ----------------
    @app.errorhandler(Exception)
    def on_error(e):
        """接口异常给 JSON + 打日志；对外只回错误号，不回异常类型和消息。

        原来把 `type(e).__name__: e` 直接塞进 500 响应，会漏路径、字段名、内部状态
        （ASVS V7.4.1）。现在人拿错误号去日志里查。
        """
        if isinstance(e, HTTPException):
            return e
        ref = secrets.token_hex(4)
        exc("webapp", "请求处理异常", path=request.path, method=request.method,
            ref=ref, error="%s: %s" % (type(e).__name__, e))
        return jsonify({"ok": False,
                        "error": "服务端异常（错误号 %s），详情见日志" % ref}), 500

    @app.get("/")
    def index():
        # embed=1：只出内容、不出侧栏，供系统参数页把概览内嵌成一个 tab
        embed = 1 if request.args.get("embed") else 0
        resp = make_response(render_template("index.html", default_cwd=str(Path.cwd()),
                               current_role=_role(), version=__version__,
                               ui_lang=i18n.get_language(), embed=embed))
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        return resp

    @app.get("/admin")
    def admin_page():
        resp = make_response(render_template("admin.html", current_role=_role(),
                               version=__version__, ui_lang=i18n.get_language()))
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        return resp

    @app.get("/audit")
    def audit_page():
        """审计已经并进「系统参数」页的 tab，老链接只做跳转，别再维护两个页面。"""
        return redirect("/admin#audit")

    @app.get("/api/admin/audit")
    def api_admin_audit():
        """谁来过、谁动了什么。只读：没有清理入口，审计日志不该被人顺手删掉。"""
        ip = str(request.args.get("ip") or "").strip()
        kind = str(request.args.get("kind") or "").strip()
        q = str(request.args.get("q") or "").strip()
        try:
            limit = int(request.args.get("limit") or 300)
        except (TypeError, ValueError):
            limit = 300
        return jsonify({
            "ok": True,
            "rows": audit_log.query(limit=limit, ip=ip, q=q, kind=kind),
            "today": audit_log.today(),
            "ips": audit_log.ips(30),
        })

    @app.get("/api/admin/overview")
    def api_admin_overview():
        agents = dict(getattr(source.kernel.config, "agents", {}) or {})
        return jsonify({
            "ok": True,
            "version": __version__,
            "role": _role(),
            "backups": backup_store.list_backups(home_dir()),
            "adapters": adapter_registry.listing(),
            "defaultAgent": (source.kernel.config.default_agent()
                             if hasattr(source.kernel.config, "default_agent") else ""),
            "agents": [{"name": name, **adapter_registry.doctor(conf or {})}
                       for name, conf in agents.items()],
            "goalTemplates": goal_templates.listing(),
        })

    @app.get("/api/admin/agents")
    def api_admin_agents():
        cfg = source.kernel.config
        agents = dict(getattr(cfg, "agents", {}) or {})
        default = cfg.default_agent() if hasattr(cfg, "default_agent") else ""
        return jsonify({"ok": True, "defaultAgent": default,
                        "agents": [{"name": name, "config": conf or {},
                                    "isDefault": name == default,
                                    **adapter_registry.doctor(conf or {})}
                                   for name, conf in agents.items()],
                        "adapters": adapter_registry.listing(),
                        "agentTimeout": _agent_timeout(cfg),
                        "agentTimeoutMax": AGENT_TIMEOUT_MAX})

    @app.post("/api/admin/agents")
    def api_admin_agents_create():
        cfg = source.kernel.config
        body = request.get_json(silent=True) or {}
        try:
            parsed = _agent_spec_from_body(body)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        name, spec = parsed["name"], parsed["spec"]
        agents = copy.deepcopy(dict(getattr(cfg, "agents", {}) or {}))
        if name in agents:
            return jsonify({"ok": False, "error": f"Agent {name} 已存在"}), 409
        agents[name] = spec
        default = name if body.get("setDefault") else (
            cfg.default_agent() if hasattr(cfg, "default_agent")
            else next(iter(agents.keys()), ""))
        if default not in agents:
            default = name
        try:
            save_config_values(home_dir(), {"agents": agents, "defaultAgent": default})
        except OSError as e:
            return jsonify({"ok": False, "error": f"写配置失败：{e}"}), 500
        cfg.agents = agents
        cfg.default_agent_name = default
        info("webapp", "新增 Agent", name=name, default=default)
        return jsonify({"ok": True, "name": name, "agent": {
            "name": name, "config": spec, "isDefault": name == default,
            **adapter_registry.doctor(spec)}, "defaultAgent": default,
            "message": f"Agent {name} 已保存，新任务立即可用"})

    @app.put("/api/admin/agents/<name>")
    def api_admin_agents_update(name: str):
        cfg = source.kernel.config
        agents = copy.deepcopy(dict(getattr(cfg, "agents", {}) or {}))
        if name not in agents:
            return jsonify({"ok": False, "error": f"没有 Agent {name}"}), 404
        body = request.get_json(silent=True) or {}
        edit_keys = {"use", "adapter", "command", "agent", "timeout"}
        if any(k in body for k in edit_keys):
            payload = dict(agents[name])
            for key in edit_keys:
                if key in body:
                    payload[key] = body[key]
            if "adapter" in body and "command" not in body:
                payload.pop("command", None)
            if "command" in body and "adapter" not in body:
                payload.pop("adapter", None)
            payload["name"] = name
            try:
                spec = _agent_spec_from_body(payload)["spec"]
            except ValueError as e:
                return jsonify({"ok": False, "error": str(e)}), 400
            agents[name] = spec
        else:
            spec = agents[name]
        default = name if body.get("setDefault") else (
            cfg.default_agent() if hasattr(cfg, "default_agent") else "")
        if default not in agents:
            default = next(iter(agents.keys()), "")
        try:
            save_config_values(home_dir(), {"agents": agents, "defaultAgent": default})
        except OSError as e:
            return jsonify({"ok": False, "error": f"写配置失败：{e}"}), 500
        cfg.agents = agents
        cfg.default_agent_name = default
        info("webapp", "更新 Agent", name=name, default=default)
        return jsonify({"ok": True, "name": name, "agent": {
            "name": name, "config": spec, "isDefault": name == default,
            **adapter_registry.doctor(spec)}, "defaultAgent": default,
            "message": f"Agent {name} 已更新，新任务立即生效"})

    @app.delete("/api/admin/agents/<name>")
    def api_admin_agents_delete(name: str):
        cfg = source.kernel.config
        agents = copy.deepcopy(dict(getattr(cfg, "agents", {}) or {}))
        if name not in agents:
            return jsonify({"ok": False, "error": f"没有 Agent {name}"}), 404
        if len(agents) <= 1:
            return jsonify({"ok": False, "error": "至少要保留一个 Agent，不能删最后一个"}), 400
        default = cfg.default_agent() if hasattr(cfg, "default_agent") else ""
        if name == default:
            return jsonify({"ok": False,
                            "error": "这是默认 Agent，先把别的 Agent 设为默认再删"}), 409
        used_by = [r for r in list(getattr(source.kernel, "rules", {}).values())
                   if str(getattr(r, "agent", "") or "") == name]
        force = str(request.args.get("force") or "").lower() in ("1", "true", "yes")
        if used_by and not force:
            return jsonify({"ok": False,
                            "error": "这些规则还在用它：" + "、".join(r.name for r in used_by)
                                     + "；删除后它们会回落到默认 Agent。确认请带上 force=1"}), 409
        agents.pop(name)
        if default not in agents:
            default = next(iter(agents.keys()), "")
        try:
            save_config_values(home_dir(), {"agents": agents, "defaultAgent": default})
        except OSError as e:
            return jsonify({"ok": False, "error": f"写配置失败：{e}"}), 500
        cfg.agents = agents
        cfg.default_agent_name = default
        info("webapp", "删除 Agent", name=name, default=default)
        return jsonify({"ok": True, "defaultAgent": default,
                        "message": f"Agent {name} 已删除；引用它的规则会回落到默认 Agent"})

    # ---- 连接器：系统参数页的「连接器」tab，会话里 @ 引用也靠这几个接口 ----
    def _conn_error(exc) -> tuple:
        return jsonify(exc.as_dict()), getattr(exc, "status", 400)

    @app.get("/api/connectors")
    def api_connectors_list():
        from . import connectors as conn
        types = [{"id": tid, "label": meta["label"], "baseUrl": meta["baseUrl"],
                  "auth": meta["auth"], "kinds": meta["kinds"],
                  "tokenHint": meta.get("tokenHint", ""),
                  "skill": meta.get("skill", ""),
                  "fields": meta.get("fields") or {}}
                 for tid, meta in conn.TYPES.items()]
        report = conn.plugin_report()
        try:
            from autoloop.config import Config
            skill_dir = str(getattr(Config.load(home_dir() / "config.json"), "skill_dir", "") or "")
        except Exception:  # noqa: BLE001 - 配置读坏不该让连接器页打不开
            skill_dir = ""
        return jsonify({"ok": True, "connectors": conn.list_connectors(), "types": types,
                        "skills": conn.available_skills(skill_dir),
                        "cache": conn.cache_stats(),
                        "pluginDirs": report["dirs"],
                        "plugins": report["plugins"],
                        "disabled": report["disabled"],
                        "core": report["core"],
                        "installDir": str(conn.install_dir())})

    @app.get("/api/connector-plugins")
    def api_connector_plugins():
        """连接器插件清单：扫了哪些目录、各有几个类型、哪个加载失败。"""
        from . import connectors as conn
        return jsonify({"ok": True, **conn.plugin_report()})

    @app.get("/api/connector-plugins/doctor")
    def api_connector_plugins_doctor():
        """连接器自检：插件合不合规、每个实例能不能用，一次说清。"""
        from . import connectors as conn
        return jsonify({"ok": True, **conn.doctor()})

    @app.post("/api/connector-plugins/<type_>/enable")
    def api_connector_plugin_enable(type_: str):
        from . import connectors as conn
        try:
            result = conn.set_plugin_enabled(type_, True)
        except conn.ConnectorError as exc:
            return jsonify(exc.as_dict()), getattr(exc, "status", 400)
        info("webapp", "启用连接器插件", type=type_)
        return jsonify({"ok": True, **result, **conn.plugin_report()})

    @app.post("/api/connector-plugins/<type_>/disable")
    def api_connector_plugin_disable(type_: str):
        from . import connectors as conn
        try:
            result = conn.set_plugin_enabled(type_, False)
        except conn.ConnectorError as exc:
            return jsonify(exc.as_dict()), getattr(exc, "status", 400)
        info("webapp", "停用连接器插件", type=type_)
        return jsonify({"ok": True, **result, **conn.plugin_report()})

    @app.delete("/api/connector-plugins/<type_>")
    def api_connector_plugin_delete(type_: str):
        """删代码目录。内置插件不让删，只能停用或在用户目录里覆盖。"""
        from . import connectors as conn
        try:
            result = conn.remove_plugin(type_)
        except conn.ConnectorError as exc:
            return jsonify(exc.as_dict()), getattr(exc, "status", 400)
        info("webapp", "删除连接器插件", type=type_)
        return jsonify({"ok": True, **result, **conn.plugin_report()})

    @app.post("/api/connector-plugins/reload")
    def api_connector_plugins_reload():
        """放好新连接器/改完代码后点一下：重新扫目录，不用重启服务。"""
        from . import connectors as conn
        loaded = conn.reload_plugins()
        info("webapp", "重载连接器插件", count=len(loaded))
        return jsonify({"ok": True, **conn.plugin_report()})

    @app.post("/api/connector-plugins/import")
    def api_connector_plugins_import():
        """装一套连接器代码：传 zip，或给一个本机目录路径。

        装进用户插件目录（<数据目录>/connector-plugins 或 config.json 的
        connectorDirs），装完立刻加载，返回每个新类型成没成。
        """
        from . import connectors as conn
        request.max_content_length = (conn.INSTALL_MAX_BYTES) + (1 << 20)
        try:
            upload = request.files.get("file")
            if upload is not None and upload.filename:
                data = upload.read()
                result = conn.install_plugin_zip(data, upload.filename)
                how = upload.filename
            else:
                body = request.get_json(silent=True) or {}
                path = str(body.get("path") or "").strip()
                result = conn.install_plugin_path(path, str(body.get("type") or ""))
                how = path
            result = conn.installed_report(result)
        except conn.ConnectorError as exc:
            return jsonify(exc.as_dict()), getattr(exc, "status", 400)
        info("webapp", "导入连接器插件", source=how,
             types=[x["type"] for x in result.get("installed", [])])
        return jsonify({"ok": True, **result})

    @app.post("/api/connectors/cache/refresh")
    def api_connectors_cache_refresh():
        """人按「刷新」：把对象缓存清掉，下一次取的就是线上最新。"""
        from . import connectors as conn
        body = request.get_json(silent=True) or {}
        ref = str(body.get("ref") or "").strip()
        n = conn.clear_cache(ref)
        return jsonify({"ok": True, "cleared": n, "ref": ref})

    @app.post("/api/connectors")
    def api_connectors_create():
        from . import connectors as conn
        body = request.get_json(silent=True) or {}
        try:
            item = conn.save_connector(body)
        except conn.ConnectorError as exc:
            return _conn_error(exc)
        info("webapp", "新增连接器", id=item["id"], type=item["type"])
        return jsonify({"ok": True, "connector": item})

    @app.patch("/api/connectors/<cid>")
    def api_connectors_update(cid: str):
        from . import connectors as conn
        body = request.get_json(silent=True) or {}
        try:
            item = conn.save_connector(body, cid)
        except conn.ConnectorError as exc:
            return _conn_error(exc)
        return jsonify({"ok": True, "connector": item})

    @app.delete("/api/connectors/<cid>")
    def api_connectors_delete(cid: str):
        from . import connectors as conn
        try:
            conn.delete_connector(cid)
        except conn.ConnectorError as exc:
            return _conn_error(exc)
        info("webapp", "删除连接器", id=cid)
        return jsonify({"ok": True, "id": cid})

    @app.post("/api/connectors/<cid>/test")
    def api_connectors_test(cid: str):
        from . import connectors as conn
        try:
            result = conn.probe_connector(cid)
        except conn.ConnectorError as exc:
            return jsonify({"ok": False, "error": exc.code, "message": exc.message,
                            "hint": exc.hint,
                            "steps": [{"key": "precheck", "label": "探测",
                                       "ok": False, "detail": exc.message, "ms": 0}]})
        return jsonify(result)

    @app.get("/api/connectors/<cid>/search")
    def api_connectors_search(cid: str):
        from . import connectors as conn
        kind = (request.args.get("kind") or "").strip()
        q = request.args.get("q") or ""
        try:
            rows = conn.search_objects(cid, kind, q, limit=20)
        except conn.ConnectorError as exc:
            return _conn_error(exc)
        return jsonify({"ok": True, "kind": kind, "objects": rows})

    @app.get("/api/admin/notify")
    def api_admin_notify_get():
        cfg = source.kernel.config
        channels = dict(getattr(cfg, "channels", {}) or {})
        rows = []
        for name, spec in channels.items():
            spec = spec if isinstance(spec, dict) else {}
            use = str(spec.get("use") or name)
            rows.append({"name": name, "use": use,
                         "kind": spec.get("kind", ""),
                         "url": spec.get("url") or spec.get("webhook") or "",
                         "locked": use not in ("desktop", "webhook", "feishu")})
        return jsonify({"ok": True, "channels": rows,
                        "notify": list(getattr(cfg, "notify", []) or []),
                        "notifyResult": bool(getattr(cfg, "notify_result", True)),
                        "notifyAnswer": bool(getattr(cfg, "notify_answer", True)),
                        "notifyLink": bool(getattr(cfg, "notify_link", True)),
                        "supported": ["desktop", "webhook", "feishu"]})

    @app.post("/api/admin/notify")
    def api_admin_notify_save():
        cfg = source.kernel.config
        body = request.get_json(silent=True) or {}
        rows = body.get("channels")
        if not isinstance(rows, list):
            return jsonify({"ok": False, "error": "channels 要传数组"}), 400
        old = dict(getattr(cfg, "channels", {}) or {})
        channels, errors = {}, []
        for row in rows:
            if not isinstance(row, dict):
                errors.append("通道项要是对象")
                continue
            try:
                name, spec = _channel_spec_from_body(row)
            except ValueError as e:
                errors.append(str(e))
                continue
            if name in channels:
                errors.append(f"通道名 {name} 重复")
                continue
            channels[name] = spec
        for name, spec in old.items():
            use = str((spec or {}).get("use", name))
            if use not in ("desktop", "webhook", "feishu"):
                channels.setdefault(name, spec)
        if errors:
            return jsonify({"ok": False, "error": "；".join(errors)}), 400
        notify = body.get("notify")
        if notify is None:
            notify = list(getattr(cfg, "notify", []) or [])
        if not isinstance(notify, list):
            return jsonify({"ok": False, "error": "notify 要传数组"}), 400
        notify = [str(x).strip() for x in notify if str(x).strip()]
        unknown = [x for x in notify if x not in channels]
        if unknown:
            return jsonify({"ok": False,
                            "error": "发送列表里有未配置的通道：" + "、".join(unknown)}), 400
        flags = {}
        for key, attr in (("notifyResult", "notify_result"),
                          ("notifyAnswer", "notify_answer"),
                          ("notifyLink", "notify_link")):
            if key in body:
                flags[key] = bool(body.get(key))
        values = {"channels": channels, "notify": notify}
        values.update(flags)
        try:
            save_config_values(home_dir(), values)
        except OSError as e:
            return jsonify({"ok": False, "error": f"写配置失败：{e}"}), 500
        cfg.channels = channels
        cfg.notify = notify
        for key, attr in (("notifyResult", "notify_result"),
                          ("notifyAnswer", "notify_answer"),
                          ("notifyLink", "notify_link")):
            if key in flags:
                setattr(cfg, attr, flags[key])
        notifier = getattr(source, "notifier", None)
        if notifier is not None and hasattr(notifier, "reload"):
            notifier.reload()
        info("webapp", "通知通道已更新", channels=",".join(channels.keys()),
             notify=",".join(notify))
        return jsonify({"ok": True, "channels": channels, "notify": notify,
                        "message": "通知通道已保存，下一条通知立即按新配置发送"})

    @app.post("/api/admin/notify/test")
    def api_admin_notify_test():
        body = request.get_json(silent=True) or {}
        notifier = getattr(source, "notifier", None)
        if notifier is None:
            return jsonify({"ok": False, "error": "当前进程没有通知器（CLI 模式下不可测）"}), 400
        text = str(body.get("text") or "agent-autoloop 通知通道测试：收到这条说明配置可用。")
        results = notifier.deliver({"kind": "notice", "text": text[:200], "card": None})
        ok = all(r.get("ok") for r in results)
        return jsonify({"ok": ok, "results": results,
                        "message": ("测试通知已发出" if ok
                                    else "有通道发送失败，看看地址或机器人权限")})

    @app.get("/api/admin/backup")
    def api_admin_backup():
        path = backup_store.create(home_dir())
        return send_file(str(path), as_attachment=True, download_name=path.name)

    def _backup_file(name: str) -> Path:
        """只认 backups 目录下的 .zip，别让人用 ../ 读到别处。"""
        base = backup_store.backups_dir(home_dir())
        safe = Path(str(name or "")).name
        if not safe.lower().endswith(".zip"):
            raise ValueError("只支持 .zip 备份包")
        path = base / safe
        if not path.is_file():
            raise ValueError(f"没有这个备份：{safe}")
        return path

    @app.get("/api/admin/backups")
    def api_admin_backups():
        items = []
        for it in backup_store.list_backups(home_dir()):
            row = dict(it)
            try:
                row.update(backup_store.inspect(backup_store.backups_dir(home_dir()) / it["name"]))
            except (ValueError, OSError, zipfile.BadZipFile) as e:
                row["error"] = str(e)
            items.append(row)
        return jsonify({"ok": True, "backups": items,
                        "pending": backup_store.read_pending(home_dir())})

    @app.get("/api/admin/backups/<name>")
    def api_admin_backup_download(name):
        try:
            path = _backup_file(name)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 404
        return send_file(str(path), as_attachment=True, download_name=path.name)

    @app.post("/api/admin/restore")
    def api_admin_restore():
        """登记一次恢复：校验包、存盘、写 pending。真正落地在下次启动前做。

        边跑边换库换配置一定会出问题（SQLite 有连接、Flask 已加载模板），
        所以这里不立即恢复，而是重启时统一应用，并明确告诉人下一步。
        """
        request.max_content_length = 2 << 30
        home = home_dir()
        incoming = backup_store.backups_dir(home) / "incoming"
        incoming.mkdir(parents=True, exist_ok=True)

        selected = str(request.form.get("name") or "").strip()
        upload = request.files.get("file")
        if upload is not None and upload.filename:
            safe = Path(upload.filename).name
            if not safe.lower().endswith(".zip"):
                return jsonify({"ok": False, "error": "只支持 .zip 备份包"}), 400
            target = incoming / safe
            upload.save(str(target))
            src = target
        elif selected:
            try:
                src = _backup_file(selected)
            except ValueError as e:
                return jsonify({"ok": False, "error": str(e)}), 404
        else:
            return jsonify({"ok": False, "error": "选一个已有备份，或上传一个 .zip"}), 400

        try:
            info = backup_store.inspect(src)
            # 一定要能读出库和工厂数据，否则恢复了也是空壳
            pending = backup_store.stage(home, src, actor=str(request.headers.get("X-Factory-Actor") or "admin"))
        except (ValueError, OSError, zipfile.BadZipFile) as e:
            return jsonify({"ok": False, "error": f"这个包不能用：{e}"}), 400
        return jsonify({"ok": True, "pending": pending, "info": info,
                        "message": "已登记。执行「重启服务」后生效，重启前不会动现有数据。"})

    @app.delete("/api/admin/restore")
    def api_admin_restore_cancel():
        backup_store.drop_pending(home_dir())
        return jsonify({"ok": True})

    @app.get("/api/admin/logs")
    def api_admin_logs():
        path = backup_store.export_logs(home_dir())
        return send_file(str(path), as_attachment=True, download_name=path.name)


    @app.get("/reply")
    def reply_page():
        from .sources.http import render_reply_page
        return Response(render_reply_page(source.kernel),
                        mimetype="text/html")

    # ---------------- 拍板事件流：给本地监听器订阅 ----------------
    @app.get("/api/watch/rules")
    def api_watch_rules():
        """可订阅的自动化任务清单，给监听器列出来让人自己挑。"""
        return jsonify({"ok": True, "rules": watch.list_rules(source.kernel),
                        "subscribers": watch.subscribers()})

    @app.get("/api/watch/events")
    def api_watch_events():
        """拍板事件流（SSE）。?rules=周报提醒,发布巡检 只推这几个任务，不填就全推。"""
        raw = str(request.args.get("rules") or "")
        rules = [x.strip() for x in raw.replace(";", ",").replace("|", ",").split(",")
                 if x.strip()]
        sid, sub = watch.subscribe(rules)

        def gen():
            try:
                for frame in watch.frames(sub):
                    yield frame
            finally:
                # 监听器一断就摘订阅，否则这张表会越攒越大
                watch.unsubscribe(sid)

        resp = Response(stream_with_context(gen()), mimetype="text/event-stream")
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Accel-Buffering"] = "no"   # 反代别攒包，攒了客户端会以为断了
        resp.headers["Connection"] = "keep-alive"
        return resp

    @app.post("/api/watch/test")
    def api_watch_test():
        """自检：推一条假拍板，确认监听器收得到、弹得出来。"""
        body = request.get_json(silent=True) or {}
        rule = str(body.get("rule") or "").strip()
        ev = {"type": "ask", "rule": rule, "job": "selftest", "card": "selftest-1",
              "title": "自检：这是一条测试拍板",
              "text": "收到这条说明事件流是通的，不用点进去、也不用回复。",
              "options": ["知道了"], "at": clock.now_iso()}
        return jsonify({"ok": True, "sent": watch.publish(ev)})

    # ---------------- API：状态 ----------------
    @app.get("/api/state")
    def api_state():
        role = request.environ.get("al_role", "admin")
        # 别再自己算一遍「我是谁」：跟会话页、工单、审计读同一份认人结果，
        # 否则页面右上角写着「管理员」、气泡上却挂着 IP 昵称，两处对不上。
        holder = str(_requester().get("by") or "")
        status = source.kernel.status()
        cards = source.kernel.open_cards()
        if role != "admin":
            public = _public_rule_names()
            status["rules"] = [n for n in status.get("rules", []) if n in public]
            visible = [j for j in source.kernel.jobs.values() if _can_see_job(j)]
            status["jobs"] = len(visible)
            counts = {}
            for j in visible:
                counts[j.status] = counts.get(j.status, 0) + 1
            status["job_status"] = {k: counts.get(k, 0) for k in
                                    ("queued", "running", "waiting", "done",
                                     "failed", "cancelled")}
            cards = [c for c in cards
                     if _can_see_rule(getattr(source.kernel.jobs.get(c.job_id),
                                             "rule", ""))]
            status["open_cards"] = len(cards)
        return jsonify({
            "status": status,
            "open_cards": cards,
            "role": role,
            "holder": holder,
        })

    # ---------------- API：Agent 异步操作 ----------------

    @app.get("/api/agent-ops/<op_id>")
    def api_agent_op(op_id: str):
        with _ASYNC_LOCK:
            rec = _ASYNC_OPS.get(op_id)
            if not rec:
                return jsonify({"ok": False, "error": "这个 Agent 任务不存在或已被清理"}), 404
            out = dict(rec)
        return jsonify({"ok": True, "op": out})

    # ---------------- API：只读的出身信息（临时令牌也能看） ----------------
    @app.get("/api/about")
    def api_about():
        return jsonify({
            "ok": True,
            "version": __version__,
            "home": str(home_dir()),
            "agents": list(getattr(source.kernel.config, "agents", {}) or {}),
            # 规则表单的 Agent 下拉与「按类型显示字段」都靠这张表
            "agentAdapters": {name: str((conf or {}).get("adapter") or (conf or {}).get("use") or "")
                              for name, conf in (getattr(source.kernel.config, "agents", {}) or {}).items()},
        })

    # ---------------- API：运行参数 ----------------
    # ---------------- 外部事件入口的准入：IP 白名单 / 频控 / 台账 / 换 key ----------------
    def _ip_entry_ok(text: str) -> bool:
        """单个 IP 或 CIDR 写错了要当场拒，别等投递时才静默全拒。"""
        import ipaddress
        t = (text or "").strip()
        if not t:
            return False
        try:
            (ipaddress.ip_network(t, strict=False) if "/" in t
             else ipaddress.ip_address(t))
            return True
        except ValueError:
            return False

    def _save_hub(**kv):
        """只改 config.json 的 hub 里这几个键，其它原样保留（临时文件替换，写不坏）。"""
        cfg = load_json(home_dir() / "config.json")
        hub = cfg.setdefault("hub", {})
        hub.update(kv)
        save_config_value(home_dir(), "hub", hub)

    @app.get("/api/ingress")
    def api_ingress_get():
        return jsonify({
            "ok": True,
            "allowIps": list(getattr(source, "allow_ips", [])),
            "ratePerMin": getattr(getattr(source, "rate", None), "limit", 120),
            "sourceKeySet": bool(getattr(source, "source_key", "")),
            "sourceKeyHint": ("…" + source.source_key[-4:]) if getattr(source, "source_key", "") else "",
            "url": "/v1/events",
            "recent": source.audit.tail(20) if getattr(source, "audit", None) else [],
        })

    @app.post("/api/ingress")
    def api_ingress_post():
        body = request.get_json(silent=True) or {}
        allow = parse_ips(body.get("allowIps"))
        bad = [x for x in allow if not _ip_entry_ok(x)]
        if bad:
            return jsonify({"ok": False,
                            "error": "IP 或网段写错：" + "、".join(bad) + "。下一步：按 10.0.0.5 或 10.0.0.0/24 这种格式改。"}), 400
        try:
            rate = int(body.get("ratePerMin", 120))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "每分钟上限应为整数。下一步：填 0–10000 的整数。"}), 400
        if rate < 0 or rate > 10000:
            return jsonify({"ok": False, "error": "每分钟上限请填 0–10000 的整数。"}), 400
        _save_hub(allowIps=allow, ratePerMin=rate)
        source.allow_ips = allow
        source.rate.set_limit(rate)
        info("webapp", "外部事件准入已更新", allowIps=len(allow), ratePerMin=rate)
        return jsonify({"ok": True, "allowIps": allow, "ratePerMin": rate})

    @app.post("/api/sourceKey")
    def api_source_key():
        """生成/重置 sourceKey：明文只回这一次，config.json 里存明文（它要参与比对）。"""
        key = gen_token()
        _save_hub(sourceKey=key)
        source.source_key = key
        guard.source_key = key
        info("webapp", "sourceKey 已重置", hint="…" + key[-4:])
        return jsonify({"ok": True, "sourceKey": key,
                        "hint": "…" + key[-4:],
                        "note": "旧 key 立即失效；这个明文只显示这一次"})

    @app.get("/api/config")
    def api_config():
        cfg = source.kernel.config
        return jsonify({
            "ok": True,
            "maxConcurrent": int(getattr(cfg, "max_concurrent", 1) or 1),
            "maxConcurrentLimit": MAX_CONCURRENT_LIMIT,
            "retentionDays": int(getattr(cfg, "retention_days", 0) or 0),
            "agentTimeout": _agent_timeout(cfg),
            "agentTimeoutMax": AGENT_TIMEOUT_MAX,
            "negativeOptions": [str(x) for x in (getattr(cfg, "negative_options", []) or [])],
            "systemPrompt": str(getattr(cfg, "system_prompt", "") or ""),
            "systemPromptDefault": DEFAULT_SYSTEM_PROMPT,
            "systemPromptLimit": MAX_SYSTEM_PROMPT,
            "promptTemplates": dict(getattr(cfg, "prompt_templates", {}) or {}),
            "promptTemplatesDefault": default_prompt_templates(),
            "promptTemplateLimit": MAX_PROMPT_TEMPLATE,
            "promptTemplateNames": dict(PROMPT_TEMPLATE_NAMES),
            "promptTemplateTokens": {k: list(v) for k, v in PROMPT_TEMPLATE_TOKENS.items()},
            "promptTemplateRequired": {k: list(v) for k, v in PROMPT_TEMPLATE_REQUIRED.items()},
            # 内置否定词只读展示，和 kernel 的判定表是同一份，避免前端抄一份漂移
            "negativeBuiltin": list(NEGATIVE_WORDS),
            "backupKeep": int(getattr(cfg, "backup_keep", BACKUP_KEEP) or BACKUP_KEEP),
            "backupKeepLimit": BACKUP_KEEP_LIMIT,
            "pythonVenv": str(getattr(cfg, "python_venv", "") or ""),
            "skillDir": str(getattr(cfg, "skill_dir", "") or ""),
            "skillDirInfo": _skill_dir_info(getattr(cfg, "skill_dir", "")),
            "checkTimeout": int(getattr(cfg, "check_timeout", 300) or 300),
            "factoryMaxRuns": int(getattr(cfg, "factory_max_runs", FACTORY_MAX_RUNS_DEFAULT)
                                  or FACTORY_MAX_RUNS_DEFAULT),
            "factoryMaxRunsMin": FACTORY_MAX_RUNS_MIN,
            "factoryMaxRunsMax": FACTORY_MAX_RUNS_MAX,
            "agentContextWindow": int(getattr(cfg, "agent_context_window",
                                              AGENT_CONTEXT_WINDOW_DEFAULT) or AGENT_CONTEXT_WINDOW_DEFAULT),
            "agentContextWindowMin": AGENT_CONTEXT_WINDOW_MIN,
            "agentContextWindowMax": AGENT_CONTEXT_WINDOW_MAX,
            "agentCompressAt": int(getattr(cfg, "agent_compress_at", AGENT_COMPRESS_AT_DEFAULT)
                                   or AGENT_COMPRESS_AT_DEFAULT),
            "agentCompressAtMin": AGENT_COMPRESS_AT_MIN,
            "agentCompressAtMax": AGENT_COMPRESS_AT_MAX,
            "logLevel": str(getattr(cfg, "log_level", "") or ""),
            "logLevels": list(LOG_LEVELS),
            "requireAuth": bool(guard.require_auth),
            "authRequired": guard.auth_required,
            "loopback": guard.loopback,
            "version": __version__,
            "home": str(home_dir()),
            "agents": list(getattr(cfg, "agents", {}) or {}),
            # 规则表单要按 Agent 类型决定显示哪些字段（比如只有 icode 才有 -a 角色）
            "agentAdapters": {name: str((conf or {}).get("adapter") or (conf or {}).get("use") or "")
                              for name, conf in (getattr(cfg, "agents", {}) or {}).items()},
            # 页面直接看得到现在有几个在跑，改并发数时心里有数
            "running": sum(1 for j in source.kernel.jobs.values()
                           if j.status == "running"),
        })

    @app.post("/api/ui/lang")
    def api_ui_lang():
        """右上角 ZH / EN：直接切进程语言并落盘，页面重载后整站一起变。

        语言是服务端渲染的一部分，只靠前端替换文本会留下「菜单英文、正文中文」
        这种混合态，所以这里一律重启一次渲染（前端拿到 ok 后 reload）。
        """
        body = request.get_json(silent=True) or {}
        lang = i18n.normalize_language(body.get("lang"), default="")
        if lang not in i18n.SUPPORTED:
            return jsonify({"ok": False, "error": "lang 只能是 zh 或 en"}), 400
        try:
            save_config_value(home_dir(), "language", lang)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"写入 config.json 失败：{exc}"}), 500
        i18n.set_language(lang)
        return jsonify({"ok": True, "lang": lang})

    @app.post("/api/config")
    def api_config_update():
        body = request.get_json(silent=True) or {}
        cfg = source.kernel.config
        supported = ("maxConcurrent", "retentionDays", "agentTimeout",
                     "negativeOptions", "backupKeep", "logLevel", "requireAuth",
                     "systemPrompt", "promptTemplates", "pythonVenv", "checkTimeout",
                     "factoryMaxRuns", "skillDir", "agentContextWindow", "agentCompressAt")
        if not any(k in body for k in supported):
            return jsonify({"ok": False,
                            "error": "没有可改的配置项（支持 " + " / ".join(supported) + "）"}), 400
        changed, msgs = {}, []
        if "systemPrompt" in body:
            raw = body.get("systemPrompt")
            if not isinstance(raw, str):
                return jsonify({"ok": False,
                                "error": "系统提示词要传文本"}), 400
            text = raw.strip()
            if len(text) > MAX_SYSTEM_PROMPT:
                return jsonify({"ok": False,
                                "error": f"系统提示词最多 {MAX_SYSTEM_PROMPT} 个字符"}), 400
            save_config_value(home_dir(), "systemPrompt", text)
            cfg.system_prompt = text
            changed["systemPrompt"] = text
            msgs.append("系统提示词已保存，对新任务生效" if text
                        else "系统提示词已清空，新任务不再追加")
        if "promptTemplates" in body:
            raw = body.get("promptTemplates")
            if not isinstance(raw, dict):
                return jsonify({"ok": False,
                                "error": "提示词模板要传对象"}), 400
            incoming = {}
            for key, value in raw.items():
                if key not in DEFAULT_PROMPT_TEMPLATES:
                    return jsonify({"ok": False,
                                    "error": f"未知提示词模板：{key}"}), 400
                if not isinstance(value, str):
                    return jsonify({"ok": False,
                                    "error": f"提示词模板 {key} 要传文本"}), 400
                err = validate_prompt_template(key, value)
                if err:
                    return jsonify({"ok": False,
                                    "error": f"{PROMPT_TEMPLATE_NAMES.get(key, key)}：{err}"}), 400
                incoming[key] = value.strip()
            if not incoming:
                return jsonify({"ok": False, "error": "没有要保存的提示词模板"}), 400
            templates = dict(getattr(cfg, "prompt_templates", {}) or {})
            templates.update(incoming)
            save_config_value(home_dir(), "promptTemplates", templates)
            cfg.prompt_templates = templates
            changed["promptTemplates"] = {k: templates[k] for k in incoming}
            msgs.append("提示词模板已保存，对新任务生效")
        if "maxConcurrent" in body:
            try:
                n = _max_concurrent(body.get("maxConcurrent"))
            except ValueError as e:
                return jsonify({"ok": False, "error": _actionable(str(e))}), 400
            # 先落盘再改内存：写盘失败就不要假装改成功了
            save_config_value(home_dir(), "maxConcurrent", n)
            cfg.max_concurrent = n
            changed["maxConcurrent"] = n
            msgs.append(f"已改为同时跑 {n} 个任务，立即生效")
        if "retentionDays" in body:
            try:
                days = int(body.get("retentionDays"))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "保留天数要填整数。下一步：填 0–3650 的整数，0 表示永不清理。"}), 400
            if days < 0 or days > 3650:
                return jsonify({"ok": False,
                                "error": "保留天数要在 0 到 3650 之间（0 = 永不清理）"}), 400
            save_config_value(home_dir(), "retentionDays", days)
            cfg.retention_days = days
            changed["retentionDays"] = days
            msgs.append(f"执行记录保留 {days} 天，下次启动清理时生效"
                        if days else "已改为永不清理执行记录，下次启动生效")
        if "agentTimeout" in body:
            try:
                sec = int(body.get("agentTimeout"))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "单任务超时要填整数秒。下一步：填 10–86400 的整数秒。"}), 400
            if sec < 10 or sec > AGENT_TIMEOUT_MAX:
                return jsonify({"ok": False,
                                "error": f"单任务超时要在 10 到 {AGENT_TIMEOUT_MAX} 秒之间"}), 400
            save_agents_timeout(home_dir(), sec)
            for a in (getattr(cfg, "agents", {}) or {}).values():
                if isinstance(a, dict):
                    a["timeout"] = sec
            changed["agentTimeout"] = sec
            msgs.append(f"单任务超时已改为 {sec} 秒，下一个任务起生效")
        if "negativeOptions" in body:
            raw = body.get("negativeOptions")
            if isinstance(raw, str):
                items = [x.strip() for x in raw.replace("，", ",").replace("、", ",").split(",")]
            elif isinstance(raw, list):
                items = [str(x).strip() for x in raw]
            else:
                return jsonify({"ok": False,
                                "error": "否定词要传数组，或逗号分隔的字符串。下一步：单个否定词别超过 20 个字。"}), 400
            items = [x for x in items if x][:50]
            if any(len(x) > 20 for x in items):
                return jsonify({"ok": False, "error": "单个否定词别超过 20 个字"}), 400
            save_config_value(home_dir(), "negativeOptions", items)
            cfg.negative_options = items
            changed["negativeOptions"] = items
            msgs.append(f"否定词已保存 {len(items)} 个" if items else "已清空自定义否定词")
        if "backupKeep" in body:
            try:
                keep = int(body.get("backupKeep"))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "备份保留份数要填整数。下一步：填 1–365 的整数。"}), 400
            if keep < 1 or keep > BACKUP_KEEP_LIMIT:
                return jsonify({"ok": False,
                                "error": f"备份保留份数要在 1 到 {BACKUP_KEEP_LIMIT} 之间"}), 400
            save_config_value(home_dir(), "backupKeep", keep)
            cfg.backup_keep = keep
            changed["backupKeep"] = keep
            msgs.append(f"备份保留 {keep} 份，下次启动备份时生效")
        if "pythonVenv" in body:
            raw = body.get("pythonVenv")
            if not isinstance(raw, str):
                return jsonify({"ok": False, "error": "虚拟环境路径要传文本"}), 400
            text = raw.strip()
            if text:
                path = Path(text).expanduser()
                if not path.is_absolute():
                    return jsonify({"ok": False,
                                    "error": "虚拟环境路径要填绝对路径，例如 /home/me/venv；留空表示用系统 python"}), 400
                if not path.is_dir():
                    return jsonify({"ok": False,
                                    "error": f"虚拟环境目录不存在：{path}"}), 400
                interp = next((p for p in (path / "bin" / "python3", path / "bin" / "python",
                                           path / "Scripts" / "python.exe") if p.is_file()), None)
                if interp is None:
                    return jsonify({"ok": False,
                                    "error": f"{path} 不是可用的虚拟环境：找不到 bin/python3 或 Scripts/python.exe"}), 400
                text = str(path)
            save_config_value(home_dir(), "pythonVenv", text)
            cfg.python_venv = text
            from . import venv as _venv
            _venv.configure(text)
            svc = app.extensions.get("goal_v3_service")
            if svc is not None and hasattr(svc, "set_python_venv"):
                svc.set_python_venv(text)
            changed["pythonVenv"] = text
            msgs.append(f"检查点默认用虚拟环境 {text}，下一次试跑/验收立即生效" if text
                        else "检查点恢复用系统 python")
        if "skillDir" in body:
            raw = body.get("skillDir")
            if not isinstance(raw, str):
                return jsonify({"ok": False, "error": "Skill 目录要传文本"}), 400
            text = raw.strip()
            if text:
                path = Path(text).expanduser()
                if not path.is_absolute():
                    return jsonify({"ok": False,
                                    "error": "Skill 目录要填绝对路径，例如 C:\\Users\\me\\skills"}), 400
                if not path.is_dir():
                    return jsonify({"ok": False,
                                    "error": f"目录不存在：{path}。下一步：填一个已经存在的目录，里面每个子目录算一个 skill。"}), 400
                text = str(path)
            save_config_value(home_dir(), "skillDir", text)
            cfg.skill_dir = text
            changed["skillDir"] = text
            n = len(_skills.list_skills(text))
            msgs.append(f"Skill 目录已设为 {text}，读到 {n} 个 skill；会话里打 / 就能选"
                        if text else "已清空 Skill 目录，会话里打 / 不再列 skill")
        if "checkTimeout" in body:
            raw = body.get("checkTimeout")
            try:
                n = int(raw)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "检查点超时要传整数秒"}), 400
            if n < CHECK_TIMEOUT_MIN or n > CHECK_TIMEOUT_MAX:
                return jsonify({"ok": False,
                                "error": f"检查点超时要在 {CHECK_TIMEOUT_MIN}～{CHECK_TIMEOUT_MAX} 秒之间"}), 400
            save_config_value(home_dir(), "checkTimeout", n)
            cfg.check_timeout = n
            svc = app.extensions.get("goal_v3_service")
            if svc is not None and hasattr(svc, "set_check_timeout"):
                svc.set_check_timeout(n)
            changed["checkTimeout"] = n
            msgs.append(f"检查点超时 {n} 秒，下一次试跑/验收立即生效")
        if "factoryMaxRuns" in body:
            raw = body.get("factoryMaxRuns")
            try:
                n = int(raw)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "工厂在跑轮次上限要传整数"}), 400
            if n < FACTORY_MAX_RUNS_MIN or n > FACTORY_MAX_RUNS_MAX:
                return jsonify({"ok": False,
                                "error": f"工厂在跑轮次上限要在 {FACTORY_MAX_RUNS_MIN}～{FACTORY_MAX_RUNS_MAX} 之间"}), 400
            save_config_value(home_dir(), "factoryMaxRuns", n)
            cfg.factory_max_runs = n
            svc = app.extensions.get("factory_service")
            if svc is not None:
                svc.max_runs = n
                try:
                    svc.dispatch_queue(actor="config")
                except Exception:  # 补位失败不影响保存本身
                    app.logger.exception("保存轮次上限后补位失败")
            changed["factoryMaxRuns"] = n
            msgs.append(f"工厂同时在跑 {n} 个轮次，正在跑的排队单会立刻补位")
        if "agentContextWindow" in body:
            raw = body.get("agentContextWindow")
            try:
                n = int(raw)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "Agent 上下文大小要传整数（token）"}), 400
            if n < AGENT_CONTEXT_WINDOW_MIN or n > AGENT_CONTEXT_WINDOW_MAX:
                return jsonify({"ok": False,
                                "error": f"Agent 上下文大小要在 {AGENT_CONTEXT_WINDOW_MIN}～"
                                         f"{AGENT_CONTEXT_WINDOW_MAX} token 之间"}), 400
            save_config_value(home_dir(), "agentContextWindow", n)
            cfg.agent_context_window = n
            changed["agentContextWindow"] = n
            msgs.append(f"Agent 上下文按 {n} token 算，下一次调用 Agent 就按这个判断要不要压缩")
        if "agentCompressAt" in body:
            raw = body.get("agentCompressAt")
            try:
                n = int(raw)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "压缩阈值要传整数百分比"}), 400
            if n < AGENT_COMPRESS_AT_MIN or n > AGENT_COMPRESS_AT_MAX:
                return jsonify({"ok": False,
                                "error": f"压缩阈值要在 {AGENT_COMPRESS_AT_MIN}%～"
                                         f"{AGENT_COMPRESS_AT_MAX}% 之间"}), 400
            save_config_value(home_dir(), "agentCompressAt", n)
            cfg.agent_compress_at = n
            changed["agentCompressAt"] = n
            msgs.append(f"压缩阈值 {n}%：用量超过 {n}% 就把多轮上下文收起来")
        if "logLevel" in body:
            lv = str(body.get("logLevel") or "").strip().lower()
            if lv not in LOG_LEVELS:
                return jsonify({"ok": False,
                                "error": "日志级别只能是 " + " / ".join(LOG_LEVELS) + " 之一"}), 400
            save_config_value(home_dir(), "logLevel", lv)
            cfg.log_level = lv
            set_level(lv)
            changed["logLevel"] = lv
            msgs.append(f"日志级别已改为 {lv}，立即生效")
        # 访问鉴权开关：打开前先保证有一个主口令，并给当前浏览器发一张会话票，
        # 否则下一次刷新就把自己挡在登录页外面。主口令只存哈希，明文只在这一刻
        # 回显给操作人一次（新生成时才回显）。
        need_session = False
        extra = {}
        if "requireAuth" in body:
            raw = body.get("requireAuth")
            want = raw if isinstance(raw, bool) else \
                str(raw).strip().lower() in ("1", "true", "yes", "on")
            hub = dict(getattr(cfg, "hub", {}) or {})
            if want:
                if guard.has_token():
                    # 已经有主口令：只把开关打开，不换口令，给当前浏览器补一张票
                    hub["requireAuth"] = True
                    save_config_value(home_dir(), "hub", hub)
                    need_session = True
                else:
                    # 还没有口令：生成一个，写哈希，明文只在响应里回显这一次
                    token = gen_token()
                    hub = authkey.save_hash(home_dir(), hub, token, require_auth=True)
                    guard.set_token_hash(hub.get("accessTokenHash", ""))
                    try:
                        source.access_token_hash = hub.get("accessTokenHash", "")
                    except Exception:
                        pass
                    extra["generatedToken"] = token
                    need_session = True
                cfg.hub = hub
                cfg.require_auth = True
                guard.set_require_auth(True)
                changed["requireAuth"] = True
                msgs.append("已开启访问鉴权，立即生效；当前浏览器已自动登录")
            else:
                if not guard.loopback:
                    return jsonify({"ok": False,
                                    "error": "监听地址不是本机回环，不能关闭鉴权："
                                             "那等于把管理页交给整个网络"}), 400
                hub["requireAuth"] = False
                save_config_value(home_dir(), "hub", hub)
                cfg.hub = hub
                cfg.require_auth = False
                guard.set_require_auth(False)
                changed["requireAuth"] = False
                msgs.append("已关闭访问鉴权，立即生效：本机回环访问不再要口令，"
                            "主口令哈希保留在 config.json，重新打开即可恢复")
        resp = jsonify({"ok": True, **changed, "message": "；".join(msgs), **extra})
        if need_session:
            # 不再把口令塞进 Cookie：换一张会话票（浏览器里不留口令，重启即失效）
            _set_sid(resp, sessions.create("admin", guard.token_hash))
        return resp

    # ---------------- API：文件监控（事件触发源） ----------------
    @app.get("/api/filewatch")
    def api_filewatch_get():
        """文件监控当前配置 + 运行状态（页面「定时任务」面板顶部用）。"""
        spec = dict((getattr(source.kernel.config, "sources", {}) or {}).get("filewatch") or {})
        if not spec:
            # 兼容老写法：sources.<任意键>.use = filewatch
            for name, one in (getattr(source.kernel.config, "sources", {}) or {}).items():
                if isinstance(one, dict) and str(one.get("use") or "").lower() == "filewatch":
                    spec = dict(one)
                    break
        hub_obj = getattr(source, "hub", None)
        status = {}
        if hub_obj is not None and hasattr(hub_obj, "filewatch_status"):
            try:
                status = hub_obj.filewatch_status()
            except Exception:
                status = {}
        dirs = filewatch_parse_dirs(spec) if spec else []
        plan_dirs, plan_interval, plan_types, plan_enabled = filewatch_scan_plan()
        rule_dirs = [d for d in plan_dirs if d not in dirs]
        return jsonify({
            "ok": True,
            "dirs": dirs,
            "scanDirs": plan_dirs,
            "ruleDirs": rule_dirs,
            "dir": dirs[0] if dirs else "",
            "interval": float(spec.get("interval") or 5),
            "effective": float(plan_interval or 5),
            "types": str(spec.get("types") or "file.changed"),
            "enabled": bool(plan_enabled) and bool(plan_dirs),
            "running": bool(status.get("running")),
            "files": int(status.get("files") or 0),
            "error": str(status.get("error") or ""),
            "supported": True,
        })

    @app.post("/api/filewatch")
    def api_filewatch_save():
        """保存文件监控配置并立即生效（不需要重启 hub）。

        body: {"dir": "...", "interval": 5, "types": "file.changed", "enabled": true}
        关掉（enabled=false）或目录留空 = 停用并删掉这个源。
        """
        body = request.get_json(silent=True) or {}
        if "dirs" in body or "dir" in body:
            dirs = filewatch_parse_dirs({"dirs": body.get("dirs"), "dir": body.get("dir")})
        else:
            # 页面现在只改「扫描间隔 / 启停」，目录是按规则配的，别顺手把老配置的目录清掉
            dirs = filewatch_parse_dirs(
                (getattr(source.kernel.config, "sources", {}) or {}).get("filewatch") or {})
        raw_itv = body.get("interval", 5)
        try:
            interval = float(5 if raw_itv in (None, "") else raw_itv)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "轮询间隔要填数字（秒）。下一步：填 1–3600 的整数秒。"}), 400
        if interval < 1 or interval > 3600:
            return jsonify({"ok": False,
                            "error": "轮询间隔要在 1 到 3600 秒之间"}), 400
        etype = str(body.get("types") or "file.changed").strip() or "file.changed"
        enabled = body.get("enabled")
        enabled = True if enabled is None else (
            enabled if isinstance(enabled, bool) else str(enabled).lower() in ("1", "true", "on"))
        missing = [d for d in dirs if not Path(d).expanduser().is_dir()]
        if enabled and missing:
            return jsonify({"ok": False,
                            "error": "目录不存在：" + "、".join(missing) + "（先建好目录再保存）"}), 400

        spec = None
        if enabled and dirs:
            spec = {"dirs": dirs, "interval": interval, "types": etype, "enabled": True}
        # 先落盘：写失败就不要假装改成功了
        save_filewatch(home_dir(), spec)
        cfg = source.kernel.config
        sources_cfg = dict(getattr(cfg, "sources", {}) or {})
        if spec:
            sources_cfg["filewatch"] = {"use": "filewatch", **spec}
        else:
            sources_cfg.pop("filewatch", None)
        cfg.sources = sources_cfg

        hub_obj = getattr(source, "hub", None)
        status = {}
        if hub_obj is not None and hasattr(hub_obj, "apply_filewatch"):
            try:
                plan_dirs, plan_itv, plan_type, plan_on = filewatch_scan_plan()
                merged = ({"dirs": plan_dirs, "interval": plan_itv,
                           "types": plan_type, "enabled": True}
                          if (plan_dirs and plan_on) else None)
                status = hub_obj.apply_filewatch(merged)
            except Exception as e:
                return jsonify({"ok": False,
                                "error": f"已写入配置，但启动监控失败：{e}"}), 500
        else:
            status = {"running": False, "files": 0,
                      "error": "当前进程没挂 hub，重启后生效"}
        msg = (f"已开始监控 {len(dirs)} 个目录（{'、'.join(dirs)}），"
               f"每 {interval:g} 秒扫一次，立即生效"
               if spec else "已停用文件监控")
        if isinstance(status, dict):
            status.pop("dirs", None)
            status.pop("dir", None)
        return jsonify({"ok": True, "message": msg,
                        "dirs": dirs, "dir": dirs[0] if dirs else "", **status})

    @app.post("/api/filewatch/interval")
    def api_filewatch_interval():
        """只改全局文件扫描间隔，不动目录和启停状态。

        目录现在归各条规则，全局这块可能本来就没有 dirs；不能用 /api/filewatch
        那种「目录为空 = 停用」的语义，否则改个间隔会把扫描关掉。
        """
        body = request.get_json(silent=True) or {}
        try:
            interval = float(body.get("interval"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "扫描间隔要填数字（秒）。下一步：填 1–3600 的整数秒。"}), 400
        if interval < 1 or interval > 3600:
            return jsonify({"ok": False,
                            "error": "扫描间隔要在 1 到 3600 秒之间"}), 400
        sources = dict((getattr(source.kernel.config, "sources", {}) or {}))
        base = dict(sources.get("filewatch") or {})
        if not base:
            for one in sources.values():
                if isinstance(one, dict) and str(one.get("use") or "").lower() == "filewatch":
                    base = dict(one)
                    break
        base["use"] = "filewatch"
        base["interval"] = interval
        base.setdefault("types", "file.changed")
        base.setdefault("dirs", [])
        save_filewatch(home_dir(), base)
        sources["filewatch"] = base
        source.kernel.config.sources = sources
        resync_filewatch()
        effective, running = interval, False
        hub_obj = getattr(source, "hub", None)
        if hub_obj is not None and hasattr(hub_obj, "filewatch_status"):
            try:
                status = hub_obj.filewatch_status()
                running = bool(status.get("running"))
                if status.get("interval"):
                    effective = float(status.get("interval"))
            except Exception:
                pass
        return jsonify({"ok": True, "interval": interval,
                        "effective": effective, "running": running,
                        "message": f"扫描间隔已设为 {interval:g} 秒，立即生效"})

    @app.post("/api/filewatch/test")
    def api_filewatch_test():
        """往监控目录里丢一个测试文件，用来现场验链路（几秒后执行记录里会出现任务）。"""
        body = request.get_json(silent=True) or {}
        dirs = filewatch_parse_dirs({"dirs": body.get("dirs"), "dir": body.get("dir")})
        if not dirs:
            dirs = filewatch_scan_plan()[0]      # 不给就丢进当前扫描范围里的第一个
        raw_dir = dirs[0] if dirs else ""
        d = Path(raw_dir).expanduser() if raw_dir else None
        if d is None or not raw_dir or not d.is_dir():
            return jsonify({"ok": False, "error": f"目录不存在：{raw_dir or '(空)'}"}), 400
        name = "al-test-" + clock.now().strftime("%Y%m%d-%H%M%S") + ".txt"
        target = d / name
        try:
            target.write_text("agent-autoloop 文件监控测试\n", encoding="utf-8")
        except OSError as e:
            return jsonify({"ok": False, "error": f"写不进这个目录：{e}"}), 400
        return jsonify({"ok": True, "name": name, "path": str(target),
                        "message": "测试文件已写入，等一个扫描周期看执行记录"})

    # ---------------- API：访问令牌（给别人用的独立口令） ----------------
    @app.get("/api/tokens")
    def api_tokens_list():
        return jsonify({"ok": True, "items": token_store.listing(home_dir()),
                        "maxDays": token_store.MAX_DAYS,
                        "authRequired": guard.auth_required,
                        "hostToken": guard.has_token()})

    @app.post("/api/tokens")
    def api_tokens_create():
        body = request.get_json(silent=True) or {}
        try:
            rec, raw = token_store.create(home_dir(), str(body.get("holder") or ""),
                                         int(body.get("days") or 0))
        except ValueError as e:
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400
        info("webapp", "新建访问令牌", holder=rec["holder"], id=rec["id"],
             hint=rec.get("tokenHint"), expires=rec.get("expiresAt") or "永久")
        # 明文只在这条响应里出现一次，落盘与日志都只有哈希和前 8 位
        return jsonify({"ok": True, "item": {k: v for k, v in rec.items()
                                             if k != "tokenHash"},
                        "token": raw,
                        "message": f"已生成 {rec['holder']} 的令牌"})

    @app.post("/api/tokens/<tid>/renew")
    def api_tokens_renew(tid: str):
        body = request.get_json(silent=True) or {}
        try:
            rec = token_store.renew(home_dir(), tid,
                                    int(body.get("days") if body.get("days") is not None
                                        else 0))
        except ValueError as e:
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400
        if rec is None:
            return jsonify({"ok": False, "error": "没有这个令牌"}), 404
        info("webapp", "令牌已续期", holder=rec.get("holder"), id=tid,
             expires=rec.get("expiresAt") or "永久")
        return jsonify({"ok": True,
                        "item": {k: v for k, v in rec.items() if k != "tokenHash"},
                        "message": f"已续期到 {rec.get('expiresAt') or '永久'}，立即生效"})

    @app.post("/api/tokens/<tid>/revoke")
    def api_tokens_revoke(tid: str):
        rec = token_store.revoke(home_dir(), tid)
        if rec is None:
            return jsonify({"ok": False, "error": "没有这个令牌"}), 404
        # 绑在这条令牌上的会话立即作废，不用等 7 天；它名下的邀请链接也一并作废
        h = rec.get("tokenHash") or ""
        sessions.drop_token(h)
        codes.drop_token(h)
        info("webapp", "令牌已置失效", holder=rec.get("holder"), id=tid)
        return jsonify({"ok": True, "item": {k: v for k, v in rec.items()
                                             if k != "tokenHash"},
                        "message": "已置为失效，立即生效（用它进来的人和邀请链接一起作废）"})

    @app.post("/api/tokens/<tid>/link")
    def api_tokens_link(tid: str):
        """给某条令牌生成邀请链接。

        body 可选：{"uses": 1|N|0, "minutes": 5}，`uses=0` 表示有效期内不限次数
        （发群里那种）。URL 里是邀请码，不是令牌本体；对方点开换一张 7 天访客票，
        令牌本身永远不会出现在聊天记录里。所有链接都绑这条令牌，一置失效全踢。
        """
        data = request.get_json(silent=True) or {}
        try:
            uses = int(data.get("uses", 1))
        except (TypeError, ValueError):
            uses = 1
        try:
            minutes = int(data.get("minutes", CODE_TTL // 60))
        except (TypeError, ValueError):
            minutes = CODE_TTL_MIN
        uses = 0 if uses <= 0 else min(uses, MAX_CODE_USES)
        minutes = max(1, min(minutes, MAX_CODE_TTL // 60))
        ttl = minutes * 60

        rec = None
        for it in token_store.valid(home_dir()):
            if it.get("id") == tid:
                rec = it
                break
        if rec is None:
            return jsonify({"ok": False,
                            "error": "没有这个令牌，或它已失效/过期"}), 404
        code = codes.create("guest", rec.get("tokenHash") or "", ttl=ttl,
                            uses=uses, holder=str(rec.get("holder") or ""))
        base = _link_base_url()
        link = base.rstrip("/") + "/?c=" + code
        info("webapp", "已生成邀请链接", holder=rec.get("holder"), id=tid,
             minutes=minutes, uses=("不限" if uses == 0 else uses))
        if uses == 0:
            msg = (f"链接 {minutes} 分钟内有效、不限次数；拿到链接的人都能进只读视图，"
                   f"令牌一置失效全部踢出")
        elif uses == 1:
            msg = f"链接 {minutes} 分钟内有效、只能用一次；对方打开后进入只读视图"
        else:
            msg = (f"链接 {minutes} 分钟内有效、最多 {uses} 人可用；"
                   f"令牌一置失效全部踢出")
        return jsonify({"ok": True, "url": link, "ttl": ttl, "uses": uses,
                        "expiresIn": minutes, "holder": rec.get("holder"),
                        "message": msg})

    # ---------------- API：规则 CRUD ----------------
    @app.get("/api/cron/preview")
    def api_cron_preview():
        """接下来的 N 次执行时间（编辑弹窗里「接下来 5 次」用，不建任何东西）。"""
        expr = str(request.args.get("expr") or "").strip()
        try:
            count = max(1, min(10, int(request.args.get("count") or 5)))
        except (TypeError, ValueError):
            count = 5
        if not expr:
            return jsonify({"ok": False, "error": "缺少 expr（cron 表达式）。下一步：请求体同时带上 expr 和 timezone，例如 Asia/Shanghai。"}), 400
        try:
            times = upcoming_cron_times(expr, count=count)
        except ValueError as e:
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400
        return jsonify({"ok": True, "cron": expr,
                        "times": [t.isoformat(timespec="minutes") for t in times],
                        "empty": not times})

    @app.get("/api/cron/suggest")
    def api_cron_suggest():
        """兼容旧接口：仍可返回一个避开高峰的 cron，但页面已不再自动套用。"""
        if _role() != "admin":
            return jsonify({"ok": False,
                            "error": "只有管理员能查看定时建议"}), 403
        data = _read_rules_file(rules_path)
        exclude = str(request.args.get("exclude") or "").strip()
        exprs = []
        for r in data.get("rules", []):
            if not isinstance(r, dict) or r.get("enabled") is False:
                continue
            if exclude and str(r.get("name") or "") == exclude:
                continue
            cron = str((r.get("when") or {}).get("cron") or "").strip()
            if cron:
                exprs.append(cron)
        return jsonify({"ok": True, **suggest_cron(exprs)})

    @app.get("/api/cron/density")
    def api_cron_density():
        """按用户填的 cron 统计这个时段已有多少定时任务，不替用户改时间。"""
        if _role() != "admin":
            return jsonify({"ok": False,
                            "error": "只有管理员能查看时段任务数"}), 403
        expr = str(request.args.get("cron") or "").strip()
        if not expr:
            return jsonify({"ok": False,
                            "error": _actionable("缺少 cron 表达式。下一步：先填一个 cron，再查看这个时段的任务数。")}), 400
        data = _read_rules_file(rules_path)
        exclude = str(request.args.get("exclude") or "").strip()
        rules = []
        for r in data.get("rules", []):
            if not isinstance(r, dict) or r.get("enabled") is False:
                continue
            if exclude and str(r.get("name") or "") == exclude:
                continue
            cron = str((r.get("when") or {}).get("cron") or "").strip()
            if cron:
                rules.append({"name": str(r.get("name") or "").strip(), "cron": cron})
        try:
            return jsonify({"ok": True, **inspect_cron(expr, rules)})
        except ValueError as e:
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400

    @app.get("/api/rules")
    def api_rules_list():
        """规则列表：原始字段 + 补两个给人看的派生值。

        `enabled` 老规则里没有（默认启用）；`nextRun` 是下一次会命中的时间
        （停用 / 没有 cron 的规则给空串），页面上直接显示「下次执行」。
        """
        data = _read_rules_file(rules_path)
        now = clock.now()
        out = []
        kernel = getattr(source, "kernel", None)
        summaries = kernel.rating_summary() if kernel else {}
        for r in data.get("rules", []):
            if not isinstance(r, dict):
                continue          # 坏条目不参与渲染，避免列表页崩溃
            if not _rule_visible_to(r, _role()):
                continue          # 私有规则对临时口令不存在，连名字都不返回
            r = _decorate_rule(r, kernel, summaries, now)
            if _role() != "admin":
                r = _public_view_of_rule(r)
            out.append(r)
        # 置顶排最前，组内保持 rules.json 里的顺序（拖拽排序改的就是文件顺序）。
        # sort 是稳定排序，所以这里不会打乱同组相对次序。
        out.sort(key=lambda r: 0 if isinstance(r, dict) and r.get("pinned") else 1)
        return jsonify({"rules": out})

    @app.post("/api/rules/<name>/enabled")
    def api_rules_enable(name: str):
        """把一条规则置为无效 / 恢复启用（只改开关，不碰其它字段，立刻生效）。"""
        body = request.get_json(silent=True) or {}
        if "enabled" not in body:
            return jsonify({"ok": False, "error": "缺少 enabled（true/false）。下一步：请求体带上 enabled: true 或 false。"}), 400
        enabled = bool(body.get("enabled"))
        data = _read_rules_file(rules_path)
        idx = next((i for i, r in enumerate(data["rules"])
                    if isinstance(r, dict) and str(r.get("name")) == name), None)
        if idx is None:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        if enabled and filewatch_without_dirs(data["rules"][idx]):
            return jsonify({"ok": False, "error":
                            "这条规则是「文件变化」但没配目录，先编辑补上目录再启用"}), 400
        data["rules"][idx]["enabled"] = enabled
        _write_rules_file(rules_path, data)
        reload_kernel()
        info("webapp", "规则启用状态已改", rule=name, enabled=enabled)
        return jsonify({"ok": True, "enabled": enabled,
                        "message": ("已启用，下一次到点就会执行" if enabled
                                    else "已置为无效，不再排期（配置和记录都保留）")})

    @app.post("/api/rules/<name>/pin")
    def api_rules_pin(name: str):
        """置顶 / 取消置顶。

        置顶不只是打个标记：把这条规则挪到 rules.json 最前面，所以置顶组里
        最新置顶的排最上；取消置顶时它会自然落到普通组的最前面。
        """
        body = request.get_json(silent=True) or {}
        if "pinned" not in body:
            return jsonify({"ok": False, "error":
                            "缺少 pinned（true/false）。下一步：请求体带上 pinned: true 或 false。"}), 400
        pinned = bool(body.get("pinned"))
        data = _read_rules_file(rules_path)
        rules = data["rules"]
        idx = next((i for i, r in enumerate(rules)
                    if isinstance(r, dict) and str(r.get("name")) == name), None)
        if idx is None:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        rule = rules.pop(idx)
        if pinned:
            rule["pinned"] = True
            rules.insert(0, rule)
        else:
            rule.pop("pinned", None)
            rules.insert(0, rule)      # 取消置顶后落在普通组最前面，不会跳到列表末尾
        data["rules"] = rules
        _write_rules_file(rules_path, data)
        reload_kernel()
        return jsonify({"ok": True, "pinned": pinned,
                        "message": "已置顶，排在任务列表最前面" if pinned else "已取消置顶"})

    @app.post("/api/rules/order")
    def api_rules_order():
        """拖拽排序：一次把整张表的顺序写回 rules.json。

        只按传进来的名字重排，**不认识的规则原样留在末尾**——页面里有筛选时
        只提交看得见的那部分顺序也不会把别的规则弄丢。
        请求体：`{"order": ["规则 A", "规则 B", ...], "pinned": {"规则 A": true}}`
        （pinned 可省略；带了就一并更新置顶状态）
        """
        body = request.get_json(silent=True) or {}
        order = body.get("order")
        if not isinstance(order, list) or not order:
            return jsonify({"ok": False, "error":
                            "缺少 order（规则名数组）。下一步：请求体带上 order: [\"规则 A\", \"规则 B\"]。"}), 400
        data = _read_rules_file(rules_path)
        rules = data["rules"]
        by_name = {str(r.get("name")): r for r in rules if isinstance(r, dict)}
        seen, unknown = [], []
        for raw in order:
            n = str(raw)
            if n in by_name:
                if n not in seen:
                    seen.append(n)
            elif n:
                unknown.append(n)
        missing = [n for n in by_name if n not in seen]
        if unknown:
            return jsonify({"ok": False, "error":
                            "这些规则不存在：" + "、".join(unknown[:5])}), 404
        pinned_map = body.get("pinned")
        if isinstance(pinned_map, dict):
            for n, v in pinned_map.items():
                if n not in by_name:
                    continue
                if v:
                    by_name[n]["pinned"] = True
                else:
                    by_name[n].pop("pinned", None)
        data["rules"] = ([by_name[n] for n in seen]
                         + [by_name[n] for n in missing]
                         + [r for r in rules if not isinstance(r, dict)])
        _write_rules_file(rules_path, data)
        reload_kernel()
        return jsonify({"ok": True, "count": len(seen) + len(missing)})

    @app.post("/api/rules/<name>/copy")
    def api_rules_copy(name: str):
        """复制一条规则：字段全带过去，副本名字可由页面传入，**副本默认停用**。

        复制出来的多半还要改（换个时间、换个目录），直接启用容易到点就跑出意外，
        所以默认 `enabled: false`，改完在列表里点「启用」。
        """
        data = _read_rules_file(rules_path)
        body = request.get_json(silent=True) or {}
        try:
            rule = copy_rule_dict(data["rules"], name, body.get("name"))
        except KeyError:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        except ValueError as e:
            return jsonify({"ok": False, "error": _actionable(str(e))}), 409
        data["rules"].append(rule)
        _write_rules_file(rules_path, data)
        reload_kernel()
        info("webapp", "规则已复制", src=name, new=rule["name"])
        return jsonify({"ok": True, "rule": rule,
                        "message": f"已复制为「{rule['name']}」（停用状态，改完再点启用）"})

    @app.post("/api/rules/draft")
    def api_rules_draft():
        """对话式写提示词：把用户一句人话交给配置的 Agent 写成提示词。

        只跑一次 Agent 拿文本，不建任务、不写执行记录；跑的是 config.json 里
        配的那个 agent（`use: icode` 时就是 `icode run …`）。
        """
        body = request.get_json(silent=True) or {}
        ask = str(body.get("ask") or "").strip()
        if not ask:
            return jsonify({"ok": False, "error": "先写一句「想让它做什么」"}), 400
        cfg = getattr(source, "config", None)
        agents = dict(getattr(cfg, "agents", None) or {})
        if not agents:
            return jsonify({"ok": False, "error":
                            "还没配置 agent：config.json 里给 agents 配一个"
                            '（例如 "icode": {"use": "icode"}）'}), 400
        want = str(body.get("agent") or "").strip()
        if want and want not in agents:
            return jsonify({"ok": False,
                            "error": f"agent「{want}」没在 config.json 的 agents 里"}), 400
        name = want or str(getattr(cfg, "default_agent", lambda: "")() or "")
        cwd = str(body.get("cwd") or "").strip()
        if cwd and not Path(cwd).is_dir():
            return jsonify({"ok": False, "error": f"工作目录不存在：{cwd}"}), 400
        context = {"name": body.get("name"), "cron": body.get("cron"),
                   "sources": body.get("sources"), "agentType": body.get("agentType"),
                   "cwd": cwd}
        try:
            text = draft_prompt(agents.get(name) or {}, ask, cwd=cwd,
                                agent_type=str(body.get("agentType") or ""),
                                context=context)
        except CommandAgentError as e:
            warn("webapp", "写提示词失败", agent=name, err=str(e))
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400
        return jsonify({"ok": True, "prompt": text, "agent": name})

    def _prompt_agent(body: dict) -> tuple[str, dict]:
        """选这次整合用的 Agent；跟 /api/rules/draft 保持同一套配置口径。"""
        cfg = getattr(source, "config", None)
        agents = dict(getattr(cfg, "agents", None) or {})
        if not agents:
            raise ValueError("还没配置 agent：config.json 里给 agents 配一个"
                             '（例如 "icode": {"use": "icode"}）')
        want = str(body.get("agent") or "").strip()
        if want and want not in agents:
            raise ValueError(f"agent「{want}」没在 config.json 的 agents 里")
        name = want or str(getattr(cfg, "default_agent", lambda: "")() or "")
        return name, (agents.get(name) or {})

    def _prompt_rule(name: str) -> dict | None:
        data = _read_rules_file(rules_path)
        return next((r for r in data.get("rules", [])
                     if isinstance(r, dict) and str(r.get("name")) == name), None)

    @app.get("/api/rules/<name>/prompt-suggestions")
    def api_prompt_suggestions(name: str):
        """任务配置页的建议栏：只有管理员能看；空列表就让前端把入口整个藏掉。"""
        if _role() != "admin":
            return jsonify({"ok": False, "error": "只有管理员能查看提示词建议"}), 403
        rule = _prompt_rule(name)
        if rule is None:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        items = source.kernel.prompt_suggestions(rule=name)
        return jsonify({"ok": True, "rule": name, "count": len(items),
                        "suggestions": items})

    @app.post("/api/rules/<name>/prompt-suggestions/delete")
    def api_prompt_suggestions_delete(name: str):
        """管理员删除无用建议；只改建议状态，不动物理评分历史。"""
        if _role() != "admin":
            return jsonify({"ok": False, "error": "只有管理员能删除提示词建议"}), 403
        rule = _prompt_rule(name)
        if rule is None:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        body = request.get_json(silent=True) or {}
        ids = [str(x) for x in (body.get("suggestion_ids") or []) if str(x)]
        if not ids:
            return jsonify({"ok": False, "error": "先选中要删除的建议"}), 400
        valid = {s["id"] for s in source.kernel.prompt_suggestions(rule=name)}
        deleted = source.kernel.delete_prompt_suggestions(
            [i for i in ids if i in valid], via=_requester())
        info("webapp", "提示词建议已删除", rule=name, deleted=deleted)
        return jsonify({"ok": True, "rule": name, "deleted": deleted,
                        "count": len(source.kernel.prompt_suggestions(rule=name))})

    @app.post("/api/rules/<name>/prompt-merge")
    def api_prompt_merge(name: str):
        """管理员勾选建议后，让 Agent 把现有提示词和建议整合成一版新稿。

        只返回候选稿，不落盘；采纳动作走 /prompt-adopt，避免「看一眼」就改规则。
        """
        if _role() != "admin":
            return jsonify({"ok": False, "error": "只有管理员能整合提示词"}), 403
        body = request.get_json(silent=True) or {}
        rule = _prompt_rule(name)
        if rule is None:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        current = str(rule.get("prompt") or "").strip()
        if not current:
            return jsonify({"ok": False, "error": "这条任务还没有提示词，先补一版再整合"}), 400
        ids = [str(x) for x in (body.get("suggestion_ids") or []) if str(x)]
        if not ids:
            return jsonify({"ok": False, "error": "先勾选至少一条建议"}), 400
        pending = {s["id"]: s for s in source.kernel.prompt_suggestions(rule=name)}
        chosen = [pending[i] for i in ids if i in pending]
        if not chosen:
            return jsonify({"ok": False, "error": "选中的建议已处理或不属于这条任务"}), 409
        missing = [i for i in ids if i not in pending]

        def work():
            agent, agent_cfg = _prompt_agent(body)
            merged = merge_prompt(agent_cfg, name, current, chosen,
                                  cwd=str(rule.get("cwd") or ""),
                                  agent_type=str(rule.get("agentType") or ""))
            return {"ok": True, "rule": name, "agent": agent,
                    "current": current, "merged": merged,
                    "selected": chosen, "ignored": missing}

        if request.headers.get("X-Agent-Async") == "1":
            try:
                op = _async_op_start("prompt_merge", name, work)
            except ValueError as e:
                return jsonify({"ok": False, "error": _actionable(str(e))}), 400
            return jsonify({"ok": True, "op_id": op["id"], "op": op}), 202
        try:
            return jsonify(work())
        except (CommandAgentError, ValueError) as e:
            warn("webapp", "整合提示词失败", rule=name, err=str(e))
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400

    @app.post("/api/rules/<name>/prompt-adopt")
    def api_prompt_adopt(name: str):
        """管理员采纳整合稿：替换规则提示词，并把选中的建议标记为已采纳。"""
        if _role() != "admin":
            return jsonify({"ok": False, "error": "只有管理员能采纳提示词"}), 403
        body = request.get_json(silent=True) or {}
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return jsonify({"ok": False, "error": "整合稿是空的，没法采纳"}), 400
        if len(prompt) > 12000:
            return jsonify({"ok": False, "error": "提示词太长（上限 12000 字）"}), 400
        data = _read_rules_file(rules_path)
        idx = next((i for i, r in enumerate(data.get("rules", []))
                    if isinstance(r, dict) and str(r.get("name")) == name), None)
        if idx is None:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        old = data["rules"][idx]
        expected = body.get("expected_prompt")
        if expected is not None and str(expected).strip() != str(old.get("prompt") or "").strip():
            return jsonify({"ok": False,
                            "error": "提示词在整合期间被改过，请关掉结果重新整合一次"}), 409
        old["prompt"] = prompt
        data["rules"][idx] = old
        _write_rules_file(rules_path, data)
        reload_kernel()
        ids = [str(x) for x in (body.get("suggestion_ids") or []) if str(x)]
        valid = {s["id"] for s in source.kernel.prompt_suggestions(rule=name)}
        adopted = source.kernel.mark_prompt_suggestions(
            [i for i in ids if i in valid], via=_requester())
        info("webapp", "提示词已采纳", rule=name, adopted=adopted)
        return jsonify({"ok": True, "rule": old, "prompt": prompt,
                        "adopted": adopted})

    @app.post("/api/prompt/optimize")
    def api_prompt_optimize():
        """拍板弹层里的「智能优化」：临时口令也能跑，但结果只回显、不落规则。"""
        body = request.get_json(silent=True) or {}
        name = str(body.get("rule") or "").strip()
        if not name:
            return jsonify({"ok": False, "error": "需要 rule（这条拍板来自哪个任务）"}), 400
        rule = _prompt_rule(name)
        if rule is None or not _rule_visible_to(rule, _role()):
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        current = str(rule.get("prompt") or "").strip()
        if not current:
            return jsonify({"ok": False, "error": "这条任务还没有提示词，先补一版再优化"}), 400
        issue = clean_external(str(body.get("issue") or ""), 2000)
        suggestion = clean_external(str(body.get("suggestion") or ""), 4000, flatten=False)
        if not (issue or suggestion):
            return jsonify({"ok": False, "error": "先说清本次拍板哪里不准确"}), 400
        who = "临时口令用户" if _role() == "guest" else "管理员"
        feedback = [{"source": who, "issue": issue,
                     "suggestion": suggestion or issue}]

        def work():
            agent, agent_cfg = _prompt_agent(body)
            merged = merge_prompt(agent_cfg, name, current, feedback,
                                  cwd=str(rule.get("cwd") or ""),
                                  agent_type=str(rule.get("agentType") or ""))
            return {"ok": True, "rule": name, "agent": agent,
                    "current": current, "merged": merged}

        if request.headers.get("X-Agent-Async") == "1":
            try:
                op = _async_op_start("prompt_optimize", name + "|" + issue[:80], work)
            except ValueError as e:
                return jsonify({"ok": False, "error": _actionable(str(e))}), 400
            return jsonify({"ok": True, "op_id": op["id"], "op": op}), 202
        try:
            return jsonify(work())
        except (CommandAgentError, ValueError) as e:
            warn("webapp", "拍板智能优化失败", rule=name, err=str(e))
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400

    @app.post("/api/rules")
    def api_rules_add():
        body = request.get_json(silent=True) or {}
        try:
            rule = _validate_rule(body)
        except ValueError as e:
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400
        data = _read_rules_file(rules_path)
        names = {str(r.get("name")) for r in data["rules"] if isinstance(r, dict)}
        if rule["name"] in names:
            return jsonify({"ok": False, "error": f"规则 {rule['name']} 已存在"}), 409
        data["rules"].append(rule)
        _write_rules_file(rules_path, data)
        reload_kernel()
        return jsonify({"ok": True, "rule": rule})

    @app.put("/api/rules/<name>")
    def api_rules_update(name: str):
        body = request.get_json(silent=True) or {}
        body["name"] = name
        try:
            rule = _validate_rule(body)
        except ValueError as e:
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400
        data = _read_rules_file(rules_path)
        idx = next((i for i, r in enumerate(data["rules"])
                    if isinstance(r, dict) and str(r.get("name")) == name), None)
        if idx is None:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        # 编辑表单不带 enabled 时保留原开关，别因为改个提示词把停用的规则又启用了
        old = data["rules"][idx]
        if "enabled" not in body:
            rule["enabled"] = (bool(old["enabled"]) if "enabled" in old
                               else not bool(old.get("disabled", False)))
        # 老接口调用方可能不带 visibility；不能因为改个提示词就把公开规则收回私有
        if "visibility" not in body:
            rule["visibility"] = _rule_visibility(old)
        # 置顶是列表属性，不在编辑表单里；改提示词不能顺手把它取消掉
        if old.get("pinned"):
            rule["pinned"] = True
        # to 已从表单下线（内核本来也不按它投递），但老规则里的值别因为改个提示词就丢了
        if "to" not in body:
            rule["to"] = str(old.get("to") or "agent")
        # 重试三件同理：老接口调用方（脚本/CLI）不带这些字段时不能把它们抹掉
        for key in ("retry", "retryDelay", "failLimit"):
            if key in body or key in rule:
                continue
            if key in old:
                rule[key] = old[key]
        if "requireEvidence" not in body and "requireEvidence" in old:
            rule["requireEvidence"] = bool(old["requireEvidence"])
        # 附件目录是页面上传时定下的，编辑表单不提交它；不能因为改个提示词就让附件失联
        if "attachDir" not in body and old.get("attachDir"):
            rule["attachDir"] = str(old["attachDir"])
        # 通知会话同理：脚本/旧表单不带这两个字段时，保留原来配好的
        if "notifyChat" not in body and "notify_chat" not in body and old.get("notifyChat"):
            rule["notifyChat"] = str(old["notifyChat"])
            if old.get("notifyOn"):
                rule["notifyOn"] = str(old["notifyOn"])
        data["rules"][idx] = rule
        _write_rules_file(rules_path, data)
        reload_kernel()
        return jsonify({"ok": True, "rule": rule})

    @app.delete("/api/rules/<name>")
    def api_rules_delete(name: str):
        data = _read_rules_file(rules_path)
        before = len(data["rules"])
        data["rules"] = [r for r in data["rules"]
                         if not (isinstance(r, dict) and str(r.get("name")) == name)]
        if len(data["rules"]) == before:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        _write_rules_file(rules_path, data)
        reload_kernel()
        return jsonify({"ok": True})

    # ---------- 规则附件：上传到工作目录，执行时 Agent 照着读 ----------

    def _rule_row(name: str) -> dict | None:
        data = _read_rules_file(rules_path)
        return next((r for r in data.get("rules", [])
                     if isinstance(r, dict) and str(r.get("name")) == name), None)

    def _attach_folder(name: str, cwd_override: str = "") -> Path:
        return attachments.resolve_dir(_rule_row(name), name, cwd_override)

    def _attach_payload(folder: Path) -> dict:
        return {"ok": True, "dir": str(folder), "attachments": attachments.listing(folder)}

    @app.get("/api/rules/<name>/attachments")
    def api_rule_attachments(name: str):
        return jsonify(_attach_payload(
            _attach_folder(name, request.args.get("cwd") or "")))

    @app.post("/api/rules/<name>/attachments")
    def api_rule_attachments_add(name: str):
        """收上传的文件，落到工作目录（没有工作目录就落到系统目录）。"""
        # 全局 1 MB 上限是给 JSON 接口的硬闸门，这里按附件口径单独放宽
        request.max_content_length = attachments.MAX_TOTAL_BYTES + (1 << 20)
        request.max_form_memory_size = attachments.MAX_TOTAL_BYTES + (1 << 20)
        cwd = str(request.form.get("cwd") or "").strip()
        folder = _attach_folder(name, cwd)
        if not str(name or "").strip():
            return jsonify({"ok": False, "error": "先填任务名，附件才有地方落"}), 400
        if cwd:
            base = Path(cwd).expanduser()
            if not base.is_dir():
                return jsonify({"ok": False,
                                "error": f"工作目录不存在：{cwd}（先建好目录或把工作目录留空）"}), 400
        uploads = [f for f in request.files.getlist("files") if f and f.filename]
        if not uploads:
            return jsonify({"ok": False, "error": "没收到文件"}), 400
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return jsonify({"ok": False, "error": f"建目录失败：{exc}"}), 500
        saved, failed = [], []
        total = sum((r.get("size") or 0) for r in attachments.listing(folder))
        for item in uploads:
            fname = attachments.safe_file_name(item.filename)
            if not fname:
                failed.append({"name": item.filename, "why": "文件名不可用"})
                continue
            target = folder / fname
            tmp = target.with_name(target.name + ".part")
            size = 0
            try:
                with open(tmp, "wb") as out:
                    while True:
                        chunk = item.stream.read(1 << 20)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > attachments.MAX_FILE_BYTES:
                            raise ValueError(f"单个文件超过 {attachments.MAX_FILE_BYTES // (1 << 20)} MB")
                        if total + size > attachments.MAX_TOTAL_BYTES:
                            raise ValueError(f"这条规则的附件总量超过 "
                                             f"{attachments.MAX_TOTAL_BYTES // (1 << 20)} MB")
                        out.write(chunk)
                tmp.replace(target)
                # 只有真的落盘才计入总量：失败的文件不能留在 total 里把后面拖死
                total += size
                saved.append(fname)
            except ValueError as exc:
                tmp.unlink(missing_ok=True)
                failed.append({"name": fname, "why": str(exc)})
            except OSError as exc:
                tmp.unlink(missing_ok=True)
                failed.append({"name": fname, "why": f"写盘失败：{exc}"})
        payload = _attach_payload(folder)
        payload["saved"] = saved
        payload["failed"] = failed
        if saved and _rule_row(name) is not None:
            _remember_attach_dir(name, folder)
        return jsonify(payload)

    def _remember_attach_dir(name: str, folder: Path):
        """附件目录定下来就写进规则：以后改工作目录，老附件仍然找得到。"""
        data = _read_rules_file(rules_path)
        for r in data.get("rules", []):
            if isinstance(r, dict) and str(r.get("name")) == name:
                if str(r.get("attachDir") or "") != str(folder):
                    r["attachDir"] = str(folder)
                    _write_rules_file(rules_path, data)
                    reload_kernel()
                return

    @app.post("/api/rules/<name>/attachments/delete")
    def api_rule_attachments_delete(name: str):
        body = request.get_json(silent=True) or {}
        target = attachments.safe_file_name(str(body.get("name") or ""))
        if not target:
            return jsonify({"ok": False, "error": "没说删哪个附件"}), 400
        folder = _attach_folder(name, str(body.get("cwd") or "").strip())
        path = folder / target
        if not path.is_file():
            return jsonify({"ok": False, "error": f"附件 {target} 不在了"}), 404
        try:
            path.unlink()
        except OSError as exc:
            return jsonify({"ok": False, "error": f"删除失败：{exc}"}), 500
        return jsonify(_attach_payload(folder))

    @app.get("/api/rules/<name>/attachments/<path:fname>")
    def api_rule_attachment_get(name: str, fname: str):
        folder = _attach_folder(name, request.args.get("cwd") or "")
        safe = attachments.safe_file_name(fname)
        path = folder / safe
        if not safe or attachments.is_partial(safe) or not path.is_file():
            return jsonify({"ok": False, "error": "附件不在了"}), 404
        return send_file(path, as_attachment=False, download_name=safe)

    @app.get("/api/rules/export")
    def api_rules_export():
        """下载一份规则备份：页面「导出备份」按钮直接落成 JSON 文件。"""
        data = _read_rules_file(rules_path)
        payload = {
            "app": "agent-autoloop",
            "version": __version__,
            "exportedAt": clock.now_iso(),
            "rules": data.get("rules", []),
        }
        fn = "agent-autoloop-rules-%s.json" % clock.now().strftime("%Y%m%d-%H%M")
        return Response(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        mimetype="application/json; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="%s"' % fn})

    @app.get("/api/rules/<name>")
    def api_rule_detail(name: str):
        """单条规则详情：主口令看全部；临时口令只能看 public 规则。

        私有规则对临时口令返回 404，而不是 403，避免对方靠状态码探测规则是否存在。
        """
        data = _read_rules_file(rules_path)
        rule = next((r for r in data.get("rules", [])
                     if isinstance(r, dict) and str(r.get("name")) == name), None)
        if rule is None:
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        if not _rule_visible_to(rule, _role()):
            return jsonify({"ok": False, "error": f"规则 {name} 不存在"}), 404
        kernel = getattr(source, "kernel", None)
        summaries = kernel.rating_summary() if kernel else {}
        out = _decorate_rule(rule, kernel, summaries, clock.now())
        if _role() != "admin":
            out = _public_view_of_rule(out)
        return jsonify({"ok": True, "rule": out})

    @app.post("/api/rules/import")
    def api_rules_import():
        """导入规则备份。默认 merge（同名跳过），mode=replace 时同名覆盖。

        每条都走 `_validate_rule` 校验：备份文件可能是手改坏的，
        不能因为一条烂规则把整份文件写坏、把服务带崩。
        """
        body = request.get_json(silent=True)
        if isinstance(body, list):
            incoming, mode = body, "merge"
        else:
            body = body or {}
            incoming = body.get("rules")
            mode = str(body.get("mode") or "merge").lower()
        if not isinstance(incoming, list) or not incoming:
            return jsonify({"ok": False, "error": "文件里没有找到 rules 数组。下一步：确认备份文件顶层有 rules 数组，再重新导入。"}), 400
        if mode not in ("merge", "replace"):
            return jsonify({"ok": False,
                            "error": "mode 只能是 merge（同名跳过）或 replace（同名覆盖）。下一步：把导入模式改成 merge 或 replace。"}), 400

        data = _read_rules_file(rules_path)
        existing = {str(r.get("name")): i for i, r in enumerate(data["rules"])
                    if isinstance(r, dict)}
        imported = skipped = replaced = 0
        errors: list[str] = []
        for i, rr in enumerate(incoming):
            if not isinstance(rr, dict) or not rr.get("when"):
                errors.append(f"第 {i + 1} 条：缺少 when（触发条件）")
                continue
            try:
                rule = _validate_rule(rr)
            except ValueError as e:
                errors.append(f"第 {i + 1} 条：{e}")
                continue
            name = rule["name"]
            if name in existing:
                if mode == "replace":
                    data["rules"][existing[name]] = rule
                    replaced += 1
                else:
                    skipped += 1
            else:
                data["rules"].append(rule)
                existing[name] = len(data["rules"]) - 1
                imported += 1

        if not (imported or replaced):
            # 全部同名跳过不算失败：导入动作本身是成功的，本机规则一条没动
            if skipped and not errors:
                return jsonify({"ok": True, "imported": 0, "replaced": 0,
                                "skipped": skipped, "errors": []})
            return jsonify({"ok": False, "error": "没有导入任何规则",
                            "skipped": skipped, "errors": errors}), 400
        _write_rules_file(rules_path, data)
        reload_kernel()
        return jsonify({"ok": True, "imported": imported, "replaced": replaced,
                        "skipped": skipped, "errors": errors,
                        "total": len(data["rules"])})

    @app.post("/api/rules/<name>/makeup")
    def api_rules_makeup(name: str):
        """管理员手动补跑一次当天错过的定时任务；不自动批量补齐。"""
        if _role() != "admin":
            return jsonify({"ok": False, "error": "补跑定时任务要管理员权限"}), 403
        made = source.kernel.trigger_cron_makeup(name, via=_requester())
        if made <= 0:
            reason = (getattr(source.kernel, "last_dispatch_reason", "")
                      or "这次补跑没有触发，稍后再试")
            return jsonify({"ok": False, "error": reason}), 400
        return jsonify({"ok": True, "jobs": made})

    @app.post("/api/rules/<name>/try")
    def api_rules_try(name: str):
        made = source.kernel.trigger_manual(name, via=_requester())
        if made <= 0:
            reason = (getattr(source.kernel, "last_dispatch_reason", "")
                      or "这条规则这次没有触发")
            return jsonify({"ok": False, "error": reason}), 400
        return jsonify({"ok": True, "jobs": made})

    # ---------------- API：执行记录 ----------------
    @app.get("/api/jobs")
    def api_jobs():
        status = request.args.get("status", "").strip()
        rule = request.args.get("rule", "").strip()
        # 分页：page 从 1 开始，size 是每页条数；老的 limit 仍可用（等价于一页取 N 条）
        try:
            size = int(request.args.get("size") or request.args.get("limit") or "50")
        except ValueError:
            size = 50
        size = max(1, min(size, 500))
        try:
            page = int(request.args.get("page", "1"))
        except ValueError:
            page = 1
        page = max(1, page)
        visible_jobs = sorted(source.kernel.jobs.values(),
                              key=lambda j: j.created, reverse=True)
        role = _role()
        public = set()
        if role != "admin":
            # 临时口令只执行记录里只看 public 规则的产物；私有规则的任务完全不返回
            public = _public_rule_names()
            visible_jobs = [j for j in visible_jobs if _can_see_job(j)]
        jobs = list(visible_jobs)
        if status:
            jobs = [j for j in jobs if j.status == status]
        if rule:
            jobs = [j for j in jobs if j.rule == rule]
        # q：顶栏搜索 / 列表筛选用的模糊词。
        # 原先只比对编号和规则名，结果就是想搜输出里的某句话、某条报错、某个 Agent
        # 全都搜不到，看着像个半成品。这里把常见的检索面都算上。
        q = request.args.get("q", "").strip().lower()
        if q:
            def _job_hits(job, needle) -> bool:
                for field in (job.id, job.rule, job.agent, job.agent_type,
                              job.trigger, job.origin, job.error,
                              job.output, job.reply):
                    if field and needle in str(field).lower():
                        return True
                return False

            jobs = [j for j in jobs if _job_hits(j, q)]
        trigger = request.args.get("trigger", "").strip()
        if trigger:
            jobs = [j for j in jobs if j.trigger == trigger]
        # 一条「派发 → 拍板 → 续跑 → 再拍板」的链只显示第一条（根任务），
        # 其余轮次折叠进详情；?chain=flat 才平铺全部。
        flat = request.args.get("chain", "") == "flat"
        chain_stats = {}
        for j in jobs:
            root = source.kernel.root_of(j)
            st = chain_stats.setdefault(root, {"count": 0, "latest": j})
            st["count"] += 1
            if (j.created, j.id) > (st["latest"].created, st["latest"].id):
                st["latest"] = j
        matched_jobs = len(jobs)
        if not flat:
            by_root = {}
            for j in jobs:
                by_root.setdefault(source.kernel.root_of(j), []).append(j)
            reps = []
            for items in by_root.values():
                items.sort(key=lambda x: (x.created, x.id))
                reps.append(items[0])
            reps.sort(key=lambda x: (x.created, x.id), reverse=True)
            jobs = reps

        pages = max(1, (len(jobs) + size - 1) // size)
        page = min(page, pages)
        offset = (page - 1) * size
        out = [{
            "id": j.id, "rule": j.rule, "agent": j.agent,
            "goal_id": j.goal_id, "task_id": j.task_id,
            "agent_type": j.agent_type, "status": j.status,
            "trigger": j.trigger, "origin": j.origin,
            "trigger_label": TRIGGER_LABEL.get(j.trigger, j.trigger),
            "origin_label": ORIGIN_LABEL.get(j.origin, j.origin or "事件触发"),
            "hop": j.hop, "type": j.etype, "object": j.object,
            "created": clock.fmt(j.created), "updated": clock.fmt(j.updated),
            "started": clock.fmt(j.started),
            "run_sec": round(float(j.run_sec), 1) if j.run_sec is not None and j.run_sec >= 0 else -1,
            "error": "" if False else j.error,
            "reply": "" if False else (j.reply or "")[:600],
            # 私聊对话的会话标识：列表里能看出这是哪一段连续对话
            "chat_session": str((j.data or {}).get("chat_session") or ""),
            "chat_closed": bool((j.data or {}).get("chat_closed")),
            # 列表只给摘要，全文走 /api/jobs/<id>，避免一次拉几百条长文本
            "output_preview": "" if False else (j.output or "").strip()[:200],
            "output_chars": 0 if False else len(j.output or ""),
            "evidence_count": 0 if False else len(j.evidence or []),
            "evidence_status": "" if False else (j.evidence_status or ""),
            "evidence_required": False if False else bool(j.evidence_required),
            # 链信息：这条事一共跑了几轮、最新一轮是谁 / 什么状态
            "chain_root": source.kernel.root_of(j),
            "chain_count": chain_stats.get(source.kernel.root_of(j), {}).get("count", 1),
            "latest_id": chain_stats.get(source.kernel.root_of(j), {}).get("latest", j).id,
            "latest_status": chain_stats.get(source.kernel.root_of(j), {}).get("latest", j).status,
            "latest_time": clock.fmt(chain_stats.get(source.kernel.root_of(j), {}).get("latest", j).updated),
            "stop_confirmed": (j.data or {}).get("stop", {}).get("confirmed")
                              if isinstance((j.data or {}).get("stop"), dict) else None,
        } for j in jobs[offset:offset + size]]
        counts = {"queued": 0, "running": 0, "waiting": 0, "done": 0, "failed": 0}
        for j in visible_jobs:
            counts[j.status] = counts.get(j.status, 0) + 1
        answer_rows = source.kernel.answer_records()
        if role != "admin":
            answer_rows = [r for r in answer_rows if r.get("rule") in public]
        # 一条都没搜到的时候别只丢一句「没有匹配」。如果规则名里能对上，
        # 说明他要找的东西确实存在、只是还没跑过，直接把名字递回去让他点。
        hint_rules = []
        if q and matched_jobs == 0:
            try:
                for r in _read_rules_file(rules_path).get("rules", []):
                    if not isinstance(r, dict) or not _rule_visible_to(r, role):
                        continue
                    name = str(r.get("name") or "")
                    if name and q in name.lower():
                        hint_rules.append(name)
                    if len(hint_rules) >= 5:
                        break
            except Exception:
                hint_rules = []
        # total 保持老语义（当前身份可见的全部任务数），matched 是筛选后的条数，分页按 matched 算
        return jsonify({"jobs": out, "counts": counts,
                        "total": len(visible_jobs), "matched": len(jobs),
                        "matched_jobs": matched_jobs, "flat": flat,
                        "hint_rules": hint_rules,
                        "answers_total": len(answer_rows),
                        "page": page, "size": size, "pages": pages})

    @app.get("/api/answers")
    def api_answers():
        """拍板记录：一条回答一行，执行记录页的「拍板记录」Tab 用。"""
        try:
            days = int(request.args.get("days", 0) or 0)
        except (TypeError, ValueError):
            days = 0
        days = max(0, min(days, 365))
        holder = request.args.get("holder", "").strip()
        rule = request.args.get("rule", "").strip()
        q = request.args.get("q", "").strip().lower()
        try:
            size = int(request.args.get("size") or 50)
        except ValueError:
            size = 50
        size = max(1, min(size, 500))
        try:
            page = int(request.args.get("page", 1))
        except ValueError:
            page = 1
        page = max(1, page)

        rows = source.kernel.answer_records()
        role = _role()
        if role != "admin":
            public = _public_rule_names()
            rows = [r for r in rows if r.get("rule") in public]
        if days:
            cutoff = clock.now().date() - timedelta(days=days - 1)
            rows = [r for r in rows
                    if (clock.parse(r.get("answered_at") or "") is not None
                        and clock.parse(r.get("answered_at") or "").date() >= cutoff)]
        if rule:
            rows = [r for r in rows if r.get("rule") == rule]
        if q:
            def _hit(r):
                return any(q in str(r.get(k) or "").lower() for k in
                           ("answered_by", "rule", "title", "text", "job_id",
                            "answer"))
            rows = [r for r in rows if _hit(r)]

        # 下拉候选按「时间/规则/任务」筛完后的全部拍板人算，不受当前选中的人影响
        people = {}
        for r in rows:
            name = str(r.get("answered_by") or "未记录")
            p = people.setdefault(name, {"name": name, "count": 0})
            p["count"] += 1
        holders = sorted(people.values(), key=lambda x: (-x["count"], x["name"]))
        if holder:
            rows = [r for r in rows if str(r.get("answered_by") or "未记录") == holder]

        total = len(rows)
        pages = max(1, (total + size - 1) // size)
        page = min(page, pages)
        offset = (page - 1) * size
        out = []
        for r in rows[offset:offset + size]:
            at = str(r.get("answered_at") or "")
            out.append({**r, "answered_at_text": clock.fmt(at) if at else ""})
        return jsonify({
            "ok": True, "answers": out, "holders": holders,
            "total": total, "people": len(holders),
            "page": page, "size": size, "pages": pages,
            "days": days,
        })

    @app.get("/api/jobs/<job_id>")
    def api_job_detail(job_id: str):
        job = source.kernel.jobs.get(job_id)
        if job is None:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        if not _can_see_job(job):
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        now = clock.now()
        chain_open = False

        rounds = source.kernel.chain_of(job_id)
        is_admin = request.environ.get("al_role") == "admin"
        public_goal = False
        chain_jobs, secs = [], []
        for x in rounds:
            if not is_admin:
                # 临时口令看到的公开规则执行记录，不暴露本机路径、命令和通道内部数据
                x = {k: v for k, v in x.items()
                     if k not in ("cwd", "command", "data", "watch",
                                  "via_ip", "via_by")}
                if public_goal:
                    x = {k: ("" if k in ("prompt", "reply", "output", "error") else v)
                         for k, v in x.items()}
            sec = _agent_sec(x, now)
            if x.get("status") == "running":
                chain_open = True
            if sec is not None:
                secs.append(sec)
            qs = []
            for q in x["questions"]:
                q = dict(q)
                q["answered_at"] = (clock.fmt(q["answered_at"])
                                    if q.get("answered_at") else "")
                # 拍板人姓名/IP 只给主口令，临时令牌看不到别人的拍板留痕
                if not is_admin:
                    q.pop("answered_by", None)
                    q.pop("answered_ip", None)
                qs.append(q)
            entry = {
                **x, "created": clock.fmt(x["created"]), "updated": clock.fmt(x["updated"]),
                "trigger_label": TRIGGER_LABEL.get(x["trigger"], x["trigger"]),
                "origin_label": ORIGIN_LABEL.get(x["origin"], x["origin"] or "事件触发"),
                "questions": qs,
                "dur_sec": int(sec) if sec is not None else None,
                "dur_text": _dur_text(sec),
            }
            if is_admin:
                # 每一轮自己的控制台日志：多轮任务要能翻对应那一轮的 iCode 输出
                cp = console_path(str(x.get("id") or ""))
                entry["console_file"] = str(cp) if cp.exists() else ""
            chain_jobs.append(entry)
        # 多轮总耗时 = 各轮「跑 Agent」的时间之和，同样不含等拍板
        total_sec = sum(secs) if secs else None
        # 交付物只从每轮 job.data 指向的 iCode session 里取；临时口令完全不下发。
        deliverables = (collect_chain_deliverables(_chain_objs(job)) if is_admin
                        else {"available": False, "reason": "仅管理员能看到交付物",
                              "confirmed": [], "pending": [], "excluded": 0,
                              "sessions": [], "scope_known": False, "truncated": False,
                              "counts": {"confirmed": 0, "pending": 0,
                                         "excluded": 0, "bytes": 0, "bytes_text": "0 B"}})

        # 私聊任务复用同一个 job ID，聊天正文按 job 事实里的 data.prompt 回放；
        # 只取事实链里的 job 记录，不把事件/卡片混进来。
        chat_history = []
        if (job.data or {}).get("chat_sender"):
            for f in source.kernel.why(job_id):
                p = f.get("payload") or {}
                if f.get("kind") != "job" or p.get("id") != job_id:
                    continue
                text = str((p.get("data") or {}).get("prompt") or p.get("prompt") or "").strip()
                if not text:
                    continue
                status = str(p.get("status") or "")
                last = chat_history[-1] if chat_history else None
                terminal = ("done", "failed", "cancelled")
                if (last is None or text != last["prompt"]
                        or (last["status"] in terminal and status in ("queued", "running"))):
                    chat_history.append({
                        "ts": clock.fmt(f.get("ts")),
                        "prompt": text,
                        "reply": str(p.get("reply") or ""),
                        "status": status,
                    })
                else:
                    last["status"] = status or last["status"]
                    if p.get("reply"):
                        last["reply"] = str(p.get("reply"))
                    last["ts"] = clock.fmt(f.get("ts")) or last["ts"]
            chat_history = chat_history[-100:]

        return jsonify({
            "ok": True,
            "job": {
                "id": job.id, "rule": job.rule, "agent": job.agent,
                "goal_id": job.goal_id, "task_id": job.task_id,
                "checkpoint_id": job.checkpoint_id,
                "agent_type": job.agent_type, "command": job.command if is_admin else "",
                "cwd": job.cwd if is_admin else "",
                "prompt": "" if public_goal else job.prompt,
                "etype": job.etype, "object": job.object, "hop": job.hop, "status": job.status,
                "trigger": job.trigger, "origin": job.origin,
                "via_ip": job.via_ip if is_admin else "",
                "via_by": job.via_by if is_admin else "",
                "changed": job.changed, "watch": job.watch if is_admin else "",
                "data": (job.data or {}) if is_admin else {},
                "stop_confirmed": ((job.data or {}).get("stop") or {}).get("confirmed")
                                  if isinstance((job.data or {}).get("stop"), dict) else None,
                "chat_session": (str((job.data or {}).get("chat_session") or "")
                                if is_admin else ""),
                "chat_closed": (bool((job.data or {}).get("chat_closed"))
                               if is_admin else False),
                "event_id": job.event_id, "ts": clock.fmt(job.created),
                "trigger_label": TRIGGER_LABEL.get(job.trigger, job.trigger),
                "origin_label": ORIGIN_LABEL.get(job.origin, job.origin or "事件触发"),
                "created": clock.fmt(job.created), "updated": clock.fmt(job.updated),
                "started": clock.fmt(job.started),
                "run_sec": round(float(job.run_sec), 1) if job.run_sec is not None and job.run_sec >= 0 else -1,
                "error": "" if public_goal else job.error,
                "reply": "" if public_goal else job.reply,
                "output": "" if public_goal else job.output,
                "root_id": source.kernel.root_of(job),
                "pid": int(job.pid or 0) if is_admin else 0,
                "pgid": int(job.pgid or 0) if is_admin else 0,
                "response_file": str(response_path(job.id))
                                if is_admin and response_path(job.id).exists() else "",
            },
            "chain_jobs": chain_jobs,
            # 详情页也能直接拍板：只给这条链上还开着的问题，别把别的任务的卡片混进来
            "open_cards": [source.kernel.card_view(c)
                           for c in source.kernel.cards.values()
                           if c.status == "open"
                           and c.job_id in {x["id"] for x in chain_jobs}],
            "chain_total_sec": total_sec, "chain_total_text": _dur_text(total_sec),
            "chain_open": chain_open,
            "deliverables": deliverables,
            "chat_history": chat_history if is_admin else [],
            "chain": source.kernel.why(job_id) if is_admin else [],
        })

    def _chain_objs(job):
        """同一条执行链上的真实 Job 对象：交付物需要 data/cwd，chain_of 只给展示字段。"""
        root = source.kernel.root_of(job)
        items = [j for j in source.kernel.jobs.values()
                 if source.kernel.root_of(j) == root]
        items.sort(key=lambda j: (j.created, j.id))
        return items

    def _delivery_job(job_id: str):
        if request.environ.get("al_role") != "admin":
            return None, (jsonify({"ok": False, "error": "只有管理员能查看交付物"}), 403)
        job = source.kernel.jobs.get(job_id)
        if job is None:
            return None, (jsonify({"ok": False, "error": "任务不存在"}), 404)
        return job, None

    @app.get("/api/jobs/<job_id>/deliverables")
    def api_job_deliverables(job_id: str):
        job, err = _delivery_job(job_id)
        if err is not None:
            return err
        return jsonify({"ok": True,
                        **collect_chain_deliverables(_chain_objs(job))})

    @app.get("/api/jobs/<job_id>/deliverables.json")
    def api_job_deliverables_json(job_id: str):
        job, err = _delivery_job(job_id)
        if err is not None:
            return err
        data = collect_chain_deliverables(_chain_objs(job))
        body = json.dumps(manifest_payload(data), ensure_ascii=False, indent=2)
        name = "".join(c for c in job_id if c.isalnum() or c in "-_") or "job"
        return Response(body, mimetype="application/json",
                        headers={"Content-Disposition":
                                 f'attachment; filename="{name}-deliverables.json"'})

    @app.get("/api/jobs/<job_id>/deliverables.zip")
    def api_job_deliverables_zip(job_id: str):
        job, err = _delivery_job(job_id)
        if err is not None:
            return err
        data = collect_chain_deliverables(_chain_objs(job))
        payload, skipped = zip_payload(data)
        name = "".join(c for c in job_id if c.isalnum() or c in "-_") or "job"
        resp = send_file(io.BytesIO(payload), as_attachment=True,
                         download_name=f"{name}-deliverables.zip",
                         mimetype="application/zip")
        if skipped:
            resp.headers["X-Deliverables-Skipped"] = str(len(skipped))
        return resp

    @app.get("/api/jobs/<job_id>/console")
    def api_job_console(job_id: str):
        """执行详情页的进程终端：当前 Job 的实时输出尾部。

        只给管理员：终端里可能出现本机路径、命令和 Agent 原始输出，
        临时口令只该看到公开规则的结论，不该看到内部执行细节。
        """
        if request.environ.get("al_role") != "admin":
            return jsonify({"ok": False, "error": "只有管理员能查看进程终端"}), 403
        job = source.kernel.jobs.get(job_id)
        if job is None:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        path = console_path(job_id)
        content, truncated = "", False
        if path.exists():
            try:
                size = path.stat().st_size
                limit = 50000
                with path.open("rb") as fh:
                    if size > limit:
                        fh.seek(size - limit)
                        truncated = True
                    raw = fh.read()
                content = raw.decode("utf-8", "replace")
                if truncated and "\n" in content:
                    content = content.split("\n", 1)[1]
            except OSError as e:
                return jsonify({"ok": False, "error": f"读取终端日志失败：{e}"}), 500
        ev = source.kernel.cancel_events.get(job_id)
        stopping = bool((ev is not None and ev.is_set())
                        or "正在终止" in (job.error or ""))
        return jsonify({
            "ok": True,
            "id": job.id,
            "status": job.status,
            "running": job.status in ("queued", "running"),
            "stopping": stopping,
            "stop_confirmed": ((job.data or {}).get("stop") or {}).get("confirmed")
                              if isinstance((job.data or {}).get("stop"), dict) else None,
            "command": job.command,
            "content": content,
            "truncated": truncated,
            "updated": clock.fmt(job.updated),
        })

    @app.get("/api/jobs/<job_id>/console.txt")
    def api_job_console_download(job_id: str):
        """下载这一轮 iCode 的完整控制台日志（stdout + stderr）。"""
        if request.environ.get("al_role") != "admin":
            return jsonify({"ok": False, "error": "只有管理员能查看执行日志"}), 403
        if source.kernel.jobs.get(job_id) is None:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        path = console_path(job_id)
        if not path.exists():
            return jsonify({"ok": False,
                            "error": "这一轮没有控制台日志（可能还没启动或旧记录已清理）"}), 404
        return send_file(str(path), mimetype="text/plain; charset=utf-8",
                         as_attachment=True,
                         download_name=f"{job_id}-console.log")

    @app.get("/api/jobs/<job_id>/response.txt")
    def api_job_response(job_id: str):
        """下载这一轮 Agent 的原始响应全文（stdout + stderr），排障用。"""
        if source.kernel.jobs.get(job_id) is None:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        path = response_path(job_id)
        if not path.exists():
            return jsonify({"ok": False,
                            "error": "这一轮没有响应文件（旧记录或当时落盘失败）"}), 404
        return send_file(str(path), mimetype="text/plain; charset=utf-8",
                         as_attachment=True,
                         download_name=f"{job_id}.txt")

    @app.get("/api/jobs/<job_id>/export.md")
    def api_job_export(job_id: str):
        """把这一轮的 Agent 响应导出成 Markdown 文件（浏览器直接下载）。

        只读内存里的任务对象，不碰事实日志、不改状态：导出多少次都不影响任务本身。
        """
        job = source.kernel.jobs.get(job_id)
        if job is None:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        if not _can_see_job(job):
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        member = str(_requester().get("by") or "")
        is_admin = request.environ.get("al_role") == "admin"
        if not is_admin:
            # 临时口令导出公开规则记录时，去掉投递来源、监控目录和拍板人/IP
            import copy
            job = copy.copy(job)
            job.via_ip = ""
            job.via_by = ""
            job.watch = ""
            member = ""
        # 多轮链路整体导出：拿链上的每一轮，把这一轮问过答过的卡片挂回这一轮
        rounds = []
        for r in source.kernel.chain_of(job.id) or [{"round": 1, "id": job.id}]:
            j = source.kernel.jobs.get(r.get("id") or "")
            if j is not None and not r.get("reply") and not r.get("output"):
                r = {**r, "reply": j.reply, "output": j.output, "error": j.error,
                     "created": j.created, "updated": j.updated, "status": j.status}
            is_admin = request.environ.get("al_role") == "admin"
            r["questions"] = [{
                "title": c.title, "text": c.text, "options": list(c.options or []),
                "answer": c.answer,
                "answered_by": source.kernel.answerer_of(c)[0] if is_admin else "",
                "answered_ip": source.kernel.answerer_of(c)[1] if is_admin else "",
            } for c in source.kernel.cards.values()
                if c.job_id == (r.get("id") or "") and c.status in ("answered", "resolved")]
            if j is not None:
                r.setdefault("prompt", j.prompt)
            rounds.append(r)
        root = source.kernel.jobs.get(source.kernel.root_of(job)) or job
        md = (exportmd.chain_markdown(root, rounds, member=member) if len(rounds) > 1
              else exportmd.job_markdown(job, rounds[0].get("questions"), member=member))
        name = exportmd.safe_filename(f"{job.rule}-{job.id}") + ".md"
        return send_file(io.BytesIO(md.encode("utf-8")),
                         mimetype="text/markdown", as_attachment=True,
                         download_name=name, max_age=0)

    @app.get("/api/export/conversations")
    def api_export_conversations():
        """按起止时间与标题筛选导出对话记录（每一轮执行记录）。

        时间边界闭区间；标题不区分大小写子串匹配；无命中照样返回 200 和只有表头的文件，
        命中条数放在 X-Export-Count 头里，页面据此显示「已导出 N 条」。
        """
        start = (request.args.get("start") or "").strip()
        end = (request.args.get("end") or "").strip()
        title = (request.args.get("title") or "").strip()
        rows = []
        for j in source.kernel.jobs.values():
            if not _can_see_job(j):
                continue
            created = getattr(j, "created", None)
            rows.append({
                "id": j.id,
                "title": getattr(j, "rule", "") or j.id,
                "created_at": created.isoformat() if hasattr(created, "isoformat") else str(created or ""),
                "status": getattr(j, "status", ""),
            })
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        try:
            hits = exportmd.filter_conversations(rows, start=start or None,
                                                 end=end or None, title=title or None)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        lines = ["# 对话记录导出", "",
                 f"- 起：{start or '不限'}　止：{end or '不限'}　标题：{title or '不限'}",
                 f"- 命中：{len(hits)} 条", ""]
        lines.append("| 时间 | 任务 | 状态 | id |")
        lines.append("| --- | --- | --- | --- |")
        for r in hits:
            at = (r["created_at"] or "")[:19].replace("T", " ")
            lines.append(f"| {at} | {r['title']} | {r['status']} | {r['id']} |")
        md = "\n".join(lines) + "\n"
        name = exportmd.safe_filename(f"conversations-{start or 'all'}-{end or 'all'}") + ".md"
        resp = send_file(io.BytesIO(md.encode("utf-8")), mimetype="text/markdown",
                         as_attachment=True, download_name=name, max_age=0)
        resp.headers["X-Export-Count"] = str(len(hits))
        return resp

    # ---------------- API：手动干预执行记录 ----------------
    @app.post("/api/jobs/<job_id>/action")
    def api_job_action(job_id: str):
        """手动改任务状态：done（标完成）/ failed（标失败）/ requeue（重跑）。"""
        body = request.get_json(silent=True) or {}
        action = str(body.get("action") or "").strip().lower()
        note = str(body.get("note") or "").strip()
        job, err = source.kernel.override_job(job_id, action, note)
        if err:
            code = 404 if "不存在" in err else 400
            return jsonify({"ok": False, "error": err}), code
        return jsonify({
            "ok": True,
            "job": {"id": job.id, "rule": job.rule, "status": job.status,
                    "error": job.error, "updated": clock.fmt(job.updated)},
        })

    # ---------------- API：手动停止 ----------------
    @app.post("/api/jobs/<job_id>/stop")
    def api_job_stop(job_id: str):
        """停止一条任务：排队的直接收尾，在跑的终止子进程（异步，页面不用等）。"""
        info_out, err = source.kernel.stop_job(job_id)
        if err:
            job = source.kernel.jobs.get(job_id)
            code = 404 if job is None else 400
            return jsonify({"ok": False, "error": err}), code
        return jsonify({
            "ok": True,
            "stopping": bool(info_out.get("stopping")),
            "job": {"id": info_out["id"], "status": info_out["status"]},
            "message": ("已发出停止指令，正在终止 Agent 并确认进程退出…" if info_out.get("stopping")
                        else "任务已停止"),
        })

    # ---------------- API：仪表盘统计 ----------------
    @app.get("/api/dashboard")
    def api_dashboard():
        """概览页的可视化统计：近 N 天趋势、状态分布、按规则、按触发来源。

        全部从内存里的任务对象算，不额外落库；执行记录被 30 天清理后
        统计范围自然跟着收窄。
        """
        try:
            days = int(request.args.get("days", 7) or 7)
        except (TypeError, ValueError):
            days = 7
        days = max(1, min(days, 30))
        today = clock.now().date()
        day_keys = [(today - timedelta(days=i)).isoformat()
                    for i in range(days - 1, -1, -1)]
        role = _role()
        jobs_iter = list(source.kernel.jobs.values())
        if role != "admin":
            public = _public_rule_names()
            jobs_iter = [j for j in jobs_iter if _can_see_job(j)]
        daily = {k: {"date": k, "label": k[5:], "done": 0, "failed": 0,
                     "cancelled": 0, "waiting": 0, "other": 0, "total": 0} for k in day_keys}

        by_rule: dict[str, dict] = {}
        by_trigger: dict[str, dict] = {}
        counts = {"queued": 0, "running": 0, "waiting": 0, "done": 0,
                  "failed": 0, "cancelled": 0}
        today_stat = {"total": 0, "done": 0, "failed": 0, "cancelled": 0}
        took_list = []

        for j in jobs_iter:
            counts[j.status] = counts.get(j.status, 0) + 1
            created = clock.parse(getattr(j, "created", ""))
            key = created.date().isoformat() if created else ""
            if key in daily:
                d = daily[key]
                d["total"] += 1
                if j.status in ("done", "failed", "cancelled"):
                    d[j.status] += 1
                elif j.status == "waiting":
                    d["waiting"] += 1
                else:
                    d["other"] += 1
            if key == today.isoformat():
                today_stat["total"] += 1
                if j.status in ("done", "failed", "cancelled"):
                    today_stat[j.status] += 1

            r = by_rule.setdefault(j.rule or "-", {
                "rule": j.rule or "-", "total": 0, "done": 0, "failed": 0,
                "cancelled": 0, "last": ""})
            r["total"] += 1
            if j.status in ("done", "failed", "cancelled"):
                r[j.status] += 1
            if str(getattr(j, "created", "")) > r["last"]:
                r["last"] = str(getattr(j, "created", ""))

            t = j.trigger or "auto"
            b = by_trigger.setdefault(t, {"trigger": t, "count": 0})
            b["count"] += 1

            if j.status == "done":
                c = clock.parse(getattr(j, "created", ""))
                u = clock.parse(getattr(j, "updated", ""))
                if c and u and (u - c).total_seconds() < 3600:
                    took_list.append((u - c).total_seconds())

        finished = counts["done"] + counts["failed"] + counts["cancelled"]
        summary = {
            "total": sum(counts.values()),
            "done": counts["done"], "failed": counts["failed"],
            "cancelled": counts["cancelled"], "running": counts["running"],
            "queued": counts["queued"], "waiting": counts["waiting"],
            "successRate": (counts["done"] / finished) if finished else 0,
            "avgSeconds": (sum(took_list) / len(took_list)) if took_list else 0,
            "today": today_stat,
        }
        rules_out = []
        for r in by_rule.values():
            fin = r["done"] + r["failed"] + r["cancelled"]
            r["successRate"] = (r["done"] / fin) if fin else 0
            rules_out.append(r)
        rules_out.sort(key=lambda x: (-x["total"], x["rule"]))
        for b in by_trigger.values():
            b["label"] = TRIGGER_LABEL.get(b["trigger"], b["trigger"])

        # 拍板人分布：只给管理员看（姓名 + IP 不适合出现在临时令牌的只读视图里）
        by_answerer = {}
        answer_total = 0
        answer_daily = {k: 0 for k in day_keys}
        answer_today = answer_week = 0
        week_start = (today - timedelta(days=6)).isoformat()
        if request.environ.get("al_role") == "admin":
            for rec in source.kernel.answer_records():
                at = clock.parse(rec.get("answered_at") or "")
                if at is None:
                    continue
                key = at.date().isoformat()
                if key in answer_daily:
                    answer_daily[key] += 1
                if key == today.isoformat():
                    answer_today += 1
                if week_start <= key <= today.isoformat():
                    answer_week += 1
                if key not in daily:
                    continue
                name = str(rec.get("answered_by") or "未记录")
                a = by_answerer.setdefault(name, {"name": name, "count": 0,
                                                  "last": ""})
                a["count"] += 1
                answer_total += 1
                if str(rec.get("answered_at") or "") > a["last"]:
                    a["last"] = str(rec.get("answered_at") or "")
        answerers_out = []
        for a in by_answerer.values():
            a["last"] = clock.fmt(a["last"]) if a["last"] else ""
            answerers_out.append(a)
        answerers_out.sort(key=lambda x: (-x["count"], x["name"]))

        # 目标达成进度 + 打回记录：只给管理员，避免把目标标题和打回原因带给临时令牌
        goal_rows, reject_rows = [], []
        goal_avg = 0
        reject_today = reject_week = reject_total = 0
        if request.environ.get("al_role") == "admin":
            try:
                from .goal_v3.web import _svc as _goal_svc
                svc = _goal_svc()
                goals = svc.list()
                for g in goals:
                    gid = str(g.get("id") or "")
                    runs = svc.runs(gid) if gid else []
                    last = runs[-1] if runs else {}
                    checks = (last.get("verify") or {}).get("checks") or []
                    total_checks = len(checks)
                    passed = sum(1 for c in checks if c.get("status") == "pass")
                    status = str(g.get("status") or "")
                    if status in ("archived", "approved", "met"):
                        pct = 100
                    elif total_checks:
                        pct = round(passed * 100 / total_checks)
                    else:
                        pct = 0
                    goal_rows.append({
                        "id": gid, "title": g.get("title") or gid,
                        "status": status, "progress": pct,
                        "passed": passed, "checkTotal": total_checks,
                        "rejectCount": int(g.get("reject_count") or 0),
                        "updatedAt": g.get("updated_at") or "",
                    })
                    goal_avg += pct
                    for idx, r in enumerate(runs, 1):
                        review = r.get("review") or {}
                        if r.get("status") != "rejected" and review.get("status") != "rejected":
                            continue
                        decided = str(review.get("decided_at") or r.get("updated_at") or "")
                        at = clock.parse(decided)
                        note = str(review.get("user_note") or (g.get("reject") or {}).get("note") or "")
                        reject_rows.append({
                            "goalId": gid, "title": g.get("title") or gid,
                            "run": r.get("run_no") or idx,
                            "note": note, "at": decided,
                        })
                        reject_total += 1
                        key = at.date().isoformat() if at else ""
                        if key == today.isoformat():
                            reject_today += 1
                        if week_start <= key <= today.isoformat():
                            reject_week += 1
                if goal_rows:
                    goal_avg = round(goal_avg / len(goal_rows))
                reject_rows.sort(key=lambda x: x.get("at") or "", reverse=True)
                reject_rows = reject_rows[:8]
            except Exception:
                pass

        return jsonify({
            "ok": True,
            "days": days,
            "summary": summary,
            "daily": list(daily.values()),
            "byRule": rules_out,
            "byTrigger": sorted(by_trigger.values(), key=lambda x: -x["count"]),
            "statusCounts": counts,
            "byAnswerer": answerers_out,
            "answerTotal": answer_total,
            "answerDaily": [{"date": k, "count": answer_daily[k]} for k in day_keys],
            "answerStats": {"today": answer_today, "week": answer_week,
                            "total": sum(answer_daily.values())},
            "goals": goal_rows,
            "goalStats": {"total": len(goal_rows), "avgProgress": goal_avg,
                          "active": sum(1 for g in goal_rows
                                        if g["status"] not in ("archived", "rejected")),
                          "rejectToday": reject_today, "rejectWeek": reject_week,
                          "rejectTotal": reject_total},
            "rejects": reject_rows,
        })

    # ---------------- API：拍板准确性评分 ----------------
    @app.post("/api/rating")
    def api_rating():
        body = request.get_json(silent=True) or {}
        card_id = str(body.get("card_id") or "")
        if not card_id:
            return jsonify({"ok": False, "error": "需要 card_id。下一步：请求体带上 card_id。"}), 400
        try:
            rating = source.kernel.rate_card(
                card_id, body.get("score"), body.get("suggestion", ""),
                via=_requester(), issue=str(body.get("issue") or ""),
                optimized=str(body.get("optimized") or ""),
                source=str(body.get("source") or ""))
        except ValueError as e:
            return jsonify({"ok": False, "error": _actionable(str(e))}), 400
        if rating is None:
            return jsonify({"ok": False, "error": "卡片不存在"}), 404
        return jsonify({"ok": True, "rating": rating})

    # ---------------- API：卡片当前状态（会话里的自动化卡要跟着别人拍板的结果变） ----------------
    @app.get("/api/cards/state")
    def api_cards_state():
        raw = request.args.get("ids", "")
        ids = [x.strip() for x in raw.split(",") if x.strip()][:60]
        out = {}
        for cid in ids:
            card = source.kernel.cards.get(cid)
            if card is None:
                out[cid] = {"status": "gone"}
                continue
            out[cid] = {"status": card.status,
                        "answer": card.answer or "",
                        "by": card.answered_by or "",
                        "at": card.answered_at or ""}
        return jsonify({"ok": True, "cards": out})

    # ---------------- API：卡片回答 ----------------
    @app.post("/api/answer")
    def api_answer():
        body = request.get_json(silent=True) or {}
        card_id = str(body.get("card_id") or "")
        raw = body.get("answer")
        answer = str(raw if raw is not None else "")
        if not card_id or answer == "":
            return jsonify({"ok": False, "error": "需要 card_id 和 answer。下一步：请求体同时带上 card_id 和 answer。"}), 400
        # 数字按选项序号解释（通知按钮/CLI 传过来的都是字符串），
        # 否则用户点「1」会被当成文本答案 "1" 交给 Agent。
        choice: str | int = int(answer) if answer.isdigit() else answer
        job = source.kernel.answer_card(card_id, choice, via=_requester())
        if job is None and getattr(source.kernel, "last_answer_closed", False):
            # 选了否定：任务已收尾，不再起续跑任务（也不该报 404）
            card = source.kernel.cards.get(card_id)
            picked = card.answer if card is not None else answer
            rule = ""
            if card is not None:
                j = source.kernel.jobs.get(card.job_id)
                rule = j.rule if j is not None else ""
            info_notify = getattr(source, "notifier", None)
            if info_notify is not None and \
                    getattr(source.kernel.config, "notify_answer", True):
                try:
                    info_notify.send({"kind": "answer", "rule": rule,
                                      "job": card.job_id if card is not None else "",
                                      "text": f"收到你的选择：{picked}。已结束这个任务，"
                                              f"不会再起一轮。"})
                except Exception:
                    exc("web", "结束确认通知发送失败（不影响收尾）", card=card_id)
            return jsonify({"ok": True, "closed": True, "job_id": "", "rule": rule,
                            "answer": answer,
                            "message": f"你选了「{picked}」，任务已结束，不会再起一轮"})
        if job is None:
            return jsonify({"ok": False, "error": "卡片不存在或已关闭"}), 404
        card = source.kernel.cards.get(card_id)
        picked = card.answer if card is not None else answer
        notifier = getattr(source, "notifier", None)
        if notifier is not None and getattr(source.kernel.config, "notify_answer", True):
            try:
                notifier.send({"kind": "answer", "rule": job.rule, "job": job.id,
                               "text": f"收到你的选择：{picked}。已继续处理，"
                                       f"结果出来会再通知你。"})
            except Exception:
                exc("web", "回答确认通知发送失败（不影响续跑）", job=job.id)
        return jsonify({"ok": True, "job_id": job.id, "rule": job.rule,
                        "answer": answer,
                        "message": "已记录回答，跟进任务已排队"})

    # ---------------- 兼容旧 /v1/* 端点 ----------------
    @app.get("/v1/health")
    def v1_health():
        # python 字段是 hub 自己的解释器：Agent 在命令行里跑 autoloop CLI（以及给连接器插件
        # 装依赖）必须用这一个，否则缺 flask / atlassian 之类的包，插件也用不上装到别处的依赖。
        return jsonify({"ok": True, "python": sys.executable,
                        "venv": sys.prefix != getattr(sys, "base_prefix", sys.prefix),
                        "version": __version__})

    @app.post("/v1/events")
    def v1_events():
        from .protocol import Event
        auth = request.headers.get("Authorization", "")
        key = auth[7:].strip() if auth.startswith("Bearer ") else ""
        # 凭据三选一：sourceKey（老配法）、主口令/页面会话、访问令牌页签发的临时令牌。
        # 临时令牌是推荐做法：单独吊销、能设到期、持有人在访客台账里有名有姓。
        role = guard.role_from_request(request.headers, request.args, request.remote_addr or "")
        if source.source_key and key != source.source_key and role != "admin" \
                and not (role == "guest" and key):
            return jsonify({"error": "bad key"}), 401
        ip = request.remote_addr or "-"
        # 真实 HttpSource 一定带 ingress()；换成别的源实现时退化成不做来源准入
        checker = getattr(source, "ingress", None)
        if checker:
            ok, why = checker(ip)
            if not ok:
                return jsonify({"error": why}), 429 if "频繁" in why else 403

        def _audit(**kw):
            rec = getattr(source, "audit", None)
            if rec is not None:
                rec.add(**kw)
        body = request.get_json(silent=True) or {}
        if not body.get("type"):
            _audit(remote=ip, type="", object="", jobs=0, rejected="缺 type")
            return jsonify({"error": "missing type"}), 400
        # type/object 会被替换进提示词：入口就挡住换行、控制字符、协议块和超长
        why = check_event_fields(body.get("type"), body.get("object"))
        if why:
            _audit(remote=ip, type=str(body.get("type") or ""),
                   object=str(body.get("object") or ""), jobs=0, rejected=why)
            return jsonify({"error": why}), 400
        try:
            ev = Event.from_dict({**body, "source": "http"})
        except ValueError as e:
            _audit(remote=ip, type=str(body.get("type") or ""),
                   object=str(body.get("object") or ""), jobs=0, rejected=str(e))
            return jsonify({"error": _actionable(str(e))}), 400
        holder = ""
        if role == "guest" and key:
            holder = _holder_of(guard.matched_hash(key)) or "临时令牌"
        elif role == "admin":
            holder = "管理员"
        elif key == source.source_key and key:
            holder = "sourceKey"
        made = source.kernel.ingest_event(ev, source="http",
                                         via={"ip": ip, "by": holder})
        _audit(remote=ip, type=ev.type, object=ev.object,
               jobs=made, event_id=ev.id, by=holder)
        out = {"ok": True, "jobs": made, "event_id": ev.id}
        if not made:
            # 事件本身合法，但没有规则声明接受这个 type/object：不建任务，也不当成功处理。
            # 如果是被规则的条件（when.match）挡下的，把原因原样回给推送方——
            # 「收到了但按条件跳过」和「压根没规则认领」对调用方是两件完全不同的事。
            reason = str(getattr(source.kernel, "last_skip_reason", "") or "").strip()
            if reason:
                out["message"] = reason
                out["skipped_reason"] = reason
            else:
                out["message"] = "没有规则接受这个事件：检查事件类型与处理对象是否在规则配置范围内"
            out["matched"] = False
            return jsonify(out)
        return jsonify(out)

    @app.post("/v1/reload")
    def v1_reload():
        if source.owner_key and not _admin_or_owner(source.owner_key):
            return jsonify({"error": "bad key"}), 401
        try:
            source.kernel.reload_rules()
        except ValueError as e:
            return jsonify({"error": _actionable(str(e))}), 400
        return jsonify({"ok": True, "rules": list(source.kernel.rules.keys())})

    @app.post("/v1/answer")
    def v1_answer_post():
        body = request.get_json(silent=True) or {}
        card_id = str(body.get("card_id") or "")
        answer = str(body.get("answer") or "")
        if not card_id or answer == "":
            return jsonify({"error": "need card_id and answer"}), 400
        job = source.kernel.answer_card(card_id, answer, via=_requester())
        if job is None:
            # 选了否定选项：任务已收尾，这是成功而不是「卡片不存在」
            if getattr(source.kernel, "last_answer_closed", False):
                return jsonify({"ok": True, "closed": True,
                                "message": "已结束这个任务，不会再起一轮"})
            return jsonify({"error": "card not open"}), 404
        return jsonify({"ok": True, "job_id": job.id})

    @app.get("/v1/state")
    def v1_state():
        if source.owner_key and not _admin_or_owner(source.owner_key):
            return jsonify({"error": "bad key"}), 401
        return jsonify({"status": source.kernel.status(),
                        "open_cards": source.kernel.open_cards()})

    @app.get("/v1/answer")
    def v1_answer_get():
        card_id = _fix_mojibake(request.args.get("card", ""))
        choice = _fix_mojibake(request.args.get("choice", ""))
        if not card_id or choice == "":
            return jsonify({"error": "need card and choice"}), 400
        job = source.kernel.answer_card(card_id, choice, via=_requester())
        if job is None:
            if getattr(source.kernel, "last_answer_closed", False):
                return jsonify({"ok": True, "closed": True,
                                "message": "已结束这个任务，不会再起一轮"})
            return jsonify({"error": "card not open"}), 404
        return jsonify({"ok": True, "job_id": job.id})

    def _bearer_ok(key: str) -> bool:
        auth = request.headers.get("Authorization", "")
        got = auth[7:].strip() if auth.startswith("Bearer ") else ""
        return got == key

    def _admin_or_owner(owner: str) -> bool:
        """老配置用 hub.ownerKey 调 /v1/state、/v1/reload；主口令改成哈希后
        明文只剩生成时打印一次，所以这里也认「Guard 已确认的 admin 凭据」，
        比如本机 CLI 的 state/cli.key。"""
        if _bearer_ok(owner):
            return True
        auth = request.headers.get("Authorization", "")
        got = auth[7:].strip() if auth.startswith("Bearer ") else ""
        return bool(got) and guard.is_admin_key(got)

    @app.get("/api/mock/requests")
    def api_mock_requests():
        status, payload = _mock_proxy("GET", "/api/requests")
        return jsonify(payload), status

    @app.get("/api/mock/requests/<request_id>")
    def api_mock_request(request_id: str):
        status, payload = _mock_proxy("GET", f"/api/requests/{request_id}")
        return jsonify(payload), status

    @app.get("/api/mock/health")
    def api_mock_health():
        status, payload = _mock_proxy("GET", "/api/health")
        return jsonify(payload), status

    @app.post("/api/mock/requests/<request_id>/respond")
    def api_mock_respond(request_id: str):
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"ok": False, "error": "请求体应为 JSON 对象"}), 400
        status, payload = _mock_proxy(
            "POST", f"/api/requests/{request_id}/respond", body, timeout=6.0)
        return jsonify(payload), status

    from .goal_v3.web import bp as goal_v3_bp
    app.register_blueprint(goal_v3_bp)

    from .factory.web import bp as factory_bp
    app.register_blueprint(factory_bp)
    # 待你处理的工单要不要推到会话：起一个后台巡检线程（单实例保护在 hub 层已做）
    from .factory.web import start_attention_ticker
    start_attention_ticker(app)
    # 内网分享页 /s/<slug>：不挂 /factory，也不要求口令（见 security.SHARE_PREFIX）
    from .factory.web import share_bp
    app.register_blueprint(share_bp)

    return app
