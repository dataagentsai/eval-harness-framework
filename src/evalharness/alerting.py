"""Alert rules: each written once, shipped for the alerting a team already runs.

We run no alerting service. An `AlertRule` says when someone must be told,
over the same metric and score definitions the board draws; two writers turn
the set into files the team's own tools load:

- `prometheus_rules()` a Prometheus rule file (Alertmanager routes it, to
  Teams with its `msteamsv2` receiver, or to our relay for ServiceNow);
- `azure_rules()`      an ARM template of Azure Monitor scheduled query rules
  over App Insights, sent to an action group the team names.

Four kinds of rule:

- `ABOVE`   a rate or a time over a line for a while (turns failing, slow);
- `ROSE`    a rule's failure rate rose three days running ("the score fell
  three days running"), however small each step, the slow slide a fixed line
  misses;
- `SILENT`  turns are running but no verdict has been written for an hour:
  the checks have stopped, and every board would otherwise look clean;
- `BLIND`   is an `ABOVE` on the could-not-judge share, kept apart because its
  fix is different (the evidence is missing, not the agent wrong).

Azure log alerts look back at most two days (found creating the rules on 5
Dec 2026: `overrideQueryTimeRange` stops at 2,880 minutes), so a `ROSE` rule
can't be a log alert's own query there. The eval worker runs it instead
(`scripts/daily_rules.py`: `fires` over verdicts read back from App Insights,
which has no such limit) and writes an `evalharness.alert` event when it
holds; the Azure rule fires on that event (`azure_kql`). Prometheus runs it
natively.

The two writers can't express time identically. Prometheus compares rolling
windows (the last 24 hours against the 24 before); KQL compares calendar days
in UTC, today so far included. Thresholds and durations are the same.
"""

from __future__ import annotations

import itertools
import json
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import yaml

from evalharness import metrics, scores
from evalharness.report import Verdict

ABOVE, ROSE, SILENT = "above", "rose", "silent"
PAGE, TICKET = "page", "ticket"
AZURE_SEVERITY = {PAGE: 1, TICKET: 3}


@dataclass(frozen=True)
class AlertRule:
    id: str
    title: str
    kind: str
    severity: str
    what: str
    """What has gone wrong, in one sentence, for the person paged."""
    first: str
    """The first thing to do."""
    metric: str = ""
    """A metric (metrics.py) or score (scores.py) id."""
    value: str = "rate"
    """Which of its values is compared (`rate`, `p95`, …)."""
    threshold: float = 0.0
    window: str = "15m"
    lasting: str = "15m"
    """How long it must hold before anyone is told (Prometheus `for`)."""
    days: int = 3

    @property
    def is_score(self) -> bool:
        return self.metric in scores.BY_ID


RULES = (
    AlertRule(
        "turns_failing",
        "Turns are failing",
        ABOVE,
        PAGE,
        "More than 5% of turns failed over the last 15 minutes.",
        "Open the failed turns on the board; check the model and tool error rates beside them.",
        "turn_error_rate",
        threshold=0.05,
    ),
    AlertRule(
        "tool_failing",
        "A tool is failing",
        ABOVE,
        TICKET,
        "More than 20% of one tool's calls failed over the last 15 minutes.",
        "Check the tool's own service; the agent should be handing over meanwhile.",
        "tool_error_rate",
        threshold=0.2,
    ),
    AlertRule(
        "turns_slow",
        "Turns are slow",
        ABOVE,
        TICKET,
        "The 95th percentile turn took more than 30 seconds over the last 15 minutes.",
        "See 'Where the time goes' on the board: model or tools.",
        "turn_seconds",
        value="p95",
        threshold=30.0,
    ),
    AlertRule(
        "rule_failing",
        "A check is failing often",
        ABOVE,
        TICKET,
        "More than 10% of the conversations a rule judged in the last hour failed it.",
        "Open the rule's failing conversations (saved questions, or explain_finding).",
        "rule_fail_rate",
        threshold=0.1,
        window="1h",
        lasting="30m",
    ),
    AlertRule(
        "checks_blind",
        "A check can't see",
        ABOVE,
        TICKET,
        "A rule could not judge more than 25% of its conversations in the last hour.",
        "The evidence it needs is not being recorded (content capture, a span, an id): "
        "fix the telemetry, not the agent.",
        "unjudged_share",
        threshold=0.25,
        window="1h",
        lasting="1h",
    ),
    AlertRule(
        "rule_sliding",
        "A check's score fell three days running",
        ROSE,
        TICKET,
        "A rule's failure rate rose on each of the last three days.",
        "Compare the days on the board; look for a release, prompt or model change.",
        "rule_fail_rate",
        window="1d",
        lasting="0m",
    ),
    AlertRule(
        "checks_stopped",
        "Checks have stopped",
        SILENT,
        PAGE,
        "Turns ran in the last hour but no verdict was written.",
        "The eval worker or the verdict sink is down; until it is back, the board looks "
        "clean because nothing is being judged.",
        "turns",
        window="1h",
        lasting="15m",
    ),
)
BY_ID = {r.id: r for r in RULES}


# ------------------------------------------------------------- Prometheus


def promql(rule: AlertRule) -> str:
    """The rule's condition: a series for each thing that should alert."""
    if rule.kind == ABOVE:
        if rule.is_score:
            expr = scores.promql(scores.BY_ID[rule.metric], window=rule.window)
        else:
            expr = metrics.promql(metrics.BY_ID[rule.metric], window=rule.window)[rule.value]
        return f"{expr} > {rule.threshold:g}"
    if rule.kind == ROSE:
        s = scores.BY_ID[rule.metric]
        day = [
            scores.promql(s, window=rule.window, offset=_times(rule.window, n) if n else "")
            for n in range(rule.days + 1)
        ]
        return " and ".join(f"({day[n]} > {day[n + 1]})" for n in range(rule.days))
    steps = metrics.promql(metrics.BY_ID[rule.metric], (), window=rule.window)["count"]
    judged = scores.promql(scores.BY_ID["verdicts"], (), window=rule.window, synthetic=True)
    return f"({steps} > 0) unless ({judged} > 0)"


def _times(window: str, n: int) -> str:
    return f"{int(window[:-1]) * n}{window[-1]}"


def prometheus_rules(rules: Sequence[AlertRule] = RULES) -> dict[str, Any]:
    """A Prometheus rule file (load with `rule_files`; check with
    `promtool check rules`)."""
    out = []
    for r in rules:
        labels = [
            scores.PROM_LABEL[d] for d in (scores.BY_ID[r.metric].by if r.is_score else ())
        ] + (
            [metrics.SERIES.labels[d] for d in metrics.BY_ID[r.metric].by]
            if not r.is_score and r.kind == ABOVE
            else []
        )
        about = " ".join("{{ $labels." + x + " }}" for x in labels)
        out.append(
            {
                "alert": r.id,
                "expr": promql(r),
                **({"for": r.lasting} if r.lasting != "0m" else {}),
                "labels": {"severity": r.severity, "source": "evalharness"},
                "annotations": {
                    "summary": f"{r.title}{': ' + about if about else ''}",
                    "description": r.what,
                    "first_step": r.first,
                    **(
                        {"value": "{{ $value | humanizePercentage }}"}
                        if r.value == "rate" and r.kind == ABOVE
                        else {}
                    ),
                },
            }
        )
    return {"groups": [{"name": "evalharness", "interval": "1m", "rules": out}]}


def prometheus_yaml(rules: Sequence[AlertRule] = RULES) -> str:
    return yaml.safe_dump(prometheus_rules(rules), sort_keys=False, width=10_000)


# ------------------------------------------------------------- KQL


def kql(rule: AlertRule) -> str:
    """The rule's condition: rows only when it should alert."""
    minutes = _minutes(rule.window)
    if rule.kind == ABOVE:
        if rule.is_score:
            q = scores.kql(scores.BY_ID[rule.metric], when=f"> ago({minutes}m)")
        else:
            q = metrics.kql(metrics.BY_ID[rule.metric], minutes=minutes)
        return f"{q}\n| where {rule.value} > {rule.threshold:g}"
    if rule.kind == ROSE:
        q = scores.kql(scores.BY_ID[rule.metric], when=f"> startofday(ago({rule.days}d))", bin="1d")
        rises = [f"prev(rate, {n}) > prev(rate, {n + 1})" for n in range(1, rule.days)]
        return "\n".join(
            [
                q,
                "| order by rule asc, TimeGenerated asc",
                "| serialize",
                f"| where rule == prev(rule, {rule.days}) and rate > prev(rate, 1)"
                + "".join(f" and {s}" for s in rises),
            ]
        )
    steps = metrics.kql(metrics.BY_ID[rule.metric], by=(), minutes=minutes)
    verdicts = scores.kql(scores.BY_ID["verdicts"], (), when=f"> ago({minutes}m)", synthetic=True)
    return (
        f"let steps = toscalar({_one_line(steps)});\n"
        f"let verdicts = toscalar({_one_line(verdicts)});\n"
        "print steps = coalesce(steps, 0), verdicts = coalesce(verdicts, 0)\n"
        "| where steps > 0 and verdicts == 0"
    )


def _one_line(q: str) -> str:
    return " ".join(line.strip() for line in q.splitlines())


def _minutes(window: str) -> int:
    n, unit = int(window[:-1]), window[-1]
    return n * {"m": 1, "h": 60, "d": 1440}[unit]


def _iso(window: str) -> str:
    m = _minutes(window)
    if m % 1440 == 0:
        return f"P{m // 1440}D"
    if m % 60 == 0:
        return f"PT{m // 60}H"
    return f"PT{m}M"


EVENT = "evalharness.alert"
"""What the eval worker writes when a rule it runs for a tool holds."""
AZURE_LOOKBACK_DAYS = 2


def azure_kql(rule: AlertRule) -> str:
    """The query the Azure log alert runs: the rule's own KQL when it fits in
    two days, otherwise the worker's alert events for it."""
    if rule.kind != ROSE or rule.days + 1 <= AZURE_LOOKBACK_DAYS:
        return kql(rule)
    return "\n".join(
        [
            "AppTraces",
            "| where TimeGenerated > ago(2h)",
            f"| where tostring(Properties['{EVENT}']) == {json.dumps(rule.id)}",
            "| extend rule = tostring(Properties['evalharness.alert.key'])",
            "| summarize arg_max(TimeGenerated, *) by rule",
            "| project TimeGenerated, rule",
        ]
    )


def event(rule: AlertRule, key: tuple[str, ...]) -> dict[str, Any]:
    """The `evalharness.alert` event's attributes for one group that alerts."""
    return {
        EVENT: rule.id,
        "evalharness.alert.key": ",".join(key),
        "evalharness.alert.severity": rule.severity,
        "evalharness.schema": "1",
    }


def azure_rules(rules: Sequence[AlertRule] = RULES) -> dict[str, Any]:
    """An ARM template of Azure Monitor log alert rules (scheduled query rules)
    over one Log Analytics workspace, each sent to one action group."""
    resources: list[dict[str, Any]] = []
    for r in rules:
        worker = azure_kql(r) != kql(r)
        every = "PT1H" if r.kind == ROSE else "PT5M" if r.severity == PAGE else "PT15M"
        window = "PT2H" if worker else _iso(r.window)
        resources.append(
            {
                "type": "Microsoft.Insights/scheduledQueryRules",
                "apiVersion": "2023-03-15-preview",
                "name": f"[concat(parameters('prefix'), '{r.id}')]",
                "location": "[resourceGroup().location]",
                "tags": {"evalharness-rule": r.id},
                "properties": {
                    "displayName": r.title,
                    "description": f"{r.what} First: {r.first}",
                    "severity": AZURE_SEVERITY[r.severity],
                    "enabled": True,
                    "evaluationFrequency": every,
                    "windowSize": window,
                    "scopes": ["[parameters('workspaceResourceId')]"],
                    "criteria": {
                        "allOf": [
                            {
                                "query": azure_kql(r),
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
                        "customProperties": {"first_step": r.first, "source": "evalharness"},
                    },
                },
            }
        )
    return {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {
            "workspaceResourceId": {"type": "string"},
            "actionGroupId": {
                "type": "string",
                "metadata": {
                    "description": "Where alerts go: Teams, e-mail, a webhook to ServiceNow"
                },
            },
            "prefix": {"type": "string", "defaultValue": "evalharness-"},
        },
        "resources": resources,
    }


def azure_json(rules: Sequence[AlertRule] = RULES) -> str:
    return json.dumps(azure_rules(rules), indent=2) + "\n"


# ------------------------------------------------------------- reference


def fires(
    rule: AlertRule,
    calls: Iterable[metrics.Call],
    verdicts: Iterable[Verdict],
    now: float,
) -> set[tuple[str, ...]]:
    """What should alert at `now`, worked out in plain Python, the way the KQL
    version decides it (calendar days in UTC for `ROSE`): one key per group
    that alerts, `()` when the rule has no groups. `lasting` is not applied:
    it is when the alert is sent, not whether the condition holds."""
    since = now - _minutes(rule.window) * 60
    recent_calls = [c for c in calls if since < c.start <= now]
    recent = [v for v in verdicts if since < v.at <= now]
    if rule.kind == ABOVE:
        if rule.is_score:
            got = scores.answer(scores.BY_ID[rule.metric], recent)
        else:
            got = metrics.answer(metrics.BY_ID[rule.metric], recent_calls)
        return {k for k, v in got.items() if v[rule.value] > rule.threshold}
    if rule.kind == ROSE:
        today = math.floor(now / DAY) * DAY
        first = today - rule.days * DAY
        by_day: dict[tuple[str, ...], dict[float, list[Verdict]]] = defaultdict(dict)
        for v in verdicts:
            if first <= v.at <= now:
                day = math.floor(v.at / DAY) * DAY
                by_day[(v.rule,)].setdefault(day, []).append(v)
        out = set()
        s = scores.BY_ID[rule.metric]
        for key, days in by_day.items():
            rates = [
                got[key]["rate"]
                for _, vs in sorted(days.items())
                if key in (got := scores.answer(s, vs))
            ]
            last = rates[-(rule.days + 1) :]
            if len(last) == rule.days + 1 and all(a < b for a, b in itertools.pairwise(last)):
                out.add(key)
        return out
    turns = [c for c in recent_calls if c.kind in metrics.BY_ID[rule.metric].kinds]
    return {()} if turns and not recent else set()


DAY = 86_400.0
