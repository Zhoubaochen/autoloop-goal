"""会话附件：上传落盘、Office 转 md、只把 md 路径告诉 agent。

重点锁四件事：
1. 原件一个字节都不动，md 是新增文件；
2. 转出来的 md 首行带来源标记，用户自己传的 md 不被覆盖、不被连坐删除；
3. 老格式（.doc）不静默失败，要说清怎么办；
4. 提示词里只出现 md 绝对路径，不出现文档正文。
"""
from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autoloop import attachments  # noqa: E402
from autoloop.factory import chatdocs  # noqa: E402

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
P = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'


def _p(text, style=""):
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def make_docx(path: Path, body_xml: str) -> None:
    doc = f'<?xml version="1.0" encoding="UTF-8"?><w:document {W}><w:body>{body_xml}</w:body></w:document>'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", doc)


def make_pptx(path: Path, slides: list[str]) -> None:
    with zipfile.ZipFile(path, "w") as z:
        for i, text in enumerate(slides, 1):
            xml = (f'<?xml version="1.0" encoding="UTF-8"?><p:sld {P} {A}><p:cSld><p:spTree>'
                   f'<p:sp><p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>'
                   f'</p:spTree></p:cSld></p:sld>')
            z.writestr(f"ppt/slides/slide{i}.xml", xml)


def make_xlsx(path: Path, rows: list[list]) -> None:
    from openpyxl import Workbook
    book = Workbook()
    sheet = book.active
    sheet.title = "数据"
    for row in rows:
        sheet.append(row)
    book.save(str(path))


class Upload:
    """替身：只要 filename 和 stream，跟 werkzeug 的 FileStorage 用法一致。"""

    def __init__(self, name: str, data: bytes):
        self.filename = name
        self.stream = io.BytesIO(data)


class ChatDocsTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()) / "home"
        self.home.mkdir()
        old = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)
        self.addCleanup(self._restore, old)
        self.cid = "chat1"
        self.dir = chatdocs.folder(self.cid)

    def _restore(self, old):
        if old is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = old

    def _save_docx(self, name="方案.docx", body=None):
        src = self.home / "src"
        src.mkdir(exist_ok=True)
        path = src / name
        make_docx(path, body or (_p("结论", "Heading1") + _p("这事可以做。")))
        return chatdocs.save(self.cid, [Upload(name, path.read_bytes())])

    # ---------- docx ----------

    def test_docx_becomes_md_and_source_kept(self):
        got = self._save_docx(body=(
            _p("结论", "Heading1") + _p("这事可以做。")
            + '<w:tbl><w:tr><w:tc>' + _p("阶段") + '</w:tc><w:tc>' + _p("工期") + '</w:tc></w:tr>'
            + '<w:tr><w:tc>' + _p("开发") + '</w:tc><w:tc>' + _p("3 天") + '</w:tc></w:tr></w:tbl>'
        ))
        self.assertEqual(got["failed"], [])
        saved = got["saved"][0]
        self.assertEqual(saved["md"], "方案.md")

        src = self.dir / "方案.docx"
        md = self.dir / "方案.md"
        self.assertTrue(src.is_file(), "原件必须留着")
        text = md.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("<!-- autoloop: 由 方案.docx 自动转换 -->"))
        self.assertIn("## 结论", text)      # Heading1 → 二级标题
        self.assertIn("这事可以做。", text)
        self.assertIn("| 阶段 | 工期 |", text)
        self.assertIn("| 开发 | 3 天 |", text)

    def test_pptx_and_xlsx(self):
        src = self.home / "src"
        src.mkdir(exist_ok=True)
        make_pptx(src / "周报.pptx", ["本周进展", "下周计划"])
        make_xlsx(src / "指标.xlsx", [["月份", "值"], ["2026-11", 3], ["2026-12", 4]])
        got = chatdocs.save(self.cid, [Upload("周报.pptx", (src / "周报.pptx").read_bytes()),
                                       Upload("指标.xlsx", (src / "指标.xlsx").read_bytes())])
        self.assertEqual([s["md"] for s in got["saved"]], ["周报.md", "指标.md"])
        ppt = (self.dir / "周报.md").read_text(encoding="utf-8")
        self.assertIn("## 第 1 页", ppt)
        self.assertIn("本周进展", ppt)
        sheet = (self.dir / "指标.md").read_text(encoding="utf-8")
        self.assertIn("## 数据", sheet)
        self.assertIn("| 2026-12 | 4 |", sheet)

    def test_xlsx_trailing_empty_columns_are_trimmed(self):
        """Excel 里点过的空列会让 max_column 报很宽：照抄就是一大片空列，白占 agent 的上下文。"""
        from openpyxl import Workbook
        src = self.home / "src"
        src.mkdir(exist_ok=True)
        wb = Workbook()
        ws = wb.active
        ws.title = "数据"
        ws["A1"], ws["B1"] = "月份", "值"
        ws["A2"], ws["B2"] = "2026-12", 4
        ws["J1"] = "   "                       # 尾部空列（只有空格）
        wb.save(str(src / "宽表.xlsx"))
        chatdocs.save(self.cid, [Upload("宽表.xlsx", (src / "宽表.xlsx").read_bytes())])
        text = (self.dir / "宽表.md").read_text(encoding="utf-8")
        head = [ln for ln in text.splitlines() if ln.startswith("| 月份")][0]
        self.assertEqual(head, "| 月份 | 值 |")

    # ---------- 老格式与不能转的 ----------

    def test_legacy_doc_says_what_to_do(self):
        got = chatdocs.save(self.cid, [Upload("旧方案.doc", b"\xd0\xcf\x11\xe0binary")])
        saved = got["saved"][0]
        self.assertEqual(saved["md"], "")
        self.assertIn("另存为 .docx", saved["why"])
        self.assertTrue((self.dir / "旧方案.doc").is_file(), "转不了也要存原件")

    def test_pdf_kept_without_md(self):
        got = chatdocs.save(self.cid, [Upload("白皮书.pdf", b"%PDF-1.4 fake")])
        saved = got["saved"][0]
        self.assertEqual(saved["md"], "")
        self.assertIn("PDF", saved["why"])

    # ---------- 覆盖与误删 ----------

    def test_reupload_rewrites_md(self):
        self._save_docx(body=_p("第一版"))
        self._save_docx(body=_p("第二版"))
        mds = [p.name for p in self.dir.glob("方案*.md")]
        self.assertEqual(mds, ["方案.md"], "同一份文档重传只该有一份 md")
        self.assertIn("第二版", (self.dir / "方案.md").read_text(encoding="utf-8"))

    def test_user_md_is_not_overwritten(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "方案.md").write_text("# 我自己写的", encoding="utf-8")
        got = self._save_docx()
        self.assertEqual(got["saved"][0]["md"], "方案-2.md")
        self.assertEqual((self.dir / "方案.md").read_text(encoding="utf-8"), "# 我自己写的")

    def test_remove_keeps_user_md(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "方案.md").write_text("# 我自己写的", encoding="utf-8")
        self._save_docx()
        gone = chatdocs.remove(self.cid, "方案.docx")
        self.assertIn("方案.docx", gone)
        self.assertNotIn("方案.md", gone, "用户自己的 md 不能跟着删")
        self.assertTrue((self.dir / "方案.md").is_file())
        self.assertTrue((self.dir / "方案-2.md").is_file())

    def test_remove_deletes_derived_md(self):
        self._save_docx()
        gone = chatdocs.remove(self.cid, "方案.docx")
        self.assertEqual(sorted(gone), ["方案.docx", "方案.md"])

    # ---------- 提示词 ----------

    def test_note_only_carries_paths(self):
        self._save_docx(body=_p("正文里有一段很长的话，不该跑到提示词里"))
        note = chatdocs.note(self.cid)
        md_path = str(self.dir / "方案.md")
        self.assertIn(md_path, note)
        self.assertIn("方案.docx", note)
        self.assertNotIn("不该跑到提示词里", note, "提示词只给路径，不带正文")

    def test_note_empty_without_files(self):
        self.assertEqual(chatdocs.note(self.cid), "")

    # ---------- 预览与越界 ----------

    def test_md_text_for_preview(self):
        self._save_docx(body=_p("预览用正文"))
        text = chatdocs.md_text(self.cid, "方案.docx")
        self.assertIn("预览用正文", text)

    def test_md_text_rejects_escape(self):
        with self.assertRaises(FileNotFoundError):
            chatdocs.md_text(self.cid, "../../../windows/win.ini")


if __name__ == "__main__":
    unittest.main()
