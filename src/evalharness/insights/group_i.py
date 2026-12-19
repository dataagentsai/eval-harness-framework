"""I · Usage. What Azure's own screens leave open.

I1  users, sessions and requests per day, per agent and per customer. Foundry
    counts runs and sessions and App Insights has its Users blade, but there is
    no customer dimension, and users and sessions are counted only when the
    agent emits their ids. Here requests are turns, sessions are distinct
    `gen_ai.conversation.id`s, users are distinct `user.id`s (the OpenTelemetry
    user attribute), and the customer is `evalharness.customer.id` (the
    conventions name no tenant or customer). Turns without a user id are
    counted apart, so a gap in the ids is never read as few users. The KQL
    counts distinct values with `dcountif(…, 4)`, exact at these sizes and an
    estimate (within 0.2 %) beyond them.
I3  what people ask about, and what is new. Grouping free text into topics needs
    a model or a clustering job; KQL cannot do it, and Azure has nothing built
    in. What spans can answer is which tools the agent was asked to use, per
    day, and which tools were used this week that were not used in the three
    weeks before: a proxy for topics that needs no message content. What
    remains is the topics themselves: a job that reads the first user message
    of each conversation (content capture on), labels it, and writes the label
    back as `evalharness.topic` on the turn. The two queries here then answer
    I3 over that attribute instead of `gen_ai.tool.name`, unchanged in shape.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime

from evalharness.insights.base import (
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
    step_of,
)
from evalharness.report import Verdict
from evalharness.traces import Span

USER = "user.id"
CUSTOMER = "evalharness.customer.id"
USAGE_M = 30 * 24 * 60
WEEK_M = 7 * 24 * 60
HISTORY_M = 21 * 24 * 60


def _text(span: Span, key: str) -> str:
    value = span.attributes.get(key, "")
    return "" if value is None else str(value)


def _day(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d")


# ------------------------------------------------------------- I1


def _usage(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        groups: dict[tuple[str, str, str], list[Span]] = defaultdict(list)
        for s in spans:
            if step_of(s, vocab) == TURN and now - USAGE_M * 60 < s.start <= now:
                key = (_day(s.start), _text(s, vocab.agent), _text(s, CUSTOMER))
                groups[key].append(s)
        out: Rows = {}
        for key, turns in groups.items():
            sessions = {_text(s, vocab.conversation) for s in turns} - {""}
            users = {_text(s, USER) for s in turns} - {""}
            out[key] = {
                "requests": float(len(turns)),
                "sessions": float(len(sessions)),
                "users": float(len(users)),
                "without_user": float(sum(1 for s in turns if not _text(s, USER))),
            }
        return out

    return reference


def _usage_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TURN,),
        when=f"> ago({USAGE_M}m)",
        extend={
            "agent": "agent",
            "conversation": "conversation",
            "user": f".{USER}",
            "customer": f".{CUSTOMER}",
        },
    )
    return "\n".join(
        [
            rows,
            '| extend day = format_datetime(startofday(TimeGenerated), "yyyy-MM-dd")',
            "| summarize requests = count(),"
            ' sessions = dcountif(conversation, conversation != "", 4),'
            ' users = dcountif(user, user != "", 4),'
            ' without_user = countif(user == "") by day, agent, customer',
            "| order by day asc, agent asc, customer asc",
        ]
    )


# ------------------------------------------------------------- I3


def _tool_calls(spans: Sequence[Span], vocab: Vocabulary, lo: float, hi: float):
    for s in spans:
        if step_of(s, vocab) == TOOL and lo < s.start <= hi:
            yield s, _text(s, vocab.agent), _text(s, vocab.tool)


def _by_day(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        out: Rows = {}
        for s, agent, tool in _tool_calls(spans, vocab, now - WEEK_M * 60, now):
            row = out.setdefault((_day(s.start), agent, tool), {"calls": 0.0})
            row["calls"] += 1
        return out

    return reference


def _by_day_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab, (TOOL,), when=f"> ago({WEEK_M}m)", extend={"agent": "agent", "tool": "tool"}
    )
    return "\n".join(
        [
            rows,
            '| extend day = format_datetime(startofday(TimeGenerated), "yyyy-MM-dd")',
            "| summarize calls = count() by day, agent, tool",
            "| order by day asc, calls desc",
        ]
    )


def _new(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        week_lo = now - WEEK_M * 60
        known: dict[str, set[str]] = defaultdict(set)
        for _, agent, tool in _tool_calls(spans, vocab, week_lo - HISTORY_M * 60, week_lo):
            known[agent].add(tool)
        out: Rows = {}
        for _, agent, tool in _tool_calls(spans, vocab, week_lo, now):
            if agent in known and tool not in known[agent]:
                row = out.setdefault((agent, tool), {"calls": 0.0})
                row["calls"] += 1
        return out

    return reference


def _new_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (TOOL,),
        when=f"> ago({WEEK_M + HISTORY_M}m)",
        extend={"agent": "agent", "tool": "tool"},
    )
    return "\n".join(
        [
            f"let rows = ({rows.replace(chr(10), ' ')});",
            f"let known = rows | where TimeGenerated <= ago({WEEK_M}m) | distinct agent, tool;",
            "let seen = known | distinct agent;",
            f"rows | where TimeGenerated > ago({WEEK_M}m)",
            "| summarize calls = count() by agent, tool",
            "| join kind=leftanti known on agent, tool",
            "| join kind=inner seen on agent",
            "| project agent, tool, calls",
            "| order by calls desc",
        ]
    )


# ------------------------------------------------------------- cases


def _turns(vocab, n, *, start, every=600.0, agent="claims", customer="acme", users=3, convs=4):
    out = []
    for i in range(n):
        attrs = {"evalharness__customer__id": customer} if customer else {}
        if users:
            attrs["user__id"] = f"u{i % users}"
        out.append(
            make_span(
                TURN,
                start + i * every,
                vocab=vocab,
                agent=agent,
                conversation=f"{customer}-c{i % convs}" if convs else "",
                **attrs,
            )
        )
    return tuple(out)


def _tools(vocab, names, *, start, agent="claims"):
    return tuple(
        make_span(TOOL, start + i * 60.0, vocab=vocab, agent=agent, tool=name)
        for i, name in enumerate(names)
    )


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0  # 1970-01-12 13:46:40 UTC
    day = 24 * 3600.0
    noon_11 = 864_000.0 + 12 * 3600  # 1970-01-11 12:00 UTC
    acme = _turns(vocab, 6, start=noon_11)
    globex = _turns(vocab, 2, start=noon_11, customer="globex", users=0, convs=1)
    today = _turns(vocab, 3, start=now - 3000, users=1, convs=3)
    old = _turns(vocab, 3, start=now - 40 * day)
    history = _tools(vocab, ["get_order", "issue_refund"] * 5, start=now - 20 * day)
    this_week = _tools(vocab, ["get_order", "get_order", "cancel_order"], start=now - day)
    same_week = _tools(vocab, ["get_order", "issue_refund"], start=now - day)
    other_agent = _tools(vocab, ["cancel_order"], start=now - day, agent="orders")
    return (
        Insight(
            "usage_by_day_and_customer",
            "Users, sessions and requests per day, agent and customer",
            ("I1",),
            QUERY,
            _usage_kql(vocab),
            _usage(vocab),
            (
                Case(
                    "two customers on one day, one on the next",
                    acme + globex + today + old,
                    now=now,
                    expect={
                        ("1970-01-11", "claims", "acme"): {
                            "requests": 6,
                            "sessions": 4,
                            "users": 3,
                            "without_user": 0,
                        },
                        ("1970-01-11", "claims", "globex"): {
                            "requests": 2,
                            "sessions": 1,
                            "users": 0,
                            "without_user": 2,
                        },
                        ("1970-01-12", "claims", "acme"): {
                            "requests": 3,
                            "sessions": 3,
                            "users": 1,
                        },
                    },
                ),
                Case("nothing in the last thirty days", old, now=now),
            ),
            needs=(vocab.agent, vocab.conversation, USER, CUSTOMER),
            window_minutes=USAGE_M,
            what="Per UTC day, agent and customer: turns, distinct sessions, distinct users, "
            "and turns that carried no user id.",
            first="A day with many turns without a user id: the agent is not setting user.id.",
        ),
        Insight(
            "tools_by_day",
            "Which tools people's requests needed, per day",
            ("I3",),
            QUERY,
            _by_day_kql(vocab),
            _by_day(vocab),
            (
                Case(
                    "this week's tool calls",
                    history + this_week,
                    now=now,
                    expect={
                        ("1970-01-11", "claims", "get_order"): {"calls": 2},
                        ("1970-01-11", "claims", "cancel_order"): {"calls": 1},
                    },
                ),
                Case("no tool used this week", history, now=now),
            ),
            needs=(vocab.agent, vocab.tool),
            window_minutes=WEEK_M,
            what="Tool calls per UTC day, agent and tool over the last week: what requests "
            "needed, as a stand-in for topics.",
            first="Read alongside tools_new_this_week; a topic label replaces the tool when set.",
        ),
        Insight(
            "tools_new_this_week",
            "Tools used this week that were not used in the three weeks before",
            ("I3",),
            QUERY,
            _new_kql(vocab),
            _new(vocab),
            (
                Case(
                    "a tool no one needed before",
                    history + this_week,
                    now=now,
                    expect={("claims", "cancel_order"): {"calls": 1}},
                ),
                Case("the same tools as before", history + same_week, now=now),
                Case("an agent with no history is not news", history + other_agent, now=now),
            ),
            needs=(vocab.agent, vocab.tool),
            window_minutes=WEEK_M + HISTORY_M,
            what="Per agent, tools called in the last seven days that it had not called in "
            "the 21 days before.",
            first="Open a few conversations that used the new tool: a new kind of request?",
        ),
    )
