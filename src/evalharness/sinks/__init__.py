"""Result sinks: where verdicts go, in the team's own tools. One module per kind.

The port is one method: `record(result, rule=..., request=...)`. A sink never
decides anything; it writes what a check found where the team already looks.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from evalharness.core import EvalRequest, EvalResult


@runtime_checkable
class ResultSink(Protocol):
    @property
    def name(self) -> str: ...

    def record(
        self, result: EvalResult, *, rule: Any = None, request: EvalRequest | None = None
    ) -> None: ...


class FanOut:
    """Writes each verdict to several sinks from one call: the event on the
    trace and the counter (T33). A sink that breaks doesn't stop the others;
    the first error is raised after all have been tried."""

    name = "fan_out"

    def __init__(self, *sinks: ResultSink) -> None:
        self.sinks = sinks

    def record(
        self,
        result: EvalResult,
        *,
        rule: Any = None,
        request: EvalRequest | None = None,
        **more: Any,
    ) -> None:
        errors: list[Exception] = []
        for sink in self.sinks:
            try:
                sink.record(result, rule=rule, request=request, **more)
            except Exception as e:  # noqa: BLE001 (a broken sink must not hide the others)
                errors.append(e)
        if errors:
            raise errors[0]
