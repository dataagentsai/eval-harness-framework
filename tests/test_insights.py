"""Every insight: its reference answers each of its cases, its query is well
formed, and together they cover the questions Azure leaves open (T-168, Phase 1).

The query is also run live against App Insights by
`scripts/insights_on_app_insights.py`; here it is checked as text."""

from __future__ import annotations

import pytest

from evalharness import insights as registry
from evalharness.insights.base import AZURE_LOOKBACK_MINUTES, Case, Insight
from evalharness.metrics import GENAI, HARNESS
from evalharness.ops_azure import ADOPT, AZURE
from evalharness.ops_catalog import BY_ID

INSIGHTS = registry.all_insights()
CASES = [(i, c) for i in INSIGHTS for c in i.cases]


def _ids(pairs: list[tuple[Insight, Case]]) -> list[str]:
    return [f"{i.id}: {c.name}" for i, c in pairs]


@pytest.mark.parametrize(("insight", "case"), CASES, ids=_ids(CASES))
def test_the_reference_answers_each_case(insight: Insight, case: Case) -> None:
    got = insight.reference(case.spans, case.verdicts, case.now)
    assert set(got) == set(case.expect)
    for key, values in case.expect.items():
        for name, value in values.items():
            assert got[key][name] == pytest.approx(value)


@pytest.mark.parametrize("insight", INSIGHTS, ids=[i.id for i in INSIGHTS])
def test_an_insight_has_cases_that_fire_and_cases_that_stay_quiet(insight: Insight) -> None:
    fires = [c for c in insight.cases if c.expect]
    quiet = [c for c in insight.cases if not c.expect]
    assert fires
    assert quiet


@pytest.mark.parametrize("insight", INSIGHTS, ids=[i.id for i in INSIGHTS])
def test_an_insight_names_real_open_questions(insight: Insight) -> None:
    assert insight.questions
    for q in insight.questions:
        assert q in BY_ID, q
        assert q in AZURE, f"{q} is built or unknown"


@pytest.mark.parametrize("insight", INSIGHTS, ids=[i.id for i in INSIGHTS])
def test_an_alert_fits_the_two_day_look_back_of_an_azure_log_alert(insight: Insight) -> None:
    if insight.alerts:
        assert insight.window_minutes <= AZURE_LOOKBACK_MINUTES
        assert insight.what
        assert insight.first


@pytest.mark.parametrize("vocab", [GENAI, HARNESS], ids=["genai", "harness"])
def test_the_query_is_written_for_either_vocabulary(vocab) -> None:
    for insight in registry.all_insights(vocab):
        text = insight.kql
        assert text.count("(") == text.count(")"), insight.id
        assert "union AppRequests, AppDependencies" in text or "AppTraces" in text, insight.id
        assert "ago(" in text, insight.id


def test_no_insight_id_is_used_twice() -> None:
    ids = [i.id for i in INSIGHTS]
    assert len(ids) == len(set(ids))


def test_every_insight_runs_over_a_vocabulary_that_names_its_attributes() -> None:
    for vocab in (GENAI, HARNESS):
        for insight in registry.all_insights(vocab):
            assert all(insight.needs), insight.id


def test_the_questions_azure_leaves_open_are_all_covered_or_listed_as_waiting() -> None:
    open_ids = {q for q, n in AZURE.items() if n.verdict != ADOPT}
    covered = {q for i in INSIGHTS for q in i.questions}
    waiting = set(registry.WAITING)
    assert not (covered & waiting)
    assert open_ids <= covered | waiting


def test_the_azure_pack_on_disk_is_current() -> None:  # run after the packs are rebuilt
    from pathlib import Path

    from evalharness.insights import azure

    packs = Path(__file__).resolve().parents[1] / "packs" / "azure"
    assert (packs / "insights.alerts.arm.json").read_text() == azure.alert_json(INSIGHTS)
    assert (packs / "insights.workbook.json").read_text() == azure.workbook_json(INSIGHTS)


def test_every_alert_in_the_arm_template_is_one_insight() -> None:
    from evalharness.insights import azure

    names = [r["tags"]["evalharness-insight"] for r in azure.alert_rules(INSIGHTS)["resources"]]
    assert names == [i.id for i in INSIGHTS if i.alerts]


def test_a_partly_answered_question_is_one_an_insight_covers() -> None:
    covered = {q for i in INSIGHTS for q in i.questions}
    assert set(registry.PARTIAL) <= covered
    assert all(registry.PARTIAL.values())
