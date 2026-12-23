"""本地 Excel 目录：把一整个文件夹里的 .xlsx / .csv 接成连接器。

一个「对象」= 某个工作簿里的一张工作表。@ 菜单里点出来是

    @<连接器id>:s:<文件名>::<sheet名>

手写可以更短，直接拿文件名当「种类」：

    @<连接器id>:<文件名>:<sheet名>

地址填目录就行（填单个 .xlsx / .csv 也行），相对路径按数据目录算。

不装第三方库：xlsx 解压出来就是 XML，标准库够读；一律只读，从不写回文件。
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import os
import posixpath
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

TYPE = {
    # 地址既能填目录也能填单个文件，叫「Excel 目录」会让人以为只能填文件夹
    "label": "本地 Excel",
    "host": "",
    "baseUrl": "",
    "auth": "none",
    "tokenHint": "只读：只打开文件读单元格，从不写回",
    # 同目录的 SKILL.md 是「怎么把整张表读干净」的手册，会话 @ 到对象时一起给 Agent
    "skill": "xlsx",
    "kinds": [
        {"id": "s", "label": "工作表"},
    ],
    # 「地址」在这里是路径，没有仓库也没有令牌
    "fields": {
        "baseUrl": {
            "label": "目录或单个文件",
            "placeholder": "C:\\path\\to\\报表目录 或 C:\\path\\a.xlsx",
            # 填目录还是填具体文件，行为不一样，必须写在界面上，别让人去猜
            "help": "填目录：这个目录里（含子目录，最多三层）所有 .xlsx / .xlsm / .csv 的每张工作表，"
                    "都能在待办源里选。填单个文件：只有这个文件的工作表能选，看不到别的表。"
                    "相对路径按数据目录算。",
        },
        "defaultRepo": {"hidden": True},
        "token": {"hidden": True},
    },
}

SUFFIX = {".xlsx", ".xlsm", ".csv"}
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_FILES = 500
MAX_ROWS = 2000            # 单张表最多读这么多行，再多也没人看得完
DETAIL_ROWS = 20           # 正文里给几行
CELL = 80                  # 单元格截断
SEP = "::"                 # ref key 里文件名和 sheet 名的分隔符

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

# 内置的日期格式编号（Excel 里 14-22 是各种日期，45-47 是时长）
_DATE_FMT = set(range(14, 23)) | set(range(27, 37)) | {45, 46, 47} | set(range(50, 59))

_cache: dict[tuple, object] = {}


# ---------------------------------------------------------------- 路径与索引

def _enc(text: str) -> str:
    """塞进 ref 的路径片段：ref 里不能有空格（会截断），也不能有冒号（分隔符）。"""
    out = str(text or "").replace("%", "%25").replace(":", "%3A").replace("/", "%2F")
    return out.replace(" ", "%20").replace("\t", "%09").replace("\n", "%0A")


def _dec(text: str) -> str:
    out = str(text or "")
    for raw, lit in (("%20", " "), ("%3A", ":"), ("%2F", "/"),
                     ("%09", "\t"), ("%0A", "\n")):
        out = out.replace(raw, lit)
    return out.replace("%25", "%")


def _target(ctx) -> Path:
    raw = str(ctx.cfg.get("baseUrl") or "").strip()
    if raw.startswith("file:"):
        from urllib.parse import unquote, urlparse

        raw = unquote(urlparse(raw).path)
        if re.match(r"^/[A-Za-z]:", raw):
            raw = raw[1:]
    raw = os.path.expanduser(raw)
    if not raw:
        raise ctx.error("connector_path_empty", "还没填目录",
                        "在连接器里填一个文件夹（或单个 xlsx）的路径，例如 C:\\path\\报表")
    p = Path(raw)
    if not p.is_absolute():
        p = Path(ctx.home) / p
    return p


def _files(ctx) -> list[Path]:
    """目录里能当数据源的表格文件；按文件名排序，跳掉 Excel 的临时文件和隐藏文件。"""
    base = _target(ctx)
    if base.is_file():
        if base.suffix.lower() not in SUFFIX:
            raise ctx.error("connector_bad_file",
                            f"{base.name} 不是能读的表格",
                            "支持 .xlsx / .xlsm / .csv；.xls 请先另存为 .xlsx", 400)
        return [base]
    if not base.is_dir():
        raise ctx.error("connector_not_found", f"找不到这个目录：{base}",
                        "确认路径写对了，当前账号有读权限", 404)
    out: list[Path] = []
    for root, dirs, names in os.walk(base):
        # 看见一堆的目录先跳过，免得扫整个盘
        dirs[:] = [d for d in dirs if not d.startswith((".", "_")) and d != "__MACOSX"]
        if Path(root).relative_to(base).parts and len(Path(root).relative_to(base).parts) >= 3:
            dirs[:] = []
        for name in sorted(names):
            if name.startswith(("~$", ".")):        # Excel 打开着的时候会留 ~$xxx
                continue
            if Path(name).suffix.lower() not in SUFFIX:
                continue
            out.append(Path(root) / name)
            if len(out) >= MAX_FILES:
                return sorted(out, key=lambda p: p.name.lower())
    return sorted(out, key=lambda p: p.name.lower())


def _rel(path: Path, base: Path) -> str:
    """ref 里用「相对目录的路径」，同名文件在子目录里也不会打架。"""
    try:
        if base.is_dir():
            return path.relative_to(base).as_posix()
    except ValueError:
        pass
    return path.name


def _locate(ctx, want: str) -> Path:
    """按 ref 里的文件名找回文件：先精确，再忽略大小写和目录前缀。"""
    want = _dec(want).strip()
    files = _files(ctx)
    base = _target(ctx)
    for f in files:
        if want in (_rel(f, base), f.name):
            return f
    low = want.lower()
    for f in files:
        if low in (_rel(f, base).lower(), f.name.lower()):
            return f
    names = "、".join(_rel(f, base) for f in files[:8]) or "（这个目录里没有表格）"
    raise ctx.error("connector_not_found", f"目录里没有 {want}",
                    f"现有文件：{names}", 404)


# ---------------------------------------------------------------- 解析 xlsx

def _shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    out = []
    for si in root.findall(f"{_NS}si"):
        # 富文本是多个 <t> 拼起来的，全拿到
        out.append("".join(t.text or "" for t in si.iter(f"{_NS}t")))
    return out


def _date_styles(zf: zipfile.ZipFile) -> set[int]:
    """哪些「单元格样式序号」是日期——否则日期读出来是 45678 这种序列号。"""
    if "xl/styles.xml" not in zf.namelist():
        return set()
    root = ET.fromstring(zf.read("xl/styles.xml"))
    custom = {}
    for nf in root.iter(f"{_NS}numFmt"):
        try:
            custom[int(nf.get("numFmtId") or 0)] = str(nf.get("formatCode") or "")
        except ValueError:
            continue
    out: set[int] = set()
    xfs = root.find(f"{_NS}cellXfs")
    if xfs is None:
        return out
    for idx, xf in enumerate(xfs.findall(f"{_NS}xf")):
        try:
            fid = int(xf.get("numFmtId") or 0)
        except ValueError:
            continue
        code = custom.get(fid, "")
        if fid in _DATE_FMT or re.search(r"[ymdhs]", re.sub(r'"[^"]*"|\[[^\]]*\]', "", code)):
            out.add(idx)
    return out


def _col_index(ref: str) -> int:
    letters = re.match(r"([A-Z]+)", str(ref or "").upper())
    if not letters:
        return -1
    n = 0
    for ch in letters.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _num(text: str):
    try:
        val = float(text)
    except (TypeError, ValueError):
        return text
    if val == int(val) and abs(val) < 1e16:
        return int(val)
    return round(val, 6)


def _as_date(serial) -> str:
    try:
        days = float(serial)
    except (TypeError, ValueError):
        return str(serial)
    # Excel 的 1900 按闰年算过，起算日放 1899-12-30 正好抵消
    when = _dt.datetime(1899, 12, 30) + _dt.timedelta(days=days)
    if when.hour or when.minute or when.second:
        return when.strftime("%Y-%m-%d %H:%M:%S")
    return when.strftime("%Y-%m-%d")


def _cell_text(c, shared: list[str], dates: set[int]):
    t = c.get("t") or ""
    if t == "inlineStr":
        node = c.find(f"{_NS}is")
        return "".join(x.text or "" for x in node.iter(f"{_NS}t")) if node is not None else ""
    v = c.find(f"{_NS}v")
    if v is None or v.text is None:
        return ""
    raw = v.text
    if t == "s":
        try:
            return shared[int(raw)]
        except (ValueError, IndexError):
            return ""
    if t in ("str", "e"):
        return raw
    if t == "b":
        return "TRUE" if raw.strip() == "1" else "FALSE"
    try:
        style = int(c.get("s") or -1)
    except ValueError:
        style = -1
    if style in dates:
        return _as_date(raw)
    return str(_num(raw))


def _sheet_targets(zf: zipfile.ZipFile) -> list[dict]:
    """工作簿里有哪些表、各自的 xml 在压缩包的哪个位置。"""
    root = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = {}
    if "xl/_rels/workbook.xml.rels" in zf.namelist():
        rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rel_root.findall(f"{_PKG_REL}Relationship"):
            target = str(rel.get("Target") or "")
            # Target 可能是绝对路径，也可能相对 xl/
            target = target.lstrip("/")
            if not target.startswith("xl/"):
                target = posixpath.normpath(posixpath.join("xl", target))
            rels[str(rel.get("Id") or "")] = target
    out = []
    sheets = root.find(f"{_NS}sheets")
    for s in (sheets.findall(f"{_NS}sheet") if sheets is not None else []):
        rid = s.get(f"{_REL_NS}id") or ""
        out.append({"name": str(s.get("name") or ""), "file": rels.get(rid, ""),
                    "state": str(s.get("state") or "visible")})
    return [s for s in out if s["name"]]


def _xlsx_index(path: Path) -> dict:
    """工作簿的目录：有哪些表、多大。只读 workbook/dimension，不解整张表。"""
    key = ("idx", str(path), path.stat().st_mtime, path.stat().st_size)
    hit = _cache.get(key)
    if hit is not None:
        return hit  # type: ignore[return-value]
    info = {"name": path.name, "sheets": []}
    try:
        with zipfile.ZipFile(path) as zf:
            for item in _sheet_targets(zf):
                rows = cols = None
                if item["file"] and item["file"] in zf.namelist():
                    head = zf.read(item["file"])[:4096].decode("utf-8", "replace")
                    m = re.search(r'<dimension ref="([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?"', head)
                    if m:
                        cols = _col_index(m.group(3) or m.group(1)) + 1
                        rows = int(m.group(4) or m.group(2))
                info["sheets"].append({**item, "rows": rows, "cols": cols})
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
        raise ValueError(f"这个文件读不开：{exc}") from exc
    _cache[key] = info
    return info


def _csv_grid(path: Path, max_rows: int) -> list[list[str]]:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "replace")
    out = []
    for i, row in enumerate(csv.reader(io.StringIO(text))):
        if i >= max_rows:
            break
        out.append([str(c) for c in row])
    return out


def _xlsx_grid(path: Path, sheet: str, max_rows: int) -> list[list[str]]:
    with zipfile.ZipFile(path) as zf:
        target = next((s["file"] for s in _sheet_targets(zf) if s["name"] == sheet), "")
        if not target or target not in zf.namelist():
            raise KeyError(sheet)
        shared = _shared_strings(zf)
        dates = _date_styles(zf)
        grid: list[list[str]] = []
        # 一张表可能很大，边解析边停：只要前 max_rows 行
        with zf.open(target) as fh:
            for _event, elem in ET.iterparse(fh, events=("end",)):
                if elem.tag != f"{_NS}row":
                    continue
                cells: list[str] = []
                for c in elem.findall(f"{_NS}c"):
                    idx = _col_index(c.get("r") or "")
                    text = _cell_text(c, shared, dates)
                    if idx < 0:
                        cells.append(text)
                        continue
                    while len(cells) < idx:
                        cells.append("")
                    cells.append(text)
                grid.append(cells)
                elem.clear()
                if len(grid) >= max_rows:
                    break
    return grid


def _grid(path: Path, sheet: str, max_rows: int) -> list[list[str]]:
    key = ("grid", str(path), path.stat().st_mtime, sheet, max_rows)
    hit = _cache.get(key)
    if hit is not None:
        return hit  # type: ignore[return-value]
    if path.suffix.lower() == ".csv":
        grid = _csv_grid(path, max_rows)
    else:
        grid = _xlsx_grid(path, sheet, max_rows)
    # 去掉尾部整行空白，不然每张表末尾都是一片空
    while grid and not any(str(c).strip() for c in grid[-1]):
        grid.pop()
    _cache[key] = grid
    return grid


def _sheet_names(path: Path) -> list[str]:
    if path.suffix.lower() == ".csv":
        return ["Sheet1"]
    return [s["name"] for s in _xlsx_index(path)["sheets"]]


def _split(key: str, kind: str = "") -> tuple[str, str]:
    """把 key 拆成 (文件名, sheet 名)。

    规范形式是「文件名::sheet」；手写短形式 @xls:文件名:sheet 时 kind 就是文件名。
    """
    raw = _dec(key)
    for sep in (SEP, "|", "#"):
        if sep in raw:
            head, tail = raw.split(sep, 1)
            return _dec(head).strip(), _dec(tail).strip()
    if kind and kind not in ("s", ""):
        return _dec(kind).strip(), raw.strip()
    return raw.strip(), ""


def _pick_sheet(path: Path, want: str) -> str:
    names = _sheet_names(path)
    if not want:
        return names[0] if names else ""
    if want in names:
        return want
    low = want.lower()
    for n in names:
        if n.lower() == low:
            return n
    return ""


def _size_desc(info: dict) -> str:
    bits = []
    if info.get("rows") not in (None, ""):
        bits.append(f"{info['rows']} 行")
    if info.get("cols") not in (None, ""):
        bits.append(f"{info['cols']} 列")
    return " · ".join(bits) or "工作表"


# ---------------------------------------------------------------- 插件接口

def probe(ctx):
    steps = []

    def step(key, label, ok, detail, ms=0):
        steps.append({"key": key, "label": label, "ok": ok, "detail": detail, "ms": ms})

    try:
        base = _target(ctx)
    except Exception as exc:  # noqa: BLE001
        step("path", "路径", False, getattr(exc, "message", str(exc)))
        return steps
    if not base.exists():
        step("path", "路径", False, f"没有这个路径：{base}")
        return steps
    if base.is_file():
        step("path", "路径", True, f"{base}（单个文件：只读它的工作表）")
    else:
        step("path", "路径", True, f"{base}（目录：含子目录，最多三层）")

    try:
        files = _files(ctx)
    except Exception as exc:  # noqa: BLE001
        step("files", "表格文件", False, getattr(exc, "message", str(exc)))
        return steps
    if not files:
        step("files", "表格文件", False, "这个路径下没有 .xlsx / .xlsm / .csv")
        return steps
    step("files", "表格文件", True, f"{len(files)} 个，例如 {files[0].name}")

    import time

    t0 = time.time()
    try:
        first = files[0]
        names = _sheet_names(first)
        step("read", "读表", True,
             f"{first.name}：{len(names)} 个工作表" + (f"，如 {names[0]}" if names else ""),
             int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        step("read", "读表", False, str(exc)[:160])
    return steps


def describe_scope(ctx, kind: str = "") -> str:
    """这个连接器现在读的范围是「一整个目录」还是「单个文件」——界面上要明说。

    地址填什么，决定待办源能选到多少张表；用户看不到这句就会以为「怎么只有这几张表」。
    """
    try:
        base = _target(ctx)
    except Exception:  # noqa: BLE001
        return ""
    if base.is_file():
        return f"地址填的是单个文件 {base.name}：只能选它的工作表，看不到别的表。"
    if base.is_dir():
        try:
            n = len(_files(ctx))
        except Exception:  # noqa: BLE001
            n = 0
        return (f"地址填的是目录 {base}：目录里 {n} 个表（含子目录，最多三层），每张工作表都能选。"
                if n else f"地址填的是目录 {base}：里面还没找到 .xlsx / .xlsm / .csv。")
    return ""


def _sheet_items(ctx, file_kw: str = "", sheet_kw: str = "", limit: int = 20):
    """按文件名 / sheet 名的关键字筛一遍，返回引用列表。"""
    base = _target(ctx)
    out = []
    for path in _files(ctx):
        rel = _rel(path, base)
        if file_kw and file_kw not in rel.lower():
            continue
        if path.suffix.lower() == ".csv":
            items = [{"name": "Sheet1", "rows": None, "cols": None}]
        else:
            try:
                items = _xlsx_index(path)["sheets"]
            except Exception:  # noqa: BLE001 - 单个坏文件不该让整个菜单空掉
                continue
        for s in items:
            if sheet_kw and sheet_kw not in str(s["name"]).lower():
                continue
            item = ctx.ref("s", f"{_enc(rel)}{SEP}{_enc(s['name'])}",
                           label=f"{rel} / {s['name']}", desc=_size_desc(s),
                           params={"file": rel, "sheet": s["name"]})
            # key 只管「@ 菜单里那一行怎么显示」，把它留成没转义的原样；
            # 真正的引用（ref）还是上面那串 %20/::，不然带空格的文件名会把 ref 截断。
            item["key"] = f"{rel}{SEP}{s['name']}"
            out.append(item)
            if len(out) >= limit:
                return out
    return out


def search(ctx, kind, q, limit=20):
    # 一句话里打「周报」「日报」都可能：文件名和 sheet 名一起当关键字筛
    kw = str(q or "").strip().lower()
    return _sheet_items(ctx, "", kw, limit) or _sheet_items(ctx, kw, "", limit)


def search_any(ctx, kind, q, limit=20):
    """`@xls:文件名:sheet名` 的写法：种类那一段给的是文件名，就按它筛。"""
    return _sheet_items(ctx, _dec(kind).strip().lower(), str(q or "").strip().lower(), limit)


def explain(ctx, kind, q, error=None):
    """下拉是空的，人说一句「为什么空」，别让他以为是自己不会用。"""
    if error is not None:
        return str(getattr(error, "message", "") or error)
    try:
        base = _target(ctx)
    except Exception as exc:  # noqa: BLE001
        return str(exc) or "目录没配对"
    if not base.exists():
        return f"这个路径不存在：{base}；在「系统参数 → 连接器」里改成实际存在的文件夹"
    files = _files(ctx)
    if not files:
        return (f"这个文件夹里没有能读的表（只看 .xlsx / .xlsm / .csv，"
                f"子目录最多三层）：{base}")
    names = "、".join(p.name for p in files[:5])
    return (f"有 {len(files)} 个文件（{names}{'…' if len(files) > 5 else ''}），"
            f"但没匹配上「{q}」；清空关键字就全列出来，或直接手填 文件名::工作表名")


def resolve(ctx, kind, key):
    fname, sheet_name = _split(key, kind)
    path = _locate(ctx, fname)
    sheet = _pick_sheet(path, sheet_name)
    if not sheet:
        names = "、".join(_sheet_names(path)[:8]) or "（没有工作表）"
        raise ctx.error("connector_not_found", f"{path.name} 里没有 {sheet_name or '工作表'}",
                        f"现有的表：{names}", 404)
    rel = _rel(path, _target(ctx))
    info = {"rows": None, "cols": None}
    try:
        if path.suffix.lower() != ".csv":
            info = next((s for s in _xlsx_index(path)["sheets"] if s["name"] == sheet), info)
        grid = _grid(path, sheet, 2)
        if grid and grid[0]:
            info.setdefault("cols", None)
    except Exception:  # noqa: BLE001 - 取不到尺寸不影响引用本身
        grid = []
    return ctx.ref("s", f"{_enc(rel)}{SEP}{_enc(sheet)}",
                   label=f"{rel} / {sheet}", desc=_size_desc(info),
                   params={"file": rel, "sheet": sheet, "path": str(path)})


def detail(ctx, kind, key, with_comments=False):
    fname, sheet_name = _split(key, kind)
    path = _locate(ctx, fname)
    sheet = _pick_sheet(path, sheet_name)
    if not sheet:
        raise ctx.error("connector_not_found", f"{path.name} 里没有 {sheet_name}",
                        "先在 @ 菜单里选一张表看看", 404)
    grid = _grid(path, sheet, DETAIL_ROWS + 1)
    lines = []
    if not grid:
        lines.append("这张表是空的")
    else:
        header, body = grid[0], grid[1:]
        width = max(len(header), max((len(r) for r in body), default=0))
        cols = [str(c).strip() or f"列{i + 1}" for i, c in enumerate(
            list(header) + [""] * (width - len(header)))]
        lines.append("列（%d）：%s" % (len(cols), "、".join(cols)))

        def row_text(row):
            vals = [str(c).replace("|", "／").replace("\n", " ⏎ ")[:CELL]
                    for c in list(row) + [""] * (width - len(row))]
            return "| " + " | ".join(vals) + " |"

        lines.append("")
        lines.append(row_text(cols))
        lines.append("|" + "---|" * width)
        for row in body[:DETAIL_ROWS]:
            lines.append(row_text(row))
        if len(grid) > DETAIL_ROWS + 1:
            lines.append(f"（只给前 {DETAIL_ROWS} 行。要看全表就直接读这个文件：{path}"
                         f"，工作表「{sheet}」；怎么读见这个连接器的 skill）")
    return {"ref": f"{ctx.id}:s:{_enc(_rel(path, _target(ctx)))}{SEP}{_enc(sheet)}",
            "label": f"{path.name} / {sheet}", "url": "", "state": "", "labels": [],
            "body": "\n".join(lines), "comments": []}


# ---------------------------------------------------------------- 读成表格（待办源用）

def rows(ctx, kind, key, limit=500):
    """整张表读成 {columns, rows:[{id, cells}]}：第一行当表头，每行一个 dict。"""
    want = max(1, min(int(limit or 500), MAX_ROWS))
    fname, sheet_name = _split(key, kind)
    path = _locate(ctx, fname)
    sheet = _pick_sheet(path, sheet_name)
    if not sheet:
        names = "、".join(_sheet_names(path)[:8]) or "（这个文件里没有工作表）"
        raise ctx.error("connector_not_found", f"{path.name} 里没有「{sheet_name or '工作表'}」",
                        f"有的表：{names}", 404)
    grid = _grid(path, sheet, want + 1)
    if not grid:
        return {"columns": [], "rows": [], "source": f"{path.name} / {sheet}"}
    header = [str(c).strip() or f"列{i + 1}" for i, c in enumerate(grid[0])]
    out = []
    for i, row in enumerate(grid[1:want + 1]):
        cells = {}
        for j, name in enumerate(header):
            cells[name] = str(row[j]) if j < len(row) else ""
        out.append({"id": str(i + 1), "cells": cells})
    return {"columns": header, "rows": out, "source": f"{path.name} / {sheet}"}
