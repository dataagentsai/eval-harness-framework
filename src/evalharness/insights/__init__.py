# ruff: noqa: E501  (a data table; one question per line reads best)
"""The insights registry: every ops question Azure leaves open, one module a group.

`all_insights(vocab)` is what the tests, the Azure packaging and the planner read.
A group module exposes `insights(vocab) -> tuple[Insight, ...]`.
"""

from __future__ import annotations

from importlib import import_module

from evalharness.insights.base import GENAI, Insight, Vocabulary

GROUPS = ("a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "l")


WAITING: tuple[str, ...] = ()
"""Open questions whose insight is not written yet. Empty: every question Azure leaves open
has one (T-168, 19 Dec 2026). A question added to the catalog without one goes here."""


PARTIAL: dict[str, str] = {
    "A4": "Time to first token is covered; queue depth is in no span.",
    "B2": "'Other' merges waiting with the agent's own code; provider queue time counts as model time.",
    "B4": "A client that gives up without the agent ending the span with an error is not counted.",
    "C2": "Splits by agent, customer and feature, not model (a task uses several); needs evalharness.task.resolved.",
    "C4": "Loops (over 8 model calls in a turn) and oversized input (over 32,000 tokens) are thresholds to tune.",
    "C7": "Finds a cheaper model with no higher error rate; whether its answers are as good needs per-model quality scores.",
    "E2": "Arguments are often not recorded, so the repeat count is an upper bound.",
    "E3": "A non-harness agent must set agent.termination.reason on a span of the turn.",
    "E4": "A turn that looked complete but left the task undone needs a verdict or an end marker.",
    "F1": "Uses 'completed' as the agent reports it; whether the customer was helped is not in spans.",
    "F7": "Needs evalharness.intent on each turn, which no agent sets yet; no clustering of text.",
    "G2": "Counts blocks a person overrode, plus blocks followed by a completed turn (a proxy); gateway blocks carry no rule id.",
    "G4": "Replies and tool outputs only; tool-output flag evalharness.tool.result.redacted is not set by the harness yet.",
    "G6": "Per-user volume and refusals; per-key views need the gateway's logs.",
    "I3": "Tool calls per day and new tools; real topics need a job that labels first messages.",
    "J3": "Needs the agent to emit evalharness.context.truncated.",
    "K1": "Numbered turns missing mid-conversation; a lost first or last turn or a whole lost conversation needs a turn counter from the agent.",
    "L3": "New version, model and prompt values in the hour before the incident; infrastructure changes stay in Azure's Activity Log.",
}
"""Questions answered only in part, and what remains. The other open questions are
answered in full, given the attributes in each insight's `needs`."""


def all_insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    out: list[Insight] = []
    for g in GROUPS:
        try:
            module = import_module(f"evalharness.insights.group_{g}")
        except ModuleNotFoundError as exc:
            if exc.name == f"evalharness.insights.group_{g}":
                continue  # a group not built yet
            raise
        out.extend(module.insights(vocab))
    return tuple(out)


__all__ = ["GROUPS", "Insight", "all_insights"]
