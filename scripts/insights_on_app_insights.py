"""The insights pack's KQL, run live: same answers as the reference, every query runs.

    .venv/bin/python scripts/insights_on_app_insights.py send \\
        --connection-string "$APPLICATIONINSIGHTS_CONNECTION_STRING" \
        --out docs/runs/insights-sent.json
    # wait a few minutes for ingestion, then:
    .venv/bin/python scripts/insights_on_app_insights.py check \\
        --workspace <customerId> --sent docs/runs/insights-sent.json \
        --out docs/runs/insights-check.json

`send` writes known GenAI spans (turns, model calls, tool calls for three
agents, some failed) and verdict events (four rules, every label, a few
synthetic, four days of one rule's verdicts sliding) through Azure Monitor's
own OpenTelemetry exporter, and saves exactly what it sent.

`check` then asks App Insights:

1. every total metric and every score, over the sent window, compared with
   the plain-Python answer over the saved records;
2. every alert rule's KQL, pinned to the send time, compared with
   `alerting.fires` on the same records;
3. every query of the workbook, with its parameters filled in, which must run.

Content-free: no prompt or reply text is sent; ids are made up.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from evalharness import alerting, boards, metrics, scores
from evalharness.metrics import MODEL, TOOL, TURN, Call
from evalharness.report import Verdict

AGENTS = ("claims", "refunds", "orders")


def records(now: float) -> tuple[list[Call], list[Verdict]]:
    """The calls and verdicts to send: fixed, so the expected answers are fixed."""
    calls: list[Call] = []
    for n in range(60):
        agent = AGENTS[n % 3]
        at = now - 600 + n * 9  # the last ten minutes
        conv, trace = f"conv-{n:03d}", f"{n:032x}"
        failed_turn = (agent == "refunds" and n % 4 == 1) or (agent == "claims" and n == 30)
        calls.append(Call(TURN, agent, "", "", failed_turn, 1.0 + (n % 7) * 2.5, at, conv, trace))
        model = "gpt-oss-120b" if n % 2 else "gpt-oss-20b"
        calls.append(
            Call(MODEL, agent, model, "", n % 13 == 0, 0.4 + (n % 5) * 0.3, at + 0.1, conv, trace)
        )
        tool = ("get_order", "issue_refund", "hand_over")[n % 3]
        failed_tool = tool == "issue_refund" and n % 2 == 0
        calls.append(
            Call(TOOL, agent, "", tool, failed_tool, 0.05 + (n % 4) * 0.2, at + 0.6, conv, trace)
        )
    verdicts: list[Verdict] = []
    labels = ("pass", "pass", "pass", "fail", "skip", "not_applicable", "pass", "error")
    for n in range(80):
        rule = ("escalation", "promises", "limits", "facts")[n % 4]
        label = labels[(n * 3 + len(rule)) % len(labels)]
        verdicts.append(
            Verdict(
                now - 3000 + n * 30,
                rule,
                "decision_vs_should",
                label,
                f"conv-{n % 60:03d}",
                agent=AGENTS[n % 3],
                synthetic=n % 10 == 9,
            )
        )
    # four calendar days of one rule sliding: fails 1, 2, 3, 4 of 10 judged
    today = (now // 86400) * 86400
    for day in range(4):
        start = today - (3 - day) * 86400
        for k in range(10):
            at = start + 3600 + k * 60 if day < 3 else min(start + 60 + k * 60, now - 120)
            verdicts.append(
                Verdict(
                    at,
                    "sliding",
                    "consistency",
                    "fail" if k <= day else "pass",
                    f"slide-{day}-{k}",
                    agent="claims",
                )
            )
    return calls, verdicts


# ------------------------------------------------------------- send


def send(connection: str, out: Path) -> None:
    from azure.monitor.opentelemetry.exporter import (
        AzureMonitorLogExporter,
        AzureMonitorTraceExporter,
    )
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.trace import SpanKind, Status, StatusCode

    now = time.time()
    calls, verdicts = records(now)
    providers = {}
    for agent in AGENTS:
        tp = TracerProvider(resource=Resource.create({"service.name": agent}))
        tp.add_span_processor(
            BatchSpanProcessor(AzureMonitorTraceExporter(connection_string=connection))
        )
        providers[agent] = tp
    op = {TURN: "invoke_agent", MODEL: "chat", TOOL: "execute_tool"}
    for c in calls:
        tracer = providers[c.agent].get_tracer("insights-check")
        attrs: dict[str, Any] = {
            "gen_ai.operation.name": op[c.kind],
            "gen_ai.agent.name": c.agent,
            "gen_ai.conversation.id": c.conversation,
        }
        if c.model:
            attrs["gen_ai.request.model"] = c.model
        if c.tool:
            attrs["gen_ai.tool.name"] = c.tool
        span = tracer.start_span(
            f"{op[c.kind]} {c.tool or c.model or c.agent}",
            kind=SpanKind.SERVER if c.kind == TURN else SpanKind.CLIENT,
            attributes=attrs,
            start_time=int(c.start * 1e9),
        )
        if c.failed:
            span.set_status(Status(StatusCode.ERROR, "failed"))
            span.set_attribute("error.type", "_OTHER")
        span.end(end_time=int((c.start + c.seconds) * 1e9))
    lp = LoggerProvider(resource=Resource.create({"service.name": "evalharness"}))
    lp.add_log_record_processor(
        BatchLogRecordProcessor(AzureMonitorLogExporter(connection_string=connection))
    )
    logger = lp.get_logger("evalharness")
    for v in verdicts:
        a: dict[str, Any] = {
            "gen_ai.evaluation.name": v.rule,
            "gen_ai.evaluation.score.label": v.label,
            "evalharness.schema": "1",
            "evalharness.check": v.check,
            "evalharness.session.id": v.session,
            "evalharness.agent": v.agent,
        }
        if v.synthetic:
            a["evalharness.synthetic"] = True
        logger.emit(
            event_name="gen_ai.evaluation.result",
            attributes=a,
            timestamp=int(v.at * 1e9),
            body="gen_ai.evaluation.result",
        )
    for tp in providers.values():
        tp.force_flush()
        tp.shutdown()
    lp.force_flush()
    lp.shutdown()
    out.write_text(
        json.dumps(
            {
                "sent_at": now,
                "calls": [c.__dict__ for c in calls],
                "verdicts": [
                    {**v.__dict__, "requirements": [], "finding_kinds": [], "obligations": []}
                    for v in verdicts
                ],
            },
            indent=1,
        )
    )
    print(f"sent {len(calls)} spans and {len(verdicts)} verdicts at {iso(now)} -> {out}")


# ------------------------------------------------------------- check


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def run(client: Any, workspace: str, query: str) -> list[dict[str, Any]]:
    from azure.monitor.query import LogsQueryStatus

    r = client.query_workspace(workspace, query, timespan=timedelta(days=6))
    if r.status != LogsQueryStatus.SUCCESS:
        raise RuntimeError(str(getattr(r, "partial_error", r)))
    t = r.tables[0]
    names = [c if isinstance(c, str) else c.name for c in t.columns]
    return [dict(zip(names, row, strict=True)) for row in t.rows]


def close(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-6 + 1e-6 * abs(b)


def check(workspace: str, sent: Path, out: Path) -> None:
    from azure.identity import DefaultAzureCredential
    from azure.monitor.query import LogsQueryClient

    data = json.loads(sent.read_text())
    now = data["sent_at"]
    calls = [Call(**c) for c in data["calls"]]
    sent_verdicts = [
        Verdict(**{**v, "requirements": (), "finding_kinds": (), "obligations": ()})
        for v in data["verdicts"]
    ]
    # App Insights drops telemetry stamped more than 48 hours before it arrives.
    verdicts = [v for v in sent_verdicts if v.at > now - 172_800]
    client = LogsQueryClient(DefaultAzureCredential())
    window = f"between (datetime({iso(now - 3700)}) .. datetime({iso(now + 600)}))"
    recent_calls = [c for c in calls if c.start > now - 3700]
    recent_verdicts = [v for v in verdicts if v.at > now - 3700]
    report: dict[str, Any] = {
        "sent_at": iso(now),
        "checked_at": iso(time.time()),
        "same_answer": [],
        "alerts": [],
        "workbook": [],
    }

    # 1. metrics and scores: the same numbers as the reference
    defs: list[tuple[str, Any, str, dict[tuple[str, ...], dict[str, float]]]] = []
    for m in metrics.METRICS:
        if m.total:
            defs.append(
                (
                    m.id,
                    m.by,
                    metrics.kql(m, metrics.GENAI, when=window),
                    metrics.answer(m, recent_calls),
                )
            )
    for s in scores.SCORES:
        defs.append((s.id, s.by, scores.kql(s, when=window), scores.answer(s, recent_verdicts)))
    for name, by, q, expected in defs:
        rows = run(client, workspace, q)
        got = {
            tuple(str(r["step" if d == "kind" else d]) for d in by): {
                k: float(v) for k, v in r.items() if k not in (*by, "step")
            }
            for r in rows
        }
        within = _neighbours(name, by, recent_calls)
        same = got.keys() == expected.keys() and all(
            close(got[k][n], expected[k][n])
            or (k in within and within[k][n][0] - 1e-9 <= got[k][n] <= within[k][n][1] + 1e-9)
            for k in expected
            for n in expected[k]
        )
        report["same_answer"].append(
            {
                "id": name,
                "same": same,
                "groups": len(expected),
                **({} if same else {"got": repr(got), "expected": repr(expected)}),
            }
        )
        print(f"{'same' if same else 'DIFFERENT':9} {name}")

    # 2. alerts, pinned to the send time: what fires is what the reference says
    pin = f"datetime({iso(now)})"
    for rule in alerting.RULES:
        q = re.sub(r"ago\((\w+)\)", rf"({pin} - \1)", alerting.kql(rule))
        rows = run(client, workspace, q)
        keys = {"rule"} if rule.is_score else set(metrics.BY_ID[rule.metric].by)
        fired = (
            {tuple(str(r[k]) for k in sorted(keys) if k in r) for r in rows}
            if rule.kind != alerting.SILENT
            else ({()} if rows else set())
        )
        if rule.kind == alerting.SILENT:
            fired = {()} if rows else set()
        expected = alerting.fires(rule, calls, verdicts, now)
        same = fired == expected
        report["alerts"].append(
            {
                "id": rule.id,
                "same": same,
                "fired": sorted(map(list, fired)),
                "expected": sorted(map(list, expected)),
            }
        )
        print(f"{'same' if same else 'DIFFERENT':9} alert {rule.id}: fired {sorted(fired)}")

    # 2b. the three-day slide in full: App Insights won't take four days of
    # back-dated telemetry, so the rule's own KQL runs on the sent verdicts as
    # an inline table, in the same engine.
    rose = alerting.BY_ID["rule_sliding"]
    rows_ = ", ".join(
        f"datetime({iso(v.at)}), dynamic({json.dumps(_props(v))})" for v in sent_verdicts
    )
    table = f"let AppTraces = datatable(TimeGenerated: datetime, Properties: dynamic) [{rows_}];\n"
    q = table + re.sub(r"ago\((\w+)\)", rf"({pin} - \1)", alerting.kql(rose))
    rows = run(client, workspace, q)
    fired = {(str(r["rule"]),) for r in rows}
    expected = alerting.fires(rose, calls, sent_verdicts, now)
    report["alerts"].append(
        {
            "id": "rule_sliding (all four days, inline table)",
            "same": fired == expected,
            "fired": sorted(map(list, fired)),
            "expected": sorted(map(list, expected)),
        }
    )
    print(
        f"{'same' if fired == expected else 'DIFFERENT':9} alert rule_sliding, four days inline: "
        f"fired {sorted(fired)}"
    )

    # 3. every workbook query runs, with its parameters filled in
    for title, q in boards.queries():
        filled = (
            q.replace("{TimeRange:grain}", "5m")
            .replace("{TimeRange}", window)
            .replace("{Agent}", "*")
        )
        try:
            n = len(run(client, workspace, filled))
            report["workbook"].append({"panel": title, "ran": True, "rows": n})
            print(f"ran       {title}: {n} rows")
        except Exception as e:  # noqa: BLE001  (record every failure, keep going)
            report["workbook"].append({"panel": title, "ran": False, "error": str(e)[:500]})
            print(f"FAILED    {title}: {str(e)[:200]}")
    out.write_text(json.dumps(report, indent=1))
    ok = sum(x["same"] for x in report["same_answer"]), len(report["same_answer"])
    al = sum(x["same"] for x in report["alerts"]), len(report["alerts"])
    wb = sum(x["ran"] for x in report["workbook"]), len(report["workbook"])
    print(
        f"same answer {ok[0]}/{ok[1]}; alerts {al[0]}/{al[1]}; workbook queries ran {wb[0]}/{wb[1]}"
    )


def _neighbours(name: str, by: Any, calls: list[Call]) -> dict[Any, dict[str, tuple[float, float]]]:
    """For a percentile metric: the two sample values each exact percentile
    lies between. KQL's `percentile()` returns a sample value near the rank
    (an estimate, not interpolated), so any value in that range is right."""
    m = metrics.BY_ID.get(name)
    if m is None or m.measure != metrics.QUANTILES:
        return {}
    groups: dict[Any, list[float]] = {}
    for c in calls:
        if c.kind in m.kinds:
            groups.setdefault(tuple(str(getattr(c, d)) for d in by), []).append(c.seconds)
    out: dict[Any, dict[str, tuple[float, float]]] = {}
    for k, xs in groups.items():
        xs.sort()
        out[k] = {}
        for q_name, q in metrics.QS:
            pos = (len(xs) - 1) * q
            out[k][q_name] = (xs[int(pos)], xs[min(int(pos) + 1, len(xs) - 1)])
    return out


def _props(v: Verdict) -> dict[str, Any]:
    p: dict[str, Any] = {
        "gen_ai.evaluation.name": v.rule,
        "gen_ai.evaluation.score.label": v.label,
        "evalharness.check": v.check,
        "evalharness.agent": v.agent,
    }
    if v.synthetic:
        p["evalharness.synthetic"] = "True"
    return p


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send")
    s.add_argument("--connection-string", required=True)
    s.add_argument("--out", type=Path, required=True)
    c = sub.add_parser("check")
    c.add_argument("--workspace", required=True)
    c.add_argument("--sent", type=Path, required=True)
    c.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    if a.cmd == "send":
        send(a.connection_string, a.out)
    else:
        check(a.workspace, a.sent, a.out)


if __name__ == "__main__":
    main()
