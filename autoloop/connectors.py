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


_ADAPTERS = {
    "gitee": {"probe": _gitee_probe, "search": _gitee_search,
              "resolve": _gitee_resolve, "detail": _gitee_detail},
    "sqlite": {"probe": _sqlite_probe, "search": _sqlite_search,
               "resolve": _sqlite_resolve, "detail": _sqlite_detail},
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
        if m.group(1) in ids and m.group(0)[1:] not in out:
            out.append(m.group(0)[1:])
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
