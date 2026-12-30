// Overview: "is everything OK, and what needs me?" in one screen. Everything here is read from data the other
// tabs already use (state document, patrol, Assist status and insights); it writes nothing except the PTZ recover button.
import { useEffect, useState } from "preact/hooks";
import { html } from "./html.js";
import { Icon } from "./icons.js";
import { Badge, Card, Empty, Help, PTZ_LABEL, toneForPtz } from "./common.js";
import { PatrolNow, usePatrolStatus } from "./patrolnow.js";
import { leaseState } from "./lease.js";
import { SharpnessTable, trend } from "./insights.js";
import { act, refreshPending } from "../actions.js";
import { cameraPath, get, pageUrl, post } from "../api.js";
import { cam, connection, pending, snapshot } from "../store.js";

const PATROL_STATE = {
  moving: "Moving to the next point", waiting: "Waiting at a point", assist: "Paused while Assist runs a trial",
  disabled: "Switched off", idle: "Idle",
};

const clock = (sec) => {
  const h = Math.floor(sec / 3600);
  const d = Math.floor(h / 24);
  return d ? `${d} d ${h % 24} h` : h ? `${h} h ${Math.floor((sec % 3600) / 60)} min` : `${Math.max(1, Math.round(sec / 60))} min`;
};

// Everything that is not fine, worst first: {tone, text, to, label}.
export function attention(state, assistOn, waiting, sharp) {
  const items = [];
  const checks = state && state.health ? state.health.checks || [] : [];
  for (const c of checks.filter((k) => k.status === "bad")) items.push({ tone: "bad", text: `${c.label}: ${c.detail}`, to: "health", label: "Open Health", fix: (c.actions || []).includes("recover") ? "recover" : "" });
  if (assistOn && waiting > 0) items.push({ tone: "warn", text: `${waiting} Assist suggestion${waiting === 1 ? " is" : "s are"} waiting for your decision.`, to: "assist", label: "Review" });
  const warns = checks.filter((k) => k.status === "warn");
  // Several warnings read as noise here; Health lists each with its fix.
  if (warns.length > 2) items.push({ tone: "warn", text: `${warns.length} health warnings: ${warns.map((c) => c.label).join(", ")}.`, to: "health", label: "Open Health" });
  else for (const c of warns) items.push({ tone: "warn", text: `${c.label}: ${c.detail}`, to: "health", label: "Open Health" });
  for (const p of sharp) items.push({ tone: "warn", text: `${p.preset} is getting softer: sharpness ${p.t.text.toLowerCase()} (${Math.round(p.t.change * 100)}%).`, to: "insights", label: "See the trend" });
  return items;
}

function Banner({ items, online }) {
  const bad = items.some((i) => i.tone === "bad");
  const tone = !online ? "bad" : bad ? "bad" : items.length ? "warn" : "ok";
  const title = !online ? "Osprey is not receiving updates"
    : bad ? "Something needs fixing" : items.length ? "Working, with things to look at" : "Everything is OK";
  const detail = !online ? "The page lost its connection, so this view may be out of date. It keeps trying."
    : items.length ? `${items.length} thing${items.length === 1 ? "" : "s"} below.` : "Health checks pass and nothing is waiting for you.";
  return html`<section class=${`banner tone-${tone}`} aria-labelledby="ov-status">
    <span class="banner-icon"><${Icon} name=${tone === "ok" ? "check" : tone === "warn" ? "alert" : "x"} size=${26} /></span>
    <div><h2 id="ov-status">${title}</h2><p>${detail}</p></div>
  </section>`;
}

function Needs({ items, recover, suffix }) {
  if (!items.length) return null;
  return html`<${Card} id="ov-needs" title="Needs you">
    <ul class="needs">${items.map((i, n) => html`<li key=${n} class=${`need tone-${i.tone}-edge`}>
      <span>${i.text}</span>
      <span class="row">${i.fix ? html`<button type="button" onClick=${recover}>Recover PTZ</button>` : null}<a class="button" href=${`#/${i.to}${suffix}`}>${i.label}</a></span>
    </li>`)}</ul>
  </${Card}>`;
}

function GetStarted({ state, patrolOn, suffix }) {
  const steps = [
    [(state.presets || []).length > 0, "Save a preset", "Go to a view on Live and save it, so the camera can return to it.", "live"],
    [patrolOn, "Set up a patrol", "Choose presets for the camera to visit on its own.", "patrol"],
    [!!(state.frigate && state.frigate.configured), "Tell Osprey where Frigate is", "Frigate autotracking and Assist need its address.", "settings"],
  ];
  if (steps.every((s) => s[0])) return null;
  return html`<${Card} id="ov-start" title="Get started">
    <ol class="steps">${steps.map(([done, title, hint, to]) => html`<li key=${title} class=${done ? "done" : ""}>
      <span class="step-mark">${done ? html`<${Icon} name="check" size=${14} />` : null}</span>
      <div><strong>${title}</strong>${done ? html` <span class="muted">Done</span>` : html`<p class="muted">${hint} <a href=${`#/${to}${suffix}`}>Go</a></p>`}</div></li>`)}</ol>
  </${Card}>`;
}

export function OverviewPage() {
  const state = snapshot.value;
  const camId = cam.value;
  const patrolStatus = usePatrolStatus(camId);
  const patrol = patrolStatus ? patrolStatus.body : patrolStatus;
  const [assist, setAssist] = useState(null);
  const [sharp, setSharp] = useState([]);
  const [tick, setTick] = useState(0);
  const assistOn = !!(state && state.assist && state.assist.enabled);

  useEffect(() => {
    let live = true;
    setAssist(null);
    setSharp([]);
    const load = async () => {
      if (!assistOn) return;
      refreshPending();
      get("api/v1/assist/status").then((v) => live && setAssist(v)).catch(() => live && setAssist(false));
      get(`api/v1/assist/insights?days=7&camera=${encodeURIComponent(camId)}`)
        .then((v) => live && setSharp((v.presets || []).map((p) => ({ preset: p.preset, sharp: p.sharp, t: trend(p.sharp) })).filter((p) => p.t)))
        .catch(() => {});
    };
    load();
    const timer = setInterval(() => {
      if (document.visibilityState !== "hidden") load();
    }, 30000);
    return () => { live = false; clearInterval(timer); };
  }, [camId, assistOn, tick]);

  if (!state) return html`<div class="stack"><p class="boot" role="status">Waiting for the first state from ${camId}…</p></div>`;

  const suffix = camId ? `?cam=${encodeURIComponent(camId)}` : "";
  const lease = leaseState(state.assist_signals);
  const soft = sharp.filter((p) => p.t.tone !== "ok");
  const items = attention(state, assistOn, pending.value, soft);
  const camera = state.camera || {};
  const ptz = state.ptz || {};
  const ps = patrol && patrol.state ? patrol.state : null;
  const patrolOn = !!(patrol && patrol.config && patrol.config.enabled && patrol.config.points.length);
  const recover = () => act(post(cameraPath(camId, "/ptz/recover")), (r) => r.message || "Recover PTZ requested.");
  const quality = assist && assist.capabilities && assist.capabilities.quality ? assist.capabilities.quality.mode : "off";

  return html`<div class="stack overview">
    <${Banner} items=${items} online=${connection.value === "live" || connection.value === "polling"} />
    <${Needs} items=${items} recover=${recover} suffix=${suffix} />
    <${GetStarted} state=${state} patrolOn=${patrolOn} suffix=${suffix} />
    <div class="ov-grid">
      <${Card} id="ov-camera" title=${camera.name || "Camera"} actions=${html`<${Badge} tone=${toneForPtz(ptz.status)}>${PTZ_LABEL[ptz.status] || ptz.status || "Unknown"}</${Badge}>`}>
        <a class="ov-shot" href=${`#/live${suffix}`} aria-label="Open the live view">
          <img src=${pageUrl(cameraPath(camId, `/snapshot.jpg?t=${Math.floor((state.server && state.server.time) || 0)}`))} alt=${`Latest picture from ${camera.name || "the camera"}`} />
        </a>
        <dl class="kv">
          <dt>Camera</dt><dd>${camera.model || "unknown"}, firmware ${camera.firmware || "unknown"}</dd>
          <dt>Control</dt><dd>${lease ? lease.text : "unknown"} <${Help} term="the movement lease">Only one thing moves the camera at a time: you, the patrol, Assist or Frigate autotracking. This says who has it now.</${Help}></dd>
          <dt>Osprey up</dt><dd>${state.server ? clock(state.server.uptime) : "unknown"}</dd>
        </dl>
        <div class="row"><a class="button primary" href=${`#/live${suffix}`}>Open live view</a></div>
      </${Card}>

      <div class="stack">
        <${Card} id="ov-patrol" title="Patrol" actions=${html`<${Help} term="patrol" doc="sentry.md">The patrol sends the camera to your chosen presets in turn and waits at each for its dwell time. It gives way when you move the camera or Frigate tracks something.</${Help}>`}>
          ${patrol === null ? html`<p class="muted">Loading…</p>`
            : !patrolOn ? html`<${Empty} title="No patrol yet" action=${html`<a class="button" href=${`#/patrol${suffix}`}>Set up a patrol</a>`}>Choose presets for the camera to visit on its own.</${Empty}>`
            : html`<p><${Badge} tone=${ps && ps.state === "assist" ? "warn" : "ok"}>${PATROL_STATE[ps && ps.state] || "On"}</${Badge}></p>
              <${PatrolNow} status=${patrolStatus} />
              <dl class="kv"><dt>Now at</dt><dd>${ps && ps.point ? ps.point : "n/a"}</dd><dt>Points</dt><dd>${(patrol.config.points || []).map((p) => p.name).join(", ")}</dd><dt>Moves so far</dt><dd>${ps ? ps.moves : 0}</dd></dl>
              ${ps && ps.last_error ? html`<p class="alert tone-bad" role="alert">Last error: ${ps.last_error}</p>` : null}
              <a href=${`#/patrol${suffix}`}>Edit patrol</a>`}
        </${Card}>

        ${assistOn ? html`<${Card} id="ov-assist" title="Assist" actions=${html`<${Help} term="Assist" doc="assist.md">Assist watches the picture for glare, blur and similar problems and suggests fixes. At the Suggest level nothing changes until you approve it.</${Help}>`}>
          ${assist === false ? html`<p class="alert tone-warn" role="alert">Assist is not answering. <button type="button" onClick=${() => setTick((n) => n + 1)}>Try again</button></p>`
            : html`<p><${Badge} tone=${assist && assist.enabled ? "ok" : "muted"}>${assist ? (assist.enabled ? "On" : "Off") : "Loading"}</${Badge}>
              ${assist ? html` Picture quality: <strong>${quality}</strong>` : null}</p>
              <dl class="kv"><dt>Waiting</dt><dd>${pending.value} suggestion${pending.value === 1 ? "" : "s"}</dd>
                <dt>Model calls</dt><dd>${assist && assist.models ? `${assist.models.calls_today} today` : "n/a"}</dd></dl>
              <a href=${`#/assist${suffix}`}>${pending.value ? "Review suggestions" : "Open Assist"}</a>`}
        </${Card}>` : null}
      </div>
    </div>

    ${assistOn && sharp.length ? html`<${Card} id="ov-sharp" title="Sharpness, last 7 days" actions=${html`<a href=${`#/insights${suffix}`}>All insights</a>`}>
      <${SharpnessTable} presets=${sharp.map((p) => ({ preset: p.preset, sharp: p.sharp }))} big=${false} />
    </${Card}>` : null}
  </div>`;
}
