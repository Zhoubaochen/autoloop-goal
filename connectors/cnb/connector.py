"""CNB（cnb.cool）：仓库 / Issue / 合并请求，令牌走 Bearer。

公网端点是 api.cnb.cool，内网是「自家域名 + /api」——地址、默认仓库全来自配置，
代码里不留死域名。
"""

import re
import time

TYPE = {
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
}

PAGE = 50


def _web(ctx):
    """从 API 地址推网页地址：api.cnb.cool → cnb.cool，xxx/api → xxx。"""
    base = re.sub(r"/api$", "", ctx.base_url())
    return re.sub(r"^(https?://)api\.", r"\1", base, flags=re.I)


def _api(ctx, path, params=None, token=None):
    headers = {"X-CNB-Client": "autoloop"}
    if token:
        headers["Authorization"] = "Bearer " + token
    ctx.throttle()
    return ctx.http(ctx.base_url() + path, params, headers)


def _rows(data):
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


def _total(data, headers):
    for raw in ((headers or {}).get("x-cnb-total"),
                (data or {}).get("total") if isinstance(data, dict) else None):
        try:
            if raw not in (None, ""):
                return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def _who(obj):
    for key in ("username", "name", "login", "nickname"):
        val = obj.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _author(row):
    for key in ("author", "creator", "user"):
        val = row.get(key)
        who = _who(val) if isinstance(val, dict) else str(val or "")
        if who:
            return who
    return ""


def _labels(row):
    out = []
    for item in row.get("labels") or []:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("title") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            out.append(name)
    return out


def _repo_of(ctx, key=""):
    """「org/repo#12」拆成 (org/repo, 12)；不带仓库就用默认仓库。"""
    raw = str(key or "").strip()
    if "#" in raw:
        repo, _, num = raw.partition("#")
        return repo.strip() or ctx.default_repo, num.strip()
    return ctx.default_repo, raw


def _need_repo(ctx):
    if not ctx.default_repo:
        raise ctx.error("connector_need_repo", "还没定在哪个仓库里找",
                        "在连接器里填默认仓库，或按 组织/仓库#编号 写全")
    return ctx.default_repo


def _issue_ref(ctx, row, kind):
    repo = str(row.get("repo") or ctx.default_repo or "")
    num = str(row.get("number") or row.get("id") or "")
    title = str(row.get("title") or "")
    head = "#" if kind == "i" else "!"
    desc = " · ".join(x for x in [
        str(row.get("state") or ""),
        _author(row) or "未指派",
        str(row.get("updated_at") or row.get("updatedAt") or "")[:10]] if x)
    return ctx.ref(kind, num, label=f"{head}{num} {title}".strip(), desc=desc,
                   url=f"{_web(ctx)}/{repo}/-/{'issues' if kind == 'i' else 'pulls'}/{num}"
                       if repo and num else "",
                   params={"repo": repo, "number": num})


def _msg(exc):
    hint = getattr(exc, "hint", "")
    msg = getattr(exc, "message", str(exc))
    return msg + ("｜" + hint if hint else "")


def probe(ctx):
    token = ctx.token
    steps = []

    def step(key, label, ok, detail, ms=0):
        steps.append({"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms})

    t0 = time.time()
    try:
        _api(ctx, "/user/repos", {"page": 1, "page_size": 1})
        reach = "HTTP 200"
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", "")
        if code in ("connector_auth", "connector_not_found"):
            reach = f"HTTP {401 if code == 'connector_auth' else 404}"
            if code == "connector_not_found":
                reach = "HTTP 404（地址路径可能不对，内网一般是 域名/api）"
        else:
            step("reach", "连通", False, getattr(exc, "message", str(exc)))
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
            data, headers = _api(ctx, "/user/repos", {"page": 1, "page_size": 1}, token)
            total = _total(data, headers)
            step("auth", "认证", True,
                 f"令牌可用，可见 {total if total is not None else len(_rows(data))} 个仓库",
                 int((time.time() - t0) * 1000))
        except Exception as exc:  # noqa: BLE001
            step("auth", "认证", False, _msg(exc))
            step("repo", "仓库", None, "未执行")
            step("object", "对象", None, "未执行")
            return steps

    repo = ctx.default_repo
    if not repo:
        step("repo", "仓库", None, "没填默认仓库")
        step("object", "对象", None, "未执行")
        return steps
    t0 = time.time()
    try:
        _api(ctx, f"/{repo}/-/issues", {"page": 1, "page_size": 1}, token)
        step("repo", "仓库", True, repo, int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        step("repo", "仓库", False, _msg(exc))
        step("object", "对象", None, "未执行")
        return steps

    t0 = time.time()
    try:
        data, headers = _api(ctx, f"/{repo}/-/issues", {"page": 1, "page_size": 3}, token)
        rows = _rows(data)
        total = _total(data, headers)
        sample = f"，样例：#{rows[0].get('number')}" if rows else ""
        step("object", "对象", True,
             f"读到 {total if total is not None else len(rows)} 条 issue{sample}",
             int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        step("object", "对象", False, _msg(exc))
    return steps


def search(ctx, kind, q, limit=20):
    token = ctx.token
    ql = str(q or "").strip()
    out = []

    if kind == "p":
        if not token:
            raise ctx.error("connector_need_token", "列仓库要令牌",
                            "填一个只读令牌，或直接写 组织/仓库 全名引用")
        data, _ = _api(ctx, "/user/repos", {"page": 1, "page_size": 100}, token)
        for r in _rows(data):
            full = str(r.get("path") or r.get("full_name") or r.get("name") or "")
            if ql and ql.lower() not in full.lower():
                continue
            out.append(ctx.ref("p", full, label=full,
                               desc=" · ".join(x for x in [
                                   "私有" if r.get("private") else "公开",
                                   str(r.get("description") or "")[:40]] if x),
                               url=f"{_web(ctx)}/{full}" if full else "",
                               params={"repo": full}))
            if len(out) >= limit:
                break
        return out

    repo = _need_repo(ctx)
    path = f"/{repo}/-/issues" if kind == "i" else f"/{repo}/-/pulls"
    params = {"page": 1, "page_size": min(100, max(PAGE, limit))}
    if kind == "i" and ql:
        params["keyword"] = ql          # 服务端模糊搜标题+正文，省得翻页
    data, _ = _api(ctx, path, params, token)
    for r in _rows(data):
        num = str(r.get("number") or r.get("id") or "")
        title = str(r.get("title") or "")
        if ql and kind != "i" and ql.lower() not in num.lower() and ql.lower() not in title.lower():
            continue
        row = dict(r)
        row["repo"] = repo
        out.append(_issue_ref(ctx, row, kind))
        if len(out) >= limit:
            break
    return out


def resolve(ctx, kind, key):
    token = ctx.token
    if kind == "p":
        repo = str(key or "").strip()
        if not repo:
            raise ctx.error("connector_key_empty", "没给仓库名", "写成 组织/仓库")
        if not token:
            raise ctx.error("connector_need_token", "查仓库要令牌", "填一个只读令牌")
        data, _ = _api(ctx, "/user/repos", {"page": 1, "page_size": 100}, token)
        hit = next((r for r in _rows(data)
                    if repo in (str(r.get("path") or ""), str(r.get("full_name") or ""),
                                str(r.get("name") or ""))), None)
        if not hit:
            raise ctx.error("connector_not_found", f"令牌下看不到仓库 {repo}",
                            "确认仓库全名，或换一个能读它的令牌", 404)
        return ctx.ref("p", repo, label=str(hit.get("path") or hit.get("name") or repo),
                       desc=" · ".join(x for x in ["私有" if hit.get("private") else "公开",
                                                   str(hit.get("description") or "")[:40]] if x),
                       url=f"{_web(ctx)}/{repo}", params={"repo": repo})

    repo, num = _repo_of(ctx, key)
    if not repo:
        _need_repo(ctx)
    if not num:
        raise ctx.error("connector_key_empty", "没给编号", f"例如 @{ctx.id}:i:12")
    path = f"/{repo}/-/issues/{num}" if kind == "i" else f"/{repo}/-/pulls/{num}"
    data, _ = _api(ctx, path, {}, token)
    rows = _rows(data)
    row = dict(rows[0] if rows else (data if isinstance(data, dict) else {}))
    row.setdefault("repo", repo)
    row.setdefault("number", num)
    return _issue_ref(ctx, row, kind)


def detail(ctx, kind, key, with_comments=False):
    token = ctx.token
    repo, num = _repo_of(ctx, key)
    if not repo:
        _need_repo(ctx)
    if not num:
        raise ctx.error("connector_key_empty", "没给编号", f"例如 @{ctx.id}:i:12")
    is_issue = kind != "pr"
    path = f"/{repo}/-/issues/{num}" if is_issue else f"/{repo}/-/pulls/{num}"
    data, _ = _api(ctx, path, {}, token)
    rows = _rows(data)
    row = rows[0] if rows else (data if isinstance(data, dict) else {})
    out = {
        "ref": f"{ctx.id}:{kind}:{num}",
        "label": str(row.get("title") or f"#{num}"),
        "url": f"{_web(ctx)}/{repo}/-/{'issues' if is_issue else 'pulls'}/{num}",
        "state": str(row.get("state") or ""),
        "labels": _labels(row),
        "body": str(row.get("body") or row.get("description") or ""),
        "comments": [],
    }
    if with_comments and is_issue:
        try:
            data, _ = _api(ctx, f"/{repo}/-/issues/{num}/comments",
                           {"page": 1, "page_size": 30}, token)
            for r in _rows(data)[:20]:
                out["comments"].append({
                    "user": _author(r),
                    "at": str(r.get("created_at") or "")[:19].replace("T", " "),
                    "body": str(r.get("body") or ""),
                })
        except Exception:  # noqa: BLE001 - 评论取不到不算失败
            pass
    return out
