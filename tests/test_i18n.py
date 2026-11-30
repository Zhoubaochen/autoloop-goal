import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from autoloop import i18n
from autoloop.config import Config
from autoloop import log


class I18nConfigTest(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("AGENT_AUTOLOOP_LANG", None)
        i18n.configure("zh")

    def _config(self, language=None, ui=None):
        home = Path(tempfile.mkdtemp())
        data = {"agents": {}}
        if language:
            data["language"] = language
        if ui is not None:
            data["ui"] = ui
        path = home / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return Config.load(path)

    def test_language_default_is_zh(self):
        self.assertEqual(self._config().language, "zh")

    def test_language_from_top_level_or_ui(self):
        self.assertEqual(self._config("en").language, "en")
        self.assertEqual(self._config(ui={"language": "en"}).language, "en")

    def test_invalid_language_rejected(self):
        with self.assertRaises(ValueError):
            self._config("fr")

    def test_env_overrides_config(self):
        os.environ["AGENT_AUTOLOOP_LANG"] = "en"
        self.assertEqual(i18n.configure("zh"), "en")
        self.assertEqual(i18n.get_source(), "env")

    def test_log_messages_follow_language(self):
        i18n.configure("en")
        buf = io.StringIO()
        with redirect_stderr(buf):
            log.info("hub", "启动中", rules=3)
        self.assertIn("Starting rules=3", buf.getvalue())

        i18n.configure("zh")
        buf = io.StringIO()
        with redirect_stderr(buf):
            log.info("hub", "启动中", rules=3)
        self.assertIn("启动中 rules=3", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
