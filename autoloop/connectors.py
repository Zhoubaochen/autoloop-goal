"""连接器：把外部系统接进来，给会话里的 @ 引用和 Agent 提供同一套对象。

一条连接器就一个目录：<home>/connectors/<id>/connector.json（配置）+
secret.json（令牌，权限 600，列表接口只回末四位）。对象统一成 Ref：

    {"ref": "gitee:i:IL4HO7", "connector": "gitee", "kind": "i", "key": "IL4HO7",
     "label": "...", "desc": "...", "url": "...", "params": {...}}

一期只读：探活、检索、按 key 取单条。写操作不进这里。
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent import futures
from pathlib import Path

from .config import home_dir

TIMEOUT = 12.0

# 连接器类型：界面上的类型卡、默认地址、能引用的对象种类都从这里出
TYPES = {
    "gitee": {
        "label": "Gitee",
        "host": "gitee.com",
        "baseUrl": "https://gitee.com/api/v5",
        "auth": "token",
        "tokenHint": "只读就好：令牌只勾 projects 的读权限，别给全权限",
        "kinds": [
            {"id": "p", "label": "仓库"},
            {"id": "i", "label": "Issue"},
            {"id": "mr", "label": "合并请求"},
        ],
    },
    "sqlite": {
        "label": "SQLite",
        "host": "",
        "baseUrl": "",
        "auth": "none",
        "tokenHint": "只读打开（mode=ro），只跑 SELECT，写一律拒绝",
        "kinds": [
            {"id": "t", "label": "表"},
            {"id": "v", "label": "视图"},
        ],
        # 表单按类型换标签：这个类型的「地址」是文件路径，没有仓库也没有令牌
        "fields": {
            "baseUrl": {"label": "数据库文件", "placeholder": "C:\\path\\to\\your.sqlite3"},
            "defaultRepo": {"hidden": True},
            "token": {"hidden": True},
        },
    },
    # CNB 公网是 api.cnb.cool，内网是自家域名 + /api：地址一律走配置，不写死
    "cnb": {
        "label": "CNB",
        "host": "cnb.cool",
        "baseUrl": "https://api.cnb.cool",
        "auth": "token",
        "tokenHint": "只读令牌就够（repo-issue:r / repo-pull:r）；内网实例把地址改成 https://<你的域名>/api",
        "kinds": [
            {"id": "p", "label": "仓库"},
            {"id": "i", "label": "Issue"},
            {"id": "pr", "label": "合并请求"},
        ],
        "fields": {
            "baseUrl": {"label": "API 地址",
                        "placeholder": "https://api.cnb.cool 或内网 https://cnb.corp.com/api"},
            "defaultRepo": {"label": "默认仓库", "placeholder": "组织/仓库"},
        },
    },
    # WPS 云文档走 AirScript Webhook：地址、文件 ID、脚本 ID 全是配置项
    "wps": {
        "label": "WPS 云文档",
        "host": "kdocs.cn",
        "baseUrl": "https://www.kdocs.cn",
        "auth": "token",
        "tokenHint": "AirScript 脚本令牌（脚本页「生成 API 令牌」）；内网把地址改成 https://kdocs.corp.com",
        "kinds": [
            {"id": "t", "label": "数据表"},
        ],
        "fields": {
            "baseUrl": {"label": "服务地址",
                        "placeholder": "https://www.kdocs.cn 或内网 https://kdocs.corp.com"},
            "defaultRepo": {"label": "文件ID/脚本ID", "placeholder": "file_id/script_id"},
        },
    },
    # 内网 Confluence（数据中心版）：账号 + 密码走基本认证，站点地址是配置
    "confluence": {
        "label": "Confluence",
        "host": "",
        "baseUrl": "https://wiki.example.com",
        "auth": "password",
        "tokenHint": "内网 Confluence 用账号密码（不是 API Token）；建议给只读账号",
        "kinds": [
            {"id": "p", "label": "页面"},
            {"id": "s", "label": "空间"},
        ],
        "fields": {
            "baseUrl": {"label": "站点地址", "placeholder": "https://wiki.corp.example.com"},
            "defaultRepo": {"label": "默认空间", "placeholder": "SPACE"},
            "user": {"label": "用户名", "placeholder": "域账号，例如 zhangsan"},
            "token": {"label": "密码", "placeholder": "留空表示不改"},
        },
    },
}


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
    out["typeLabel"] = (TYPES.get(str(cfg.get("type") or "")) or {}).get("label", cfg.get("type") or "")
    # 探测结论会过期：改过令牌/网络变了，上次的「通过」就不再作数
    probe = out.get("lastProbe")
    if isinstance(probe, dict) and probe:
        ts = probe.get("ts")
        out["lastProbe"] = dict(probe)
        out["lastProbe"]["stale"] = (
            (time.time() - float(ts) > PROBE_TTL) if isinstance(ts, (int, float)) else True)
    out["tokenHint"] = (TYPES.get(str(cfg.get("type") or "")) or {}).get("tokenHint", "")
    out["auth"] = (TYPES.get(str(cfg.get("type") or "")) or {}).get("auth", "")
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
        raise ConnectorError("connector_type_unknown", f"不支持的连接器类型：{typ or '（空）'}",
                             "现在支持：" + "、".join(TYPES.keys()))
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


# ---------------------------------------------------------------- HTTP

def _http(url: str, params: dict | None = None, headers: dict | None = None) -> tuple[object, dict]:
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "autoloop-connector",
                                               "Accept": "application/json",
                                               **(headers or {})})
    return _send(req)


def _http_post(url: str, payload: dict, headers: dict | None = None) -> tuple[object, dict]:
    """JSON POST：AirScript 的 sync_task 只吃 POST，GET 一律 405。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"User-Agent": "autoloop-connector",
                                          "Accept": "application/json",
                                          "Content-Type": "application/json",
                                          **(headers or {})})
    return _send(req)


def _send(req: urllib.request.Request) -> tuple[object, dict]:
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
        if exc.code in (401, 403):
            raise ConnectorError("connector_auth", f"认证失败（HTTP {exc.code}）",
                                 "换一个令牌，或确认这个令牌有读权限", 401) from exc
        if exc.code == 404:
            raise ConnectorError("connector_not_found", "对象或地址不存在（HTTP 404）",
                                 "检查地址、仓库名、编号", 404) from exc
        raise ConnectorError("connector_http", f"HTTP {exc.code}：{detail}",
                             "看一眼地址对不对，再试一次", 502) from exc
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        raise ConnectorError("connector_unreachable", f"连不上：{type(exc).__name__}",
                             "检查网络或代理，再点一次", 502) from exc


# ---------------------------------------------------------------- Gitee

def _gitee(cfg: dict, path: str, params: dict | None = None,
           token: str | None = None) -> tuple[object, dict]:
    base = str(cfg.get("baseUrl") or TYPES["gitee"]["baseUrl"]).rstrip("/")
    q = dict(params or {})
    if token:
        q["access_token"] = token
    _throttle(str(cfg.get("id") or "gitee"))
    try:
        return _http(base + path, q)
    except ConnectorError as exc:
        # 被限流就退一步再来一次，别让一次 429 直接变成「连接器坏了」
        if exc.status == 502 and "429" in str(exc.message):
            time.sleep(1.2)
            _throttle(str(cfg.get("id") or "gitee"))
            return _http(base + path, q)
        raise


def _repo_of(cfg: dict, key: str = "") -> tuple[str, str]:
    """把「owner/repo#12」拆成 (repo, 12)。没带仓库就用连接器的默认仓库。"""
    raw = str(key or "").strip()
    if "#" in raw:
        repo, _, rest = raw.partition("#")
        return repo.strip() or str(cfg.get("defaultRepo") or ""), rest.strip()
    return str(cfg.get("defaultRepo") or ""), raw


def _gitee_probe(cfg: dict, secret: dict) -> list[dict]:
    token = str((secret or {}).get("token") or "")
    steps: list[dict] = []

    def step(key: str, label: str, ok, detail: str, ms: int = 0) -> None:
        steps.append({"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms})

    t0 = time.time()
    try:
        _gitee(cfg, "/user", {})
        reach = "HTTP 200"
    except ConnectorError as exc:
        # 401/403 也算连通：网络是通的，只是没带令牌
        if exc.code in ("connector_auth", "connector_not_found"):
            reach = f"HTTP {401 if exc.code == 'connector_auth' else 404}"
        else:
            step("reach", "连通", False, exc.message)
            step("auth", "认证", None, "未执行")
            step("repo", "仓库", None, "未执行")
            step("object", "对象", None, "未执行")
            return steps
    step("reach", "连通", True, reach, int((time.time() - t0) * 1000))

    if not token:
        step("auth", "认证", None, "没配令牌，只能读公开仓库")
    else:
        t0 = time.time()
        try:
            user, _ = _gitee(cfg, "/user", {}, token)
            who = str((user or {}).get("login") or (user or {}).get("name") or "已认证")
            step("auth", "认证", True, f"已认证为 {who}", int((time.time() - t0) * 1000))
        except ConnectorError as exc:
            step("auth", "认证", False, exc.message + "｜" + exc.hint)
            step("repo", "仓库", None, "未执行")
            step("object", "对象", None, "未执行")
            return steps

    repo = str(cfg.get("defaultRepo") or "")
    if not repo:
        step("repo", "仓库", None, "没填默认仓库")
        step("object", "对象", None, "未执行")
        return steps
    t0 = time.time()
    try:
        info, _ = _gitee(cfg, "/repos/" + repo, {}, token)
        private = "私有" if (info or {}).get("private") else "公开"
        step("repo", "仓库", True, f"{repo}（{private}）", int((time.time() - t0) * 1000))
    except ConnectorError as exc:
        step("repo", "仓库", False, exc.message + "｜" + exc.hint)
        step("object", "对象", None, "未执行")
        return steps

    t0 = time.time()
    try:
        items, _ = _gitee(cfg, f"/repos/{repo}/issues",
                          {"state": "all", "per_page": 5, "sort": "updated"}, token)
        rows = [r for r in (items or []) if not r.get("pull_request")]
        sample = f"，样例：{rows[0].get('number') or rows[0].get('id')}" if rows else ""
        step("object", "对象", True, f"读到 {len(rows)} 条 issue{sample}", int((time.time() - t0) * 1000))
    except ConnectorError as exc:
        step("object", "对象", False, exc.message + "｜" + exc.hint)
    return steps


def _gitee_search(cfg: dict, secret: dict, kind: str, q: str, limit: int = 20) -> list[dict]:
    token = str((secret or {}).get("token") or "")
    cid = str(cfg.get("id") or "")
    ql = str(q or "").strip().lower()
    repo, _ = _repo_of(cfg, q)
    out: list[dict] = []

    if kind == "p":
        if token:
            data, _ = _gitee(cfg, "/user/repos", {"per_page": 100, "sort": "updated"}, token)
        else:
            owner = (str(cfg.get("defaultRepo") or "").split("/") or [""])[0]
            if not owner:
                raise ConnectorError("connector_need_repo", "没配默认仓库，也没令牌，列不出仓库",
                                     "填一个默认仓库，例如 owner/repo")
            data, _ = _gitee(cfg, f"/users/{owner}/repos", {"per_page": 100}, token)
        for r in data or []:
            full = str(r.get("full_name") or r.get("name") or "")
            if ql and ql not in full.lower() and ql not in str(r.get("description") or "").lower():
                continue
            out.append(make_ref(cfg["id"], "p", full,
                                label=full,
                                desc=("私有" if r.get("private") else "公开")
                                     + (" · " + str(r.get("language")) if r.get("language") else ""),
                                url=str(r.get("html_url") or ""),
                                params={"repo": full}))
            if len(out) >= limit:
                break
        return out

    if not repo:
        raise ConnectorError("connector_need_repo", "还没定在哪个仓库里找",
                             "在连接器里填默认仓库，或按 owner/repo#编号 写全")
    if kind == "i":
        data, _ = _gitee(cfg, f"/repos/{repo}/issues",
                         {"state": "all", "per_page": 100, "sort": "updated"}, token)
        for r in data or []:
            if r.get("pull_request"):
                continue
            num = str(r.get("number") or r.get("id") or "")
            title = str(r.get("title") or "")
            if ql and ql not in num.lower() and ql not in title.lower():
                continue
            out.append(make_ref(cfg["id"], "i", num,
                                label=f"#{num} {title}",
                                desc=" · ".join(x for x in [
                                    str(r.get("state") or ""),
                                    str(((r.get("assignee") or {}).get("login")) or "未指派"),
                                    str(r.get("updated_at") or "")[:10]] if x),
                                url=str(r.get("html_url") or ""),
                                params={"repo": repo, "number": num}))
            if len(out) >= limit:
                break
        return out

    if kind == "mr":
        data, _ = _gitee(cfg, f"/repos/{repo}/pulls",
                         {"state": "all", "per_page": 100}, token)
        for r in data or []:
            num = str(r.get("number") or r.get("id") or "")
            title = str(r.get("title") or "")
            if ql and ql not in num.lower() and ql not in title.lower():
                continue
            out.append(make_ref(cfg["id"], "mr", num,
                                label=f"!{num} {title}",
                                desc=" · ".join(x for x in [
                                    str(r.get("state") or ""),
                                    str((r.get("head") or {}).get("label") or ""),
                                    str(r.get("updated_at") or "")[:10]] if x),
                                url=str(r.get("html_url") or ""),
                                params={"repo": repo, "number": num}))
            if len(out) >= limit:
                break
        return out

    raise ConnectorError("connector_kind_unknown", f"这个连接器没有对象种类 {kind}", "", 400)


def _gitee_resolve(cfg: dict, secret: dict, kind: str, key: str) -> dict:
    token = str((secret or {}).get("token") or "")
    cid = str(cfg.get("id") or "")
    if kind == "p":
        repo = str(key or "").strip()
        if not repo:
            raise ConnectorError("connector_key_empty", "没给仓库名", "写成 owner/repo")
        data, _ = _gitee(cfg, f"/repos/{repo}", {}, token)
        return make_ref(cid, "p", repo, label=str(data.get("full_name") or repo),
                        desc=("私有" if data.get("private") else "公开")
                             + " · ★" + str(data.get("stargazers_count") or 0),
                        url=str(data.get("html_url") or ""), params={"repo": repo})
    repo, num = _repo_of(cfg, key)
    if not repo:
        raise ConnectorError("connector_need_repo", "还没定在哪个仓库里找",
                             "在连接器里填默认仓库，或按 owner/repo#编号 写全")
    if not num:
        raise ConnectorError("connector_key_empty", "没给编号", "例如 @gitee:i:IL4HO7")
    if kind == "i":
        data, _ = _gitee(cfg, f"/repos/{repo}/issues/{num}", {}, token)
        return make_ref(cid, "i", num,
                        label=f"#{num} {data.get('title') or ''}".strip(),
                        desc=" · ".join(x for x in [
                            str(data.get("state") or ""),
                            str(((data.get("assignee") or {}).get("login")) or "未指派"),
                            str(data.get("updated_at") or "")[:10]] if x),
                        url=str(data.get("html_url") or ""),
                        params={"repo": repo, "number": num})
    if kind == "mr":
        data, _ = _gitee(cfg, f"/repos/{repo}/pulls/{num}", {}, token)
        return make_ref(cid, "mr", num,
                        label=f"!{num} {data.get('title') or ''}".strip(),
                        desc=" · ".join(x for x in [
                            str(data.get("state") or ""),
                            str((data.get("head") or {}).get("label") or ""),
                            str(data.get("updated_at") or "")[:10]] if x),
                        url=str(data.get("html_url") or ""),
                        params={"repo": repo, "number": num})
    raise ConnectorError("connector_kind_unknown", f"这个连接器没有对象种类 {kind}", "", 400)


def _gitee_detail(cfg: dict, secret: dict, kind: str, key: str,
                  with_comments: bool = False) -> dict:
    """取一条对象的正文（Issue 描述 / PR 描述 / 仓库简介），可选带上评论。

    引用卡只放标题和状态，Agent 想回答「这条到底说了什么」就得读正文，
    所以这里把正文和评论取回来，供提示词和 CLI 用。
    """
    token = str((secret or {}).get("token") or "")
    cid = str(cfg.get("id") or "")
    if kind == "p":
        repo = str(key or "").strip()
        data, _ = _gitee(cfg, f"/repos/{repo}", {}, token)
        return {"ref": f"{cid}:p:{repo}", "label": str(data.get("full_name") or repo),
                "url": str(data.get("html_url") or ""),
                "body": str(data.get("description") or ""), "comments": []}

    repo, num = _repo_of(cfg, key)
    if not repo:
        raise ConnectorError("connector_need_repo", "还没定在哪个仓库里找",
                             "在连接器里填默认仓库，或按 owner/repo#编号 写全")
    if not num:
        raise ConnectorError("connector_key_empty", "没给编号", "例如 @gitee:i:IL4HO7")
    path = f"/repos/{repo}/issues/{num}" if kind == "i" else f"/repos/{repo}/pulls/{num}"
    data, _ = _gitee(cfg, path, {}, token)
    out = {
        "ref": f"{cid}:{kind}:{num}",
        "label": str(data.get("title") or f"#{num}"),
        "url": str(data.get("html_url") or ""),
        "state": str(data.get("state") or ""),
        "labels": [str((x or {}).get("name") or "") for x in (data.get("labels") or [])],
        "body": str(data.get("body") or ""),
        "comments": [],
    }
    if with_comments:
        try:
            rows, _ = _gitee(cfg, path + "/comments", {"per_page": 30}, token)
            for r in (rows or [])[:20]:
                out["comments"].append({
                    "user": str(((r.get("user") or {}).get("login")) or ""),
                    "at": str(r.get("created_at") or "")[:19].replace("T", " "),
                    "body": str(r.get("body") or ""),
                })
        except ConnectorError:
            # 评论取不到不算失败：正文已经拿到了
            pass
    return out


# ---------------------------------------------------------------- SQLite
#
# 项目自己的库也想被「@」到：一张表就是一条对象，取回来是表名、行数、列、
# 建表语句和前几行样例。一律 mode=ro 打开，只跑 SELECT——写不进这个文件。

SQLITE_ROWS = 5          # 正文里给几行样例
SQLITE_CELL = 60         # 单元格截断，免得太宽把提示词撑爆


def _sqlite_file(cfg: dict) -> Path:
    """配置里的「地址」就是库文件路径；相对路径按数据目录算。"""
    raw = str(cfg.get("baseUrl") or "").strip()
    if raw.startswith("file:"):
        raw = urllib.parse.unquote(urllib.parse.urlparse(raw).path)
        if re.match(r"^/[A-Za-z]:", raw):   # file:///C:/x → C:/x
            raw = raw[1:]
    raw = os.path.expanduser(raw)
    if not raw:
        raise ConnectorError("connector_path_empty", "还没填数据库文件",
                             "在连接器里填 .sqlite3 文件的路径，例如 C:\\path\\x.sqlite3")
    p = Path(raw)
    if not p.is_absolute():
        p = home_dir() / p
    return p


def _sqlite_open(cfg: dict):
    import sqlite3

    p = _sqlite_file(cfg)
    if not p.is_file():
        raise ConnectorError("connector_not_found", f"找不到数据库文件：{p}",
                             "确认路径写对了，且文件是 .sqlite3 / .db", 404)
    try:
        conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise ConnectorError("connector_sqlite_open", f"打不开这个库：{exc}",
                             "确认它是 SQLite 库、当前账号有读权限", 400) from exc
    conn.row_factory = sqlite3.Row
    return conn


def _qident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _sqlite_objects(conn) -> list[dict]:
    rows = conn.execute(
        "select name, type, sql from sqlite_master "
        "where type in ('table','view') and name not like 'sqlite_%' "
        "order by type, name").fetchall()
    return [dict(r) for r in rows]


def _cell(v) -> str:
    if v is None:
        return "NULL"
    s = str(v).replace("\n", " ⏎ ")
    return s[:SQLITE_CELL] + ("…" if len(s) > SQLITE_CELL else "")


def _sqlite_probe(cfg: dict, secret: dict) -> list[dict]:
    steps: list[dict] = []

    def step(key: str, label: str, ok, detail: str, ms: int = 0) -> None:
        steps.append({"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms})

    t0 = time.time()
    try:
        p = _sqlite_file(cfg)
    except ConnectorError as exc:
        step("path", "文件", False, exc.message)
        return steps
    if not p.is_file():
        step("path", "文件", False, f"没有这个文件：{p}")
        return steps
    step("path", "文件", True, f"{p.name} · {max(1, round(p.stat().st_size / 1024))} KB",
         int((time.time() - t0) * 1000))

    t0 = time.time()
    try:
        conn = _sqlite_open(cfg)
    except ConnectorError as exc:
        step("open", "打开", False, exc.message + "｜" + exc.hint)
        step("read", "读表", None, "未执行")
        step("write", "写保护", None, "未执行")
        return steps
    try:
        step("open", "打开", True, "只读打开（mode=ro）", int((time.time() - t0) * 1000))

        t0 = time.time()
        try:
            ver = conn.execute("select sqlite_version()").fetchone()[0]
            objs = _sqlite_objects(conn)
            tables = [o for o in objs if o["type"] == "table"]
            views = [o for o in objs if o["type"] == "view"]
            sample = tables[0]["name"] if tables else ""
            step("read", "读表", True,
                 f"SQLite {ver} · {len(tables)} 张表 / {len(views)} 个视图"
                 + (f"，样例：{sample}" if sample else ""),
                 int((time.time() - t0) * 1000))
        except Exception as exc:  # noqa: BLE001 - 读不动就是坏库
            step("read", "读表", False, str(exc)[:160])

        t0 = time.time()
        try:
            conn.execute("create table _probe_write(x integer)")
            step("write", "写保护", False, "这个库能被写进去，只读没生效")
        except Exception:  # noqa: BLE001 - 写失败才是对的
            step("write", "写保护", True, "写入被拒绝（只读连接）",
                 int((time.time() - t0) * 1000))
    finally:
        conn.close()
    return steps


def _sqlite_search(cfg: dict, secret: dict, kind: str, q: str, limit: int = 20) -> list[dict]:
    cid = str(cfg.get("id") or "")
    want = "view" if kind == "v" else "table"
    ql = str(q or "").strip().lower()
    conn = _sqlite_open(cfg)
    try:
        objs = [o for o in _sqlite_objects(conn) if o["type"] == want]
        if ql:
            objs = [o for o in objs if ql in o["name"].lower()]
        out = []
        for o in objs[:limit]:
            try:
                n = conn.execute(f"select count(*) from {_qident(o['name'])}").fetchone()[0]
                desc = f"{n} 行"
            except Exception:  # noqa: BLE001 - 个别表算不动不影响别的
                n, desc = None, "行数没算出来"
            out.append(make_ref(cid, kind, o["name"], label=o["name"], desc=desc,
                                params={"table": o["name"], "rows": n}))
        return out
    finally:
        conn.close()


def _sqlite_resolve(cfg: dict, secret: dict, kind: str, key: str) -> dict:
    cid = str(cfg.get("id") or "")
    name = str(key or "").strip()
    conn = _sqlite_open(cfg)
    try:
        row = conn.execute(
            "select name, type from sqlite_master where name=? and type in ('table','view')",
            (name,)).fetchone()
        if not row:
            raise ConnectorError("connector_not_found", f"库里没有 {name}",
                                 "先看有哪些表：@连接器:t: 后面不写内容会列出全部", 404)
        try:
            n = conn.execute(f"select count(*) from {_qident(name)}").fetchone()[0]
        except Exception:  # noqa: BLE001
            n = None
        cols = [str(r["name"]) for r in conn.execute(f"pragma table_info({_qident(name)})")]
        what = "视图" if row["type"] == "view" else "表"
        return make_ref(cid, kind, name, label=name,
                        desc=f"{what} · {n if n is not None else '?'} 行 · {len(cols)} 列",
                        params={"table": name, "rows": n, "columns": cols})
    finally:
        conn.close()


def _sqlite_detail(cfg: dict, secret: dict, kind: str, key: str,
                   with_comments: bool = False) -> dict:
    cid = str(cfg.get("id") or "")
    name = str(key or "").strip()
    conn = _sqlite_open(cfg)
    try:
        row = conn.execute("select sql from sqlite_master where name=? and type in ('table','view')",
                           (name,)).fetchone()
        if not row:
            raise ConnectorError("connector_not_found", f"库里没有 {name}",
                                 "先看有哪些表：@连接器:t: 后面不写内容会列出全部", 404)
        cols = [str(r["name"]) for r in conn.execute(f"pragma table_info({_qident(name)})")]
        lines = [f"列（{len(cols)}）：" + "、".join(cols)]
        ddl = str(row["sql"] or "").strip()
        if ddl:
            lines.append("结构：" + re.sub(r"\s+", " ", ddl)[:600])
        try:
            rows = conn.execute(
                f"select * from {_qident(name)} limit {SQLITE_ROWS}").fetchall()
            if rows:
                lines.append(f"前 {len(rows)} 行：")
                for r in rows:
                    d = dict(r)
                    lines.append("  " + " | ".join(f"{k}={_cell(v)}" for k, v in d.items()))
            else:
                lines.append("这张表没有数据")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"取样例失败：{str(exc)[:120]}")
        return {"ref": f"{cid}:{kind}:{name}", "label": name, "url": "", "state": "",
                "labels": [], "body": "\n".join(lines), "comments": []}
    finally:
        conn.close()


# ---------------------------------------------------------------- CNB
#
# CNB 的 OpenAPI 是 /{repo}/-/issues、/{repo}/-/pulls 这一套，令牌走 Bearer。
# 公网端点是 api.cnb.cool，内网是「自家域名 + /api」——所以地址、默认仓库
# 全部来自连接器配置，代码里不留死域名。

CNB_PAGE = 50


def _base_of(cfg: dict, typ: str) -> str:
    """地址没写协议就补 https：内网常常只填一个域名。"""
    raw = str(cfg.get("baseUrl") or TYPES[typ]["baseUrl"]).strip().rstrip("/")
    if raw and not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    return raw


def _cnb_web(cfg: dict) -> str:
    """从 API 地址推网页地址：api.cnb.cool → cnb.cool，xxx/api → xxx。"""
    base = _base_of(cfg, "cnb")
    base = re.sub(r"/api$", "", base)
    return re.sub(r"^(https?://)api\.", r"\1", base, flags=re.I)


def _cnb(cfg: dict, path: str, params: dict | None = None,
         token: str | None = None) -> tuple[object, dict]:
    headers = {"X-CNB-Client": "autoloop"}
    if token:
        headers["Authorization"] = "Bearer " + token
    _throttle(str(cfg.get("id") or "cnb"))
    return _http(_base_of(cfg, "cnb") + path, params, headers)


def _cnb_rows(data) -> list[dict]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("data", "list", "items", "records"):
            rows = data.get(key)
            if isinstance(rows, list):
                return [r for r in rows if isinstance(r, dict)]
        if data.get("number") or data.get("title"):
            return [data]
    return []


def _cnb_total(data, headers: dict) -> int | None:
    for raw in ((headers or {}).get("x-cnb-total"), (data or {}).get("total") if isinstance(data, dict) else None):
        try:
            if raw not in (None, ""):
                return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def _cnb_who(obj: dict) -> str:
    for key in ("username", "name", "login", "nickname"):
        val = obj.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _cnb_author(row: dict) -> str:
    for key in ("author", "creator", "user"):
        who = _cnb_who(row.get(key) or {}) if isinstance(row.get(key), dict) else str(row.get(key) or "")
        if who:
            return who
    return ""


def _cnb_labels(row: dict) -> list[str]:
    out = []
    for item in row.get("labels") or []:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("title") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            out.append(name)
    return out


def _cnb_repo_of(cfg: dict, key: str = "") -> tuple[str, str]:
    """「org/repo#12」拆成 (org/repo, 12)；不带仓库就用默认仓库。"""
    raw = str(key or "").strip()
    if "#" in raw:
        repo, _, num = raw.partition("#")
        return repo.strip() or str(cfg.get("defaultRepo") or ""), num.strip()
    return str(cfg.get("defaultRepo") or ""), raw


def _cnb_need_repo(cfg: dict) -> str:
    repo = str(cfg.get("defaultRepo") or "").strip()
    if not repo:
        raise ConnectorError("connector_need_repo", "还没定在哪个仓库里找",
                             "在连接器里填默认仓库，或按 组织/仓库#编号 写全")
    return repo


def _cnb_issue_ref(cfg: dict, row: dict, kind: str) -> dict:
    cid = str(cfg.get("id") or "")
    repo = str(row.get("repo") or cfg.get("defaultRepo") or "")
    num = str(row.get("number") or row.get("id") or "")
    title = str(row.get("title") or "")
    head = "#" if kind == "i" else "!"
    desc = " · ".join(x for x in [
        str(row.get("state") or ""),
        _cnb_author(row) or "未指派",
        str(row.get("updated_at") or row.get("updatedAt") or "")[:10]] if x)
    return make_ref(cid, kind, num,
                    label=f"{head}{num} {title}".strip(),
                    desc=desc,
                    url=f"{_cnb_web(cfg)}/{repo}/-/{'issues' if kind == 'i' else 'pulls'}/{num}"
                        if repo and num else "",
                    params={"repo": repo, "number": num})


def _cnb_probe(cfg: dict, secret: dict) -> list[dict]:
    token = str((secret or {}).get("token") or "")
    steps: list[dict] = []

    def step(key: str, label: str, ok, detail: str, ms: int = 0) -> None:
        steps.append({"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms})

    t0 = time.time()
    try:
        _cnb(cfg, "/user/repos", {"page": 1, "page_size": 1})
        reach = "HTTP 200"
    except ConnectorError as exc:
        # 401/403 也算连通：网络是通的，只是没带令牌
        if exc.code in ("connector_auth", "connector_not_found"):
            reach = f"HTTP {401 if exc.code == 'connector_auth' else 404}"
            if exc.code == "connector_not_found":
                reach = "HTTP 404（地址路径可能不对，内网一般是 域名/api）"
        else:
            step("reach", "连通", False, exc.message)
            step("auth", "认证", None, "未执行")
            step("repo", "仓库", None, "未执行")
            step("object", "对象", None, "未执行")
            return steps
    step("reach", "连通", True, reach, int((time.time() - t0) * 1000))

    if not token:
        step("auth", "认证", None, "没配令牌，只能读公开仓库")
    else:
        t0 = time.time()
        try:
            data, headers = _cnb(cfg, "/user/repos", {"page": 1, "page_size": 1}, token)
            total = _cnb_total(data, headers)
            step("auth", "认证", True, f"令牌可用，可见 {total if total is not None else len(_cnb_rows(data))} 个仓库",
                 int((time.time() - t0) * 1000))
        except ConnectorError as exc:
            step("auth", "认证", False, exc.message + "｜" + exc.hint)
            step("repo", "仓库", None, "未执行")
            step("object", "对象", None, "未执行")
            return steps

    repo = str(cfg.get("defaultRepo") or "")
    if not repo:
        step("repo", "仓库", None, "没填默认仓库")
        step("object", "对象", None, "未执行")
        return steps
    t0 = time.time()
    try:
        _cnb(cfg, f"/{repo}/-/issues", {"page": 1, "page_size": 1}, token)
        step("repo", "仓库", True, repo, int((time.time() - t0) * 1000))
    except ConnectorError as exc:
        step("repo", "仓库", False, exc.message + "｜" + exc.hint)
        step("object", "对象", None, "未执行")
        return steps

    t0 = time.time()
    try:
        data, headers = _cnb(cfg, f"/{repo}/-/issues", {"page": 1, "page_size": 3}, token)
        rows = _cnb_rows(data)
        total = _cnb_total(data, headers)
        sample = f"，样例：#{rows[0].get('number')}" if rows else ""
        step("object", "对象", True,
             f"读到 {total if total is not None else len(rows)} 条 issue{sample}",
             int((time.time() - t0) * 1000))
    except ConnectorError as exc:
        step("object", "对象", False, exc.message + "｜" + exc.hint)
    return steps


def _cnb_search(cfg: dict, secret: dict, kind: str, q: str, limit: int = 20) -> list[dict]:
    token = str((secret or {}).get("token") or "")
    ql = str(q or "").strip()
    out: list[dict] = []

    if kind == "p":
        if not token:
            raise ConnectorError("connector_need_token", "列仓库要令牌",
                                 "填一个只读令牌，或直接写 组织/仓库 全名引用")
        data, _ = _cnb(cfg, "/user/repos", {"page": 1, "page_size": 100}, token)
        for r in _cnb_rows(data):
            full = str(r.get("path") or r.get("full_name") or r.get("name") or "")
            if ql and ql.lower() not in full.lower():
                continue
            out.append(make_ref(cfg["id"], "p", full, label=full,
                                desc=" · ".join(x for x in [
                                    "私有" if r.get("private") else "公开",
                                    str(r.get("description") or "")[:40]] if x),
                                url=f"{_cnb_web(cfg)}/{full}" if full else "",
                                params={"repo": full}))
            if len(out) >= limit:
                break
        return out

    repo = _cnb_need_repo(cfg)
    path = f"/{repo}/-/issues" if kind == "i" else f"/{repo}/-/pulls"
    params = {"page": 1, "page_size": min(100, max(CNB_PAGE, limit))}
    if kind == "i" and ql:
        params["keyword"] = ql          # 服务端模糊搜标题+正文，省得翻页
    data, _ = _cnb(cfg, path, params, token)
    for r in _cnb_rows(data):
        num = str(r.get("number") or r.get("id") or "")
        title = str(r.get("title") or "")
        if ql and kind != "i" and ql.lower() not in num.lower() and ql.lower() not in title.lower():
            continue
        row = dict(r)
        row["repo"] = repo
        out.append(_cnb_issue_ref(cfg, row, kind))
        if len(out) >= limit:
            break
    return out


def _cnb_resolve(cfg: dict, secret: dict, kind: str, key: str) -> dict:
    token = str((secret or {}).get("token") or "")
    cid = str(cfg.get("id") or "")
    if kind == "p":
        repo = str(key or "").strip()
        if not repo:
            raise ConnectorError("connector_key_empty", "没给仓库名", "写成 组织/仓库")
        if not token:
            raise ConnectorError("connector_need_token", "查仓库要令牌", "填一个只读令牌")
        data, _ = _cnb(cfg, f"/user/repos", {"page": 1, "page_size": 100}, token)
        hit = next((r for r in _cnb_rows(data)
                    if repo in (str(r.get("path") or ""), str(r.get("full_name") or ""),
                                str(r.get("name") or ""))), None)
        if not hit:
            raise ConnectorError("connector_not_found", f"令牌下看不到仓库 {repo}",
                                 "确认仓库全名，或换一个能读它的令牌", 404)
        return make_ref(cid, "p", repo, label=str(hit.get("path") or hit.get("name") or repo),
                        desc=" · ".join(x for x in ["私有" if hit.get("private") else "公开",
                                                    str(hit.get("description") or "")[:40]] if x),
                        url=f"{_cnb_web(cfg)}/{repo}", params={"repo": repo})

    repo, num = _cnb_repo_of(cfg, key)
    if not repo:
        _cnb_need_repo(cfg)
    if not num:
        raise ConnectorError("connector_key_empty", "没给编号", "例如 @cnb:i:12")
    path = f"/{repo}/-/issues/{num}" if kind == "i" else f"/{repo}/-/pulls/{num}"
    data, _ = _cnb(cfg, path, {}, token)
    rows = _cnb_rows(data)
    row = rows[0] if rows else (data if isinstance(data, dict) else {})
    row = dict(row)
    row.setdefault("repo", repo)
    row.setdefault("number", num)
    return _cnb_issue_ref(cfg, row, kind)


def _cnb_detail(cfg: dict, secret: dict, kind: str, key: str,
                with_comments: bool = False) -> dict:
    token = str((secret or {}).get("token") or "")
    cid = str(cfg.get("id") or "")
    repo, num = _cnb_repo_of(cfg, key)
    if not repo:
        _cnb_need_repo(cfg)
    if not num:
        raise ConnectorError("connector_key_empty", "没给编号", "例如 @cnb:i:12")
    is_issue = kind != "pr"
    path = f"/{repo}/-/issues/{num}" if is_issue else f"/{repo}/-/pulls/{num}"
    data, _ = _cnb(cfg, path, {}, token)
    rows = _cnb_rows(data)
    row = rows[0] if rows else (data if isinstance(data, dict) else {})
    out = {
        "ref": f"{cid}:{kind}:{num}",
        "label": str(row.get("title") or f"#{num}"),
        "url": f"{_cnb_web(cfg)}/{repo}/-/{'issues' if is_issue else 'pulls'}/{num}",
        "state": str(row.get("state") or ""),
        "labels": _cnb_labels(row),
        "body": str(row.get("body") or row.get("description") or ""),
        "comments": [],
    }
    if with_comments and is_issue:
        try:
            data, _ = _cnb(cfg, f"/{repo}/-/issues/{num}/comments",
                           {"page": 1, "page_size": 30}, token)
            for r in _cnb_rows(data)[:20]:
                out["comments"].append({
                    "user": _cnb_author(r),
                    "at": str(r.get("created_at") or "")[:19].replace("T", " "),
                    "body": str(r.get("body") or ""),
                })
        except ConnectorError:
            # 评论取不到不算失败：正文已经拿到了
            pass
    return out


# ---------------------------------------------------------------- WPS 云文档
#
# 对象是多维表格里的「数据表」：读表靠 AirScript Webhook（sync_task），
# 地址 = {服务地址}/api/v3/ide/file/{file_id}/script/{script_id}/sync_task，
# 令牌走 AirScript-Token 头，脚本必须 return JSON 字符串，结果在 data.result。

WPS_ROWS = 5           # 正文里给几行样例
WPS_CELL = 60


def _wps_ids(cfg: dict) -> tuple[str, str]:
    raw = str(cfg.get("defaultRepo") or "").strip()
    parts = [p for p in re.split(r"[/#|,\s]+", raw) if p]
    if len(parts) < 2:
        raise ConnectorError("connector_need_repo", "文件ID和脚本ID 还没填全",
                             "按 file_id/script_id 填；两个 ID 都能从 Webhook 地址里抄")
    return parts[0], parts[1]


def _wps_call(cfg: dict, secret: dict, argv: dict) -> object:
    fid, sid = _wps_ids(cfg)
    token = str((secret or {}).get("token") or "")
    url = f"{_base_of(cfg, 'wps')}/api/v3/ide/file/{fid}/script/{sid}/sync_task"
    headers = {"AirScript-Token": token} if token else {}
    _throttle(str(cfg.get("id") or "wps"))
    resp, _ = _http_post(url, {"Context": {"argv": argv}}, headers)
    if not isinstance(resp, dict):
        raise ConnectorError("connector_http", "AirScript 返回的不是 JSON 对象",
                             "确认地址是 Webhook 地址（…/sync_task）", 502)
    code = resp.get("code")
    if code not in (0, "0", None):
        raise ConnectorError("connector_wps_error", f"脚本返回 {code}：{resp.get('msg') or ''}".strip(),
                             "先确认脚本能跑通（脚本页点「运行」）", 502)
    data = resp.get("data")
    if isinstance(data, dict) and "result" in data:
        data = data.get("result")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            return data
    # 脚本自己包的 {code,msg,data}
    if isinstance(data, dict) and "code" in data:
        inner = data.get("code")
        if inner not in (0, "0", None):
            raise ConnectorError("connector_wps_error",
                                 f"脚本内部返回 {inner}：{data.get('msg') or ''}".strip(),
                                 "看一眼脚本里的 action 分支有没有实现这一种", 502)
        return data.get("data")
    return data


def _wps_sheets(cfg: dict, secret: dict) -> list[dict]:
    data = _wps_call(cfg, secret, {"action": "sheets"})
    rows = data if isinstance(data, list) else (
        data.get("sheets") if isinstance(data, dict) else []) or []
    out = []
    for r in rows:
        if isinstance(r, str):
            out.append({"name": r, "id": r, "rows": None, "cols": None})
        elif isinstance(r, dict):
            name = str(r.get("name") or r.get("sheetName") or r.get("title") or r.get("id") or "")
            out.append({"name": name,
                        "id": str(r.get("id") or r.get("sheetId") or name),
                        "rows": r.get("rowCount") or r.get("rows"),
                        "cols": r.get("colCount") or r.get("columns")})
    return [x for x in out if x["name"]]


def _wps_sheet(cfg: dict, secret: dict, key: str) -> dict:
    want = str(key or "").strip()
    sheets = _wps_sheets(cfg, secret)
    hit = next((s for s in sheets if want in (s["name"], s["id"])), None)
    if not hit:
        names = "、".join(s["name"] for s in sheets[:8]) or "（空）"
        raise ConnectorError("connector_not_found", f"表里没有 {want}",
                             f"现有的表：{names}", 404)
    return hit


def _wps_fields(cfg: dict, secret: dict, sheet: dict) -> list[dict]:
    data = _wps_call(cfg, secret, {"action": "fields", "sheetId": sheet["id"],
                                   "sheetName": sheet["name"]})
    rows = data if isinstance(data, list) else (
        data.get("fields") if isinstance(data, dict) else []) or []
    out = []
    for r in rows:
        if isinstance(r, str):
            out.append({"name": r, "type": ""})
        elif isinstance(r, dict):
            out.append({"name": str(r.get("name") or r.get("title") or r.get("id") or ""),
                        "type": str(r.get("type") or r.get("fieldType") or "")})
    return [x for x in out if x["name"]]


def _wps_records(cfg: dict, secret: dict, sheet: dict, limit: int = WPS_ROWS) -> list[dict]:
    data = _wps_call(cfg, secret, {"action": "list", "sheetId": sheet["id"],
                                   "sheetName": sheet["name"], "pageSize": limit})
    rows = data if isinstance(data, list) else (
        data.get("records") if isinstance(data, dict) else []) or []
    out = []
    for r in rows[:limit]:
        if isinstance(r, dict):
            vals = r.get("fields") if isinstance(r.get("fields"), dict) else r
            out.append({"id": str(r.get("id") or r.get("recordId") or ""), "fields": vals})
    return out


def _wps_desc(sheet: dict) -> str:
    bits = ["数据表"]
    if sheet.get("rows") not in (None, ""):
        bits.append(f"{sheet['rows']} 行")
    if sheet.get("cols") not in (None, ""):
        bits.append(f"{sheet['cols']} 列")
    return " · ".join(bits)


def _wps_probe(cfg: dict, secret: dict) -> list[dict]:
    steps: list[dict] = []

    def step(key: str, label: str, ok, detail: str, ms: int = 0) -> None:
        steps.append({"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms})

    token = str((secret or {}).get("token") or "")
    if not token:
        step("auth", "令牌", False, "没填 AirScript 令牌", 0)
        step("target", "文件/脚本", None, "未执行")
        step("object", "数据表", None, "未执行")
        return steps

    # 先看文件+脚本这对 ID 能不能对上：对不上时 sync_task 直接 404
    t0 = time.time()
    try:
        fid, sid = _wps_ids(cfg)
    except ConnectorError as exc:
        step("target", "文件/脚本", False, exc.message + "｜" + exc.hint)
        step("object", "数据表", None, "未执行")
        return steps

    t0 = time.time()
    try:
        sheets = _wps_sheets(cfg, secret)
        step("target", "文件/脚本", True, f"{fid}/{sid} 可调用", int((time.time() - t0) * 1000))
    except ConnectorError as exc:
        step("target", "文件/脚本", False, exc.message + "｜" + exc.hint)
        step("object", "数据表", None, "未执行")
        return steps

    t0 = time.time()
    if not sheets:
        step("object", "数据表", False, "脚本里没读到任何数据表", int((time.time() - t0) * 1000))
    else:
        step("object", "数据表", True,
             f"读到 {len(sheets)} 张表，样例：{sheets[0]['name']}",
             int((time.time() - t0) * 1000))
    return steps


def _wps_search(cfg: dict, secret: dict, kind: str, q: str, limit: int = 20) -> list[dict]:
    ql = str(q or "").strip().lower()
    out = []
    for s in _wps_sheets(cfg, secret):
        if ql and ql not in s["name"].lower():
            continue
        out.append(make_ref(cfg["id"], "t", s["name"], label=s["name"], desc=_wps_desc(s),
                            params={"sheet": s["name"], "sheetId": s["id"]}))
        if len(out) >= limit:
            break
    return out


def _wps_resolve(cfg: dict, secret: dict, kind: str, key: str) -> dict:
    sheet = _wps_sheet(cfg, secret, key)
    desc = _wps_desc(sheet)
    try:
        fields = _wps_fields(cfg, secret, sheet)
        if fields:
            desc += f" · {len(fields)} 字段"
    except ConnectorError:
        fields = []
    return make_ref(cfg.get("id") or "", "t", sheet["name"], label=sheet["name"], desc=desc,
                    params={"sheet": sheet["name"], "sheetId": sheet["id"],
                            "fields": [f["name"] for f in fields]})


def _wps_detail(cfg: dict, secret: dict, kind: str, key: str,
                with_comments: bool = False) -> dict:
    sheet = _wps_sheet(cfg, secret, key)
    lines: list[str] = []
    try:
        fields = _wps_fields(cfg, secret, sheet)
        if fields:
            lines.append("字段（%d）：" % len(fields) + "、".join(
                f"{f['name']}({f['type']})" if f["type"] else f["name"] for f in fields))
    except ConnectorError as exc:
        lines.append(f"字段没读到：{exc.message}")
    try:
        rows = _wps_records(cfg, secret, sheet)
        if rows:
            lines.append(f"前 {len(rows)} 行：")
            for r in rows:
                cells = [f"{k}={str(v)[:WPS_CELL]}" for k, v in (r["fields"] or {}).items()]
                lines.append("  " + " | ".join(cells))
        else:
            lines.append("这张表没有数据")
    except ConnectorError as exc:
        lines.append(f"取样例失败：{exc.message}")
    return {"ref": f"{cfg.get('id')}:t:{sheet['name']}", "label": sheet["name"],
            "url": "", "state": "", "labels": [], "body": "\n".join(lines), "comments": []}


# ---------------------------------------------------------------- Confluence
#
# 内网数据中心版：站点地址 + 账号 + 密码（基本认证），读走 atlassian-python-api
# 的 Confluence 类（cloud=False 即 Server/DC 的 REST v1）。地址一律来自配置。

CONFLUENCE_TEXT = 4000   # 正文截断，别把提示词撑爆


def _confluence_client(cfg: dict, secret: dict):
    try:
        from atlassian import Confluence
    except ImportError as exc:  # noqa: BLE001
        raise ConnectorError("connector_dependency", "没装 atlassian-python-api",
                             "pip install atlassian-python-api（或 pip install -r requirements.txt）",
                             500) from exc
    user = str(cfg.get("user") or "").strip()
    pwd = str((secret or {}).get("token") or "")
    if not user or not pwd:
        raise ConnectorError("connector_need_credential", "Confluence 要用户名和密码",
                             "填内网账号和密码（不是 API Token），建议给只读账号")
    return Confluence(url=_base_of(cfg, "confluence"), username=user, password=pwd,
                      cloud=False, timeout=TIMEOUT)


def _confluence_guard(fn, *args, **kwargs):
    """把库里的 HTTP / 连接异常翻成连接器自己的机器码，界面才知道下一步说什么。"""
    try:
        return fn(*args, **kwargs)
    except ConnectorError:
        raise
    except Exception as exc:  # noqa: BLE001 - 库的异常类型不统一
        status = getattr(getattr(exc, "response", None), "status_code", None)
        text = f"{type(exc).__name__}: {exc}"[:300]
        if status is None:
            # 有的分支只把状态码写进消息里（例如 RuntimeError("HTTP 404 Not Found")）
            hit = re.search(r"\b(401|403|404)\b", text)
            status = int(hit.group(1)) if hit else None
        if status in (401, 403):
            raise ConnectorError("connector_auth", f"认证失败（HTTP {status}）",
                                 "用户名或密码不对，或账号没有读权限", 401) from exc
        if status == 404:
            raise ConnectorError("connector_not_found", "地址或对象不存在（HTTP 404）",
                                 "站点地址别带 /rest/api；空间 key 和数据中心版一致吗", 404) from exc
        if status:
            raise ConnectorError("connector_http", f"HTTP {status}：{text}",
                                 "看一眼站点地址和服务状态", 502) from exc
        raise ConnectorError("connector_unreachable", f"连不上：{text}",
                             "检查内网地址、证书（自签名要换证书或信任）和代理", 502) from exc


def _cf_rows(data) -> list[dict]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("results", "spaces", "content", "items"):
            rows = data.get(key)
            if isinstance(rows, list):
                return [r for r in rows if isinstance(r, dict)]
        if data.get("id") or data.get("key"):
            return [data]
    return []


def _cf_take(gen, n: int) -> list[dict]:
    out: list[dict] = []
    for row in gen or []:
        if isinstance(row, dict):
            out.append(row)
        if len(out) >= n:
            break
    return out


_CF_SPACE_PAGE = re.compile(r"^([^:/\s]+):p:(.+)$")


def _cf_parse_page(key: str, cfg: dict) -> tuple[str, str]:
    """页面 key 拆成（空间, 页面）。四种写法都认：

    `123456`、`DEV:p:123456`、`DEV/发布流程`、`发布流程`；
    没写空间就用连接器的默认空间。
    """
    raw = str(key or "").strip()
    default = str(cfg.get("defaultRepo") or "").strip()
    m = _CF_SPACE_PAGE.match(raw)
    if m:
        return m.group(1), m.group(2).strip()
    if "/" in raw:
        head, _, tail = raw.partition("/")
        if head.strip() and tail.strip():
            return head.strip(), tail.strip()
    return default, raw


def _cf_page_ref(cfg: dict, row: dict, space: str = "") -> dict:
    cid = str(cfg.get("id") or "")
    pid = str(row.get("id") or "")
    title = str(row.get("title") or "")
    sp = str((row.get("space") or {}).get("key") or space or cfg.get("defaultRepo") or "")
    default = str(cfg.get("defaultRepo") or "").strip()
    ver = (row.get("version") or {})
    author = str((ver.get("by") or {}).get("displayName") or (row.get("history") or {})
                 .get("lastUpdated", {}).get("by", {}).get("displayName") or "")
    # 2026-12-20T10:00:00.000+08:00 → 2026-12-20 10:00，卡片上就这一行能看
    when = str(ver.get("when") or "")
    modified = when[:16].replace("T", " ") if when else ""
    desc = " · ".join(x for x in [
        sp,
        f"v{ver.get('number')}" if ver.get("number") else "",
        modified[:10]] if x)
    # 页面不在默认空间时把空间写进引用（@wiki:s:OPS:p:101），否则换个默认空间就取不到了
    kind, key = ("p", pid) if (not sp or not default or sp == default) else ("s", f"{sp}:p:{pid}")
    return make_ref(cid, kind, key, label=title or pid, desc=desc,
                    url=f"{_base_of(cfg, 'confluence')}/pages/viewpage.action?pageId={pid}" if pid else "",
                    params={"space": sp, "pageId": pid, "title": title,
                            "author": author, "modified": modified,
                            "version": ver.get("number")})


def _cf_space_ref(cfg: dict, row: dict) -> dict:
    cid = str(cfg.get("id") or "")
    key = str(row.get("key") or "")
    return make_ref(cid, "s", key, label=str(row.get("name") or key),
                    desc=" · ".join(x for x in [str(row.get("type") or ""),
                                                str(row.get("status") or "")] if x),
                    url=f"{_base_of(cfg, 'confluence')}/display/{key}" if key else "",
                    params={"space": key})


def _cf_text(raw: str) -> str:
    """storage 格式的 HTML 转成能读的纯文本：留段落换行，去掉标签。"""
    import html as _html

    text = re.sub(r"<br\s*/?>", "\n", str(raw or ""), flags=re.I)
    text = re.sub(r"</(p|div|li|h[1-6]|tr|table)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = _html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# 会话里要把页面画得像 Confluence 里打开的样子，所以留一层白名单 HTML：
# 段落、标题、列表、表格、代码、引用、链接这些照原样渲染；宏、附件、图片只留占位，
# 别把 ac:/ri: 那些私有标签直接扔给浏览器。
_CF_KEEP = {"p", "div", "span", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
            "strong", "b", "em", "i", "u", "s", "del", "code", "pre", "blockquote",
            "table", "thead", "tbody", "tfoot", "tr", "th", "td", "a", "sup", "sub",
            "dl", "dt", "dd"}
_CF_VOID = {"br", "hr"}
_CF_ATTRS = {"a": ("href",), "td": ("colspan", "rowspan"), "th": ("colspan", "rowspan")}
CF_HTML_WORDS = 20000


def _cf_html(raw: str) -> str:
    """Confluence storage → 能安全渲染的 HTML（够像页面里的样子就行）。"""
    import html as _html
    from html.parser import HTMLParser

    class Reb(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.out: list[str] = []
            self.stack: list[str] = []
            self.skip = 0

        def handle_starttag(self, tag, attrs):
            t = tag.lower()
            d = {k.lower(): (v or "") for k, v in attrs}
            if t in ("ac:structured-macro", "ac:macro"):
                self.skip += 1
                return
            if self.skip:
                return
            if t == "ac:image":
                return                      # 图片本身交给里面的 ri:attachment / ri:url 说话
            if t == "ri:attachment":
                self.out.append('<span class="cf-ph">［附件：%s］</span>'
                                % _html.escape(d.get("ri:filename", "")))
                return
            if t == "ri:url":
                self.out.append('<span class="cf-ph">［图片］</span>')
                return
            if t == "ri:page":
                title = d.get("ri:content-title") or d.get("ri:page-title") or ""
                icon = ' class="cf-page"' if title else ""
                self.out.append('<span%s>［页面：%s］</span>'
                                % (icon, _html.escape(title)))
                return
            if t in _CF_VOID:
                self.out.append("<%s>" % t)
                return
            if t not in _CF_KEEP:
                return
            keep = []
            for k in _CF_ATTRS.get(t, ()):
                if d.get(k):
                    keep.append('%s="%s"' % (k, _html.escape(d[k], quote=True)))
            if t == "a" and d.get("href"):
                keep.append('href="%s" target="_blank" rel="noreferrer"'
                            % _html.escape(d["href"], quote=True))
            self.out.append("<%s%s>" % (t, (" " + " ".join(keep)) if keep else ""))
            self.stack.append(t)

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)

        def handle_endtag(self, tag):
            t = tag.lower()
            if t in ("ac:structured-macro", "ac:macro"):
                self.skip = max(0, self.skip - 1)
                return
            if self.skip or t not in self.stack:
                return
            while self.stack:
                last = self.stack.pop()
                self.out.append("</%s>" % last)
                if last == t:
                    break

        def handle_data(self, data):
            if self.skip:
                return
            self.out.append(_html.escape(data))

    p = Reb()
    try:
        p.feed(str(raw or ""))
        p.close()
    except Exception:  # noqa: BLE001 - HTML 再脏也不该把整条消息拖挂
        return ""
    while p.stack:
        p.out.append("</%s>" % p.stack.pop())
    return "".join(p.out)[:CF_HTML_WORDS]


def _confluence_probe(cfg: dict, secret: dict) -> list[dict]:
    steps: list[dict] = []

    def step(key: str, label: str, ok, detail: str, ms: int = 0,
             options: list[dict] | None = None) -> None:
        one = {"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms}
        if options:
            one["options"] = options
        steps.append(one)

    try:
        cl = _confluence_client(cfg, secret)
    except ConnectorError as exc:
        step("cred", "账号密码", False, exc.message + "｜" + exc.hint)
        step("auth", "认证", None, "未执行")
        step("space", "空间", None, "未执行")
        step("object", "页面", None, "未执行")
        return steps
    step("cred", "账号密码", True, f"{cfg.get('user')}（密码已保存）")

    t0 = time.time()
    try:
        spaces = _cf_rows(_confluence_guard(cl.get_all_spaces, limit=25))
        sample = f"，样例：{spaces[0].get('key')}" if spaces else ""
        # 顺手把可见空间回给界面，点一下就能填成默认空间，不用记 key
        opts = [{"key": str(s.get("key") or ""), "label": str(s.get("name") or "")}
                for s in spaces if s.get("key")][:8]
        step("auth", "认证", True, f"已登录，可见 {len(spaces)} 个空间{sample}",
             int((time.time() - t0) * 1000), options=opts)
    except ConnectorError as exc:
        step("auth", "认证", False, exc.message + "｜" + exc.hint)
        step("space", "空间", None, "未执行")
        step("object", "页面", None, "未执行")
        return steps

    space = str(cfg.get("defaultRepo") or "")
    if not space:
        step("space", "空间", None, "没填默认空间")
        step("object", "页面", None, "未执行")
        return steps
    t0 = time.time()
    try:
        info = _confluence_guard(cl.get_space, space)
        step("space", "空间", True, f"{space}（{info.get('name') or ''}）",
             int((time.time() - t0) * 1000))
    except ConnectorError as exc:
        step("space", "空间", False, exc.message + "｜" + exc.hint)
        step("object", "页面", None, "未执行")
        return steps

    t0 = time.time()
    try:
        found = _confluence_guard(cl.cql, f'space="{space}" and type=page', limit=3,
                                  expand="space,version,version.by")
        rows = _cf_rows(found)
        total = found.get("totalSize") if isinstance(found, dict) else None
        sample = f"，样例：{rows[0].get('title')}" if rows else ""
        step("object", "页面", True,
             f"读到 {total if total is not None else len(rows)} 个页面{sample}",
             int((time.time() - t0) * 1000))
    except ConnectorError as exc:
        step("object", "页面", False, exc.message + "｜" + exc.hint)
    return steps


def _confluence_search(cfg: dict, secret: dict, kind: str, q: str, limit: int = 20) -> list[dict]:
    cl = _confluence_client(cfg, secret)
    qs = str(q or "").strip()
    if kind == "s":
        rows = _cf_rows(_confluence_guard(cl.get_all_spaces, limit=max(limit * 2, 25)))
        out = []
        for r in rows:
            key = str(r.get("key") or "")
            name = str(r.get("name") or "")
            if qs and qs.lower() not in key.lower() and qs.lower() not in name.lower():
                continue
            out.append(_cf_space_ref(cfg, r))
            if len(out) >= limit:
                break
        return out

    space = str(cfg.get("defaultRepo") or "")
    if qs:
        cql = "type=page and title ~ \"%s\"" % qs.replace('"', "")
        if space:
            cql += ' and space="%s"' % space
        rows = _cf_rows(_confluence_guard(cl.cql, cql, limit=limit, expand="space,version,version.by"))
    else:
        if not space:
            raise ConnectorError("connector_need_repo", "还没定在哪个空间里找",
                                 "在连接器里填默认空间，或按 空间/页面标题 写全")
        rows = _confluence_guard(
            lambda: _cf_take(cl.get_all_pages_from_space(space, limit=limit,
                                                         expand="space,version,version.by"), limit))
    return [_cf_page_ref(cfg, r, space) for r in rows][:limit]


def _confluence_resolve(cfg: dict, secret: dict, kind: str, key: str) -> dict:
    cl = _confluence_client(cfg, secret)
    raw = str(key or "").strip()
    if not raw:
        raise ConnectorError("connector_key_empty", "没给对象",
                             "例如 @wiki:s:DEV、@wiki:p:123456、@wiki:s:DEV:p:123456")

    # 空间：@wiki:s:DEV；但 @wiki:s:DEV:p:123456 是「DEV 里的这一页」，
    # 引用里带空间就是为了指定页面在哪个空间
    if kind == "s" and not _CF_SPACE_PAGE.match(raw):
        return _cf_space_ref(cfg, _confluence_guard(cl.get_space, raw))

    space, page = _cf_parse_page(raw, cfg)
    if page.isdigit():
        row = _confluence_guard(cl.get_page_by_id, page, expand="space,version,version.by") or {}
        got = str((row.get("space") or {}).get("key") or "")
        if space and got and got != space:
            raise ConnectorError("connector_not_found",
                                 f"页面 {page} 在空间 {got}，不在 {space}",
                                 f"写成 @{cfg.get('id')}:s:{got}:p:{page}，或改连接器的默认空间",
                                 404)
        return _cf_page_ref(cfg, row, space)

    # 不是 id：按标题找，空间限定在写明的空间或默认空间
    cql = 'type=page and title = "%s"' % page.replace('"', "")
    if space:
        cql += ' and space="%s"' % space
    rows = _cf_rows(_confluence_guard(cl.cql, cql, limit=5, expand="space,version,version.by"))
    if not rows:
        where = f"空间 {space} 里" if space else "可见范围里"
        raise ConnectorError("connector_not_found", f"没找到页面「{raw}」", 
                             f"{where}没有这个标题；先在 @ 菜单里选页面，拿到 id 再引用", 404)
    return _cf_page_ref(cfg, rows[0], space)


def _confluence_detail(cfg: dict, secret: dict, kind: str, key: str,
                       with_comments: bool = False) -> dict:
    cl = _confluence_client(cfg, secret)
    raw = str(key or "").strip()
    if kind == "s" and not _CF_SPACE_PAGE.match(raw):
        obj = _confluence_resolve(cfg, secret, "s", key)
        body = f"空间 {obj['key']}：{obj['label']}（{obj['desc'] or '无描述'}）\n" \
               f"成员、页面清单请用 @ 菜单或 CLI 检索这个空间。"
        return {"ref": obj["ref"], "label": obj["label"], "url": obj["url"],
                "state": "", "labels": [], "body": body, "comments": []}

    # 页面：可能是 123、DEV:p:123、DEV/标题、标题，统一先解析成具体页面
    obj = _confluence_resolve(cfg, secret, "p", key)
    raw = str((obj.get("params") or {}).get("pageId") or obj.get("key") or raw)

    page = _confluence_guard(cl.get_page_by_id, raw,
                             expand="body.storage,space,version,version.by")
    page = page or {}
    body_html = str(((page.get("body") or {}).get("storage") or {}).get("value") or "")
    text = _cf_text(body_html)
    if len(text) > CONFLUENCE_TEXT:
        text = text[:CONFLUENCE_TEXT] + "…（正文过长，已截断）"
    ver = page.get("version") or {}
    head = " · ".join(x for x in [
        str((page.get("space") or {}).get("key") or ""),
        f"v{ver.get('number')}" if ver.get("number") else "",
        str(ver.get("when") or "")[:10],
        str((ver.get("by") or {}).get("displayName") or "")] if x)
    return {
        "ref": obj.get("ref") or f"{cfg.get('id')}:p:{raw}",
        "label": str(page.get("title") or raw),
        "url": f"{_base_of(cfg, 'confluence')}/pages/viewpage.action?pageId={raw}",
        "state": head,
        "labels": [str(x) for x in (page.get("metadata", {}).get("labels", {})
                                    .get("results", []) or []) if x],
        "body": text or "（这页没正文）",
        # 会话里的页面卡按这个渲染，观感对齐 Confluence 页面
        "bodyHtml": _cf_html(body_html),
        "format": "confluence-storage",
        "space": str((page.get("space") or {}).get("key") or ""),
        "comments": [],
    }


_ADAPTERS = {
    "gitee": {"probe": _gitee_probe, "search": _gitee_search,
              "resolve": _gitee_resolve, "detail": _gitee_detail},
    "sqlite": {"probe": _sqlite_probe, "search": _sqlite_search,
               "resolve": _sqlite_resolve, "detail": _sqlite_detail},
    "cnb": {"probe": _cnb_probe, "search": _cnb_search,
            "resolve": _cnb_resolve, "detail": _cnb_detail},
    "wps": {"probe": _wps_probe, "search": _wps_search,
            "resolve": _wps_resolve, "detail": _wps_detail},
    "confluence": {"probe": _confluence_probe, "search": _confluence_search,
                   "resolve": _confluence_resolve, "detail": _confluence_detail},
}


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


def probe_connector(cid: str) -> dict:
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    adapter = _ADAPTERS.get(str(cfg.get("type") or ""))
    if not adapter:
        raise ConnectorError("connector_type_unsupported",
                             f"{cfg.get('type')} 的探测还没实现", "现在支持 Gitee 和 SQLite")
    t0 = time.time()
    steps = adapter["probe"](cfg, secret)
    ok = all(s["ok"] is not False for s in steps)
    result = {"ok": ok, "steps": steps, "ms": int((time.time() - t0) * 1000),
              "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    # 探测结论落盘，列表页不用每次都打网络；带 ts 才能判断过没过期
    try:
        raw = _read_json(_cfg_path(cid))
        raw["lastProbe"] = {"ok": ok, "at": result["at"], "ts": time.time(),
                            "summary": "；".join(f"{s['label']}：{s['detail']}"
                                                for s in steps if s["ok"] is not None)}
        _write_json(_cfg_path(cid), raw)
    except OSError:
        pass
    # 探测通过了说明之前的缓存可能已经不准（换令牌、换仓库），顺手清掉
    clear_cache(cid)
    return result


def search_objects(cid: str, kind: str, q: str = "", limit: int = 20) -> list[dict]:
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    adapter = _ADAPTERS.get(str(cfg.get("type") or ""))
    if not adapter:
        raise ConnectorError("connector_type_unsupported", f"{cfg.get('type')} 还不支持检索", "")
    ids = [k["id"] for k in kinds_of(cfg)]
    if kind not in ids:
        raise ConnectorError("connector_kind_unknown",
                             f"{cfg.get('name')} 没开对象种类 {kind}",
                             "到连接器详情里勾上它", 400)
    return adapter["search"](cfg, secret, kind, q, limit)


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
    adapter = _ADAPTERS.get(str(cfg.get("type") or ""))
    if not adapter:
        raise ConnectorError("connector_type_unsupported", f"{cfg.get('type')} 还不支持引用", "")
    obj = adapter["resolve"](cfg, secret, kind, key3)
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


def find_refs(text: str) -> list[str]:
    """从一句话里揪出所有 @连接器:种类:key（只认已经配置过的连接器）。"""
    ids = {c["id"] for c in list_connectors() if c.get("enabled", True)}
    out: list[str] = []
    for m in re.finditer(r"@([A-Za-z0-9_-]{1,32}):([a-z]{1,4}):([^\s@]+)", str(text or "")):
        # 句末的标点不算 key 的一部分：@wiki:p:101。 / @wiki:s:DEV:p:101，
        ref = m.group(0)[1:].rstrip("。，、；：！？,;:!?")
        if m.group(1) in ids and ref not in out:
            out.append(ref)
    return out


def detail_ref(ref: str, with_comments: bool = False, refresh: bool = False) -> dict:
    """取引用的正文（Issue/PR 描述、仓库简介），可按需带评论。"""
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
    adapter = _ADAPTERS.get(str(cfg.get("type") or ""))
    if not adapter or "detail" not in adapter:
        raise ConnectorError("connector_type_unsupported",
                             f"{cfg.get('type')} 还不支持读正文", "")
    det = adapter["detail"](cfg, secret, kind, key3, with_comments)
    _cache_put(key, det)
    return det


def context_lines(text: str, limit: int = 6, refresh: bool = False,
                  budget: float = 1.5) -> list[str]:
    """给 Agent 的引用现场：这句话里 @ 到的外部对象，读得到就把标题、状态、正文一起给它。

    一个引用要打两次接口（对象 + 正文），串行会把这句「理解」拖慢一两秒，
    所以并发去取，并且给一个总预算：超时的部分不阻塞对话，只说明没取到。
    """
    refs = find_refs(text)[:limit]
    if not refs:
        return []
    jobs: dict[futures.Future, tuple[str, str]] = {}
    pool = futures.ThreadPoolExecutor(max_workers=min(8, max(2, len(refs) * 2)))
    try:
        for ref in refs:
            jobs[pool.submit(resolve_ref, ref, refresh)] = ("resolve", ref)
            jobs[pool.submit(detail_ref, ref, False, refresh)] = ("detail", ref)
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

    lines = ["用户引用了以下外部系统对象（连接器只读，参数已解析）："]
    for ref in refs:
        obj = objs.get(ref)
        if not obj:
            exc = errs.get(ref)
            if exc:
                lines.append(f"- {ref} 取不到：{exc.message}（{exc.code}）")
            else:
                lines.append(f"- {ref} 这次没取到（超时），先按引用名理解，需要细节可用 CLI 取")
            continue
        lines.append(f"- {obj['connector']} {obj['kind']} {obj['key']}"
                     f"「{obj['label']}」 {obj.get('desc') or ''}"
                     f" {obj.get('url') or ''}"
                     f"（参数 {json.dumps(obj.get('params') or {}, ensure_ascii=False)}）")
        det = dets.get(ref)
        if det:
            body = re.sub(r"\s+\n", "\n", str(det.get("body") or "")).strip()
            if body:
                cut = body[:1200] + ("…" if len(body) > 1200 else "")
                lines.append(f"  正文：{cut}")
            labels = [x for x in (det.get("labels") or []) if x]
            if labels:
                lines.append("  标签：" + "、".join(labels))
    lines.append("要读全文和评论，可以执行：python -m autoloop.cli connector get "
                 + refs[0] + " --comments")
    return lines
