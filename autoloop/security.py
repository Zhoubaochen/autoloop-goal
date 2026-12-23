"""管理台访问控制：不让陌生人直接连上 web 就能用。

为什么要有这层：管理页能建规则、改参数、停任务，而规则跑起来就是让 Agent
执行一段提示词——没有访问控制的 4177 端口，等于把「在本机执行命令」的入口
摆到网上。三条线缺一条都有洞：

1. 绑定：`hub.listen` 不是回环地址时必须配主口令（`hub.accessTokenHash`），否则 HTTP
   源直接拒绝启动（宁可管理页不开，也不在局域网上裸奔）。
2. 身份：token 支持 `Authorization: Bearer`、`?token=`（首次进页面）和 Cookie
   `al_token`（登录后）。监听回环且没配 token 时本机免登录，保持单机体验。
3. 来源：Host 必须是指向本机的 IP 字面量或显式配置的域名（挡 DNS rebinding）；
   写操作必须同源（挡 CSRF）；`GET /v1/answer` 这种「GET 也能改状态」的接口
   单独收口，同样要求同源。
"""

from __future__ import annotations

import hmac
import ipaddress
import secrets
import threading
from urllib.parse import urlsplit

from .authkey import verify_token

# 社区版只有两种身份：主口令 = admin；令牌表里的临时令牌 = guest。
ROLE_LABELS = {"admin": "管理员", "guest": "访客"}

# 老版本把口令本体放在这个 Cookie 里；现在只用来「清掉它」，不再写入
COOKIE = "al_token"
# 现在 Cookie 里放的是服务端会话的 sid（见 sessions.py），不是口令
SID_COOKIE = "al_sid"
WHICH_METHODS = ("POST", "PUT", "PATCH", "DELETE")

# 口令校验一次 pbkdf2 要 20～120ms，未认证的人换个串就能让服务端算一次。
# 并发闸限制同时计算的数量，排队太久直接判不认，避免被打满 CPU。
_PBKDF2_SLOTS = threading.Semaphore(2)
_PBKDF2_WAIT = 0.8
# 不校验身份也不校验来源的路径：健康检查给监控用，登录入口本身
# 完全不校验口令的路径：登录页本身、图标。
# 健康检查不在这里——设了口令以后 /v1/health 也要口令，否则它就是个公开探测入口。
OPEN_PATHS = ("/login", "/favicon.ico")
# 内网分享页：/s/<slug>，只读。链接里那串 slug 是随机的，猜不到就等于钥匙；
# 收链接的同事不该再去申请口令，所以这一层免认证，但只放 GET/HEAD。
SHARE_PREFIX = "/s/"
# 跨服务频道接口：别的机器拿着频道邀请码来访问，口令管不到它，凭据是 code
FED_PREFIX = "/factory/api/fed/"
# 邀请链接落地页：谁的浏览器点开都只是「把这串给对面粘上」，不含频道内容
FED_LANDING = "/factory/fed"


def is_loopback(host: str) -> bool:
    h = (host or "").strip().lower()
    if not h:
        return False
    if h in ("localhost", "::1", "[::1]"):
        return True
    return h.startswith("127.")


def gen_token() -> str:
    """给「配好了要对外监听但还没 token」的人一个现成口令。"""
    return secrets.token_urlsafe(24)


def gate_pbkdf2() -> bool:
    """抢一个 pbkdf2 计算名额；抢不到（被刷）就当这个串不认。"""
    return _PBKDF2_SLOTS.acquire(timeout=_PBKDF2_WAIT)


def ungated_pbkdf2() -> None:
    try:
        _PBKDF2_SLOTS.release()
    except ValueError:
        pass


def _verify(got: str, stored: str) -> bool:
    """带并发闸的 verify_token：算不动了返回 False（宁可疑也不拖垮服务）。"""
    if not gate_pbkdf2():
        return False
    try:
        return verify_token(got, stored)
    finally:
        ungated_pbkdf2()


def _same_text(a: str, b: str) -> bool:
    """恒定时间比较两个字符串。

    不能用 `hmac.compare_digest(a, b)` 直接比 str：它只接受 ASCII，
    访客在登录页输中文/emoji（最常见的就是随手敲一串汉字）时会抛
    `TypeError: comparing strings with non-ASCII characters is not supported`，
    本该回 401「口令不对」的地方变成 500。比较前统一编码成 bytes。
    """
    try:
        return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))
    except Exception:
        return False


def _under(base: str, prefix: str) -> bool:
    """前缀白名单里的「属于」判断，必须带路径边界。

    只写 startswith 会把 `/api/jobs` 顺带放开 `/api/jobs-private`（以后新增路由就漏了）。
    """
    if not prefix:
        return False
    if base == prefix:
        return True
    return base.startswith(prefix.rstrip("/") + "/")


def _host_name(raw: str) -> str:
    """从 Host / URL 里取主机名，忽略端口；IPv6 保留方括号写法。"""
    raw = (raw or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[: end + 1] if end >= 0 else raw
    if raw.count(":") == 1:
        return raw.split(":", 1)[0]
    return raw


def _is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name.strip("[]"))
        return True
    except ValueError:
        return False


class Guard:
    """一次请求的安全判定，Flask 与标准库两套实现都调用同一个 Guard。

    `token_hash` 是 config.json 里的主口令哈希（`hub.accessTokenHash`，改了要重启），
    明文口令不落盘，只在这里做一次 pbkdf2 校验并缓存结果；`token_provider` 是运行时
    令牌表（页面新建/失效即时生效），每次请求现读，避免拿着过期快照判权限。
    `local_key` 是 hub 写在本机的 `state/cli.key`（0600），给同机的 CLI 用，
    不是给外部调用者的口令。
    """

    def __init__(self, bind_host: str, port: int, token_hash: str = "",
                 extra_hosts: tuple[str, ...] = (), token_provider=None,
                 require_auth: bool = True, local_key: str = "",
                 token_ever_provider=None, session_reader=None,
                 source_key: str = "", usage_recorder=None):
        self.bind = (bind_host or "").strip().lower()
        self.port = int(port or 0)
        self.token_hash = (token_hash or "").strip()
        self.local_key = (local_key or "").strip()
        self.provider = token_provider
        self.ever_provider = token_ever_provider
        # 临时令牌校验通过时回调 webapp，记最近使用时间 / 来源 IP / 次数
        self.usage_recorder = usage_recorder
        # sid -> 会话记录（sessions.SessionStore.get），由 webapp 注入
        self.session_reader = session_reader
        # 外部事件入口（/v1/events）专用的 sourceKey：只对那一条路径算有效凭据，
        # 不能拿它换管理页权限（它是给外部系统配的，泄露面比主口令大）
        self.source_key = (source_key or "").strip()
        self.loopback = is_loopback(self.bind)
        self.extra = {str(h).strip().lower() for h in extra_hosts if str(h).strip()}
        # 「是否要求口令」既能来自 config.json 的 hub.requireAuth，也能在系统参数页
        # 当场改（改的是这个属性，不用重启）
        self.require_auth = bool(require_auth)
        # 口令校验一次要几十毫秒，同机反复请求（尤其 /v1/*）不能每次都算：
        # 验过一次就记下来（admin / guest / 不认），口令或令牌表变了就清空
        self._verified: dict[str, str] = {}
        self._verified_tid: dict[str, str] = {}
        self._temp_sig = ""

    def set_require_auth(self, value: bool) -> None:
        self.require_auth = bool(value)

    def set_token_hash(self, value: str) -> None:
        """运行时换了主口令（页面里生成新的），哈希与缓存一起换掉。"""
        self.token_hash = (value or "").strip()
        self._verified.clear()
        self._verified_tid.clear()

    def set_local_key(self, value: str) -> None:
        self.local_key = (value or "").strip()

    def temp_records(self) -> list[dict]:
        """令牌表里的临时令牌（哈希 + 前 8 位提示，不含明文）。"""
        if self.provider is None:
            return []
        try:
            items = self.provider() or []
        except Exception:
            return []
        return [dict(it) for it in items if isinstance(it, dict) and it.get("tokenHash")]

    def has_token(self) -> bool:
        """配没配口令（主口令哈希，或至少一个临时令牌）。

        另加一条：**发过令牌就算配过口令**（`ever_provider`）。令牌全部失效/过期时
        如果这里返回 False，回环监听下就退回本机免登录——那等于一键失效把门敞开。
        """
        if self.token_hash or self.temp_records():
            return True
        if self.ever_provider is None:
            return False
        try:
            return bool(self.ever_provider())
        except Exception:
            return False

    def role_of(self, got: str) -> str:
        """这个明文串对应的角色：admin / guest / ""。

        主口令和临时令牌都只存哈希，所以每个没见过的串要算一次 pbkdf2
        （几十毫秒），结果按明文缓存；令牌表变了就把缓存整个作废。
        """
        got = (got or "").strip()
        if not got:
            return ""
        recs = self.temp_records()
        sig = "|".join(str(r.get("tokenHash") or "") + ":" + str(r.get("role") or "")
                       for r in recs)
        if sig != self._temp_sig:
            self._temp_sig = sig
            self._verified.clear()
            self._verified_tid.clear()
        cached = self._verified.get(got)
        if cached is not None:
            self._record_use(self._verified_tid.get(got))
            return cached
        role = ""
        matched_id = ""
        if self.local_key and _same_text(got, self.local_key):
            role = "admin"
        elif self.token_hash and _verify(got, self.token_hash):
            role = "admin"
        else:
            for rec in recs:
                hint = str(rec.get("tokenHint") or "")
                if hint and not got.startswith(hint):
                    continue
                if _verify(got, str(rec.get("tokenHash") or "")):
                    role = "guest"
                    matched_id = str(rec.get("id") or "")
                    break
        if len(self._verified) > 64:
            self._verified.clear()
            self._verified_tid.clear()
        self._verified[got] = role
        if matched_id:
            self._verified_tid[got] = matched_id
            self._record_use(matched_id)
        return role

    def _record_use(self, token_id: str) -> None:
        """令牌使用回调不能影响鉴权：记失败最多丢统计，不能让请求 500。"""
        if not token_id or self.usage_recorder is None:
            return
        try:
            self.usage_recorder(str(token_id))
        except Exception:
            pass

    def is_admin_key(self, got: str) -> bool:
        """这个明文串是不是主口令（或本机 CLI 密钥）。"""
        return self.role_of(got) == "admin"

    def is_temp_key(self, got: str) -> bool:
        """是不是令牌表里某个还生效的临时令牌。"""
        return self.role_of(got) == "guest"

    @property
    def auth_required(self) -> bool:
        """对外监听永远要求口令（令牌全失效时宁可锁死，也不退回免登录）；
        回环监听看 hub.requireAuth：开着且有口令才要求，关掉就本机免登录。

        注意「开着但一个口令都没有」时仍然免登录——否则第一下就把自己锁在门外。
        页面在打开开关时会保证有一个主口令。
        """
        if not self.loopback:
            return True
        return bool(self.require_auth) and self.has_token()

    # ---- 0) 本机就是本机：回环来的请求不问口令 ----
    def is_local_client(self, remote: str, headers) -> bool:
        """这次请求是不是「就在这台机器的浏览器上打开的」。

        判定看两件事：来源地址是回环（127.0.0.1 / ::1），且 Host 也是回环或
        localhost。后者是必要的：挡 DNS rebinding，别让一个解析到 127.0.0.1 的
        外站域名混成本机。

        为什么按请求判而不是按监听地址判：`hub.host` 常常是 0.0.0.0（好让同事从
        内网访问），那时整站都得要口令。但坐在本机前面的人不该被自己家的口令拦
        一次，所以本机这一步单独放行，内网其他人照旧要口令。
        """
        ip = (remote or "").strip()
        if ip.lower().startswith("::ffff:"):
            ip = ip[7:]
        if not is_loopback(ip):
            return False
        return is_loopback(_host_name(headers.get("Host", "")))

    # ---- 1) Host：挡 DNS rebinding ----
    def host_ok(self, host_header: str) -> bool:
        """IP 字面量和 localhost 一律放行（它们骗不到浏览器）；域名必须是显式配置的
        或正好是绑定地址，否则可能是一个解析到 127.0.0.1 的恶意域名。"""
        name = _host_name(host_header)
        if not name:
            return False
        if _is_ip(name) or name == "localhost":
            return True
        return name in self.extra or name == self.bind.strip("[]")

    # ---- 2) 来源：挡 CSRF ----
    def origin_ok(self, headers) -> bool:
        """写操作必须来自本站（同源），不是「Origin 是 IP 就放过」。

        原来只判断 `_is_ip(name)`，等于把「攻击者架在公网 IP 上的页面」当成自己人
        （审计实测：`Origin: http://93.184.216.34/` 的写请求 200 放行）。正确做法是
        比对 Origin / Referer 的主机名与本次请求的 Host 是否同一个站：同一 Host、
        `hub.publicUrl` 里配的域名、或 回环 ↔ localhost 互认。
        """
        site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site in ("cross-site", "same-site"):
            return False
        if site == "same-origin":
            # 浏览器自己判定同源（这个头 JS 改不了）。此时 Origin 可能是 "null"
            # ——沙箱化的页面、自动化合成提交都会这样，不必拿 Origin 再卡一遍。
            return True
        host = _host_name(headers.get("Host", ""))
        for key in ("Origin", "Referer"):
            url = (headers.get(key) or "").strip()
            if not url:
                continue
            try:
                name = (urlsplit(url).hostname or "").strip().lower()
            except ValueError:
                return False
            if not name:
                return False  # Origin: null（沙箱/跨源重定向）
            if name == host:
                continue
            if name in self.extra:
                continue
            if name == self.bind.strip("[]"):
                continue
            # 本机页面可能从 localhost 打开而 Host 是 127.0.0.1，这两者互认
            if is_loopback(name) and is_loopback(host):
                continue
            return False
        return True

    # ---- 3) 身份 ----
    def cookie_value(self, headers, name: str) -> str:
        for part in (headers.get("Cookie", "") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v.strip()
        return ""

    def sid_from(self, headers) -> str:
        return self.cookie_value(headers, SID_COOKIE)

    def session_role(self, sid: str) -> str:
        """这张会话票对应的角色；绑定的凭据已经失效时返回空（票当场作废）。"""
        if not sid or self.session_reader is None:
            return ""
        try:
            rec = self.session_reader(sid)
        except Exception:
            return ""
        if not rec:
            return ""
        role = str(rec.get("role") or "")
        if role not in ("admin", "guest"):
            return ""
        th = str(rec.get("tokenHash") or "")
        if role == "admin":
            # 主口令换过了，老会话不该继续有效
            if th == "local-key":
                if not self.local_key:
                    return ""
            elif th and th != self.token_hash:
                return ""
        else:
            # 令牌被置失效 / 过期，绑在上面的会话立即失效（不用等 7 天）
            if th and not any(r.get("tokenHash") == th for r in self.temp_records()):
                return ""
        return role

    def role_from_request(self, headers, query=None, remote: str = "") -> str:
        """一次请求是谁：优先会话票（Cookie 里只有 sid），其次口令。

        口令那路是给 CLI / 脚本用的（`Authorization: Bearer`、`?token=`），
        浏览器走会话票，这样 Cookie 里不再躺着一个能直接 curl 的口令。

        本机回环来的请求直接算管理员：自己家的机器不该跟自己要口令。
        **但带了凭据就按凭据算**——在本机打开一张访客令牌，还是访客，
        不能因为「这台机器的 IP 是本机」就把访客升成管理员。
        """
        if not self.auth_required:
            return "admin"
        role = self.session_role(self.sid_from(headers))
        if role:
            return role
        role = self.role_of(self.token_from(headers, query))
        if role:
            return role
        return "admin" if self.is_local_client(remote, headers) else "none"

    def token_from(self, headers, query=None) -> str:
        auth = headers.get("Authorization", "") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        for part in (headers.get("Cookie", "") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v.strip()
        if query is not None:
            try:
                return (query.get("token") or "").strip()
            except Exception:
                return ""
        return ""

    def matches(self, got: str) -> bool:
        """给了口令串，判断它是不是任意一个有效口令（主口令或令牌表里的）。"""
        return bool(self.role_of(got))

    def matched_hash(self, got: str) -> str:
        """这个明文串匹配到的凭据哈希，用来把会话绑到具体凭据上。

        凭据失效（换主口令 / 置失效令牌）时，绑在上面的会话在下一次请求就作废。
        """
        got = (got or "").strip()
        if not got:
            return ""
        if self.local_key and _same_text(got, self.local_key):
            return "local-key"
        if self.token_hash and _verify(got, self.token_hash):
            return self.token_hash
        for rec in self.temp_records():
            hint = str(rec.get("tokenHint") or "")
            if hint and not got.startswith(hint):
                continue
            if _verify(got, str(rec.get("tokenHash") or "")):
                return str(rec.get("tokenHash") or "")
        return ""

    def token_ok(self, headers, query=None) -> bool:
        if not self.auth_required:
            return True
        return self.matches(self.token_from(headers, query))

    def identity(self, headers, query=None, remote: str = "") -> str:
        """这个请求是谁：admin（主口令 / 本机免登录）/ guest（临时令牌）/ none。

        admin 能改参数、发令牌、建/停任务；guest 只能看和回答拍板。
        """
        return self.role_from_request(headers, query, remote)

    # ---- 总判定 ----
    def check(self, method: str, path: str, headers, query=None, remote: str = ""):
        """放行返回 None；否则返回 (状态码, 给人看的原因)。"""
        if not self.host_ok(headers.get("Host", "")):
            return 403, "Host 不在白名单：可能是 DNS rebinding，或反代没配 hub.publicUrl"
        base = (path or "").split("?", 1)[0]
        # 写操作必须同源——这一条**放在 OPEN_PATHS 之前**：登录页也要挡登录 CSRF
        if (method.upper() in WHICH_METHODS or base == "/v1/answer") \
                and not self.origin_ok(headers):
            return 403, "跨站请求被挡：写操作必须来自本页"
        # 本机回环：不问口令。同源那条仍然要先过，否则别人站上的脚本能借本机身份动手
        if self.is_local_client(remote, headers):
            return None
        if base in OPEN_PATHS:
            return None
        # 内网分享页：给同事看的只读页，靠不可猜的 slug 当钥匙。
        # 只放 GET/HEAD，写操作仍然要口令；slug 撤销后这里只会拿到 404。
        if base.startswith(SHARE_PREFIX) and method.upper() in ("GET", "HEAD"):
            return None
        # 跨服务频道：别的机器拿着频道邀请码来投递/拉取，不走口令。
        # 这里必须放行，否则对面永远 401；真正的凭据是端点里校验的 code，
        # 它只对「那一个频道 + 那一个 bot 名字」有效，撤了立刻失效。
        if base.startswith(FED_PREFIX):
            return None
        # 邀请链接点开来只是一句话，不含频道内容，谁点都不用口令
        if base == FED_LANDING and method.upper() in ("GET", "HEAD"):
            return None
        # 本机免登录（回环且没设口令）时健康检查也公开，监控照常用；
        # 一旦设了口令，它和别的接口一样要带口令。
        if base == "/v1/health" and not self.auth_required:
            return None
        # 会话票（Cookie 里只有 sid）优先：有票就不必再算 pbkdf2
        if self.session_role(self.sid_from(headers)):
            return None
        if self.token_ok(headers, query):
            return None
        # 外部系统只能用 sourceKey 投事件：这条路只开 /v1/events，不给管理权限
        if base == "/v1/events" and self.source_key and \
                _same_text(self.token_from(headers, query), self.source_key):
            return None
        return 401, "需要访问口令（页面登录，或用主口令 / 访问令牌；外部系统用 sourceKey 投 /v1/events）"

    # ---- 启动期自检 ----
    def startup_problem(self):
        """不能安全启动时返回原因；能启动返回 None。"""
        if self.loopback:
            return None
        if self.has_token() and self.require_auth:
            return None
        if self.has_token():
            return ("监听地址 %s 不是本机回环，但配置里 hub.requireAuth=false："
                    "等于把管理页（建规则、停任务、回答卡片）交给整个网络。"
                    "请把 hub.requireAuth 改回 true 再启动" % (self.bind or "?"))
        return ("监听地址 %s 不是本机回环，但没有任何有效口令："
                "任何能连到这个端口的人都能建规则、停任务、回答卡片。"
                "请先跑 python -m autoloop key token 生成口令"
                "（明文只打印一次，config.json 里只存 hub.accessTokenHash）" % (self.bind or "?"))


def safe_next(target: str) -> str:
    """登录后跳回的地址只允许站内相对路径，防 open redirect。"""
    t = (target or "").strip()
    if not t.startswith("/") or t.startswith("//"):
        return "/"
    if "\\" in t or "\r" in t or "\n" in t:
        return "/"
    return t


# guest 只能看的页面；其余页面（系统参数、访问令牌）只给 admin
GUEST_PAGES = ("/", "/reply")
# guest 可以调的只读 / 参与类接口；白名单之外一律 403
GUEST_GET_PREFIXES = ("/api/state", "/api/dashboard", "/api/jobs", "/api/rules",
                      "/api/agent-ops", "/api/whoami", "/api/about")
GUEST_POST_PATHS = ("/api/answer", "/api/rating", "/api/prompt/optimize")
# /v1/* 里临时令牌能碰的只有这几个：探活、看状态、回答拍板。
# 事件写入和热重载是「让 Agent 跑起来」的入口，必须主口令。
# 临时令牌能碰的 /v1/*：探活、看状态、回答拍板，以及**投事件**（0.6.7 起）。
# 投事件给一张专门签的临时令牌，比把主口令发给外部系统安全：能单独吊销、能设到期。
GUEST_V1_PREFIXES = ("/v1/health", "/v1/state", "/v1/answer", "/v1/events")
# 挂在只读前缀下、但实际是「把整份规则落成文件」的动作：导出备份只给 admin
ADMIN_ONLY_PATHS = ("/api/rules/export",)
# 独立后台与备份接口：只有 admin
ADMIN_PREFIXES = ("/admin", "/api/admin")


def _norm(path: str) -> str:
    """合并多余斜杠、去掉尾斜杠，免得绕开前缀白名单。"""
    p = (path or "").split("?", 1)[0]
    while "//" in p:
        p = p.replace("//", "/")
    if len(p) > 1:
        p = p.rstrip("/")
    return p


def admin_only(method: str, path: str) -> bool:
    """这个请求是不是只有 admin 能做。默认从严：写了就是 admin 的事。"""
    base = _norm(path)
    method = (method or "").upper()
    if base in ("/login", "/favicon.ico", "/logout"):
        return False  # 登录/登出本身不分角色，否则临时令牌连门都进不来
    if base in ADMIN_ONLY_PATHS:
        return True
    if any(_under(base, p) for p in ADMIN_PREFIXES):
        return True
    if base.endswith("/response.txt"):
        return True     # Agent 原始响应可能含密钥/内部信息，只给管理员下载
    if _under(base, "/api/rules/export"):
        return True  # 兜底：/api/rules/export/xxx 这类派生路径同样只给 admin
    if base.startswith("/v1/"):
        return not any(_under(base, p) for p in GUEST_V1_PREFIXES)
    if method == "GET":
        # 页面：只有 / 和 /reply 对 guest 开放
        if base in GUEST_PAGES:
            return False
        if base.startswith("/api/"):
            return not any(_under(base, p) for p in GUEST_GET_PREFIXES)
        return False
    # 写操作：只有回答卡片对 guest 开放
    return not (base in GUEST_POST_PATHS)


def role_allows(role: str, method: str, path: str) -> bool:
    """社区版权限：admin 全放；guest 只读，系统接口仍只有 admin。"""
    role = str(role or "").strip().lower()
    method = (method or "").upper()
    base = _norm(path)
    if role == "admin":
        return True
    if role == "guest":
        return not admin_only(method, base)
    return False


def role_label(role: str) -> str:
    return ROLE_LABELS.get(str(role or "").strip().lower(), str(role or ""))
