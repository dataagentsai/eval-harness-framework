"""Metric definitions: every writer's query gives the number the plain-Python
reference gives on the same traces. SQL runs in DuckDB and PromQL in
Prometheus's own promtool; KQL has no local engine, so its text is checked
here and its numbers on a live workspace (scripts/metrics_on_app_insights.py)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from evalharness import ops_catalog
from evalharness.metrics import (
    BUCKETS,
    BY_ID,
    CALLS_TABLE,
    GENAI,
    HARNESS,
    METRICS,
    MODEL,
    OPERATIONS,
    QS,
    QUANTILES,
    SERIES,
    TOOL,
    TOP,
    TURN,
    Answer,
    Call,
    Metric,
    answer,
    bucket_quantile,
    calls,
    counters,
    kql,
    promql,
    query,
    sql,
)
from evalharness.stores import load, stores
from evalharness.traces import OtlpFile, Span

RECORDED = Path(__file__).parent / "fixtures" / "otlp" / "pydantic_ai_refunds.jsonl"


def call(
    kind: str,
    seconds: float,
    *,
    agent: str = "claims",
    failed: bool = False,
    model: str = "",
    tool: str = "",
    n: int = 0,
) -> Call:
    return Call(kind, agent, model, tool, failed, seconds, 100.0 + n, f"conv-{n}", f"trace-{n}")


# Two agents, two models, two tools; failures in some groups and none in others.
MADE = [
    call(TURN, 2.0, n=1),
    call(TURN, 4.0, n=2),
    call(TURN, 9.0, failed=True, n=3),
    call(TURN, 1.5, n=4),
    call(TURN, 0.8, agent="refunds", n=5),
    call(TURN, 31.0, agent="refunds", n=6),
    call(MODEL, 0.9, model="big", n=1),
    call(MODEL, 1.4, model="big", failed=True, n=2),
    call(MODEL, 0.2, model="small", n=3),
    call(MODEL, 0.3, model="small", n=4),
    call(MODEL, 0.04, model="small", agent="refunds", n=5),
    call(TOOL, 0.02, tool="get_claim", n=1),
    call(TOOL, 0.6, tool="get_claim", n=2),
    call(TOOL, 3.0, tool="issue_payout", failed=True, n=3),
    call(TOOL, 0.07, tool="issue_payout", failed=True, agent="refunds", n=6),
]
SETS = {"made": MADE, "recorded": calls(OtlpFile(RECORDED).spans(), GENAI)}
CASES = [(name, m.id) for name in SETS for m in METRICS]


@pytest.mark.parametrize(
    ("metric", "by", "expected"),
    [
        ("turns", None, {("claims",): {"count": 4}, ("refunds",): {"count": 2}}),
        ("turn_error_rate", None, {("claims",): {"rate": 0.25}, ("refunds",): {"rate": 0.0}}),
        ("turn_error_rate", (), {(): {"rate": 1 / 6}}),
        ("model_error_rate", None, {("big",): {"rate": 0.5}, ("small",): {"rate": 0.0}}),
        (
            "tool_error_rate",
            ("agent", "tool"),
            {
                ("claims", "get_claim"): {"rate": 0.0},
                ("claims", "issue_payout"): {"rate": 1.0},
                ("refunds", "issue_payout"): {"rate": 1.0},
            },
        ),
        # 2, 4, 9, 1.5 sorted is 1.5, 2, 4, 9: the median is halfway between 2 and 4
        (
            "turn_seconds",
            None,
            {
                ("claims",): {"p50": 3.0, "p95": 8.25, "p99": 8.85},
                ("refunds",): {"p50": 15.9, "p95": 29.49, "p99": 30.698},
            },
        ),
        ("time_by_step", None, {("model",): {"seconds": 2.84}, ("tool",): {"seconds": 3.69}}),
        (
            "slowest_turns",
            None,
            {
                ("conv-6", "trace-6"): {"seconds": 31.0},
                ("conv-3", "trace-3"): {"seconds": 9.0},
                ("conv-2", "trace-2"): {"seconds": 4.0},
                ("conv-1", "trace-1"): {"seconds": 2.0},
                ("conv-4", "trace-4"): {"seconds": 1.5},
                ("conv-5", "trace-5"): {"seconds": 0.8},
            },
        ),
    ],
)
def test_the_reference_answer_worked_by_hand(metric: str, by: Any, expected: Answer) -> None:
    same(answer(BY_ID[metric], MADE, by), expected)


def same(got: Answer, expected: Answer) -> None:
    assert got.keys() == expected.keys()
    for key, values in expected.items():
        assert got[key] == pytest.approx(values), key


def span(name: str, *, error: bool = False, **attributes: Any) -> Span:
    return Span("t", "s", name, 10.0, 12.0, attributes, error=error)


@pytest.mark.parametrize(
    ("vocab", "spans", "expected"),
    [
        # the reference harness's own span names, and its own way of saying "failed"
        (
            HARNESS,
            [
                span(
                    "agent.turn",
                    **{"agent.turn.result": "failed", "session.id": "c1", "service.name": "claims"},
                ),
                span("agent.turn", **{"agent.turn.result": "completed"}),
                span("gen_ai.chat", **{"gen_ai.request.model": "gpt"}),
                span("agent.tool", **{"gen_ai.tool.name": "get_claim", "agent.tool.outcome": "ok"}),
                span(
                    "agent.tool.local",
                    **{"gen_ai.tool.name": "request_payout", "agent.tool.outcome": "error"},
                ),
                span("agent.tool", error=True, **{"gen_ai.tool.name": "get_policy"}),
                span("http.chat"),  # not a turn, a model call or a tool call: left out
            ],
            [
                (TURN, True, "claims", "", ""),
                (TURN, False, "", "", ""),
                (MODEL, False, "", "gpt", ""),
                (TOOL, False, "", "", "get_claim"),
                (TOOL, True, "", "", "request_payout"),
                (TOOL, True, "", "", "get_policy"),
            ],
        ),
        # the OpenTelemetry GenAI conventions: the operation name says what a span is
        (
            GENAI,
            [
                span(
                    "invoke_agent a",
                    **{"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "a"},
                ),
                span(
                    "chat m",
                    error=True,
                    **{"gen_ai.operation.name": "chat", "gen_ai.request.model": "m"},
                ),
                span(
                    "execute_tool t",
                    **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "t"},
                ),
                span("agent.turn"),
            ],
            [(TURN, False, "a", "", ""), (MODEL, True, "", "m", ""), (TOOL, False, "", "", "t")],
        ),
    ],
)
def test_a_vocabulary_says_which_spans_are_turns_model_calls_and_tool_calls(
    vocab: Any, spans: list[Span], expected: list[tuple[Any, ...]]
) -> None:
    got = [(c.kind, c.failed, c.agent, c.model, c.tool) for c in calls(spans, vocab)]
    assert got == expected
    assert all(c.seconds == pytest.approx(2.0) for c in calls(spans, vocab))


def test_the_recorded_traces_hold_what_the_metrics_count() -> None:
    kinds = [c.kind for c in SETS["recorded"]]
    assert {k: kinds.count(k) for k in (TURN, MODEL, TOOL)} == {TURN: 4, MODEL: 8, TOOL: 4}
    assert sum(c.failed for c in SETS["recorded"]) == 1


# ---------------------------------------------------------------- SQL


@pytest.mark.parametrize(("data", "metric"), CASES)
def test_sql_gives_the_reference_answer(data: str, metric: str) -> None:
    duckdb = pytest.importorskip("duckdb")
    m, records = BY_ID[metric], SETS[data]
    db = duckdb.connect()
    db.execute(CALLS_TABLE)
    db.executemany(
        "insert into calls values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                c.kind,
                c.agent,
                c.model,
                c.tool,
                c.failed,
                c.seconds,
                c.start,
                c.conversation,
                c.trace,
            )
            for c in records
        ],
    )
    cursor = db.execute(sql(m))
    names = [d[0] for d in cursor.description]
    keys = 2 if m.measure == TOP else len(m.by)
    got = {
        tuple(str(v) for v in row[:keys]): dict(zip(names[keys:], row[keys:], strict=True))
        for row in cursor.fetchall()
    }
    same(got, answer(m, records))


# ---------------------------------------------------------------- PromQL

promtool = pytest.mark.skipif(shutil.which("promtool") is None, reason="promtool not installed")


def counter_answer(m: Metric, records: list[Call]) -> Answer:
    """What a number store can know: exact counts, rates and sums; percentiles
    only to within a time bucket."""
    exact = answer(m, records)
    if m.measure != QUANTILES:
        return exact
    out: Answer = {}
    for key in exact:
        xs = [
            c.seconds
            for c in records
            if c.kind in m.kinds and tuple(str(getattr(c, d)) for d in m.by) == key
        ]
        out[key] = {name: bucket_quantile(q, xs) for name, q in QS}
    return out


def promtool_file(records: list[Call]) -> str:
    """A promtool unit test: the counters as they stand after `records`, and
    every metric's expressions with the answer each must give. Each counter
    is 0 for two minutes and then at its total, so a 15-minute increase is
    exactly the total (Prometheus doesn't extrapolate below zero)."""
    lines = ["fuzzy_compare: true", "tests:", "  - interval: 1m", "    input_series:"]
    for series, value in counters(records).items():
        lines += [f"      - series: '{series}'", f"        values: '0 0{f' {value!r}' * 14}'"]
    lines.append("    promql_expr_test:")
    for m in METRICS:
        if not m.total:
            continue
        expected = counter_answer(m, records)
        for name, expr in promql(m).items():
            lines += [f"      - expr: '{expr}'", "        eval_time: 15m", "        exp_samples:"]
            for key, values in expected.items():
                labels = ",".join(
                    f'{SERIES.labels[d]}="{OPERATIONS[v] if d == "kind" else v}"'
                    for d, v in zip(m.by, key, strict=True)
                )
                lines += [
                    f"          - labels: '{{{labels}}}'",
                    f"            value: {values[name]!r}",
                ]
    return "\n".join(lines) + "\n"


@promtool
@pytest.mark.parametrize("data", list(SETS))
def test_promql_gives_the_reference_answer_from_counters(data: str, tmp_path: Path) -> None:
    path = tmp_path / "metrics.test.yml"
    path.write_text(promtool_file(SETS[data]))
    run = subprocess.run(["promtool", "test", "rules", str(path)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize(
    ("q", "seconds", "estimate", "bucket"),
    [
        # 2, 4, 9, 1.5: the true median is 3.0; counters only know 2 of 4 calls
        # took at most 2.5 s, so they say 2.5. Both lie in the 1 to 2.5 s bucket's edge.
        (0.5, [2.0, 4.0, 9.0, 1.5], 2.5, (1.0, 2.5)),
        (0.95, [2.0, 4.0, 9.0, 1.5], 9.0, (5.0, 10.0)),
        (0.5, [0.02, 0.6], 0.025, (0.01, 0.025)),
        # slower than the last bucket: the estimate stops at its upper bound
        (0.99, [500.0], BUCKETS[-1], (BUCKETS[-1], BUCKETS[-1])),
    ],
)
def test_a_percentile_from_counters_is_right_to_within_one_bucket(
    q: float, seconds: list[float], estimate: float, bucket: tuple[float, float]
) -> None:
    got = bucket_quantile(q, seconds)
    assert got == pytest.approx(estimate)
    assert bucket[0] <= got <= bucket[1]


def test_counters_cannot_list_conversations() -> None:
    with pytest.raises(ValueError, match="detail store"):
        promql(BY_ID["slowest_turns"])


# ---------------------------------------------------------------- KQL


@pytest.mark.parametrize(
    ("metric", "vocab", "minutes", "has"),
    [
        (
            "turn_error_rate",
            GENAI,
            15,
            [
                "union AppRequests, AppDependencies",
                "TimeGenerated > ago(15m)",
                'tostring(Properties["gen_ai.operation.name"]) == "invoke_agent", "turn"',
                'agent = tostring(Properties["gen_ai.agent.name"])',
                "failed = Success == false",
                "summarize rate = todouble(countif(failed)) / count() by agent",
            ],
        ),
        # the harness names its spans, keeps the agent as the service, and says "failed" itself
        (
            "turn_error_rate",
            HARNESS,
            60,
            [
                "ago(60m)",
                'Name in ("agent.turn"), "turn"',
                "agent = AppRoleName",
                'failed = Success == false or (step == "turn" and '
                'tostring(Properties["agent.turn.result"]) in ("failed"))',
            ],
        ),
        (
            "tool_seconds",
            HARNESS,
            15,
            [
                'Name in ("agent.tool", "agent.tool.local"), "tool"',
                "p50 = percentile(DurationMs, 50) / 1000.0",
                "p99 = percentile(DurationMs, 99) / 1000.0",
                "by tool",
            ],
        ),
        ("time_by_step", GENAI, 15, ["summarize seconds = sum(DurationMs) / 1000.0 by step"]),
        (
            "slowest_turns",
            HARNESS,
            15,
            [
                "top 20 by DurationMs desc",
                "conversation = SessionId",
                "trace = OperationId",
            ],
        ),
    ],
)
def test_kql_names_the_vocabularys_spans_and_attributes(
    metric: str, vocab: Any, minutes: int, has: list[str]
) -> None:
    text = kql(BY_ID[metric], vocab, minutes=minutes)
    for part in has:
        assert part in text, part


# ---------------------------------------------------------------- routing


@pytest.mark.parametrize(
    ("stack", "metric", "tool", "language"),
    [
        ("azure", "turn_error_rate", "app_insights", "kql"),
        ("azure", "slowest_turns", "app_insights", "kql"),
        ("open", "turn_error_rate", "prometheus", "promql"),
        ("open", "turn_seconds", "prometheus", "promql"),
    ],
)
def test_a_metric_is_written_in_the_language_of_the_store_that_answers_it(
    stack: str, metric: str, tool: str, language: str
) -> None:
    got = query(BY_ID[metric], load(stack), minutes=30)
    assert (got.tool, got.language) == (tool, language)
    assert all("30m" in text for text in got.text.values())


@pytest.mark.parametrize(
    ("binding", "metric", "says"),
    [
        # the open stack's detail store is Langfuse: no writer speaks to it yet
        (None, "slowest_turns", "no query writer for langfuse"),
        ({"detail": {"tool": "app_insights", "keeps": "sample"}}, "turn_error_rate", "sampled"),
        ({"numbers": {"tool": "prometheus", "from": "sdk"}}, "slowest_turns", "no detail store"),
    ],
)
def test_a_metric_that_cannot_be_asked_here_says_why(
    binding: dict[str, Any] | None, metric: str, says: str
) -> None:
    s = load("open") if binding is None else stores(binding)
    with pytest.raises(LookupError, match=says):
        query(BY_ID[metric], s)


def test_every_metric_answers_questions_that_name_it() -> None:
    for m in METRICS:
        for qid in m.questions:
            assert m.id in (ops_catalog.BY_ID[qid].existing or ""), (m.id, qid)
