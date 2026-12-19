"""The ops question catalog: well formed, linked to the built saved questions,
and the rule for which tools can answer each question."""

from __future__ import annotations

import re

import pytest

from evalharness.ops_catalog import (
    BY_ID,
    CATALOG,
    CONTENT,
    GROUPS,
    META,
    NEEDS,
    PRICE,
    PROMETHEUS,
    TRACE_STORES,
    VERDICT,
    OpsQuestion,
)
from evalharness.questions import BY_NAME, QUESTIONS


def test_ids_are_unique_and_shaped_like_group_plus_number() -> None:
    assert len(BY_ID) == len(CATALOG)
    for x in CATALOG:
        assert re.fullmatch(r"[A-L]\d{1,2}", x.id), x.id
        assert x.group in GROUPS


def test_every_need_is_a_known_kind() -> None:
    for x in CATALOG:
        assert x.needs, x.id
        assert x.needs <= NEEDS.keys(), x.id


@pytest.mark.parametrize(
    ("group", "count"),
    [
        ("A", 5),
        ("B", 5),
        ("C", 7),
        ("D", 6),
        ("E", 8),
        ("F", 7),
        ("G", 6),
        ("H", 3),
        ("I", 4),
        ("J", 4),
        ("K", 4),
        ("L", 3),
    ],
)
def test_group_sizes(group: str, count: int) -> None:
    assert sum(1 for x in CATALOG if x.group == group) == count


def test_every_built_saved_question_is_in_the_catalog_once() -> None:
    saved = [x.saved for x in CATALOG if x.saved]
    assert sorted(saved) == sorted(q.name for q in QUESTIONS)
    assert all(name in BY_NAME for name in saved)


@pytest.mark.parametrize(
    ("question", "prometheus"),
    [
        (OpsQuestion("A1", "error rate", frozenset({META})), True),
        (OpsQuestion("C1", "spend", frozenset({META, PRICE})), True),
        (OpsQuestion("F3", "score trend", frozenset({VERDICT})), True),
        (OpsQuestion("B3", "slowest conversations", frozenset({META}), drill=True), False),
        (OpsQuestion("I3", "topics", frozenset({CONTENT})), False),
        (OpsQuestion("F7", "worst kinds", frozenset({CONTENT, VERDICT})), False),
    ],
)
def test_prometheus_answers_only_population_numbers(
    question: OpsQuestion, prometheus: bool
) -> None:
    assert question.answered_by[:3] == TRACE_STORES
    assert (PROMETHEUS in question.answered_by) is prometheus


@pytest.mark.parametrize(
    ("qid", "built"), [("E5", True), ("F5", True), ("B1", True), ("A1", False), ("L1", False)]
)
def test_built_means_a_saved_question_exists(qid: str, built: bool) -> None:
    assert BY_ID[qid].built is built


@pytest.mark.parametrize(
    ("qid", "status"),
    [
        ("E5", "built"),
        ("F3", "built"),
        ("K3", "built"),
        ("C6", "partly"),
        ("J1", "partly"),
        ("A1", "partly"),
        ("B3", "built"),
        ("A2", "not built"),
        ("L1", "not built"),
    ],
)
def test_status_names_what_already_answers_it(qid: str, status: str) -> None:
    x = BY_ID[qid]
    assert x.status == status
    assert bool(x.built_by) is (status != "not built")


# --- Azure's native answers (Phase 0 of T-168) ---------------------------------

from evalharness.ops_azure import ADOPT, AZURE, VERDICTS  # noqa: E402


def test_azure_has_an_entry_for_every_open_question_and_none_for_a_built_one() -> None:
    open_ids = {x.id for x in CATALOG if not x.built}
    assert set(AZURE) == open_ids


@pytest.mark.parametrize("id_", sorted(AZURE))
def test_each_azure_entry_is_well_formed(id_: str) -> None:
    native = AZURE[id_]
    assert native.verdict in VERDICTS
    assert native.screen
    assert native.url.startswith("http")
    # Anything not adopted whole says what is left for us.
    assert native.missing or native.verdict == ADOPT
