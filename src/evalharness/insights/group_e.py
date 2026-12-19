"""E · Agent behaviour. What Azure's own screens leave open.

A task is one turn: one trace. A step is one model call in it (each loop
iteration asks the model once); its tool calls are counted beside it.

E1  how many steps a turn takes, per agent, and which turns take far more than
    the agent's own average (Azure counts runs and tool calls but shows no
    distribution and flags no outlier).
E2  loops, two ways. (1) The same tool called with the same arguments
    `REPEAT` or more times in one turn. Arguments are opt-in content
    (`gen_ai.tool.call.arguments`; the reference harness's
    `agent.tool.arguments`, set only on turns chosen for capture): where they
    are missing every call to the tool looks the same, so the count is an upper
    bound. (2) Turns the harness stopped itself for going in circles
    (`agent.termination.reason` = `oscillation_detected`), which is exact.
E3  runs that hit the step or tool-call limit, from the termination reason
    (`step_budget_exhausted`, `tool_call_budget_exhausted`). The reference
    harness sets it on its `agent.run` span; the GenAI conventions have no
    such attribute (`gen_ai.response.finish_reasons` is the model's stop, not
    the loop's), so a non-harness agent must set `agent.termination.reason` on
    any span of the turn's trace. Without it this question cannot be answered
    from spans: a turn with many steps is not proof it was cut off.
E4  conversations that never finished: idle for at least `IDLE_M` minutes (a
    named parameter, 30 by default) and whose last turn failed or was left
    waiting (`agent.turn.result` in `UNFINISHED`). What remains: a last turn
    that ended normally but left the customer's task undone (the agent asked a
    question nobody answered, or the customer just left) looks finished in the
    spans. That needs a verdict on the conversation (task completion) or an
    explicit end marker from the agent, and is not answered here.
"""

from __future__ import annotations

from collections.abc import Sequence

from evalharness.insights.base import (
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
    steps,
)
from evalharness.metrics import HARNESS, _s
from evalharness.report import Verdict
from evalharness.traces import Span

WINDOW_M = 24 * 60
MIN_TURNS = 10
MIN_STEPS = 8
FACTOR = 3.0
REPEAT = 3
"""The harness's own default: an identical call made this many times is circling."""
TERMINATION = "agent.termination.reason"
LIMITS = ("step_budget_exhausted", "tool_call_budget_exhausted")
CIRCLES = ("oscillation_detected",)
TURN_RESULT = "agent.turn.result"
UNFINISHED = ("needs_approval",)
IDLE_M = 30


def _args(vocab: Vocabulary) -> str:
    return "agent.tool.arguments" if vocab.name == HARNESS.name else "gen_ai.tool.call.arguments"


def _in(s: Span, now: float, minutes: int = WINDOW_M) -> bool:
    return now - minutes * 60 < s.start <= now


def _attr(s: Span, key: str) -> str:
    return str(s.attributes.get(key, ""))


def _flat(text: str) -> str:
    return text.replace(chr(10), " ")


def _list(values: Sequence[str]) -> str:
    return ", ".join(_s(v) for v in values)


# ------------------------------------------------------------- E1 steps per turn


def _counted(spans: Sequence[Span], now: float, vocab: Vocabulary):
    """Each turn in the window: (agent, conversation, trace) to (steps, tool calls)."""
    turns: dict[str, tuple[str, str]] = {}
    model: dict[str, int] = {}
    tool: dict[str, int] = {}
    for s in spans:
        if not _in(s, now):
            continue
        step = step_of(s, vocab)
        if step == TURN:
            turns[s.trace_id] = (_attr(s, vocab.agent), _attr(s, vocab.conversation))
        elif step == MODEL:
            model[s.trace_id] = model.get(s.trace_id, 0) + 1
        elif step == TOOL:
            tool[s.trace_id] = tool.get(s.trace_id, 0) + 1
    return {
        (agent, conv, trace): (model.get(trace, 0), tool.get(trace, 0))
        for trace, (agent, conv) in turns.items()
    }


def _by_agent(counted) -> dict[str, list[tuple[int, int]]]:
    out: dict[str, list[tuple[int, int]]] = {}
    for (agent, _, _), n in counted.items():
        out.setdefault(agent, []).append(n)
    return out


def _per_turn(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        out: Rows = {}
        for agent, ns in _by_agent(_counted(spans, now, vocab)).items():
            out[(agent,)] = {
                "turns": float(len(ns)),
                "avg_steps": sum(m for m, _ in ns) / len(ns),
                "max_steps": float(max(m for m, _ in ns)),
                "avg_tools": sum(t for _, t in ns) / len(ns),
            }
        return out

    return reference


def _outliers(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        counted = _counted(spans, now, vocab)
        normal = {
            agent: (len(ns), sum(m for m, _ in ns) / len(ns))
            for agent, ns in _by_agent(counted).items()
        }
        out: Rows = {}
        for (agent, conv, trace), (m, _) in counted.items():
            turns, avg = normal[agent]
            if turns >= MIN_TURNS and m >= MIN_STEPS and m > FACTOR * avg:
                out[(agent, conv, trace)] = {"steps": float(m), "avg_steps": avg}
        return out

    return reference


def _counted_kql(vocab: Vocabulary) -> list[str]:
    rows = base_kql(
        vocab,
        (TURN, MODEL, TOOL),
        when=f"> ago({WINDOW_M}m)",
        extend={"agent": "agent", "conversation": "conversation"},
    )
    return [
        f"let rows = ({_flat(rows)});",
        'let begun = rows | where step == "turn" | distinct OperationId, agent, conversation;',
        'let per = rows | where step != "turn" | summarize steps = countif(step == "model"),'
        ' tools = countif(step == "tool") by OperationId;',
        "let counted = begun | join kind=leftouter per on OperationId"
        " | extend steps = coalesce(steps, 0), tools = coalesce(tools, 0);",
    ]


def _per_turn_kql(vocab: Vocabulary) -> str:
    return "\n".join(
        [
            *_counted_kql(vocab),
            "counted",
            "| summarize turns = count(), avg_steps = avg(steps), max_steps = max(steps),"
            " avg_tools = avg(tools) by agent",
        ]
    )


def _outliers_kql(vocab: Vocabulary) -> str:
    return "\n".join(
        [
            *_counted_kql(vocab),
            "let normal = counted | summarize turns = count(), avg_steps = avg(steps) by agent;",
            "counted",
            "| join kind=inner normal on agent",
            f"| where turns >= {MIN_TURNS} and steps >= {MIN_STEPS}"
            f" and steps > {FACTOR:g} * avg_steps",
            "| project agent, conversation, trace = OperationId, steps, avg_steps",
        ]
    )


# ------------------------------------------------------------- E2 the same call again


def _repeats(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        made: dict[tuple[str, str, str, str], int] = {}
        for s, _ in steps(spans, TOOL, vocab):
            if _in(s, now):
                key = (
                    _attr(s, vocab.agent),
                    s.trace_id,
                    _attr(s, vocab.tool),
                    _attr(s, _args(vocab)),
                )
                made[key] = made.get(key, 0) + 1
        out: Rows = {}
        for (agent, trace, tool, _), n in made.items():
            if n >= REPEAT:
                row = out.setdefault((agent, trace, tool), {"repeats": 0.0})
                row["repeats"] = max(row["repeats"], float(n))
        return out

    return reference


def _repeats_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TOOL,),
        when=f"> ago({WINDOW_M}m)",
        extend={"agent": "agent", "tool": "tool", "args": "." + _args(vocab)},
    )
    return "\n".join(
        [
            rows,
            "| summarize calls = count() by agent, OperationId, tool, args",
            f"| where calls >= {REPEAT}",
            "| summarize repeats = max(calls) by agent, trace = OperationId, tool",
        ]
    )


# ------------------------------------------------------------- E2, E3 stopped by the harness


def _ended(vocab: Vocabulary, reasons: Sequence[str]):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        turns: dict[str, str] = {}
        why: dict[str, set[str]] = {}
        for s in spans:
            if not _in(s, now):
                continue
            if step_of(s, vocab) == TURN:
                turns[s.trace_id] = _attr(s, vocab.agent)
            reason = _attr(s, TERMINATION)
            if reason in reasons:
                why.setdefault(s.trace_id, set()).add(reason)
        total: dict[str, int] = {}
        for agent in turns.values():
            total[agent] = total.get(agent, 0) + 1
        out: Rows = {}
        for trace, agent in turns.items():
            for reason in why.get(trace, ()):
                row = out.setdefault((agent, reason), {"runs": 0.0, "turns": total[agent]})
                row["runs"] += 1
        for row in out.values():
            row["share"] = row["runs"] / row["turns"]
            row["turns"] = float(row["turns"])
        return out

    return reference


def _ended_kql(vocab: Vocabulary, reasons: Sequence[str]) -> str:
    rows = base_kql(vocab, (TURN,), when=f"> ago({WINDOW_M}m)", extend={"agent": "agent"})
    return "\n".join(
        [
            f"let begun = ({_flat(rows)}) | distinct OperationId, agent;",
            "let total = begun | summarize turns = count() by agent;",
            "let ends = union AppRequests, AppDependencies"
            f" | where TimeGenerated > ago({WINDOW_M}m)"
            f" | extend reason = tostring(Properties[{_s(TERMINATION)}])"
            f" | where reason in ({_list(reasons)})"
            " | distinct OperationId, reason;",
            "begun",
            "| join kind=inner ends on OperationId",
            "| distinct agent, OperationId, reason",
            "| summarize runs = count() by agent, reason",
            "| join kind=inner total on agent",
            "| extend share = todouble(runs) / turns",
            "| project agent, reason, runs, turns, share",
        ]
    )


# ------------------------------------------------------------- E4 never finished


def _unfinished(vocab: Vocabulary):
    turn = vocab.kinds[TURN]

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        convs: dict[tuple[str, str], list[Span]] = {}
        for s, _ in steps(spans, TURN, vocab):
            conv = _attr(s, vocab.conversation)
            if conv and _in(s, now):
                convs.setdefault((_attr(s, vocab.agent), conv), []).append(s)
        out: Rows = {}
        for key, ts in convs.items():
            last = max(ts, key=lambda s: s.start)
            idle = last.start <= now - IDLE_M * 60
            if idle and (turn.failed(last) or _attr(last, TURN_RESULT) in UNFINISHED):
                out[key] = {"turns": float(len(ts))}
        return out

    return reference


def _unfinished_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({WINDOW_M}m)",
        extend={"agent": "agent", "conversation": "conversation", "result": "." + TURN_RESULT},
    )
    return "\n".join(
        [
            rows,
            '| where conversation != ""',
            "| summarize turns = count(), arg_max(TimeGenerated, failed, result)"
            " by agent, conversation",
            f"| where TimeGenerated <= ago({IDLE_M}m)",
            f"| where failed or result in ({_list(UNFINISHED)})",
            "| project agent, conversation, turns",
        ]
    )


# ------------------------------------------------------------- cases


def _turn(vocab, trace, start, *, models=1, tools=0, agent="claims", conversation="", **kw):
    """One turn: its span, then its model calls and tool calls in the same trace."""
    conv = conversation or f"c-{trace}"
    out = [make_span(TURN, start, vocab=vocab, agent=agent, trace=trace, conversation=conv, **kw)]
    out += [
        make_span(MODEL, start + i, vocab=vocab, agent=agent, trace=trace) for i in range(models)
    ]
    out += [
        make_span(TOOL, start + i, vocab=vocab, agent=agent, trace=trace, tool="get_claim")
        for i in range(tools)
    ]
    return tuple(out)


def _run(trace: str, start: float, reason: str) -> Span:
    """The harness's `agent.run` span, which carries the termination reason."""
    return Span(trace, f"run-{trace}", "agent.run", start, start + 1, {TERMINATION: reason})


def _same_call(vocab, trace, start, n, *, arguments):
    return tuple(
        make_span(
            TOOL,
            start + i,
            vocab=vocab,
            trace=trace,
            tool="get_claim",
            **{_args(vocab).replace(".", "__"): args},
        )
        for i, args in enumerate(arguments(n))
    )


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0
    hour = 3600.0

    def usual_turns(n):
        return sum(
            (_turn(vocab, f"t{i}", now - 5 * hour + i * 60, models=2, tools=1) for i in range(n)),
            (),
        )

    usual = usual_turns(10)
    long_one = _turn(vocab, "long", now - hour, models=12, tools=11)
    longish = _turn(vocab, "longish", now - hour, models=5, tools=4)
    yesterday = _turn(vocab, "old", now - 2 * 24 * hour, models=40)

    same = _same_call(vocab, "loop", now - hour, 4, arguments=lambda n: ['{"id": 7}'] * n)
    varied = _same_call(
        vocab, "fine", now - hour, 4, arguments=lambda n: [f'{{"id": {i}}}' for i in range(n)]
    )

    def ended(reason, trace="cut"):
        return _turn(vocab, trace, now - hour, models=10) + (_run(trace, now - hour, reason),)

    def conv(conversation, start, **kw):
        return _turn(vocab, f"{conversation}-{start}", start, conversation=conversation, **kw)

    talked = conv("c1", now - 3 * hour) + conv("c1", now - 2 * hour)
    waiting = {TURN_RESULT.replace(".", "__"): "needs_approval"}
    done = {TURN_RESULT.replace(".", "__"): "completed"}

    return (
        Insight(
            "steps_per_turn",
            "How many steps a turn takes",
            ("E1",),
            QUERY,
            _per_turn_kql(vocab),
            _per_turn(vocab),
            (
                Case(
                    "eleven turns, one long",
                    usual + long_one,
                    now=now,
                    expect={
                        ("claims",): {
                            "turns": 11,
                            "avg_steps": 32 / 11,
                            "max_steps": 12,
                            "avg_tools": 21 / 11,
                        }
                    },
                ),
                Case("no turns in the last day", yesterday, now=now),
            ),
            needs=(vocab.agent,),
            window_minutes=WINDOW_M,
            what="For each agent over the last day: turns, the average and largest number of "
            "model calls a turn made, and the average number of tool calls.",
            first="Compare the average with last week's; open the turns with the most steps.",
        ),
        Insight(
            "turns_with_far_more_steps",
            "Turns that took far more steps than the agent usually needs",
            ("E1",),
            QUERY,
            _outliers_kql(vocab),
            _outliers(vocab),
            (
                Case(
                    "one turn made twelve model calls",
                    usual + long_one,
                    now=now,
                    expect={("claims", "c-long", "long"): {"steps": 12, "avg_steps": 32 / 11}},
                ),
                Case("five steps is not far more", usual + longish, now=now),
                Case("too few turns to have a normal", long_one + usual_turns(8), now=now),
            ),
            needs=(vocab.agent, vocab.conversation),
            window_minutes=WINDOW_M,
            what=f"Turns in the last day with at least {MIN_STEPS} model calls and more than "
            f"{FACTOR:g} times the agent's average, where the agent had {MIN_TURNS} turns or "
            "more.",
            first="Open the trace; look for a tool answering the same thing again or a plan "
            "that never converges.",
            params={"min_turns": MIN_TURNS, "min_steps": MIN_STEPS, "factor": FACTOR},
        ),
        Insight(
            "same_tool_call_repeated",
            "The agent called the same tool with the same arguments again and again",
            ("E2",),
            QUERY,
            _repeats_kql(vocab),
            _repeats(vocab),
            (
                Case(
                    "four identical lookups in one turn",
                    same,
                    now=now,
                    expect={("claims", "loop", "get_claim"): {"repeats": 4}},
                ),
                Case("four lookups of different claims", varied, now=now),
            ),
            needs=(vocab.agent, vocab.tool, _args(vocab)),
            window_minutes=WINDOW_M,
            what=f"Turns in the last day in which one tool was called {REPEAT} or more times "
            "with the same arguments (missing arguments count as the same).",
            first="Open the turn; read what the tool answered each time and why the model "
            "asked again.",
            params={"repeat": REPEAT},
        ),
        Insight(
            "runs_stopped_for_circling",
            "Turns the harness stopped because the agent was going in circles",
            ("E2",),
            QUERY,
            _ended_kql(vocab, CIRCLES),
            _ended(vocab, CIRCLES),
            (
                Case(
                    "one turn of eleven stopped for oscillation",
                    usual + ended("oscillation_detected"),
                    now=now,
                    expect={
                        ("claims", "oscillation_detected"): {
                            "runs": 1,
                            "turns": 11,
                            "share": 1 / 11,
                        }
                    },
                ),
                Case("every turn reached its goal", usual + ended("goal_reached"), now=now),
            ),
            needs=(vocab.agent, TERMINATION),
            window_minutes=WINDOW_M,
            what="For each agent over the last day: how many turns ended with termination "
            "reason oscillation_detected, and their share of all turns.",
            first="Open those turns; the repeated call is the last tool call before the stop.",
            params={"reasons": CIRCLES},
        ),
        Insight(
            "runs_hit_step_limit",
            "Runs that hit the step or tool-call limit",
            ("E3",),
            QUERY,
            _ended_kql(vocab, LIMITS),
            _ended(vocab, LIMITS),
            (
                Case(
                    "one run ran out of steps",
                    usual + ended("step_budget_exhausted"),
                    now=now,
                    expect={
                        ("claims", "step_budget_exhausted"): {
                            "runs": 1,
                            "turns": 11,
                            "share": 1 / 11,
                        }
                    },
                ),
                Case("a long run that finished is not a limit hit", usual + long_one, now=now),
                Case(
                    "a cost ceiling is a different limit",
                    usual + ended("cost_ceiling_reached"),
                    now=now,
                ),
            ),
            needs=(vocab.agent, TERMINATION),
            window_minutes=WINDOW_M,
            what="For each agent over the last day: how many turns ended because the step "
            "budget or the tool-call budget ran out, and their share of all turns.",
            first="Open one; decide whether the budget is too low or the agent is wandering "
            "(compare with turns_with_far_more_steps).",
            params={"reasons": LIMITS},
        ),
        Insight(
            "conversations_unfinished",
            "Conversations that went quiet without finishing",
            ("E4",),
            QUERY,
            _unfinished_kql(vocab),
            _unfinished(vocab),
            (
                Case(
                    "the last turn failed and nobody came back",
                    talked + conv("c1", now - hour, failed=True),
                    now=now,
                    expect={("claims", "c1"): {"turns": 3}},
                ),
                Case(
                    "left waiting for an approval",
                    conv("c2", now - hour, **waiting),
                    now=now,
                    expect={("claims", "c2"): {"turns": 1}},
                ),
                Case(
                    "the last turn completed",
                    talked + conv("c1", now - hour, **done),
                    now=now,
                ),
                Case(
                    "a failure a moment ago may still be retried",
                    talked + conv("c1", now - 300, failed=True),
                    now=now,
                ),
            ),
            needs=(vocab.agent, vocab.conversation, TURN_RESULT),
            window_minutes=WINDOW_M,
            what=f"Conversations in the last day with no turn for {IDLE_M} minutes whose last "
            "turn failed or was left waiting for approval.",
            first="Open the last turn; if a customer was left without an answer, follow up.",
            params={"idle_minutes": IDLE_M, "unfinished_results": UNFINISHED},
        ),
    )
