"""Verdicts as an OpenTelemetry counter: `evalharness.verdicts` (T33).

The event (`otel_events`) lets you open the conversation a verdict is about.
The counter lets you ask "how many fails per rule this hour" cheaply, alert on
it every minute, and still get the right number when traces are sampled. It
goes wherever the agent's metrics go: Prometheus through the Collector (where
it appears as `evalharness_verdicts_total`), or App Insights.

Labels are few and never name a conversation: rule, verdict, check kind,
agent, and whether the conversation was a test. A session or trace id as a
label would make one series per conversation, which a number store can't hold.

`FanOut(OtelEvents(...), OtelCounters(...))` writes both from one call.
"""

from __future__ import annotations

from typing import Any

from evalharness.core import EvalRequest, EvalResult
from evalharness.sinks.otel_events import label

COUNTER = "evalharness.verdicts"


class OtelCounters:
    name = "otel_counters"

    def __init__(
        self, *, meter_provider: Any = None, synthetic: bool = False, agent: str = ""
    ) -> None:
        from opentelemetry.metrics import get_meter

        meter = get_meter("evalharness", meter_provider=meter_provider)
        self.counter = meter.create_counter(
            COUNTER, unit="{verdict}", description="Verdicts written, by rule and outcome"
        )
        self.synthetic = synthetic
        self.agent = agent

    def record(
        self,
        result: EvalResult,
        *,
        rule: Any = None,
        request: EvalRequest | None = None,
        context: Any = None,
    ) -> None:
        self.counter.add(
            1,
            labels(result, rule=rule, request=request, synthetic=self.synthetic, agent=self.agent),
        )


def labels(
    result: EvalResult,
    *,
    rule: Any = None,
    request: EvalRequest | None = None,
    synthetic: bool = False,
    agent: str = "",
) -> dict[str, Any]:
    """The counter's labels: the same names the event uses, minus anything
    that identifies one conversation."""
    a: dict[str, Any] = {
        "evalharness.rule": result.evaluator,
        "evalharness.verdict": label(result),
        "evalharness.synthetic": synthetic,
    }
    kind = getattr(rule, "kind", None)
    if kind:
        a["evalharness.check"] = str(kind)
    agent = agent or (request.meta.agent if request is not None else "")
    if agent:
        a["evalharness.agent"] = agent
    return a
