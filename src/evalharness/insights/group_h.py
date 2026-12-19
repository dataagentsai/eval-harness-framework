"""H · Changes and regressions. What Azure's own screens leave open.

H3  the provider silently changed the model version: the model that answers a
    request for one model is not one that has answered it before.
"""

from __future__ import annotations

from collections.abc import Sequence

from evalharness.insights.base import (
    ALERT,
    GENAI,
    MODEL,
    Case,
    Insight,
    Rows,
    Vocabulary,
    base_kql,
    make_span,
    step_of,
)
from evalharness.report import Verdict
from evalharness.traces import Span

WINDOW_M = 60
BASELINE_M = 47 * 60  # an Azure log alert looks back 2,880 minutes at most


def _swapped(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        recent: dict[tuple[str, str], set[str]] = {}
        known: dict[tuple[str, str], set[str]] = {}
        for s in spans:
            if step_of(s, vocab) != MODEL:
                continue
            answered = str(s.attributes.get(vocab.response_model, ""))
            if not answered:
                continue
            key = (str(s.attributes.get(vocab.agent, "")), str(s.attributes.get(vocab.model, "")))
            if now - WINDOW_M * 60 < s.start <= now:
                recent.setdefault(key, set()).add(answered)
            elif now - (WINDOW_M + BASELINE_M) * 60 < s.start <= now - WINDOW_M * 60:
                known.setdefault(key, set()).add(answered)
        return {
            (*key, answer): {}
            for key, answers in recent.items()
            if key in known
            for answer in answers - known[key]
        }

    return reference


def _swapped_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (MODEL,),
        when=f"> ago({WINDOW_M + BASELINE_M}m)",
        extend={"agent": "agent", "asked": "model", "answered": "response_model"},
    )
    return "\n".join(
        [
            f"let rows = ({rows.replace(chr(10), ' ')} | where answered != '');",
            f"let known = rows | where TimeGenerated <= ago({WINDOW_M}m)"
            " | distinct agent, asked, answered;",
            "let seen = known | distinct agent, asked;",
            f"rows | where TimeGenerated > ago({WINDOW_M}m) | distinct agent, asked, answered",
            "| join kind=leftanti known on agent, asked, answered",
            "| join kind=inner seen on agent, asked",
            "| project agent, asked, answered",
        ]
    )


def _calls(vocab, n, *, answered, start, agent="claims", asked="gpt-4o"):
    return tuple(
        make_span(
            MODEL, start + i * 60.0, vocab=vocab, agent=agent, model=asked, response_model=answered
        )
        for i in range(n)
    )


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0
    day = 24 * 3600.0
    before = _calls(vocab, 20, answered="gpt-4o-2024-08-06", start=now - day)
    same = _calls(vocab, 5, answered="gpt-4o-2024-08-06", start=now - 1800)
    swapped = _calls(vocab, 5, answered="gpt-4o-2024-11-20", start=now - 1800)
    new_agent = _calls(vocab, 5, answered="gpt-4o-2024-11-20", start=now - 1800, agent="other")
    return (
        Insight(
            "model_version_changed",
            "The model that answers a request is not the one that answered before",
            ("H3",),
            ALERT,
            _swapped_kql(vocab),
            _swapped(vocab),
            (
                Case(
                    "the provider moved to a new snapshot",
                    before + swapped,
                    now=now,
                    expect={("claims", "gpt-4o", "gpt-4o-2024-11-20"): {}},
                ),
                Case("the same snapshot as before", before + same, now=now),
                Case("an agent with no history is not a swap", before + new_agent, now=now),
                Case(
                    "a response with no model named",
                    before + _calls(vocab, 3, answered="", start=now - 900),
                    now=now,
                ),
            ),
            needs=(vocab.agent, vocab.model, vocab.response_model),
            window_minutes=WINDOW_M + BASELINE_M,
            severity="ticket",
            what="A model deployment answered with a model version it had not answered with "
            "in the previous two days.",
            first="Check the provider's notices; re-run the quality checks on the new version.",
        ),
    )
