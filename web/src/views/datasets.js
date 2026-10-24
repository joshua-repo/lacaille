import { band } from "../components/chart.js";
import { emptyBody, panel, regionTitle } from "../components/panel.js";
import { DATA } from "../data.js";
import { el } from "../dom.js";
import { DASH, count, when } from "../format.js";
import { state } from "../state.js";
import { browserPanel } from "./rows.js";

/* Research > Data.
 *
 * Top to bottom: is the store sound (integrity -- not quality, which is the
 * consumer's judgement), what is in it (the rows themselves, eq and options,
 * latest by default and searchable), how far it reaches (coverage, folded),
 * and the jobs that fill it.
 *
 * The jobs are other projects' commands, shown in the order they depend on
 * each other. pictor does not run them yet (phase 2 of `pictor serve`), so
 * there is no Run button -- a button that cannot work is not drawn.
 * Fetching stays antlia's (it is the only layer that talks to a vendor) and
 * the readiness judgement stays vela's (it depends on vela's own guards), so
 * when these are wired, this page triggers and displays; it does not decide.
 */
const JOBS = [
  {name: "plan", owner: "antlia", command: "antlia history plan",
   what: "What a fill would ask the vendor for, without asking."},
  {name: "fill", owner: "antlia", command: "antlia history fill",
   what: "Fetch what is missing and append it to the store. Spends metered requests."},
  {name: "check", owner: "antlia", command: "antlia history check",
   what: "Unreadable files, leaked writes, ledger mismatches."},
  {name: "readiness", owner: "vela", command: "vela check",
   what: "Is this window runnable, and if not, why. Writes readiness.json.", pending: true},
  {name: "combo", owner: "vela", command: "vela combo",
   what: "Run every cell of a parameter grid against one pinned dataset.", pending: true},
];

function jobNode(job) {
  const node = el("div", "dag-node");
  const head = el("div", "dag-hd");
  head.appendChild(el("span", "dag-name", job.name));
  head.appendChild(el("span", "dag-owner", job.owner));
  node.appendChild(head);
  node.appendChild(el("code", "dag-cmd", job.command));
  node.appendChild(el("div", "dag-what", job.what));
  node.appendChild(el("div", "dag-state", job.pending ? "not built in vela yet" : "not wired"));
  return node;
}

function row(cells) {
  const tr = el("tr");
  for (const [text, cls] of cells) {
    const td = el("td", cls || null);
    if (text instanceof Node) td.appendChild(text);
    else td.textContent = text;
    tr.appendChild(td);
  }
  return tr;
}

function headRow(names) {
  const tr = el("tr");
  for (const [name, cls] of names) tr.appendChild(el("th", cls || null, name));
  const thead = el("thead");
  thead.appendChild(tr);
  return thead;
}

/* What the store holds: one row per source, table and symbol, grouped by
   table. Each table's rows share one date axis, so gaps and refusals line up
   down a group; one axis for the whole store let a 26-year split history
   squeeze three years of prices into a sliver. */
function cachePanel() {
  const antlia = DATA.antlia || {holdings: []};
  const holdings = antlia.holdings || [];
  const {root, body: outer} = panel({
    title: "Coverage",
    meta: (antlia.store || "the antlia store") + " · from the ledger: what each request settled",
    tag: holdings.length ? holdings.length + " held" : null,
  });
  outer.classList.add("flush");
  /* Folded by default: the rows above answer "what is in it"; this answers
     "how far does it reach", which is a second look, not the first. */
  const fold = el("details", "fold");
  fold.open = state.coverageOpen;
  fold.addEventListener("toggle", () => { state.coverageOpen = fold.open; });
  fold.appendChild(el("summary", null, "one row per table and symbol, the dates held as a band"));
  outer.appendChild(fold);
  const body = fold;
  if (antlia.error) {
    body.appendChild(emptyBody("The store could not be read: " + antlia.error, 160));
    return root;
  }
  if (!holdings.length) {
    body.appendChild(emptyBody("Nothing held yet. antlia history fill warms the store; each table and symbol then gets a row here.", 160));
    return root;
  }

  const legend = el("div", "legend");
  for (const [cls, text] of [["held", "held (ok or settled empty)"], ["denied", "denied by the vendor"]]) {
    const item = el("span");
    item.appendChild(el("span", "key " + cls));
    item.appendChild(document.createTextNode(text));
    legend.appendChild(item);
  }
  body.appendChild(legend);

  const table = el("table", "data");
  table.appendChild(headRow([["Symbol"], ["Source"], ["Held"], ["Rows", "num"],
    ["Requests", "num"], ["Last write", "num"]]));
  const tbody = el("tbody");
  const tables = [...new Set(holdings.map(h => h.table))];
  for (const name of tables) {
    const group = holdings.filter(h => h.table === name);
    const ends = group.flatMap(h => [...h.held, ...h.denied]).flat().sort();
    const domain = [ends[0], ends[ends.length - 1]];
    const title = el("tr", "group-row");
    const cell = el("td");
    cell.colSpan = 6;
    cell.appendChild(el("span", "sym", name));
    cell.appendChild(el("span", "muted", `  ${group.length} symbols · ${domain[0]} → ${domain[1]}`));
    title.appendChild(cell);
    tbody.appendChild(title);
    for (const h of group) {
      const spans = h.held.map(([a, b]) => a + " → " + b).join(", ") || "none";
      tbody.appendChild(row([
        [h.symbol, "sym"], [h.source, "muted"],
        [band(h, domain, `${h.symbol} ${h.table}: held ${spans}`), "band-cell"],
        [count(h.rows), "num"], [count(h.requests), "num"], [when(h.last_write), "num muted"],
      ]));
    }
  }
  table.appendChild(tbody);
  body.appendChild(table);
  return root;
}

/* The last things that happened to the store: fills from the event log, and
   the recorder's last attempt per symbol. */
function recentPanel() {
  const antlia = DATA.antlia || {};
  const fills = antlia.fills || [];
  const recordings = antlia.recordings || [];
  const {root, body} = panel({
    title: "Recent",
    meta: "fills from the event log (30 days) · the recorder's last attempts",
  });
  body.classList.add("flush");
  if (!fills.length && !recordings.length) {
    body.appendChild(emptyBody("No fill or recording in the last 30 days.", 160));
    return root;
  }
  const table = el("table", "data");
  table.appendChild(headRow([["When"], ["What"], ["Result"], ["Rows", "num"]]));
  const tbody = el("tbody");
  for (const f of fills) {
    tbody.appendChild(row([
      [when(f.ts), "muted"], [`fill ${f.symbol} ${f.table}`],
      [f.ok ? `${count(f.calls)} requests` : "failed: " + (f.error || f.msg), f.ok ? null : "critical"],
      [f.ok ? count(f.rows) : DASH, "num"],
    ]));
  }
  for (const r of recordings) {
    const last = r.last || {};
    tbody.appendChild(row([
      [when(last.scheduled_at), "muted"], [`record ${r.symbol} ${r.table}`],
      [last.status || DASH, last.status === "failed" ? "critical" : null],
      [count(last.rows), "num"],
    ]));
  }
  table.appendChild(tbody);
  body.appendChild(table);
  return root;
}

/* antlia's integrity check: is the store lying about itself? Unreadable
   files, leaked or uncommitted writes, a ledger that disagrees with the disk.
   It takes most of a minute, so the server runs it on start and on request,
   and this pane shows the last answer. */
function integrityPanel() {
  const check = DATA.integrity || {state: "not checked"};
  const shown = check.state === "running" ? (check.last || {}) : check;
  const {root, body} = panel({
    title: "Integrity",
    meta: "antlia history check · read-only; --repair stays in the terminal",
  });
  body.classList.add("flush");

  const line = el("div", "check-line");
  const verdict = el("span", "verdict");
  if (shown.state === "done" && !shown.problems.length) {
    verdict.classList.add("good");
    verdict.textContent = "✓ clean";
  } else if (shown.state === "done") {
    verdict.classList.add("critical");
    verdict.textContent = `✕ ${shown.problems.length} problem${shown.problems.length === 1 ? "" : "s"}`;
  } else if (shown.state === "error") {
    verdict.classList.add("critical");
    verdict.textContent = "✕ the check failed";
  } else {
    verdict.textContent = "not checked yet";
  }
  line.appendChild(verdict);
  const when_ = shown.checked_at ? `checked ${when(shown.checked_at)}` + (shown.seconds ? ` in ${shown.seconds}s` : "") : "";
  line.appendChild(el("span", "muted", check.state === "running" ? "checking now…" + (when_ ? " · last " + when_ : "") : when_));
  if (DATA.served) {
    const again = el("button", "btn", check.state === "running" ? "Checking…" : "Check now");
    again.disabled = check.state === "running";
    again.addEventListener("click", async () => {
      again.disabled = true;
      again.textContent = "Checking…";
      await fetch("/api/integrity", {method: "POST"});
    });
    line.appendChild(again);
  }
  body.appendChild(line);

  if (shown.state === "error") body.appendChild(emptyBody(shown.error, 80));
  if (shown.state === "done" && shown.problems.length) {
    const table = el("table", "data");
    table.appendChild(headRow([["Kind"], ["Detail"], ["Fix"]]));
    const tbody = el("tbody");
    for (const p of shown.problems) {
      tbody.appendChild(row([
        [p.kind, "sym"], [p.detail + (p.path ? " · " + p.path : "")],
        [p.repairable ? "antlia history check --repair" : (p.advice || DASH), "muted"],
      ]));
    }
    table.appendChild(tbody);
    body.appendChild(table);
  }
  if (!DATA.served && shown.state !== "done") {
    body.appendChild(el("div", "note pad", "A snapshot does not run the check. pictor serve runs it on start."));
  }
  return root;
}

export function buildData() {
  const root = document.getElementById("dataTab");
  root.replaceChildren();

  const top = el("div", "panel-grid wide");
  top.appendChild(integrityPanel());
  top.appendChild(recentPanel());
  root.appendChild(top);

  root.appendChild(regionTitle("Rows"));
  root.appendChild(browserPanel("eq"));
  root.appendChild(browserPanel("option"));
  root.appendChild(cachePanel());

  root.appendChild(regionTitle("Jobs"));
  const dag = el("div", "dag");
  for (const job of JOBS) dag.appendChild(jobNode(job));
  root.appendChild(dag);
  root.appendChild(el("div", "note",
    "Shown in dependency order, left to right. Nothing is triggered from this page yet; the commands are the ones each project already ships or has planned."));
}
