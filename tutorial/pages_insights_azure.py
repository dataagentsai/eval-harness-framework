"""The ops questions on Azure: what Azure answers, what we built, what remains.
Generated from src/evalharness/ops_azure.py and src/evalharness/insights (the sources)."""

from collections import Counter, defaultdict
from html import escape

from kit import note, table
from reg import link, page, review

from evalharness import insights
from evalharness.ops_azure import ADOPT, AZURE, BUILD, THIN
from evalharness.ops_catalog import BY_ID, GROUPS

_WORD = {ADOPT: ("st-ok", "Azure answers it"), THIN: ("st-no", "Azure answers part"), BUILD: ("st-no", "Azure does not")}


def _by_question():
    out = defaultdict(list)
    for i in insights.all_insights():
        for q in i.questions:
            out[q].append(i)
    return out


@page("cat-azure", "Ops questions on Azure", "catalog",
      "Of the 50 questions still open, what Azure already answers, what we built for the rest, and what is still missing.",
      short="On Azure")
def cat_azure():
    mine = _by_question()
    verdicts = Counter(n.verdict for n in AZURE.values())
    full = [q for q in mine if q not in insights.PARTIAL]
    rows_by_group = []
    for letter, title in GROUPS.items():
        qs = [q for q in AZURE if q[0] == letter]
        if not qs:
            continue
        body = []
        for q in qs:
            n = AZURE[q]
            cls, label = _WORD[n.verdict]
            built = ", ".join(f"<code>{i.id}</code> ({i.kind})" for i in mine.get(q, [])) or "nothing to build"
            state = "Azure's own screen" if n.verdict == ADOPT else (
                "answered in part: " + escape(insights.PARTIAL[q]) if q in insights.PARTIAL else "answered")
            body.append([q, escape(BY_ID[q].ask), f'<span class="st {cls}">{label}</span><br><small>{escape(n.screen[:110])}</small>', built, state])
        rows_by_group.append(f"<h2>{letter} · {escape(title)}</h2>" + table(["#", "Question", "On Azure today", "What we built", "State"], body))
    needs = defaultdict(set)
    for i in insights.all_insights():
        for a in i.needs:
            needs[a].add(i.id)
    attrs = table(["Attribute the agent must emit", "Read by"], [[f"<code>{escape(a)}</code>", ", ".join(sorted(ids))] for a, ids in sorted(needs.items())])
    checked = note(
        "What was and was not checked",
        "<p>The Azure column comes from the documentation, not from trying the services. "
        "All queries run on a test workspace, which proves they parse and use real column names. "
        "They have <b>not yet been compared with the Python answer on loaded data</b>.</p>",
    )
    return f"""
<div class="text">
<p>The {link("cat-ops", "ops question list")} has {len(BY_ID)} questions; 50 were still open.
For a team on Azure (Application Insights and Microsoft Foundry) we read Microsoft's current
documentation, once per question, and sorted them by what Azure already answers:
<b>{verdicts[ADOPT]}</b> it answers whole, <b>{verdicts[THIN]}</b> in part and
<b>{verdicts[BUILD]}</b> not at all. For the 38 it does not answer whole we built
<b>{len(insights.all_insights())}</b> insights. <b>{len(full)}</b> questions are answered in
full and <b>{len(insights.PARTIAL)}</b> in part; the table says what is left.</p>
<p>An <b>insight</b> is one question answered the same way every time, as three things that must
agree: the query (KQL, run by App Insights), the same answer worked out in plain Python, and test
cases that fire and stay quiet. Alerts become Azure Monitor log alert rules; queries become
panels of one workbook.</p>
</div>
{checked}
{"".join(rows_by_group)}
<h2>What the agent must emit</h2>
<div class="text"><p>An insight can only read what the agent writes. These are the attributes the
insights depend on; where an agent does not set one, the insight says so rather than guessing.</p></div>
{attrs}
{review("cat-azure", "Ops questions on Azure", [
    "Several answers are partial because the agent must emit one more attribute (for example a task-resolved flag or an intent). Should the reference agent emit all of them now, or only the ones for the questions you care about first?",
    "G2 (guardrail false alarms) uses a proxy: a block followed by a completed turn within 30 minutes. Is that proxy acceptable, or should it wait for a human-override signal?",
])}
<p class="deeper">Source: <code>src/evalharness/ops_azure.py</code> and <code>src/evalharness/insights/</code>, tested in <code>tests/test_insights.py</code>.</p>
"""
