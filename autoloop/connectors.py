"""连接器内核：只管「怎么接」，不管「接的是谁」。

具体某个系统（Gitee / SQLite / CNB / WPS / Confluence / 你自己的内部系统）
的代码不在这里，而是每个类型一个目录：

    <连接器目录>/<类型>/connector.py

程序启动（以及每次用到时）扫这些目录，把 connector.py 当插件加载。所以：

* 加一个连接器 = 新建一个目录、写一个 connector.py，主程序一行不动；
* 想改现有连接器 = 在用户目录里放一个同名目录覆盖内置的那份；
* 主程序升级只覆盖内置目录，你自己的目录不会被改动。

目录从哪来（按顺序扫描，后面的覆盖前面的同名类型）：

1. 程序自带：<程序目录>/connectors（随版本升级，别往里放自己的东西）
2. config.json 的 "connectorDirs"（字符串或数组，绝对路径）
3. 环境变量 AUTOLOOP_CONNECTOR_DIRS（按系统路径分隔符拆）
4. 默认用户目录：<数据目录>/connector-plugins

本文件剩下的部分：连接器实例的配置存储（<home>/connectors/<id>/connector.json）、
引用（Ref）格式、缓存与限速、探测/检索/引用/正文四个入口。

Ref 统一长这样：

    {"ref": "gitee:i:IL4HO7", "connector": "gitee", "kind": "i", "key": "IL4HO7",
     "label": "...", "desc": "...", "url": "...", "params": {...}}

一期只读：探活、检索、按 key 取单条。写操作不进这里。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Mapping
from concurrent import futures
from pathlib import Path

from . import __version__ as CORE_VERSION
from .config import home_dir, load_json

TIMEOUT = 30.0            # 内网 wiki / 大仓库的接口经常十几秒才回，12 秒太紧
RETRIES = 2               # 429/5xx 与瞬时网络错误最多再试两次
RETRY_STATUS = (429, 500, 502, 503, 504)
RETRY_MAX_WAIT = 5.0      # Retry-After 再大也不等这么久，界面不能卡死

# 随程序发布的连接器目录（升级时会整体覆盖，别往里放自己的连接器）
BUILTIN_DIR = Path(__file__).resolve().parent.parent / "connectors"
DEFAULT_USER_DIRNAME = "connector-plugins"     # <home>/connector-plugins


class ConnectorError(Exception):
    """带机器码的错误：界面拿 code 决定怎么说，拿 hint 说下一步。"""

    def __init__(self, code: str, message: str, hint: str = "", status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.status = status

    def as_dict(self) -> dict:
        return {"ok": False, "error": self.code, "message": self.message,
                "hint": self.hint}


# ---------------------------------------------------------------- 缓存与限速
#
# 一次对话里同一张单子常被反复提到，每次都打接口既慢又容易打满配额，
# 所以对象和正文都进 LRU，默认 30 秒。人要立刻看最新的，就走 refresh。

CACHE_TTL = 30.0
CACHE_MAX = 256
PROBE_TTL = 600.0        # 探测结论超过 10 分钟就算过期，得重探
MIN_GAP = 0.25           # 同一个连接器两次请求的最小间隔（秒）

# 菜单里「搜不出来」时给的那句话，开头先说清是哪一类问题
_ERR_HEAD = {
    "connector_unreachable": "连不上站点",
    "connector_auth_failed": "认证失败",
    "connector_rate_limited": "被源站限流",
    "connector_timeout": "请求超时",
    "connector_not_found": "源站说没有这个对象",
    "connector_need_credential": "没填账号或口令",
    "connector_need_repo": "还没定在哪个空间/仓库里找",
    "connector_dependency": "缺 Python 依赖",
    "connector_plugin_error": "插件自己报错了",
}

_cache: "OrderedDict[str, tuple[float, object]]" = OrderedDict()
_cache_lock = threading.Lock()
_gap_lock = threading.Lock()
_last_hit: dict[str, float] = {}


def _cache_get(key: str):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if not hit:
            return None
        ts, val = hit
        if now - ts > CACHE_TTL:
            _cache.pop(key, None)
            return None
        _cache.move_to_end(key)   # 命中即刷新顺序，LRU 才有意义
        return val


def _cache_put(key: str, val) -> None:
    with _cache_lock:
        _cache[key] = (time.time(), val)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)


def clear_cache(ref: str = "") -> int:
    """清缓存：给人按的「刷新」，也可以按某一条引用精确清。"""
    with _cache_lock:
        if not ref:
            n = len(_cache)
            _cache.clear()
            _SEEN_REFS.clear()      # 「这条给过没」的账也一起清，别让旧判断串到新上下文
            return n
        keys = [k for k in _cache if ref in k]
        for k in keys:
            _cache.pop(k, None)
        return len(keys)


def cache_stats() -> dict:
    with _cache_lock:
        return {"size": len(_cache), "ttl": CACHE_TTL, "max": CACHE_MAX}


def _throttle(cid: str) -> None:
    """同一个连接器的请求拉开一点间隔：匿名配额只有 60 次/小时。"""
    with _gap_lock:
        wait = MIN_GAP - (time.time() - _last_hit.get(cid, 0.0))
        if wait > 0:
            time.sleep(wait)
        _last_hit[cid] = time.time()


# ---------------------------------------------------------------- HTTP
#
# 公用的两个请求函数：插件通过 ctx.http / ctx.post 用，错误统一翻成机器码，
# 界面才好说「换个令牌」还是「检查网络」。

def _http(url: str, params: dict | None = None, headers: dict | None = None) -> tuple[object, dict]:
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "autoloop-connector",
                                               "Accept": "application/json",
                                               **(headers or {})})
    return _send(req)


def _http_post(url: str, payload: dict, headers: dict | None = None) -> tuple[object, dict]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"User-Agent": "autoloop-connector",
                                          "Accept": "application/json",
                                          "Content-Type": "application/json",
                                          **(headers or {})})
    return _send(req)


def _retry_delay(attempt: int, retry_after: str = "") -> float:
    """先看服务端让等多久（Retry-After），没给就指数退避：0.4s、0.8s。"""
    try:
        wait = float(str(retry_after).strip())
    except (TypeError, ValueError):
        wait = 0.0
    if wait <= 0:
        wait = 0.4 * (2 ** attempt)
    return min(wait, RETRY_MAX_WAIT)


def _send(req: urllib.request.Request) -> tuple[object, dict]:
    """发请求；限流和 5xx 自动退避重试，别让人手动再点一次。"""
    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                data = json.loads(body) if body.strip() else None
                return data, dict(resp.headers or {})
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:  # noqa: BLE001
                detail = ""
            if exc.code in RETRY_STATUS and attempt < RETRIES:
                time.sleep(_retry_delay(attempt, exc.headers.get("Retry-After", "")
                                        if exc.headers else ""))
                attempt += 1
                continue
            if exc.code in (401, 403):
                raise ConnectorError("connector_auth", f"认证失败（HTTP {exc.code}）",
                                     "换一个令牌，或确认这个令牌有读权限", 401) from exc
            if exc.code == 404:
                raise ConnectorError("connector_not_found", "对象或地址不存在（HTTP 404）",
                                     "检查地址、仓库名、编号", 404) from exc
            if exc.code == 429:
                raise ConnectorError("connector_rate_limited",
                                     "对方接口限流了（HTTP 429）",
                                     "等一会儿再试，或换个令牌/接口地址", 429) from exc
            raise ConnectorError("connector_http", f"HTTP {exc.code}：{detail}",
                                 "看一眼地址对不对，再试一次", 502) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            # 超时/断连重试一次就够：再试还是不通，说明是网络或地址的问题
            if attempt < 1:
                attempt += 1
                time.sleep(_retry_delay(attempt - 1))
                continue
            raise ConnectorError("connector_unreachable", f"连不上：{type(exc).__name__}",
                                 "检查网络或代理，再点一次", 502) from exc


# ---------------------------------------------------------------- 插件：加载

class PluginCtx:
    """插件能用的一切：配置、口令、HTTP、引用构造、限速。

    插件只依赖这个对象，不 import 主程序里的任何模块，主程序重构也带不坏它。
    """

    def __init__(self, cfg: dict, secret: dict, meta: dict | None = None):
        self.cfg = dict(cfg or {})
        self.secret = dict(secret or {})
        self.meta = dict(meta or {})
        self.id = str(self.cfg.get("id") or "")
        self.type = str(self.cfg.get("type") or (meta or {}).get("type") or "")
        self.timeout = TIMEOUT

    # —— 常用配置项
    @property
    def name(self) -> str:
        return str(self.cfg.get("name") or self.id)

    @property
    def token(self) -> str:
        return str(self.secret.get("token") or "")

    @property
    def user(self) -> str:
        return str(self.cfg.get("user") or "")

    @property
    def default_repo(self) -> str:
        return str(self.cfg.get("defaultRepo") or "").strip()

    @property
    def home(self) -> Path:
        return home_dir()

    def base_url(self, default: str = "") -> str:
        """连接器里的「地址」：留空取类型默认值，没写协议自动补 https。"""
        raw = str(self.cfg.get("baseUrl") or default
                  or self.meta.get("baseUrl") or "").strip().rstrip("/")
        if raw and not re.match(r"^https?://", raw, re.I):
            raw = "https://" + raw
        return raw

    # —— 请求
    def throttle(self) -> None:
        _throttle(self.id or self.type)

    def http(self, url: str, params: dict | None = None,
             headers: dict | None = None) -> tuple[object, dict]:
        return _http(url, params, headers)

    def post(self, url: str, payload: dict,
             headers: dict | None = None) -> tuple[object, dict]:
        return _http_post(url, payload, headers)

    # —— 结果构造
    def ref(self, kind: str, key: str, label: str = "", desc: str = "",
            url: str = "", params: dict | None = None) -> dict:
        return make_ref(self.id, kind, key, label=label, desc=desc, url=url, params=params)

    @staticmethod
    def error(code: str, message: str, hint: str = "", status: int = 400) -> ConnectorError:
        return ConnectorError(code, message, hint, status)


class Plugin:
    """一个连接器类型：目录名就是 type，connector.py 就是全部实现。"""

    def __init__(self, type_: str, path: Path, source: str = "builtin",
                 module=None, meta: dict | None = None, error: str = "",
                 warn: str = ""):
        self.type = type_
        self.path = path
        self.source = source          # builtin / user
        self.module = module
        self.meta = dict(meta or {})
        self.error = error
        self.warn = warn              # 能加载但不合规范/版本对不上，界面黄字提示

    @property
    def label(self) -> str:
        return str(self.meta.get("label") or self.type)

    @property
    def version(self) -> str:
        return str(self.meta.get("version") or "")

    @property
    def needs(self) -> str:
        return str(self.meta.get("needs") or "")

    @property
    def ok(self) -> bool:
        return not self.error

    def fn(self, name: str):
        return getattr(self.module, name, None) if self.module is not None else None

    def as_dict(self) -> dict:
        meta = self.meta if not self.error else {}
        return {"type": self.type, "label": self.label, "source": self.source,
                "dir": str(self.path.parent if self.path.name == "connector.py" else self.path),
                "kinds": meta.get("kinds", []), "auth": meta.get("auth", ""),
                "version": self.version, "needs": self.needs,
                "error": self.error, "warn": self.warn,
                "detachable": self.source == "user"}

    # —— 插件接口的四个动作，缺哪个就报哪个不支持
    def probe(self, ctx: PluginCtx) -> list[dict]:
        return _call(self, "probe", ctx)

    def search(self, ctx: PluginCtx, kind: str, q: str, limit: int) -> list[dict]:
        return _call(self, "search", ctx, kind, q, limit)

    def resolve(self, ctx: PluginCtx, kind: str, key: str) -> dict:
        return _call(self, "resolve", ctx, kind, key)

    def detail(self, ctx: PluginCtx, kind: str, key: str,
               with_comments: bool = False) -> dict:
        return _call(self, "detail", ctx, kind, key, with_comments)


def _call(plugin: Plugin, name: str, *args):
    if plugin.error:
        raise ConnectorError("connector_plugin_broken",
                             f"连接器类型 {plugin.type} 加载失败：{plugin.error}",
                             f"看 {plugin.path}，改好之后点「重新加载连接器」", 500)
    fn = plugin.fn(name)
    if fn is None:
        wording = {"probe": "探测", "search": "检索", "resolve": "引用", "detail": "读正文",
                   "outline": "只看大纲"}
        raise ConnectorError("connector_type_unsupported",
                             f"{plugin.label} 还不支持{wording.get(name, name)}",
                             f"在 {plugin.path} 里实现 {name}(...)")
    try:
        return fn(*args)
    except ConnectorError:
        raise
    except Exception as exc:  # noqa: BLE001 - 插件抛什么都不能把主程序带崩
        raise ConnectorError("connector_plugin_error",
                             f"{plugin.label} 的 {name} 出错了：{type(exc).__name__}: {exc}"[:300],
                             f"插件在 {plugin.path}，照着报错改一下再点「重新加载连接器」",
                             500) from exc


# ---------------------------------------------------------------- 插件：找目录

_LOAD_LOCK = threading.RLock()
_PLUGINS: dict[str, Plugin] = {}
_LOADED_SIG: tuple = ()
_DIR_ERRORS: list[str] = []


def _config_dirs() -> list[str]:
    """config.json 里的 connectorDirs（字符串或数组）＋ 环境变量。"""
    out: list[str] = []
    try:
        data = load_json(home_dir() / "config.json")
    except Exception:  # noqa: BLE001 - 配置坏了不该连带连接器一起挂
        data = {}
    raw = (data or {}).get("connectorDirs")
    items = [raw] if isinstance(raw, str) else list(raw or [])
    out.extend(str(x).strip() for x in items if str(x).strip())
    env = os.environ.get("AUTOLOOP_CONNECTOR_DIRS", "")
    if env.strip():
        out.extend(x.strip() for x in env.split(os.pathsep) if x.strip())
    return out


def plugin_dirs() -> list[tuple[Path, str]]:
    """要扫的目录（按优先级从低到高）：内置 → 配置的 → 默认用户目录。"""
    roots: list[tuple[Path, str]] = [(BUILTIN_DIR, "builtin")]
    for raw in _config_dirs():
        roots.append((Path(raw).expanduser(), "user"))
    roots.append((home_dir() / DEFAULT_USER_DIRNAME, "user"))
    seen: set = set()
    out: list[tuple[Path, str]] = []
    for path, source in roots:
        key = os.path.normcase(str(path.resolve())) if path.exists() else os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        out.append((path, source))
    return out


def _signature(roots: list[tuple[Path, str]]) -> tuple:
    sig = []
    for path, source in roots:
        try:
            stamp = int(path.stat().st_mtime)
        except OSError:
            stamp = 0
        sig.append((str(path), source, stamp))
    return tuple(sig)


def _ver_tuple(text: str) -> tuple:
    """"0.22.59" → (0, 22, 59)；不合法就当 0，别让版本号把插件加载挡了。"""
    nums = re.findall(r"\d+", str(text or ""))
    return tuple(int(x) for x in nums[:4]) or (0,)


def version_problem(version: str, needs: str = "") -> str:
    """插件要求的最低主程序版本对不上时返回一句人话，没问题返回空串。

    `version` 是插件自己的版本号，只用来显示和对账：插件可以自己从 1.0.0 起步，
    跟主程序的 0.22.x 不是一套编号，拿来做大小比较只会误报。要卡的是 `needs`。
    而且只提示不拦：插件坏了有 error 兜，版本不合最多行为不达预期，
    拦下来反而让人以为插件不能用。
    """
    if needs and _ver_tuple(CORE_VERSION) < _ver_tuple(needs):
        return f"插件要求主程序 ≥ {needs}，当前是 {CORE_VERSION}，可能有功能不生效"
    return ""


def _normalize_meta(type_: str, raw: dict) -> dict:
    meta = dict(raw or {})
    meta["type"] = type_
    meta["label"] = str(meta.get("label") or type_)
    meta["baseUrl"] = str(meta.get("baseUrl") or "")
    meta["host"] = str(meta.get("host") or "")
    meta["auth"] = str(meta.get("auth") or "token")
    meta["tokenHint"] = str(meta.get("tokenHint") or "")
    meta["version"] = str(meta.get("version") or "")
    meta["needs"] = str(meta.get("needs") or "")
    # 这个类型配了哪个 skill：@ 到对象时把 skill 名和凭据变量一起交给 Agent，
    # 取对象之外的操作（改状态、发评论、建分支）都由 skill 去干，内核不掺和。
    meta["skill"] = str(meta.get("skill") or "")
    kinds = [k for k in (meta.get("kinds") or []) if isinstance(k, dict) and k.get("id")]
    meta["kinds"] = [{"id": str(k["id"]), "label": str(k.get("label") or k["id"])}
                     for k in kinds]
    if not meta["kinds"]:
        meta["kinds"] = [{"id": "o", "label": "对象"}]
    meta["fields"] = dict(meta.get("fields") or {})
    return meta


def _import_module(type_: str, path: Path, source: str):
    """一个目录一个类型；模块名带类型，重载时先摘掉旧的才能真正再执行一遍。"""
    mod_name = f"autoloop_connector_{re.sub(r'[^A-Za-z0-9_]', '_', type_)}"
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"不是可加载的 Python 文件：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)      # 加载失败别留半截模块
        raise
    return module


def load_plugins(force: bool = False) -> dict[str, Plugin]:
    """扫目录、加载插件。目录没变就直接用上次的结果（每个请求都会走到这里）。"""
    global _LOADED_SIG, _DIR_ERRORS
    with _LOAD_LOCK:
        roots = plugin_dirs()
        sig = _signature(roots)
        if not force and sig == _LOADED_SIG and _PLUGINS:
            return _PLUGINS
        found: dict[str, Plugin] = {}
        dir_errors: list[str] = []
        for root, source in roots:
            if not root.is_dir():
                continue
            try:
                children = sorted(root.iterdir())
            except OSError as exc:
                dir_errors.append(f"{root}：{exc}")
                continue
            for child in children:
                if not child.is_dir() or child.name.startswith((".", "_")):
                    continue
                entry = child / "connector.py"
                if not entry.is_file():
                    continue
                type_ = child.name
                try:
                    module = _import_module(type_, entry, source)
                    meta = _normalize_meta(type_, getattr(module, "TYPE", {}) or {})
                    if not callable(getattr(module, "probe", None)):
                        raise ValueError("缺 probe(ctx) 函数")
                    found[type_] = Plugin(type_, entry, source, module, meta,
                                          warn=version_problem(meta["version"],
                                                               meta["needs"]))
                except Exception as exc:  # noqa: BLE001 - 一个坏插件不影响别的
                    found[type_] = Plugin(type_, entry, source, None, {},
                                          f"{type(exc).__name__}: {exc}"[:300])
        _PLUGINS.clear()
        _PLUGINS.update(found)
        _LOADED_SIG = sig
        _DIR_ERRORS = dir_errors
        return _PLUGINS


def reload_plugins() -> dict[str, Plugin]:
    """配置改了、代码改了，点一下就用新的。"""
    clear_cache()
    return load_plugins(force=True)


def plugins() -> dict[str, Plugin]:
    return load_plugins()


def plugin_report() -> dict:
    """给界面看的清单：扫了哪些目录、每个目录里有几个、哪些插件加载失败。"""
    rows = []
    for root, source in plugin_dirs():
        rows.append({"dir": str(root), "source": source, "exists": root.is_dir()})
    loaded = load_plugins()
    out_plugins = [p.as_dict() for p in loaded.values()]
    for row in out_plugins:
        row["instances"] = 0       # 哪些连接器在用这个类型，删之前好判断
    counts: dict[str, int] = {}
    for cfg in list_connectors():
        counts[str(cfg.get("type") or "")] = counts.get(str(cfg.get("type") or ""), 0) + 1
    for row in out_plugins:
        row["instances"] = counts.get(row["type"], 0)
    return {"dirs": rows, "plugins": out_plugins,
            "disabled": disabled_plugins(),
            "errors": list(_DIR_ERRORS), "installDir": str(install_dir()),
            "core": CORE_VERSION}


def plugin_for(cfg: dict) -> Plugin:
    typ = str((cfg or {}).get("type") or "")
    plugin = load_plugins().get(typ)
    if plugin is None:
        raise ConnectorError("connector_type_unsupported",
                             f"{typ or '（空）'} 的适配还没实现",
                             "看连接器目录里有没有这个类型的文件夹；没有就自己写一个")
    return plugin


# ---------------------------------------------------------------- 插件：装代码
#
# 管理端可以直接把一套连接器代码塞进用户目录（zip 包，或本机上的一个目录），
# 装完立刻加载，不用手动拷文件、也不用重启。

PLUGIN_ENTRY = "connector.py"
INSTALL_MAX_BYTES = 8 << 20        # zip 体积上限
INSTALL_MAX_UNZIPPED = 32 << 20    # 解压后总量上限
_SKIP_DIRS = {"__pycache__", ".git", ".idea", ".vscode", "node_modules"}


def install_dir() -> Path:
    """新代码装哪：配置里的第一个用户目录；没配就是 <home>/connector-plugins。"""
    for raw in _config_dirs():
        return Path(raw).expanduser()
    return home_dir() / DEFAULT_USER_DIRNAME


def _check_type_name(name: str) -> str:
    type_ = str(name or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", type_):
        raise ConnectorError(
            "connector_plugin_bad_name",
            f"目录名 {type_ or '（空）'} 不能当连接器类型名",
            "类型名用字母、数字、下划线、横线，最长 40 个字符")
    return type_


def _copy_tree(src: Path, dest: Path) -> None:
    """拷一份插件目录过去；目标已存在就先清掉（同名即覆盖）。"""
    import shutil
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns(*_SKIP_DIRS, "*.pyc"))


def _install_one(src: Path, type_: str, dest_root: Path | None = None) -> dict:
    type_ = _check_type_name(type_)
    entry = src / PLUGIN_ENTRY
    if not entry.is_file():
        raise ConnectorError("connector_plugin_bad_package",
                             f"{type_} 里没有 {PLUGIN_ENTRY}",
                             f"一个连接器就是一个目录，目录里必须有 {PLUGIN_ENTRY}")
    root = dest_root or install_dir()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / type_
    replaced = dest.is_dir()
    _copy_tree(src, dest)
    return {"type": type_, "dir": str(dest), "replaced": replaced}


def _loaded_state(types: list[str]) -> list[dict]:
    """装完立刻加载，把每个类型的状态（成了/为什么没成）回给界面。"""
    plugins = reload_plugins()
    out = []
    for type_ in types:
        found = plugins.get(type_)
        if found is None:
            out.append({"type": type_, "ok": False, "error": "没有扫到这个目录"})
            continue
        out.append({"type": type_, "ok": found.ok, "error": found.error,
                    "label": found.label, "dir": str(found.path.parent)})
    return out


def _zip_members(zf) -> list[str]:
    names = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        raw = info.filename.replace("\\", "/")
        parts = [p for p in raw.split("/") if p not in ("", ".")]
        if not parts or raw.startswith("/") or ".." in parts:
            raise ConnectorError("connector_plugin_bad_package",
                                 f"压缩包里有不安全的路径：{info.filename}",
                                 "重新打个干净的 zip：一个类型一个目录")
        names.append("/".join(parts))
    return names


def install_plugin_zip(data: bytes, name: str = "",
                       dest_root: Path | None = None) -> dict:
    """装 zip：包里能有一个或多个 <类型>/connector.py。

    认的是「哪个目录里有 connector.py」，所以 GitHub 那种套了一层的包也能装。
    只有根目录一个 connector.py 时，拿 zip 文件名当类型名。
    """
    import io
    import tempfile
    import zipfile

    if not data:
        raise ConnectorError("connector_plugin_bad_package", "没收到文件", "选一个 zip")
    if len(data) > INSTALL_MAX_BYTES:
        raise ConnectorError("connector_plugin_too_big",
                             f"包有 {len(data) // 1024} KB，超过 {INSTALL_MAX_BYTES >> 20} MB",
                             "连接器代码只有一两个文件，别把整个仓库打进来")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ConnectorError("connector_plugin_bad_package", f"不是有效的 zip：{exc}",
                             "换个压缩包，或用「从本机目录导入」") from exc
    _zip_members(zf)          # 只为校验路径安全
    total = sum(getattr(i, "file_size", 0) for i in zf.infolist())
    if total > INSTALL_MAX_UNZIPPED:
        raise ConnectorError("connector_plugin_too_big",
                             f"解压后 {total >> 20} MB，太大了", "只放连接器需要的文件")
    stem = re.sub(r"[^A-Za-z0-9_.-]", "-", Path(str(name or "plugin")).stem) or "plugin"
    installed: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="al-conn-") as tmp:
        tmp_path = Path(tmp)
        zf.extractall(str(tmp_path))
        found = sorted(p for p in tmp_path.rglob(PLUGIN_ENTRY) if p.is_file())
        for entry in found:
            parent = entry.parent
            type_ = stem if parent == tmp_path else parent.name
            installed.append(_install_one(parent, type_, dest_root))
    if not installed:
        raise ConnectorError("connector_plugin_bad_package",
                             "包里没有找到 connector.py",
                             "压缩包里应该是 <类型>/connector.py")
    return {"installed": installed, "dir": str(dest_root or install_dir())}


def install_plugin_path(path: str, type_: str = "", dest_root: Path | None = None) -> dict:
    """从本机已有的目录导入：给插件目录本身，或给装着若干插件目录的上一级。"""
    src = Path(str(path or "").strip()).expanduser()
    if not str(path or "").strip():
        raise ConnectorError("connector_plugin_bad_package", "没填路径", "填一个本机绝对路径")
    if not src.exists():
        raise ConnectorError("connector_plugin_bad_package", f"路径不存在：{src}",
                             "确认是本机能访问到的目录")
    if not src.is_dir():
        raise ConnectorError("connector_plugin_bad_package", f"不是目录：{src}", "给目录，别给文件")
    installed: list[dict] = []
    if (src / PLUGIN_ENTRY).is_file():
        installed.append(_install_one(src, type_ or src.name, dest_root))
    else:
        for child in sorted(src.iterdir()):
            if child.is_dir() and (child / PLUGIN_ENTRY).is_file():
                installed.append(_install_one(child, child.name, dest_root))
    if not installed:
        raise ConnectorError("connector_plugin_bad_package",
                             f"{src} 里没有 {PLUGIN_ENTRY}",
                             "给插件目录本身，或给它上一层（里面有若干 <类型>/connector.py）")
    return {"installed": installed, "dir": str(dest_root or install_dir())}


def installed_report(result: dict) -> dict:
    """装完立刻加载，并把每个新类型的状态贴回结果里（界面靠这个报成没成）。"""
    types = [x["type"] for x in result.get("installed", [])]
    result["plugins"] = _loaded_state(types)
    result["installDir"] = str(install_dir())
    return result


# ---------------------------------------------------------------- 插件：停用 / 删除
#
# 只动用户目录里的插件；内置的随程序走（升级会覆盖），删了也没意义。
# 停用 = 目录改名挪进 <目录>/_disabled/（加载器跳过 _ 开头的目录），
# 所以停用不会丢代码，想恢复再挪回来。

DISABLED_DIRNAME = "_disabled"


def _plugin_dir(type_: str) -> tuple[Path, str]:
    """找这个类型的插件目录和来源；找不到就报错，不是内置就只认用户目录。"""
    plugin = load_plugins().get(type_)
    if plugin is None:
        raise ConnectorError("connector_type_unknown", f"没有连接器类型 {type_}",
                             "点「重新加载连接器」看看插件还在不在", 404)
    if plugin.source != "user":
        raise ConnectorError(
            "connector_plugin_builtin",
            f"{type_} 是随程序发布的连接器，不能停用或删除",
            "要改造它就在用户插件目录放一个同名目录覆盖，内置的随升级更新",
            400)
    return plugin.path.parent, plugin.source


def _disabled_root(plugin_dir: Path) -> Path:
    """插件目录 → 它所在的停用目录（<root>/_disabled）。"""
    return plugin_dir.parent / DISABLED_DIRNAME


def set_plugin_enabled(type_: str, enabled: bool) -> dict:
    """停用/启用用户插件：目录在 <root>/<type> 和 <root>/_disabled/<type> 之间挪。"""
    import shutil

    if enabled:
        # 启用时插件不在已加载列表里，只能按目录找
        for root, source in plugin_dirs():
            if source != "user":
                continue
            parked = root / DISABLED_DIRNAME / type_
            if parked.is_dir():
                target = root / type_
                if target.exists():
                    raise ConnectorError("connector_plugin_conflict",
                                         f"{root} 里已经有一份 {type_}",
                                         "先删掉其中一份再启用")
                shutil.move(str(parked), str(target))
                reload_plugins()
                return {"type": type_, "enabled": True, "dir": str(target)}
        raise ConnectorError("connector_plugin_missing", f"没找到停用的 {type_}",
                             "看「已停用」列表里是不是已经没有它了", 404)
    folder, _ = _plugin_dir(type_)
    parked = _disabled_root(folder) / type_
    parked.parent.mkdir(parents=True, exist_ok=True)
    if parked.exists():
        shutil.rmtree(parked, ignore_errors=True)
    shutil.move(str(folder), str(parked))
    reload_plugins()
    clear_cache(type_)
    return {"type": type_, "enabled": False, "dir": str(parked)}


def remove_plugin(type_: str) -> dict:
    """删掉用户插件的代码目录。内置的不让删，用停用/覆盖代替。"""
    import shutil

    folder, _ = _plugin_dir(type_)
    shutil.rmtree(folder, ignore_errors=True)
    clear_cache(type_)
    reload_plugins()
    return {"type": type_, "removed": True, "dir": str(folder)}


def disabled_plugins() -> list[dict]:
    """已停用的插件（代码还在 _disabled 里，随时能启用）。"""
    out = []
    for root, source in plugin_dirs():
        if source != "user":
            continue
        base = root / DISABLED_DIRNAME
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if child.is_dir() and (child / PLUGIN_ENTRY).is_file():
                out.append({"type": child.name, "dir": str(child), "root": str(root)})
    return out


# ---------------------------------------------------------------- 插件：自检
#
# 装完插件最怕「以为装上了其实半残」：少了 detail、TYPE 写错、URL 没协议、
# 实例指向不存在的类型。doctor 把这些一次说清，CLI 和界面对同一份结果。

REQUIRED_FN = ("probe", "search", "resolve", "detail")


def _check_plugin(plugin: Plugin) -> list[str]:
    issues: list[str] = []
    if plugin.error:
        return [f"加载失败：{plugin.error}"]
    if plugin.source == "user" and not plugin.version:
        # 内置的跟着程序走，版本就是程序版本，不用自己声明；自己写的要能对版本
        issues.append("TYPE 里没写 version，出问题时不好对版本")
    if plugin.warn:
        issues.append(plugin.warn)
    missing = [name for name in REQUIRED_FN if not callable(plugin.fn(name))]
    if missing:
        issues.append("没实现：" + "、".join(missing) + "（用到时才报不支持）")
    base = str(plugin.meta.get("baseUrl") or "")
    if plugin.meta.get("host") and base and not re.match(r"^https?://", base, re.I):
        issues.append("TYPE.baseUrl 没带 http/https，用户填短域名时会走默认协议，可能连错")
    if not plugin.meta.get("tokenHint") and plugin.meta.get("auth") not in ("none", ""):
        issues.append("没写 tokenHint，用户不知道该给什么权限的令牌")
    return issues


def doctor() -> dict:
    """连接器总自检：插件是否合规 + 实例是否能解析到可用插件。"""
    plugins = reload_plugins()
    rows = []
    for plugin in plugins.values():
        rows.append({"type": plugin.type, "label": plugin.label,
                     "source": plugin.source, "version": plugin.version,
                     "needs": plugin.needs, "ok": plugin.ok,
                     "error": plugin.error, "warn": plugin.warn,
                     "dir": str(plugin.path.parent), "issues": _check_plugin(plugin)})
    instances = []
    for cfg in list_connectors():
        typ = str(cfg.get("type") or "")
        plugin = plugins.get(typ)
        issues = []
        if plugin is None:
            issues.append(f"类型 {typ} 的插件没加载到，这个连接器用不了")
        elif not plugin.ok:
            issues.append(f"类型 {typ} 的插件加载失败")
        if not cfg.get("hasSecret") and str(cfg.get("auth") or "token") != "none":
            issues.append("没配口令，探测会 401")
        if not str(cfg.get("baseUrl") or "").strip():
            issues.append("没填接口地址")
        if not cfg.get("enabled", True):
            issues.append("已停用，@ 菜单里不会出现")
        instances.append({"id": cfg.get("id"), "name": cfg.get("name"),
                          "type": typ, "issues": issues})
    bad_plugins = [r for r in rows if r["issues"]]
    bad_instances = [i for i in instances if i["issues"]]
    return {"core": CORE_VERSION,
            "ok": not bad_plugins and not bad_instances,
            "plugins": rows, "connectors": instances,
            "disabled": disabled_plugins(),
            "dirs": [{"dir": str(p), "source": s, "exists": p.is_dir()}
                     for p, s in plugin_dirs()],
            "installDir": str(install_dir())}


class _TypesView(Mapping):
    """TYPES 的兼容视图：界面上「类型卡」的内容一律来自插件。

    webapp / 前端按 dict 用（.items() / .get / []），这里只读。
    加载失败的插件不进这个视图（选不出来），但留在 plugin_report 里好让人看见。
    """

    def __getitem__(self, key: str) -> dict:
        plugin = load_plugins()[key]
        if not plugin.ok:
            raise KeyError(key)
        return plugin.meta

    def __iter__(self):
        return iter([k for k, p in load_plugins().items() if p.ok])

    def __len__(self) -> int:
        return len([p for p in load_plugins().values() if p.ok])


TYPES = _TypesView()


# ---------------------------------------------------------------- 存储

def _root() -> Path:
    path = home_dir() / "connectors"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _dir(cid: str) -> Path:
    return _root() / cid


def _cfg_path(cid: str) -> Path:
    return _dir(cid) / "connector.json"


def _secret_path(cid: str) -> Path:
    return _dir(cid) / "secret.json"


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "", str(text or "").strip().lower())
    return s[:32]


def _write_json(path: Path, data: dict, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except OSError:  # Windows 上基本没效果，别因为改不了权限失败
        pass


def _read_json(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001 - 坏文件当没配
        return {}


def _mask(token: str) -> str:
    token = str(token or "")
    return ("••••" + token[-4:]) if len(token) > 4 else ("••••" if token else "")


def _public(cfg: dict) -> dict:
    cid = str(cfg.get("id") or "")
    secret = _read_json(_secret_path(cid)) if cid else {}
    token = str(secret.get("token") or "")
    out = {k: v for k, v in cfg.items() if k != "token"}
    out["hasSecret"] = bool(token)
    out["secretHint"] = _mask(token)
    meta = TYPES.get(str(cfg.get("type") or "")) or {}
    out["typeLabel"] = meta.get("label", cfg.get("type") or "")
    # 探测结论会过期：改过令牌/网络变了，上次的「通过」就不再作数
    probe = out.get("lastProbe")
    if isinstance(probe, dict) and probe:
        ts = probe.get("ts")
        out["lastProbe"] = dict(probe)
        out["lastProbe"]["stale"] = (
            (time.time() - float(ts) > PROBE_TTL) if isinstance(ts, (int, float)) else True)
    out["tokenHint"] = meta.get("tokenHint", "")
    out["auth"] = meta.get("auth", "")
    # 这个实例挂的 skill：实例配置优先，没配就用类型默认
    name = str(cfg.get("skill") or meta.get("skill") or "")
    out["skill"] = name
    out["skillFile"] = str(skill_file(name, str(cfg.get("type") or "")) or "") if name else ""
    return out


SKILL_FILE = "SKILL.md"


def skill_dir() -> str:
    """用户在「系统参数」里配的 skill 目录（连接器也能挂那里的 skill）。"""
    try:
        raw = load_json(home_dir() / "config.json") or {}
        return str(raw.get("skillDir") or "").strip()
    except Exception:  # noqa: BLE001 - 配置读坏不该把连接器带崩
        return ""


def skill_file(name: str, type_: str = "") -> Path | None:
    """给连接器找它关联的 skill：连接器目录 `<插件>/<skill名>/SKILL.md`，再找 skill 目录。

    skill 跟着插件目录走，装插件就等于装技能；用户自己 skill 目录里的也能挂。
    名字写错了就返回 None（界面上显示「文件缺失」），不偷偷退回类型名——退回会让人
    以为在用自己的 skill。type_ 只在没配 skill 名时兜底用。
    """
    names = [str(name or "").strip() or str(type_ or "").strip()]
    names = [n for n in names if n]
    if not names:
        return None
    for root, _source in plugin_dirs():
        for n in names:
            path = root / n / SKILL_FILE
            if path.is_file():
                return path
    # 用户 skill 目录里的也能挂：候选列表里两种来源都列，不能列了却找不到
    sd = skill_dir()
    if sd:
        for n in names:
            path = Path(sd).expanduser() / n / SKILL_FILE
            if path.is_file():
                return path
    return None


def available_skills(extra_dir: str = "") -> list[dict]:
    """能挂到连接器上的 skill：连接器目录里每个带 SKILL.md 的子目录（外加用户 skill 目录）。

    管理端拿这份清单做候选，省得人去猜名字——名字写错是「文件缺失」最常见的来源。
    候选和 `skill_file` 的查找范围必须一致，否则列表里能选、存完却报缺文件。
    """
    extra_dir = extra_dir or skill_dir()
    out: list[dict] = []
    seen: set[str] = set()

    def scan(root: Path, source: str) -> None:
        try:
            entries = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            return
        for folder in entries:
            name = folder.name
            if name.startswith((".", "_")) or name in seen:
                continue
            f = folder / SKILL_FILE
            if not f.is_file():
                continue
            seen.add(name)
            out.append({"name": name, "source": source, "path": str(f),
                        "desc": _skill_desc(f)})

    for root, src in plugin_dirs():
        scan(Path(root), src)
    if extra_dir:
        scan(Path(extra_dir).expanduser(), "skillDir")
    return out


def _skill_desc(path: Path) -> str:
    """SKILL.md 的 description（frontmatter 那一行），列表里显示一行就够。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines()[:20]:
        if line.strip().startswith("description:"):
            return line.split(":", 1)[1].strip().strip("\"'")[:80]
    return ""


def skill_name(cfg: dict) -> str:
    """实例配了就用实例的，没配用类型默认。空串表示这个连接器不关联 skill。"""
    cfg = cfg or {}
    meta = TYPES.get(str(cfg.get("type") or "")) or {}
    return str(cfg.get("skill") or meta.get("skill") or "").strip()


def env_prefix(cid: str) -> str:
    """实例 id -> 环境变量前缀：gitee -> AUTOLOOP_CONN_GITEE。"""
    slug = re.sub(r"[^A-Za-z0-9]+", "_", str(cid or "")).strip("_").upper()
    return "AUTOLOOP_CONN_" + (slug or "X")


def _norm_base(cfg: dict, meta: dict) -> str:
    raw = str(cfg.get("baseUrl") or meta.get("baseUrl") or "").strip().rstrip("/")
    if raw and not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    return raw


def env_for(text: str) -> dict[str, str]:
    """这句话 @ 到的连接器，给 Agent 子进程注入地址和凭据。

    凭据只走环境变量：不进 prompt、不进对话历史、不进日志。skill 里读这些变量去做
    写操作，连接器自己仍然只读——分工是「连接器认对象，skill 动手」。
    """
    out: dict[str, str] = {}
    for ref in find_refs(text):
        cid = ref.split(":", 1)[0]
        try:
            cfg = get_connector(cid, with_secret=True)
        except ConnectorError:
            continue
        secret = cfg.pop("_secret", {}) or {}
        meta = TYPES.get(str(cfg.get("type") or "")) or {}
        pre = env_prefix(cid)
        base = _norm_base(cfg, meta)
        if base:
            out[pre + "_BASE"] = base
        user = str(cfg.get("user") or "").strip()
        if user:
            out[pre + "_USER"] = user
        token = str(secret.get("token") or "")
        if token:
            out[pre + "_TOKEN"] = token
    return out


def skill_context_lines(text: str) -> list[str]:
    """告诉 Agent「这个对象要怎么改」：用哪个 skill、怎么取手册、凭据变量叫什么。

    SKILL.md 正文不往上下文里塞——它和外部正文一样属于「需要时才取」的东西，
    一行指针加一条取手册的命令就够，Agent 动手改之前自己去取。
    """
    out: list[str] = []
    seen_cid: set[str] = set()
    for ref in find_refs(text):
        cid = ref.split(":", 1)[0]
        if cid in seen_cid:
            continue
        seen_cid.add(cid)
        try:
            pub = get_connector(cid)
        except ConnectorError:
            continue
        name = skill_name(pub)
        pre = env_prefix(cid)
        envs = [pre + "_BASE"]
        if pub.get("hasSecret"):
            envs.append(pre + "_TOKEN")
        if str(pub.get("user") or "").strip():
            envs.append(pre + "_USER")
        env_txt = " / ".join(envs)
        if not name:
            out.append(f"- {cid} 没关联 skill：改动直接调接口；"
                       f"凭据 {env_txt}（别打印出来）")
            continue
        if not skill_file(name, str(pub.get("type") or "")):
            out.append(f"- {cid} 关联的 skill「{name}」没找到（连接器目录下缺 "
                       f"{name}/{SKILL_FILE}）；凭据在环境变量 {env_txt}")
            continue
        out.append(f"- 改：`python -m autoloop.cli connector skill {cid}`（skill「{name}」"
                   f"手册）；凭据 {' / '.join('$' + k for k in envs)}，别打印")
    return out


def list_connectors() -> list[dict]:
    out = []
    for child in sorted(_root().iterdir()):
        if not child.is_dir():
            continue
        cfg = _read_json(child / "connector.json")
        if cfg.get("id"):
            out.append(_public(cfg))
    return out


def get_connector(cid: str, with_secret: bool = False) -> dict:
    cfg = _read_json(_cfg_path(cid))
    if not cfg.get("id"):
        raise ConnectorError("connector_missing", f"没有连接器 {cid}", "去系统参数 → 连接器 里新建一个", 404)
    if with_secret:
        cfg = dict(cfg)
        cfg["_secret"] = _read_json(_secret_path(cid))
        return cfg
    return _public(cfg)


def save_connector(payload: dict, cid: str = "") -> dict:
    """新建（cid 为空）或局部更新。令牌只在显式给了非空串时才覆盖。"""
    payload = dict(payload or {})
    existing = _read_json(_cfg_path(cid)) if cid else {}
    typ = str(payload.get("type") or existing.get("type") or "").strip()
    meta = TYPES.get(typ)
    if not meta:
        broken = [p for p in plugins().values() if p.error]
        hint = "现在支持：" + "、".join(TYPES.keys())
        if broken:
            hint += "；另有加载失败的插件：" + "、".join(p.type for p in broken)
        hint += "。也可以往连接器目录里放一个 <类型>/connector.py 自己加"
        raise ConnectorError("connector_type_unknown", f"不支持的连接器类型：{typ or '（空）'}", hint)
    name = str(payload.get("name") or existing.get("name") or "").strip()
    if not name:
        raise ConnectorError("connector_name_empty", "连接器要有个名字", "例如 Gitee 主仓")
    if not cid:
        cid = _slug(payload.get("id") or name) or typ
        base, n = cid, 2
        while _cfg_path(cid).exists():
            cid = f"{base}{n}"
            n += 1
    default_kinds = [k["id"] for k in meta["kinds"]]
    kinds = payload.get("kinds")
    if kinds is None:
        kinds = existing.get("kinds") or default_kinds
    kinds = [str(k) for k in kinds if str(k) in default_kinds]
    cfg = {
        "id": cid,
        "name": name,
        "type": typ,
        "baseUrl": str(payload.get("baseUrl") or existing.get("baseUrl") or meta["baseUrl"]).strip().rstrip("/"),
        "defaultRepo": str(payload.get("defaultRepo") if "defaultRepo" in payload
                            else existing.get("defaultRepo") or "").strip(),
        # 用户名不是秘密，落 connector.json；密码落 secret.json（字段名仍叫 token）
        "user": str(payload.get("user") if "user" in payload
                    else existing.get("user") or "").strip(),
        "kinds": kinds or default_kinds,
        # 这个实例挂哪个 skill 去操作（空 = 用类型默认；都不填就是不关联）
        "skill": str(payload.get("skill") if "skill" in payload
                     else existing.get("skill", meta.get("skill") or "")).strip(),
        "enabled": bool(payload.get("enabled", existing.get("enabled", True))),
        "createdAt": existing.get("createdAt") or time.strftime("%Y-%m-%d %H:%M:%S"),
        "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if existing.get("lastProbe"):
        cfg["lastProbe"] = existing["lastProbe"]
    _write_json(_cfg_path(cid), cfg)
    token = payload.get("token")
    if isinstance(token, str) and token.strip():
        _write_json(_secret_path(cid), {"token": token.strip()}, mode=0o600)
    elif payload.get("clearSecret"):
        try:
            _secret_path(cid).unlink()
        except OSError:
            pass
    return _public(cfg)


def delete_connector(cid: str) -> None:
    folder = _dir(cid)
    if not folder.exists():
        raise ConnectorError("connector_missing", f"没有连接器 {cid}", "", 404)
    for name in ("secret.json", "connector.json"):
        try:
            (folder / name).unlink()
        except OSError:
            pass
    try:
        folder.rmdir()
    except OSError:
        pass


# ---------------------------------------------------------------- 对外

def make_ref(cid: str, kind: str, key: str, label: str = "", desc: str = "",
             url: str = "", params: dict | None = None) -> dict:
    kind = str(kind or "")
    key = str(key or "")
    return {
        "ref": f"{cid}:{kind}:{key}",
        "connector": cid,
        "kind": kind,
        "key": key,
        "label": label or key,
        "desc": desc,
        "url": url,
        "params": params or {},
    }


def kinds_of(cfg: dict) -> list[dict]:
    meta = TYPES.get(str(cfg.get("type") or "")) or {}
    want = set(cfg.get("kinds") or [])
    return [k for k in meta.get("kinds", []) if not want or k["id"] in want]


def _ctx_for(cfg: dict, secret: dict) -> tuple[Plugin, PluginCtx]:
    plugin = plugin_for(cfg)
    return plugin, PluginCtx(cfg, secret, plugin.meta)


def plugin_call(cid: str, name: str, *args, **kwargs):
    """拿一个连接器实例去调插件里的函数，凭证由内核注入，调用方拿不到令牌。

    给「别的模块借连接器办事」用：软件工厂的工单源就是这么把连接器当 issue 源使的，
    不用再让用户为每个项目重填一遍令牌。插件没这个能力时抛 ConnectorError，
    免得调用方把「类型不支持」误当成网络故障去重试。
    """
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    plugin, ctx = _ctx_for(cfg, secret)
    fn = plugin.fn(name)
    if fn is None:
        raise ConnectorError(
            "connector_unsupported",
            f"连接器「{cid}」（类型 {cfg.get('type')}）不支持 {name}()",
            "换一个支持这个能力的连接器类型，或让这个插件的作者补上该函数",
            400)
    return fn(ctx, *args, **kwargs)


def probe_connector(cid: str) -> dict:
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    plugin, ctx = _ctx_for(cfg, secret)
    t0 = time.time()
    steps = plugin.probe(ctx) or []
    steps = [s for s in steps if isinstance(s, dict)]
    ok = all(s.get("ok") is not False for s in steps)
    result = {"ok": ok, "steps": steps, "ms": int((time.time() - t0) * 1000),
              "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    # 探测结论落盘，列表页不用每次都打网络；带 ts 才能判断过没过期
    try:
        raw = _read_json(_cfg_path(cid))
        raw["lastProbe"] = {"ok": ok, "at": result["at"], "ts": time.time(),
                            "summary": "；".join(f"{s.get('label')}：{s.get('detail')}"
                                                for s in steps if s.get("ok") is not None)}
        _write_json(_cfg_path(cid), raw)
    except OSError:
        pass
    # 探测通过了说明之前的缓存可能已经不准（换令牌、换仓库），顺手清掉
    clear_cache(cid)
    return result


def search_objects(cid: str, kind: str, q: str = "", limit: int = 20) -> list[dict]:
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    plugin, ctx = _ctx_for(cfg, secret)
    ids = [k["id"] for k in kinds_of(cfg)]
    if kind not in ids:
        raise ConnectorError("connector_kind_unknown",
                             f"{cfg.get('name')} 没开对象种类 {kind}",
                             "到连接器详情里勾上它", 400)
    return plugin.search(ctx, kind, q, limit)


def search_hint(cid: str, kind: str, q: str = "", error=None) -> str:
    """搜不到 / 搜出错时，回一句「大概是哪儿的问题」。

    插件可以定义 `explain(ctx, kind, q, error)` 说自己的话（比如 Confluence 要提醒
    默认空间只在那个空间里搜）；没定义就从配置本身兜底——没填地址、没填口令这两个
    最常见的原因，比干巴巴一句「没有匹配的」有用得多。
    """
    try:
        cfg = get_connector(cid, with_secret=True)
    except ConnectorError:
        return "这个连接器已经不存在了，刷新页面看下"
    secret = cfg.pop("_secret", {}) or {}
    if error is not None:
        # 菜单里给人看的是「大概是哪类问题 + 该怎么办」，不把整段异常栈倒进去
        code = str(getattr(error, "code", "") or "")
        short = _ERR_HEAD.get(code, "取不到数据")
        hint = str(getattr(error, "hint", "") or "")
        if hint:
            return f"{short}：{hint}"
        msg = str(getattr(error, "message", "") or error)
        return f"{short}：{msg[:100]}{'…' if len(msg) > 100 else ''}"
    # 配置缺东西比「搜不到」更根本，先说这个
    try:
        plugin, ctx = _ctx_for(cfg, secret)
    except ConnectorError as exc:
        return str(exc.message or exc)
    base = str(cfg.get("baseUrl") or "").strip()
    # 保存时会把 TYPE 里的示例地址填进来，还是那个示例就等于没填
    if not base or base == str(plugin.meta.get("baseUrl") or ""):
        return "连接器还没填地址，去「系统参数 → 连接器」补上再试"
    if not secret.get("token"):
        return "连接器还没填口令/密码，取不到数据"
    fn = getattr(plugin.module, "explain", None)
    if callable(fn):
        try:
            said = fn(ctx, kind, q, error)
            if said:
                return str(said)
        except Exception:  # noqa: BLE001 - 解释失败不该把菜单弄挂
            pass
    return "换几个字试试，或者直接写完整引用（@%s:%s:对象id）" % (cid, kind)


def resolve_ref(ref: str, refresh: bool = False) -> dict:
    """把 gitee:i:IL4HO7 这样的引用取成一条标准对象。

    refresh=True 跳过缓存，人去点「刷新」时用。
    """
    raw = str(ref or "").strip().lstrip("@")
    key = "resolve:" + raw
    if not refresh:
        hit = _cache_get(key)
        if hit is not None:
            return dict(hit)
    parts = raw.split(":", 2)
    if len(parts) < 3:
        raise ConnectorError("connector_ref_invalid", f"引用写不全：{raw}",
                             "格式是 @连接器:种类:对象id，例如 @gitee:i:IL4HO7")
    cid, kind, key3 = parts[0], parts[1], parts[2]
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    plugin, ctx = _ctx_for(cfg, secret)
    obj = plugin.resolve(ctx, kind, key3)
    _cache_put(key, obj)
    return obj


def resolve_refs(refs: list[str], refresh: bool = False) -> dict:
    """批量取：单条失败不影响别的，失败的带 error 回来给界面降级显示。"""
    ok, bad = [], []
    for ref in refs or []:
        try:
            ok.append(resolve_ref(ref, refresh=refresh))
        except ConnectorError as exc:
            bad.append({"ref": str(ref).lstrip("@"), **exc.as_dict()})
    return {"ok": True, "objects": ok, "errors": bad}


_REF_RE = re.compile(r"@([A-Za-z0-9_-]{1,32}):([a-z]{1,4}):([^\s@]+)")


def find_refs(text: str) -> list[str]:
    """从一句话里揪出所有 @连接器:种类:key（只认已经配置过的连接器）。"""
    ids = {c["id"] for c in list_connectors() if c.get("enabled", True)}
    out: list[str] = []
    for m in _REF_RE.finditer(str(text or "")):
        # 句末的标点不算 key 的一部分：@wiki:p:101。 / @wiki:s:DEV:p:101，
        ref = m.group(0)[1:].rstrip("。，、；：！？,;:!?")
        if m.group(1) in ids and ref not in out:
            out.append(ref)
    return out


def unknown_refs(text: str) -> list[str]:
    """句子里 @xxx:kind:key 的 xxx 不是已配置连接器的那几个。

    这些引用以前被无声丢掉，人只看到「@ 了但什么也没发生」。第一段必须是**实例 id**
    （`GET /api/connectors` 里的 id），不是类型名——写成类型名是最常见的一脚踩空。
    """
    ids = {c["id"] for c in list_connectors()}
    out: list[str] = []
    for m in _REF_RE.finditer(str(text or "")):
        cid = m.group(1)
        if cid not in ids and cid not in out:
            out.append(cid)
    return out



def detail_ref(ref: str, with_comments: bool = False, refresh: bool = False) -> dict:
    """取引用的正文（Issue/PR 描述、页面正文、表样例），可按需带评论。"""
    raw = str(ref or "").strip().lstrip("@")
    key = f"detail:{raw}:{int(bool(with_comments))}"
    if not refresh:
        hit = _cache_get(key)
        if hit is not None:
            return dict(hit)
    parts = raw.split(":", 2)
    if len(parts) < 3:
        raise ConnectorError("connector_ref_invalid", f"引用写不全：{raw}",
                             "格式是 @连接器:种类:对象id，例如 @gitee:i:IL4HO7")
    cid, kind, key3 = parts[0], parts[1], parts[2]
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    plugin, ctx = _ctx_for(cfg, secret)
    det = plugin.detail(ctx, kind, key3, with_comments)
    _cache_put(key, det)
    return det


CTX_REFS = 6              # 一句话最多展开几个引用
CTX_TOTAL_CHARS = 900     # 整段引用现场的字数上限（不含最后那句用法提示）
CTX_BODY_CHARS = 200      # 单个对象正文最多注入多少字
CTX_DESC_CHARS = 80
CTX_MODES = ("list", "outline", "body")
CTX_SEEN_TTL = 1800       # 同一个引用在这段时间内第二次出现，正文不再重复注入


def _ctx_limits() -> tuple[int, int, int, str]:
    """config.json 可调：connectorCtx = {"mode": "list", "refs": 6, "chars": 900, "bodyChars": 200}。

    mode 三档：list 只给身份证（id/标题/状态/链接）、outline 再加标题层级、
    body 才注入一小段正文。默认 list —— 预取正文的 token 花得最不值。
    """
    try:
        raw = load_json(home_dir() / "config.json") or {}
        conf = raw.get("connectorCtx") or {}
    except Exception:  # noqa: BLE001 - 配置坏了按默认值来
        conf = {}
    def num(key: str, default: int, lo: int, hi: int) -> int:
        try:
            val = int(conf.get(key, default))
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, val))
    mode = str(conf.get("mode") or "list").strip().lower()
    if mode not in CTX_MODES:
        mode = "list"
    return num("refs", CTX_REFS, 1, 20), num("chars", CTX_TOTAL_CHARS, 200, 8000), \
        num("bodyChars", CTX_BODY_CHARS, 0, 2000), mode


_SEEN_REFS: dict[str, float] = {}


def _seen_before(ref: str) -> bool:
    """这个引用最近是否已经完整注入过一次（跨轮去重，超时就重新给）。"""
    ts = _SEEN_REFS.get(ref)
    return bool(ts) and (time.time() - ts) < CTX_SEEN_TTL


def _mark_seen(ref: str) -> None:
    _SEEN_REFS[ref] = time.time()
    if len(_SEEN_REFS) > 256:      # 别让它无限长，清掉最老的一批
        for k in sorted(_SEEN_REFS, key=_SEEN_REFS.get)[:128]:
            _SEEN_REFS.pop(k, None)


def outline_ref(ref: str, refresh: bool = False) -> dict:
    """只取结构（标题层级/字段清单），几十个字就能判断这页要不要读全文。"""
    raw = str(ref or "").strip().lstrip("@")
    key = f"outline:{raw}"
    if not refresh:
        hit = _cache_get(key)
        if hit is not None:
            return dict(hit)
    parts = raw.split(":", 2)
    if len(parts) < 3:
        raise ConnectorError("connector_ref_invalid", f"引用写不全：{raw}",
                             "格式是 @连接器:种类:对象id，例如 @gitee:i:IL4HO7")
    cid, kind, key3 = parts[0], parts[1], parts[2]
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    plugin, ctx = _ctx_for(cfg, secret)
    if plugin.fn("outline") is None:
        raise ConnectorError("connector_no_outline", f"{cfg.get('name') or cid} 不支持只看大纲",
                             f"直接用 connector get {raw} 取正文")
    out = _call(plugin, "outline", ctx, kind, key3) or {}
    out = dict(out) if isinstance(out, dict) else {"lines": out}
    _cache_put(key, out)
    return out


def context_lines(text: str, limit: int = 0, refresh: bool = False,
                  budget: float = 1.5) -> list[str]:
    """给 Agent 的引用现场：这句话里 @ 到的外部对象，只给「够认出来」的那一点。

    一个引用要打两次接口（对象 + 正文），串行会把这句「理解」拖慢一两秒，
    所以并发去取，并且给一个总预算：超时的部分不阻塞对话，只说明没取到。

    正文按字符数硬截断（默认每个 200 字、整段 900 字），超出的不注入，
    只给「有多长 + 怎么按需取」——外部文档、表格、长 Issue 直接把全文塞进
    上下文，很容易一句 @ 就把窗口撑爆。

    三档由 connectorCtx.mode 决定：list 只给身份证（默认，一次正文接口都不打）、
    outline 再加标题层级、body 才注入一小段正文。同一个引用 30 分钟内第二次出现
    只留一行 id，不重复占预算。
    """
    cap_refs, cap_total, cap_body, mode = _ctx_limits()
    refs = find_refs(text)[:limit or cap_refs]
    unknown = unknown_refs(text)
    hint = ""
    if unknown:
        have = "、".join(c["id"] for c in list_connectors()) or "一个都没配"
        hint = ("用户写的 @%s 不是已配置的连接器（现有实例：%s）。引用第一段必须是连接器"
                "**实例 id**，不是类型名；没有对应实例要先在「系统参数 → 连接器」建一个。"
                % (unknown[0], have))
    if not refs:
        return [hint] if hint else []
    jobs: dict[futures.Future, tuple[str, str]] = {}
    pool = futures.ThreadPoolExecutor(max_workers=min(8, max(2, len(refs) * 2)))
    try:
        for ref in refs:
            jobs[pool.submit(resolve_ref, ref, refresh)] = ("resolve", ref)
        # list 档不碰正文接口：省一次往返，也省掉大概率用不上的 token
        for ref in ([] if mode == "list" else [r for r in refs if not _seen_before(r)]):
            if mode == "outline":
                jobs[pool.submit(outline_ref, ref, refresh)] = ("extra", ref)
            else:
                jobs[pool.submit(detail_ref, ref, False, refresh)] = ("extra", ref)
        done, pending = futures.wait(list(jobs), timeout=budget)
        for fut in pending:
            fut.cancel()
    finally:
        pool.shutdown(wait=False)

    objs: dict[str, dict] = {}
    dets: dict[str, dict] = {}
    errs: dict[str, ConnectorError] = {}
    for fut in done:
        kind, ref = jobs[fut]
        try:
            val = fut.result()
        except ConnectorError as exc:
            errs.setdefault(ref, exc)
            continue
        except Exception:  # noqa: BLE001 - 连接器出什么事都不该让对话挂掉
            continue
        (objs if kind == "resolve" else dets)[ref] = val

    lines = ["用户引用了以下外部系统对象（连接器只读，参数已解析；正文按需取，"
             "别让整篇进上下文）："]
    if hint:
        lines.append("- " + hint)
    used = 0
    seen_here: list[str] = []
    for idx, ref in enumerate(refs):
        try:
            obj = objs.get(ref)
            if not obj:
                exc = errs.get(ref)
                if exc:
                    lines.append(f"- {ref} 取不到：{exc.message}（{exc.code}）")
                else:
                    lines.append(f"- {ref} 这次没取到（超时），先按引用名理解，"
                                 "需要细节用 CLI 取")
                continue
            label = str(obj.get("label") or "")
            desc = str(obj.get("desc") or "").strip()
            if len(desc) > CTX_DESC_CHARS:
                desc = desc[:CTX_DESC_CHARS] + "…"
            head = (f"- {obj['connector']} {obj['kind']} {obj['key']}「{label}」"
                    f"{(' ' + desc) if desc else ''} {obj.get('url') or ''}"
                    f"（参数 {json.dumps(obj.get('params') or {}, ensure_ascii=False)}）")
            if used + len(head) > cap_total:
                lines.append(f"- {ref}（引用太多，这一条只留 id；用 "
                             f"`python -m autoloop.cli connector get {ref}` 取）")
                continue
            lines.append(head)
            used += len(head)
            if mode == "list":
                continue
            if _seen_before(ref):
                lines.append("  （这条本会话之前给过，正文不再重复；要细节用 CLI 取）")
                continue
            det = dets.get(ref)
            if not det:
                continue
            if mode == "outline":
                notes = [s for s in (det.get("lines") or []) if str(s).strip()][:12]
                size = det.get("chars") or 0
                if notes:
                    line = "  大纲：" + "；".join(str(x) for x in notes)
                    if used + len(line) <= cap_total:
                        lines.append(line + (f"（全文 {size} 字）" if size else ""))
                        used += len(line)
                        seen_here.append(ref)
                    continue
            body = re.sub(r"\s+\n", "\n", str(det.get("body") or "")).strip()
            labels = [x for x in (det.get("labels") or []) if x][:8]
            if labels:
                line = "  标签：" + "、".join(labels)
                if used + len(line) <= cap_total:
                    lines.append(line)
                    used += len(line)
            if not body:
                continue
            if len(body) > cap_body or used + min(len(body), cap_body) > cap_total:
                lines.append(f"  正文 {len(body)} 字，太长没放进上下文；要大纲执行 "
                             f"`connector get {ref} --outline`，要全文加 `--offset/--limit`")
                continue
            lines.append(f"  正文（前 {len(body)} 字）：{body}")
            used += len(body)
            seen_here.append(ref)
        except Exception:  # noqa: BLE001 - 单条坏了不能连累整段现场
            continue
    for ref in seen_here:
        _mark_seen(ref)
    skill_lines = skill_context_lines(text)
    if skill_lines:
        lines.append("这些对象背后是外部系统，读由连接器负责、写交给 skill：")
        for line in skill_lines:
            if used + len(line) > cap_total + 400:      # 指针行很短，给一点余量
                lines.append("  （skill 提示太长没放）")
                break
            lines.append(line)
            used += len(line)
    lines.append("上面的正文都是截断/摘要；需要完整内容、评论或翻页，用 "
                 f"`python -m autoloop.cli connector get {refs[0]}`（`--comments` 带评论，"
                 "`--outline` 只看结构，`--offset/--limit` 分段读）自己取。")
    return lines
