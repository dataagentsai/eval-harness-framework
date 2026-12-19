"""J · Models and providers. What Azure's own screens leave open.

J2  how often a turn fell back to a backup model: Azure has no fallback rate unless a
    gateway logs one. Read from the spans themselves: within one trace, a failed model call
    followed straight away by a successful call to a different model;
J3  how often calls come close to the model's context window, or the agent cut its input:
    Azure shows tokens per call but not against the model's limit;
J4  why responses stop (length, content filter, normal stop, tool calls), as a breakdown
    per agent and model: Azure records `gen_ai.response.finish_reasons` but draws no chart.

What each needs and what remains:

- J2 needs nothing beyond the model name and the call's status. A fallback the agent makes
  without a failed call first (for example on a slow answer) is not seen; an agent or
  gateway that says so itself can add an attribute later.
- J3 needs the context window per model, a parameter (`CONTEXT_LIMITS`, defaults for the
  models in the repo's test fixtures and cases). "Cutting input" is not in the GenAI
  conventions: the agent must write `evalharness.context.truncated` = "true" on a model
  call whose input it trimmed; without it only closeness to the limit is answered.
- J4 folds provider words into four classes (`max_tokens` is length, `end_turn` is stop,
  and so on); any other reason is kept as written.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from evalharness.insights.base import (
    GENAI,
    MODEL,
    QUERY,
    Case,
    Insight,
    Rows,
    Vocabulary,
    base_kql,
    kql_json,
    make_span,
    steps,
)
from evalharness.report import Verdict
from evalharness.traces import Span

IN = "gen_ai.usage.input_tokens"
OUT = "gen_ai.usage.output_tokens"
FINISH = "gen_ai.response.finish_reasons"
TRUNCATED = "evalharness.context.truncated"

CONTEXT_LIMITS: Mapping[str, int] = {
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-oss-120b": 131_072,
}
"""Context window in tokens, input and output together, by the model asked for."""
NEAR = 0.9
WINDOW_M = 24 * 60

REASONS: Mapping[str, tuple[str, ...]] = {
    "length": ("length", "max_tokens", "max_output_tokens"),
    "content_filter": ("content_filter", "safety", "refusal"),
    "stop": ("stop", "end_turn", "stop_sequence"),
    "tool_calls": ("tool_calls", "tool_use", "function_call"),
}


def _within(span: Span, now: float) -> bool:
    return now - WINDOW_M * 60 < span.start <= now


def _attr(span: Span, key: str) -> str:
    return str(span.attributes.get(key, ""))


def _num(span: Span, key: str) -> float:
    try:
        return float(span.attributes.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _one_line(text: str) -> str:
    return text.replace("\n", " ")


# ------------------------------------------------------------- J2 fallback


def _fallback(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        by_trace: dict[str, list[tuple[Span, bool]]] = {}
        for s, failed in steps(spans, MODEL, vocab):
            if _within(s, now):
                by_trace.setdefault(s.trace_id, []).append((s, failed))
        turns: dict[str, set[str]] = {}
        found: dict[tuple[str, str, str], int] = {}
        for trace, calls in by_trace.items():
            calls.sort(key=lambda c: c[0].start)
            for s, _ in calls:
                turns.setdefault(_attr(s, vocab.agent), set()).add(trace)
            for (a, a_failed), (b, b_failed) in zip(calls, calls[1:], strict=False):
                primary, backup = _attr(a, vocab.model), _attr(b, vocab.model)
                if a_failed and not b_failed and primary != backup:
                    key = (_attr(b, vocab.agent), primary, backup)
                    found[key] = found.get(key, 0) + 1
        return {
            key: {"fallbacks": float(n), "share": n / len(turns[key[0]])}
            for key, n in found.items()
        }

    return reference


def _fallback_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab, (MODEL,), when=f"> ago({WINDOW_M}m)", extend={"agent": "agent", "model": "model"}
    )
    return "\n".join(
        [
            f"let rows = ({_one_line(rows)});",
            "let turns = rows | distinct agent, OperationId | summarize turns = count() by agent;",
            "rows",
            "| sort by OperationId asc, TimeGenerated asc",
            "| extend p_op = prev(OperationId), primary = prev(model), p_failed = prev(failed)",
            "| where p_op == OperationId and p_failed and not(failed) and primary != model",
            "| summarize fallbacks = count() by agent, primary, backup = model",
            "| join kind=inner turns on agent",
            "| extend share = todouble(fallbacks) / turns",
            "| project agent, primary, backup, fallbacks, share",
        ]
    )


# ------------------------------------------------------------- J3 context limit


def _near_limit(vocab: Vocabulary, limits: Mapping[str, int]):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        out: Rows = {}
        for s, _ in steps(spans, MODEL, vocab):
            if not _within(s, now):
                continue
            model = _attr(s, vocab.model)
            row = out.setdefault(
                (_attr(s, vocab.agent), model), {"calls": 0.0, "near": 0.0, "truncated": 0.0}
            )
            row["calls"] += 1
            limit = limits.get(model)
            if limit is not None and _num(s, IN) + _num(s, OUT) >= NEAR * limit:
                row["near"] += 1
            if _attr(s, TRUNCATED).lower() == "true":
                row["truncated"] += 1
        for row in out.values():
            row["share"] = (row["near"] + row["truncated"]) / row["calls"]
        return {k: v for k, v in out.items() if v["near"] + v["truncated"] > 0}

    return reference


def _near_limit_kql(vocab: Vocabulary, limits: Mapping[str, int]) -> str:
    rows = base_kql(
        vocab,
        (MODEL,),
        when=f"> ago({WINDOW_M}m)",
        extend={
            "agent": "agent",
            "model": "model",
            "tin_s": f".{IN}",
            "tout_s": f".{OUT}",
            "truncated_s": f".{TRUNCATED}",
        },
    )
    table = ", ".join(f"{kql_json(m)}, {int(n)}" for m, n in limits.items())
    return "\n".join(
        [
            f"let limits = datatable(model: string, limit_tokens: long) [{table}];",
            f"let rows = ({_one_line(rows)});",
            "rows",
            "| extend used = coalesce(todouble(tin_s), 0.0) + coalesce(todouble(tout_s), 0.0)",
            "| lookup kind=leftouter limits on model",
            "| summarize calls = count(),"
            f" near = countif(isnotnull(limit_tokens) and used >= {NEAR:g} * limit_tokens),"
            ' truncated = countif(truncated_s =~ "true") by agent, model',
            "| where near + truncated > 0",
            "| extend share = todouble(near + truncated) / calls",
            "| project agent, model, calls, near, truncated, share",
        ]
    )


# ------------------------------------------------------------- J4 finish reasons


def reasons_of(value: object) -> list[str]:
    """The finish reasons on a span, folded into `REASONS`' classes. The attribute is an
    array in the conventions; App Insights keeps it as text such as `["stop"]`."""
    text = ",".join(map(str, value)) if isinstance(value, list | tuple) else str(value or "")
    out = []
    for raw in re.sub(r'[\[\]"\s]', "", text).split(","):
        if raw:
            out.append(next((c for c, words in REASONS.items() if raw in words), raw))
    return out


def _finish(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        counts: dict[tuple[str, str, str], int] = {}
        totals: dict[tuple[str, str], int] = {}
        for s, _ in steps(spans, MODEL, vocab):
            reasons = reasons_of(s.attributes.get(FINISH))
            if not _within(s, now) or not reasons:
                continue
            pair = (_attr(s, vocab.agent), _attr(s, vocab.model))
            totals[pair] = totals.get(pair, 0) + 1
            for r in reasons:
                counts[(*pair, r)] = counts.get((*pair, r), 0) + 1
        return {key: {"calls": float(n), "share": n / totals[key[:2]]} for key, n in counts.items()}

    return reference


def _finish_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (MODEL,),
        when=f"> ago({WINDOW_M}m)",
        extend={"agent": "agent", "model": "model", "finish": f".{FINISH}"},
    )
    fold = ", ".join(
        f"raw in ({', '.join(map(kql_json, w))}), {kql_json(c)}" for c, w in REASONS.items()
    )
    return "\n".join(
        [
            f"let rows = ({_one_line(rows)}"
            " | extend reasons = split(replace_regex(finish, @'[\\[\\]\"\\s]', ''), ',')"
            " | where array_length(reasons) > 0 and tostring(reasons[0]) != '');",
            "let totals = rows | summarize total = count() by agent, model;",
            "rows",
            "| mv-expand raw = reasons to typeof(string)",
            "| where raw != ''",
            f"| extend reason = case({fold}, raw)",
            "| summarize calls = count() by agent, model, reason",
            "| join kind=inner totals on agent, model",
            "| extend share = todouble(calls) / total",
            "| project agent, model, reason, calls, share",
        ]
    )


# ------------------------------------------------------------- cases


def _call(vocab, start, *, model="gpt-4o", failed=False, trace="", agent="claims", **attrs):
    return make_span(
        MODEL,
        start,
        vocab=vocab,
        model=model,
        failed=failed,
        trace=trace,
        agent=agent,
        **{k.replace(".", "__"): v for k, v in attrs.items()},
    )


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0
    t0 = now - 3600

    fell_back = (
        _call(vocab, t0, trace="t1", failed=True),
        _call(vocab, t0 + 1, trace="t1", failed=True),
        _call(vocab, t0 + 2, trace="t1", model="gpt-4o-mini"),
        _call(vocab, t0 + 100, trace="t2"),
        _call(vocab, t0 + 200, trace="t3"),
        _call(vocab, t0 + 201, trace="t3", model="gpt-4o-mini"),
        _call(vocab, t0 + 300, trace="t4"),
    )
    retried_same = (
        _call(vocab, t0, trace="t1", failed=True),
        _call(vocab, t0 + 1, trace="t1"),
        _call(vocab, t0 + 100, trace="t2"),
    )

    def sized(tin, tout=0, **attrs):
        return {IN: tin, OUT: tout, **attrs}

    crowded = (
        _call(vocab, t0, **sized(120_000, 2_000)),
        _call(vocab, t0 + 1, **sized(10_000)),
        _call(vocab, t0 + 2, **sized(30_000, **{TRUNCATED: "true"})),
        _call(vocab, t0 + 3, **sized(10_000)),
        _call(vocab, t0 + 4, model="unknown-model", **sized(500_000)),
    )
    roomy = tuple(_call(vocab, t0 + i, **sized(20_000, 1_000)) for i in range(5))

    stops = (
        _call(vocab, t0, **{FINISH: ["stop"]}),
        _call(vocab, t0 + 1, **{FINISH: '["stop"]'}),
        _call(vocab, t0 + 2, **{FINISH: '["length"]'}),
        _call(vocab, t0 + 3, **{FINISH: "content_filter"}),
        _call(vocab, t0 + 4, model="claude", **{FINISH: ["max_tokens"]}),
        _call(vocab, t0 + 5),
    )
    no_reason = tuple(_call(vocab, t0 + i) for i in range(3))

    return (
        Insight(
            "model_fallbacks",
            "How often a failed model call was followed by a call to a backup model",
            ("J2",),
            QUERY,
            _fallback_kql(vocab),
            _fallback(vocab),
            (
                Case(
                    "one turn of four fell back after two failures",
                    fell_back,
                    now=now,
                    expect={("claims", "gpt-4o", "gpt-4o-mini"): {"fallbacks": 1, "share": 0.25}},
                ),
                Case("a retry on the same model is not a fallback", retried_same, now=now),
            ),
            needs=(vocab.agent, vocab.model),
            what="Over the last day, per agent: a failed model call followed, in the same "
            "trace, by a successful call to a different model; share is of the agent's traces "
            "with model calls.",
            first="Open the primary model's failures (error.type): quota, timeouts or outage?",
        ),
        Insight(
            "context_near_limit",
            "Model calls close to the context window, or with input cut by the agent",
            ("J3",),
            QUERY,
            _near_limit_kql(vocab, CONTEXT_LIMITS),
            _near_limit(vocab, CONTEXT_LIMITS),
            (
                Case(
                    "one call near the limit and one trimmed",
                    crowded,
                    now=now,
                    expect={
                        ("claims", "gpt-4o"): {
                            "calls": 4,
                            "near": 1,
                            "truncated": 1,
                            "share": 0.5,
                        }
                    },
                ),
                Case("calls well inside the window", roomy, now=now),
            ),
            needs=(vocab.agent, vocab.model, IN, OUT, TRUNCATED),
            what=f"Over the last day, model calls whose input plus output tokens reach "
            f"{NEAR:.0%} of the model's context window, and calls the agent marked as trimmed; "
            "a model with no known window is not judged for closeness.",
            first="Look at what fills the context of those calls: history, retrieved text or "
            "tool output.",
            params={"context_limits": CONTEXT_LIMITS, "near": NEAR, "truncated": TRUNCATED},
        ),
        Insight(
            "finish_reasons",
            "Why responses stop: length, content filter, normal stop or tool calls",
            ("J4",),
            QUERY,
            _finish_kql(vocab),
            _finish(vocab),
            (
                Case(
                    "stops, a cut-off and a filter",
                    stops,
                    now=now,
                    expect={
                        ("claims", "gpt-4o", "stop"): {"calls": 2, "share": 0.5},
                        ("claims", "gpt-4o", "length"): {"calls": 1, "share": 0.25},
                        ("claims", "gpt-4o", "content_filter"): {"calls": 1, "share": 0.25},
                        ("claims", "claude", "length"): {"calls": 1, "share": 1.0},
                    },
                ),
                Case("no finish reason recorded", no_reason, now=now),
            ),
            needs=(vocab.agent, vocab.model, FINISH),
            what="Over the last day, model calls by finish reason per agent and model, as a "
            "share of the calls that recorded one.",
            first="A high length share: raise the output limit or shorten the task; a filter "
            "share: open those calls' content filter results.",
            params={"reasons": REASONS},
        ),
    )
