"""The insights, shipped for Azure: log alert rules and a workbook.

Alerts are scheduled query rules over one Log Analytics workspace, each sent to
one action group the team names, the same shape as `alerting.azure_rules`. Queries
become panels of one Azure Monitor Workbook, grouped by ops-question group. Both
read the insights' own KQL, so what ships is what the tests' reference proves.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from evalharness.insights.base import AZURE_LOOKBACK_MINUTES, Insight
from evalharness.ops_catalog import BY_ID, GROUPS

SEVERITY = {"page": 1, "ticket": 3}
SCHEMA = "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#"


def _iso(minutes: int) -> str:
    return f"PT{minutes // 60}H" if minutes % 60 == 0 else f"PT{minutes}M"


def alert_rules(insights: Sequence[Insight]) -> dict[str, Any]:
    resources = []
    for i in insights:
        if not i.alerts:
            continue
        assert i.window_minutes <= AZURE_LOOKBACK_MINUTES, i.id
        resources.append(
            {
                "type": "Microsoft.Insights/scheduledQueryRules",
                "apiVersion": "2023-03-15-preview",
                "name": f"[concat(parameters('prefix'), '{i.id}')]",
                "location": "[resourceGroup().location]",
                "tags": {
                    "evalharness-insight": i.id,
                    "evalharness-questions": ",".join(i.questions),
                },
                "properties": {
                    "displayName": i.title,
                    "description": f"{i.what} First: {i.first}",
                    "severity": SEVERITY[i.severity],
                    "enabled": True,
                    "evaluationFrequency": "PT5M" if i.severity == "page" else "PT15M",
                    "windowSize": _iso(i.window_minutes),
                    "scopes": ["[parameters('workspaceResourceId')]"],
                    "criteria": {
                        "allOf": [
                            {
                                "query": i.kql,
                                "timeAggregation": "Count",
                                "operator": "GreaterThan",
                                "threshold": 0,
                                "failingPeriods": {
                                    "numberOfEvaluationPeriods": 1,
                                    "minFailingPeriodsToAlert": 1,
                                },
                            }
                        ]
                    },
                    "autoMitigate": True,
                    "actions": {
                        "actionGroups": ["[parameters('actionGroupId')]"],
                        "customProperties": {"first_step": i.first, "source": "evalharness"},
                    },
                },
            }
        )
    return {
        "$schema": SCHEMA,
        "contentVersion": "1.0.0.0",
        "parameters": {
            "workspaceResourceId": {"type": "string"},
            "actionGroupId": {"type": "string"},
            "prefix": {"type": "string", "defaultValue": "evalharness-insight-"},
        },
        "resources": resources,
    }


def workbook(insights: Sequence[Insight]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for letter, title in GROUPS.items():
        mine = [i for i in insights if not i.alerts and i.questions[0][0] == letter]
        if not mine:
            continue
        items.append({"type": 1, "name": f"section-{letter}", "content": {"json": f"## {title}"}})
        for i in mine:
            asks = " · ".join(f"{q}: {BY_ID[q].ask}" for q in i.questions)
            items.append(
                {"type": 1, "name": f"note-{i.id}", "content": {"json": f"**{i.title}**  \n{asks}"}}
            )
            items.append(
                {
                    "type": 3,
                    "name": f"panel-{i.id}",
                    "content": {
                        "version": "KqlItem/1.0",
                        "query": i.kql,
                        "size": 1,
                        "title": i.title,
                        "noDataMessage": "Nothing recorded in this time range.",
                        "queryType": 0,
                        "resourceType": "microsoft.insights/components",
                    },
                }
            )
    return {
        "version": "Notebook/1.0",
        "items": items,
        "fallbackResourceIds": [],
        "$schema": "https://github.com/Microsoft/Application-Insights-Workbooks/blob/master/schema/workbook.json",
    }


def alert_json(insights: Sequence[Insight]) -> str:
    return json.dumps(alert_rules(insights), indent=2) + "\n"


def workbook_json(insights: Sequence[Insight]) -> str:
    return json.dumps(workbook(insights), indent=2) + "\n"
