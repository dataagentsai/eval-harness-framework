"""The open-stack pack, loaded into real tools: Prometheus and Grafana, locally.

    .venv/bin/python scripts/insights_on_grafana.py --out docs/runs/insights-grafana.json

1. Writes known counters (the made calls and verdicts from the tests, repeating
   every minute for three hours) as OpenMetrics and backfills a fresh
   Prometheus with `promtool tsdb create-blocks-from openmetrics`.
2. Starts Prometheus on that data with the shipped rule file loaded, and
   checks every rule loaded with no evaluation error.
3. Starts Grafana with an empty home, adds Prometheus as a data source, and
   imports packs/grafana/agent-health.json through Grafana's own API.
4. Runs every panel's query through Grafana (`/api/ds/query`), with the
   dashboard's variables filled in, and records which returned data.

Everything runs in a temporary folder and is stopped at the end.
"""

from __future__ import annotations

import argparse
import base64
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from evalharness import metrics, scores  # noqa: E402
from test_metrics import MADE  # noqa: E402
from test_scores import VERDICTS  # noqa: E402

PROM, GRAF = 19090, 13000
AUTH = "Basic " + base64.b64encode(b"admin:admin").decode()


def openmetrics(now: float, minutes: int = 180) -> str:
    inc = {**metrics.counters(MADE), **scores.counters(VERDICTS)}
    lines = []
    for series, step in sorted(inc.items()):
        for k in range(minutes + 1):
            t = now - (minutes - k) * 60
            lines.append(f"{series} {step * k!r} {t:.0f}")
    return "\n".join(lines) + "\n# EOF\n"


def call(port: int, path: str, body: Any = None, method: str | None = None) -> Any:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=None if body is None else json.dumps(body).encode(),
        method=method or ("POST" if body is not None else "GET"),
        headers={"Content-Type": "application/json", "Authorization": AUTH},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310  (localhost)
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{path}: {e.code} {e.read().decode(errors='replace')[:500]}") from e


def wait(port: int, path: str, seconds: float = 90) -> None:
    end = time.time() + seconds
    while time.time() < end:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5):  # noqa: S310
                return
        except Exception:  # noqa: BLE001  (not up yet)
            time.sleep(1)
    raise TimeoutError(f"nothing answered on {port}{path}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument(
        "--plugins",
        type=Path,
        default=None,
        help="a Grafana plugins folder to start with. Grafana 13 (Homebrew) ships "
        "without the Prometheus data source: `grafana cli --pluginsDir DIR plugins "
        "install prometheus`",
    )
    a = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="insights-grafana-"))
    now = time.time() - 300  # backfilled blocks must end before Prometheus's head
    (tmp / "data.om").write_text(openmetrics(now))
    subprocess.run(
        [
            "promtool",
            "tsdb",
            "create-blocks-from",
            "openmetrics",
            str(tmp / "data.om"),
            str(tmp / "tsdb"),
        ],
        check=True,
        capture_output=True,
    )
    shutil.copy(ROOT / "packs/prometheus/evalharness.rules.yml", tmp / "rules.yml")
    (tmp / "prometheus.yml").write_text(
        "global: {evaluation_interval: 15s}\nrule_files: [rules.yml]\n"
    )
    procs = []
    report: dict[str, Any] = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        procs.append(
            subprocess.Popen(
                [
                    "prometheus",
                    f"--config.file={tmp / 'prometheus.yml'}",
                    f"--storage.tsdb.path={tmp / 'tsdb'}",
                    f"--web.listen-address=127.0.0.1:{PROM}",
                    "--storage.tsdb.retention.time=30d",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=tmp,
            )
        )
        grafana_home = Path(
            subprocess.check_output(["brew", "--prefix", "grafana"], text=True).strip()
        )
        share = grafana_home / "share/grafana"
        (tmp / "grafana.ini").write_text(
            f"[server]\nhttp_port = {GRAF}\nhttp_addr = 127.0.0.1\n"
            f"[paths]\ndata = {tmp / 'gdata'}\nlogs = {tmp / 'glogs'}\n"
            f"plugins = {tmp / 'gplugins'}\n"
            "[analytics]\nreporting_enabled = false\ncheck_for_updates = false\n"
            "[security]\nadmin_user = admin\nadmin_password = admin\n"
        )
        if a.plugins:
            shutil.copytree(a.plugins, tmp / "gplugins")
        procs.append(
            subprocess.Popen(
                ["grafana", "server", f"--homepath={share}", f"--config={tmp / 'grafana.ini'}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=tmp,
            )
        )
        wait(PROM, "/-/ready")
        time.sleep(70)  # the rule group evaluates once a minute
        groups = call(PROM, "/api/v1/rules")["data"]["groups"]
        rules = [
            {
                "rule": r["name"],
                "health": r["health"],
                "state": r.get("state"),
                **({"error": r["lastError"]} if r.get("lastError") else {}),
            }
            for g in groups
            for r in g["rules"]
        ]
        report["rules"] = rules  # `pending` = condition holds, waiting out its `for`
        print(
            f"prometheus: {sum(r['health'] == 'ok' for r in rules)}/{len(rules)} rules healthy; "
            f"states: { {r['rule']: r['state'] for r in rules} }"
        )

        wait(GRAF, "/api/health")
        ds = call(
            GRAF,
            "/api/datasources",
            {
                "name": "Prometheus",
                "type": "prometheus",
                "access": "proxy",
                "url": f"http://127.0.0.1:{PROM}",
                "uid": "prom-local",
            },
        )
        board = json.loads((ROOT / "packs/grafana/agent-health.json").read_text())
        imported = call(
            GRAF,
            "/api/dashboards/import",
            {
                "dashboard": board,
                "overwrite": True,
                "inputs": [
                    {
                        "name": "DS_PROMETHEUS",
                        "type": "datasource",
                        "pluginId": "prometheus",
                        "value": ds["datasource"]["uid"],
                    }
                ],
            },
        )
        report["imported"] = {
            "uid": imported.get("uid"),
            "title": imported.get("title"),
            "imported": imported.get("imported"),
        }
        saved = call(GRAF, f"/api/dashboards/uid/{imported['uid']}")["dashboard"]
        print(f"grafana: imported '{saved['title']}' with {len(saved['panels'])} panels")
        panels = []
        for p in saved["panels"]:
            for t in p.get("targets", []):
                expr = (
                    t["expr"]
                    .replace("$__rate_interval", "5m")
                    .replace("$__range", "1h")
                    .replace("$agent", ".*")
                )
                q = {
                    "refId": t["refId"],
                    "datasource": {"type": "prometheus", "uid": ds["datasource"]["uid"]},
                    "expr": expr,
                    "instant": t["instant"],
                    "range": t["range"],
                    "intervalMs": 60000,
                    "maxDataPoints": 100,
                }
                ans = call(
                    GRAF,
                    "/api/ds/query",
                    {
                        "queries": [q],
                        "from": str(int((now - 3600) * 1000)),
                        "to": str(int(now * 1000)),
                    },
                )
                res = ans["results"][t["refId"]]
                frames = [f for f in res.get("frames", []) if f.get("data", {}).get("values")]
                ok = "error" not in res and bool(frames)
                panels.append(
                    {
                        "panel": p["title"],
                        "ref": t["refId"],
                        "data": ok,
                        **({"error": res["error"]} if "error" in res else {}),
                    }
                )
                print(f"{'data' if ok else 'EMPTY':6} {p['title']} {t['refId']}")
        report["panels"] = panels
        report["text_panels"] = [p["title"] for p in saved["panels"] if p["type"] == "text"]
        ok = sum(x["data"] for x in panels)
        print(
            f"panel queries with data: {ok}/{len(panels)}; "
            "text panels pointing to the detail store: "
            f"{len(report['text_panels'])}"
        )
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                p.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    a.out.write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
