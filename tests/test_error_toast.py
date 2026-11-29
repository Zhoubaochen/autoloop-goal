"""错误提示不能右下角闪 2 秒：必须顶部常驻、可关闭、可复制。"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ErrorToastTest(unittest.TestCase):
    def setUp(self):
        self.html = (ROOT / "autoloop" / "templates" / "index.html").read_text(
            encoding="utf-8")
        self.js = (ROOT / "autoloop" / "static" / "js" / "core.js").read_text(
            encoding="utf-8")
        self.css = (ROOT / "autoloop" / "static" / "css" / "base.css").read_text(
            encoding="utf-8")

    def test_error_panel_is_persistent_and_closable(self):
        self.assertIn('id="errToast"', self.html)
        self.assertIn("closeErrorToast()", self.html)
        self.assertIn("copyErrorToast()", self.html)
        self.assertIn("function showErrorToast", self.js)
        self.assertIn("function closeErrorToast", self.js)
        self.assertIn("function copyErrorToast", self.js)
        # 错误面板不能挂自动消失定时器
        start = self.js.index("function showErrorToast")
        end = self.js.index("function closeErrorToast", start)
        self.assertNotIn("setTimeout", self.js[start:end])

    def test_error_text_is_selectable(self):
        self.assertIn("user-select:text", self.css)
        self.assertIn("white-space:pre-wrap", self.css)

    def test_error_toast_moves_to_top_center(self):
        self.assertIn(".errtoast{", self.css)
        self.assertIn("top:16px", self.css)
        self.assertIn("left:50%", self.css)
        self.assertIn("transform:translateX(-50%)", self.css)

    def test_failed_text_routes_to_error_panel(self):
        self.assertIn("showErrorToast(text)", self.js)
        self.assertRegex(self.js, r"失败\|错误\|未通过\|不能\|无法")


if __name__ == "__main__":
    unittest.main()
