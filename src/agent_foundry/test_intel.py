# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Test intelligence (Day 3): discover, select affected, detect flakes.

Three jobs, all deterministic and dependency-free:

1. **Discover** the test command per stack from evidence in the repo
   (package.json scripts, pyproject/pytest config, go.mod, Cargo.toml,
   pom.xml, Gradle, .NET, Ruby, PHP, Makefile) — never guessed from a
   README, and the evidence files are reported with each command.
2. **Select only affected tests** for a set of changed files, using a
   real import graph (Python AST, JS/TS relative imports, Go package
   rule) plus naming conventions. Every selected test carries its
   reasons. When selection cannot be trusted — build/config change,
   deleted module, changed code no test reaches — it escalates to the
   full suite and says why, instead of silently skipping coverage.
3. **Detect flaky tests** by repeating a run and comparing per-test
   outcomes. A fail-then-pass is *flaky*, never verified: re-running
   until green does not count as proof. History is kept in
   ``.foundry/test-history.json`` so flakes surface across runs too.

An affected-only pass is fast feedback; it does not satisfy the
agent's verification gate, which still requires the full verify
command after the last write.
"""
from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .executor import run_command
from .workspace import SKIP_DIRS

MAX_REPEATS = 10
HISTORY_CAP = 200

CONFIG_BASENAMES = {
    "pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini",
    "conftest.py", "package.json", "package-lock.json", "yarn.lock",
    "pnpm-lock.yaml", "bun.lockb", "tsconfig.json", "go.mod", "go.sum",
    "cargo.toml", "cargo.lock", "pom.xml", "build.gradle",
    "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
    "gemfile", "gemfile.lock", "composer.json", "composer.lock",
    "makefile", "phpunit.xml", "phpunit.xml.dist", "requirements.txt",
}
CONFIG_PREFIXES = ("jest.config.", "vitest.config.", "babel.config.",
                   ".babelrc", "webpack.config.", "vite.config.")
CODE_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go",
            ".rs", ".java", ".kt", ".cs", ".rb", ".php", ".swift", ".c",
            ".h", ".cpp", ".hpp"}
DOC_EXT = {".md", ".rst", ".txt", ".adoc"}

STACK_EXT = {
    "python": {".py"}, "node": {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"},
    "go": {".go"}, "rust": {".rs"}, "java-maven": {".java", ".kt"},
    "java-gradle": {".java", ".kt"}, "dotnet": {".cs"},
    "ruby": {".rb"}, "php": {".php"}, "make": set(),
}


@dataclass
class StackPlan:
    stack: str
    command: str
    evidence: list[str] = field(default_factory=list)
    targeted: bool = False        # can run a named subset of tests
    runner: str = ""              # pytest/unittest/jest/vitest/...
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"stack": self.stack, "command": self.command,
                "evidence": self.evidence, "targeted": self.targeted,
                "runner": self.runner, "notes": self.notes}


# ---------------------------------------------------------------- files
def list_repo_files(root: Path, limit: int = 8000) -> list[str]:
    out = []
    for p in sorted(Path(root).rglob("*")):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if p.is_file():
            out.append(str(rel))
            if len(out) >= limit:
                break
    return out


def is_test_file(rel: str) -> bool:
    p = Path(rel)
    name, ext = p.name, p.suffix.lower()
    stem = p.stem
    parts = [x.lower() for x in p.parts]
    if ext == ".py":
        return stem.startswith("test_") or stem.endswith("_test")
    if ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
        return (".test." in name or ".spec." in name
                or "__tests__" in parts)
    if ext == ".go":
        return name.endswith("_test.go")
    if ext == ".rs":
        return "tests" in parts[:-1] and len(parts) >= 2
    if ext in {".java", ".kt"}:
        return bool(re.search(r"(Test|Tests|IT)$", stem))
    if ext == ".cs":
        return bool(re.search(r"(Test|Tests)$", stem))
    if ext == ".rb":
        return (stem.endswith("_spec") or stem.endswith("_test")
                or stem.startswith("test_"))
    if ext == ".php":
        return stem.endswith("Test")
    if ext == ".swift":
        return stem.endswith("Tests")
    return False


_PY_TEST_DEF = re.compile(
    r"(?m)^\s*(?:async\s+)?def\s+test_\w+\s*\(|"
    r"^class\s+\w+\((?:unittest\.)?TestCase\)")


def find_test_files(root: Path, files: list[str] | None = None) -> list[str]:
    """Name-pattern test files, with a content check for Python files
    outside a tests/ directory: a source module that merely starts
    with ``test_`` (e.g. ``src/pkg/test_intel.py``) is not a test."""
    root = Path(root)
    files = files if files is not None else list_repo_files(root)
    out = []
    for f in files:
        if not is_test_file(f):
            continue
        parts = [x.lower() for x in Path(f).parts[:-1]]
        if f.endswith(".py") and not ({"tests", "test"} & set(parts)):
            if not _PY_TEST_DEF.search(_read(root, f, cap=500_000)):
                continue
        out.append(f)
    return out


def _read(root: Path, rel: str, cap: int = 200_000) -> str:
    try:
        return (root / rel).read_text(encoding="utf-8", errors="ignore")[:cap]
    except OSError:
        return ""


# ------------------------------------------------------------- discovery
def discover_stacks(root: Path, files: list[str] | None = None) -> list[StackPlan]:
    """Detect test commands from repo evidence, most specific first."""
    root = Path(root)
    files = files if files is not None else list_repo_files(root)
    names = {Path(f).name for f in files}
    root_names = {f for f in files if "/" not in f}
    plans: list[StackPlan] = []

    # Node ----------------------------------------------------------------
    if "package.json" in root_names:
        plan = _node_plan(root, names)
        if plan:
            plans.append(plan)
    # Python --------------------------------------------------------------
    py_tests = [f for f in files if f.endswith(".py") and is_test_file(f)]
    py_markers = [m for m in ("pyproject.toml", "pytest.ini", "setup.cfg",
                              "setup.py", "tox.ini") if m in root_names]
    if py_markers or py_tests:
        plans.append(_python_plan(root, files, py_markers, py_tests))
    # Go / Rust -----------------------------------------------------------
    if "go.mod" in root_names:
        plans.append(StackPlan("go", "go test ./...", ["go.mod"],
                               targeted=True, runner="go"))
    if "Cargo.toml" in root_names:
        plans.append(StackPlan("rust", "cargo test", ["Cargo.toml"],
                               targeted=True, runner="cargo",
                               notes=["only tests/*.rs integration tests "
                                      "can be targeted by file"]))
    # Java ----------------------------------------------------------------
    if "pom.xml" in root_names:
        plans.append(StackPlan("java-maven", "mvn test", ["pom.xml"],
                               targeted=True, runner="maven"))
    gradle = [g for g in ("build.gradle", "build.gradle.kts") if g in root_names]
    if gradle:
        cmd = "./gradlew test" if "gradlew" in root_names else "gradle test"
        plans.append(StackPlan("java-gradle", cmd,
                               gradle + (["gradlew"] if "gradlew" in root_names else []),
                               targeted=True, runner="gradle"))
    # .NET ----------------------------------------------------------------
    dotnet = [f for f in files if f.endswith((".sln", ".csproj"))
              and f.count("/") <= 1]
    if dotnet:
        plans.append(StackPlan("dotnet", "dotnet test", dotnet[:3],
                               targeted=True, runner="dotnet"))
    # Ruby ----------------------------------------------------------------
    if "Gemfile" in root_names:
        if any(f.startswith("spec/") and f.endswith("_spec.rb") for f in files):
            plans.append(StackPlan("ruby", "bundle exec rspec", ["Gemfile", "spec/"],
                                   targeted=True, runner="rspec"))
        else:
            plans.append(StackPlan("ruby", "bundle exec rake test",
                                   ["Gemfile"], runner="rake"))
    # PHP -----------------------------------------------------------------
    if "composer.json" in root_names or names & {"phpunit.xml", "phpunit.xml.dist"}:
        plan = _php_plan(root, root_names)
        if plan:
            plans.append(plan)
    # Makefile (fallback: only wins when nothing else exists) -------------
    if "Makefile" in root_names and re.search(r"(?m)^test\s*:",
                                              _read(root, "Makefile")):
        plans.append(StackPlan("make", "make test", ["Makefile"],
                               runner="make",
                               notes=["generic fallback; cannot target "
                                      "a subset"]))
    return plans


def _node_plan(root: Path, names: set[str]) -> StackPlan | None:
    try:
        pkg = json.loads(_read(root, "package.json") or "{}")
    except json.JSONDecodeError:
        return StackPlan("node", "npm test", ["package.json (unparseable)"],
                         runner="npm",
                         notes=["package.json is not valid JSON; "
                                "command is a guess to verify"])
    scripts = pkg.get("scripts") or {}
    deps = {**(pkg.get("dependencies") or {}),
            **(pkg.get("devDependencies") or {})}
    pm = str(pkg.get("packageManager", "")).split("@")[0]
    if pm not in {"npm", "pnpm", "yarn", "bun"}:
        pm = ("pnpm" if "pnpm-lock.yaml" in names else
              "yarn" if "yarn.lock" in names else
              "bun" if "bun.lockb" in names else "npm")
    runner = next((r for r in ("vitest", "jest", "mocha") if r in deps), "")
    test_script = str(scripts.get("test", "")).strip()
    evidence = ["package.json"]
    if test_script and "no test specified" not in test_script:
        command = f"{pm} run test" if pm == "bun" else f"{pm} test"
        evidence.append(f"scripts.test: {test_script[:80]}")
    elif runner:
        command = {"vitest": "npx vitest run", "jest": "npx jest",
                   "mocha": "npx mocha"}[runner]
        evidence.append(f"{runner} in dependencies, no test script")
    else:
        return None
    notes = [] if runner else ["no jest/vitest/mocha detected; "
                               "subset targeting is not safe"]
    return StackPlan("node", command, evidence, targeted=bool(runner),
                     runner=runner or pm, notes=notes)


def _python_plan(root: Path, files: list[str], markers: list[str],
                 py_tests: list[str]) -> StackPlan:
    evidence = list(markers)
    pytest_evidence = []
    if "pytest.ini" in markers:
        pytest_evidence.append("pytest.ini")
    if "pyproject.toml" in markers and "[tool.pytest" in _read(root, "pyproject.toml"):
        pytest_evidence.append("[tool.pytest] in pyproject.toml")
    if "setup.cfg" in markers and "[tool:pytest]" in _read(root, "setup.cfg"):
        pytest_evidence.append("[tool:pytest] in setup.cfg")
    if any(Path(f).name == "conftest.py" for f in files):
        pytest_evidence.append("conftest.py")
    for f in py_tests[:50]:
        if re.search(r"(?m)^\s*(import pytest|from pytest)\b", _read(root, f)):
            pytest_evidence.append(f"{f} imports pytest")
            break
    if pytest_evidence:
        return StackPlan("python", "python3 -m pytest -q",
                         evidence + pytest_evidence, targeted=True,
                         runner="pytest")
    if any(f.startswith("tests/") for f in py_tests):
        cmd = "python3 -m unittest discover -s tests -q"
    else:
        cmd = "python3 -m unittest discover -q"
    return StackPlan("python", cmd, evidence or ["python test files"],
                     targeted=True, runner="unittest")


def _php_plan(root: Path, root_names: set[str]) -> StackPlan | None:
    if "composer.json" in root_names:
        try:
            composer = json.loads(_read(root, "composer.json") or "{}")
        except json.JSONDecodeError:
            composer = {}
        if (composer.get("scripts") or {}).get("test"):
            return StackPlan("php", "composer test",
                             ["composer.json scripts.test"], runner="composer")
    cfg = [c for c in ("phpunit.xml", "phpunit.xml.dist") if c in root_names]
    if cfg:
        return StackPlan("php", "vendor/bin/phpunit", cfg, targeted=True,
                         runner="phpunit")
    return None


# ---------------------------------------------------------- import graph
def _python_module_names(rel: str) -> set[str]:
    parts = list(Path(rel).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    names = {".".join(parts)}
    if parts and parts[0] == "src" and len(parts) > 1:
        names.add(".".join(parts[1:]))
    if len(parts) > 1:
        names.add(parts[-1])  # flat imports when tests/ is on sys.path
    return {n for n in names if n}


def _python_imports(root: Path, rel: str) -> set[str]:
    try:
        tree = ast.parse(_read(root, rel, cap=500_000))
    except SyntaxError:
        return set()
    package = list(Path(rel).parts[:-1])
    if package and package[0] == "src":
        package = package[1:]
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[:len(package) - node.level + 1] \
                    if node.level <= len(package) else []
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            if mod:
                out.add(mod)
                out.update(f"{mod}.{a.name}" for a in node.names)
    return out


_JS_IMPORT = re.compile(
    r"""(?:import\s+(?:[^'"]*?\sfrom\s+)?|export\s+[^'"]*?\sfrom\s+|"""
    r"""require\(\s*|import\(\s*)['"](\.[^'"]+)['"]""")
_JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")


def build_import_graph(root: Path, files: list[str]) -> dict[str, set[str]]:
    """rel -> set of internal rels it depends on (Python + JS/TS + Go)."""
    root = Path(root)
    file_set = set(files)
    graph: dict[str, set[str]] = {f: set() for f in files}

    module_to_file: dict[str, str] = {}
    for f in files:
        if f.endswith(".py"):
            for name in _python_module_names(f):
                # Prefer the longest (most specific) registration; a flat
                # name already claimed by another file stays ambiguous
                # and is dropped rather than guessed.
                if name in module_to_file and module_to_file[name] != f:
                    module_to_file[name] = ""
                else:
                    module_to_file[name] = f
    for f in files:
        if f.endswith(".py"):
            for mod in _python_imports(root, f):
                parts = mod.split(".")
                for i in range(len(parts), 0, -1):
                    target = module_to_file.get(".".join(parts[:i]))
                    if target:
                        if target != f:
                            graph[f].add(target)
                        break
        elif Path(f).suffix.lower() in {".js", ".jsx", ".ts", ".tsx",
                                         ".mjs", ".cjs"}:
            base = Path(f).parent
            for spec in _JS_IMPORT.findall(_read(root, f, cap=500_000)):
                cand = (base / spec)
                options = [str(cand)] + [str(cand) + e for e in _JS_EXTS] + \
                          [str(cand / f"index{e}") for e in _JS_EXTS]
                # normalise ./ and ../ segments textually
                options = [posixpath.normpath(o) for o in options]
                for opt in options:
                    if opt in file_set and opt != f:
                        graph[f].add(opt)
                        break
    # Go: a package's tests depend on every non-test file in the package.
    go_by_dir: dict[str, list[str]] = {}
    for f in files:
        if f.endswith(".go"):
            go_by_dir.setdefault(str(Path(f).parent), []).append(f)
    for members in go_by_dir.values():
        sources = [m for m in members if not m.endswith("_test.go")]
        for m in members:
            if m.endswith("_test.go"):
                graph[m].update(s for s in sources if s != m)
    return graph


def _convention_base(rel: str) -> str:
    stem = Path(rel).name
    for suffix in (".test.ts", ".test.tsx", ".test.js", ".test.jsx",
                   ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx",
                   "_test.go", "_spec.rb", "_test.rb", "_test.py"):
        if stem.endswith(suffix):
            return stem[:-len(suffix)].lower()
    stem = Path(rel).stem
    for prefix in ("test_",):
        if stem.startswith(prefix):
            stem = stem[len(prefix):]
    for suffix in ("Test", "Tests", "IT", "_test", "_spec"):
        if stem.endswith(suffix) and len(stem) > len(suffix):
            stem = stem[:-len(suffix)]
            break
    return stem.lower()


# -------------------------------------------------------------- selection
def select_affected(root: Path, changed: list[str],
                    files: list[str] | None = None) -> dict:
    """Choose the tests a change can affect, with reasons, or escalate."""
    root = Path(root)
    files = files if files is not None else list_repo_files(root)
    file_set = set(files)
    all_tests = find_test_files(root, files)
    test_set = set(all_tests)
    changed = [str(Path(c)) for c in changed]
    plans = discover_stacks(root, files)
    graph = build_import_graph(root, files)

    dependents: dict[str, set[str]] = {f: set() for f in files}
    for src, deps in graph.items():
        for dep in deps:
            dependents.setdefault(dep, set()).add(src)

    reasons: dict[str, list[str]] = {}
    escalation: list[str] = []
    uncovered: list[str] = []

    def add(test: str, reason: str) -> None:
        if reason not in reasons.setdefault(test, []):
            reasons[test].append(reason)

    for change in changed:
        name = Path(change).name.lower()
        if name in CONFIG_BASENAMES or name.startswith(CONFIG_PREFIXES) \
                or change.startswith(".github/workflows/"):
            escalation.append(f"{change} is build/test configuration")
            continue
        if change not in file_set:
            if Path(change).suffix.lower() in CODE_EXT:
                escalation.append(f"{change} no longer exists (deleted "
                                  "module can break any importer)")
            continue
        if change in test_set:
            add(change, "changed test file")
            continue
        if Path(change).suffix.lower() in DOC_EXT:
            continue
        # Reverse-dependency closure with shortest-path reasons.
        seen = {change}
        frontier = [(change, None)]
        reached_tests = 0
        while frontier:
            node, via = frontier.pop(0)
            for dep in sorted(dependents.get(node, ())):
                if dep in seen:
                    continue
                seen.add(dep)
                frontier.append((dep, node))
                if dep in test_set:
                    reached_tests += 1
                    if node == change:
                        add(dep, f"imports changed {change} directly")
                    else:
                        add(dep, f"transitively imports {change} via {node}")
        # Naming convention catches what import parsing cannot see
        # (dynamic imports, other languages).
        base = Path(change).stem.lower()
        for test in all_tests:
            if _convention_base(test) == base and test != change:
                if test not in reasons:
                    reached_tests += 1
                add(test, f"naming convention for {change}")
        if Path(change).suffix.lower() in CODE_EXT and reached_tests == 0:
            uncovered.append(change)

    if uncovered:
        escalation.append("no test reaches changed code: "
                          + ", ".join(sorted(uncovered)))
    escalate = bool(escalation)
    if escalate:
        selected = list(all_tests)
        for test in selected:
            add(test, "full suite: " + "; ".join(escalation))
    else:
        selected = sorted(reasons)

    plan = _primary_plan(plans, changed, selected)
    command, targeted, note = (None, False, "")
    if plan is not None and selected:
        if escalate:
            command, targeted = plan.command, False
            note = "escalated to the full suite"
        else:
            command, targeted, note = targeted_command(plan, root, selected)
    return {
        "changed": changed,
        "selected": [{"path": t, "reasons": reasons.get(t, [])}
                     for t in selected],
        "selected_count": len(selected),
        "all_tests_count": len(all_tests),
        "escalate_full": escalate,
        "escalation_reasons": escalation,
        "stack": plan.stack if plan else None,
        "runner": plan.runner if plan else None,
        "command": command,
        "targeted": targeted,
        "command_note": note,
        "plans": [p.to_dict() for p in plans],
        "no_tests_found": not all_tests,
    }


def _primary_plan(plans: list[StackPlan], changed: list[str],
                  selected: list[str]) -> StackPlan | None:
    if not plans:
        return None
    exts = [Path(p).suffix.lower() for p in selected + changed]
    best, best_score = plans[0], -1
    for plan in plans:
        score = sum(1 for e in exts if e in STACK_EXT.get(plan.stack, set()))
        if score > best_score:
            best, best_score = plan, score
    return best


def targeted_command(plan: StackPlan, root: Path,
                     selected: list[str]) -> tuple[str, bool, str]:
    """Build a subset command, or honestly fall back to the full one."""
    mine = [s for s in selected
            if Path(s).suffix.lower() in STACK_EXT.get(plan.stack, set())]
    if not mine:
        return plan.command, False, "no selected tests belong to this stack"
    q = shlex.quote
    if plan.runner == "pytest":
        return ("python3 -m pytest -q " + " ".join(q(s) for s in mine),
                True, "")
    if plan.runner == "unittest":
        cmds = []
        for s in mine:
            parent = Path(s).parent
            if (root / parent / "__init__.py").is_file() or str(parent) == ".":
                module = ".".join(Path(s).with_suffix("").parts)
                cmds.append(f"python3 -m unittest {q(module)} -v")
            else:
                cmds.append("python3 -m unittest discover "
                            f"-s {q(str(parent))} -p {q(Path(s).name)} -v")
        return " && ".join(cmds), True, ""
    if plan.runner == "jest":
        return "npx jest --runInBand " + " ".join(q(s) for s in mine), True, ""
    if plan.runner == "vitest":
        return "npx vitest run " + " ".join(q(s) for s in mine), True, ""
    if plan.runner == "mocha":
        return "npx mocha " + " ".join(q(s) for s in mine), True, ""
    if plan.runner == "go":
        pkgs = sorted({("./" + str(Path(s).parent)) if str(Path(s).parent) != "."
                       else "." for s in mine})
        return "go test " + " ".join(q(p) for p in pkgs), True, ""
    if plan.runner == "cargo":
        integration = [Path(s).stem for s in mine
                       if Path(s).parts and Path(s).parts[0] == "tests"]
        if len(integration) == len(mine):
            return (" && ".join(f"cargo test --test {q(n)}"
                                for n in integration), True, "")
        return plan.command, False, "unit tests inside src/ cannot be " \
                                    "targeted by file; full suite"
    if plan.runner == "maven":
        classes = ",".join(Path(s).stem for s in mine)
        return f"mvn test -Dtest={q(classes)}", True, ""
    if plan.runner == "gradle":
        base = "./gradlew" if plan.command.startswith("./gradlew") else "gradle"
        filters = " ".join(f"--tests {q('*' + Path(s).stem)}" for s in mine)
        return f"{base} test {filters}", True, ""
    if plan.runner == "dotnet":
        filt = "|".join(f"FullyQualifiedName~{Path(s).stem}" for s in mine)
        return f"dotnet test --filter {q(filt)}", True, ""
    if plan.runner == "rspec":
        return "bundle exec rspec " + " ".join(q(s) for s in mine), True, ""
    if plan.runner == "phpunit":
        return "vendor/bin/phpunit " + " ".join(q(s) for s in mine), True, ""
    return plan.command, False, f"{plan.runner or plan.stack} cannot " \
                                "target a subset safely; full suite"


# ------------------------------------------------------- outcomes / flake
_UNITTEST_LINE = re.compile(
    r"^(test\w*)\s+\(([\w.]+)\)\s+\.\.\.\s+(ok|FAIL|ERROR|skipped)\b", re.M)
_PYTEST_LINE = re.compile(
    r"^(\S+::\S+)\s+(PASSED|FAILED|ERROR|SKIPPED)\b", re.M)
_GO_LINE = re.compile(r"^--- (PASS|FAIL|SKIP):\s+(\w+)", re.M)
_JEST_FILE = re.compile(r"^(PASS|FAIL)\s+(\S+)", re.M)


def parse_test_outcomes(output: str) -> dict[str, str]:
    """Per-test pass/fail/error/skip from unittest/pytest/go/jest output."""
    out: dict[str, str] = {}
    for name, cls, verdict in _UNITTEST_LINE.findall(output):
        out[f"{cls}.{name}"] = {"ok": "pass", "FAIL": "fail",
                                "ERROR": "error", "skipped": "skip"}[verdict]
    for name, verdict in _PYTEST_LINE.findall(output):
        out[name] = {"PASSED": "pass", "FAILED": "fail",
                     "ERROR": "error", "SKIPPED": "skip"}[verdict]
    for verdict, name in _GO_LINE.findall(output):
        out[name] = {"PASS": "pass", "FAIL": "fail", "SKIP": "skip"}[verdict]
    for verdict, name in _JEST_FILE.findall(output):
        out.setdefault(name, "pass" if verdict == "PASS" else "fail")
    return out


def assess_runs(runs: list[dict]) -> dict:
    """Classify repeated runs. Mixed results are flaky, never verified."""
    codes = [r["exit_code"] for r in runs]
    per_test: dict[str, list[str]] = {}
    for run in runs:
        for name, verdict in (run.get("outcomes") or {}).items():
            if verdict in {"pass", "fail", "error"}:
                per_test.setdefault(name, []).append(
                    "pass" if verdict == "pass" else "fail")
    flaky = sorted(name for name, verdicts in per_test.items()
                   if "pass" in verdicts and "fail" in verdicts)
    if all(c == 0 for c in codes) and not flaky:
        status = "stable_pass"
    elif all(c != 0 for c in codes) and not flaky:
        status = "stable_fail"
    else:
        status = "flaky"
    return {
        "status": status,
        "counts_as_verified": status == "stable_pass",
        "flake_check": len(runs) > 1,
        "exit_codes": codes,
        "flaky_tests": flaky,
        "per_test": {k: per_test[k] for k in sorted(per_test)},
        "note": ("single run: flakiness cannot be detected"
                 if len(runs) == 1 else
                 "a fail-then-pass is flaky and does not count as "
                 "verified" if status == "flaky" else ""),
    }


def history_path(root: Path) -> Path:
    return Path(root) / ".foundry" / "test-history.json"


def load_history(root: Path) -> list[dict]:
    try:
        data = json.loads(history_path(root).read_text())
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def record_history(root: Path, entry: dict) -> None:
    path = history_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    history = (load_history(root) + [entry])[-HISTORY_CAP:]
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(history, indent=1))
    tmp.replace(path)


def flaky_from_history(history: list[dict], window: int = 20) -> dict:
    """Tests that both passed and failed across recent recorded runs."""
    per_test: dict[str, list[str]] = {}
    statuses: dict[str, int] = {}
    for entry in history[-window:]:
        statuses[entry.get("status", "?")] = \
            statuses.get(entry.get("status", "?"), 0) + 1
        for name, verdicts in (entry.get("per_test") or {}).items():
            per_test.setdefault(name, []).extend(verdicts)
    flaky = [{"test": name, "passes": v.count("pass"), "fails": v.count("fail")}
             for name, v in sorted(per_test.items())
             if "pass" in v and "fail" in v]
    return {"runs_considered": min(len(history), window),
            "statuses": statuses, "flaky_tests": flaky}


# ------------------------------------------------------------------- run
def git_changed_files(root: Path) -> list[str]:
    proc = subprocess.run(["git", "status", "--porcelain=v1"],
                          cwd=root, capture_output=True, text=True,
                          timeout=30)
    if proc.returncode != 0:
        return []
    out = []
    for line in proc.stdout.splitlines():
        path = line[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ")[-1]
        if path and not path.startswith(".foundry/"):
            out.append(path)
    return out


def _verbose_for_flake(command: str, runner: str | None) -> str:
    if runner in {"pytest", "unittest"}:
        return command.replace(" -q", " -v")
    if runner == "go" and command.startswith("go test "):
        return "go test -v " + command[len("go test "):]
    return command


def run_test_plan(root: Path, changed: list[str] | None = None,
                  full: bool = False, repeats: int = 1,
                  timeout: int = 300, runner=None,
                  record: bool = True) -> dict:
    """Select (or take the full suite), run, assess, record history."""
    root = Path(root)
    repeats = max(1, min(int(repeats), MAX_REPEATS))
    runner = runner or run_command
    if full:
        plans = discover_stacks(root)
        plan = plans[0] if plans else None
        selection = {"changed": changed or [], "selected": [],
                     "selected_count": len(find_test_files(root)),
                     "all_tests_count": len(find_test_files(root)),
                     "escalate_full": True,
                     "escalation_reasons": ["full suite requested"],
                     "stack": plan.stack if plan else None,
                     "runner": plan.runner if plan else None,
                     "command": plan.command if plan else None,
                     "targeted": False, "command_note": "full suite",
                     "plans": [p.to_dict() for p in plans],
                     "no_tests_found": not find_test_files(root)}
    else:
        if changed is None:
            changed = git_changed_files(root)
        selection = select_affected(root, changed)
    command = selection["command"]
    if command and repeats > 1:
        # Per-test outcomes need verbose output; a quiet run can only
        # prove the exit code flipped, not which test flaked.
        command = _verbose_for_flake(command, selection.get("runner"))
    report = {"selection": selection, "command": command,
              "repeats": repeats, "runs": []}
    if not command:
        report["assessment"] = {
            "status": "nothing_to_run", "counts_as_verified": False,
            "flake_check": False, "exit_codes": [], "flaky_tests": [],
            "per_test": {},
            "note": ("no tests found in this repo"
                     if selection["no_tests_found"] else
                     "no test command discovered or nothing affected")}
        return report
    for _ in range(repeats):
        result = runner(command, root, timeout=timeout)
        report["runs"].append({
            "exit_code": result["exit_code"],
            "duration_s": result.get("duration_s"),
            "outcomes": parse_test_outcomes(result.get("output", "")),
            "output_tail": result.get("output", "")[-2000:],
        })
    assessment = assess_runs(report["runs"])
    report["assessment"] = assessment
    if record:
        record_history(root, {
            "ts": int(time.time()), "command": command,
            "changed": selection["changed"],
            "selected": [s["path"] for s in selection["selected"]],
            "targeted": selection["targeted"],
            "escalate_full": selection["escalate_full"],
            "status": assessment["status"],
            "exit_codes": assessment["exit_codes"],
            "flaky_tests": assessment["flaky_tests"],
            "per_test": assessment["per_test"],
        })
    return report
