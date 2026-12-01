// The Insights tab: sharpness and glare trend per preset, how the samples split between presets,
// and what the models cost. Read-only; everything comes from /api/v1/assist/insights.
import { useEffect, useState } from "preact/hooks";
import { html } from "./html.js";
import { Card } from "./common.js";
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

// A line over the window; gaps (null) break it. The number beside it carries the value, not the colour.
export function Sparkline({ values, label }) {
  const real = values.filter((v) => v !== null);
  if (real.length < 2) return html`<span class="muted">Not enough samples</span>`;
  const lo = Math.min(...real);
  const hi = Math.max(...real);
  const span = hi - lo || 1;
  const x = (i) => (i / (values.length - 1)) * W;
  const y = (v) => H - 2 - ((v - lo) / span) * (H - 4);
  let path = "";
  let pen = false;
  values.forEach((v, i) => {
    if (v === null) { pen = false; return; }
    path += `${pen ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`;
    pen = true;
  });
  return html`<svg class="spark" viewBox=${`0 0 ${W} ${H}`} role="img" aria-label=${`${label}: from ${lo.toPrecision(3)} to ${hi.toPrecision(3)}`}>
    <path d=${path} fill="none" stroke="currentColor" stroke-width="1.5" vector-effect="non-scaling-stroke" />
  </svg>`;
}

function Presets({ presets }) {
  if (!presets.length) return html`<p class="muted">No samples in this window yet. Assist samples a view every few minutes while it is on.</p>`;
  return html`<table class="insights-table">
    <thead><tr><th scope="col">Preset</th><th scope="col">Share of samples</th><th scope="col">Sharpness</th><th scope="col">Glare</th></tr></thead>
    <tbody>${presets.map((p) => html`<tr key=${p.preset}>
      <th scope="row">${p.preset}</th>
      <td>${percent(p.share)} <span class="muted">(${p.samples})</span></td>
      <td><${Sparkline} values=${p.sharp} label=${`${p.preset} sharpness`} /> <span class="mono">${fixed(last(p.sharp))}</span></td>
      <td><${Sparkline} values=${p.glare} label=${`${p.preset} glare`} /> <span class="mono">${fixed(last(p.glare))}</span></td>
    </tr>`)}</tbody>
  </table>`;
}

function Patrol({ patrol }) {
  if (!patrol.length) return html`<p class="muted">No patrol visits in this window yet.</p>`;
  return html`<table class="insights-table">
    <thead><tr><th scope="col">Patrol point</th><th scope="col">Visits</th><th scope="col">Time parked</th></tr></thead>
    <tbody>${patrol.map((p) => html`<tr key=${p.point}>
      <th scope="row">${p.point}</th><td>${p.visits}</td>
      <td><${Sparkline} values=${p.series} label=${`${p.point} seconds parked`} /> <span class="mono">${Math.round(p.seconds / 60)} min</span></td>
    </tr>`)}</tbody>
  </table>`;
}

function Models({ model }) {
  if (!model.calls) return html`<p class="muted">No model calls in this window. With rules only, Assist makes none.</p>`;
  return html`<p>${model.calls} calls, ${money(model.cost)} in total.</p>
    <table class="insights-table">
      <thead><tr><th scope="col">Task</th><th scope="col">Model</th><th scope="col">Calls</th><th scope="col">Cost</th><th scope="col">Average time</th></tr></thead>
      <tbody>${model.by_task.map((t) => html`<tr key=${`${t.task}/${t.model}`}>
        <th scope="row">${t.task}</th><td class="mono">${t.model || ""}</td><td>${t.calls}</td><td>${money(t.cost)}</td>
        <td>${t.ms ? `${Math.round(t.ms)} ms` : ""}</td></tr>`)}</tbody>
    </table>
    <h3>By day</h3>
    <ul class="insights-days">${model.by_day.map((d) => html`<li key=${d.day}><span class="mono">${d.day}</span> ${d.calls} calls, ${money(d.cost)}${d.errors ? `, ${d.errors} failed` : ""}</li>`)}</ul>`;
}

export function InsightsTab() {
  const [days, setDays] = useState(7);
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const camera = cam.value;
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
    const timer = setInterval(load, 60000);
    return () => { live = false; clearInterval(timer); };
  }, [days, camera]);
  const windows = html`<div class="assist-seg" role="radiogroup" aria-label="Time window">
    ${WINDOWS.map(([value, text]) => html`<button type="button" role="radio" key=${value} aria-checked=${days === value} onClick=${() => setDays(value)}>${text}</button>`)}
  </div>`;
  return html`<${Card} id="insights-title" title="Insights" actions=${windows}>
    ${error ? html`<p class="alert tone-bad" role="alert">${error}</p>` : null}
    ${data ? html`
      <h3>Views</h3><${Presets} presets=${data.presets} />
      <h3>Patrol</h3><${Patrol} patrol=${data.patrol || []} />
      <h3>Models</h3><${Models} model=${data.model} />
      <h3>Suggestions</h3>
      <p>${Object.keys(data.decisions).length ? Object.entries(data.decisions).map(([k, v]) => `${v} ${k}`).join(", ") : "None in this window."}</p>` : (error ? null : html`<p class="muted">Loading.</p>`)}
  </${Card}>`;
}
