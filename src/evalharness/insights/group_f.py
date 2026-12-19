"""F · Quality and outcomes. What Azure's own screens leave open.

F1  the share of conversations resolved without a human. Foundry scores task
    completion on a sample; nothing counts hand-overs. Read from how each turn
    ended (`agent.turn.result` in the reference harness: completed, refused,
    escalated, needs_approval, failed). A conversation counts as resolved
    without a human when its last turn completed and no turn in it was handed
    over (escalated or needing approval). "Completed" is the agent's word, not
    the customer's: a customer who gave up after a completed turn still counts
    as resolved. That part is not in spans; a thumbs-down (F2) or a return
    within a day is the nearest signal. A non-harness agent must set
    `evalharness.turn.result` with the same values on its `invoke_agent` span.
F2  the feedback trend: thumbs up and down per agent per day over a week. The
    harness records an `agent.feedback` span (`agent.feedback` = up or down);
    an agent on the GenAI conventions sends Azure's documented end-user event,
    `gen_ai.evaluation.result` with `microsoft.gen_ai.human_evaluation.source`
    = end_user and the label pass or fail. Star ratings (1 to 5) are not
    counted here: only the binary kind has one agreed name.
F6  how often it refuses or says "I can't help": turns the agent itself ended
    as refused, plus turns a content rule failed with the finding kind
    `refusal` (a reply that declines in words while the turn says completed).
    The second half needs such a rule; without one only the first is counted.
F7  which kinds of question it handles worst. Azure has no clustering, and no
    span carries the topic: the agent must label each turn with
    `evalharness.intent` (its router's or classifier's answer). Clustering the
    words of the question is not done here (it needs content capture and a
    model). A turn is handled badly when it failed, was refused or escalated,
    or a rule failed it.

Names the GenAI conventions do not define are the harness's own (`agent.*`)
for its vocabulary and `evalharness.*` otherwise (`Names`); `group_g` reads
the same table.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from evalharness import metrics
from evalharness.insights.base import (
    GENAI,
    QUERY,
    TURN,
    Case,
    Insight,
    Rows,
    Vocabulary,
    base_kql,
    make_span,
    steps,
)
from evalharness.metrics import HARNESS
from evalharness.report import Verdict
from evalharness.traces import Span

WEEK_M = 7 * 24 * 60
HANDED = ("escalated", "needs_approval")
REFUSED = ("refused",)
BAD = ("refused", "escalated", "failed")
REFUSAL = "refusal"
"""The finding kind a content rule writes for a reply that declines in words."""
MIN_TURNS_PER_KIND = 5


# ------------------------------------------------------------- names


@dataclass(frozen=True)
class Names:
    """Names one vocabulary uses for what the GenAI conventions do not define."""

    result: str
    rule: str
    intent: str
    feedback_span: str
    """The feedback span's name; empty when feedback is an event matched by source."""
    feedback_attr: str
    feedback_good: str
    feedback_bad: str
    feedback_source: tuple[str, str]
    escalation_resolve: str
    escalation_outcome: str
    escalation_rule: str
    reply_redacted: str
    tool_redacted: str
    tool_outcome: str
    side_effect: str
    idempotency: str
    approval_decide: str
    approval_granted: str
    user: str = "user.id"


_HARNESS_NAMES = Names(
    result="agent.turn.result",
    rule="agent.turn.rule_id",
    intent="evalharness.intent",
    feedback_span="agent.feedback",
    feedback_attr="agent.feedback",
    feedback_good="up",
    feedback_bad="down",
    feedback_source=("", ""),
    escalation_resolve="agent.escalation.resolve",
    escalation_outcome="agent.escalation.outcome",
    escalation_rule="agent.escalation.rule_id",
    reply_redacted="agent.reply.redacted",
    tool_redacted="evalharness.tool.result.redacted",
    tool_outcome="agent.tool.outcome",
    side_effect="agent.tool.side_effect",
    idempotency="agent.idempotency.key",
    approval_decide="agent.approval.decide",
    approval_granted="agent.approval.granted",
)
_GENAI_NAMES = Names(
    result="evalharness.turn.result",
    rule="evalharness.turn.rule_id",
    intent="evalharness.intent",
    feedback_span="",
    feedback_attr="gen_ai.evaluation.score.label",
    feedback_good="pass",
    feedback_bad="fail",
    feedback_source=("microsoft.gen_ai.human_evaluation.source", "end_user"),
    escalation_resolve="evalharness.escalation.resolve",
    escalation_outcome="evalharness.escalation.outcome",
    escalation_rule="evalharness.escalation.rule_id",
    reply_redacted="evalharness.reply.redacted",
    tool_redacted="evalharness.tool.result.redacted",
    tool_outcome="evalharness.tool.outcome",
    side_effect="evalharness.tool.side_effect",
    idempotency="evalharness.idempotency.key",
    approval_decide="evalharness.approval.decide",
    approval_granted="evalharness.approval.granted",
)


def names(vocab: Vocabulary) -> Names:
    return _HARNESS_NAMES if vocab.name == HARNESS.name else _GENAI_NAMES


# ------------------------------------------------------------- shared helpers


def attr(span: Span, key: str) -> str:
    return str(span.attributes.get(key, ""))


def is_true(span: Span, key: str) -> bool:
    return attr(span, key).lower() == "true"


def within(t: float, now: float, minutes: float) -> bool:
    return now - minutes * 60 < t <= now


def kw(attributes: Mapping[str, Any]) -> dict[str, Any]:
    """Attributes as `make_span` keywords (dots written as double underscores)."""
    return {k.replace(".", "__"): v for k, v in attributes.items()}


def kql_attr(key: str) -> str:
    return metrics._kql_attr(key)


def s(text: str) -> str:
    return metrics._s(text)


def failed_verdicts(
    verdicts: Iterable[Verdict],
    now: float,
    minutes: float,
    *,
    finding: str = "",
    checks: Sequence[str] = (),
) -> list[Verdict]:
    """Failing verdicts in the window, test conversations left out, optionally
    only those naming a finding kind or written by one of `checks`."""
    return [
        v
        for v in verdicts
        if within(v.at, now, minutes)
        and not v.synthetic
        and v.label == "fail"
        and (not finding or finding in v.finding_kinds)
        and (not checks or v.check in checks)
    ]


def verdict_kql(minutes: int, *, finding: str = "", checks: Sequence[str] = ()) -> str:
    """The same failing verdicts in `AppTraces`, one line, with `trace`,
    `agent`, `conversation` and `rule` columns."""
    lines = [
        "AppTraces",
        f"| where TimeGenerated > ago({minutes}m)",
        "| where isnotempty(Properties['gen_ai.evaluation.name'])",
        "| where tostring(Properties['evalharness.synthetic']) !~ 'true'",
        "| where tostring(Properties['gen_ai.evaluation.score.label']) == 'fail'",
    ]
    if finding:
        lines.append(
            "| where set_has_element(split(tostring(Properties['evalharness.finding_kinds']),"
            f" ','), {s(finding)})"
        )
    if checks:
        lines.append(
            "| where tostring(Properties['evalharness.check']) in "
            f"({metrics._kql_list(list(checks))})"
        )
    lines.append(
        "| extend trace = iff(isnotempty(tostring(Properties['evalharness.trace'])),"
        " tostring(Properties['evalharness.trace']), OperationId),"
        " agent = tostring(Properties['evalharness.agent']),"
        " conversation = tostring(Properties['evalharness.session.id']),"
        " rule = tostring(Properties['gen_ai.evaluation.name'])"
    )
    return " ".join(lines)


def named_kql(name: str, minutes: int, extend: Mapping[str, str]) -> str:
    """Spans of one name in a time range, one line, with the named columns
    (`extend` maps a column to the attribute it reads)."""
    cols = ", ".join(f"{c} = {kql_attr(k)}" for c, k in extend.items())
    return (
        f"union AppRequests, AppDependencies | where TimeGenerated > ago({minutes}m)"
        f" | where Name == {s(name)} | extend {cols}"
    )


def one_line(text: str) -> str:
    return text.replace("\n", " ")


def plain_span(name: str, start: float, attributes: Mapping[str, Any]) -> Span:
    ident = f"{name}-{start}-{len(attributes)}"
    return Span(ident, ident, name, start, start + 0.1, dict(attributes))


def result_of(span: Span, failed: bool, n: Names) -> str:
    """How a turn ended; a turn that raised has no result and counts as failed."""
    return attr(span, n.result) or ("failed" if failed else "")


# ------------------------------------------------------------- F1


def _resolved(vocab: Vocabulary):
    n = names(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        convs: dict[tuple[str, str], list[tuple[float, str]]] = {}
        for sp, failed in steps(spans, TURN, vocab):
            result = result_of(sp, failed, n)
            conv = attr(sp, vocab.conversation)
            if within(sp.start, now, WEEK_M) and result and conv:
                convs.setdefault((attr(sp, vocab.agent), conv), []).append((sp.start, result))
        counts: dict[str, list[int]] = {}
        for (agent, _), rows in convs.items():
            last = max(rows)[1]
            handed = any(r in HANDED for _, r in rows)
            c = counts.setdefault(agent, [0, 0])
            c[0] += 1
            c[1] += last == "completed" and not handed
        return {
            (agent,): {"conversations": float(t), "resolved": float(r), "share": r / t}
            for agent, (t, r) in counts.items()
        }

    return reference


def _resolved_kql(vocab: Vocabulary) -> str:
    n = names(vocab)
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({WEEK_M}m)",
        extend={"agent": "agent", "conversation": "conversation", "result": "." + n.result},
    )
    return "\n".join(
        [
            rows,
            '| extend result = iff(result == "" and failed, "failed", result)',
            '| where result != "" and conversation != ""',
            "| summarize arg_max(TimeGenerated, result),"
            f" handed = countif(result in ({metrics._kql_list(HANDED)})) by agent, conversation",
            "| summarize conversations = count(),"
            ' resolved = countif(result == "completed" and handed == 0) by agent',
            "| extend share = todouble(resolved) / conversations",
            "| project agent, conversations, resolved, share",
        ]
    )


# ------------------------------------------------------------- F2


def _is_feedback(sp: Span, n: Names) -> bool:
    if n.feedback_span and sp.name != n.feedback_span:
        return False
    key, value = n.feedback_source
    return not key or attr(sp, key) == value


def _day(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")


def _feedback(vocab: Vocabulary):
    n = names(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        days: dict[tuple[str, str], list[int]] = {}
        for sp in spans:
            value = attr(sp, n.feedback_attr)
            if not _is_feedback(sp, n) or not within(sp.start, now, WEEK_M):
                continue
            if value not in (n.feedback_good, n.feedback_bad):
                continue
            c = days.setdefault((attr(sp, vocab.agent), _day(sp.start)), [0, 0])
            c[0] += 1
            c[1] += value == n.feedback_bad
        return {
            key: {"ratings": float(t), "down": float(d), "down_share": d / t}
            for key, (t, d) in days.items()
        }

    return reference


def _feedback_kql(vocab: Vocabulary) -> str:
    n = names(vocab)
    if n.feedback_span:
        source = [
            "union AppRequests, AppDependencies",
            f"| where TimeGenerated > ago({WEEK_M}m)",
            f"| where Name == {s(n.feedback_span)}",
        ]
    else:  # Azure's end-user event: AppTraces, or AppEvents when sent as a custom event
        key, value = n.feedback_source
        source = [
            "union AppTraces, AppEvents",
            f"| where TimeGenerated > ago({WEEK_M}m)",
            f"| where {kql_attr(key)} == {s(value)}",
        ]
    return "\n".join(
        [
            *source,
            f"| extend agent = {kql_attr(vocab.agent)}, value = {kql_attr(n.feedback_attr)}",
            f"| where value in ({s(n.feedback_good)}, {s(n.feedback_bad)})",
            f"| summarize ratings = count(), down = countif(value == {s(n.feedback_bad)})"
            ' by agent, day = format_datetime(startofday(TimeGenerated), "yyyy-MM-dd")',
            "| extend down_share = todouble(down) / ratings",
            "| order by agent asc, day asc",
        ]
    )


def feedback_span(vocab: Vocabulary, start: float, good: bool, agent: str = "claims") -> Span:
    n = names(vocab)
    attrs = {vocab.agent: agent, n.feedback_attr: n.feedback_good if good else n.feedback_bad}
    if n.feedback_source[0]:
        attrs[n.feedback_source[0]] = n.feedback_source[1]
    return plain_span(n.feedback_span or "gen_ai.evaluation.result", start, attrs)


# ------------------------------------------------------------- F6


def _refusals(vocab: Vocabulary):
    n = names(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        worded = {v.trace for v in failed_verdicts(verdicts, now, WEEK_M, finding=REFUSAL)}
        counts: dict[str, list[int]] = {}
        for sp, failed in steps(spans, TURN, vocab):
            if not within(sp.start, now, WEEK_M):
                continue
            declined = result_of(sp, failed, n) in REFUSED or sp.trace_id in worded
            c = counts.setdefault(attr(sp, vocab.agent), [0, 0])
            c[0] += 1
            c[1] += declined
        return {
            (agent,): {"turns": float(t), "refused": float(r), "rate": r / t}
            for agent, (t, r) in counts.items()
            if r
        }

    return reference


def _refusals_kql(vocab: Vocabulary) -> str:
    n = names(vocab)
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({WEEK_M}m)",
        extend={"agent": "agent", "result": "." + n.result},
    )
    return "\n".join(
        [
            f"let worded_traces = {verdict_kql(WEEK_M, finding=REFUSAL)}"
            " | distinct trace | extend worded = true;",
            rows,
            "| join kind=leftouter worded_traces on $left.OperationId == $right.trace",
            f"| extend declined = result in ({metrics._kql_list(REFUSED)}) or isnotnull(worded)",
            "| summarize turns = count(), refused = countif(declined) by agent",
            "| where refused > 0",
            "| extend rate = todouble(refused) / turns",
            "| project agent, turns, refused, rate",
        ]
    )


# ------------------------------------------------------------- F7


def _worst_kinds(vocab: Vocabulary):
    n = names(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        failed_by_rule = {v.trace for v in failed_verdicts(verdicts, now, WEEK_M)}
        counts: dict[tuple[str, str], list[int]] = {}
        for sp, failed in steps(spans, TURN, vocab):
            intent = attr(sp, n.intent)
            if not intent or not within(sp.start, now, WEEK_M):
                continue
            bad = result_of(sp, failed, n) in BAD or sp.trace_id in failed_by_rule
            c = counts.setdefault((attr(sp, vocab.agent), intent), [0, 0])
            c[0] += 1
            c[1] += bad
        return {
            key: {"turns": float(t), "bad": float(b), "rate": b / t}
            for key, (t, b) in counts.items()
            if t >= MIN_TURNS_PER_KIND and b
        }

    return reference


def _worst_kinds_kql(vocab: Vocabulary) -> str:
    n = names(vocab)
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({WEEK_M}m)",
        extend={"agent": "agent", "intent": "." + n.intent, "result": "." + n.result},
    )
    return "\n".join(
        [
            f"let judged_traces = {verdict_kql(WEEK_M)}"
            " | distinct trace | extend judged_bad = true;",
            rows,
            '| where intent != ""',
            "| join kind=leftouter judged_traces on $left.OperationId == $right.trace",
            f"| extend is_bad = failed or result in ({metrics._kql_list(BAD)})"
            " or isnotnull(judged_bad)",
            "| summarize turns = count(), bad = countif(is_bad) by agent, intent",
            f"| where turns >= {MIN_TURNS_PER_KIND} and bad > 0",
            "| extend rate = todouble(bad) / turns",
            "| order by rate desc",
            "| project agent, intent, turns, bad, rate",
        ]
    )


# ------------------------------------------------------------- cases


def turn(
    vocab: Vocabulary,
    start: float,
    *,
    result: str = "",
    conversation: str = "",
    failed: bool = False,
    agent: str = "claims",
    trace: str = "",
    **more: Any,
) -> Span:
    n = names(vocab)
    extra = dict(more)
    if result:
        extra[n.result] = result
    return make_span(
        TURN,
        start,
        vocab=vocab,
        agent=agent,
        conversation=conversation,
        failed=failed,
        trace=trace,
        **kw(extra),
    )


def verdict(
    at: float,
    trace: str,
    label: str = "fail",
    *,
    finding: str = "",
    rule: str = "tone",
    check: str = "",
    synthetic: bool = False,
    agent: str = "claims",
    session: str = "",
) -> Verdict:
    return Verdict(
        at=at,
        rule=rule,
        check=check,
        label=label,
        session=session,
        trace=trace,
        finding_kinds=(finding,) if finding else (),
        agent=agent,
        synthetic=synthetic,
    )


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    n = names(vocab)
    now = 1_000_000.0
    day = 24 * 3600.0

    def t(start: float, **kwargs: Any) -> Span:
        return turn(vocab, start, **kwargs)

    # F1
    resolved = t(now - 5000, result="completed", conversation="c1")
    handed = (
        t(now - 4000, result="escalated", conversation="c2"),
        t(now - 3900, result="completed", conversation="c2"),
    )
    broke = (
        t(now - 3000, result="completed", conversation="c3"),
        t(now - 2900, conversation="c3", failed=True),
    )
    unknown = (t(now - 2000, conversation="c4"), t(now - 1900, conversation="c5"))
    # F2
    week = (
        feedback_span(vocab, now - 3600, True),
        feedback_span(vocab, now - 3500, True),
        feedback_span(vocab, now - 3400, False),
        feedback_span(vocab, now - day, False),
        feedback_span(vocab, now - day + 100, False),
    )
    long_ago = (feedback_span(vocab, now - 9 * day, False),)
    # F6
    plain = t(now - 900, result="completed", trace="t1")
    said_no = t(now - 800, result="refused", trace="t2")
    worded = t(now - 700, result="completed", trace="t3")
    passed = t(now - 600, result="completed", trace="t4")
    refusal_verdicts = (
        verdict(now - 650, "t3", finding=REFUSAL),
        verdict(now - 550, "t4", "pass", finding=REFUSAL),
        verdict(now - 850, "t1", finding=REFUSAL, synthetic=True),
    )
    # F7
    refund = (
        t(now - 5000, trace="r1", failed=True, **{n.intent: "refund"}),
        t(now - 4900, trace="r2", result="refused", **{n.intent: "refund"}),
        t(now - 4800, trace="r3", result="completed", **{n.intent: "refund"}),
        t(now - 4700, trace="r4", result="completed", **{n.intent: "refund"}),
        t(now - 4600, trace="r5", result="completed", **{n.intent: "refund"}),
    )
    balance = tuple(
        t(now - 3000 + i, trace=f"b{i}", result="completed", **{n.intent: "balance"})
        for i in range(5)
    )
    rare = (
        t(now - 2000, trace="x1", failed=True, **{n.intent: "rare"}),
        t(now - 1990, trace="x2", failed=True, **{n.intent: "rare"}),
    )
    no_kind = (t(now - 1000, trace="z1", failed=True),)
    refund_verdicts = (verdict(now - 4700, "r3"),)

    return (
        Insight(
            "resolved_without_human",
            "Share of conversations resolved without a human",
            ("F1",),
            QUERY,
            _resolved_kql(vocab),
            _resolved(vocab),
            (
                Case(
                    "one resolved, one handed over, one that broke at the end",
                    (resolved, *handed, *broke, *unknown),
                    now=now,
                    expect={("claims",): {"conversations": 3, "resolved": 1, "share": 1 / 3}},
                ),
                Case("turns that never say how they ended", unknown, now=now),
            ),
            needs=(vocab.agent, vocab.conversation, n.result),
            what="Per agent over a week: conversations whose last turn completed and in which "
            "no turn was escalated or waited for approval, out of all with a known ending.",
        ),
        Insight(
            "feedback_trend",
            "Thumbs up and down, day by day",
            ("F2",),
            QUERY,
            _feedback_kql(vocab),
            _feedback(vocab),
            (
                Case(
                    "two days of ratings",
                    (*week, plain),
                    now=now,
                    expect={
                        ("claims", "1970-01-11"): {"ratings": 2, "down": 2, "down_share": 1.0},
                        ("claims", "1970-01-12"): {"ratings": 3, "down": 1, "down_share": 1 / 3},
                    },
                ),
                Case("no ratings this week", (*long_ago, plain), now=now),
            ),
            needs=(vocab.agent, n.feedback_attr, *(k for k in n.feedback_source if k)),
            what="Per agent and day over a week: how many ratings, how many thumbs down, "
            "and their share.",
        ),
        Insight(
            "refusal_rate",
            'How often the agent refuses or says "I can\'t help"',
            ("F6",),
            QUERY,
            _refusals_kql(vocab),
            _refusals(vocab),
            (
                Case(
                    "one refused, one declined in words",
                    (plain, said_no, worded, passed),
                    refusal_verdicts,
                    now=now,
                    expect={("claims",): {"turns": 4, "refused": 2, "rate": 0.5}},
                ),
                Case("nothing refused", (plain, worded, passed), refusal_verdicts[1:], now=now),
            ),
            needs=(vocab.agent, n.result, "gen_ai.evaluation.name", "evalharness.finding_kinds"),
            what="Per agent over a week: turns the agent ended as refused, or that a rule "
            f"failed with the finding kind `{REFUSAL}`, out of all turns.",
        ),
        Insight(
            "worst_question_kinds",
            "The kinds of question handled worst",
            ("F7",),
            QUERY,
            _worst_kinds_kql(vocab),
            _worst_kinds(vocab),
            (
                Case(
                    "refunds go badly, balances do not",
                    (*refund, *balance, *rare, *no_kind),
                    refund_verdicts,
                    now=now,
                    expect={("claims", "refund"): {"turns": 5, "bad": 3, "rate": 0.6}},
                ),
                Case("every kind goes well", balance + (refund[3], refund[4]), now=now),
            ),
            needs=(vocab.agent, n.intent, n.result, "gen_ai.evaluation.name"),
            what="Per agent and kind of question over a week (at least "
            f"{MIN_TURNS_PER_KIND} turns): the share of turns that failed, were refused or "
            "escalated, or that a rule failed. Worst first.",
            params={"min_turns": MIN_TURNS_PER_KIND},
        ),
    )
