"""A small webhook relay: Alertmanager or Azure Monitor in, ServiceNow and Teams out.

Alertmanager posts to Teams by itself; neither tool keeps one ServiceNow
incident per problem. Point Alertmanager's `webhook_configs` (or an Azure
action group's webhook, common alert schema on) at this relay:

    SERVICENOW_INSTANCE=https://<you>.service-now.com SERVICENOW_TOKEN=... \\
    TEAMS_WEBHOOK=https://... .venv/bin/python scripts/alert_relay.py --port 9095

    POST /alertmanager   an Alertmanager webhook body
    POST /azure          an Azure Monitor common-alert-schema body

Set RELAY_TOKEN to require `Authorization: Bearer <token>` on every call.
It keeps nothing: each alert is sent on and forgotten.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from evalharness.sinks.alerts import (
    AlertSink,
    ServiceNow,
    Teams,
    from_alertmanager,
    from_azure_monitor,
    relay,
)

READERS = {"/alertmanager": from_alertmanager, "/azure": from_azure_monitor}


def sinks_from_env() -> list[AlertSink]:
    out: list[AlertSink] = []
    if os.environ.get("SERVICENOW_INSTANCE"):
        out.append(
            ServiceNow(
                os.environ["SERVICENOW_INSTANCE"],
                token=os.environ.get("SERVICENOW_TOKEN", ""),
                user=os.environ.get("SERVICENOW_USER", ""),
                password=os.environ.get("SERVICENOW_PASSWORD", ""),
                assignment_group=os.environ.get("SERVICENOW_GROUP", ""),
            )
        )
    if os.environ.get("TEAMS_WEBHOOK"):
        out.append(Teams(os.environ["TEAMS_WEBHOOK"]))
    return out


def handler(sinks: list[AlertSink], token: str) -> type[BaseHTTPRequestHandler]:
    class Relay(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802  (the standard library's name)
            if token and not hmac.compare_digest(
                self.headers.get("Authorization", ""), f"Bearer {token}"
            ):
                self._answer(401, {"error": "unauthorised"})
                return
            read = READERS.get(self.path)
            if read is None:
                self._answer(404, {"error": f"post to one of {sorted(READERS)}"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload: Any = json.loads(self.rfile.read(min(length, 1_000_000)))
                alerts = read(payload)
            except (ValueError, AttributeError) as e:
                self._answer(400, {"error": f"not a {self.path[1:]} webhook body: {e}"})
                return
            failed = relay(alerts, sinks)
            self._answer(502 if failed else 200, {"alerts": len(alerts), "failed": failed})

        def _answer(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Relay


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9095)
    a = ap.parse_args()
    sinks = sinks_from_env()
    if not sinks:
        raise SystemExit("set SERVICENOW_INSTANCE and/or TEAMS_WEBHOOK")
    print(f"relay on http://{a.host}:{a.port} -> {[s.name for s in sinks]}")
    ThreadingHTTPServer(
        (a.host, a.port), handler(sinks, os.environ.get("RELAY_TOKEN", ""))
    ).serve_forever()


if __name__ == "__main__":
    main()
