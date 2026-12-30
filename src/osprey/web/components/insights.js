// The Insights tab: sharpness and glare trend per preset, how the samples split between presets,
// and what the models cost. Read-only; everything comes from /api/v1/assist/insights.
import { useEffect, useState } from "preact/hooks";
import { html } from "./html.js";
import { Badge, Card, Empty, ErrorBox, Help, Skeleton } from "./common.js";
import { ApiError, get } from "../api.js";
import { cam } from "../store.js";
import { errorText } from "../actions.js";

const WINDOWS = [[1, "Day"], [7, "Week"], [30, "Month"]];
const W = 120;
const H = 28;

const money = (value) => (value ? `$${value.toFixed(value < 1 ? 3 : 2)}` : "$0");
const percent = (value) => `${Math.round(value * 100)}%`;
const last = (values) => [...values].reverse().find((v) => v !== null);
const fixed = (v) => (v === undefined ? "none" : Number(v).toPrecision(3));

// Sharpness trend for one preset: early median against late median. A heuristic, not a measurement of focus:
// it only says whether the recent samples sit well below the earlier ones.
export function trend(values) {
  const real = values.filter((v) => v !== null);
  if (real.length < 8) return null;
  const med = (list) => [...list].sort((x, y) => x - y)[Math.floor(list.length / 2)];
  const k = Math.max(3, Math.floor(real.length / 4));
  const early = med(real.slice(0, k));
  const late = med(real.slice(-k));
  const change = early ? (late - early) / early : 0;
  if (change <= -0.25) return { change, early, late, tone: "bad", text: "Getting softer" };
  if (change <= -0.1) return { change, early, late, tone: "warn", text: "Slightly softer" };
  return { change, early, late, tone: "ok", text: "Steady" };
}

// A line over the window; gaps (null) break it. The number beside it carries the value, not the colour.
export function Sparkline({ values, label, big = false }) {
  const real = values.filter((v) => v !== null);
  if (real.length < 2) return html`<span class="muted">Not enough samples</span>`;
  const lo = Math.min(...real);
  const hi = Math.max(...real);
  const span = hi - lo || 1;
  const x = (i) => (i / (values.length - 1)) * W;
  const y = (v) => H - 3 - ((v - lo) / span) * (H - 6);
  let path = "";
  let pen = false;
  let lastIndex = 0;
  values.forEach((v, i) => {
    if (v === null) { pen = false; return; }
    path += `${pen ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`;
    pen = true;
    lastIndex = i;
  });
  return html`<svg class=${`spark${big ? " big" : ""}`} viewBox=${`0 0 ${W} ${H}`} role="img" aria-label=${`${label}: from ${lo.toPrecision(3)} to ${hi.toPrecision(3)}`}>
    <path d=${path} fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" vector-effect="non-scaling-stroke" />
    <circle cx=${x(lastIndex).toFixed(1)} cy=${y(values[lastIndex]).toFixed(1)} r="2.4" fill="currentColor" />
  </svg>`;
}

export function SharpnessTable({ presets, big = true }) {
  if (!presets.length) return null;
  return html`<div class="table-wrap" tabindex="0" role="region" aria-label="Table, scrolls sideways"><table class="insights-table">
    <thead><tr><th scope="col">Preset</th><th scope="col">Sharpness over the window</th><th scope="col">Now</th><th scope="col">Change</th><th scope="col">Verdict</th></tr></thead>
    <tbody>${presets.map((p) => {
      const t = trend(p.sharp);
      return html`<tr key=${p.preset}>
        <th scope="row">${p.preset}</th>
        <td class=${`spark-cell tone-${t ? t.tone : "muted"}-line`}><${Sparkline} values=${p.sharp} label=${`${p.preset} sharpness`} big=${big} /></td>
        <td class="mono">${fixed(last(p.sharp))}</td>
        <td class="mono">${t ? `${t.change > 0 ? "+" : ""}${Math.round(t.change * 100)}%` : "n/a"}</td>
        <td>${t ? html`<${Badge} tone=${t.tone}>${t.text}</${Badge}>` : html`<span class="muted">Not enough samples</span>`}</td>
      </tr>`;
    })}</tbody>
  </table></div>`;
}

function Presets({ presets }) {
  if (!presets.length) return html`<${Empty} title="No samples in this window yet">Assist samples each view every few minutes while it is on. Turn Assist on in the Assist tab, or pick a longer window.</${Empty}>`;
  return html`<div class="table-wrap" tabindex="0" role="region" aria-label="Table, scrolls sideways"><table class="insights-table">
    <thead><tr><th scope="col">Preset</th><th scope="col">Share of samples</th><th scope="col">Glare</th></tr></thead>
    <tbody>${presets.map((p) => html`<tr key=${p.preset}>
      <th scope="row">${p.preset}</th>
      <td>${percent(p.share)} <span class="muted">(${p.samples})</span></td>
      <td><${Sparkline} values=${p.glare} label=${`${p.preset} glare`} /> <span class="mono">${fixed(last(p.glare))}</span></td>
    </tr>`)}</tbody>
  </table></div>`;
}

function Patrol({ patrol }) {
  if (!patrol.length) return html`<p class="muted">No patrol visits in this window yet.</p>`;
  return html`<div class="table-wrap" tabindex="0" role="region" aria-label="Table, scrolls sideways"><table class="insights-table">
    <thead><tr><th scope="col">Patrol point</th><th scope="col">Visits</th><th scope="col">Time parked</th></tr></thead>
    <tbody>${patrol.map((p) => html`<tr key=${p.point}>
      <th scope="row">${p.point}</th><td>${p.visits}</td>
      <td><${Sparkline} values=${p.series} label=${`${p.point} seconds parked`} /> <span class="mono">${Math.round(p.seconds / 60)} min</span></td>
    </tr>`)}</tbody>
  </table></div>`;
}

function Models({ model }) {
  if (!model.calls) return html`<p class="muted">No model calls in this window. With rules only, Assist makes none.</p>`;
  return html`<p>${model.calls} calls, ${money(model.cost)} in total.</p>
    <div class="table-wrap" tabindex="0" role="region" aria-label="Table, scrolls sideways"><table class="insights-table">
      <thead><tr><th scope="col">Task</th><th scope="col">Model</th><th scope="col">Calls</th><th scope="col">Cost</th><th scope="col">Average time</th></tr></thead>
      <tbody>${model.by_task.map((t) => html`<tr key=${`${t.task}/${t.model}`}>
        <th scope="row">${t.task}</th><td class="mono">${t.model || ""}</td><td>${t.calls}</td><td>${money(t.cost)}</td>
        <td>${t.ms ? `${Math.round(t.ms)} ms` : ""}</td></tr>`)}</tbody>
    </table></div>
    <h3>By day</h3>
    <ul class="insights-days">${model.by_day.map((d) => html`<li key=${d.day}><span class="mono">${d.day}</span> ${d.calls} calls, ${money(d.cost)}${d.errors ? `, ${d.errors} failed` : ""}</li>`)}</ul>`;
}

export function InsightsTab() {
  const [days, setDays] = useState(7);
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [tick, setTick] = useState(0);
  const camera = cam.value;
  useEffect(() => {
    setData(null);
    setError("");
  }, [camera]);
  useEffect(() => {
    let live = true;
    const load = async () => {
      try {
        const reply = await get(`api/v1/assist/insights?days=${days}${camera ? `&camera=${encodeURIComponent(camera)}` : ""}`);
        if (live) { setData(reply); setError(""); }
      } catch (err) {
        if (live) setError(err instanceof ApiError ? errorText(err) : "Assist is not answering.");
      }
    };
    load();
    const timer = setInterval(() => {
      if (document.visibilityState !== "hidden") load();
    }, 60000);
    return () => { live = false; clearInterval(timer); };
  }, [days, camera, tick]);
  const windows = html`<div class="assist-seg" role="radiogroup" aria-label="Time window">
    ${WINDOWS.map(([value, text]) => html`<button type="button" role="radio" key=${value} aria-checked=${days === value} onClick=${() => setDays(value)}>${text}</button>`)}
  </div>`;
  const decisions = data ? Object.entries(data.decisions) : [];
  return html`<div class="stack">
    <div class="card-head"><h2 id="insights-title">Insights</h2>${windows}</div>
    ${error ? html`<${ErrorBox} title="Insights could not load" retry=${() => setTick((n) => n + 1)}>${error} Assist must be on and reachable for this page.</${ErrorBox}>` : null}
    ${!data && !error ? html`<${Skeleton} lines=${5} />` : null}
    ${data ? html`
      <${Card} id="insights-sharp" title="Sharpness"
        actions=${html`<${Help} term="sharpness" doc="troubleshooting.md">Assist scores each sampled picture for detail; higher is sharper. A long, low stretch means the view went soft, which on the G5 autofocus is a known drift. Osprey only reports it here and does not change focus.</${Help}>`}>
        ${data.presets.length ? html`<p class="muted">Each row is one preset over the last ${days === 1 ? "day" : days + " days"}. A gap means no sample in that stretch.</p>
          <${SharpnessTable} presets=${data.presets} />` : html`<${Presets} presets=${[]} />`}
      </${Card}>
      <${Card} id="insights-views" title="Views and glare"><${Presets} presets=${data.presets} /></${Card}>
      <${Card} id="insights-patrol" title="Patrol"><${Patrol} patrol=${data.patrol || []} /></${Card}>
      <${Card} id="insights-models" title="Models"><${Models} model=${data.model} /></${Card}>
      <${Card} id="insights-decisions" title="Suggestions">
        ${decisions.length ? html`<div class="chips">${decisions.map(([k, v]) => html`<span class="pill" key=${k}><strong>${v}</strong> ${k}</span>`)}</div>`
          : html`<p class="muted">None in this window.</p>`}
      </${Card}>` : null}
  </div>`;
}
