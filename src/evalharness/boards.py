"""Dashboards: one board, defined once, written for the tool a team already has.

We build no dashboard product (T5). We ship a board as content: which
questions it answers, in which order, drawn how. `BOARD` names only metric,
score and saved-question ids; two writers turn it into a file each tool
imports:

- `grafana(board)`  a Grafana dashboard over Prometheus (the open stack's
  number store): PromQL from `metrics.promql` and `scores.promql`;
- `workbook(board)` an Azure Monitor Workbook over App Insights (the Azure
  stack's one store): KQL from `metrics.kql`, `scores.kql` and
  `questions.to_kql`. `workbook_arm(board)` wraps it for deployment.

Both come from the same definitions the tests prove against the reference
answers, so the board, the alert and the chat can't disagree about what
"tool error rate" means. When a panel can't be answered from a tool's store
(a list of conversations from counters), the writer says where to look
instead, with the planner's reason, rather than drawing an empty chart.

The board is versioned with the result format (`BOARD_VERSION` follows
`sinks.otel_events.SCHEMA`): a format change rewrites both files in the same
commit (`scripts/build_packs.py`; a test fails while they are stale).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from evalharness import metrics, questions, scores
from evalharness.sinks.otel_events import SCHEMA

METRIC, SCORE, QUESTION = "metric", "score", "question"
STAT, CHART, TABLE, BARS = "stat", "chart", "table", "bars"
BOARD_VERSION = f"{SCHEMA}.1"
"""Result-format version, then the board's own revision."""


@dataclass(frozen=True)
class Panel:
    source: str
    id: str
    view: str
    by: tuple[str, ...] | None = None
    """Split differently from the definition's own `by` (`()` for one number)."""
    title: str = ""
    width: int = 12
    """Out of 24 columns."""

    @property
    def heading(self) -> str:
        if self.title:
            return self.title
        if self.source == METRIC:
            return metrics.BY_ID[self.id].title
        if self.source == SCORE:
            return scores.BY_ID[self.id].title
        return questions.BY_NAME[self.id].title

    @property
    def questions(self) -> tuple[str, ...]:
        """The ops questions (catalog ids) this panel answers."""
        if self.source == METRIC:
            return metrics.BY_ID[self.id].questions
        if self.source == SCORE:
            return scores.BY_ID[self.id].questions
        return ()


@dataclass(frozen=True)
class Section:
    title: str
    why: str
    """One sentence: what this row tells an ops person."""
    panels: tuple[Panel, ...]


@dataclass(frozen=True)
class Board:
    uid: str
    title: str
    sections: tuple[Section, ...]

    def panels(self) -> list[Panel]:
        return [p for s in self.sections for p in s.panels]


BOARD = Board(
    "evalharness-agent-health",
    "Agent health and checks",
    (
        Section(
            "Is it working?",
            "How many turns ran and how many failed, and which tools are failing.",
            (
                Panel(METRIC, "turns", STAT, width=6),
                Panel(METRIC, "turn_error_rate", STAT, width=6),
                Panel(METRIC, "turn_error_rate", CHART, title="Failed turns over time"),
                Panel(METRIC, "tool_error_rate", TABLE),
                Panel(METRIC, "model_error_rate", TABLE),
            ),
        ),
        Section(
            "Is it fast enough?",
            "Response times as percentiles, and whether the model or the tools take the time.",
            (
                Panel(METRIC, "turn_seconds", CHART, title="Turn response time"),
                Panel(METRIC, "time_by_step", BARS),
                Panel(METRIC, "tool_seconds", TABLE),
                Panel(METRIC, "model_seconds", TABLE),
            ),
        ),
        Section(
            "What do the checks say?",
            "Failures among the conversations each rule could judge, and what it could not judge.",
            (
                Panel(SCORE, "rule_fail_rate", TABLE),
                Panel(SCORE, "rule_fail_rate", CHART, title="Rule failures over time"),
                Panel(SCORE, "unjudged_share", TABLE),
                Panel(SCORE, "verdicts", BARS),
            ),
        ),
        Section(
            "Which conversations should someone open?",
            "Lists, not totals: they come from the store that keeps each conversation.",
            (
                Panel(METRIC, "slowest_turns", TABLE),
                *(Panel(QUESTION, q.name, TABLE) for q in questions.QUESTIONS),
            ),
        ),
    ),
)


# ------------------------------------------------------------- Grafana

DATASOURCE = {"type": "prometheus", "uid": "${DS_PROMETHEUS}"}
UNITS = {
    metrics.RATE: "percentunit",
    metrics.QUANTILES: "s",
    metrics.SECONDS: "s",
    metrics.COUNT: "short",
}
STEP_AGENT = {"gen_ai_agent_name": '=~"$agent"'}
VERDICT_AGENT = {"evalharness_agent": '=~"$agent"'}


def grafana(board: Board = BOARD, *, detail_tool: str = "Langfuse") -> dict[str, Any]:
    """The board as a Grafana dashboard JSON, importable as is (it asks for a
    Prometheus data source on import). Lists of conversations can't come from
    counters, so their panels say where to open them (`detail_tool`)."""
    out: list[dict[str, Any]] = []
    y = 0
    next_id = 1
    for section in board.sections:
        out.append(
            {
                "id": next_id,
                "type": "row",
                "title": section.title,
                "collapsed": False,
                "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
                "panels": [],
            }
        )
        next_id += 1
        y += 1
        x = 0
        row_h = 0
        for panel in section.panels:
            h = 4 if panel.view == STAT else 8
            if x + panel.width > 24:
                x, y = 0, y + row_h
                row_h = 0
            g = _grafana_panel(panel, detail_tool)
            g |= {"id": next_id, "gridPos": {"h": h, "w": panel.width, "x": x, "y": y}}
            out.append(g)
            next_id += 1
            x += panel.width
            row_h = max(row_h, h)
        y += row_h
    return {
        "__inputs": [
            {
                "name": "DS_PROMETHEUS",
                "label": "Prometheus",
                "type": "datasource",
                "pluginId": "prometheus",
                "pluginName": "Prometheus",
            }
        ],
        "uid": board.uid,
        "title": board.title,
        "description": f"evalharness board {BOARD_VERSION}: steps from the GenAI duration "
        "histogram, checks from evalharness_verdicts_total.",
        "tags": ["evalharness", "agents", "genai"],
        "schemaVersion": 39,
        "version": 1,
        "editable": True,
        "time": {"from": "now-24h", "to": "now"},
        "refresh": "1m",
        "templating": {"list": [_agent_variable()]},
        "panels": out,
    }


def _agent_variable() -> dict[str, Any]:
    query = f"label_values({metrics.SERIES.duration}_count, gen_ai_agent_name)"
    return {
        "name": "agent",
        "label": "Agent",
        "type": "query",
        "datasource": DATASOURCE,
        "query": {"query": query, "refId": "agent"},
        "definition": query,
        "includeAll": True,
        "allValue": ".*",
        "multi": True,
        "current": {"text": "All", "value": "$__all"},
        "refresh": 2,
    }


def _grafana_panel(panel: Panel, detail_tool: str) -> dict[str, Any]:
    window = "$__rate_interval" if panel.view == CHART else "$__range"
    instant = panel.view != CHART
    if panel.source == QUESTION or (panel.source == METRIC and not metrics.BY_ID[panel.id].total):
        return _pointer(panel, detail_tool)
    if panel.source == METRIC:
        m = metrics.BY_ID[panel.id]
        exprs = metrics.promql(m, panel.by, window=window, match=STEP_AGENT)
        unit = UNITS[m.measure]
        dims = m.by if panel.by is None else panel.by
    else:
        s = scores.BY_ID[panel.id]
        exprs = {s.measure: scores.promql(s, panel.by, window=window, match=VERDICT_AGENT)}
        unit = s.unit or "short"
        dims = s.by if panel.by is None else panel.by
        dims = tuple(scores.PROM_LABEL[d] for d in dims)
    if panel.source == METRIC:
        dims = tuple(metrics.SERIES.labels[d] for d in dims)
    legend = " ".join("{{" + d + "}}" for d in dims)
    targets = [
        {
            "refId": chr(ord("A") + i),
            "datasource": DATASOURCE,
            "expr": expr,
            "instant": instant,
            "range": not instant,
            "format": "table" if panel.view == TABLE else "time_series",
            "legendFormat": (f"{legend} {name}".strip() if len(exprs) > 1 else legend) or name,
        }
        for i, (name, expr) in enumerate(exprs.items())
    ]
    kind = {STAT: "stat", CHART: "timeseries", TABLE: "table", BARS: "barchart"}[panel.view]
    g: dict[str, Any] = {
        "type": kind,
        "title": panel.heading,
        "description": _describe(panel),
        "datasource": DATASOURCE,
        "targets": targets,
        "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
        "options": {},
    }
    if panel.view == TABLE:
        g["transformations"] = [
            {"id": "merge", "options": {}},
            {"id": "organize", "options": {"excludeByName": {"Time": True}}},
        ]
    if panel.view == BARS:
        g["options"] = {"orientation": "horizontal", "xField": dims[0] if dims else None}
        g["transformations"] = [{"id": "reduce", "options": {"reducers": ["lastNotNull"]}}]
        g["targets"][0]["format"] = "table"
    return g


def _pointer(panel: Panel, detail_tool: str) -> dict[str, Any]:
    """A text panel in place of a list counters can't give."""
    what = f"saved question `{panel.id}`" if panel.source == QUESTION else f"metric `{panel.id}`"
    return {
        "type": "text",
        "title": panel.heading,
        "description": _describe(panel),
        "options": {
            "mode": "markdown",
            "content": (
                f"**Open in {detail_tool}.** This is a list of conversations, and Prometheus "
                f"keeps only totals. The {what} is answered from the store that keeps each "
                "conversation; ask it there, or through the evalharness MCP server "
                f"(`top_findings`, `explain_finding`)."
            ),
        },
    }


def _describe(panel: Panel) -> str:
    asked = ", ".join(panel.questions)
    return f"evalharness {panel.source} `{panel.id}`" + (
        f"; answers ops questions {asked}" if asked else ""
    )


# ------------------------------------------------------------- Azure Workbook

TIME = "{TimeRange}"
GRAIN = "{TimeRange:grain}"
AGENT = "{Agent}"
VIZ = {STAT: "tiles", CHART: "timechart", TABLE: "table", BARS: "barchart"}
DAY_MS = 86_400_000


def workbook(board: Board = BOARD, *, vocab: metrics.Vocabulary = metrics.GENAI) -> dict[str, Any]:
    """The board as an Azure Monitor Workbook (`Notebook/1.0`) over a
    workspace-based App Insights' Log Analytics tables. `vocab` says which
    span names the agent uses (the reference harness: `metrics.HARNESS`)."""
    items: list[dict[str, Any]] = [_parameters()]
    for n, section in enumerate(board.sections):
        items.append(
            {
                "type": 1,
                "name": f"section-{n}",
                "content": {"json": f"## {section.title}\n{section.why}"},
            }
        )
        for k, panel in enumerate(section.panels):
            items.append(_workbook_item(panel, vocab, f"panel-{n}-{k}"))
    return {
        "version": "Notebook/1.0",
        "items": items,
        "fallbackResourceIds": ["Azure Monitor"],
        "$schema": "https://github.com/Microsoft/Application-Insights-Workbooks/blob/master/schema/workbook.json",
    }


def _parameters() -> dict[str, Any]:
    return {
        "type": 9,
        "name": "parameters",
        "content": {
            "version": "KqlParameterItem/1.0",
            "parameters": [
                {
                    "id": "time-range",
                    "version": "KqlParameterItem/1.0",
                    "name": "TimeRange",
                    "label": "Time range",
                    "type": 4,
                    "isRequired": True,
                    "value": {"durationMs": DAY_MS},
                    "typeSettings": {
                        "selectableValues": [
                            {"durationMs": ms}
                            for ms in (3_600_000, 14_400_000, DAY_MS, 7 * DAY_MS, 30 * DAY_MS)
                        ],
                        "allowCustom": True,
                    },
                },
                {
                    "id": "agent",
                    "version": "KqlParameterItem/1.0",
                    "name": "Agent",
                    "label": "Agent (* for all)",
                    "type": 1,
                    "isRequired": True,
                    "value": "*",
                },
            ],
            "style": "pills",
            "queryType": 0,
            "resourceType": "microsoft.operationalinsights/workspaces",
        },
    }


def _workbook_item(panel: Panel, vocab: metrics.Vocabulary, name: str) -> dict[str, Any]:
    bin_ = GRAIN if panel.view == CHART else None
    if panel.source == METRIC:
        m = metrics.BY_ID[panel.id]
        query = metrics.kql(m, vocab, panel.by, when=TIME, agent=AGENT, bin=bin_)
        if panel.view == CHART and m.measure == metrics.QUANTILES:
            query += "\n| project-away p50, p99"
    elif panel.source == SCORE:
        query = scores.kql(scores.BY_ID[panel.id], panel.by, when=TIME, agent=AGENT, bin=bin_)
    else:
        query = questions.to_kql(questions.BY_NAME[panel.id], when=TIME, agent=AGENT)
    return {
        "type": 3,
        "name": name,
        "customWidth": str(round(panel.width / 24 * 100)),
        "content": {
            "version": "KqlItem/1.0",
            "query": query,
            "size": 4 if panel.view == STAT else 0,
            "title": panel.heading,
            "noDataMessage": "Nothing recorded in this time range.",
            "queryType": 0,
            "resourceType": "microsoft.operationalinsights/workspaces",
            "visualization": VIZ[panel.view],
        },
    }


def workbook_arm(
    board: Board = BOARD, *, vocab: metrics.Vocabulary = metrics.GENAI
) -> dict[str, Any]:
    """An ARM template that deploys the workbook into a resource group, bound
    to one Log Analytics workspace (`workspaceResourceId`)."""
    return {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {
            "workspaceResourceId": {
                "type": "string",
                "metadata": {
                    "description": "Log Analytics workspace behind the agent's App Insights"
                },
            },
            "workbookName": {"type": "string", "defaultValue": "[newGuid()]"},
            "displayName": {"type": "string", "defaultValue": board.title},
        },
        "resources": [
            {
                "type": "Microsoft.Insights/workbooks",
                "apiVersion": "2022-04-01",
                "name": "[parameters('workbookName')]",
                "location": "[resourceGroup().location]",
                "kind": "shared",
                "properties": {
                    "displayName": "[parameters('displayName')]",
                    "category": "workbook",
                    "version": "Notebook/1.0",
                    "sourceId": "[parameters('workspaceResourceId')]",
                    "serializedData": json.dumps(workbook(board, vocab=vocab)),
                },
                "tags": {"evalharness-board": BOARD_VERSION},
            }
        ],
    }


def queries(board: Board = BOARD) -> list[tuple[str, str]]:
    """Every (panel title, KQL) pair of the workbook, for running live."""
    return [
        (i["content"]["title"], i["content"]["query"])
        for i in workbook(board)["items"]
        if i["type"] == 3
    ]


def promql_exprs(board: Board = BOARD) -> list[str]:
    """Every PromQL expression in the Grafana board."""
    return [t["expr"] for p in grafana(board)["panels"] for t in p.get("targets", [])]


def panels_by_question(board: Board = BOARD) -> dict[str, list[str]]:
    """Which panels answer each ops question: the board's coverage."""
    out: dict[str, list[str]] = {}
    for p in board.panels():
        for q in p.questions:
            out.setdefault(q, []).append(p.heading)
    return out


__all__: Sequence[str] = (
    "BOARD",
    "Board",
    "Panel",
    "Section",
    "grafana",
    "workbook",
    "workbook_arm",
)
