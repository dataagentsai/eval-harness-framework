"""C · Cost. What Azure's own screens leave open.

C1  spend today and this month per agent, in dollars, from the spans themselves (Azure's
    view is Cost Management, 8-24 h late and per agent only in tokens), and an alert when
    the last day's spend, kept up all month, would pass an agent's budget;
C2  the cost of one resolved task by agent, customer and feature (Azure has no outcome);
C3  the 20 conversations that cost the most in dollars (Azure ranks by tokens);
C4  the money that went on waste: failed calls, calls in failed runs, loops, and input
    beyond a size limit (Azure does not classify waste);
C7  partly: per agent, a pricier model used where a cheaper one already serves the same
    agent with no more errors, and what moving those calls would save.

Money is tokens times a price table: `PRICES`, USD per million tokens (input, cached input,
output), a parameter of every insight here. The defaults are list prices for the models in
the repo's test fixtures and cases (gpt-4o and gpt-4o-mini as in llm-cost-explainer's price
book, which `costs.py` runs; gpt-oss-120b at Azure's hosted rate); a team replaces them with
its own contract prices. A model that is not in the table costs nothing here and is counted
as unpriced, never guessed. Calls are priced by the model asked for, since a dated snapshot
in `gen_ai.response.model` is seldom in a price table. Cached input tokens follow the GenAI
conventions: `gen_ai.usage.input_tokens` includes them, and they are charged at the cached
rate. Budgets (C1) are a parameter too: USD per agent per month.

What remains:

- C2 needs an outcome on the task's turns: `evalharness.task.resolved` ("true" or
  "false"), written by the agent or copied from a task-success verdict. Customer and feature
  are `evalharness.customer` and `evalharness.feature` on the turns. Cost by model per
  resolved task is left out: one task uses several models, so its cost does not split
  cleanly between them.
- C4 "loops" is a turn that makes more than `LOOP_CALLS` model calls (a repeated tool call
  with the same arguments needs content, which is often off); "oversized context" is input
  above `MAX_INPUT` tokens, priced at the input rate. Both are thresholds to tune.
- C7 cannot say whether the cheaper model's answers are as good: that needs quality scores
  per model on the same tasks (an eval replay of production traces). Here "the same task
  shape" is the same agent, and "no worse" is an error rate no higher.
"""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from evalharness.insights.base import (
    ALERT,
    GENAI,
    MODEL,
    QUERY,
    TURN,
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
CACHED = "gen_ai.usage.cache_read.input_tokens"
RESOLVED = "evalharness.task.resolved"
CUSTOMER = "evalharness.customer"
FEATURE = "evalharness.feature"

PRICES: Mapping[str, Mapping[str, float]] = {
    "gpt-4o": {"input": 2.5, "cached_input": 1.25, "output": 10.0},
    "gpt-4o-mini": {"input": 0.15, "cached_input": 0.075, "output": 0.6},
    "gpt-oss-120b": {"input": 0.15, "cached_input": 0.15, "output": 0.6},
}
"""USD per million tokens, by the model asked for (`gen_ai.request.model`)."""
BUDGETS: Mapping[str, float] = {"claims": 300.0}
"""USD per agent per month."""

DAY_M = 24 * 60
WEEK_M = 7 * DAY_M
TOP_N = 20
LOOP_CALLS = 8
MAX_INPUT = 32_000
MIN_CALLS = 10
FAILED_CALL, FAILED_RUN, LOOP, OVERSIZED = "failed_call", "failed_run", "loop", "oversized"


# ------------------------------------------------------------- pricing, both ways


def _num(span: Span, key: str) -> float:
    try:
        return float(span.attributes.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def cost_of(span: Span, vocab: Vocabulary, prices: Mapping[str, Mapping[str, float]]) -> float:
    """The dollars one model call cost, or 0.0 when its model has no price."""
    p = prices.get(str(span.attributes.get(vocab.model, "")))
    if p is None:
        return 0.0
    tin, tcached, tout = _num(span, IN), _num(span, CACHED), _num(span, OUT)
    return ((tin - tcached) * p["input"] + tcached * p["cached_input"] + tout * p["output"]) / 1e6


def _within(span: Span, now: float, minutes: int) -> bool:
    return now - minutes * 60 < span.start <= now


def _attr(span: Span, key: str) -> str:
    return str(span.attributes.get(key, ""))


def _one_line(text: str) -> str:
    return text.replace("\n", " ")


def _prices_kql(prices: Mapping[str, Mapping[str, float]]) -> str:
    rows = ", ".join(
        f"{kql_json(m)}, {float(p['input'])!r}, {float(p['cached_input'])!r}, "
        f"{float(p['output'])!r}"
        for m, p in prices.items()
    )
    return (
        f"let prices = datatable(model: string, p_in: real, p_cached: real, p_out: real) [{rows}];"
    )


def _calls_kql(
    vocab: Vocabulary,
    prices: Mapping[str, Mapping[str, float]],
    *,
    when: str,
    kinds: Sequence[str] = (MODEL,),
    extend: Mapping[str, str] | None = None,
) -> list[str]:
    """`let prices` and `let rows`: the steps with `tin`, `tcached`, `tout` and, on a
    model call, `cost` in dollars (0 when unpriced) and `priced`."""
    rows = base_kql(
        vocab,
        kinds,
        when=when,
        extend={
            "agent": "agent",
            "model": "model",
            "tin_s": f".{IN}",
            "tcached_s": f".{CACHED}",
            "tout_s": f".{OUT}",
            **(extend or {}),
        },
    )
    return [
        _prices_kql(prices),
        f"let rows = ({_one_line(rows)}"
        " | extend tin = coalesce(todouble(tin_s), 0.0),"
        " tcached = coalesce(todouble(tcached_s), 0.0),"
        " tout = coalesce(todouble(tout_s), 0.0)"
        " | lookup kind=leftouter prices on model"
        ' | extend priced = step == "model" and isnotnull(p_in)'
        " | extend cost = iff(priced, ((tin - tcached) * p_in + tcached * p_cached"
        " + tout * p_out) / 1000000.0, 0.0));",
    ]


# ------------------------------------------------------------- C1 spend


def _month_start(now: float) -> float:
    t = datetime.fromtimestamp(now, UTC)
    return datetime(t.year, t.month, 1, tzinfo=UTC).timestamp()


def _days_in_month(now: float) -> int:
    t = datetime.fromtimestamp(now, UTC)
    return calendar.monthrange(t.year, t.month)[1]


def _spend(vocab: Vocabulary, prices, budgets):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        day0, month0 = now // 86400 * 86400, _month_start(now)
        elapsed = (now - month0) / 86400
        out: Rows = {}
        for s, _ in steps(spans, MODEL, vocab):
            if not month0 <= s.start <= now:
                continue
            row = out.setdefault((_attr(s, vocab.agent),), {"today": 0.0, "month": 0.0})
            c = cost_of(s, vocab, prices)
            row["month"] += c
            row["today"] += c if s.start >= day0 else 0.0
        for (agent,), row in out.items():
            row["projected"] = row["month"] / elapsed * _days_in_month(now)
            if agent in budgets:
                row["budget"] = budgets[agent]
        return out

    return reference


def _budgets_kql(budgets: Mapping[str, float]) -> str:
    rows = ", ".join(f"{kql_json(a)}, {float(b)!r}" for a, b in budgets.items())
    return f"let budgets = datatable(agent: string, budget: real) [{rows}];"


def _spend_kql(vocab: Vocabulary, prices, budgets) -> str:
    return "\n".join(
        [
            *_calls_kql(vocab, prices, when="> ago(32d)"),
            _budgets_kql(budgets),
            "let elapsed = (now() - startofmonth(now())) / 1d;",
            "rows",
            "| where TimeGenerated >= startofmonth(now())",
            "| summarize today = sumif(cost, TimeGenerated >= startofday(now())),"
            " month = sum(cost) by agent",
            "| extend projected = month / elapsed * dayofmonth(endofmonth(now()))",
            "| lookup kind=leftouter budgets on agent",
            "| project agent, today, month, projected, budget",
        ]
    )


def _pace(vocab: Vocabulary, prices, budgets):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        day: dict[str, float] = {}
        for s, _ in steps(spans, MODEL, vocab):
            if _within(s, now, DAY_M):
                agent = _attr(s, vocab.agent)
                day[agent] = day.get(agent, 0.0) + cost_of(s, vocab, prices)
        out: Rows = {}
        for agent, spent in day.items():
            pace = spent * _days_in_month(now)
            if agent in budgets and pace > budgets[agent]:
                out[(agent,)] = {"day": spent, "pace": pace, "budget": budgets[agent]}
        return out

    return reference


def _pace_kql(vocab: Vocabulary, prices, budgets) -> str:
    return "\n".join(
        [
            *_calls_kql(vocab, prices, when=f"> ago({DAY_M}m)"),
            _budgets_kql(budgets),
            "rows",
            "| summarize day = sum(cost) by agent",
            "| join kind=inner budgets on agent",
            "| extend pace = day * dayofmonth(endofmonth(now()))",
            "| where pace > budget",
            "| project agent, day, pace, budget",
        ]
    )


# ------------------------------------------------------------- C2 cost per resolved task


def _per_task(vocab: Vocabulary, prices):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        spend: dict[str, float] = {}
        tasks: dict[str, dict[str, Any]] = {}
        for s in spans:
            conv = _attr(s, vocab.conversation)
            if not conv or not _within(s, now, WEEK_M):
                continue
            if vocab.kinds[MODEL].matches(s):
                spend[conv] = spend.get(conv, 0.0) + cost_of(s, vocab, prices)
            elif vocab.kinds[TURN].matches(s):
                t = tasks.setdefault(
                    conv, {"agent": "", "customer": "", "feature": "", "resolved": 0}
                )
                t["agent"] = max(t["agent"], _attr(s, vocab.agent))
                t["customer"] = max(t["customer"], _attr(s, CUSTOMER))
                t["feature"] = max(t["feature"], _attr(s, FEATURE))
                if _attr(s, RESOLVED).lower() == "true":
                    t["resolved"] = 1
        out: Rows = {}
        for conv, t in tasks.items():
            row = out.setdefault(
                (t["agent"], t["customer"], t["feature"]),
                {"tasks": 0.0, "resolved": 0.0, "cost": 0.0},
            )
            row["tasks"] += 1
            row["resolved"] += t["resolved"]
            row["cost"] += spend.get(conv, 0.0)
        for row in out.values():
            if row["resolved"]:
                row["per_resolved"] = row["cost"] / row["resolved"]
        return out

    return reference


def _per_task_kql(vocab: Vocabulary, prices) -> str:
    return "\n".join(
        [
            *_calls_kql(
                vocab,
                prices,
                when=f"> ago({WEEK_M}m)",
                kinds=(TURN, MODEL),
                extend={
                    "conversation": "conversation",
                    "customer": f".{CUSTOMER}",
                    "feature": f".{FEATURE}",
                    "resolved_s": f".{RESOLVED}",
                },
            ),
            'let spend = rows | where step == "model" and conversation != ""'
            " | summarize cost = sum(cost) by conversation;",
            'rows | where step == "turn" and conversation != ""',
            "| summarize agent = max(agent), customer = max(customer), feature = max(feature),"
            ' resolved = max(iff(resolved_s =~ "true", 1, 0)) by conversation',
            "| join kind=leftouter spend on conversation",
            "| extend cost = coalesce(cost, 0.0)",
            "| summarize tasks = count(), resolved = sum(resolved), cost = sum(cost)"
            " by agent, customer, feature",
            "| extend per_resolved = iff(resolved > 0, cost / resolved, real(null))",
            "| project agent, customer, feature, tasks, resolved, cost, per_resolved",
        ]
    )


# ------------------------------------------------------------- C3 costliest conversations


def _costliest(vocab: Vocabulary, prices):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        out: dict[tuple[str, ...], dict[str, float]] = {}
        for s, _ in steps(spans, MODEL, vocab):
            conv = _attr(s, vocab.conversation)
            if not conv or not _within(s, now, WEEK_M):
                continue
            row = out.setdefault((conv,), {"cost": 0.0, "calls": 0.0, "tokens": 0.0})
            row["cost"] += cost_of(s, vocab, prices)
            row["calls"] += 1
            row["tokens"] += _num(s, IN) + _num(s, OUT)
        top = sorted(out.items(), key=lambda kv: -kv[1]["cost"])[:TOP_N]
        return dict(top)

    return reference


def _costliest_kql(vocab: Vocabulary, prices) -> str:
    return "\n".join(
        [
            *_calls_kql(
                vocab, prices, when=f"> ago({WEEK_M}m)", extend={"conversation": "conversation"}
            ),
            'rows | where conversation != ""',
            "| summarize cost = sum(cost), calls = count(), tokens = sum(tin + tout)"
            " by conversation",
            f"| top {TOP_N} by cost desc",
            "| project conversation, cost, calls, tokens",
        ]
    )


# ------------------------------------------------------------- C4 waste


def _waste(vocab: Vocabulary, prices):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        recent = [s for s in spans if _within(s, now, DAY_M)]
        bad_runs = {s.trace_id for s, failed in steps(recent, TURN, vocab) if failed}
        by_trace: dict[str, list[tuple[Span, bool]]] = {}
        for s, failed in steps(recent, MODEL, vocab):
            by_trace.setdefault(s.trace_id, []).append((s, failed))
        out: Rows = {}
        for trace, calls in by_trace.items():
            for n, (s, failed) in enumerate(sorted(calls, key=lambda c: c[0].start), 1):
                p = prices.get(_attr(s, vocab.model))
                cost = cost_of(s, vocab, prices)
                if failed:
                    reason, waste = FAILED_CALL, cost
                elif trace in bad_runs:
                    reason, waste = FAILED_RUN, cost
                elif n > LOOP_CALLS:
                    reason, waste = LOOP, cost
                elif _num(s, IN) > MAX_INPUT:
                    excess = _num(s, IN) - MAX_INPUT
                    reason, waste = OVERSIZED, excess * (p["input"] if p else 0.0) / 1e6
                else:
                    continue
                row = out.setdefault((_attr(s, vocab.agent), reason), {"cost": 0.0, "calls": 0.0})
                row["cost"] += waste
                row["calls"] += 1
        return out

    return reference


def _waste_kql(vocab: Vocabulary, prices) -> str:
    return "\n".join(
        [
            *_calls_kql(vocab, prices, when=f"> ago({DAY_M}m)", kinds=(TURN, MODEL)),
            'let bad_runs = rows | where step == "turn" and failed'
            " | distinct OperationId | extend bad_run = true;",
            'rows | where step == "model"',
            "| join kind=leftouter bad_runs on OperationId",
            "| extend bad_run = coalesce(bad_run, false)",
            "| sort by OperationId asc, TimeGenerated asc",
            "| extend n = row_number(1, prev(OperationId) != OperationId)",
            "| extend reason = case("
            f'failed, "{FAILED_CALL}", bad_run, "{FAILED_RUN}", n > {LOOP_CALLS}, "{LOOP}",'
            f' tin > {MAX_INPUT}, "{OVERSIZED}", "")',
            '| where reason != ""',
            f'| extend waste = iff(reason == "{OVERSIZED}",'
            f" iff(priced, (tin - {MAX_INPUT}) * p_in / 1000000.0, 0.0), cost)",
            "| summarize cost = sum(waste), calls = count() by agent, reason",
            "| project agent, reason, cost, calls",
        ]
    )


# ------------------------------------------------------------- C7 a cheaper model


def _cheaper(vocab: Vocabulary, prices):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        stats: dict[tuple[str, str], dict[str, float]] = {}
        for s, failed in steps(spans, MODEL, vocab):
            model = _attr(s, vocab.model)
            if not _within(s, now, WEEK_M) or model not in prices:
                continue
            row = stats.setdefault((_attr(s, vocab.agent), model), {"calls": 0, "cost": 0, "e": 0})
            row["calls"] += 1
            row["cost"] += cost_of(s, vocab, prices)
            row["e"] += failed
        out: Rows = {}
        for (agent, model), a in stats.items():
            for (agent2, cheaper), b in stats.items():
                if agent2 != agent or cheaper == model:
                    continue
                if a["calls"] < MIN_CALLS or b["calls"] < MIN_CALLS:
                    continue
                cpc, c_cpc = a["cost"] / a["calls"], b["cost"] / b["calls"]
                err, c_err = a["e"] / a["calls"], b["e"] / b["calls"]
                if c_cpc < cpc and c_err <= err:
                    out[(agent, model, cheaper)] = {
                        "calls": a["calls"],
                        "cost": a["cost"],
                        "error_rate": err,
                        "cheaper_error_rate": c_err,
                        "saving": a["calls"] * (cpc - c_cpc),
                    }
        return out

    return reference


def _cheaper_kql(vocab: Vocabulary, prices) -> str:
    return "\n".join(
        [
            *_calls_kql(vocab, prices, when=f"> ago({WEEK_M}m)"),
            "let stats = rows | where priced"
            " | summarize calls = count(), cost = sum(cost),"
            " error_rate = todouble(countif(failed)) / count() by agent, model"
            f" | where calls >= {MIN_CALLS} | extend cpc = cost / calls;",
            "stats",
            "| join kind=inner (stats | project agent, cheaper = model,"
            " cheaper_cpc = cpc, cheaper_error_rate = error_rate) on agent",
            "| where cheaper != model and cheaper_cpc < cpc and cheaper_error_rate <= error_rate",
            "| extend saving = calls * (cpc - cheaper_cpc)",
            "| project agent, model, cheaper, calls, cost, error_rate, cheaper_error_rate, saving",
        ]
    )


# ------------------------------------------------------------- cases


def _call(vocab, start, *, model="gpt-4o", tin=100_000, tout=10_000, cached=0, **kw) -> Span:
    """A model call; 100k in and 10k out on gpt-4o cost $0.35."""
    attrs = {IN: tin, OUT: tout}
    if cached:
        attrs[CACHED] = cached
    return make_span(
        MODEL,
        start,
        vocab=vocab,
        model=model,
        **{k.replace(".", "__"): v for k, v in attrs.items()},
        **kw,
    )


def _turn(vocab, start, conv, *, resolved=None, customer="acme", feature="refund", **kw) -> Span:
    attrs = {CUSTOMER: customer, FEATURE: feature}
    if resolved is not None:
        attrs[RESOLVED] = "true" if resolved else "false"
    return make_span(
        TURN,
        start,
        vocab=vocab,
        conversation=conv,
        **{k.replace(".", "__"): v for k, v in attrs.items()},
        **kw,
    )


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    prices, budgets = PRICES, BUDGETS
    now = datetime(2026, 12, 15, 12, tzinfo=UTC).timestamp()
    hour, day = 3600.0, 86400.0
    month_cases = (
        _call(vocab, now - hour),
        _call(vocab, now - 2 * hour),
        _call(vocab, now - 12 * day),
        _call(vocab, now - 12 * day + 60, agent="intake", model="gpt-4o-mini"),
    )
    last_month = (_call(vocab, now - 16 * day),)
    busy_day = tuple(_call(vocab, now - i * 600.0) for i in range(30))  # $10.50 today
    calm_day = tuple(_call(vocab, now - i * 600.0) for i in range(10))  # $3.50 today
    unbudgeted = tuple(_call(vocab, now - i * 600.0, agent="intake") for i in range(30))

    tasks = (
        _turn(vocab, now - 3 * hour, "c1", resolved=True),
        _call(vocab, now - 3 * hour + 1, conversation="c1"),
        _turn(vocab, now - 2 * hour, "c2", resolved=False),
        _call(vocab, now - 2 * hour + 1, conversation="c2"),
        _call(vocab, now - 2 * hour + 2, conversation="c2"),
        _turn(vocab, now - hour, "c3", resolved=False, customer="globex"),
        _call(vocab, now - hour + 1, conversation="c3", model="gpt-4o-mini"),
    )
    no_conversation = (
        make_span(TURN, now - hour, vocab=vocab),
        _call(vocab, now - hour + 1),
    )

    convs = tuple(
        _call(vocab, now - hour + i, conversation=f"c{i:02d}", tin=10_000 * (i + 1), tout=0)
        for i in range(25)
    )

    def turn(trace, start, failed=False):
        return make_span(TURN, start, vocab=vocab, trace=trace, failed=failed)

    def mcall(trace, start, tin=20_000, **kw):  # 20k in, 10k out on gpt-4o: $0.15
        return _call(vocab, start, trace=trace, tin=tin, **kw)

    wasteful = (
        turn("t1", now - hour),
        mcall("t1", now - hour + 1, failed=True),
        mcall("t1", now - hour + 2),
        turn("t2", now - hour + 100, failed=True),
        mcall("t2", now - hour + 101),
        turn("t3", now - hour + 200),
        *(mcall("t3", now - hour + 201 + i) for i in range(10)),
        turn("t4", now - hour + 400),
        mcall("t4", now - hour + 401, tin=42_000, tout=0),
    )
    clean = (turn("t5", now - hour), mcall("t5", now - hour + 1), mcall("t5", now - hour + 2))

    def mix(n, model, failed, agent="claims"):
        return tuple(
            _call(vocab, now - hour + i, model=model, agent=agent, failed=i < failed)
            for i in range(n)
        )

    return (
        Insight(
            "spend_today_and_month",
            "What each agent spent today and this month, in dollars, against its budget",
            ("C1",),
            QUERY,
            _spend_kql(vocab, prices, budgets),
            _spend(vocab, prices, budgets),
            (
                Case(
                    "spend this month, with last month left out",
                    month_cases + last_month,
                    now=now,
                    expect={
                        ("claims",): {
                            "today": 0.7,
                            "month": 1.05,
                            "projected": 1.05 / 14.5 * 31,
                            "budget": 300.0,
                        },
                        ("intake",): {"today": 0.0, "month": 0.021},
                    },
                ),
                Case("nothing spent this month", last_month, now=now),
            ),
            needs=(vocab.agent, vocab.model, IN, OUT, CACHED),
            what="Dollars per agent today and month to date, the month-end it is heading for, "
            "and its budget, from token counts on model calls times the price table.",
            first="Compare `projected` with `budget`; open C3 for the conversations behind it.",
            params={"prices_usd_per_million": prices, "budgets_usd_per_month": budgets},
        ),
        Insight(
            "spend_pace_over_budget",
            "At the last day's pace, an agent will pass its monthly budget",
            ("C1",),
            ALERT,
            _pace_kql(vocab, prices, budgets),
            _pace(vocab, prices, budgets),
            (
                Case(
                    "a busy day runs over the budget's pace",
                    busy_day,
                    now=now,
                    expect={("claims",): {"day": 10.5, "pace": 325.5, "budget": 300.0}},
                ),
                Case("a calm day stays within it", calm_day, now=now),
                Case("an agent with no budget is not judged", unbudgeted, now=now),
            ),
            needs=(vocab.agent, vocab.model, IN, OUT, CACHED),
            window_minutes=DAY_M,
            severity="ticket",
            what="An agent's spend over the last 24 hours, times the days in this month, is "
            "more than its monthly budget.",
            first="Run C3 and C4 for that agent: a few costly conversations, or waste?",
            params={"prices_usd_per_million": prices, "budgets_usd_per_month": budgets},
        ),
        Insight(
            "cost_per_resolved_task",
            "What one resolved task costs, by agent, customer and feature",
            ("C2",),
            QUERY,
            _per_task_kql(vocab, prices),
            _per_task(vocab, prices),
            (
                Case(
                    "one task of two resolved for acme, none for globex",
                    tasks,
                    now=now,
                    expect={
                        ("claims", "acme", "refund"): {
                            "tasks": 2,
                            "resolved": 1,
                            "cost": 1.05,
                            "per_resolved": 1.05,
                        },
                        ("claims", "globex", "refund"): {
                            "tasks": 1,
                            "resolved": 0,
                            "cost": 0.021,
                        },
                    },
                ),
                Case("spans with no conversation id are not tasks", no_conversation, now=now),
            ),
            needs=(vocab.agent, vocab.model, vocab.conversation, IN, OUT, RESOLVED, CUSTOMER),
            what="All spend on a group's tasks, resolved or not, divided by the tasks resolved: "
            "a group with none resolved has cost but no per_resolved.",
            first="A high per_resolved: open the unresolved tasks of that group first.",
            params={"prices_usd_per_million": prices, "outcome": RESOLVED, "feature": FEATURE},
        ),
        Insight(
            "costliest_conversations",
            f"The {TOP_N} conversations that cost the most, in dollars",
            ("C3",),
            QUERY,
            _costliest_kql(vocab, prices),
            _costliest(vocab, prices),
            (
                Case(
                    f"25 conversations, the top {TOP_N} kept",
                    convs,
                    now=now,
                    expect={
                        (f"c{i:02d}",): {"cost": 0.025 * (i + 1), "calls": 1} for i in range(5, 25)
                    },
                ),
                Case("calls with no conversation id", no_conversation, now=now),
            ),
            needs=(vocab.model, vocab.conversation, IN, OUT, CACHED),
            what="Each conversation's model calls priced and added up over the last week.",
            first="Open the costliest conversation's trace: many calls, or very large inputs?",
            params={"prices_usd_per_million": prices, "top": TOP_N},
        ),
        Insight(
            "cost_wasted",
            "Money spent on failed calls, failed runs, loops and oversized input",
            ("C4",),
            QUERY,
            _waste_kql(vocab, prices),
            _waste(vocab, prices),
            (
                Case(
                    "one of each kind of waste",
                    wasteful,
                    now=now,
                    expect={
                        ("claims", FAILED_CALL): {"cost": 0.15, "calls": 1},
                        ("claims", FAILED_RUN): {"cost": 0.15, "calls": 1},
                        ("claims", LOOP): {"cost": 0.3, "calls": 2},
                        ("claims", OVERSIZED): {"cost": 0.025, "calls": 1},
                    },
                ),
                Case("a clean turn wastes nothing", clean, now=now),
            ),
            needs=(vocab.agent, vocab.model, IN, OUT, CACHED),
            what=f"Over the last day, each model call is put in the first waste class it fits: "
            f"it failed; its turn failed; it is past call {LOOP_CALLS} of its turn; its input is "
            f"over {MAX_INPUT:,} tokens (only the excess counts).",
            first="The largest class first: failed calls point at the provider, loops at the "
            "agent's stop rule, oversized input at context building.",
            params={
                "prices_usd_per_million": prices,
                "loop_calls": LOOP_CALLS,
                "max_input_tokens": MAX_INPUT,
            },
        ),
        Insight(
            "cheaper_model_in_use",
            "A cheaper model already serves the same agent with no more errors",
            ("C7",),
            QUERY,
            _cheaper_kql(vocab, prices),
            _cheaper(vocab, prices),
            (
                Case(
                    "gpt-4o-mini does as well for the same agent",
                    mix(20, "gpt-4o", 2) + mix(20, "gpt-4o-mini", 1),
                    now=now,
                    expect={
                        ("claims", "gpt-4o", "gpt-4o-mini"): {
                            "calls": 20,
                            "cost": 7.0,
                            "error_rate": 0.1,
                            "cheaper_error_rate": 0.05,
                            "saving": 20 * (0.35 - 0.021),
                        }
                    },
                ),
                Case(
                    "the cheaper model fails more",
                    mix(20, "gpt-4o", 0) + mix(20, "gpt-4o-mini", 4),
                    now=now,
                ),
                Case(
                    "a cheaper model on another agent is not the same task",
                    mix(20, "gpt-4o", 2) + mix(20, "gpt-4o-mini", 0, agent="intake"),
                    now=now,
                ),
            ),
            needs=(vocab.agent, vocab.model, IN, OUT, CACHED),
            what="Per agent over the last week, a model whose calls cost more on average than "
            "another model's for the same agent, which fails no more often; quality is not "
            "compared (needs eval scores per model).",
            first="Replay a sample of the pricier model's traffic on the cheaper one and score it.",
            params={"prices_usd_per_million": prices, "min_calls": MIN_CALLS},
        ),
    )
