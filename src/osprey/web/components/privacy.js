import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "./html.js";
import { Card } from "./common.js";
import { act } from "../actions.js";
import { cameraPath, get, pageUrl, post, put } from "../api.js";
import { cam, snapshot } from "../store.js";

const MIN = 0.02;
const ASSIST = "api/v1/assist/privacy";
const cq = (id) => `?camera=${encodeURIComponent(id)}`;
const pct = (v) => `${(v * 100).toFixed(2)}%`;

// Draw rectangles to black out. They belong to the saved preset the camera is at now.
export function PrivacyCard() {
  const [info, setInfo] = useState(null);
  const [draft, setDraft] = useState([]);
  const [drag, setDrag] = useState(null);
  const [tick, setTick] = useState(0);
  const [saving, setSaving] = useState(false);
  const pad = useRef(null);
  const cancelledRef = useRef(false);
  const assistEnabled = !!(snapshot.value && snapshot.value.assist && snapshot.value.assist.enabled);
  const presets = (snapshot.value && snapshot.value.presets) || [];
  const nameOf = (token) => (presets.find((p) => p.token === token) || {}).name || `preset ${token}`;
  const track = snapshot.value && snapshot.value.camera && snapshot.value.camera.tracks[0];
  const ratio = track && track.width && track.height ? `${track.width} / ${track.height}` : "16 / 9";

  useEffect(() => {
    cancelledRef.current = false;
    return () => { cancelledRef.current = true; };
  }, []);

  useEffect(() => {
    let cancelled = false;
    const id = cam.value;
    get(cameraPath(id, "/privacy"))
      .then((value) => {
        if (!cancelled) {
          setInfo(value);
          setDraft(value.zones);
        }
      })
      .catch(() => {
        if (!cancelled) setInfo(null);
      });
    return () => { cancelled = true; };
  }, [cam.value]);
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
  // Offering the zones to Frigate as masks is a separate, asked-for step. Without Assist (or a Frigate writer) it is not shown.
  const [offer, setOffer] = useState(null);
  async function loadOffer(isCancelled = () => cancelledRef.current) {
    if (!assistEnabled) {
      if (!isCancelled()) setOffer(null);
      return;
    }
    try {
      const value = await get(ASSIST + cq(cam.value));
      if (!isCancelled()) setOffer(value);
    } catch (error) {
      if (!isCancelled()) setOffer(null);
    }
  }
  useEffect(() => {
    let cancelled = false;
    if (!assistEnabled) {
      setOffer(null);
      return undefined;
    }
    loadOffer(() => cancelled);
    return () => { cancelled = true; };
  }, [cam.value, tick, assistEnabled]);
  async function save() {
    setSaving(true);
    const saved = await act(put(cameraPath(cam.value, "/privacy"), { zones: draft }), "Privacy zones saved.");
    setSaving(false);
    if (saved) {
      if (!cancelledRef.current) {
        setInfo(saved);
        setDraft(saved.zones);
      }
      if (assistEnabled) {
        try { await post(ASSIST + "/sync", { camera: cam.value }); } catch (error) { /* offers are retried every minute */ }
        if (!cancelledRef.current) loadOffer();
      }
    }
  }
  async function decide(what) {
    const done = await act(post(`${ASSIST}/${what}`, { camera: cam.value }), what === "accept" ? "Masks written to Frigate." : "Not asked again for these zones.");
    if (done && !cancelledRef.current) setOffer(done);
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
          ${offer && offer.mode !== "off" ? html`
            <section aria-labelledby="privacy-frigate" class="stack">
              <h3 id="privacy-frigate">Frigate masks</h3>
              ${offer.mode === "kestrel"
                ? html`<p>${offer.offered.length} zone${offer.offered.length === 1 ? "" : "s"} offered to Kestrel. Approve them in Kestrel; nothing changes in Frigate until you do.</p>`
                : offer.pending
                  ? html`<p role="status"><strong>${offer.pending.summary}.</strong></p>
                      <p class="muted">${offer.warning}</p>
                      <div class="row">
                        <button type="button" class="primary" onClick=${() => decide("accept")}>Write to Frigate</button>
                        <button type="button" onClick=${() => decide("reject")}>Not now</button>
                      </div>`
                  : html`<p class="muted">${offer.offered.length} zone${offer.offered.length === 1 ? "" : "s"} masked in Frigate. New or deleted zones are asked about here.</p>`}
              ${offer.last_error ? html`<p class="alert tone-warn" role="alert">${offer.last_error}</p>` : null}
            </section>` : null}
        </div>`}
    </${Card}>`;
}
