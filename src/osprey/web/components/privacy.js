import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "./html.js";
import { Card } from "./common.js";
import { act } from "../actions.js";
import { cameraPath, get, pageUrl, put } from "../api.js";
import { cam, snapshot } from "../store.js";

const MIN = 0.02;
const pct = (v) => `${(v * 100).toFixed(2)}%`;

// Draw rectangles to black out. They belong to the saved preset the camera is at now.
export function PrivacyCard() {
  const [info, setInfo] = useState(null);
  const [draft, setDraft] = useState([]);
  const [drag, setDrag] = useState(null);
  const [tick, setTick] = useState(0);
  const [saving, setSaving] = useState(false);
  const pad = useRef(null);
  const presets = (snapshot.value && snapshot.value.presets) || [];
  const nameOf = (token) => (presets.find((p) => p.token === token) || {}).name || `preset ${token}`;
  const track = snapshot.value && snapshot.value.camera && snapshot.value.camera.tracks[0];
  const ratio = track && track.width && track.height ? `${track.width} / ${track.height}` : "16 / 9";

  async function load() {
    try {
      const value = await get(cameraPath(cam.value, "/privacy"));
      setInfo(value);
      setDraft(value.zones);
    } catch (error) {
      setInfo(null);
    }
  }
  useEffect(() => { load(); }, [cam.value]);
  useEffect(() => {
    const timer = setInterval(() => { if (!document.hidden) setTick((n) => n + 1); }, 5000);
    return () => clearInterval(timer);
  }, []);

  const here = info ? info.at_preset : null;
  const point = (event) => {
    const box = pad.current.getBoundingClientRect();
    return [Math.min(1, Math.max(0, (event.clientX - box.left) / box.width)),
      Math.min(1, Math.max(0, (event.clientY - box.top) / box.height))];
  };
  function down(event) {
    if (here === null) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    const [x, y] = point(event);
    setDrag({ x0: x, y0: y, x, y });
  }
  const move = (event) => { if (drag) { const [x, y] = point(event); setDrag({ ...drag, x, y }); } };
  function up() {
    if (!drag) return;
    const x = Math.min(drag.x0, drag.x), y = Math.min(drag.y0, drag.y);
    const w = Math.abs(drag.x - drag.x0), h = Math.abs(drag.y - drag.y0);
    setDrag(null);
    if (w >= MIN && h >= MIN) {
      setDraft([...draft, { name: `Zone ${draft.length + 1}`, preset: here, x, y, w, h }]);
    }
  }
  async function save() {
    setSaving(true);
    const saved = await act(put(cameraPath(cam.value, "/privacy"), { zones: draft }), "Privacy zones saved.");
    setSaving(false);
    if (saved) { setInfo(saved); setDraft(saved.zones); }
  }

  const live = drag && { x: Math.min(drag.x0, drag.x), y: Math.min(drag.y0, drag.y), w: Math.abs(drag.x - drag.x0), h: Math.abs(drag.y - drag.y0) };
  const changed = info && JSON.stringify(draft) !== JSON.stringify(info.zones);
  return html`
    <${Card} id="privacy-title" title="Privacy zones">
      ${!info ? html`<p class="muted">Privacy zones are not available for this camera.</p>` : html`
        <div class="stack">
          <p class="muted">${info.covers} ${info.camera_side.reason}</p>
          ${here === null
            ? html`<p role="status">Go to a saved preset to draw a zone for that view. Zones apply only at the preset they were drawn on.</p>`
            : html`<p>Drag on the picture to add a zone for <strong>${nameOf(here)}</strong>.</p>`}
          <div class="privacy-pad" ref=${pad} style=${{ aspectRatio: ratio }} data-active=${here !== null}
            onPointerDown=${down} onPointerMove=${move} onPointerUp=${up} onPointerCancel=${() => setDrag(null)}>
            <img src=${pageUrl(cameraPath(cam.value, "/snapshot.jpg")) + `?t=${tick}`} alt="Current view with zones hidden" draggable="false" />
            ${draft.filter((z) => z.preset === here).map((z) => html`
              <span class="zone" key=${z.name + z.x} style=${{ left: pct(z.x), top: pct(z.y), width: pct(z.w), height: pct(z.h) }}></span>`)}
            ${live && html`<span class="zone drawing" style=${{ left: pct(live.x), top: pct(live.y), width: pct(live.w), height: pct(live.h) }}></span>`}
          </div>
          ${draft.length === 0 ? html`<p class="muted">No zones.</p>` : html`
            <ul class="zone-list">
              ${draft.map((z, i) => html`
                <li key=${i}>
                  <label>Name <input value=${z.name} maxlength="64"
                    onInput=${(e) => setDraft(draft.map((q, j) => (j === i ? { ...q, name: e.currentTarget.value } : q)))} /></label>
                  <span class="muted">on ${nameOf(z.preset)}</span>
                  <button type="button" onClick=${() => setDraft(draft.filter((_, j) => j !== i))}>Remove</button>
                </li>`)}
            </ul>`}
          <div><button class="primary" type="button" disabled=${saving || !changed} onClick=${save}>${saving ? "Saving…" : "Save zones"}</button></div>
        </div>`}
    </${Card}>`;
}
