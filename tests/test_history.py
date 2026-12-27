"""时间轴两条必答项：近 N 天改过什么、上一个稳定点在哪。

这两件事的价值全在「答案对不对」上，所以测试造真 git 历史，不 mock git：
- 多路径聚簇：同一片连续改动要合成一簇，中间隔开的要分开
- 窗口：切 7/30 天结果要真的不同；仓库全史短于窗口时要说出来
- 空态：路径从没出现过，必须给出原因，不能只回一句"没有"
- 回滚点：tag 早于文件创建时不能冒充稳定点；也不能把 HEAD 当上一个版本
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from autoloop.factory import history

GIT_ENV = {
    "GIT_AUTHOR_NAME": "tester",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "tester",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(repo: Path, *args: str, date: str = "") -> str:
    env = dict(os.environ)
    env.update(GIT_ENV)
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", env=env)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout)
    return proc.stdout.strip()


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "app").mkdir()
        (self.repo / "other").mkdir()
        self.f1 = self.repo / "app" / "core.py"
        self.f2 = self.repo / "app" / "web.py"
        self.other = self.repo / "other" / "x.py"

    def tearDown(self):
        self.tmp.cleanup()

    def _commit(self, text: str, date: str, files: dict[str, str]) -> None:
        for rel, body in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", text, date=date)

    def _seed(self) -> None:
        # 三簇：同一批文件连着改两天、隔了很远又改一次、另一次只碰别的文件
        self._commit("0.1.0 起头", "2026-01-01T10:00:00+08:00",
                     {"app/core.py": "a=1\n", "app/web.py": "b=1\n"})
        self._commit("0.1.1 改 core", "2026-01-01T12:00:00+08:00",
                     {"app/core.py": "a=2\n"})
        self._commit("0.1.2 再改 core", "2026-01-02T09:00:00+08:00",
                     {"app/core.py": "a=3\n", "app/web.py": "b=2\n"})
        self._commit("0.2.0 修 web", "2026-03-01T10:00:00+08:00",
                     {"app/web.py": "b=3\n"})
        self._commit("0.2.1 只动别的目录", "2026-03-02T10:00:00+08:00",
                     {"other/x.py": "x=1\n"})

    def test_clusters_group_by_time_and_files(self):
        self._seed()
        got = history.file_history(self.repo, ["app/core.py", "app/web.py"], window="all")
        self.assertTrue(got["ok"])
        self.assertEqual(got["count"], 4)          # 只碰 other/ 的那次不该算进来
        # 1 月 1-2 日的三次连成簇，3 月 1 日单独一簇
        self.assertEqual(got["cluster_count"], 2)
        self.assertEqual(max(c["count"] for c in got["clusters"]), 3)

    def test_window_really_narrows(self):
        self._seed()
        wide = history.file_history(self.repo, ["app/core.py"], window="all")
        narrow = history.file_history(self.repo, ["app/core.py"], window="7")
        self.assertEqual(wide["count"], 3)
        self.assertEqual(narrow["count"], 0)       # 全是几个月前的提交
        self.assertTrue(narrow["empty_reason"])

    def test_empty_state_explains_why(self):
        self._seed()
        got = history.file_history(self.repo, ["app/never_there.py"], window="30")
        self.assertFalse(got["commits"])
        self.assertIn("没有", got["summary"])
        self.assertIn("路径写错", got["empty_reason"])

    def test_window_wider_than_repo_history_is_stated(self):
        self._commit("0.1.0 起头", "", {"app/core.py": "a=1\n"})   # 用当前时间提交
        got = history.file_history(self.repo, ["app/core.py"], window="30")
        self.assertIn("全部历史都在这个窗口内", got["summary"])

    def test_rollback_skips_head(self):
        self._seed()
        got = history.rollback_point(self.repo, ["app/core.py"])
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(got["point"]["sha"], head)
        self.assertEqual(got["kind"], "commit-message")
        # 回滚点是仓库级的上一个版本（HEAD 是 0.2.1），不是「这个文件上次改动的版本」
        self.assertEqual(got["point"]["version"], "0.2.0")
        self.assertIn("0.2.0", got["summary"])

    def test_rollback_prefers_tag_covering_the_files(self):
        self._seed()
        git(self.repo, "tag", "v0.9.9")
        got = history.rollback_point(self.repo, ["app/core.py"])
        self.assertEqual(got["kind"], "tag")
        self.assertEqual(got["point"]["name"], "v0.9.9")
        self.assertEqual(got["absent_in_point"], [])

    def test_rollback_flags_tag_that_predates_the_files(self):
        # 只有 app/core.py 的最早提交打了 tag，之后才加 app/web.py
        self._commit("0.1.0 起头", "2026-01-01T10:00:00+08:00", {"app/core.py": "a=1\n"})
        git(self.repo, "tag", "v0.1.0")
        self._commit("0.2.0 加 web", "2026-02-01T10:00:00+08:00", {"app/web.py": "b=1\n"})
        got = history.rollback_point(self.repo, ["app/core.py", "app/web.py"])
        # 唯一 tag 不含 web.py，不能当这两个文件的回滚点
        self.assertNotEqual(got["kind"], "tag")
        self.assertIn("app/web.py", got["absent_in_point"])
        self.assertIn("还不存在", got["summary"])

    def test_ghost_path_is_reported(self):
        self._seed()
        got = history.rollback_point(self.repo, ["app/never_there.py"])
        self.assertEqual(got["ghost_paths"], ["app/never_there.py"])
        self.assertIn("在 HEAD 里不存在", got["summary"])

    def test_render_starts_with_judgement_line(self):
        self._seed()
        hist = history.file_history(self.repo, ["app/core.py"], window="all")
        roll = history.rollback_point(self.repo, ["app/core.py"])
        text = history.render_text(hist, roll)
        first = text.splitlines()[0]
        self.assertIn("次提交", first)
        self.assertNotIn("- ", first)


if __name__ == "__main__":
    unittest.main()
