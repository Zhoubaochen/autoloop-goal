"""连接器插件模板：复制这个目录，改名成你的类型（例如 jira），再改内容。

目录名就是类型 id（小写字母/数字/下划线/横线，最长 40），也是 @ 菜单里
`@类型:k:key` 的前缀。文件名必须是 connector.py。

三条硬规矩：

1. 只写这一个文件，不 import 主程序里的任何模块——需要的东西全从 ctx 拿。
2. 顶层必须有 TYPE 和 probe(ctx)；search / resolve / detail 按需要实现。
3. 地址、令牌、用户名、默认空间一律从 ctx 取，不许写死；内网 http 地址也要能用。

目录名以 `_` 或 `.` 开头的不会被加载，所以这个模板本身不会被当成连接器。
"""

from __future__ import annotations

# 建议写上 version（插件自己的版本）和 needs（要求的最低主程序版本）。
# 对不上不会拦加载，管理端和 `connector doctor` 会用黄字提示。
TYPE = {
    "label": "示例系统",
    "baseUrl": "https://example.internal/api",
    "auth": "token",              # token / basic / none，决定表单上要不要填口令
    "tokenHint": "只读权限即可",
    # 同目录放一份 SKILL.md（写操作手册），这里写上它的名字：
    # 会话里 @ 到对象时，会把这个 skill 和凭据环境变量一起交给 Agent
    "skill": "<类型名>",
    "version": "1.0.0",
    "needs": "0.22.50",
    "kinds": [
        {"id": "i", "label": "工单"},
        {"id": "p", "label": "页面"},
    ],
    # 类型专属的额外表单字段（可选）：{"默认空间": {"key": "defaultSpace"}}
    "fields": {},
}


def _base(ctx) -> str:
    """地址统一从这里取：表单里留空就用 TYPE.baseUrl，写短域名会自动补 https。"""
    return ctx.base_url(TYPE["baseUrl"])


def _headers(ctx) -> dict:
    if TYPE["auth"] == "basic":
        # 用户密码认证：ctx.user 是用户名，ctx.token 里存的是密码
        import base64
        raw = f"{ctx.user}:{ctx.token}".encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    if TYPE["auth"] == "none":
        return {}
    return {"Authorization": f"Bearer {ctx.token}"}


def probe(ctx):
    """连通性自检：每一步都要说清通没通、缺什么。别抛未捕获的异常。"""
    steps = []
    try:
        ctx.throttle()
        data, _ = ctx.http(_base(ctx) + "/ping", headers=_headers(ctx))
        steps.append({"name": "连通", "ok": True,
                      "detail": f"{_base(ctx)} 有响应"})
    except Exception as exc:  # noqa: BLE001
        steps.append({"name": "连通", "ok": False,
                      "detail": f"连不上：{exc}"})
    if not ctx.token:
        steps.append({"name": "口令", "ok": False, "detail": "没填令牌"})
    else:
        steps.append({"name": "口令", "ok": True, "detail": "已配置"})
    return steps


def search(ctx, kind, q, limit):
    """@ 菜单里检索：返回 [ctx.ref(...)]。q 可能是空串（表示列最近几条）。"""
    ctx.throttle()
    try:
        data, _ = ctx.http(_base(ctx) + "/search",
                           {"kind": kind, "q": q, "limit": limit},
                           _headers(ctx))
    except Exception as exc:  # noqa: BLE001
        raise ctx.error("example_search_failed", f"检索失败：{exc}",
                        "检查接口地址和令牌权限") from exc
    out = []
    for item in (data or {}).get("items") or []:
        out.append(ctx.ref(kind, str(item.get("id")), label=str(item.get("title") or ""),
                           desc=str(item.get("summary") or "")[:120],
                           url=str(item.get("url") or "")))
    return out


def resolve(ctx, kind, key):
    """把 @类型:k:key 解析成一条引用；找不到就抛 ctx.error(..., 404)。"""
    ctx.throttle()
    data, _ = ctx.http(f"{_base(ctx)}/{kind}/{key}", headers=_headers(ctx))
    if not data:
        raise ctx.error("example_not_found", f"没有 {kind}:{key}",
                        "确认编号对不对", 404)
    return ctx.ref(kind, str(data.get("id") or key),
                   label=str(data.get("title") or key),
                   desc=str(data.get("summary") or "")[:120],
                   url=str(data.get("url") or ""))


def detail(ctx, kind, key, with_comments=False):
    """正文：返回 {"label", "body", "url", "author", "updated", "comments"}。

    正文别做二次加工，会话侧会按字数预算截断，太长的只给 id 和提示。
    """
    ctx.throttle()
    data, _ = ctx.http(f"{_base(ctx)}/{kind}/{key}", headers=_headers(ctx))
    if not data:
        raise ctx.error("example_not_found", f"没有 {kind}:{key}", "", 404)
    out = {
        "label": str(data.get("title") or key),
        "body": str(data.get("body") or ""),
        "url": str(data.get("url") or ""),
        "author": str(data.get("author") or ""),
        "updated": str(data.get("updated") or ""),
    }
    if with_comments:
        comments, _ = ctx.http(f"{_base(ctx)}/{kind}/{key}/comments",
                               headers=_headers(ctx))
        out["comments"] = [{"user": str(c.get("author") or ""),
                            "at": str(c.get("at") or ""),
                            "body": str(c.get("body") or "")}
                           for c in (comments or [])]
    return out
