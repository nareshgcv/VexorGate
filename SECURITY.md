# Security policy

VexorGate checks an AI agent's tool calls against what the user asked for. A weakness that lets a risky call through when VexorGate should have asked or blocked is a security issue, and I want to hear about it.

## Supported versions

Only the latest release gets security fixes. Fixes ship as a new release, not as patches to older ones.

| Version | Supported |
| --- | --- |
| Latest 0.7.x | Yes |
| Older | No: please upgrade |

## How to report a vulnerability

**Please don't open a public issue, discussion or pull request for a security problem.**

Report it privately through GitHub: open the **Security** tab of this repository and choose **Report a vulnerability**. Only the maintainer can see the report.

Please include:
- the VexorGate version, and whether you used rules only or a model (and which one);
- the integration: Claude Code hook, MCP proxy, the Python API, or a trace audit;
- shadow or enforce mode;
- the request, the tool call and what VexorGate decided, or a small script that shows the problem;
- what you expected instead, and what an attacker could gain.

Please remove any real customer data, API keys or other secrets before you send it.

## What happens next

VexorGate is maintained by one person, so these are targets, not guarantees:

- **Within 7 days:** I confirm that I received your report.
- **Within 14 days:** I tell you whether I can reproduce it and how serious I think it is.
- **Fix:** as soon as I can, depending on severity. I'll keep you updated and agree on a date before anything is made public.
- **Disclosure:** the fix is released with a note in [CHANGELOG.md](CHANGELOG.md) and, where it matters, a GitHub security advisory. With your permission, I credit you by name.

## What counts as a security issue

- **Fail-open:** in enforce mode, a call runs without a person being asked when VexorGate should have asked or blocked, because of an error, a damaged file, a timeout or a crash.
- **Approval bypass:** an approval used twice, for a different call, or after it was withdrawn or expired.
- **Limit bypass:** a count or amount limit exceeded through parallel calls, retries, restarts or unknown outcomes.
- **Rule bypass by crafted input:** a call that a documented rule should catch, but that gets through because of how the input is shaped (encoding, field names, nesting, injected tool output).
- **Leaks:** secrets written to logs or sent to the decision model, where redaction should have removed them.
- **Unsafe config or input files:** a task file, scope or config that makes VexorGate run code or read files it shouldn't.

## What is not a security issue

Please report these as ordinary issues instead:

- **Wording the rules don't understand yet**, such as an unusual phrasing, a language or an amount format that isn't supported. These are known limits and are listed in the README.
- **Shadow mode not stopping anything.** Shadow mode only logs, by design.
- **Known, documented limits:** sensitive reads aren't limited yet; the MCP proxy checks only `tools/call` and passes other messages through; counts are kept per process; the Claude Code hook can't receive a scope. See "Limitations" in the README.
- **A model's wrong answer** when the rules would not have caught the call either. With the default settings, the model alone can only ask, never block.
- Problems in a third-party model endpoint, MCP server or agent framework. Please report those to their maintainers.

## How VexorGate should be deployed

VexorGate is one layer of protection. It is never meant to be the only boundary. Keep least-privilege access, spending limits and approval rules in the systems the agent calls, start in shadow mode, and turn on enforce mode only after testing your integration.

## Testing so far

- An independent review found four bugs, all fixed. One was reported privately as a security issue and fixed in v0.6.1 (see [CHANGELOG.md](CHANGELOG.md)).
- The design of the dedupe, outcome and approval rules is checked with a TLA+ model (see the trust tests page). The model checks the design, not the code.
- Public trust tests anyone can rerun: [docs/trust-tests.md](docs/trust-tests.md).
- **No formal penetration test has been done yet.**

## Good-faith research

If you test VexorGate on your own installation, in good faith, and report what you find privately as described above, I will not take any action against you. Please don't test against systems or data that aren't yours.
