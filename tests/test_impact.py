"""import 级影响面：改了哪些模块，仓内还有谁被带着一起看。

锁五件事：
1. 包内相对 import（`from . import x`）也认，不能只认绝对路径
2. 改的是包（__init__）时，引用这个包里任何子模块的文件都算受影响
3. 模板改动走 render_template / include，不硬套 import
4. 语法坏的文件不该让整次扫描失败
5. 扫一次就够，第二次走缓存；clear_cache 之后能立刻看到新边
"""

from __future__ import annotations

from pathlib import Path

from autoloop.factory import impact


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root, "autoloop/__init__.py", "")
    _write(root, "autoloop/factory/__init__.py", "from . import core\n")
    _write(root, "autoloop/factory/core.py", "def work():\n    return 1\n")
    _write(root, "autoloop/factory/service.py",
           "from . import core\n\n\ndef run():\n    return core.work()\n")
    _write(root, "autoloop/factory/web.py",
           "from autoloop.factory.core import work\n\n"
           "def page():\n"
           "    return render_template('factory.html')\n")
    _write(root, "autoloop/templates/factory.html", "<div></div>\n")
    _write(root, "app.py", "import autoloop.factory.core as c\n")
    return root


def test_relative_import_found(tmp_path):
    root = _repo(tmp_path)
    impact.clear_cache()
    res = impact.scan(str(root), ["autoloop/factory/core.py"])
    files = {h["file"] for h in res["hits"]}
    assert "autoloop/factory/service.py" in files   # from . import core
    assert "autoloop/factory/web.py" in files       # from autoloop.factory.core import work
    assert "app.py" in files                        # import autoloop.factory.core as c
    assert "autoloop/factory/core.py" not in files  # 自己不算


def test_package_init_change_counts_submodule_users(tmp_path):
    root = _repo(tmp_path)
    impact.clear_cache()
    res = impact.scan(str(root), ["autoloop/factory/__init__.py"])
    files = {h["file"] for h in res["hits"]}
    assert "autoloop/factory/service.py" in files
    assert "autoloop/factory/web.py" in files


def test_template_reference(tmp_path):
    root = _repo(tmp_path)
    impact.clear_cache()
    res = impact.scan(str(root), ["autoloop/templates/factory.html"])
    assert res["modules"] == []                       # 模板不是模块
    files = {t["file"] for t in res["templates"]}
    assert "autoloop/factory/web.py" in files
    assert "模板引用" in res["summary"]


def test_broken_syntax_does_not_break_scan(tmp_path):
    root = _repo(tmp_path)
    _write(root, "autoloop/factory/broken.py", "def x(:\n    pass\n")
    impact.clear_cache()
    res = impact.scan(str(root), ["autoloop/factory/core.py"])
    assert res["ok"] is True
    assert "autoloop/factory/service.py" in {h["file"] for h in res["hits"]}


def test_cache_and_clear(tmp_path):
    root = _repo(tmp_path)
    impact.clear_cache()
    first = impact.scan(str(root), ["autoloop/factory/core.py"])
    _write(root, "autoloop/newuser.py", "from autoloop.factory.core import work\n")
    cached = impact.scan(str(root), ["autoloop/factory/core.py"])
    assert "autoloop/newuser.py" not in {h["file"] for h in cached["hits"]}
    impact.clear_cache()
    fresh = impact.scan(str(root), ["autoloop/factory/core.py"])
    assert "autoloop/newuser.py" in {h["file"] for h in fresh["hits"]}
    assert len(fresh["hits"]) >= len(first["hits"])


def test_no_python_means_no_import_claim(tmp_path):
    root = _repo(tmp_path)
    impact.clear_cache()
    res = impact.scan(str(root), ["README.md"])
    assert res["ok"] is True
    assert res["hits"] == []
    assert "不是 Python 模块" in res["summary"]
