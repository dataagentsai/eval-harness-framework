"""D · Tools. What Azure's own screens leave open.

D3  every tool call refused for wrong arguments, counted (Foundry's tool-call
    evaluators score a sample; they do not count each invalid call). A call is
    invalid when its `error.type` is one of `ARG_ERRORS`. The reference harness
    raises jsonschema's `ValidationError` inside the `agent.tool` span and
    records it as an exception event, not as `error.type`: App Insights keeps
    that in `AppExceptions`. Until the harness (or any agent) also sets
    `error.type` on the tool span, this counts nothing for it.
D4  which outside system behind the tools is failing. The far end is named by
    `server.address` on the tool span (the OpenTelemetry client convention,
    which MCP client instrumentation sets). A tool span without it cannot be
    tied to a system: Application Map only sees what was instrumented, and an
    agent that wants this answered must set it. Wrong-argument failures are left
    out: those are the model's fault, not the far end's.
D6  a tool called that the agent is not meant to use, at run time, against an
    allow-list (`ALLOWED`, a named parameter: agent to the tools it may call).
    An agent with no list is not judged. Which tools an agent *should* have
    used for a task is a verdict, not a span fact, and is not answered here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from evalharness.insights.base import (
    ALERT,
    GENAI,
    QUERY,
    TOOL,
    Case,
    Insight,
    Rows,
    Vocabulary,
    base_kql,
    make_span,
    steps,
)
from evalharness.metrics import _s
from evalharness.report import Verdict
from evalharness.traces import Span

ERROR_TYPE = "error.type"
SERVER = "server.address"
ARG_ERRORS = ("ValidationError", "invalid_arguments")
"""`error.type` values that mean the arguments were wrong, not that the tool failed."""

INVALID_WINDOW_M = 24 * 60
API_WINDOW_M = 15
API_MIN_CALLS = 10
API_FLOOR = 0.25
ALLOW_WINDOW_M = 60
ALLOWED: Mapping[str, tuple[str, ...]] = {
    "claims": ("get_claim", "get_policy", "request_payout"),
}
"""Which tools each agent may call. Replace with your own; an agent not listed is not judged."""


def _in(s: Span, now: float, minutes: int) -> bool:
    return now - minutes * 60 < s.start <= now


def _attr(s: Span, key: str) -> str:
    return str(s.attributes.get(key, ""))


def _flat(text: str) -> str:
    return text.replace(chr(10), " ")


def _list(values: Sequence[str]) -> str:
    return ", ".join(_s(v) for v in values)


# ------------------------------------------------------------- D3 wrong arguments


def _invalid(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        calls: dict[tuple[str, str], list[bool]] = {}
        for s, _ in steps(spans, TOOL, vocab):
            if _in(s, now, INVALID_WINDOW_M):
                key = (_attr(s, vocab.agent), _attr(s, vocab.tool))
                calls.setdefault(key, []).append(_attr(s, ERROR_TYPE) in ARG_ERRORS)
        return {
            key: {"calls": float(len(xs)), "invalid": float(sum(xs)), "rate": sum(xs) / len(xs)}
            for key, xs in calls.items()
            if any(xs)
        }

    return reference


def _invalid_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TOOL,),
        when=f"> ago({INVALID_WINDOW_M}m)",
        extend={"agent": "agent", "tool": "tool", "error": "." + ERROR_TYPE},
    )
    return "\n".join(
        [
            rows,
            f"| summarize calls = count(), invalid = countif(error in ({_list(ARG_ERRORS)}))"
            " by agent, tool",
            "| where invalid > 0",
            "| extend rate = todouble(invalid) / calls",
            "| project agent, tool, calls, invalid, rate",
        ]
    )


# ------------------------------------------------------------- D4 outside systems


def _far_end(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        calls: dict[str, list[bool]] = {}
        for s, failed in steps(spans, TOOL, vocab):
            server = _attr(s, SERVER)
            if server and _in(s, now, API_WINDOW_M):
                theirs = failed and _attr(s, ERROR_TYPE) not in ARG_ERRORS
                calls.setdefault(server, []).append(theirs)
        out: Rows = {}
        for server, xs in calls.items():
            rate = sum(xs) / len(xs)
            if len(xs) >= API_MIN_CALLS and rate > API_FLOOR:
                out[(server,)] = {"calls": float(len(xs)), "failures": float(sum(xs)), "rate": rate}
        return out

    return reference


def _far_end_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TOOL,),
        when=f"> ago({API_WINDOW_M}m)",
        extend={"server": "." + SERVER, "error": "." + ERROR_TYPE},
    )
    return "\n".join(
        [
            rows,
            '| where server != ""',
            "| summarize calls = count(),"
            f" failures = countif(failed and error !in ({_list(ARG_ERRORS)})) by server",
            "| extend rate = todouble(failures) / calls",
            f"| where calls >= {API_MIN_CALLS} and rate > {API_FLOOR:g}",
            "| project server, calls, failures, rate",
        ]
    )


# ------------------------------------------------------------- D6 not allowed


def _forbidden(vocab: Vocabulary, allowed: Mapping[str, tuple[str, ...]]):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        out: Rows = {}
        for s, _ in steps(spans, TOOL, vocab):
            agent, tool = _attr(s, vocab.agent), _attr(s, vocab.tool)
            if _in(s, now, ALLOW_WINDOW_M) and agent in allowed and tool not in allowed[agent]:
                out.setdefault((agent, tool), {"calls": 0.0})["calls"] += 1
        return out

    return reference


def _forbidden_kql(vocab: Vocabulary, allowed: Mapping[str, tuple[str, ...]]) -> str:
    pairs = ", ".join(f"{_s(a)}, {_s(t)}" for a, tools in allowed.items() for t in tools)
    rows = base_kql(
        vocab,
        (TOOL,),
        when=f"> ago({ALLOW_WINDOW_M}m)",
        extend={"agent": "agent", "tool": "tool"},
    )
    return "\n".join(
        [
            f"let allowed = datatable(agent: string, tool: string) [{pairs}];",
            "let judged = allowed | distinct agent;",
            rows,
            "| summarize calls = count() by agent, tool",
            "| join kind=inner judged on agent",
            "| join kind=leftanti allowed on agent, tool",
            "| project agent, tool, calls",
        ]
    )


# ------------------------------------------------------------- cases


def _calls(vocab, n, *, start, tool="get_claim", agent="claims", every=10.0, **kw):
    return tuple(
        make_span(TOOL, start + i * every, vocab=vocab, agent=agent, tool=tool, **kw)
        for i in range(n)
    )


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0
    hour = 3600.0
    good = _calls(vocab, 8, start=now - 5 * hour)
    bad_args = _calls(vocab, 2, start=now - 2 * hour, failed=True, error__type="ValidationError")
    timeouts = _calls(vocab, 2, start=now - 2 * hour, failed=True, error__type="timeout")
    old_bad_args = _calls(
        vocab, 2, start=now - 2 * 24 * hour, failed=True, error__type="ValidationError"
    )

    def api(n, failed, **kw):
        return tuple(
            make_span(
                TOOL,
                now - 600 + i * 20.0,
                vocab=vocab,
                tool="get_claim",
                failed=i < failed,
                server__address="claims-api.internal",
                **kw,
            )
            for i in range(n)
        )

    def used(tool, agent="claims", start=now - 1200):
        return _calls(vocab, 1, start=start, tool=tool, agent=agent)

    return (
        Insight(
            "tool_arguments_invalid",
            "Tool calls refused because the arguments were wrong",
            ("D3",),
            QUERY,
            _invalid_kql(vocab),
            _invalid(vocab),
            (
                Case(
                    "two calls fail schema validation",
                    good + bad_args,
                    now=now,
                    expect={("claims", "get_claim"): {"calls": 10, "invalid": 2, "rate": 0.2}},
                ),
                Case("all arguments valid", good, now=now),
                Case("a timeout is not a wrong argument", good + timeouts, now=now),
                Case("invalid calls older than a day", good + old_bad_args, now=now),
            ),
            needs=(vocab.agent, vocab.tool, ERROR_TYPE),
            window_minutes=INVALID_WINDOW_M,
            what="For each agent and tool over the last day: how many calls failed because "
            f"the arguments were wrong (error.type one of {', '.join(ARG_ERRORS)}).",
            first="Read the tool's schema next to a failing call's arguments; fix the tool "
            "description or the prompt.",
            params={"arg_errors": ARG_ERRORS},
        ),
        Insight(
            "tool_backend_failing",
            "An outside system behind the tools is failing",
            ("D4",),
            ALERT,
            _far_end_kql(vocab),
            _far_end(vocab),
            (
                Case(
                    "the claims API fails half its calls",
                    api(20, 10),
                    now=now,
                    expect={("claims-api.internal",): {"calls": 20, "failures": 10, "rate": 0.5}},
                ),
                Case("the claims API is healthy", api(20, 1), now=now),
                Case(
                    "wrong arguments are not the API's fault",
                    api(20, 10, error__type="ValidationError"),
                    now=now,
                ),
                Case("too few calls to say", api(5, 5), now=now),
                Case(
                    "a tool with no far end named",
                    _calls(vocab, 20, start=now - 600, failed=True),
                    now=now,
                ),
            ),
            needs=(vocab.tool, SERVER, ERROR_TYPE),
            window_minutes=API_WINDOW_M,
            severity="page",
            what=f"Over the last {API_WINDOW_M} minutes, more than {API_FLOOR:.0%} of the tool "
            "calls to one outside system (server.address) failed, wrong-argument errors "
            "left out.",
            first="Check that system's own health page and the tool spans' error.type; "
            "open the dependency calls under a failing tool span.",
            params={"min_calls": API_MIN_CALLS, "floor": API_FLOOR, "arg_errors": ARG_ERRORS},
        ),
        Insight(
            "tool_not_allowed",
            "A tool was called that the agent is not allowed to use",
            ("D6",),
            ALERT,
            _forbidden_kql(vocab, ALLOWED),
            _forbidden(vocab, ALLOWED),
            (
                Case(
                    "the claims agent deleted a policy",
                    used("get_claim") + used("delete_policy") + used("delete_policy", start=now),
                    now=now,
                    expect={("claims", "delete_policy"): {"calls": 2}},
                ),
                Case("only allowed tools", used("get_claim") + used("request_payout"), now=now),
                Case(
                    "an agent with no allow-list is not judged", used("anything", "other"), now=now
                ),
                Case(
                    "a forbidden call before the window",
                    used("delete_policy", start=now - 2 * hour),
                    now=now,
                ),
            ),
            needs=(vocab.agent, vocab.tool),
            window_minutes=ALLOW_WINDOW_M,
            severity="page",
            what=f"In the last {ALLOW_WINDOW_M} minutes an agent called a tool that is not on "
            "its allow-list.",
            first="Open the turn; check what the tool did and why the agent could reach it "
            "(tool list, MCP server scope).",
            params={"allowed": {a: list(t) for a, t in ALLOWED.items()}},
        ),
    )
