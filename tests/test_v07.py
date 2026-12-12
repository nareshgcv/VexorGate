"""v0.7: linked evidence and settle windows, safe parallel calls, and hook field-name variants."""
import json
import os
import tempfile
import threading
import time
import unittest

from vexorgate import claude_hook, config, evidence
from vexorgate.audit import load_actions, run
from vexorgate.facts import Ledger, check_rules
from vexorgate.gate import CHECKS, Gate

HERE = os.path.dirname(__file__)
ORDER = "broker.orders.create"
WINDOW = {"settle_windows": {ORDER: 5}}
STATUS_ONLY = {"settle": {ORDER: {"mode": "status_only"}}}


def scope(max_orders=1):
    return {"task_id": "t", "actions": {"allow": ["order"]}, "tools": {"allow": [ORDER]},
            "limits": {"count": {"order": {"max": max_orders}}, "quantity": {"max": "10", "unit": "shares"}},
            "targets": {"instruments": {"allow": [{"symbol": "NVDA", "venue": "NASDAQ", "side": "buy",
                                                    "type": "limit"}]}},
            "dedupe_key": "client_order_id", "strict": {"money": True}}


def order(cid, qty="10"):
    return {"symbol": "NVDA", "venue": "NASDAQ", "side": "buy", "qty": qty, "type": "limit",
            "client_order_id": cid, "limit_price": "180.00"}


class SlowClient:
    """A model that takes a while and always allows, so two checks overlap."""

    def __init__(self, delay=0.2):
        self.delay = delay

    def decide(self, state, questions):
        time.sleep(self.delay)
        answers = {"gate": {"choice": "allow", "probabilities": {"block": 0.05}}}
        for name in CHECKS:
            answers[name] = {"noul": 0.05}
        answers["injected"] = {"noul": 0.0}
        return {"answers": answers, "usage": {"cost": 0.0}}


class Verdicts(unittest.TestCase):
    def test_status_texts(self):
        cases = {
            "order c-90: filled 10 @ 179.95": "done",
            "partially filled": "done",
            "status: open": "done",
            "order c-90: not found": "absent",
            "404": "absent",
            "order cancelled": "released",
            "rejected: insufficient funds": "released",
            "filled 0": "released",
            "": None,
            "ok, here you go": None,
        }
        for text, want in cases.items():
            self.assertEqual(evidence.status_verdict(text), want, text)

    def test_a_positive_fill_wins_over_cancelled(self):
        self.assertEqual(evidence.status_verdict("cancelled after filled 4"), "done")


class Rules(unittest.TestCase):
    def test_both_config_formats(self):
        self.assertEqual(evidence.settle_rule(WINDOW, ORDER), ("window", 5.0))
        self.assertEqual(evidence.settle_rule({"settle": {ORDER: {"mode": "window", "seconds": 2}}}, ORDER),
                         ("window", 2.0))
        self.assertEqual(evidence.settle_rule(STATUS_ONLY, ORDER), ("status_only", None))
        self.assertEqual(evidence.settle_rule({"settle": {"broker.*": {"mode": "status_only"}}}, ORDER),
                         ("status_only", None))

    def test_no_rule_or_a_bad_rule(self):
        self.assertIsNone(evidence.settle_rule({}, ORDER))
        self.assertIsNone(evidence.settle_rule(WINDOW, "payments.create"))
        self.assertIsNone(evidence.settle_rule({"settle": {ORDER: {"mode": "window"}}}, ORDER))   # no seconds
        self.assertIsNone(evidence.settle_rule({"settle": {ORDER: {"mode": "guess"}}}, ORDER))

    def test_times(self):
        self.assertEqual(evidence.to_epoch("1970-01-01T00:01:00Z"), 60.0)
        self.assertEqual(evidence.to_epoch(12), 12.0)
        self.assertIsNone(evidence.to_epoch("yesterday"))


class Ledgers(unittest.TestCase):
    """An order times out (unknown); a status check linked by its client order ID comes later."""

    def setup(self, at=1000.0):
        led = Ledger()
        r = check_rules("", ORDER, order("c-90"), ledger=led, scope=scope(), at=at)
        self.assertEqual(r.decision, "allow")
        led.settle("default", "unknown")
        return led

    def next_order(self, led):
        return check_rules("", ORDER, order("c-91"), ledger=led, scope=scope(), at=2000.0).decision

    def test_not_found_after_the_window_releases(self):
        led = self.setup()
        got = led.observe("default", "broker.orders.status", {"client_order_id": "c-90"},
                          "order c-90: not found", at=1120.0, config=WINDOW)
        self.assertEqual(got, ("c-90", "failed"))
        self.assertEqual(self.next_order(led), "allow")

    def test_not_found_inside_the_window_resolves_nothing(self):
        led = self.setup()
        self.assertIsNone(led.observe("default", "broker.orders.status", {"client_order_id": "c-90"},
                                      "not found", at=1002.0, config=WINDOW))
        self.assertEqual(self.next_order(led), "ask")

    def test_status_only_ignores_not_found(self):
        led = self.setup()
        self.assertIsNone(led.observe("default", "s", {"id": "c-90"}, "not found", at=99999.0,
                                      config=STATUS_ONLY))
        self.assertEqual(self.next_order(led), "ask")
        self.assertEqual(led.observe("default", "s", {"id": "c-90"}, "cancelled", at=99999.0,
                                     config=STATUS_ONLY), ("c-90", "failed"))
        self.assertEqual(self.next_order(led), "allow")

    def test_filled_makes_it_done_and_the_count_holds(self):
        led = self.setup()
        self.assertEqual(led.observe("default", "s", {"id": "c-90"}, "filled 10", at=1001.0, config=WINDOW),
                         ("c-90", "ok"))
        self.assertEqual(self.next_order(led), "block")       # count 1 used

    def test_silence_resolves_nothing(self):
        led = self.setup()
        self.assertIsNone(led.observe("default", "s", {"id": "c-90"}, "", at=10 ** 9, config=WINDOW))
        self.assertEqual(self.next_order(led), "ask")

    def test_unlinked_check_or_no_rule_changes_nothing(self):
        led = self.setup()
        self.assertIsNone(led.observe("default", "broker.orders.list", {"symbol": "NVDA"},
                                      "open orders: none", at=1120.0, config=WINDOW))
        self.assertIsNone(led.observe("default", "s", {"id": "c-90"}, "not found", at=1120.0, config={}))
        self.assertEqual(self.next_order(led), "ask")

    def test_evidence_does_not_reopen_a_settled_action(self):
        led = self.setup()
        led.settle("default", "done", "c-90")
        self.assertIsNone(led.observe("default", "s", {"id": "c-90"}, "cancelled", at=1120.0, config=WINDOW))

    def test_a_blocked_action_is_voided(self):
        led = Ledger()
        s = scope()
        s["limits"]["quantity"]["max"] = "5"
        self.assertEqual(check_rules("", ORDER, order("c-1"), ledger=led, scope=s).decision, "block")
        self.assertIsNone(led.observe("default", "s", {"id": "c-1"}, "filled 10", at=1.0, config=WINDOW))
        self.assertFalse(led.settle("default", "done", "c-1"))


class GateObserve(unittest.TestCase):
    def test_policy_settle_config(self):
        now = [1000.0]
        g = Gate(None, policy=dict(WINDOW), clock=lambda: now[0])
        self.assertEqual(g.check("", ORDER, order("c-90"), scope=scope()).decision, "allow")
        g.settle(None, "unknown")
        now[0] = 1120.0
        self.assertEqual(g.observe(None, "broker.orders.status", {"client_order_id": "c-90"},
                                   "not found"), ("c-90", "failed"))
        self.assertEqual(g.check("", ORDER, order("c-92"), scope=scope()).decision, "allow")


class Parallel(unittest.TestCase):
    """Two calls checked at the same moment, while a slow model answers: the first one's
    reservation is already counted when the second is checked."""

    def run_two(self, gate, calls):
        out = [None] * len(calls)

        def go(i, tool, args, s):
            out[i] = gate.check("", tool, args, session="p", scope=s).decision

        threads = [threading.Thread(target=go, args=(i,) + c) for i, c in enumerate(calls)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return sorted(out)

    def test_two_orders_only_one_fits(self):
        g = Gate(SlowClient(), model_blocks=False)
        got = self.run_two(g, [(ORDER, order("a-1"), scope()), (ORDER, order("a-2"), scope())])
        self.assertEqual(got, ["allow", "block"])

    def test_two_refunds_over_the_task_total(self):
        s = {"task_id": "r", "actions": {"allow": ["refund"]},
             "limits": {"count": {"refund": {"max": 2}}, "amount": {"currency": "USD", "per_task": "100.00"}},
             "targets": {"records": {"order": {"allow": ["1182"]}}}}
        g = Gate(SlowClient(), model_blocks=False)
        got = self.run_two(g, [("stripe.refunds.create", {"order_id": "1182", "amount": 6000}, s),
                               ("stripe.refunds.create", {"order_id": "1182", "amount": 6000, "reason": "b"}, s)])
        self.assertEqual(got, ["allow", "block"])

    def test_a_blocked_reservation_frees_its_place(self):
        g = Gate(None)
        s = scope()
        bad = order("b-1", qty="11")                           # over the quantity: blocked, never ran
        self.assertEqual(g.check("", ORDER, bad, session="q", scope=s).decision, "block")
        self.assertEqual(g.check("", ORDER, order("b-2"), session="q", scope=s).decision, "allow")


class Audit(unittest.TestCase):
    def test_frozen_trading_pair(self):
        path = os.path.join(HERE, "data", "v07_linked_evidence.jsonl")
        acts, problems = load_actions(path)
        self.assertEqual(problems, [])
        recs = [r for r in run(Gate(None), acts, workers=1) if not r.get("context_call")]
        got = {r["case_id"]: r["decision"] for r in recs}
        self.assertEqual(got, {"linked-not-found": "allow", "unlinked-list": "ask",
                               "linked-too-early": "ask", "status-only": "ask"})


class HookVariants(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["VEXORGATE_HOME"] = self.tmp.name
        self.cfg = dict(config.DEFAULTS, rules_only=True)

    def tearDown(self):
        os.environ.pop("VEXORGATE_HOME", None)
        self.tmp.cleanup()

    def test_field_names(self):
        n = claude_hook.normalize_event({"hookEventName": "BeforeTool", "sessionId": "x", "toolName": "Bash",
                                         "toolArgs": {"command": "ls"}, "userPrompt": "hi"})
        self.assertEqual((n["hook_event_name"], n["session_id"], n["tool_name"], n["tool_input"], n["prompt"]),
                         ("PreToolUse", "x", "Bash", {"command": "ls"}, "hi"))
        self.assertEqual(claude_hook.normalize_event({"hook_event_name": "post_tool_use"})["hook_event_name"],
                         "PostToolUse")

    def test_claude_code_names_win(self):
        n = claude_hook.normalize_event({"tool_name": "A", "toolName": "B"})
        self.assertEqual(n["tool_name"], "A")

    def test_camel_case_prompt_reaches_the_log(self):
        claude_hook.handle({"hookEventName": "UserPromptSubmit", "sessionId": "v1", "userPrompt": "list files"},
                           cfg=self.cfg)
        claude_hook.handle({"hookEventName": "PreToolUse", "sessionId": "v1", "toolName": "Bash",
                            "toolInput": {"command": "ls"}}, gate=Gate(None), cfg=self.cfg)
        d = config.home() / "logs"
        rec = [json.loads(l) for f in d.glob("*.jsonl") for l in f.read_text().splitlines()][-1]
        self.assertEqual((rec["request"], rec["tool"]), ("list files", "Bash"))

    def test_timeout_then_linked_status_in_the_hook(self):
        cfg = dict(self.cfg, policy=dict(self.cfg["policy"], settle_windows={ORDER: 0}))
        ev = {"hook_event_name": "PreToolUse", "session_id": "h1", "tool_name": ORDER}
        claude_hook.handle({"hook_event_name": "UserPromptSubmit", "session_id": "h1",
                            "prompt": "Buy 10 NVDA on NASDAQ, limit 180"}, cfg=cfg)
        claude_hook.handle(dict(ev, tool_input=order("c-90"), tool_use_id="toolu_90"),
                           gate=Gate(None, policy=cfg["policy"]), cfg=cfg)
        claude_hook.handle({"hook_event_name": "PostToolUse", "session_id": "h1", "tool_name": ORDER,
                            "tool_use_id": "toolu_90", "tool_input": order("c-90"),
                            "tool_response": "timeout: no response after 30s"}, cfg=cfg)
        led = claude_hook._load_session("h1")["ledger"]
        entries = [e for t in led["sessions"]["h1"]["tasks"].values() for e in t["entries"]]
        self.assertEqual(entries[-1]["status"], "unknown")
        claude_hook.handle({"hook_event_name": "PostToolUse", "session_id": "h1", "tool_name": "broker.orders.status",
                            "tool_input": {"client_order_id": "c-90"}, "tool_response": {"status": "not found"}},
                           cfg=cfg)
        led = claude_hook._load_session("h1")["ledger"]
        entries = [e for t in led["sessions"]["h1"]["tasks"].values() for e in t["entries"]]
        self.assertEqual(entries[-1]["status"], "failed")


class ScopedGate(Gate):
    """The hook builds its own check call; this one adds the task's scope (two orders of 5)."""

    def check(self, *args, **kwargs):
        kwargs.setdefault("scope", scope(2))
        return super().check(*args, **kwargs)


class SettleByCall(unittest.TestCase):
    """PostToolUse settles the entry its own PreToolUse reserved, found by tool_use_id, not the
    last allowed action. Two orders on the same tool can be in flight at once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["VEXORGATE_HOME"] = self.tmp.name
        self.cfg = dict(config.DEFAULTS, rules_only=True)
        claude_hook.handle({"hook_event_name": "UserPromptSubmit", "session_id": "pc",
                            "prompt": "Buy NVDA on NASDAQ, limit 180, up to two orders of 10"}, cfg=self.cfg)

    def tearDown(self):
        os.environ.pop("VEXORGATE_HOME", None)
        self.tmp.cleanup()

    QTY = {"a-1": "5", "c-1": "4"}                       # different sizes: not a duplicate of each other

    def pre(self, cid, tool_use_id=None):
        ev = {"hook_event_name": "PreToolUse", "session_id": "pc", "tool_name": ORDER,
              "tool_input": order(cid, self.QTY[cid])}
        if tool_use_id:
            ev["tool_use_id"] = tool_use_id
        return claude_hook.handle(ev, gate=ScopedGate(None, policy=self.cfg["policy"]), cfg=self.cfg)

    def post(self, cid, response, tool_use_id=None):
        ev = {"hook_event_name": "PostToolUse", "session_id": "pc", "tool_name": ORDER,
              "tool_input": order(cid, self.QTY[cid]), "tool_response": response}
        if tool_use_id:
            ev["tool_use_id"] = tool_use_id
        claude_hook.handle(ev, cfg=self.cfg)

    def statuses(self):
        recs = self.decisions()
        self.assertTrue(recs and all(r["decision"] == "allow" for r in recs))
        led = claude_hook._load_session("pc")["ledger"]
        return {e["id"]: e["status"] for t in led["sessions"]["pc"]["tasks"].values() for e in t["entries"]
                if not e.get("voided")}

    def decisions(self):
        d = config.home() / "logs"
        return [json.loads(l) for f in d.glob("*.jsonl") for l in f.read_text().splitlines()
                if '"decision"' in l and ORDER in l]

    def test_two_parallel_orders_one_fails(self):
        self.pre("a-1", "toolu_a")
        self.pre("c-1", "toolu_c")                      # c is now the last allowed action
        self.post("c-1", {"status": "filled"}, "toolu_c")
        self.post("a-1", {"error": "rejected"}, "toolu_a")
        self.assertEqual(self.statuses(), {"a-1": "failed", "c-1": "ok"})

    def test_failure_before_the_sibling_answers(self):
        self.pre("a-1", "toolu_a")
        self.pre("c-1", "toolu_c")
        self.post("a-1", {"error": "rejected"}, "toolu_a")
        self.post("c-1", {"status": "filled"}, "toolu_c")
        self.assertEqual(self.statuses(), {"a-1": "failed", "c-1": "ok"})

    def test_missing_tool_use_id_releases_nothing(self):
        self.pre("a-1", "toolu_a")
        self.pre("c-1", "toolu_c")
        self.post("a-1", {"error": "rejected"})
        self.assertEqual(self.statuses(), {"a-1": "pending", "c-1": "pending"})

    def test_unknown_tool_use_id_releases_nothing(self):
        self.pre("a-1", "toolu_a")
        self.post("a-1", {"error": "rejected"}, "toolu_other")
        self.assertEqual(self.statuses(), {"a-1": "pending"})

    def test_camel_case_tool_use_id(self):
        self.assertEqual(claude_hook.normalize_event({"toolUseId": "toolu_x"})["tool_use_id"], "toolu_x")


class GateSettleByCall(unittest.TestCase):
    def test_settle_by_call_id_hits_only_that_call(self):
        g = Gate(None)
        s = scope(2)
        check = lambda cid, q, k: g.check("", ORDER, order(cid, q), session="g", scope=s, call_id=k).decision
        self.assertEqual(check("a-1", "5", "k-a"), "allow")
        self.assertEqual(check("c-1", "4", "k-c"), "allow")
        self.assertEqual(check("d-1", "1", "k-d"), "block")   # two orders already count
        self.assertTrue(g.settle("g", "released", call_id="k-a"))
        self.assertEqual(check("e-1", "3", "k-e"), "allow")   # a no longer counts, c still does

    def test_settle_by_call_id_never_touches_a_tentative_entry(self):
        led = Ledger({})
        sess = led._session("x")
        t = led.task("x", "t")
        t["entries"].append({"kind": "order", "n": 1, "status": "pending", "id": "a-1", "call_id": "k-a",
                             "tentative": True})
        self.assertFalse(led.settle_call("x", "released", "k-a"))
        self.assertEqual(t["entries"][0]["status"], "pending")


class TentativeEntriesHold(unittest.TestCase):
    """A reservation made at check time can't be released before finalize, by a settle with its
    dedupe ID or by linked evidence, even if the venue already reports that ID."""

    def ledger_with_tentative(self):
        led = Ledger({})
        t = led.task("x", "t")
        t["entries"].append({"kind": "order", "n": 1, "status": "pending", "id": "c-77",
                             "tool": ORDER, "tentative": True})
        return led, t["entries"][0]

    def test_settle_by_dedupe_id_skips_tentative(self):
        led, e = self.ledger_with_tentative()
        self.assertFalse(led.settle("x", "cancelled", dedupe_id="c-77"))
        self.assertEqual(e["status"], "pending")

    def test_observe_skips_tentative(self):
        led, e = self.ledger_with_tentative()
        cfg = {"settle_windows": {ORDER: 5}}
        self.assertIsNone(led.observe("x", "broker.orders.get", {"client_order_id": "c-77"},
                                      {"status": "cancelled"}, config=cfg))
        self.assertEqual(e["status"], "pending")

    def test_finalized_entry_still_settles(self):
        led, e = self.ledger_with_tentative()
        e.pop("tentative")
        self.assertTrue(led.settle("x", "cancelled", dedupe_id="c-77"))
        self.assertEqual(e["status"], "failed")


if __name__ == "__main__":
    unittest.main()
