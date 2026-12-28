# ADR 0004 — Test intelligence: evidence, escalation, flake honesty

Status: accepted (Day 3, 2026-12-28)

## Context

Days 1–2 gave the agent a verification gate and atomic patches, but
every verification ran the operator's full command, and nothing
detected a test that passes only sometimes. A coding agent that
re-runs until green manufactures false confidence; one that always
runs everything burns its budget. Both failure modes are common.

## Decisions

1. **Discovery from evidence.** Test commands are derived from repo
   artefacts (scripts, configs, lockfiles) and reported with that
   evidence. Placeholder scripts are rejected; no evidence means no
   command, stated plainly. The Makefile `test:` target is a fallback,
   never primary when a real stack is present.
2. **Selection by graph, with reasons.** Affected tests come from a
   reverse-dependency closure over a parsed import graph (Python AST,
   JS/TS relative imports, Go package rule) plus naming conventions.
   Each selected test states why. Ambiguous flat Python module names
   are dropped rather than guessed, mirroring the patch engine's
   unique-or-fail rule.
3. **Escalate, never silently skip.** Config changes, deleted
   modules, and changed code no test reaches all escalate to the
   full suite with the reason attached. A subset is used only when
   the graph actually covers the change. Runners that cannot target
   a subset report `targeted: false` and run in full.
4. **Flaky is not verified.** Repeated runs classify as
   `stable_pass` / `stable_fail` / `flaky`; only a stable pass
   counts as verified, and the CLI gives flaky its own exit code (3).
   History (`.foundry/test-history.json`, capped) surfaces flakes
   across sessions. `run_tests` never satisfies the Day-1
   verification gate — speed must not weaken proof.
5. **No new dependencies.** `ast`, `json`, `re`, `shlex` from the
   standard library cover parsing and command construction.

## Consequences

- The agent gets fast, explainable feedback after a patch while the
  finish gate stays exactly as strict as Day 1.
- Polyglot repos get one plan per stack; selection targets the stack
  matching the change, other plans are reported for the operator.
- Dynamic imports and reflection are invisible to the graph; naming
  conventions and escalation are the safety net, and the reasons
  list makes any gap auditable after the fact.
