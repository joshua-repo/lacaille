/* What an absent figure looks like. Never 0: a number nobody computed and a
   number that is zero are different statements. */
export const DASH = "—";

const absent = v => v === null || v === undefined || (typeof v === "number" && !isFinite(v));

/* Dollars, whole, with a real minus sign: −$1,812. */
export const money = v => absent(v) ? DASH
  : (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString(undefined, {maximumFractionDigits: 0});

/* A fraction as a signed percentage: +1.29%. */
export const signedPct = v => absent(v) ? DASH
  : (v < 0 ? "−" : "+") + Math.abs(v * 100).toFixed(2) + "%";

export const pct = (v, digits = 1) => absent(v) ? DASH : (v * 100).toFixed(digits) + "%";

/* Signed with a real minus, like the money beside it. */
export const fixed = (v, digits = 2) => absent(v) ? DASH : v.toFixed(digits).replace(/^-/, "−");

export const count = v => absent(v) ? DASH : v.toLocaleString();

/* An instant, in the reader's own zone: "Oct 24, 11:59". */
export const when = iso => !iso ? DASH : new Date(iso).toLocaleString(undefined,
  {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"});
