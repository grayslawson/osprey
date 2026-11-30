import { useEffect, useRef } from "preact/hooks";
import { html } from "./html.js";

// True when this browser can decode H.264 itself (WebCodecs) and the camera has such a track.
export function canDecode(tracks) {
  return typeof window.VideoDecoder === "function" && typeof window.EncodedVideoChunk === "function"
    && (tracks || []).some((track) => track.codec === "h264");
}

// Live video over a WebSocket, decoded here. Calls onFail when it cannot start or drops,
// so the page can fall back to the picture preview.
export function LiveCanvas({ url, name, onFail }) {
  const canvas = useRef(null);
  useEffect(() => {
    let decoder = null;
    let done = false;
    const target = new URL(url, window.location.href);
    target.protocol = target.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(target.href);
    socket.binaryType = "arraybuffer";
    const fail = () => { if (!done) { done = true; onFail(); } };
    socket.onmessage = (event) => {
      if (typeof event.data === "string") {
        decoder = new VideoDecoder({
          output(frame) {
            const view = canvas.current;
            if (view) {
              if (view.width !== frame.displayWidth) { view.width = frame.displayWidth; view.height = frame.displayHeight; }
              view.getContext("2d").drawImage(frame, 0, 0);
            }
            frame.close();
          },
          error: fail,
        });
        decoder.configure({ codec: JSON.parse(event.data).codec, optimizeForLatency: true, avc: { format: "annexb" } });
        return;
      }
      if (!decoder || decoder.state !== "configured") return;
      const view = new DataView(event.data);
      const key = view.getUint8(0) === 1;
      if (!key && decoder.decodeQueueSize > 8) return; // behind: wait for the next keyframe
      decoder.decode(new EncodedVideoChunk({
        type: key ? "key" : "delta", timestamp: Number(view.getBigUint64(1)), data: event.data.slice(9),
      }));
    };
    socket.onerror = fail;
    socket.onclose = fail;
    return () => {
      done = true;
      socket.close();
      if (decoder && decoder.state !== "closed") decoder.close();
    };
  }, [url]);
  return html`<canvas class="video" ref=${canvas} role="img" aria-label=${`Live video from ${name}`}></canvas>`;
}
