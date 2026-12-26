"""把本地表格连接器包成最小 MCP server（stdio）。

只做一件事：证明「连接器不必自造成私有协议，套一层 MCP 就能被 agent 直接调」。
逻辑一行没重写——直接 import 复用了 `autoloop.factory.sources.excel.ExcelSource`，
凭证/路径校验/列名别名/状态归一全走原来那套，这里只负责收发 JSON-RPC。

协议：MCP 2024-11-05，stdio，一行一个 JSON。
支持的方法：initialize / notifications/initialized / tools/list / tools/call / ping。

用法（opencode 注册）：
    opencode mcp add excel --global -- <python> <本文件>
"""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

PROTOCOL = "2024-11-05"
SERVER_INFO = {"name": "autoloop-excel", "version": "0.1.0"}

TOOLS = [
    {
        "name": "excel_list_issues",
        "description": (
            "列本地 Excel/CSV 表格里的工单行（列名认中英文：编号/标题/正文/状态/负责人）。"
            "适合回答「这张表里有哪些单」「还没做的有几条」。返回编号、标题、状态、负责人等。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "表格绝对路径（.xlsx/.xlsm/.csv）"},
                "state": {
                    "type": "string",
                    "enum": ["open", "closed", "all"],
                    "description": "只看未完成/已完成/全部，默认 open",
                },
                "page": {"type": "integer", "description": "第几页，从 1 开始，默认 1"},
                "per_page": {"type": "integer", "description": "每页条数，默认 20，最多 200"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "excel_get_issue",
        "description": "按编号取本地表格里的某一行工单，返回正文等完整字段。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "表格绝对路径（.xlsx/.xlsm/.csv）"},
                "number": {"type": "string", "description": "工单编号（表格里的编号列，或行号）"},
            },
            "required": ["path", "number"],
        },
    },
    {
        "name": "matter_list",
        "description": (
            "列出已登记的事项台账（一类事一张表）：事项名、别名、表路径、字段定义、现有行数。"
            "要从用户原话里记一条事项时，**先调这个**，按别名优先匹配已有事项；"
            "匹配不上再问用户要不要新建一类。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "match": {"type": "string", "description": "可选：原话片段，按别名匹配并标出命中哪一条"},
                "with_rows": {"type": "boolean", "description": "是否顺便数一下每张表现有多少条，默认 false"},
            },
        },
    },
    {
        "name": "matter_register",
        "description": (
            "登记一个新事项（一类事一张表）。传了 fields 就按它建表；"
            "只传已存在的 sheet 路径会自动读表头当字段。已登记过就更新别名/字段（不会清空已有数据）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "matter": {"type": "string", "description": "事项名，如「告警」「上线」"},
                "fields": {
                    "type": "array",
                    "description": "字段定义；type 只能取 text/number/enum/datetime/person",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "type": {"type": "string", "enum": ["text", "number", "enum", "datetime", "person"]},
                            "required": {"type": "boolean"},
                            "enum": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["name"],
                    },
                },
                "aliases": {"type": "array", "items": {"type": "string"},
                            "description": "别名，如 上线 的同义说法：发布、发版、上线"},
                "sheet": {"type": "string", "description": "已有表格的绝对路径；不传就默认放到 <数据目录>/事项表格/<事项>.xlsx"},
                "sheet_name": {"type": "string", "description": "工作表名，默认等于事项名"},
            },
            "required": ["matter"],
        },
    },
    {
        "name": "matter_append",
        "description": (
            "把一条已结构化的事项记录追加到它自己的表里。必填字段缺了会报错（不要编）；"
            "schema 里没有的键会进「额外字段」；内容完全相同的重复提交不会写第二行。"
            "选项类字段（类型、细类这类）的值必须来自字段已定义的选项，自造会被拒；"
            "先把事实照原样写进去，判断留给派生列。"
            "**这条工具不直写**：只生成一份待批准草案（返回 draft=true 和 draft_id），"
            "会话里会出现一张可编辑的卡，人在那儿改完点「批准写入」才真正落表。"
            "你不需要问用户「要不要写」，也不要试图绕过——这条路没有直写开关。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "matter": {"type": "string", "description": "事项名（或别名）"},
                "values": {"type": "object", "description": "字段名 → 值，字段名要和字段定义完全一致"},
                "when": {"type": "string", "description": "记录时间，默认当前时间"},
                "options": {"type": "object",
                            "description": "可选：字段名 → 这个字段此刻应该有哪些选项。只在该字段选项需要变时带，"
                                           "会先写回表头再按新选项校验"},
                "chat": {"type": "string", "description": "可选：这份草案该在哪个会话里等人批（会话 id）"},
            },
            "required": ["matter", "values"],
        },
    },
    {
        "name": "matter_update",
        "description": (
            "按行号或幂等键改某条记录。默认只许改**派生列**（agent 判出来的类型、细类、是否返工这类），"
            "重判重写是正常操作；事实列是人从原话抄的，改它要显式 allow_fact=true。"
            "选项类字段同样只能填已定义的选项。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "matter": {"type": "string", "description": "事项名（或别名）"},
                "row": {"type": "integer", "description": "Excel 行号（matter_rows 返回的 row），从 2 开始"},
                "key": {"type": "string", "description": "或者按幂等键定位"},
                "values": {"type": "object", "description": "字段名 → 新值"},
                "allow_fact": {"type": "boolean", "description": "确实要改事实列时才传 true"},
            },
            "required": ["matter", "values"],
        },
    },
    {
        "name": "matter_rows",
        "description": "读某个事项最近几条记录，用于回显「写进去的是什么」或做统计前的核对。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "matter": {"type": "string", "description": "事项名（或别名）"},
                "limit": {"type": "integer", "description": "取最近几条，默认 20"},
            },
            "required": ["matter"],
        },
    },
    {
        "name": "matter_aggregate",
        "description": "把某个事项表按周/月压成指标序列，用于 KR 取数或看趋势。ratio 的分母只算该字段有值的行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "matter": {"type": "string", "description": "事项名（或别名）"},
                "agg": {"type": "string", "enum": ["count", "ratio", "sum", "avg"],
                        "description": "count 计数 / ratio 占比(%) / sum 求和 / avg 均值，默认 count"},
                "period": {"type": "string", "enum": ["month", "week", "day"], "description": "按什么周期分组，默认 month"},
                "field": {"type": "string", "description": "ratio/sum/avg 用哪一列"},
                "date_field": {"type": "string", "description": "按哪一列分周期，默认取日期列"},
                "group_by": {"type": "string",
                             "description": "按哪一列分组（比如「类型」「细类」），给了就返回各组的条数/值，用于看构成"},
                "truthy": {"type": "array", "items": {"type": "string"},
                            "description": "ratio 时算作「是」的取值，默认 是/有效/true/1/y/yes"},
            },
            "required": ["matter"],
        },
    },
    {
        "name": "matter_set_fields",
        "description": "改某个事项表的表头：加字段会在「额外字段」前插列，改名会影响历史列归属，删字段默认只停用；要真删列把字段名放进 drop（会先备份）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "matter": {"type": "string", "description": "事项名（或别名）"},
                "fields": {"type": "array", "items": {"type": "object"},
                            "description": "完整字段表 [{name,type,required?,enum?}]，没列出的字段按停用处理"},
                "drop": {"type": "array", "items": {"type": "string"},
                          "description": "要真删掉的字段名（先从表里删列再删登记）"},
            },
            "required": ["matter", "fields"],
        },
    },
    {
        "name": "view_list",
        "description": (
            "列已钉的看板（视图定义）。带 project 就只看钉在这个项目卡片上的。"
            "带 with_data 会顺带取一次数，用来看这张图现在长什么样。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "项目 id，只看钉在这个项目上的"},
                "with_data": {"type": "boolean", "description": "顺便取数，默认 false"},
            },
        },
    },
    {
        "name": "view_save",
        "description": (
            "新建或修改一张看板，钉到项目卡片上。用户说「给我钉一个 XX 趋势/构成」时用。\n"
            "只需要决定「要什么视图」：读哪张事项表、算什么、按什么分组、画成什么图——不用自己画。\n"
            "选图：看趋势用 line，比大小用 bar，看构成（按某列分组）用 pie，单个数字用 kpi。\n"
            "没把握有哪些表就先调 matter_list；表里有哪些列看它的 fields。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "看板标题，如「告警按月趋势」"},
                "matter": {"type": "string", "description": "读哪张事项表（事项名，不是文件路径）"},
                "chart": {"type": "string", "enum": ["bar", "line", "pie", "kpi"],
                          "description": "画成什么图，默认 bar"},
                "agg": {"type": "string", "enum": ["count", "sum", "avg", "ratio"],
                        "description": "算什么，默认 count（计数）"},
                "period": {"type": "string", "enum": ["day", "week", "month"],
                           "description": "时间粒度，默认 month"},
                "field": {"type": "string", "description": "sum/avg/ratio 算哪一列"},
                "truthy": {"type": "string", "description": "ratio 时什么算「命中」，比如「是」"},
                "date_field": {"type": "string", "description": "按哪一列分周期，默认取日期列"},
                "group_by": {"type": "string", "description": "按哪一列分组（构成/对比）"},
                "project": {"type": "string", "description": "钉到哪个项目卡片上（项目 id）"},
                "order": {"type": "integer", "description": "排在前面的数字小，默认 0"},
                "id": {"type": "string", "description": "改已有看板时传它的 id；新建不要传"},
            },
            "required": ["name", "matter"],
        },
    },
    {
        "name": "view_delete",
        "description": "删掉一张看板。用户明确说要撤掉时用，先 view_list 拿到 id。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "看板 id（v_ 开头）"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "draft_notify",
        "description": (
            "把一段要发到群/通道的正文做成**待批准草案**（不会直接发）。"
            "用在「AI 先写好、人看过再发出去」的场景：入职欢迎、日报、公告、回复客户。"
            "调用后会话里出现一张可编辑的卡，人改完点「批准发送」才真的推给通道。"
            "正文要写成可以原样发出去的成品，不要写「我将要发…」这种过程描述。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要发出去的正文（成品，不是摘要）"},
                "channel": {"type": "string",
                            "description": "发到哪个通道名（config.json 的 channels 里配的）；不传就用默认通道"},
                "title": {"type": "string", "description": "可选：这条消息的一句话标题，给人看"},
                "chat": {"type": "string", "description": "可选：在哪个会话里等人批（会话 id）"},
            },
            "required": ["text"],
        },
    },
]


def _source():
    from autoloop.factory.sources.excel import ExcelSource
    return ExcelSource()


def _brief(item: dict) -> dict:
    """给模型看的精简字段：正文太长会吃上下文，列表里不带。"""
    return {
        "number": item.get("number"),
        "title": item.get("title"),
        "state": item.get("state"),
        "state_text": item.get("state_text"),
        "assignee": item.get("assignee"),
        "updated_at": item.get("updated_at"),
        "labels": item.get("labels"),
        "url": item.get("url"),
    }


def call(name: str, args: dict) -> str:
    if name == "draft_notify":
        from autoloop.config import home_dir, load_json
        from autoloop.factory import matters
        chan = str(args.get("channel") or "").strip()
        if not chan:
            try:
                cfg = load_json(Path(home_dir()) / "config.json")
            except Exception:
                cfg = {}
            picks = list(cfg.get("notify") or []) or list((cfg.get("channels") or {}).keys())
            chan = str(picks[0]) if picks else "desktop"
        rec = matters.save_notify_draft(
            text=str(args.get("text") or ""),
            channel=chan or "desktop",
            title=str(args.get("title") or ""),
            chat=str(args.get("chat") or os.environ.get("AUTOLOOP_CHAT_ID") or ""),
            source="mcp",
        )
        return json.dumps(rec, ensure_ascii=False, indent=2)
    if name.startswith("matter_"):
        return _call_matter(name, args)
    if name.startswith("view_"):
        return _call_view(name, args)
    src = _source()
    path = str(args.get("path") or "").strip()
    ctx = src.resolve(repo_path="", explicit=path)
    if name == "excel_list_issues":
        want = str(args.get("state") or "open").strip().lower()
        state = "" if want == "all" else want
        page = int(args.get("page") or 1)
        per_page = int(args.get("per_page") or 20)
        items, total = src.list_issues(ctx, state=state, page=page, per_page=per_page)
        return json.dumps({
            "file": ctx.get("repo_path"),
            "total": total,
            "page": page,
            "count": len(items),
            "items": [_brief(x) for x in items],
        }, ensure_ascii=False, indent=2)
    if name == "excel_get_issue":
        item = src.get_issue(ctx, str(args.get("number") or ""))
        return json.dumps(item, ensure_ascii=False, indent=2)
    raise ValueError(f"没有这个工具：{name}")


def _call_matter(name: str, args: dict) -> str:
    """事项台账：一类事一张表，登记表在数据目录的 matters.json。"""
    from autoloop.factory import matters

    def out(obj) -> str:
        return json.dumps(obj, ensure_ascii=False, indent=2)

    if name == "matter_list":
        items = matters.list_matters(with_rows=bool(args.get("with_rows")))
        probe = str(args.get("match") or "")
        hit = matters.match(text=probe) if probe else None
        return out({
            "store": str(matters.store_path()),
            "matched": (hit or {}).get("matter"),
            "matters": [{
                "matter": x.get("matter"),
                "aliases": x.get("aliases"),
                "sheet": x.get("sheet"),
                "sheet_name": x.get("sheet_name"),
                "fields": x.get("fields"),
                **({"rows": x["rows"]} if "rows" in x else {}),
            } for x in items],
        })
    if name == "matter_register":
        item = matters.register(
            matter=str(args.get("matter") or ""),
            fields=args.get("fields"),
            aliases=args.get("aliases"),
            sheet=str(args.get("sheet") or ""),
            sheet_name=str(args.get("sheet_name") or ""),
        )
        return out({"ok": True, "matter": item, "message": f"已登记「{item['matter']}」，表在 {item['sheet']}"})
    if name == "matter_append":
        # 只出草案，永远不直写。这个开关注定不能交给 Agent 判断：
        # 真机跑过一轮，Agent 看到「写完告诉我结果」就自己补了个 approve 直接落了表。
        # 人要不要跳过复核只能由人决定，所以这条路上干脆不存在直写。
        return out(matters.save_draft(
            matter=str(args.get("matter") or ""),
            values=args.get("values") or {},
            when=str(args.get("when") or ""),
            options=args.get("options") if isinstance(args.get("options"), dict) else None,
            source="mcp",
            chat=str(args.get("chat") or os.environ.get("AUTOLOOP_CHAT_ID") or ""),
        ))
    if name == "matter_update":
        return out(matters.update_row(
            matter=str(args.get("matter") or ""),
            row=int(args.get("row") or 0),
            key=str(args.get("key") or ""),
            values=args.get("values") or {},
            allow_fact=bool(args.get("allow_fact")),
        ))
    if name == "matter_rows":
        return out(matters.rows(matter=str(args.get("matter") or ""),
                                limit=int(args.get("limit") or 20)))
    if name == "matter_aggregate":
        return out(matters.aggregate(
            matter=str(args.get("matter") or ""),
            agg=str(args.get("agg") or "count"),
            period=str(args.get("period") or "month"),
            field=str(args.get("field") or ""),
            date_field=str(args.get("date_field") or ""),
            group_by=str(args.get("group_by") or ""),
            truthy=args.get("truthy"),
        ))
    if name == "matter_set_fields":
        return out(matters.set_fields(
            matter=str(args.get("matter") or ""),
            fields=args.get("fields") or [],
            drop=args.get("drop") or [],
        ))
    raise ValueError(f"没有这个工具：{name}")


def _call_view(name: str, args: dict) -> str:
    """看板：只存「要什么视图」，取数和画图在别处。改定义不花 token，打开就是当前数据。"""
    from autoloop.factory import views

    def out(obj) -> str:
        return json.dumps(obj, ensure_ascii=False, indent=2)

    if name == "view_list":
        items = views.list_views(project=str(args.get("project") or ""))
        if not args.get("with_data"):
            return out({"count": len(items), "views": items})
        got = []
        for item in items:
            try:
                got.append(views.data(vid=str(item.get("id") or "")))
            except views.ViewError as exc:  # 表被删/列改了：把原因带回去，不假装是空图
                got.append({"view": item, "error": str(exc), "hint": getattr(exc, "hint", "")})
        return out({"count": len(items), "views": got})

    if name == "view_save":
        item = views.upsert(view={
            "id": str(args.get("id") or ""),
            "name": args.get("name"),
            "matter": args.get("matter"),
            "chart": args.get("chart"),
            "agg": args.get("agg"),
            "period": args.get("period"),
            "field": args.get("field"),
            "truthy": args.get("truthy"),
            "date_field": args.get("date_field"),
            "group_by": args.get("group_by"),
            "project": args.get("project"),
            "order": args.get("order") or 0,
        })
        # 存完立刻取一次数：定义写错了（列名不存在之类）现在就报，别等用户打开看板才发现。
        probe = ""
        failed = ""
        try:
            got = views.data(vid=item["id"])
            probe = f"{len(got['points'])} 个数据点，合计 {got.get('total')}"
        except views.ViewError as exc:
            failed = str(exc)
            probe = f"取数失败：{failed}"
        message = f"已钉上「{item['name']}」（{item['chart']}，{item['matter']}）"
        if failed:
            message = f"「{item['name']}」的定义已存，但取不到数，先改一下字段：{failed}"
        return out({"ok": not failed, "view": item, "probe": probe,
                    "warn": failed, "message": message})

    if name == "view_delete":
        ok = views.delete(vid=str(args.get("id") or ""))
        if not ok:
            raise ValueError(f"没有 id 为「{args.get('id')}」的看板")
        return out({"ok": True, "message": "已删掉"})

    raise ValueError(f"没有这个工具：{name}")


def reply(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg: dict) -> dict | None:
    mid = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        }}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        try:
            text = call(name, args)
            return {"jsonrpc": "2.0", "id": mid,
                    "result": {"content": [{"type": "text", "text": text}], "isError": False}}
        except Exception as exc:  # noqa: BLE001 - 工具失败要把原因原样交回去，别让 agent 猜
            detail = f"{type(exc).__name__}: {exc}"
            hint = getattr(exc, "hint", "")
            if hint:
                detail += f"\n建议：{hint}"
            return {"jsonrpc": "2.0", "id": mid,
                    "result": {"content": [{"type": "text", "text": detail}], "isError": True}}
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"不认识的方法：{method}"}}


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001 - 老 python 没有 reconfigure 就按默认编码走
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            out = handle(msg)
        except Exception:  # noqa: BLE001 - 兜底：服务不能因为一条坏消息就退出
            sys.stderr.write(traceback.format_exc())
            continue
        if out is not None:
            reply(out)


if __name__ == "__main__":
    main()
