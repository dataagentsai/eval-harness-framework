"""Metric definitions: one question written once, asked in three languages,
checked to give the same number. Every query and number on the page comes
from running evalharness.metrics when the page is built."""

import json
from html import escape

from kit import arrow, box, fig, note, table, text
from live import ROOT
from reg import link, page, review, status

from evalharness import ops_catalog
from evalharness.metrics import (
    BY_ID,
    GENAI,
    HARNESS,
    METRICS,
    MODEL,
    SERIES,
    TOOL,
    TURN,
    answer,
    bucket_quantile,
    calls,
    kql,
    promql,
    quantile,
    sql,
)
from evalharness.traces import OtlpFile

W, H = 1240, 420
RECORDED = ROOT / "tests" / "fixtures" / "otlp" / "pydantic_ai_refunds.jsonl"
LIVE = ROOT / "docs" / "runs" / "metrics-app-insights-2026-11-16.json"
HOW = {"count": "how many", "rate": "what share failed", "quantiles": "how long (typical, slow, slowest)",
       "seconds": "total time", "top": "the slowest few, to open"}


def drawing():
    writers = [("KQL", "App Insights", "bxg"), ("PromQL", "Prometheus", "bxs"), ("SQL", "a table of calls", "bxg")]
    out = [
        box(20, 130, 270, 150, "One metric", ["what to count: turns", "how: the share that failed", "split by: agent"], "solid"),
        box(950, 130, 270, 150, "The same number?", ["worked out in plain Python", "from the same traces:", "every query must match it"], "bx"),
    ]
    for i, (name, store, kind) in enumerate(writers):
        y = 30 + 125 * i
        out += [
            arrow(290, 205, 360, y + 45),
            box(360, y, 230, 90, f"{name} writer", ["turns it into", f"{name}"], kind),
            arrow(590, y + 45, 660, y + 45),
            box(660, y, 220, 90, store, ["runs the query"], "bx"),
            arrow(880, y + 45, 950, 205),
        ]
    out.append(text(20, 400, "Green: the query was run for real and matched. Butter: run in Prometheus's own checker, not yet on a live Prometheus.", "sm"))
    return "".join(out)


def pre(code):
    return f"<pre>{escape(code)}</pre>"


@page("arch-metrics", "One question, three languages", "arch",
      "A question is written once as a metric, then asked in each store's own language and checked to give the same number.",
      short="One question, three languages")
def arch_metrics():
    m = BY_ID["turn_error_rate"]
    recorded = calls(OtlpFile(RECORDED).spans(), GENAI)
    live = json.loads(LIVE.read_text())
    asked = {q for x in METRICS for q in x.questions}
    slow = [2.0, 4.0, 9.0, 1.5]
    return f"""
<div class="text">
<p>An ops lead asks: <i>“what share of turns failed in the last 15 minutes, for each agent?”</i>
On Azure that is a KQL query. On Prometheus it is a PromQL expression. On a
warehouse it is SQL. Three teams writing it three times will get three slightly
different numbers, and nobody will know which is right.</p>
<p>So we write the question <b>once</b>, as a small recipe called a metric. It says
three things and names no tool: <b>what to count</b>, <b>how</b>, and <b>what to split it by</b>.
A writer for each language turns the recipe into a query. A test then proves every
query gives the number that plain Python gives on the same traces.</p>
</div>
{fig(W, H, drawing(), "One metric, three query writers, three stores, one reference answer",
     "The metric is the only thing a person writes. The queries are generated, so they can't drift apart.").replace("<figure>", '<figure class="big">', 1)}
<h2>The {len(METRICS)} metrics so far</h2>
{table(["Metric", "What it counts", "How", "Split by", "Answers"], [
    [f"<code>{x.id}</code>", ", ".join(k + "s" if k == TURN else k + " calls" for k in x.kinds), HOW[x.measure],
     ", ".join("step" if d == "kind" else d for d in x.by) or "—",
     ", ".join(link("cat-ops", q) for q in x.questions) or "—"] for x in METRICS])}
<div class="text"><p>They cover {len(asked)} of the {len(ops_catalog.CATALOG)} {link("cat-ops", "ops questions")}:
the ones about errors and speed. The rest are still to write.</p></div>
<h2>Try it: one metric, three queries</h2>
<div class="text"><p>This is <code>{m.id}</code>, written by the three writers when this page was built.</p></div>
<h3>KQL, for App Insights</h3>
{pre(kql(m, GENAI))}
<h3>PromQL, for Prometheus</h3>
{pre(promql(m)["rate"])}
<h3>SQL, for a table of call records</h3>
{pre(sql(m))}
<div class="text"><p>On the recorded traces used in this tutorial ({len(recorded)} steps from a refund agent),
all three ways give:</p></div>
{table(["Metric", "Group", "Answer"], [
    [f"<code>{mid}</code>", " / ".join(k) or "all", ", ".join(f"{n} = {v:.4g}" for n, v in vals.items())]
    for mid in ("turn_error_rate", "tool_error_rate", "time_by_step")
    for k, vals in sorted(answer(BY_ID[mid], recorded).items())])}
<h2>How we know they agree</h2>
{table(["Language", "How it is checked", "State"], [
    ["SQL", "Run in DuckDB on two sets of traces; every metric must equal the reference", status(True, "runs in the test suite")],
    ["PromQL", "Run in <code>promtool</code>, Prometheus's own checker, on counters added up from the same traces", status(True, "runs in the test suite; not yet on a live Prometheus")],
    ["KQL", f"Run on the claims agent's live App Insights: {live['calls']} steps, {sum(1 for x in live['metrics'] if x['same'])} of {len(live['metrics'])} metrics the same as the reference", status(True, "run on 16 Nov 2026, on test traffic")],
    ["CloudWatch Logs Insights", "—", status(False)],
])}
{note("What the live run taught us", "<ul><li><code>kind</code> is a reserved word in KQL. The first query failed to parse; the column is now called <code>step</code>.</li><li>App Insights keeps the conversation id in a column of its own (<code>SessionId</code>), not with the other attributes. All 104 turns had it there. Our reader only looked among the attributes, which is why an earlier run reported “no conversation ids”. The reader now reads the column.</li><li>Azure stores a step's length in whole milliseconds, so sums match to the millisecond, not beyond.</li></ul>")}
<h2>Percentiles from counters are estimates</h2>
<div class="text"><p>A detail store keeps every step's time, so it can give the exact middle value.
A number store keeps only how many steps fell into each time bucket (up to 1 second,
up to 2.5 seconds, and so on), so it can only say which bucket the answer is in.
Take four turns that took {", ".join(f"{x:g}" for x in slow)} seconds:</p></div>
{table(["", "Typical (p50)", "Slow (p95)"], [
    ["From every step's time (detail store)", f"{quantile(sorted(slow), 0.5):g} s", f"{quantile(sorted(slow), 0.95):g} s"],
    ["From bucket counts (number store)", f"{bucket_quantile(0.5, slow):g} s", f"{bucket_quantile(0.95, slow):g} s"],
])}
<div class="text"><p>Counts, rates and totals are exact in both. Only percentiles differ, and a
dashboard should say which kind it is showing.</p></div>
<h2>Two things that differ between agents</h2>
<div class="text"><p>The recipe stays the same. These two are named in the binding, not assumed:</p></div>
{table(["", "OpenTelemetry GenAI conventions", "The reference agent harness"], [
    ["A turn is", f"a span whose operation is <code>{GENAI.kinds[TURN].operation}</code>", f"a span named <code>{HARNESS.kinds[TURN].names[0]}</code>"],
    ["A model call is", f"operation <code>{GENAI.kinds[MODEL].operation}</code>", f"<code>{HARNESS.kinds[MODEL].names[0]}</code>"],
    ["A tool call is", f"operation <code>{GENAI.kinds[TOOL].operation}</code>", " or ".join(f"<code>{n}</code>" for n in HARNESS.kinds[TOOL].names)],
    ["A turn failed when", "the span has an error status", f"error status, or <code>{HARNESS.kinds[TURN].failed_attr}</code> is <code>{HARNESS.kinds[TURN].failed_values[0]}</code>"],
    ["The agent's name is", f"<code>{GENAI.agent}</code>", "the service that sent the span"],
    ["The conversation is", f"<code>{GENAI.conversation}</code>", f"<code>{HARNESS.conversation}</code>"],
])}
<div class="text"><p>The counters need a name too. The default is the GenAI conventions' duration
histogram, <code>{SERIES.duration}</code>, labelled by step, agent, model, tool and error.</p></div>
<h2>Not built yet</h2>
{table(["Piece", "Why it matters"], [
    ["A Collector setup that adds up exactly these counters", "Until then the PromQL is proven on counters we add up ourselves, not on a real Collector's"],
    ["A run against a live Prometheus", "The last proof for the number store"],
    ["Writers for CloudWatch and Langfuse", "The AWS and open-stack detail stores"],
    ["“Against normal” for the failure rate (question A1)", "Today's rate next to the usual rate, so a spike stands out"],
    [f"Metrics for the other {len(ops_catalog.CATALOG) - len(asked)} questions", "Cost, safety, changes and usage come next"],
    ["The Grafana board", "Built from these same metrics, one panel each"],
])}
{review("arch-metrics", "One question, three languages", [
    "The counters are named after the GenAI conventions' duration histogram. Is that the name you want clients to see, or should we use the name the Collector's own span-metrics step produces? My suggestion: keep the conventions' name and let the binding override it.",
    "What comes next: the Grafana board for these nine metrics, or metrics for cost (group C)? My suggestion: the board first, so there is something to show.",
])}
<p class="deeper">Source: <code>src/evalharness/metrics.py</code>; tests in <code>tests/test_metrics.py</code>; the live run is <code>scripts/metrics_on_app_insights.py</code>, saved in <code>docs/runs/</code>.</p>
"""

