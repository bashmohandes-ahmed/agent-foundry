# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Model routing + cost ledger (Day 6).

One strong model doing everything is the most expensive way to run
an agent: most steps are search/read, where a cheap model is just
as good, while patching and reviewing are where quality actually
decides the outcome. Routing is therefore enforced by the engine,
not suggested to the model:

- **Research is cheap.** While a role is only proposing read-only
  tools (list/read/search/index/git status/test discovery), calls
  go to the cheap model.
- **Consequences are strong.** The moment the cheap model proposes
  a consequential tool — any write, any exec, `finish`,
  `submit_review`, or an unknown tool — that proposal is
  *discarded, never executed*, and the strong model is asked the
  same question. Its action is the authoritative one. A cheap
  model can therefore never land a patch or approve one, however
  confident it sounds.
- **Review is always strong.** The reviewer role never touches the
  cheap model; judging a diff is the highest-leverage call in a run.
- **Recovery is strong.** After an error, a policy denial, or a
  rejected finish, the next call goes strong — cheap models loop
  on failures; strong models change strategy.
- **Large context is strong.** Past a size threshold the task has
  outgrown the cheap tier and every further call is strong.
- **Revision rounds start strong.** A coder sent back by the
  reviewer opens with the strong model, not another cheap guess.

Every call — accepted, discarded, or failed — is written to a
**cost ledger** priced in integer micro-USD (no float drift):
per role, per model, per tier, with the routing reason. Prices are
operator-supplied; a model with no price is recorded as *unpriced*
and its cost is reported as unknown, never as $0. Hard caps
(total and/or per role) stop the run cleanly with
`cost_budget_exhausted`; a cap combined with unpriced models is
refused up front unless the operator explicitly allows it, because
a cap you cannot measure is not a cap. The ledger also estimates
net savings versus running every accepted cheap call on the strong
model, minus what discarded cheap proposals cost — labelled an
estimate, since the counterfactual is unobservable.

Routing never downgrades: there is no path where a write or a
review falls back to the cheap model because the strong one is
expensive or erroring. If the strong model fails, the run fails
loudly instead of quietly getting worse.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

CHEAP = "cheap"
STRONG = "strong"

# Read-only tools a cheap model may drive directly. Mirrors
# roles.READ_TOOLS; duplicated here to avoid an import cycle
# (roles -> agent -> routing). A test asserts the two stay in sync.
RESEARCH_TOOLS = frozenset({
    "list_files", "read_file", "search", "index", "git_status",
    "git_diff", "patch_history", "discover_tests", "affected_tests",
    "worktree_status", "recall_memory",
    "web_search", "fetch_url",
})

DEFAULT_LARGE_CONTEXT_CHARS = 60_000
_REVISION_MARKER = "reviewer BLOCKED"


class RoutingError(RuntimeError):
    """Routing/provider failure that ends a run cleanly."""


class CostBudgetExceeded(RoutingError):
    """A cost cap was already reached before the next model call."""


# --------------------------------------------------------------- pricing

def parse_usd_to_micro(text: str) -> int:
    """'2.50' -> 2_500_000 micro-USD. Exact; >6dp or negative fails."""
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation as exc:
        raise RoutingError(f"not a USD amount: {text!r}") from exc
    if not value.is_finite() or value < 0:
        raise RoutingError(f"USD amount must be finite and >= 0: {text!r}")
    micro = value * 1_000_000
    if micro != micro.to_integral_value():
        raise RoutingError(
            f"USD amount has sub-micro precision: {text!r}")
    return int(micro)


def format_usd(micro: int | None) -> str | None:
    if micro is None:
        return None
    return f"${micro / 1_000_000:.6f}"


@dataclass(frozen=True)
class ModelPrice:
    """USD per 1M tokens, stored as integer micro-USD per 1M."""
    input_micro_per_million: int
    output_micro_per_million: int

    def __post_init__(self):
        if self.input_micro_per_million < 0 or \
                self.output_micro_per_million < 0:
            raise RoutingError("model prices must be >= 0")

    @classmethod
    def from_usd_per_million(cls, input_usd: str,
                             output_usd: str) -> "ModelPrice":
        return cls(parse_usd_to_micro(input_usd),
                   parse_usd_to_micro(output_usd))

    def cost_micro(self, input_tokens: int, output_tokens: int) -> int:
        """Exact integer cost, rounded up to the next micro-USD."""
        total = (input_tokens * self.input_micro_per_million
                 + output_tokens * self.output_micro_per_million)
        return -(-total // 1_000_000)  # ceil for non-negative ints

    def to_dict(self) -> dict:
        return {
            "input_usd_per_million":
                format_usd(self.input_micro_per_million),
            "output_usd_per_million":
                format_usd(self.output_micro_per_million)}


@dataclass(frozen=True)
class ModelSpec:
    name: str
    tier: str                       # CHEAP | STRONG
    price: ModelPrice | None = None  # None = unpriced, cost unknown

    def __post_init__(self):
        if self.tier not in (CHEAP, STRONG):
            raise RoutingError(f"unknown model tier: {self.tier!r}")
        if not self.name.strip():
            raise RoutingError("model name must not be empty")

    def to_dict(self) -> dict:
        return {"model": self.name, "tier": self.tier,
                "price": self.price.to_dict() if self.price else None}


# ------------------------------------------------------------ cost ledger

@dataclass
class CostLedger:
    """Append-only record of every model call and what it cost.

    Caps are checked *before* each call against known spend: the
    call that crosses a cap completes (its cost is only known
    afterwards) and the next call is refused. `over_cap` in the
    summary says so plainly instead of pretending the cap held.
    """
    total_cap_micro: int | None = None
    role_caps_micro: dict[str, int] = field(default_factory=dict)
    allow_unpriced: bool = False
    entries: list[dict] = field(default_factory=list)
    _strong_price: ModelPrice | None = None

    def __post_init__(self):
        if self.total_cap_micro is not None and self.total_cap_micro <= 0:
            raise RoutingError("total cost cap must be > 0")
        for role, cap in self.role_caps_micro.items():
            if cap <= 0:
                raise RoutingError(f"cost cap for {role} must be > 0")

    @property
    def has_caps(self) -> bool:
        return self.total_cap_micro is not None or bool(self.role_caps_micro)

    def register_strong_price(self, price: ModelPrice | None) -> None:
        """Savings counterfactual needs one strong price; two
        different ones would make the estimate meaningless."""
        if price is None:
            return
        if self._strong_price is not None and self._strong_price != price:
            raise RoutingError(
                "conflicting strong-model prices registered on one "
                "ledger; savings estimate would be meaningless")
        self._strong_price = price

    def check_caps(self, role: str) -> None:
        known = self._known_cost()
        if self.total_cap_micro is not None and known >= self.total_cap_micro:
            raise CostBudgetExceeded(
                f"total cost cap reached: {format_usd(known)} spent "
                f"of {format_usd(self.total_cap_micro)} cap")
        cap = self.role_caps_micro.get(role)
        if cap is not None:
            role_known = self._known_cost(role=role)
            if role_known >= cap:
                raise CostBudgetExceeded(
                    f"cost cap for role {role} reached: "
                    f"{format_usd(role_known)} spent of "
                    f"{format_usd(cap)} cap")

    def record(self, *, role: str, spec: ModelSpec, reason: str,
               input_tokens: int, output_tokens: int,
               discarded: bool = False, failed: bool = False,
               error: str = "", escalated_from: str = "") -> dict:
        cost = (spec.price.cost_micro(input_tokens, output_tokens)
                if spec.price is not None and not failed else None)
        entry = {
            "seq": len(self.entries) + 1,
            "role": role,
            "model": spec.name,
            "tier": spec.tier,
            "reason": reason,
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
            "cost_micro_usd": cost,
            "cost_usd": format_usd(cost),
            "discarded": discarded,
            "failed": failed,
            "error": error,
            "escalated_from": escalated_from,
        }
        self.entries.append(entry)
        return entry

    def _known_cost(self, role: str | None = None) -> int:
        return sum(e["cost_micro_usd"] for e in self.entries
                   if e["cost_micro_usd"] is not None
                   and (role is None or e["role"] == role))

    @staticmethod
    def _bucket(entries: list[dict]) -> dict:
        known = sum(e["cost_micro_usd"] for e in entries
                    if e["cost_micro_usd"] is not None)
        return {
            "calls": len(entries),
            "accepted_calls": sum(1 for e in entries
                                  if not e["discarded"]
                                  and not e["failed"]),
            "discarded_calls": sum(1 for e in entries if e["discarded"]),
            "failed_calls": sum(1 for e in entries if e["failed"]),
            "unpriced_calls": sum(1 for e in entries
                                  if e["cost_micro_usd"] is None
                                  and not e["failed"]),
            "input_tokens": sum(e["input_tokens"] for e in entries),
            "output_tokens": sum(e["output_tokens"] for e in entries),
            "known_cost_micro_usd": known,
            "known_cost_usd": format_usd(known),
        }

    def summary(self) -> dict:
        def grouped(key: str) -> dict:
            out: dict[str, list[dict]] = {}
            for e in self.entries:
                out.setdefault(e[key], []).append(e)
            return {name: self._bucket(items)
                    for name, items in sorted(out.items())}

        known = self._known_cost()
        savings = None
        if self._strong_price is not None:
            gross = 0
            priced = True
            for e in self.entries:
                if e["tier"] != CHEAP or e["failed"]:
                    continue
                if e["cost_micro_usd"] is None:
                    priced = False
                    break
                if e["discarded"]:
                    gross -= e["cost_micro_usd"]
                else:
                    gross += (self._strong_price.cost_micro(
                        e["input_tokens"], e["output_tokens"])
                        - e["cost_micro_usd"])
            savings = gross if priced else None
        return {
            **self._bucket(self.entries),
            "by_role": grouped("role"),
            "by_model": grouped("model"),
            "by_tier": grouped("tier"),
            "total_cap_micro_usd": self.total_cap_micro,
            "total_cap_usd": format_usd(self.total_cap_micro),
            "role_caps_micro_usd": dict(self.role_caps_micro),
            "over_cap": bool(
                self.total_cap_micro is not None
                and known > self.total_cap_micro),
            "estimated_net_savings_micro_usd": savings,
            "estimated_net_savings_usd": format_usd(savings),
            "entries": list(self.entries),
        }


# --------------------------------------------------------- routing rules

@dataclass(frozen=True)
class RouteDecision:
    tier: str
    reason: str

    def to_dict(self) -> dict:
        return {"tier": self.tier, "reason": self.reason}


def classify_proposal(tool: str) -> str:
    """'research' if a cheap model may drive it, else 'consequential'."""
    return "research" if tool in RESEARCH_TOOLS else "consequential"


def _last_observation_failed(history: list[dict]) -> bool:
    for item in reversed(history):
        obs = item.get("observation") if isinstance(item, dict) else None
        if isinstance(obs, dict):
            return bool(obs.get("error") or obs.get("denied"))
    return False


def decide_route(role: str | None, task: str, history: list[dict],
                 large_context_chars: int =
                 DEFAULT_LARGE_CONTEXT_CHARS) -> RouteDecision:
    """Which tier makes the *next* call, before any proposal exists.

    Pure and deterministic: same role/task/history, same decision.
    A cheap decision is provisional — if the cheap model then
    proposes a consequential tool, the proposal is discarded and
    the strong model re-asked (see RoutedProvider)."""
    if role == "reviewer":
        return RouteDecision(STRONG, "review_always_strong")
    if _last_observation_failed(history):
        return RouteDecision(STRONG, "recovery_after_failure")
    if _REVISION_MARKER in (task or "") and len(history) <= 1:
        return RouteDecision(STRONG, "revision_round")
    size = len(task or "") + sum(
        len(json.dumps(h, default=str)) for h in history)
    if size > large_context_chars:
        return RouteDecision(STRONG, "large_context")
    return RouteDecision(CHEAP, "research")


ROUTING_RULES = (
    ("review_always_strong",
     "reviewer role: every call strong; judging a diff is never "
     "delegated to the cheap tier"),
    ("recovery_after_failure",
     "last observation was an error/denial: next call strong"),
    ("revision_round",
     "coder sent back by the reviewer: round opens strong"),
    ("large_context",
     f"task+history over {DEFAULT_LARGE_CONTEXT_CHARS} chars: strong"),
    ("research",
     "otherwise cheap; read-only proposals are accepted as-is"),
    ("escalated_proposal",
     "cheap model proposed a write/exec/finish/review/unknown tool: "
     "proposal discarded, strong model re-asked, its action wins"),
    ("cheap_provider_error",
     "cheap call raised: strong model asked instead (never the "
     "reverse — a strong failure ends the run, no silent downgrade)"),
)


# --------------------------------------------------------- routed provider

class RoutedProvider:
    """Wraps a cheap + a strong provider behind the agent protocol.

    `role` attributes every ledger entry (planner/coder/reviewer,
    or 'agent' for a single-agent run). Providers sharing one
    ledger give one per-role spend table for the whole team run.
    """

    def __init__(self, cheap_provider, strong_provider,
                 cheap: ModelSpec, strong: ModelSpec,
                 ledger: CostLedger | None = None,
                 role: str | None = None,
                 large_context_chars: int =
                 DEFAULT_LARGE_CONTEXT_CHARS):
        if cheap.tier != CHEAP or strong.tier != STRONG:
            raise RoutingError(
                "RoutedProvider needs one cheap and one strong spec")
        for provider, spec in ((cheap_provider, cheap),
                               (strong_provider, strong)):
            actual = getattr(provider, "model", None)
            if actual is not None and actual != spec.name:
                raise RoutingError(
                    f"provider model {actual!r} does not match spec "
                    f"{spec.name!r}; the ledger would lie")
        self.cheap_provider = cheap_provider
        self.strong_provider = strong_provider
        self.cheap = cheap
        self.strong = strong
        self.ledger = ledger if ledger is not None else CostLedger()
        self.ledger.register_strong_price(strong.price)
        if self.ledger.has_caps and not self.ledger.allow_unpriced:
            unpriced = [s.name for s in (cheap, strong)
                        if s.price is None]
            if unpriced:
                raise RoutingError(
                    "cost cap set but model(s) unpriced: "
                    f"{', '.join(unpriced)}; supply prices or "
                    "explicitly allow unpriced calls")
        self.role = role or "agent"
        self.large_context_chars = large_context_chars
        self.name = f"routed:{cheap.name}->{strong.name}"
        self._events: list[dict] = []

    def drain_events(self) -> list[dict]:
        """Ledger entries since the last drain, for the event log."""
        events, self._events = self._events, []
        return events

    def _call(self, provider, spec: ModelSpec, task, history,
              reason: str, escalated_from: str = ""):
        self.ledger.check_caps(self.role)
        try:
            reply = provider.next(task, history)
        except Exception as exc:  # provider boundary: record, re-raise
            entry = self.ledger.record(
                role=self.role, spec=spec, reason=reason,
                input_tokens=0, output_tokens=0, failed=True,
                error=f"{type(exc).__name__}: {exc}"[:300],
                escalated_from=escalated_from)
            self._events.append(entry)
            raise
        return reply

    def _record(self, spec: ModelSpec, reply, reason: str,
                discarded: bool = False, escalated_from: str = "") -> dict:
        entry = self.ledger.record(
            role=self.role, spec=spec, reason=reason,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            discarded=discarded, escalated_from=escalated_from)
        self._events.append(entry)
        return entry

    @staticmethod
    def _annotate(reply, spec: ModelSpec, reason: str,
                  cost_micro: int | None):
        reply.model = spec.name
        reply.tier = spec.tier
        reply.route_reason = reason
        reply.cost_micro_usd = cost_micro
        return reply

    def next(self, task: str, history: list[dict]):
        decision = decide_route(self.role, task, history,
                                self.large_context_chars)
        if decision.tier == STRONG:
            try:
                reply = self._call(self.strong_provider, self.strong,
                                   task, history, decision.reason)
            except CostBudgetExceeded:
                raise
            except Exception as exc:
                raise RoutingError(
                    f"strong model {self.strong.name} failed "
                    f"({decision.reason}): {exc}") from exc
            entry = self._record(self.strong, reply, decision.reason)
            return self._annotate(reply, self.strong, decision.reason,
                                  entry["cost_micro_usd"])

        # Cheap first; its proposal decides whether it stands.
        try:
            reply = self._call(self.cheap_provider, self.cheap,
                               task, history, decision.reason)
        except CostBudgetExceeded:
            raise
        except Exception:
            note = {"routing_escalation": {
                "reason": "cheap_provider_error",
                "cheap_model": self.cheap.name}}
            try:
                strong_reply = self._call(
                    self.strong_provider, self.strong, task,
                    history + [note], "cheap_provider_error",
                    escalated_from=self.cheap.name)
            except CostBudgetExceeded:
                raise
            except Exception as exc:
                raise RoutingError(
                    f"cheap model {self.cheap.name} and strong model "
                    f"{self.strong.name} both failed: {exc}") from exc
            entry = self._record(self.strong, strong_reply,
                                 "cheap_provider_error",
                                 escalated_from=self.cheap.name)
            return self._annotate(strong_reply, self.strong,
                                  "cheap_provider_error",
                                  entry["cost_micro_usd"])

        tool = str(reply.action.get("tool", ""))
        if classify_proposal(tool) == "research":
            entry = self._record(self.cheap, reply, decision.reason)
            return self._annotate(reply, self.cheap, decision.reason,
                                  entry["cost_micro_usd"])

        # Consequential proposal from the cheap tier: discard it.
        # The strong model sees that a proposal was made (tool name
        # only — cheap args are not trusted input) and decides.
        discarded = self._record(
            self.cheap, reply, f"escalated_proposal:{tool}",
            discarded=True)
        note = {"routing_escalation": {
            "reason": "escalated_proposal",
            "cheap_model": self.cheap.name,
            "proposed_tool": tool,
            "note": "cheap proposal discarded unexecuted; "
                    "you decide the action"}}
        try:
            strong_reply = self._call(
                self.strong_provider, self.strong, task,
                history + [note], f"escalated_proposal:{tool}",
                escalated_from=self.cheap.name)
        except CostBudgetExceeded:
            raise
        except Exception as exc:
            raise RoutingError(
                f"strong model {self.strong.name} failed after "
                f"escalating cheap proposal {tool!r}: {exc}") from exc
        entry = self._record(self.strong, strong_reply,
                             f"escalated_proposal:{tool}",
                             escalated_from=self.cheap.name)
        # The step's token budget pays for both calls — routing is
        # not a way to hide spend from the budget.
        strong_reply.input_tokens += reply.input_tokens
        strong_reply.output_tokens += reply.output_tokens
        total_cost = (
            entry["cost_micro_usd"] + discarded["cost_micro_usd"]
            if entry["cost_micro_usd"] is not None
            and discarded["cost_micro_usd"] is not None else None)
        return self._annotate(
            strong_reply, self.strong, f"escalated_proposal:{tool}",
            total_cost)
