"""WPS 云文档：对象是多维表格里的「数据表」。

读表靠 AirScript Webhook（sync_task）：
地址 = {服务地址}/api/v3/ide/file/{file_id}/script/{script_id}/sync_task，
令牌走 AirScript-Token 头，脚本必须 return JSON 字符串，结果在 data.result。
"""

import json
import re
import time

TYPE = {
    "label": "WPS 云文档",
    "host": "kdocs.cn",
    "baseUrl": "https://www.kdocs.cn",
    "auth": "token",
    # 同目录的 SKILL.md：写操作得先在 AirScript 脚本里加 action，手册里写了怎么加
    "skill": "wps",
    "tokenHint": "AirScript 脚本令牌（脚本页「生成 API 令牌」）；内网把地址改成 https://kdocs.corp.com",
    "kinds": [
        {"id": "t", "label": "数据表"},
    ],
    "fields": {
        "baseUrl": {"label": "服务地址",
                    "placeholder": "https://www.kdocs.cn 或内网 https://kdocs.corp.com"},
        "defaultRepo": {"label": "文件ID/脚本ID", "placeholder": "file_id/script_id"},
    },
}

ROWS = 5           # 正文里给几行样例
CELL = 60


def _ids(ctx):
    raw = str(ctx.cfg.get("defaultRepo") or "").strip()
    parts = [p for p in re.split(r"[/#|,\s]+", raw) if p]
    if len(parts) < 2:
        raise ctx.error("connector_need_repo", "文件ID和脚本ID 还没填全",
                        "按 file_id/script_id 填；两个 ID 都能从 Webhook 地址里抄")
    return parts[0], parts[1]


def _call(ctx, argv):
    fid, sid = _ids(ctx)
    url = f"{ctx.base_url()}/api/v3/ide/file/{fid}/script/{sid}/sync_task"
    headers = {"AirScript-Token": ctx.token} if ctx.token else {}
    ctx.throttle()
    resp, _ = ctx.post(url, {"Context": {"argv": argv}}, headers)
    if not isinstance(resp, dict):
        raise ctx.error("connector_http", "AirScript 返回的不是 JSON 对象",
                        "确认地址是 Webhook 地址（…/sync_task）", 502)
    code = resp.get("code")
    if code not in (0, "0", None):
        raise ctx.error("connector_wps_error", f"脚本返回 {code}：{resp.get('msg') or ''}".strip(),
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
            raise ctx.error("connector_wps_error",
                            f"脚本内部返回 {inner}：{data.get('msg') or ''}".strip(),
                            "看一眼脚本里的 action 分支有没有实现这一种", 502)
        return data.get("data")
    return data


def _sheets(ctx):
    data = _call(ctx, {"action": "sheets"})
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


def _sheet(ctx, key):
    want = str(key or "").strip()
    sheets = _sheets(ctx)
    hit = next((s for s in sheets if want in (s["name"], s["id"])), None)
    if not hit:
        names = "、".join(s["name"] for s in sheets[:8]) or "（空）"
        raise ctx.error("connector_not_found", f"表里没有 {want}", f"现有的表：{names}", 404)
    return hit


def _fields(ctx, sheet):
    data = _call(ctx, {"action": "fields", "sheetId": sheet["id"], "sheetName": sheet["name"]})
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


def _records(ctx, sheet, limit=ROWS):
    data = _call(ctx, {"action": "list", "sheetId": sheet["id"],
                       "sheetName": sheet["name"], "pageSize": limit})
    rows = data if isinstance(data, list) else (
        data.get("records") if isinstance(data, dict) else []) or []
    out = []
    for r in rows[:limit]:
        if isinstance(r, dict):
            vals = r.get("fields") if isinstance(r.get("fields"), dict) else r
            out.append({"id": str(r.get("id") or r.get("recordId") or ""), "fields": vals})
    return out


def _desc(sheet):
    bits = ["数据表"]
    if sheet.get("rows") not in (None, ""):
        bits.append(f"{sheet['rows']} 行")
    if sheet.get("cols") not in (None, ""):
        bits.append(f"{sheet['cols']} 列")
    return " · ".join(bits)


def probe(ctx):
    steps = []

    def step(key, label, ok, detail, ms=0):
        steps.append({"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms})

    if not ctx.token:
        step("auth", "令牌", False, "没填 AirScript 令牌", 0)
        step("target", "文件/脚本", None, "未执行")
        step("object", "数据表", None, "未执行")
        return steps

    # 先看文件+脚本这对 ID 能不能对上：对不上时 sync_task 直接 404
    t0 = time.time()
    try:
        fid, sid = _ids(ctx)
    except Exception as exc:  # noqa: BLE001
        msg = getattr(exc, "message", str(exc))
        hint = getattr(exc, "hint", "")
        step("target", "文件/脚本", False, msg + ("｜" + hint if hint else ""))
        step("object", "数据表", None, "未执行")
        return steps

    t0 = time.time()
    try:
        sheets = _sheets(ctx)
        step("target", "文件/脚本", True, f"{fid}/{sid} 可调用", int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        msg = getattr(exc, "message", str(exc))
        hint = getattr(exc, "hint", "")
        step("target", "文件/脚本", False, msg + ("｜" + hint if hint else ""))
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


def search(ctx, kind, q, limit=20):
    ql = str(q or "").strip().lower()
    out = []
    for s in _sheets(ctx):
        if ql and ql not in s["name"].lower():
            continue
        out.append(ctx.ref("t", s["name"], label=s["name"], desc=_desc(s),
                           params={"sheet": s["name"], "sheetId": s["id"]}))
        if len(out) >= limit:
            break
    return out


def resolve(ctx, kind, key):
    sheet = _sheet(ctx, key)
    desc = _desc(sheet)
    try:
        fields = _fields(ctx, sheet)
        if fields:
            desc += f" · {len(fields)} 字段"
    except Exception:  # noqa: BLE001 - 字段读不到不影响卡片
        fields = []
    return ctx.ref("t", sheet["name"], label=sheet["name"], desc=desc,
                   params={"sheet": sheet["name"], "sheetId": sheet["id"],
                           "fields": [f["name"] for f in fields]})


def detail(ctx, kind, key, with_comments=False):
    sheet = _sheet(ctx, key)
    lines = []
    try:
        fields = _fields(ctx, sheet)
        if fields:
            lines.append("字段（%d）：" % len(fields) + "、".join(
                f"{f['name']}({f['type']})" if f["type"] else f["name"] for f in fields))
    except Exception as exc:  # noqa: BLE001
        lines.append(f"字段没读到：{getattr(exc, 'message', exc)}")
    try:
        rows = _records(ctx, sheet)
        if rows:
            lines.append(f"前 {len(rows)} 行：")
            for r in rows:
                cells = [f"{k}={str(v)[:CELL]}" for k, v in (r["fields"] or {}).items()]
                lines.append("  " + " | ".join(cells))
        else:
            lines.append("这张表没有数据")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"取样例失败：{getattr(exc, 'message', exc)}")
    return {"ref": f"{ctx.id}:t:{sheet['name']}", "label": sheet["name"],
            "url": "", "state": "", "labels": [], "body": "\n".join(lines), "comments": []}


# ---------------------------------------------------------------- 读成表格（待办源用）

def _records_full(ctx, sheet, limit):
    """跟 _records 一样，只是不截成样例：一次要到 limit 条。"""
    data = _call(ctx, {"action": "list", "sheetId": sheet["id"],
                       "sheetName": sheet["name"], "pageSize": limit})
    rows = data if isinstance(data, list) else (
        data.get("records") if isinstance(data, dict) else []) or []
    out = []
    for i, r in enumerate(rows[:limit]):
        if not isinstance(r, dict):
            continue
        cells = r.get("fields") if isinstance(r.get("fields"), dict) else r
        out.append({"id": str(r.get("id") or r.get("recordId") or f"r{i}"), "cells": cells})
    return out


def rows(ctx, kind, key, limit=500):
    """把一张数据表读成 {columns, rows:[{id, cells}]}。

    列优先用脚本报的字段（顺序稳定），脚本没给字段就从记录里取键。
    这一步只读不写，所以谁的令牌就只能读到谁有的东西。
    """
    want = max(1, min(int(limit or 500), 1000))
    sheet = _sheet(ctx, key)
    try:
        cols = [f["name"] for f in _fields(ctx, sheet)]
    except Exception:  # noqa: BLE001 - 字段读不到就从记录里补
        cols = []
    recs = _records_full(ctx, sheet, want)
    if not cols:
        seen = []
        for r in recs:
            for k in (r["cells"] or {}):
                if k not in seen:
                    seen.append(str(k))
        cols = seen
    return {"columns": cols, "rows": recs, "source": sheet["name"]}
