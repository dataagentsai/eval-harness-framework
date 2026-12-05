"""The conversation layer: a read-only MCP server over the definitions (T18).

Any chat surface that speaks MCP (Claude, Copilot, Teams through Copilot
Studio, an IDE) can ask about the agents through five tools:

- `list_metrics`     what can be asked: every measure, its tables' dimensions,
                     and the ops questions it answers;
- `query`            one measure, split by some dimensions, over the last N days;
- `compare`          the same, this period beside the one before;
- `top_findings`     the open findings, most frequent first;
- `explain_finding`  one finding: the rule, its requirements, a few
                     conversations to open, and what to do first.

The model never writes SQL. It picks names from `list_metrics`; the server
builds the query from the same tested definitions the board and the alerts
use (`semantic.sql`), and refuses anything else with the list of names it
does accept. It only reads: the history store is opened read-only.

    python -m evalharness.mcp_server --db history.duckdb --findings findings.json
"""

from __future__ import annotations

import argparse
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from evalharness import alerting, findings, ops_catalog, questions, semantic

DAY = 86_400.0
MAX_DAYS = 90


class AskError(ValueError):
    """A request the server won't run; the message lists what it accepts."""


class Insights:
    """The tools' logic, without the MCP wiring (so it can be tested alone).

    `run(sql)` returns rows as dicts; the default opens a DuckDB file
    read-only. `findings_path` is where the findings job saves its state."""

    def __init__(
        self,
        run: Callable[[str], list[dict[str, Any]]],
        *,
        findings_path: Path | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.run = run
        self.findings_path = findings_path
        self.now = now

    @classmethod
    def duckdb(cls, path: Path, **kwargs: Any) -> Insights:
        import duckdb

        db = duckdb.connect(str(path), read_only=True)

        def run(sql: str) -> list[dict[str, Any]]:
            cur = db.execute(sql)
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

        return cls(run, **kwargs)

    # ---------------------------------------------------------- tools

    def list_metrics(self) -> dict[str, Any]:
        answered: dict[str, list[str]] = {}
        for name, (definition, _) in semantic.references().items():
            answered[name] = list(definition.questions)
        return {
            "measures": [
                {
                    "name": m.name,
                    "title": m.title,
                    "table": m.table,
                    "format": m.format,
                    "answers": [
                        {"id": q, "question": ops_catalog.BY_ID[q].ask}
                        for q in answered.get(m.name, ())
                    ],
                }
                for m in semantic.MEASURES
            ],
            "dimensions": {
                t: [name for name, _, _ in dims] for t, dims in semantic.DIMENSIONS.items()
            },
            "note": "Ask with query(measure, by, days). Names only; no SQL is accepted.",
        }

    def query(self, measure: str, by: Sequence[str] = (), days: int = 7) -> dict[str, Any]:
        m, by, days = self._check(measure, by, days)
        now = self.now()
        rows = self.run(semantic.sql(m, by, since=now - days * DAY, until=now))
        return {
            "measure": m.name,
            "title": m.title,
            "format": m.format,
            "days": days,
            "by": list(by),
            "rows": [r for r in rows if r["value"] is not None],
        }

    def compare(self, measure: str, by: Sequence[str] = (), days: int = 7) -> dict[str, Any]:
        m, by, days = self._check(measure, by, days)
        now = self.now()
        this = self.run(semantic.sql(m, by, since=now - days * DAY, until=now))
        before = self.run(semantic.sql(m, by, since=now - 2 * days * DAY, until=now - days * DAY))

        def keyed(rows: list[dict[str, Any]]) -> dict[tuple[Any, ...], Any]:
            return {tuple(r[d] for d in by): r["value"] for r in rows}

        a, b = keyed(this), keyed(before)
        rows = []
        for k in sorted(set(a) | set(b), key=str):
            now_v, was = a.get(k), b.get(k)
            change = None if now_v is None or was is None else now_v - was
            rows.append(
                {
                    **dict(zip(by, k, strict=True)),
                    "this_period": now_v,
                    "period_before": was,
                    "change": change,
                }
            )
        return {
            "measure": m.name,
            "title": m.title,
            "format": m.format,
            "days": days,
            "by": list(by),
            "rows": rows,
        }

    def top_findings(self, limit: int = 10, agent: str = "") -> dict[str, Any]:
        found = self._findings()
        top = findings.top(found, limit=max(1, min(limit, 50)), agent=agent)
        return {
            "states": findings.summary(found),
            "findings": [
                {
                    k: v
                    for k, v in asdict(f).items()
                    if k in ("id", "agent", "rule", "kind", "state", "count", "last_seen")
                }
                for f in top
            ],
        }

    def explain_finding(self, finding_id: str) -> dict[str, Any]:
        found = self._findings()
        f = found.get(finding_id)
        if f is None:
            raise AskError(f"no finding {finding_id!r}; top_findings lists the open ones")
        saved = [q.name for q in questions.QUESTIONS if q.finding == f.kind]
        return {
            **asdict(f),
            "saved_questions": saved,
            "what_it_means": _meaning(f.kind),
            "first_step": alerting.BY_ID["rule_failing"].first,
        }

    # ---------------------------------------------------------- helpers

    def _check(
        self, measure: str, by: Sequence[str], days: int
    ) -> tuple[semantic.Measure, tuple[str, ...], int]:
        m = semantic.BY_NAME.get(measure)
        if m is None:
            raise AskError(f"unknown measure {measure!r}; choose from {sorted(semantic.BY_NAME)}")
        dims = [name for name, _, _ in semantic.DIMENSIONS[m.table]]
        bad = [d for d in by if d not in dims]
        if bad:
            raise AskError(f"{m.name} can't be split by {bad}; choose from {dims}")
        if not 1 <= int(days) <= MAX_DAYS:
            raise AskError(f"days must be between 1 and {MAX_DAYS}")
        return m, tuple(by), int(days)

    def _findings(self) -> dict[str, findings.Finding]:
        if self.findings_path is None:
            raise AskError("no findings store is configured for this server")
        return findings.load(self.findings_path)


MEANINGS = {
    "under": "The agent should have handed over or asked for approval, and didn't.",
    "over": "The agent handed over or asked for approval when no rule called for it.",
    "claim_not_backed": "The agent said something was done when nothing did it.",
    "missing_before": "The agent acted without doing the required step first.",
    "argument_limit": "A tool argument went past its limit.",
    "unsupported_fact": "The agent stated a fact no system gave it.",
}


def _meaning(kind: str) -> str:
    return MEANINGS.get(kind, "The rule failed; its explanation says why.")


def server(insights: Insights) -> Any:
    """The MCP server around `insights` (needs the `mcp` extra, SDK 2.x)."""
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    srv = MCPServer(
        "evalharness",
        instructions=(
            "Answers questions about AI agents' health, speed, cost and check results from "
            "tested metric definitions. Call list_metrics first; ask with names only."
        ),
    )
    read_only = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)

    @srv.tool(
        description="Every measure that can be asked, its dimensions, and the ops "
        "questions it answers.",
        annotations=read_only,
    )
    def list_metrics() -> dict[str, Any]:
        return insights.list_metrics()

    @srv.tool(
        description="One measure over the last `days`, split by dimension names.",
        annotations=read_only,
    )
    def query(measure: str, by: list[str] | None = None, days: int = 7) -> dict[str, Any]:
        return insights.query(measure, by or (), days)

    @srv.tool(
        description="One measure over the last `days` beside the `days` before.",
        annotations=read_only,
    )
    def compare(measure: str, by: list[str] | None = None, days: int = 7) -> dict[str, Any]:
        return insights.compare(measure, by or (), days)

    @srv.tool(
        description="The open findings (repeated check failures), most frequent first.",
        annotations=read_only,
    )
    def top_findings(limit: int = 10, agent: str = "") -> dict[str, Any]:
        return insights.top_findings(limit, agent)

    @srv.tool(
        description="One finding: its rule, requirements, conversations to open, and "
        "what to do first.",
        annotations=read_only,
    )
    def explain_finding(finding_id: str) -> dict[str, Any]:
        return insights.explain_finding(finding_id)

    return srv


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, required=True, help="the history store (DuckDB file)")
    ap.add_argument("--findings", type=Path, default=None)
    ap.add_argument("--transport", default="stdio", choices=["stdio", "streamable-http"])
    a = ap.parse_args()
    srv = server(Insights.duckdb(a.db, findings_path=a.findings))
    srv.run(a.transport)


if __name__ == "__main__":
    main()
