"""B · Speed. What Azure's own screens leave open.

B2  where the time of a turn goes, added up per agent: model calls, tool calls,
    retrieval (tool calls of `gen_ai.tool.type` "datastore", as the GenAI
    conventions name a data-store tool) and the rest. Azure shows this one trace
    at a time (the waterfall), never summed. Partly answered: "the rest" is the
    turn's time spent in no model or tool call (the agent's own code, gaps between
    steps, waiting it did not record), so waiting is not told apart from the
    agent's own work; and waiting inside a model call (queued at the provider) is
    counted as model time. Steps that run side by side are each counted in full,
    so the rest of such a turn is clipped at zero.
B4  how many steps timed out (`error.type` names a timeout, or is HTTP 408 or 504)
    or were cut off (a model call whose `gen_ai.response.finish_reasons` holds
    `length`, out of tokens, or `content_filter`, stopped by a filter), per agent
    and step. Partly answered: a client that gives up without the agent ending its
    span with an error leaves no trace of the timeout, so those are not counted.
B5  whether time to first token meets a target, per agent and model, which Azure
    tracks only as a per-deployment metric with no objective. The target and the
    share of calls that must meet it are not in traces: they are the parameters
    `target_seconds` (default 2 s) and `objective` (default 95%).
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from evalharness.insights.base import (
    ALERT,
    GENAI,
    MODEL,
    QUERY,
    TOOL,
    TURN,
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

TTFT = "gen_ai.server.time_to_first_token"
TOOL_TYPE = "gen_ai.tool.type"
ERROR_TYPE = "error.type"
FINISH = "gen_ai.response.finish_reasons"

SPLIT_WINDOW_M = 60
DATASTORE = "datastore"

CUT_WINDOW_M = 24 * 60
TIMEOUT_CODES = ("408", "504")

SLO_WINDOW_M = 60
TARGET_S = 2.0
OBJECTIVE = 0.95
SLO_MIN_CALLS = 20


# ------------------------------------------------------------- B2 where the time goes


def _split(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        start = now - SPLIT_WINDOW_M * 60
        outer: dict[str, Span] = {}  # the longest turn of each trace is the turn
        parts: dict[str, dict[str, float]] = {}
        for s in spans:
            if not start < s.start <= now:
                continue
            step = step_of(s, vocab)
            if step == TURN:
                best = outer.get(s.trace_id)
                if best is None or s.end - s.start > best.end - best.start:
                    outer[s.trace_id] = s
            elif step in (MODEL, TOOL):
                part = step
                if step == TOOL and str(s.attributes.get(TOOL_TYPE, "")) == DATASTORE:
                    part = "retrieval"
                sums = parts.setdefault(s.trace_id, {})
                sums[part] = sums.get(part, 0.0) + (s.end - s.start)
        out: Rows = {}
        for trace, turn in outer.items():
            agent = str(turn.attributes.get(vocab.agent, ""))
            sums = parts.get(trace, {})
            turn_s = turn.end - turn.start
            model_s, tool_s = sums.get(MODEL, 0.0), sums.get(TOOL, 0.0)
            retrieval_s = sums.get("retrieval", 0.0)
            row = out.setdefault(
                (agent,),
                dict.fromkeys(
                    ("turns", "turn_s", "model_s", "tool_s", "retrieval_s", "other_s"), 0.0
                ),
            )
            row["turns"] += 1
            row["turn_s"] += turn_s
            row["model_s"] += model_s
            row["tool_s"] += tool_s
            row["retrieval_s"] += retrieval_s
            row["other_s"] += max(turn_s - model_s - tool_s - retrieval_s, 0.0)
        return out

    return reference


def _split_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TURN, MODEL, TOOL),
        when=f"> ago({SPLIT_WINDOW_M}m)",
        extend={"agent": "agent", "tool_type": "." + TOOL_TYPE},
    )
    return "\n".join(
        [
            f"let rows = ({rows.replace(chr(10), ' ')});",
            'let turns = rows | where step == "turn"'
            " | summarize arg_max(DurationMs, agent) by OperationId"
            " | project OperationId, agent, turn_s = DurationMs / 1000.0;",
            'let parts = rows | where step != "turn"'
            f' | extend part = iff(step == "tool" and tool_type == "{DATASTORE}",'
            ' "retrieval", step)'
            ' | summarize model_s = sumif(DurationMs, part == "model") / 1000.0,'
            ' tool_s = sumif(DurationMs, part == "tool") / 1000.0,'
            ' retrieval_s = sumif(DurationMs, part == "retrieval") / 1000.0 by OperationId;',
            "turns",
            "| join kind=leftouter parts on OperationId",
            "| extend model_s = coalesce(model_s, 0.0), tool_s = coalesce(tool_s, 0.0),"
            " retrieval_s = coalesce(retrieval_s, 0.0)",
            "| extend other_s = max_of(turn_s - model_s - tool_s - retrieval_s, 0.0)",
            "| summarize turns = count(), turn_s = sum(turn_s), model_s = sum(model_s),"
            " tool_s = sum(tool_s), retrieval_s = sum(retrieval_s), other_s = sum(other_s)"
            " by agent",
        ]
    )


# ------------------------------------------------------------- B4 timed out or cut off


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return json.dumps(list(value))
    return str(value)


def _cut(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        groups: dict[tuple[str, str], dict[str, float]] = {}
        for s in spans:
            step = step_of(s, vocab)
            if not step or not now - CUT_WINDOW_M * 60 < s.start <= now:
                continue
            err = _text(s.attributes.get(ERROR_TYPE)).lower()
            finish = _text(s.attributes.get(FINISH)).lower()
            row = groups.setdefault(
                (str(s.attributes.get(vocab.agent, "")), step),
                dict.fromkeys(("calls", "timed_out", "truncated", "filtered"), 0.0),
            )
            row["calls"] += 1
            row["timed_out"] += "timeout" in err or err in TIMEOUT_CODES
            row["truncated"] += step == MODEL and "length" in finish
            row["filtered"] += step == MODEL and "content_filter" in finish
        return {
            key: row
            for key, row in groups.items()
            if row["timed_out"] + row["truncated"] + row["filtered"] > 0
        }

    return reference


def _cut_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TURN, MODEL, TOOL),
        when=f"> ago({CUT_WINDOW_M}m)",
        extend={"agent": "agent", "err": "." + ERROR_TYPE, "finish": "." + FINISH},
    )
    codes = ", ".join(f'"{c}"' for c in TIMEOUT_CODES)
    return "\n".join(
        [
            rows,
            f'| extend is_timeout = err contains "timeout" or err in ({codes}),'
            ' is_truncated = step == "model" and finish contains "length",'
            ' is_filtered = step == "model" and finish contains "content_filter"',
            "| summarize calls = count(), timed_out = countif(is_timeout),"
            " truncated = countif(is_truncated), filtered = countif(is_filtered) by agent, step",
            "| where timed_out + truncated + filtered > 0",
            "| project agent, step, calls, timed_out, truncated, filtered",
        ]
    )


# ------------------------------------------------------------- B5 first token on target


def _ttft(span: Span) -> float | None:
    value = span.attributes.get(TTFT)
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _on_target(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        groups: dict[tuple[str, str], list[float]] = {}
        for s in spans:
            if step_of(s, vocab) != MODEL or not now - SLO_WINDOW_M * 60 < s.start <= now:
                continue
            ttft = _ttft(s)
            if ttft is None:
                continue
            key = (str(s.attributes.get(vocab.agent, "")), str(s.attributes.get(vocab.model, "")))
            groups.setdefault(key, []).append(ttft)
        out: Rows = {}
        for key, xs in groups.items():
            within = sum(x <= TARGET_S for x in xs) / len(xs)
            if len(xs) >= SLO_MIN_CALLS and within < OBJECTIVE:
                out[key] = {"calls": float(len(xs)), "within": within}
        return out

    return reference


def _on_target_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (MODEL,),
        when=f"> ago({SLO_WINDOW_M}m)",
        extend={"agent": "agent", "model": "model", "ttft": "." + TTFT},
    )
    return "\n".join(
        [
            rows,
            "| extend ttft = todouble(ttft)",
            "| where isnotnull(ttft)",
            f"| summarize calls = count(), within = todouble(countif(ttft <= {TARGET_S:g}))"
            " / count() by agent, model",
            f"| where calls >= {SLO_MIN_CALLS} and within < {OBJECTIVE:g}",
            "| project agent, model, calls, within",
        ]
    )


# ------------------------------------------------------------- cases


def _ttft_calls(vocab, n, *, slow, start, every=60.0, fast_s=1.0, slow_s=3.0):
    return tuple(
        make_span(
            MODEL,
            start + i * every,
            vocab=vocab,
            model="gpt-4o",
            gen_ai__server__time_to_first_token=slow_s if i < slow else fast_s,
        )
        for i in range(n)
    )


def _turn(vocab, trace, start, seconds, *parts, agent="claims"):
    """One turn in its own trace, with its steps as (kind, seconds, tool type)."""
    out = [make_span(TURN, start, vocab=vocab, agent=agent, trace=trace, seconds=seconds)]
    at = start
    for kind, secs, tool_type in parts:
        extra = {"gen_ai__tool__type": tool_type} if tool_type else {}
        out.append(
            make_span(kind, at, vocab=vocab, agent=agent, trace=trace, seconds=secs, **extra)
        )
        at += 0.001
    return tuple(out)


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0
    day = 24 * 3600.0
    # B2: 10 s = 4 model + 2 tool + 1 retrieval + 3 other; 5 s with 6 s of side-by-side steps.
    plain = _turn(
        vocab,
        "t1",
        now - 600,
        10.0,
        (MODEL, 4.0, ""),
        (TOOL, 2.0, "function"),
        (TOOL, 1.0, DATASTORE),
    )
    side_by_side = _turn(vocab, "t2", now - 300, 5.0, (MODEL, 5.0, ""), (TOOL, 1.0, ""))
    with_sub = _turn(vocab, "t3", now - 900, 10.0, (MODEL, 3.0, "")) + (
        make_span(TURN, now - 899, vocab=vocab, agent="sub", trace="t3", seconds=4.0),
    )
    old = _turn(vocab, "t0", now - day, 10.0, (MODEL, 4.0, ""))

    # B4
    def model(start, **attrs):
        return make_span(MODEL, start, vocab=vocab, model="gpt-4o", **attrs)

    cut = (
        model(now - 500, failed=True, error__type="openai.APITimeoutError"),
        model(now - 400, gen_ai__response__finish_reasons=["length"]),
        model(now - 300, gen_ai__response__finish_reasons='["content_filter"]'),
        model(now - 200, gen_ai__response__finish_reasons=["stop"]),
        make_span(TOOL, now - 100, vocab=vocab, failed=True, error__type="TimeoutError"),
        make_span(TOOL, now - 90, vocab=vocab, tool="lookup"),
    )
    clean = (
        model(now - 500, failed=True, error__type="500"),
        model(now - 400, gen_ai__response__finish_reasons=["stop"]),
        make_span(TOOL, now - 100, vocab=vocab, failed=True, error__type="ValueError"),
    )
    old_cut = (model(now - 2 * day, failed=True, error__type="timeout"),)

    return (
        Insight(
            "time_by_part_of_turn",
            "Where a turn's time goes: model, tools, retrieval, and the rest",
            ("B2",),
            QUERY,
            _split_kql(vocab),
            _split(vocab),
            (
                Case(
                    "turns split into their parts",
                    plain + side_by_side + old,
                    now=now,
                    expect={
                        ("claims",): {
                            "turns": 2.0,
                            "turn_s": 15.0,
                            "model_s": 9.0,
                            "tool_s": 3.0,
                            "retrieval_s": 1.0,
                            "other_s": 3.0,
                        }
                    },
                ),
                Case(
                    "a sub-agent's turn is part of the outer turn",
                    with_sub,
                    now=now,
                    expect={
                        ("claims",): {
                            "turns": 1.0,
                            "turn_s": 10.0,
                            "model_s": 3.0,
                            "tool_s": 0.0,
                            "retrieval_s": 0.0,
                            "other_s": 7.0,
                        }
                    },
                ),
                Case("no turns in the last hour", old, now=now),
            ),
            needs=(vocab.agent, TOOL_TYPE),
            window_minutes=SPLIT_WINDOW_M,
            what="Per agent, the seconds its turns spent in model calls, tool calls, retrieval "
            "and in none of them, over the last hour.",
            first="Where 'other' is large, open a slow turn's waterfall: the agent is waiting "
            "or working between steps.",
            params={"retrieval_tool_type": DATASTORE},
        ),
        Insight(
            "timed_out_or_cut_off",
            "Steps that timed out or were cut off",
            ("B4",),
            QUERY,
            _cut_kql(vocab),
            _cut(vocab),
            (
                Case(
                    "timeouts, a length stop and a filter stop",
                    cut + old_cut,
                    now=now,
                    expect={
                        ("claims", MODEL): {
                            "calls": 4.0,
                            "timed_out": 1.0,
                            "truncated": 1.0,
                            "filtered": 1.0,
                        },
                        ("claims", TOOL): {
                            "calls": 2.0,
                            "timed_out": 1.0,
                            "truncated": 0.0,
                            "filtered": 0.0,
                        },
                    },
                ),
                Case("errors that are not timeouts, a normal stop", clean, now=now),
                Case("a timeout two days ago", old_cut, now=now),
            ),
            needs=(vocab.agent, ERROR_TYPE, FINISH),
            window_minutes=CUT_WINDOW_M,
            what="Per agent and step, over the last day: calls, and how many timed out, ran out "
            "of tokens, or were stopped by a content filter.",
            first="Timeouts: check the step's time limit and the provider's latency. Length "
            "stops: raise max tokens or shorten the prompt. Filter stops: read the inputs.",
            params={"timeout_codes": TIMEOUT_CODES},
        ),
        Insight(
            "first_token_off_target",
            "Time to first token is missing its target",
            ("B5",),
            ALERT,
            _on_target_kql(vocab),
            _on_target(vocab),
            (
                Case(
                    "one call in five is slower than the target",
                    _ttft_calls(vocab, 30, slow=6, start=now - 3000, every=90.0),
                    now=now,
                    expect={("claims", "gpt-4o"): {"calls": 30.0, "within": 0.8}},
                ),
                Case(
                    "every call is on target",
                    _ttft_calls(vocab, 30, slow=0, start=now - 3000, every=90.0),
                    now=now,
                ),
                Case(
                    "one slow call in thirty is within the objective",
                    _ttft_calls(vocab, 30, slow=1, start=now - 3000, every=90.0),
                    now=now,
                ),
                Case(
                    "too few calls to say",
                    _ttft_calls(vocab, 5, slow=5, start=now - 3000),
                    now=now,
                ),
                Case(
                    "slow calls before the hour",
                    _ttft_calls(vocab, 30, slow=30, start=now - day),
                    now=now,
                ),
            ),
            needs=(vocab.agent, vocab.model, TTFT),
            window_minutes=SLO_WINDOW_M,
            severity="ticket",
            what=f"Over the last {SLO_WINDOW_M} minutes, fewer than {OBJECTIVE:.0%} of an "
            f"agent's model calls had their first token within {TARGET_S:g} s (the target is "
            "a parameter: traces do not carry it).",
            first="Check whether one model or deployment is slow; look at queuing (A4) and at "
            "prompt sizes.",
            params={
                "target_seconds": TARGET_S,
                "objective": OBJECTIVE,
                "min_calls": SLO_MIN_CALLS,
            },
        ),
    )
