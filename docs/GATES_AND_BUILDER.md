# Seven review gates + full-system builder

Agent Foundry is machinery for producing complete systems, not a
shipped store. Given a brief, the Lab decomposes it, builds component
by component, and nothing reaches production without passing seven
independent reviews.

## The 7 gates (before production)

| # | Gate | Reviewer | Pass criteria |
|---|------|----------|---------------|
| 1 | requirements | Product reviewer | brief recorded, acceptance criteria exist |
| 2 | architecture | Architect | architecture doc present, sane layout |
| 3 | correctness | Code reviewer | everything compiles, no TODO/FIXME in shipped code |
| 4 | tests | Tester | tests exist and the verify command passes when re-run by the gate |
| 5 | security | Security reviewer | no secret literals, no eval/exec/os.system/shell=True |
| 6 | reliability | SRE reviewer | no bare excepts, bounded files, verify inside time budget |
| 7 | release | Release manager | README, CHANGELOG, LICENSE, declared version |

A failing gate blocks production, writes its findings to the
hash-chained session log, and routes back to the fixer. Retries are
bounded (`max_retries`); exhausting them is a production NO.

```bash
foundry gates . --brief "Ship X" --accept "tests green"
```

## Full-system builder (A-to-Z)

`blueprint.py` decomposes a system into milestones and component
tasks, assigns Lab roles (Planner/Coder/Reviewer/Tester/Scorer),
builds through a per-task build-verify loop, runs the 7 gates after
every milestone, and issues one final production verdict. All
evidence lands in `.foundry/session.jsonl` and can be replayed.

The flagship example workload is an **app-marketplace-class
platform** — catalog, search, ranking, review integrity, privacy
labels, accounts, payments abstraction, admin, API, data model,
deployment — the same class of system as large app storefronts.
It is a generic blueprint: no third-party branding or assets, and no
affiliation with any store operator is claimed.

Offline demo (no API key) scaffolds a minimal skeleton and proves
the pipeline:

```bash
foundry build --out build-demo   # 5 milestones, 7/7 gates each
```

With a real model, the `builder` callback is the Lab Coder loop:
each task is implemented by the agent under policy, verified by its
tests, reviewed by the gates, and only then does the next milestone
start. The honest limit: the machinery, blueprint and verified
scaffold are real and tested; autonomously producing a production
storefront still depends on the model, the brief, and human review
at the gates.
