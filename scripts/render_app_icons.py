"""Render 4x-supersampled (384x384 -> 96x96 RGBA) HyperOS-grade circular app icons
for all 4 Xiaomi Smart Band 11 Vela QuickApps.
"""

from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

S = 384  # 4x supersampling canvas -> LANCZOS downsample to 96x96
OUT_SIZE = 96

TARGETS = {
    "health": [
        Path(r"C:\projects\gadgetbridge-mi-band\band-health-rpk\src\common\logo.png"),
        Path(r"C:\projects\miband11-personal-terminal\band-health-rpk\src\common\logo.png"),
    ],
    "workbench": [
        Path(r"C:\projects\gadgetbridge-mi-band\band-workbench-rpk\src\common\logo.png"),
        Path(r"C:\projects\miband11-personal-terminal\band-workbench-rpk\src\common\logo.png"),
    ],
    "focus": [
        Path(r"C:\projects\gadgetbridge-mi-band\band-focus-rpk\src\common\logo.png"),
        Path(r"C:\projects\miband11-personal-terminal\band-focus-rpk\src\common\logo.png"),
    ],
    "football": [
        Path(r"C:\projects\gadgetbridge-mi-band\band-football-rpk\src\common\logo.png"),
        Path(r"C:\projects\miband11-personal-terminal\band-football-rpk\src\common\logo.png"),
    ],
}


def make_gradient_circle(
    top_left: tuple[int, int, int],
    mid: tuple[int, int, int],
    bot_right: tuple[int, int, int],
    glow_col: tuple[int, int, int] = (255, 255, 255),
) -> Image.Image:
    """Create a 384x384 circular glass-badge icon base with rich 3-stop diagonal gradient + top specular."""
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    px = im.load()
    cx = cy = S / 2.0
    r_max = S * 0.475

    for y in range(S):
        for x in range(S):
            dx = x - cx
            dy = y - cy
            dist = math.hypot(dx, dy)
            if dist > r_max + 1.5:
                continue
            # Smooth anti-aliased circle edge
            alpha = 255 if dist <= r_max - 1.0 else max(0, min(255, int((r_max + 1.0 - dist) * 127.5)))
            # Diagonal gradient parameter t in [0, 1]
            t = max(0.0, min(1.0, (x * 0.55 + y * 0.85) / (S * 1.32)))
            if t < 0.5:
                u = t * 2.0
                r = top_left[0] * (1 - u) + mid[0] * u
                g = top_left[1] * (1 - u) + mid[1] * u
                b = top_left[2] * (1 - u) + mid[2] * u
            else:
                u = (t - 0.5) * 2.0
                r = mid[0] * (1 - u) + bot_right[0] * u
                g = mid[1] * (1 - u) + bot_right[1] * u
                b = mid[2] * (1 - u) + bot_right[2] * u

            # Subtle upper-left radial specular bloom
            gx = x - cx * 0.68
            gy = y - cy * 0.56
            gd = math.hypot(gx, gy) / (S * 0.52)
            bloom = max(0.0, 1.0 - gd * gd) * 0.22
            r = min(255, int(r * (1 - bloom) + glow_col[0] * bloom))
            g = min(255, int(g * (1 - bloom) + glow_col[1] * bloom))
            b = min(255, int(b * (1 - bloom) + glow_col[2] * bloom))
            px[x, y] = (r, g, b, alpha)

    # Crisp glass inner rim highlight
    rim = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim)
    pad = int(S * 0.032)
    rd.ellipse((pad, pad, S - pad, S - pad), outline=(255, 255, 255, 78), width=5)
    im.alpha_composite(rim)
    return im


def add_shadowed_layer(base: Image.Image, fg: Image.Image, dy: int = 8, blur: int = 10, opacity: int = 75) -> None:
    """Drop soft elevation shadow underneath a foreground white glyph layer."""
    alpha = fg.split()[3]
    sh = Image.new("RGBA", fg.size, (15, 23, 42, 0))
    sh_alpha = alpha.point(lambda a: int(a * opacity / 255))
    sh.putalpha(sh_alpha)
    sh = sh.filter(ImageFilter.GaussianBlur(blur))
    base.alpha_composite(sh, (0, dy))
    base.alpha_composite(fg)


def draw_thick_arc(
    im: Image.Image,
    cx: float,
    cy: float,
    radius: float,
    start_deg: float,
    end_deg: float,
    width: float,
    color: tuple[int, int, int, int],
) -> None:
    """Smooth rounded-cap arc via dense circles (far cleaner than PIL raw arc)."""
    d = ImageDraw.Draw(im)
    steps = max(24, int(abs(end_deg - start_deg) * 2))
    hw = width / 2.0
    for i in range(steps + 1):
        ang = math.radians(start_deg + (end_deg - start_deg) * (i / steps))
        px = cx + radius * math.cos(ang)
        py = cy + radius * math.sin(ang)
        d.ellipse((px - hw, py - hw, px + hw, py + hw), fill=color)


def draw_rounded_line(
    d: ImageDraw.ImageDraw,
    pts: list[tuple[float, float]],
    width: int,
    color: tuple[int, int, int, int],
) -> None:
    d.line(pts, fill=color, width=width, joint="curve")
    r = width / 2.0
    for x, y in pts:
        d.ellipse((x - r, y - r, x + r, y + r), fill=color)


def render_health_icon() -> Image.Image:
    """个人健康: Botanical Emerald-Teal glass badge + plump white heart + crisp ECG pulse wave."""
    base = make_gradient_circle((52, 211, 153), (16, 185, 129), (13, 118, 110))
    fg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(fg)

    # Smooth parametric heart polygon
    pts = []
    for i in range(180):
        t = (i / 180.0) * 2.0 * math.pi
        hx = 16.0 * (math.sin(t) ** 3)
        hy = -(13.0 * math.cos(t) - 5.0 * math.cos(2 * t) - 2.0 * math.cos(3 * t) - math.cos(4 * t))
        pts.append((S / 2.0 + hx * 6.5, S / 2.0 + 10 + hy * 6.5))
    d.polygon(pts, fill=(255, 255, 255, 248))

    # Carve/overlay crisp emerald ECG heartbeat pulse across the heart center
    ecg = [
        (S * 0.25, S * 0.52),
        (S * 0.37, S * 0.52),
        (S * 0.43, S * 0.38),
        (S * 0.50, S * 0.64),
        (S * 0.57, S * 0.45),
        (S * 0.63, S * 0.52),
        (S * 0.75, S * 0.52),
    ]
    draw_rounded_line(d, ecg, 16, (13, 148, 136, 255))

    # Subtle glowing water-drop badge at top-right inside heart halo
    add_shadowed_layer(base, fg, dy=10, blur=12, opacity=80)
    return base.resize((OUT_SIZE, OUT_SIZE), Image.LANCZOS)


def render_workbench_icon() -> Image.Image:
    """WorkBench: Cobalt-Indigo glass badge + crisp floating board with 4-point NOW star & task bars."""
    base = make_gradient_circle((56, 189, 248), (37, 99, 235), (55, 48, 163))
    fg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(fg)

    # Floating rounded board card
    d.rounded_rectangle((86, 86, 298, 298), radius=48, fill=(255, 255, 255, 245))

    # Top NOW highlight bar (vivid cobalt pill)
    d.rounded_rectangle((114, 118, 270, 174), radius=24, fill=(37, 99, 235, 255))
    # 4-point crisp white sparkle star inside NOW pill (left)
    scx, scy = 148.0, 146.0
    star = []
    for i in range(8):
        ang = math.radians(i * 45 - 90)
        rad = 18.0 if i % 2 == 0 else 7.0
        star.append((scx + rad * math.cos(ang), scy + rad * math.sin(ang)))
    d.polygon(star, fill=(255, 255, 255, 255))
    # White title line inside NOW pill
    d.rounded_rectangle((178, 138, 252, 154), radius=8, fill=(255, 255, 255, 235))

    # Row 2: completed emerald check + slate bar
    d.ellipse((118, 198, 152, 232), fill=(16, 185, 129, 255))
    draw_rounded_line(d, [(127, 215), (133, 222), (144, 208)], 7, (255, 255, 255, 255))
    d.rounded_rectangle((168, 207, 266, 223), radius=8, fill=(148, 163, 184, 230))

    # Row 3: pending amber dot + slate bar
    d.ellipse((118, 248, 152, 282), fill=(245, 158, 11, 255))
    d.rounded_rectangle((168, 257, 244, 273), radius=8, fill=(148, 163, 184, 185))

    add_shadowed_layer(base, fg, dy=10, blur=12, opacity=85)
    return base.resize((OUT_SIZE, OUT_SIZE), Image.LANCZOS)


def render_focus_icon() -> Image.Image:
    """专注起身: Coral-Rose to Sunset-Orange badge + 270-deg Pomodoro focus ring + bold white bolt/spark."""
    base = make_gradient_circle((251, 113, 133), (225, 29, 72), (234, 88, 12))
    fg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(fg)

    cx = cy = S / 2.0
    # Soft translucent full track ring
    draw_thick_arc(fg, cx, cy + 4, 108, 0, 360, 26, (255, 255, 255, 72))
    # Bold white active Pomodoro 275-deg progress arc
    draw_thick_arc(fg, cx, cy + 4, 108, -90, 185, 28, (255, 255, 255, 250))

    # Top stopwatch crown pill
    d.rounded_rectangle((cx - 28, 44, cx + 28, 66), radius=11, fill=(255, 255, 255, 245))

    # Crisp centered focus/energy lightning bolt
    bolt = [
        (cx + 10, cy - 52),
        (cx - 34, cy + 12),
        (cx - 2, cy + 12),
        (cx - 14, cy + 62),
        (cx + 36, cy - 6),
        (cx + 4, cy - 6),
    ]
    d.polygon(bolt, fill=(255, 255, 255, 255))

    add_shadowed_layer(base, fg, dy=10, blur=12, opacity=82)
    return base.resize((OUT_SIZE, OUT_SIZE), Image.LANCZOS)


def render_football_icon() -> Image.Image:
    """足球状态: Stadium-Turf Emerald glass badge + crisp white geometric soccer ball."""
    base = make_gradient_circle((74, 222, 128), (22, 163, 74), (20, 83, 45))
    fg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(fg)

    cx = cy = S / 2.0
    r_ball = 108.0
    # Crisp white soccer ball body
    d.ellipse((cx - r_ball, cy - r_ball, cx + r_ball, cy + r_ball), fill=(255, 255, 255, 250))

    # Classic deep-slate/forest pentagon center + 5 radiating seam lines + outer edge pentagons
    dark = (20, 83, 45, 255)
    r_pent = 40.0
    pent_pts = []
    for i in range(5):
        ang = math.radians(-90 + i * 72)
        pent_pts.append((cx + r_pent * math.cos(ang), cy + r_pent * math.sin(ang)))
    d.polygon(pent_pts, fill=dark)

    for i in range(5):
        ang = math.radians(-90 + i * 72)
        x1, y1 = pent_pts[i]
        x2 = cx + (r_ball - 24) * math.cos(ang)
        y2 = cy + (r_ball - 24) * math.sin(ang)
        draw_rounded_line(d, [(x1, y1), (x2, y2)], 10, dark)

        # Outer half-pentagon patches on rim
        a_l = math.radians(-90 + i * 72 - 22)
        a_r = math.radians(-90 + i * 72 + 22)
        patch = [
            (x2, y2),
            (cx + (r_ball + 6) * math.cos(a_l), cy + (r_ball + 6) * math.sin(a_l)),
            (cx + (r_ball + 10) * math.cos(ang), cy + (r_ball + 10) * math.sin(ang)),
            (cx + (r_ball + 6) * math.cos(a_r), cy + (r_ball + 6) * math.sin(a_r)),
        ]
        d.polygon(patch, fill=dark)

    # Mask back cleanly to ball circle so outer patches don't spill outside ball
    bmask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(bmask).ellipse((cx - r_ball, cy - r_ball, cx + r_ball, cy + r_ball), fill=255)
    clipped_fg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    clipped_fg.paste(fg, (0, 0), bmask)

    # Crisp white outer ball ring
    ImageDraw.Draw(clipped_fg).ellipse(
        (cx - r_ball, cy - r_ball, cx + r_ball, cy + r_ball),
        outline=(255, 255, 255, 255),
        width=8,
    )

    add_shadowed_layer(base, clipped_fg, dy=10, blur=12, opacity=82)
    return base.resize((OUT_SIZE, OUT_SIZE), Image.LANCZOS)


def main() -> None:
    icons = {
        "health": render_health_icon(),
        "workbench": render_workbench_icon(),
        "focus": render_focus_icon(),
        "football": render_football_icon(),
    }
    for name, im in icons.items():
        for dst in TARGETS[name]:
            dst.parent.mkdir(parents=True, exist_ok=True)
            im.save(dst, format="PNG", optimize=True)
            print(f"Saved {name:10s} -> {dst} ({im.size}, {dst.stat().st_size}B)")

    # Build a crisp dark+light inspection sheet in artifact scratch dir
    sheet = Image.new("RGBA", (540, 260), (15, 23, 42, 255))
    d = ImageDraw.Draw(sheet)
    d.rectangle((0, 130, 540, 260), fill=(238, 244, 241, 255))
    order = ["health", "workbench", "focus", "football"]
    for idx, k in enumerate(order):
        x = 30 + idx * 128
        sheet.alpha_composite(icons[k], (x, 17))
        sheet.alpha_composite(icons[k], (x, 147))
    preview = Path(r"C:\Users\Temp\.gemini\antigravity\brain\c904201d-8a4a-4d63-9b25-9544cd74e53a\scratch\app_icons_preview.png")
    preview.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(preview, format="PNG")
    print(f"Preview sheet -> {preview}")


if __name__ == "__main__":
    main()
