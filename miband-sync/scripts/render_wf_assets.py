"""Render 4x supersampled Light-Mode Porcelain Glass PNG backgrounds & preview for Mi Band 11 (212x520).

Generates studio-grade anti-aliased daylight artwork into miband_sync/wf_assets/:
- bg_home_calm.png   : Morning Porcelain Pearl + Soft Sky/Mint watercolor glow + Ceramic Glass cards
- bg_home_alert.png  : Morning Porcelain Pearl + Soft Rose-Blush alert glow on bottom WorkBench card
- bg_detail.png      : Cohesive Porcelain Mist detail canvas with frosted white bottom dock tray
- preview_indexed.zlib: Pre-encoded 212x520 WatchFace V2 8-bit indexed preview block
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 212, 520
S = 4  # 4x supersampling for silky anti-aliasing
SW, SH = W * S, H * S


def _radial_glow(
    w: int,
    h: int,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    color: tuple[int, int, int],
    peak_alpha: float,
) -> Image.Image:
    """Create a smooth elliptical pastel watercolor glow layer at 1x resolution."""
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    px = img.load()
    r, g, b = color
    for y in range(h):
        dy = (y - cy) / ry
        dy2 = dy * dy
        if dy2 >= 1.0:
            continue
        for x in range(w):
            dx = (x - cx) / rx
            d2 = dx * dx + dy2
            if d2 < 1.0:
                t = 1.0 - math.sqrt(d2)
                a = int(255 * peak_alpha * (t * t * (3.0 - 2.0 * t)))
                if a > 0:
                    px[x, y] = (r, g, b, a)
    return img


def _make_base_porcelain(alert_bottom: bool = False, detail: bool = False) -> Image.Image:
    """Create airy porcelain-pearl daylight gradient with delicate watercolor aurora washes."""
    base = Image.new("RGBA", (W, H), (238, 244, 252, 255))
    px = base.load()
    for y in range(H):
        t = y / (H - 1)
        # Soft morning-sky pearl top -> warm alabaster middle -> cool mist bottom
        r = int(229 + 17 * math.sin(math.pi * t) - 6 * t)
        g = int(239 + 10 * math.sin(math.pi * t) - 4 * t)
        b = int(252 - 2 * t)
        for x in range(W):
            px[x, y] = (r, g, b, 255)

    if detail:
        glows = [
            _radial_glow(W, H, 106, 52, 138, 108, (147, 197, 253), 0.34),
            _radial_glow(W, H, 178, 160, 110, 130, (167, 243, 208), 0.24),
            _radial_glow(W, H, 42, 420, 125, 115, (191, 219, 254), 0.28),
        ]
    else:
        glows = [
            # Morning glacier-sky glow behind top clock
            _radial_glow(W, H, 76, 66, 138, 118, (125, 211, 252), 0.44),
            # Subtle warm sunlit champagne highlight on upper right
            _radial_glow(W, H, 174, 96, 104, 92, (253, 230, 138), 0.30),
            # Whisper-soft mint watercolor behind Health card
            _radial_glow(W, H, 44, 224, 132, 112, (110, 231, 183), 0.30),
            _radial_glow(W, H, 174, 260, 105, 96, (153, 246, 228), 0.24),
        ]
        if alert_bottom:
            # Tasteful blush-coral glow behind WorkBench Alert card
            glows.append(_radial_glow(W, H, 106, 412, 144, 132, (253, 164, 175), 0.44))
            glows.append(_radial_glow(W, H, 166, 366, 98, 88, (254, 215, 170), 0.28))
        else:
            # Calm periwinkle-sky glow behind WorkBench card
            glows.append(_radial_glow(W, H, 106, 414, 142, 130, (147, 197, 253), 0.38))
            glows.append(_radial_glow(W, H, 48, 376, 98, 92, (199, 210, 254), 0.28))

    for g in glows:
        base = Image.alpha_composite(base, g)

    return base.resize((SW, SH), Image.Resampling.BICUBIC)


def _rounded_asym_mask(w: int, h: int, r_top: int, r_bot: int) -> Image.Image:
    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)
    mid = max(r_top, h - r_bot)
    d.rounded_rectangle([0, 0, w - 1, min(h - 1, mid + r_top)], radius=r_top, fill=255)
    d.rounded_rectangle([0, max(0, mid - r_bot), w - 1, h - 1], radius=r_bot, fill=255)
    if r_top < h - r_bot:
        d.rectangle([0, r_top, w - 1, h - r_bot], fill=255)
    return mask


def _draw_ceramic_card(
    canvas: Image.Image,
    *,
    x: int,
    y: int,
    w: int,
    h: int,
    r_top: int,
    r_bot: int,
    fill_top: tuple[int, int, int, int],
    fill_bot: tuple[int, int, int, int],
    rim_top: tuple[int, int, int, int],
    rim_bot: tuple[int, int, int, int],
    shadow_rgba: tuple[int, int, int, int] = (15, 23, 42, 26),
) -> None:
    """Composite an airy frosted ceramic card with soft ambient drop shadow & crisp hairline rim."""
    sx, sy, sw, sh = x * S, y * S, w * S, h * S
    rt, rb = r_top * S, r_bot * S

    # 1. Soft diffused daylight drop shadow
    shadow_pad = 12 * S
    sh_img = Image.new("RGBA", (sw + shadow_pad * 2, sh + shadow_pad * 2), (0, 0, 0, 0))
    sh_mask = _rounded_asym_mask(sw, sh, rt, rb)
    sh_fill = Image.new("RGBA", (sw, sh), shadow_rgba)
    sh_img.paste(sh_fill, (shadow_pad, shadow_pad + 3 * S), sh_mask)
    sh_img = sh_img.filter(ImageFilter.GaussianBlur(radius=6 * S))
    canvas.alpha_composite(sh_img, (sx - shadow_pad, sy - shadow_pad))

    # 2. Translucent frosted ceramic gradient body
    card = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    cpx = card.load()
    for row in range(sh):
        t = row / max(1, sh - 1)
        rgba = tuple(int(fill_top[i] + (fill_bot[i] - fill_top[i]) * t) for i in range(4))
        for col in range(sw):
            cpx[col, row] = rgba

    # 3. Crisp 1.25px specular ceramic rim
    outer_mask = _rounded_asym_mask(sw, sh, rt, rb)
    bw = int(1.35 * S)
    inner_mask_small = _rounded_asym_mask(sw - bw * 2, sh - bw * 2, max(4, rt - bw), max(4, rb - bw))
    inner_mask = Image.new("L", (sw, sh), 0)
    inner_mask.paste(inner_mask_small, (bw, bw))

    rim_grad = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    rpx = rim_grad.load()
    for row in range(sh):
        t = row / max(1, sh - 1)
        rgba = tuple(int(rim_top[i] + (rim_bot[i] - rim_top[i]) * t) for i in range(4))
        for col in range(sw):
            rpx[col, row] = rgba

    card_masked = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    card_masked.paste(card, (0, 0), outer_mask)

    rim_mask = Image.new("L", (sw, sh), 0)
    om_px, im_px, rm_px = outer_mask.load(), inner_mask.load(), rim_mask.load()
    for row in range(sh):
        for col in range(sw):
            v = om_px[col, row] - im_px[col, row]
            if v > 0:
                rm_px[col, row] = v

    rim_layer = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    rim_layer.paste(rim_grad, (0, 0), rim_mask)
    card_masked = Image.alpha_composite(card_masked, rim_layer)
    canvas.alpha_composite(card_masked, (sx, sy))


def _draw_smooth_arc_4x(
    img: Image.Image,
    cx: float,
    cy: float,
    r: float,
    start_deg: float,
    end_deg: float,
    width: float,
    col_start: tuple[int, int, int],
    col_end: tuple[int, int, int],
    alpha: int = 235,
    ox: float = 0.0,
    oy: float = 0.0,
) -> None:
    """Draw a silky rounded-cap gradient arc at 4x supersampling."""
    d = ImageDraw.Draw(img)
    steps = max(48, int(abs(end_deg - start_deg) * 3))
    hw = width / 2.0
    for i in range(steps + 1):
        t = i / steps
        ang = math.radians(start_deg + (end_deg - start_deg) * t)
        px = cx + r * math.cos(ang) - ox
        py = cy + r * math.sin(ang) - oy
        rr = int(col_start[0] + (col_end[0] - col_start[0]) * t)
        gg = int(col_start[1] + (col_end[1] - col_start[1]) * t)
        bb = int(col_start[2] + (col_end[2] - col_start[2]) * t)
        d.ellipse((px - hw, py - hw, px + hw, py + hw), fill=(rr, gg, bb, alpha))


def _draw_pill_arcs(canvas: Image.Image, *, draw_bottom: bool = False, track_only: bool = False) -> None:
    """Draw hardware-hugging top dome arc track (home uses live LVGL battery overlay; detail keeps static accent)."""
    arc_layer = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    cx, cy, r = 106 * S, 106 * S, 98 * S
    # Recessed silver-slate track spanning 220..320 deg (exact 100 deg -> 1 deg per 1% battery!)
    _draw_smooth_arc_4x(
        arc_layer, cx, cy, r, 220.0, 320.0, 4.0 * S,
        (100, 116, 139), (100, 116, 139), alpha=52,
    )
    if not track_only:
        _draw_smooth_arc_4x(
            arc_layer, cx, cy, r, 224.0, 316.0, 3.2 * S,
            (2, 132, 199), (16, 185, 129), alpha=210,
        )

    if draw_bottom:
        bcy = (H - 106) * S
        _draw_smooth_arc_4x(
            arc_layer, cx, bcy, r, 44.0, 136.0, 2.5 * S,
            (15, 23, 42), (15, 23, 42), alpha=24,
        )
        _draw_smooth_arc_4x(
            arc_layer, cx, bcy, r, 54.0, 126.0, 2.5 * S,
            (59, 130, 246), (59, 130, 246), alpha=140,
        )

    canvas.alpha_composite(arc_layer)


def render_battery_arc_png(
    col_start: tuple[int, int, int],
    col_end: tuple[int, int, int],
) -> Image.Image:
    """Render a 160x50 4x-supersampled glowing top-bezel battery arc aligned to screen (x=26, y=0)."""
    aw, ah = 160, 50
    hi = Image.new("RGBA", (aw * S, ah * S), (0, 0, 0, 0))
    cx, cy, r = 106 * S, 106 * S, 98 * S
    ox, oy = 26 * S, 0.0
    # Subtle halo behind arc
    halo = Image.new("RGBA", (aw * S, ah * S), (0, 0, 0, 0))
    _draw_smooth_arc_4x(halo, cx, cy, r, 220.0, 320.0, 7.0 * S, col_start, col_end, alpha=88, ox=ox, oy=oy)
    halo = halo.filter(ImageFilter.GaussianBlur(radius=2.2 * S))
    hi.alpha_composite(halo)
    # Crisp 4.2px glowing gradient foreground arc
    _draw_smooth_arc_4x(hi, cx, cy, r, 220.0, 320.0, 4.2 * S, col_start, col_end, alpha=245, ox=ox, oy=oy)
    return hi.resize((aw, ah), Image.Resampling.LANCZOS)


def render_home_bg(alert_bottom: bool) -> Image.Image:
    canvas = _make_base_porcelain(alert_bottom=alert_bottom, detail=False)
    _draw_pill_arcs(canvas, draw_bottom=False, track_only=True)

    # Frosted porcelain vitals capsule (x=14, y=106, w=184, h=28, r=14)
    _draw_ceramic_card(
        canvas,
        x=14,
        y=106,
        w=184,
        h=28,
        r_top=14,
        r_bot=14,
        fill_top=(255, 255, 255, 224),
        fill_bot=(248, 250, 252, 206),
        rim_top=(255, 255, 255, 255),
        rim_bot=(148, 163, 184, 72),
        shadow_rgba=(15, 23, 42, 18),
    )

    # Module 1: Health Porcelain Glass Card (x=8, y=144, w=196, h=164, r=28)
    _draw_ceramic_card(
        canvas,
        x=8,
        y=144,
        w=196,
        h=164,
        r_top=28,
        r_bot=28,
        fill_top=(255, 255, 255, 234),
        fill_bot=(240, 253, 247, 226),
        rim_top=(255, 255, 255, 255),
        rim_bot=(16, 185, 129, 76),
        shadow_rgba=(6, 95, 70, 22),
    )

    # Module 2: Full-bleed WorkBench Porcelain Glass Card hugging bottom semicircle (x=8, y=318, w=196, h=192, r_top=28, r_bot=92)
    if alert_bottom:
        _draw_ceramic_card(
            canvas,
            x=8,
            y=318,
            w=196,
            h=192,
            r_top=28,
            r_bot=92,
            fill_top=(255, 248, 250, 242),
            fill_bot=(255, 228, 234, 238),
            rim_top=(255, 255, 255, 255),
            rim_bot=(244, 63, 94, 96),
            shadow_rgba=(159, 18, 57, 26),
        )
    else:
        _draw_ceramic_card(
            canvas,
            x=8,
            y=318,
            w=196,
            h=192,
            r_top=28,
            r_bot=92,
            fill_top=(255, 255, 255, 238),
            fill_bot=(239, 246, 255, 232),
            rim_top=(255, 255, 255, 255),
            rim_bot=(59, 130, 246, 84),
            shadow_rgba=(30, 58, 138, 22),
        )

    return canvas.resize((W, H), Image.Resampling.LANCZOS).convert("RGB")


def render_detail_bg() -> Image.Image:
    canvas = _make_base_porcelain(alert_bottom=False, detail=True)
    _draw_pill_arcs(canvas, draw_bottom=True)
    # Frosted porcelain dock tray at bottom (x=14, y=430, w=184, h=46, r=23)
    _draw_ceramic_card(
        canvas,
        x=14,
        y=430,
        w=184,
        h=46,
        r_top=23,
        r_bot=23,
        fill_top=(255, 255, 255, 236),
        fill_bot=(241, 245, 249, 224),
        rim_top=(255, 255, 255, 255),
        rim_bot=(148, 163, 184, 78),
        shadow_rgba=(15, 23, 42, 24),
    )
    return canvas.resize((W, H), Image.Resampling.LANCZOS).convert("RGB")


def _load_cjk_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            r"C:\Windows\Fonts\msyhbd.ttc",
            r"C:\Windows\Fonts\simhei.ttf",
            r"C:\Windows\Fonts\seguisb.ttf",
        ]
        if bold
        else [
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\simhei.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
        ]
    )
    for p in candidates:
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                pass
    return ImageFont.load_default()


def render_preview_mockup(bg: Image.Image, alert: bool = False) -> Image.Image:
    """Overlay crisp daylight typography on bg for WatchFace V2 preview block & visual QA."""
    im = bg.convert("RGBA")
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)

    f_date = _load_cjk_font(16, bold=True)
    f_clk = _load_cjk_font(54, bold=True)
    f_vit = _load_cjk_font(15, bold=False)
    f_pill = _load_cjk_font(15, bold=True)
    f_kcal = _load_cjk_font(34, bold=True)
    f_sub = _load_cjk_font(15, bold=False)
    f_body = _load_cjk_font(17, bold=True)

    # Top date snugly inside upper dome
    d.text((106, 17), "12/13 周日", font=f_date, fill=(51, 65, 85, 255), anchor="mt")
    # Two-tone crisp ink & cobalt clock
    d.text((62, 38), "09", font=f_clk, fill=(15, 23, 42, 255), anchor="mt")
    d.text((106, 36), ":", font=f_clk, fill=(2, 132, 199, 255), anchor="mt")
    d.text((150, 38), "41", font=f_clk, fill=(29, 78, 216, 255), anchor="mt")
    # Vitals capsule
    d.text((106, 120), "82% · 心72 · 3240步", font=f_vit, fill=(51, 65, 85, 255), anchor="mm")

    # Health card (y=144..308)
    d.rounded_rectangle([20, 156, 82, 180], radius=12, fill=(209, 250, 229, 255))
    d.text((51, 168), "高碳日", font=f_pill, fill=(4, 120, 87, 255), anchor="mm")
    d.rounded_rectangle([112, 156, 192, 180], radius=12, fill=(254, 243, 199, 255))
    d.text((152, 168), "补剂 3/8", font=f_pill, fill=(180, 83, 9, 255), anchor="mm")

    d.text((22, 190), "2480", font=f_kcal, fill=(15, 23, 42, 255))
    d.text((190, 208), "余kcal", font=f_sub, fill=(100, 116, 139, 255), anchor="ra")
    d.rounded_rectangle([22, 242, 190, 250], radius=4, fill=(203, 213, 225, 220))
    d.rounded_rectangle([22, 242, 118, 250], radius=4, fill=(16, 185, 129, 255))
    d.text((106, 276), "蛋142 · 碳260 · 脂62", font=f_sub, fill=(51, 65, 85, 255), anchor="mm")

    # WorkBench card (y=318..510)
    if alert:
        d.rounded_rectangle([20, 332, 116, 358], radius=13, fill=(255, 228, 230, 255))
        d.text((68, 345), "● 待我处理", font=f_pill, fill=(190, 18, 60, 255), anchor="mm")
        d.rounded_rectangle([154, 332, 192, 358], radius=13, fill=(225, 29, 72, 255))
        d.text((173, 345), "1", font=f_pill, fill=(255, 255, 255, 255), anchor="mm")
        d.text((22, 368), "自用面板挂飞牛网关", font=f_body, fill=(30, 41, 59, 255))
        d.text((22, 394), "推荐：保留8791端口", font=f_body, fill=(30, 41, 59, 255))
        d.text((106, 452), "点按拍板 · 共1项", font=f_sub, fill=(159, 18, 57, 235), anchor="mm")
        d.text((106, 484), "同步 10:15 · 静息78", font=f_vit, fill=(100, 116, 139, 235), anchor="mm")
    else:
        d.rounded_rectangle([20, 332, 108, 358], radius=13, fill=(219, 234, 254, 255))
        d.text((64, 345), "● 可推进", font=f_pill, fill=(29, 78, 216, 255), anchor="mm")
        d.rounded_rectangle([142, 332, 192, 358], radius=13, fill=(37, 99, 235, 255))
        d.text((167, 345), "NOW", font=f_pill, fill=(255, 255, 255, 255), anchor="mm")
        d.text((22, 368), "吃透核心项目代码", font=f_body, fill=(15, 23, 42, 255))
        d.text((22, 394), "+ 模拟面试准备", font=f_body, fill=(15, 23, 42, 255))
        d.text((106, 452), "进行6 · 可做34", font=f_sub, fill=(71, 85, 105, 240), anchor="mm")
        d.text((106, 484), "同步 10:15 · 静息78", font=f_vit, fill=(100, 116, 139, 235), anchor="mm")

    return Image.alpha_composite(im, ov).convert("RGB")


def _encode_wf_v2_preview_block(img_rgb: Image.Image) -> bytes:
    """Encode a 212x520 RGB image into WatchFace V2 8-bit indexed preview block (sign=0x10, compress=0)."""
    q = img_rgb.resize((W, H), Image.Resampling.LANCZOS).quantize(colors=256, method=Image.Quantize.MEDIANCUT)
    pal_rgb = q.getpalette() or []
    pal_bgra = bytearray(256 * 4)
    for i in range(256):
        r = pal_rgb[i * 3] if i * 3 < len(pal_rgb) else 0
        g = pal_rgb[i * 3 + 1] if i * 3 + 1 < len(pal_rgb) else 0
        b = pal_rgb[i * 3 + 2] if i * 3 + 2 < len(pal_rgb) else 0
        pal_bgra[i * 4 : i * 4 + 4] = bytes([b, g, r, 0xFF])
    indices = q.tobytes()
    payload = bytes(pal_bgra) + indices
    header = struct.pack("<BBBBHHI", 0x10, 0x00, 0x00, 0x00, W, H, len(payload))
    return header + payload


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    out_dir = root / "miband_sync" / "wf_assets"
    out_dir.mkdir(parents=True, exist_ok=True)

    calm = render_home_bg(alert_bottom=False)
    alert = render_home_bg(alert_bottom=True)
    detail = render_detail_bg()

    calm.save(out_dir / "bg_home_calm.png", format="PNG", optimize=True)
    alert.save(out_dir / "bg_home_alert.png", format="PNG", optimize=True)
    detail.save(out_dir / "bg_detail.png", format="PNG", optimize=True)
    render_battery_arc_png((2, 132, 199), (16, 185, 129)).save(out_dir / "arc_bat_hi.png", format="PNG", optimize=True)
    render_battery_arc_png((245, 158, 11), (234, 88, 12)).save(out_dir / "arc_bat_mid.png", format="PNG", optimize=True)
    render_battery_arc_png((244, 63, 94), (225, 29, 72)).save(out_dir / "arc_bat_low.png", format="PNG", optimize=True)

    preview = render_preview_mockup(calm, alert=False)
    preview_block = _encode_wf_v2_preview_block(preview)
    (out_dir / "preview_indexed.zlib").write_bytes(zlib.compress(preview_block, level=9))

    qa = Image.new("RGB", (W * 3 + 32, H + 24), (218, 226, 236))
    qa.paste(render_preview_mockup(calm, alert=False), (8, 12))
    qa.paste(render_preview_mockup(alert, alert=True), (W + 16, 12))
    qa.paste(detail, (W * 2 + 24, 12))
    qa_path = Path(r"C:\Users\Temp\.gemini\antigravity\brain\c904201d-8a4a-4d63-9b25-9544cd74e53a\scratch\wf_v31_light_qa.png")
    qa_path.parent.mkdir(parents=True, exist_ok=True)
    qa.save(qa_path, format="PNG")

    for p in sorted(out_dir.iterdir()):
        print(f"{p.name}: {p.stat().st_size} bytes")
    print(f"QA mockup saved: {qa_path}")


if __name__ == "__main__":
    main()
