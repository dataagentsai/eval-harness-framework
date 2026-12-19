# ruff: noqa: E501, UP031  (a run script: long lines of exporter calls read best whole)
"""The insights, end to end through ingestion: send each test case through Azure's own
OpenTelemetry exporter, wait for it to land in App Insights, run the insight's KQL on the
stored data and compare with the reference.

    .venv/bin/python scripts/insights_ingest_run.py --resource-group rg --app appi --workspace <customerId>

What it adds to `insights_end_to_end.py`: that script feeds the cases to the query engine as
inline tables, so it never tests how the exporter stores an attribute (types, names, where
events go). This one does. Each case runs as its own agent (`claims~rXXXXcNNN`, conversations
and sessions tagged the same way), so cases cannot mix; time is shifted so a case's `now` is the
moment of sending, and the KQL's `ago()` is pinned to that moment.

Skipped, and said so: insights whose answer is calendar-bound (days, months: shifting time
changes the days; the other script covers them) and insights whose rows do not name the agent
(they cannot be told apart from other cases' rows). Telemetry is content-free test data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import insights_end_to_end as e2e  # noqa: E402
from opentelemetry.sdk.trace.id_generator import IdGenerator  # noqa: E402

from evalharness import insights  # noqa: E402
from evalharness.insights.base import Case, Insight  # noqa: E402
from evalharness.metrics import GENAI  # noqa: E402
from evalharness.report import Verdict  # noqa: E402
from evalharness.traces import Span  # noqa: E402

MAX_AGE_H = 46
EVENT = "gen_ai.evaluation.result"
TAGGED_KEYS = (GENAI.agent, GENAI.conversation, "session.id")


def _h(text: str, bits: int) -> int:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[: bits // 8], "big") or 1


def tag_of(run: str, n: int) -> str:
    return f"~r{run}c{n:03d}"


def retag(case: Case, tag: str) -> tuple[Case, dict[str, str]]:
    """The case with every agent, conversation and session name carrying `tag`, and what
    each was before."""
    seen: dict[str, str] = {}

    def name(v: str) -> str:
        if v and v not in seen:
            seen[v] = v + tag
        return seen.get(v, v)

    spans = []
    for s in case.spans:
        a = {k: (name(str(v)) if k in TAGGED_KEYS else v) for k, v in s.attributes.items()}
        spans.append(
            Span(
                tag + s.trace_id,
                tag + s.span_id,
                s.name,
                s.start,
                s.end,
                a,
                (tag + s.parent_id) if s.parent_id else "",
                s.error,
                s.status_message,
            )
        )
    verdicts = [
        Verdict(
            **{
                **v.__dict__,
                "agent": name(v.agent),
                "session": name(v.session),
                "trace": (tag + v.trace) if v.trace else "",
            }
        )
        for v in case.verdicts
    ]
    expect = {tuple(seen.get(p, p) for p in k): dict(vals) for k, vals in case.expect.items()}
    return Case(case.name, tuple(spans), tuple(verdicts), case.now, expect), seen


def isolatable(ins: Insight) -> str:
    """Empty when the insight can run here, otherwise why not."""
    if re.search(r"startofday|startofmonth|format_datetime|startofweek", ins.kql):
        return "calendar-bound"
    for c in ins.cases:
        for key in c.expect:
            if not any(
                p in ("claims", "other", "conv-incident") or "~" in p or p.startswith("conv")
                for p in key
            ):
                return "rows do not name the agent or conversation"
    return ""


def oldest_h(case: Case) -> float:
    ts = [s.start for s in case.spans] + [v.at for v in case.verdicts]
    return (case.now - min(ts)) / 3600 if ts else 0.0


def connection(group: str, app: str) -> str:
    p = subprocess.run(
        [
            "az",
            "monitor",
            "app-insights",
            "component",
            "show",
            "-g",
            group,
            "-a",
            app,
            "--query",
            "connectionString",
            "-o",
            "tsv",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return p.stdout.strip()


class Ids(IdGenerator):
    """An id generator that hands out the ids we choose, so parents and children link as in the case."""

    trace_id = 1
    span_id = 1

    def generate_span_id(self) -> int:
        return self.span_id

    def generate_trace_id(self) -> int:
        return self.trace_id


def send(conn: str, run: str, cases: list[tuple[Insight, Case, str]], t0: float) -> int:
    from azure.monitor.opentelemetry.exporter import (
        AzureMonitorLogExporter,
        AzureMonitorTraceExporter,
    )
    from opentelemetry import trace
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

    ids = Ids()
    tp = TracerProvider(
        resource=Resource.create({"service.name": "evalharness-e2e"}), id_generator=ids
    )
    tp.add_span_processor(BatchSpanProcessor(AzureMonitorTraceExporter(connection_string=conn)))
    tracer = tp.get_tracer("insights-ingest")
    lp = LoggerProvider(resource=Resource.create({"service.name": "evalharness-e2e"}))
    lp.add_log_record_processor(
        BatchLogRecordProcessor(AzureMonitorLogExporter(connection_string=conn))
    )
    logger = lp.get_logger("evalharness")
    sent = 0
    for _, case, _ in cases:
        shift = t0 - case.now
        for s in case.spans:
            attrs = {
                k: (json.dumps(v) if isinstance(v, (list, tuple)) else v)
                for k, v in s.attributes.items()
            }
            attrs["evalharness.run"] = run
            if s.name == EVENT:
                logger.emit(
                    event_name=EVENT,
                    attributes=attrs,
                    timestamp=int((s.start + shift) * 1e9),
                    body=EVENT,
                )
                sent += 1
                continue
            ids.trace_id, ids.span_id = _h(s.trace_id, 128), _h(s.span_id, 64)
            parent = None
            if s.parent_id:
                parent = trace.set_span_in_context(
                    trace.NonRecordingSpan(
                        SpanContext(ids.trace_id, _h(s.parent_id, 64), True, TraceFlags(1))
                    )
                )
            kind = (
                SpanKind.SERVER
                if str(attrs.get("gen_ai.operation.name")) == "invoke_agent"
                else SpanKind.CLIENT
            )
            span = tracer.start_span(
                s.name,
                context=parent,
                kind=kind,
                attributes=attrs,
                start_time=int((s.start + shift) * 1e9),
            )
            if s.error:
                span.set_status(Status(StatusCode.ERROR, s.status_message or "failed"))
            span.end(end_time=int((s.end + shift) * 1e9))
            sent += 1
        for v in case.verdicts:
            a = {
                "gen_ai.evaluation.name": v.rule,
                "gen_ai.evaluation.score.label": v.label,
                "evalharness.schema": "1",
                "evalharness.check": v.check,
                "evalharness.session.id": v.session,
                "evalharness.trace": v.trace,
                "evalharness.agent": v.agent,
                "evalharness.finding_kinds": ",".join(v.finding_kinds),
                "evalharness.requirements": ",".join(v.requirements),
                "evalharness.obligations": ",".join(v.obligations),
                "evalharness.run": run,
            }
            if v.synthetic:
                a["evalharness.synthetic"] = True
            logger.emit(
                event_name=EVENT, attributes=a, timestamp=int((v.at + shift) * 1e9), body=EVENT
            )
            sent += 1
    tp.force_flush()
    lp.force_flush()
    tp.shutdown()
    lp.shutdown()
    return sent


def landed(client: Any, ws: str, run: str) -> int:
    q = (
        "let a = union AppRequests, AppDependencies | where Properties['evalharness.run'] == '%s' | count;"
        "let b = AppTraces | where Properties['evalharness.run'] == '%s' | count;"
        "union a, b | summarize n = sum(Count)" % (run, run)
    )
    return int(e2e.run(client, ws, q)[0]["n"] or 0)


def pin_query(ins: Insight, case: Case, seen: dict[str, str], t0: float, tag: str) -> str:
    moment = datetime.fromtimestamp(t0, UTC)
    pin = f'datetime("{moment.strftime("%Y-%m-%dT%H:%M:%S")}Z")'
    q = ins.kql.replace("{Conversation}", "conv-incident" + tag).replace(
        "{IncidentTime}", moment.isoformat()
    )
    q = re.sub(r"ago\(([^()]+)\)", rf"({pin} - \1)", q)
    return q.replace("now()", pin)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--resource-group", required=True)
    ap.add_argument("--app", required=True)
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--only", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--wait-minutes", type=int, default=12)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    run = uuid.uuid4().hex[:6]
    only = set(filter(None, args.only.split(",")))
    plan: list[tuple[Insight, Case, str]] = []
    skipped: dict[str, str] = {}
    n = 0
    for ins in insights.all_insights():
        if only and ins.id not in only:
            continue
        if why := isolatable(ins):
            skipped[ins.id] = why
            continue
        for case in ins.cases:
            if oldest_h(case) > MAX_AGE_H:
                skipped[f"{ins.id}: {case.name}"] = f"data older than {MAX_AGE_H} hours"
                continue
            n += 1
            tag = tag_of(run, n)
            plan.append((ins, *retag(case, tag)[:1], tag))
    spans = sum(len(c.spans) + len(c.verdicts) for _, c, _ in plan)
    print(
        f"{len(plan)} cases of {len({i.id for i, _, _ in plan})} insights; {spans} items to send; skipped {len(skipped)}"
    )
    for k, v in skipped.items():
        print("  skip", k, "-", v)
    if args.dry_run:
        return
    t0 = time.time()
    conn = connection(args.resource_group, args.app)
    sent = send(conn, run, plan, t0)
    print(
        f"sent {sent} items at {datetime.fromtimestamp(t0, UTC):%H:%M:%S}Z, run {run}; waiting for them to land"
    )
    from azure.identity import AzureCliCredential
    from azure.monitor.query import LogsQueryClient

    client = LogsQueryClient(AzureCliCredential())
    deadline = time.time() + args.wait_minutes * 60
    seen_n = 0
    while time.time() < deadline:
        time.sleep(30)
        seen_n = landed(client, args.workspace, run)
        print(f"  landed {seen_n} of {sent}")
        if seen_n >= sent:
            break
    results = []
    for ins, case, tag in plan:
        orig = next(c for c in ins.cases if c.name == case.name)
        _, seen = retag(orig, tag)
        try:
            rows = e2e.run(client, args.workspace, pin_query(ins, case, seen, t0, tag))
            rows = [r for r in rows if any(isinstance(v, str) and tag in v for v in r.values())]
            why = e2e.judge(case, rows)
        except Exception as exc:  # noqa: BLE001
            why = f"query failed: {str(exc)[:300]}"
        results.append({"insight": ins.id, "case": case.name, "ok": not why, "why": why})
        print(
            ("ok   " if not why else "FAIL ")
            + f"{ins.id}: {case.name}"
            + (f"\n     {why[:420]}" if why else "")
        )
    bad = [r for r in results if not r["ok"]]
    print(
        f"\n{len(results) - len(bad)} of {len(results)} cases agree with the reference after real ingestion ({seen_n} of {sent} items landed)"
    )
    if args.out:
        Path(args.out).write_text(
            json.dumps({"run": run, "skipped": skipped, "results": results}, indent=1)
        )
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
