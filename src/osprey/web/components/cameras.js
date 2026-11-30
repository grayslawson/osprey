import { useEffect, useState } from "preact/hooks";
import { html } from "./html.js";
import { Badge, PTZ_LABEL, toneForPtz } from "./common.js";
import { cameraPath, pageUrl } from "../api.js";
import { cam, cameras } from "../store.js";
import { selectCamera } from "../actions.js";

const REFRESH_MS = 10000;

// One tile per camera: a still, its name and PTZ state. Opening a tile selects that camera on the Live page.
export function CamerasPage() {
  const [tick, setTick] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => setTick((n) => n + 1), REFRESH_MS);
    return () => clearInterval(timer);
  }, []);
  return html`
    <section aria-labelledby="cameras-title">
      <h2 id="cameras-title">Cameras</h2>
      <div class="camera-grid">
        ${cameras.value.map((c) => html`
          <article class="card camera-tile" key=${c.id} data-camera=${c.id}>
            <img src=${pageUrl(cameraPath(c.id, `/snapshot.jpg?t=${tick}`))} alt=${`Latest picture from ${c.name}`} loading="lazy" />
            <div class="row">
              <strong>${c.name}</strong>
              <${Badge} tone=${toneForPtz(c.status)}>${PTZ_LABEL[c.status] || c.status || "Unknown"}</${Badge}>
            </div>
            <a class="button" href=${`#/live?cam=${encodeURIComponent(c.id)}`}
              onClick=${() => selectCamera(c.id)}
              aria-current=${c.id === cam.value ? "true" : null}>Open</a>
          </article>`)}
      </div>
    </section>`;
}
