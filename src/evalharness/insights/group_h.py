"""H · Changes and regressions. What Azure's own screens leave open.

H1  what the newest release did to speed, cost and quality together. Foundry
    filters its Monitor tab by version and trends evaluations, but puts no
    release beside the one before it on all three at once. Per agent, the two
    versions seen most recently (by when each first appeared in the last week)
    side by side: turns, mean turn seconds (speed), tokens per turn from the
    model calls in the turn's trace (cost; a price per token is the reader's,
    tokens are what traces carry), and the failure rate among judged
    verdicts of conversations whose latest turn ran that version (quality).
    Mean, not p95: KQL's percentile is an estimate the reference cannot
    match exactly. A prompt or model change shows here only when the agent
    bumps its version with it; L3 lists those changes by attribute.
H3  the provider silently changed the model version: the model that answers a
    request for one model is not one that has answered it before.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

from evalharness.insights.base import (
    ALERT,
    GENAI,
    MODEL,
    QUERY,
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

WINDOW_M = 60
BASELINE_M = 47 * 60  # an Azure log alert looks back 2,880 minutes at most
RELEASES_M = 7 * 24 * 60
INPUT_TOKENS = "gen_ai.usage.input_tokens"
OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
SESSION = "evalharness.session.id"
"""The verdict event's conversation id (`report.Verdict.of`)."""


def _text(span: Span, key: str) -> str:
    value = span.attributes.get(key, "")
    return "" if value is None else str(value)


def _number(span: Span, key: str) -> float:
    try:
        return float(span.attributes.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _impact(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        lo = now - RELEASES_M * 60
        inside = [s for s in spans if lo < s.start <= now]
        tokens: dict[str, float] = defaultdict(float)
        for s in inside:
            if step_of(s, vocab) == MODEL:
                tokens[s.trace_id] += _number(s, INPUT_TOKENS) + _number(s, OUTPUT_TOKENS)
        per: dict[tuple[str, str], list[Span]] = defaultdict(list)
        first: dict[tuple[str, str], float] = {}
        latest: dict[str, tuple[float, str, str]] = {}
        for s in inside:
            if step_of(s, vocab) != TURN:
                continue
            agent, version = _text(s, vocab.agent), _text(s, vocab.version)
            per[(agent, version)].append(s)
            if version:
                first[(agent, version)] = min(first.get((agent, version), s.start), s.start)
            conversation = _text(s, vocab.conversation)
            if conversation and (conversation not in latest or s.start > latest[conversation][0]):
                latest[conversation] = (s.start, agent, version)
        judged: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
        for v in verdicts:
            if v.synthetic or not lo < v.at <= now or v.label not in ("pass", "fail"):
                continue
            if v.session in latest:
                _, agent, version = latest[v.session]
                judged[(agent, version)][0] += 1
                judged[(agent, version)][1] += v.label == "fail"
        releases: dict[str, list[tuple[float, str]]] = defaultdict(list)
        for (agent, version), t in first.items():
            releases[agent].append((t, version))
        out: Rows = {}
        for agent, seen in releases.items():
            if len(seen) < 2:
                continue  # no release to compare with in the week
            seen.sort(reverse=True)
            new, old = seen[0][1], seen[1][1]
            row: dict[str, float] = {}
            for side, version in (("new", new), ("old", old)):
                ts = per[(agent, version)]
                row[f"{side}_turns"] = float(len(ts))
                row[f"{side}_seconds"] = sum(s.end - s.start for s in ts) / len(ts)
                row[f"{side}_tokens"] = sum(tokens[s.trace_id] for s in ts) / len(ts)
                n, fails = judged.get((agent, version), [0, 0])
                if n:
                    row[f"{side}_fail_rate"] = fails / n
            out[(agent, new, old)] = row
        return out

    return reference


def _impact_kql(vocab: Vocabulary) -> str:
    when = f"> ago({RELEASES_M}m)"
    turns = base_kql(
        vocab,
        (TURN,),
        when=when,
        extend={"agent": "agent", "version": "version", "conversation": "conversation"},
    )
    calls = base_kql(
        vocab,
        (MODEL,),
        when=when,
        extend={"in_tokens": f".{INPUT_TOKENS}", "out_tokens": f".{OUTPUT_TOKENS}"},
    )
    side = (
        "project agent, {s}_version = version, {s}_turns = turns, {s}_seconds = seconds, "
        "{s}_tokens = tokens, {s}_fail_rate = fail_rate"
    )
    return "\n".join(
        [
            f"let turn_rows = ({turns.replace(chr(10), ' ')}"
            " | project OperationId, TimeGenerated, agent, version, conversation,"
            " seconds = DurationMs / 1000.0);",
            f"let trace_tok = ({calls.replace(chr(10), ' ')}"
            " | summarize trace_tokens = sum(coalesce(todouble(in_tokens), 0.0)"
            " + coalesce(todouble(out_tokens), 0.0)) by OperationId);",
            "let releases = turn_rows | where version != ''"
            " | summarize first_seen = min(TimeGenerated) by agent, version"
            " | order by agent asc, first_seen desc"
            " | extend release_rank = row_number(1, agent != prev(agent))"
            " | where release_rank <= 2;",
            "let speed = turn_rows | join kind=leftouter trace_tok on OperationId"
            " | summarize turns = count(), seconds = avg(seconds),"
            " all_tokens = sum(coalesce(trace_tokens, 0.0)) by agent, version"
            " | extend tokens = all_tokens / turns;",
            "let last_turn = turn_rows | where conversation != ''"
            " | summarize arg_max(TimeGenerated, agent, version) by conversation;",
            f"let quality = AppTraces | where TimeGenerated {when}"
            " | where isnotempty(Properties['gen_ai.evaluation.name'])"
            " | where tostring(Properties['evalharness.synthetic']) !~ 'true'"
            f" | extend conversation = tostring(Properties[{kql_json(SESSION)}]),"
            " label = tostring(Properties['gen_ai.evaluation.score.label'])"
            " | where label in ('pass', 'fail')"
            " | join kind=inner last_turn on conversation"
            " | summarize judged = count(), fails = countif(label == 'fail') by agent, version;",
            "let per = speed | join kind=inner releases on agent, version"
            " | join kind=leftouter quality on agent, version"
            " | extend fail_rate = iff(coalesce(judged, 0) > 0,"
            " todouble(fails) / judged, real(null));",
            "let new_ = per | where release_rank == 1 | " + side.format(s="new") + ";",
            "let old_ = per | where release_rank == 2 | " + side.format(s="old") + ";",
            "new_",
            "| join kind=inner old_ on agent",
            "| project agent, new_version, old_version, new_turns, old_turns,"
            " new_seconds, old_seconds, new_tokens, old_tokens, new_fail_rate, old_fail_rate",
        ]
    )


def _release_traffic(vocab, n, *, version, start, seconds, tokens, agent="claims"):
    """`n` turns of one version, each with one model call in its trace."""
    out: list[Span] = []
    for i in range(n):
        at = start + i * 600.0
        ident = f"{agent}-{version}-{i}"
        out.append(
            make_span(
                TURN,
                at,
                vocab=vocab,
                agent=agent,
                version=version,
                seconds=seconds,
                conversation=f"c-{ident}",
                trace=f"t-{ident}",
            )
        )
        out.append(
            make_span(
                MODEL,
                at + 0.1,
                vocab=vocab,
                agent=agent,
                model="gpt-4o",
                seconds=seconds / 2,
                trace=f"t-{ident}",
                gen_ai__usage__input_tokens=tokens * 0.75,
                gen_ai__usage__output_tokens=tokens * 0.25,
            )
        )
    return tuple(out)


def _judged(n, *, fails, version, start, agent="claims", synthetic=False):
    return tuple(
        Verdict(
            start + i * 600.0 + 5,
            "facts",
            "decision_vs_should",
            "fail" if i < fails else "pass",
            f"c-{agent}-{version}-{i}",
            agent=agent,
            synthetic=synthetic,
        )
        for i in range(n)
    )


def _swapped(vocab: Vocabulary):
    def reference(spans: Sequence[Span], verdicts: Sequence[Verdict], now: float) -> Rows:
        recent: dict[tuple[str, str], set[str]] = {}
        known: dict[tuple[str, str], set[str]] = {}
        for s in spans:
            if step_of(s, vocab) != MODEL:
                continue
            answered = str(s.attributes.get(vocab.response_model, ""))
            if not answered:
                continue
            key = (str(s.attributes.get(vocab.agent, "")), str(s.attributes.get(vocab.model, "")))
            if now - WINDOW_M * 60 < s.start <= now:
                recent.setdefault(key, set()).add(answered)
            elif now - (WINDOW_M + BASELINE_M) * 60 < s.start <= now - WINDOW_M * 60:
                known.setdefault(key, set()).add(answered)
        return {
            (*key, answer): {}
            for key, answers in recent.items()
            if key in known
            for answer in answers - known[key]
        }

    return reference


def _swapped_kql(vocab: Vocabulary) -> str:
    rows = base_kql(
        vocab,
        (MODEL,),
        when=f"> ago({WINDOW_M + BASELINE_M}m)",
        extend={"agent": "agent", "asked": "model", "answered": "response_model"},
    )
    return "\n".join(
        [
            f"let rows = ({rows.replace(chr(10), ' ')} | where answered != '');",
            f"let known = rows | where TimeGenerated <= ago({WINDOW_M}m)"
            " | distinct agent, asked, answered;",
            "let seen = known | distinct agent, asked;",
            f"rows | where TimeGenerated > ago({WINDOW_M}m) | distinct agent, asked, answered",
            "| join kind=leftanti known on agent, asked, answered",
            "| join kind=inner seen on agent, asked",
            "| project agent, asked, answered",
        ]
    )


def _calls(vocab, n, *, answered, start, agent="claims", asked="gpt-4o"):
    return tuple(
        make_span(
            MODEL, start + i * 60.0, vocab=vocab, agent=agent, model=asked, response_model=answered
        )
        for i in range(n)
    )


def insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    now = 1_000_000.0
    day = 24 * 3600.0
    before = _calls(vocab, 20, answered="gpt-4o-2024-08-06", start=now - day)
    same = _calls(vocab, 5, answered="gpt-4o-2024-08-06", start=now - 1800)
    swapped = _calls(vocab, 5, answered="gpt-4o-2024-11-20", start=now - 1800)
    new_agent = _calls(vocab, 5, answered="gpt-4o-2024-11-20", start=now - 1800, agent="other")
    v0 = _release_traffic(vocab, 5, version="v0", start=now - 6 * day, seconds=3.0, tokens=50)
    old_v0 = _release_traffic(vocab, 5, version="v0", start=now - 9 * day, seconds=3.0, tokens=50)
    v1 = _release_traffic(vocab, 10, version="v1", start=now - 4 * day, seconds=1.0, tokens=100)
    v2 = _release_traffic(vocab, 10, version="v2", start=now - day, seconds=2.0, tokens=300)
    v1_judged = _judged(10, fails=1, version="v1", start=now - 4 * day)
    v2_judged = _judged(10, fails=4, version="v2", start=now - day)
    test_runs = _judged(5, fails=5, version="v2", start=now - day, synthetic=True)
    return (
        Insight(
            "model_version_changed",
            "The model that answers a request is not the one that answered before",
            ("H3",),
            ALERT,
            _swapped_kql(vocab),
            _swapped(vocab),
            (
                Case(
                    "the provider moved to a new snapshot",
                    before + swapped,
                    now=now,
                    expect={("claims", "gpt-4o", "gpt-4o-2024-11-20"): {}},
                ),
                Case("the same snapshot as before", before + same, now=now),
                Case("an agent with no history is not a swap", before + new_agent, now=now),
                Case(
                    "a response with no model named",
                    before + _calls(vocab, 3, answered="", start=now - 900),
                    now=now,
                ),
            ),
            needs=(vocab.agent, vocab.model, vocab.response_model),
            window_minutes=WINDOW_M + BASELINE_M,
            severity="ticket",
            what="A model deployment answered with a model version it had not answered with "
            "in the previous two days.",
            first="Check the provider's notices; re-run the quality checks on the new version.",
        ),
        Insight(
            "release_impact",
            "The newest release beside the one before it: speed, cost and quality",
            ("H1",),
            QUERY,
            _impact_kql(vocab),
            _impact(vocab),
            (
                Case(
                    "a slower, dearer, worse release",
                    v1 + v2,
                    v1_judged + v2_judged + test_runs,
                    now=now,
                    expect={
                        ("claims", "v2", "v1"): {
                            "new_turns": 10,
                            "old_turns": 10,
                            "new_seconds": 2.0,
                            "old_seconds": 1.0,
                            "new_tokens": 300,
                            "old_tokens": 100,
                            "new_fail_rate": 0.4,
                            "old_fail_rate": 0.1,
                        }
                    },
                ),
                Case(
                    "three releases: the newest two are compared",
                    v0 + v1 + v2,
                    now=now,
                    expect={("claims", "v2", "v1"): {"new_tokens": 300, "old_seconds": 1.0}},
                ),
                Case("one version all week: nothing to compare", v1, v1_judged, now=now),
                Case("a release before the week is out of range", old_v0 + v1, now=now),
            ),
            needs=(
                vocab.agent,
                vocab.version,
                vocab.conversation,
                INPUT_TOKENS,
                OUTPUT_TOKENS,
                SESSION,
                "gen_ai.evaluation.name",
                "gen_ai.evaluation.score.label",
            ),
            window_minutes=RELEASES_M,
            what="Per agent, the two most recent versions of the last week side by side: "
            "turns, mean turn seconds, tokens per turn and the judged failure rate.",
            first="If the new version is worse on any of the three, open H2's side-by-side "
            "and the new version's failed verdicts.",
        ),
    )
