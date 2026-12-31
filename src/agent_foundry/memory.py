# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Persistent memory (Day 7): repo facts, decisions, failure lessons.

A coding agent with no memory re-explores the same repo every run:
where the tests live, which command verifies, what already failed.
Day 7 gives each repo a durable, inspectable memory at
``.foundry/memory.json``:

- **Three kinds only** — ``fact`` (measured repo truth), ``decision``
  (a choice and its reason), ``lesson`` (a failure and what it
  taught). Free-form journaling is refused by shape, not by hope.
- **Retrieved by relevance, capped** — deterministic lexical scoring
  (task terms vs text/tags/files, with the reasons returned), at
  most ``max_items`` entries and ``max_tokens`` estimated tokens
  injected into a run. Irrelevant entries are never injected just
  because they exist; bonuses alone cannot retrieve an entry.
- **Hints, not truth** — retrieved entries are labelled as stored
  hints to verify against the current code. Entries pointing at
  files that no longer exist are flagged ``stale_files`` and
  down-ranked, never silently trusted.
- **Dedupe + supersede** — re-storing the same kind+text reinforces
  the existing entry instead of duplicating it. A new entry with
  the same ``key`` supersedes the old one (decisions change;
  history stays inspectable, retrieval only sees the active one).
- **Secrets are refused** — secret-like content or paths never enter
  the store, and the refusal never echoes the value.
- **Bounded** — text/tag/file caps per entry and a hard entry cap
  with deterministic pruning (superseded first, then least-used
  oldest). The store is written atomically; a corrupt store is
  quarantined to ``memory.json.corrupt-<ts>`` and reported, never
  silently overwritten.
- **Outcomes recorded by the engine** — a verified finish stores a
  fact, a failed run stores a lesson, a reviewer block stores its
  findings. The model may also ``remember``/``recall_memory``
  through policy (recall is read-only; remember is a write).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

KINDS = ("fact", "decision", "lesson")
DEFAULT_MAX_ENTRIES = 500
DEFAULT_MAX_ITEMS = 8
DEFAULT_MAX_TOKENS = 1200
MAX_TEXT_CHARS = 1000
MAX_TAGS = 12
MAX_FILES = 20

_SECRET_CONTENT = re.compile(
    r"(?i)\b(api[_-]?key|secret|password|passwd|access[_-]?token|"
    r"private[_-]?key)\b\s*[:=]\s*['\"][^'\"]{8,}['\"]"
    r"|\bsk-[A-Za-z0-9]{20,}\b"
    r"|\bghp_[A-Za-z0-9]{20,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")
_SECRET_PATH = re.compile(
    r"(^|/)(\.env(\..*)?|id_rsa.*|.*\.pem|.*\.key|credentials.*|"
    r".*secret.*)$", re.I)
_WORD = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "to", "of", "in", "on", "for",
    "with", "is", "are", "be", "this", "that", "it", "as", "at",
    "by", "from", "so", "into", "fix", "make", "add", "update",
})
_FAILURE_WORDS = frozenset({
    "fail", "fails", "failing", "failed", "failure", "bug", "error",
    "broken", "regression", "flaky", "blocked", "crash",
})


class MemoryError(ValueError):
    """Invalid memory operation; the store is left unchanged."""


def contains_secret(text: str) -> bool:
    return bool(_SECRET_CONTENT.search(text or ""))


def _tokens(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower())
            if len(w) > 2 and w not in _STOPWORDS}


def _normalise(text: str) -> str:
    return " ".join((text or "").lower().split())


def _entry_id(kind: str, text: str) -> str:
    digest = hashlib.sha256(
        f"{kind}\n{_normalise(text)}".encode()).hexdigest()
    return f"m-{digest[:12]}"


@dataclass
class MemoryEntry:
    id: str
    kind: str
    text: str
    tags: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    key: str | None = None
    source: str = "operator"
    status: str = "active"            # active | superseded
    superseded_by: str | None = None
    reinforcements: int = 1
    use_count: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    last_used_at: float | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "text": self.text,
            "tags": list(self.tags), "files": list(self.files),
            "key": self.key, "source": self.source,
            "status": self.status,
            "superseded_by": self.superseded_by,
            "reinforcements": self.reinforcements,
            "use_count": self.use_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_used_at": self.last_used_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "MemoryEntry":
        return cls(
            id=str(data["id"]), kind=str(data["kind"]),
            text=str(data["text"]),
            tags=[str(t) for t in data.get("tags") or []],
            files=[str(f) for f in data.get("files") or []],
            key=data.get("key"), source=str(data.get("source",
                                                     "operator")),
            status=str(data.get("status", "active")),
            superseded_by=data.get("superseded_by"),
            reinforcements=int(data.get("reinforcements", 1)),
            use_count=int(data.get("use_count", 0)),
            created_at=float(data.get("created_at", 0)),
            updated_at=float(data.get("updated_at", 0)),
            last_used_at=data.get("last_used_at"))


class MemoryStore:
    """One repo's memory. ``root`` enables stale-file detection."""

    def __init__(self, path: Path, root: Path | None = None,
                 max_entries: int = DEFAULT_MAX_ENTRIES, clock=None):
        if max_entries < 1:
            raise MemoryError("max_entries must be >= 1")
        self.path = Path(path)
        self.root = Path(root) if root is not None else None
        self.max_entries = max_entries
        self._clock = clock or time.time
        self._entries: list[MemoryEntry] | None = None
        self.recovered_from_corrupt: str | None = None

    # -- persistence ---------------------------------------------------
    def _load(self) -> list[MemoryEntry]:
        if self._entries is not None:
            return self._entries
        self._entries = []
        if not self.path.is_file():
            return self._entries
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or \
                    not isinstance(data.get("entries"), list):
                raise ValueError("unknown memory store shape")
            self._entries = [MemoryEntry.from_dict(e)
                             for e in data["entries"]]
        except (OSError, ValueError, KeyError, TypeError):
            # Quarantine, never silently overwrite: the operator can
            # inspect/repair the corrupt file; the run continues with
            # an empty memory and the recovery is reported.
            stamp = int(self._clock())
            quarantine = self.path.with_name(
                f"{self.path.name}.corrupt-{stamp}")
            n = 1
            while quarantine.exists():
                quarantine = self.path.with_name(
                    f"{self.path.name}.corrupt-{stamp}-{n}")
                n += 1
            try:
                os.replace(self.path, quarantine)
                self.recovered_from_corrupt = str(quarantine)
            except OSError:
                self.recovered_from_corrupt = str(self.path)
            self._entries = []
        return self._entries

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(
            {"version": 1,
             "entries": [e.to_dict() for e in self._load()]},
            indent=2, ensure_ascii=False) + "\n"
        tmp = self.path.with_name(f".{self.path.name}.tmp-{os.getpid()}")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, self.path)   # atomic: no half-written store

    # -- validation ------------------------------------------------------
    @staticmethod
    def _validate(kind, text, tags, files, key):
        if kind not in KINDS:
            raise MemoryError(
                f"kind must be one of {', '.join(KINDS)}; got {kind!r}")
        text = " ".join(str(text or "").split())
        if len(text) < 3:
            raise MemoryError("memory text is too short to be useful")
        if len(text) > MAX_TEXT_CHARS:
            raise MemoryError(
                f"memory text over {MAX_TEXT_CHARS} chars; store the "
                "fact, not the transcript")
        if contains_secret(text):
            raise MemoryError(
                "refusing to store secret-like content in memory "
                "(value not echoed)")
        clean_tags = []
        for tag in tags or []:
            tag = str(tag).strip().lower()
            if tag and tag not in clean_tags:
                if len(tag) > 40 or contains_secret(tag):
                    raise MemoryError(f"bad memory tag: {tag[:40]!r}")
                clean_tags.append(tag)
        if len(clean_tags) > MAX_TAGS:
            raise MemoryError(f"at most {MAX_TAGS} tags per entry")
        clean_files = []
        for name in files or []:
            name = str(name).strip()
            if not name or name in clean_files:
                continue
            if name.startswith("/") or ".." in name.split("/"):
                raise MemoryError(
                    f"memory file must be repo-relative: {name!r}")
            if _SECRET_PATH.search(name):
                raise MemoryError(
                    "refusing to reference a secret-like path in "
                    f"memory: {name!r}")
            clean_files.append(name)
        if len(clean_files) > MAX_FILES:
            raise MemoryError(f"at most {MAX_FILES} files per entry")
        if key is not None:
            key = str(key).strip()
            if not key or len(key) > 80:
                raise MemoryError("memory key must be 1..80 chars")
        return text, clean_tags, clean_files, key

    # -- writes ----------------------------------------------------------
    def add(self, kind: str, text: str, tags=None, files=None,
            source: str = "operator", key: str | None = None) -> dict:
        text, tags, files, key = self._validate(
            kind, text, tags, files, key)
        entries = self._load()
        now = float(self._clock())
        entry_id = _entry_id(kind, text)
        superseded = None
        for entry in entries:
            if entry.id == entry_id:
                # Same kind+text: reinforce, merge metadata, reactivate.
                entry.tags = sorted(set(entry.tags) | set(tags))
                entry.files = sorted(set(entry.files) | set(files))
                entry.reinforcements += 1
                entry.updated_at = now
                entry.status, entry.superseded_by = "active", None
                if key:
                    entry.key = key
                superseded = self._supersede_key(entry, now)
                pruned = self._prune(keep=entry.id)
                self._save()
                return {"entry": entry.to_dict(), "created": False,
                        "reinforced": True, "superseded": superseded,
                        "pruned": pruned}
        entry = MemoryEntry(
            id=entry_id, kind=kind, text=text, tags=tags, files=files,
            key=key, source=str(source or "operator"),
            created_at=now, updated_at=now)
        entries.append(entry)
        superseded = self._supersede_key(entry, now)
        pruned = self._prune(keep=entry.id)
        self._save()
        return {"entry": entry.to_dict(), "created": True,
                "reinforced": False, "superseded": superseded,
                "pruned": pruned}

    def _supersede_key(self, winner: MemoryEntry, now: float):
        if not winner.key:
            return None
        superseded = []
        for entry in self._load():
            if entry.id != winner.id and entry.key == winner.key \
                    and entry.status == "active":
                entry.status = "superseded"
                entry.superseded_by = winner.id
                entry.updated_at = now
                superseded.append(entry.id)
        return superseded or None

    def _prune(self, keep: str) -> list[str]:
        entries = self._load()
        pruned = []
        while len(entries) > self.max_entries:
            candidates = [e for e in entries if e.id != keep]
            if not candidates:
                break
            # Superseded first, then least reinforced/used, oldest.
            victim = min(candidates, key=lambda e: (
                0 if e.status == "superseded" else 1,
                e.reinforcements + e.use_count, e.updated_at, e.id))
            entries.remove(victim)
            pruned.append(victim.id)
        return pruned

    def forget(self, entry_id: str) -> dict:
        entries = self._load()
        matches = [e for e in entries
                   if e.id == entry_id or e.id.startswith(entry_id)]
        if not matches:
            raise MemoryError(f"no memory entry matching {entry_id!r}")
        if len(matches) > 1 and all(e.id != entry_id for e in matches):
            raise MemoryError(
                f"ambiguous memory id prefix {entry_id!r}: "
                f"{len(matches)} entries match")
        victim = next((e for e in matches if e.id == entry_id),
                      matches[0])
        entries.remove(victim)
        self._save()
        return victim.to_dict()

    # -- reads -----------------------------------------------------------
    def list(self, kind: str | None = None,
             include_superseded: bool = False) -> list[dict]:
        if kind is not None and kind not in KINDS:
            raise MemoryError(f"kind must be one of {', '.join(KINDS)}")
        out = [e.to_dict() for e in self._load()
               if (include_superseded or e.status == "active")
               and (kind is None or e.kind == kind)]
        return sorted(out, key=lambda e: (-e["updated_at"], e["id"]))

    def stats(self) -> dict:
        entries = self._load()
        by_kind = {k: 0 for k in KINDS}
        for entry in entries:
            if entry.status == "active":
                by_kind[entry.kind] += 1
        return {
            "path": str(self.path), "entries": len(entries),
            "active": sum(by_kind.values()),
            "superseded": sum(1 for e in entries
                              if e.status == "superseded"),
            "by_kind": by_kind, "max_entries": self.max_entries,
            "recovered_from_corrupt": self.recovered_from_corrupt,
        }

    def search(self, query: str, max_items: int = DEFAULT_MAX_ITEMS,
               max_tokens: int = DEFAULT_MAX_TOKENS, kinds=None,
               touch: bool = True) -> list[dict]:
        """Relevant active entries, best first, hard-capped.

        Deterministic for a given store+query+clock. A hit needs
        real lexical relevance (text/tag/file overlap); recency and
        reinforcement only break near-ties.
        """
        if max_items < 1 or max_tokens < 1:
            raise MemoryError("memory caps must be >= 1")
        if kinds is not None:
            bad = [k for k in kinds if k not in KINDS]
            if bad:
                raise MemoryError(f"unknown memory kind(s): {bad}")
        query_tokens = _tokens(query)
        if not query_tokens:
            return []
        now = float(self._clock())
        scored = []
        for entry in self._load():
            if entry.status != "active":
                continue
            if kinds is not None and entry.kind not in kinds:
                continue
            reasons, score = [], 0.0
            text_hits = sorted(query_tokens & _tokens(entry.text))
            if text_hits:
                score += 2.0 * len(text_hits)
                reasons.append(f"text:{','.join(text_hits)}")
            tag_hits = sorted(
                t for t in entry.tags
                if _tokens(t) & query_tokens or t in query_tokens)
            if tag_hits:
                score += 4.0 * len(tag_hits)
                reasons.append(f"tag:{','.join(tag_hits)}")
            file_hits = []
            for name in entry.files:
                parts = _tokens(name.replace("/", " ").replace(".", " "))
                if parts & query_tokens or \
                        Path(name).name.lower() in (query or "").lower():
                    file_hits.append(name)
            if file_hits:
                score += 4.0 * len(file_hits)
                reasons.append(f"file:{','.join(file_hits)}")
            if score <= 0:
                continue    # bonuses never retrieve the irrelevant
            if entry.kind == "lesson" and \
                    query_tokens & _FAILURE_WORDS:
                score += 2.0
                reasons.append("lesson-for-failure-task")
            bonus = min(3, entry.reinforcements - 1) \
                + min(2, entry.use_count // 3)
            if bonus:
                score += float(bonus)
                reasons.append(f"reinforced:+{bonus}")
            age_days = max(0.0, (now - entry.updated_at) / 86400.0)
            if age_days < 7:
                score += 1.0
                reasons.append("recent")
            elif age_days < 30:
                score += 0.5
            stale = []
            if self.root is not None:
                stale = [f for f in entry.files
                         if not (self.root / f).exists()]
            if stale:
                score *= 0.5
                reasons.append("stale-file-downranked")
            scored.append((entry, round(score, 3), reasons, stale))
        scored.sort(key=lambda s: (-s[1], -s[0].updated_at, s[0].id))

        hits, used_tokens = [], 0
        for entry, score, reasons, stale in scored:
            if len(hits) >= max_items:
                break
            hit = {**entry.to_dict(), "score": score,
                   "reasons": reasons, "stale_files": stale}
            cost = max(1, len(json.dumps(hit)) // 4)
            if used_tokens + cost > max_tokens:
                if hits:
                    continue        # a smaller later hit may fit
                # First hit alone over budget: truncate its text to
                # fit rather than injecting nothing or everything.
                keep = max(40, max_tokens * 4 - 400)
                hit["text"] = hit["text"][:keep] + "…[truncated]"
                hit["truncated"] = True
                cost = max_tokens
            hits.append(hit)
            used_tokens += cost
        if touch and hits:
            by_id = {e.id: e for e in self._load()}
            for hit in hits:
                entry = by_id[hit["id"]]
                entry.use_count += 1
                entry.last_used_at = now
            self._save()
        return hits

    # -- engine-recorded outcomes -----------------------------------------
    def record_outcome(self, task: str, status: str, summary: str,
                       verify_command: str | None = None,
                       changed_files=None, role: str | None = None,
                       first_error: str | None = None) -> dict | None:
        """Verified finish -> fact; anything else -> lesson.

        Returns the add() result, or None if the outcome text was
        refused (e.g. secret-like) — memory must never fail a run.
        """
        task = " ".join(str(task or "").split())[:300]
        summary = " ".join(str(summary or "").split())[:300]
        files = [f for f in (changed_files or [])
                 if not f.startswith(".foundry/")
                 and not f.startswith("/") and ".." not in f.split("/")
                 and not _SECRET_PATH.search(f)][:MAX_FILES]
        try:
            if status == "done":
                proof = (f"verified by `{verify_command}`"
                         if verify_command else
                         "completed without a verify command")
                return self.add(
                    "fact",
                    f"Verified outcome: {task} — {summary} ({proof})",
                    tags=["verified", *( [role] if role else [])],
                    files=files, source="engine")
            text = f"Run ended {status}: {task} — {summary}"
            if first_error:
                text += f" First error: {first_error[:200]}"
            return self.add(
                "lesson", text,
                tags=[status.replace("_", "-"),
                      *([role] if role else [])],
                files=files, source="engine")
        except MemoryError:
            return None


def default_store(root: Path, task_worktree: dict | None = None,
                  **kwargs) -> MemoryStore:
    """Memory lives in the repo, not the task worktree, so it
    survives worktree removal and is shared across tasks."""
    base = Path(root)
    if task_worktree and task_worktree.get("repo"):
        base = Path(task_worktree["repo"])
    return MemoryStore(base / ".foundry" / "memory.json",
                       root=Path(root), **kwargs)
