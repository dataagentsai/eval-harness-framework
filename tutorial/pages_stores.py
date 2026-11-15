"""Where the signals go: one store or two. The design that keeps the eval
harness the same whether a platform has one store for everything (App Insights)
or a detail store plus a number store (Langfuse plus Prometheus). Decisions
T31 to T34; the routing tables on the page are produced by evalharness.stores."""

from collections import Counter
from html import escape

from kit import arrow, box, fig, note, table, text
from reg import link, page, review, status

from evalharness.ops_catalog import BY_ID, CATALOG
from evalharness.stores import DETAIL, NUMBERS, STACKS, load, plan, route

W, H = 1240, 536

PANELS = [
    ("A · ONE STORE DOES BOTH", "Azure, as built and deployed today",
     ("Azure Monitor exporter", "inside the agent"), [("App Insights", ["every step, and the totals", "counted from the steps"])]),
    ("B · TWO STORES", "Open stack, as built today",
     ("Collector", "splits by kind of signal"), [("Langfuse", ["keeps every step"]), ("Prometheus", ["keeps the totals"])]),
    ("C · TWO STORES ON AZURE", "Possible, not built",
     ("Collector", "splits by kind of signal"), [("App Insights", ["keeps every step"]), ("Managed Prometheus", ["keeps the totals"])]),
]


def panel(x0, title, state, router, stores):
    out = [
        f'<rect class="zone" x="{x0}" y="20" width="390" height="360" rx="16"/>',
        text(x0 + 16, 44, title, "lbl"), text(x0 + 16, 66, state, "sm"),
        box(x0 + 120, 84, 150, 56, "Agent", ["sends once"], "bx"),
        arrow(x0 + 195, 140, x0 + 195, 170),
        box(x0 + 85, 170, 220, 56, router[0], [router[1]], "bx"),
    ]
    if len(stores) == 1:
        out += [arrow(x0 + 195, 226, x0 + 195, 280), text(x0 + 207, 258, "spans and events", "sm"),
                box(x0 + 65, 280, 260, 80, stores[0][0], stores[0][1], "bx")]
    else:
        out += [arrow(x0 + 150, 226, x0 + 101, 280), text(x0 + 20, 258, "spans, events", "sm"),
                arrow(x0 + 240, 226, x0 + 289, 280), text(x0 + 287, 258, "counters", "sm"),
                box(x0 + 15, 280, 172, 80, stores[0][0], stores[0][1], "bx"),
                box(x0 + 203, 280, 172, 80, stores[1][0], stores[1][1], "bx")]
    out.append(arrow(x0 + 195, 380, x0 + 195, 420))
    return "".join(out)


def drawing():
    return "".join(panel(15 + 410 * i, *p) for i, p in enumerate(PANELS)) + box(
        15, 420, 1210, 100, "The eval harness asks for a role, never a tool",
        ["detail store: open one conversation, step by step     ·     number store: cheap totals with nothing left out",
         "the binding file says which tool plays each role on this platform"], "solid")


@page("arch-stores", "Where the signals go: one store or two", "arch",
      "Some platforms keep everything in one store, others split detail and totals. The design that works for both.",
      short="One store or two")
def arch_stores():
    counters = sum(1 for x in CATALOG if x.total)
    stacks = {"Azure (shape A)": "azure", "Open stack (shape B)": "open"}
    tally = []
    for name, stack in stacks.items():
        routes = plan(load(stack))
        by = Counter(r.role for r in routes)
        tool = {r.role: r.tool for r in routes if r.answerable}
        tally.append([name, f"{by[NUMBERS]} → {tool.get(NUMBERS, '—')}", f"{by[DETAIL]} → {tool.get(DETAIL, '—')}",
                      f"{by[None]}: " + ", ".join(r.question for r in routes if not r.answerable) if by[None] else "0"])
    examples = []
    for qid in ("B1", "E5", "I3"):
        for name, stack in stacks.items():
            r = route(BY_ID[qid], load(stack))
            where = f"{r.role} store ({r.tool})" if r.answerable else "<b>can't be answered here</b>"
            examples.append([f"{qid} · {escape(BY_ID[qid].ask)}", name, where, escape(r.reason)])
    files = "\n\n".join(f'<span class="c"># stacks/{n}.yaml</span>\n' + escape(
        "\n".join(ln for ln in (STACKS / f"{n}.yaml").read_text().splitlines() if not ln.startswith("#")))
        for n in stacks.values())
    return f"""
<div class="text">
<p>Think of a shop. Every sale prints a <b>receipt</b>: what was sold, when, to
whom. The till also keeps a <b>running total</b> for the day. You can add up the
receipts to get the total, but you can never get a receipt back out of a total.
And if you throw away nine receipts in ten to save space, adding up what's left
gives the wrong total.</p>
<p>An agent's telemetry works the same way:</p>
<ul>
<li>A <b>span</b> is a receipt: the full record of one model call or tool call.</li>
<li>A <b>counter</b> is the till total: how many calls, how many failed, how long they took.</li>
<li>An <b>event</b> is a note pinned to a receipt. Our verdicts and decisions are events.</li>
</ul>
<p>Some platforms keep receipts and totals in one place. Others keep them in two.
The eval harness must work the same either way, so it must not be designed around
either one.</p>
</div>
{fig(W, H, drawing(), "Three ways the signals can be stored, and the one thing the eval harness asks for",
     "The agent sends once in all three. Only the routing below it differs. The eval harness names roles, and the binding file fills them in.").replace("<figure>", '<figure class="big">', 1)}
<h2>The roles a platform fills</h2>
{table(["Role", "What it keeps", "What it answers", "Azure today", "Open stack today", "Databricks (planned)"], [
    ["<b>Detail store</b>", "Every span and event", "Open one conversation; what happened, in order; why a rule failed", "App Insights", "Langfuse", "MLflow traces"],
    ["<b>Number store</b>", "Counters", "Rates, totals, response times, alerts that run every minute", "App Insights, counted from the spans when asked", "Prometheus", "Tables, counted with SQL"],
    ["<b>History store</b>", "Call records kept for months", "Cost rules over days, long trends", "Log Analytics", "DuckDB or ClickHouse", "Delta tables"],
])}
<div class="text"><p>One tool may fill two or three roles. That is the whole difference between
shape A and shape B, and it lives in the binding file, not in the checks.</p></div>
<h2>Five rules that keep it flexible</h2>
<div class="text"><ol>
<li><b>The agent sends once and never names a store.</b> It writes spans, counters and events in the OpenTelemetry format. What happens next is routing.</li>
<li><b>The binding names a tool for each role and says what that tool can do:</b> does it keep every span or a sample, does it hold the customer's words, how long does it keep data, how fresh is it.</li>
<li><b>Each question says what it needs, not which tool answers it.</b> A planner sends it to the cheapest role that can answer it on this platform. If no role can, the answer is “can't be answered here”, never a wrong number.</li>
<li><b>Every verdict is written twice from one call:</b> as an event on the trace, so you can open the conversation, and as a counter, so you can count and alert cheaply.</li>
<li><b>Totals are added up before anything is thrown away.</b> If traces are sampled, counters come from the agent or the Collector, never from the sample. A check that looks at only a share of conversations records that share on its verdicts.</li>
</ol></div>
{note("Why rule 3 matters most", f"<p>Of the {len(CATALOG)} " + link("cat-ops", "ops questions") + f", {counters} are about totals and {len(CATALOG) - counters} need to open a conversation. On Azure today both kinds go to App Insights. On the open stack the first kind goes to Prometheus and the second to Langfuse. The question is written once; only the route changes.</p>")}
<h2>Which shapes we support</h2>
{table(["Shape", "Example", "Verdict"], [
    ["A · One store does both, keeps every span", "App Insights today", "<b>Pursue.</b> The default on Azure: nothing extra to run."],
    ["B · Detail store plus number store", "Langfuse plus Prometheus; App Insights plus managed Prometheus", "<b>Pursue.</b> Add the number store when alerts must run more often than every 15 minutes, when traces are sampled, or when many agents share one board."],
    ["One store, but it keeps only a sample", "Any trace store with sampling switched on", "<b>Pursue with a guard.</b> Questions about totals are refused unless a number store exists or the sample share is recorded."],
    ["Number store only, no traces", "Prometheus alone", "<b>Limited.</b> Totals only. No conversation can be opened and no rule about what the agent did can run."],
    ["Lakehouse", "MLflow traces and Delta tables on Databricks", "<b>Pursue later.</b> One SQL store fills all three roles."],
])}
<h2>What the binding files say</h2>
<div class="text"><p>These two ship with the package. <code>keeps</code> is <code>all</code> or <code>sample</code>;
<code>words</code> says whether the conversation's text is stored; <code>from</code> says where the totals are added up.</p></div>
<pre>{files}</pre>
<h2>Try it: the same {len(CATALOG)} questions on two platforms</h2>
<div class="text"><p>The planner read both files when this page was built and routed every question:</p></div>
{table(["Platform", "Totals go to", "Conversations go to", "Can't be answered"], tally)}
{table(["Question", "Platform", "Goes to", "Why"], examples)}
<div class="text"><p>Azure can't answer the three questions that read the customer's words, because
production keeps the words out of the store (decision T30). That is the honest
answer, and the planner gives it instead of an empty chart.</p></div>
<h2>What this changed in the code</h2>
{table(["Piece", "Before", "Now", "State"], [
    ["Binding file", "Named an adapter for each port", "<code>stores</code>: a tool for each role, and what it can do. A binding that can't be true is refused when loaded.", status(True)],
    ["Ops question", "Listed tools by name", "Says whether it is a total or opens conversations; the planner picks the role", status(True)],
    ["Verdict writer", "Events only", "An event and a counter (<code>evalharness.verdicts</code>) from one call", status(True)],
    ["Verdict record", "Said nothing about sampling", "The event carries the share of conversations that were checked", status(True)],
    ["Counter on a real number store", "—", "The counter is tested in memory; it hasn't been sent to a live Prometheus or App Insights yet", status(False)],
    ["Same-answer test", "None", "One recorded trace through a detail store and a number store must give the same number", status(False)],
])}
{review("arch-stores", "One store or two", [
    ("Should a binding name stores by role (detail, numbers, history), as drawn?", "Yes (T31)."),
    ("Who adds up the counters?", "The Collector where there is one; the store at question time when it is a single store that keeps every span; never from a sample (T32)."),
    ("Should every verdict be written as an event and a counter from one call?", "Yes (T33)."),
    ("Which shape do we present first to an Azure client?", "Shape A, App Insights alone, with shape B as the stated next step and its three triggers (T34)."),
])}
<p class="deeper">Source: <code>src/evalharness/stores.py</code>, <code>src/evalharness/stacks/</code>, <code>src/evalharness/sinks/otel_counters.py</code>; tested in <code>tests/test_stores.py</code> and <code>tests/test_sinks_counters.py</code>. See {link("chain", "the whole chain")} for where the stores sit.</p>
"""
