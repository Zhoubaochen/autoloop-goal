"""Gitee：仓库 / Issue / 合并请求。

地址走连接器配置（内网 GitLab 兼容层/私有 Gitee 也能用），令牌只勾 projects 读权限。
"""

import time

TYPE = {
    "label": "Gitee",
    "host": "gitee.com",
    "baseUrl": "https://gitee.com/api/v5",
    "auth": "token",
    # 写操作交给 skill：会话里 @ 到对象时，这套说明会连同凭据环境变量一起给 Agent
    "skill": "gitee",
    "tokenHint": "只读就好：令牌只勾 projects 的读权限，别给全权限",
    "kinds": [
        {"id": "p", "label": "仓库"},
        {"id": "i", "label": "Issue"},
        {"id": "mr", "label": "合并请求"},
    ],
}


def _api(ctx, path, params=None, token=None):
    q = dict(params or {})
    if token:
        q["access_token"] = token
    ctx.throttle()
    try:
        return ctx.http(ctx.base_url() + path, q)
    except Exception as exc:  # noqa: BLE001 - 429 退一步再来一次
        if getattr(exc, "status", None) == 502 and "429" in str(getattr(exc, "message", "")):
            time.sleep(1.2)
            ctx.throttle()
            return ctx.http(ctx.base_url() + path, q)
        raise


def _split_key(ctx, key):
    """「owner/repo#12」拆成 (repo, 12)。没带仓库就用连接器的默认仓库。"""
    raw = str(key or "").strip()
    if "#" in raw:
        repo, _, rest = raw.partition("#")
        return repo.strip() or ctx.default_repo, rest.strip()
    return ctx.default_repo, raw


def _issue_ref(ctx, repo, r, kind):
    num = str(r.get("number") or r.get("id") or "")
    title = str(r.get("title") or "")
    head = "#" if kind == "i" else "!"
    desc = " · ".join(x for x in [
        str(r.get("state") or ""),
        str((r.get("assignee") or {}).get("login") or "未指派"),
        str(r.get("updated_at") or "")[:10]] if x)
    return ctx.ref(kind, num, label=f"{head}{num} {title}".strip(), desc=desc,
                   url=str(r.get("html_url") or ""),
                   params={"repo": repo, "number": num})


def probe(ctx):
    token = ctx.token
    steps = []

    def step(key, label, ok, detail, ms=0):
        steps.append({"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms})

    t0 = time.time()
    try:
        _api(ctx, "/user", {})
        reach = "HTTP 200"
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", "")
        if code in ("connector_auth", "connector_not_found"):
            reach = f"HTTP {401 if code == 'connector_auth' else 404}"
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
            user, _ = _api(ctx, "/user", {}, token)
            who = str((user or {}).get("login") or (user or {}).get("name") or "已认证")
            step("auth", "认证", True, f"已认证为 {who}", int((time.time() - t0) * 1000))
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
        info, _ = _api(ctx, "/repos/" + repo, {}, token)
        private = "私有" if (info or {}).get("private") else "公开"
        step("repo", "仓库", True, f"{repo}（{private}）", int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        step("repo", "仓库", False, _msg(exc))
        step("object", "对象", None, "未执行")
        return steps

    t0 = time.time()
    try:
        items, _ = _api(ctx, f"/repos/{repo}/issues",
                        {"state": "all", "per_page": 5, "sort": "updated"}, token)
        rows = [r for r in (items or []) if not r.get("pull_request")]
        sample = f"，样例：{rows[0].get('number') or rows[0].get('id')}" if rows else ""
        step("object", "对象", True, f"读到 {len(rows)} 条 issue{sample}",
             int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        step("object", "对象", False, _msg(exc))
    return steps


def _msg(exc):
    hint = getattr(exc, "hint", "")
    msg = getattr(exc, "message", str(exc))
    return msg + ("｜" + hint if hint else "")


def search(ctx, kind, q, limit=20):
    token = ctx.token
    ql = str(q or "").strip().lower()
    repo, _ = _split_key(ctx, q)
    out = []

    if kind == "p":
        if token:
            data, _ = _api(ctx, "/user/repos", {"per_page": 100, "sort": "updated"}, token)
        else:
            owner = (ctx.default_repo.split("/") or [""])[0]
            if not owner:
                raise ctx.error("connector_need_repo", "没配默认仓库，也没令牌，列不出仓库",
                                "填一个默认仓库，例如 owner/repo")
            data, _ = _api(ctx, f"/users/{owner}/repos", {"per_page": 100}, token)
        for r in data or []:
            full = str(r.get("full_name") or r.get("name") or "")
            if ql and ql not in full.lower() and ql not in str(r.get("description") or "").lower():
                continue
            out.append(ctx.ref("p", full, label=full,
                               desc=("私有" if r.get("private") else "公开")
                                    + (" · " + str(r.get("language")) if r.get("language") else ""),
                               url=str(r.get("html_url") or ""), params={"repo": full}))
            if len(out) >= limit:
                break
        return out

    if not repo:
        raise ctx.error("connector_need_repo", "还没定在哪个仓库里找",
                        "在连接器里填默认仓库，或按 owner/repo#编号 写全")
    if kind == "i":
        data, _ = _api(ctx, f"/repos/{repo}/issues",
                       {"state": "all", "per_page": 100, "sort": "updated"}, token)
        for r in data or []:
            if r.get("pull_request"):
                continue
            num = str(r.get("number") or r.get("id") or "")
            title = str(r.get("title") or "")
            if ql and ql not in num.lower() and ql not in title.lower():
                continue
            out.append(_issue_ref(ctx, repo, r, "i"))
            if len(out) >= limit:
                break
        return out

    if kind == "mr":
        data, _ = _api(ctx, f"/repos/{repo}/pulls", {"state": "all", "per_page": 100}, token)
        for r in data or []:
            num = str(r.get("number") or r.get("id") or "")
            title = str(r.get("title") or "")
            if ql and ql not in num.lower() and ql not in title.lower():
                continue
            out.append(ctx.ref("mr", num, label=f"!{num} {title}".strip(),
                               desc=" · ".join(x for x in [
                                   str(r.get("state") or ""),
                                   str((r.get("head") or {}).get("label") or ""),
                                   str(r.get("updated_at") or "")[:10]] if x),
                               url=str(r.get("html_url") or ""),
                               params={"repo": repo, "number": num}))
            if len(out) >= limit:
                break
        return out

    raise ctx.error("connector_kind_unknown", f"这个连接器没有对象种类 {kind}")


def resolve(ctx, kind, key):
    token = ctx.token
    if kind == "p":
        repo = str(key or "").strip()
        if not repo:
            raise ctx.error("connector_key_empty", "没给仓库名", "写成 owner/repo")
        data, _ = _api(ctx, f"/repos/{repo}", {}, token)
        return ctx.ref("p", repo, label=str(data.get("full_name") or repo),
                       desc=("私有" if data.get("private") else "公开")
                            + " · ★" + str(data.get("stargazers_count") or 0),
                       url=str(data.get("html_url") or ""), params={"repo": repo})
    repo, num = _split_key(ctx, key)
    if not repo:
        raise ctx.error("connector_need_repo", "还没定在哪个仓库里找",
                        "在连接器里填默认仓库，或按 owner/repo#编号 写全")
    if not num:
        raise ctx.error("connector_key_empty", "没给编号", f"例如 @{ctx.id}:i:IL4HO7")
    if kind == "i":
        data, _ = _api(ctx, f"/repos/{repo}/issues/{num}", {}, token)
        return _issue_ref(ctx, repo, dict(data or {}, number=num), "i")
    if kind == "mr":
        data, _ = _api(ctx, f"/repos/{repo}/pulls/{num}", {}, token)
        return ctx.ref("mr", num, label=f"!{num} {data.get('title') or ''}".strip(),
                       desc=" · ".join(x for x in [
                           str(data.get("state") or ""),
                           str((data.get("head") or {}).get("label") or ""),
                           str(data.get("updated_at") or "")[:10]] if x),
                       url=str(data.get("html_url") or ""),
                       params={"repo": repo, "number": num})
    raise ctx.error("connector_kind_unknown", f"这个连接器没有对象种类 {kind}")


def issues(ctx, repo="", state="open", page=1, per_page=20):
    """按状态分页列 issue。给「别的模块借连接器办事」用（软件工厂的工单源）。

    返回的是 Gitee 原样的 dict 列表：number / title / body / state / labels / user /
    assignee / updated_at / html_url 都在，调用方自己映射成它要的字段。
    """
    token = ctx.token
    repo = str(repo or "").strip() or ctx.default_repo
    if not repo:
        raise ctx.error("connector_need_repo", "还没定在哪个仓库里找",
                        "在连接器里填默认仓库，或按 owner/repo 写全")
    state = state if state in {"open", "closed", "all"} else "open"
    data, _ = _api(ctx, f"/repos/{repo}/issues",
                   {"state": state, "page": max(1, int(page or 1)),
                    "per_page": min(50, max(1, int(per_page or 20))),
                    "sort": "updated", "direction": "desc"}, token)
    # Gitee 的 issues 接口会把合并请求也混进来，工单台只要 issue
    return [r for r in (data or []) if isinstance(r, dict) and not r.get("pull_request")]


def issue(ctx, repo, number):
    """取单条 issue 原样数据（工单同步用）。"""
    token = ctx.token
    repo = str(repo or "").strip() or ctx.default_repo
    num = str(number or "").strip().lstrip("#").strip()
    if not repo:
        raise ctx.error("connector_need_repo", "还没定在哪个仓库里找",
                        "在连接器里填默认仓库，或按 owner/repo 写全")
    if not num:
        raise ctx.error("connector_key_empty", "没给编号", "例如 12")
    data, _ = _api(ctx, f"/repos/{repo}/issues/{num}", {}, token)
    return dict(data or {})


def detail(ctx, kind, key, with_comments=False):
    token = ctx.token
    if kind == "p":
        repo = str(key or "").strip()
        data, _ = _api(ctx, f"/repos/{repo}", {}, token)
        return {"ref": f"{ctx.id}:p:{repo}", "label": str(data.get("full_name") or repo),
                "url": str(data.get("html_url") or ""),
                "body": str(data.get("description") or ""), "comments": []}

    repo, num = _split_key(ctx, key)
    if not repo:
        raise ctx.error("connector_need_repo", "还没定在哪个仓库里找",
                        "在连接器里填默认仓库，或按 owner/repo#编号 写全")
    if not num:
        raise ctx.error("connector_key_empty", "没给编号", f"例如 @{ctx.id}:i:IL4HO7")
    path = f"/repos/{repo}/issues/{num}" if kind == "i" else f"/repos/{repo}/pulls/{num}"
    data, _ = _api(ctx, path, {}, token)
    out = {
        "ref": f"{ctx.id}:{kind}:{num}",
        "label": str(data.get("title") or f"#{num}"),
        "url": str(data.get("html_url") or ""),
        "state": str(data.get("state") or ""),
        "labels": [str((x or {}).get("name") or "") for x in (data.get("labels") or [])],
        "body": str(data.get("body") or ""),
        "comments": [],
    }
    if with_comments:
        try:
            rows, _ = _api(ctx, path + "/comments", {"per_page": 30}, token)
            for r in (rows or [])[:20]:
                out["comments"].append({
                    "user": str(((r.get("user") or {}).get("login")) or ""),
                    "at": str(r.get("created_at") or "")[:19].replace("T", " "),
                    "body": str(r.get("body") or ""),
                })
        except Exception:  # noqa: BLE001 - 评论取不到不算失败
            pass
    return out
