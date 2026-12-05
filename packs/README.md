# Content packs: dashboards, alerts and metric definitions

These files go into the tools you already run. evalharness has no UI, database
or semantic engine of its own; it ships what to put in yours. Every file is
generated from the definitions in `src/evalharness` (`scripts/build_packs.py`),
and a test fails if a checked-in file no longer matches them, so the board, the
alerts and the semantic layer always mean the same thing by "tool error rate".

| File | Load it into | What it gives you |
|---|---|---|
| `grafana/agent-health.json` | Grafana: Dashboards → Import; pick your Prometheus | The board over Prometheus: is it working, is it fast, what do the checks say, which conversations to open |
| `azure/workbook.json` | Azure Monitor Workbooks (Advanced editor → Gallery template) | The same board over App Insights, for agents that use OTel GenAI span names |
| `azure/workbook-agent-harness.json` | Same | For agents built on the reference agent harness (`agent.turn`, `agent.tool` spans) |
| `azure/workbook.arm.json` | `az deployment group create … --parameters workspaceResourceId=<id>` | The workbook as a deployable resource |
| `azure/alerts.arm.json` | `az deployment group create … --parameters workspaceResourceId=<id> actionGroupId=<id>` | 7 Azure Monitor log alert rules |
| `prometheus/evalharness.rules.yml` | Prometheus `rule_files` | The same 7 alert rules |
| `prometheus/alertmanager.example.yml` | Alertmanager (merge into yours) | Pages to Teams (`msteamsv2`), tickets to ServiceNow through `scripts/alert_relay.py` |
| `cube/evalharness.yml` | Cube's `model/` folder | 3 cubes, 26 measures: steps, verdicts, model spend |
| `databricks/*_metrics.sql` | A Databricks SQL warehouse | 3 Metric Views with the same measures, for Genie and AI/BI |

## What the board shows

Four rows, each one question an ops person asks:

1. **Is it working?** Turns, failed turns (now and over time), tool and model error rates.
2. **Is it fast enough?** Turn response time (p50, p95, p99), where the time goes, slowest tools and models.
3. **What do the checks say?** Failures among the conversations each rule could judge, over time; the share it **could not** judge; verdicts by outcome.
4. **Which conversations should someone open?** The slowest turns and the six saved questions (under-escalations, promises not kept, …). Prometheus keeps only totals, so in Grafana these panels say where to open them (your trace store, or the MCP server's `top_findings`).

## The alert rules

| Rule | When | Severity |
|---|---|---|
| `turns_failing` | More than 5% of turns failed in 15 minutes | page |
| `tool_failing` | More than 20% of one tool's calls failed in 15 minutes | ticket |
| `turns_slow` | 95th percentile turn above 30 seconds | ticket |
| `rule_failing` | More than 10% of a rule's judged conversations failed in an hour | ticket |
| `checks_blind` | A rule could not judge more than 25% of its conversations | ticket |
| `rule_sliding` | A rule's failure rate rose three days running | ticket |
| `checks_stopped` | Turns ran for an hour but no verdict was written | page |

**One difference on Azure.** Azure log alerts look back two days at most, so
`rule_sliding` can't be written as an Azure query. Run `scripts/daily_rules.py`
hourly beside the eval worker. It works the rule out from the verdicts and writes
an `evalharness.alert` event, and the Azure rule fires on that event.
Prometheus runs the rule natively.

## How these were proved (5 Dec 2026)

- **Numbers.** Every metric and score was checked in three places against the same plain-Python answer: in DuckDB (SQL), in Prometheus's `promtool` (PromQL), and on a live App Insights workspace (KQL: 11 of 11 the same).
- **Alerts.** Each rule is tested in `promtool` with a case that fires and a case that stays quiet (15 cases). On App Insights, all 8 alert queries, pinned to the send time, fired exactly where the reference said. All 7 Azure rules were created by Azure Resource Manager and then deleted.
- **Loaded in the real tools.** The Grafana board was imported into Grafana 13.3.2 over a backfilled Prometheus 3, and all 19 panel queries returned data. The rule file loaded in Prometheus with 7 of 7 rules healthy. The workbook was deployed to Azure, and all 20 of its queries ran.
- **Semantic layer.** Every Cube and Metric View measure is one SQL expression, run in DuckDB against the same reference answers.
- **Not yet run live:** Cube itself, a Databricks warehouse (the CLI login had expired), Alertmanager's `amtool` (the download timed out), and a real Teams channel or ServiceNow instance. Those sinks are tested against recorded API shapes.

Run records: `docs/runs/insights-*-2026-12-05.json`.

## Notes for Grafana 13

Grafana 13 (Homebrew) ships without the Prometheus data source plugin. Install
it with `grafana cli plugins install prometheus` before importing the board.
