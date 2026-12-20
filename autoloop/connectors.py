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
import time
import urllib.error
import urllib.parse
import urllib.request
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
        "kinds": [
            {"id": "p", "label": "仓库"},
            {"id": "i", "label": "Issue"},
            {"id": "mr", "label": "合并请求"},
        ],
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
    return _http(base + path, q)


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


_ADAPTERS = {
    "gitee": {"probe": _gitee_probe, "search": _gitee_search,
              "resolve": _gitee_resolve, "detail": _gitee_detail},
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
                             f"{cfg.get('type')} 的探测还没实现", "现在只有 Gitee")
    t0 = time.time()
    steps = adapter["probe"](cfg, secret)
    ok = all(s["ok"] is not False for s in steps)
    result = {"ok": ok, "steps": steps, "ms": int((time.time() - t0) * 1000),
              "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    # 探测结论落盘，列表页不用每次都打网络
    try:
        raw = _read_json(_cfg_path(cid))
        raw["lastProbe"] = {"ok": ok, "at": result["at"],
                            "summary": "；".join(f"{s['label']}：{s['detail']}"
                                                for s in steps if s["ok"] is not None)}
        _write_json(_cfg_path(cid), raw)
    except OSError:
        pass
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


def resolve_ref(ref: str) -> dict:
    """把 gitee:i:IL4HO7 这样的引用取成一条标准对象。"""
    raw = str(ref or "").strip().lstrip("@")
    parts = raw.split(":", 2)
    if len(parts) < 3:
        raise ConnectorError("connector_ref_invalid", f"引用写不全：{raw}",
                             "格式是 @连接器:种类:对象id，例如 @gitee:i:IL4HO7")
    cid, kind, key = parts[0], parts[1], parts[2]
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    adapter = _ADAPTERS.get(str(cfg.get("type") or ""))
    if not adapter:
        raise ConnectorError("connector_type_unsupported", f"{cfg.get('type')} 还不支持引用", "")
    return adapter["resolve"](cfg, secret, kind, key)


def resolve_refs(refs: list[str]) -> dict:
    """批量取：单条失败不影响别的，失败的带 error 回来给界面降级显示。"""
    ok, bad = [], []
    for ref in refs or []:
        try:
            ok.append(resolve_ref(ref))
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


def detail_ref(ref: str, with_comments: bool = False) -> dict:
    """取引用的正文（Issue/PR 描述、仓库简介），可按需带评论。"""
    raw = str(ref or "").strip().lstrip("@")
    parts = raw.split(":", 2)
    if len(parts) < 3:
        raise ConnectorError("connector_ref_invalid", f"引用写不全：{raw}",
                             "格式是 @连接器:种类:对象id，例如 @gitee:i:IL4HO7")
    cid, kind, key = parts[0], parts[1], parts[2]
    cfg = get_connector(cid, with_secret=True)
    secret = cfg.pop("_secret", {})
    adapter = _ADAPTERS.get(str(cfg.get("type") or ""))
    if not adapter or "detail" not in adapter:
        raise ConnectorError("connector_type_unsupported",
                             f"{cfg.get('type')} 还不支持读正文", "")
    return adapter["detail"](cfg, secret, kind, key, with_comments)


def context_lines(text: str, limit: int = 6) -> list[str]:
    """给 Agent 的引用现场：这句话里 @ 到的外部对象，读得到就把标题、状态、正文一起给它。"""
    refs = find_refs(text)[:limit]
    if not refs:
        return []
    lines = ["用户引用了以下外部系统对象（连接器只读，参数已解析）："]
    for ref in refs:
        try:
            obj = resolve_ref(ref)
            lines.append(f"- {obj['connector']} {obj['kind']} {obj['key']}"
                         f"「{obj['label']}」 {obj.get('desc') or ''}"
                         f" {obj.get('url') or ''}"
                         f"（参数 {json.dumps(obj.get('params') or {}, ensure_ascii=False)}）")
            # 正文顺手带上，Agent 不必再问「这单具体写了什么」
            try:
                det = detail_ref(ref)
                body = re.sub(r"\s+\n", "\n", str(det.get("body") or "")).strip()
                if body:
                    cut = body[:1200] + ("…" if len(body) > 1200 else "")
                    lines.append(f"  正文：{cut}")
                labels = [x for x in (det.get("labels") or []) if x]
                if labels:
                    lines.append("  标签：" + "、".join(labels))
            except ConnectorError:
                pass
        except ConnectorError as exc:
            lines.append(f"- {ref} 取不到：{exc.message}（{exc.code}）")
    lines.append("要读全文和评论，可以执行：python -m autoloop.cli connector get "
                 + refs[0] + " --comments")
    return lines
