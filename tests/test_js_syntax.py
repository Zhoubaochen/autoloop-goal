"""静态 JS 必须过语法关：ui-i18n.js 之前有个没转义的撇号，整份词典静默失效。"""

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = sorted((ROOT / "autoloop" / "static" / "js").glob("*.js"))


@unittest.skipIf(shutil.which("node") is None, "没有 node，跳过 JS 语法检查")
class TestJsSyntax(unittest.TestCase):
    def test_all_static_js_parse(self):
        for f in JS:
            with self.subTest(file=f.name):
                r = subprocess.run(["node", "--check", str(f)],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr.strip())

    def test_i18n_dictionary_has_no_bare_apostrophe(self):
        text = (ROOT / "autoloop" / "static" / "js" / "ui-i18n.js").read_text(encoding="utf-8")
        for token in ("won't", "script's total", "doesn't "):
            self.assertNotIn(token, text)


class TestEnglishDictionary(unittest.TestCase):
    """英文部署下这些界面文案必须有对应条目，否则整页留着中文。"""

    CHROME = [
        '工作台', '工作区 /', '证据台', '执行记录 / 证据台', '系统 /', '运行与权限',
        '自动化 / 新建任务', '自动化 / 任务规则', '令牌存在哪 · 明文只显示一次',
        '口令和链接怎么用', '给别人的入口', '同对象并发上限', '谁能看到',
        '私有 · 只有主口令', '公开 · 有临时口令也能看', '什么时候跑', '盯哪些目录',
        '只处理哪些事件', '只处理哪些对象', '投递地址', '文件监控',
        '搜索规则或执行编号', '搜索目标或目标编号', '关闭错误提示', '通知',
        'daily-log-check （英文短横线，建好后不能改）', '留空 = 第一个可用 Agent',
        '留空 = Agent 默认目录', '契约指纹：只对检查本身做哈希，同一条检查表在任何目标里指纹相同，可直接对比',
    ]

    def test_chrome_strings_translated(self):
        text = (ROOT / "autoloop" / "static" / "js" / "ui-i18n.js").read_text(encoding="utf-8")
        missing = [k for k in self.CHROME if ("'" + k + "'") not in text]
        self.assertEqual(missing, [], "缺英文条目的界面文案：%s" % missing)

    def test_no_double_space_keys(self):
        text = (ROOT / "autoloop" / "static" / "js" / "ui-i18n.js").read_text(encoding="utf-8")
        bad = [l.strip()[:60] for l in text.splitlines()
               if l.strip().startswith("'") and "  " in l.strip().split("':")[0]]
        self.assertEqual(bad, [])


class TestChatTemplateOrder(unittest.TestCase):
    """页面脚本是「先跑再问」的写法：顶层一旦用到后面才赋值的变量，
    整段脚本当场死掉，页面看着还在、其实一个按钮都不响应。
    0.22.156 的 @引用 就踩过这个坑（MENT 声明在第 5900 行，第 5500 行就用了）。"""

    TEXT = (ROOT / "autoloop" / "templates" / "chat.html").read_text(encoding="utf-8")

    def test_ment_declared_before_first_use(self):
        decl = self.TEXT.index("var MENT = {")
        first_use = self.TEXT.index("loadMent(false)")
        self.assertLess(decl, first_use,
                        "MENT 的初始化必须排在第一次使用之前，否则整段页面脚本会死掉")

    def test_ment_declared_once(self):
        self.assertEqual(self.TEXT.count("var MENT = {"), 1)
