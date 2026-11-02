"""CloudWatch as a trace source: the spans an agent sends to X-Ray on AWS.

With Transaction Search on, X-Ray keeps every span in the `aws/spans` log group
as one OpenTelemetry JSON record: `traceId`, `spanId`, `parentSpanId`, `name`,
`startTimeUnixNano`, `endTimeUnixNano`, `attributes`, `status`. The agent sends
them as plain OTLP through the ADOT collector sidecar (agent harness on AWS,
L11); this module reads them back with one Logs Insights query and yields
`Span`s, the shape every trace source yields, so nothing downstream knows the
spans came from AWS. AgentCore's own evaluation guide reads the same log group
the same way (`filter attributes.session.id = …`).

Three parts, like App Insights': `query` builds the Logs Insights query, `call`
runs it (the only part that imports boto3), `spans_of` turns records into spans.

Only spans whose name starts with one of `prefixes` are read, which keeps HTTP
spans (and whatever their URLs name) out: what isn't read can't leak.

Verdicts our sink wrote (`gen_ai.evaluation.result` events) arrive through the
same collector as OpenTelemetry log records, in whichever log group the
collector's logs exporter names (`verdict_log_group`); `verdict_rows` reads them
for the weekly report.

Requires the `aws` extra and credentials allowed `logs:StartQuery` and
`logs:GetQueryResults` on those log groups. Reads only.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any

from evalharness.traces import Span

SPANS = "aws/spans"
FIELDS = "@timestamp, @message"
"""Exactly what is read: the record itself and when it landed."""


class CloudWatch:
    name = "cloudwatch"

    def __init__(
        self,
        *,
        log_group: str = SPANS,
        verdict_log_group: str = "",
        prefixes: Sequence[str] = ("agent.", "gen_ai.", "chat ", "execute_tool ", "invoke_agent "),
        region: str | None = None,
        client: Any = None,
        poll_s: float = 1.0,
        limit: int = 10000,
    ) -> None:
        self.log_group = log_group
        self.verdict_log_group = verdict_log_group
        self.prefixes = tuple(prefixes)
        self.region = region
        self._client = client
        self.poll_s = poll_s
        self.limit = limit

    def query(self) -> str:
        """Logs Insights: the named spans, oldest first. A prefix is matched
        literally (a regular expression with its special characters escaped)."""
        names = "|".join(_literal(p) for p in self.prefixes)
        where = f" | filter name like /^({names})/" if names else ""
        return f"fields {FIELDS}{where} | sort @timestamp asc | limit {self.limit}"

    def verdict_query(self) -> str:
        return (
            f"fields {FIELDS} | filter ispresent(attributes.gen_ai.evaluation.name)"
            f" | sort @timestamp asc | limit {self.limit}"
        )

    def call(self, start: float, end: float, query: str, log_group: str) -> list[dict[str, Any]]:
        """Run one query over [start, end] and return each record's JSON."""
        if self._client is None:
            import boto3

            self._client = boto3.client("logs", region_name=self.region)
        asked = self._client.start_query(
            logGroupName=log_group, startTime=int(start), endTime=int(end), queryString=query
        )
        while True:
            answer = self._client.get_query_results(queryId=asked["queryId"])
            if answer["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
                break
            time.sleep(self.poll_s)
        if answer["status"] != "Complete":
            raise RuntimeError(f"CloudWatch Logs Insights query {answer['status'].lower()}")
        return records_of(answer["results"])

    def spans(self, start: float | None = None, end: float | None = None) -> Iterator[Span]:
        until = end if end is not None else time.time()
        since = start if start is not None else until - 30 * 86400
        yield from spans_of(self.call(since, until, self.query(), self.log_group))

    def verdict_rows(self, start: float, end: float) -> list[dict[str, Any]]:
        """The verdicts our sink wrote, as `{at, trace, attributes}`."""
        if not self.verdict_log_group:
            raise ValueError(
                "cloudwatch: name `verdict_log_group`, where the collector writes logs"
            )
        records = self.call(start, end, self.verdict_query(), self.verdict_log_group)
        return [
            {
                "at": _seconds(r.get("timeUnixNano") or r.get("observedTimeUnixNano") or 0),
                "trace": str(r.get("traceId") or ""),
                "attributes": dict(r.get("attributes") or {}),
            }
            for r in records
        ]


def records_of(results: Iterable[Iterable[Mapping[str, str]]]) -> list[dict[str, Any]]:
    """Logs Insights rows (lists of `{field, value}`) as the JSON in `@message`.
    A row whose message is not a JSON object is skipped, not guessed at."""
    out: list[dict[str, Any]] = []
    for row in results:
        message = next((f["value"] for f in row if f.get("field") == "@message"), "")
        if message.strip().startswith("{"):
            out.append(json.loads(message))
    return out


def spans_of(records: Iterable[Mapping[str, Any]]) -> Iterator[Span]:
    """OpenTelemetry JSON span records as spans. Times are nanoseconds since the
    epoch (as a number or a string, both seen in OTLP JSON)."""
    for record in records:
        status = record.get("status") or {}
        code = status.get("code")
        yield Span(
            trace_id=str(record["traceId"]),
            span_id=str(record["spanId"]),
            parent_id=str(record.get("parentSpanId") or ""),
            name=str(record["name"]),
            start=_seconds(record["startTimeUnixNano"]),
            end=_seconds(record.get("endTimeUnixNano") or record["startTimeUnixNano"]),
            attributes=dict(record.get("attributes") or {}),
            error=code in ("ERROR", "STATUS_CODE_ERROR", 2, "2"),
            status_message=str(status.get("message") or ""),
        )


def _seconds(nanos: Any) -> float:
    return int(nanos) / 1e9


def _literal(prefix: str) -> str:
    return "".join(f"\\{c}" if c in r".^$*+?()[]{}|\/" else c for c in prefix)
