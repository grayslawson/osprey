#!/usr/bin/env python3
"""Generate crisp, compact product demo videos and posters for the Osprey GitHub Pages site.

Outputs:
  site/assets/demo-console.mp4
  site/assets/demo-console.webm
  site/assets/demo-console-poster.png
  site/assets/demo-survey-privacy.mp4
  site/assets/demo-survey-privacy.webm
  site/assets/demo-survey-privacy-poster.png

Requires Pillow (PIL) and ffmpeg on PATH.
"""
from __future__ import annotations

import math
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "site" / "assets"

W, H = 1280, 720
FPS = 30
DURATION_SEC = 10
FRAMES = FPS * DURATION_SEC

# Instrument palette matching site/styles.css
BG = (9, 13, 22)
PANEL = (15, 23, 42)
PANEL_ALT = (19, 29, 51)
LINE = (44, 58, 82)
FG = (238, 242, 247)
MUTED = (148, 163, 184)
DIM = (100, 116, 139)
SKY = (56, 189, 248)
EMERALD = (52, 211, 153)
AMBER = (245, 158, 11)
VIOLET = (167, 139, 250)
ROSE = (251, 113, 133)


def load_font(size: int, bold: bool = False, mono: bool = False) -> Any:
    candidates: list[str] = []
    if mono:
        candidates = [
            "C:/Windows/Fonts/consolab.ttf" if bold else "C:/Windows/Fonts/consola.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        ]
    else:
        candidates = [
            "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


FONT_TITLE = load_font(17, bold=True)
FONT_SM = load_font(13, bold=False)
FONT_SM_B = load_font(13, bold=True)
FONT_XS = load_font(11, bold=True)
FONT_MONO = load_font(12, mono=True)
FONT_MONO_B = load_font(13, bold=True, mono=True)
FONT_MONO_LG = load_font(20, bold=True, mono=True)


def ease_in_out(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def draw_rounded(
    draw: ImageDraw.ImageDraw,
    box: tuple[float, float, float, float],
    radius: int,
    fill: tuple[int, ...] | None = None,
    outline: tuple[int, ...] | None = None,
    width: int = 1,
) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def build_scene_canvas() -> Image.Image:
    """Create a wide stylized dusk architectural driveway/porch scene for smooth PTZ pan/zoom."""
    sw, sh = 2000, 960
    img = Image.new("RGB", (sw, sh), (13, 21, 36))
    d = ImageDraw.Draw(img)

    # Sky gradient bands
    for y in range(0, 420, 4):
        k = y / 420.0
        col = (
            int(lerp(11, 28, k)),
            int(lerp(18, 46, k)),
            int(lerp(36, 72, k)),
        )
        d.rectangle([0, y, sw, y + 4], fill=col)

    # Distant horizon hills & tree line
    hill_pts = [(0, 420), (180, 360), (420, 385), (690, 330), (960, 365),
                (1280, 315), (1560, 355), (1820, 330), (2000, 370), (2000, 480), (0, 480)]
    d.polygon(hill_pts, fill=(17, 30, 46))

    # Foliage clusters along left & right edges
    for cx, cy, r in [(140, 410, 88), (240, 390, 74), (330, 420, 62),
                      (1620, 395, 92), (1730, 375, 80), (1860, 410, 95)]:
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(19, 44, 42))
        d.ellipse([cx - r * 0.65, cy - r * 0.72, cx + r * 0.5, cy + r * 0.3], fill=(24, 58, 52))

    # Street & sidewalk foreground
    d.rectangle([0, 420, sw, sh], fill=(22, 31, 46))
    d.polygon([(0, 675), (2000, 675), (2000, 960), (0, 960)], fill=(18, 24, 34))
    d.rectangle([0, 650, sw, 680], fill=(42, 54, 72))
    # Subtle lane dashes
    for x in range(80, sw, 140):
        d.rectangle([x, 808, x + 64, 816], fill=(64, 78, 98))

    # Driveway trapezoid
    d.polygon([(720, 650), (1180, 650), (1320, 960), (540, 960)], fill=(30, 41, 59))
    d.line([(720, 650), (540, 960)], fill=(58, 76, 102), width=3)
    d.line([(1180, 650), (1320, 960)], fill=(58, 76, 102), width=3)

    # Lawn patches
    d.polygon([(0, 460), (720, 650), (540, 960), (0, 960)], fill=(18, 40, 44))
    d.polygon([(1180, 650), (2000, 460), (2000, 650), (1180, 650)], fill=(20, 44, 46))

    # House exterior facade & porch
    d.rectangle([420, 220, 1420, 560], fill=(32, 43, 62), outline=(56, 73, 99), width=2)
    # Roof gable
    d.polygon([(380, 230), (920, 105), (1460, 230)], fill=(22, 29, 43), outline=(58, 74, 98), width=2)
    # Siding subtle lines
    for y in range(250, 550, 28):
        d.line([(422, y), (1418, y)], fill=(38, 50, 72), width=1)

    # Garage door (Driveway anchor)
    d.rectangle([760, 355, 1140, 560], fill=(24, 33, 49), outline=(74, 93, 120), width=3)
    for y in range(385, 555, 34):
        d.line([(764, y), (1136, y)], fill=(45, 59, 80), width=2)
    # Warm garage sconce glows
    for lx in (732, 1168):
        for r, alpha_mix in [(46, 0.14), (26, 0.25), (10, 0.9)]:
            c = (
                int(lerp(32, 255, alpha_mix)),
                int(lerp(43, 206, alpha_mix)),
                int(lerp(62, 122, alpha_mix)),
            )
            d.ellipse([lx - r, 378 - r, lx + r, 378 + r], fill=c)

    # Front porch & door
    d.rectangle([1200, 360, 1390, 560], fill=(26, 36, 52), outline=(66, 82, 108), width=2)
    d.rectangle([1248, 395, 1322, 558], fill=(42, 62, 86), outline=(100, 130, 165), width=2)
    d.rectangle([1262, 412, 1308, 466], fill=(246, 198, 108))  # Lit door glass
    # Porch steps
    d.rectangle([1195, 558, 1395, 582], fill=(51, 65, 85))
    d.rectangle([1205, 582, 1385, 650], fill=(43, 55, 74))

    # Left windows (good target for privacy masking in demo)
    for wx in (495, 610):
        d.rectangle([wx, 315, wx + 84, 412], fill=(21, 32, 48), outline=(92, 114, 145), width=2)
        d.rectangle([wx + 8, 323, wx + 76, 404], fill=(238, 188, 96))
        d.line([(wx + 42, 323), (wx + 42, 404)], fill=(32, 43, 62), width=3)
        d.line([(wx + 8, 364), (wx + 76, 364)], fill=(32, 43, 62), width=3)

    # Walkway stone path from porch to street
    d.polygon([(1235, 650), (1345, 650), (1440, 815), (1290, 815)], fill=(45, 56, 74))

    # Fence line right
    for fx in range(1430, 1790, 26):
        d.rectangle([fx, 438, fx + 18, 565], fill=(38, 48, 66), outline=(56, 70, 92), width=1)
    d.rectangle([1420, 470, 1800, 480], fill=(52, 65, 88))
    d.rectangle([1420, 526, 1800, 536], fill=(52, 65, 88))

    # Parked subtle car silhouette near garage edge
    d.rounded_rectangle([830, 540, 1020, 625], radius=16, fill=(44, 58, 82), outline=(88, 108, 138), width=2)
    d.polygon([(855, 542), (890, 505), (972, 505), (1002, 542)], fill=(32, 44, 64))
    d.ellipse([852, 608, 892, 646], fill=(12, 16, 24), outline=(72, 85, 108), width=2)
    d.ellipse([962, 608, 1002, 646], fill=(12, 16, 24), outline=(72, 85, 108), width=2)

    return img


def render_console_frame(scene: Image.Image, idx: int) -> Image.Image:
    t = idx / float(FRAMES)
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    # Timeline phases
    # 0.00 - 0.22: Sentry Patrol sweeping Driveway -> Porch
    # 0.22 - 0.62: Frigate Autotracking locking onto moving person
    # 0.62 - 0.85: Operator Hold (click-to-center + zoom in)
    # 0.85 - 1.00: Returning to Home preset
    person_x = lerp(640, 1330, t)
    person_y = 638 + math.sin(t * math.pi * 12) * 3.0

    if t < 0.22:
        phase = "SENTRY"
        pill_text = "IN USE · SENTRY PATROL"
        pill_col = VIOLET
        pan_norm = lerp(-0.32, 0.05, ease_in_out(t / 0.22))
        tilt_norm = lerp(-0.08, 0.02, ease_in_out(t / 0.22))
        zoom = 1.05
        preset = "Driveway"
        rtt = 18 + 3 * math.sin(idx * 0.4)
    elif t < 0.62:
        phase = "FRIGATE"
        pill_text = "FRIGATE AUTOTRACKING"
        pill_col = AMBER
        k = (t - 0.22) / 0.40
        target_pan = (person_x - 1000.0) / 560.0
        pan_norm = lerp(0.05, target_pan, ease_in_out(min(1.0, k * 2.2)))
        tilt_norm = lerp(0.02, -0.05, ease_in_out(k))
        zoom = lerp(1.05, 1.85, ease_in_out(min(1.0, k * 1.4)))
        preset = "Tracking"
        rtt = 14 + 4 * math.sin(idx * 0.65)
    elif t < 0.85:
        phase = "HOLD"
        pill_text = "OPERATOR HOLD · 27s"
        pill_col = ROSE
        k = (t - 0.62) / 0.23
        pan_norm = lerp(0.45, 0.56, ease_in_out(k))
        tilt_norm = lerp(-0.05, 0.06, ease_in_out(k))
        zoom = lerp(1.85, 2.35, ease_in_out(min(1.0, k * 1.6)))
        preset = "Front Door"
        rtt = 12 + 2 * math.cos(idx * 0.5)
    else:
        phase = "FREE"
        pill_text = "CAMERA FREE · HOME"
        pill_col = EMERALD
        k = (t - 0.85) / 0.15
        pan_norm = lerp(0.56, -0.05, ease_in_out(k))
        tilt_norm = lerp(0.06, -0.02, ease_in_out(k))
        zoom = lerp(2.35, 1.08, ease_in_out(k))
        preset = "Home"
        rtt = 15 + 2 * math.sin(idx * 0.3)

    # Window chrome / outer double-bezel shell
    draw_rounded(d, (20, 18, W - 20, H - 18), 22, fill=(11, 16, 28), outline=LINE, width=1)
    # Top header bar
    draw_rounded(d, (28, 26, W - 28, 82), 14, fill=PANEL, outline=LINE, width=1)

    # Brand dot & title
    d.ellipse([48, 46, 62, 60], fill=EMERALD)
    d.text((74, 39), "Osprey Console", font=FONT_TITLE, fill=FG)
    d.text((216, 44), "driveway-ptz  ·  G5 PTZ (0xa59b)", font=FONT_MONO, fill=MUTED)

    # Live Lease Pill
    px1, py1, px2, py2 = 588, 37, 830, 71
    pill_bg = (pill_col[0] // 6 + 10, pill_col[1] // 6 + 12, pill_col[2] // 6 + 20)
    draw_rounded(d, (px1, py1, px2, py2), 17, fill=pill_bg, outline=pill_col, width=1)
    pulse_r = 4 + (1 if (idx // 8) % 2 == 0 else 0)
    d.ellipse([px1 + 16 - pulse_r, 54 - pulse_r, px1 + 16 + pulse_r, 54 + pulse_r], fill=pill_col)
    d.text((px1 + 29, 46), pill_text, font=FONT_XS, fill=pill_col)

    # Codec badges right side
    draw_rounded(d, (852, 39, 982, 69), 15, fill=PANEL_ALT, outline=LINE)
    d.text((866, 47), "WEBCODECS H.264", font=FONT_XS, fill=SKY)
    draw_rounded(d, (992, 39, 1114, 69), 15, fill=PANEL_ALT, outline=LINE)
    d.text((1008, 47), "RTSP 2688x1512", font=FONT_XS, fill=EMERALD)
    draw_rounded(d, (1124, 39, 1234, 69), 15, fill=PANEL_ALT, outline=LINE)
    d.text((1140, 47), "ONVIF :8000", font=FONT_XS, fill=MUTED)

    # Main viewport region
    vx, vy, vw, vh = 32, 98, 916, 515
    draw_rounded(d, (vx - 2, vy - 2, vx + vw + 2, vy + vh + 2), 16, fill=(5, 8, 14), outline=LINE)

    # Crop from wide scene according to pan/tilt/zoom
    crop_w = int(scene.width / (zoom * 1.15))
    crop_h = int(crop_w * vh / vw)
    cx = int(1000 + pan_norm * 540)
    cy = int(495 - tilt_norm * 220)
    cx = max(crop_w // 2, min(scene.width - crop_w // 2, cx))
    cy = max(crop_h // 2, min(scene.height - crop_h // 2, cy))
    frame_crop = scene.crop((cx - crop_w // 2, cy - crop_h // 2, cx + crop_w // 2, cy + crop_h // 2))
    frame_crop = frame_crop.resize((vw, vh), Image.Resampling.BILINEAR)

    # Draw moving person directly onto cropped viewport
    sx = (person_x - (cx - crop_w // 2)) * vw / crop_w
    sy = (person_y - (cy - crop_h // 2)) * vh / crop_h
    fd = ImageDraw.Draw(frame_crop)

    if -60 < sx < vw + 60:
        scale = zoom * 0.92
        ph = 76 * scale
        pw = 24 * scale
        # Shadow
        fd.ellipse([sx - pw * 0.9, sy - 4, sx + pw * 0.9, sy + 7], fill=(8, 12, 20))
        # Legs animated stride
        stride = math.sin(idx * 0.35) * 9 * scale
        fd.line([(sx - 4 * scale, sy - ph * 0.38), (sx - stride, sy)], fill=(203, 213, 225), width=max(2, int(5 * scale)))
        fd.line([(sx + 4 * scale, sy - ph * 0.38), (sx + stride, sy)], fill=(148, 163, 184), width=max(2, int(5 * scale)))
        # Torso jacket
        fd.rounded_rectangle(
            [sx - pw * 0.48, sy - ph * 0.80, sx + pw * 0.48, sy - ph * 0.36],
            radius=max(3, int(6 * scale)),
            fill=(56, 189, 248) if phase != "HOLD" else (186, 230, 253),
        )
        # Head
        hr = 9 * scale
        fd.ellipse([sx - hr, sy - ph - hr * 0.1, sx + hr, sy - ph + hr * 1.9], fill=(226, 232, 240))

        # Detection bounding box when tracking
        if phase in ("FRIGATE", "HOLD"):
            bcol = AMBER if phase == "FRIGATE" else SKY
            bx1, by1 = sx - pw * 0.85, sy - ph * 1.15
            bx2, by2 = sx + pw * 0.85, sy + 10
            fd.rectangle([bx1, by1, bx2, by2], outline=bcol, width=2)
            label = "person 0.94" if phase == "FRIGATE" else "locked · manual"
            fd.rectangle([bx1, by1 - 20, bx1 + 106, by1], fill=bcol)
            fd.text((bx1 + 6, by1 - 17), label, font=FONT_XS, fill=(9, 13, 22))

    # Subtle optical crosshair in center
    ocx, ocy = vw // 2, vh // 2
    ret_col = AMBER if phase == "FRIGATE" else (ROSE if phase == "HOLD" else SKY)
    fd.line([(ocx - 28, ocy), (ocx - 10, ocy)], fill=ret_col, width=2)
    fd.line([(ocx + 10, ocy), (ocx + 28, ocy)], fill=ret_col, width=2)
    fd.line([(ocx, ocy - 28), (ocx, ocy - 10)], fill=ret_col, width=2)
    fd.line([(ocx, ocy + 10), (ocx, ocy + 28)], fill=ret_col, width=2)
    fd.ellipse([ocx - 5, ocy - 5, ocx + 5, ocy + 5], outline=ret_col, width=1)

    # Top-left OSD inside video
    draw_rounded(fd, (14, 14, 248, 44), 8, fill=(9, 13, 22), outline=(52, 68, 92))
    fd.ellipse([26, 25, 34, 33], fill=EMERALD)
    fd.text((42, 21), f"LIVE · 30 fps · {zoom:.2f}x", font=FONT_MONO_B, fill=FG)

    # Click-to-center ripple during HOLD transition
    if 0.62 <= t < 0.72:
        rk = (t - 0.62) / 0.10
        rr = 8 + rk * 42
        fd.ellipse([ocx + 65 - rr, ocy - 22 - rr, ocx + 65 + rr, ocy - 22 + rr], outline=SKY, width=2)
        fd.text((ocx + 80, ocy - 44), "Click-to-center", font=FONT_XS, fill=SKY)

    img.paste(frame_crop, (vx, vy))

    # Right sidebar inspector
    sx0, sy0, sx1 = 964, 98, W - 32
    draw_rounded(d, (sx0, sy0, sx1, 613), 16, fill=PANEL, outline=LINE)

    d.text((sx0 + 20, sy0 + 18), "PTZ TELEMETRY", font=FONT_XS, fill=DIM)
    pan_deg = pan_norm * 175.0
    tilt_deg = tilt_norm * 50.0
    d.text((sx0 + 20, sy0 + 40), f"PAN  {pan_deg:+06.1f}°", font=FONT_MONO_LG, fill=FG)
    d.text((sx0 + 20, sy0 + 70), f"TILT {tilt_deg:+06.1f}°", font=FONT_MONO_LG, fill=FG)
    d.text((sx0 + 20, sy0 + 100), f"ZOOM   {zoom:0.2f}×", font=FONT_MONO_LG, fill=SKY)

    d.line([(sx0 + 18, sy0 + 136), (sx1 - 18, sy0 + 136)], fill=LINE)
    d.text((sx0 + 20, sy0 + 148), "PRESETS", font=FONT_XS, fill=DIM)

    presets = ["Home", "Driveway", "Front Door", "Gate", "Night View"]
    py_cur = sy0 + 170
    for name in presets:
        active = (name == preset) or (phase == "FRIGATE" and name == "Driveway")
        fill = (20, 48, 72) if active else PANEL_ALT
        outline = SKY if active else LINE
        draw_rounded(d, (sx0 + 18, py_cur, sx1 - 18, py_cur + 34), 9, fill=fill, outline=outline)
        d.text((sx0 + 32, py_cur + 10), name, font=FONT_SM_B if active else FONT_SM, fill=FG if active else MUTED)
        if active:
            d.ellipse([sx1 - 40, py_cur + 13, sx1 - 32, py_cur + 21], fill=SKY)
        py_cur += 42

    d.line([(sx0 + 18, py_cur + 6), (sx1 - 18, py_cur + 6)], fill=LINE)
    d.text((sx0 + 20, py_cur + 18), "ARBITRATION LOG", font=FONT_XS, fill=DIM)

    log_lines = [
        ("00:01", "sentry: move → Driveway", VIOLET),
        ("00:02", "onvif: frigate auth OK", EMERALD),
        ("00:03", "frigate: preempt patrol", AMBER),
        ("00:05", "ptz1: track delta +12°", AMBER),
        ("00:07", "console: manual hold 30s", ROSE),
        ("00:09", "lease: free → return home", EMERALD),
    ]
    visible = 2 + int(t * 4.9)
    ly = py_cur + 40
    for _ts, msg, col in log_lines[:visible]:
        d.ellipse([sx0 + 20, ly + 4, sx0 + 26, ly + 10], fill=col)
        d.text((sx0 + 32, ly), msg, font=FONT_MONO, fill=MUTED)
        ly += 21

    # Bottom telemetry strip with sparkline
    draw_rounded(d, (32, 628, W - 32, H - 30), 14, fill=PANEL, outline=LINE)
    bitrate = 3850 + 320 * math.sin(idx * 0.25) + (480 if phase == "FRIGATE" else 0)
    d.text((52, 646), "BITRATE", font=FONT_XS, fill=DIM)
    d.text((52, 662), f"{int(bitrate):,} kbps", font=FONT_MONO_B, fill=EMERALD)

    d.text((210, 646), "PTZ RTT", font=FONT_XS, fill=DIM)
    d.text((210, 662), f"{rtt:.0f} ms", font=FONT_MONO_B, fill=SKY)

    d.text((340, 646), "LEASE", font=FONT_XS, fill=DIM)
    d.text((340, 662), phase, font=FONT_MONO_B, fill=pill_col)

    d.text((480, 646), "ACTIVE PRESET", font=FONT_XS, fill=DIM)
    d.text((480, 662), preset, font=FONT_MONO_B, fill=FG)

    # Animated sparkline chart right side of strip
    sp_x1, sp_y1, sp_x2, sp_y2 = 660, 640, W - 52, H - 40
    pts: list[tuple[float, float]] = []
    for k in range(44):
        phase_x = idx * 0.16 + k * 0.28
        val = 0.5 + 0.24 * math.sin(phase_x) + 0.12 * math.cos(phase_x * 1.9)
        px = lerp(sp_x1, sp_x2, k / 43.0)
        py = lerp(sp_y2 - 4, sp_y1 + 4, val)
        pts.append((px, py))
    d.line(pts, fill=SKY, width=2)
    lx, ly_pt = pts[-1]
    d.ellipse([lx - 4, ly_pt - 4, lx + 4, ly_pt + 4], fill=EMERALD)

    return img


def render_survey_privacy_frame(idx: int) -> Image.Image:
    t = idx / float(FRAMES)
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    draw_rounded(d, (20, 18, W - 20, H - 18), 22, fill=(11, 16, 28), outline=LINE)
    draw_rounded(d, (28, 26, W - 28, 82), 14, fill=PANEL, outline=LINE)
    d.ellipse([48, 46, 62, 60], fill=VIOLET)
    d.text((74, 39), "Osprey Survey & Privacy Zones", font=FONT_TITLE, fill=FG)
    d.text((342, 44), "350° × 100° equirectangular stitch · raptor-vision 16 classes", font=FONT_MONO, fill=MUTED)

    if t < 0.35:
        badge, bcol = "1 · SWEEP & STITCH (6×4)", SKY
    elif t < 0.60:
        badge, bcol = "2 · REGION LABELLING", VIOLET
    elif t < 0.80:
        badge, bcol = "3 · PRESETS & PATROL ROUTE", AMBER
    else:
        badge, bcol = "4 · PRIVACY ZONE MASKING", ROSE

    draw_rounded(d, (960, 38, W - 44, 70), 16, fill=(bcol[0] // 6 + 10, bcol[1] // 6 + 12, bcol[2] // 6 + 20), outline=bcol)
    d.text((978, 47), badge, font=FONT_XS, fill=bcol)

    # Panorama container
    px, py, pw, ph = 34, 98, W - 68, 360
    draw_rounded(d, (px, py, px + pw, py + ph), 16, fill=(13, 19, 32), outline=LINE)

    # Build stitched panorama stylized art
    pano = Image.new("RGB", (pw - 8, ph - 8), (15, 23, 38))
    pd = ImageDraw.Draw(pano)
    mw, mh = pano.size

    # Sky + ground base
    for y in range(0, mh // 2, 4):
        k = y / (mh / 2)
        pd.rectangle([0, y, mw, y + 4], fill=(int(lerp(13, 28, k)), int(lerp(22, 46, k)), int(lerp(42, 72, k))))
    pd.rectangle([0, mh // 2, mw, mh], fill=(20, 30, 44))
    # Panorama landmarks: foliage left, house+windows+garage+porch center, driveway, street, fence right
    pd.ellipse([30, 95, 195, 235], fill=(20, 50, 46))
    pd.rectangle([240, 88, 720, 222], fill=(32, 44, 62), outline=(60, 78, 105), width=2)
    pd.polygon([(220, 92), (480, 36), (740, 92)], fill=(22, 30, 44))
    # Neighbour window (privacy zone target!)
    pd.rectangle([278, 128, 344, 178], fill=(240, 192, 102), outline=(90, 114, 145), width=2)
    # Garage door (Driveway)
    pd.rectangle([420, 134, 575, 222], fill=(24, 34, 48), outline=(78, 98, 128), width=2)
    # Porch + door
    pd.rectangle([615, 142, 668, 222], fill=(42, 64, 90), outline=(110, 140, 175), width=2)
    pd.rectangle([626, 152, 657, 182], fill=(248, 204, 116))
    # Driveway polygon
    pd.polygon([(405, 222), (590, 222), (650, 352), (320, 352)], fill=(30, 41, 58))
    # Street strip
    pd.rectangle([0, 300, mw, 352], fill=(18, 25, 36))
    # Right fence + foliage + glare blob
    for fx in range(745, 980, 22):
        pd.rectangle([fx, 165, fx + 15, 235], fill=(38, 49, 68))
    pd.ellipse([1010, 85, 1190, 235], fill=(19, 48, 45))
    # Subtle IR wall bounce glare zone far right
    for r, m in [(52, 0.25), (32, 0.50), (16, 0.85)]:
        pd.ellipse([935 - r, 135 - r, 935 + r, 135 + r], fill=(int(lerp(30, 245, m)), int(lerp(40, 230, m)), int(lerp(60, 205, m))))

    # Subtle 6x4 cell grid overlay
    sweep_progress = ease_in_out(min(1.0, t / 0.35))
    cells_lit = int(sweep_progress * 24 + 0.999)
    cw, ch = mw / 6.0, mh / 4.0
    for row in range(4):
        cols = range(6) if row % 2 == 0 else range(5, -1, -1)
        for col_idx, col in enumerate(cols):
            cell_num = row * 6 + col_idx
            x0, y0 = col * cw, row * ch
            if cell_num >= cells_lit:
                pd.rectangle([x0, y0, x0 + cw, y0 + ch], fill=(10, 14, 24))
            pd.rectangle([x0, y0, x0 + cw, y0 + ch], outline=(48, 66, 94), width=1)

    # Region labels fade in after sweep
    if t >= 0.34:
        lk = ease_in_out((t - 0.34) / 0.14)
        regions = [
            ((24, 96, 198, 236), "foliage  0.12", EMERALD),
            ((404, 132, 608, 344), "driveway  0.80", SKY),
            ((608, 138, 682, 238), "door  1.00", AMBER),
            ((742, 162, 976, 238), "fence_line  0.45", VIOLET),
            ((896, 96, 978, 176), "glare_source", ROSE),
            ((120, 294, 1080, 346), "street  0.50", (125, 211, 252)),
        ]
        for (rx1, ry1, rx2, ry2), label, col in regions:
            if lk > 0.2:
                pd.rectangle([rx1, ry1, rx2, ry2], outline=col, width=2)
                lw = len(label) * 7 + 16
                pd.rounded_rectangle([rx1 + 4, ry1 + 4, rx1 + 4 + lw, ry1 + 24], radius=5, fill=(9, 13, 22), outline=col)
                pd.text((rx1 + 11, ry1 + 8), label, font=FONT_XS, fill=col)

    # Preset proposal pins & patrol route
    if t >= 0.56:
        pk = ease_in_out((t - 0.56) / 0.18)
        pins = [
            (158, 206, "1 · Yard", EMERALD, -44, -36),
            (496, 250, "2 · Driveway", SKY, -44, -36),
            (642, 162, "3 · Front Door", AMBER, -52, -40),
            (858, 224, "4 · Gate", VIOLET, -36, 18),
        ]
        shown = max(1, int(pk * len(pins) + 0.4))
        pts = [(px_i, py_i) for px_i, py_i, _, _, _, _ in pins[:shown]]
        if len(pts) >= 2:
            pd.line(pts, fill=AMBER, width=3)
        for pin_x, pin_y, pname, pcol, lx_off, ly_off in pins[:shown]:
            pd.ellipse([pin_x - 10, pin_y - 10, pin_x + 10, pin_y + 10], fill=pcol, outline=(9, 13, 22), width=2)
            lw = len(pname) * 7 + 16
            pd.rounded_rectangle([pin_x + lx_off, pin_y + ly_off, pin_x + lx_off + lw, pin_y + ly_off + 22], radius=6, fill=(9, 13, 22), outline=pcol)
            pd.text((pin_x + lx_off + 8, pin_y + ly_off + 5), pname, font=FONT_XS, fill=FG)

    # Privacy zone dragging onto left neighbour window
    if t >= 0.78:
        zk = ease_in_out((t - 0.78) / 0.14)
        zx1, zy1 = 270, 120
        zx2 = lerp(290, 354, zk)
        zy2 = lerp(136, 186, zk)
        pd.rectangle([zx1, zy1, zx2, zy2], fill=(6, 8, 13), outline=ROSE, width=2)
        if zk > 0.65:
            pd.text((zx1 + 10, zy1 + 24), "MASKED", font=FONT_XS, fill=ROSE)
        pd.rounded_rectangle([244, 88, 392, 114], radius=6, fill=(40, 14, 22), outline=ROSE)
        pd.text((254, 94), "Privacy Zone · Local", font=FONT_XS, fill=ROSE)

    img.paste(pano, (px + 4, py + 4))

    # Bottom 3 summary cards (Double-bezel inspired)
    card_y1, card_y2 = 474, H - 34
    cw_card = (W - 68 - 32) // 3
    cards = [
        (
            "SEAM & COVERAGE",
            SKY,
            f"{cells_lit} / 24 cells stitched",
            "Equirectangular 450° × 152° · Mean seam 0.94",
            "Snake order yields instantly to Frigate.",
        ),
        (
            "PROPOSED PATROL ROUTE",
            AMBER,
            "4 stops · 140s cycle" if t >= 0.56 else "Scoring regions…",
            "Door (45s) → Driveway (40s) → Gate (30s) → Yard (25s)",
            "Night variant proposed for IR glare (−64%).",
        ),
        (
            "PRIVACY & FRIGATE SYNC",
            ROSE,
            "1 zone masked · Offer ready" if t >= 0.78 else "Await privacy draw…",
            "Blacked out in Console, Snapshots & Assist.",
            "Optional Frigate mask offer, always approval-only.",
        ),
    ]
    for i, (eyebrow, col, headline, line1, line2) in enumerate(cards):
        cx1 = 34 + i * (cw_card + 16)
        cx2 = cx1 + cw_card
        draw_rounded(d, (cx1, card_y1, cx2, card_y2), 16, fill=PANEL, outline=LINE)
        d.rounded_rectangle([cx1 + 18, card_y1 + 18, cx1 + 26, card_y1 + 32], radius=3, fill=col)
        d.text((cx1 + 36, card_y1 + 19), eyebrow, font=FONT_XS, fill=col)
        d.text((cx1 + 20, card_y1 + 52), headline, font=FONT_TITLE, fill=FG)
        d.text((cx1 + 20, card_y1 + 88), line1, font=FONT_SM, fill=MUTED)
        d.text((cx1 + 20, card_y1 + 114), line2, font=FONT_SM, fill=DIM)

        # Mini progress bar inside each card
        prog = min(1.0, max(0.05, (t - i * 0.25) / 0.35))
        draw_rounded(d, (cx1 + 20, card_y2 - 28, cx2 - 20, card_y2 - 18), 5, fill=(22, 32, 50))
        bw = max(12, int((cx2 - cx1 - 40) * prog))
        draw_rounded(d, (cx1 + 20, card_y2 - 28, cx1 + 20 + bw, card_y2 - 18), 5, fill=col)

    return img


def encode_stream(name: str, frame_fn: Any, poster_idx: int) -> None:
    mp4_path = OUT_DIR / f"{name}.mp4"
    webm_path = OUT_DIR / f"{name}.webm"
    poster_path = OUT_DIR / f"{name}-poster.png"

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg not found on PATH")

    # Pipe raw RGB frames straight to ffmpeg for H.264 MP4 (faststart, yuv420p)
    mp4_cmd = [
        ffmpeg, "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{W}x{H}", "-r", str(FPS),
        "-i", "-",
        "-c:v", "libx264", "-preset", "medium", "-crf", "26",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-an", str(mp4_path),
    ]
    proc = subprocess.Popen(mp4_cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    for i in range(FRAMES):
        im = frame_fn(i)
        if i == poster_idx:
            im.save(poster_path, optimize=True)
        proc.stdin.write(im.tobytes())
    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        raise SystemExit(f"ffmpeg MP4 encode failed for {name} (exit {rc})")

    # Transcode compact VP9 WebM directly from the finished MP4
    webm_cmd = [
        ffmpeg, "-y", "-loglevel", "error",
        "-i", str(mp4_path),
        "-c:v", "libvpx-vp9", "-crf", "36", "-b:v", "0",
        "-deadline", "good", "-cpu-used", "3",
        "-row-mt", "1", "-an",
        str(webm_path),
    ]
    subprocess.run(webm_cmd, check=True)

    print(
        f"{name}: "
        f"mp4={mp4_path.stat().st_size // 1024}KB  "
        f"webm={webm_path.stat().st_size // 1024}KB  "
        f"poster={poster_path.stat().st_size // 1024}KB"
    )


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    scene = build_scene_canvas()
    print("Rendering demo-console (1280x720 @ 30fps, 10s)...")
    encode_stream("demo-console", lambda i: render_console_frame(scene, i), poster_idx=135)
    print("Rendering demo-survey-privacy (1280x720 @ 30fps, 10s)...")
    encode_stream("demo-survey-privacy", render_survey_privacy_frame, poster_idx=265)
    return 0


if __name__ == "__main__":
    sys.exit(main())
