# Test intelligence (Day 3)

Running the whole suite after every patch wastes the agent's scarcest
resources — time and tokens — but running a guessed subset risks
false confidence. Test intelligence (`src/agent_foundry/test_intel.py`)
selects the tests a change can actually affect, proves why each one
was chosen, escalates to the full suite whenever selection cannot be
trusted, and treats flaky tests as failures of proof, not as passes
waiting for a luckier re-run. Zero runtime dependencies.

## Discover: commands from evidence, not guesses

`foundry tests discover [path]` inspects the repo and reports a test
command per stack **with the evidence it came from**:

| Stack | Evidence | Command |
|---|---|---|
| Node | `package.json` `scripts.test`, `packageManager`/lockfile, jest/vitest/mocha in deps | `pnpm test` / `npx vitest run` … |
| Python | `pytest.ini`, `[tool.pytest]` in pyproject/setup.cfg, `conftest.py`, tests importing pytest | `python3 -m pytest -q`, else `python3 -m unittest discover …` |
| Go | `go.mod` | `go test ./...` |
| Rust | `Cargo.toml` | `cargo test` |
| Java | `pom.xml` / `build.gradle(.kts)` (+ `gradlew`) | `mvn test` / `./gradlew test` |
| .NET | `*.sln` / `*.csproj` | `dotnet test` |
| Ruby | `Gemfile` + `spec/` | `bundle exec rspec` (else `rake test`) |
| PHP | composer `scripts.test` / `phpunit.xml` | `composer test` / `vendor/bin/phpunit` |
| Make | `test:` target in `Makefile` | `make test` (fallback only, never primary) |

An npm placeholder script (`echo "Error: no test specified"`) is not
a test command and is rejected. No evidence → no plan; the tool says
so instead of inventing one.

## Affected: import graph + conventions, reasons attached

`foundry tests affected [path] [--changed a.py b.py]` (default:
`git status`) builds a real dependency graph — Python imports via
AST (absolute, relative, `src/` layout, `from pkg import mod`), JS/TS
relative imports/requires with extension and `index.*` resolution,
and the Go package rule (a package's tests depend on its sources) —
then walks reverse dependencies from each changed file. Naming
conventions (`test_calc.py`, `calc.test.ts`, `CalcTest.java`, …)
catch what import parsing cannot see. Every selected test carries
its reasons: *imports changed X directly*, *transitively via Y*,
*naming convention*, *changed test file*.

Selection **escalates to the full suite**, with the reason stated,
whenever a subset cannot be trusted:

- build/test configuration changed (`pyproject.toml`, `package.json`,
  `go.mod`, `conftest.py`, CI workflows, …);
- a changed code file no longer exists (deleted module);
- changed code that no test reaches — uncovered code is never
  silently skipped.

Docs-only changes select nothing and run nothing. A Python source
module that merely starts with `test_` (like this project's own
`test_intel.py`) is not mistaken for a test: outside a `tests/`
directory, a candidate must actually define tests.

Subset commands are built per runner (pytest paths, unittest module
or discover-pattern, jest/vitest/mocha paths, Go packages, Cargo
integration tests, Maven `-Dtest=`, Gradle `--tests`, dotnet
`--filter`, rspec/phpunit paths). When a runner cannot target a
subset safely, the full command is used and the report says so —
`targeted: false`, never a pretend subset.

## Run + flaky detection: re-running until green is not proof

`foundry tests run [path] [--changed …] [--full] [--repeats N]`
runs the selection (verbose when repeating, so individual tests can
be named) and classifies the result:

- `stable_pass` — every run passed. Only this counts as verified.
- `stable_fail` — every run failed.
- `flaky` — mixed results, or a named test that both passed and
  failed across repeats. **A fail-then-pass is flaky and does not
  count as verified.** Exit code 3, distinct from failure (1).
- `nothing_to_run` — no tests/command; explicitly not verified.

Per-test outcomes are parsed from unittest, pytest, Go and Jest
output. Every run is recorded in `.foundry/test-history.json`
(capped at 200), and `foundry tests flaky` reports tests that both
passed and failed across recent history, with counts.

## Agent integration

New tools, classified by the policy engine like everything else:
`discover_tests` and `affected_tests` are read-only (allowed in
observe mode; secret/escaping changed paths are denied);
`run_tests{changed, full, repeats}` is an exec action (denied in
observe mode, repeats bounded to 1–10). The last report lands in the
evidence bundle as `test_intelligence`.

Crucially, `run_tests` is **fast feedback only**: even a full-suite
stable pass through it does not satisfy the verification gate.
`finish` still requires the operator's verify command to pass after
the last write. Test intelligence makes the loop faster; it does not
lower the bar for claiming done.
