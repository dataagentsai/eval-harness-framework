"""A · Is it working right now? What Azure's own screens leave open.

A1  the error rate against its own normal (Foundry's Monitor tab compares with the
    previous period but has no baseline for a 15-minute window);
A5  failure right after a deployment (no deploy marker on agents, so a new release
    is recognised by its version appearing).
"""

from __future__ import annotations

from collections.abc import Sequence

from evalharness.insights.base import (
    ALERT,
    GENAI,
    TURN,
    Case,
    Insight,
    Rows,
    Vocabulary,
    base_kql,
    make_span,
    steps,
)
from evalharness.report import Verdict
from evalharness.traces import Span

MIN_TURNS = 20
FLOOR = 0.02
FACTOR = 3.0
WINDOW_M = 15
BASELINE_M = 24 * 60
RELEASE_WINDOW_M = 60


def _rate(rows: Sequence[tuple[Span, bool]]) -> float:
    return sum(f for _, f in rows) / len(rows)


def _vs_normal(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        recent: dict[str, list[tuple[Span, bool]]] = {}
        normal: dict[str, list[tuple[Span, bool]]] = {}
        for s, failed in steps(spans, TURN, vocab):
            agent = str(s.attributes.get(vocab.agent, ""))
            if now - WINDOW_M * 60 < s.start <= now:
                recent.setdefault(agent, []).append((s, failed))
            elif now - (WINDOW_M + BASELINE_M) * 60 < s.start <= now - WINDOW_M * 60:
                normal.setdefault(agent, []).append((s, failed))
        out: Rows = {}
        for agent, rows in recent.items():
            rate = _rate(rows)
            base = _rate(normal[agent]) if agent in normal else 0.0
            if len(rows) >= MIN_TURNS and rate > FLOOR and rate > FACTOR * base:
                out[(agent,)] = {"rate": rate, "base": base, "turns": float(len(rows))}
        return out

    return reference


def _vs_normal_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({WINDOW_M + BASELINE_M}m)",
        extend={"agent": "agent"},
    )
    return "\n".join(
        [
            f"let rows = ({rows.replace(chr(10), ' ')});",
            f"let now_ = rows | where TimeGenerated > ago({WINDOW_M}m)"
            " | summarize turns = count(), rate = todouble(countif(failed)) / count() by agent;",
            f"let normal = rows | where TimeGenerated <= ago({WINDOW_M}m)"
            " | summarize base = todouble(countif(failed)) / count() by agent;",
            "now_",
            "| join kind=leftouter normal on agent",
            "| extend base = coalesce(base, 0.0)",
            f"| where turns >= {MIN_TURNS} and rate > {FLOOR:g} and rate > {FACTOR:g} * base",
            "| project agent, turns, rate, base",
        ]
    )


def _release(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        recent: dict[tuple[str, str], list[tuple[Span, bool]]] = {}
        prior: dict[str, list[tuple[Span, bool]]] = {}
        known: dict[str, set[str]] = {}
        for s, failed in steps(spans, TURN, vocab):
            agent = str(s.attributes.get(vocab.agent, ""))
            version = str(s.attributes.get(vocab.version, ""))
            if now - RELEASE_WINDOW_M * 60 < s.start <= now:
                recent.setdefault((agent, version), []).append((s, failed))
            elif (
                now - (RELEASE_WINDOW_M + BASELINE_M) * 60 < s.start <= now - RELEASE_WINDOW_M * 60
            ):
                prior.setdefault(agent, []).append((s, failed))
                known.setdefault(agent, set()).add(version)
        out: Rows = {}
        for (agent, version), rows in recent.items():
            if agent not in known or version in known[agent]:
                continue  # no earlier release to compare with, or not a new one
            rate, base = _rate(rows), _rate(prior[agent])
            if len(rows) >= MIN_TURNS and rate > FLOOR and rate > FACTOR * base:
                out[(agent, version)] = {"rate": rate, "base": base, "turns": float(len(rows))}
        return out

    return reference


def _release_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({RELEASE_WINDOW_M + BASELINE_M}m)",
        extend={"agent": "agent", "version": "version"},
    )
    return "\n".join(
        [
            f"let rows = ({rows.replace(chr(10), ' ')});",
            f"let prior = rows | where TimeGenerated <= ago({RELEASE_WINDOW_M}m);",
            "let normal = prior | summarize base = todouble(countif(failed)) / count() by agent;",
            "let known = prior | distinct agent, version;",
            f"rows | where TimeGenerated > ago({RELEASE_WINDOW_M}m)",
            "| join kind=leftanti known on agent, version",
            "| join kind=inner normal on agent",
            "| summarize turns = count(), rate = todouble(countif(failed)) / count()"
            " by agent, version, base",
            f"| where turns >= {MIN_TURNS} and rate > {FLOOR:g} and rate > {FACTOR:g} * base",
            "| project agent, version, turns, rate, base",
        ]
    )


def _turns(vocab, n, *, failed, start, agent="claims", version="v1", every=10.0):
    return tuple(
        make_span(
            TURN, start + i * every, vocab=vocab, agent=agent, version=version, failed=i < failed
        )
        for i in range(n)
    )


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0
    day = 24 * 3600.0
    normal_day = _turns(vocab, 200, failed=2, start=now - day, every=300.0)  # 1% failing
    now_ok = _turns(vocab, 30, failed=0, start=now - 800, every=20.0)
    now_bad = _turns(vocab, 30, failed=6, start=now - 800, every=20.0)  # 20% failing
    noisy_day = _turns(vocab, 200, failed=40, start=now - day, every=300.0)  # 20% is normal
    few_bad = _turns(vocab, 5, failed=5, start=now - 800, every=20.0)
    old = _turns(vocab, 100, failed=1, start=now - 6 * 3600, every=100.0, version="v1")
    v2_bad = _turns(vocab, 25, failed=10, start=now - 3000, every=100.0, version="v2")
    v2_ok = _turns(vocab, 25, failed=0, start=now - 3000, every=100.0, version="v2")
    v1_bad_now = _turns(vocab, 25, failed=10, start=now - 3000, every=100.0, version="v1")
    return (
        Insight(
            "turns_failing_vs_normal",
            "Turns are failing more than they normally do",
            ("A1",),
            ALERT,
            _vs_normal_kql(vocab),
            _vs_normal(vocab),
            (
                Case(
                    "a spike over a quiet day",
                    normal_day + now_bad,
                    now=now,
                    expect={("claims",): {}},
                ),
                Case("a quiet quarter hour", normal_day + now_ok, now=now),
                Case("a bad rate that is the usual one", noisy_day + now_bad, now=now),
                Case("too few turns to say", normal_day + few_bad, now=now),
            ),
            needs=(vocab.agent,),
            window_minutes=WINDOW_M + BASELINE_M,
            severity="page",
            what=f"An agent's error rate over the last {WINDOW_M} minutes is more than "
            f"{FACTOR:g} times its rate over the day before, and above {FLOOR:.0%}.",
            first="Open the failed turns for that agent; check the model and tool error rates.",
            params={"min_turns": MIN_TURNS, "floor": FLOOR, "factor": FACTOR},
        ),
        Insight(
            "release_failing",
            "A new release is failing right after it appeared",
            ("A5",),
            ALERT,
            _release_kql(vocab),
            _release(vocab),
            (
                Case("a new version fails", old + v2_bad, now=now, expect={("claims", "v2"): {}}),
                Case("a new version is fine", old + v2_ok, now=now),
                Case("an old version failing is not a release", old + v1_bad_now, now=now),
                Case("the first release has nothing to compare with", v2_bad, now=now),
            ),
            needs=(vocab.agent, vocab.version),
            window_minutes=RELEASE_WINDOW_M + BASELINE_M,
            severity="page",
            what="A version of an agent that was not running the day before is failing more "
            f"than {FACTOR:g} times as often as the agent did before, within an hour of appearing.",
            first="Compare the new version's failures with the last release; consider a rollback.",
            params={"min_turns": MIN_TURNS, "floor": FLOOR, "factor": FACTOR},
        ),
    )
