import { panel } from "../components/panel.js";
import { DATA } from "../data.js";
import { el } from "../dom.js";
import { when } from "../format.js";

/* Jobs from the page: antlia's plan and fill, vela's backtest (phase 2 of
 * `pictor serve`). The server runs one at a time as a subprocess of the
 * console script; this file starts them and watches one.
 *
 * One watched job for the whole page: every console (Data has one, Results
 * has one) shows the same job, and a live rebuild re-creates the consoles
 * without losing it. Output arrives as the server's `job` event says it grew.
 *
 * **A fill is only ever offered from a plan.** The button appears under a plan
 * that finished ok, and sends that plan's own fields with its id as the
 * confirmation -- so what gets filled is exactly what the plan showed.
 */

const watch = {id: null, info: null, text: "", next: 0, recent: []};
const consoles = new Set();
let polling = false;

function serverDown(err) {
  watch.info = watch.info || {};
  watch.error = String(err);
  render();
}

async function poll() {
  if (polling) return;
  polling = true;
  try {
    const recent = await fetch("/api/jobs", {cache: "no-store"});
    if (recent.ok) watch.recent = await recent.json();
    while (watch.id) {
      const id = watch.id;
      const response = await fetch(`/api/job?id=${encodeURIComponent(id)}&from=${watch.next}`, {cache: "no-store"});
      if (!response.ok || watch.id !== id) break;
      const info = await response.json();
      watch.info = info;
      watch.text += info.output;
      const grew = info.next > watch.next;
      watch.next = info.next;
      if (!grew || info.output.length < 64000) break;
    }
    watch.error = null;
  } catch (err) {
    serverDown(err);
  } finally {
    polling = false;
  }
  render();
}

export function watchJob(id) {
  Object.assign(watch, {id, info: null, text: "", next: 0, error: null});
  poll();
}

/* Served pages start watching the running job, else the newest. */
export async function startWatching() {
  if (!DATA.served) return;
  document.addEventListener("pictor:job", () => poll());
  try {
    const recent = await (await fetch("/api/jobs", {cache: "no-store"})).json();
    watch.recent = recent;
    const pick = recent.find(j => j.state === "running") || recent[0];
    if (pick) watchJob(pick.id);
    else render();
  } catch (err) {
    serverDown(err);
  }
}

export async function startJob(kind, fields, confirm) {
  const response = await fetch("/api/jobs", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({kind, fields, confirm}),
  });
  const answer = await response.json();
  if (!response.ok) {
    if (answer.running) watchJob(answer.running);
    throw new Error(answer.error || response.statusText);
  }
  watchJob(answer.id);
  return answer.id;
}

function describe(info) {
  const f = info.fields || {};
  if (info.kind === "backtest") return `vela ${f.symbol} ${f.start} → ${f.end}` + (f.label ? ` · ${f.label}` : "");
  if (info.kind === "strategy") return `vela ${f.file}` + (f.label ? ` · ${f.label}` : "");
  return `${info.kind} ${f.table} ${f.symbol} ${f.start} → ${f.end}` + (f.max_dte ? ` · max DTE ${f.max_dte}` : "");
}

const STATE_CLASS = {ok: "good", failed: "critical", lost: "critical", interrupted: "critical"};

function renderConsole(node) {
  node.replaceChildren();
  const info = watch.info;
  const head = el("div", "check-line");
  if (watch.error) {
    head.appendChild(el("span", "verdict critical", "✕ the server stopped answering"));
    head.appendChild(el("span", "muted", watch.error));
    node.appendChild(head);
    return;
  }
  if (!info || !info.kind) {
    head.appendChild(el("span", "muted", "No job yet. Start one above; its output streams here."));
    node.appendChild(head);
  } else {
    const mark = {running: "● running", ok: "✓ ok", failed: "✕ failed", interrupted: "✕ interrupted", lost: "✕ lost"}[info.state] || info.state;
    head.appendChild(el("span", "verdict " + (STATE_CLASS[info.state] || ""), mark));
    head.appendChild(el("span", null, describe(info)));
    head.appendChild(el("span", "muted", `started ${when(info.started)}` + (info.code !== null && info.code !== undefined ? ` · exit ${info.code}` : "")));
    if (info.state === "running") {
      const stop = el("button", "btn", "Cancel");
      stop.addEventListener("click", () => fetch(`/api/jobs/cancel?id=${encodeURIComponent(info.id)}`, {method: "POST"}));
      head.appendChild(stop);
    }
    if (info.kind === "plan" && info.state === "ok") {
      const fill = el("button", "btn danger", "Fill what this plan showed · spends requests");
      fill.addEventListener("click", async () => {
        const last = watch.text.trim().split("\n").pop() || "";
        if (!confirm(`Fill ${describe(info).replace(/^plan /, "")}?\n\nThis spends metered vendor requests.\nThe plan said: ${last}`)) return;
        try { await startJob("fill", info.fields, info.id); } catch (err) { alert("Not started: " + err.message); }
      });
      head.appendChild(fill);
    }
    node.appendChild(head);
    const out = el("pre", "job-output", watch.text || (info.state === "running" ? "waiting for output…" : "(no output)"));
    node.appendChild(out);
    requestAnimationFrame(() => { out.scrollTop = out.scrollHeight; });
  }

  if (watch.recent.length) {
    const list = el("div", "job-list");
    for (const j of watch.recent.slice(0, 8)) {
      const item = el("button", "job-item" + (j.id === watch.id ? " active" : ""));
      item.type = "button";
      item.appendChild(el("span", "verdict " + (STATE_CLASS[j.state] || ""), j.state));
      item.appendChild(el("span", null, describe(j)));
      item.appendChild(el("span", "muted", when(j.started)));
      item.addEventListener("click", () => watchJob(j.id));
      list.appendChild(item);
    }
    node.appendChild(list);
  }
}

function render() {
  for (const node of [...consoles]) {
    // A live rebuild replaces the consoles; the old ones are detached.
    if (!node.isConnected) { consoles.delete(node); continue; }
    renderConsole(node);
  }
}

export function jobConsole() {
  const {root, body} = panel({title: "Job", meta: "the job being watched: live output, cancel; recent jobs below"});
  body.classList.add("flush");
  consoles.add(body);
  renderConsole(body);
  return root;
}

/* A form that starts one kind of job. `fields` are [name, label, type, extra]. */
export function jobForm({title, meta, kind, fields, submit, defaults = {}}) {
  const {root, body} = panel({title, meta, cls: "stack"});
  body.classList.add("flush");
  const form = el("form", "search");
  for (const [name, label, type, extra] of fields) {
    const field = el("label", "field");
    field.appendChild(el("span", null, label));
    let control;
    if (type === "select") {
      control = el("select");
      for (const [v, text] of extra) {
        const option = el("option", null, text);
        option.value = v;
        control.appendChild(option);
      }
    } else {
      control = el("input");
      control.type = type;
      if (type === "number") control.step = "any";
      if (type === "text") control.size = extra || 8;
    }
    control.name = name;
    if (defaults[name] !== undefined) {
      if (type === "checkbox") control.checked = !!defaults[name];
      else control.value = defaults[name];
    }
    field.appendChild(control);
    form.appendChild(field);
  }
  const go = el("button", "btn primary", submit);
  go.type = "submit";
  form.appendChild(go);
  const message = el("div", "search-msg");
  if (!DATA.served) {
    for (const control of form.elements) control.disabled = true;
    message.textContent = "A snapshot cannot start jobs. Open the page with pictor serve.";
  }
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const values = {};
    for (const control of form.elements) {
      if (!control.name) continue;
      if (control.type === "checkbox") values[control.name] = control.checked;
      else if (control.value !== "") values[control.name] = control.value;
    }
    message.textContent = "starting…";
    try {
      const id = await startJob(kind, values);
      message.textContent = `started ${id} · output below`;
    } catch (err) {
      message.textContent = "not started: " + err.message;
    }
  });
  body.appendChild(form);
  body.appendChild(message);
  return root;
}
