"""L · Investigating an incident. What Azure's own screens leave open.

Both are queries with a named parameter, written into the KQL as a workbook
token (`{Conversation}`, `{IncidentTime}`) for the team to fill in, the way
`{TimeRange}` is. `same_failure_kql` and `changes_before_kql` build the query
for a real value; the reference answers for the value it was built for.

L2  other conversations that failed the same way as a given one. App Insights
    can search by `error.type`, but has no "find similar". A failure is named
    by what failed: a failed step as `step|tool|error.type` (the tool is empty
    for a turn or model call) and a failed verdict as `rule|<rule>`. Every
    other conversation of the last week with a failure of the same name is
    listed, with how many times. Similar-but-not-equal failures (the same
    error in other words) need text similarity and are not attempted.
L3  what changed in the hour before an incident. Azure's Activity Log and
    version history are each a separate screen, with no one timeline. Here,
    per agent, every value of the agent's version, the model asked for, the
    model that answered and the prompt version (`evalharness.prompt.version`;
    the conventions name none) that appeared in the hour before the incident
    and had not been seen in the day before that, with how many minutes
    before the incident it first appeared. Only what spans carry is seen:
    infrastructure, configuration and data changes with no attribute on the
    spans stay in the Activity Log, and a value that stopped appearing is not
    listed.
"""

from __future__ import annotations

from collections.abc import Sequence

from evalharness.insights.base import (
    GENAI,
    MODEL,
    QUERY,
    TOOL,
    TURN,
    Case,
    Insight,
    Rows,
    Vocabulary,
    base_kql,
    kql_json,
    make_span,
    step_of,
)
from evalharness.report import Verdict
from evalharness.traces import Span

ERROR_TYPE = "error.type"
SESSION = "evalharness.session.id"
PROMPT = "evalharness.prompt.version"
WEEK_M = 7 * 24 * 60
HOUR_M = 60
BEFORE_M = 24 * 60
CONVERSATION_TOKEN = "{Conversation}"
INCIDENT_TOKEN = "{IncidentTime}"


def _text(span: Span, key: str) -> str:
    value = span.attributes.get(key, "")
    return "" if value is None else str(value)


# ------------------------------------------------------------- L2


def _same_failure(vocab: Vocabulary, target: str):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        lo = now - WEEK_M * 60
        failures: list[tuple[str, str]] = []
        for s in spans:
            step = step_of(s, vocab)
            if step and lo < s.start <= now and vocab.kinds[step].failed(s):
                tool, error = _text(s, vocab.tool), _text(s, ERROR_TYPE)
                failures.append((_text(s, vocab.conversation), f"{step}|{tool}|{error}"))
        for v in verdicts:
            if not v.synthetic and lo < v.at <= now and v.label == "fail":
                failures.append((v.session, f"rule|{v.rule}"))
        signature = {m for c, m in failures if c == target}
        out: Rows = {}
        for conversation, match in failures:
            if conversation not in ("", target) and match in signature:
                row = out.setdefault((conversation, match), {"times": 0.0})
                row["times"] += 1
        return out

    return reference


def same_failure_kql(vocab: Vocabulary = GENAI, conversation: str = CONVERSATION_TOKEN) -> str:
    when = f"> ago({WEEK_M}m)"
    rows = base_kql(
        vocab,
        (TURN, MODEL, TOOL),
        when=when,
        extend={"conversation": "conversation", "tool": "tool", "error_type": f".{ERROR_TYPE}"},
    )
    return "\n".join(
        [
            f"let target = {kql_json(conversation)};",
            f"let step_failures = ({rows.replace(chr(10), ' ')}"
            ' | where failed | extend failure = strcat(step, "|", tool, "|", error_type)'
            " | project conversation, failure);",
            f"let rule_failures = AppTraces | where TimeGenerated {when}"
            " | where isnotempty(Properties['gen_ai.evaluation.name'])"
            " | where tostring(Properties['evalharness.synthetic']) !~ 'true'"
            " | where tostring(Properties['gen_ai.evaluation.score.label']) == 'fail'"
            f" | extend conversation = tostring(Properties[{kql_json(SESSION)}]),"
            " failure = strcat(\"rule|\", tostring(Properties['gen_ai.evaluation.name']))"
            " | project conversation, failure;",
            "let failures = union step_failures, rule_failures;",
            "let signature = failures | where conversation == target | distinct failure;",
            "failures",
            '| where conversation != target and conversation != ""',
            "| join kind=inner signature on failure",
            "| summarize times = count() by conversation, failure",
            "| order by times desc",
        ]
    )


# ------------------------------------------------------------- L3

WHAT = ("version", "model", "answered", "prompt")


def _attrs(vocab: Vocabulary) -> dict[str, str]:
    return dict(zip(WHAT, (vocab.version, vocab.model, vocab.response_model, PROMPT), strict=True))


def _changes(vocab: Vocabulary):
    attrs = _attrs(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        incident = now  # the case's `now` is the incident time
        cut = incident - HOUR_M * 60
        before: set[tuple[str, str, str]] = set()
        first: dict[tuple[str, str, str], float] = {}
        for s in spans:
            if not step_of(s, vocab) or not incident - (HOUR_M + BEFORE_M) * 60 <= s.start:
                continue
            if s.start > incident:
                continue
            agent = _text(s, vocab.agent)
            for what, key in attrs.items():
                value = _text(s, key)
                if not value:
                    continue
                if s.start <= cut:
                    before.add((agent, what, value))
                else:
                    k = (agent, what, value)
                    first[k] = min(first.get(k, s.start), s.start)
        seen = {(agent, what) for agent, what, _ in before}
        return {
            k: {"minutes_before": (incident - t) / 60}
            for k, t in first.items()
            if k not in before and k[:2] in seen
        }

    return reference


def changes_before_kql(vocab: Vocabulary = GENAI, incident: str = INCIDENT_TOKEN) -> str:
    rows = base_kql(
        vocab,
        (TURN, MODEL, TOOL),
        when=f"between ((incident - {HOUR_M + BEFORE_M}m) .. incident)",
        extend={
            "agent": "agent",
            "version": "version",
            "model": "model",
            "answered": "response_model",
            "prompt": f".{PROMPT}",
        },
    )
    parts = ", ".join(
        f'(rows | project TimeGenerated, agent, what = "{w}", value = {w})' for w in WHAT
    )
    return "\n".join(
        [
            f"let incident = coalesce(todatetime({kql_json(incident)}), ago(0m));",
            f"let rows = ({rows.replace(chr(10), ' ')});",
            f'let changes_ = union {parts} | where value != "";',
            f"let before = changes_ | where TimeGenerated <= incident - {HOUR_M}m"
            " | distinct agent, what, value;",
            "let seen = before | distinct agent, what;",
            f"changes_ | where TimeGenerated > incident - {HOUR_M}m",
            "| summarize first_seen = min(TimeGenerated) by agent, what, value",
            "| join kind=leftanti before on agent, what, value",
            "| join kind=inner seen on agent, what",
            "| extend minutes_before = (incident - first_seen) / 1m",
            "| order by first_seen asc",
            "| project agent, what, value, minutes_before",
        ]
    )


# ------------------------------------------------------------- cases


def _failed_tool(vocab, conversation, at, *, tool="issue_refund", error="timeout"):
    return make_span(
        TOOL,
        at,
        vocab=vocab,
        conversation=conversation,
        tool=tool,
        failed=True,
        error__type=error,
    )


def _fail(conversation, at, *, rule="promises", synthetic=False, label="fail"):
    return Verdict(at, rule, "decision_vs_should", label, conversation, synthetic=synthetic)


def _traffic(vocab, *, start, n, every=600.0, version="v1", model="gpt-4o", prompt="p1"):
    out = []
    for i in range(n):
        at = start + i * every
        out.append(
            make_span(TURN, at, vocab=vocab, version=version, evalharness__prompt__version=prompt)
        )
        out.append(
            make_span(
                MODEL,
                at + 1,
                vocab=vocab,
                model=model,
                response_model=f"{model}-2024-08-06",
            )
        )
    return tuple(out)


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0
    target = "conv-incident"
    incident = (_failed_tool(vocab, target, now - 3000),)
    incident_verdict = (_fail(target, now - 2900),)
    same = (
        _failed_tool(vocab, "conv-a", now - 9000),
        _failed_tool(vocab, "conv-a", now - 8000),
        _failed_tool(vocab, "conv-c", now - 7000, error="http_500"),
        _failed_tool(vocab, "conv-e", now - 8 * 86400),  # before the week
    )
    rules = (
        _fail("conv-b", now - 5000),
        _fail("conv-d", now - 5000, synthetic=True),
        _fail("conv-f", now - 5000, rule="limits"),
        _fail("conv-g", now - 5000, label="pass"),
    )
    day = _traffic(vocab, start=now - 20 * 3600, n=20, every=3000.0)
    hour_same = _traffic(vocab, start=now - 3000, n=5)
    hour_new = _traffic(vocab, start=now - 2400, n=4, version="v2", prompt="p2")
    hour_model = _traffic(vocab, start=now - 1200, n=2, model="gpt-4.1")
    after = _traffic(vocab, start=now + 60, n=2, version="v3")
    return (
        Insight(
            "failed_the_same_way",
            "Other conversations that failed the way this one did",
            ("L2",),
            QUERY,
            same_failure_kql(vocab),
            _same_failure(vocab, target),
            (
                Case(
                    "the same tool error and the same broken rule",
                    incident + same,
                    incident_verdict + rules,
                    now=now,
                    expect={
                        ("conv-a", "tool|issue_refund|timeout"): {"times": 2},
                        ("conv-b", "rule|promises"): {"times": 1},
                    },
                ),
                Case(
                    "others failed, but differently",
                    incident + same[2:],
                    rules[2:],
                    now=now,
                ),
                Case("this conversation did not fail", same, rules, now=now),
            ),
            needs=(
                vocab.conversation,
                vocab.tool,
                ERROR_TYPE,
                SESSION,
                "gen_ai.evaluation.name",
                "gen_ai.evaluation.score.label",
            ),
            window_minutes=WEEK_M,
            what="For the conversation named in {Conversation}: every other conversation of the "
            "last week with a failed step of the same step, tool and error.type, or a failed "
            "verdict of the same rule.",
            first="Open the most frequent matches; many in one release point at a regression.",
            params={"conversation": CONVERSATION_TOKEN},
        ),
        Insight(
            "changed_before_incident",
            "What changed in the hour before the incident",
            ("L3",),
            QUERY,
            changes_before_kql(vocab),
            _changes(vocab),
            (
                Case(
                    "a new version, prompt and model in the last hour",
                    day + hour_same + hour_new + hour_model + after,
                    now=now,
                    expect={
                        ("claims", "version", "v2"): {"minutes_before": 40},
                        ("claims", "prompt", "p2"): {"minutes_before": 40},
                        ("claims", "model", "gpt-4.1"): {"minutes_before": 20 - 1 / 60},
                        ("claims", "answered", "gpt-4.1-2024-08-06"): {
                            "minutes_before": 20 - 1 / 60
                        },
                    },
                ),
                Case("nothing new in the hour", day + hour_same + after, now=now),
                Case("no day before to compare with", hour_new, now=now),
            ),
            needs=(vocab.agent, vocab.version, vocab.model, vocab.response_model, PROMPT),
            window_minutes=HOUR_M + BEFORE_M,
            what="Per agent, each version, model asked for, model that answered and prompt "
            "version first seen in the hour before {IncidentTime} and not in the day before.",
            first="Start with the change closest to the incident; compare its failures with A5.",
            params={"incident_time": INCIDENT_TOKEN, "hour_minutes": HOUR_M},
        ),
    )
