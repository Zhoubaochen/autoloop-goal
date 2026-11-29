import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from autoloop.goal_v3.verifier import generate_verify_script


class BareFilePathCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_verify(self, checks):
        script = self.work / "verify.py"
        evidence = self.work / "evidence.json"
        script.write_text(generate_verify_script(checks, str(self.work), timeout=10), encoding="utf-8")
        proc = subprocess.run([sys.executable, str(script), str(evidence)],
                              cwd=self.work, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(evidence.read_text(encoding="utf-8"))

    def test_bare_nonempty_path_passes(self):
        (self.work / "autoloop-复盘汇报.pptx").write_bytes(b"not-a-real-ppt")
        data = self.run_verify([{
            "id": "C1", "type": "file",
            "cmd": "autoloop-复盘汇报.pptx",
            "target": "文件存在且非空",
        }])
        check = data["checks"][0]
        self.assertEqual(check["status"], "pass")
        self.assertIn("bytes", check["stdout"])

    def test_bare_empty_path_fails_when_target_requires_nonempty(self):
        (self.work / "empty.txt").write_bytes(b"")
        data = self.run_verify([{
            "id": "C1", "type": "file", "cmd": "empty.txt",
            "target": "文件存在且非空",
        }])
        check = data["checks"][0]
        self.assertEqual(check["status"], "fail")
        self.assertEqual(check["observed"], "文件为空")

    def test_bare_missing_path_fails(self):
        data = self.run_verify([{
            "id": "C1", "type": "file", "cmd": "missing.pptx",
            "target": "文件存在且非空",
        }])
        self.assertEqual(data["checks"][0]["status"], "fail")
        self.assertEqual(data["checks"][0]["observed"], "不存在")

    def test_multiple_paths_all_exist_pass(self):
        (self.work / "a.txt").write_text("a", encoding="utf-8")
        (self.work / "b.txt").write_text("b", encoding="utf-8")
        data = self.run_verify([{
            "id": "C1", "type": "file", "cmd": "a.txt, b.txt",
            "target": "文件存在且非空",
        }])
        check = data["checks"][0]
        self.assertEqual(check["status"], "pass")
        self.assertIn("2 个文件都存在且非空", check["observed"])
        self.assertIn("a.txt: 存在", check["stdout"])
        self.assertIn("b.txt: 存在", check["stdout"])

    def test_multiple_paths_one_missing_fails(self):
        (self.work / "a.txt").write_text("a", encoding="utf-8")
        data = self.run_verify([{
            "id": "C1", "type": "file", "cmd": "a.txt; missing.txt",
            "target": "存在",
        }])
        check = data["checks"][0]
        self.assertEqual(check["status"], "fail")
        self.assertIn("1/2 个文件不存在", check["observed"])
        self.assertIn("missing.txt", check["observed"])

    def test_multiple_paths_one_empty_fails_when_nonempty_required(self):
        (self.work / "a.txt").write_text("a", encoding="utf-8")
        (self.work / "empty.txt").write_bytes(b"")
        data = self.run_verify([{
            "id": "C1", "type": "file", "cmd": "a.txt\nempty.txt",
            "target": "文件存在且非空",
        }])
        check = data["checks"][0]
        self.assertEqual(check["status"], "fail")
        self.assertIn("1/2 个文件为空", check["observed"])

    def test_file_command_form_still_runs_as_shell(self):
        (self.work / "out.txt").write_text("ok", encoding="utf-8")
        data = self.run_verify([{
            "id": "C1", "type": "file", "cmd": "test -f out.txt",
            "target": "存在",
        }])
        self.assertEqual(data["checks"][0]["status"], "pass")


if __name__ == "__main__":
    unittest.main()
