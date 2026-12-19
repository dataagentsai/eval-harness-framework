# ruff: noqa: E501  (a data table; one question per line reads best)
"""Which of the open ops questions Microsoft's own tools already answer.

Phase 0 of T-168, for the Azure stack (Application Insights and Foundry), from
their current documentation as read on 19 Dec 2026. **Not tested against the
live services.** Three verdicts, by what Azure answers natively:

- `adopt`  Azure answers it: point at its screen, build nothing;
- `thin`   the data is there and a built-in view gets part of the way: point at
           the screen and build only what `missing` says;
- `build`  Azure does not answer it: ours.

The full table, for the other platforms too, is `docs/ops-questions-native.json`.
"""

from __future__ import annotations

from dataclasses import dataclass

ADOPT, THIN, BUILD = "adopt", "thin", "build"
VERDICTS = (ADOPT, THIN, BUILD)


@dataclass(frozen=True)
class Native:
    verdict: str
    screen: str
    """Where Azure answers it, in its own words."""
    missing: str
    """What it does not cover; empty when `adopt`."""
    url: str


AZURE: dict[str, Native] = {
    "A1": Native(
        "thin",
        "Foundry agent Monitor tab (run success rate, errors) + App Insights Agents view; alerts preview",
        "Dashboard compares to prior period; no built-in 'vs normal' baseline for 15 min window (use alert rule/KQL)",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/how-to-monitor-agents-dashboard",
    ),
    "A2": Native(
        "adopt",
        "Azure Monitor metrics on Foundry/OpenAI resource: Azure OpenAI Requests by status code (429), TTFT, Time to Response; alertable",
        "Only model-deployment side; non-Azure providers not covered",
        "https://learn.microsoft.com/azure/foundry/openai/monitor-openai-reference",
    ),
    "A4": Native(
        "thin",
        "Azure Monitor metric Normalized Time to First Byte and Time to Response per deployment",
        "No queue-depth view; TTFT per agent run only in voice dashboards; Time to Response not on Standard",
        "https://learn.microsoft.com/azure/foundry/openai/monitor-openai-reference",
    ),
    "A5": Native(
        "thin",
        "Foundry Monitor tab agent version filter; immutable agent versions; App Insights Application Map/failures",
        "No deploy-marker overlay for agents; before/after comparison is manual (time range + version filter)",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/how-to-monitor-agents-dashboard",
    ),
    "B2": Native(
        "thin",
        "Foundry Traces / Trace Replay waterfall (Trajectories view); App Insights end-to-end transaction view",
        "No aggregate breakdown of time by model/tool/retrieval; per-trace only unless KQL/workbook",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/trace-agent-replay",
    ),
    "B4": Native(
        "thin",
        "App Insights Agents view 'traces with Gen AI errors'; KQL on error.type/duration",
        "No dedicated timeout/truncation metric; needs KQL on error.type and finish reasons",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "B5": Native(
        "thin",
        "Azure Monitor Normalized TTFT metric per deployment; voice agents show TTFT charts in Foundry",
        "Not in standard agent dashboard; no target/SLO tracking built in beyond a metric alert",
        "https://learn.microsoft.com/azure/foundry/openai/monitor-openai-reference",
    ),
    "C1": Native(
        "thin",
        "Foundry Fleet/Cost page (Azure Cost Management) + FoundryModelEstimatedCost metric; Azure Cost Mgmt budgets",
        "Budget on-track view is Cost Management, not Foundry; lag 8-24h; per-agent only for tokens",
        "https://learn.microsoft.com/azure/foundry/control-plane/monitor-fleet",
    ),
    "C2": Native(
        "build",
        "Tokens/cost per agent exist; no outcome concept",
        "Cost per resolved task needs outcome labelling and custom join; customer/feature dimension is custom",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/how-to-monitor-agents-dashboard",
    ),
    "C3": Native(
        "thin",
        "App Insights Agents search sorted by 'Most tokens used', open transaction details",
        "Ranks by tokens, not dollars; top-20 by cost needs KQL with price table",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "C4": Native(
        "thin",
        "Token charts, error views, traces; Foundry Insights",
        "No waste classification (retries/loops/oversized context); needs custom KQL",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "C5": Native(
        "adopt",
        "App Insights Agent details Dashboard: 'Tokens per agent invocation' over time",
        "Per invocation, not per conversation (group by conversation.id needs KQL)",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "C6": Native(
        "adopt",
        "App Insights Token consumption: cached vs uncached input, Cache ratio, Repeated input avoided; metric Prompt Token Cache Match Rate",
        "Dollar savings not computed; match-rate metric only PTU deployments",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "C7": Native(
        "thin",
        "Foundry model comparison/evals, agent optimizer (model selection), model leaderboard",
        "No automatic analysis of production traffic for cheaper-model fit; needs eval replay of traces",
        "https://learn.microsoft.com/azure/foundry/agents/concepts/agent-optimizer-overview",
    ),
    "D1": Native(
        "adopt",
        "App Insights Agents view: Tool Calls tile (counts, durations, errors) with trace drilldown",
        "Error text breakdown needs trace drill or KQL",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "D3": Native(
        "thin",
        "Foundry agent evaluators for tool call accuracy / tool input accuracy (continuous evaluation)",
        "Scored on sampled traffic, not a count of every invalid call; schema validation errors need KQL",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/continuous-scheduled-evaluation",
    ),
    "D4": Native(
        "thin",
        "App Insights Application Map and dependency failures if tool backends are instrumented",
        "Needs downstream instrumentation; not agent-specific; remote MCP/tools opaque unless traced",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "D6": Native(
        "thin",
        "Foundry red teaming Prohibited actions evaluator; guardrail tool controls; tool-call spans in traces",
        "No runtime allow-list violation report out of box; prohibited-actions eval is test-time/sampled",
        "https://learn.microsoft.com/azure/foundry/concepts/evaluation-evaluators/risk-safety-evaluators",
    ),
    "E1": Native(
        "thin",
        "App Insights Agent runs/tool-call counts; trace spans",
        "No steps-per-task distribution or outlier view built in; KQL on child spans",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "E2": Native(
        "thin",
        "Trace Replay trajectories to spot repeats; Foundry task-adherence/efficiency evaluators",
        "No automatic loop detection; KQL counting repeated execute_tool per trace",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/trace-agent-replay",
    ),
    "E3": Native(
        "build",
        "Only raw spans/status",
        "No step-limit metric; max-iteration hit needs custom attribute and KQL",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/trace-agent-setup",
    ),
    "E4": Native(
        "build",
        "Conversations list in Foundry Traces; task-completion evaluator on samples",
        "No abandoned/unfinished status or funnel; needs custom definition",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/trace-agent-setup",
    ),
    "E8": Native(
        "adopt",
        "Foundry Trace Replay Trajectories/Graph view; App Insights transaction details; multi-agent spans via gen_ai.agent.name",
        "Break point still identified by reading trace, not auto-flagged",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/trace-agent-replay",
    ),
    "F1": Native(
        "thin",
        "Foundry continuous evaluation (task completion/adherence); Copilot Studio resolution/escalation rates only for Copilot Studio",
        "No 'resolved without human' metric for custom/Foundry agents",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/continuous-scheduled-evaluation",
    ),
    "F2": Native(
        "thin",
        "Foundry trace annotations/human evaluation; OTel user-feedback event attached to traces",
        "No built-in thumbs/rating trend chart for custom apps (Copilot Studio has one)",
        "https://learn.microsoft.com/azure/foundry-classic/how-to/develop/trace-agents-sdk#attach-user-feedback-to-traces",
    ),
    "F6": Native(
        "thin",
        "Foundry evaluators (e.g. task adherence, custom LLM judge) via continuous evaluation",
        "No built-in refusal-rate metric; custom evaluator needed",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/continuous-scheduled-evaluation",
    ),
    "F7": Native(
        "build",
        "Evaluation results per sample; Foundry Insights tab",
        "No topic clustering of weak queries built in; needs custom clustering",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/continuous-scheduled-evaluation",
    ),
    "G1": Native(
        "adopt",
        "Azure Monitor Content Safety metrics (Blocked Volume, Harmful Volume Detected, Safety System Event) + guardrail annotations",
        "Per-agent breakdown limited; by deployment/category",
        "https://learn.microsoft.com/azure/foundry/openai/monitor-openai-reference",
    ),
    "G2": Native(
        "build",
        "Guardrail annotations detected/filtered only",
        "No false-positive labelling or review loop; needs human review and custom join",
        "https://learn.microsoft.com/azure/foundry/openai/concepts/content-filter-prompt-shields",
    ),
    "G3": Native(
        "adopt",
        "Guardrails Prompt Shields (user prompt/document attacks) metrics; red teaming agent jailbreak/XPIA scans; scheduled red team in Monitor tab",
        "'Got through' is only known via red-team scans/evals, not all prod traffic",
        "https://learn.microsoft.com/azure/foundry/openai/concepts/content-filter-prompt-shields",
    ),
    "G4": Native(
        "thin",
        "Foundry sensitive data leakage evaluator (preview), PII guardrail control; Azure Language PII",
        "PII in tool outputs/prompts across all traffic not a dashboard; sampled evaluation",
        "https://learn.microsoft.com/azure/foundry/concepts/evaluation-evaluators/risk-safety-evaluators",
    ),
    "G5": Native(
        "thin",
        "Red teaming High-risk/Irreversible actions taxonomy, prohibited actions evaluator; tool approval in Agent Service",
        "No prod report of unapproved risky actions; single-turn test-time focus",
        "https://learn.microsoft.com/azure/foundry/concepts/ai-red-teaming-agent",
    ),
    "G6": Native(
        "thin",
        "Metric Potential Abusive User Count (Content Safety); App Insights per-user KQL/anomaly alerts",
        "Needs user ids on spans; no built-in per-key anomaly view for agents",
        "https://learn.microsoft.com/azure/foundry/openai/monitor-openai-reference",
    ),
    "H1": Native(
        "thin",
        "Foundry Monitor tab version filter + evaluation trends; evaluations in CI/CD",
        "No automatic release-impact report across speed, cost and quality together",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/how-to-monitor-agents-dashboard",
    ),
    "H2": Native(
        "adopt",
        "Foundry agent version compare (config, chat output) and evaluation run comparison",
        "Production-traffic side by side is manual via version filter",
        "https://learn.microsoft.com/azure/foundry/agents/concepts/development-lifecycle",
    ),
    "H3": Native(
        "thin",
        "Azure Monitor metrics have ModelVersion dimension; span gen_ai.response.model",
        "No alert for silent version change; Azure auto-update versions announced in deployment settings only",
        "https://learn.microsoft.com/azure/foundry/openai/monitor-openai-reference",
    ),
    "I1": Native(
        "thin",
        "Foundry Monitor/Fleet agent runs and sessions; App Insights users/sessions/Usage blades",
        "Per-customer needs custom dimension; users/sessions only if ids emitted",
        "https://learn.microsoft.com/azure/foundry/control-plane/monitor-fleet",
    ),
    "I2": Native(
        "adopt",
        "Foundry Operations/Monitor invocations over time; App Insights Usage and metrics charts",
        "Hour-of-day heatmap needs workbook/KQL",
        "https://learn.microsoft.com/azure/foundry/control-plane/monitor-fleet",
    ),
    "I3": Native(
        "build",
        "Content visible in traces if captured",
        "No topic analysis/clustering built in (Foundry Insights covers agent issues, not topics)",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/trace-agent-setup",
    ),
    "I4": Native(
        "adopt",
        "Foundry Operations 'Assets with invocations' table, Fleet top invocations",
        "Features inside an agent need custom dimension",
        "https://learn.microsoft.com/azure/foundry/control-plane/monitor-operations",
    ),
    "J1": Native(
        "adopt",
        "App Insights Models tile and token consumption by model; Foundry Operations models; Azure Monitor ModelName/ModelVersion split",
        "Share-of-traffic percentage computed by eye or KQL",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "J2": Native(
        "build",
        "APIM AI gateway / Foundry model router telemetry if used",
        "No fallback-rate metric out of box; needs gateway logging or custom span attribute",
        "https://learn.microsoft.com/azure/foundry/openai/monitor-openai-reference",
    ),
    "J3": Native(
        "thin",
        "Token metrics per call; OTel gen_ai.usage tokens",
        "No context-window proximity or truncation metric; KQL against model limit",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "J4": Native(
        "thin",
        "OTel gen_ai.response.finish_reasons on spans; content filter annotations/metrics",
        "No built-in finish-reason breakdown chart; KQL",
        "https://learn.microsoft.com/azure/foundry/openai/monitor-openai-reference",
    ),
    "K1": Native(
        "thin",
        "App Insights Live metrics, ingestion sampling settings, Usage and estimated costs; SDK sampling config",
        "No agent-specific dropped-trace share; unknown if exposed in Agents view",
        "https://learn.microsoft.com/azure/azure-monitor/app/sampling-classic-api",
    ),
    "K2": Native(
        "build",
        "Agents view requires gen_ai.agent.name/id; missing agents simply absent",
        "No data-quality report of missing content/session/user ids; custom KQL",
        "https://learn.microsoft.com/azure/app-service/tutorial-ai-agent-monitoring-dotnet",
    ),
    "K4": Native(
        "thin",
        "App Insights transaction details/Application Map show linked operation_Id spans; Foundry trace tree",
        "No orphan-span or broken-link check; KQL on operation_ParentId",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "L1": Native(
        "adopt",
        "Foundry Traces with Conversation ID and Trace Replay User view; App Insights end-to-end transaction",
        "Content visible only if content recording enabled; lookup by customer needs user/session id",
        "https://learn.microsoft.com/azure/foundry/observability/how-to/trace-agent-replay",
    ),
    "L2": Native(
        "thin",
        "App Insights search/KQL by error.type and span; Foundry trace filters",
        "No find-similar-failure feature; Foundry Insights groups issues (not verified for all agents)",
        "https://learn.microsoft.com/azure/azure-monitor/app/agents-view",
    ),
    "L3": Native(
        "thin",
        "Azure Activity Log, agent version history, Resource Health; Monitor tab time range",
        "No unified change timeline correlated to incident; manual",
        "https://learn.microsoft.com/azure/foundry/agents/concepts/development-lifecycle",
    ),
}
