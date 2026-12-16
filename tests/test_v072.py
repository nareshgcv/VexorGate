"""v0.7.2: a task file that can't be used is reported, a BOM is fine, and the scope's block text says
each thing once."""
import json
import os
import sys
import tempfile
import time
import unittest

from vexorgate.gate import Gate
from vexorgate.mcp_proxy import Proxy, _load_json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # the v0.7.1 proxy harness
from test_v071 import LINK, SERVER, TASK, ProxyTest, link, scope


def proxy(task_file, warns, events):
    return Proxy(Gate(None), SERVER, None, None, task_file=task_file, log=events.append, warn=warns.append)


class TaskFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "task.json")
        self.warns, self.events = [], []

    def write(self, data, encoding="utf-8", bump=0):
        with open(self.path, "w", encoding=encoding) as f:
            f.write(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False))
        if bump:
            os.utime(self.path, (time.time() + bump, time.time() + bump))

    def problems(self):
        return [e["problem"] for e in self.events if e.get("event") == "task_file_problem"]

    def test_a_missing_file_is_reported_once(self):
        p = proxy(self.path, self.warns, self.events)
        for _ in range(3):
            self.assertIsNone(p._file_task())
        self.assertEqual(len(self.warns), 1)
        self.assertIn("task file not found: " + self.path, self.warns[0])
        self.assertIn("no_task", self.warns[0])
        self.assertEqual(self.problems(), ["task file not found: " + self.path])

    def test_a_file_saved_with_a_bom_is_read(self):
        self.write(TASK, encoding="utf-8-sig")                   # Notepad's "UTF-8 with BOM"
        p = proxy(self.path, self.warns, self.events)
        self.assertEqual(p._file_task()["request"], TASK["request"])
        self.assertEqual(self.warns, [])

    def test_invalid_json_is_reported_and_a_fix_is_picked_up(self):
        self.write('{"request": "Send a payment link",')
        p = proxy(self.path, self.warns, self.events)
        self.assertIsNone(p._file_task())
        self.assertIn("task file is not valid JSON: " + self.path, self.warns[0])
        self.write(TASK, bump=5)
        self.assertEqual(p._file_task()["session"], "t1")
        self.assertEqual(len(self.warns), 1)                     # nothing more to report once it's fixed

    def test_a_file_without_request_or_scope_is_reported(self):
        self.write({"session": "s1"})
        p = proxy(self.path, self.warns, self.events)
        p._file_task()
        self.assertIn('task file has no "request" or "scope"', self.warns[0])
        self.write(["not", "an", "object"], bump=5)
        self.assertIsNone(p._file_task())
        self.assertIn("task file is not a JSON object", self.warns[1])

    def test_the_same_problem_again_after_a_fix_is_reported_again(self):
        p = proxy(self.path, self.warns, self.events)
        p._file_task()
        self.write(TASK)
        p._file_task()
        os.remove(self.path)
        p._file_task()
        self.assertEqual(len(self.warns), 2)


class TaskFileThroughTheProxy(ProxyTest):
    def test_reported_at_start_before_any_call(self):
        missing = os.path.join(tempfile.gettempdir(), "vexorgate-no-such-task.json")
        warns = []
        h = self.make(task_file=missing, warn=warns.append, mode="enforce")
        self.assertTrue(h.wait_for(lambda: warns))
        self.assertIn("task file not found", warns[0])
        h.call(LINK, link("k1"))
        self.assertIn("VexorGate has no task", h.reply()["result"]["content"][0]["text"])
        self.assertEqual(len(warns), 1)

    def test_a_bom_task_file_is_used(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8-sig") as f:
            json.dump(TASK, f, ensure_ascii=False)
        self.addCleanup(os.remove, f.name)
        warns = []
        h = self.make(task_file=f.name, warn=warns.append, mode="enforce")
        h.call(LINK, link("k1", amount="24000.00"))
        self.assertIn("VexorGate blocked this action: This task allows ₹2,400.00 per call",
                      h.reply()["result"]["content"][0]["text"])
        self.assertEqual(warns, [])


class FixedTask(unittest.TestCase):
    def test_bom_json_text_and_clear_errors(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8-sig") as f:
            json.dump(TASK, f, ensure_ascii=False)
        self.addCleanup(os.remove, f.name)
        self.assertEqual(_load_json(f.name)["session"], "t1")
        self.assertEqual(_load_json('{"request": "x"}'), {"request": "x"})
        with self.assertRaises(SystemExit) as e:
            _load_json("tsak.json")                               # a typo: neither a file nor JSON
        self.assertIn("neither a file that exists nor JSON text", str(e.exception))


class ScopeText(unittest.TestCase):
    def test_a_refund_under_a_pay_scope_says_it_once(self):
        v = Gate(None).check("Send a ₹2,400 payment link for order 7781", "shop.refunds.create",
                             {"order_id": "7781", "amount": "2400.00"}, scope=scope())
        self.assertEqual(v.decision, "block")
        self.assertEqual(v.gap.count("The agent wants to refund"), 1)
        self.assertIn("This task allows pay. The agent wants to refund.", v.gap)
        self.assertIn("it is strict on money.", v.gap)

    def test_strict_alone_still_names_the_action(self):
        s = scope()
        s["actions"] = {"allow": ["pay", "refund"]}               # refund allowed, but no count for it
        v = Gate(None).check("Send a ₹2,400 payment link for order 7781", "shop.refunds.create",
                             {"order_id": "7781", "amount": "2400.00"}, scope=s)
        self.assertIn("it is strict on money. The agent wants to refund.", v.gap)


if __name__ == "__main__":
    unittest.main()
