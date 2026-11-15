"""Verdicts as a counter, and both forms from one call (T33)."""

from __future__ import annotations

from typing import Any

import pytest

from evalharness import EvalRequest, EvalResult, Meta, Session, Step
from evalharness.sinks import FanOut, ResultSink

pytest.importorskip("opentelemetry.sdk")

from opentelemetry.sdk.metrics import MeterProvider  # noqa: E402
from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # noqa: E402

from evalharness.sinks.otel_counters import COUNTER, OtelCounters, labels  # noqa: E402
from evalharness.sinks.otel_events import attributes  # noqa: E402


def verdict(v: str, reason: str = "0 of 1 held", name: str = "refund_limit") -> EvalResult:
    return EvalResult(v, None, None, None, reason, name, "1", "ours")  # type: ignore[arg-type]


class Rule:
    kind = "argument_limit"


SESSION = Session("conv-9", (Step("user", text="hi"),))
REQUEST = EvalRequest(session=SESSION, meta=Meta(agent="fnol"))


@pytest.mark.parametrize(
    ("result", "kwargs", "expected"),
    [
        (
            verdict("fail"),
            {},
            {
                "evalharness.rule": "refund_limit",
                "evalharness.verdict": "fail",
                "evalharness.synthetic": False,
            },
        ),
        # nothing to check is kept apart from a pass, as on the event
        (verdict("pass", "nothing to check"), {}, {"evalharness.verdict": "not_applicable"}),
        (verdict("skip", "could not judge: no content"), {}, {"evalharness.verdict": "skip"}),
        (
            verdict("pass"),
            {"rule": Rule(), "request": REQUEST},
            {"evalharness.check": "argument_limit", "evalharness.agent": "fnol"},
        ),
        (
            verdict("pass"),
            {"agent": "clothing", "synthetic": True, "request": REQUEST},
            {"evalharness.agent": "clothing", "evalharness.synthetic": True},
        ),
    ],
)
def test_labels_are_few_and_never_name_a_conversation(
    result: EvalResult, kwargs: dict[str, Any], expected: dict[str, Any]
) -> None:
    got = labels(result, **kwargs)
    assert {k: got.get(k) for k in expected} == expected
    assert "conv-9" not in str(got)
    assert not any("session" in k or "trace" in k for k in got)


def points(reader: InMemoryMetricReader) -> dict[tuple[str, str], int]:
    data = reader.get_metrics_data()
    out: dict[tuple[str, str], int] = {}
    for rm in data.resource_metrics if data else []:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                assert m.name == COUNTER
                for p in m.data.data_points:
                    key = (p.attributes["evalharness.rule"], p.attributes["evalharness.verdict"])
                    out[key] = int(p.value)
    return out


def test_the_counter_adds_up_per_rule_and_verdict() -> None:
    reader = InMemoryMetricReader()
    sink = OtelCounters(meter_provider=MeterProvider(metric_readers=[reader]), agent="fnol")
    assert isinstance(sink, ResultSink)
    for v in ("fail", "fail", "pass"):
        sink.record(verdict(v))
    sink.record(verdict("pass", name="pii"))
    assert points(reader) == {
        ("refund_limit", "fail"): 2,
        ("refund_limit", "pass"): 1,
        ("pii", "pass"): 1,
    }


class Memory:
    name = "memory"

    def __init__(self, broken: bool = False) -> None:
        self.seen: list[str] = []
        self.broken = broken

    def record(self, result: EvalResult, **_: Any) -> None:
        if self.broken:
            raise RuntimeError("store is down")
        self.seen.append(result.verdict)


@pytest.mark.parametrize(
    ("broken", "raises"),
    [((False, False), False), ((True, False), True), ((False, True), True)],
)
def test_one_call_reaches_every_sink_even_when_one_breaks(
    broken: tuple[bool, bool], raises: bool
) -> None:
    sinks = [Memory(b) for b in broken]
    both = FanOut(*sinks)
    if raises:
        with pytest.raises(RuntimeError, match="store is down"):
            both.record(verdict("fail"))
    else:
        both.record(verdict("fail"))
    assert [s.seen for s in sinks] == [[] if b else ["fail"] for b in broken]


@pytest.mark.parametrize(("share", "expected"), [(None, None), (0.1, 0.1)])
def test_a_sampled_check_says_what_share_it_looked_at(
    share: float | None, expected: float | None
) -> None:
    assert attributes(verdict("pass"), share=share).get("evalharness.sample_share") == expected
