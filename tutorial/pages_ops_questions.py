"""The ops question catalog: what an ops person wants answered from traces,
generated from src/evalharness/ops_catalog.py (the single source)."""

from collections import Counter
from html import escape

from kit import note, table
from reg import link, page, review

from evalharness.ops_catalog import BACKENDS, CATALOG, GROUPS, NEEDS, PROMETHEUS, in_group

_LABEL = {"built": ("st-ok", "Built"), "partly": ("st-no", "Partly built"), "not built": ("st-no", "Not built yet")}


def _status(x):
    cls, label = _LABEL[x.status]
    by = f"<br><small>{escape(x.built_by)}</small>" if x.built_by else ""
    return f'<span class="st {cls}">{label}</span>{by}'


def _needs(x):
    return ", ".join(sorted(x.needs))


def _where(x):
    stores = "trace stores"
    return f"{stores} + Prometheus" if PROMETHEUS in x.answered_by else f"{stores} only"


@page("cat-ops", "Ops questions answered from traces", "catalog",
      f"{len(CATALOG)} questions an ops person asks of agent traces, in {len(GROUPS)} groups: the spec for saved questions and dashboard packs.",
      short="Ops questions")
def cat_ops():
    status = Counter(x.status for x in CATALOG)
    meta_only = sum(1 for x in CATALOG if x.needs == {"meta"})
    prom = sum(1 for x in CATALOG if PROMETHEUS in x.answered_by)
    content = sum(1 for x in CATALOG if "content" in x.needs)
    groups = "".join(
        f"<h2>{letter} · {escape(title)}</h2>"
        + table(["#", "Question", "Needs", "Who can answer", "State"],
                [[x.id, escape(x.ask), _needs(x), _where(x) + (" (one conversation)" if x.drill else ""), _status(x)]
                 for x in in_group(letter)])
        for letter, title in GROUPS.items())
    return f"""
<div class="text">
<p>Agent and LLM traces go to LangSmith, Langfuse, App Insights, or as numbers to
Prometheus. Whichever tool it is, an ops person asks the same questions of them.
This page lists those questions. It is the <b>specification</b> for the saved
questions and the ready-made dashboard packs: each one gets built once as a
definition and compiled into each tool's own form, as the
{link("arch-outputs", "saved questions")} already are.</p>
</div>
{table(["", "Count"], [
    ["Questions", len(CATALOG)],
    ["Built", status["built"]],
    ["Partly built", status["partly"]],
    ["Not built yet", status["not built"]],
    ["Need span metadata only (work with content capture off)", meta_only],
    ["Prometheus can answer (numbers about everyone, not one conversation)", prom],
    ["Need prompt and response text", content],
])}
<h2>What a question can need</h2>
{table(["Need", "Meaning"], [[f"<code>{k}</code>", escape(v)] for k, v in NEEDS.items()])}
{note("Who can answer", "<p>The trace stores (" + ", ".join(BACKENDS[b] for b in BACKENDS if b != PROMETHEUS)
      + ") can answer every question. Prometheus holds numbers only, so it answers a question when the answer is a count, rate or trend about all traffic, and never when you need to open one conversation or read its text. This is worked out by one rule in the code, not by hand.</p>")}
{groups}
{review("cat-ops", "Ops questions", [
    "Which 10 should the first dashboard pack answer? My suggestion: A1, A2, B1, C1, C2, D1, E2, F1, G1 and K1, because they need span metadata only and work on every tool.",
    "Is anything an ops lead asks every week missing from these 12 groups?",
])}
<p class="deeper">Source: <code>src/evalharness/ops_catalog.py</code>, tested in <code>tests/test_ops_catalog.py</code>. The six built saved questions are in <code>src/evalharness/questions.py</code>.</p>
"""
