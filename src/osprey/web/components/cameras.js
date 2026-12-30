import { useEffect, useState } from "preact/hooks";
import { html } from "./html.js";
import { Badge, PTZ_LABEL, toneForPtz } from "./common.js";
import { leaseState } from "./lease.js";
import { cameraPath, get, pageUrl } from "../api.js";
import { cam, cameras } from "../store.js";
import { selectCamera } from "../actions.js";

const REFRESH_KEY = "osprey.cameras.refresh";
const CADENCES = [
  ["2000", "2s"],
  ["5000", "5s"],
  ["10000", "10s"],
  ["0", "Paused"],
];
const VALID_CADENCES = new Set(CADENCES.map(([value]) => Number(value)));

function readCadence() {
  try {
    const raw = window.localStorage.getItem(REFRESH_KEY);
    if (raw === null) return 5000;
    const parsed = Number(raw);
    return VALID_CADENCES.has(parsed) ? parsed : 5000;
  } catch (error) {
    return 5000;
  }
}

function writeCadence(ms) {
  try {
    window.localStorage.setItem(REFRESH_KEY, String(ms));
  } catch (error) {
    // Storage may be blocked; keep choice for this session.
  }
}

function onlineBadge(camera) {
  if (camera.connected === false) return { tone: "bad", text: "Offline" };
  if (camera.adopted === false) return { tone: "warn", text: "Adopting" };
  return { tone: "ok", text: "Online" };
}

function streamBadge(state) {
  if (!state || !state.streams) return null;
  const entries = Object.values(state.streams);
  if (entries.length === 0) return { tone: "muted", text: "No streams" };
  const playable = entries.filter((s) => s && s.playable).length;
  if (playable === entries.length) return { tone: "ok", text: `${playable}/${entries.length} live` };
  if (playable > 0) return { tone: "warn", text: `${playable}/${entries.length} live` };
  return { tone: "warn", text: "Stream waiting" };
}

// One tile per camera: a still, health badges and a direct click-to-promote Live action.
export function CamerasPage() {
  const [tick, setTick] = useState(0);
  const [cadence, setCadence] = useState(readCadence);
  const [states, setStates] = useState({});
  const list = cameras.value;
  const idsKey = list.map((c) => c.id).join("\0");

  useEffect(() => {
    if (!cadence) return undefined;
    const timer = setInterval(() => {
      if (document.visibilityState !== "hidden") setTick((n) => n + 1);
    }, cadence);
    return () => clearInterval(timer);
  }, [cadence]);

  useEffect(() => {
    if (!list.length) return undefined;
    let cancelled = false;
    Promise.all(list.map((c) =>
      get(cameraPath(c.id, "/state"))
        .then((data) => [c.id, data])
        .catch(() => [c.id, null])))
      .then((results) => {
        if (cancelled) return;
        const next = {};
        for (const [id, data] of results) {
          if (data) next[id] = data;
        }
        setStates((prev) => ({ ...prev, ...next }));
      });
    return () => { cancelled = true; };
  }, [tick, idsKey]);

  function promote(id) {
    selectCamera(id);
    window.location.hash = `#/live?cam=${encodeURIComponent(id)}`;
  }

  function changeCadence(raw) {
    const ms = Number(raw);
    const next = VALID_CADENCES.has(ms) ? ms : 5000;
    setCadence(next);
    writeCadence(next);
  }

  return html`
    <section aria-labelledby="cameras-title">
      <div class="card-head">
        <h2 id="cameras-title">Cameras</h2>
        <div class="row cameras-toolbar">
          <label class="inline">Refresh
            <select value=${String(cadence)} onChange=${(event) => changeCadence(event.currentTarget.value)}>
              ${CADENCES.map(([value, text]) => html`<option value=${value} key=${value}>${text}</option>`)}
            </select>
          </label>
          <button type="button" onClick=${() => setTick((n) => n + 1)}>Refresh now</button>
        </div>
      </div>
      <div class="camera-grid">
        ${list.map((c) => {
          const online = onlineBadge(c);
          const st = states[c.id];
          const stream = streamBadge(st);
          const lease = st ? leaseState(st.assist_signals) : null;
          const current = c.id === cam.value;
          return html`
            <article class=${`card camera-tile${current ? " is-current" : ""}`} key=${c.id} data-camera=${c.id}>
              <div class="camera-thumb" onClick=${() => promote(c.id)}>
                <img src=${pageUrl(cameraPath(c.id, `/snapshot.jpg?t=${tick}`))} alt=${`Latest picture from ${c.name}`} loading="lazy" />
                <span class="camera-promote-cue" aria-hidden="true">Open live</span>
              </div>
              <div class="row camera-head">
                <strong>${c.name}</strong>
                <${Badge} tone=${online.tone}>${online.text}</${Badge}>
              </div>
              <div class="chips camera-badges">
                <${Badge} tone=${toneForPtz(c.status)}>${PTZ_LABEL[c.status] || c.status || "Unknown"}</${Badge}>
                ${stream ? html`<${Badge} tone=${stream.tone}>${stream.text}</${Badge}>` : null}
                ${lease ? html`<${Badge} tone=${lease.tone}>${lease.text}</${Badge}>` : null}
              </div>
              <a class=${`button${current ? " primary" : ""}`} href=${`#/live?cam=${encodeURIComponent(c.id)}`}
                onClick=${() => selectCamera(c.id)}
                aria-current=${current ? "true" : null}>${current ? "Live now" : "Open live"}</a>
            </article>`;
        })}
      </div>
    </section>`;
}
