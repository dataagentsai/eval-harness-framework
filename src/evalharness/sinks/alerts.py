"""Alert sinks: where an alert goes once a rule fires (the AlertSink port).

Most routing is the team's own tool's job, and we use it: Alertmanager posts
to Teams itself (`msteamsv2_configs`), and Azure Monitor action groups send
e-mail, SMS and webhooks. What neither does is keep **one ServiceNow incident
per problem**: opened when the alert fires, noted when it fires again, resolved
when it clears. That is the delta built here, plus a Teams card for our own
rule runner (cost rules, findings), which does not go through either tool.

- `Alert` is one alert in one shape, read from an Alertmanager webhook
  (`from_alertmanager`) or an Azure Monitor common-alert-schema webhook
  (`from_azure_monitor`);
- `Teams` posts an Adaptive Card to a Teams Workflows webhook;
- `ServiceNow` opens, notes and resolves incidents through the Table API,
  keyed by `correlation_id`, so a repeat never opens a second incident.

Every sink takes a `post` function (url, method, json, headers) -> (status,
body), so tests and dry runs never touch the network. Alerts carry no
conversation content: rule, labels, counts and the first thing to do.
"""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

Post = Callable[[str, str, Any, Mapping[str, str]], tuple[int, Any]]
FIRING, RESOLVED = "firing", "resolved"


@dataclass(frozen=True)
class Alert:
    rule: str
    state: str
    severity: str
    summary: str
    description: str = ""
    first_step: str = ""
    labels: Mapping[str, str] = field(default_factory=dict)
    started: str = ""
    link: str = ""

    @property
    def key(self) -> str:
        """The same problem gives the same key, firing or resolved."""
        parts = [self.rule, *(f"{k}={v}" for k, v in sorted(self.labels.items()))]
        return "evalharness:" + hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]


IGNORED_LABELS = {"alertname", "severity", "source"}


def from_alertmanager(payload: Mapping[str, Any]) -> list[Alert]:
    """Alertmanager's webhook body (version 4) as alerts."""
    out = []
    for a in payload.get("alerts", ()):
        labels = dict(a.get("labels", {}))
        notes = a.get("annotations", {})
        out.append(
            Alert(
                rule=labels.get("alertname", ""),
                state=RESOLVED if a.get("status") == RESOLVED else FIRING,
                severity=labels.get("severity", ""),
                summary=notes.get("summary", labels.get("alertname", "")),
                description=notes.get("description", ""),
                first_step=notes.get("first_step", ""),
                labels={k: v for k, v in labels.items() if k not in IGNORED_LABELS},
                started=a.get("startsAt", ""),
                link=a.get("generatorURL", ""),
            )
        )
    return out


AZURE_SEVERITY = {
    "Sev0": "page",
    "Sev1": "page",
    "Sev2": "ticket",
    "Sev3": "ticket",
    "Sev4": "ticket",
}


def from_azure_monitor(payload: Mapping[str, Any]) -> list[Alert]:
    """An Azure Monitor action-group webhook in the common alert schema."""
    data = payload.get("data", {})
    e = data.get("essentials", {})
    ctx = data.get("customProperties") or {}
    rule = (e.get("alertRule") or "").removeprefix("evalharness-")
    dims: dict[str, str] = {}
    for c in (data.get("alertContext") or {}).get("condition", {}).get("allOf", ()):
        for d in c.get("dimensions") or ():
            dims[str(d.get("name"))] = str(d.get("value"))
    return [
        Alert(
            rule=rule,
            state=RESOLVED if e.get("monitorCondition") == "Resolved" else FIRING,
            severity=AZURE_SEVERITY.get(str(e.get("severity")), "ticket"),
            summary=e.get("alertRule", rule),
            description=e.get("description", ""),
            first_step=str(ctx.get("first_step", "")),
            labels=dims,
            started=e.get("firedDateTime", ""),
            link=(e.get("investigationLink") or ""),
        )
    ]


class AlertSink(Protocol):
    @property
    def name(self) -> str: ...

    def send(self, alert: Alert) -> None: ...


def http_post(url: str, method: str, body: Any, headers: Mapping[str, str]) -> tuple[int, Any]:
    """The real `post`: JSON over HTTPS with the standard library."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310  (URL is configured, https)
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


class SinkError(RuntimeError):
    """The target refused the alert; the message says what it answered."""


# ------------------------------------------------------------- Teams


class Teams:
    """An Adaptive Card to a Teams channel through a Workflows webhook."""

    name = "teams"

    def __init__(self, webhook: str, *, post: Post = http_post) -> None:
        self.webhook = webhook
        self.post = post

    def card(self, alert: Alert) -> dict[str, Any]:
        icon = (
            "✅ Resolved"
            if alert.state == RESOLVED
            else ("🔴 Page" if alert.severity == "page" else "🟠 Ticket")
        )
        facts = [{"title": k, "value": v} for k, v in sorted(alert.labels.items())]
        body: list[dict[str, Any]] = [
            {
                "type": "TextBlock",
                "size": "Medium",
                "weight": "Bolder",
                "wrap": True,
                "text": f"{icon}: {alert.summary}",
            },
            {"type": "TextBlock", "wrap": True, "text": alert.description},
        ]
        if facts:
            body.append({"type": "FactSet", "facts": facts})
        if alert.first_step and alert.state != RESOLVED:
            body.append(
                {"type": "TextBlock", "wrap": True, "text": f"**First:** {alert.first_step}"}
            )
        card: dict[str, Any] = {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard",
            "version": "1.4",
            "body": body,
        }
        if alert.link:
            card["actions"] = [{"type": "Action.OpenUrl", "title": "Open", "url": alert.link}]
        return {
            "type": "message",
            "attachments": [
                {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}
            ],
        }

    def send(self, alert: Alert) -> None:
        status, answer = self.post(self.webhook, "POST", self.card(alert), {})
        if status >= 300:
            raise SinkError(f"Teams answered {status}: {answer}")


# ------------------------------------------------------------- ServiceNow

RESOLVED_STATE = "6"
URGENCY = {"page": "1", "ticket": "2"}


class ServiceNow:
    """One incident per problem, through the Table API.

    Firing, and no open incident with this alert's key: open one. Firing
    again: add a work note, never a second incident. Resolved: resolve the
    open incident with a close note. Content-free: rule, labels, first step."""

    name = "servicenow"

    def __init__(
        self,
        instance: str,
        *,
        user: str = "",
        password: str = "",
        token: str = "",
        assignment_group: str = "",
        post: Post = http_post,
    ) -> None:
        self.base = instance.rstrip("/") + "/api/now/table/incident"
        if token:
            self.headers = {"Authorization": f"Bearer {token}"}
        else:
            raw = base64.b64encode(f"{user}:{password}".encode()).decode()
            self.headers = {"Authorization": f"Basic {raw}"}
        self.group = assignment_group
        self.post = post

    def _open_incident(self, key: str) -> str | None:
        q = urllib.parse.urlencode(
            {
                "sysparm_query": f"correlation_id={key}^active=true",
                "sysparm_fields": "sys_id,number",
                "sysparm_limit": "1",
            }
        )
        status, answer = self.post(f"{self.base}?{q}", "GET", None, self.headers)
        if status >= 300:
            raise SinkError(f"ServiceNow answered {status}: {answer}")
        rows = (answer or {}).get("result", [])
        return str(rows[0]["sys_id"]) if rows else None

    def send(self, alert: Alert) -> None:
        open_id = self._open_incident(alert.key)
        labels = ", ".join(f"{k}={v}" for k, v in sorted(alert.labels.items()))
        if alert.state == RESOLVED:
            if open_id is None:
                return
            body: dict[str, Any] = {
                "state": RESOLVED_STATE,
                "close_code": "Resolved by caller",
                "close_notes": f"The alert cleared ({alert.rule} {labels}).",
            }
            status, answer = self.post(f"{self.base}/{open_id}", "PATCH", body, self.headers)
        elif open_id is not None:
            body = {"work_notes": f"Still firing: {alert.summary}."}
            status, answer = self.post(f"{self.base}/{open_id}", "PATCH", body, self.headers)
        else:
            body = {
                "short_description": f"[evalharness] {alert.summary}"[:160],
                "description": "\n".join(
                    x
                    for x in (
                        alert.description,
                        f"Labels: {labels}" if labels else "",
                        f"First step: {alert.first_step}" if alert.first_step else "",
                        f"Started: {alert.started}" if alert.started else "",
                        f"Open: {alert.link}" if alert.link else "",
                    )
                    if x
                ),
                "urgency": URGENCY.get(alert.severity, "2"),
                "impact": URGENCY.get(alert.severity, "2"),
                "correlation_id": alert.key,
                "correlation_display": "evalharness",
                **({"assignment_group": self.group} if self.group else {}),
            }
            status, answer = self.post(self.base, "POST", body, self.headers)
        if status >= 300:
            raise SinkError(f"ServiceNow answered {status}: {answer}")


def relay(alerts: Iterable[Alert], sinks: Iterable[AlertSink]) -> list[str]:
    """Send every alert to every sink; return what failed, so one broken
    target never stops the others."""
    failed = []
    targets = list(sinks)
    for a in alerts:
        for s in targets:
            try:
                s.send(a)
            except Exception as e:  # noqa: BLE001  (report and carry on)
                failed.append(f"{s.name}: {a.rule}: {e}")
    return failed
