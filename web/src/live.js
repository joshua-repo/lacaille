import { DATA } from "./data.js";

/* Served by `pictor serve`, the page keeps itself current: the server sends
   `state` when anything the page shows has changed, and `reload` when the
   front end itself was rebuilt. A snapshot (`pictor calendar`) has no server
   and stays exactly as it was written. */
export function goLive(rebuild) {
  if (!DATA.served || typeof EventSource === "undefined") return;
  const events = new EventSource("/api/events");
  events.addEventListener("state", async () => {
    const response = await fetch("/api/state", {cache: "no-store"});
    if (!response.ok) return;
    const fresh = await response.json();
    for (const key of Object.keys(DATA)) delete DATA[key];
    Object.assign(DATA, fresh);
    rebuild();
  });
  events.addEventListener("reload", () => location.reload());
  // A job started, wrote output or ended: the job console fetches what is new.
  events.addEventListener("job", () => document.dispatchEvent(new Event("pictor:job")));
}

/* One run's summary and curve. Only a served page can ask. */
export async function fetchRun(id) {
  const response = await fetch("/api/run?name=" + encodeURIComponent(id), {cache: "no-store"});
  if (!response.ok) throw new Error("no run " + id);
  return response.json();
}
