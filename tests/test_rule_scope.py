"""规则范围隔离：同一条事件只能进声明了它的规则。

文件变化是一个扫描线程扫所有规则目录的并集，但投递时必须按 when.dirs 分流；
HTTP 是单入口 /v1/events，靠 when.types / when.objects 分流。
"""

import unittest

from autoloop.config import Rule, When
from autoloop.protocol import Event


class FilewatchScopeTest(unittest.TestCase):
    def test_same_file_only_hits_its_own_rule(self):
        a = Rule(name="a", when=When(sources=["filewatch"], dirs=["/tmp/al-a"]),
                 to="", prompt="A")
        b = Rule(name="b", when=When(sources=["filewatch"], dirs=["/tmp/al-b"]),
                 to="", prompt="B")
        ev = Event(type="file.created", source="filewatch", object="/tmp/al-a/a.txt")
        self.assertTrue(a.matches_event(ev))
        self.assertFalse(b.matches_event(ev))

    def test_rule_without_dirs_does_not_trigger(self):
        legacy = Rule(name="legacy", when=When(sources=["filewatch"]),
                      to="", prompt="x")
        ev = Event(type="file.created", source="filewatch", object="/tmp/al-a/a.txt")
        # 0.6.26 起不再退回全局：没目录的文件规则一条文件事件都不接
        self.assertFalse(legacy.matches_event(ev))

    def test_sibling_prefix_is_not_inside(self):
        a = Rule(name="a", when=When(sources=["filewatch"], dirs=["/tmp/al"]),
                 to="", prompt="A")
        ev = Event(type="file.created", source="filewatch", object="/tmp/al2/x.txt")
        self.assertFalse(a.matches_event(ev))


class LegacyRuleMigrationTest(unittest.TestCase):
    def test_copy_and_enable_reject_empty_dirs(self):
        from autoloop.webapp import copy_rule_dict, filewatch_without_dirs
        bad = {"name": "bad", "when": {"sources": ["filewatch"]}, "prompt": "x"}
        self.assertTrue(filewatch_without_dirs(bad))
        with self.assertRaisesRegex(ValueError, "先编辑补上目录"):
            copy_rule_dict([bad], "bad", "copy")
        good = {"name": "good", "when": {"sources": ["filewatch"], "dirs": ["/x"]},
                "prompt": "x"}
        self.assertFalse(filewatch_without_dirs(good))
        self.assertEqual(copy_rule_dict([good], "good", "copy")["name"], "copy")


class HttpScopeTest(unittest.TestCase):
    def test_type_and_object_filter(self):
        ci = Rule(name="ci", when=When(sources=["http"], types=["ci.build.failed"],
                                       objects=["repo-1"]), to="", prompt="CI")
        deploy = Rule(name="deploy", when=When(sources=["http"], types=["deploy.*"],
                                               objects=["service-*"]), to="", prompt="D")
        ev = Event(type="ci.build.failed", source="http", object="repo-1")
        self.assertTrue(ci.matches_event(ev))
        self.assertFalse(deploy.matches_event(ev))
        ev2 = Event(type="deploy.started", source="http", object="service-api")
        self.assertFalse(ci.matches_event(ev2))
        self.assertTrue(deploy.matches_event(ev2))

    def test_no_filter_receives_everything(self):
        broad = Rule(name="broad", when=When(sources=["http"]), to="", prompt="X")
        ev = Event(type="anything", source="http", object="whatever")
        self.assertTrue(broad.matches_event(ev))


if __name__ == "__main__":
    unittest.main()
