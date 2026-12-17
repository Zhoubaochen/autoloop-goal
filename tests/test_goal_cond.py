"""通过条件/达线状态用 code，不再拿中文文案当数据。"""

import unittest

from autoloop.goal_v3 import cond


class CondCodeTest(unittest.TestCase):
    def test_codes_roundtrip(self):
        for value, expected in [("exit0", "exit0"), ("退出码 0", "exit0"),
                                ("nonempty", "nonempty"), ("非空", "nonempty"),
                                ("exists", "exists"), ("存在即可", "exists")]:
            self.assertEqual(cond.code(value), expected, value)

    def test_metric_target_untouched(self):
        self.assertEqual(cond.code("<= 9"), "<= 9")
        self.assertEqual(cond.code(""), "")

    def test_is_nonempty(self):
        for value in ["nonempty", "非空", "不为空", "文件存在且非空", ">0", "> 0"]:
            self.assertTrue(cond.is_nonempty(value), value)
        for value in ["exists", "存在即可", "<= 9", ""]:
            self.assertFalse(cond.is_nonempty(value), value)


class GapStateTest(unittest.TestCase):
    def test_gap_state_uses_code(self):
        from autoloop.goal_v3.okr import _gap_state

        self.assertEqual(_gap_state(None, (">=", 200)), "none")
        self.assertEqual(_gap_state(200, (">=", 200)), "met")
        self.assertEqual(_gap_state(199, (">=", 200)), "gap")
        self.assertEqual(_gap_state(5, ("", 0)), "none")


if __name__ == "__main__":
    unittest.main()
