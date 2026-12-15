"""Render 1:1 pixel-accurate Xiaomi Smart Band 11 (212x520) device-framed showcase galleries (v1.6.0).

Uses the real 4x-supersampled WatchFace V2 backgrounds (`miband_sync/wf_assets/bg_*.png`)
and exact LVGL / Vela Morning Mist Porcelain Light (`#eef4f1`) layouts across WatchFace v4.15
and our Porcelain Light Vela QuickApps, populated with clean, anonymized demonstration data.
"""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "miband-sync" / "miband_sync" / "wf_assets"
OUT_DIR = ROOT / "docs" / "screenshots"

W, H = 212, 520
R_PILL = 106

FONT_REG_PATH = r"C:\Windows\Fonts\msyh.ttc"
FONT_BOLD_PATH = r"C:\Windows\Fonts\msyhbd.ttc"


def get_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    path = FONT_BOLD_PATH if bold else FONT_REG_PATH
    return ImageFont.truetype(path, size)


def hex_rgba(h: str | int, alpha: int = 255) -> tuple[int, int, int, int]:
    if isinstance(h, int):
        return ((h >> 16) & 0xFF, (h >> 8) & 0xFF, h & 0xFF, alpha)
    s = h.lstrip("#")
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16), alpha)


def draw_rr(
    im: Image.Image,
    box: tuple[int, int, int, int],
    radius: int,
    fill: tuple[int, int, int, int] | None = None,
    outline: tuple[int, int, int, int] | None = None,
    width: int = 1,
) -> None:
    overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    d.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)
    im.alpha_composite(overlay)


def draw_text_center(
    im: Image.Image,
    cx: float,
    cy: float,
    text: str,
    size: int,
    color: str,
    bold: bool = False,
) -> None:
    d = ImageDraw.Draw(im)
    f = get_font(size, bold)
    d.text((cx, cy), text, font=f, fill=hex_rgba(color), anchor="mm")


def draw_text_top_mid(
    im: Image.Image,
    cx: float,
    top_y: float,
    text: str,
    size: int,
    color: str,
    bold: bool = False,
) -> None:
    d = ImageDraw.Draw(im)
    f = get_font(size, bold)
    d.text((cx, top_y), text, font=f, fill=hex_rgba(color), anchor="ma")


def draw_text_tl(
    im: Image.Image,
    x: float,
    y: float,
    text: str,
    size: int,
    color: str,
    bold: bool = False,
    spacing: int = 3,
) -> None:
    d = ImageDraw.Draw(im)
    f = get_font(size, bold)
    d.multiline_text((x, y), text, font=f, fill=hex_rgba(color), spacing=spacing)


def draw_text_tr(
    im: Image.Image,
    rx: float,
    y: float,
    text: str,
    size: int,
    color: str,
    bold: bool = False,
) -> None:
    d = ImageDraw.Draw(im)
    f = get_font(size, bold)
    d.text((rx, y), text, font=f, fill=hex_rgba(color), anchor="ra")


def draw_checkmark(im: Image.Image, cx: float, cy: float, size: float = 5.5, color: str = "#FFFFFF", width: int = 2) -> None:
    d = ImageDraw.Draw(im)
    pts = [
        (cx - size * 0.9, cy + size * 0.05),
        (cx - size * 0.2, cy + size * 0.75),
        (cx + size * 0.95, cy - size * 0.7),
    ]
    d.line(pts, fill=hex_rgba(color), width=width, joint="curve")


def clip_pill(im: Image.Image) -> Image.Image:
    mask = Image.new("L", (W, H), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle((0, 0, W - 1, H - 1), radius=R_PILL, fill=255)
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    out.paste(im, (0, 0), mask)
    return out


# ==================== WATCHFACE SCREENS (EXACT v4.9 PIXEL COORDS) ====================

def render_wf_home(alert_mode: bool = False, high_stress: bool = False, bat_pct: int = 98) -> Image.Image:
    import math
    bg_name = "bg_home_alert.png" if alert_mode else "bg_home_calm.png"
    im = Image.open(ASSETS / bg_name).convert("RGBA")

    # Composite live top-bezel battery arc clipped proportionally to bat_pct (1 deg = 1%)
    if bat_pct > 0:
        arc_name = "arc_bat_low.png" if bat_pct <= 20 else ("arc_bat_mid.png" if bat_pct <= 50 else "arc_bat_hi.png")
        arc_im = Image.open(ASSETS / arc_name).convert("RGBA")
        ang = math.radians(220 + min(100, bat_pct))
        cw = max(6, min(160, int(106 + 98 * math.cos(ang) - 26 + 3)))
        im.alpha_composite(arc_im.crop((0, 0, cw, 50)), (26, 0))

    # Top dome date & editorial two-tone clock
    draw_text_top_mid(im, W / 2, 17, "12/15 周二", 15, "#334155", bold=True)
    draw_text_top_mid(im, W / 2 - 44, 34, "14", 52, "#0F172A", bold=True)
    draw_text_top_mid(im, W / 2, 30, ":", 48, "#0284C7", bold=True)
    draw_text_top_mid(im, W / 2 + 44, 34, "51", 52, "#1D4ED8", bold=True)
    draw_text_top_mid(im, W / 2, 108, "心64 · 氧98 · 4820步", 13, "#334155", bold=False)

    # Module 1: Health porcelain card (x=8, y=144, w=196, h=164)
    ox, oy = 8, 144
    draw_rr(im, (ox + 12, oy + 12, ox + 78, oy + 38), 13, fill=hex_rgba(0xD1FAE5))
    draw_text_center(im, ox + 45, oy + 25, "高碳日", 14, "#047857", bold=True)

    draw_rr(im, (ox + 96, oy + 12, ox + 184, oy + 38), 13, fill=hex_rgba(0xE0F2FE))
    draw_text_center(im, ox + 140, oy + 25, "水5 · 补2/3", 13, "#0369A1", bold=True)

    draw_text_tl(im, ox + 14, oy + 44, "1620", 34, "#0F172A", bold=True)
    draw_text_tr(im, ox + 196 - 14, oy + 62, "余kcal", 15, "#64748B", bold=False)

    draw_rr(im, (ox + 14, oy + 100, ox + 182, oy + 108), 4, fill=hex_rgba(0xCBD5E1, 220))
    draw_rr(im, (ox + 14, oy + 100, ox + 14 + 114, oy + 108), 4, fill=hex_rgba(0x10B981))
    draw_text_top_mid(im, ox + 98, oy + 120, "蛋98 · 碳184 · 脂46", 15, "#334155", bold=False)

    # Module 2: WorkBench porcelain card (x=8, y=318, w=196, h=192)
    wx, wy = 8, 318
    if alert_mode:
        draw_rr(im, (wx + 14, wy + 14, wx + 110, wy + 40), 13, fill=hex_rgba(0xFFE4E6))
        draw_text_center(im, wx + 62, wy + 27, "● 待我处理", 13, "#BE123C", bold=True)
        draw_rr(im, (wx + 146, wy + 14, wx + 184, wy + 40), 13, fill=hex_rgba(0xE11D48))
        draw_text_center(im, wx + 165, wy + 27, "1", 14, "#FFFFFF", bold=True)
        draw_text_tl(
            im,
            wx + 16,
            wy + 48,
            "家庭网关端口收敛策略\n推荐：保留内网回环，\n仅关闭公网映射端口",
            15,
            "#1E293B",
            bold=True,
            spacing=4,
        )
        draw_text_top_mid(im, wx + 98, wy + 130, "NOW: 标定 3 轴步态算法", 13, "#9F1239", bold=False)
    else:
        draw_rr(im, (wx + 14, wy + 14, wx + 112, wy + 40), 13, fill=hex_rgba(0x2563EB))
        draw_text_center(im, wx + 63, wy + 27, "★ 当前 NOW", 13, "#FFFFFF", bold=True)
        draw_rr(im, (wx + 134, wy + 14, wx + 184, wy + 40), 13, fill=hex_rgba(0xDBEAFE))
        draw_text_center(im, wx + 159, wy + 27, "置顶", 13, "#1D4ED8", bold=True)
        draw_text_tl(
            im,
            wx + 16,
            wy + 48,
            "完成 3 轴 20Hz 步态\n实机标定与续航报告\n归档发布",
            16,
            "#0F172A",
            bold=True,
            spacing=5,
        )
        draw_text_top_mid(im, wx + 98, wy + 130, "进行1 · 可做6", 13, "#475569", bold=False)

    # v4.9 bottom curved apex: subtle lightweight HRV stress whisper (no extra card!)
    if high_stress:
        draw_text_top_mid(im, wx + 98, wy + 156, "压78 · 需放松", 12, "#BE123C", bold=True)
    else:
        draw_text_top_mid(im, wx + 98, wy + 156, "压42 · 14:50", 12, "#64748B", bold=False)
    return clip_pill(im)


def _draw_detail_chrome(im: Image.Image, hdr: str, hdr_color: str, pg: str, tabs: list[str], active_tab: int, apex: str) -> None:
    draw_text_top_mid(im, W / 2, 10, "14:51", 14, "#0F172A", bold=True)
    draw_rr(im, (24, 34, 188, 78), 22, fill=hex_rgba(0xFFFFFF, 242), outline=hex_rgba(0xCBD5E1, 200))
    draw_text_center(im, 106, 56, "< 返回表盘", 16, "#0F172A", bold=True)
    draw_text_tl(im, 14, 83, hdr, 16, hdr_color, bold=True)
    draw_text_tr(im, W - 14, 85, pg, 14, "#64748B", bold=False)

    for i, label in enumerate(tabs):
        x = 18 + i * 60
        is_act = i == active_tab
        if is_act:
            bg = hex_rgba(0xFFE4E6 if (label == "待我") else 0xDBEAFE)
            fg = "#BE123C" if (label == "待我") else "#1D4ED8"
        elif label == "下页":
            bg = hex_rgba(0xE2E8F0, 220)
            fg = "#0F172A"
        else:
            bg = None
            fg = "#64748B"
        if bg:
            draw_rr(im, (x, 435, x + 56, 473), 19, fill=bg)
        draw_text_center(im, x + 28, 454, label, 15, fg, bold=True)
    draw_text_top_mid(im, W / 2, 483, apex, 12, "#64748B", bold=False)


def render_wf_wb_needsme() -> Image.Image:
    im = Image.open(ASSETS / "bg_detail.png").convert("RGBA")
    _draw_detail_chrome(im, "待我处理 (1)", "#BE123C", "1/1", ["待我", "可做", "下页"], 0, "进行1 · 待办6")

    py = 108
    draw_rr(im, (10, py + 2, 202, py + 160), 24, fill=hex_rgba(0xFFF5F7, 246), outline=hex_rgba(0xFDA4AF, 220))
    draw_text_tl(im, 24, py + 12, "● 拍板", 14, "#BE123C", bold=True)
    draw_text_tl(im, 24, py + 34, "家庭网关端口收敛策略", 16, "#0F172A", bold=True)
    draw_text_tl(
        im,
        24,
        py + 72,
        "推荐：保留内网回环，仅收\n回多余公网端口映射\n执行前确认 3456 留存",
        14,
        "#B45309",
        bold=False,
        spacing=4,
    )

    draw_rr(im, (10, py + 172, 202, py + 220), 24, fill=hex_rgba(0x16A34A))
    draw_checkmark(im, 53, py + 196, size=5.5, color="#FFFFFF", width=2)
    draw_text_center(im, 114, py + 196, "按推荐拍板", 16, "#FFFFFF", bold=True)

    draw_rr(im, (10, py + 232, 98, py + 276), 22, fill=hex_rgba(0xFFE4E6), outline=hex_rgba(0xFDA4AF, 220))
    draw_text_center(im, 54, py + 254, "驳回", 14, "#BE123C", bold=True)

    draw_rr(im, (114, py + 232, 202, py + 276), 22, fill=hex_rgba(0xFFFFFF, 240), outline=hex_rgba(0xF59E0B, 200))
    draw_text_center(im, 158, py + 254, "暂缓置顶", 14, "#B45309", bold=True)
    return clip_pill(im)


def render_wf_wb_task_detail() -> Image.Image:
    im = Image.open(ASSETS / "bg_detail.png").convert("RGBA")
    _draw_detail_chrome(im, "任务详情", "#1D4ED8", "★ NOW", ["待我", "可做", "下页"], 1, "进行1 · 待办6")

    py = 108
    draw_rr(im, (10, py + 2, 202, py + 160), 24, fill=hex_rgba(0xFFFFFF, 248), outline=hex_rgba(0x93C5FD, 230))
    draw_text_tl(im, 24, py + 12, "★ NOW 焦点", 14, "#1D4ED8", bold=True)
    draw_text_tr(im, 188, py + 13, "12-16", 12, "#64748B")
    draw_text_tl(im, 24, py + 36, "完成 3 轴 20Hz 步态\n标定与续航优化报告", 16, "#0F172A", bold=True, spacing=4)
    draw_text_tl(im, 24, py + 104, "下一步：满电零 OTA\n实测 72h 净续航曲线", 13, "#475569", spacing=3)

    draw_rr(im, (10, py + 172, 202, py + 220), 24, fill=hex_rgba(0x2563EB))
    draw_text_center(im, 106, py + 196, "★ 设为 NOW", 16, "#FFFFFF", bold=True)

    draw_rr(im, (10, py + 232, 98, py + 276), 22, fill=hex_rgba(0x16A34A))
    draw_checkmark(im, 34, py + 254, size=5.0, color="#FFFFFF", width=2)
    draw_text_center(im, 60, py + 254, "完成", 14, "#FFFFFF", bold=True)

    draw_rr(im, (114, py + 232, 202, py + 276), 22, fill=hex_rgba(0xFFFFFF, 240), outline=hex_rgba(0xCBD5E1, 220))
    draw_text_center(im, 158, py + 254, "之后做", 14, "#475569", bold=True)
    return clip_pill(im)


def render_wf_health_supp_water() -> Image.Image:
    im = Image.open(ASSETS / "bg_detail.png").convert("RGBA")
    _draw_detail_chrome(im, "补剂与喝水", "#0F172A", "周期12-15", ["补剂", "饮食", "体征"], 0, "同步 14:50")

    py = 112
    # Permanent sky-blue Water x8 card (v1.3+)
    draw_rr(im, (10, py + 2, 202, py + 72), 18, fill=hex_rgba(0xE0F2FE), outline=hex_rgba(0x38BDF8, 220))
    draw_text_tl(im, 24, py + 12, "喝水 ×5", 17, "#0369A1", bold=True)
    draw_text_tl(im, 24, py + 40, "已喝 3/8 杯 · 点按+1", 12, "#0284C7")
    draw_rr(im, (166, py + 23, 194, py + 51), 14, fill=hex_rgba(0xFFFFFF, 235), outline=hex_rgba(0x38BDF8, 200))
    draw_text_center(im, 180, py + 37, "+1", 12, "#0284C7", bold=True)

    # Supplement in 5s undo countdown (green check!)
    y1 = py + 82
    draw_rr(im, (10, y1, 202, y1 + 70), 18, fill=hex_rgba(0xECFDF5), outline=hex_rgba(0x10B981, 210))
    draw_text_tl(im, 24, y1 + 11, "维生素 D3", 16, "#047857", bold=True)
    draw_text_tl(im, 24, y1 + 38, "3s 后消除 · 再点撤销", 12, "#059669", bold=True)
    draw_rr(im, (166, y1 + 21, 194, y1 + 49), 14, fill=hex_rgba(0x10B981))
    draw_checkmark(im, 180, y1 + 35, size=5.5, color="#FFFFFF", width=2)

    # Pending supplement
    y2 = py + 162
    draw_rr(im, (10, y2, 202, y2 + 68), 18, fill=hex_rgba(0xFFFFFF, 246), outline=hex_rgba(0xCBD5E1, 210))
    draw_text_tl(im, 24, y2 + 11, "高纯度深海鱼油", 16, "#0F172A", bold=True)
    draw_text_tl(im, 24, y2 + 38, "2000mg · 晚餐随服", 12, "#64748B")
    draw_rr(im, (166, y2 + 20, 194, y2 + 48), 14, fill=hex_rgba(0xF1F5F9), outline=hex_rgba(0x94A3B8, 180))

    # Confirmed footer pill (vector checkmark — avoids msyh.ttc missing U+2713 glyph!)
    draw_rr(im, (10, py + 244, 202, py + 278), 17, fill=hex_rgba(0xFFFFFF, 235), outline=hex_rgba(0xA7F3D0, 220))
    draw_checkmark(im, 32, py + 261, size=4.5, color="#059669", width=2)
    draw_text_center(im, 114, py + 261, "2项已由 NAS 确认入库", 12, "#059669", bold=True)
    return clip_pill(im)


def render_wf_health_diet() -> Image.Image:
    im = Image.open(ASSETS / "bg_detail.png").convert("RGBA")
    _draw_detail_chrome(im, "饮食与菜谱", "#0F172A", "高碳日", ["补剂", "饮食", "体征"], 1, "同步 14:50")

    py = 112
    # Calorie + 3 macro bars + live time-since-last-meal hint
    draw_rr(im, (10, py + 2, 202, py + 174), 22, fill=hex_rgba(0xFFFFFF, 246), outline=hex_rgba(0xBFDBFE, 210))
    draw_text_tl(im, 24, py + 12, "饮食 · 高碳日", 13, "#047857", bold=True)
    draw_text_tr(im, 188, py + 12, "1.8h前 ›", 12, "#059669", bold=True)
    draw_text_tl(im, 24, py + 32, "已680 · 余1620", 18, "#0F172A", bold=True)

    bars = [
        ("蛋", "余98g", 0.68, 0x10B981),
        ("碳", "余184g", 0.74, 0x3B82F6),
        ("脂", "余46g", 0.56, 0xF59E0B),
    ]
    for i, (k, val, frac, col) in enumerate(bars):
        by = py + 76 + i * 24
        draw_text_tl(im, 24, by, k, 13, "#334155", bold=True)
        draw_rr(im, (46, by + 5, 134, by + 13), 4, fill=hex_rgba(0xE2E8F0))
        draw_rr(im, (46, by + 5, 46 + int(88 * frac), by + 13), 4, fill=hex_rgba(col))
        draw_text_tr(im, 190, by, val, 12, "#475569")

    draw_text_tl(im, 24, py + 150, "距上次 1时48分 · 跑58分", 12, "#059669", bold=True)

    # Family cookbook card
    draw_rr(im, (10, py + 184, 202, py + 306), 22, fill=hex_rgba(0xFFFFFF, 246), outline=hex_rgba(0xFDE68A, 220))
    draw_text_tl(im, 24, py + 195, "家庭菜谱", 14, "#B45309", bold=True)
    draw_text_tr(im, 188, py + 196, "换一组 ›", 13, "#2563EB", bold=True)
    draw_text_tl(im, 24, py + 224, "· 番茄牛腩罗宋汤", 15, "#0F172A", bold=True)
    draw_text_tl(im, 24, py + 258, "· 东北酸菜炖五花肉", 15, "#0F172A", bold=True)
    return clip_pill(im)


def render_wf_health_meal_detail() -> Image.Image:
    im = Image.open(ASSETS / "bg_detail.png").convert("RGBA")
    _draw_detail_chrome(im, "已吃明细 · 运动量", "#0F172A", "距1.8h", ["补剂", "饮食", "体征"], 1, "同步 14:50")

    py = 112
    # Meal exercise equivalence detail card (tap to return!)
    draw_rr(im, (10, py + 2, 202, py + 210), 22, fill=hex_rgba(0xFFFFFF, 248), outline=hex_rgba(0x93C5FD, 230))
    draw_rr(im, (22, py + 14, 78, py + 36), 11, fill=hex_rgba(0xDBEAFE))
    draw_text_center(im, 50, py + 25, "午餐", 12, "#1D4ED8", bold=True)
    draw_text_tr(im, 188, py + 17, "点卡返回", 11, "#64748B")
    draw_text_tl(im, 22, py + 44, "香煎鸡胸配糙米饭", 17, "#0F172A", bold=True)
    draw_text_tl(im, 22, py + 72, "540 kcal", 24, "#059669", bold=True)

    # 3 equivalent exercise rows
    ex_rows = [
        ("慢跑 (MET 8.3)", "46 分钟", 0xECFDF5, "#047857"),
        ("踢球 (MET 7.0)", "55 分钟", 0xEFF6FF, "#1D4ED8"),
        ("快走 (MET 3.8)", "101 分钟", 0xFEF3C7, "#B45309"),
    ]
    for i, (lbl, mins, bg, col) in enumerate(ex_rows):
        ry = py + 110 + i * 31
        draw_rr(im, (20, ry, 192, ry + 25), 10, fill=hex_rgba(bg))
        draw_text_tl(im, 28, ry + 4, lbl, 12, "#334155")
        draw_text_tr(im, 184, ry + 4, mins, 12, col, bold=True)

    # Second meal preview card
    draw_rr(im, (10, py + 222, 202, py + 294), 20, fill=hex_rgba(0xFFFBEB, 245), outline=hex_rgba(0xFDE68A, 220))
    draw_text_tl(im, 22, py + 232, "早餐 · 140 kcal", 12, "#B45309", bold=True)
    draw_text_tl(im, 22, py + 254, "水煮蛋 ×2 + 美式黑咖", 14, "#0F172A", bold=True)
    return clip_pill(im)


def render_wf_health_body() -> Image.Image:
    im = Image.open(ASSETS / "bg_detail.png").convert("RGBA")
    _draw_detail_chrome(im, "睡眠与体征", "#0F172A", "实时", ["补剂", "饮食", "体征"], 2, "同步 14:50")

    py = 112
    # Sleep + subtle HRV stress subtitle (v4.9)
    draw_rr(im, (10, py + 2, 202, py + 128), 22, fill=hex_rgba(0xFFFFFF, 246), outline=hex_rgba(0xC7D2FE, 220))
    draw_text_tl(im, 24, py + 13, "昨晚睡眠", 14, "#4F46E5", bold=True)
    draw_text_tr(im, 188, py + 13, "71.4kg", 13, "#64748B")
    draw_text_tl(im, 24, py + 40, "7.6 小时", 26, "#0F172A", bold=True)
    draw_text_tl(im, 24, py + 88, "深24% · 静58 · 压42", 13, "#475569", bold=True)

    tiles = [
        (10, py + 140, "实时心率", "64", 0xFDA4AF),
        (110, py + 140, "血氧 %", "98", 0x7DD3FC),
        (10, py + 234, "今日步数", "4820", 0x6EE7B7),
        (110, py + 234, "活动千卡", "312", 0xFCD34D),
    ]
    for tx, ty, title, val, col in tiles:
        draw_rr(im, (tx, ty, tx + 92, ty + 84), 20, fill=hex_rgba(0xFFFFFF, 246), outline=hex_rgba(col, 220))
        draw_text_tl(im, tx + 12, ty + 11, title, 13, "#64748B")
        draw_text_tl(im, tx + 12, ty + 38, val, 22, "#0F172A", bold=True)
    return clip_pill(im)


# ==================== PORCELAIN LIGHT VELA QUICKAPP SCREENS (v1.5.5) ====================

def _porcelain_canvas() -> Image.Image:
    return Image.new("RGBA", (W, H), hex_rgba(0xEEF4F1))


def render_rpk_health_porcelain() -> Image.Image:
    """band-health-rpk v0.5.7 — single-screen Morning Mist Porcelain Light home."""
    im = _porcelain_canvas()
    draw_text_top_mid(im, W / 2, 18, "个人健康", 20, "#0F172A", bold=True)
    draw_text_top_mid(im, W / 2, 44, "在线 · 14:50 · 周期12-15", 11, "#059669", bold=True)

    # Hero diet card (y=68..236)
    draw_rr(im, (10, 68, 202, 236), 22, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xD4E2DA))
    draw_text_tl(im, 22, 78, "今日饮食 · 高碳日", 13, "#059669", bold=True)
    draw_text_tr(im, 190, 78, "明细 ›", 12, "#0284C7", bold=True)
    draw_text_tl(im, 22, 100, "1620", 34, "#0F172A", bold=True)
    draw_text_tl(im, 114, 118, "余 kcal", 13, "#64748B")
    draw_rr(im, (22, 148, 190, 156), 4, fill=hex_rgba(0xE2E8F0))
    draw_rr(im, (22, 148, 132, 156), 4, fill=hex_rgba(0x10B981))
    draw_text_tl(im, 22, 166, "蛋98  碳184  脂46", 13, "#334155")
    # Dedicated full-width last-meal bar (v0.5.10: always shows elapsed since last meal!)
    draw_rr(im, (18, 194, 194, 224), 12, fill=hex_rgba(0xECFDF5))
    draw_text_center(im, 106, 209, "已680卡 · 1时48分前 ›", 12, "#047857", bold=True)

    # Side-by-side Supplements/Water + Sleep tiles (y=246..364)
    draw_rr(im, (10, 246, 102, 364), 20, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xBAE6FD))
    draw_text_tl(im, 20, 256, "补剂 & 水", 12, "#0284C7", bold=True)
    draw_text_tl(im, 20, 280, "水 ×5", 20, "#0369A1", bold=True)
    draw_text_tl(im, 20, 310, "补剂 2/3", 13, "#059669", bold=True)
    draw_text_tl(im, 20, 334, "点按打卡 ›", 11, "#64748B")

    draw_rr(im, (110, 246, 202, 364), 20, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xC7D2FE))
    draw_text_tl(im, 120, 256, "昨晚睡眠", 12, "#4F46E5", bold=True)
    draw_text_tl(im, 120, 280, "7.6h", 22, "#0F172A", bold=True)
    draw_text_tl(im, 120, 310, "深睡 24%", 13, "#475569")
    draw_text_tl(im, 120, 334, "静58 · 压42", 11, "#64748B")

    # Cookbook 2-line preview card (y=374..468)
    draw_rr(im, (10, 374, 202, 468), 20, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xFDE68A))
    draw_text_tl(im, 22, 384, "今日推荐菜谱", 13, "#B45309", bold=True)
    draw_text_tr(im, 190, 384, "全部 ›", 12, "#0284C7", bold=True)
    draw_text_tl(im, 22, 410, "· 番茄牛腩罗宋汤", 14, "#0F172A", bold=True)
    draw_text_tl(im, 22, 436, "· 东北酸菜炖五花肉", 14, "#0F172A", bold=True)

    draw_text_top_mid(im, W / 2, 484, "150ms 静默同步", 11, "#64748B")
    return clip_pill(im)


def _draw_focus_chrome(im: Image.Image, title: str, sub: str, active_tab: int) -> None:
    draw_text_top_mid(im, W / 2, 18, title, 20, "#0F172A", bold=True)
    draw_text_top_mid(im, W / 2, 44, sub, 11, "#64748B")

    # Flat full-width 3-tab bar (y=66..110, w=192)
    draw_rr(im, (10, 66, 202, 110), 22, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xD4E2DA))
    tab_defs = [("番茄", 0xE11D48), ("拉伸", 0x059669), ("壶铃", 0xEA580C)]
    for i, (lbl, col) in enumerate(tab_defs):
        tx = 14 + i * 62
        if i == active_tab:
            draw_rr(im, (tx, 70, tx + 60, 106), 18, fill=hex_rgba(col))
            draw_text_center(im, tx + 30, 88, lbl, 14, "#FFFFFF", bold=True)
        else:
            draw_text_center(im, tx + 30, 88, lbl, 14, "#475569", bold=True)

    draw_text_top_mid(im, W / 2, 486, "番茄2 · 拉伸3 · 壶铃1", 11, "#64748B")


def render_rpk_focus_pomodoro() -> Image.Image:
    """band-focus-rpk v0.2.7 — Pomodoro tab with lightweight amber stress whisper."""
    im = _porcelain_canvas()
    _draw_focus_chrome(im, "专注番茄", "在线 · 久坐42分 · 压66", 0)

    # NOW card
    draw_rr(im, (10, 120, 202, 198), 20, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xFECDD3))
    draw_text_tl(im, 22, 130, "关联 NOW", 13, "#E11D48", bold=True)
    draw_text_tr(im, 190, 131, "今日 2 个", 12, "#64748B", bold=True)
    draw_text_tl(im, 22, 152, "整理 3 轴步态标定与\n续航审计报告", 14, "#0F172A", bold=True, spacing=3)

    # Timer card with lightweight stress whisper (NO extra stress card!)
    draw_rr(im, (10, 208, 202, 344), 24, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xD4E2DA))
    draw_text_center(im, W / 2, 250, "15:00", 46, "#0F172A", bold=True)
    draw_text_top_mid(im, W / 2, 286, "上次 92分(S) · 较均值 +6分", 12, "#059669", bold=True)
    draw_text_top_mid(im, W / 2, 308, "压66偏紧 · 建议15分轻量任务", 12, "#D97706", bold=True)

    # Duration pills (15m auto-highlighted!)
    for i, m in enumerate([15, 25, 50]):
        px = 10 + i * 66
        on = m == 15
        draw_rr(
            im,
            (px, 356, px + 60, 396),
            20,
            fill=hex_rgba(0xFFE4E6 if on else 0xFFFFFF),
            outline=hex_rgba(0xFB7185 if on else 0xCBD5E1),
        )
        draw_text_center(im, px + 30, 376, f"{m}分", 14, "#BE123C" if on else "#475569", bold=True)

    # Primary CTA
    draw_rr(im, (20, 412, 192, 464), 26, fill=hex_rgba(0xE11D48))
    draw_text_center(im, W / 2, 438, "开始专注", 17, "#FFFFFF", bold=True)
    return clip_pill(im)


def render_rpk_focus_break() -> Image.Image:
    """band-focus-rpk v0.2.7 — 3-Axis 20Hz Calibrated Walking Gait Stretch."""
    im = _porcelain_canvas()
    _draw_focus_chrome(im, "起身拉伸", "在线 · 久坐58分 · 压42", 1)

    draw_rr(im, (10, 124, 202, 392), 22, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xD4E2DA))
    draw_text_tl(im, 22, 138, "第 3/4 步", 14, "#059669", bold=True)
    draw_text_tr(im, 190, 139, "3轴20Hz", 12, "#0284C7", bold=True)
    draw_text_top_mid(im, W / 2, 174, "走动并接杯水", 19, "#0F172A", bold=True)
    draw_text_center(im, W / 2, 238, "00:46", 46, "#059669", bold=True)
    draw_text_top_mid(im, W / 2, 282, "第3步已走 18 步 · 步态已确认", 12, "#334155", bold=True)

    draw_rr(im, (24, 316, 188, 348), 16, fill=hex_rgba(0xDCFCE7))
    draw_text_center(im, W / 2, 332, "实测: 走动步态 · 18步", 13, "#047857", bold=True)
    draw_text_top_mid(im, W / 2, 360, "换节长+短双震 · 兼容端杯走", 11, "#64748B")

    draw_rr(im, (20, 412, 192, 460), 24, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xFDA4AF))
    draw_text_center(im, W / 2, 436, "取消拉伸", 15, "#BE123C", bold=True)
    return clip_pill(im)


def render_rpk_focus_kettlebell() -> Image.Image:
    """band-focus-rpk v0.2.7 — Daily 2-min Kettlebell 3-Axis 20Hz Rep Counter."""
    im = _porcelain_canvas()
    _draw_focus_chrome(im, "每日壶铃", "在线 · 状态良好 · 压42", 2)

    draw_rr(im, (10, 124, 202, 392), 22, fill=hex_rgba(0xFFFFFF), outline=hex_rgba(0xFED7AA))
    draw_text_tl(im, 22, 138, "16kg · 01:12", 14, "#EA580C", bold=True)
    draw_text_tr(im, 190, 139, "3轴20Hz", 12, "#0284C7", bold=True)
    draw_text_center(im, W / 2, 224, "28", 58, "#EA580C", bold=True)
    draw_text_top_mid(im, W / 2, 272, "次 · 448 kg", 15, "#475569", bold=True)

    draw_rr(im, (28, 312, 184, 346), 17, fill=hex_rgba(0xFFEDD5))
    draw_text_center(im, W / 2, 329, "峰2.9g · 频23/分", 13, "#C2410C", bold=True)
    draw_text_top_mid(im, W / 2, 360, "g0=9.30 标定 · 每下短震确认", 11, "#64748B")

    draw_rr(im, (20, 412, 192, 462), 25, fill=hex_rgba(0x059669))
    draw_text_center(im, W / 2, 437, "结束并保存记录", 16, "#FFFFFF", bold=True)
    return clip_pill(im)


# ==================== SLEEK MI BAND 11 PILL DEVICE FRAME ====================

def frame_band11(screen: Image.Image) -> Image.Image:
    """Wrap a 212x520 pill screen in a refined matte-titanium Mi Band 11 bezel with shadow."""
    pad = 28
    bezel = 12
    fw = W + bezel * 2 + pad * 2
    fh = H + bezel * 2 + pad * 2
    canvas = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))

    sh = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    sd.rounded_rectangle(
        (pad, pad + 10, fw - pad, fh - pad + 6),
        radius=R_PILL + bezel,
        fill=(15, 23, 42, 68),
    )
    sh = sh.filter(ImageFilter.GaussianBlur(14))
    canvas.alpha_composite(sh)

    draw_rr(
        canvas,
        (pad - 2, pad - 2, fw - pad + 2, fh - pad + 2),
        R_PILL + bezel + 2,
        fill=(203, 213, 225, 255),
        outline=(148, 163, 184, 255),
        width=2,
    )
    draw_rr(
        canvas,
        (pad + 2, pad + 2, fw - pad - 2, fh - pad - 2),
        R_PILL + bezel - 2,
        fill=(15, 23, 42, 255),
    )

    sx = pad + bezel
    sy = pad + bezel
    canvas.alpha_composite(screen, (sx, sy))

    gl = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
    gd = ImageDraw.Draw(gl)
    gd.rounded_rectangle(
        (sx - 1, sy - 1, sx + W, sy + H),
        radius=R_PILL + 1,
        outline=(255, 255, 255, 42),
        width=1,
    )
    canvas.alpha_composite(gl)
    return canvas


def compose_gallery(
    title: str,
    subtitle: str,
    items: list[tuple[Image.Image, str, str]],
    out_path: Path,
    dark_stage: bool = False,
) -> None:
    framed = [frame_band11(img) for img, _, _ in items]
    bw, bh = framed[0].size
    gap = 12 if len(framed) >= 3 else 24
    margin_x = 36 if len(framed) >= 3 else 68
    header_h = 84
    footer_h = 68

    total_w = margin_x * 2 + bw * len(framed) + gap * (len(framed) - 1)
    total_h = header_h + bh + footer_h

    bg_top = (15, 23, 42) if dark_stage else (241, 245, 249)
    bg_bot = (2, 6, 23) if dark_stage else (226, 232, 240)
    stage = Image.new("RGBA", (total_w, total_h), (*bg_top, 255))
    px = stage.load()
    for y in range(total_h):
        t = y / max(1, total_h - 1)
        r = int(bg_top[0] * (1 - t) + bg_bot[0] * t)
        g = int(bg_top[1] * (1 - t) + bg_bot[1] * t)
        b = int(bg_top[2] * (1 - t) + bg_bot[2] * t)
        for x in range(total_w):
            px[x, y] = (r, g, b, 255)

    t_col = "#F8FAFC" if dark_stage else "#0F172A"
    s_col = "#94A3B8" if dark_stage else "#475569"
    draw_text_top_mid(stage, total_w / 2, 20, title, 24, t_col, bold=True)
    draw_text_top_mid(stage, total_w / 2, 54, subtitle, 14, s_col, bold=False)

    for idx, (fimg, (_, cap, sub)) in enumerate(zip(framed, items)):
        x = margin_x + idx * (bw + gap)
        y = header_h
        stage.alpha_composite(fimg, (x, y))
        cx = x + bw / 2
        draw_text_top_mid(stage, cx, y + bh + 2, cap, 15, t_col, bold=True)
        draw_text_top_mid(stage, cx, y + bh + 25, sub, 12, s_col, bold=False)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    stage.convert("RGB").save(out_path, format="PNG", optimize=True)
    print(f"Rendered {out_path} ({total_w}x{total_h}, {out_path.stat().st_size} bytes)")


def main() -> None:
    compose_gallery(
        title="个人中枢 v4.15 · 晨雾瓷白交互表盘（v1.6.0）",
        subtitle="Xiaomi Smart Band 11 (212×520) · 顶弧实时电量环 · 心/氧/步 3 项胶囊 · 智能静息血氧 · 轻压力底弧",
        items=[
            (render_wf_home(alert_mode=False, high_stress=False, bat_pct=96), "主表盘 · 静谧 NOW 态", "顶弧96%翠青满电 · 心/氧/步清爽3项"),
            (render_wf_home(alert_mode=True, high_stress=True, bat_pct=42), "主表盘 · 待我红警 + 42%电量", "顶弧42%琥珀半弧 · 底弧轻提示需放松"),
            (render_wf_wb_needsme(), "WorkBench · 腕上拍板", "精简提炼推荐方案 · 防误触按钮"),
            (render_wf_wb_task_detail(), "WorkBench · 任务详情", "全文展示 · 一键设 NOW / 完成 / 推迟"),
        ],
        out_path=OUT_DIR / "hero-watchface.png",
        dark_stage=False,
    )

    compose_gallery(
        title="表盘内置「个人健康」交互中枢（v4.15）",
        subtitle="睡眠生物日跨午夜饮食 + 距上次进食计时 · 喝水 ×8 & 5s 撤销 · SleepDetails v6 + 轻量压力",
        items=[
            (render_wf_health_supp_water(), "喝水 ×8 & 补剂 5s 撤销", "常驻水蓝喝水卡 · 5 秒内再点可撤销"),
            (render_wf_health_diet(), "生物日饮食 & 距上次计时", "全天候显示距上次进食 · 跨午夜不断档"),
            (render_wf_health_meal_detail(), "单餐热量 & 等价运动量", "按体重 MET 换算慢跑 / 踢球 / 快走分钟"),
            (render_wf_health_body(), "睡眠与实时体征", "v6 睡眠分期 + 轻压力 + 90m静息血氧"),
        ],
        out_path=OUT_DIR / "health-hub.png",
        dark_stage=False,
    )

    compose_gallery(
        title="晨雾瓷白 Vela 快应用套件（v1.6.0）",
        subtitle="全量浅色无 Dark Mode · <1.8KB RPK 极简同步 · 150ms 自动回退 · 3 轴 20Hz 步态拉伸与每日壶铃",
        items=[
            (render_rpk_health_porcelain(), "个人健康 v0.5.10", "生物日饮食与距上次计时 · 就地运动量换算"),
            (render_rpk_focus_pomodoro(), "专注起身 · 番茄钟", "关联 NOW · 轻压力建议 15 分轻任务"),
            (render_rpk_focus_break(), "专注起身 · 3轴步态拉伸", "换节双震 · 兼容端杯走步态核验"),
            (render_rpk_focus_kettlebell(), "专注起身 · 每日壶铃", "2 分钟 3 轴 20Hz 峰谷自动计次"),
        ],
        out_path=OUT_DIR / "quickapps-companion.png",
        dark_stage=False,
    )


if __name__ == "__main__":
    main()
