import { lineChart } from "../components/chart.js";
import { emptyBody, emptyPanel, panel } from "../components/panel.js";
import { DATA } from "../data.js";
import { el } from "../dom.js";
import { DASH, count, fixed, money, pct, signedPct, when } from "../format.js";
import { fetchRun } from "../live.js";
import { jobConsole, jobForm } from "./jobs.js";
import { state } from "../state.js";

/* Research > Results.
 *
 * What vela wrote, read back from its runs folder. Rules that shape it:
 *
 * - **Nothing here picks a winner.** Every run is listed, newest first, and a
 *   gated run's null sits beside it, so a good-looking row is always read
 *   against the run that did not gate.
 * - **Excess over cash beside the money, never total return alone**: the
 *   account is mostly cash, so a strategy that lost money trading can show a
 *   positive total.
 * - **Absent is not zero.** A figure vela did not compute renders as a dash.
 *
 * A run today is one cell; `vela combo` will make it many, and the in-/out-
 * of-sample columns and the parameter map wait for that.
 */
const COLUMNS = [
  ["When"], ["Symbol"], ["Strategy"], ["Trades", "num"], ["Net", "num"], ["t", "num"],
  ["Excess", "num"], ["Sharpe", "num"], ["Null net", "num"],
];

function runsTable(runs, onPick) {
  const table = el("table", "data");
  const thead = el("thead");
  const tr = el("tr");
  for (const [name, cls] of COLUMNS) tr.appendChild(el("th", cls || null, name));
  thead.appendChild(tr);
  table.appendChild(thead);
  const tbody = el("tbody");
  for (const run of runs) {
    const row = el("tr", "selectable" + (run.id === state.selectedRun ? " selected" : ""));
    row.tabIndex = 0;
    const cells = [
      [when(run.run_at), "muted"], [run.symbol || DASH, "sym"],
      [run.label ? `${run.strategy} · ${run.label}` : run.strategy || DASH],
      [count(run.trades), "num"], [money(run.net), "num"], [fixed(run.t_stat), "num"],
      [signedPct(run.excess), "num"], [fixed(run.sharpe), "num"],
      [money(run.null_net), "num muted"],
    ];
    for (const [text, cls] of cells) row.appendChild(el("td", cls, text));
    row.addEventListener("click", () => onPick(run.id));
    row.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onPick(run.id); }
    });
    tbody.appendChild(row);
  }
  table.appendChild(tbody);
  return table;
}

function kvTable(rows) {
  const table = el("table", "data");
  const tbody = el("tbody");
  for (const [label, value] of rows) {
    const tr = el("tr");
    tr.appendChild(el("td", null, label));
    tr.appendChild(el("td", "num", value));
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  return table;
}

/* Quality always; the envelope and break-even only when vela ran them. */
function studies(summary) {
  const node = el("div", "studies");
  const q = summary.quality;
  if (q) {
    node.appendChild(el("h3", null, "Data quality"));
    node.appendChild(kvTable([
      ["Sessions", count(q.sessions)],
      ["Without a chain", count(q.sessions_without_chain)],
      ["Leg-days marked at intrinsic", `${count(q.unquoted_leg_days)} of ${count(q.marked_leg_days)} (${pct(q.unquoted_rate)})`],
      ["Sessions where the quote disagrees with the close", count(q.divergent_sessions)],
      ["Decisions on one", count(q.decisions_on_divergent_sessions)],
      ["Blackout", q.blackout === null || q.blackout === undefined ? "off" : `${pct(q.blackout, 0)} · ${count(q.blacked_out)} orders`],
    ]));
  }
  const e = summary.envelope;
  if (e) {
    node.appendChild(el("h3", null, "Envelope · a bound each, never a ranking"));
    node.appendChild(kvTable([
      ["Close-only, optimistic", `${money(e.optimistic.total_pnl)} · n=${e.optimistic.n}`],
      ["Intraday, pessimistic", `${money(e.pessimistic.total_pnl)} · n=${e.pessimistic.n}`],
      ["Band", `${money(Math.abs(e.band))} · ${pct(e.width, 0)} of close-only`],
    ]));
  }
  const b = summary.breakeven;
  if (b) {
    node.appendChild(el("h3", null, "Break-even haircut · half-spreads crossed per leg"));
    node.appendChild(kvTable([
      ...b.points.map(([h, v]) => [h.toFixed(2), money(v)]),
      ["Crosses zero at", b.crossing === null ? (b.points[0][1] <= 0 ? "never positive" : "positive throughout") : b.crossing.toFixed(2)],
    ]));
  }
  if (!q && !e && !b) node.appendChild(emptyBody("This run predates schema 1: vela wrote no studies for it.", 120));
  return node;
}

/* The selected run's two panes. A snapshot cannot fetch, so it says where the
   detail lives instead of drawing nothing. */
function detailPanes(run) {
  const curve = panel({title: "Trading P&L",
    meta: run ? `${run.symbol} · equity less cash interest less starting cash` : "the selected run's curve",
    cls: "stack"});
  const facts = panel({title: "Studies", meta: "what the run noticed, and the runs beside it"});
  facts.body.classList.add("flush");
  if (!run) {
    curve.body.appendChild(emptyBody("Pick a run above.", 230));
    facts.body.appendChild(emptyBody("Pick a run above.", 230));
  } else if (!DATA.served) {
    const text = "This page is a snapshot. Open it with pictor serve to see a run's curve and studies.";
    curve.body.appendChild(emptyBody(text, 230));
    facts.body.appendChild(emptyBody(text, 230));
  } else {
    curve.body.appendChild(emptyBody("Loading…", 230));
    fetchRun(run.id).then(detail => {
      if (state.selectedRun !== run.id) return;  // a later pick won
      curve.body.replaceChildren(detail.pnl.length
        ? lineChart(detail.pnl, {label: `Trading P&L of ${run.symbol}, ${detail.pnl[0][0]} to ${detail.pnl[detail.pnl.length - 1][0]}`, format: money})
        : emptyBody("No curve: " + (detail.pnl_error || "equity.csv is empty"), 230));
      facts.body.replaceChildren(studies(detail.summary));
    }).catch(err => {
      curve.body.replaceChildren(emptyBody(String(err), 230));
    });
  }
  return [curve.root, facts.root];
}

export function buildResults() {
  const root = document.getElementById("resultsTab");
  root.replaceChildren();
  const vela = DATA.vela || {runs: []};
  const runs = vela.runs || [];
  if (!runs.some(r => r.id === state.selectedRun)) state.selectedRun = runs.length ? runs[0].id : null;

  const launch = el("div", "panel-grid wide");
  const latest = (DATA.antlia && DATA.antlia.option && DATA.antlia.option.query) || {};
  launch.appendChild(jobForm({
    title: "Backtest",
    meta: "a vertical spread from the cached store; vela never fetches from here",
    kind: "backtest",
    submit: "Run backtest",
    defaults: {symbol: latest.symbol || "", max_dte: 45, right: "P"},
    fields: [
      ["symbol", "Symbol", "text", 7], ["start", "From", "date"], ["end", "To", "date"],
      ["max_dte", "Max DTE (as filled)", "number"],
      ["right", "Right", "select", [["P", "P · credit"], ["C", "C · debit"]]],
      ["moneyness", "Moneyness", "number"], ["width", "Width $", "number"],
      ["iv_rank", "IV rank gate", "number"], ["envelope", "Envelope", "checkbox"],
      ["breakeven", "Break-even", "checkbox"], ["label", "Label", "text", 10],
    ],
  }));
  const files = (DATA.vela && DATA.vela.strategies) || [];
  launch.appendChild(jobForm({
    title: "Strategy file",
    meta: files.length
      ? "any strategy a config/*.toml describes: single options, verticals, their exits"
      : "no strategy files yet: copy config/example.toml beside it and edit",
    kind: "strategy",
    submit: "Run strategy",
    fields: [
      ["file", "File", "select", files.map(f => [f, f])],
      ["envelope", "Envelope", "checkbox"], ["breakeven", "Break-even", "checkbox"],
      ["label", "Label", "text", 10],
    ],
  }));
  launch.appendChild(jobConsole());
  root.appendChild(launch);

  const {root: list, body} = panel({
    title: "Runs",
    meta: (vela.root || "vela's runs folder") + " · every run, newest first, the null beside a gated one",
    tag: runs.length ? runs.length + (runs.length === 1 ? " run" : " runs") : null,
    cls: "stack",
  });
  body.classList.add("flush");
  if (vela.error) body.appendChild(emptyBody("The runs folder could not be read: " + vela.error, 120));
  else if (!runs.length) body.appendChild(emptyBody("No run yet. Each vela run writes a folder here; this table gets one row per run.", 120));
  else body.appendChild(runsTable(runs, id => { state.selectedRun = id; buildResults(); }));
  if (vela.skipped) body.appendChild(el("div", "note pad", `${vela.skipped} older runs skipped: they predate recorded invocations.`));
  root.appendChild(list);

  const grid = el("div", "panel-grid wide");
  for (const pane of detailPanes(runs.find(r => r.id === state.selectedRun))) grid.appendChild(pane);
  grid.appendChild(emptyPanel({title: "Parameter map", meta: "one figure across two axes of a combo's grid",
    tag: "needs vela combo", text: "A heatmap of the grid, so the shape of the result is visible rather than one cell.", height: 200}));
  grid.appendChild(emptyPanel({title: "Volatility surface", meta: "strike by expiry by IV, per session",
    tag: "needs a vela IV grid", text: "Stays empty until vela writes an IV grid per session.", height: 200}));
  root.appendChild(grid);
}
