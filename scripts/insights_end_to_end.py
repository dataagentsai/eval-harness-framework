"""Every insight's KQL, run on its own test cases by App Insights' query engine,
and compared with the plain-Python reference.

    .venv/bin/python scripts/insights_end_to_end.py --workspace <customerId> [--only id,id]

How: each case's spans and verdicts become inline `datatable`s standing in for
`AppRequests`, `AppDependencies` and `AppTraces`; time is pinned to the case's own
moment (`ago(X)` becomes `now - X`); then the insight's own KQL runs unchanged on
the workspace's engine. This tests the query's logic exactly, and every case is
isolated from every other. It does not test ingestion (how the exporter stores
attributes); `scripts/insights_on_app_insights.py` does that for the metrics.

A case passes when the rows returned are the rows expected: the same number, each
expected key's parts found among a row's text columns, and, for a query, the
numbers the case names equal to the same-named columns.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from evalharness import insights  # noqa: E402
from evalharness.insights.base import Case, Insight  # noqa: E402
from evalharness.report import Verdict  # noqa: E402
from evalharness.traces import Span  # noqa: E402

COLUMNS = (
    "TimeGenerated:datetime, Name:string, Success:bool, DurationMs:real, Properties:dynamic, "
    "OperationId:string, Id:string, ParentId:string, AppRoleName:string, SessionId:string, "
    "AppVersion:string, ItemCount:int, Message:string"
)
CONVERSATION = "conv-incident"


def stamp(case: Case, t: float) -> str:
    """A case time (seconds since the epoch) as a KQL datetime literal. Cases keep their
    own clock, so calendar days and months fall where the reference puts them."""
    when = datetime.fromtimestamp(t, UTC)
    return f'datetime("{when.strftime("%Y-%m-%dT%H:%M:%S.%f")}0Z")'


def props(attributes: dict[str, Any]) -> str:
    """Attributes as App Insights keeps them: every value a string, a list as JSON."""
    keep = {
        k: json.dumps(v) if isinstance(v, (list, tuple)) else str(v) for k, v in attributes.items()
    }
    return "dynamic(" + json.dumps(keep) + ")"


def span_row(case: Case, s: Span) -> str:
    a = s.attributes
    return (
        f"{stamp(case, s.start)}, {json.dumps(s.name)}, {str(not s.error).lower()}, "
        f"{(s.end - s.start) * 1000.0!r}, {props(dict(a))}, {json.dumps(s.trace_id)}, "
        f"{json.dumps(s.span_id)}, {json.dumps(s.parent_id)}, "
        f"{json.dumps(str(a.get('service.name', '')))}, "
        f"{json.dumps(str(a.get('session.id', '')))}, "
        f'{json.dumps(str(a.get("service.version", "")))}, 1, ""'
    )


def verdict_row(case: Case, v: Verdict) -> str:
    p = {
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
    }
    if v.synthetic:
        p["evalharness.synthetic"] = "True"
    return (
        f'{stamp(case, v.at)}, "gen_ai.evaluation.result", true, 0.0, {props(p)}, '
        f'{json.dumps(v.trace)}, "", "", {json.dumps(v.agent)}, {json.dumps(v.session)}, "", 1, '
        '"gen_ai.evaluation.result"'
    )


def table(name: str, rows: list[str]) -> str:
    body = ",\n".join(rows)
    return (
        f"let {name} = datatable({COLUMNS})[\n{body}\n];\n"
        if rows
        else (f"let {name} = datatable({COLUMNS})[];\n")
    )


def pinned(insight: Insight, case: Case) -> str:
    moment = datetime.fromtimestamp(case.now, UTC)
    pin = f'datetime("{moment.strftime("%Y-%m-%dT%H:%M:%S")}Z")'
    q = insight.kql.replace("{Conversation}", CONVERSATION).replace(
        "{IncidentTime}", moment.isoformat()
    )
    q = re.sub(r"ago\(([^()]+)\)", rf"({pin} - \1)", q)
    q = q.replace("now()", pin)
    events = [s for s in case.spans if s.name == "gen_ai.evaluation.result"]
    steps = [span_row(case, s) for s in case.spans if s not in events]
    traces = [verdict_row(case, v) for v in case.verdicts] + [span_row(case, s) for s in events]
    return (
        table("AppRequests", steps)
        + table("AppDependencies", [])
        + table("AppTraces", traces)
        + table("AppEvents", [])
        + q
    )


def run(client: Any, workspace: str, query: str) -> list[dict[str, Any]]:
    from azure.monitor.query import LogsQueryStatus

    r = client.query_workspace(workspace, query, timespan=timedelta(days=30))
    if r.status != LogsQueryStatus.SUCCESS:
        raise RuntimeError(str(getattr(r, "partial_error", r)))
    t = r.tables[0]
    names = [c if isinstance(c, str) else c.name for c in t.columns]
    return [dict(zip(names, row, strict=True)) for row in t.rows]


def matches(row: dict[str, Any], key: tuple[str, ...], values: dict[str, float]) -> bool:
    text = {str(v) for v in row.values() if isinstance(v, str)}
    text |= {str(v) for v in row.values() if v is not None}
    if not all(part in text for part in key):
        return False
    for name, want in values.items():
        got = row.get(name)
        if got is None or abs(float(got) - float(want)) > 1e-6 + 1e-3 * abs(want):
            return False
    return True


def judge(case: Case, rows: list[dict[str, Any]]) -> str:
    """Empty when the rows are the expected ones, otherwise what differs."""
    if len(rows) != len(case.expect):
        return f"expected {len(case.expect)} rows, got {len(rows)}: {rows[:3]}"
    left = list(rows)
    for key, values in case.expect.items():
        hit = next((r for r in left if matches(r, key, dict(values))), None)
        if hit is None:
            return f"no row for {key} {dict(values)}; rows: {rows[:3]}"
        left.remove(hit)
    return ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    from azure.identity import AzureCliCredential
    from azure.monitor.query import LogsQueryClient

    client = LogsQueryClient(AzureCliCredential())
    only = set(filter(None, args.only.split(",")))
    results = []
    for ins in insights.all_insights():
        if only and ins.id not in only:
            continue
        for case in ins.cases:
            try:
                why = judge(case, run(client, args.workspace, pinned(ins, case)))
            except Exception as exc:  # noqa: BLE001 — a failed run is a result, not a crash
                why = f"query failed: {str(exc)[:300]}"
            results.append({"insight": ins.id, "case": case.name, "ok": not why, "why": why})
            print(
                ("ok   " if not why else "FAIL ")
                + f"{ins.id}: {case.name}"
                + (f"\n     {why}" if why else "")
            )
    bad = [r for r in results if not r["ok"]]
    print(f"\n{len(results) - len(bad)} of {len(results)} cases agree with the reference")
    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=1))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
