"""Excel 目录连接器：造几个真 xlsx 文件，把「@ 到一张表」这条路走一遍。

这里不用 openpyxl（发布包里也不许有第三方依赖），所以测试直接拿 zipfile 拼一个
最小 xlsx——顺带也证明插件自己那套 zip + XML 的读法是对的。
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from autoloop.connectors import ConnectorError, PluginCtx  # noqa: E402

PLUGIN_DIR = Path(__file__).resolve().parent
IMPL = PLUGIN_DIR / "connector.py"

_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
</Types>"""

_ROOT_RELS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""


def _workbook(sheets: list[str]) -> str:
    items = "".join(
        f'<sheet name="{name}" sheetId="{i + 1}" r:id="rId{i + 1}"/>'
        for i, name in enumerate(sheets))
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            f'<workbook xmlns="{_NS}" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{items}</sheets></workbook>")


def _wb_rels(count: int) -> str:
    items = "".join(
        f'<Relationship Id="rId{i + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i + 1}.xml"/>' for i in range(count))
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{items}</Relationships>")


def _shared(items: list[str]) -> str:
    body = "".join(f"<si><t>{x}</t></si>" for x in items)
    return f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{_NS}">{body}</sst>'


_STYLES = f"""<?xml version="1.0" encoding="UTF-8"?>
<styleSheet xmlns="{_NS}"><cellXfs count="2">
<xf numFmtId="0"/><xf numFmtId="14"/>
</cellXfs></styleSheet>"""


def _sheet(rows: list[str], ref: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            f'<worksheet xmlns="{_NS}"><dimension ref="{ref}"/>'
            f"<sheetData>{''.join(rows)}</sheetData></worksheet>")


def make_xlsx(path: Path, sheets: dict[str, list[str]] | None = None,
              shared: list[str] | None = None, ref: str = "A1:C3") -> Path:
    """写一个真能打开的最小 xlsx；rows 直接给 <row> 片段。"""
    sheets = sheets or {"Sheet1": []}
    shared = shared or []
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _ROOT_RELS)
        zf.writestr("xl/workbook.xml", _workbook(list(sheets)))
        zf.writestr("xl/_rels/workbook.xml.rels", _wb_rels(len(sheets)))
        zf.writestr("xl/styles.xml", _STYLES)
        if shared:
            zf.writestr("xl/sharedStrings.xml", _shared(shared))
        for i, (name, rows) in enumerate(sheets.items()):
            zf.writestr(f"xl/worksheets/sheet{i + 1}.xml", _sheet(rows, ref))
    return path


def _load():
    import importlib.util

    spec = importlib.util.spec_from_file_location("xlsx_under_test", str(IMPL))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ctx(base):
    class FakeCtx(PluginCtx):
        def throttle(self):
            return None

        def ref(self, kind, key, label="", desc="", url="", params=None):
            return {"ref": f"{self.id}:{kind}:{key}", "connector": self.id,
                    "kind": kind, "key": key, "label": label or key,
                    "desc": desc, "url": url, "params": params or {}}

        @staticmethod
        def error(code, message, hint="", status=400):
            return ConnectorError(code, message, hint, status)

    return FakeCtx({"id": "xls", "type": "xlsx", "name": "表格", "baseUrl": str(base)}, {})


_DEMO_ROWS = [
    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
    '<c r="C1" t="s"><v>2</v></c></row>',
    '<row r="2"><c r="A2" t="s"><v>3</v></c><c r="B2"><v>3</v></c>'
    '<c r="C2" s="1"><v>45678</v></c></row>',
]
_DEMO_SHARED = ["标题", "数量", "日期", "写周报"]


def test_type_contract():
    mod = _load()
    assert mod.TYPE["label"]
    assert [k["id"] for k in mod.TYPE["kinds"]] == ["s"]
    assert mod.TYPE["fields"]["baseUrl"]["label"]
    assert mod.TYPE["auth"] == "none"


def test_search_lists_every_sheet(tmp_path):
    mod = _load()
    make_xlsx(tmp_path / "目录" / "周报.xlsx", {"日报": _DEMO_ROWS, "汇总": _DEMO_ROWS},
              _DEMO_SHARED)
    out = mod.search(_ctx(tmp_path / "目录"), "s", "", 20)
    labels = sorted(r["label"] for r in out)
    assert labels == ["周报.xlsx / 日报", "周报.xlsx / 汇总"]
    assert all(r["ref"].startswith("xls:s:") for r in out)
    # 关键：ref 里不能有空格，否则 find_refs 会在空格处截断
    assert not any(" " in r["key"] for r in out)


def test_search_filters_by_query(tmp_path):
    mod = _load()
    make_xlsx(tmp_path / "周报.xlsx", {"日报": _DEMO_ROWS, "汇总": _DEMO_ROWS}, _DEMO_SHARED)
    out = mod.search(_ctx(tmp_path), "s", "汇总", 20)
    assert [r["params"]["sheet"] for r in out] == ["汇总"]


def test_resolve_canonical_and_short_form(tmp_path):
    mod = _load()
    make_xlsx(tmp_path / "周报.xlsx", {"日报": _DEMO_ROWS}, _DEMO_SHARED)
    ctx = _ctx(tmp_path)
    a = mod.resolve(ctx, "s", "周报.xlsx::日报")
    assert a["label"] == "周报.xlsx / 日报"
    # 用户手写 @xls:周报.xlsx:日报 时，文件名落在 kind 上，也得认
    b = mod.resolve(ctx, "周报.xlsx", "日报")
    assert b["key"] == a["key"]


def test_resolve_with_space_in_name(tmp_path):
    mod = _load()
    make_xlsx(tmp_path / "2026 周报.xlsx", {"日报": _DEMO_ROWS}, _DEMO_SHARED)
    ctx = _ctx(tmp_path)
    found = mod.search(ctx, "s", "", 10)
    assert len(found) == 1
    # 菜单给出来的 ref 里空格已经转义，拿它回头 resolve 必须还能找到
    obj = mod.resolve(ctx, "s", found[0]["key"])
    assert obj["params"]["file"] == "2026 周报.xlsx"


def test_missing_file_and_sheet_say_what_exists(tmp_path):
    mod = _load()
    make_xlsx(tmp_path / "周报.xlsx", {"日报": _DEMO_ROWS}, _DEMO_SHARED)
    ctx = _ctx(tmp_path)
    for kind, key in (("s", "不存在.xlsx::日报"), ("s", "周报.xlsx::不存在")):
        try:
            mod.resolve(ctx, kind, key)
        except ConnectorError as exc:
            assert exc.status == 404 and exc.message
        else:
            raise AssertionError("找不到就该抛 ConnectorError")


def test_detail_reads_header_rows_and_date(tmp_path):
    mod = _load()
    make_xlsx(tmp_path / "周报.xlsx", {"日报": _DEMO_ROWS}, _DEMO_SHARED, ref="A1:C2")
    out = mod.detail(_ctx(tmp_path), "s", "周报.xlsx::日报")
    body = out["body"]
    assert "标题" in body and "数量" in body
    assert "写周报" in body and "| 3 |" in body
    # 日期格式的单元格不能吐成 45678
    assert "2025-01-" in body and "45678" not in body


def test_rows_gives_columns_and_dicts(tmp_path):
    mod = _load()
    make_xlsx(tmp_path / "周报.xlsx", {"日报": _DEMO_ROWS}, _DEMO_SHARED, ref="A1:C2")
    data = mod.rows(_ctx(tmp_path), "s", "周报.xlsx::日报", limit=10)
    assert data["columns"] == ["标题", "数量", "日期"]
    assert data["rows"][0]["cells"]["标题"] == "写周报"
    assert data["source"] == "周报.xlsx / 日报"


def test_csv_is_readable(tmp_path):
    mod = _load()
    (tmp_path / "名单.csv").write_text("姓名,部门\n张三,研发\n", encoding="utf-8")
    ctx = _ctx(tmp_path)
    out = mod.search(ctx, "s", "", 10)
    assert out[0]["label"] == "名单.csv / Sheet1"
    det = mod.detail(ctx, "s", "名单.csv::Sheet1")
    assert "张三" in det["body"]


def test_probe_tells_you_what_is_wrong(tmp_path):
    mod = _load()
    steps = mod.probe(_ctx(tmp_path / "nope"))
    assert steps[0]["ok"] is False and "没有这个路径" in steps[0]["detail"]

    make_xlsx(tmp_path / "周报.xlsx", {"日报": _DEMO_ROWS}, _DEMO_SHARED)
    steps = mod.probe(_ctx(tmp_path))
    assert all(s["ok"] is not False for s in steps)
    assert any("工作表" in s["detail"] for s in steps)
