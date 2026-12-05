"""Alert rules: each fires when it should and stays quiet when it shouldn't,
proved in Prometheus's own rule engine (`promtool test rules`). The KQL
versions are checked here as text and live on App Insights
(scripts/insights_on_app_insights.py)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from evalharness import alerting, metrics, scores
from evalharness.metrics import TOOL, TURN, Call
from evalharness.report import Verdict

promtool = pytest.mark.skipif(shutil.which("promtool") is None, reason="promtool not installed")


def turn(seconds: float = 1.0, *, failed: bool = False, tool: str = "") -> Call:
    kind = TOOL if tool else TURN
    return Call(kind, "claims", "", tool, failed, seconds, 0.0, "c", "t")


def verdict(label: str, rule: str = "escalation") -> Verdict:
    return Verdict(at=0.0, rule=rule, check="decision_vs_should", label=label, agent="claims")


def per_minute(calls: list[Call], verdicts: list[Verdict]) -> dict[str, float]:
    """Each counter grows by this much every minute: the records happen again
    each minute, so every rate stays the same throughout."""
    return {**metrics.counters(calls), **scores.counters(verdicts)}


def growing(increments: dict[str, float], minutes: int) -> list[dict[str, str]]:
    return [{"series": s, "values": f"0+{inc!r}x{minutes}"} for s, inc in increments.items()]


def daily(by_day: list[list[Verdict]], hours_per_day: int = 24) -> list[dict[str, str]]:
    """Hourly samples; each day the verdict counter grows at that day's mix."""
    series: dict[str, list[float]] = {}
    days = len(by_day)
    for vs in by_day:
        for name in scores.counters(vs):
            series.setdefault(name, [0.0] * (days * hours_per_day + 1))
    for name, values in series.items():
        total = 0.0
        for h in range(1, days * hours_per_day + 1):
            total += scores.counters(by_day[(h - 1) // hours_per_day]).get(name, 0.0)
            values[h] = total
    return [{"series": n, "values": " ".join(repr(x) for x in v)} for n, v in series.items()]


def mix(fails: int, passes: int) -> list[Verdict]:
    return [verdict("fail")] * fails + [verdict("pass")] * passes


CASES: list[tuple[str, str, list[dict[str, str]], str, str, list[dict[str, str]]]] = [
    # (case, rule, input series, interval, eval time, the alerts expected: their labels)
    (
        "turns failing",
        "turns_failing",
        growing(per_minute([turn(failed=True)] * 2 + [turn()] * 8, []), 60),
        "1m",
        "40m",
        [{"gen_ai_agent_name": "claims"}],
    ),
    (
        "turns fine",
        "turns_failing",
        growing(per_minute([turn()] * 99 + [turn(failed=True)], []), 60),
        "1m",
        "40m",
        [],
    ),
    (
        "tool failing",
        "tool_failing",
        growing(
            per_minute(
                [turn(tool="refund", failed=True), turn(tool="refund"), turn(tool="lookup")], []
            ),
            60,
        ),
        "1m",
        "40m",
        [{"gen_ai_tool_name": "refund"}],
    ),
    (
        "tools fine",
        "tool_failing",
        growing(per_minute([turn(tool="refund")] * 9 + [turn(tool="refund", failed=True)], []), 60),
        "1m",
        "40m",
        [],
    ),
    (
        "turns slow",
        "turns_slow",
        growing(per_minute([turn(50.0)] * 5, []), 60),
        "1m",
        "40m",
        [{"gen_ai_agent_name": "claims"}],
    ),
    ("turns quick", "turns_slow", growing(per_minute([turn(2.0)] * 5, []), 60), "1m", "40m", []),
    (
        "rule failing",
        "rule_failing",
        growing(per_minute([], mix(2, 8)), 150),
        "1m",
        "2h",
        [{"evalharness_rule": "escalation"}],
    ),
    ("rule fine", "rule_failing", growing(per_minute([], mix(1, 19)), 150), "1m", "2h", []),
    (
        "checks blind",
        "checks_blind",
        growing(per_minute([], [verdict("skip")] * 3 + mix(0, 7)), 180),
        "1m",
        "2h30m",
        [{"evalharness_rule": "escalation"}],
    ),
    (
        "checks seeing",
        "checks_blind",
        growing(per_minute([], [verdict("skip")] + mix(0, 9)), 180),
        "1m",
        "2h30m",
        [],
    ),
    (
        "score slid three days",
        "rule_sliding",
        daily([mix(1, 9), mix(2, 8), mix(3, 7), mix(4, 6)]),
        "1h",
        "96h",
        [{"evalharness_rule": "escalation"}],
    ),
    (
        "score slid then held",
        "rule_sliding",
        daily([mix(1, 9), mix(2, 8), mix(3, 7), mix(3, 7)]),
        "1h",
        "96h",
        [],
    ),
    (
        "score rose",
        "rule_sliding",
        daily([mix(4, 6), mix(3, 7), mix(2, 8), mix(1, 9)]),
        "1h",
        "96h",
        [],
    ),
    (
        "checks stopped",
        "checks_stopped",
        growing(per_minute([turn()] * 4, []), 120)
        + [{"series": next(iter(scores.counters([verdict("pass")]))), "values": "5x120"}],
        "1m",
        "90m",
        [{}],
    ),
    (
        "checks running",
        "checks_stopped",
        growing(per_minute([turn()] * 4, [verdict("pass")]), 120),
        "1m",
        "90m",
        [],
    ),
]


def rule_file(tmp_path: Path) -> Path:
    """The shipped rules without annotations: the test is about when they
    fire; `promtool check rules` checks the annotation templates."""
    rules = alerting.prometheus_rules()
    for r in rules["groups"][0]["rules"]:
        r.pop("annotations")
    path = tmp_path / "rules.yml"
    path.write_text(yaml.safe_dump(rules, sort_keys=False, width=10_000))
    return path


@promtool
@pytest.mark.parametrize(
    ("case", "rule", "series", "interval", "at", "expected"), CASES, ids=[c[0] for c in CASES]
)
def test_the_rule_fires_only_when_it_should(
    tmp_path: Path,
    case: str,
    rule: str,
    series: list[dict[str, str]],
    interval: str,
    at: str,
    expected: list[dict[str, str]],
) -> None:
    severity = alerting.BY_ID[rule].severity
    test: dict[str, Any] = {
        "rule_files": [str(rule_file(tmp_path))],
        "evaluation_interval": "1m",
        "tests": [
            {
                "interval": interval,
                "input_series": series,
                "alert_rule_test": [
                    {
                        "eval_time": at,
                        "alertname": rule,
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    **labels,
                                    "severity": severity,
                                    "source": "evalharness",
                                }
                            }
                            for labels in expected
                        ],
                    }
                ],
            }
        ],
    }
    path = tmp_path / "test.yml"
    path.write_text(yaml.safe_dump(test, sort_keys=False, width=10_000))
    run = subprocess.run(["promtool", "test", "rules", str(path)], capture_output=True, text=True)
    assert run.returncode == 0, case + "\n" + run.stdout + run.stderr


@promtool
def test_the_shipped_rule_file_is_valid(tmp_path: Path) -> None:
    path = tmp_path / "evalharness.rules.yml"
    path.write_text(alerting.prometheus_yaml())
    run = subprocess.run(["promtool", "check", "rules", str(path)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr


def test_every_rule_has_a_test_that_fires_and_one_that_stays_quiet() -> None:
    fires = {c[1] for c in CASES if c[5]}
    quiet = {c[1] for c in CASES if not c[5]}
    assert fires == quiet == set(alerting.BY_ID)


@pytest.mark.parametrize(
    ("rule", "has"),
    [
        ("turns_failing", ["ago(15m)", "| where rate > 0.05"]),
        ("turns_slow", ["| where p95 > 30"]),
        ("rule_failing", ["ago(60m)", "| where rate > 0.1"]),
        (
            "rule_sliding",
            [
                "startofday(ago(3d))",
                "bin(TimeGenerated, 1d)",
                "prev(rule, 3)",
                "prev(rate, 2) > prev(rate, 3)",
            ],
        ),
        ("checks_stopped", ["let steps = toscalar(", "where steps > 0 and verdicts == 0"]),
    ],
)
def test_kql_text(rule: str, has: list[str]) -> None:
    text = alerting.kql(alerting.BY_ID[rule])
    for h in has:
        assert h in text


def test_the_azure_template_has_one_log_alert_per_rule() -> None:
    t = alerting.azure_rules()
    names = [r["tags"]["evalharness-rule"] for r in t["resources"]]
    assert names == [r.id for r in alerting.RULES]
    for r in t["resources"]:
        p = r["properties"]
        assert p["scopes"] == ["[parameters('workspaceResourceId')]"]
        assert p["criteria"]["allOf"][0]["threshold"] == 0
        assert p["severity"] in (1, 3)
