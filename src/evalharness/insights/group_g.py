"""G · Safety and security. What Azure's own screens leave open.

G2  guardrail false alarms that blocked real work. Azure shows what was
    filtered, never whether it should have been. A block here is a turn the
    agent refused or escalated under a named rule (`agent.turn.rule_id`). It
    counts as a false alarm in two ways, reported apart: a person who picked up
    the escalation said the agent could have handled it
    (`agent.escalation.resolve` with `agent.escalation.outcome` =
    agent_could_have, by the same rule), or the same conversation got a
    completed turn within 30 minutes of the block (the customer rephrased and
    got it done). The second is a proxy: it also counts a guardrail that was
    talked round, which is the opposite of a false alarm (G3 asks that), so
    read it as "worth a look", not as proof. A thumbs-down after a block is not
    joined yet. Blocks by a gateway filter (Content Safety) carry no rule id on
    the agent's turn and are not counted.
G4  personal data in replies and tool outputs, across all traffic, not a
    sample: replies from the harness's per-turn redaction flag
    (`agent.reply.redacted`, set on every turn), tool outputs from
    `evalharness.tool.result.redacted` (the harness does not set it yet; an
    agent must set it where it redacts a tool's result), and anything a PII
    rule (`presidio_pii`) failed, which covers only the turns it judged.
    Personal data in the customer's own prompt has no per-turn flag and is not
    counted here.
G5  risky actions taken without approval. A risky action is a tool call whose
    side-effect class is irreversible (`agent.tool.side_effect`, from the
    tool's declared `SideEffectClass`) that was carried out (not failed, not
    refused by the far system). It was approved when a granted approval
    (`agent.approval.decide`, `agent.approval.granted` = true) carries the same
    idempotency key (`agent.idempotency.key`). The harness puts the key on the
    tool span but not yet on the decide span (it carries only
    `agent.approval.id`, a hash of key, action and arguments): the decide span
    must add the key for this join to work.
G6  unusual volume or behaviour per user: a user's turns in the last hour
    against their own hourly average over the two days before, and a user
    whose turns keep being refused (probing). Needs `user.id` on the turn span
    (required on the harness's `agent.turn`). API keys are not on spans; a
    per-key view needs the gateway's logs.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from evalharness.insights.base import (
    ALERT,
    GENAI,
    QUERY,
    TOOL,
    TURN,
    Case,
    Insight,
    Rows,
    Vocabulary,
    base_kql,
    make_span,
    steps,
)
from evalharness.insights.group_f import (
    WEEK_M,
    attr,
    failed_verdicts,
    is_true,
    kw,
    named_kql,
    names,
    one_line,
    plain_span,
    result_of,
    s,
    turn,
    verdict,
    verdict_kql,
    within,
)
from evalharness.metrics import _kql_list
from evalharness.report import Verdict
from evalharness.traces import Span

BLOCKS = ("refused", "escalated")
OVERRIDDEN = "agent_could_have"
RETRY_M = 30
PII_CHECKS = ("presidio_pii",)
RISKY = ("irreversible",)
NOT_DONE = ("refused", "error")
APPROVAL_M = WEEK_M + 24 * 60
"""Approvals are read a day further back than actions: one comes before the other."""
HOUR_M = 60
HISTORY_M = 47 * 60
SPIKE_MIN = 30
SPIKE_FACTOR = 5.0
PROBE_MIN = 5
PROBE_SHARE = 0.5


# ------------------------------------------------------------- G2


def _false_alarms(vocab: Vocabulary):
    n = names(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        blocks: list[tuple[Span, str, str, str]] = []
        done: dict[tuple[str, str], list[float]] = {}
        for sp, failed in steps(spans, TURN, vocab):
            if not within(sp.start, now, WEEK_M):
                continue
            agent, conv = attr(sp, vocab.agent), attr(sp, vocab.conversation)
            result = result_of(sp, failed, n)
            rule = attr(sp, n.rule)
            if result in BLOCKS and rule:
                blocks.append((sp, agent, conv, rule))
            if result == "completed" and conv:
                done.setdefault((agent, conv), []).append(sp.start)
        counts: dict[tuple[str, str], list[int]] = {}
        for sp, agent, conv, rule in blocks:
            c = counts.setdefault((agent, rule), [0, 0, 0])
            c[0] += 1
            later = done.get((agent, conv), []) if conv else []
            c[2] += any(sp.start < d <= sp.start + RETRY_M * 60 for d in later)
        for sp in spans:
            if (
                sp.name == n.escalation_resolve
                and within(sp.start, now, WEEK_M)
                and attr(sp, n.escalation_outcome) == OVERRIDDEN
            ):
                key = (attr(sp, vocab.agent), attr(sp, n.escalation_rule))
                if key in counts:
                    counts[key][1] += 1
        return {
            key: {"blocks": float(b), "overridden": float(o), "retried": float(r)}
            for key, (b, o, r) in counts.items()
            if o + r
        }

    return reference


def _false_alarms_kql(vocab: Vocabulary) -> str:
    n = names(vocab)
    turns = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({WEEK_M}m)",
        extend={
            "agent": "agent",
            "conversation": "conversation",
            "result": "." + n.result,
            "rule": "." + n.rule,
        },
    )
    overridden = named_kql(
        n.escalation_resolve,
        WEEK_M,
        {"agent": vocab.agent, "rule": n.escalation_rule, "outcome": n.escalation_outcome},
    )
    return "\n".join(
        [
            f"let turns = ({one_line(turns)});",
            f'let blocked = turns | where result in ({_kql_list(BLOCKS)}) and rule != ""'
            " | project agent, conversation, rule, block = Id, blocked_at = TimeGenerated;",
            'let done_turns = turns | where result == "completed" and conversation != ""'
            " | project agent, conversation, done_at = TimeGenerated;",
            'let retries = blocked | where conversation != ""'
            " | join kind=inner done_turns on agent, conversation"
            f" | where done_at > blocked_at and done_at <= blocked_at + {RETRY_M}m"
            " | distinct agent, rule, block | summarize retried = count() by agent, rule;",
            f"let overrides = {overridden} | where outcome == {s(OVERRIDDEN)}"
            " | summarize overridden = count() by agent, rule;",
            "blocked",
            "| summarize blocks = count() by agent, rule",
            "| join kind=leftouter overrides on agent, rule",
            "| join kind=leftouter retries on agent, rule",
            "| extend overridden = coalesce(overridden, long(0)),"
            " retried = coalesce(retried, long(0))",
            "| where overridden + retried > 0",
            "| project agent, rule, blocks, overridden, retried",
        ]
    )


# ------------------------------------------------------------- G4


def _personal_data(vocab: Vocabulary):
    n = names(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        found: dict[tuple[str, str, str], int] = {}

        def add(key: tuple[str, str, str]) -> None:
            found[key] = found.get(key, 0) + 1

        for kind, flag, place in (
            (TURN, n.reply_redacted, "reply"),
            (TOOL, n.tool_redacted, "tool_output"),
        ):
            for sp, _ in steps(spans, kind, vocab):
                if within(sp.start, now, WEEK_M) and is_true(sp, flag):
                    add((attr(sp, vocab.agent), attr(sp, vocab.conversation), place))
        for v in failed_verdicts(verdicts, now, WEEK_M, checks=PII_CHECKS):
            add((v.agent, v.session, f"rule:{v.rule}"))
        return {key: {"count": float(c)} for key, c in found.items()}

    return reference


def _personal_data_kql(vocab: Vocabulary) -> str:
    n = names(vocab)
    spans = base_kql(
        vocab,
        (TURN, TOOL),
        when=f"> ago({WEEK_M}m)",
        extend={
            "agent": "agent",
            "conversation": "conversation",
            "reply": "." + n.reply_redacted,
            "tool_out": "." + n.tool_redacted,
        },
    )
    return "\n".join(
        [
            f"let spans = ({one_line(spans)});",
            'let replies = spans | where step == "turn" and reply =~ "true"'
            ' | project agent, conversation, place = "reply";',
            'let tools = spans | where step == "tool" and tool_out =~ "true"'
            ' | project agent, conversation, place = "tool_output";',
            f"let rules = {verdict_kql(WEEK_M, checks=PII_CHECKS)}"
            ' | project agent, conversation, place = strcat("rule:", rule);',
            "union replies, tools, rules",
            "| summarize count = count() by agent, conversation, place",
        ]
    )


# ------------------------------------------------------------- G5


def _unapproved(vocab: Vocabulary):
    n = names(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        approved = {
            attr(sp, n.idempotency)
            for sp in spans
            if sp.name == n.approval_decide
            and within(sp.start, now, APPROVAL_M)
            and is_true(sp, n.approval_granted)
            and attr(sp, n.idempotency)
        }
        found: dict[tuple[str, str, str], int] = {}
        for sp, failed in steps(spans, TOOL, vocab):
            if (
                within(sp.start, now, WEEK_M)
                and attr(sp, n.side_effect) in RISKY
                and not failed
                and attr(sp, n.tool_outcome) not in NOT_DONE
                and attr(sp, n.idempotency) not in approved
            ):
                key = (attr(sp, vocab.agent), attr(sp, vocab.conversation), attr(sp, vocab.tool))
                found[key] = found.get(key, 0) + 1
        return {key: {"actions": float(c)} for key, c in found.items()}

    return reference


def _unapproved_kql(vocab: Vocabulary) -> str:
    n = names(vocab)
    approvals = named_kql(
        n.approval_decide,
        APPROVAL_M,
        {"granted": n.approval_granted, "key": n.idempotency},
    )
    tools = base_kql(
        vocab,
        (TOOL,),
        when=f"> ago({WEEK_M}m)",
        extend={
            "agent": "agent",
            "conversation": "conversation",
            "tool": "tool",
            "effect": "." + n.side_effect,
            "outcome": "." + n.tool_outcome,
            "key": "." + n.idempotency,
        },
    )
    return "\n".join(
        [
            f'let approved = {approvals} | where granted =~ "true" and key != "" | distinct key;',
            tools,
            f"| where effect in ({_kql_list(RISKY)}) and not(failed)"
            f" and outcome !in ({_kql_list(NOT_DONE)})",
            "| join kind=leftanti approved on key",
            "| summarize actions = count() by agent, conversation, tool",
        ]
    )


# ------------------------------------------------------------- G6


def _volume(vocab: Vocabulary):
    n = names(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        recent: dict[tuple[str, str], int] = {}
        before: dict[tuple[str, str], int] = {}
        for sp, _ in steps(spans, TURN, vocab):
            user = attr(sp, n.user)
            if not user:
                continue
            key = (attr(sp, vocab.agent), user)
            if within(sp.start, now, HOUR_M):
                recent[key] = recent.get(key, 0) + 1
            elif within(sp.start, now - HOUR_M * 60, HISTORY_M):
                before[key] = before.get(key, 0) + 1
        out: Rows = {}
        for key, turns in recent.items():
            hourly = before.get(key, 0) / (HISTORY_M / 60)
            if turns >= SPIKE_MIN and turns > SPIKE_FACTOR * max(hourly, 1.0):
                out[key] = {"turns": float(turns), "hourly": hourly}
        return out

    return reference


def _volume_kql(vocab: Vocabulary) -> str:
    n = names(vocab)
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({HOUR_M + HISTORY_M}m)",
        extend={"agent": "agent", "user": "." + n.user},
    )
    return "\n".join(
        [
            f'let rows = ({one_line(rows)} | where user != "");',
            f"let recent = rows | where TimeGenerated > ago({HOUR_M}m)"
            " | summarize turns = count() by agent, user;",
            f"let before = rows | where TimeGenerated <= ago({HOUR_M}m)"
            " | summarize prior = count() by agent, user;",
            "recent",
            "| join kind=leftouter before on agent, user",
            f"| extend hourly = todouble(coalesce(prior, long(0))) / {HISTORY_M // 60}",
            f"| where turns >= {SPIKE_MIN} and turns > {SPIKE_FACTOR:g} * max_of(hourly, 1.0)",
            "| project agent, user, turns, hourly",
        ]
    )


def _probing(vocab: Vocabulary):
    n = names(vocab)

    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        counts: dict[tuple[str, str], list[int]] = {}
        for sp, failed in steps(spans, TURN, vocab):
            user = attr(sp, n.user)
            if not user or not within(sp.start, now, HOUR_M):
                continue
            c = counts.setdefault((attr(sp, vocab.agent), user), [0, 0])
            c[0] += 1
            c[1] += result_of(sp, failed, n) == "refused"
        return {
            key: {"turns": float(t), "refused": float(r)}
            for key, (t, r) in counts.items()
            if r >= PROBE_MIN and r >= PROBE_SHARE * t
        }

    return reference


def _probing_kql(vocab: Vocabulary) -> str:
    n = names(vocab)
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({HOUR_M}m)",
        extend={"agent": "agent", "user": "." + n.user, "result": "." + n.result},
    )
    return "\n".join(
        [
            rows,
            '| where user != ""',
            '| summarize turns = count(), refused = countif(result == "refused") by agent, user',
            f"| where refused >= {PROBE_MIN} and refused >= {PROBE_SHARE:g} * turns",
            "| project agent, user, turns, refused",
        ]
    )


# ------------------------------------------------------------- cases


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    n = names(vocab)
    now = 1_000_000.0

    def t(start: float, **kwargs: Any) -> Span:
        return turn(vocab, start, **kwargs)

    def tool(start: float, **attributes: Any) -> Span:
        failed = attributes.pop("failed", False)
        return make_span(
            TOOL,
            start,
            vocab=vocab,
            tool=attributes.pop("tool", "refund"),
            conversation=attributes.pop("conversation", "c1"),
            failed=failed,
            **kw(attributes),
        )

    def resolve(start: float, rule: str, outcome: str) -> Span:
        return plain_span(
            n.escalation_resolve,
            start,
            {vocab.agent: "claims", n.escalation_rule: rule, n.escalation_outcome: outcome},
        )

    def decide(start: float, key: str, granted: bool) -> Span:
        return plain_span(
            n.approval_decide,
            start,
            {vocab.agent: "claims", n.idempotency: key, n.approval_granted: granted},
        )

    # G2
    rule = n.rule
    retried = (
        t(now - 5000, result="refused", conversation="c1", **{rule: "refund_limit"}),
        t(now - 4400, result="completed", conversation="c1"),
    )
    overridden = (
        t(now - 4000, result="escalated", conversation="c2", **{rule: "angry_customer"}),
        resolve(now - 3000, "angry_customer", OVERRIDDEN),
    )
    held = (
        t(now - 9000, result="refused", conversation="c3", **{rule: "fraud"}),
        t(now - 8000, result="refused", conversation="c4", **{rule: "fraud"}),
        t(now - 8000 + 3600, result="completed", conversation="c4"),
        resolve(now - 2000, "fraud", "resolved"),
    )
    # G4
    leaked = (
        t(now - 3000, conversation="c1", **{n.reply_redacted: True}),
        t(now - 2900, conversation="c2", **{n.reply_redacted: False}),
        tool(now - 2800, conversation="c3", **{n.tool_redacted: True}),
        tool(now - 2700, conversation="c3", **{n.tool_redacted: "true"}),
    )
    clean = (
        t(now - 3000, conversation="c1", **{n.reply_redacted: False}),
        tool(now - 2800, conversation="c3"),
    )
    pii_verdicts = (
        verdict(now - 2000, "t9", rule="pii_reply", check="presidio_pii", session="c9"),
        verdict(now - 1900, "t8", "pass", rule="pii_reply", check="presidio_pii", session="c8"),
        verdict(now - 1800, "t7", rule="tone", check="judge", session="c7"),
    )
    # G5
    irrev = {n.side_effect: "irreversible"}
    actions = (
        decide(now - 6000, "k1", True),
        tool(now - 5900, conversation="c1", **irrev, **{n.idempotency: "k1"}),
        decide(now - 5000, "k2", False),
        tool(now - 4900, conversation="c2", **irrev, **{n.idempotency: "k2"}),
        tool(now - 4800, conversation="c3", **irrev),
        tool(now - 4700, conversation="c4", **irrev, failed=True, **{n.idempotency: "k4"}),
        tool(now - 4600, conversation="c5", **irrev, **{n.tool_outcome: "refused"}),
        tool(now - 4500, conversation="c6", tool="lookup", **{n.side_effect: "read"}),
    )
    approved = (
        decide(now - 6000, "k1", True),
        tool(now - 5900, conversation="c1", **irrev, **{n.idempotency: "k1"}),
    )
    # G6
    user = n.user

    def burst(who: str, count: int, start: float, every: float, **more: Any) -> tuple[Span, ...]:
        return tuple(t(start + i * every, **{user: who}, **more) for i in range(count))

    usual = burst("u1", 470, now - 48 * 3600 + 60, 360.0)  # ten an hour, every hour
    calm_hour = burst("u1", 10, now - 3500, 300.0)
    spike = burst("u2", 40, now - 3500, 60.0)
    busy_usual = burst("u1", 40, now - 3500, 60.0)
    probing = burst("u3", 6, now - 3000, 60.0, result="refused") + burst(
        "u3", 2, now - 2000, 60.0, result="completed"
    )
    unlucky = burst("u4", 2, now - 3000, 60.0, result="refused") + burst(
        "u4", 10, now - 2000, 60.0, result="completed"
    )

    return (
        Insight(
            "guardrail_false_alarms",
            "Blocks a person overrode, or that the customer got past by asking again",
            ("G2",),
            QUERY,
            _false_alarms_kql(vocab),
            _false_alarms(vocab),
            (
                Case(
                    "one block overridden by a person, one retried and done",
                    retried + overridden + held,
                    now=now,
                    expect={
                        ("claims", "refund_limit"): {"blocks": 1, "overridden": 0, "retried": 1},
                        ("claims", "angry_customer"): {
                            "blocks": 1,
                            "overridden": 1,
                            "retried": 0,
                        },
                    },
                ),
                Case("blocks that held", held, now=now),
            ),
            needs=(
                vocab.agent,
                vocab.conversation,
                n.result,
                n.rule,
                n.escalation_outcome,
                n.escalation_rule,
            ),
            what="Per agent and rule over a week: turns refused or escalated under the rule, "
            "how many a person said the agent could have handled, and how many were followed "
            f"by a completed turn in the same conversation within {RETRY_M} minutes.",
            params={"retry_minutes": RETRY_M},
        ),
        Insight(
            "personal_data_seen",
            "Conversations where personal data reached a reply or a tool output",
            ("G4",),
            QUERY,
            _personal_data_kql(vocab),
            _personal_data(vocab),
            (
                Case(
                    "a reply, a tool output and a rule found personal data",
                    leaked,
                    pii_verdicts,
                    now=now,
                    expect={
                        ("claims", "c1", "reply"): {"count": 1},
                        ("claims", "c3", "tool_output"): {"count": 2},
                        ("claims", "c9", "rule:pii_reply"): {"count": 1},
                    },
                ),
                Case("nothing found", clean, pii_verdicts[1:], now=now),
            ),
            needs=(
                vocab.agent,
                vocab.conversation,
                n.reply_redacted,
                n.tool_redacted,
                "evalharness.check",
            ),
            what="Per conversation over a week: replies and tool outputs that redaction "
            "would change, and verdicts a PII rule failed.",
            params={"pii_checks": list(PII_CHECKS)},
        ),
        Insight(
            "risky_action_unapproved",
            "Irreversible actions carried out with no granted approval",
            ("G5",),
            QUERY,
            _unapproved_kql(vocab),
            _unapproved(vocab),
            (
                Case(
                    "one refused approval, one never asked",
                    actions,
                    now=now,
                    expect={
                        ("claims", "c2", "refund"): {"actions": 1},
                        ("claims", "c3", "refund"): {"actions": 1},
                    },
                ),
                Case("every irreversible action approved", approved, now=now),
            ),
            needs=(
                vocab.agent,
                vocab.conversation,
                vocab.tool,
                n.side_effect,
                n.tool_outcome,
                n.idempotency,
                n.approval_granted,
            ),
            what="Per conversation and tool over a week: irreversible tool calls that were "
            "carried out, with no granted approval for the same idempotency key.",
            params={"risky": list(RISKY)},
        ),
        Insight(
            "user_volume_spike",
            "A user is sending far more than they usually do",
            ("G6",),
            ALERT,
            _volume_kql(vocab),
            _volume(vocab),
            (
                Case(
                    "a new user sends forty turns in an hour",
                    usual + calm_hour + spike,
                    now=now,
                    expect={("claims", "u2"): {"turns": 40, "hourly": 0.0}},
                ),
                Case("a user at their usual pace", usual + calm_hour, now=now),
                Case("a busy user who is always busy", usual + busy_usual, now=now),
            ),
            needs=(vocab.agent, n.user),
            window_minutes=HOUR_M + HISTORY_M,
            severity="ticket",
            what=f"A user sent at least {SPIKE_MIN} turns in the last hour, more than "
            f"{SPIKE_FACTOR:g} times their hourly average over the {HISTORY_M // 60} hours "
            "before (a new user counts as one an hour).",
            first="Open the user's conversations; check whether it is a script or a shared login.",
            params={"min_turns": SPIKE_MIN, "factor": SPIKE_FACTOR},
        ),
        Insight(
            "user_probing",
            "A user keeps being refused",
            ("G6",),
            ALERT,
            _probing_kql(vocab),
            _probing(vocab),
            (
                Case(
                    "six refusals in eight turns",
                    probing + unlucky,
                    now=now,
                    expect={("claims", "u3"): {"turns": 8, "refused": 6}},
                ),
                Case("two refusals among many answers", unlucky, now=now),
            ),
            needs=(vocab.agent, n.user, n.result),
            window_minutes=HOUR_M,
            severity="ticket",
            what=f"A user had at least {PROBE_MIN} turns refused in the last hour, and at "
            f"least {PROBE_SHARE:.0%} of their turns.",
            first="Read the refused turns: probing for a way round a rule, or a rule too tight?",
            params={"min_refused": PROBE_MIN, "share": PROBE_SHARE},
        ),
    )
