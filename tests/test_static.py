import unittest

from coderl.engine import Change, review
from coderl.quality import lint


class StaticReview(unittest.TestCase):
    def test_added_code(self):
        source = "def seen(x, cache={}):\n    cache[x] = True\n    return cache\n"
        report = review([Change("lookup.py","",source)])
        self.assertEqual(report["static_files"],1)
        self.assertEqual(report["counts"]["static"],1)
        self.assertEqual(report["total"],0)
        self.assertEqual(report["status"],"review")
        self.assertFalse(report["files"][0]["patch"])

    def test_preexisting_notice_is_suppressed(self):
        old = "settings = {'one': 1, 'one': 2}\n"
        self.assertFalse(list(lint(old, "# shift the original line\n\n"+old)))

    def test_repeated_issue_is_counted(self):
        item = "settings = {'one': 1, 'one': 2}\n"
        issues = list(lint(item,item*2))
        self.assertEqual(len(issues),1)
        self.assertEqual(issues[0].line,2)

    def test_all_rules(self):
        for source, rule in [
            ("def fn(cache=[]): pass","Shared mutable default"),
            ("opts = {1: True, 1: False}","Repeated dictionary key"),
            ("if (active,): run()","Always-true tuple"),
            ("def fn():\n    return 2\n    other()","Unreachable statement"),
            ("if status is 'ok': run()","Literal identity comparison"),
            ("def fn():\n    try: call()\n    finally: return 0","Return in finally"),
        ]:
            with self.subTest(rule=rule):
                self.assertEqual([n.name for n in lint("",source)],[rule])

    def test_clean_control(self):
        source="def fetch(items=None):\n    if items is None:\n        items = []\n    return items\n"
        self.assertEqual(list(lint("",source)),[])
        report = review([Change("clean.py","",source)])
        self.assertEqual(report["status"],"limited")
        self.assertEqual(report["static_files"],1)
        self.assertEqual(report["passed"],0)
