"""A · Is it working right now? What Azure's own screens leave open.

A1  the error rate against its own normal (Foundry's Monitor tab compares with the
    previous period but has no baseline for a 15-minute window);
A4  time to first token going up, per agent and model (Azure's Normalized Time to
    First Byte is per deployment only): the average `gen_ai.server.time_to_first_token`
    of the last quarter hour against the day before. Only partly answered: a rising
    first token is how a provider's queue shows in traces, but the queue itself (how
    many requests wait, and for how long, before the model or the agent takes them)
    is in no span, so queue depth is still unanswered;
A5  failure right after a deployment (no deploy marker on agents, so a new release
    is recognised by its version appearing).
"""

from __future__ import annotations

from collections.abc import Sequence

from evalharness.insights.base import (
    ALERT,
    GENAI,
    MODEL,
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
TTFT = "gen_ai.server.time_to_first_token"
TTFT_MIN_CALLS = 20
TTFT_FLOOR_S = 1.0
TTFT_FACTOR = 2.0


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


def _ttft(span: Span) -> float | None:
    value = span.attributes.get(TTFT)
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first_token(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        recent: dict[tuple[str, str], list[float]] = {}
        normal: dict[tuple[str, str], list[float]] = {}
        for s, _ in steps(spans, MODEL, vocab):
            ttft = _ttft(s)
            if ttft is None:
                continue
            key = (str(s.attributes.get(vocab.agent, "")), str(s.attributes.get(vocab.model, "")))
            if now - WINDOW_M * 60 < s.start <= now:
                recent.setdefault(key, []).append(ttft)
            elif now - (WINDOW_M + BASELINE_M) * 60 < s.start <= now - WINDOW_M * 60:
                normal.setdefault(key, []).append(ttft)
        out: Rows = {}
        for key, xs in recent.items():
            if key not in normal:
                continue  # nothing to say it went up from
            avg, base = sum(xs) / len(xs), sum(normal[key]) / len(normal[key])
            if len(xs) >= TTFT_MIN_CALLS and avg > TTFT_FLOOR_S and avg > TTFT_FACTOR * base:
                out[key] = {"ttft": avg, "base": base, "calls": float(len(xs))}
        return out

    return reference


def _first_token_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (MODEL,),
        when=f"> ago({WINDOW_M + BASELINE_M}m)",
        extend={"agent": "agent", "model": "model", "ttft": "." + TTFT},
    )
    return "\n".join(
        [
            f"let rows = ({rows.replace(chr(10), ' ')}"
            " | extend ttft = todouble(ttft) | where isnotnull(ttft));",
            f"let now_ = rows | where TimeGenerated > ago({WINDOW_M}m)"
            " | summarize calls = count(), ttft = avg(ttft) by agent, model;",
            f"let normal = rows | where TimeGenerated <= ago({WINDOW_M}m)"
            " | summarize base = avg(ttft) by agent, model;",
            "now_",
            "| join kind=inner normal on agent, model",
            f"| where calls >= {TTFT_MIN_CALLS} and ttft > {TTFT_FLOOR_S:g}"
            f" and ttft > {TTFT_FACTOR:g} * base",
            "| project agent, model, calls, ttft, base",
        ]
    )


def _calls(vocab, n, *, ttft, start, every=20.0, model="gpt-4o"):
    extra = {} if ttft is None else {"gen_ai__server__time_to_first_token": ttft}
    return tuple(
        make_span(MODEL, start + i * every, vocab=vocab, model=model, **extra) for i in range(n)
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
    fast_day = _calls(vocab, 100, ttft=0.5, start=now - day, every=800.0)
    slow_day = _calls(vocab, 100, ttft=2.0, start=now - day, every=800.0)
    slow_now = _calls(vocab, 25, ttft=3.0, start=now - 800)
    fast_now = _calls(vocab, 25, ttft=0.6, start=now - 800)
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
        Insight(
            "first_token_rising",
            "Time to first token is going up for an agent's model",
            ("A4",),
            ALERT,
            _first_token_kql(vocab),
            _first_token(vocab),
            (
                Case(
                    "the first token is six times slower than yesterday",
                    fast_day + slow_now,
                    now=now,
                    expect={("claims", "gpt-4o"): {"ttft": 3.0, "base": 0.5, "calls": 25.0}},
                ),
                Case("as fast as yesterday", fast_day + fast_now, now=now),
                Case("slow is the usual for this model", slow_day + slow_now, now=now),
                Case(
                    "too few calls to say",
                    fast_day + _calls(vocab, 5, ttft=3.0, start=now - 800),
                    now=now,
                ),
                Case(
                    "calls that record no first token",
                    fast_day + _calls(vocab, 25, ttft=None, start=now - 800),
                    now=now,
                ),
                Case("no day before to compare with", slow_now, now=now),
            ),
            needs=(vocab.agent, vocab.model, TTFT),
            window_minutes=WINDOW_M + BASELINE_M,
            severity="ticket",
            what=f"The average time to first token of an agent's model calls over the last "
            f"{WINDOW_M} minutes is more than {TTFT_FACTOR:g} times its average over the day "
            f"before, and above {TTFT_FLOOR_S:g} s: requests are likely queuing at the provider.",
            first="Check the deployment's throttling (429s) and provisioned throughput; compare "
            "with the provider's status page and other models.",
            params={
                "min_calls": TTFT_MIN_CALLS,
                "floor_seconds": TTFT_FLOOR_S,
                "factor": TTFT_FACTOR,
            },
        ),
    )
