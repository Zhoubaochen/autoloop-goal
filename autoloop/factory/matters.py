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

import contextlib
import hashlib
import json
import os
import shutil
import threading
import time
import uuid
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
# 进程内锁管不住跨进程：页面（hub）和每段会话的 MCP server 是两个进程，会同时写同一本表。
# 这里再加一把 OS 级排他锁，锁文件放在 `.lock/` 下，不跟数据混在一起。
LOCK_DIR = ".lock"
LOCK_TIMEOUT = 30.0

# 字段类型就这几种：够出图，也不会让模型自由发挥
TYPES = ("text", "number", "enum", "datetime", "person")


def _book_lock_path(path: Path) -> Path:
    return path.parent / LOCK_DIR / (path.stem + ".lock")


def _acquire(fh, path: Path) -> None:
    """拿排他锁；等不到就报人话，而不是让两个进程互相写坏文件。"""
    deadline = time.monotonic() + LOCK_TIMEOUT
    if os.name == "nt":
        import msvcrt
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
        while True:
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() > deadline:
                    raise MatterError(
                        f"表格一直被另一个进程占着，等不到写的机会：{path.name}",
                        "是不是同时在页面和对话里写同一张表？等几秒再试一次")
                time.sleep(0.03)
    else:
        import fcntl
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.monotonic() > deadline:
                    raise MatterError(
                        f"表格一直被另一个进程占着，等不到写的机会：{path.name}",
                        "是不是同时在页面和对话里写同一张表？等几秒再试一次")
                time.sleep(0.03)


def _release(fh) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def _book_lock(path: Path):
    """跨进程排他锁：同一本工作簿同一时刻只让一个进程读改写。"""
    lock_path = _book_lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    try:
        _acquire(fh, path)
        yield
    finally:
        _release(fh)
        fh.close()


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
        # 派生列：这一列不是「人复述事实」，而是「agent 看完事实给的判断」（类型、主题、是否返工）。
        # 派生列不进幂等键，所以可以随时重判重写，不会让同一条事实变成两条。
        if raw.get("derived"):
            field["derived"] = True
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


def _open_book(item: dict):
    """在锁里打开可写工作簿：文件/sheet/表头缺什么补什么，**只 load 一次**。

    返回 (wb, path, dirty)：dirty 表示结构被补过，调用方保存时会一并落盘。
    """
    path = Path(str(item.get("sheet") or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [f["name"] for f in item.get("fields") or []]
    header = [COL_SEQ] + fields + [COL_EXTRA, COL_AT, COL_KEY]
    want = (str(item.get("sheet_name") or item.get("matter") or "Sheet1")[:31]) or "Sheet1"
    from openpyxl import Workbook, load_workbook
    if not path.is_file():
        wb = Workbook()
        ws = wb.active
        ws.title = want
        ws.append(header)
        _style_header(ws)
        _widths(ws, header)
        return wb, path, True
    wb = load_workbook(path)
    dirty = False
    if want not in wb.sheetnames:
        ws = wb.create_sheet(want)
        ws.append(header)
        _style_header(ws)
        _widths(ws, header)
        dirty = True
    ws = wb[want]
    have = _header(ws)
    if not have or all(not h for h in have):
        ws.append(header)                   # 只在表头为空时补，绝不覆盖别人写的表头
        _style_header(ws)
        _widths(ws, header)
        dirty = True
        have = _header(ws)
    missing = [h for h in fields if h not in have]
    if missing:
        wb.close()
        raise MatterError(
            f"表格表头和事项字段对不上，缺这些列：{'、'.join(missing)}",
            f"表头现在是：{'、'.join(h for h in have if h)}；要么把列补上，要么用 "
            f"matter_register 重新对齐字段（不会自己插列，避免写错位置）")
    return wb, path, dirty


def _ensure_sheet(item: dict) -> Path:
    """工作簿/工作表不在就按字段建出来；在就核对表头。

    一个工作簿装多个事项，所以「文件在、这个 sheet 不在」是常态：
    这时只补一张新 sheet，不动别的 sheet。
    """
    path = Path(str(item.get("sheet") or ""))
    with _book_lock(path):
        wb, path, dirty = _open_book(item)
        try:
            if dirty:
                _save_book(wb, path)
        finally:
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

def _squash(text: str) -> str:
    """比较选项时用的归一：去空白、去常见标点、忽略大小写和全半角差异。"""
    out = []
    for ch in str(text or "").strip().lower():
        if ch.isspace() or ch in "-_/、,，.。:：;；()（）[]【】":
            continue
        out.append(ch)
    return "".join(out)


def _match_option(value, options: list[str]) -> str | None:
    """把 agent/人给的值对到用户定的选项上；对不上就返回 None（调用方报错，不自己造新选项）。

    只做「明显是同一个人」的归一：忽略空格/标点/大小写；再退一步认包含关系，
    且必须唯一命中——「修复类」能落到「修复」，「下线」不会被塞进「上线」。
    """
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    for option in options:
        if text == option:
            return option
    squashed = _squash(text)
    for option in options:
        if squashed and squashed == _squash(option):
            return option
    near = [o for o in options if squashed and (_squash(o) in squashed or squashed in _squash(o))]
    return near[0] if len(near) == 1 else None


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
    # 按字段名排序拼，不按 fields 顺序：调一次字段顺序不该让老记录变成「新记录」。
    # 派生列（derived）不参与：那是 agent 的判断，改判断不该产生「新的事实记录」。
    names = sorted(f["name"] for f in item.get("fields") or []
                   if f.get("name") not in (None, "") and not f.get("derived"))
    payload = json.dumps([[n, values.get(n, "")] for n in names], ensure_ascii=False)
    return hashlib.sha1((item["matter"] + "|" + payload).encode("utf-8")).hexdigest()[:16]


def append(home=None, matter: str = "", values: dict | None = None,
           when: str = "", allow_duplicate: bool = False,
           options: dict | None = None, dry_run: bool = False) -> dict:
    """把一条记录追加到该事项的表中。

    - 必填字段缺了直接报错，并说清缺哪个；
    - schema 里没有的键进「额外字段」，不丢；
    - 幂等键相同的行已存在就返回 duplicate，重复提交不会写第二行；
    - `options` 给的是「这个字段的选项现在应该是什么」，用户当场改过就带上，
      先写回表头再按新选项校验（选项类字段只能从给定范围里选）；
    - `dry_run` 只出草案、不落盘：校验、选项归一、幂等检查全跑一遍，
      返回的是「写入会变成什么样」，这一行此刻还不存在于表里。
      Agent 走这条路，人看过改过再 commit，才对得上「AI 的产出一律先当提案」。
    """
    item = _find(load(home), matter)
    if item is None:
        raise MatterError(f"没登记过事项「{matter}」",
                          "先 matter_list 看已有事项；确实是新的一类，让用户确认后用 matter_register 登记")
    if options and not dry_run:
        # 表单卡里用户当场加/删过选项：先把它写回表头，再按新选项校验这次的值。
        # 草案不写表头——人还没批，表就不该动。
        live = [dict(f) for f in item.get("fields") or [] if f.get("enabled", True)]
        touched = []
        for field in live:
            if field.get("type") != "enum" or field["name"] not in options:
                continue
            want = [str(x).strip() for x in (options.get(field["name"]) or []) if str(x).strip()]
            seen = list(dict.fromkeys(want))
            if seen and seen != [str(x) for x in (field.get("enum") or [])]:
                field["enum"] = seen
                touched.append(field["name"])
        if touched:
            set_fields(home=home, matter=matter, fields=live)
            item = _find(load(home), matter)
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
        value = _coerce(field, given.pop(name))
        options = [str(o) for o in (field.get("enum") or [])]
        if options and value not in (None, ""):
            hit = _match_option(value, options)
            if hit is None:
                raise MatterError(
                    f"「{name}」只能从这几个里选：{'、'.join(options)}；收到的是「{value}」",
                    "挑最接近的一个填；实在都不合适就先留空或问用户，别自己造新选项")
            value = hit
        clean[name] = value
    for key, value in given.items():
        if str(value or "").strip():
            unknown[key] = value
    key = _idem(item, clean)
    path = Path(str(item.get("sheet") or ""))
    with _LOCK, _book_lock(path):
        wb, path, _dirty = _open_book(item)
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
            if dry_run:
                # 草案：校验全过、幂等也查了，但这行还没写进表。
                # 返回 clean 而不是用户原始输入——人要在卡上看到的是「真正会落进去的值」，
                # 比如「修复类」已经被归一到「修复」，选项越界早在上面就报错了。
                return {"ok": True, "draft": True, "matter": item["matter"], "values": clean,
                        "extra": unknown, "warnings": warn, "key": key,
                        "sheet": str(path), "sheet_name": str(item.get("sheet_name") or ""),
                        "message": f"草案已生成：「{item['matter']}」还没写入，等人批准"}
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


# ------------------------------------------------------------ 写前批准（草案）

# 为什么要有草案这一层：Agent 把一条记录直接 append 进表，人只会在「事后」看到它，
# 而台账是要拿来算 KR、写复盘的——错一行就是错一条事实。所以 Agent 这条路默认先出草案：
# 校验、选项归一、幂等检查全做，但不落表；人在会话卡上看着改完点批准，才真的写进去。
# 人自己填表单不走这层：填表本身就是人审，再拦一次只是多一次点击。

DRAFT_DIR = "matter_drafts"


def drafts_dir(home=None) -> Path:
    if home is None:
        from ..config import home_dir
        base = home_dir()
    else:
        base = Path(home).expanduser()
    return Path(base) / DRAFT_DIR


def _draft_path(home, draft_id: str) -> Path:
    leaf = "".join(ch for ch in str(draft_id or "") if ch.isalnum() or ch in "-_")
    return drafts_dir(home) / f"{leaf}.json"


def save_draft(home=None, matter: str = "", values: dict | None = None,
               when: str = "", options: dict | None = None,
               source: str = "", chat: str = "", by: str = "",
               job: str = "") -> dict:
    """把「Agent 想写的这一行」冻成一份待批准草案，返回草案本身（含 id）。

    `source` 记是谁提的（MCP 工具 / 页面），`chat` 记该在哪个会话里等人批，
    `job` 记是哪一轮自动化跑出来的（缺省取环境变量 AUTOLOOP_JOB_ID）。
    这些只做标注、不参与校验。校验失败照样抛 MatterError——草案也要先合法。
    """
    job = str(job or os.environ.get("AUTOLOOP_JOB_ID") or "").strip()
    got = append(home=home, matter=matter, values=values, when=when,
                 options=options, dry_run=True)
    if got.get("duplicate"):
        return {**got, "draft": False}
    rec = {
        "draft": True,
        "draft_id": "d" + uuid.uuid4().hex[:12],
        "matter": got.get("matter") or matter,
        "values": got.get("values") or {},
        "extra": got.get("extra") or {},
        "when": when or _now(),
        "key": got.get("key") or "",
        "sheet": got.get("sheet") or "",
        "warnings": got.get("warnings") or [],
        "source": source, "chat": chat, "by": by, "job": job,
        "created": _now(), "status": "pending",
    }
    path = _draft_path(home, rec["draft_id"])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        raise MatterError(f"草案存不下来：{exc}", "检查数据目录是否可写") from exc
    return rec


def save_notify_draft(home=None, text: str = "", channel: str = "", title: str = "",
                      chat: str = "", by: str = "", source: str = "mcp") -> dict:
    """把「要发出去的一段话」冻成待批准草案，返回草案本身。

    跟台账草案同一层：校验（有没有正文、有没有通道）在这一步做完，但不发。
    人改了再点批准，才真的推到通道。区别只在落地器——那边落 Excel 行，这边落通道。
    """
    body = str(text or "").strip()
    if not body:
        raise MatterError("没有正文，发不出去", "把要发的那段话写进 text")
    chan = str(channel or "").strip()
    if not chan:
        raise MatterError("没说发到哪个通道", "传 channels 里配好的通道名")
    rec = {
        "draft": True, "kind": "notify",
        "draft_id": "d" + uuid.uuid4().hex[:12],
        "matter": "", "values": {"__text": body},
        "text": body, "channel": chan, "title": str(title or ""),
        "when": _now(), "key": "", "sheet": "", "warnings": [],
        "source": source, "chat": chat, "by": by,
        "job": str(os.environ.get("AUTOLOOP_JOB_ID") or "").strip(),
        "created": _now(), "status": "pending",
    }
    path = _draft_path(home, rec["draft_id"])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        raise MatterError(f"草案存不下来：{exc}", "检查数据目录是否可写") from exc
    return rec


def load_draft(home=None, draft_id: str = "") -> dict | None:
    path = _draft_path(home, draft_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def list_drafts(home=None, chat: str = "", limit: int = 20, job: str = "") -> list[dict]:
    """还没批的草案，新的在前。`chat` 给了就只列这个会话的草案。

    没有归属会话的草案（chat 为空）谁也不显示：它本来就没地方批准，
    塞进每段会话只会让人在同一张卡上反复看到别人的内容。

    `job` 给了就只要这一轮自动化跑出来的草案——任务跑完时要能说清
    「这一轮到底写没写东西」，不能只看 agent 自己嘴上说了什么。
    """
    base = drafts_dir(home)
    if not base.is_dir():
        return []
    out = []
    for p in base.glob("*.json"):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict) or rec.get("status") != "pending":
            continue
        if chat and (rec.get("chat") or "") != chat:
            continue
        if job and (rec.get("job") or "") != job:
            continue
        out.append(rec)
    out.sort(key=lambda r: str(r.get("created") or ""), reverse=True)
    return out[:limit] if limit else out


def drop_draft(home=None, draft_id: str = "") -> bool:
    path = _draft_path(home, draft_id)
    try:
        path.unlink()
        return True
    except OSError:
        return False


def _fix_path(home=None) -> Path:
    base = Path(home) if home else None
    if base is None:
        from ..config import home_dir
        base = home_dir()
    return base / "state" / "draft_fixes.json"


def _norm_val(v) -> str:
    return str(v if v is not None else "").strip()


def record_fix(home=None, rec: dict | None = None, final: dict | None = None) -> dict:
    """记下「agent 起草的值」和「人最后批准的值」差在哪。

    这是唯一能让它自己变强的原料：模型不是不够聪明，是每次都从零开始，
    人改过的地方改完就扔。这里只记事实，不猜原因。
    """
    rec = rec or {}
    was = rec.get("values") or {}
    now = final if isinstance(final, dict) and final else was
    item = {"matter": str(rec.get("matter") or ""), "job": str(rec.get("job") or ""),
            "at": _now(), "fields": {}}
    for k, before in was.items():
        after = now.get(k, before)
        a, b = _norm_val(before), _norm_val(after)
        item["fields"][str(k)] = {"changed": a != b}
        if a != b:
            item["fields"][str(k)].update({"was": a[:400], "now": b[:400]})
    path = _fix_path(home)
    with _LOCK:
        data = {"items": []}
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8")) or {"items": []}
        except (OSError, json.JSONDecodeError):
            data = {"items": []}
        items = list(data.get("items") or [])
        items.append(item)
        data["items"] = items[-2000:]     # 够看出趋势就行，别把文件养成数据库
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass
    return item


def fix_stats(home=None, matter: str = "") -> dict:
    """按字段汇总：起草了多少次、被改过几次、最近被改成什么。"""
    path = _fix_path(home)
    out: dict[str, dict] = {}
    if not path.is_file():
        return out
    try:
        items = (json.loads(path.read_text(encoding="utf-8")) or {}).get("items") or []
    except (OSError, json.JSONDecodeError):
        return out
    for it in items:
        if matter and str(it.get("matter") or "") != matter:
            continue
        for field, info in (it.get("fields") or {}).items():
            s = out.setdefault(field, {"n": 0, "changed": 0, "recent": []})
            s["n"] += 1
            if info.get("changed"):
                s["changed"] += 1
                val = str(info.get("now") or "")
                if val and (not s["recent"] or s["recent"][-1] != val):
                    s["recent"] = (s["recent"] + [val])[-3:]
    return out


def _is_timey_field(field: str, s: dict) -> bool:
    """时间类字段不算「人改出了规律」。

    人几乎每次都会把「时间」改成真实发生时刻，这是填表习惯，不是起草口径错了；
    把这种也提示给模型，等于每轮都教它一句话废话，还会挤掉真正有用的提示。
    """
    name = str(field or "")
    if any(w in name for w in ("时间", "日期", "时刻", "时点")):
        return True
    rec = [v for v in (s.get("recent") or []) if v]
    if not rec:
        return False
    for v in rec:
        ok = False
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                    "%Y/%m/%d %H:%M", "%Y/%m/%d", "%Y年%m月%d日"):
            try:
                datetime.strptime(str(v), fmt)
                ok = True
                break
            except (ValueError, TypeError):
                continue
        if not ok:
            return False
    return True


def fix_hint(home=None, matter: str = "", min_times: int = 2) -> str:
    """给起草用的一段人话：哪些字段以前老被改、常改成什么。

    只在真的被改过至少两次时才说，否则就是拿一次偶然当规律。
    """
    stats = fix_stats(home=home, matter=matter)
    lines = []
    for field, s in stats.items():
        if s["changed"] < min_times or not s["n"]:
            continue
        rate = s["changed"] / max(s["n"], 1)
        if rate < 0.4:
            continue        # 大多数时候是对的，不用专门提醒
        if _is_timey_field(field, s):
            continue        # 时间字段被改是常态，说了等于噪音
        tail = ("，最近被改成：" + " / ".join(s["recent"])) if s["recent"] else ""
        lines.append(f"- 「{field}」：过去 {s['n']} 次起草里被改了 {s['changed']} 次{tail}")
    if not lines:
        return ""
    return ("这个事项以前的草案常被人改，起草时留意这几项（不是硬规则，按事件内容判断）：\n"
            + "\n".join(lines))


def fix_hint_for_text(text: str, home=None) -> str:
    """提示词里提到哪个事项，就带哪个事项的历史改动提示。"""
    try:
        item = match(home, text)
    except Exception:
        item = None
    if not item:
        return ""
    return fix_hint(home=home, matter=str(item.get("matter") or ""))


def object_history(home=None, rec: dict | None = None, limit: int = 300) -> str:
    """这份草案的「对象」以前来过几次、后来怎么了。

    人在批准一条草案时最想知道的往往不是字段对不对，而是「这东西是不是老毛病」。
    数据本来就在台账里，摆到眼前比让人自己再去查一遍强。
    只在能明确认出对象字段时才说——认不出就闭嘴，别拿猜的当事实。
    """
    rec = rec or {}
    matter = str(rec.get("matter") or "")
    values = rec.get("values") or {}
    if not matter or not values:
        return ""
    keys = [k for k in values if any(w in str(k) for w in
                                    ("对象", "模块", "客户", "设备", "服务", "系统", "仓库"))]
    if not keys:
        return ""
    field = keys[0]
    val = _norm_val(values.get(field))
    if not val:
        return ""
    try:
        got = rows(home=home, matter=matter, limit=limit)
    except MatterError:
        return ""
    same = [r for r in (got.get("rows") or [])
            if _norm_val(r.get(field)) == val]
    if len(same) < 2:
        return ""       # 只来过一两次谈不上「老毛病」，不值得占版面
    status_field = next((k for k in (got.get("fields") or [])
                         if "状态" in str((k or {}).get("name") or "")), None)
    status_name = str((status_field or {}).get("name") or "")
    recent = ""
    if status_name:
        seen = [_norm_val(r.get(status_name)) for r in same[-3:] if _norm_val(r.get(status_name))]
        if seen:
            recent = "，最近几次状态：" + " / ".join(seen)
    return f"「{field}」为「{val}」的记录共 {len(same)} 条{recent}"


def commit_draft(home=None, draft_id: str = "", values: dict | None = None,
                 by: str = "") -> dict:
    """批准：按（可能被人改过的）值真写进表，然后删掉草案。

    批准这一下不再接受 `options`：表头在草案阶段没被动过，批准时也不该顺手改 schema，
    要改表头走 set_fields 那条明路。
    """
    rec = load_draft(home, draft_id)
    if not rec:
        raise MatterError("这份草案已经不在了", "可能已经批过或被退回；刷新一下看最新的")
    if str(rec.get("kind") or "matter") != "matter":
        # 发送草案的落地器在通道那边，不在这张表上
        raise MatterError("这份草案是「发到通道」的，不走写表这条路",
                          "刷新页面重试；还不行就退回重新起草")
    got = append(home=home, matter=str(rec.get("matter") or ""),
                 values=values if isinstance(values, dict) and values else rec.get("values") or {},
                 when=str(rec.get("when") or ""))
    # 人改了什么，是这套东西唯一能自己变聪明的线索：起草值是 agent 给的，
    # 批准值是最终真相。先把差异记下来，再拿聚合结果反哺下一次起草。
    try:
        record_fix(home=home, rec=rec,
                   final=values if isinstance(values, dict) and values else None)
    except Exception:      # noqa: BLE001 - 记不下来也不能挡住写入
        pass
    drop_draft(home, draft_id)
    got["draft_id"] = draft_id
    got["approved_by"] = by
    got["message"] = f"已批准并写入「{got.get('matter')}」{got.get('message', '')}".strip()
    return got


def delete_row(home=None, matter: str = "", row: int = 0, expect: str = "") -> dict:
    """按 Excel 行号删一行；expect 传幂等键可防删错行。"""
    item = _find(load(home), matter)
    if item is None:
        raise MatterError(f"没登记过事项「{matter}」", "先 matter_list")
    path = Path(str(item.get("sheet") or ""))
    with _LOCK, _book_lock(path):
        wb, path, _dirty = _open_book(item)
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

def update_row(home=None, matter: str = "", row: int = 0, key: str = "",
               values: dict | None = None, allow_fact: bool = False) -> dict:
    """按行改几个字段（按 Excel 行号，或按幂等键定位）。

    默认只让改**派生列**——那是 agent 看完事实给的判断（类型、主题、是否返工），
    重判重写是正常操作，派生列不进幂等键，所以改了也不会凭空多出一条记录。
    事实列是人从原话里抄下来的，改它等于篡改来源，得显式 `allow_fact=True`。
    """
    item = _find(load(home), matter)
    if item is None:
        raise MatterError(f"没登记过事项「{matter}」", "先 matter_list 看看现在有哪几类")
    given = {str(k).strip(): v for k, v in (values or {}).items()}
    if not given:
        raise MatterError("没说要改什么", "values 里写要改的字段和新值")
    known = {f["name"]: f for f in item.get("fields") or []}
    unknown = [n for n in given if n not in known]
    if unknown:
        raise MatterError(f"表里没有这些列：{'、'.join(unknown)}",
                          f"现有字段：{'、'.join(known)}")
    facts = [n for n in given if not known[n].get("derived")]
    if facts and not allow_fact:
        raise MatterError(
            f"{'、'.join(facts)} 是事实列，不能随手改",
            "派生列（agent 判的类型、主题这类）直接改；确实是当年抄错了，传 allow_fact=true")
    path = Path(str(item.get("sheet") or ""))
    with _LOCK, _book_lock(path):
        wb, path, _dirty = _open_book(item)
        try:
            ws = _ws_of(wb, item)
            header = _header(ws)
            target = 0
            if str(key or "").strip():
                key_col = _col(header, COL_KEY)
                for r in range(2, (ws.max_row or 1) + 1):
                    got = ws.cell(row=r, column=key_col).value if key_col else None
                    if str(got or "") == str(key).strip():
                        target = r
                        break
                if not target:
                    raise MatterError(f"没找到幂等键是 {key} 的那一行",
                                      "先 matter_rows 看一眼，键可能已经变了")
            else:
                target = int(row or 0)
                if target < 2 or target > (ws.max_row or 1):
                    raise MatterError(f"行号超出范围：{target}",
                                      "数据从第 2 行开始，按 matter_rows 返回的 row 改")
            changed = []
            for name, value in given.items():
                col = _col(header, name)
                if not col:
                    continue
                field = known[name]
                options = [str(o) for o in (field.get("enum") or [])]
                new = _coerce(field, value)
                if options and new not in (None, ""):
                    hit = _match_option(new, options)
                    if hit is None:
                        raise MatterError(
                            f"「{name}」只能从这几个里选：{'、'.join(options)}；收到的是「{new}」",
                            "重判时也只能用这些选项；确实需要新选项，先改表头把选项加上")
                    new = hit
                old = ws.cell(row=target, column=col).value
                if str(old or "") != str(new or ""):
                    ws.cell(row=target, column=col, value=new)
                    changed.append(name)
            if changed:
                _save_book(wb, path)
            row_values = {}
            for name in known:
                col = _col(header, name)
                if col:
                    got = ws.cell(row=target, column=col).value
                    row_values[name] = "" if got is None else got
        finally:
            wb.close()
    return {"ok": True, "matter": item["matter"], "sheet": str(path), "row": target,
            "changed": changed, "values": row_values,
            "message": (f"改了第 {target} 行的 {'、'.join(changed)}" if changed
                        else f"第 {target} 行这些字段本来就是这些值，没动")}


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
    path = Path(str(item.get("sheet") or ""))
    with _LOCK, _book_lock(path):
        if added or dropped:
            _rewrite_header(item, added, dropped)      # 已在本进程的锁里，它自己不再加锁
        data = load(home)
        item2 = _find(data, matter)
        item2["fields"] = merged
        item2["updated"] = _now()
        save(data, home)
        wb, _path, dirty = _open_book(item2)
        try:
            # 收窄选项时提醒历史值：数据一行不动，只是这些值以后看着「不在范围内」
            stale = {}
            try:
                ws = _ws_of(wb, item2)
                header = _header(ws)
                for field in merged:
                    options = [str(o) for o in (field.get("enum") or [])]
                    col = _col(header, field["name"])
                    if not options or not col:
                        continue
                    odd = {}
                    for r in range(2, (ws.max_row or 1) + 1):
                        got = ws.cell(row=r, column=col).value
                        text = "" if got is None else str(got).strip()
                        if text and text not in options:
                            odd[text] = odd.get(text, 0) + 1
                    if odd:
                        stale[field["name"]] = odd
            except MatterError:
                stale = {}
            if dirty:
                _save_book(wb, _path)
        finally:
            wb.close()
    return {"ok": True, "matter": item2["matter"], "sheet": str(path),
            "sheet_name": item2.get("sheet_name"),
            "fields": merged,
            "added": [f["name"] for f in added], "dropped": dropped,
            "disabled": disabled, "changed": changed,
            "stale_values": stale,
            "message": "；".join(x for x in (
                f"加了 {len(added)} 列" if added else "",
                f"删了 {len(dropped)} 列（已备份）" if dropped else "",
                f"停用 {len(disabled)} 列" if disabled else "",
                f"改了 {len(changed)} 列的类型/选项" if changed else "",
                "、".join(f"{k} 有 {sum(v.values())} 行旧值不在新选项里"
                          for k, v in stale.items()) if stale else "") if x) or "字段没变化"}


def _rewrite_header(item: dict, added: list[dict], dropped: list[str]) -> None:
    """真的动表头：加列插在「额外字段」前，删列先整本备份。

    只在 `set_fields` 的锁里被调用，自己不再加锁（OS 文件锁不可重入）。
    """
    path = Path(str(item.get("sheet") or ""))
    if path.is_file():
        bak = path.parent / ".backup"
        bak.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copyfile(path, bak / f"{path.stem}-{stamp}{path.suffix}")
    wb, path, _dirty = _open_book(item)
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
              field: str = "", truthy=None, date_field: str = "",
              group_by: str = "") -> dict:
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
    rows = _read_sheet(item)
    header = list(rows[0].keys()) if rows else [h for h in _header(_sheet_of(item)[1]) if h]
    if not date_field:
        dates = [f["name"] for f in item.get("fields") or []
                 if f.get("type") == "datetime" and f.get("enabled", True) is not False]
        date_field = COL_DATE if COL_DATE in dates else (dates[0] if dates else "")
        if not date_field and COL_AT in header:
            date_field = COL_AT
    got = aggregate_rows(rows, header, agg=agg, period=period, field=field,
                         truthy=truthy, date_field=date_field, group_by=group_by)
    out = {"ok": True, "matter": item["matter"], **got}
    if got.get("group_by"):
        out["buckets"] = got["points"]   # 同一份数据，换个名字更贴近「分组」的语义
    return out


def aggregate_rows(rows: list[dict], header: list[str], agg: str = "count",
                   period: str = "month", field: str = "", truthy=None,
                   date_field: str = "", group_by: str = "") -> dict:
    """把「一行一个 dict」的表压成指标序列。台账和连接器读来的表共用这一份。

    为什么不给连接器另写一份：分桶、ratio 的分母口径、「几行没日期 / 几行不是数字」
    这些计数，一旦两处各写一遍，同一个指标在台账和飞书表上就会算出两个数。所以这里
    只认行字典，表从哪来由调用方决定。
    """
    agg = str(agg or "count").strip().lower()
    period = str(period or "month").strip().lower()
    group_by = str(group_by or "").strip()
    if date_field and header and date_field not in header:
        raise MatterError(f"表里没有「{date_field}」这一列，没法按期统计",
                          f"现在有：{'、'.join(header)}；改一下日期列或把列加回来")
    if group_by and header and group_by not in header:
        raise MatterError(f"表里没有「{group_by}」这一列，没法按它分组",
                          f"现在有：{'、'.join(header)}；分组只认表里真有的列")
    # 算数用的列写错了，过去会静默算成 0（每行都解析失败被跳过），看着像「这段时间没量」。
    # 列名对不上就直接报，把现有列名给它。
    if agg in ("sum", "avg", "ratio") and field and header and field not in header:
        raise MatterError(f"表里没有「{field}」这一列，没法按它算 {agg}",
                          f"现在有：{'、'.join(header)}；field 只能填表里真有的列")
    buckets: dict[str, dict] = {}
    skipped, bad_value = 0, 0
    for row in rows:
        if group_by:
            key = str(row.get(group_by) or "").strip() or "(空)"
        else:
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
    def value_of(b: dict):
        if agg == "count":
            return b["rows"]
        if agg == "ratio":
            return round(b["hit"] * 100.0 / b["seen"], 1) if b["seen"] else None
        if agg == "sum":
            return round(sum(b["nums"]), 2) if b["nums"] else None
        return round(sum(b["nums"]) / len(b["nums"]), 2) if b["nums"] else None

    if group_by:
        # 构成看的是「谁占大头」，按条数从多到少排，不按字典序
        ordered = sorted(buckets.values(), key=lambda b: (-b["rows"], str(b["key"])))
    else:
        ordered = [buckets[k] for k in sorted(buckets)]
    points = [{"key": b["key"], "value": value_of(b), "rows": b["rows"], "seen": b["seen"]}
              for b in ordered]
    note = []
    if group_by:
        note.append(f"按「{group_by}」分组")
    elif date_field and not date_field == COL_DATE:
        note.append(f"按「{date_field}」分{period}")
    if agg == "ratio" and field and truthy not in (None, ""):
        seen_values = {str(row.get(field) or "").strip() for row in rows if row.get(field) not in (None, "")}
        if seen_values and str(truthy) not in seen_values:
            note.append(f"「{field}」里没有「{truthy}」这个值，比例会一直是 0——"
                        f"现在实际有：{'、'.join(sorted(seen_values)[:6])}")
    if skipped:
        note.append(f"{skipped} 行没有可用日期，没算进去")
    if bad_value:
        note.append(f"{bad_value} 行「{field}」不是数字，跳过")
    return {"agg": agg, "period": period, "date_field": date_field, "field": field,
            "group_by": group_by, "points": points, "total_rows": len(rows),
            "skipped": skipped, "note": "；".join(note)}


def _save_book(wb, path: Path) -> None:
    """整本保存：先写同目录的临时文件再原子替换。

    直接往目标文件写，写到一半被打断（崩了、被杀、并发读到半个 zip）就是一张坏表；
    换成「写 tmp → os.replace」之后，读者看到的要么是旧的完整表，要么是新的完整表。
    文件被 Excel/WPS 打开时会 PermissionError，必须说人话，别让它变成 500。
    """
    tmp = path.with_name(path.name + ".saving")
    try:
        wb.save(str(tmp))
        os.replace(str(tmp), str(path))
    except PermissionError as exc:
        raise MatterError(
            f"表格正被其他程序占用，写不进去：{path.name}",
            "先关掉 Excel / WPS 里打开的这个文件，再点一次") from exc
    except OSError as exc:
        raise MatterError(f"表格保存失败：{exc}", f"检查文件是否只读、磁盘是否满：{path}") from exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
