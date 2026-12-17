"""看提示词时被自动刷新打断的回归锁。

症状：弹层里的 <pre class="fx-prompt">（max-height:56vh;overflow:auto）每 2 秒被
render() 整块重建，scrollTop 归零 —— 用户一滚就被拉回顶部。
修法：render() 只在弹层签名变化时重建 #sheet；弹层开着时不跑轮询。
"""
import re
import subprocess
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "autoloop" / "templates" / "factory.html").read_text(encoding="utf-8")


def _block(src, header):
    i = src.index(header)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError("unbalanced braces for " + header)


def test_poll_skips_while_sheet_open():
    body = _block(HTML, "function pollOnce()")
    assert re.search(r"if\s*\(\s*S\.sheet\s*\)\s*return", body), body


def test_render_rebuilds_sheet_only_on_sig_change():
    body = _block(HTML, "function render()")
    assert "S._sheetSig" in body
    assert re.search(r"if\s*\(\s*ssig\s*!==\s*S\._sheetSig\s*\)", body), body


def test_scroll_containers_restored():
    assert "SCROLL_SEL" in HTML
    put = _block(HTML, "function putState(")
    assert "st.sc" in put, put
    grab = _block(HTML, "function grabState()")
    assert "SCROLL_SEL" in grab, grab


def test_sheet_sig_behaviour():
    node = shutil.which("node")
    if not node:
        return
    fn = _block(HTML, "function sheetSig()")
    script = (
        "let S={};\n" + fn + "\n"
        "S={sheet:'prompts',pid:'p',tid:'t',promptRound:2,promptLabel:'analysis',"
        "promptRounds:[{items:[]}],issues:[],prechecks:[],detail:{},attach:[]};\n"
        "const a=sheetSig();\n"
        "const b=sheetSig();\n"
        "S.promptLabel='build';\n"
        "const c=sheetSig();\n"
        "S.sheet=false;\n"
        "const d=sheetSig();\n"
        "console.log(JSON.stringify({same:a===b,tabDiffers:a!==c,closed:d===false||d===''}));\n"
    )
    out = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert '"same":true' in out.stdout, out.stdout
    assert '"tabDiffers":true' in out.stdout, out.stdout
    assert '"closed":true' in out.stdout, out.stdout
