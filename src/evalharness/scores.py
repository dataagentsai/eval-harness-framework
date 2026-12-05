"""Scores: the questions asked of verdicts, written once, asked in any store.

`metrics.py` counts the agent's own steps (turns, model calls, tool calls).
This module counts what the checks said about them: how many verdicts each
rule wrote, how often a rule failed among the conversations it could judge,
and how much it could not judge at all. A dashboard, an alert and the
conversation layer all read these, so they are defined here once.

Each `Score` has a plain-Python `answer` over `report.Verdict`s (the
reference), and three writers whose queries must give the same number:

- `kql`     the verdict events in App Insights (`AppTraces`);
- `promql`  the verdict counter (`evalharness_verdicts_total`, from
  `sinks.otel_counters`) in Prometheus;
- `sql`     a table of verdicts (`VERDICTS_TABLE`), the history store.

Test conversations (marked synthetic) are left out unless asked for, in every
writer the same way.

"Could not judge" is counted on purpose. A rule that skipped half its
conversations is not a rule that passed them; a quiet board must never be
mistaken for a good one.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from evalharness.report import Verdict

COUNT, FAIL_RATE, UNJUDGED = "count", "fail_rate", "unjudged"
DIMS = ("rule", "label", "check", "agent")
JUDGED = ("pass", "fail")
NOT_JUDGED = ("skip", "error")

Answer = dict[tuple[str, ...], dict[str, float]]


@dataclass(frozen=True)
class Score:
    id: str
    title: str
    measure: str
    by: tuple[str, ...]
    questions: tuple[str, ...] = ()
    """The ops questions (ops_catalog ids) this score answers, fully or partly."""
    unit: str = ""


SCORES = (
    Score("verdicts", "Verdicts written", COUNT, ("rule", "label"), ("G1",)),
    Score(
        "rule_fail_rate",
        "Failures among the conversations each rule could judge",
        FAIL_RATE,
        ("rule",),
        ("F3",),
        "percentunit",
    ),
    Score(
        "unjudged_share",
        "Share of conversations a rule could not judge",
        UNJUDGED,
        ("rule",),
        ("K3",),
        "percentunit",
    ),
)
BY_ID = {s.id: s for s in SCORES}


def _dims(score: Score, by: Sequence[str] | None) -> tuple[str, ...]:
    dims = score.by if by is None else tuple(by)
    if set(dims) - set(DIMS):
        raise ValueError(f"can't split by {sorted(set(dims) - set(DIMS))}; choose from {DIMS}")
    if score.measure != COUNT and "label" in dims:
        raise ValueError(f"{score.id} is a share of labels; it can't be split by label")
    return dims


# ------------------------------------------------------------- reference


def answer(
    score: Score,
    verdicts: Iterable[Verdict],
    by: Sequence[str] | None = None,
    *,
    synthetic: bool = False,
) -> Answer:
    """The score in plain Python: what every writer's query must also give.
    A group with nothing to divide by is left out, as the queries leave it out."""
    dims = _dims(score, by)
    groups: dict[tuple[str, ...], list[Verdict]] = defaultdict(list)
    for v in verdicts:
        if v.synthetic and not synthetic:
            continue
        groups[tuple(str(getattr(v, d)) for d in dims)].append(v)
    out: Answer = {}
    for key, vs in groups.items():
        labels = [v.label for v in vs]
        if score.measure == COUNT:
            out[key] = {"count": float(len(vs))}
        elif score.measure == FAIL_RATE:
            judged = sum(1 for x in labels if x in JUDGED)
            if judged:
                out[key] = {"rate": labels.count("fail") / judged}
        else:
            out[key] = {"rate": sum(1 for x in labels if x in NOT_JUDGED) / len(vs)}
    return out


# ------------------------------------------------------------- SQL

VERDICTS_TABLE = (
    "create table verdicts (at_s double, rule varchar, label varchar, check_kind varchar, "
    "agent varchar, synthetic boolean, session varchar, trace varchar, "
    "requirements varchar, obligations varchar, finding_kinds varchar)"
)
"""The history store's verdict table, one row per verdict event. Lists are
comma text, as the event carries them."""
SQL_COLUMN = {"rule": "rule", "label": "label", "check": "check_kind", "agent": "agent"}


def row(v: Verdict) -> tuple[object, ...]:
    """A verdict as a row of `VERDICTS_TABLE`."""
    return (
        v.at,
        v.rule,
        v.label,
        v.check,
        v.agent,
        v.synthetic,
        v.session,
        v.trace,
        ",".join(v.requirements),
        ",".join(v.obligations),
        ",".join(v.finding_kinds),
    )


def sql(
    score: Score,
    by: Sequence[str] | None = None,
    *,
    table: str = "verdicts",
    synthetic: bool = False,
) -> str:
    dims = _dims(score, by)
    cols = ", ".join(f"{SQL_COLUMN[d]} as {d}" for d in dims)
    value = {
        COUNT: "count(*) as count",
        FAIL_RATE: "sum(case when label = 'fail' then 1.0 else 0.0 end) / "
        "sum(case when label in ('pass', 'fail') then 1 else 0 end) as rate",
        UNJUDGED: "avg(case when label in ('skip', 'error') then 1.0 else 0.0 end) as rate",
    }[score.measure]
    where = "" if synthetic else " where not synthetic"
    group = f" group by {', '.join(SQL_COLUMN[d] for d in dims)}" if dims else ""
    having = (
        " having sum(case when label in ('pass', 'fail') then 1 else 0 end) > 0"
        if score.measure == FAIL_RATE
        else ""
    )
    order = f" order by {', '.join(dims)}" if dims else ""
    return f"select {cols + ', ' if dims else ''}{value} from {table}{where}{group}{having}{order}"


# ------------------------------------------------------------- KQL

KQL_PROPERTY = {
    "rule": "gen_ai.evaluation.name",
    "label": "gen_ai.evaluation.score.label",
    "check": "evalharness.check",
    "agent": "evalharness.agent",
}


def kql(
    score: Score,
    by: Sequence[str] | None = None,
    *,
    when: str = "> ago(7d)",
    synthetic: bool = False,
    agent: str | None = None,
    bin: str | None = None,
) -> str:
    """The score over the verdict events App Insights keeps in `AppTraces`.

    `when` is the time filter after `TimeGenerated` (an Azure Workbook passes
    `{TimeRange}`); `agent` adds a filter on the agent (a workbook passes
    `{Agent}`); `bin` splits the answer by time for a chart."""
    dims = _dims(score, by)
    lines = [
        "AppTraces",
        f"| where TimeGenerated {when}",
        "| where isnotempty(Properties['gen_ai.evaluation.name'])",
        "| extend "
        + ", ".join(f"{d} = tostring(Properties[{json.dumps(KQL_PROPERTY[d])}])" for d in DIMS),
    ]
    if not synthetic:
        lines.append("| where tostring(Properties['evalharness.synthetic']) !~ 'true'")
    if agent is not None:
        lines.append(f"| where agent == {json.dumps(agent)} or {json.dumps(agent)} == '*'")
    value = {
        COUNT: "count = count()",
        FAIL_RATE: "fails = countif(label == 'fail'), judged = countif(label in ('pass', 'fail'))",
        UNJUDGED: "rate = todouble(countif(label in ('skip', 'error'))) / count()",
    }[score.measure]
    keys = list(dims) + ([f"bin(TimeGenerated, {bin})"] if bin else [])
    lines.append(f"| summarize {value}" + (f" by {', '.join(keys)}" if keys else ""))
    if score.measure == FAIL_RATE:
        lines += [
            "| where judged > 0",
            "| extend rate = todouble(fails) / judged",
            "| project-away fails, judged",
        ]
    return "\n".join(lines)


# ------------------------------------------------------------- PromQL

COUNTER = "evalharness_verdicts_total"
"""`evalharness.verdicts` as Prometheus names it (OTLP in, `_total` added)."""
PROM_LABEL = {
    "rule": "evalharness_rule",
    "label": "evalharness_verdict",
    "check": "evalharness_check",
    "agent": "evalharness_agent",
}
SYNTHETIC = "evalharness_synthetic"


def promql(
    score: Score,
    by: Sequence[str] | None = None,
    *,
    window: str = "1h",
    synthetic: bool = False,
    match: Mapping[str, str] | None = None,
    offset: str = "",
) -> str:
    """The score over the verdict counter, `offset` back in time if given.
    `match` adds label filters in PromQL's own form, e.g. `{"evalharness_agent": '=~"$agent"'}`."""
    dims = _dims(score, by)
    labels = ", ".join(PROM_LABEL[d] for d in dims)
    base = [] if synthetic else [f'{SYNTHETIC}!="true"']
    base += [f"{k}{v}" for k, v in (match or {}).items()]

    def total(*more: str) -> str:
        sel = ", ".join([*base, *more])
        back = f" offset {offset}" if offset else ""
        return f"sum by ({labels}) (increase({COUNTER}{{{sel}}}[{window}]{back}))"

    verdict = PROM_LABEL["label"]
    if score.measure == COUNT:
        return total()
    if score.measure == FAIL_RATE:
        judged = total(f'{verdict}=~"pass|fail"')
        fails = total(f'{verdict}="fail"')
        return f"({fails} or {judged} * 0) / {judged}"
    unjudged = total(f'{verdict}=~"skip|error"')
    return f"({unjudged} or {total()} * 0) / {total()}"


def counters(verdicts: Iterable[Verdict]) -> dict[str, float]:
    """The verdict counter as it stands after `verdicts`, in Prometheus's text
    form: what `sinks.otel_counters` adds up, once the Collector has renamed it."""
    out: dict[str, float] = defaultdict(float)
    for v in verdicts:
        labels = {
            PROM_LABEL["rule"]: v.rule,
            PROM_LABEL["label"]: v.label,
            SYNTHETIC: "true" if v.synthetic else "false",
        }
        if v.check:
            labels[PROM_LABEL["check"]] = v.check
        if v.agent:
            labels[PROM_LABEL["agent"]] = v.agent
        name = COUNTER + "{" + ",".join(f'{k}="{x}"' for k, x in sorted(labels.items())) + "}"
        out[name] += 1
    return dict(out)
