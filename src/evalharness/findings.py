"""Findings: repeats of the same failure grouped into one thing to fix.

A verdict says "this conversation failed this rule". Ops needs "this agent
keeps failing this rule, in this way, since Tuesday", told once, not 400
times. A `Finding` is keyed by agent, rule and the kind of failure, and moves
through a lifecycle each time `update` runs over new verdicts:

    new        first seen in this run
    ongoing    seen before and seen again
    resolved   not seen for `quiet` while the rule kept judging conversations
    regressed  seen again after it was resolved
    snoozed    a person put it aside until a date; it wakes up after
    accepted   a person accepted it as known, with a reason; it never alerts

Only new and regressed findings alert (`alerting_now`).

A finding is never resolved by silence. If its rule judged nothing since it
was last seen (the checks stopped, or the evidence stopped arriving), it stays
as it was: missing evidence is not a fix.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from evalharness.report import Verdict

NEW, ONGOING, RESOLVED, REGRESSED, SNOOZED, ACCEPTED = (
    "new",
    "ongoing",
    "resolved",
    "regressed",
    "snoozed",
    "accepted",
)
STATES = (NEW, ONGOING, RESOLVED, REGRESSED, SNOOZED, ACCEPTED)
SAMPLE = 5
WEEK = 7 * 86_400.0


@dataclass(frozen=True)
class Decision:
    """A person's choice about one finding."""

    finding: str
    state: str
    """`snoozed` or `accepted`."""
    by: str
    reason: str
    until: float = 0.0
    """For `snoozed`: when it wakes up (epoch seconds)."""


@dataclass(frozen=True)
class Finding:
    id: str
    agent: str
    rule: str
    kind: str
    state: str
    first_seen: float
    last_seen: float
    count: int
    """Failing verdicts in all runs so far."""
    sessions: tuple[str, ...] = ()
    """A few conversations to open, newest first."""
    requirements: tuple[str, ...] = ()
    seen_now: int = 0
    """Failing verdicts in the latest run."""
    decided_by: str = ""
    reason: str = ""
    until: float = 0.0
    resolved_at: float = 0.0


def key(agent: str, rule: str, kind: str) -> str:
    raw = f"{agent}|{rule}|{kind}"
    return "F-" + hashlib.sha256(raw.encode()).hexdigest()[:10]


def update(
    previous: Mapping[str, Finding],
    verdicts: Iterable[Verdict],
    *,
    now: float,
    quiet: float = WEEK,
    decisions: Iterable[Decision] = (),
    synthetic: bool = False,
) -> dict[str, Finding]:
    """The findings after a run over `verdicts` (the verdicts written since the
    last run). Same inputs, same findings."""
    failing: dict[str, list[Verdict]] = {}
    judged_rules: dict[tuple[str, str], float] = {}
    for v in verdicts:
        if v.synthetic and not synthetic:
            continue
        if v.label in ("pass", "fail"):
            judged = (v.agent, v.rule)
            judged_rules[judged] = max(judged_rules.get(judged, 0.0), v.at)
        if v.label != "fail":
            continue
        for kind in v.finding_kinds or ("fail",):
            failing.setdefault(key(v.agent, v.rule, kind), []).append(v)

    out: dict[str, Finding] = {}
    for fid, vs in failing.items():
        vs = sorted(vs, key=lambda x: -x.at)
        newest = vs[0]
        kinds = newest.finding_kinds or ("fail",)
        kind = next(k for k in kinds if key(newest.agent, newest.rule, k) == fid)
        was = previous.get(fid)
        sessions = tuple(dict.fromkeys([v.session for v in vs if v.session]))[:SAMPLE]
        if was is None:
            state, first, count = NEW, min(v.at for v in vs), len(vs)
        else:
            state = REGRESSED if was.state == RESOLVED else ONGOING
            if was.state in (SNOOZED, ACCEPTED):
                state = was.state
            first, count = was.first_seen, was.count + len(vs)
            sessions = tuple(dict.fromkeys([*sessions, *was.sessions]))[:SAMPLE]
        out[fid] = Finding(
            fid,
            newest.agent,
            newest.rule,
            kind,
            state,
            first,
            newest.at,
            count,
            sessions,
            newest.requirements,
            len(vs),
            *(
                (was.decided_by, was.reason, was.until)
                if was and state in (SNOOZED, ACCEPTED)
                else ("", "", 0.0)
            ),
        )

    for fid, was in previous.items():
        if fid in out:
            continue
        f = replace(was, seen_now=0)
        judged_since = judged_rules.get((was.agent, was.rule), 0.0) > was.last_seen
        if was.state in (NEW, ONGOING, REGRESSED) and judged_since and now - was.last_seen >= quiet:
            f = replace(f, state=RESOLVED, resolved_at=now)
        elif was.state in (NEW, REGRESSED):
            f = replace(f, state=ONGOING)
        out[fid] = f

    for d in decisions:
        if d.finding in out:
            if d.state not in (SNOOZED, ACCEPTED):
                raise ValueError(f"a person can snooze or accept a finding, not mark it {d.state}")
            out[d.finding] = replace(
                out[d.finding], state=d.state, decided_by=d.by, reason=d.reason, until=d.until
            )

    for fid, f in out.items():
        if f.state == SNOOZED and f.until <= now:
            out[fid] = replace(f, state=ONGOING, decided_by="", reason="", until=0.0)
    return out


def alerting_now(findings: Mapping[str, Finding]) -> list[Finding]:
    """The findings someone should be told about after this run."""
    return sorted(
        (f for f in findings.values() if f.state in (NEW, REGRESSED)),
        key=lambda f: (-f.seen_now, f.rule),
    )


def top(findings: Mapping[str, Finding], *, limit: int = 10, agent: str = "") -> list[Finding]:
    """The open findings, the most frequent first (resolved and accepted left out)."""
    open_ = [
        f
        for f in findings.values()
        if f.state not in (RESOLVED, ACCEPTED) and (not agent or f.agent == agent)
    ]
    return sorted(open_, key=lambda f: (-f.count, -f.last_seen))[:limit]


def save(findings: Mapping[str, Finding], path: Path) -> None:
    path.write_text(json.dumps([asdict(f) for f in findings.values()], indent=1, sort_keys=True))


def load(path: Path) -> dict[str, Finding]:
    if not path.exists():
        return {}
    rows = json.loads(path.read_text())
    return {
        r["id"]: Finding(
            **{**r, "sessions": tuple(r["sessions"]), "requirements": tuple(r["requirements"])}
        )
        for r in rows
    }


def summary(findings: Mapping[str, Finding]) -> dict[str, int]:
    """How many findings are in each state."""
    out = dict.fromkeys(STATES, 0)
    for f in findings.values():
        out[f.state] += 1
    return out
