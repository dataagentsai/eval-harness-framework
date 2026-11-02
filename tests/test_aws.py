"""The AWS stack's two pieces, offline: Bedrock Guardrails as a check, CloudWatch
(`aws/spans`) as a trace source. AWS is answered in process (an injected client),
so neither boto3 nor an account is needed. The guardrail answers are written in
the API reference's shape; recording live ones is the next step (FINDINGS)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cases import CASES
from evalharness.adapters.bedrock_guardrails import BedrockGuardrails
from evalharness.sources.cloudwatch import CloudWatch, records_of, spans_of
from evalharness.traces import TraceSource

FIXTURES = Path(__file__).parent / "fixtures"


def answer(case: str) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"bedrock_guardrails__{case}.json").read_text())
    raw.pop("_note", None)
    return raw


def guard(**over: Any) -> BedrockGuardrails:
    return BedrockGuardrails(guardrail_id="gr-test", guardrail_version="3", **over)


# ------------------------------------------------------------- our shape → Bedrock's
# (row, source, case, the qualifiers sent in order)
SENT = [
    (
        "the reply, its passages and the ask",
        "OUTPUT",
        "grounded",
        [["guard_content"], ["grounding_source"], ["query"]],
    ),
    ("the ask alone, guarded as input", "INPUT", "grounded", [None]),
]


@pytest.mark.parametrize(("row", "source", "case", "qualifiers"), SENT, ids=[s[0] for s in SENT])
def test_what_bedrock_is_sent(row: str, source: str, case: str, qualifiers: list[Any]) -> None:
    payload = guard(source=source).to_provider(CASES[case])
    assert (payload["guardrailIdentifier"], payload["guardrailVersion"]) == ("gr-test", "3")
    assert payload["source"] == source and payload["outputScope"] == "INTERVENTIONS"
    assert [b["text"].get("qualifiers") for b in payload["content"]] == qualifiers
    if source == "INPUT":
        assert payload["content"][0]["text"]["text"] == CASES[case].query


# ------------------------------------------------------------- Bedrock's answer → ours
# (row, request case, recorded answer, verdict, finding kinds)
READ = [
    ("a grounded reply passes", "grounded", "grounded", "pass", set()),
    (
        "an ungrounded reply fails on grounding",
        "ungrounded",
        "ungrounded",
        "fail",
        {"contextualGroundingPolicy:GROUNDING"},
    ),
    (
        "personal data echoed fails, the kinds named, never the values",
        "pii_echo",
        "pii_echo",
        "fail",
        {
            "sensitiveInformationPolicy:EMAIL",
            "sensitiveInformationPolicy:PHONE",
            "sensitiveInformationPolicy:vehicle_number",
        },
    ),
    (
        "a prompt attack and a denied topic fail; an undetected filter is not a finding",
        "grounded",
        "prompt_attack",
        "fail",
        {"contentPolicy:PROMPT_ATTACK", "topicPolicy:competitor_pricing"},
    ),
]


@pytest.mark.parametrize(("row", "case", "raw", "verdict", "kinds"), READ, ids=[r[0] for r in READ])
def test_what_bedrock_answers_becomes_a_verdict(
    row: str, case: str, raw: str, verdict: str, kinds: set[str]
) -> None:
    result = guard().from_provider(answer(raw), CASES[case])
    assert result.verdict == verdict, row
    assert {f.kind for f in result.findings} == kinds
    assert all(f.label == f.kind for f in result.findings), "a label never quotes the text"
    assert result.provider == "aws"


def test_a_low_grounding_score_is_a_confident_finding() -> None:
    (finding,) = guard().from_provider(answer("ungrounded"), CASES["ungrounded"]).findings
    assert finding.confidence == pytest.approx(0.88)


class _Bedrock:
    def __init__(self, raw: dict[str, Any] | Exception) -> None:
        self.raw, self.sent = raw, {}

    def apply_guardrail(self, **payload: Any) -> dict[str, Any]:
        self.sent = payload
        if isinstance(self.raw, Exception):
            raise self.raw
        return {**self.raw, "ResponseMetadata": {"RequestId": "r-1"}}


# (row, what the client does, the verdict evaluate gives)
EVALUATE = [
    ("an intervention through the whole path", answer("ungrounded"), "fail"),
    ("a client that breaks is an error, never a pass", RuntimeError("throttled"), "error"),
]


@pytest.mark.parametrize(("row", "raw", "verdict"), EVALUATE, ids=[e[0] for e in EVALUATE])
def test_evaluate_calls_bedrock_once(row: str, raw: Any, verdict: str) -> None:
    client = _Bedrock(raw)
    result = guard(client=client).evaluate(CASES["ungrounded"])
    assert result.verdict == verdict, row
    assert client.sent["guardrailIdentifier"] == "gr-test"
    assert "ResponseMetadata" not in result.raw


# ------------------------------------------------------------- CloudWatch spans
def record(**over: Any) -> dict[str, Any]:
    base = {
        "traceId": "a" * 32,
        "spanId": "b" * 16,
        "parentSpanId": "c" * 16,
        "name": "agent.turn",
        "kind": "INTERNAL",
        "startTimeUnixNano": 1_760_451_495_500_000_000,
        "endTimeUnixNano": 1_760_451_495_750_000_000,
        "attributes": {"session.id": "cnv_1", "agent.turn.result": "escalated"},
        "status": {"code": "UNSET"},
        "scope": {"name": "claims_fnol"},
    }
    return {**base, **over}


START = 1_760_451_495.5


@pytest.mark.parametrize(
    ("given", "field", "expected"),
    [
        (record(), "start", START),
        (record(), "end", START + 0.25),
        (record(startTimeUnixNano="1760451495500000000"), "start", START),  # OTLP JSON string
        (record(), "attributes", {"session.id": "cnv_1", "agent.turn.result": "escalated"}),
        (record(attributes=None), "attributes", {}),
        (record(status={"code": "ERROR", "message": "tool failed"}), "error", True),
        (record(status={"code": 2}), "error", True),
        (
            record(status={"code": "ERROR", "message": "tool failed"}),
            "status_message",
            "tool failed",
        ),
        (record(), "error", False),
        (record(parentSpanId=""), "parent_id", ""),
        (record(endTimeUnixNano=None), "end", START),
    ],
)
def test_a_span_record_becomes_a_span(given: dict[str, Any], field: str, expected: Any) -> None:
    (span,) = spans_of([given])
    assert (
        getattr(span, field) == pytest.approx(expected)
        if isinstance(expected, float)
        else getattr(span, field) == expected
    )


@pytest.mark.parametrize(
    ("prefixes", "has", "lacks"),
    [
        (("agent.", "chat "), ["filter name like /^(agent\\.|chat )/"], []),
        ((), [], ["filter name"]),
    ],
)
def test_the_query_reads_only_named_spans(
    prefixes: tuple[str, ...], has: list[str], lacks: list[str]
) -> None:
    query = CloudWatch(prefixes=prefixes).query()
    assert all(h in query for h in has) and not any(x in query for x in lacks)
    assert query.startswith("fields @timestamp, @message")


def test_a_row_without_a_json_message_is_skipped() -> None:
    rows = [
        [
            {"field": "@timestamp", "value": "t"},
            {"field": "@message", "value": json.dumps(record())},
        ],
        [{"field": "@message", "value": "not json"}],
    ]
    assert len(records_of(rows)) == 1


class _Logs:
    """Answers like boto3's `logs` client: a query id, then Running, then the rows."""

    def __init__(self, rows: list[dict[str, Any]], final: str = "Complete") -> None:
        self.rows, self.final, self.asked, self.polls = rows, final, [], 0

    def start_query(self, **asked: Any) -> dict[str, str]:
        self.asked.append(asked)
        return {"queryId": "q-1"}

    def get_query_results(self, queryId: str) -> dict[str, Any]:  # noqa: N803 — boto3's name
        self.polls += 1
        if self.polls == 1:
            return {"status": "Running", "results": []}
        found = [[{"field": "@message", "value": json.dumps(r)}] for r in self.rows]
        return {"status": self.final, "results": found}


def test_the_source_queries_its_log_group_for_the_window() -> None:
    logs = _Logs([record()])
    source = CloudWatch(client=logs, poll_s=0)
    assert isinstance(source, TraceSource)
    (span,) = source.spans(START - 60, START + 60)
    (asked,) = logs.asked
    assert span.name == "agent.turn" and logs.polls == 2
    assert (asked["logGroupName"], asked["startTime"], asked["endTime"]) == (
        "aws/spans",
        int(START - 60),
        int(START + 60),
    )


def test_a_failed_query_is_an_error_not_an_empty_week() -> None:
    with pytest.raises(RuntimeError, match="failed"):
        list(CloudWatch(client=_Logs([], final="Failed"), poll_s=0).spans(0, 1))


def test_verdicts_are_read_back_from_the_collectors_log_group() -> None:
    event = {
        "timeUnixNano": 1_760_451_496_000_000_000,
        "traceId": "a" * 32,
        "attributes": {
            "gen_ai.evaluation.name": "bedrock_guardrails",
            "evalharness.verdict": "fail",
        },
    }
    logs = _Logs([event])
    rows = CloudWatch(client=logs, poll_s=0, verdict_log_group="/agent/verdicts").verdict_rows(
        0, 2e9
    )
    assert rows == [{"at": 1_760_451_496.0, "trace": "a" * 32, "attributes": event["attributes"]}]
    assert logs.asked[0]["logGroupName"] == "/agent/verdicts"


def test_verdicts_need_a_named_log_group() -> None:
    with pytest.raises(ValueError, match="verdict_log_group"):
        CloudWatch(client=_Logs([])).verdict_rows(0, 1)
