# MCP proxy (v0.7.1)

`vexorgate mcp` runs an MCP server behind VexorGate. The agent host talks to the proxy as if it were the server; every `tools/call` is checked before it reaches the server, and every other message passes through unchanged.

v0.7.1 supports one server per proxy over stdio. Streamable HTTP and several servers behind one proxy come in later releases.

## Run it

Put the proxy where the server command was, with the real command after `--`:

```bash
vexorgate mcp --task-file task.json -- python my_server.py
```

In an MCP host's config, the server entry becomes:

```json
{
  "command": "vexorgate",
  "args": ["mcp", "--task-file", "/path/to/task.json", "--", "python", "my_server.py"]
}
```

`vexorgate-mcp` is the same command under its own name.

| Option | Meaning |
|---|---|
| `--mode shadow` | Default. Every call is forwarded; the decision is only logged. |
| `--mode enforce` | Calls answered ask, block or error are not forwarded (see below). |
| `--task-file PATH` | A JSON file the app writes with the current task; re-read when it changes. |
| `--task JSON` | A fixed task (a JSON file or JSON text), for a single-purpose agent. |
| `--session NAME` | Session name when the task gives none. Default: `mcp-<process id>`. |
| `--settle JSON` | Settle rules for linked evidence: `{"settle_windows": {"tool": 5}}` or `{"settle": {...}}` (see [scope.md](scope.md#linked-evidence-and-settle-windows-v07)). Added to the policy's own. |
| `--call-timeout S` | Seconds without a response before a call counts as unknown. Off by default. |
| `--rules-only` | No model: nothing is sent anywhere. |

The model, the API key and the policy come from `~/.vexorgate/config.json`, as for the other commands. Decisions and outcomes are written to `~/.vexorgate/logs/`, so `vexorgate report` includes them.

## The task

The proxy never sees the user's message, so the app gives it the task: `request` (the user's words) and, when the app knows the limits, `scope` (see [scope.md](scope.md)). The task comes from the app, never from the agent or from tool output. The proxy reads it from, in order:

1. **The request's `_meta`:** `"dev.vexorgate/task": {"session": "...", "request": "...", "scope": {...}}` on the `tools/call`, for hosts that control their MCP client.
2. **The task file** (`--task-file`): the same object, written by the app before each turn.
3. **The fixed task** (`--task`).

```json
{
  "session": "conv-5521",
  "request": "Send a ₹2,400 payment link for order 7781",
  "scope": {
    "scope_version": "0.2", "task_id": "order-7781", "revision": 1,
    "actions": { "allow": ["pay"] },
    "limits": { "count": { "pay": { "max": 1 } },
                "amount": { "currency": "INR", "per_call": "2400.00", "per_task": "2400.00" } },
    "targets": { "records": { "order": { "allow": ["7781"] } } },
    "dedupe_key": "idempotency_key"
  }
}
```

With no task, the rules have nothing to compare a call with, so every call that isn't an ordinary read is answered **ask** (`no_task`). In shadow mode that only shows in the log.

If the task file is missing, isn't valid JSON, isn't a JSON object, or has neither `request` nor `scope`, the proxy says so on stderr (`vexorgate mcp: warning: task file not found: …`) and in the log (`task_file_problem`), once per problem, at start and whenever it changes. A file saved as UTF-8 with a BOM, as Notepad does, is read normally. A `--task` that is neither a file nor JSON text stops the proxy with an error.

## What the agent sees in enforce mode

A held call gets a normal `tools/call` result with `isError: true`, which MCP clients pass to the model:

| Decision | Text |
|---|---|
| block | `VexorGate blocked this action: <the gap>. Exact action: <the call>` |
| ask | `VexorGate wants a person to confirm this action: <the gap>. Exact action: <the call> It was not run. Ask the user to confirm it.` |
| error | `VexorGate could not check this action (<reason>), so it was not run.` |

A held call never reaches the server, so its reservation is released at once. v0.7.1 has no approval path through the proxy, on purpose: nothing the agent sends can approve a call. When the user confirms, the app updates the task with what the user confirmed (the request text and, with a scope, a new revision), and the retried call is checked again against it. Updating only the scope isn't enough: when the wording is narrower than the scope on money, VexorGate asks.

## Outcomes

Each `tools/call` gets a call ID minted by the proxy from a counter (`<run>:stdio:<n>`), never from the client's request id, and only the response to that request settles it. Parallel calls can't settle each other. A `tools/call` whose request id is still in use by a call being checked or in flight is rejected with JSON-RPC error -32600 and never forwarded.

| What the proxy sees | Settles as |
|---|---|
| A result, `isError` false | done |
| A result, `isError` true | released, or unknown if the text reads as a timeout |
| JSON-RPC error -32601 or -32602 (unknown method, invalid params) | released: the server rejected it before running it |
| Any other JSON-RPC error | unknown: a server fault can come after the side effect |
| `resultType: "input_required"` | still reserved; the retry is the same action |
| `notifications/cancelled`, `--call-timeout`, or the server exiting | unknown: the tool may have run |
| Held in enforce mode, or cancelled before it was forwarded | released |

Unknown actions keep counting, as everywhere in VexorGate: an identical action with a new dedupe ID asks. A response that still arrives after a cancel or a timeout settles the call as done or released.

**Input required.** A tool may answer `input_required`; the client retries the same call with a new JSON-RPC ID, `inputResponses` and the server's `requestState`. The proxy links the retry to the first call by its `requestState` (or, without one, by the same tool and arguments), so it is not checked or counted again.

**Linked evidence.** Every result is also passed to `observe`. A status check whose arguments name an unknown action's dedupe ID settles it, under the settle rules for the tool that made the action.

## Limits

- **One server, stdio only.** The proxy can only vouch for calls that go through it. If the agent can reach the same system another way (a second MCP server with its own credentials, a shell, a direct API key), the proxy is advisory. Give the agent no other route.
- **Counts live in the proxy process.** Restarting the proxy starts with empty counts. Several proxies don't share counts.
- **No approvals through the proxy.** In enforce mode an ask stays held until the app changes the task. Run shadow mode first to see how often that would happen.
- **The MCP tasks extension** (a call that returns a handle and finishes later) is not handled: such a call is settled by its first response.
