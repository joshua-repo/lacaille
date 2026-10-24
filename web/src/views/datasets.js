import { band } from "../components/chart.js";
import { emptyBody, emptyPanel, panel, regionTitle } from "../components/panel.js";
import { DATA } from "../data.js";
import { el } from "../dom.js";
import { DASH, count, when } from "../format.js";

/* Research > Data.
 *
 * Three questions, top to bottom: what can be run to get data, what is already
 * held, and is what is held fit to backtest on.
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
  const {root, body} = panel({
    title: "Cache",
    meta: (antlia.store || "the antlia store") + " · from the ledger: what each request settled",
    tag: holdings.length ? holdings.length + " held" : null,
  });
  body.classList.add("flush");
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

export function buildData() {
  const root = document.getElementById("dataTab");
  root.replaceChildren();

  root.appendChild(regionTitle("Jobs"));
  const dag = el("div", "dag");
  for (const job of JOBS) dag.appendChild(jobNode(job));
  root.appendChild(dag);
  root.appendChild(el("div", "note",
    "Shown in dependency order, left to right. Nothing is triggered from this page yet; the commands are the ones each project already ships or has planned."));

  root.appendChild(regionTitle("Datasets"));
  root.appendChild(cachePanel());
  const grid = el("div", "panel-grid wide");
  grid.appendChild(recentPanel());
  grid.appendChild(emptyPanel({
    title: "Quality",
    meta: "per window: held, missing, denied, sessions without a chain, divergent sessions",
    tag: "needs vela check",
    text: "One readiness report per checked window. A refusal is a result and is listed with its reason.",
    height: 260,
  }));
  root.appendChild(grid);
}
