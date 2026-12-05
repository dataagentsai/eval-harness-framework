"""Run the alert rules a tool can't hold itself, and write what fires as events.

Azure log alerts look back two days at most, so "a check's score fell three
days running" can't be an Azure log alert's own query. Run this once an hour
(or daily) beside the eval worker; it reads the verdicts back, works the rule
out with `alerting.fires`, and writes one `evalharness.alert` event per group
that alerts. The Azure rule in `alerting.azure_rules` fires on that event.

    .venv/bin/python scripts/daily_rules.py --workspace <customerId> \\
        --connection-string "$APPLICATIONINSIGHTS_CONNECTION_STRING" [--dry-run]
    # or from a saved run instead of App Insights:
    .venv/bin/python scripts/daily_rules.py \
        --verdicts-file docs/runs/insights-sent-2026-12-05.json ...
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from evalharness import alerting
from evalharness.report import Verdict


def worker_rules() -> list[alerting.AlertRule]:
    return [r for r in alerting.RULES if alerting.azure_kql(r) != alerting.kql(r)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--workspace", help="Log Analytics workspace (customerId) to read verdicts from"
    )
    ap.add_argument("--verdicts-file", type=Path, help="a saved run's verdicts instead")
    ap.add_argument("--connection-string", default="")
    ap.add_argument("--now", type=float, default=None)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    rules = worker_rules()
    now = a.now or time.time()
    days = max(r.days for r in rules) + 1
    if a.verdicts_file:
        data = json.loads(a.verdicts_file.read_text())
        now = a.now or data["sent_at"]
        verdicts = [
            Verdict(**{**v, "requirements": (), "finding_kinds": (), "obligations": ()})
            for v in data["verdicts"]
        ]
    else:
        from evalharness.sources.app_insights import AppInsights

        rows = AppInsights(a.workspace).verdict_rows(now - days * 86_400 - 3600, now)
        verdicts = [Verdict.of(r["at"], r["attributes"], r["trace"]) for r in rows]
    firing = [(r, key) for r in rules for key in sorted(alerting.fires(r, [], verdicts, now))]
    for r, key in firing:
        print(f"fires: {r.id} {key}")
    print(f"{len(verdicts)} verdicts, {len(rules)} rules, {len(firing)} alerting")
    if a.dry_run or not firing:
        return
    from azure.monitor.opentelemetry.exporter import AzureMonitorLogExporter
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource

    lp = LoggerProvider(resource=Resource.create({"service.name": "evalharness"}))
    lp.add_log_record_processor(
        BatchLogRecordProcessor(AzureMonitorLogExporter(connection_string=a.connection_string))
    )
    logger = lp.get_logger("evalharness")
    for r, key in firing:
        logger.emit(
            event_name=alerting.EVENT, body=alerting.EVENT, attributes=alerting.event(r, key)
        )
    lp.force_flush()
    lp.shutdown()
    print(f"wrote {len(firing)} {alerting.EVENT} events")


if __name__ == "__main__":
    main()
