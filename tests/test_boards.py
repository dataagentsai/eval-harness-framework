"""The board: both files come from the same definitions, every query in them
parses, and nothing the definitions offer is left off the board. The numbers
themselves are proved in test_metrics.py and test_scores.py; the KQL runs live
in scripts/insights_on_app_insights.py."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from evalharness import boards, metrics, questions, scores

promtool = pytest.mark.skipif(shutil.which("promtool") is None, reason="promtool not installed")
GRAFANA_VARIABLES = {"$__rate_interval": "5m", "$__range": "1h", "$agent": ".*"}


@promtool
def test_every_grafana_query_parses_in_prometheus(tmp_path: Path) -> None:
    rules = []
    for n, expr in enumerate(boards.promql_exprs()):
        for var, value in GRAFANA_VARIABLES.items():
            expr = expr.replace(var, value)
        rules.append({"record": f"board:panel_{n}", "expr": expr})
    path = tmp_path / "board.rules.yml"
    path.write_text(yaml.safe_dump({"groups": [{"name": "board", "rules": rules}]}, width=10_000))
    run = subprocess.run(["promtool", "check", "rules", str(path)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr


def test_grafana_panels_fit_the_grid_without_overlapping() -> None:
    taken: set[tuple[int, int]] = set()
    ids = set()
    for p in boards.grafana()["panels"]:
        g = p["gridPos"]
        assert g["x"] >= 0 and g["x"] + g["w"] <= 24, p["title"]
        cells = {
            (x, y) for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])
        }
        assert not cells & taken, p["title"]
        taken |= cells
        assert p["id"] not in ids
        ids.add(p["id"])


@pytest.mark.parametrize(
    ("source", "ids"),
    [
        (boards.METRIC, {m.id for m in metrics.METRICS}),
        (boards.SCORE, {s.id for s in scores.SCORES}),
        (boards.QUESTION, {q.name for q in questions.QUESTIONS}),
    ],
)
def test_everything_defined_is_on_the_board(source: str, ids: set[str]) -> None:
    assert {p.id for p in boards.BOARD.panels() if p.source == source} == ids


def test_lists_of_conversations_point_to_the_detail_store_in_grafana() -> None:
    lists = {
        p.heading
        for p in boards.BOARD.panels()
        if p.source == boards.QUESTION
        or (p.source == boards.METRIC and not metrics.BY_ID[p.id].total)
    }
    texts = {p["title"] for p in boards.grafana()["panels"] if p["type"] == "text"}
    assert texts == lists
    assert all(
        "Open in Langfuse" in p["options"]["content"]
        for p in boards.grafana()["panels"]
        if p["type"] == "text"
    )


def test_every_workbook_query_follows_the_time_range_and_agent() -> None:
    qs = boards.queries()
    assert len(qs) == len(boards.BOARD.panels())
    for title, q in qs:
        assert "TimeGenerated {TimeRange}" in q, title
        assert "{Agent}" in q, title
        assert "ago(" not in q, title


@pytest.mark.parametrize(
    ("vocab", "has"),
    [
        (metrics.GENAI, 'Properties["gen_ai.operation.name"]'),
        (metrics.HARNESS, 'Name in ("agent.turn")'),
    ],
)
def test_the_workbook_speaks_the_agents_span_names(vocab: metrics.Vocabulary, has: str) -> None:
    assert any(has in i["content"].get("query", "") for i in boards.workbook(vocab=vocab)["items"])


def test_the_arm_template_carries_the_workbook_and_its_version() -> None:
    t = boards.workbook_arm()
    res = t["resources"][0]
    assert res["type"] == "Microsoft.Insights/workbooks"
    assert json.loads(res["properties"]["serializedData"]) == boards.workbook()
    assert res["tags"]["evalharness-board"] == boards.BOARD_VERSION


def test_the_board_answers_these_ops_questions() -> None:
    assert set(boards.panels_by_question()) == {
        "A1",
        "A3",
        "B1",
        "B2",
        "B3",
        "D1",
        "D2",
        "F3",
        "G1",
        "K3",
    }
