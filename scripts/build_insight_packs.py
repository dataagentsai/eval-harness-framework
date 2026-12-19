"""Write the Azure pack for the insights: `packs/azure/insights.alerts.arm.json` and
`packs/azure/insights.workbook.json`. Run again whenever an insight changes;
`tests/test_insights.py` fails if the files on disk are out of date."""

from __future__ import annotations

from pathlib import Path

from evalharness import insights
from evalharness.insights import azure

PACKS = Path(__file__).resolve().parents[1] / "packs" / "azure"


def main() -> None:
    every = insights.all_insights()
    (PACKS / "insights.alerts.arm.json").write_text(azure.alert_json(every))
    (PACKS / "insights.workbook.json").write_text(azure.workbook_json(every))
    print(f"{len(every)} insights -> {PACKS}")


if __name__ == "__main__":
    main()
