"""事项台账：一段话 → 一条结构化记录 → 落进「这类事」自己的那张表。

设计只有一条原则：**表头就是字段定义**。一个事项一张表，表的第一行就是 schema，
所以不需要另外维护一份表单配置——加一类事 = 加一张表，不写代码也不改配置。

登记表本身很小，就一个 JSON（默认 `<数据目录>/matters.json`）：

    {"version": 1, "matters": [
      {"matter": "告警", "aliases": ["告警", "报警", "alarm"],
       "sheet": "C:\\\\...\\\\事项表格\\\\告警.xlsx", "sheet_name": "告警",
       "fields": [{"name": "告警等级", "type": "enum", "enum": ["1","2","3","4"]},
                  {"name": "内容", "type": "text", "required": true},
                  {"name": "时间", "type": "datetime"}]}
    ]}

表里每一行的列固定是：序号 / <字段...> / 额外字段 / 记录时间 / 幂等键。
最后两列是给机器用的：幂等键挡住重复提交，额外字段接住 schema 里没有但原话里有的信息。

这个模块不联网、不调模型、也不依赖 flask：MCP server、页面接口、测试都用它。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import threading
from datetime import datetime
from pathlib import Path

# 列顺序：序号在最前，人工读表顺着看；三列机器列放最后，人加字段时不容易插到中间
COL_SEQ = "序号"
COL_EXTRA = "额外字段"
COL_AT = "记录时间"
COL_KEY = "幂等键"
RESERVED = (COL_SEQ, COL_EXTRA, COL_AT, COL_KEY)

# 业务日期：报表按它分月，不按写入时刻。抽不到就留空，统计时回落到记录时间
COL_DATE = "日期"

# 一个工作簿装一类事，sheet 名就是事项名。按领域分册，文件不会越攒越多，
# 换季度、换目标也接着往下记——趋势得连续，不然「每月不超过 50 个」月月从 0 算。
DEFAULT_BOOK = "事项台账"
BOOK_KEYWORDS = (
    ("运维台账", ("告警", "报警", "alarm", "故障", "值班", "巡检", "舆情", "工单")),
    ("交付台账", ("上线", "发布", "交付", "需求", "版本", "变更")),
)
_LOCK = threading.RLock()          # 同一工作簿里多 sheet，写要串行，否则整文件保存会互相盖掉

# 字段类型就这几种：够出图，也不会让模型自由发挥
TYPES = ("text", "number", "enum", "datetime", "person")


class MatterError(Exception):
    """带「怎么办」的错误：agent 会把 hint 原样交给用户，别让它猜。"""

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


# ---------------------------------------------------------------- 登记表

def store_path(home=None) -> Path:
    if home is None:
        from ..config import home_dir
        base = home_dir()
    else:
        base = Path(home).expanduser()
    return Path(base) / "matters.json"


def load(home=None) -> dict:
    path = store_path(home)
    if not path.is_file():
        return {"version": 1, "matters": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MatterError(f"事项登记表读不出来：{exc}", f"检查文件是不是坏了：{path}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("matters"), list):
        raise MatterError("事项登记表格式不对", f"应为 {{\"matters\": [...]}}：{path}")
    return data


def save(data: dict, home=None) -> Path:
    path = store_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)                      # 先写临时文件再替换，半截 JSON 不会留在盘上
    return path


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _find(data: dict, name: str) -> dict | None:
    want = str(name or "").strip().lower()
    for item in data.get("matters", []):
        if str(item.get("matter", "")).strip().lower() == want:
            return item
        aliases = [str(a).strip().lower() for a in item.get("aliases") or []]
        if want and want in aliases:
            return item
    return None


def match(home=None, text: str = "") -> dict | None:
    """按别名在用户原话里找已登记的事项；长的别名优先，避免「告警」压过「告警升级」。"""
    raw = str(text or "").lower()
    if not raw.strip():
        return None
    best, best_len = None, 0
    for item in load(home).get("matters", []):
        words = [str(item.get("matter") or "")] + [str(a) for a in item.get("aliases") or []]
        for word in words:
            w = word.strip().lower()
            if w and w in raw and len(w) > best_len:
                best, best_len = item, len(w)
    return best


def _norm_fields(fields) -> list[dict]:
    out = []
    for raw in fields or []:
        if isinstance(raw, str):
            raw = {"name": raw}
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name or name in RESERVED:
            continue                        # 机器列的名字不许被业务字段占用
        kind = str(raw.get("type") or "text").strip().lower()
        if kind not in TYPES:
            kind = "text"
        field = {"name": name, "type": kind}
        if kind == "enum":
            values = raw.get("enum") or raw.get("values") or []
            field["enum"] = [str(v) for v in values if str(v).strip()]
        if raw.get("required"):
            field["required"] = True
        out.append(field)
    return out


def register(home=None, matter: str = "", fields=None, aliases=None,
             sheet: str = "", sheet_name: str = "", adopt: bool = True,
             book: str = "") -> dict:
    """登记一个事项。

    - 没给 fields 且 `sheet` 已存在：直接读表头当字段（接入已有表的路径）；
    - 没给 fields 也没表：报错，让调用方先定字段（不替用户瞎猜 schema）；
    - adopt=False 时不会读已有表头，也不会建表；
    - `book` 指定装这块表的工作簿（如「运维台账.xlsx」），sheet 名默认取事项名。
      同一工作簿里一个事项一个 sheet，事项再多也只多 sheet、不多文件。
    """
    name = str(matter or "").strip()
    if not name:
        raise MatterError("事项名不能为空", "例如「告警」「上线」「故障」")
    data = load(home)
    item = _find(data, name)
    sheet = str(sheet or "").strip().strip('"')
    book = str(book or "").strip().strip('"')
    if not sheet and item:
        sheet = str(item.get("sheet") or "")
    if not sheet and book:
        sheet = str(book_path(home, book))
    if not sheet:
        sheet = str(book_path(home, default_book(name)))
    fields = _norm_fields(fields)
    if Path(sheet).is_file() and adopt and not fields:
        fields = _fields_from_sheet(Path(sheet), sheet_name)
    if not fields:
        raise MatterError(
            f"事项「{name}」还没有字段定义",
            "先给一组字段（名称 + 类型），或指定一张已存在的表格让我读表头")
    if sheet_name:
        target_sheet = str(sheet_name)
    elif item and str(item.get("sheet") or "") == sheet and item.get("sheet_name"):
        target_sheet = str(item.get("sheet_name"))      # 换工作簿时别把老 sheet 名带过去
    else:
        target_sheet = name
    tx = {
        "matter": name,
        "aliases": sorted({str(a).strip() for a in (aliases or []) if str(a).strip()} | {name}),
        "sheet": sheet,
        "sheet_name": target_sheet[:31],
        "fields": fields,
        "updated": _now(),
    }
    if item:
        tx["created"] = item.get("created") or _now()
        data["matters"] = [tx if x is item else x for x in data["matters"]]
    else:
        tx["created"] = _now()
        data["matters"].append(tx)
    save(data, home)
    if adopt:
        _ensure_sheet(tx)                   # 表不在就建，在就核对表头
    return tx


def sheet_root(home=None) -> Path:
    if home is None:
        from ..config import home_dir
        base = home_dir()
    else:
        base = Path(home).expanduser()
    return Path(base) / "事项表格"


def default_book(matter: str) -> str:
    """按事项名猜它归哪本册。猜不准就落到「事项台账」，人可以在建表时改。"""
    text = str(matter or "").lower()
    for book, words in BOOK_KEYWORDS:
        if any(w.lower() in text for w in words):
            return book
    return DEFAULT_BOOK


def book_path(home=None, book: str = "") -> Path:
    name = str(book or "").strip() or DEFAULT_BOOK
    if not name.lower().endswith((".xlsx", ".xlsm")):
        name += ".xlsx"
    p = Path(name)
    return p if p.is_absolute() else sheet_root(home) / p.name


def list_matters(home=None, with_rows: bool = False) -> list[dict]:
    out = []
    for item in load(home).get("matters", []):
        row = dict(item)
        if with_rows:
            try:
                row["rows"] = len(_read_sheet(item))
            except Exception:              # noqa: BLE001 - 表被删了也要能列出来
                row["rows"] = None
        out.append(row)
    return out


# ---------------------------------------------------------------- 表格读写

def _ws_of(wb, item: dict, create: bool = False):
    """按名字取工作表。一个工作簿装多个事项，所以绝不能默默退到 active——
    那会把「告警」的行写进「值班」那张 sheet。"""
    name = str(item.get("sheet_name") or item.get("matter") or "").strip()[:31]
    if name and name in wb.sheetnames:
        return wb[name]
    if create:
        return wb.create_sheet(name or "Sheet1")
    raise MatterError(
        f"工作簿里没有工作表「{name}」",
        f"现在有这些：{'、'.join(wb.sheetnames)}；表被人改名或删了，"
        f"先看一眼再决定是重建还是指到别的 sheet")


def _sheet_of(item: dict):
    from openpyxl import load_workbook
    path = Path(str(item.get("sheet") or ""))
    if not path.is_file():
        raise MatterError(f"表格不存在：{path}",
                          "表被移动或删了；重新登记事项（matter_register）会按原字段重建")
    wb = load_workbook(path)
    ws = _ws_of(wb, item)
    return wb, ws, path


def _header(ws) -> list[str]:
    first = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
    return [str(c or "").strip() for c in first]


def _col(header: list[str], name: str) -> int | None:
    for i, h in enumerate(header):
        if h == name:
            return i + 1
    return None


def _fields_from_sheet(path: Path, sheet_name: str = "") -> list[dict]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[sheet_name] if sheet_name and sheet_name in wb.sheetnames else wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not rows:
        raise MatterError(f"表格是空的，读不到表头：{path}", "先在第一行写上列名，或在登记时直接给字段")
    header = [str(c or "").strip() for c in rows[0]]
    fields = [{"name": h, "type": _guess_type(h, [r[i] if i < len(r) else None for r in rows[1:51]])}
              for i, h in enumerate(header) if h and h not in RESERVED]
    if not fields:
        raise MatterError(f"表头里没有可用列：{path}", "第一行放业务列名，别只放序号")
    return fields


def _guess_type(name: str, values: list) -> str:
    got = [v for v in values if v not in (None, "")]
    if not got:
        return "text"
    if any(k in name for k in ("时间", "日期", "date", "time")):
        return "datetime"
    if any(k in name for k in ("负责人", "处理人", "经办人", "owner", "person")):
        return "person"
    nums = 0
    for v in got:
        try:
            float(str(v))
            nums += 1
        except (TypeError, ValueError):
            pass
    if nums == len(got):
        return "number"
    uniq = {str(v).strip() for v in got}
    # 取值重复率高才算枚举：一列全是各不相同的自由文本（内容、标题）不该被当成枚举
    if len(uniq) <= 12 and len(uniq) <= max(2, len(got) // 3):
        return "enum"
    return "text"


def _style_header(ws) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    fill = PatternFill("solid", fgColor="F2F4F7")
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = fill
        cell.alignment = Alignment(vertical="center")
    ws.freeze_panes = "A2"


def _ensure_sheet(item: dict) -> Path:
    """工作簿/工作表不在就按字段建出来；在就核对表头。

    一个工作簿装多个事项，所以「文件在、这个 sheet 不在」是常态：
    这时只补一张新 sheet，不动别的 sheet。
    """
    path = Path(str(item.get("sheet") or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [f["name"] for f in item.get("fields") or []]
    header = [COL_SEQ] + fields + [COL_EXTRA, COL_AT, COL_KEY]
    from openpyxl import Workbook, load_workbook
    if not path.is_file():
        wb = Workbook()
        ws = wb.active
        ws.title = (str(item.get("sheet_name") or item.get("matter") or "Sheet1")[:31]) or "Sheet1"
        ws.append(header)
        _style_header(ws)
        _widths(ws, header)
        wb.save(path)
        return path
    wb = load_workbook(path)
    want = str(item.get("sheet_name") or item.get("matter") or "")[:31]
    if want and want not in wb.sheetnames:
        ws = wb.create_sheet(want)
        ws.append(header)
        _style_header(ws)
        _widths(ws, header)
        wb.save(path)
        wb.close()
        return path
    ws = _ws_of(wb, item, create=True)
    have = _header(ws)
    if not have or all(not h for h in have):
        ws.append(header)                   # 只在表头为空时补，绝不覆盖别人写的表头
        _style_header(ws)
        _widths(ws, header)
        wb.save(path)
        wb.close()
        return path
    missing = [h for h in fields if h not in have]
    if missing:
        wb.close()
        raise MatterError(
            f"表格表头和事项字段对不上，缺这些列：{'、'.join(missing)}",
            f"表头现在是：{'、'.join(h for h in have if h)}；要么把列补上，要么用 "
            f"matter_register 重新对齐字段（不会自己插列，避免写错位置）")
    wb.close()
    return path


def _widths(ws, header: list[str]) -> None:
    for i, name in enumerate(header, start=1):
        letter = ws.cell(row=1, column=i).column_letter
        ws.column_dimensions[letter].width = max(8, min(38, len(name) * 2 + 6))


def _read_sheet(item: dict) -> list[dict]:
    wb, ws, _ = _sheet_of(item)
    header = _header(ws)
    out = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if row is None or all(c in (None, "") for c in row):
            continue
        out.append({h: row[i] if i < len(row) else None for i, h in enumerate(header) if h})
    wb.close()
    return out


def rows(home=None, matter: str = "", limit: int = 50) -> dict:
    item = _find(load(home), matter)
    if item is None:
        raise MatterError(f"没登记过事项「{matter}」", "先 matter_list 看看现在有哪几类")
    data = _read_sheet(item)
    tail = data[-int(limit):] if limit and int(limit) > 0 else data
    return {"matter": item["matter"], "sheet": item["sheet"],
            "fields": item.get("fields"), "total": len(data), "rows": tail}


# ---------------------------------------------------------------- 写一行

def _coerce(field: dict, value):
    kind = field.get("type") or "text"
    text = "" if value is None else str(value).strip()
    if kind == "number" and text:
        try:
            num = float(text)
            return int(num) if num.is_integer() else num
        except ValueError:
            raise MatterError(f"「{field['name']}」要填数字，收到的是：{text}",
                              "把单位去掉或换成纯数字，例如 2 而不是「2 级」")
    return text


def _idem(item: dict, values: dict) -> str:
    # 按字段名排序拼，不按 fields 顺序：调一次字段顺序不该让老记录变成「新记录」
    names = sorted(f["name"] for f in item.get("fields") or [] if f.get("name") not in (None, ""))
    payload = json.dumps([[n, values.get(n, "")] for n in names], ensure_ascii=False)
    return hashlib.sha1((item["matter"] + "|" + payload).encode("utf-8")).hexdigest()[:16]


def append(home=None, matter: str = "", values: dict | None = None,
           when: str = "", allow_duplicate: bool = False) -> dict:
    """把一条记录追加到该事项的表中。

    - 必填字段缺了直接报错，并说清缺哪个；
    - schema 里没有的键进「额外字段」，不丢；
    - 幂等键相同的行已存在就返回 duplicate，重复提交不会写第二行。
    """
    item = _find(load(home), matter)
    if item is None:
        raise MatterError(f"没登记过事项「{matter}」",
                          "先 matter_list 看已有事项；确实是新的一类，让用户确认后用 matter_register 登记")
    fields = item.get("fields") or []
    given = {str(k).strip(): v for k, v in (values or {}).items()}
    clean, unknown, warn = {}, {}, []
    for field in fields:
        name = field["name"]
        has = name in given and str(given.get(name) or "").strip() != ""
        if not has:
            if field.get("required"):
                raise MatterError(
                    f"「{item['matter']}」的必填字段缺了：{name}",
                    "从原话里补这一项再写；原话确实没有就先问用户，别编")
            clean[name] = ""
            continue
        clean[name] = _coerce(field, given.pop(name))
        if field.get("enum") and clean[name] and clean[name] not in field["enum"]:
            warn.append(f"{name}={clean[name]} 不在枚举 {field['enum']} 里，已按原值写入")
    for key, value in given.items():
        if str(value or "").strip():
            unknown[key] = value
    key = _idem(item, clean)
    with _LOCK:
        path = _ensure_sheet(item)
        from openpyxl import load_workbook
        wb = load_workbook(path)
        try:
            ws = _ws_of(wb, item)
            header = _header(ws)
            key_col = _col(header, COL_KEY)
            if not allow_duplicate and key_col:
                for row in ws.iter_rows(min_row=2, values_only=True):
                    if key_col - 1 < len(row) and str(row[key_col - 1] or "") == key:
                        return {"ok": True, "duplicate": True, "matter": item["matter"],
                                "sheet": str(path), "row": None, "warnings": warn,
                                "message": f"同样的内容之前已经记过（幂等键 {key}），没有重复写入"}
            seq_col = _col(header, COL_SEQ)
            seq = (ws.max_row if ws.max_row > 1 else 1) if seq_col else None
            record = {}
            for name in header:
                if name == COL_SEQ:
                    record[name] = seq
                elif name in clean:
                    record[name] = clean[name]
                elif name == COL_EXTRA:
                    record[name] = json.dumps(unknown, ensure_ascii=False) if unknown else ""
                elif name == COL_AT:
                    record[name] = when or _now()
                elif name == COL_KEY:
                    record[name] = key
                else:
                    record[name] = ""
            new_row = ws.max_row + 1
            for i, name in enumerate(header, start=1):
                if not name:
                    continue
                ws.cell(row=new_row, column=i, value=record.get(name, ""))
            _save_book(wb, path)
        finally:
            wb.close()
    return {"ok": True, "duplicate": False, "matter": item["matter"], "sheet": str(path),
            "sheet_name": str(item.get("sheet_name") or ""), "row": new_row,
            "seq": seq if seq_col else new_row - 1, "values": clean,
            "extra": unknown, "warnings": warn, "key": key,
            "message": f"已写入「{item['matter']}」第 {seq if seq_col else new_row - 1} 条"}


def delete_row(home=None, matter: str = "", row: int = 0, expect: str = "") -> dict:
    """按 Excel 行号删一行；expect 传幂等键可防删错行。"""
    item = _find(load(home), matter)
    if item is None:
        raise MatterError(f"没登记过事项「{matter}」", "先 matter_list")
    with _LOCK:
        path = _ensure_sheet(item)
        from openpyxl import load_workbook
        wb = load_workbook(path)
        try:
            ws = _ws_of(wb, item)
            row = int(row or 0)
            if row < 2 or row > ws.max_row:
                raise MatterError(f"行号超出范围：{row}",
                                  "表格数据从第 2 行开始，按 matter_rows 返回的 row 删")
            if expect:
                header = _header(ws)
                key_col = _col(header, COL_KEY)
                got = ws.cell(row=row, column=key_col).value if key_col else None
                if str(got or "") != str(expect):
                    raise MatterError("这一行的幂等键对不上，可能已经变了",
                                      "重新 matter_rows 看一眼再删")
            ws.delete_rows(row, 1)
            _save_book(wb, path)
        finally:
            wb.close()
    return {"ok": True, "matter": item["matter"], "deleted_row": row,
            "message": f"已删除「{item['matter']}」第 {row} 行"}


# ---------------------------------------------------------------- 改表头

def set_fields(home=None, matter: str = "", fields=None, drop=None) -> dict:
    """改这张表的字段（= 改表头）。

    - 新字段表里没有的列：在「额外字段」之前插一列，历史行该列留空；
    - 字段改名：老名字传进 `drop` 会被真删列（先备份），否则当停用处理——
      停用只从表单和校验里拿掉，列和数据都留着，免得回头想按这列回看就没了；
    - 类型/枚举改动只落在登记表，不动已有数据。
    """
    data = load(home)
    item = _find(data, matter)
    if item is None:
        raise MatterError(f"没登记过事项「{matter}」", "先 matter_list 看看现在有哪几类")
    want = _norm_fields(fields)
    drop = {str(x).strip() for x in (drop or []) if str(x).strip()}
    if not want and drop:
        # 只删列、不动其它字段定义：拿现有字段当基准，免得调用方为了删一列被迫列全量。
        # 已停用的字段不回到 want 里，否则「删一列」会顺手把以前停用的列又打开。
        want = [dict(f) for f in (item.get("fields") or [])
                if f.get("name") not in drop and f.get("enabled") is not False]
    if not want:
        raise MatterError("字段不能全空", "至少留一个字段；不要这张表就删事项")
    old = {str(f.get("name")): f for f in item.get("fields") or []}
    added = [f for f in want if f["name"] not in old]
    changed = []
    merged = []
    for f in want:
        prev = old.get(f["name"])
        if prev:
            if (prev.get("type") != f["type"] or (prev.get("enum") or []) != (f.get("enum") or [])
                    or bool(prev.get("required")) != bool(f.get("required"))):
                changed.append(f["name"])
            merged.append({**prev, **f, "enabled": True})
        else:
            merged.append({**f, "enabled": True})
    dropped, disabled, kept = [], [], []
    for name, prev in old.items():
        if name in {f["name"] for f in want}:
            continue
        if name in drop:
            dropped.append(name)
        else:
            disabled.append(name)
            merged.append({**prev, "enabled": False})
    with _LOCK:
        path = Path(str(item.get("sheet") or ""))
        if added or dropped:
            _rewrite_header(item, added, dropped)
        data = load(home)
        item2 = _find(data, matter)
        item2["fields"] = merged
        item2["updated"] = _now()
        save(data, home)
        _ensure_sheet(item2)
    return {"ok": True, "matter": item2["matter"], "sheet": str(path),
            "sheet_name": item2.get("sheet_name"),
            "fields": merged,
            "added": [f["name"] for f in added], "dropped": dropped,
            "disabled": disabled, "changed": changed,
            "message": "；".join(x for x in (
                f"加了 {len(added)} 列" if added else "",
                f"删了 {len(dropped)} 列（已备份）" if dropped else "",
                f"停用 {len(disabled)} 列" if disabled else "",
                f"改了 {len(changed)} 列的类型/选项" if changed else "") if x) or "字段没变化"}


def _rewrite_header(item: dict, added: list[dict], dropped: list[str]) -> None:
    """真的动表头：加列插在「额外字段」前，删列先整本备份。"""
    path = Path(str(item.get("sheet") or ""))
    if not path.is_file():
        _ensure_sheet(item)
        path = Path(str(item.get("sheet") or ""))
    if path.is_file():
        bak = path.parent / ".backup"
        bak.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copyfile(path, bak / f"{path.stem}-{stamp}{path.suffix}")
    from openpyxl import load_workbook
    wb = load_workbook(path)
    try:
        ws = _ws_of(wb, item, create=True)
        header = _header(ws)
        for name in dropped:
            idx = _col(header, name)
            if idx:
                ws.delete_cols(idx, 1)      # 右边的列和整行数据一起左移，不用手工搬
                header = _header(ws)
        for field in added:
            extra = _col(header, COL_EXTRA)
            pos = extra or (len(header) + 1)
            ws.insert_cols(pos, 1)
            ws.cell(row=1, column=pos, value=field["name"])
            _style_row1(ws)
            header = _header(ws)
            _widths(ws, [h for h in header if h])
        _save_book(wb, path)
    finally:
        wb.close()


def _style_row1(ws) -> None:
    from openpyxl.styles import Font, PatternFill
    ws.cell(row=1, column=1).font = Font(bold=True)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="F2F4F7")


# ---------------------------------------------------------------- 按周期统计

def _as_date(value):
    """单元格里的日期：真 datetime / 常见字符串都认，认不出返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return datetime(value.year, value.month, value.day)
    text = str(value).strip().replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
    text = text.strip("- ").replace("--", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y-%m", "%m-%d"):
        try:
            got = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if fmt == "%m-%d":
            got = got.replace(year=datetime.now().year)
        return got
    return None


def _period_key(moment: datetime, period: str) -> str:
    if period == "week":
        y, w, _ = moment.isocalendar()
        return f"{y}-W{int(w):02d}"
    if period == "day":
        return moment.strftime("%Y-%m-%d")
    return moment.strftime("%Y-%m")


def _truthy(value, truthy) -> bool:
    raw = str(value if value is not None else "").strip().lower()
    words = {str(t).strip().lower() for t in (truthy or ("是", "有效", "true", "1", "y", "yes"))}
    return raw in words


def aggregate(home=None, matter: str = "", agg: str = "count", period: str = "month",
              field: str = "", truthy=None, date_field: str = "") -> dict:
    """按周期把这张表压成指标序列，给 KR 用。

    - count：每期条数（这期间没有记录就是 0，是真实值）；
    - ratio：`field` 里属于 `truthy` 的比例（分母只算这一列有值的行；全空就是 None，
      不能当 0 报，否则「有效告警率」会凭空掉下去）；
    - sum / avg：`field` 里的数字（解析不了的行跳过并计数）。
    返回连续周期，缺的期也占位——趋势线要连续才看得出方向。
    """
    item = _find(load(home), matter)
    if item is None:
        raise MatterError(f"没登记过事项「{matter}」", "先 matter_list 看已有事项")
    agg = str(agg or "count").strip().lower()
    period = str(period or "month").strip().lower()
    rows = _read_sheet(item)
    header = list(rows[0].keys()) if rows else [h for h in _header(_sheet_of(item)[1]) if h]
    if not date_field:
        dates = [f["name"] for f in item.get("fields") or []
                 if f.get("type") == "datetime" and f.get("enabled", True) is not False]
        date_field = COL_DATE if COL_DATE in dates else (dates[0] if dates else "")
        if not date_field and COL_AT in header:
            date_field = COL_AT
    if date_field and header and date_field not in header:
        raise MatterError(f"表里没有「{date_field}」这一列，没法按期统计",
                          f"现在有：{'、'.join(header)}；改一下日期列或把列加回来")
    buckets: dict[str, dict] = {}
    skipped, bad_value = 0, 0
    for row in rows:
        when = _as_date(row.get(date_field)) if date_field else None
        if when is None:
            skipped += 1
            continue
        key = _period_key(when, period)
        b = buckets.setdefault(key, {"key": key, "rows": 0, "hit": 0, "seen": 0, "nums": []})
        b["rows"] += 1
        if agg == "ratio":
            raw = row.get(field)
            if raw not in (None, ""):
                b["seen"] += 1
                if _truthy(raw, truthy):
                    b["hit"] += 1
        elif agg in ("sum", "avg"):
            try:
                b["nums"].append(float(str(row.get(field) or "").replace(",", "")))
            except (TypeError, ValueError):
                bad_value += 1
    points = []
    for key in sorted(buckets):
        b = buckets[key]
        if agg == "count":
            value = b["rows"]
        elif agg == "ratio":
            value = round(b["hit"] * 100.0 / b["seen"], 1) if b["seen"] else None
        elif agg == "sum":
            value = round(sum(b["nums"]), 2) if b["nums"] else None
        else:
            value = round(sum(b["nums"]) / len(b["nums"]), 2) if b["nums"] else None
        points.append({"key": key, "value": value, "rows": b["rows"], "seen": b["seen"]})
    note = []
    if date_field and not date_field == COL_DATE:
        note.append(f"按「{date_field}」分{period}")
    if skipped:
        note.append(f"{skipped} 行没有可用日期，没算进去")
    if bad_value:
        note.append(f"{bad_value} 行「{field}」不是数字，跳过")
    return {"ok": True, "matter": item["matter"], "agg": agg, "period": period,
            "date_field": date_field, "field": field,
            "points": points, "total_rows": len(rows), "skipped": skipped,
            "note": "；".join(note)}


def _save_book(wb, path: Path) -> None:
    """整本保存。文件被 Excel/WPS 打开时是 PermissionError，必须说人话，别让它变成 500。"""
    try:
        wb.save(str(path))
    except PermissionError as exc:
        raise MatterError(
            f"表格正被其他程序占用，写不进去：{path.name}",
            "先关掉 Excel / WPS 里打开的这个文件，再点一次") from exc
    except OSError as exc:
        raise MatterError(f"表格保存失败：{exc}", f"检查文件是否只读、磁盘是否满：{path}") from exc
