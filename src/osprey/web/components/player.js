import { useEffect, useRef } from "preact/hooks";
import { html } from "./html.js";

const MAX_RECONNECTS = 3;
const BASE_BACKOFF_MS = 500;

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
    let socket = null;
    let retryTimer = 0;
    let attempts = 0;
    let done = false;
    const target = new URL(url, window.location.href);
    target.protocol = target.protocol === "https:" ? "wss:" : "ws:";

    const closeDecoder = () => {
      if (decoder && decoder.state !== "closed") {
        try { decoder.close(); } catch (err) { /* already closing */ }
      }
      decoder = null;
    };

    const fail = () => {
      if (done) return;
      done = true;
      clearTimeout(retryTimer);
      retryTimer = 0;
      closeDecoder();
      onFail();
    };

    const scheduleReconnect = () => {
      if (done) return;
      closeDecoder();
      if (attempts >= MAX_RECONNECTS) {
        fail();
        return;
      }
      const delay = BASE_BACKOFF_MS * (2 ** attempts);
      attempts += 1;
      retryTimer = setTimeout(connect, delay);
    };

    function connect() {
      if (done) return;
      let closed = false;
      const ws = new WebSocket(target.href);
      socket = ws;
      ws.binaryType = "arraybuffer";
      const onDrop = () => {
        if (closed || done || socket !== ws) return;
        closed = true;
        scheduleReconnect();
      };
      ws.onmessage = (event) => {
        if (done || socket !== ws) return;
        if (typeof event.data === "string") {
          let parsed;
          try {
            parsed = JSON.parse(event.data);
          } catch (err) {
            fail();
            return;
          }
          if (!parsed || typeof parsed.codec !== "string") {
            fail();
            return;
          }
          closeDecoder();
          try {
            decoder = new VideoDecoder({
              output(frame) {
                const view = canvas.current;
                if (view) {
                  if (view.width !== frame.displayWidth) { view.width = frame.displayWidth; view.height = frame.displayHeight; }
                  const ctx = view.getContext("2d");
                  if (ctx) ctx.drawImage(frame, 0, 0);
                }
                frame.close();
              },
              error: fail,
            });
            decoder.configure({ codec: parsed.codec, optimizeForLatency: true, avc: { format: "annexb" } });
          } catch (err) {
            fail();
          }
          return;
        }
        if (!decoder || decoder.state !== "configured") return;
        if (!(event.data instanceof ArrayBuffer) || event.data.byteLength < 9) return;
        attempts = 0;
        const view = new DataView(event.data);
        const key = view.getUint8(0) === 1;
        if (!key && decoder.decodeQueueSize > 8) return; // behind: wait for the next keyframe
        try {
          decoder.decode(new EncodedVideoChunk({
            type: key ? "key" : "delta", timestamp: Number(view.getBigUint64(1)), data: event.data.slice(9),
          }));
        } catch (err) {
          fail();
        }
      };
      ws.onerror = onDrop;
      ws.onclose = onDrop;
    }

    connect();
    return () => {
      done = true;
      clearTimeout(retryTimer);
      retryTimer = 0;
      if (socket) socket.close();
      socket = null;
      closeDecoder();
    };
  }, [url]);
  return html`<canvas class="video" ref=${canvas} role="img" aria-label=${`Live video from ${name}`}></canvas>`;
}
