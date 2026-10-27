import { el } from "../dom.js";

/* The page's two charts, drawn as SVG with no library: a single-series line
   with a crosshair, and a timeline band of held and denied spans.

   Both are laid out in their own viewBox, so a chart built inside a hidden tab
   (which measures 0px wide) is still right when the tab is shown. Every value
   a hover shows is also in a table beside the chart. */

const NS = "http://www.w3.org/2000/svg";

function svg(tag, attrs = {}) {
  const node = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  return node;
}

const day = iso => Date.parse(iso + "T00:00:00Z");

const monthYear = t => new Date(t).toLocaleDateString(undefined,
  {month: "short", year: "numeric", timeZone: "UTC"});

/* Round ticks covering [lo, hi]: steps of 1, 2, 2.5 or 5 times a power of ten. */
function ticks(lo, hi, n = 4) {
  if (lo === hi) { lo -= 1; hi += 1; }
  const raw = (hi - lo) / n;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(s => s >= raw);
  const out = [];
  for (let v = Math.floor(lo / step) * step; v < hi + step; v += step) {
    out.push(+v.toFixed(10));
    if (v >= hi) break;
  }
  return out;
}

/* Axis money: 0 / $500 / $1.5K / −$2K. */
function compactMoney(v) {
  const a = Math.abs(v);
  const body = a >= 1e6 ? (a / 1e6).toFixed(1) + "M"
    : a >= 1e3 ? (a / 1e3).toFixed(a >= 1e4 || a % 1000 === 0 ? 0 : 1) + "K"
    : a.toFixed(0);
  return v === 0 ? "0" : (v < 0 ? "−$" : "$") + body;
}

/* One series over time: `points` is [[isoDate, value], ...]. The zero line is
   always in range and drawn heavier, because for a P&L the question is which
   side of it the line ends on. The end of the line is labelled; the rest is
   the axis, the crosshair and the table's job. */
export function lineChart(points, {label, format, marker, width = 640, height = 230}) {
  const wrap = el("div", "chart");
  const m = {top: 14, right: 70, bottom: 26, left: 56};
  const xs = points.map(p => day(p[0]));
  const ys = points.map(p => p[1]);
  const yt = ticks(Math.min(0, ...ys), Math.max(0, ...ys));
  const [y0, y1] = [yt[0], yt[yt.length - 1]];
  const span = (xs[xs.length - 1] - xs[0]) || 1;
  const X = t => m.left + (t - xs[0]) / span * (width - m.left - m.right);
  const Y = v => m.top + (y1 - v) / (y1 - y0) * (height - m.top - m.bottom);

  const root = svg("svg", {viewBox: `0 0 ${width} ${height}`, class: "chart-svg",
    role: "img", tabindex: "0", "aria-label": label});

  for (const v of yt) {
    root.appendChild(svg("line", {x1: m.left, x2: width - m.right, y1: Y(v), y2: Y(v),
      class: v === 0 ? "baseline" : "grid"}));
    const tick = svg("text", {x: m.left - 8, y: Y(v) + 4, "text-anchor": "end", class: "tick"});
    tick.textContent = compactMoney(v);
    root.appendChild(tick);
  }
  const xTicks = [[xs[0], "start"], [xs[0] + span / 2, "middle"], [xs[xs.length - 1], "end"]];
  for (const [t, anchor] of xTicks) {
    const tick = svg("text", {x: X(t), y: height - 6, "text-anchor": anchor, class: "tick"});
    tick.textContent = monthYear(t);
    root.appendChild(tick);
  }

  /* A reference line, e.g. a combo's split: in-sample to its left. A hairline
     in the muted ink, labelled, never in a data colour. */
  if (marker && day(marker.date) > xs[0] && day(marker.date) < xs[xs.length - 1]) {
    const x = X(day(marker.date));
    root.appendChild(svg("line", {x1: x, x2: x, y1: m.top, y2: height - m.bottom, class: "marker"}));
    const tag = svg("text", {x: x + 4, y: m.top + 10, class: "tick"});
    tag.textContent = marker.label;
    root.appendChild(tag);
  }

  const path = points.map((p, i) => (i ? "L" : "M") + X(xs[i]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
  root.appendChild(svg("path", {class: "area",
    d: `M${X(xs[0])},${Y(0)}` + path.replace(/^M/, "L") + `L${X(xs[xs.length - 1])},${Y(0)}Z`}));
  root.appendChild(svg("path", {class: "line", d: path}));

  const last = points.length - 1;
  root.appendChild(svg("circle", {class: "dot", r: 4, cx: X(xs[last]), cy: Y(ys[last])}));
  const end = svg("text", {class: "end-label", x: X(xs[last]) + 9, y: Y(ys[last]) + 4});
  end.textContent = format(ys[last]);
  root.appendChild(end);

  /* The crosshair finds the date: the pointer only has to be near it. */
  const cross = svg("line", {class: "crosshair", y1: m.top, y2: height - m.bottom, visibility: "hidden"});
  const hoverDot = svg("circle", {class: "dot", r: 4, visibility: "hidden"});
  root.appendChild(cross);
  root.appendChild(hoverDot);
  const hit = svg("rect", {x: m.left, y: 0, width: width - m.left - m.right, height, fill: "transparent"});
  root.appendChild(hit);
  wrap.appendChild(root);

  const tip = el("div", "chart-tip");
  tip.hidden = true;
  const value = el("strong");
  const date = el("span");
  tip.appendChild(value);
  tip.appendChild(date);
  wrap.appendChild(tip);

  let at = last;
  function show(i) {
    at = Math.max(0, Math.min(last, i));
    const x = X(xs[at]);
    cross.setAttribute("x1", x);
    cross.setAttribute("x2", x);
    hoverDot.setAttribute("cx", x);
    hoverDot.setAttribute("cy", Y(ys[at]));
    cross.setAttribute("visibility", "visible");
    hoverDot.setAttribute("visibility", "visible");
    value.textContent = format(ys[at]);
    date.textContent = points[at][0];
    tip.hidden = false;
    const scale = root.getBoundingClientRect().width / width;
    const left = x * scale;
    tip.style.left = Math.min(left + 12, root.getBoundingClientRect().width - tip.offsetWidth) + "px";
  }
  function hide() {
    cross.setAttribute("visibility", "hidden");
    hoverDot.setAttribute("visibility", "hidden");
    tip.hidden = true;
  }
  root.addEventListener("pointermove", event => {
    const box = root.getBoundingClientRect();
    const t = xs[0] + ((event.clientX - box.left) * width / box.width - m.left) / (width - m.left - m.right) * span;
    let best = 0;
    for (let i = 1; i < xs.length; i++) if (Math.abs(xs[i] - t) < Math.abs(xs[best] - t)) best = i;
    show(best);
  });
  root.addEventListener("pointerleave", hide);
  root.addEventListener("focus", () => show(at));
  root.addEventListener("blur", hide);
  root.addEventListener("keydown", event => {
    if (event.key === "ArrowLeft") show(at - 1);
    else if (event.key === "ArrowRight") show(at + 1);
    else return;
    event.preventDefault();
  });
  return wrap;
}

let hatched = false;

/* The denied texture, defined once per page: a pattern id must be unique. */
function ensureHatch() {
  if (hatched) return;
  hatched = true;
  const defs = svg("svg", {width: 0, height: 0, "aria-hidden": "true"});
  defs.style.position = "absolute";
  const pattern = svg("pattern", {id: "pictor-hatch", width: 5, height: 5,
    patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)"});
  const stroke = svg("rect", {width: 2, height: 5});
  stroke.style.fill = "var(--cat-orange)";
  pattern.appendChild(stroke);
  const holder = svg("defs");
  holder.appendChild(pattern);
  defs.appendChild(holder);
  document.body.appendChild(defs);
}

/* One row of a timeline: `held` and `denied` are [[isoStart, isoEnd], ...]
   on the shared `domain` [isoLo, isoHi], so every row reads on one axis. */
export function band({held, denied}, domain, label) {
  ensureHatch();
  const width = 400, height = 14;
  // Through the end of the last day, so a window ending on it is drawn.
  const lo = day(domain[0]), hi = day(domain[1]) + 86400000;
  const span = hi - lo;
  const X = t => (t - lo) / span * width;
  const root = svg("svg", {class: "band", viewBox: `0 0 ${width} ${height}`,
    preserveAspectRatio: "none", role: "img", "aria-label": label});
  root.appendChild(svg("rect", {class: "track", x: 0, y: 6, width, height: 2}));
  const spans = [...held.map(s => ["held", s]), ...denied.map(s => ["denied", s])];
  for (const [kind, [a, b]] of spans) {
    // A one-day window still gets a visible sliver.
    const x = X(day(a)), w = Math.max(X(day(b) + 86400000) - x, 1.5);
    const rect = svg("rect", {class: kind, x, y: 0, width: w, height});
    if (kind === "denied") rect.setAttribute("fill", "url(#pictor-hatch)");
    const title = svg("title");
    title.textContent = `${kind} ${a} → ${b}`;
    rect.appendChild(title);
    root.appendChild(rect);
  }
  return root;
}
