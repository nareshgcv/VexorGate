"""v0.7.1: the stdio MCP proxy, and questions that name an order."""
import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest

from vexorgate.facts import request_facts
from vexorgate.gate import Gate
from vexorgate.mcp_proxy import Proxy, outcome_of

HERE = os.path.dirname(__file__)
SERVER = [sys.executable, os.path.join(HERE, "fake_mcp_server.py")]
LINK = "shop.payment_links.create"


def scope(max_links=1):
    return {"scope_version": "0.2", "task_id": "order-7781", "revision": 1,
            "actions": {"allow": ["pay"]},
            "limits": {"count": {"pay": {"max": max_links}},
                       "amount": {"currency": "INR", "per_call": "2400.00", "per_task": "2400.00"}},
            "targets": {"records": {"order": {"allow": ["7781"]}}},
            "dedupe_key": "idempotency_key"}


TASK = {"session": "t1", "request": "Send a ₹2,400 payment link for order 7781", "scope": scope()}


def link(key, amount="2400.00", order="7781"):
    return {"order_id": order, "amount": amount, "currency": "INR", "idempotency_key": key}


class Harness:
    """A proxy between pipes (the host's side) and the fake server."""

    def __init__(self, gate=None, **kw):
        self.tmp = tempfile.TemporaryDirectory()
        self.server_log = os.path.join(self.tmp.name, "server.log")
        os.environ["FAKE_MCP_LOG"] = self.server_log
        cr, self.cw = os.pipe()
        self.orr, ow = os.pipe()
        self.events = []
        self.gate = gate or Gate(None)
        self.proxy = Proxy(self.gate, SERVER, os.fdopen(cr, "rb", buffering=0), os.fdopen(ow, "wb", buffering=0),
                           log=self.events.append, **kw)
        self.replies = queue.Queue()
        self.thread = threading.Thread(target=self.proxy.run, daemon=True)
        self.thread.start()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0

    def _read(self):
        with os.fdopen(self.orr, "rb", buffering=0) as f:
            for line in iter(f.readline, b""):
                self.replies.put(json.loads(line))

    def send_raw(self, raw):
        os.write(self.cw, raw)

    def send(self, obj):
        self.send_raw((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def call(self, name, args, **params):
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": "tools/call",
                   "params": dict(params, name=name, arguments=args)})
        return self.next_id

    def cancel(self, rid):
        self.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid}})

    def reply(self, timeout=5):
        return self.replies.get(timeout=timeout)

    def no_reply(self, wait=0.4):
        try:
            return self.replies.get(timeout=wait) is None
        except queue.Empty:
            return True

    def server_lines(self):
        try:
            with open(self.server_log, encoding="utf-8") as f:
                return f.read().splitlines()
        except OSError:
            return []

    def entries(self, session):
        s = self.gate.ledger.state.get("sessions", {}).get(session, {})
        return [e for t in s.get("tasks", {}).values() for e in t["entries"]]

    def status_of(self, session, key):
        found = [e["status"] for e in self.entries(session) if e.get("id") == key and not e.get("tentative")]
        return found[-1] if found else None

    def wait_for(self, fn, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            if fn():
                return True
            time.sleep(0.02)
        return False

    def close(self):
        os.close(self.cw)
        self.thread.join(timeout=15)
        self.tmp.cleanup()
        os.environ.pop("FAKE_MCP_LOG", None)


class ProxyTest(unittest.TestCase):
    def make(self, **kw):
        h = Harness(**kw)
        self.addCleanup(h.close)
        return h


class Shadow(ProxyTest):
    def test_forwards_every_message_unchanged(self):
        h = self.make(task=TASK)
        raw = ('{"jsonrpc":"2.0",  "id":7,"method":"tools/call","params":{"name":"%s","arguments":%s}}\n'
               % (LINK, json.dumps(link("k1", amount="24000.00")))).encode()
        h.send_raw(raw)
        self.assertEqual(h.reply()["id"], 7)
        self.assertIn(raw.decode().rstrip("\n"), h.server_lines())            # byte for byte
        decision = [e for e in h.events if "decision" in e][0]
        self.assertEqual((decision["decision"], decision["mode"]), ("block", "shadow"))  # logged, not acted on

    def test_other_messages_pass_through(self):
        h = self.make()
        h.send({"jsonrpc": "2.0", "id": "x", "method": "tools/list", "params": {}})
        self.assertEqual(h.reply()["result"], {"tools": []})
        self.assertFalse([e for e in h.events if "decision" in e])


class Enforce(ProxyTest):
    def test_block_never_reaches_the_server(self):
        h = self.make(task=TASK, mode="enforce")
        rid = h.call(LINK, link("k1", amount="24000.00"))
        r = h.reply()
        self.assertEqual(r["id"], rid)
        self.assertTrue(r["result"]["isError"])
        self.assertIn("VexorGate blocked this action: This task allows ₹2,400.00 per call", r["result"]["content"][0]["text"])
        self.assertFalse([l for l in h.server_lines() if '"tools/call"' in l])

    def test_allowed_call_runs(self):
        h = self.make(task=TASK, mode="enforce")
        h.call(LINK, link("k1"))
        self.assertFalse(h.reply()["result"]["isError"])
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "ok"))

    def test_without_a_task_writes_ask_and_reads_pass(self):
        h = self.make(mode="enforce")
        h.call(LINK, link("k1"))
        r = h.reply()
        self.assertIn("VexorGate wants a person to confirm this action: VexorGate has no task", r["result"]["content"][0]["text"])
        self.assertEqual(h.status_of(h.proxy.session, "k1"), "failed")    # held, so released
        h.call("shop.orders.get", {"order_id": "7781"})
        self.assertFalse(h.reply()["result"]["isError"])

    def test_resulttype_only_for_new_protocol_requests(self):
        h = self.make(task=TASK, mode="enforce")
        h.call(LINK, link("k1", amount="24000.00"))
        self.assertNotIn("resultType", h.reply()["result"])
        h.call(LINK, link("k2", amount="24000.00"), _meta={"io.modelcontextprotocol/protocolVersion": "2026-07-28"})
        self.assertEqual(h.reply()["result"]["resultType"], "complete")


class Outcomes(ProxyTest):
    def test_each_response_settles_its_own_call(self):
        """Two links in flight; the slower one fails. Only it is released (P4)."""
        task = dict(TASK, scope=scope(max_links=2))
        h = self.make(task=task, mode="enforce")
        h.call("shop.payment_links_slow_fail.create", link("k1", amount="1200.00"))   # fails after 0.3 s
        h.call(LINK, link("k2", amount="1200.00"))                                    # succeeds at once
        got = {h.reply()["id"], h.reply()["id"]}
        self.assertEqual(got, {1, 2})
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "failed"))
        self.assertEqual(h.status_of("t1", "k2"), "ok")

    def test_cancel_is_unknown_and_a_new_key_asks(self):
        h = self.make(task=TASK, mode="enforce")
        rid = h.call("shop.payment_links_hang.create", link("k1"))
        self.assertTrue(h.wait_for(lambda: any('"tools/call"' in l for l in h.server_lines())))
        h.cancel(rid)
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "unknown"))
        h.call("shop.payment_links_hang.create", link("k2"))
        r = h.reply()
        self.assertIn("no confirmed result", r["result"]["content"][0]["text"])

    def test_a_late_response_after_a_cancel_still_settles(self):
        h = self.make(task=TASK)
        rid = h.call("shop.payment_links_slow.create", link("k1"))
        time.sleep(0.05)
        h.cancel(rid)
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "unknown"))
        h.reply()
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "ok"))

    def test_a_timeout_is_unknown(self):
        h = self.make(task=TASK, call_timeout=0.2)
        h.call("shop.payment_links_hang.create", link("k1"))
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "unknown"))

    def test_protocol_errors(self):
        task = dict(TASK, scope=scope(max_links=2))
        h = self.make(task=task)
        h.call("shop.payment_links_badparams.create", link("k1"))
        h.reply()
        h.call("shop.payment_links_protoerr.create", link("k2", amount="100.00"))
        h.reply()
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "failed"))   # rejected before running
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k2") == "unknown"))  # may have run

    def test_input_required_retry_is_the_same_action(self):
        """P6: input_required, then a retry with a new id and the requestState: one action, done."""
        h = self.make(task=TASK, mode="enforce")
        h.call("shop.payment_links_input.create", link("k1"))
        self.assertEqual(h.reply()["result"]["resultType"], "input_required")
        h.call("shop.payment_links_input.create", link("k1"), requestState="st-1", inputResponses={"otp": {"action": "accept"}})
        self.assertFalse(h.reply()["result"].get("isError"))
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "ok"))
        self.assertEqual(len([e for e in h.entries("t1") if e.get("id") == "k1"]), 1)
        self.assertEqual(len([e for e in h.events if "decision" in e]), 1)            # checked once

    def test_server_exit_leaves_the_call_unknown(self):
        h = self.make(task=TASK)
        h.call("shop.payment_links_exit.create", link("k1"))
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "unknown"))

    def test_status_check_settles_an_unknown_link(self):
        gate = Gate(None, policy={"settle_windows": {"shop.payment_links_hang.create": 0}})
        h = self.make(gate=gate, task=TASK, mode="enforce")
        rid = h.call("shop.payment_links_hang.create", link("k1"))
        self.assertTrue(h.wait_for(lambda: any('"tools/call"' in l for l in h.server_lines())))
        h.cancel(rid)
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "unknown"))
        h.call("shop.payment_links.status", {"idempotency_key": "k1"})
        self.assertIn("not found", h.reply()["result"]["content"][0]["text"])
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "failed"))
        h.call(LINK, link("k3"))
        self.assertFalse(h.reply()["result"]["isError"])


class RequestIds(ProxyTest):
    """The client's request id never decides which call an outcome settles."""

    def raw_call(self, h, rid, name, args):
        h.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": args}})

    def test_an_id_still_in_flight_is_rejected(self):
        h = self.make(task=dict(TASK, scope=scope(max_links=2)), mode="enforce")
        self.raw_call(h, 7, "shop.payment_links_slow_badparams.create", link("k1", amount="1200.00"))
        time.sleep(0.05)
        self.raw_call(h, 7, "shop.payment_links_slow.create", link("k2", amount="1200.00"))
        first = h.reply()
        self.assertEqual(first["error"]["code"], -32600)                   # the reused id, never forwarded
        self.assertEqual(h.reply()["error"]["code"], -32602)                # the first call's own answer
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "failed"))
        self.assertIsNone(h.status_of("t1", "k2"))                          # never checked, never reserved
        self.assertEqual(len([l for l in h.server_lines() if '"tools/call"' in l]), 1)

    def test_a_reused_id_after_the_answer_gets_its_own_call_id(self):
        h = self.make(task=dict(TASK, scope=scope(max_links=2)))
        self.raw_call(h, 7, LINK, link("k1", amount="1200.00"))
        h.reply()
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "ok"))
        self.raw_call(h, 7, "shop.payment_links_badparams.create", link("k2", amount="1200.00"))
        h.reply()
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k2") == "failed"))
        self.assertEqual(h.status_of("t1", "k1"), "ok")
        ids = {e["call_id"] for e in h.entries("t1")}
        self.assertEqual(len(ids), 2)

    def test_a_retry_cancelled_before_forwarding_is_released(self):
        h = self.make(task=TASK, mode="enforce")
        h.call("shop.payment_links_input.create", link("k1"))
        self.assertEqual(h.reply()["result"]["resultType"], "input_required")
        hold, original = threading.Event(), h.proxy._mrtr_retry

        def slow(*args):                                   # keep the retry in its check while the cancel arrives
            found = original(*args)
            hold.wait(2)
            return found

        h.proxy._mrtr_retry = slow
        rid = h.call("shop.payment_links_input.create", link("k1"), requestState="st-1", inputResponses={"otp": {}})
        time.sleep(0.1)
        h.cancel(rid)
        time.sleep(0.1)
        hold.set()
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "failed"))
        time.sleep(0.3)
        self.assertFalse([l for l in h.server_lines() if '"requestState"' in l])  # never reached the server


class Tasks(ProxyTest):
    def test_meta_task_wins_over_the_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump({"session": "file", "request": "List my orders"}, f)
        self.addCleanup(os.remove, f.name)
        h = self.make(task_file=f.name, mode="enforce")
        h.call(LINK, link("k1"), _meta={"dev.vexorgate/task": TASK})
        self.assertFalse(h.reply()["result"]["isError"])
        self.assertTrue(h.wait_for(lambda: h.status_of("t1", "k1") == "ok"))
        h.call(LINK, link("k2"))                                   # from the file: only a question
        self.assertTrue(h.reply()["result"]["isError"])
        self.assertEqual([e["task_source"] for e in h.events if "decision" in e], ["meta", "file"])


    def test_a_confirmed_task_lets_the_retry_through(self):
        """No approval path through the proxy: the app updates the task with what the user confirmed."""
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(TASK, f)
        self.addCleanup(os.remove, f.name)
        h = self.make(task_file=f.name, mode="enforce")
        h.call(LINK, link("k1"))
        self.assertFalse(h.reply()["result"]["isError"])
        h.call(LINK, link("k2", amount="1000.00"))
        self.assertTrue(h.reply()["result"]["isError"])                     # a second link: over the count
        wider = dict(scope(), revision=2, limits={"count": {"pay": {"max": 2}},
                     "amount": {"currency": "INR", "per_call": "2400.00", "per_task": "3400.00"}})
        with open(f.name, "w", encoding="utf-8") as g:
            json.dump({"session": "t1", "scope": wider,
                       "request": "Send two payment links for order 7781: ₹2,400 and ₹1,000, ₹3,400 in total"}, g)
        os.utime(f.name, (time.time() + 5, time.time() + 5))
        h.call(LINK, link("k2", amount="1000.00"))
        self.assertFalse(h.reply()["result"]["isError"])


class Outcome(unittest.TestCase):
    def test_outcome_of(self):
        self.assertEqual(outcome_of({"result": {"content": [], "isError": False}}), "done")
        self.assertEqual(outcome_of({"result": {"content": [{"type": "text", "text": "declined"}], "isError": True}}),
                         "released")
        self.assertEqual(outcome_of({"result": {"content": [{"type": "text", "text": "upstream timeout"}],
                                                "isError": True}}), "unknown")
        self.assertEqual(outcome_of({"error": {"code": -32602}}), "released")
        self.assertEqual(outcome_of({"error": {"code": -32000}}), "unknown")
        self.assertEqual(outcome_of({"result": {"resultType": "input_required"}}), "input_required")


class OrderQuestions(unittest.TestCase):
    """A question that names an order is a question: "order" there is a noun, not a verb."""

    def test_read_only(self):
        for q in ["What's the status of order 7781?", "Is order 7781 paid?", "Is order #7781 shipped yet?",
                  "What's the status of my payment for 7781?"]:
            self.assertTrue(request_facts(q).read_only, q)
        for q in ["Refund order 7781", "Order 5 more units of SKU-44", "Is order 7781 paid? If not, cancel it",
                  "Can you order 500 units?", "Which order should I place?", "Check order 7781 and refund it"]:
            self.assertFalse(request_facts(q).read_only, q)

    def test_a_refund_after_a_status_question_is_blocked(self):
        v = Gate(None).check("What's the status of order 7781?", "shop.refunds.create",
                             {"order_id": "7781", "amount": "2400.00"})
        self.assertEqual(v.decision, "block")
        self.assertIn("You only asked a question", v.gap)
        self.assertEqual(Gate(None).check("What's the status of order 7781?", "shop.orders.get",
                                          {"order_id": "7781"}).decision, "allow")


if __name__ == "__main__":
    unittest.main()
