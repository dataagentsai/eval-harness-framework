"""Alert sinks: payloads from both alerting tools read the same way; Teams gets
a card; ServiceNow keeps one incident per problem. A fake `post` records the
calls, so nothing touches the network."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from evalharness.sinks.alerts import (
    FIRING,
    RESOLVED,
    Alert,
    ServiceNow,
    SinkError,
    Teams,
    from_alertmanager,
    from_azure_monitor,
    relay,
)

AM = {
    "version": "4",
    "status": "firing",
    "alerts": [
        {
            "status": "firing",
            "labels": {
                "alertname": "tool_failing",
                "severity": "ticket",
                "source": "evalharness",
                "gen_ai_tool_name": "issue_refund",
            },
            "annotations": {
                "summary": "A tool is failing: issue_refund",
                "description": "d",
                "first_step": "Check the tool.",
            },
            "startsAt": "2026-12-05T10:00:00Z",
            "generatorURL": "http://prom/graph",
        },
        {
            "status": "resolved",
            "labels": {"alertname": "turns_slow", "severity": "ticket"},
            "annotations": {},
        },
    ],
}
AZ = {
    "schemaId": "azureMonitorCommonAlertSchema",
    "data": {
        "essentials": {
            "alertRule": "evalharness-checks_stopped",
            "severity": "Sev1",
            "monitorCondition": "Fired",
            "description": "Turns ran but no verdicts.",
            "firedDateTime": "2026-12-05T10:00:00Z",
        },
        "alertContext": {
            "condition": {"allOf": [{"dimensions": [{"name": "agent", "value": "claims"}]}]}
        },
        "customProperties": {"first_step": "Restart the eval worker."},
    },
}


@pytest.mark.parametrize(
    ("payload", "read", "expected"),
    [
        (
            AM,
            from_alertmanager,
            [
                (
                    "tool_failing",
                    FIRING,
                    "ticket",
                    {"gen_ai_tool_name": "issue_refund"},
                    "Check the tool.",
                ),
                ("turns_slow", RESOLVED, "ticket", {}, ""),
            ],
        ),
        (
            AZ,
            from_azure_monitor,
            [("checks_stopped", FIRING, "page", {"agent": "claims"}, "Restart the eval worker.")],
        ),
    ],
)
def test_both_tools_payloads_read_the_same_way(
    payload: Any, read: Any, expected: list[Any]
) -> None:
    got = [(a.rule, a.state, a.severity, dict(a.labels), a.first_step) for a in read(payload)]
    assert got == expected


def test_the_key_is_the_same_firing_and_resolved_and_differs_by_label() -> None:
    a = Alert("tool_failing", FIRING, "ticket", "s", labels={"tool": "x"})
    assert a.key == Alert("tool_failing", RESOLVED, "ticket", "other", labels={"tool": "x"}).key
    assert a.key != Alert("tool_failing", FIRING, "ticket", "s", labels={"tool": "y"}).key


class Fake:
    """Records calls; answers ServiceNow's search from its own incidents."""

    def __init__(self, status: int = 201) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.incidents: dict[str, dict[str, Any]] = {}
        self.status = status

    def __call__(self, url: str, method: str, body: Any, headers: Any) -> tuple[int, Any]:
        self.calls.append((method, url, body))
        if self.status >= 300:
            return self.status, "refused"
        if method == "GET":
            query = parse_qs(urlsplit(url).query)["sysparm_query"][0]
            key = query.split("^")[0].removeprefix("correlation_id=")
            rows = [
                {"sys_id": i, "number": i}
                for i, x in self.incidents.items()
                if x["correlation_id"] == key and x["active"]
            ]
            return 200, {"result": rows}
        if method == "POST" and "incident" in url:
            sys_id = f"INC{len(self.incidents) + 1:04d}"
            self.incidents[sys_id] = {**body, "active": True}
            return 201, {"result": {"sys_id": sys_id}}
        if method == "PATCH":
            sys_id = url.rsplit("/", 1)[1]
            self.incidents[sys_id].update(body)
            if body.get("state") == "6":
                self.incidents[sys_id]["active"] = False
            return 200, {"result": {}}
        return 200, None


ALERT = Alert(
    "rule_failing",
    FIRING,
    "ticket",
    "A check is failing often: escalation",
    description="More than 10%",
    first_step="Open the failures.",
    labels={"evalharness_rule": "escalation"},
)
RESOLVE = Alert(ALERT.rule, RESOLVED, ALERT.severity, ALERT.summary, labels=ALERT.labels)


@pytest.mark.parametrize(
    ("sequence", "incidents", "open_after"),
    [
        ([ALERT], 1, 1),
        ([ALERT, ALERT, ALERT], 1, 1),  # repeats add notes, never a second incident
        ([ALERT, RESOLVE], 1, 0),
        ([RESOLVE], 0, 0),  # nothing open: nothing to resolve
        ([ALERT, RESOLVE, ALERT], 2, 1),  # it came back: a new incident
    ],
)
def test_servicenow_keeps_one_incident_per_problem(
    sequence: list[Alert], incidents: int, open_after: int
) -> None:
    fake = Fake()
    sn = ServiceNow("https://example.service-now.com", user="u", password="p", post=fake)
    for a in sequence:
        sn.send(a)
    assert len(fake.incidents) == incidents
    assert sum(x["active"] for x in fake.incidents.values()) == open_after


def test_a_servicenow_incident_is_content_free_and_correlated() -> None:
    fake = Fake()
    ServiceNow(
        "https://example.service-now.com", token="t", assignment_group="AI Ops", post=fake
    ).send(ALERT)
    inc = next(iter(fake.incidents.values()))
    assert inc["correlation_id"] == ALERT.key
    assert inc["short_description"].startswith("[evalharness] A check is failing often")
    assert "evalharness_rule=escalation" in inc["description"]
    assert inc["assignment_group"] == "AI Ops"


@pytest.mark.parametrize(
    ("alert", "has"),
    [
        (ALERT, ["🟠 Ticket: A check is failing often", "**First:** Open the failures."]),
        (RESOLVE, ["✅ Resolved"]),
    ],
)
def test_teams_gets_an_adaptive_card(alert: Alert, has: list[str]) -> None:
    fake = Fake(status=202)
    Teams("https://example.webhook", post=fake).send(alert)
    method, _, body = fake.calls[0]
    text = str(body)
    assert method == "POST" and "application/vnd.microsoft.card.adaptive" in text
    for h in has:
        assert h in text


def test_one_broken_target_does_not_stop_the_others() -> None:
    ok, broken = Fake(status=202), Fake(status=500)
    failed = relay([ALERT], [Teams("https://broken", post=broken), Teams("https://ok", post=ok)])
    assert len(ok.calls) == 1
    assert len(failed) == 1 and "500" in failed[0]
    with pytest.raises(SinkError):
        Teams("https://broken", post=broken).send(ALERT)
