"""看板：一张视图定义 + 一次取数 = 一个实时图表。

为什么要分这一层：让 Agent 直接生成「带图表的 HTML」看着省事，实际是死路——
生成出来的是快照，台账第二天多几条它不会变；每次生成样式还不一样，用户记不住
哪个是准的；想改个筛选条件还得重跑一遍 Agent。

这里只存「要什么视图」：数据源是哪张表、算哪个指标、按什么维度、画成什么图。
取数走已有的 matters.aggregate，画图由前端同一套 SVG 负责。于是：
- 打开就是当前数据，不用重新生成；
- 同一张看板任何时候长一个样；
- 改筛选条件只改 JSON，不花 token。

存储是 `<数据目录>/views.json`，跟 matters.json 一样是给人看、能手改的格式。
写盘用 tmp + os.replace，避免写一半断电留下半个文件。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

from ..config import home_dir

SCHEMA_VERSION = 1

# 图形就这四种：够表达「趋势 / 构成 / 对比 / 单值」，再多就得引入图表库了。
CHART_KINDS = ("bar", "line", "pie", "kpi")
# 数据源：事项台账，或者连接器里的一张表。就这两种——「让 Agent 生成 HTML」是另一条
# 死路（生成完就是快照），所以不放进来源列表里。
SOURCES = ("matter", "connector")
# 连接器读表一次最多取这么多行：看板要聚合，取太少算出来的数就偏。
CONNECTOR_ROW_LIMIT = 2000
AGGS = ("count", "sum", "avg", "ratio")
PERIODS = ("day", "week", "month")

MAX_VIEWS = 80
NAME_MAX = 40

_lock = threading.RLock()


class ViewError(ValueError):
    """看板定义不合法：message 给人看，hint 说下一步怎么办。"""

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


def _path(home=None) -> Path:
    base = Path(home) if home else home_dir()
    return base / "views.json"


def _load_raw(home=None) -> dict:
    """读整个文件。文件坏掉不静默返回空——那会让所有看板凭空消失。"""
    p = _path(home)
    if not p.exists():
        return {"version": SCHEMA_VERSION, "views": []}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ViewError(f"views.json 读不出来：{exc}",
                        "这个文件是能手改的；改坏了就把它删掉重建，或按 README 的格式修回来") from exc
    if not isinstance(raw, dict):
        raise ViewError("views.json 顶层应该是一个对象（{\"views\": [...]}）")
    views = raw.get("views")
    if not isinstance(views, list):
        views = []
    return {"version": int(raw.get("version") or SCHEMA_VERSION), "views": views}


def _save_raw(home, data: dict) -> None:
    p = _path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _clip(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _norm(view: dict, existing: dict | None = None) -> dict:
    """把外部来的定义收拾成固定字段集。认不出来的东西一律报错，不静默丢掉。

    `existing` 有值时是「改一张已有的看板」：**没传的键沿用原值，传了就用新值**
    （传空串表示清空该字段）。这样改一个图型只要 `{"id": ..., "chart": "line"}`，
    不用把整份定义再抄一遍——抄一半漏掉 matter，就会报「没说要读哪张表」。
    """
    if not isinstance(view, dict):
        raise ViewError("看板定义应该是一个对象")

    def pick(key, default=""):
        if key in view:
            return view.get(key)
        if existing is not None:
            return existing.get(key, default)
        return default

    name = _clip(pick("name"), NAME_MAX)
    if not name:
        raise ViewError("看板得有个名字", "比如「git 提交节奏」")

    source = str(pick("source") or "matter").strip().lower()
    if source not in SOURCES:
        raise ViewError(f"没有「{source}」这种数据源",
                        "只能选：" + " / ".join(SOURCES)
                        + "（matter = 事项台账，connector = 连接器里的一张表）")

    matter = _clip(pick("matter"), 40)
    connector = _clip(pick("connector"), 60)
    kind = _clip(pick("kind"), 20)
    table = _clip(pick("table"), 120)
    if source == "matter":
        if not matter:
            raise ViewError("没说要读哪张表", "先 matter_list 看有哪些事项，把名字填进 matter")
    else:
        # 连接器这两个字段是必填：少一个就只能报错，不能猜一个默认连接器去读别人的表
        if not connector:
            raise ViewError("没说要读哪个连接器",
                            "把连接器 id 填进 connector（系统参数 → 连接器里能看到）")
        if not table:
            raise ViewError("没说要读连接器里的哪张表",
                            "把表名或表格标识填进 table；kind 一般是 sheet")

    chart = str(pick("chart") or "bar").strip().lower()
    if chart not in CHART_KINDS:
        raise ViewError(f"没有「{chart}」这种图", "只能选：" + " / ".join(CHART_KINDS))

    agg = str(pick("agg") or "count").strip().lower()
    if agg not in AGGS:
        raise ViewError(f"没有「{agg}」这种算法", "只能选：" + " / ".join(AGGS))

    period = str(pick("period") or "month").strip().lower()
    if period not in PERIODS:
        raise ViewError(f"没有「{period}」这种周期", "只能选：" + " / ".join(PERIODS))

    field = _clip(pick("field"), 40)
    truthy = _clip(pick("truthy"), 40)
    if agg in ("sum", "avg", "ratio") and not field:
        raise ViewError(f"{agg} 得说明算哪一列", "把列名填进 field，比如「耗时(分钟)」")
    if agg == "ratio" and not truthy:
        raise ViewError("ratio 得说明什么算「命中」", "比如 truthy=是，就统计这一列等于「是」的比例")

    group_by = _clip(pick("group_by"), 40)
    # 按某列分组时没有时间轴，折线没有任何意义，直接拦住而不是画成一条奇怪的线。
    if group_by and chart == "line":
        raise ViewError("按列分组的图不能画折线", "分组看构成用 pie，看对比用 bar")

    now = _now()
    base = dict(existing or {})
    out = {
        "id": base.get("id") or ("v_" + secrets.token_hex(4)),
        "name": name,
        "project": _clip(pick("project"), 60),
        "source": source,
        "matter": matter,
        "connector": connector,
        "kind": kind,
        "table": table,
        "chart": chart,
        "agg": agg,
        "period": period,
        "field": field,
        "truthy": truthy,
        "date_field": _clip(pick("date_field"), 40),
        "group_by": group_by,
        "order": int(pick("order", 0) or 0),
        "created": base.get("created") or now,
        "updated": now,
    }
    return out


def list_views(home=None, project: str = "") -> list[dict]:
    """列出看板。给了 project 就只要钉在这个项目上的（空字符串表示「不筛」）。"""
    with _lock:
        items = _load_raw(home)["views"]
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if project and str(item.get("project") or "") != project:
            continue
        out.append(item)
    out.sort(key=lambda v: (int(v.get("order") or 0), str(v.get("created") or "")))
    return out


def get(home=None, vid: str = "") -> dict:
    for item in list_views(home):
        if str(item.get("id") or "") == str(vid or ""):
            return item
    raise ViewError(f"没有 id 为「{vid}」的看板", "刷新一下列表，可能已经被删掉了")


def find(project: str = "", key: str = "", home=None) -> dict | None:
    """在某个项目的看板里按 id 或名字找一张。找不到返回 None，不抛错。

    引用里存的是 id（名字可能带空格，插进输入框会断）或者名字（人自己手打的），
    两种都认：先按 id 精确，再按名字，同名的取排序靠前那张。
    """
    key = str(key or "").strip()
    if not key:
        return None
    items = list_views(home, project=str(project or ""))
    for item in items:
        if str(item.get("id") or "") == key:
            return item
    for item in items:
        if str(item.get("name") or "") == key:
            return item
    return None


# 会话里 @ 一张看板的写法：@项目:<pid>:v:<id 或名字>。
# 名字里可能有空格，所以只截到空白/常见标点为止——手打「@项目:autoloop-ui:v:提交节奏，改一下」
# 时不能把逗号也吃进名字里。
_VIEW_REF = re.compile(r"@(?:项目|projects):([^\s:@]+):v:([^\s@，。、；！？,;]+)")


def ref_lines(text: str, home=None) -> list[str]:
    """把这句话里 @ 到的看板展开成「这是哪张、现在什么定义、要改该怎么改」。

    会话里 @ 一张看板，光给个名字 Agent 没法动手：改哪张、现在算什么、按什么分组
    全靠猜。这里把定原样摊开，改的时候传 id 就够了。
    """
    out: list[str] = []
    seen: set[str] = set()
    for pid, key in _VIEW_REF.findall(str(text or "")):
        name = str(key or "").strip()
        if not name:
            continue
        try:
            view = find(project=pid, key=name, home=home)
        except Exception:  # noqa: BLE001 - views.json 坏了也不该让这句话失败
            view = None
        if not view:
            continue
        vid = str(view.get("id") or "")
        if vid in seen:
            continue
        seen.add(vid)
        bits = [f"数据源 source={view.get('source') or 'matter'}"]
        if str(view.get("source") or "matter") == "connector":
            bits.append(f"连接器 connector=「{view.get('connector') or ''}」")
            bits.append(f"表 table=「{view.get('table') or ''}」")
            if view.get("kind"):
                bits.append(f"类型 kind={view.get('kind')}")
        else:
            bits.append(f"台账 matter=「{view.get('matter') or ''}」")
        bits += [f"图 chart={view.get('chart') or 'bar'}",
                 f"算法 agg={view.get('agg') or 'count'}"]
        if view.get("period"):
            bits.append(f"周期 period={view.get('period')}")
        if view.get("field"):
            bits.append(f"字段 field=「{view.get('field')}」")
        if view.get("group_by"):
            bits.append(f"按「{view.get('group_by')}」分组")
        out.append(f"- 看板「{view.get('name') or vid}」（id={vid}，项目 {pid}）："
                   + "、".join(bits)
                   + f"。要改这张就 view_save 带上 id={vid}，只传要改的字段（没传的沿用原值）；"
                   f"删掉用 view_delete id={vid}。")
    return out


def upsert(home=None, view: dict | None = None) -> dict:
    """新增或更新一张看板。带 id 就是更新，不带就是新建。"""
    view = dict(view or {})
    with _lock:
        data = _load_raw(home)
        items = data["views"]
        vid = str(view.get("id") or "").strip()
        existing = None
        if vid:
            for item in items:
                if isinstance(item, dict) and str(item.get("id") or "") == vid:
                    existing = item
                    break
            if existing is None:
                raise ViewError(f"没有 id 为「{vid}」的看板，改不了", "新建就别传 id")
        if existing is None and len([i for i in items if isinstance(i, dict)]) >= MAX_VIEWS:
            raise ViewError(f"看板最多 {MAX_VIEWS} 张", "先删掉不用的，再建新的")

        norm = _norm(view, existing)
        if existing is None:
            items.append(norm)
        else:
            index = items.index(existing)
            items[index] = norm
        _save_raw(home, {"version": SCHEMA_VERSION, "views": items})
        return norm


def delete(home=None, vid: str = "") -> bool:
    with _lock:
        data = _load_raw(home)
        items = data["views"]
        kept = [i for i in items
                if not (isinstance(i, dict) and str(i.get("id") or "") == str(vid or ""))]
        if len(kept) == len(items):
            return False
        _save_raw(home, {"version": SCHEMA_VERSION, "views": kept})
        return True


def data(home=None, vid: str = "") -> dict:
    """取这一张看板此刻的数据。表或列不在了就抛出带 hint 的错，不画一张空图糊弄人。"""
    from . import matters as _m

    view = get(home, vid)
    agg_key = str(view.get("agg") or "count")
    label = ""
    try:
        if str(view.get("source") or "matter") == "connector":
            rows, header, label = _connector_rows(view)
            # 聚合口径只有一份（matters.aggregate_rows），连接器和台账算出来的是同一个数
            got = _m.aggregate_rows(rows, header,
                                    agg=agg_key,
                                    period=str(view.get("period") or "month"),
                                    field=str(view.get("field") or ""),
                                    truthy=(str(view.get("truthy") or "").strip() or None),
                                    date_field=str(view.get("date_field") or ""),
                                    group_by=str(view.get("group_by") or ""))
        else:
            got = _m.aggregate(home=home,
                               matter=str(view.get("matter") or ""),
                               agg=agg_key,
                               period=str(view.get("period") or "month"),
                               field=str(view.get("field") or ""),
                               truthy=(str(view.get("truthy") or "").strip() or None),
                               date_field=str(view.get("date_field") or ""),
                               group_by=str(view.get("group_by") or ""))
    except _m.MatterError as exc:
        raise ViewError(f"「{view.get('name')}」取不到数：{exc}",
                        getattr(exc, "hint", "")) from exc

    points = [{"key": str(p.get("key") or ""),
               "value": p.get("value"),
               "rows": int(p.get("rows") or 0)}
              for p in (got.get("points") or [])]

    agg = str(view.get("agg") or "count")
    total = None
    if agg in ("count", "sum"):
        nums = [p["value"] for p in points if isinstance(p["value"], (int, float))]
        total = round(sum(nums), 2) if nums else 0
    elif agg == "avg":
        nums = [p["value"] for p in points if isinstance(p["value"], (int, float))]
        total = round(sum(nums) / len(nums), 2) if nums else None
    else:  # ratio：KPI 看最新一期，没值就是 None，不能当 0
        for p in reversed(points):
            if isinstance(p["value"], (int, float)):
                total = p["value"]
                break

    return {
        "view": view,
        "chart": str(view.get("chart") or "bar"),
        "points": points,
        "total": total,
        "unit": "%" if agg == "ratio" else "",
        "note": str(got.get("note") or ""),
        # 脚注上写「数据源：X」。连接器那张要带连接器名和表名，否则两张看板同名看不出区别
        "source_label": label,
        "as_of": _now(),
    }


def _connector_rows(view: dict) -> tuple[list[dict], list[str], str]:
    """从连接器读一张表，转成「一行一个字典」，并给出脚注上显示的名字。

    连接器返回的是 {columns, rows:[{id, cells}]}；cells 的键才是列名，所以这里摊平成
    行字典，交给和台账同一套聚合函数。任何失败都翻成 ViewError——看板上要能看见
    「哪个连接器、哪一步读不出来」，不是一张空图。
    """
    from .. import connectors as conn

    cid = str(view.get("connector") or "")
    kind = str(view.get("kind") or "sheet")
    table = str(view.get("table") or "")
    try:
        raw = conn.plugin_call(cid, "rows", kind, table, CONNECTOR_ROW_LIMIT)
    except conn.ConnectorError as exc:
        raise ViewError(f"连接器读不出这张表：{exc.message}",
                        exc.hint or "先在系统参数 → 连接器里点一次自检") from exc
    except Exception as exc:  # noqa: BLE001 - 插件怎么炸都不能让看板直接 500
        raise ViewError(f"连接器读表失败：{type(exc).__name__}: {exc}"[:300],
                        "看一眼连接器是不是还能用（系统参数 → 连接器 → 自检）") from exc
    if not isinstance(raw, dict):
        raise ViewError("连接器没按约定返回表格", "这个连接器类型可能没实现 rows()")

    rows: list[dict] = []
    for item in raw.get("rows") or []:
        if not isinstance(item, dict):
            continue
        cells = item.get("cells")
        rows.append({str(k): v for k, v in (cells if isinstance(cells, dict) else item).items()})
    header = [str(c) for c in (raw.get("columns") or []) if str(c).strip()]
    if not header and rows:
        seen: list[str] = []
        for r in rows:
            for k in r:
                if k not in seen:
                    seen.append(k)
        header = seen
    if not rows:
        raise ViewError("这张表读回来是空的",
                        "确认表名/页签对不对，或这张表本来就没数据")

    name = ""
    try:
        name = str((conn.get_connector(cid) or {}).get("name") or cid)
    except Exception:  # noqa: BLE001 - 名字取不到就用 id，不该因此读不出数
        name = cid
    # 插件自己给的 source 是人读的样子（xlsx 是「文件.xlsx / 工作表」）；没有就用 table
    # 原样——table 是喂给 rows() 的键，可能带 :: 这种分隔符，不如插件给的好看。
    shown = str(raw.get("source") or table)
    return rows, header, f"{name} / {shown}"

