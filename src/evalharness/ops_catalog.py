# ruff: noqa: E501  (a data table of questions; one question per line reads best)
"""The ops question catalog: what an ops person wants answered from agent and
LLM traces, whichever tool the OpenTelemetry traces land in.

This is the specification for the saved questions and dashboard packs. Each
entry says what evidence it needs and whether it drills into one conversation;
which tools can answer it follows from that, by one rule (`answered_by`), not
by hand. Six entries are already built as saved questions in `questions.py`
and point at them by name.
"""

from __future__ import annotations

from dataclasses import dataclass

# What a question needs from the traces.
META = "meta"  # span metadata: times, status, model, token counts, tool name
CONTENT = "content"  # prompt and response text (often switched off)
VERDICT = "verdict"  # eval or guardrail results written as events
PRICE = "price"  # a price table, to turn tokens into money
OUTCOME = "outcome"  # whether the task was resolved
VERSION = "version"  # a release, prompt or model version tag on spans
FEEDBACK = "feedback"  # user ratings sent as events

NEEDS = {
    META: "Span metadata: times, status, model, token counts, tool name",
    CONTENT: "Prompt and response text (content capture on)",
    VERDICT: "Eval or guardrail results written as events",
    PRICE: "A price table to turn tokens into money",
    OUTCOME: "A resolved / not resolved signal per task",
    VERSION: "A release, prompt or model version tag on spans",
    FEEDBACK: "User ratings sent as events",
}

# Where traces and metrics land.
PROMETHEUS = "prometheus"
TRACE_STORES = ("langsmith", "langfuse", "app_insights")
BACKENDS = {
    "langsmith": "LangSmith",
    "langfuse": "Langfuse",
    "app_insights": "App Insights",
    PROMETHEUS: "Prometheus",
}

# Prometheus holds numbers (counts, rates, latency from span metrics), not
# conversations or text. These needs can become labels or counters there.
_NUMERIC = frozenset({META, PRICE, VERSION, OUTCOME, VERDICT, FEEDBACK})

GROUPS = {
    "A": "Is it working right now?",
    "B": "Speed",
    "C": "Cost",
    "D": "Tools and the systems they call",
    "E": "Agent behaviour",
    "F": "Quality and outcomes",
    "G": "Safety and security",
    "H": "Changes and regressions",
    "I": "Usage",
    "J": "Models and providers",
    "K": "Can we trust these answers?",
    "L": "Investigating an incident",
}


@dataclass(frozen=True)
class OpsQuestion:
    id: str
    """Group letter plus number, e.g. `C2`."""
    ask: str
    """The question in an ops person's words."""
    needs: frozenset[str]
    drill: bool = False
    """True when the answer is a list of conversations to open, not a number."""
    saved: str | None = None
    """The built saved question in `questions.py` that answers it, if any."""
    existing: str | None = None
    """Another built piece that answers it (the weekly report, cost rules)."""
    partly: bool = False
    """True when `existing` answers only part of the question."""

    @property
    def group(self) -> str:
        return self.id[0]

    @property
    def built(self) -> bool:
        return self.saved is not None or (self.existing is not None and not self.partly)

    @property
    def status(self) -> str:
        if self.built:
            return "built"
        return "partly" if self.existing else "not built"

    @property
    def built_by(self) -> str:
        if self.saved:
            return f"saved question {self.saved}"
        return self.existing or ""

    @property
    def total(self) -> bool:
        """True when the answer is a number about all traffic (a count, rate
        or trend), which counters can hold. False when it opens conversations
        or reads their words, which needs every span."""
        return not self.drill and self.needs <= _NUMERIC

    @property
    def answered_by(self) -> tuple[str, ...]:
        """Trace stores can answer anything; Prometheus only numbers about
        the whole population, never one conversation or its text."""
        return TRACE_STORES + ((PROMETHEUS,) if self.total else ())


def q(
    id: str,
    ask: str,
    *needs: str,
    drill: bool = False,
    saved: str | None = None,
    existing: str | None = None,
    partly: bool = False,
) -> OpsQuestion:
    return OpsQuestion(id, ask, frozenset(needs), drill, saved, existing, partly)


REPORT = "weekly report (report.py)"
COST_RULES = "cost rules (costs.py, llm-cost-explainer)"
METRIC = "metric (metrics.py): "


CATALOG: tuple[OpsQuestion, ...] = (
    # A · Is it working right now?
    q(
        "A1",
        "Is any agent failing right now? What's the error rate in the last 15 minutes against normal?",
        META,
        existing=METRIC + "turn_error_rate; the comparison with normal is not built",
        partly=True,
    ),
    q("A2", "Is the model provider slow, down or throttling us (429s, timeouts)?", META),
    q(
        "A3",
        "Which agent, tool or model is behind the current errors?",
        META,
        existing=METRIC + "turn_error_rate, model_error_rate, tool_error_rate",
    ),
    q("A4", "Are requests queuing, with time to first token going up?", META),
    q("A5", "Did anything start failing right after a deployment?", META, VERSION),
    # B · Speed
    q(
        "B1",
        "What's p50, p95 and p99 response time, per agent and per model?",
        META,
        existing=METRIC + "turn_seconds, model_seconds",
    ),
    q(
        "B2",
        "Where does the time go: model, tools, retrieval, or waiting?",
        META,
        existing=METRIC + "time_by_step; model and tools only",
        partly=True,
    ),
    q(
        "B3",
        "Which conversations took the longest, and why?",
        META,
        drill=True,
        existing=METRIC + "slowest_turns",
    ),
    q("B4", "How many requests timed out or were cut off?", META),
    q("B5", "Is time to first token within our target?", META),
    # C · Cost
    q(
        "C1",
        "What did we spend today and this month, and are we on track against budget?",
        META,
        PRICE,
    ),
    q(
        "C2",
        "What does one resolved task cost, by agent, model, customer and feature?",
        META,
        PRICE,
        OUTCOME,
    ),
    q("C3", "Which 20 conversations cost the most?", META, PRICE, drill=True),
    q(
        "C4",
        "How much went on waste: retries, loops, failed runs, oversized context?",
        META,
        PRICE,
        existing=COST_RULES + ": LLM-06 bulk on real-time, LLM-22 priority tier",
        partly=True,
    ),
    q("C5", "Is token use per conversation creeping up?", META),
    q(
        "C6",
        "What's our prompt-cache hit rate, and what did caching save?",
        META,
        PRICE,
        existing=COST_RULES + ": LLM-01 caching off, LLM-26 cache too short",
        partly=True,
    ),
    q(
        "C7",
        "Would a cheaper model do for some of the traffic?",
        META,
        PRICE,
        VERDICT,
        existing=COST_RULES + ": LLM-08 traffic moved to a pricier model",
        partly=True,
    ),
    # D · Tools and the systems they call
    q(
        "D1",
        "Which tools fail most, and with what error?",
        META,
        existing=METRIC + "tool_error_rate; the kind of error is not split out",
        partly=True,
    ),
    q("D2", "Which tools are slowest?", META, existing=METRIC + "tool_seconds"),
    q("D3", "How often does the agent call a tool with wrong or invalid arguments?", META),
    q("D4", "Which outside APIs behind the tools are failing?", META),
    q(
        "D5",
        "Where did a tool argument go past its limit?",
        VERDICT,
        drill=True,
        saved="limits_exceeded",
    ),
    q("D6", "Was any tool called that the agent shouldn't use?", META),
    # E · Agent behaviour
    q("E1", "How many steps does a task take on average, and which ones take far more?", META),
    q("E2", "Where did the agent loop, calling the same tool again and again?", META, drill=True),
    q("E3", "How many runs hit the step or iteration limit?", META),
    q("E4", "Which conversations never finished, or were abandoned?", META, drill=True),
    q(
        "E5",
        "Where should the agent have handed over or asked for approval, and didn't?",
        VERDICT,
        drill=True,
        saved="under_escalations",
    ),
    q(
        "E6",
        "Where did it hand over or ask for approval with no rule calling for it?",
        VERDICT,
        drill=True,
        saved="over_escalations",
    ),
    q(
        "E7",
        "Where did it act without doing the required step first?",
        VERDICT,
        drill=True,
        saved="actions_without_prerequisite",
    ),
    q(
        "E8",
        "How do multiple agents pass work between them, and where does the hand-off break?",
        META,
        drill=True,
    ),
    # F · Quality and outcomes
    q("F1", "What share of tasks were resolved without a human?", META, OUTCOME),
    q("F2", "What's the user feedback trend (thumbs, ratings)?", FEEDBACK),
    q("F3", "Are eval scores holding steady, week on week?", VERDICT, existing=REPORT),
    q(
        "F4",
        "Where did the agent state a fact no system gave it?",
        VERDICT,
        drill=True,
        saved="unsupported_facts",
    ),
    q(
        "F5",
        "Where did it say something was done when it wasn't?",
        VERDICT,
        drill=True,
        saved="promises_not_kept",
    ),
    q("F6", 'How often does it refuse or say "I can\'t help"?', VERDICT),
    q("F7", "Which kinds of question does it handle worst?", CONTENT, VERDICT),
    # G · Safety and security
    q("G1", "Which guardrails fired, how often, and of what type?", VERDICT),
    q("G2", "How many of those were false alarms that blocked real work?", VERDICT, FEEDBACK),
    q(
        "G3",
        "Were there prompt-injection or jailbreak attempts? Did any get through?",
        VERDICT,
        drill=True,
    ),
    q("G4", "Did personal data appear in prompts, tool outputs or replies?", VERDICT, drill=True),
    q(
        "G5",
        "Were risky actions (payments, deletes, emails) taken without approval?",
        META,
        VERDICT,
        drill=True,
    ),
    q("G6", "Is any user or key showing unusual volume or behaviour?", META),
    # H · Changes and regressions
    q(
        "H1",
        "Did the new release, prompt or model change speed, cost or quality?",
        META,
        VERSION,
        VERDICT,
    ),
    q("H2", "How does version A compare with version B, side by side?", META, VERSION, VERDICT),
    q("H3", "Did the provider silently change the model version?", META),
    # I · Usage
    q("I1", "How many users, sessions and requests, per day and per customer?", META),
    q("I2", "When are the peak hours?", META),
    q("I3", "What are people asking about most, and are there new topics?", CONTENT),
    q("I4", "Which features or agents are barely used?", META),
    # J · Models and providers
    q(
        "J1",
        "Which models and versions are in use, and in what share?",
        META,
        existing=COST_RULES + ": LLM-24 old model still in use",
        partly=True,
    ),
    q("J2", "How often did we fall back to a backup model?", META),
    q("J3", "How often are we close to the context limit, or cutting input?", META),
    q("J4", "Why are responses stopping: length, content filter, or normal stop?", META),
    # K · Can we trust these answers?
    q("K1", "What share of traces is missing, dropped or sampled out?", META),
    q("K2", "Which agents send traces without content, session ids or user ids?", META),
    q("K3", "What share of conversations could not be judged, and why?", VERDICT, existing=REPORT),
    q("K4", "Are spans from the same request linked end to end?", META),
    # L · Investigating an incident
    q(
        "L1",
        "A customer complained: show me exactly what happened in their session.",
        META,
        CONTENT,
        drill=True,
    ),
    q("L2", "Find other conversations that failed the same way.", META, VERDICT, drill=True),
    q("L3", "What changed in the hour before the incident started?", META, VERSION),
)

BY_ID = {x.id: x for x in CATALOG}


def in_group(letter: str) -> list[OpsQuestion]:
    return [x for x in CATALOG if x.group == letter]
