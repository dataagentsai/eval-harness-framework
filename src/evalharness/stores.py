"""Stores by role, and the planner that routes a question to one (T31).

A platform keeps an agent's telemetry in one store or in several. App Insights
holds every span and is asked for totals too; an open stack sends spans to
Langfuse and counters to Prometheus. The checks and the questions must not
change between them, so nothing here names a tool except the binding file:

    stores:
      detail:  {tool: app_insights, keeps: all, words: false}
      numbers: {tool: app_insights, from: spans}

`route(question, stores)` picks the cheapest role that can answer a question on
this platform. When no role can, the route says why. It never returns a store
whose answer would be wrong (a total counted from sampled traces).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from evalharness.ops_catalog import CATALOG, CONTENT, OpsQuestion

DETAIL = "detail"
"""Keeps every span and event: one conversation can be opened, step by step."""
NUMBERS = "numbers"
"""Keeps counters: rates, totals and response times, cheap to ask often."""
HISTORY = "history"
"""Keeps call records for months, for rules over days (the cost rule runner
reads it; no ops question is routed to it)."""
ROLES = (DETAIL, NUMBERS, HISTORY)

ALL, SAMPLE = "all", "sample"
SPANS, COLLECTOR, SDK = "spans", "collector", "sdk"
SOURCES = (SPANS, COLLECTOR, SDK)
"""Where a number store's totals are added up (T32): counted from the detail
store's spans when asked, by the Collector on the way in, or by the agent's SDK."""

STACKS = Path(__file__).parent / "stacks"


class BindingError(ValueError):
    """The `stores` section of a binding file is wrong; the message says how."""


@dataclass(frozen=True)
class Store:
    role: str
    tool: str
    keeps: str = ALL
    """`all`, or `sample` when only a share of traces is kept."""
    share: float | None = None
    """With `keeps: sample`: the share kept (0.1 = one trace in ten), if known."""
    words: bool = False
    """True when prompt and reply text is stored."""
    source: str = COLLECTOR
    """A number store's `from`: one of SOURCES."""


@dataclass(frozen=True)
class Stores:
    detail: Store | None = None
    numbers: Store | None = None
    history: Store | None = None

    @property
    def counts_everything(self) -> bool:
        """True when the number store's totals miss nothing: added up before
        any sampling, or counted from a detail store that keeps every span."""
        n = self.numbers
        if n is None:
            return False
        if n.source != SPANS:
            return True
        return self.detail is not None and self.detail.keeps == ALL


def stores(raw: Mapping[str, Any]) -> Stores:
    """Build Stores from a binding's `stores` mapping, refusing what can't be true."""
    unknown = set(raw) - set(ROLES)
    if unknown:
        raise BindingError(f"unknown store role {sorted(unknown)}; roles are {list(ROLES)}")
    built = {role: _store(role, raw[role]) for role in ROLES if raw.get(role)}
    out = Stores(**built)
    n, d = out.numbers, out.detail
    if n is not None and n.source == SPANS and (d is None or d.tool != n.tool):
        raise BindingError(
            "numbers `from: spans` counts the detail store's spans, "
            "so it needs a detail store on the same tool"
        )
    return out


def _store(role: str, raw: Mapping[str, Any]) -> Store:
    known = {"tool", "keeps", "share", "words", "from"}
    if set(raw) - known:
        raise BindingError(f"{role}: unknown key {sorted(set(raw) - known)}")
    if not raw.get("tool"):
        raise BindingError(f"{role}: needs a `tool`")
    keeps, share = raw.get("keeps", ALL), raw.get("share")
    if keeps not in (ALL, SAMPLE):
        raise BindingError(f"{role}: keeps is `all` or `sample`, not {keeps!r}")
    if share is not None and (keeps != SAMPLE or not 0 < float(share) < 1):
        raise BindingError(f"{role}: share goes with `keeps: sample`, between 0 and 1")
    source = raw.get("from", COLLECTOR)
    if source not in SOURCES:
        raise BindingError(f"{role}: from is one of {list(SOURCES)}, not {source!r}")
    return Store(
        role,
        str(raw["tool"]),
        keeps,
        None if share is None else float(share),
        bool(raw.get("words", False)),
        source,
    )


def load(stack: str | Path) -> Stores:
    """Stores from a binding file, or from a shipped stack by name (`azure`, `open`)."""
    path = Path(stack)
    if not path.suffix:
        path = STACKS / f"{stack}.yaml"
    return stores((yaml.safe_load(path.read_text()) or {}).get("stores") or {})


@dataclass(frozen=True)
class Route:
    question: str
    role: str | None
    """The role that answers, or None when the question can't be answered here."""
    tool: str | None
    reason: str
    scale: float = 1.0
    """Multiply a count by this: above 1 when it is counted from a known sample."""

    @property
    def answerable(self) -> bool:
        return self.role is not None

    @property
    def estimate(self) -> bool:
        """True when the answer comes from a sample, so it is not exact."""
        return self.scale != 1.0 or "sample" in self.reason


def route(q: OpsQuestion, s: Stores) -> Route:
    """The cheapest role that can answer `q` on this platform, or why none can."""
    return pick(s, total=q.total, words=CONTENT in q.needs, id=q.id)


def pick(s: Stores, *, total: bool, words: bool = False, id: str = "") -> Route:
    """The rule behind `route`, for anything that is a total or opens
    conversations (an ops question, a metric). `words` is True when the
    answer reads what was said."""
    d = s.detail
    if not total:
        if d is None:
            return Route(id, None, None, "no detail store: a conversation can't be opened")
        if words and not d.words:
            return Route(id, None, None, "the detail store doesn't keep the words")
        if d.keeps == SAMPLE:
            why = "from the kept sample only: some conversations are missing"
            return Route(id, DETAIL, d.tool, why)
        return Route(id, DETAIL, d.tool, "opens the conversations")
    if s.numbers is not None and s.counts_everything:
        how = "counted from the spans when asked" if s.numbers.source == SPANS else "from counters"
        return Route(id, NUMBERS, s.numbers.tool, how)
    if d is None:
        return Route(id, None, None, "no store holds this total")
    if d.keeps == ALL:
        return Route(id, DETAIL, d.tool, "counted from the spans when asked")
    if d.share is not None:
        return Route(id, DETAIL, d.tool, f"scaled up from a {d.share:.0%} sample", 1 / d.share)
    return Route(id, None, None, "traces are sampled and nothing counts every request")


def plan(s: Stores) -> list[Route]:
    """A route for every question in the catalog."""
    return [route(q, s) for q in CATALOG]
