# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Seven review gates before production.

Nothing reaches a production verdict on one opinion. Every change or
milestone passes seven independent gates, each owned by a different
reviewer role with explicit pass/fail criteria and recorded evidence:

    1 requirements   Product reviewer   brief + acceptance criteria exist
    2 architecture   Architect          design doc + sane module layout
    3 correctness    Code reviewer      everything compiles, no dead markers
    4 tests          Tester             suite exists and passes, re-run here
    5 security       Security reviewer  no secrets, no dangerous calls
    6 reliability    SRE reviewer       no bare excepts, bounded file sizes,
                                        verify run inside its time budget
    7 release        Release manager    README, CHANGELOG, LICENSE, version

A failing gate blocks production, records its findings in the
hash-chained session log, and routes back to the fixer. Retries are
bounded; exhausting them is a production NO, never a silent pass.
"""
from __future__ import annotations

import compileall
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .events import EventLog
from .executor import run_command

SECRET = re.compile(
    r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*['\"][^'\"]{8,}['\"]")
DANGEROUS = re.compile(r"\b(eval|exec)\s*\(|os\.system\s*\(|shell\s*=\s*True")
BARE_EXCEPT = re.compile(r"^\s*except\s*:", re.M)
MARKER = re.compile(r"\b(TODO|FIXME|XXX)\b")
SKIP_DIRS = {".git", ".foundry", "__pycache__", "node_modules", ".venv"}


@dataclass
class GateContext:
    root: Path
    brief: str = ""
    acceptance: list[str] = field(default_factory=list)
    verify_command: str = "python3 -m unittest -q"
    max_verify_seconds: float = 300.0
    max_file_lines: int = 2000
    min_tests: int = 1

    def files(self, suffix: str = ".py") -> list[Path]:
        return [p for p in sorted(self.root.rglob(f"*{suffix}"))
                if not SKIP_DIRS & set(p.relative_to(self.root).parts)]


@dataclass
class GateResult:
    gate: str
    role: str
    passed: bool
    findings: list[str] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    attempt: int = 1


@dataclass
class Gate:
    id: str
    role: str
    criteria: str
    check: Callable[[GateContext], tuple[list[str], dict]]


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _g_requirements(ctx: GateContext):
    f = []
    if len(ctx.brief.strip()) < 20:
        f.append("brief missing or too short (<20 chars)")
    if not ctx.acceptance:
        f.append("no acceptance criteria recorded")
    return f, {"acceptance_criteria": len(ctx.acceptance)}


def _g_architecture(ctx: GateContext):
    f = []
    docs = [ctx.root / "docs" / "ARCHITECTURE.md", ctx.root / "ARCHITECTURE.md",
            ctx.root / "docs" / "DESIGN.md", ctx.root / "DESIGN.md"]
    if not any(d.exists() and len(_read(d)) > 200 for d in docs):
        f.append("no architecture/design doc (>200 chars) found")
    if not ctx.files():
        f.append("no source files found")
    return f, {"source_files": len(ctx.files())}


def _g_correctness(ctx: GateContext):
    f, markers = [], 0
    if not compileall.compile_dir(str(ctx.root), quiet=2, maxlevels=10):
        f.append("compileall failed: syntax errors present")
    for p in ctx.files():
        if "test" not in p.name:
            markers += len(MARKER.findall(_read(p)))
    if markers:
        f.append(f"{markers} TODO/FIXME/XXX markers in non-test code")
    return f, {"markers": markers}


def _g_tests(ctx: GateContext):
    tests = [p for p in ctx.files() if "test" in p.name]
    count = sum(_read(p).count("def test") for p in tests)
    f = []
    if count < ctx.min_tests:
        f.append(f"only {count} tests, need >= {ctx.min_tests}")
        return f, {"tests": count}
    started = time.time()
    run = run_command(ctx.verify_command, ctx.root, timeout=int(ctx.max_verify_seconds))
    code, out = run["exit_code"], run["output"]
    ctx._verify_seconds = time.time() - started  # shared with reliability gate
    if code != 0:
        f.append(f"verify command failed (exit {code}): {out[-400:]}")
    return f, {"tests": count, "verify_exit": code,
               "verify_seconds": round(ctx._verify_seconds, 2)}


def _g_security(ctx: GateContext):
    f = []
    for p in ctx.files():
        text = _read(p)
        if SECRET.search(text):
            f.append(f"secret-like literal in {p.relative_to(ctx.root)}")
        if "test" not in p.name and DANGEROUS.search(text):
            f.append(f"dangerous call (eval/exec/os.system/shell=True) in "
                     f"{p.relative_to(ctx.root)}")
    return f, {"scanned": len(ctx.files())}


def _g_reliability(ctx: GateContext):
    f = []
    for p in ctx.files():
        text = _read(p)
        if BARE_EXCEPT.search(text):
            f.append(f"bare except in {p.relative_to(ctx.root)}")
        lines = text.count("\n") + 1
        if lines > ctx.max_file_lines:
            f.append(f"{p.relative_to(ctx.root)} is {lines} lines "
                     f"(> {ctx.max_file_lines})")
    secs = getattr(ctx, "_verify_seconds", None)
    if secs is not None and secs > ctx.max_verify_seconds:
        f.append(f"verify took {secs:.1f}s (> {ctx.max_verify_seconds}s budget)")
    return f, {"verify_seconds": secs}


def _g_release(ctx: GateContext):
    f = []
    for name in ("README.md", "CHANGELOG.md", "LICENSE"):
        p = ctx.root / name
        if not p.exists() or len(_read(p)) < 50:
            f.append(f"{name} missing or trivial")
    meta = _read(ctx.root / "pyproject.toml") + _read(ctx.root / "package.json")
    if not re.search(r"version\s*[=:]\s*['\"]?\d+\.\d+", meta):
        f.append("no version declared in pyproject.toml/package.json")
    return f, {}


GATES: list[Gate] = [
    Gate("requirements", "Product reviewer",
         "brief >=20 chars and >=1 acceptance criterion", _g_requirements),
    Gate("architecture", "Architect",
         "architecture doc present, source layout non-empty", _g_architecture),
    Gate("correctness", "Code reviewer",
         "all code compiles, zero TODO/FIXME/XXX in shipped code",
         _g_correctness),
    Gate("tests", "Tester",
         "tests exist and verify command passes when re-run by the gate",
         _g_tests),
    Gate("security", "Security reviewer",
         "no secret literals, no eval/exec/os.system/shell=True", _g_security),
    Gate("reliability", "SRE reviewer",
         "no bare excepts, bounded files, verify inside time budget",
         _g_reliability),
    Gate("release", "Release manager",
         "README, CHANGELOG, LICENSE and a declared version", _g_release),
]


@dataclass
class GateVerdict:
    production_ready: bool
    results: list[GateResult]
    attempts: int

    def summary(self) -> dict:
        return {"production_ready": self.production_ready,
                "attempts": self.attempts,
                "gates": [{"gate": r.gate, "role": r.role, "passed": r.passed,
                           "findings": r.findings, "evidence": r.evidence,
                           "attempt": r.attempt} for r in self.results]}


def run_gates(ctx: GateContext, log: EventLog | None = None,
              fixer: Callable[[GateResult], bool] | None = None,
              max_retries: int = 2) -> GateVerdict:
    """Run all 7 gates in order. On failure: record, route to fixer
    (if given), and re-run from the failed gate. Bounded retries;
    production_ready only when every gate passes in one full pass."""
    if log is None:
        log = EventLog(ctx.root / ".foundry" / "session.jsonl")
    results: list[GateResult] = []
    attempt = 1
    while True:
        results, failed = [], None
        for gate in GATES:
            findings, evidence = gate.check(ctx)
            result = GateResult(gate.id, gate.role, not findings,
                                findings, evidence, attempt)
            results.append(result)
            log.append("gate_result", {"gate": gate.id, "role": gate.role,
                                       "passed": result.passed,
                                       "findings": findings,
                                       "evidence": evidence,
                                       "attempt": attempt})
            if findings:
                failed = result
                break
        if failed is None:
            log.append("production_verdict", {"ready": True, "attempts": attempt})
            return GateVerdict(True, results, attempt)
        if fixer is None or attempt > max_retries:
            log.append("production_verdict",
                       {"ready": False, "attempts": attempt,
                        "blocked_by": failed.gate,
                        "findings": failed.findings})
            return GateVerdict(False, results, attempt)
        log.append("gate_retry", {"gate": failed.gate, "attempt": attempt,
                                  "findings": failed.findings})
        if not fixer(failed):
            log.append("production_verdict",
                       {"ready": False, "attempts": attempt,
                        "blocked_by": failed.gate,
                        "findings": failed.findings + ["fixer made no change"]})
            return GateVerdict(False, results, attempt)
        attempt += 1
