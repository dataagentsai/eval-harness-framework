"""Metric definitions for the client's semantic layer: Cube and Databricks Metric Views.

We build no semantic engine (T5). A team that already has one (Cube on the
open track, Metric Views on Databricks, T16) gets our measures as files it
loads, so its own chat tool (Genie, Cube's AI API, our MCP server) answers
"what's the refund agent's tool error rate this week" from a definition, never
from SQL a model wrote.

Every `Measure` is one aggregate expression in SQL that both Databricks and
DuckDB accept (`FILTER`, `percentile_cont … WITHIN GROUP`, `nullif` before a
division). That one text goes into the Cube model and the Metric View, and the
tests run it in DuckDB against the reference answers in `metrics.py` and
`scores.py`, so the semantic layer can't drift from the board and the alerts.

Three tables, all in the history store:

- `calls`      one row per turn, model call or tool call (`metrics.CALLS_TABLE`);
- `verdicts`   one row per verdict (`scores.VERDICTS_TABLE`);
- `call_costs` one row per model call with its price worked out, and whether
  the call was the agent's own or an eval's (`purpose`), from the cost rule
  runner's call records.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import yaml

from evalharness import metrics, questions, scores
from evalharness.metrics import MODEL, TOOL, TURN

CALLS, VERDICTS, COSTS = "calls", "verdicts", "call_costs"
COSTS_TABLE = (
    "create table call_costs (at_s double, agent varchar, model varchar, "
    "purpose varchar, cost_usd double)"
)
"""`purpose` is `agent` for the agent's own model calls and `eval` for a judge's."""


@dataclass(frozen=True)
class Measure:
    name: str
    title: str
    table: str
    expr: str
    """One aggregate expression, valid in Databricks SQL and DuckDB."""
    format: str = "number"
    """`number`, `percent` or `currency`."""
    reference: str = ""
    """The metric or score id (`metric:turns`) whose answer this must equal."""
    value: str = ""
    """Which of the reference's values (`rate`, `p95`, `count`)."""


def _count(where: str) -> str:
    return f"count(1) filter (where {where})"


def _ratio(top: str, bottom: str) -> str:
    return f"{_count(top)} * 1.0 / nullif({_count(bottom)}, 0)"


def _pct(q: float, where: str) -> str:
    return f"percentile_cont({q}) within group (order by seconds) filter (where {where})"


def _kind(k: str) -> str:
    return f"kind = '{k}'"


NAMES = {TURN: "turns", MODEL: "model calls", TOOL: "tool calls"}
MEASURES: tuple[Measure, ...] = (
    Measure("turns", "Turns", CALLS, _count(_kind(TURN)), reference="metric:turns", value="count"),
    *(
        Measure(
            f"{k}_error_rate",
            f"Share of {NAMES[k]} that failed",
            CALLS,
            _ratio(f"{_kind(k)} and failed", _kind(k)),
            "percent",
            f"metric:{k}_error_rate",
            "rate",
        )
        for k in (TURN, MODEL, TOOL)
    ),
    *(
        Measure(
            f"{k}_seconds_{name}",
            f"{name} response time of {NAMES[k]}, seconds",
            CALLS,
            _pct(q, _kind(k)),
            reference=f"metric:{k}_seconds",
            value=name,
        )
        for k in (TURN, MODEL, TOOL)
        for name, q in metrics.QS
    ),
    Measure(
        "step_seconds",
        "Seconds spent in model and tool calls",
        CALLS,
        f"sum(seconds) filter (where kind in ('{MODEL}', '{TOOL}'))",
        reference="metric:time_by_step",
        value="seconds",
    ),
    Measure(
        "verdicts",
        "Verdicts written",
        VERDICTS,
        _count("not synthetic"),
        reference="score:verdicts",
        value="count",
    ),
    Measure(
        "rule_fail_rate",
        "Failures among judged conversations",
        VERDICTS,
        _ratio("not synthetic and label = 'fail'", "not synthetic and label in ('pass', 'fail')"),
        "percent",
        "score:rule_fail_rate",
        "rate",
    ),
    Measure(
        "unjudged_share",
        "Share that could not be judged",
        VERDICTS,
        _ratio("not synthetic and label in ('skip', 'error')", "not synthetic"),
        "percent",
        "score:unjudged_share",
        "rate",
    ),
    Measure(
        "obligation_fail_rate",
        "Failures among judged checks of an AAC obligation",
        VERDICTS,
        _ratio(
            "not synthetic and obligations <> '' and label = 'fail'",
            "not synthetic and obligations <> '' and label in ('pass', 'fail')",
        ),
        "percent",
    ),
    *(
        Measure(
            q.name,
            q.title,
            VERDICTS,
            _count(
                f"not synthetic and check_kind = '{q.pattern}' and "
                f"concat(',', finding_kinds, ',') like '%,{q.finding},%'"
            ),
        )
        for q in questions.QUESTIONS
    ),
    Measure(
        "eval_cost_share",
        "Share of model spend that went on evals",
        COSTS,
        "sum(cost_usd) filter (where purpose = 'eval') / nullif(sum(cost_usd), 0)",
        "percent",
    ),
    Measure("model_spend_usd", "Model spend, US dollars", COSTS, "sum(cost_usd)", "currency"),
)
BY_NAME = {m.name: m for m in MEASURES}

DIMENSIONS: dict[str, tuple[tuple[str, str, str], ...]] = {
    # (name, column, title)
    CALLS: (
        ("agent", "agent", "Agent"),
        ("kind", "kind", "Kind of step"),
        ("model", "model", "Model"),
        ("tool", "tool", "Tool"),
        ("conversation", "conversation", "Conversation"),
    ),
    VERDICTS: (
        ("agent", "agent", "Agent"),
        ("rule", "rule", "Rule"),
        ("label", "label", "Verdict"),
        ("check", "check_kind", "Kind of check"),
        ("session", "session", "Conversation"),
    ),
    COSTS: (
        ("agent", "agent", "Agent"),
        ("model", "model", "Model"),
        ("purpose", "purpose", "Purpose"),
    ),
}
TIME = {CALLS: "start_s", VERDICTS: "at_s", COSTS: "at_s"}
TITLES = {CALLS: "Agent steps", VERDICTS: "Check verdicts", COSTS: "Model spend"}


def measures(table: str) -> list[Measure]:
    return [m for m in MEASURES if m.table == table]


def sql(
    measure: Measure,
    by: Sequence[str] = (),
    *,
    table: str = "",
    since: float | None = None,
    until: float | None = None,
) -> str:
    """The measure as a query, grouped by dimension names: the shape a Metric
    View answers `MEASURE(x)` with, between `since` and `until` (epoch seconds)
    if given. Used by the tests and the MCP server."""
    cols = {name: col for name, col, _ in DIMENSIONS[measure.table]}
    unknown = set(by) - set(cols)
    if unknown:
        raise ValueError(
            f"{measure.name} can't be split by {sorted(unknown)}; choose from {sorted(cols)}"
        )
    select = ", ".join(f"{cols[d]} as {d}" for d in by)
    group = f" group by {', '.join(cols[d] for d in by)} order by {', '.join(by)}" if by else ""
    when = [f"{TIME[measure.table]} >= {float(since)!r}"] if since is not None else []
    when += [f"{TIME[measure.table]} < {float(until)!r}"] if until is not None else []
    where = f" where {' and '.join(when)}" if when else ""
    return (
        f"select {select + ', ' if by else ''}{measure.expr} as value "
        f"from {table or measure.table}{where}{group}"
    )


# ------------------------------------------------------------- Cube


def cube(*, schema: str = "") -> dict[str, Any]:
    """A Cube data model (YAML): one cube per table. Measures are `number`
    measures over the shared aggregate expressions; Cube's own `count` would
    count synthetic verdicts too."""
    out = []
    for table in (CALLS, VERDICTS, COSTS):
        out.append(
            {
                "name": f"agent_{table}",
                "title": TITLES[table],
                "sql_table": f"{schema + '.' if schema else ''}{table}",
                "dimensions": [
                    {"name": name, "sql": col, "type": "string", "title": title}
                    for name, col, title in DIMENSIONS[table]
                ]
                + [
                    {
                        "name": "at",
                        "sql": f"to_timestamp({TIME[table]})",
                        "type": "time",
                        "title": "When",
                    }
                ],
                "measures": [
                    {
                        "name": m.name,
                        "title": m.title,
                        "type": "number",
                        "sql": m.expr,
                        **({"format": m.format} if m.format in ("percent", "currency") else {}),
                        **({"meta": {"evalharness": m.reference}} if m.reference else {}),
                    }
                    for m in measures(table)
                ],
            }
        )
    return {"cubes": out}


# ------------------------------------------------------------- Databricks


def metric_view(table: str, *, source: str) -> dict[str, Any]:
    """A Databricks Metric View (YAML, version 0.1) over one table, e.g.
    `source="main.agent_ops.calls"`. Create it with
    `CREATE VIEW … WITH METRICS LANGUAGE YAML AS $$ … $$`."""
    return {
        "version": 0.1,
        "comment": f"evalharness: {TITLES[table]}",
        "source": source,
        "dimensions": [
            {"name": name, "expr": col, "comment": title} for name, col, title in DIMENSIONS[table]
        ]
        + [{"name": "at", "expr": f"timestamp_seconds({TIME[table]})", "comment": "When"}],
        "measures": [{"name": m.name, "expr": m.expr, "comment": m.title} for m in measures(table)],
    }


def metric_view_sql(table: str, *, catalog: str, schema: str) -> str:
    body = yaml.safe_dump(
        metric_view(table, source=f"{catalog}.{schema}.{table}"), sort_keys=False, width=10_000
    )
    return (
        f"CREATE OR REPLACE VIEW {catalog}.{schema}.{table}_metrics\n"
        f"WITH METRICS\nLANGUAGE YAML\nAS $$\n{body}$$"
    )


def references() -> dict[str, tuple[Any, str]]:
    """Measure name -> (the metric or score definition, its value name)."""
    out: dict[str, tuple[Any, str]] = {}
    for m in MEASURES:
        if not m.reference:
            continue
        source, rid = m.reference.split(":")
        out[m.name] = ((metrics.BY_ID if source == "metric" else scores.BY_ID)[rid], m.value)
    return out
