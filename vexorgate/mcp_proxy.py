"""MCP proxy for VexorGate (stdio).

Run it as the MCP server command, with the real server after "--":

    vexorgate mcp --task-file task.json -- python my_server.py

The agent host talks to the proxy as if it were the tool server. Every `tools/call` is checked with
VexorGate before it reaches the server; every other message passes through unchanged.

  shadow (default)  every call is forwarded; the decision is only logged
  enforce           ask, block and error are not forwarded: the agent gets a tool error
                    (`isError: true`) that says why, and the call is released

Each `tools/call` gets a call ID minted by the proxy (a counter, never the client's request id),
and its outcome settles that ID and nothing else (parallel calls can't settle each other). A
`tools/call` whose request id is still in use by another call is rejected with -32600:

  result, isError false                     done
  result, isError true                      released, or unknown if it reads as a timeout
  JSON-RPC error -32601 / -32602            released (the server rejected it before running it)
  any other JSON-RPC error                  unknown (a server fault can come after the side effect)
  result with resultType "input_required"   still reserved; the retry is the same action
  notifications/cancelled, a timeout,       unknown: the tool may have run. A response that still
  or the server going away                  arrives later settles it as done or released.
  held in enforce mode                      released (never forwarded)

Every result is also passed to `observe`, so a status check that names an unknown action's dedupe
ID can settle it under the settle rules in the policy.

The task (the user's request, and the scope when there is one) comes from the app, never from the
agent: the request's `_meta["dev.vexorgate/task"]`, a task file the app writes, or `--task`. With
no task, every call that isn't an ordinary read is answered ask.
"""
import argparse
import itertools
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

from . import config
from .audit import UNKNOWN_OUTCOME
from .claude_hook import log as write_log
from .gate import _is_read, describe_action, gate_from_config
from .redact import redact

META_TASK = "dev.vexorgate/task"
META_VERSION = "io.modelcontextprotocol/protocolVersion"
REJECTED_BEFORE_RUN = (-32601, -32602)       # method not found, invalid params
NO_TASK_GAP = ("VexorGate has no task for this call (no request from the app), so it can't compare the call "
               "with what the user asked.")


def _key(rid):
    """A JSON-RPC id as a dict key: 1 and "1" are different ids."""
    return json.dumps(rid, sort_keys=True)


def _canon(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def result_text(result):
    """The readable text of a tools/call result: its text content and structured content."""
    if not isinstance(result, dict):
        return "" if result is None else str(result)[:4000]
    parts = [str(c.get("text", "")) for c in result.get("content") or [] if isinstance(c, dict) and c.get("type") == "text"]
    if result.get("structuredContent") is not None:
        parts.append(_canon(result["structuredContent"]))
    return " ".join(p for p in parts if p)[:4000]


def outcome_of(msg):
    """done, released, unknown or input_required for a response to a tools/call."""
    if "error" in msg:
        err = msg.get("error") or {}
        code = err.get("code") if isinstance(err, dict) else None
        return "released" if code in REJECTED_BEFORE_RUN else "unknown"
    result = msg.get("result")
    if isinstance(result, dict):
        if result.get("resultType") == "input_required":
            return "input_required"
        if result.get("isError"):
            return "unknown" if UNKNOWN_OUTCOME.search(result_text(result)) else "released"
    return "done"


class Call:
    __slots__ = ("call_id", "session", "name", "args", "cancelled", "timer")

    def __init__(self, call_id, session, name, args):
        self.call_id, self.session, self.name, self.args = call_id, session, name, args
        self.cancelled, self.timer = False, None


class Proxy:
    """One proxy in front of one MCP server over stdio. `client_in` / `client_out` are the host's
    side (binary streams); `upstream` is the server's command line."""

    def __init__(self, gate, upstream, client_in, client_out, mode="shadow", task=None, task_file=None,
                 session=None, call_timeout=None, log=write_log, on_exit=None, warn=None):
        if mode not in ("shadow", "enforce"):
            raise ValueError("mode must be shadow or enforce")
        self.gate, self.upstream_cmd, self.mode = gate, list(upstream), mode
        self.client_in, self.client_out = client_in, client_out
        self.task, self.task_file = task or None, task_file
        self.session = session or f"mcp-{os.getpid()}"
        self.call_timeout = call_timeout
        self.log, self.on_exit = log, on_exit
        self.warn = warn or _warn
        self.run_id = uuid.uuid4().hex[:12]
        self._seq = itertools.count(1)   # call IDs come from here, never from the client's request id
        self.lock = threading.Lock()
        self.out_lock = threading.Lock()
        self.in_lock = threading.Lock()
        self.checking = set()        # ids being checked right now
        self.cancel_early = set()    # ids cancelled while being checked
        self.inflight = {}           # id -> Call, forwarded and waiting for a response
        self.mrtr = {}               # requestState -> Call, waiting for the retry of an input_required
        self.mrtr_args = {}          # (session, name, arguments) -> Call, the same for retries without requestState
        self._task_cache = (None, None)
        self._task_lock = threading.Lock()
        self._task_problem = None    # the last task-file problem reported, so each one is reported once
        self.proc = None
        self.threads = []

    # ---------------------------------------------------------------- task

    def _file_task(self):
        if not self.task_file:
            return None
        with self._task_lock:
            try:
                mtime = os.path.getmtime(self.task_file)
            except OSError:
                self._task_cache = (None, None)
                self._report_task_problem(f"task file not found: {self.task_file}")
                return None
            if self._task_cache[0] != mtime:
                data, problem = None, None
                try:
                    with open(self.task_file, encoding="utf-8-sig") as f:      # -sig: Notepad's BOM is fine
                        data = json.load(f)
                except OSError as e:
                    problem = f"task file can't be read: {self.task_file} ({e.strerror or e})"
                except (ValueError, UnicodeDecodeError) as e:
                    problem = f"task file is not valid JSON: {self.task_file} ({e})"
                if problem is None and not isinstance(data, dict):
                    problem, data = f"task file is not a JSON object: {self.task_file}", None
                elif problem is None and not (data.get("request") or data.get("scope")):
                    problem = f"task file has no \"request\" or \"scope\": {self.task_file}"
                self._task_cache = (mtime, data)
                self._report_task_problem(problem)
            return self._task_cache[1]

    def _report_task_problem(self, problem):
        """Say once, on stderr and in the log, when the task file can't be used, and again when it changes."""
        if problem == self._task_problem:
            return
        self._task_problem = problem
        if problem:
            self.warn(f"vexorgate mcp: warning: {problem}. Until it's fixed, calls have no task to be "
                      f"compared with, so every call that isn't a read is answered ask (no_task).")
            self._event(event="task_file_problem", problem=problem)

    def task_for(self, params):
        """(session, request, scope, source) for a call: the request's _meta first, then the task
        file, then the fixed task. Never from the call's arguments."""
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        for source, task in (("meta", meta.get(META_TASK)), ("file", self._file_task()), ("config", self.task)):
            if isinstance(task, dict) and (task.get("request") or task.get("scope")):
                return (str(task.get("session") or self.session), str(task.get("request") or ""),
                        task.get("scope"), source)
        return self.session, "", None, None

    # ---------------------------------------------------------------- io

    def _send_client(self, obj=None, raw=None):
        data = raw if raw is not None else (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        if not data.endswith(b"\n"):
            data += b"\n"
        with self.out_lock:
            self.client_out.write(data)
            self.client_out.flush()

    def _send_upstream(self, raw):
        if not raw.endswith(b"\n"):
            raw += b"\n"
        with self.in_lock:
            try:
                self.proc.stdin.write(raw)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass

    def _event(self, **rec):
        rec = dict(ts=datetime.now(timezone.utc).isoformat(timespec="seconds"), source="mcp", mode=self.mode, **rec)
        try:
            self.log(rec)
        except Exception:
            pass

    # ---------------------------------------------------------------- client -> server

    def handle_client_line(self, raw):
        try:
            msg = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            self._send_upstream(raw)
            return
        if isinstance(msg, list):                 # a JSON-RPC batch: every element on its own
            for m in msg:
                self.handle_client_line((json.dumps(m, ensure_ascii=False) + "\n").encode("utf-8"))
            return
        if not isinstance(msg, dict):
            self._send_upstream(raw)
            return
        method = msg.get("method")
        if method == "tools/call" and "id" in msg:
            key = _key(msg["id"])
            with self.lock:
                busy = key in self.checking or key in self.inflight
                if not busy:
                    self.checking.add(key)
            if busy:                               # the id still belongs to a call being checked or in flight
                self._event(event="rejected", request_id=msg["id"], why="request id still in use")
                self._send_client({"jsonrpc": "2.0", "id": msg["id"],
                                   "error": {"code": -32600, "message": "Invalid request: this id is still in use "
                                                                         "by another request"}})
                return
            t = threading.Thread(target=self._check_call, args=(raw, msg, key), daemon=True)
            t.start()
            self.threads.append(t)
            return
        if method == "notifications/cancelled":
            params = msg.get("params") or {}
            if "requestId" in params:
                self._cancelled(_key(params["requestId"]), params.get("reason"))
        self._send_upstream(raw)

    def _check_call(self, raw, msg, key):
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        name = str(params.get("name") or "")
        args = params.get("arguments") if params.get("arguments") is not None else {}
        session, request, scope, source = self.task_for(params)
        retry = self._mrtr_retry(params, session, name, args)
        if retry is not None:                      # the retry of an input_required call: the same action
            with self.lock:
                self.checking.discard(key)
                early = key in self.cancel_early
                self.cancel_early.discard(key)
                if not early:
                    self.inflight[key] = retry
            if early:                              # cancelled before forwarding: the action never ran
                self.gate.settle(retry.session, "released", call_id=retry.call_id)
                self._event(event="outcome", session=retry.session, tool=name, call_id=retry.call_id,
                            outcome="released", why="cancelled before forwarding")
                return
            self._event(event="retry", session=session, tool=name, call_id=retry.call_id)
            self._forward(raw, key, retry)
            return
        call = Call(f"{self.run_id}:stdio:{next(self._seq)}", session, name, args)
        v = self.gate.check(request, name, args, session=session, scope=scope, call_id=call.call_id)
        decision, reasons, gap = v.decision, list(v.reasons), v.gap
        if source is None and decision == "allow" and not _is_read(name, args):
            decision, reasons, gap = "ask", ["no_task"], NO_TASK_GAP
        hold = self.mode == "enforce" and decision in ("ask", "block", "error")
        with self.lock:
            self.checking.discard(key)
            early = key in self.cancel_early
            self.cancel_early.discard(key)
            if not hold and not early:
                self.inflight[key] = call
        rec = {"session": session, "tool": name, "call_id": call.call_id, "request_id": msg["id"], "task_source": source,
               "request": redact(request)[:300], "action": redact(describe_action(name, args))[:500],
               "decision": decision, "reasons": reasons, "latency_ms": round(v.latency_ms, 1), "cost": v.cost}
        if gap:
            rec["gap"] = gap
        if v.receipt:
            rec["receipt"] = v.receipt
        if v.notes:
            rec["notes"] = v.notes
        self._event(**rec)
        if hold or early:                          # never reaches the server
            self.gate.settle(session, "released", call_id=call.call_id)
            self._event(event="outcome", session=session, tool=name, call_id=call.call_id, outcome="released",
                        why="held" if hold else "cancelled before forwarding")
            if hold:
                self._send_client(self._held_response(msg, decision, gap, v.receipt, reasons))
            return
        self._forward(raw, key, call)

    def _forward(self, raw, key, call):
        if self.call_timeout:
            call.timer = threading.Timer(self.call_timeout, self._timed_out, args=(key, call))
            call.timer.daemon = True
            call.timer.start()
        self._send_upstream(raw)

    def _held_response(self, msg, decision, gap, receipt, reasons):
        exact = f" Exact action: {receipt}" if receipt else ""
        if decision == "block":
            text = "VexorGate blocked this action: " + (gap or ", ".join(reasons)) + exact
        elif decision == "ask":
            text = ("VexorGate wants a person to confirm this action: " + (gap or ", ".join(reasons)) + exact
                    + " It was not run. Ask the user to confirm it.")
        else:
            text = "VexorGate could not check this action (" + ", ".join(reasons)[:200] + "), so it was not run."
        result = {"content": [{"type": "text", "text": text}], "isError": True}
        meta = (msg.get("params") or {}).get("_meta") if isinstance(msg.get("params"), dict) else None
        if isinstance(meta, dict) and meta.get(META_VERSION):
            result["resultType"] = "complete"         # revisions with resultType require it
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result}

    def _mrtr_retry(self, params, session, name, args):
        if "inputResponses" not in params and "requestState" not in params:
            return None
        with self.lock:
            state = params.get("requestState")
            if isinstance(state, str) and state in self.mrtr:
                call = self.mrtr.pop(state)
                self.mrtr_args.pop((call.session, call.name, _canon(call.args)), None)
                return call
            call = self.mrtr_args.pop((session, name, _canon(args)), None)
            if call is not None:
                for k, c in list(self.mrtr.items()):
                    if c is call:
                        del self.mrtr[k]
            return call

    def _cancelled(self, key, reason=None):
        with self.lock:
            if key in self.checking:
                self.cancel_early.add(key)
                return
            call = self.inflight.get(key)
            if call is None or call.cancelled:
                return
            call.cancelled = True              # stays in flight: a late response still settles it
        self.gate.settle(call.session, "unknown", call_id=call.call_id)
        self._event(event="outcome", session=call.session, tool=call.name, call_id=call.call_id, outcome="unknown",
                    why="cancelled" + (f": {str(reason)[:100]}" if reason else ""))

    def _timed_out(self, key, call):
        with self.lock:
            if self.inflight.get(key) is not call or call.cancelled:
                return
            call.cancelled = True
        self.gate.settle(call.session, "unknown", call_id=call.call_id)
        self._event(event="outcome", session=call.session, tool=call.name, call_id=call.call_id, outcome="unknown",
                    why=f"no response within {self.call_timeout:g} s")

    # ---------------------------------------------------------------- server -> client

    def handle_server_line(self, raw):
        try:
            msg = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            msg = None
        if isinstance(msg, dict) and "id" in msg and "method" not in msg and ("result" in msg or "error" in msg):
            self._settle_response(msg)
        self._send_client(raw=raw)

    def _settle_response(self, msg):
        key = _key(msg["id"])
        with self.lock:
            call = self.inflight.pop(key, None)
        if call is None:
            return
        if call.timer:
            call.timer.cancel()
        outcome = outcome_of(msg)
        if outcome == "input_required":
            result = msg.get("result") or {}
            with self.lock:
                if isinstance(result.get("requestState"), str):
                    self.mrtr[result["requestState"]] = call
                self.mrtr_args[(call.session, call.name, _canon(call.args))] = call
            self._event(event="outcome", session=call.session, tool=call.name, call_id=call.call_id,
                        outcome="input_required")
            return
        self.gate.settle(call.session, outcome, call_id=call.call_id)
        rec = {"event": "outcome", "session": call.session, "tool": call.name, "call_id": call.call_id,
               "outcome": outcome}
        if call.cancelled:
            rec["why"] = "a response after a cancel or timeout"
        self._event(**rec)
        if "result" in msg:
            text = result_text(msg.get("result"))
            if text:
                resolved = self.gate.observe(call.session, call.name, call.args, text)
                if resolved:
                    self._event(event="resolved", session=call.session, tool=call.name, dedupe_id=resolved[0],
                                outcome=resolved[1])

    def _server_gone(self):
        """In-flight calls may have run: unknown. Calls waiting for input after input_required never
        ran: released."""
        with self.lock:
            running = list(self.inflight.values())
            waiting = {c.call_id: c for c in self.mrtr_args.values()}
            waiting.update({c.call_id: c for c in self.mrtr.values()})
            self.inflight.clear()
            self.mrtr.clear()
            self.mrtr_args.clear()
        for outcome, calls in (("unknown", running), ("released", list(waiting.values()))):
            for call in calls:
                if call.timer:
                    call.timer.cancel()
                self.gate.settle(call.session, outcome, call_id=call.call_id)
                self._event(event="outcome", session=call.session, tool=call.name, call_id=call.call_id,
                            outcome=outcome, why="the server went away")

    # ---------------------------------------------------------------- run

    def start(self):
        self.proc = subprocess.Popen(self.upstream_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        t = threading.Thread(target=self._pump_server, daemon=True)
        t.start()
        self.server_thread = t
        return self

    def _pump_server(self):
        for line in iter(self.proc.stdout.readline, b""):
            try:
                self.handle_server_line(line)
            except Exception as e:                  # never let one bad line stop the proxy
                self._event(event="proxy_error", error=f"{type(e).__name__}: {str(e)[:200]}")
        self.proc.wait()
        self._server_gone()
        if self.on_exit:
            self.on_exit(self.proc.returncode)

    def run(self):
        """Read the host's messages until it closes stdin, then stop the server."""
        if self.proc is None:
            self.start()
        self._file_task()                          # report a missing or broken task file at once
        for line in iter(self.client_in.readline, b""):
            if not line.strip():
                continue
            try:
                self.handle_client_line(line)
            except Exception as e:
                self._event(event="proxy_error", error=f"{type(e).__name__}: {str(e)[:200]}")
                self._send_upstream(line)
        for t in list(self.threads):
            t.join(timeout=30)
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
        self.server_thread.join(timeout=10)
        return self.proc.returncode or 0


def _warn(text):
    print(text, file=sys.stderr, flush=True)


def _load_json(value, what="--task"):
    """A JSON file or JSON text. A clear error instead of a traceback when it is neither."""
    if value is None:
        return None
    if os.path.isfile(value):
        try:
            with open(value, encoding="utf-8-sig") as f:
                return json.load(f)
        except (OSError, ValueError, UnicodeDecodeError) as e:
            raise SystemExit(f"vexorgate mcp: {what}: {value} is not valid JSON ({e})")
    try:
        return json.loads(value)
    except ValueError:
        raise SystemExit(f"vexorgate mcp: {what}: {value} is neither a file that exists nor JSON text")


def build_parser(prog="vexorgate mcp"):
    p = argparse.ArgumentParser(prog=prog, description="Check every MCP tools/call with VexorGate (stdio proxy).")
    p.add_argument("--mode", choices=("shadow", "enforce"), default="shadow",
                   help="shadow (default): forward everything and log. enforce: don't forward ask, block or error")
    p.add_argument("--task-file", help="a JSON file the app writes: {\"session\", \"request\", \"scope\"}; re-read when it changes")
    p.add_argument("--task", help="a fixed task, as a JSON file or JSON text, for a single-purpose agent")
    p.add_argument("--session", help="session name when the task gives none (default: mcp-<pid>)")
    p.add_argument("--settle", help="settle rules for linked evidence, JSON: {\"settle_windows\": {\"tool\": 5}} or {\"settle\": {...}}")
    p.add_argument("--call-timeout", type=float, help="seconds without a response before a call counts as unknown")
    p.add_argument("--rules-only", action="store_true", help="hard-fact rules only: no model, nothing is sent anywhere")
    p.add_argument("server", nargs=argparse.REMAINDER, help="-- then the MCP server command")
    return p


def main(argv=None, prog="vexorgate mcp"):
    args = build_parser(prog).parse_args(argv)
    server = args.server[1:] if args.server[:1] == ["--"] else args.server
    if not server:
        print("vexorgate mcp: give the MCP server command after --", file=sys.stderr)
        return 2
    cfg = config.load()
    if args.rules_only:
        cfg["rules_only"] = True
    settle = _load_json(args.settle, "--settle") or {}
    policy = dict(cfg.get("policy") or {})
    for k in ("settle", "settle_windows"):
        if isinstance(settle.get(k), dict):
            policy[k] = dict(policy.get(k) or {}, **settle[k])
    cfg["policy"] = policy
    gate = gate_from_config(cfg)
    proxy = Proxy(gate, server, sys.stdin.buffer, sys.stdout.buffer, mode=args.mode, task=_load_json(args.task),
                  task_file=args.task_file, session=args.session, call_timeout=args.call_timeout,
                  on_exit=lambda code: os._exit(code or 0))
    return proxy.run()


if __name__ == "__main__":
    sys.exit(main(prog="vexorgate-mcp"))
