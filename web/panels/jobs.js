// Top right: internship matches from the past week, newest first, split by day (anything found in
// the last 30 min is highlighted). "latest" is every match; "top" is top-company matches with a good
// fit; "best odds" is matches most likely to hear back (resume vs requirements, how many apply).
// Top matches are what push to the phone. Nothing resets at midnight: a match stays until
// its box is ticked, which marks it applied and removes it here and on /jobs.
import { ago, debounce, esc, etDateTime, meter, setApplied } from "../util.js";

const body = document.getElementById("jobs-body");
const meta = document.getElementById("jobs-meta");
const tabs = document.getElementById("jobs-tabs");
const NEW_S = 30 * 60;

const VIEWS = {
  latest: { keep: () => true, empty: "nothing left to apply to" },
  top: { keep: (m) => m.top, empty: "no top-company matches left to apply to" },
  odds: { keep: (m) => m.best, empty: "no best-odds matches left to apply to" },
};
let view = "latest";
try { view = localStorage.getItem("clef.jobs.view") || "latest"; } catch {}
if (!VIEWS[view]) view = view === "best" ? "top" : "latest";  // "best" was the old daily ranking

function chip(j) {
  const odds = j.best ? `<span class="tier odds">${j.pushed && !j.top ? "★ " : ""}best odds</span>` : "";
  if (j.tier === "top") return `<span class="tier top">${j.top ? "★ " : ""}${esc(j.tag || "top")}</span>${odds}`;
  if (j.tier === "startup") return `<span class="tier">${esc(j.tag)}</span>${odds}`;
  return odds;
}

const dayKey = (ts) => new Date(ts * 1000).toLocaleDateString("en-US", { timeZone: "America/New_York" });
function dayLabel(ts) {
  const d = dayKey(ts);
  if (d === dayKey(Date.now() / 1000)) return "today";
  if (d === dayKey(Date.now() / 1000 - 86400)) return "yesterday";
  return new Date(ts * 1000).toLocaleDateString("en-US", { timeZone: "America/New_York", weekday: "long", month: "short", day: "numeric" });
}

function withDays(list) {
  let current = null;
  return list.map((j) => {
    const d = dayKey(j.found);
    const head = d !== current ? `<li class="day">${esc(dayLabel(j.found))}</li>` : "";
    current = d;
    return head + row(j);
  }).join("");
}

function row(j) {
  const isNew = Date.now() / 1000 - j.found < NEW_S;
  return `<li class="job-li"><button class="apply" data-id="${esc(j.id)}" title="mark applied (removes it)"></button><a class="row job-row${isNew ? " new" : ""}${j.tier === "top" ? " top" : ""}" href="${esc(j.url)}" target="_blank" rel="noopener">
    <div class="job-top">
      <span class="company">${esc(j.company)}</span>
      <span class="role-title">${esc(j.title)}</span>
      <span class="grow"></span>
      <span class="age" title="found ${etDateTime(j.found)}">${ago(j.found)}</span>
    </div>
    <div class="job-sub">${chip(j)}${j.term ? `<span class="term">${esc(j.term)}</span>` : ""}
      <span class="loc">${esc(view === "odds" && j.why.length ? j.why.join(" · ") : j.location || "location not listed")}</span>
      <span class="grow"></span>${j.fit != null ? `<span title="fit ${j.fit.toFixed(1)} / 4">${meter(j.fit)}</span>` : ""}
    </div></a></li>`;
}

function footer(st, pushed) {
  const n = (st.boards.hot || 0) + (st.boards.cold || 0);
  const sweep = st.last_sweep.hot ? `hot sweep ${ago(st.last_sweep.hot)} ago` : "first sweep running";
  return `${n.toLocaleString()} boards · ${sweep} · ${st.checked_24h} checked today · ` +
    (st.ntfy ? `${pushed} pushed today (★)` : "phone push OFF");
}

let last = null;
let undo = null;   // { job, timer } after ticking a box

function markApplied(id) {
  const job = last?.matches.find((m) => m.id === id);
  if (!job) return;
  job.applied = Date.now() / 1000;
  clearTimeout(undo?.timer);
  undo = { job, timer: setTimeout(() => { undo = null; render(); }, 8000) };
  render();
  setApplied(id, true);
}

function render() {
  if (!last) return;
  const { matches, status } = last;
  const todayAll = matches.filter((m) => m.found >= status.today_start);
  const applied = matches.filter((m) => m.applied && m.applied >= status.today_start).length;
  const pushed = todayAll.filter((m) => m.pushed).length;
  const list = matches.filter((m) => !m.applied && VIEWS[view].keep(m));
  meta.textContent = `${list.length} to apply${applied ? ` · ${applied} applied today` : ""} ·`;
  tabs.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.view === view));
  const empty = `<div class="empty">${VIEWS[view].empty}<br><span class="dim">top matches push to your phone the moment clef approves them</span></div>`;
  body.innerHTML = `<div class="jobs-wrap">${list.length ? `<ul class="list">${withDays(list)}</ul>` : empty}` +
    `<div class="jobs-foot">${undo
      ? `<span class="undo-msg">✓ applied: ${esc(undo.job.company)}</span> · <button class="undo">undo</button>`
      : footer(status, pushed)}</div></div>`;
}

async function refresh() {
  last = await fetch("/api/jobs?hours=168").then((r) => r.json());
  render();
}

const refreshSoon = debounce(refresh, 400);

export function init() {
  body.addEventListener("click", (e) => {
    const box = e.target.closest("button.apply");
    if (box) return markApplied(box.dataset.id);
    if (e.target.closest("button.undo") && undo) {
      clearTimeout(undo.timer);
      undo.job.applied = null;
      setApplied(undo.job.id, false);
      undo = null;
      render();
    }
  });
  tabs.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    view = b.dataset.view;
    try { localStorage.setItem("clef.jobs.view", view); } catch {}
    render();
  });
  refresh();
  setInterval(refresh, 30_000);
}

export function onEvent(ev) {
  if (ev.t === "jobs_changed" || ev.t === "jobs_status" || (ev.t === "decision" && ev.source === "jobs" && ev.show)) refreshSoon();
}

export const onConnect = refresh;
