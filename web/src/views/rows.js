import { emptyBody, panel } from "../components/panel.js";
import { DATA } from "../data.js";
import { el } from "../dom.js";
import { DASH, count, fixed } from "../format.js";
import { state } from "../state.js";

/* The store's own rows, for eq and for options: a small table of the latest by
 * default, and a search. Every search is `GET /api/rows`, which reads through
 * antlia's `history.browse()` -- never a fetch, so the page cannot spend a
 * metered request, and no completeness promise: this is for looking.
 *
 * A search's answer is kept in `state`, so a live rebuild (a run landed, a
 * fill finished) does not throw away what was being looked at. "Latest" goes
 * back to the default table, which the server keeps current.
 */

const price = v => fixed(v, 2);
const FORMAT = {
  open: price, high: price, low: price, close: price, bid: price, ask: price, mid: price,
  strike: price, volume: count, dte: count,
};
const TEXT = new Set(["date", "expiration", "symbol", "right"]);
const LABEL = {dte: "DTE"};

const SPECS = {
  eq: {
    title: "Equity · daily bars",
    key: "eqAnswer",
    fields: [["symbol", "Symbol", "text", 7], ["start", "From", "date"], ["end", "To", "date"]],
    describe(a) {
      const q = a.query;
      if (a.default) return `latest written: ${q.symbol} · its last ${a.rows.length} sessions to ${q.end}`;
      return `${q.symbol} · ${q.start} → ${q.end} · ${a.rows.length} sessions`;
    },
  },
  option: {
    title: "Options · one session's chain",
    key: "optionAnswer",
    /* The default table picks its own expiration and strikes; carried into the
       form, they would silently narrow the next search for another symbol. */
    prefill: ["symbol", "date"],
    fields: [["symbol", "Symbol", "text", 7], ["date", "Session", "date"],
      ["expiration", "Expiration", "date"], ["strike_lo", "Strike from", "number", 7],
      ["strike_hi", "to", "number", 7], ["right", "Right", "right"]],
    describe(a) {
      const q = a.query;
      const head = (a.default ? "latest written: " : "") + `${q.symbol} · ${q.date}`;
      if (a.small) return `${head} · nearest expiration ${q.expiration} · the strikes nearest the close`;
      return `${head} · ${a.rows.length} contracts`;
    },
  },
};

function rowsTable(answer) {
  const table = el("table", "data");
  const thead = el("thead");
  const head = el("tr");
  for (const c of answer.columns) head.appendChild(el("th", TEXT.has(c) ? null : "num", LABEL[c] || c));
  thead.appendChild(head);
  table.appendChild(thead);
  const tbody = el("tbody");
  for (const r of answer.rows) {
    const tr = el("tr");
    for (const c of answer.columns) {
      const v = r[c];
      const text = v === null || v === undefined ? DASH : (FORMAT[c] ? FORMAT[c](v) : String(v));
      tr.appendChild(el("td", TEXT.has(c) ? (c === "symbol" ? "sym" : null) : "num", text));
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  return table;
}

function input([name, label, kind, size], value) {
  const field = el("label", "field");
  field.appendChild(el("span", null, label));
  let control;
  if (kind === "right") {
    control = el("select");
    for (const [v, text] of [["", "both"], ["C", "calls"], ["P", "puts"]]) {
      const option = el("option", null, text);
      option.value = v;
      control.appendChild(option);
    }
  } else {
    control = el("input");
    control.type = kind;
    if (kind === "number") control.step = "any";
    if (size) control.size = size;
  }
  control.name = name;
  if (value !== null && value !== undefined) control.value = value;
  field.appendChild(control);
  return field;
}

export function browserPanel(kind) {
  const spec = SPECS[kind];
  const {root, body} = panel({title: spec.title, meta: "…", cls: "stack"});
  const meta = root.querySelector(".panel-meta");
  body.classList.add("flush");

  const form = el("form", "search");
  const answer = () => state[spec.key] || (DATA.antlia && DATA.antlia[kind]) || {rows: [], columns: []};
  function prefilled(a) {
    const q = a.query || {};
    const keep = a.default && spec.prefill ? spec.prefill : spec.fields.map(f => f[0]);
    return Object.fromEntries(keep.map(name => [name, q[name]]));
  }
  const current = prefilled(answer());
  for (const f of spec.fields) form.appendChild(input(f, current[f[0]]));
  const go = el("button", "btn primary", "Search");
  go.type = "submit";
  const latest = el("button", "btn", "Latest");
  latest.type = "button";
  form.appendChild(go);
  form.appendChild(latest);
  const message = el("div", "search-msg");
  if (!DATA.served) {
    for (const control of form.elements) control.disabled = true;
    message.textContent = "A snapshot shows the latest rows only. Open it with pictor serve to search.";
  }
  const holder = el("div");

  function render() {
    const a = answer();
    holder.replaceChildren();
    if (a.error) {
      meta.textContent = "the store could not be read";
      holder.appendChild(emptyBody(a.error, 120));
      return;
    }
    meta.textContent = a.query && a.query.symbol ? spec.describe(a) + (a.truncated ? " · the first 200" : "")
      : "nothing held in this table yet";
    holder.appendChild(a.rows.length ? rowsTable(a)
      : emptyBody(a.query && a.query.symbol ? "No rows held for this search." : "Nothing held yet. antlia history fill warms the store.", 120));
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    const params = new URLSearchParams({table: kind});
    for (const [k, v] of new FormData(form)) if (v !== "") params.set(k, v);
    message.textContent = "searching…";
    try {
      const response = await fetch("/api/rows?" + params, {cache: "no-store"});
      const found = await response.json();
      if (!response.ok) throw new Error(found.error || response.statusText);
      state[spec.key] = found;
      message.textContent = "";
      render();
    } catch (err) {
      message.textContent = "search failed: " + err.message;
    }
  });
  latest.addEventListener("click", () => {
    state[spec.key] = null;
    form.reset();
    const q = prefilled(answer());
    for (const [name] of spec.fields) form.elements[name].value = q[name] ?? "";
    message.textContent = "";
    render();
  });

  body.appendChild(form);
  body.appendChild(message);
  body.appendChild(holder);
  render();
  return root;
}
