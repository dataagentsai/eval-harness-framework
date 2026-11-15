"""Stores by role (T31) and the planner that routes each ops question."""

from __future__ import annotations

from typing import Any

import pytest

from evalharness.ops_catalog import BY_ID, CATALOG
from evalharness.stores import DETAIL, NUMBERS, BindingError, load, plan, route, stores

AZURE = {
    "detail": {"tool": "app_insights", "keeps": "all", "words": False},
    "numbers": {"tool": "app_insights", "from": "spans"},
}
OPEN = {
    "detail": {"tool": "langfuse", "keeps": "all", "words": True},
    "numbers": {"tool": "prometheus", "from": "collector"},
}
SAMPLED = {"detail": {"tool": "langfuse", "keeps": "sample", "words": True}}
SAMPLED_KNOWN = {"detail": {"tool": "langfuse", "keeps": "sample", "share": 0.1, "words": True}}
SAMPLED_WITH_COUNTERS = {**SAMPLED, "numbers": {"tool": "prometheus", "from": "collector"}}
SAMPLED_ONE_STORE = {
    "detail": {"tool": "app_insights", "keeps": "sample"},
    "numbers": {"tool": "app_insights", "from": "spans"},
}
NUMBERS_ONLY = {"numbers": {"tool": "prometheus", "from": "sdk"}}

# B1 is a total (response times); E5 opens conversations from verdicts;
# I3 reads the words (what people ask about).


@pytest.mark.parametrize(
    ("binding", "question", "role", "tool", "reason"),
    [
        # one store that keeps everything answers both kinds
        (AZURE, "B1", NUMBERS, "app_insights", "counted from the spans"),
        (AZURE, "E5", DETAIL, "app_insights", "opens the conversations"),
        (AZURE, "I3", None, None, "doesn't keep the words"),
        # two stores: totals go to the cheap one, conversations to the detail one
        (OPEN, "B1", NUMBERS, "prometheus", "from counters"),
        (OPEN, "E5", DETAIL, "langfuse", "opens the conversations"),
        (OPEN, "I3", DETAIL, "langfuse", "opens the conversations"),
        # sampled traces and nothing that counts everything: a total is refused
        (SAMPLED, "B1", None, None, "sampled"),
        (SAMPLED, "E5", DETAIL, "langfuse", "sample only"),
        # the same, but one store pretending to count from its own sample
        (SAMPLED_ONE_STORE, "B1", None, None, "sampled"),
        # a known share: answered, scaled, and marked as an estimate
        (SAMPLED_KNOWN, "B1", DETAIL, "langfuse", "10% sample"),
        # counters added up before sampling stay right
        (SAMPLED_WITH_COUNTERS, "B1", NUMBERS, "prometheus", "from counters"),
        # counters alone: totals yes, conversations no
        (NUMBERS_ONLY, "B1", NUMBERS, "prometheus", "from counters"),
        (NUMBERS_ONLY, "E5", None, None, "no detail store"),
        ({}, "B1", None, None, "no store"),
    ],
)
def test_a_question_goes_to_the_cheapest_role_that_can_answer_it(
    binding: dict[str, Any], question: str, role: str | None, tool: str | None, reason: str
) -> None:
    got = route(BY_ID[question], stores(binding))
    assert (got.role, got.tool) == (role, tool)
    assert got.answerable is (role is not None)
    assert reason in got.reason


@pytest.mark.parametrize(
    ("binding", "scale", "estimate"),
    [(AZURE, 1.0, False), (SAMPLED_KNOWN, 10.0, True), (SAMPLED_WITH_COUNTERS, 1.0, False)],
)
def test_a_count_from_a_known_sample_is_scaled_and_marked(
    binding: dict[str, Any], scale: float, estimate: bool
) -> None:
    got = route(BY_ID["B1"], stores(binding))
    assert got.scale == pytest.approx(scale)
    assert got.estimate is estimate


@pytest.mark.parametrize(
    ("binding", "says"),
    [
        ({"traces": {"tool": "x"}}, "unknown store role"),
        ({"detail": {"keeps": "all"}}, "needs a `tool`"),
        ({"detail": {"tool": "x", "keeps": "some"}}, "`all` or `sample`"),
        ({"detail": {"tool": "x", "share": 0.1}}, "share goes with"),
        ({"detail": {"tool": "x", "keeps": "sample", "share": 1.5}}, "between 0 and 1"),
        ({"detail": {"tool": "x", "retention": 30}}, "unknown key"),
        ({"numbers": {"tool": "x", "from": "nowhere"}}, "from is one of"),
        # counting from spans needs the spans: a detail store on the same tool
        ({"numbers": {"tool": "x", "from": "spans"}}, "same tool"),
        ({"detail": {"tool": "y"}, "numbers": {"tool": "x", "from": "spans"}}, "same tool"),
    ],
)
def test_a_binding_that_cannot_be_true_is_refused(binding: dict[str, Any], says: str) -> None:
    with pytest.raises(BindingError, match=says):
        stores(binding)


@pytest.mark.parametrize(
    ("stack", "detail", "numbers", "unanswerable"),
    [
        # Azure keeps no words (T30): the questions that read them can't be answered
        ("azure", "app_insights", "app_insights", {"F7", "I3", "L1"}),
        ("open", "langfuse", "prometheus", set()),
    ],
)
def test_the_shipped_stacks_route_the_whole_catalog(
    stack: str, detail: str, numbers: str, unanswerable: set[str]
) -> None:
    s = load(stack)
    assert s.detail is not None and s.detail.tool == detail
    assert s.numbers is not None and s.numbers.tool == numbers
    routes = plan(s)
    assert len(routes) == len(CATALOG)
    assert {r.question for r in routes if not r.answerable} == unanswerable
    for r in routes:
        if r.answerable:
            assert r.role == (NUMBERS if BY_ID[r.question].total else DETAIL)
