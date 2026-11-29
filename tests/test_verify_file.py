import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from autoloop.verify_file import check_file_evidence


class VerifyFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.file = self.work / "reports" / "a.md"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text="ok"):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(text, encoding="utf-8")
        return self.file

    def test_accepts_non_empty_file_inside_workspace(self):
        self.write()
        ok, detail, data = check_file_evidence(str(self.work), "reports/a.md")
        self.assertTrue(ok, detail)
        self.assertEqual(data["path"], str(self.file.resolve()))
        self.assertGreater(data["size"], 0)

    def test_rejects_path_outside_workspace(self):
        outside = self.work.parent / "outside.md"
        outside.write_text("x", encoding="utf-8")
        try:
            ok, detail, _ = check_file_evidence(str(self.work), str(outside))
            self.assertFalse(ok)
            self.assertIn("不在执行目录内", detail)
        finally:
            outside.unlink(missing_ok=True)

    def test_rejects_empty_file(self):
        self.write("")
        ok, detail, _ = check_file_evidence(str(self.work), "reports/a.md")
        self.assertFalse(ok)
        self.assertIn("文件为空", detail)

    def test_rejects_directory(self):
        (self.work / "reports").mkdir()
        ok, detail, _ = check_file_evidence(str(self.work), "reports")
        self.assertFalse(ok)
        self.assertIn("不是普通文件", detail)

    def test_newer_than(self):
        self.write()
        self.assertTrue(check_file_evidence(str(self.work), "reports/a.md")[0])
        ok, detail, _ = check_file_evidence(
            str(self.work), "reports/a.md", "2099-01-01T00:00:00+08:00")
        self.assertFalse(ok)
        self.assertIn("早于指定时间", detail)

    def test_cli_exit_codes(self):
        self.write()
        base = [sys.executable, "-m", "autoloop", "verify-file",
                "--workspace", str(self.work), "--ref", "reports/a.md"]
        good = subprocess.run(base, capture_output=True, text=True)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertIn("OK", good.stdout)

        bad = subprocess.run(base + ["--newer-than", "2099-01-01T00:00:00+08:00"],
                             capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2, bad.stderr)
        self.assertIn("FAIL", bad.stdout)


if __name__ == "__main__":
    unittest.main()
