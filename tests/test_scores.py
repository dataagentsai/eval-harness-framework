"""Scores: every writer's query gives the number the plain-Python reference
gives on the same verdicts. SQL runs in DuckDB and PromQL in promtool; KQL's
text is checked here and its numbers live (scripts/insights_on_app_insights.py)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from evalharness import ops_catalog
from evalharness.report import Verdict
from evalharness.scores import (
    BY_ID,
    PROM_LABEL,
    SCORES,
    VERDICTS_TABLE,
    Answer,
    answer,
    counters,
    kql,
    promql,
    row,
    sql,
)


def v(
    rule: str, label: str, *, agent: str = "claims", synthetic: bool = False, n: int = 0
) -> Verdict:
    return Verdict(
        at=100.0 + n,
        rule=rule,
        check="decision_vs_should" if rule == "escalation" else "claim_needs_action",
        label=label,
        session=f"conv-{n}",
        agent=agent,
        synthetic=synthetic,
    )


# escalation: 1 fail of 3 judged, 1 skip; promises: 0 fails of 2 judged; refunds'
# rule only skipped, so it has no failure rate; a synthetic fail is left out.
VERDICTS = [
    v("escalation", "pass", n=1),
    v("escalation", "pass", n=2),
    v("escalation", "fail", n=3),
    v("escalation", "skip", n=4),
    v("promises", "pass", n=1),
    v("promises", "pass", n=2),
    v("promises", "not_applicable", n=3),
    v("limit", "skip", agent="refunds", n=5),
    v("limit", "error", agent="refunds", n=6),
    v("escalation", "fail", synthetic=True, n=9),
]


@pytest.mark.parametrize(
    ("score", "by", "synthetic", "expected"),
    [
        (
            "verdicts",
            ("rule",),
            False,
            {("escalation",): {"count": 4}, ("promises",): {"count": 3}, ("limit",): {"count": 2}},
        ),
        (
            "verdicts",
            ("rule",),
            True,
            {("escalation",): {"count": 5}, ("promises",): {"count": 3}, ("limit",): {"count": 2}},
        ),
        (
            "rule_fail_rate",
            None,
            False,
            {("escalation",): {"rate": 1 / 3}, ("promises",): {"rate": 0.0}},
        ),
        (
            "rule_fail_rate",
            None,
            True,
            {("escalation",): {"rate": 0.5}, ("promises",): {"rate": 0.0}},
        ),
        ("rule_fail_rate", ("agent",), False, {("claims",): {"rate": 0.2}}),
        (
            "unjudged_share",
            None,
            False,
            {
                ("escalation",): {"rate": 0.25},
                ("promises",): {"rate": 0.0},
                ("limit",): {"rate": 1.0},
            },
        ),
    ],
)
def test_the_reference_answer_worked_by_hand(
    score: str, by: Any, synthetic: bool, expected: Answer
) -> None:
    same(answer(BY_ID[score], VERDICTS, by, synthetic=synthetic), expected)


def same(got: Answer, expected: Answer) -> None:
    assert got.keys() == expected.keys()
    for key, values in expected.items():
        assert got[key] == pytest.approx(values), key


@pytest.mark.parametrize(
    ("score", "by", "error"),
    [
        ("rule_fail_rate", ("label",), "share of labels"),
        ("verdicts", ("session",), "can't split by"),
    ],
)
def test_splits_that_make_no_sense_are_refused(score: str, by: Any, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        answer(BY_ID[score], VERDICTS, by)


def test_every_score_answers_a_catalogued_ops_question() -> None:
    for s in SCORES:
        assert s.questions and set(s.questions) <= set(ops_catalog.BY_ID), s.id


# ---------------------------------------------------------------- SQL


@pytest.mark.parametrize("synthetic", [False, True])
@pytest.mark.parametrize("score", [s.id for s in SCORES])
def test_sql_gives_the_reference_answer(score: str, synthetic: bool) -> None:
    duckdb = pytest.importorskip("duckdb")
    db = duckdb.connect()
    db.execute(VERDICTS_TABLE)
    db.executemany(
        "insert into verdicts values (?,?,?,?,?,?,?,?,?,?,?)", [row(x) for x in VERDICTS]
    )
    s = BY_ID[score]
    cur = db.execute(sql(s, synthetic=synthetic))
    names = [d[0] for d in cur.description]
    got: Answer = {}
    for r in cur.fetchall():
        rec = dict(zip(names, r, strict=True))
        key = tuple(str(rec[d]) for d in s.by)
        got[key] = {k: float(x) for k, x in rec.items() if k not in s.by}
    same(got, answer(s, VERDICTS, synthetic=synthetic))


# ---------------------------------------------------------------- PromQL

promtool = pytest.mark.skipif(shutil.which("promtool") is None, reason="promtool not installed")


def promtool_file(verdicts: list[Verdict]) -> str:
    """Counters at 0 for two minutes, then at their totals: a one-hour increase
    is exactly the total."""
    lines = ["fuzzy_compare: true", "tests:", "  - interval: 1m", "    input_series:"]
    for series, value in counters(verdicts).items():
        lines += [f"      - series: '{series}'", f"        values: '0 0{f' {value!r}' * 58}'"]
    lines.append("    promql_expr_test:")
    for s in SCORES:
        for synthetic in (False, True):
            lines += [
                f"      - expr: '{promql(s, synthetic=synthetic)}'",
                "        eval_time: 59m",
                "        exp_samples:",
            ]
            for key, values in answer(s, verdicts, synthetic=synthetic).items():
                labels = ",".join(f'{PROM_LABEL[d]}="{x}"' for d, x in zip(s.by, key, strict=True))
                value = next(iter(values.values()))
                lines += [f"          - labels: '{{{labels}}}'", f"            value: {value!r}"]
    return "\n".join(lines) + "\n"


@promtool
def test_promql_gives_the_reference_answer_from_the_counter(tmp_path: Path) -> None:
    path = tmp_path / "scores.test.yml"
    path.write_text(promtool_file(VERDICTS))
    run = subprocess.run(["promtool", "test", "rules", str(path)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr


# ---------------------------------------------------------------- KQL


@pytest.mark.parametrize(
    ("score", "kwargs", "has", "lacks"),
    [
        ("verdicts", {}, ["summarize count = count() by rule, label", "!~ 'true'"], ["bin("]),
        ("verdicts", {"synthetic": True}, ["count()"], ["evalharness.synthetic"]),
        ("rule_fail_rate", {}, ["where judged > 0", "todouble(fails) / judged"], []),
        (
            "unjudged_share",
            {"when": "{TimeRange}", "agent": "{Agent}", "bin": "1d"},
            ["TimeGenerated {TimeRange}", "bin(TimeGenerated, 1d)", 'agent == "{Agent}"'],
            ["ago("],
        ),
    ],
)
def test_kql_text(score: str, kwargs: dict[str, Any], has: list[str], lacks: list[str]) -> None:
    text = kql(BY_ID[score], **kwargs)
    for h in has:
        assert h in text
    for x in lacks:
        assert x not in text
