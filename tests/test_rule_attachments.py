"""规则附件：上传落到工作目录、列表、删除、越权与坏输入都不许 500。

口径（和代码同一套）：
  有工作目录 -> cwd/attachments
  没有       -> <home>/rule-files/<安全化规则名>-<hash>
  文件名一律按「只有文件名」处理，不许带路径穿越。
"""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path


def _write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class RuleAttachmentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        _write(self.home / "rules.json", {"rules": [
            {"name": "日报", "when": {"cron": "0 9 * * *"}, "to": "agent",
             "prompt": "写日报", "visibility": "public", "cwd": str(self.work)},
            {"name": "no-cwd", "when": {"cron": "0 9 * * *"}, "to": "agent",
             "prompt": "随便", "visibility": "public"},
        ]})
        _write(self.home / "config.json", {
            "agents": {"fake": {"use": "icode",
                                "binary": [sys.executable, "-c", "print(1)"],
                                "timeout": 30}},
            "channels": {}, "notify": [],
            "hub": {"host": "127.0.0.1", "port": 4188},
        })
        self.old_home = os.environ.get("AGENT_AUTOLOOP_HOME")
        os.environ["AGENT_AUTOLOOP_HOME"] = str(self.home)

        from autoloop.config import Config
        from autoloop.kernel import Kernel
        from autoloop.store import Store
        from autoloop.sources.http import HttpSource
        from autoloop.webapp import create_app
        self.config = Config.load(self.home / "config.json")
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.kernel.reload_rules()
        self.source = HttpSource(self.kernel, self.config, {})
        self.app = create_app(self.source)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        try:
            self.kernel.stop()
        except Exception:
            pass
        if self.old_home is None:
            os.environ.pop("AGENT_AUTOLOOP_HOME", None)
        else:
            os.environ["AGENT_AUTOLOOP_HOME"] = self.old_home

    def _upload(self, name, files, cwd=""):
        data = {"cwd": cwd, "files": [(io.BytesIO(body), fname) for fname, body in files]}
        return self.client.post(f"/api/rules/{name}/attachments",
                                data=data, content_type="multipart/form-data")

    def test_upload_lands_in_cwd_attachments(self):
        r = self._upload("日报", [("data.csv", b"a,b\n1,2\n")])
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertEqual(body["saved"], ["data.csv"])
        target = self.work / "attachments" / "data.csv"
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_text(encoding="utf-8"), "a,b\n1,2\n")
        # 目录定下来就写进规则，改工作目录也不会失联
        rules = json.loads((self.home / "rules.json").read_text(encoding="utf-8"))
        row = next(x for x in rules["rules"] if x["name"] == "日报")
        self.assertEqual(row["attachDir"], body["dir"])

    def test_list_and_delete(self):
        self._upload("日报", [("a.txt", b"hello")])
        d = self.client.get("/api/rules/日报/attachments").get_json()
        self.assertEqual([x["name"] for x in d["attachments"]], ["a.txt"])
        r = self.client.post("/api/rules/日报/attachments/delete",
                             json={"name": "a.txt"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["attachments"], [])
        self.assertFalse((self.work / "attachments" / "a.txt").exists())
        again = self.client.post("/api/rules/日报/attachments/delete",
                                 json={"name": "a.txt"})
        self.assertEqual(again.status_code, 404)

    def test_no_cwd_goes_to_home_rule_files(self):
        r = self._upload("no-cwd", [("x.md", b"# hi")])
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        folder = Path(r.get_json()["dir"])
        self.assertTrue(str(folder).startswith(str(self.home / "rule-files")))
        self.assertTrue((folder / "x.md").is_file())

    def test_path_traversal_is_neutralised(self):
        r = self._upload("日报", [("../../evil.txt", b"pwn")])
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["saved"], ["evil.txt"])
        self.assertTrue((self.work / "attachments" / "evil.txt").is_file())
        # 别处不能凭空多出文件
        self.assertFalse((self.tmp / "evil.txt").exists())

    def test_bad_cwd_is_400_not_500(self):
        r = self._upload("日报", [("a.txt", b"x")], cwd=str(self.tmp / "missing"))
        self.assertEqual(r.status_code, 400)
        self.assertIn("工作目录不存在", r.get_json()["error"])

    def test_non_rule_name_still_works_for_new_task(self):
        r = self._upload("还没保存的任务", [("a.txt", b"x")])
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue((Path(r.get_json()["dir"]) / "a.txt").is_file())

    def test_empty_upload_is_400(self):
        r = self.client.post("/api/rules/日报/attachments", data={"cwd": ""},
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)

    def test_chinese_filename_and_cjk_name(self):
        r = self._upload("日报", [("销售额.xlsx", b"x")])
        self.assertEqual(r.status_code, 200)
        self.assertTrue((self.work / "attachments" / "销售额.xlsx").is_file())

    def test_download_and_missing(self):
        self._upload("日报", [("r.txt", b"report")])
        ok = self.client.get("/api/rules/日报/attachments/r.txt")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_data(), b"report")
        miss = self.client.get("/api/rules/日报/attachments/nope.txt")
        self.assertEqual(miss.status_code, 404)

    def test_prompt_carries_attachment_facts(self):
        self._upload("日报", [("data.csv", b"x")])
        self.kernel.reload_rules()
        from autoloop.automation import build_automation_prompt
        rule = self.kernel.rules["日报"]
        from autoloop.kernel import _attachments_note
        note = _attachments_note(rule)
        self.assertIn("data.csv", note)
        text = build_automation_prompt("写日报", str(self.work), attachments_note=note)
        self.assertIn("data.csv", text)
        self.assertIn("附件", text)


if __name__ == "__main__":
    unittest.main()
