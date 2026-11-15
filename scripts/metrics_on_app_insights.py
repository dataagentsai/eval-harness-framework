"""Run every metric's KQL on a live App Insights workspace and compare it with
the plain-Python reference worked out from the same spans. Reads only.

    python scripts/metrics_on_app_insights.py --workspace <customerId> --days 29 \\
        --out docs/runs/metrics-app-insights-<date>.json

The spans are pulled through the App Insights trace source (so the reference
sees exactly what the checks see), then each metric is asked of the workspace
in KQL over the same window. Counts, rates and sums must match exactly;
percentiles in KQL are estimates, so they are compared loosely.
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import UTC, datetime
from typing import Any

from evalharness.metrics import METRICS, QUANTILES, TOP, VOCABULARIES, answer, calls, kql
from evalharness.sources.app_insights import AppInsights


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--days", type=float, default=29)
    ap.add_argument("--vocabulary", default="agent_harness", choices=sorted(VOCABULARIES))
    ap.add_argument("--out")
    a = ap.parse_args()
    vocab = VOCABULARIES[a.vocabulary]
    until = time.time()
    since = until - a.days * 86400
    source = AppInsights(a.workspace)
    records = calls(source.spans(since, until), vocab)
    kinds = [c.kind for c in records]
    print(f"{len(records)} calls:", {k: kinds.count(k) for k in sorted(set(kinds))})
    window = (datetime.fromtimestamp(since, UTC), datetime.fromtimestamp(until, UTC))
    report: list[dict[str, Any]] = []
    for m in METRICS:
        want = answer(m, records)
        rows = source.call(*window, kql(m, vocab, minutes=int(a.days * 1440) + 5))
        keys = 2 if m.measure == TOP else len(m.by)
        got = {}
        for row in rows:
            cells = list(row.values())
            got[tuple(str(v) for v in cells[:keys])] = dict(
                zip(list(row)[keys:], (float(v) for v in cells[keys:]), strict=True)
            )
        # Azure stores a span's length in whole milliseconds; KQL percentiles are estimates.
        loose = 0.25 if m.measure == QUANTILES else 0.0
        same = got.keys() == want.keys() and all(
            abs(got[k][name] - v) <= loose * abs(v) + 0.001
            for k, values in want.items()
            for name, v in values.items()
        )
        print(f"{'same' if same else 'DIFFERENT':9} {m.id}: {len(want)} group(s)")
        if not same:
            print("   reference:", want, "\n   kql:      ", got)
        report.append(
            {
                "metric": m.id,
                "same": same,
                "groups": len(want),
                "reference": {"|".join(k): v for k, v in want.items()}
                if m.measure != TOP
                else None,
                "kql": {"|".join(k): v for k, v in got.items()} if m.measure != TOP else None,
            }
        )
    if a.out:
        with open(a.out, "w") as f:
            json.dump(
                {
                    "days": a.days,
                    "vocabulary": vocab.name,
                    "calls": len(records),
                    "metrics": report,
                },
                f,
                indent=1,
            )


if __name__ == "__main__":
    main()
