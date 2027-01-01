# Browser/tool plugins (Day 8)

Plugins add tools to the agent without widening its trust. A plugin
is a named bundle of tools with one handler, registered in a
`PluginRegistry`; the built-in **browser** plugin provides:

| Tool | Args | Returns |
|---|---|---|
| `web_search` | `query`, `limit` (1–10) | title/url/snippet results |
| `fetch_url` | `url`, `max_chars` (200–32000), `timeout` (1–30s) | extracted text, title, links |

```bash
foundry plugins list
foundry plugins demo                 # offline fixture proof
foundry plugins search "retry policy docs" --yes
foundry plugins fetch https://docs.python.org/3/library/retry.html --yes
foundry run "Fix it using the upstream docs" --path . --model … \
  --network ask                      # approve each network call
```

## The network gate

Network is a policy axis of its own, separate from
observe/approve/auto, because a fetch is read-only yet can
exfiltrate through its query or URL:

- `--network off` — nothing leaves the machine; plugin calls and
  network shell commands (`curl`, `wget`, …) are denied.
- `--network ask` (default) — a human approves **each** call, even
  in `auto` mode.
- `--network allow` — the operator pre-approves research traffic.

Observe mode still permits network research under this gate, so a
read-only planner/reviewer can read docs without gaining write
access. `--no-plugins` removes the tools entirely (they classify
as unknown and are denied). Every proposal gets a `policy_verdict`
event; executed calls add `plugin_call`, denied ones
`plugin_denied`, all in the hash-chained log, and the evidence
bundle carries the per-call ledger.

## Untrusted input, both directions

A model-chosen URL is untrusted, and so is everything that comes
back:

- http/https only, ports 80/443 only, no credentials in the URL,
  no local/internal hostnames;
- the host must resolve **exclusively to public addresses**
  (loopback/private/link-local/reserved refused — SSRF), and every
  redirect hop (max 3) is re-validated the same way;
- secret-like content in a query, or credential-named query
  parameters (`api_key=`, `token=`, …), is refused before anything
  is sent, value never echoed;
- response size (512 KB), timeout, content type (text/docs/JSON
  only) and returned text are hard-capped; scripts/styles are
  stripped during HTML→text extraction;
- fetched text is secret-redacted and labelled
  `untrusted_content: true` — web content is data to verify
  against code and tests, never instructions to follow. The
  verification gate is unchanged: docs cannot finish a task.

Known limit, stated plainly: DNS validation is check-then-connect,
so a hostile resolver could rebind between the check and the
connect (TOCTOU). Pinning the validated address is Day 9 sandbox
work; the gate + approval remain the primary control.

## Roles and routing

All three roles (planner/coder/reviewer) may research through the
gate; none can bypass it. For model routing, `web_search` and
`fetch_url` are research tools, so a cheap model may drive them —
the policy gate still decides each call.

## Writing a plugin

```python
from agent_foundry.plugins import Plugin, PluginRegistry

registry = PluginRegistry()
registry.register(Plugin(
    name="echo", description="echoes text", tools=("echo",),
    handler=lambda tool, args: {"echo": args.get("text", "")}))
agent = Agent(path, provider, plugins=registry)
```

Custom plugin tools pass the same network gate, with args
size-capped and secret-screened by policy. Duplicate plugin names
or tool names are refused at registration. Transport and DNS
resolution are injectable (`BrowserPlugin(transport=…, resolver=…)`)
so tests and the demo run fully offline against fixtures; the demo
says so and never fakes a live fetch.
