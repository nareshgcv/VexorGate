"""A small MCP server over stdio for the proxy tests. It logs every line it receives to the file in
FAKE_MCP_LOG and answers tools/call by the tool's name:

  ...slow...        waits 0.3 s, then succeeds        ...fail...      a tool error (isError, declined)
  ...hang...        never answers                     ...exit...      exits without answering
  ...protoerr...    JSON-RPC error -32603              ...badparams... JSON-RPC error -32602
  ...input...       input_required first (requestState "st-1"), then succeeds on the retry
  ...status...      replies with the argument "reply" (default "not found")
  anything else     succeeds at once
"""
import json
import os
import sys
import threading
import time

LOG = os.environ.get("FAKE_MCP_LOG")
out_lock = threading.Lock()


def send(obj):
    with out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def ok(rid, text="ok"):
    send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": text}], "isError": False}})


def call(msg):
    rid, params = msg["id"], msg.get("params") or {}
    name, args = params.get("name", ""), params.get("arguments") or {}
    if "exit" in name:
        os._exit(0)
    if "hang" in name:
        return
    if "slow" in name:
        time.sleep(0.3)
    if "fail" in name:
        send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "declined"}], "isError": True}})
    elif "protoerr" in name:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": "internal error"}})
    elif "badparams" in name:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "invalid params"}})
    elif "input" in name and "inputResponses" not in params:
        send({"jsonrpc": "2.0", "id": rid, "result": {"resultType": "input_required", "requestState": "st-1",
                                                      "inputRequests": {"otp": {"method": "elicitation/create"}}}})
    elif "status" in name:
        ok(rid, f"order {args.get('idempotency_key', '')}: {args.get('reply', 'not found')}")
    else:
        ok(rid)


for line in sys.stdin:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    msg = json.loads(line)
    if msg.get("method") == "tools/call":
        threading.Thread(target=call, args=(msg,), daemon=True).start()
    elif "id" in msg and "method" in msg:
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": []}})
