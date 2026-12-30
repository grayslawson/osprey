import { useEffect, useRef } from "preact/hooks";
import { html } from "./html.js";

const MAX_RECONNECTS = 3;
const BASE_BACKOFF_MS = 500;
const STATS_MS = 1000;

// True when this browser can decode H.264 itself (WebCodecs) and the camera has such a track.
export function canDecode(tracks) {
  return typeof window.VideoDecoder === "function" && typeof window.EncodedVideoChunk === "function"
    && (tracks || []).some((track) => track.codec === "h264");
}

// Live video over a WebSocket, decoded here. Calls onFail when it cannot start or drops,
// so the page can fall back to the picture preview.
export function LiveCanvas({ url, name, onFail, onStats }) {
  const canvas = useRef(null);
  const onStatsRef = useRef(onStats);
  onStatsRef.current = onStats;
  useEffect(() => {
    let decoder = null;
    let socket = null;
    let retryTimer = 0;
    let attempts = 0;
    let done = false;
    let needKey = true;
    let ctx = null;
    let framesDecoded = 0;
    let bytesReceived = 0;
    let droppedFrames = 0;
    let lastFrames = 0;
    let lastBytes = 0;
    let lastReportAt = performance.now();
    const target = new URL(url, window.location.href);
    target.protocol = target.protocol === "https:" ? "wss:" : "ws:";

    const statsTimer = setInterval(() => {
      if (done) return;
      const now = performance.now();
      const cb = onStatsRef.current;
      if (typeof cb === "function") {
        const elapsedSec = Math.max(0.001, (now - lastReportAt) / 1000);
        const fps = (framesDecoded - lastFrames) / elapsedSec;
        const kbps = ((bytesReceived - lastBytes) * 8) / 1000 / elapsedSec;
        const queueSize = decoder && decoder.state === "configured" ? decoder.decodeQueueSize : 0;
        cb({ fps, kbps, queueSize, dropped: droppedFrames });
      }
      lastFrames = framesDecoded;
      lastBytes = bytesReceived;
      lastReportAt = now;
    }, STATS_MS);

    const closeSocket = () => {
      if (!socket) return;
      const ws = socket;
      socket = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      if (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN) {
        try { ws.close(); } catch (err) { /* already closing */ }
      }
    };

    const closeDecoder = () => {
      if (decoder && decoder.state !== "closed") {
        try { decoder.close(); } catch (err) { /* already closing */ }
      }
      decoder = null;
      needKey = true;
    };

    const fail = () => {
      if (done) return;
      done = true;
      clearInterval(statsTimer);
      clearTimeout(retryTimer);
      retryTimer = 0;
      closeSocket();
      closeDecoder();
      if (typeof onStatsRef.current === "function") onStatsRef.current(null);
      onFail();
    };

    const scheduleReconnect = () => {
      if (done) return;
      closeSocket();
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
                try {
                  framesDecoded += 1;
                  const view = canvas.current;
                  if (view) {
                    if (view.width !== frame.displayWidth || view.height !== frame.displayHeight) {
                      view.width = frame.displayWidth;
                      view.height = frame.displayHeight;
                    }
                    if (!ctx) ctx = view.getContext("2d");
                    if (ctx) ctx.drawImage(frame, 0, 0);
                  }
                } finally {
                  frame.close();
                }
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
        if (!(event.data instanceof ArrayBuffer) || event.data.byteLength <= 9) return;
        attempts = 0;
        bytesReceived += event.data.byteLength;
        const view = new DataView(event.data);
        const key = view.getUint8(0) === 1;
        if (needKey && !key) {
          droppedFrames += 1;
          return;
        }
        if (!key && decoder.decodeQueueSize > 8) {
          needKey = true; // behind: drop until the next keyframe so deltas stay coherent
          droppedFrames += 1;
          return;
        }
        needKey = false;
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
      clearInterval(statsTimer);
      clearTimeout(retryTimer);
      retryTimer = 0;
      closeSocket();
      closeDecoder();
    };
  }, [url]);
  return html`<canvas class="video" ref=${canvas} role="img" aria-label=${`Live video from ${name}`}></canvas>`;
}
