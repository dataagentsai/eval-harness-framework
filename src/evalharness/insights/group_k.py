"""K · Can we trust the data? What Azure's own screens leave open.

K1  traces missing, dropped or sampled out. A trace that never arrived cannot
    be counted from the traces that did, so the agent must say what it sent.
    Here it numbers its turns: `evalharness.turn.index` on each turn span, 1, 2,
    3 … within a conversation (the GenAI conventions have no such attribute).
    Turns missing between the first and last that arrived are counted per
    agent; the alert fires when more than 2 % of the expected turns are gone.
    What this cannot see: a lost first or last turn, and a conversation lost
    whole. For those the agent must also emit a count of turns it ran (a
    counter in the number store) to compare with the turns that arrived; and
    App Insights' own sampling is read from its `ItemCount` column, which a
    span does not carry and so is not part of the reference here.
K2  agents sending traces without what checks need: per agent, the share of
    turns with no conversation id (`gen_ai.conversation.id`), no user id
    (`user.id`), and the share of model calls with no message content
    (`gen_ai.input.messages`; content capture off). Agents with no gap are
    left out. Content recorded as span events (the older GenAI form) is not
    seen here.
K4  spans not linked end to end: step spans whose parent is not among the
    spans that arrived for the same trace (an orphan), and model or tool calls
    with no parent at all (outside any turn). A root counts as one with no
    parent id, or with the trace id as its parent (as App Insights writes it).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace

from evalharness.insights.base import (
    ALERT,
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
    make_span,
    step_of,
)
from evalharness.report import Verdict
from evalharness.traces import Span

INDEX = "evalharness.turn.index"
USER = "user.id"
CONTENT = "gen_ai.input.messages"
DAY_M = 24 * 60
PARENT_SLACK_M = 60
"""How much earlier than the window a parent may have started and still be found."""
MIN_EXPECTED = 20
MISSING_SHARE = 0.02


def _text(span: Span, key: str) -> str:
    value = span.attributes.get(key, "")
    return "" if value is None else str(value)


def _index(span: Span) -> int | None:
    try:
        return int(str(span.attributes.get(INDEX, "")))
    except ValueError:
        return None


# ------------------------------------------------------------- K1


def _missing(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        seen: dict[tuple[str, str], set[int]] = defaultdict(set)
        for s in spans:
            if step_of(s, vocab) != TURN or not now - DAY_M * 60 < s.start <= now:
                continue
            index, conversation = _index(s), _text(s, vocab.conversation)
            if index is not None and conversation:
                seen[(_text(s, vocab.agent), conversation)].add(index)
        totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for (agent, _), indexes in seen.items():
            totals[agent][0] += max(indexes) - min(indexes) + 1
            totals[agent][1] += len(indexes)
        out: Rows = {}
        for agent, (expected, arrived) in totals.items():
            share = (expected - arrived) / expected
            if expected >= MIN_EXPECTED and share > MISSING_SHARE:
                out[(agent,)] = {
                    "expected": float(expected),
                    "arrived": float(arrived),
                    "share_missing": share,
                }
        return out

    return reference


def _missing_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({DAY_M}m)",
        extend={"agent": "agent", "conversation": "conversation", "index_text": f".{INDEX}"},
    )
    return "\n".join(
        [
            rows,
            "| extend turn_index = toint(index_text)",
            '| where isnotnull(turn_index) and conversation != ""',
            "| summarize lo = min(turn_index), hi = max(turn_index), got = dcount(turn_index, 4)"
            " by agent, conversation",
            "| summarize expected = sum(hi - lo + 1), arrived = sum(got) by agent",
            "| extend gap = todouble(expected - arrived) / expected",
            f"| where expected >= {MIN_EXPECTED} and gap > {MISSING_SHARE:g}",
            "| project agent, expected, arrived, share_missing = gap",
        ]
    )


# ------------------------------------------------------------- K2


def _unlabelled(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for s in spans:
            step = step_of(s, vocab)
            if not step or not now - DAY_M * 60 < s.start <= now:
                continue
            c = counts[_text(s, vocab.agent)]
            if step == TURN:
                c["turns"] += 1
                c["no_session"] += not _text(s, vocab.conversation)
                c["no_user"] += not _text(s, USER)
            elif step == MODEL:
                c["chats"] += 1
                c["no_content"] += not _text(s, CONTENT)
        out: Rows = {}
        for agent, c in counts.items():
            if not (c["no_session"] or c["no_user"] or c["no_content"]):
                continue
            row = {"turns": float(c["turns"]), "chats": float(c["chats"])}
            if c["turns"]:
                row["without_session"] = c["no_session"] / c["turns"]
                row["without_user"] = c["no_user"] / c["turns"]
            if c["chats"]:
                row["without_content"] = c["no_content"] / c["chats"]
            out[(agent,)] = row
        return out

    return reference


def _unlabelled_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TURN, MODEL, TOOL),
        when=f"> ago({DAY_M}m)",
        extend={
            "agent": "agent",
            "conversation": "conversation",
            "user": f".{USER}",
            "content": f".{CONTENT}",
        },
    )
    return "\n".join(
        [
            rows,
            '| summarize turns = countif(step == "turn"),'
            ' no_session = countif(step == "turn" and conversation == ""),'
            ' no_user = countif(step == "turn" and user == ""),'
            ' chats = countif(step == "model"),'
            ' no_content = countif(step == "model" and content == "") by agent',
            "| where no_session > 0 or no_user > 0 or no_content > 0",
            "| extend without_session = iff(turns > 0, todouble(no_session) / turns, real(null)),"
            " without_user = iff(turns > 0, todouble(no_user) / turns, real(null)),"
            " without_content = iff(chats > 0, todouble(no_content) / chats, real(null))",
            "| project agent, turns, chats, without_session, without_user, without_content",
        ]
    )


# ------------------------------------------------------------- K4


def _is_root(span: Span) -> bool:
    return not span.parent_id or span.parent_id == span.trace_id


def _broken(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        ids = {
            (s.trace_id, s.span_id)
            for s in spans
            if now - (DAY_M + PARENT_SLACK_M) * 60 < s.start <= now
        }
        counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
        for s in spans:
            step = step_of(s, vocab)
            if not step or not now - DAY_M * 60 < s.start <= now:
                continue
            c = counts[_text(s, vocab.agent)]
            c[0] += 1
            if not _is_root(s) and (s.trace_id, s.parent_id) not in ids:
                c[1] += 1
            elif _is_root(s) and step != TURN:
                c[2] += 1
        return {
            (agent,): {
                "steps": float(n),
                "orphans": float(orphans),
                "unparented": float(unparented),
                "share": (orphans + unparented) / n,
            }
            for agent, (n, orphans, unparented) in counts.items()
            if orphans + unparented
        }

    return reference


def _broken_kql(vocab: Vocabulary) -> str:
    rows = base_kql(vocab, (TURN, MODEL, TOOL), when=f"> ago({DAY_M}m)", extend={"agent": "agent"})
    return "\n".join(
        [
            "let ids = union AppRequests, AppDependencies"
            f" | where TimeGenerated > ago({DAY_M + PARENT_SLACK_M}m)"
            " | distinct OperationId, Id;",
            rows,
            "| extend root = isempty(ParentId) or ParentId == OperationId",
            "| join kind=leftouter (ids | project OperationId, ParentId = Id, found = true)"
            " on OperationId, ParentId",
            "| summarize steps = count(), orphans = countif(not(root) and isnull(found)),"
            ' unparented = countif(root and step != "turn") by agent',
            "| where orphans + unparented > 0",
            "| extend share = todouble(orphans + unparented) / steps",
            "| project agent, steps, orphans, unparented, share",
        ]
    )


# ------------------------------------------------------------- cases


def _numbered(vocab, conversations, *, start, skip=(), agent="claims", turns=10):
    """Turns numbered 1..`turns` in each conversation, leaving out `skip`."""
    out = []
    for c in range(conversations):
        for i in range(1, turns + 1):
            if (c, i) in skip:
                continue
            out.append(
                make_span(
                    TURN,
                    start + c * 1000 + i * 30.0,
                    vocab=vocab,
                    agent=agent,
                    conversation=f"conv-{agent}-{c}",
                    evalharness__turn__index=i,
                )
            )
    return tuple(out)


def _turn_in_trace(vocab, trace, at, *, agent="claims", parent_of_model="turn"):
    """A turn with a model call and a tool call under it; `parent_of_model` says
    what the model call's parent is: the turn, a span that never arrived, or none."""
    turn = replace(
        make_span(
            TURN, at, vocab=vocab, agent=agent, trace=trace, conversation="c1", user__id="u1"
        ),
        span_id=f"{trace}-turn",
    )
    parent = {"turn": turn.span_id, "lost": f"{trace}-lost", "none": ""}[parent_of_model]
    model = replace(
        make_span(MODEL, at + 0.1, vocab=vocab, agent=agent, trace=trace, model="gpt-4o"),
        span_id=f"{trace}-model",
        parent_id=parent,
    )
    tool = replace(
        make_span(TOOL, at + 0.5, vocab=vocab, agent=agent, trace=trace, tool="get_order"),
        span_id=f"{trace}-tool",
        parent_id=turn.span_id,
    )
    return (turn, model, tool)


def _labelled(vocab, n, *, start, agent="claims", user=True, session=True, content=True):
    out = []
    for i in range(n):
        attrs = {"user__id": f"u{i}"} if user else {}
        out.append(
            make_span(
                TURN,
                start + i * 60.0,
                vocab=vocab,
                agent=agent,
                conversation=f"c{i}" if session else "",
                **attrs,
            )
        )
        chat = {"gen_ai__input__messages": '[{"role":"user"}]'} if content else {}
        out.append(make_span(MODEL, start + i * 60.0 + 1, vocab=vocab, agent=agent, **chat))
    return tuple(out)


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0
    start = now - 6 * 3600
    whole = _numbered(vocab, 3, start=start)  # 30 turns, none missing
    gaps = _numbered(vocab, 3, start=start, skip={(0, 4), (1, 5), (2, 2)})  # 3 of 30 gone
    edges = _numbered(vocab, 3, start=start, skip={(0, 1), (1, 10), (2, 1)})  # ends only
    few = _numbered(vocab, 1, start=start, skip={(0, 5)})  # 10 expected: too few
    linked = _turn_in_trace(vocab, "t1", now - 600) + _turn_in_trace(vocab, "t2", now - 300)
    lost = _turn_in_trace(vocab, "t3", now - 200, parent_of_model="lost")
    loose = _turn_in_trace(vocab, "t4", now - 100, parent_of_model="none")
    return (
        Insight(
            "turns_missing",
            "Turns are missing from the traces that arrived",
            ("K1",),
            ALERT,
            _missing_kql(vocab),
            _missing(vocab),
            (
                Case(
                    "three numbered turns never arrived",
                    gaps,
                    now=now,
                    expect={("claims",): {"expected": 30, "arrived": 27, "share_missing": 0.1}},
                ),
                Case("every numbered turn arrived", whole, now=now),
                Case("a lost first or last turn cannot be seen", edges, now=now),
                Case("too few turns to say", few, now=now),
                Case("turns that carry no number", _labelled(vocab, 30, start=start), now=now),
            ),
            needs=(vocab.agent, vocab.conversation, INDEX),
            window_minutes=DAY_M,
            severity="ticket",
            what=f"Over the last day, more than {MISSING_SHARE:.0%} of an agent's numbered turns "
            "are missing between the first and last turn that arrived of each conversation.",
            first="Check the exporter's queue and drop counters and the sampling settings of "
            "the agent and of App Insights.",
            params={"min_expected": MIN_EXPECTED, "missing_share": MISSING_SHARE},
        ),
        Insight(
            "agents_missing_ids_or_content",
            "Agents whose traces lack session ids, user ids or content",
            ("K2",),
            QUERY,
            _unlabelled_kql(vocab),
            _unlabelled(vocab),
            (
                Case(
                    "one agent sends no user ids and no content",
                    _labelled(vocab, 4, start=start)
                    + _labelled(vocab, 4, start=start, agent="orders", user=False, content=False),
                    now=now,
                    expect={
                        ("orders",): {
                            "turns": 4,
                            "chats": 4,
                            "without_session": 0.0,
                            "without_user": 1.0,
                            "without_content": 1.0,
                        }
                    },
                ),
                Case(
                    "half the turns have no session",
                    _labelled(vocab, 2, start=start)
                    + _labelled(vocab, 2, start=start + 600, session=False),
                    now=now,
                    expect={("claims",): {"without_session": 0.5, "without_user": 0.0}},
                ),
                Case("every agent sends all three", _labelled(vocab, 4, start=start), now=now),
            ),
            needs=(vocab.agent, vocab.conversation, USER, CONTENT),
            window_minutes=DAY_M,
            what="Per agent over the last day, the share of turns without a conversation id or "
            "a user id, and of model calls without message content; agents with no gap omitted.",
            first="Set the missing attribute in the agent's instrumentation, or turn on content "
            "capture where policy allows.",
        ),
        Insight(
            "spans_not_linked",
            "Spans whose parent never arrived, or calls outside any turn",
            ("K4",),
            QUERY,
            _broken_kql(vocab),
            _broken(vocab),
            (
                Case(
                    "a model call whose parent is missing",
                    linked + lost,
                    now=now,
                    expect={
                        ("claims",): {"steps": 9, "orphans": 1, "unparented": 0, "share": 1 / 9}
                    },
                ),
                Case(
                    "a model call with no parent at all",
                    linked + loose,
                    now=now,
                    expect={("claims",): {"orphans": 0, "unparented": 1}},
                ),
                Case("every span linked to its turn", linked, now=now),
            ),
            needs=(vocab.agent,),
            window_minutes=DAY_M + PARENT_SLACK_M,
            what="Per agent over the last day, step spans whose parent is not among the spans "
            "of the same trace, and model or tool calls with no parent.",
            first="Check context propagation across threads, queues and services in the agent.",
        ),
    )
