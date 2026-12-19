"""Metric definitions: each ops question written once, asked in any store's
own language.

A `Metric` says what to count (turns, model calls, tool calls), how (a count,
a failure rate, response-time percentiles, total seconds, the slowest few) and
what to split by. It names no tool. Three writers turn it into a query:

- `kql`     App Insights / Log Analytics, over the spans themselves;
- `promql`  Prometheus, over counters added up from the spans;
- `sql`     a table of call records (DuckDB here; the history store).

`answer` is the same metric worked out in plain Python over spans. It is the
reference: a writer is right when its query gives the number `answer` gives on
the same traces (tests/test_metrics.py runs the SQL in DuckDB and the PromQL
in Prometheus's own `promtool`).

Two things differ between agents and are named, not assumed:

- the **vocabulary**: which spans are a turn, a model call and a tool call,
  and which attribute holds the agent, model and tool. `GENAI` is the
  OpenTelemetry GenAI conventions; `HARNESS` is the reference agent harness's
  own span names (`agent.turn`, `gen_ai.chat`, `agent.tool`).
- the **series**: what the counters are called in the number store. The
  default is the GenAI conventions' duration histogram.

Percentiles from counters are estimates: a number store keeps how many calls
fell in each time bucket, not each call's time. `bucket_quantile` is that
estimate, worked out the way Prometheus does it.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from evalharness.stores import DETAIL, Stores, pick
from evalharness.traces import Span

TURN, MODEL, TOOL = "turn", "model", "tool"
KINDS = (TURN, MODEL, TOOL)
COUNT, RATE, QUANTILES, SECONDS, TOP = "count", "rate", "quantiles", "seconds", "top"
QS = (("p50", 0.5), ("p95", 0.95), ("p99", 0.99))
DIMS = ("agent", "model", "tool", "kind")
OPERATION = "gen_ai.operation.name"
SERVICE = "service.name"
"""As a vocabulary's agent attribute: the agent is the service that sent the
span (App Insights keeps it in the `AppRoleName` column, not in Properties)."""

Answer = dict[tuple[str, ...], dict[str, float]]


@dataclass(frozen=True)
class Metric:
    id: str
    title: str
    kinds: tuple[str, ...]
    measure: str
    by: tuple[str, ...]
    questions: tuple[str, ...]
    """The ops questions (ops_catalog ids) this metric answers, fully or partly."""
    limit: int = 20

    @property
    def total(self) -> bool:
        """False when the answer is a list of conversations to open."""
        return self.measure != TOP


METRICS = (
    Metric("turns", "Turns", (TURN,), COUNT, ("agent",), ()),
    Metric(
        "turn_error_rate", "Share of turns that failed", (TURN,), RATE, ("agent",), ("A1", "A3")
    ),
    Metric(
        "model_error_rate", "Share of model calls that failed", (MODEL,), RATE, ("model",), ("A3",)
    ),
    Metric(
        "tool_error_rate", "Share of tool calls that failed", (TOOL,), RATE, ("tool",), ("A3", "D1")
    ),
    Metric("turn_seconds", "Response time of a turn", (TURN,), QUANTILES, ("agent",), ("B1",)),
    Metric(
        "model_seconds", "Response time of a model call", (MODEL,), QUANTILES, ("model",), ("B1",)
    ),
    Metric("tool_seconds", "Response time of a tool call", (TOOL,), QUANTILES, ("tool",), ("D2",)),
    Metric("time_by_step", "Where the time goes", (MODEL, TOOL), SECONDS, ("kind",), ("B2",)),
    Metric("slowest_turns", "The slowest turns", (TURN,), TOP, (), ("B3",)),
)
BY_ID = {m.id: m for m in METRICS}


# ------------------------------------------------------------- vocabulary


@dataclass(frozen=True)
class Kind:
    """How one kind of step is recognised among spans, and when it failed."""

    names: tuple[str, ...] = ()
    """Span names; when empty, `operation` is matched instead."""
    operation: str = ""
    failed_attr: str = ""
    failed_values: tuple[str, ...] = ()
    """A step also failed when this attribute has one of these values (a span
    with an error status always counts as failed)."""

    def matches(self, span: Span) -> bool:
        if self.names:
            return span.name in self.names
        return str(span.attributes.get(OPERATION, "")) == self.operation

    def failed(self, span: Span) -> bool:
        if span.error:
            return True
        return bool(self.failed_attr) and (
            str(span.attributes.get(self.failed_attr, "")) in self.failed_values
        )


@dataclass(frozen=True)
class Vocabulary:
    name: str
    kinds: Mapping[str, Kind]
    agent: str = "gen_ai.agent.name"
    model: str = "gen_ai.request.model"
    tool: str = "gen_ai.tool.name"
    conversation: str = "gen_ai.conversation.id"
    version: str = "gen_ai.agent.version"
    """The release of the agent: what changes when it is deployed."""
    response_model: str = "gen_ai.response.model"
    """The model the provider says answered, which can differ from the one asked for."""


GENAI = Vocabulary(
    "genai",
    {
        TURN: Kind(operation="invoke_agent"),
        MODEL: Kind(operation="chat"),
        TOOL: Kind(operation="execute_tool"),
    },
)
HARNESS = Vocabulary(
    "agent_harness",
    {
        TURN: Kind(("agent.turn",), failed_attr="agent.turn.result", failed_values=("failed",)),
        MODEL: Kind(("gen_ai.chat",)),
        TOOL: Kind(
            ("agent.tool", "agent.tool.local"),
            failed_attr="agent.tool.outcome",
            failed_values=("error",),
        ),
    },
    agent=SERVICE,
    conversation="session.id",
    version="service.version",
)
VOCABULARIES = {v.name: v for v in (GENAI, HARNESS)}


@dataclass(frozen=True)
class Call:
    """One step as a call record: the row the history store keeps."""

    kind: str
    agent: str
    model: str
    tool: str
    failed: bool
    seconds: float
    start: float
    conversation: str
    trace: str


def calls(spans: Iterable[Span], vocab: Vocabulary = GENAI) -> list[Call]:
    """The turns, model calls and tool calls among `spans`; other spans are left out."""
    out = []
    for s in spans:
        kind = next((k for k in KINDS if vocab.kinds[k].matches(s)), None)
        if kind is None:
            continue
        a = s.attributes
        out.append(
            Call(
                kind,
                str(a.get(vocab.agent, "")),
                str(a.get(vocab.model, "")) if kind == MODEL else "",
                str(a.get(vocab.tool, "")) if kind == TOOL else "",
                vocab.kinds[kind].failed(s),
                s.end - s.start,
                s.start,
                str(a.get(vocab.conversation, "")),
                s.trace_id,
            )
        )
    return out


# ------------------------------------------------------------- reference


def answer(metric: Metric, records: Iterable[Call], by: Sequence[str] | None = None) -> Answer:
    """The metric in plain Python: what every writer's query must also give."""
    dims = _dims(metric, by)
    rows = [c for c in records if c.kind in metric.kinds]
    if metric.measure == TOP:
        slowest = sorted(rows, key=lambda c: -c.seconds)[: metric.limit]
        return {(c.conversation, c.trace): {"seconds": c.seconds} for c in slowest}
    groups: dict[tuple[str, ...], list[Call]] = defaultdict(list)
    for c in rows:
        groups[tuple(str(getattr(c, d)) for d in dims)].append(c)
    return {key: _measure(metric.measure, cs) for key, cs in groups.items()}


def _measure(measure: str, cs: list[Call]) -> dict[str, float]:
    if measure == COUNT:
        return {"count": float(len(cs))}
    if measure == RATE:
        return {"rate": sum(c.failed for c in cs) / len(cs)}
    if measure == SECONDS:
        return {"seconds": sum(c.seconds for c in cs)}
    xs = sorted(c.seconds for c in cs)
    return {name: quantile(xs, q) for name, q in QS}


def quantile(xs: Sequence[float], q: float) -> float:
    """The exact quantile of sorted `xs`, interpolating between neighbours."""
    pos = (len(xs) - 1) * q
    lo = math.floor(pos)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def _dims(metric: Metric, by: Sequence[str] | None) -> tuple[str, ...]:
    dims = metric.by if by is None else tuple(by)
    if set(dims) - set(DIMS):
        raise ValueError(f"can't split by {sorted(set(dims) - set(DIMS))}; choose from {DIMS}")
    return dims


# ------------------------------------------------------------- SQL

CALLS_TABLE = (
    "create table calls (kind varchar, agent varchar, model varchar, tool varchar, "
    "failed boolean, seconds double, start_s double, conversation varchar, trace varchar)"
)
"""The call-record table the SQL is written for, one row per `Call`."""


def sql(metric: Metric, by: Sequence[str] | None = None, *, table: str = "calls") -> str:
    """The metric over a table of call records (DuckDB's dialect)."""
    dims = _dims(metric, by)
    where = f"kind in ({', '.join(_q(k) for k in metric.kinds)})"
    if metric.measure == TOP:
        return (
            f"select conversation, trace, seconds from {table} where {where} "
            f"order by seconds desc limit {metric.limit}"
        )
    value = {
        COUNT: "count(*) as count",
        RATE: "avg(case when failed then 1.0 else 0.0 end) as rate",
        SECONDS: "sum(seconds) as seconds",
        QUANTILES: ", ".join(f"quantile_cont(seconds, {q}) as {name}" for name, q in QS),
    }[metric.measure]
    cols = ", ".join(dims)
    group = f" group by {cols} order by {cols}" if dims else ""
    return f"select {cols + ', ' if dims else ''}{value} from {table} where {where}{group}"


def _q(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


# ------------------------------------------------------------- KQL


def kql(
    metric: Metric,
    vocab: Vocabulary = GENAI,
    by: Sequence[str] | None = None,
    *,
    minutes: int = 15,
    when: str | None = None,
    agent: str | None = None,
    bin: str | None = None,
) -> str:
    """The metric over App Insights' span tables, for the last `minutes`.

    Percentiles here are KQL's `percentile()`: a sample value near the rank,
    estimated, not interpolated between neighbours as `answer` does. With an
    even count the two can differ, within the gap between the neighbouring
    values (seen live on 5 Dec 2026: a median of 0.25 s against 0.35 s).

    A dashboard passes `when` (the filter after `TimeGenerated`, `{TimeRange}`
    in an Azure Workbook) instead of `minutes`, `agent` to keep one agent
    (`*` keeps all), and `bin` to split the answer by time for a chart."""
    dims = _dims(metric, by)
    kinds = {k: vocab.kinds[k] for k in metric.kinds}
    lines = [
        "union AppRequests, AppDependencies",
        f"| where TimeGenerated {when or f'> ago({minutes}m)'}",
        "| extend step = case("
        + ", ".join(f"{_kql_is(k)}, {_s(n)}" for n, k in kinds.items())
        + ', "")',
        '| where step != ""',
    ]
    if agent is not None:
        who, a = _kql_attr(vocab.agent), _s(agent)
        lines.append(f"| where {who} == {a} or {a} == '*'")
    if metric.measure == TOP:
        return "\n".join(
            [
                *lines,
                f"| top {metric.limit} by DurationMs desc",
                f"| project conversation = {_kql_attr(vocab.conversation)}, "
                "trace = OperationId, seconds = DurationMs / 1000.0",
            ]
        )
    extend = [f"{d} = {_kql_attr(getattr(vocab, d))}" for d in dims if d != "kind"]
    # `kind` is a reserved word in KQL (found on the live workspace), so the column is `step`.
    columns = ", ".join("step" if d == "kind" else d for d in dims)
    if metric.measure == RATE:
        also = [
            f"(step == {_s(n)} and {_kql_attr(k.failed_attr)} in ({_kql_list(k.failed_values)}))"
            for n, k in kinds.items()
            if k.failed_attr
        ]
        extend.append("failed = " + " or ".join(["Success == false", *also]))
    if extend:
        lines.append("| extend " + ", ".join(extend))
    value = {
        COUNT: "count = count()",
        RATE: "rate = todouble(countif(failed)) / count()",
        SECONDS: "seconds = sum(DurationMs) / 1000.0",
        QUANTILES: ", ".join(
            f"{name} = percentile(DurationMs, {q * 100:g}) / 1000.0" for name, q in QS
        ),
    }[metric.measure]
    keys = ([columns] if dims else []) + ([f"bin(TimeGenerated, {bin})"] if bin else [])
    lines.append(f"| summarize {value}" + (f" by {', '.join(keys)}" if keys else ""))
    return "\n".join(lines)


def _s(text: str) -> str:
    return json.dumps(text)


KQL_COLUMNS = {SERVICE: "AppRoleName", "session.id": "SessionId", "service.version": "AppVersion"}
"""Attributes App Insights keeps in a column of their own instead of in
`Properties` (seen on the live workspace: every turn had `SessionId`, none had
a `session.id` property)."""


def _kql_attr(key: str) -> str:
    return KQL_COLUMNS.get(key) or f"tostring(Properties[{_s(key)}])"


def _kql_list(values: Sequence[str]) -> str:
    return ", ".join(map(_s, values))


def _kql_is(kind: Kind) -> str:
    if kind.names:
        return f"Name in ({_kql_list(kind.names)})"
    return f"{_kql_attr(OPERATION)} == {_s(kind.operation)}"


# ------------------------------------------------------------- PromQL

OPERATIONS = {TURN: "invoke_agent", MODEL: "chat", TOOL: "execute_tool"}
"""A call's kind as the counters label it: the GenAI operation name."""
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)
"""Upper bounds, in seconds, of the time buckets the counters keep."""


@dataclass(frozen=True)
class Series:
    """What the counters are called in the number store: one duration
    histogram for every step, labelled by kind, agent, model, tool and error."""

    duration: str = "gen_ai_client_operation_duration_seconds"
    labels: Mapping[str, str] = field(
        default_factory=lambda: {
            "kind": "gen_ai_operation_name",
            "agent": "gen_ai_agent_name",
            "model": "gen_ai_request_model",
            "tool": "gen_ai_tool_name",
            "error": "error_type",
        }
    )


SERIES = Series()


def promql(
    metric: Metric,
    by: Sequence[str] | None = None,
    *,
    window: str = "15m",
    series: Series = SERIES,
    match: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The metric over the counters: one expression per value it returns.
    `match` adds label filters in PromQL's own form, for example
    `{"gen_ai_agent_name": '=~"$agent"'}` from a Grafana variable."""
    if not metric.total:
        raise ValueError(f"{metric.id} lists conversations: counters can't, ask the detail store")
    dims = _dims(metric, by)
    labels = ", ".join(series.labels[d] for d in dims)
    ops = "|".join(OPERATIONS[k] for k in metric.kinds)
    filters = [f"{k}{v}" for k, v in (match or {}).items()]
    kind = ", ".join([f'{series.labels["kind"]}=~"{ops}"', *filters])

    def total(suffix: str, more: str = "") -> str:
        return f"sum by ({labels}) (increase({series.duration}_{suffix}{{{kind}{more}}}[{window}]))"

    if metric.measure == COUNT:
        return {"count": total("count")}
    if metric.measure == SECONDS:
        return {"seconds": total("sum")}
    if metric.measure == RATE:
        failed = total("count", f', {series.labels["error"]}!=""')
        # `or … * 0` keeps a group with no failures in the answer, as zero.
        return {"rate": f"({failed} or {total('count')} * 0) / {total('count')}"}
    le = f"le, {labels}" if labels else "le"
    buckets = f"sum by ({le}) (rate({series.duration}_bucket{{{kind}}}[{window}]))"
    return {name: f"histogram_quantile({q}, {buckets})" for name, q in QS}


def counters(
    records: Iterable[Call], *, series: Series = SERIES, buckets: Sequence[float] = BUCKETS
) -> dict[str, float]:
    """The counters as they stand after `records`: what the Collector, or the
    agent's SDK, adds up on the way to the number store. Keys are series in
    Prometheus's text form, `name{label="value",…}`."""
    out: dict[str, float] = defaultdict(float)
    for c in records:
        base = {
            series.labels["kind"]: OPERATIONS[c.kind],
            series.labels["agent"]: c.agent,
            series.labels["model"]: c.model,
            series.labels["tool"]: c.tool,
            series.labels["error"]: "_OTHER" if c.failed else "",
        }
        base = {k: v for k, v in base.items() if v}
        out[_series(f"{series.duration}_count", base)] += 1
        out[_series(f"{series.duration}_sum", base)] += c.seconds
        for le in [*buckets, math.inf]:
            name = _series(f"{series.duration}_bucket", {**base, "le": _le(le)})
            out[name] += 1 if c.seconds <= le else 0
    return dict(out)


def _le(bound: float) -> str:
    return "+Inf" if math.isinf(bound) else f"{bound:g}"


def _series(name: str, labels: Mapping[str, str]) -> str:
    return name + "{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}"


def bucket_quantile(
    q: float, seconds: Iterable[float], buckets: Sequence[float] = BUCKETS
) -> float:
    """The quantile a number store can give: it knows only how many calls fell
    in each bucket, and assumes they are spread evenly inside it (Prometheus's
    `histogram_quantile`). The true value lies somewhere in the same bucket."""
    xs = list(seconds)
    rank = q * len(xs)
    below, lower = 0, 0.0
    for upper in buckets:
        upto = sum(1 for x in xs if x <= upper)
        if upto >= rank and upto > below:
            return lower + (upper - lower) * (rank - below) / (upto - below)
        below, lower = upto, upper
    return buckets[-1]


# ------------------------------------------------------------- routing

LANGUAGE = {
    "app_insights": "kql",
    "log_analytics": "kql",
    "prometheus": "promql",
    "duckdb": "sql",
}
"""Which writer speaks each tool's language. A tool not listed has none yet."""


@dataclass(frozen=True)
class Query:
    metric: str
    tool: str
    language: str
    text: Mapping[str, str]
    """One query per value the metric returns (PromQL needs one each)."""
    why: str


def query(metric: Metric, stores: Stores, vocab: Vocabulary = GENAI, *, minutes: int = 15) -> Query:
    """The metric as a query for whichever store answers it on this platform
    (the same choice the planner makes for an ops question)."""
    r = pick(stores, total=metric.total, id=metric.id)
    if r.tool is None:
        raise LookupError(f"{metric.id} can't be answered here: {r.reason}")
    language = LANGUAGE.get(r.tool)
    if language is None:
        raise LookupError(f"{metric.id}: no query writer for {r.tool} yet")
    if language == "kql":
        text = {metric.measure: kql(metric, vocab, minutes=minutes)}
    elif language == "promql":
        text = promql(metric, window=f"{minutes}m")
    else:
        text = {metric.measure: sql(metric)}
    return Query(metric.id, r.tool, language, text, r.reason if r.role != DETAIL else r.reason)
