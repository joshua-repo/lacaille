import { panel } from "../components/panel.js";
import { DATA } from "../data.js";
import { el } from "../dom.js";
import { DASH, count } from "../format.js";
import { state } from "../state.js";

/* Research > Parameters.
 *
 * The shape of one combo config: four groups, and any value given as a list is
 * an axis of the grid. This is a read-only layout of that shape, not a form --
 * there is nothing to submit it to yet. When there is, the config file is the
 * hook: this page writes one and vela runs it.
 *
 * Field names follow vela's combo config, so the page and the file it will
 * write use one vocabulary.
 *
 * With a combo picked on Results, this shows that combo instead: its axes and
 * their values, the count of cells, the split, and the file as vela parsed it.
 */
const GROUPS = [
  {title: "Data", meta: "the window every cell runs on, loaded once", fields: [
    ["symbol", "the underlying"],
    ["start", "first session"],
    ["end", "last session"],
    ["max_dte", "how far out the chain is read"],
    ["as_of", "optional: pin the read to one ingest"],
  ]},
  {title: "Split", meta: "mandatory: every cell is scored on both sides", fields: [
    ["in_sample_end", "choosing among cells uses only what is before this"],
  ]},
  {title: "Strategy", meta: "a list here is an axis", fields: [
    ["right", "P or C"],
    ["moneyness", "short strike / spot"],
    ["width", "dollars between strikes"],
    ["entry_dte", "the entry window, in days"],
    ["take_profit", "fraction of max profit"],
    ["stop_loss", "fraction of max loss"],
    ["exit_dte", "close at this many days"],
    ["gate", "none, or a signal with its threshold; none is the null"],
  ]},
  {title: "Execution", meta: "costs decide the sign of a result", fields: [
    ["haircut", "half-spreads crossed per leg"],
    ["commission", "dollars per contract"],
  ]},
];

function fieldRows(body, fields) {
  for (const [name, what] of fields) {
    const row = el("div", "kv");
    row.appendChild(el("code", "kv-key", name));
    row.appendChild(el("span", "kv-what", what));
    row.appendChild(el("span", "kv-val", DASH));
    body.appendChild(row);
  }
}

function comboPanels(root, combo) {
  const layout = el("div", "panel-grid wide");

  const {root: grid, body} = panel({
    title: `Grid · ${combo.label || combo.id}`,
    meta: `${combo.symbol} · in-sample to ${combo.split.in_sample_end}`,
    tag: `${count(combo.count)} cells`,
  });
  body.classList.add("flush");
  const table = el("table", "data");
  const head = el("tr");
  for (const [name, cls] of [["Axis"], ["Values"], ["Count", "num"]]) head.appendChild(el("th", cls || null, name));
  const thead = el("thead");
  thead.appendChild(head);
  table.appendChild(thead);
  const tbody = el("tbody");
  for (const [axis, values] of Object.entries(combo.axes)) {
    const tr = el("tr");
    tr.append(el("td", "sym", axis), el("td", null, values.join(", ")), el("td", "num", String(values.length)));
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  body.appendChild(table);
  body.appendChild(el("div", "note pad",
    "Every cell is written, the losers and the empty ones too; the count is kept so the best cell can be weighed against the number of tries."));
  layout.appendChild(grid);

  const {root: file, body: fileBody} = panel({
    title: "The file", meta: combo.config.path || "as vela parsed it"});
  fileBody.appendChild(el("pre", "job-output", JSON.stringify(combo.config.file || {}, null, 2)));
  layout.appendChild(file);
  root.appendChild(layout);
}

export function buildParameters() {
  const root = document.getElementById("parametersTab");
  root.replaceChildren();
  const combo = ((DATA.vela && DATA.vela.combos) || []).find(c => c.id === state.selectedCombo);
  if (combo) {
    comboPanels(root, combo);
    return;
  }
  root.appendChild(el("div", "note", "No combo picked. Pick one on Results to see its grid here; below is the shape a combo file takes."));
  const layout = el("div", "split-layout");

  /* Two columns of groups, filled so the heights come out close: the long
     group (Strategy) shares a column with the shortest ones. */
  const columns = [el("div"), el("div")];
  const placement = {Data: 0, Split: 0, Strategy: 1, Execution: 0};
  for (const group of GROUPS) {
    const {root: card, body} = panel({title: group.title, meta: group.meta});
    fieldRows(body, group.fields);
    columns[placement[group.title]].appendChild(card);
  }
  layout.append(...columns);

  const {root: grid, body} = panel({
    title: "Grid",
    meta: "the cartesian product of every axis",
    tag: "no config loaded",
  });
  fieldRows(body, [
    ["axes", "values given as lists"],
    ["cells", "how many configurations were tried"],
    ["config", "the file this grid was read from"],
  ]);
  body.appendChild(el("div", "note",
    "Every cell is written, including the ones that lose and the ones that never trade. The count is kept so the best cell can be weighed against the number of tries."));
  layout.appendChild(grid);

  root.appendChild(layout);
}
