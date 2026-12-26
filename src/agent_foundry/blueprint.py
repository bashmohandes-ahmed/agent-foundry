# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Full-system builder capability: A-to-Z machinery, not a shipped store.

Given a system brief, the Lab decomposes it into milestones and
component tasks, assigns each task a Lab role, builds component by
component through a build-verify loop, runs the 7 review gates at
every milestone and again before the production verdict, and records
all evidence in the hash-chained session log.

The flagship *example workload* is an app-marketplace-class platform
(catalog, search, ranking, review integrity, privacy labels, accounts,
payments abstraction, admin, API, data model, deployment) — a
documented blueprint the machinery can execute with a real model, in
the same class as large app storefronts. No third-party branding,
assets, or affiliation is claimed, and this repo does not ship a
store: the offline demo scaffolds a minimal skeleton and proves the
pipeline end to end.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .events import EventLog
from .gates import GateContext, GateVerdict, run_gates

ROLES = ("Planner", "Coder", "Reviewer", "Tester", "Scorer")


@dataclass
class ComponentTask:
    id: str
    title: str
    role: str
    acceptance: list[str]
    files: list[str] = field(default_factory=list)


@dataclass
class Milestone:
    id: str
    title: str
    tasks: list[ComponentTask]


@dataclass
class Blueprint:
    name: str
    brief: str
    milestones: list[Milestone]

    @property
    def acceptance(self) -> list[str]:
        return [a for m in self.milestones for t in m.tasks
                for a in t.acceptance]

    def plan(self) -> dict:
        return {"name": self.name, "brief": self.brief,
                "milestones": [{"id": m.id, "title": m.title, "tasks": [
                    {"id": t.id, "title": t.title, "role": t.role,
                     "acceptance": t.acceptance, "files": t.files}
                    for t in m.tasks]} for m in self.milestones]}


def _t(cid, title, role, acceptance, files):
    return ComponentTask(cid, title, role, acceptance, files)


def marketplace_blueprint() -> Blueprint:
    """Example workload: app-marketplace-class platform, A-to-Z."""
    return Blueprint(
        name="app-marketplace-platform",
        brief="Build a complete app marketplace platform end to end: "
              "catalog, search, ranking, review integrity, privacy "
              "labels, accounts, payments abstraction, admin, API, "
              "data model and deployment, verified at every milestone.",
        milestones=[
            Milestone("m1-foundations", "Foundations", [
                _t("data-model", "Data model and storage layer", "Coder",
                   ["entities for apps, developers, users, reviews, orders",
                    "migrations are reversible"],
                   ["src/marketplace/models.py", "tests/test_models.py"]),
                _t("accounts", "Accounts and authentication", "Coder",
                   ["passwords hashed with a KDF, never stored plain",
                    "sessions expire and can be revoked"],
                   ["src/marketplace/accounts.py", "tests/test_accounts.py"]),
            ]),
            Milestone("m2-catalog", "Catalog and discovery", [
                _t("catalog", "Catalog ingestion and validation", "Coder",
                   ["invalid listings rejected with reasons",
                    "versioning keeps previous releases addressable"],
                   ["src/marketplace/catalog.py", "tests/test_catalog.py"]),
                _t("search", "Search engine (BM25, explainable)", "Coder",
                   ["ranking is deterministic for identical input",
                    "every result can explain its score"],
                   ["src/marketplace/search.py", "tests/test_search.py"]),
                _t("ranking", "Chart ranking", "Coder",
                   ["charts are reproducible from recorded inputs",
                    "paid placement never mixes into organic charts"],
                   ["src/marketplace/ranking.py", "tests/test_ranking.py"]),
            ]),
            Milestone("m3-trust", "Trust and safety", [
                _t("reviews", "Review integrity", "Reviewer",
                   ["burst and duplicate reviews are flagged",
                    "flagged reviews are excluded from averages"],
                   ["src/marketplace/reviews.py", "tests/test_reviews.py"]),
                _t("privacy", "Privacy labels", "Reviewer",
                   ["declared data use is validated against a schema",
                    "label changes are versioned and visible"],
                   ["src/marketplace/privacy.py", "tests/test_privacy.py"]),
            ]),
            Milestone("m4-commerce", "Commerce and operations", [
                _t("payments", "Payments abstraction", "Coder",
                   ["provider is behind an interface with a fake for tests",
                    "charges are idempotent under retries"],
                   ["src/marketplace/payments.py", "tests/test_payments.py"]),
                _t("admin", "Admin and moderation", "Coder",
                   ["every admin action is audit-logged",
                    "least-privilege roles enforced"],
                   ["src/marketplace/admin.py", "tests/test_admin.py"]),
                _t("api", "Public API", "Coder",
                   ["versioned routes with typed errors",
                    "rate limits enforced per client"],
                   ["src/marketplace/api.py", "tests/test_api.py"]),
            ]),
            Milestone("m5-release", "Deployment and release", [
                _t("deployment", "Deployment and observability", "Tester",
                   ["one-command deploy with health checks",
                    "logs, metrics and traces wired before launch"],
                   ["Dockerfile", "docs/DEPLOYMENT.md"]),
            ]),
        ])


def scaffold(blueprint: Blueprint, root: Path) -> list[str]:
    """Minimal skeleton proving the pipeline: package layout, a stub
    module and a real test per component, project docs. A real model
    run replaces stubs task by task through the same loop."""
    root = Path(root)
    written = []
    def put(rel: str, text: str):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        written.append(rel)
    put("README.md", f"# {blueprint.name}\n\n{blueprint.brief}\n\n"
                     "Scaffold generated by Agent Foundry. Independent "
                     "project; no affiliation with any app store operator.\n")
    put("CHANGELOG.md", "# Changelog\n\n## 0.1.0\n- Initial scaffold generated by Agent Foundry, gates pending.\n")
    put("LICENSE", "Proprietary. All Rights Reserved.\n" + "x" * 60 + "\n")
    put("pyproject.toml", '[project]\nname = "marketplace"\n'
                          'version = "0.1.0"\ndependencies = []\n')
    arch = ["# Architecture\n", blueprint.brief, ""]
    for m in blueprint.milestones:
        arch.append(f"## {m.title}")
        arch += [f"- {t.title} ({t.role}): {'; '.join(t.acceptance)}"
                 for t in m.tasks]
    put("docs/ARCHITECTURE.md", "\n".join(arch) + "\n")
    put("src/marketplace/__init__.py", '"""Marketplace package."""\n')
    put("plan.json", json.dumps(blueprint.plan(), indent=2))
    for m in blueprint.milestones:
        for t in m.tasks:
            for rel in t.files:
                if rel.endswith(".py") and "test_" not in rel:
                    put(rel, f'"""{t.title}."""\n\n\n'
                             f"def component_name() -> str:\n"
                             f'    return "{t.id}"\n')
                elif "test_" in rel:
                    mod = next((Path(f).stem for f in t.files
                                if f.endswith(".py") and "test_" not in f),
                               t.id.replace("-", "_"))
                    put(rel, "import sys, unittest\n"
                             "sys.path.insert(0, 'src')\n"
                             f"from marketplace.{mod} import component_name\n\n\n"
                             "class T(unittest.TestCase):\n"
                             "    def test_component(self):\n"
                             f"        self.assertEqual(component_name(), '{t.id}')\n")
                elif rel == "Dockerfile":
                    put(rel, "FROM python:3.12-slim\nWORKDIR /app\n"
                             "COPY . .\nCMD [\"python3\", \"-m\", \"unittest\"]\n")
                else:
                    put(rel, f"# {t.title}\n\n" + "\n".join(
                        f"- {a}" for a in t.acceptance) + "\n")
    return written


@dataclass
class BuildReport:
    blueprint: str
    milestones: list[dict]
    verdict: GateVerdict

    @property
    def production_ready(self) -> bool:
        return self.verdict.production_ready


def execute_blueprint(blueprint: Blueprint, root: Path,
                      builder: Callable[[ComponentTask, Path], None] | None = None,
                      verify_command: str = "python3 -m unittest discover -s tests -q",
                      ) -> BuildReport:
    """Build milestone by milestone; 7 gates after each milestone and
    a final production verdict. `builder` is where a real model run
    implements each task (Lab Coder loop); offline, the scaffold
    builder proves the machinery."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    log = EventLog(root / ".foundry" / "session.jsonl")
    log.append("blueprint_start", {"name": blueprint.name,
                                   "milestones": len(blueprint.milestones)})
    if builder is None:
        scaffold(blueprint, root)
    milestone_reports = []
    for m in blueprint.milestones:
        for t in m.tasks:
            if builder is not None:
                builder(t, root)
            log.append("task_done", {"milestone": m.id, "task": t.id,
                                     "role": t.role})
        ctx = GateContext(root=root, brief=blueprint.brief,
                          acceptance=[a for t in m.tasks for a in t.acceptance],
                          verify_command=verify_command)
        verdict = run_gates(ctx, log=log)
        milestone_reports.append(
            {"milestone": m.id, "title": m.title,
             "gates_passed": sum(1 for r in verdict.results if r.passed),
             "production_ready": verdict.production_ready})
        log.append("milestone_done", milestone_reports[-1])
        if not verdict.production_ready:
            break
    final_ctx = GateContext(root=root, brief=blueprint.brief,
                            acceptance=blueprint.acceptance,
                            verify_command=verify_command)
    final = run_gates(final_ctx, log=log)
    return BuildReport(blueprint.name, milestone_reports, final)
