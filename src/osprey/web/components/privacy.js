import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "./html.js";
import { Card } from "./common.js";
import { act } from "../actions.js";
import { cameraPath, get, pageUrl, post, put } from "../api.js";
import { cam, snapshot } from "../store.js";

const MIN = 0.02;
const ASSIST = "api/v1/assist/privacy";
const HANDLES = ["nw", "ne", "sw", "se"];
const cq = (id) => `?camera=${encodeURIComponent(id)}`;
const pct = (v) => `${(v * 100).toFixed(2)}%`;
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const round4 = (v) => Math.round(v * 10000) / 10000;
const toPctNum = (v) => Math.round(v * 1000) / 10;

function computeResized(orig, handle, px, py) {
  const x0 = orig.x;
  const y0 = orig.y;
  const x1 = orig.x + orig.w;
  const y1 = orig.y + orig.h;
  let nx = x0;
  let ny = y0;
  let nw = orig.w;
  let nh = orig.h;
  if (handle.includes("w")) {
    nx = clamp(px, 0, x1 - MIN);
    nw = x1 - nx;
  } else {
    nw = clamp(px, x0 + MIN, 1) - x0;
  }
  if (handle.includes("n")) {
    ny = clamp(py, 0, y1 - MIN);
    nh = y1 - ny;
  } else {
    nh = clamp(py, y0 + MIN, 1) - y0;
  }
  return { x: round4(nx), y: round4(ny), w: round4(nw), h: round4(nh) };
}

// Draw rectangles to black out. They belong to the saved preset the camera is at now.
export function PrivacyCard() {
  const [info, setInfo] = useState(null);
  const [draft, setDraft] = useState([]);
  const [drag, setDrag] = useState(null);
  const [selected, setSelected] = useState(null);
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
    setInfo(null);
    setDraft([]);
    setDrag(null);
    setSelected(null);
    get(cameraPath(id, "/privacy"))
      .then((value) => {
        if (!cancelled) {
          setInfo(value);
          setDraft(value.zones || []);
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

  useEffect(() => {
    if (selected === null) return;
    const z = draft[selected];
    if (!z || z.preset !== here) setSelected(null);
  }, [here, draft, selected]);

  const point = (event) => {
    const box = pad.current.getBoundingClientRect();
    return [clamp((event.clientX - box.left) / box.width, 0, 1),
      clamp((event.clientY - box.top) / box.height, 0, 1)];
  };

  function updateZone(index, patch) {
    setDraft((prev) => prev.map((q, j) => (j === index ? { ...q, ...patch } : q)));
  }

  function removeZone(index) {
    setDraft((prev) => prev.filter((_, j) => j !== index));
    setSelected((cur) => (cur === null ? null : cur === index ? null : cur > index ? cur - 1 : cur));
  }

  function down(event) {
    if (here === null || drag) return;
    const [x, y] = point(event);
    const handleEl = event.target.closest("[data-handle]");
    if (handleEl && selected !== null && draft[selected] && draft[selected].preset === here) {
      event.preventDefault();
      pad.current.setPointerCapture(event.pointerId);
      setDrag({
        mode: "resize",
        pointerId: event.pointerId,
        index: selected,
        handle: handleEl.dataset.handle,
        orig: { ...draft[selected] },
        x0: x,
        y0: y,
        x,
        y,
      });
      return;
    }
    const zoneEl = event.target.closest("[data-zone-index]");
    if (zoneEl) {
      const idx = Number(zoneEl.dataset.zoneIndex);
      if (draft[idx] && draft[idx].preset === here) {
        setSelected(idx);
        pad.current.setPointerCapture(event.pointerId);
        setDrag({
          mode: "move",
          pointerId: event.pointerId,
          index: idx,
          orig: { ...draft[idx] },
          x0: x,
          y0: y,
          x,
          y,
          moved: false,
        });
        return;
      }
    }
    setSelected(null);
    pad.current.setPointerCapture(event.pointerId);
    setDrag({ mode: "draw", pointerId: event.pointerId, x0: x, y0: y, x, y });
  }

  const move = (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    const [x, y] = point(event);
    if (drag.mode === "move") {
      const dx = x - drag.x0;
      const dy = y - drag.y0;
      const moved = drag.moved || Math.hypot(dx, dy) > 0.002;
      setDrag({ ...drag, x, y, moved });
      if (moved) {
        const nx = round4(clamp(drag.orig.x + dx, 0, 1 - drag.orig.w));
        const ny = round4(clamp(drag.orig.y + dy, 0, 1 - drag.orig.h));
        updateZone(drag.index, { x: nx, y: ny });
      }
      return;
    }
    if (drag.mode === "resize") {
      setDrag({ ...drag, x, y });
      updateZone(drag.index, computeResized(drag.orig, drag.handle, x, y));
      return;
    }
    setDrag({ ...drag, x, y });
  };

  function releaseCapture(target, pointerId) {
    if (target && target.hasPointerCapture(pointerId)) {
      target.releasePointerCapture(pointerId);
    }
  }

  function up(event) {
    if (!drag || event.pointerId !== drag.pointerId) return;
    releaseCapture(pad.current, event.pointerId);
    const current = drag;
    setDrag(null);
    if (current.mode === "draw") {
      const x = round4(Math.min(current.x0, current.x));
      const y = round4(Math.min(current.y0, current.y));
      const w = round4(Math.abs(current.x - current.x0));
      const h = round4(Math.abs(current.y - current.y0));
      if (w >= MIN && h >= MIN) {
        const used = new Set(draft.map((z) => z.name));
        let n = draft.length + 1;
        while (used.has(`Zone ${n}`)) n += 1;
        const nextIndex = draft.length;
        setDraft([...draft, { name: `Zone ${n}`, preset: here, x, y, w, h }]);
        setSelected(nextIndex);
      }
    }
  }

  function cancel(event) {
    if (!drag || event.pointerId !== drag.pointerId) return;
    releaseCapture(pad.current, event.pointerId);
    if (drag.mode === "move" || drag.mode === "resize") {
      updateZone(drag.index, { x: drag.orig.x, y: drag.orig.y, w: drag.orig.w, h: drag.orig.h });
    }
    setDrag(null);
  }

  function onPadKeyDown(event) {
    if (selected === null || here === null) return;
    const z = draft[selected];
    if (!z || z.preset !== here) return;
    const step = event.shiftKey ? 0.05 : 0.01;
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      updateZone(selected, { x: round4(clamp(z.x - step, 0, 1 - z.w)) });
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      updateZone(selected, { x: round4(clamp(z.x + step, 0, 1 - z.w)) });
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      updateZone(selected, { y: round4(clamp(z.y - step, 0, 1 - z.h)) });
    } else if (event.key === "ArrowDown") {
      event.preventDefault();
      updateZone(selected, { y: round4(clamp(z.y + step, 0, 1 - z.h)) });
    } else if (event.key === "Delete" || event.key === "Backspace") {
      event.preventDefault();
      removeZone(selected);
    } else if (event.key === "Escape") {
      event.preventDefault();
      setSelected(null);
    }
  }

  function setBound(index, field, raw) {
    if (raw === "") return;
    const parsed = Number(raw);
    if (!Number.isFinite(parsed)) return;
    const value = parsed / 100;
    const z = draft[index];
    if (!z) return;
    if (field === "x") {
      updateZone(index, { x: round4(clamp(value, 0, 1 - z.w)) });
    } else if (field === "y") {
      updateZone(index, { y: round4(clamp(value, 0, 1 - z.h)) });
    } else if (field === "w") {
      updateZone(index, { w: round4(clamp(value, MIN, 1 - z.x)) });
    } else if (field === "h") {
      updateZone(index, { h: round4(clamp(value, MIN, 1 - z.y)) });
    }
  }

  // Offering the zones to Frigate as masks is a separate, asked-for step. Without Assist (or a Frigate writer) it is not shown.
  const [offer, setOffer] = useState(null);
  async function loadOffer(id = cam.value, isCancelled = () => cancelledRef.current || cam.value !== id) {
    if (!assistEnabled) {
      if (!isCancelled()) setOffer(null);
      return;
    }
    try {
      const value = await get(ASSIST + cq(id));
      if (!isCancelled()) setOffer(value);
    } catch (error) {
      if (!isCancelled()) setOffer(null);
    }
  }
  useEffect(() => {
    let cancelled = false;
    const id = cam.value;
    if (!assistEnabled) {
      setOffer(null);
      return undefined;
    }
    loadOffer(id, () => cancelled || cam.value !== id);
    return () => { cancelled = true; };
  }, [cam.value, tick, assistEnabled]);
  async function save() {
    const id = cam.value;
    setSaving(true);
    const saved = await act(put(cameraPath(id, "/privacy"), { zones: draft }), "Privacy zones saved.");
    setSaving(false);
    if (saved) {
      if (!cancelledRef.current && cam.value === id) {
        setInfo(saved);
        setDraft(saved.zones || []);
      }
      if (assistEnabled) {
        try { await post(ASSIST + "/sync", { camera: id }); } catch (error) { /* offers are retried every minute */ }
        if (!cancelledRef.current && cam.value === id) loadOffer(id);
      }
    }
  }
  async function decide(what) {
    const id = cam.value;
    const done = await act(post(`${ASSIST}/${what}`, { camera: id }), what === "accept" ? "Masks written to Frigate." : "Not asked again for these zones.");
    if (done && !cancelledRef.current && cam.value === id) setOffer(done);
  }

  const live = drag && drag.mode === "draw" && {
    x: Math.min(drag.x0, drag.x),
    y: Math.min(drag.y0, drag.y),
    w: Math.abs(drag.x - drag.x0),
    h: Math.abs(drag.y - drag.y0),
  };
  const activeZone = selected !== null && draft[selected] && draft[selected].preset === here ? draft[selected] : null;
  const changed = info && JSON.stringify(draft) !== JSON.stringify(info.zones || []);
  return html`
    <${Card} id="privacy-title" title="Privacy zones">
      ${!info ? html`<p class="muted">Privacy zones are not available for this camera.</p>` : html`
        <div class="stack">
          <p class="muted">${info.covers} ${info.camera_side ? info.camera_side.reason : ""}</p>
          ${here === null
            ? html`<p role="status">Go to a saved preset to draw a zone for that view. Zones apply only at the preset they were drawn on.</p>`
            : html`<p>Drag on the picture to add a zone for <strong>${nameOf(here)}</strong>. Select a zone to move, resize corners, nudge with arrow keys (Shift for larger steps), or press Delete to remove.</p>`}
          <div class="privacy-pad" ref=${pad} style=${{ aspectRatio: ratio }} data-active=${here !== null}
            role="region" aria-label="Privacy zone editor" tabindex=${here !== null ? "0" : "-1"}
            onPointerDown=${down} onPointerMove=${move} onPointerUp=${up} onPointerCancel=${cancel}
            onKeyDown=${onPadKeyDown}>
            <img src=${pageUrl(cameraPath(cam.value, "/snapshot.jpg")) + `?t=${tick}`} alt="Current view with zones hidden" draggable="false" />
            ${draft.map((z, i) => (z.preset === here ? html`
              <div class=${`zone${selected === i ? " selected" : ""}`} key=${`${z.preset}:${i}`}
                data-zone-index=${i} role="button" tabindex="0"
                aria-label=${`${z.name} privacy zone`} aria-pressed=${selected === i ? "true" : "false"}
                style=${{ left: pct(z.x), top: pct(z.y), width: pct(z.w), height: pct(z.h) }}
                onFocus=${() => setSelected(i)}
                onClick=${() => setSelected(i)}>
                <span class="zone-tag" aria-hidden="true">${z.name}</span>
              </div>` : null))}
            ${activeZone ? html`
              <div class="zone-handles" aria-hidden="true"
                style=${{ left: pct(activeZone.x), top: pct(activeZone.y), width: pct(activeZone.w), height: pct(activeZone.h) }}>
                ${HANDLES.map((h) => html`<span key=${h} class=${`zone-handle handle-${h}`} data-handle=${h}></span>`)}
              </div>` : null}
            ${live && html`<span class="zone drawing" style=${{ left: pct(live.x), top: pct(live.y), width: pct(live.w), height: pct(live.h) }}></span>`}
          </div>
          ${draft.length === 0 ? html`<p class="muted">No zones.</p>` : html`
            <ul class="zone-list">
              ${draft.map((z, i) => html`
                <li key=${i} class=${selected === i ? "is-selected" : ""}>
                  <div class="row zone-row-head">
                    <label>Name <input value=${z.name} maxlength="64"
                      onFocus=${() => { if (z.preset === here) setSelected(i); }}
                      onInput=${(e) => updateZone(i, { name: e.currentTarget.value })} /></label>
                    <span class="muted">on ${nameOf(z.preset)}</span>
                    ${z.preset === here ? html`<button type="button" aria-pressed=${selected === i ? "true" : "false"}
                      onClick=${() => setSelected(selected === i ? null : i)}>${selected === i ? "Selected" : "Select"}</button>` : null}
                    <button type="button" onClick=${() => removeZone(i)}>Remove</button>
                  </div>
                  <div class="zone-coords">
                    <label>X % <input type="number" min="0" max="98" step="0.5" value=${toPctNum(z.x)}
                      onFocus=${() => { if (z.preset === here) setSelected(i); }}
                      onInput=${(e) => setBound(i, "x", e.currentTarget.value)} /></label>
                    <label>Y % <input type="number" min="0" max="98" step="0.5" value=${toPctNum(z.y)}
                      onFocus=${() => { if (z.preset === here) setSelected(i); }}
                      onInput=${(e) => setBound(i, "y", e.currentTarget.value)} /></label>
                    <label>W % <input type="number" min="2" max="100" step="0.5" value=${toPctNum(z.w)}
                      onFocus=${() => { if (z.preset === here) setSelected(i); }}
                      onInput=${(e) => setBound(i, "w", e.currentTarget.value)} /></label>
                    <label>H % <input type="number" min="2" max="100" step="0.5" value=${toPctNum(z.h)}
                      onFocus=${() => { if (z.preset === here) setSelected(i); }}
                      onInput=${(e) => setBound(i, "h", e.currentTarget.value)} /></label>
                  </div>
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
