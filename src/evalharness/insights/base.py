"""One insight: an ops question the platform leaves open, answered the same way
every time (T-168, Phase 1; the Azure column of `ops_azure`).

An `Insight` is three things that must agree:

- `kql`        the query, for App Insights / Log Analytics, over the span tables
               (`AppRequests`, `AppDependencies`, `AppTraces`). For an alert it
               returns rows only when someone must be told;
- `reference`  the same answer in plain Python over `Span`s and verdicts. A query
               is right when it gives what the reference gives on the same data;
- `cases`      the data and the answer expected from it, at least one that fires
               and one that stays quiet. The tests run every case through the
               reference (`tests/test_insights.py`); a live run of the KQL against
               the same spans is `scripts/insights_on_app_insights.py`.

Written once, a vocabulary decides the span and attribute names (`GENAI`, the
OpenTelemetry conventions, or `HARNESS`, the reference harness's own), exactly
as for `metrics`. Azure log alerts look back at most two days, so an alert's
`window` plus its baseline must fit in 2,880 minutes.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from evalharness import metrics
from evalharness.metrics import GENAI, KINDS, MODEL, TOOL, TURN, Vocabulary
from evalharness.report import Verdict
from evalharness.traces import Span

QUERY, ALERT = "query", "alert"
AZURE_LOOKBACK_MINUTES = 2880
Key = tuple[str, ...]
Rows = dict[Key, dict[str, float]]
Reference = Callable[[Sequence[Span], Sequence[Verdict], float], Rows]

__all__ = [
    "ALERT",
    "AZURE_LOOKBACK_MINUTES",
    "GENAI",
    "MODEL",
    "QUERY",
    "TOOL",
    "TURN",
    "Case",
    "Insight",
    "Key",
    "Rows",
    "base_kql",
    "step_of",
    "steps",
]


@dataclass(frozen=True)
class Case:
    name: str
    spans: tuple[Span, ...] = ()
    verdicts: tuple[Verdict, ...] = ()
    now: float = 0.0
    expect: Mapping[Key, Mapping[str, float]] = field(default_factory=dict)
    """What the reference must return. For an alert the keys are what fires and
    the values are not compared unless given; for a query both are compared."""


@dataclass(frozen=True)
class Insight:
    id: str
    title: str
    questions: tuple[str, ...]
    """The ops questions (`ops_catalog` ids) it answers, fully or partly."""
    kind: str
    kql: str
    reference: Reference
    cases: tuple[Case, ...]
    needs: tuple[str, ...] = ()
    """Span attributes the answer depends on, named so a missing one is reported (K2)."""
    window_minutes: int = 15
    """An alert's look-back, baseline included."""
    severity: str = "ticket"
    what: str = ""
    first: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)
    """The thresholds, as written into the query, so a team can read and change them."""

    @property
    def alerts(self) -> bool:
        return self.kind == ALERT


# ------------------------------------------------------------- reference helpers


def step_of(span: Span, vocab: Vocabulary = GENAI) -> str:
    """`turn`, `model`, `tool`, or empty when the span is none of them."""
    return next((k for k in KINDS if vocab.kinds[k].matches(span)), "")


def steps(spans: Iterable[Span], kind: str, vocab: Vocabulary = GENAI) -> list[tuple[Span, bool]]:
    """The spans of one kind, each with whether it failed."""
    k = vocab.kinds[kind]
    return [(s, k.failed(s)) for s in spans if k.matches(s)]


# ------------------------------------------------------------- KQL helpers


def base_kql(
    vocab: Vocabulary,
    kinds: Sequence[str],
    *,
    when: str,
    extend: Mapping[str, str] | None = None,
) -> str:
    """The step spans in a time range, with `step`, `failed` and the named columns.

    `extend` maps a column to the vocabulary attribute it reads (`agent`:
    `"agent"` reads `vocab.agent`; a literal attribute starting with a dot is
    taken as itself, for example `".gen_ai.usage.input_tokens"`)."""
    chosen = {k: vocab.kinds[k] for k in kinds}
    cols = []
    for name, ref in (extend or {}).items():
        key = ref[1:] if ref.startswith(".") else getattr(vocab, ref)
        cols.append(f"{name} = {metrics._kql_attr(key)}")
    failed = " or ".join(
        [
            "Success == false",
            *[
                f"(step == {metrics._s(n)} and {metrics._kql_attr(k.failed_attr)} "
                f"in ({metrics._kql_list(k.failed_values)}))"
                for n, k in chosen.items()
                if k.failed_attr
            ],
        ]
    )
    lines = [
        "union AppRequests, AppDependencies",
        f"| where TimeGenerated {when}",
        "| extend step = case("
        + ", ".join(f"{metrics._kql_is(k)}, {metrics._s(n)}" for n, k in chosen.items())
        + ', "")',
        '| where step != ""',
        "| extend " + ", ".join([*cols, f"failed = {failed}"]),
    ]
    return "\n".join(lines)


def kql_json(value: Any) -> str:
    return json.dumps(value)


# ------------------------------------------------------------- building cases


def make_span(
    kind: str,
    start: float,
    *,
    vocab: Vocabulary = GENAI,
    agent: str = "claims",
    failed: bool = False,
    seconds: float = 1.0,
    version: str = "",
    model: str = "",
    response_model: str = "",
    tool: str = "",
    conversation: str = "",
    trace: str = "",
    **attributes: Any,
) -> Span:
    """A span of the given kind, written in the vocabulary's own words: what a
    case's data is made of. Extra attributes are passed by their full names
    with dots replaced by double underscores."""
    k = vocab.kinds[kind]
    attrs: dict[str, Any] = {vocab.agent: agent}
    if not k.names:
        attrs[metrics.OPERATION] = k.operation
    for key, value in (
        (vocab.version, version),
        (vocab.model, model),
        (vocab.response_model, response_model),
        (vocab.tool, tool),
        (vocab.conversation, conversation),
    ):
        if value:
            attrs[key] = value
    attrs.update({key.replace("__", "."): v for key, v in attributes.items()})
    name = k.names[0] if k.names else f"{k.operation} {agent}"
    ident = f"{kind}-{start}-{agent}-{len(attrs)}"
    return Span(trace or ident, ident, name, start, start + seconds, attrs, error=failed)
