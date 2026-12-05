"""The MCP server: answers from the definitions, refuses anything else, and
only reads."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from evalharness import findings, scores, semantic
from evalharness.mcp_server import DAY, AskError, Insights, server
from evalharness.metrics import CALLS_TABLE, TURN, Call
from evalharness.report import Verdict
from test_metrics import MADE

duckdb = pytest.importorskip("duckdb")
NOW = 100 * DAY


def history(tmp_path: Path) -> Path:
    """A history store: this week's calls (the made set) and last week's, where
    the claims agent's turns failed more."""
    path = tmp_path / "history.duckdb"
    d = duckdb.connect(str(path))
    d.execute(CALLS_TABLE)
    this_week = [
        Call(
            c.kind,
            c.agent,
            c.model,
            c.tool,
            c.failed,
            c.seconds,
            NOW - DAY,
            c.conversation,
            c.trace,
        )
        for c in MADE
    ]
    last_week = [
        Call(TURN, "claims", "", "", n < 2, 1.0, NOW - 9 * DAY, f"old-{n}", "t") for n in range(4)
    ]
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
            for c in [*this_week, *last_week]
        ],
    )
    d.execute(scores.VERDICTS_TABLE)
    d.execute(semantic.COSTS_TABLE)
    d.close()
    return path


def found(tmp_path: Path) -> Path:
    v = Verdict(
        NOW - DAY,
        "escalation",
        "decision_vs_should",
        "fail",
        "conv-7",
        finding_kinds=("under",),
        agent="claims",
        requirements=("B5.1",),
    )
    path = tmp_path / "findings.json"
    findings.save(findings.update({}, [v], now=NOW), path)
    return path


@pytest.fixture
def insights(tmp_path: Path) -> Insights:
    return Insights.duckdb(history(tmp_path), findings_path=found(tmp_path), now=lambda: NOW)


def test_list_metrics_names_every_measure_and_the_questions_they_answer(insights: Insights) -> None:
    got = insights.list_metrics()
    assert [m["name"] for m in got["measures"]] == [m.name for m in semantic.MEASURES]
    turn_rate = next(m for m in got["measures"] if m["name"] == "turn_error_rate")
    assert {a["id"] for a in turn_rate["answers"]} == {"A1", "A3"}
    assert "agent" in got["dimensions"]["calls"]


@pytest.mark.parametrize(
    ("measure", "by", "days", "rows"),
    [
        (
            "turns",
            ["agent"],
            7,
            [{"agent": "claims", "value": 4}, {"agent": "refunds", "value": 2}],
        ),
        (
            "turn_error_rate",
            ["agent"],
            7,
            [{"agent": "claims", "value": 0.25}, {"agent": "refunds", "value": 0.0}],
        ),
        ("turns", [], 14, [{"value": 10}]),
    ],
)
def test_query_answers_from_the_definitions(
    insights: Insights, measure: str, by: list[str], days: int, rows: list[dict[str, Any]]
) -> None:
    got = insights.query(measure, by, days)["rows"]
    assert got == [pytest.approx(r) for r in rows]


def test_compare_puts_this_week_beside_the_one_before(insights: Insights) -> None:
    rows = insights.compare("turn_error_rate", ["agent"], 7)["rows"]
    claims = next(r for r in rows if r["agent"] == "claims")
    assert claims["this_period"] == pytest.approx(0.25)
    assert claims["period_before"] == pytest.approx(0.5)
    assert claims["change"] == pytest.approx(-0.25)


@pytest.mark.parametrize(
    ("measure", "by", "days", "error"),
    [
        ("select * from calls", [], 7, "unknown measure"),
        ("turns", ["rule"], 7, "can't be split"),
        ("turns", ["agent; drop table calls"], 7, "can't be split"),
        ("turns", [], 0, "between 1 and 90"),
        ("turns", [], 365, "between 1 and 90"),
    ],
)
def test_anything_but_names_is_refused(
    insights: Insights, measure: str, by: list[str], days: int, error: str
) -> None:
    with pytest.raises(AskError, match=error):
        insights.query(measure, by, days)


def test_findings_are_listed_and_explained(insights: Insights) -> None:
    top = insights.top_findings()
    assert top["states"]["new"] == 1
    fid = top["findings"][0]["id"]
    got = insights.explain_finding(fid)
    assert got["rule"] == "escalation" and got["sessions"] == ("conv-7",)
    assert got["saved_questions"] == ["under_escalations"]
    assert "handed over" in got["what_it_means"]
    with pytest.raises(AskError, match="no finding"):
        insights.explain_finding("F-nope")


def test_the_store_is_opened_read_only(insights: Insights) -> None:
    with pytest.raises(Exception, match="read-only"):
        insights.run("delete from calls")


def test_the_mcp_server_lists_five_read_only_tools_and_answers(insights: Insights) -> None:
    pytest.importorskip("mcp")
    srv = server(insights)
    tools = asyncio.run(srv.list_tools())
    assert sorted(t.name for t in tools) == sorted(
        ["list_metrics", "query", "compare", "top_findings", "explain_finding"]
    )
    assert all(t.annotations and t.annotations.read_only_hint for t in tools)
    result = asyncio.run(srv.call_tool("query", {"measure": "turns", "by": ["agent"]}))
    assert "claims" in str(result)
