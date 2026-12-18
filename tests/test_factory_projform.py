"""项目编辑面板：静态 HTML 不能出现前端插值，布局也不能顶出窗口。"""
from pathlib import Path

TPL = Path(__file__).resolve().parents[1] / "autoloop" / "templates" / "factory.html"


def _form_block() -> str:
    html = TPL.read_text(encoding="utf-8")
    start = html.index('id="projForm"')
    end = html.index('id="pWsBox"')
    return html[start:end]


def test_form_has_no_raw_template_literal():
    block = _form_block()
    assert "${" not in block, "静态 HTML 里写了前端插值，页面会把 ${...} 原样露出来"


def test_form_labels_filled_by_js():
    html = TPL.read_text(encoding="utf-8")
    assert "function paintProjForm()" in html
    assert "paintProjForm();" in html
    for wid in ("pRefTitle", "pRefPaths", "pRefNote", "pRefHint",
                "pWsTitle", "pWsHint", "pWsScan", "pChecksHint"):
        assert f"'{wid}'" in html, wid


def test_checks_use_textarea_and_grid_does_not_overflow():
    html = TPL.read_text(encoding="utf-8")
    assert '<textarea id="pChecks"' in html
    assert ".fx-form>*{min-width:0}" in html


def test_workspace_row_can_be_added_by_hand():
    """识别不出来或想只指某个子工程时，人能自己加一行并填启动命令。"""
    html = TPL.read_text(encoding="utf-8")
    assert "function wsAdd()" in html and "function wsDel(" in html
    for tid in ("'添加工程'", "'相对目录，根目录写 .'", "'填启动命令'"):
        assert tid in html, tid
    assert 'class="wsPath"' in html


def test_save_drops_blank_and_duplicate_paths():
    html = TPL.read_text(encoding="utf-8")
    assert "filter(w=>w.path!=='')" in html or "filter(w=>w.path!==\"\")" in html
    assert "工程路径重复" in html
