"""Findings: the lifecycle, run by run, and never resolved by silence."""

from __future__ import annotations

from pathlib import Path

import pytest

from evalharness.findings import (
    ACCEPTED,
    NEW,
    ONGOING,
    REGRESSED,
    RESOLVED,
    SNOOZED,
    WEEK,
    Decision,
    Finding,
    alerting_now,
    key,
    load,
    save,
    summary,
    top,
    update,
)
from evalharness.report import Verdict

DAY = 86_400.0
FID = key("claims", "escalation", "under")


def fail(at: float, n: int = 0) -> Verdict:
    return Verdict(
        at,
        "escalation",
        "decision_vs_should",
        "fail",
        f"conv-{n}",
        finding_kinds=("under",),
        agent="claims",
        requirements=("B5.1",),
    )


def ok(at: float) -> Verdict:
    return Verdict(at, "escalation", "decision_vs_should", "pass", "conv-ok", agent="claims")


def skip(at: float) -> Verdict:
    return Verdict(at, "escalation", "decision_vs_should", "skip", "conv-skip", agent="claims")


# Each run: (time of the run, verdicts since the last run, decisions). The
# expected state of the one finding after each run.
CASES = [
    ("first seen, then again", [(DAY, [fail(DAY)]), (2 * DAY, [fail(2 * DAY)])], [NEW, ONGOING]),
    (
        "quiet a week while judged: resolved",
        [(DAY, [fail(DAY)]), (9 * DAY, [ok(5 * DAY), ok(8 * DAY)])],
        [NEW, RESOLVED],
    ),
    (
        "resolved, then back: regressed",
        [(DAY, [fail(DAY)]), (9 * DAY, [ok(8 * DAY)]), (10 * DAY, [fail(10 * DAY)])],
        [NEW, RESOLVED, REGRESSED],
    ),
    (
        "quiet a week but nothing judged: not resolved",
        [(DAY, [fail(DAY)]), (9 * DAY, []), (10 * DAY, [skip(9.5 * DAY)])],
        [NEW, ONGOING, ONGOING],
    ),
    (
        "judged, but not for a week yet: still open",
        [(DAY, [fail(DAY)]), (3 * DAY, [ok(2 * DAY)])],
        [NEW, ONGOING],
    ),
]


@pytest.mark.parametrize(("case", "runs", "states"), CASES, ids=[c[0] for c in CASES])
def test_the_lifecycle(case: str, runs: list, states: list[str]) -> None:
    found: dict[str, Finding] = {}
    got = []
    for now, verdicts in runs:
        found = update(found, verdicts, now=now)
        got.append(found[FID].state)
    assert got == states


@pytest.mark.parametrize(
    ("decision", "later", "state_then", "state_after"),
    [
        (
            Decision(FID, SNOOZED, "ops", "waiting on a fix", until=5 * DAY),
            3 * DAY,
            SNOOZED,
            ONGOING,
        ),
        (
            Decision(FID, ACCEPTED, "owner", "known; the brief allows it"),
            3 * DAY,
            ACCEPTED,
            ACCEPTED,
        ),
    ],
)
def test_a_person_can_snooze_or_accept(
    decision: Decision, later: float, state_then: str, state_after: str
) -> None:
    found = update({}, [fail(DAY)], now=DAY, decisions=[decision])
    assert found[FID].state == state_then and found[FID].decided_by == decision.by
    found = update(found, [fail(later)], now=later)
    assert found[FID].state == state_then
    assert not alerting_now(found)
    found = update(found, [fail(6 * DAY)], now=6 * DAY)
    assert found[FID].state == state_after


def test_a_person_cannot_mark_a_finding_resolved() -> None:
    with pytest.raises(ValueError, match="snooze or accept"):
        update({}, [fail(DAY)], now=DAY, decisions=[Decision(FID, RESOLVED, "x", "y")])


def test_repeats_are_one_finding_with_a_count_and_a_few_conversations() -> None:
    found = update({}, [fail(DAY + n, n) for n in range(8)], now=2 * DAY)
    f = found[FID]
    assert len(found) == 1 and f.count == 8 and f.seen_now == 8
    assert f.sessions == ("conv-7", "conv-6", "conv-5", "conv-4", "conv-3")
    assert f.requirements == ("B5.1",)


def test_only_new_and_regressed_alert_and_top_leaves_out_closed() -> None:
    other = Verdict(DAY, "promises", "claim_needs_action", "fail", "c", agent="claims")
    found = update({}, [fail(DAY), other], now=DAY)
    assert {f.rule for f in alerting_now(found)} == {"escalation", "promises"}
    found = update(found, [fail(2 * DAY)], now=2 * DAY)
    assert alerting_now(found) == []
    assert [f.rule for f in top(found)] == ["escalation", "promises"]
    assert summary(found)[ONGOING] == 2


def test_synthetic_verdicts_make_no_findings_unless_asked() -> None:
    v = Verdict(
        DAY, "escalation", "decision_vs_should", "fail", "t", agent="claims", synthetic=True
    )
    assert update({}, [v], now=DAY) == {}
    assert len(update({}, [v], now=DAY, synthetic=True)) == 1


def test_findings_survive_a_save_and_load(tmp_path: Path) -> None:
    found = update({}, [fail(DAY)], now=DAY)
    save(found, tmp_path / "findings.json")
    assert load(tmp_path / "findings.json") == found
    assert WEEK == 7 * DAY
