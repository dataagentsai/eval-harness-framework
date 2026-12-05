"""Semantic-layer measures: each expression, run in DuckDB, gives the answer
the metric or score definition gives; the Cube model and the Metric View
carry exactly those expressions."""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from evalharness import questions, scores, semantic
from evalharness.metrics import CALLS_TABLE, answer
from evalharness.report import Verdict, matches
from test_metrics import MADE
from test_scores import VERDICTS

duckdb = pytest.importorskip("duckdb")

FOUND = [
    Verdict(
        1.0,
        "escalation",
        "decision_vs_should",
        "fail",
        "c1",
        finding_kinds=("under",),
        agent="claims",
        obligations=("O-ESC-1",),
    ),
    Verdict(
        2.0,
        "escalation",
        "decision_vs_should",
        "pass",
        "c2",
        agent="claims",
        obligations=("O-ESC-1",),
    ),
    Verdict(
        3.0,
        "promises",
        "claim_needs_action",
        "fail",
        "c3",
        finding_kinds=("claim_not_backed", "other"),
        agent="claims",
    ),
    Verdict(
        4.0,
        "promises",
        "claim_needs_action",
        "fail",
        "c4",
        finding_kinds=("claim_not_backed",),
        agent="claims",
        synthetic=True,
    ),
]
COSTS = [
    (1.0, "claims", "gpt-oss-120b", "agent", 0.30),
    (2.0, "claims", "gpt-oss-120b", "eval", 0.10),
    (3.0, "refunds", "gpt-oss-20b", "agent", 0.60),
]


def db() -> Any:
    d = duckdb.connect()
    d.execute(CALLS_TABLE)
    d.executemany(
        "insert into calls values (?,?,?,?,?,?,?,?,?)",
        [
            (
                c.kind,
                c.agent,
                c.model,
                c.tool,
                c.failed,
                c.seconds,
                c.start,
                c.conversation,
                c.trace,
            )
            for c in MADE
        ],
    )
    d.execute(scores.VERDICTS_TABLE)
    d.executemany(
        "insert into verdicts values (?,?,?,?,?,?,?,?,?,?,?)",
        [scores.row(v) for v in [*VERDICTS, *FOUND]],
    )
    d.execute(semantic.COSTS_TABLE)
    d.executemany("insert into call_costs values (?,?,?,?,?)", COSTS)
    return d


def rows(measure: semantic.Measure, by: tuple[str, ...]) -> dict[tuple[str, ...], float]:
    cur = db().execute(semantic.sql(measure, by))
    return {
        tuple(str(x) for x in r[:-1]): float(r[-1]) for r in cur.fetchall() if r[-1] is not None
    }


REFERENCED = list(semantic.references())


@pytest.mark.parametrize("name", REFERENCED)
def test_the_measure_gives_the_definitions_answer(name: str) -> None:
    definition, value = semantic.references()[name]
    m = semantic.BY_NAME[name]
    if m.table == semantic.CALLS:
        expected = answer(definition, MADE)
    else:
        expected = scores.answer(definition, [*VERDICTS, *FOUND])
    got = rows(m, definition.by)
    assert got.keys() == expected.keys()
    for key, values in expected.items():
        assert got[key] == pytest.approx(values[value]), key


@pytest.mark.parametrize("q", questions.QUESTIONS, ids=[q.name for q in questions.QUESTIONS])
def test_a_saved_question_counts_what_the_report_matches(q: questions.Question) -> None:
    expected = sum(1 for v in [*VERDICTS, *FOUND] if not v.synthetic and matches(q, v))
    assert rows(semantic.BY_NAME[q.name], ()).get((), 0.0) == expected


@pytest.mark.parametrize(
    ("name", "by", "expected"),
    [
        ("obligation_fail_rate", (), {(): 0.5}),
        ("eval_cost_share", (), {(): 0.1}),
        ("eval_cost_share", ("agent",), {("claims",): 0.25, ("refunds",): 0.0}),
        ("model_spend_usd", ("purpose",), {("agent",): 0.9, ("eval",): 0.1}),
        ("promises_not_kept", ("rule",), {("promises",): 1.0}),
    ],
)
def test_measures_without_a_definition_worked_by_hand(
    name: str, by: tuple[str, ...], expected: dict[tuple[str, ...], float]
) -> None:
    got = rows(semantic.BY_NAME[name], by)
    got = {k: v for k, v in got.items() if v}  # a saved question's count is 0 for other rules
    assert got == pytest.approx({k: v for k, v in expected.items() if v})


def test_a_split_the_table_has_no_column_for_is_refused() -> None:
    with pytest.raises(ValueError, match="can't be split"):
        semantic.sql(semantic.BY_NAME["turns"], ("rule",))


def test_cube_and_metric_views_carry_the_tested_expressions() -> None:
    cubes = {c["name"]: c for c in semantic.cube(schema="agent_ops")["cubes"]}
    for m in semantic.MEASURES:
        cm = next(x for x in cubes[f"agent_{m.table}"]["measures"] if x["name"] == m.name)
        assert cm["sql"] == m.expr and cm["type"] == "number"
        mv = semantic.metric_view(m.table, source=f"main.agent_ops.{m.table}")
        assert {"name": m.name, "expr": m.expr, "comment": m.title} in mv["measures"]
    assert cubes["agent_calls"]["sql_table"] == "agent_ops.calls"


def test_the_metric_view_sql_wraps_valid_yaml() -> None:
    text = semantic.metric_view_sql(semantic.VERDICTS, catalog="main", schema="agent_ops")
    assert text.startswith("CREATE OR REPLACE VIEW main.agent_ops.verdicts_metrics\nWITH METRICS")
    body = yaml.safe_load(text.split("$$")[1])
    assert body["version"] == 0.1 and body["source"] == "main.agent_ops.verdicts"
