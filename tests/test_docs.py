"""文档与代码对齐的守门测试：README / CHANGELOG 必须写当前版本号。"""

import unittest
from pathlib import Path

from autoloop import __version__

ROOT = Path(__file__).resolve().parent.parent


class DocsVersionTest(unittest.TestCase):
    def test_readme_states_current_version(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        head = text[:600]
        self.assertIn(f"当前版本 **{__version__}**", head)

    def test_changelog_has_current_version_section(self):
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(f"## {__version__}", text)
        self.assertIn(f"0.3.23 → {__version__}", text)

    def test_readme_documents_ingress_in_settings(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("系统参数 → 外部事件入口", text)
        self.assertIn("hub.allowIps", text)
        self.assertIn("hub.ratePerMin", text)
        self.assertIn("matched:false", text)
        # 台账已撤掉，README 不该再把它当功能写
        self.assertNotIn("最近投递台账 |", text)


if __name__ == "__main__":
    unittest.main()
