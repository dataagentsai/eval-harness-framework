"""The whole chain in one drawing: a minimal agent harness, what it emits, where
that lands on each platform, the eval worker beside it, the common questions,
and the screens. Colour shows what is built, so the drawing is also a status
report. Counts come from the code (ops_catalog, the FNOL example file)."""

from collections import Counter

from kit import arrow, box, fig, note, path, table, text
from live import ROOT
from reg import link, page, review

from evalharness.metrics import METRICS
from evalharness.ops_catalog import CATALOG

W, H = 1240, 1136
COST_RULES_BUILT, COST_RULES = 6, 36

# Our connector to each store: g = built and run, y = built, not yet run on a
# live account, n = not built yet.
STORES = [
    ("App Insights", "Azure", "g"), ("CloudWatch", "AWS", "y"),
    ("Phoenix", "open source", "y"), ("Trace file", "OTLP, any collector", "g"),
    ("Langfuse", "open source", "n"), ("LangSmith", "LangChain", "n"),
    ("MLflow traces", "Databricks", "n"), ("Prometheus", "optional: totals only", "n"),
]


def zone(y, h, title):
    return f'<rect class="zone" x="10" y="{y}" width="{W - 20}" height="{h}" rx="16"/>' + text(26, y + 24, title, "lbl")


def chip(x, y, w, label):
    return (f'<rect class="sg" x="{x}" y="{y}" width="{w}" height="34" rx="10"/>'
            + text(x + w / 2, y + 23, label, "tx", "middle"))


def dot(x, y, state):
    return f'<circle class="s{state}" cx="{x}" cy="{y}" r="8"/>'


def down(y, label):
    return arrow(620, y, 620, y + 32) + text(636, y + 21, label, "sm")


def drawing():
    stores = "".join(
        box(30 + 180 * (i % 4), 496 + 94 * (i // 4), 170, 74, name, sub, "bx")
        + dot(30 + 180 * (i % 4) + 155, 496 + 94 * (i // 4) + 15, state)
        for i, (name, sub, state) in enumerate(STORES))
    worker = [
        ("Read traces", "rebuild conversations", "bxg"), ("Rules file", "YAML, one per agent", "bxg"),
        ("Checks", "5 patterns, 5 providers", "bxg"), ("Cost rules", f"{COST_RULES_BUILT} of {COST_RULES} built", "bxg"),
        ("Write verdicts", "events and counters", "bxg"), ("Schedule", "sampling, backfill", "bxm"),
    ]
    writers = [
        ("KQL", ["App Insights", "run on a live workspace"], "bxg"), ("Logs Insights", ["CloudWatch"], "bxm"),
        ("PromQL", ["Prometheus", "run in its checker"], "bxs"), ("SQL", ["DuckDB today"], "bxg"),
    ]
    screens = [
        ("Weekly report", ["one page, from verdicts"], "bxg"), ("Grafana board", ["one portable template"], "bxm"),
        ("Azure Workbook", ["only if a client asks"], "bxm"),
        ("Their own screens", ["LangSmith · Langfuse", "Phoenix: scores show up"], "bx"),
        ("Alerts", ["Teams · ServiceNow"], "bxm"), ("Ask in chat", ["over their metric layer"], "bxm"),
    ]
    built = sum(1 for x in CATALOG if x.built)
    return "".join([
        # 1 · the agent harness
        zone(20, 244, "1 · THE AGENT HARNESS, AT ITS SMALLEST"),
        box(30, 110, 120, 70, "Customer", ["asks"], "bx"),
        arrow(150, 145, 200, 145),
        box(200, 110, 150, 70, "Model call", ["decides the next step"], "bx"),
        arrow(350, 145, 400, 145),
        box(400, 110, 150, 70, "Tool call", ["orders, claims, CRM"], "bx"),
        arrow(550, 145, 600, 145),
        box(600, 110, 140, 70, "Reply", ["to the customer"], "bx"),
        path("M475 110 C475 70 275 70 275 110"),
        text(375, 72, "repeat until done", "sm", "middle"),
        text(30, 214, ["five moments where", "a check can step in"], "sm"),
        chip(200, 200, 104, "before model"), chip(309, 200, 104, "after model"),
        chip(418, 200, 104, "before tool"), chip(527, 200, 104, "after tool"), chip(636, 200, 104, "before reply"),
        arrow(740, 217, 790, 217),
        box(790, 182, 190, 70, "Inline checks", ["allow · change · block"], "bxg", href="arch-hooks.html", tag="hooks"),
        arrow(740, 135, 1020, 135, "every step is recorded", lx=880, ly=127),
        arrow(980, 217, 1020, 217),
        box(1020, 100, 200, 150, "Telemetry", ["OpenTelemetry SDK:", "a span for every model", "call, tool call and turn"], "bx"),
        down(264, "leaves the agent as"),
        # 2 · what leaves the agent
        zone(296, 124, "2 · WHAT LEAVES THE AGENT: THE SAME ON EVERY PLATFORM"),
        box(30, 336, 370, 70, "OpenTelemetry GenAI spans", ["model calls · tool calls · conversation id"], "bx"),
        box(430, 336, 370, 70, "Decision events", ["which rule allowed, changed or blocked what"], "bxg"),
        box(830, 336, 380, 70, "Verdict events", ["pass · fail · could not judge; no customer words"], "bxg",
            href="trace-verdicts.html", tag="the format"),
        down(420, "sent to"),
        # 3 · where it lands, and the eval worker beside it
        zone(452, 270, "3 · WHERE IT LANDS: YOUR TOOLS, DIFFERENT ON EACH PLATFORM"),
        stores,
        text(30, 698, "Every store speaks its own query language, so this row can't be made generic.", "sm"),
        '<rect class="zone" x="800" y="488" width="422" height="222" rx="14"/>',
        text(812, 508, "THE EVAL WORKER (OURS)", "lbl"),
        "".join(box(812 + 202 * (i % 2), 520 + 62 * (i // 2), 194, 56, t, [s], k) for i, (t, s, k) in enumerate(worker)),
        arrow(740, 533, 800, 533, "reads", lx=770, ly=525),
        arrow(800, 627, 740, 627, "writes", lx=770, ly=619),
        down(722, "answers come from"),
        # 4 · the common questions
        zone(754, 152, "4 · THE COMMON QUESTIONS: ONE LIST FOR EVERY AGENT"),
        box(30, 796, 230, 92, f"{len(CATALOG)} ops questions", ["the list is written;", f"{built} are answered today"], "bxg"),
        arrow(260, 842, 300, 842),
        box(300, 796, 230, 92, "Metric definitions", ["what to count, how,", f"split by what: {len(METRICS)} so far"], "bxg"),
        arrow(530, 842, 570, 842),
        text(570, 808, "one small query writer per store language", "sm"),
        "".join(box(570 + 163 * i, 818, 150, 70, t, s, k) for i, (t, s, k) in enumerate(writers)),
        down(906, "shown on"),
        # 5 · what people see
        zone(938, 128, "5 · WHAT PEOPLE SEE: THEIR SCREENS, OUR CONTENT"),
        "".join(box(30 + 199 * i, 978, 185, 74, t, s, k) for i, (t, s, k) in enumerate(screens)),
        # legend
        "".join(f'<rect class="s{k}" x="{x}" y="1084" width="22" height="16" rx="3"/>' + text(x + 30, 1098, label, "sm")
                for x, k, label in [(30, "b", "an existing tool, not ours"), (300, "g", "ours: built and run"),
                                    (520, "y", "ours: built, not yet run on a live account"),
                                    (900, "n", "ours: not built yet")]),
        text(30, 1122, "A dot on a blue box shows the state of our connector to that tool.", "sm"),
    ])


def fnol_file():
    """The FNOL rules file: how many lines and how many rules of its own."""
    lines = (ROOT / "examples" / "claims-fnol.yaml").read_text().splitlines()
    rules = sum(1 for ln in lines if ln.strip().startswith("adapter:"))
    return len(lines), rules


@page("chain", "The whole chain: from agent code to a dashboard", "arch",
      "One drawing of every part, from the agent's loop to the screen, coloured by what is built.", short="The whole chain")
def chain():
    status = Counter(x.status for x in CATALOG)
    meta_only = sum(1 for x in CATALOG if x.needs == {"meta"})
    lines, rules = fnol_file()
    return f"""
<div class="text">
<p>An agent does its work, writes down what it did, and that record travels to
a tool where people look at it. The eval harness sits along that road. This page
draws the whole road once, top to bottom, so you can see where each part of the
framework stands and which parts are tools you already have.</p>
<p>Read the colours as a status report. Blue is a tool that already exists and
isn't ours. Green is ours and built. A dashed white box is ours and not built yet.</p>
</div>
{fig(W, H, drawing(), "The whole chain from agent code to a dashboard, with the eval harness parts marked",
      "Rows 1, 2 and 4 are the same on every platform. Row 3 is the client's own tool, so it changes with the platform. Row 5 is their screens, filled with content we ship.").replace("<figure>", '<figure class="big">', 1)}
<h2>The five rows, in plain words</h2>
{table(["Row", "What happens there", "Same on every platform?", "Our part"], [
    ["1 · Agent harness", "The agent loops: ask the model, call a tool, repeat, reply. A check can step in at five moments. Every step is written down as a span.",
     "Yes", link("arch-hooks", "Inline checks") + ": built. The loop and the telemetry are the agent's own."],
    ["2 · What leaves the agent", "Spans in the OpenTelemetry GenAI format, plus two kinds of event from us: what a rule decided, and what a check found.",
     "Yes. This is the first fixed contract.", link("trace-verdicts", "Verdict events") + " and decision events: built."],
    ["3 · Where it lands", "The client's trace store. Beside it runs the eval worker: it reads the traces, rebuilds each conversation, runs the rules and writes verdicts back into the same store.",
     "No. Each store has its own query language.", "One reader per store. App Insights is run live; CloudWatch and Phoenix are built and wait for a live run; the rest are not built."],
    ["4 · The common questions", "One list of what ops asks of any agent. Each question becomes a definition, and a small query writer turns it into the store's language.",
     "The list and the definitions, yes. The query writer, no.",
     link("cat-ops", f"{len(CATALOG)} questions") + f": {status['built']} answered, {status['partly']} partly, {status['not built']} not yet. " + link("arch-metrics", f"{len(METRICS)} metric definitions") + " are written, with query writers for KQL, PromQL and SQL."],
    ["5 · What people see", "The client's own screens. We ship what goes on them: a report, a dashboard template, alert rules.",
     "The content, yes. The screen is theirs.", link("trace-report", "Weekly report") + ": built. Dashboard templates and alerts: not built."],
])}
<div class="text"><p>Prometheus sits in row 3 as an optional second store for totals. Some platforms keep detail and totals in one store, others in two: see {link("arch-stores", "one store or two")}.</p></div>
{note("Why two contracts make it reusable", "<p>The middle of the chain can't be generic, because Azure, AWS and Databricks each store traces their own way. So we fix the two ends instead. Row 2 fixes <b>what goes in</b>. Row 4 fixes <b>what is asked</b>. Between them, a platform needs only a reader, a writer and a query writer.</p>")}
<h2>What every agent gets, and what each agent still writes</h2>
<div class="text"><p>The framework does the parts that are the same for every agent. A team adds
only what the framework can't know: the agent's own tools, limits and rules.</p></div>
{table(["Comes with the framework", "State"], [
    ["The trace and verdict formats, and rebuilding conversations from traces", "Built"],
    ["General checks: personal data, groundedness, tool use, as a ready-made " + link("presets", "preset"), "Built"],
    ["The logic of the " + link("patterns", "five rule patterns") + " (the team only fills in names and numbers)", "Built"],
    ["Rule modes (watch, alert, block), locked rules, the audit list", "Built"],
    [link("arch-costs", "Cost rules"), f"{COST_RULES_BUILT} of {COST_RULES} built"],
    [f"Ops questions that need span metadata only: {meta_only} of {len(CATALOG)}, with no work per agent once their queries exist", "List written; queries not built"],
    ["Weekly report", "Built"],
    ["Dashboard templates and alert rules", "Not built"],
])}
{table(["Each agent's team still does", "How much"], [
    ["Turn on tracing, with a conversation id on every span", "Once, a few lines; no work if the framework already traces"],
    ["Write its rules file: its tool names, its limits, when to hand over to a person", f"The claims agent's file is {lines} lines and holds {rules} rules of its own (" + link("yaml", "read it") + ")"],
    ["Name its own judge model", "One setting"],
    ["Say how a conversation ended (resolved, handed over, abandoned)", "One attribute on the trace"],
    ["Name an owner per rule, and label about 50 conversations before a rule may block", "A few hours per blocking rule"],
])}
{review("chain", "The whole chain", [
    "Is this the drawing you would show a CTO, or should the client version hide the status colours and show only the five rows?",
    "Row 3 lists eight stores. Which three matter most for the clients you expect first? My suggestion: App Insights, Databricks MLflow traces, then CloudWatch.",
])}
<p class="deeper">Counts are read from <code>src/evalharness/ops_catalog.py</code> and <code>examples/claims-fnol.yaml</code> when this page is built.</p>
"""
