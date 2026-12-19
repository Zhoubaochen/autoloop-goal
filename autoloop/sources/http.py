"""HTTP 事件入口（完整版）：常驻 hub 对外暴露的接口。

端点（均为 JSON，UTF-8）：
  GET  /              本地回复页：待拍板卡片列表 + 选项按钮/文本回答（浏览器打开）
  POST /v1/events   事件入口  Header: Authorization: Bearer <source key>
                     body: {"type":"github.issue.opened","object":"repo","data":{...}}
  POST /v1/answer   回答卡片  body: {"card_id":"...","answer":"选项或文本"}
  GET  /v1/answer   链接回答  ?card=...&choice=0  （飞书/钉钉消息里可点）
  POST /v1/reload   热重载规则（owner key；CLI add/rm 后自动调用）
  GET  /v1/state    只读状态  Header: Authorization: Bearer <owner key>
  GET  /v1/health   健康检查

安全：事件 body 里带 cwd/agent/access/skill 字段会被内核拒收（指令数据分离）。
"""

from __future__ import annotations

import html as _html_mod
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..ingress import Audit, RateGuard, check_event_fields, ip_allowed, parse_ips
from ..log import info, warn
from ..protocol import Event

# 请求体上限，跟 Flask 侧 MAX_CONTENT_LENGTH 一个口径
MAX_BODY = 1 << 20


def render_reply_page(kernel) -> str:
    """本地回复页：待拍板卡片 + 选项按钮 / 文本回答（标准库与 Flask 共用）。"""
    cards = kernel.open_cards()
    try:
        from .. import i18n as _i18n
        en = str(_i18n.get_language()).lower().startswith("en")
    except Exception:  # noqa: BLE001
        en = False
    title = "agent-autoloop · Waiting for your call" if en else "agent-autoloop · 待拍板"
    reply_label = "Reply" if en else "回复"

    def esc(s) -> str:
        return _html_mod.escape(str(s), quote=True)

    items = []
    if not cards:
        empty = ("No card is waiting for your call. All clear."
                 if en else "没有待拍板的卡片，一切正常。")
        items.append(
            '<div style="padding:14px;color:#52606d;background:#f8fafc;'
            'border:1px dashed #cbd5e1;border-radius:8px;">'
            + empty + '</div>')
    for c in cards:
        rows = [f'<div style="font-size:16px;font-weight:700;color:#1f2933;">'
                f'{esc(c.get("title"))}</div>']
        if c.get("text"):
            rows.append(f'<div style="margin-top:6px;color:#374151;'
                        f'white-space:pre-wrap;">{esc(c.get("text"))}</div>')
        cid = esc(c.get("id"))
        opts = c.get("options") or []
        btns = []
        for i, o in enumerate(opts):
            btns.append(
                f'<a href="/v1/answer?card={cid}&choice={i}" '
                f'data-choice="{i}" data-card="{cid}" '
                f'onclick="return answer(this)" '
                f'style="display:inline-block;margin:4px 8px 4px 0;padding:8px 16px;'
                f'background:#2563eb;color:#fff;border-radius:8px;text-decoration:none;'
                f'font-size:14px;">{esc(o)}</a>')
        # 有选项也留一个自由输入：选项只是常见答案，用户想写别的照样能发
        # 变量先算好再拼：f-string 里套同种引号在 Python 3.11 及更早是语法错误，
        # 现网 Windows 那台的 python 版本不能假定，别在这里踩坑
        ph = ("Or type another answer…" if opts else "Type your answer…") if en else ("或输入其它描述作为回复…" if opts else "输入回复内容…")
        w = 300 if opts else 240
        form = (
            f'<form action="/v1/answer" method="get" '
            f'style="display:inline-block;margin-top:8px;">'
            f'<input type="hidden" name="card" value="{cid}">'
            f'<input name="choice" placeholder="{ph}" '
            f'style="padding:7px 10px;border:1px solid #cbd5e1;border-radius:8px;'
            f'width:{w}px;">'
            f'<button type="submit" style="margin-left:6px;padding:8px 16px;'
            f'background:#2563eb;color:#fff;border:none;border-radius:8px;">{reply_label}</button>'
            f'</form>')
        if opts:
            btns.append('<div style="width:100%;margin-top:6px;font-size:12px;'
                        'color:#64748b;">' + ("None of these — just write it:" if en else "不在选项里就直接写：") + '</div>')
        btns.append(form)
        btns.append(
            f'<a href="/reply" style="margin:4px 8px 4px 0;padding:8px 16px;'
            f'background:#fff;color:#2563eb;border:1px solid #dbeafe;border-radius:8px;'
            f'text-decoration:none;font-size:14px;">{"Refresh" if en else "刷新"}</a>')
        rows.append(f'<div style="margin-top:10px;">{"".join(btns)}</div>')
        items.append(
            '<div style="background:#fff;border:1px solid #e2e8f0;border-radius:12px;'
            f'padding:14px 16px;margin-bottom:10px;">{"".join(rows)}</div>')

    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{title}</title><style>'
        'body{margin:0;font-family:-apple-system,"PingFang SC","Microsoft YaHei",'
        'sans-serif;background:#f1f5f9;color:#1f2933;}'
        '.wrap{max-width:640px;margin:0 auto;padding:16px;}'
        '</style></head><body><div class="wrap">'
        '<div style="display:flex;justify-content:space-between;align-items:center;'
        f'margin-bottom:12px;"><div style="font-size:20px;font-weight:700;">{title}</div>'
        '<a href="/reply" style="font-size:13px;color:#2563eb;text-decoration:none;">' + ("Refresh" if en else "刷新") + '</a></div>'
        + "".join(items) +
        '<script>'
        'function answer(el){'
        'fetch(el.getAttribute("href")).then(function(r){location.reload();});'
        'return false;}'
        '</script>'
        '</div></body></html>'
    )


class _Handler(BaseHTTPRequestHandler):
    # Server 头不再暴露具体版本（原样是 AgentAutoLoopPy/0.1 Python/3.12.11 这种）
    server_version = "agent-autoloop"
    sys_version = ""

    def log_message(self, fmt, *args):  # 静默默认访问日志
        pass

    # ---- helpers ----
    def _security_headers(self):
        """跟 Flask 那套一致的安全头（OWASP Secure Headers）。"""
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _json(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _html(self, page: str):
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _html_home(self, hub):
        return render_reply_page(hub.kernel)

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        if length > MAX_BODY:
            # 跟 Flask 的 MAX_CONTENT_LENGTH 一个口径：1 MB
            warn("http", "请求体过大，拒绝", bytes=length, path=self.path)
            self._json(413, {"ok": False, "error": "请求体超过 1 MB"})
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            warn("http", "请求体不是合法 JSON，按空对象处理",
                 path=self.path, bytes=length, error=str(e))
            return {}

    def _bearer(self) -> str:
        auth = self.headers.get("Authorization", "")
        return auth[7:].strip() if auth.startswith("Bearer ") else ""

    def _owner_ok(self) -> bool:
        hub = self.server.hub  # type: ignore[attr-defined]
        if not hub.owner_key:
            return True
        bearer = self._bearer()
        if bearer == hub.owner_key:
            return True
        # 主口令只存哈希，老配置里的 ownerKey 仍可用；本机 CLI 用 cli.key
        g = getattr(self.server, "guard", None)  # type: ignore[attr-defined]
        return bool(bearer) and g is not None and g.is_admin_key(bearer)

    # ---- routes ----
    def _guard(self):
        g = getattr(self.server, "guard", None)  # type: ignore[attr-defined]
        if g is None:
            return None
        from urllib.parse import parse_qs, urlparse
        parsed = urlparse(self.path)
        hub = getattr(self.server, "hub", None)  # type: ignore[attr-defined]
        https_only = False
        if hub is not None:
            try:
                https_only = bool((getattr(hub, "config", None).hub or {})
                                  .get("httpsOnly"))
            except Exception:
                https_only = False
        if https_only:
            proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
            from ..security import is_loopback
            via_proxy = proto == "https" and is_loopback(
                (self.client_address or ("",))[0])
            if not via_proxy:
                self._json(403, {"ok": False,
                                 "error": "hub.httpsOnly=true：请通过 HTTPS 访问"})
                return 403
        verdict = g.check(self.command, parsed.path, self.headers,
                          parse_qs(parsed.query))
        if verdict is None:
            return None
        code, why = verdict
        self._json(code, {"ok": False, "error": why})
        return code

    def do_POST(self):
        hub = self.server.hub  # type: ignore[attr-defined]
        if self._guard():
            return
        if self.path == "/v1/events":
            ip = (self.client_address or ("-",))[0]
            ok, why = hub.ingress(ip)
            if not ok:
                return self._json(429 if "频繁" in why else 403, {"error": why})
            key = self._bearer()
            if hub.source_key and key != hub.source_key \
                    and not (hub.owner_key and key == hub.owner_key):
                hub.audit.add(remote=ip, type="", object="", jobs=0,
                              rejected="凭据不对")
                return self._json(401, {"error": "bad key"})
            body = self._read_body()
            if not body.get("type"):
                hub.audit.add(remote=ip, type="", object="", jobs=0, rejected="缺 type")
                return self._json(400, {"error": "missing type"})
            why = check_event_fields(body.get("type"), body.get("object"))
            if why:
                hub.audit.add(remote=ip, type=str(body.get("type") or ""),
                              object=str(body.get("object") or ""), jobs=0,
                              rejected=why)
                return self._json(400, {"error": why})
            try:
                ev = Event.from_dict({**body, "source": "http"})
            except ValueError as e:
                hub.audit.add(remote=ip, type=str(body.get("type") or ""),
                              object=str(body.get("object") or ""), jobs=0,
                              rejected=str(e))
                return self._json(400, {"error": str(e)})
            by = ("sourceKey" if key == hub.source_key and key
                  else ("管理员" if hub.owner_key and key == hub.owner_key else ""))
            made = hub.kernel.ingest_event(ev, source="http",
                                          via={"ip": ip, "by": by})
            hub.audit.add(remote=ip, type=ev.type, object=ev.object,
                          jobs=made, event_id=ev.id, by=by)
            out = {"ok": True, "jobs": made, "event_id": ev.id}
            if not made:
                out["matched"] = False
                out["message"] = "没有规则接受这个事件：检查事件类型与处理对象是否在规则配置范围内"
                return self._json(200, out)
            return self._json(200, out)

        if self.path == "/v1/answer":
            body = self._read_body()
            card_id = body.get("card_id", "")
            answer = body.get("answer", "")
            if not card_id or answer == "":
                return self._json(400, {"error": "need card_id and answer"})
            job = hub.kernel.answer_card(card_id, answer)
            if job is None:
                return self._json(404, {"error": "card not open"})
            return self._json(200, {"ok": True, "job_id": job.id})

        if self.path == "/v1/reload":
            if not self._owner_ok():
                return self._json(401, {"error": "bad key"})
            try:
                hub.kernel.reload_rules()
                return self._json(200, {"ok": True, "rules": list(hub.kernel.rules.keys())})
            except ValueError as e:
                return self._json(400, {"error": str(e)})

        return self._json(404, {"error": "not found"})

    def do_GET(self):
        hub = self.server.hub  # type: ignore[attr-defined]
        if self._guard():
            return
        from urllib.parse import parse_qs, urlparse
        parsed = urlparse(self.path)
        if parsed.path in ("/", "", "/reply"):
            return self._html(self._html_home(hub))
        if parsed.path == "/v1/health":
            return self._json(200, {"ok": True})
        if parsed.path == "/v1/answer":
            q = parse_qs(parsed.query)
            card_id = (q.get("card") or [""])[0]
            choice = (q.get("choice") or [""])[0]
            if not card_id or choice == "":
                return self._json(400, {"error": "need card and choice"})
            job = hub.kernel.answer_card(card_id, choice)
            if job is None:
                return self._json(404, {"error": "card not open"})
            return self._json(200, {"ok": True, "job_id": job.id})
        if parsed.path == "/v1/state":
            if not self._owner_ok():
                return self._json(401, {"error": "bad key"})
            return self._json(200, {
                "status": hub.kernel.status(),
                "open_cards": hub.kernel.open_cards(),
            })
        return self._json(404, {"error": "not found"})


def _live_tokens() -> list:
    """运行时令牌表（页面新建/失效即时生效），Guard 每次判定都现读。"""
    try:
        from ..config import home_dir
        from .. import tokens as token_store
        return token_store.valid(home_dir())
    except Exception:
        return []


def _ever_tokens() -> bool:
    """发过令牌没有（失效/过期也算），用来守住「令牌全失效也不退回免登录」。"""
    try:
        from ..config import home_dir
        from .. import tokens as token_store
        return token_store.ever(home_dir())
    except Exception:
        return False


class HttpSource:
    """HTTP 服务：优先 Flask Web 端（管理页面 + API，webapp.py）；
    没装 flask 时回退标准库实现（仅 /v1/* API，无管理页面）。"""

    def __init__(self, kernel, config, spec=None):
        self.kernel = kernel
        self.config = config
        spec = spec or {}
        hub_cfg = config.hub or {}
        self.host = str(spec.get("host") or hub_cfg.get("host") or "127.0.0.1")
        self.port = int(spec.get("port") or hub_cfg.get("port") or 4177)
        self.source_key = str(spec.get("sourceKey") or hub_cfg.get("sourceKey") or "")
        # 推模式的安全垫：来源 IP 白名单（空 = 不限）+ 每分钟上限 + 投递台账
        self.allow_ips = parse_ips(spec.get("allowIps") or hub_cfg.get("allowIps"))
        self.rate = RateGuard(int(spec.get("ratePerMin")
                                  or hub_cfg.get("ratePerMin") or 120))
        self.audit = Audit()
        self.owner_key = str(spec.get("ownerKey") or hub_cfg.get("ownerKey") or "")
        self.access_token_hash = str(spec.get("accessTokenHash")
                                     or hub_cfg.get("accessTokenHash") or "")
        # 给同机 CLI 用的凭据（state/cli.key，0600），启动时现生成
        self.cli_key = ""
        # 是否要求口令（hub.requireAuth），系统参数页可以当场改，不用重启
        self.require_auth = bool(getattr(config, "require_auth", True))
        self.backend = ""
        self._server = None
        self._thread: threading.Thread | None = None

    def _spawn(self, server):
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever,
                                        daemon=True, name="http-source")
        self._thread.start()

    def ingress(self, ip: str) -> tuple[bool, str]:
        """来源准入：返回 (能不能接, 不能接的原因)。被拒也记进台账。"""
        if not ip_allowed(ip, self.allow_ips):
            self.audit.add(remote=ip, type="", object="", jobs=0,
                           rejected="来源 IP 不在白名单")
            return False, "来源 IP 不在白名单"
        if not self.rate.allow(ip):
            self.audit.add(remote=ip, type="", object="", jobs=0,
                           rejected="超过每分钟上限")
            return False, "投递太频繁，超过每分钟上限"
        return True, ""

    def _make_cli_key(self):
        """给同机 CLI 用的凭据：写在 state/cli.key（0600），每次启动现生成。

        config.json 里不再有明文主口令，CLI 又要调 hub 的写接口，所以给它一条
        本机文件凭据；它不是对外口令，停止服务时一并删掉。
        """
        from ..config import home_dir
        from ..security import gen_token
        d = home_dir() / "state"
        try:
            d.mkdir(parents=True, exist_ok=True)
            f = d / "cli.key"
            f.write_text(gen_token(), encoding="utf-8")
            try:
                os.chmod(f, 0o600)
            except OSError:
                pass
            self.cli_key = f.read_text(encoding="utf-8").strip()
        except OSError:
            self.cli_key = ""

    def start(self):
        # 对外监听又没有口令 = 把「让 Agent 执行提示词」的入口摆在网上，宁可不启动
        problem = self._guard_startup()
        if problem:
            warn("http", "HTTP 源拒绝启动：不安全", reason=problem)
            raise ValueError(problem)
        self._make_cli_key()
        try:
            from ..config import harden_files
            changed = harden_files()
            if changed:
                info("http", "已把敏感文件权限收紧到 600", files=", ".join(changed))
        except Exception as e:  # pragma: no cover - 权限改不动不影响启动
            warn("http", "收紧文件权限失败", error=str(e))
        n_tokens = len(_live_tokens())
        has_any = bool(self.access_token_hash) or n_tokens > 0 or _ever_tokens()
        auth = "token" if has_any else "off（本机回环，免登录）"
        if not self.access_token_hash and n_tokens:
            auth = f"token（{n_tokens} 个访问令牌）"
        from ..security import is_loopback
        if is_loopback(self.host) and not (self.require_auth and has_any):
            auth = "off（系统参数里关了鉴权，仅本机回环可用）"
        try:
            import flask  # noqa: F401
            from werkzeug.serving import WSGIRequestHandler, make_server
            from ..webapp import create_app
        except ImportError:
            info("http", "未安装 flask，回退标准库 HTTP（无管理页面）")
            self._start_stdlib()
            info("http", "管理台访问控制", auth=auth,
                 listen=f"{self.host}:{self.port}")
            return
        app = create_app(self)

        class _QuietHandler(WSGIRequestHandler):
            # 不回 Werkzeug / Python 的精确版本号（审计项：Server 头信息暴露）
            server_version = "agent-autoloop"
            sys_version = ""

            def version_string(self) -> str:
                return "agent-autoloop"

        self._spawn(make_server(self.host, self.port, app, threaded=True,
                                request_handler=_QuietHandler))
        self.backend = "flask"
        info("http", "管理台访问控制", auth=auth, listen=f"{self.host}:{self.port}")

    def _guard_startup(self):
        from ..security import Guard
        g = Guard(self.host, self.port, self.access_token_hash, (), _live_tokens,
                  require_auth=self.require_auth, local_key=self.cli_key,
                  token_ever_provider=_ever_tokens)
        return g.startup_problem()

    def _start_stdlib(self):
        from ..security import Guard
        handler = type("HubHandler", (_Handler,), {})
        server = ThreadingHTTPServer((self.host, self.port), handler)
        server.hub = self  # type: ignore[attr-defined]
        server.guard = Guard(self.host, self.port, self.access_token_hash,  # type: ignore[attr-defined]
                             (), _live_tokens, require_auth=self.require_auth,
                             local_key=self.cli_key,
                             token_ever_provider=_ever_tokens)
        self._spawn(server)
        self.backend = "stdlib"

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        # CLI 凭据只在服务运行时有意义，停了就删
        try:
            from ..config import home_dir
            (home_dir() / "state" / "cli.key").unlink()
        except OSError:
            pass

    def url(self) -> str:
        """给人点开的地址：绑定通配地址时换成回环。

        `hub.host: 0.0.0.0` 只是「谁来连都行」，它不是一个能访问的地址：
        浏览器打不开、通知卡片点开还会因为不是回环被要求重新认证。
        """
        host = (self.host or "").strip()
        if host in ("0.0.0.0", "::", "[::]", "*"):
            host = "127.0.0.1"
        return f"http://{host}:{self.port}"
