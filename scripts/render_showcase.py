"""Render 1:1 pixel-accurate Xiaomi Smart Band 11 (212x520) device-framed showcase galleries.

Uses the real 4x-supersampled WatchFace V2 backgrounds (`miband_sync/wf_assets/bg_*.png`)
and exact LVGL widget coordinates from `watchface_builder.py` plus both Vela QuickApps,
populated with clean, anonymized demonstration data for the public README.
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


# ==================== WATCHFACE SCREENS (EXACT v4.2 PIXEL COORDS) ====================

def render_wf_home(alert_mode: bool = False) -> Image.Image:
    bg_name = "bg_home_alert.png" if alert_mode else "bg_home_calm.png"
    im = Image.open(ASSETS / bg_name).convert("RGBA")

    # Top dome date & editorial two-tone clock
    draw_text_top_mid(im, W / 2, 17, "12/13 周日", 15, "#334155", bold=True)
    draw_text_top_mid(im, W / 2 - 44, 34, "09", 52, "#0F172A", bold=True)
    draw_text_top_mid(im, W / 2, 30, ":", 48, "#0284C7", bold=True)
    draw_text_top_mid(im, W / 2 + 44, 34, "42", 52, "#1D4ED8", bold=True)
    draw_text_top_mid(im, W / 2, 108, "94% · 心64 · 4820步", 14, "#334155", bold=False)

    # Module 1: Health porcelain card (x=8, y=144, w=196, h=164)
    ox, oy = 8, 144
    draw_rr(im, (ox + 12, oy + 12, ox + 78, oy + 38), 13, fill=hex_rgba(0xD1FAE5))
    draw_text_center(im, ox + 45, oy + 25, "高碳日", 14, "#047857", bold=True)

    draw_rr(im, (ox + 96, oy + 12, ox + 184, oy + 38), 13, fill=hex_rgba(0xFEF3C7))
    draw_text_center(im, ox + 140, oy + 25, "补剂 2/3", 14, "#B45309", bold=True)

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
        draw_text_top_mid(im, wx + 98, wy + 130, "NOW: 补齐 Sleep v6 单测", 13, "#9F1239", bold=False)
    else:
        draw_rr(im, (wx + 14, wy + 14, wx + 112, wy + 40), 13, fill=hex_rgba(0x2563EB))
        draw_text_center(im, wx + 63, wy + 27, "★ 当前 NOW", 13, "#FFFFFF", bold=True)
        draw_rr(im, (wx + 134, wy + 14, wx + 184, wy + 40), 13, fill=hex_rgba(0xDBEAFE))
        draw_text_center(im, wx + 159, wy + 27, "置顶", 13, "#1D4ED8", bold=True)
        draw_text_tl(
            im,
            wx + 16,
            wy + 48,
            "补齐 SleepDetails v6\n二进制解析与自动回填\n单元测试用例",
            16,
            "#0F172A",
            bold=True,
            spacing=5,
        )
        draw_text_top_mid(im, wx + 98, wy + 130, "进行1 · 可做6", 13, "#475569", bold=False)

    draw_text_top_mid(im, wx + 98, wy + 156, "同步09:40 · 静58", 12, "#64748B", bold=False)
    return clip_pill(im)


def _draw_detail_chrome(im: Image.Image, hdr: str, hdr_color: str, pg: str, tabs: list[str], active_tab: int, apex: str) -> None:
    draw_text_top_mid(im, W / 2, 10, "09:42", 14, "#0F172A", bold=True)
    draw_rr(im, (24, 34, 188, 78), 22, fill=hex_rgba(0xFFFFFF, 242), outline=hex_rgba(0xCBD5E1, 200))
    draw_text_center(im, 106, 56, "< 返回表盘", 16, "#0F172A", bold=True)
    draw_text_tl(im, 14, 83, hdr, 16, hdr_color, bold=True)
    draw_text_tr(im, W - 14, 85, pg, 14, "#64748B", bold=False)

    # Bottom dock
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
    draw_text_tr(im, 188, py + 13, "12-15", 12, "#64748B")
    draw_text_tl(im, 24, py + 36, "补齐 SleepDetails v6\n二进制解析与回填单测", 16, "#0F172A", bold=True, spacing=4)
    draw_text_tl(im, 24, py + 104, "下一步：验证午睡与分段\n时长累加边界条件", 13, "#475569", spacing=3)

    draw_rr(im, (10, py + 172, 202, py + 220), 24, fill=hex_rgba(0x2563EB))
    draw_text_center(im, 106, py + 196, "★ 设为 NOW", 16, "#FFFFFF", bold=True)

    draw_rr(im, (10, py + 232, 98, py + 276), 22, fill=hex_rgba(0x16A34A))
    draw_checkmark(im, 34, py + 254, size=5.0, color="#FFFFFF", width=2)
    draw_text_center(im, 60, py + 254, "完成", 14, "#FFFFFF", bold=True)

    draw_rr(im, (114, py + 232, 202, py + 276), 22, fill=hex_rgba(0xFFFFFF, 240), outline=hex_rgba(0xCBD5E1, 220))
    draw_text_center(im, 158, py + 254, "之后做", 14, "#475569", bold=True)
    return clip_pill(im)


def render_wf_health_supp() -> Image.Image:
    im = Image.open(ASSETS / "bg_detail.png").convert("RGBA")
    _draw_detail_chrome(im, "补剂打卡 2/3", "#0F172A", "1/1", ["补剂", "饮食", "体征"], 0, "电94% · 同步09:40")

    py = 112
    items = [
        ("维生素 D3", "2000 IU · 随餐", True),
        ("复合维生素 B 族", "1粒 · 晨起", True),
        ("高纯度深海鱼油", "2000mg · 晚餐", False),
    ]
    for i, (name, dose, taken) in enumerate(items):
        y = py + 2 + i * 74
        if taken:
            draw_rr(im, (10, y, 202, y + 66), 18, fill=hex_rgba(0xECFDF5), outline=hex_rgba(0x10B981, 190))
            draw_rr(im, (166, y + 19, 194, y + 47), 14, fill=hex_rgba(0x10B981))
            draw_checkmark(im, 180, y + 33, size=5.5, color="#FFFFFF", width=2)
            nc, dc = "#047857", "#059669"
        else:
            draw_rr(im, (10, y, 202, y + 66), 18, fill=hex_rgba(0xFFFFFF, 244), outline=hex_rgba(0xCBD5E1, 200))
            draw_rr(im, (166, y + 19, 194, y + 47), 14, fill=hex_rgba(0xF1F5F9), outline=hex_rgba(0x94A3B8, 180))
            nc, dc = "#0F172A", "#64748B"
        draw_text_tl(im, 24, y + 11, name, 16, nc, bold=True)
        draw_text_tl(im, 24, y + 37, dose, 13, dc, bold=False)

    draw_rr(im, (10, py + 236, 98, py + 272), 18, fill=hex_rgba(0xFFFFFF, 240), outline=hex_rgba(0xCBD5E1, 200))
    draw_text_center(im, 54, py + 254, "‹ 上页", 14, "#334155", bold=True)
    draw_rr(im, (114, py + 236, 202, py + 272), 18, fill=hex_rgba(0xFFFFFF, 240), outline=hex_rgba(0xCBD5E1, 200))
    draw_text_center(im, 158, py + 254, "下页 ›", 14, "#334155", bold=True)
    return clip_pill(im)


def render_wf_health_diet() -> Image.Image:
    im = Image.open(ASSETS / "bg_detail.png").convert("RGBA")
    _draw_detail_chrome(im, "饮食与菜谱", "#0F172A", "高碳日", ["补剂", "饮食", "体征"], 1, "电94% · 同步09:40")

    py = 112
    # Calorie + 3 macro bars card
    draw_rr(im, (10, py + 2, 202, py + 158), 22, fill=hex_rgba(0xFFFFFF, 246), outline=hex_rgba(0xBFDBFE, 210))
    draw_text_tl(im, 24, py + 12, "今日剩余热量", 13, "#64748B")
    draw_text_tl(im, 24, py + 32, "1620 kcal", 24, "#0F172A", bold=True)

    bars = [
        ("蛋", "余98g", 0.68, 0x10B981),
        ("碳", "余184g", 0.74, 0x3B82F6),
        ("脂", "余46g", 0.56, 0xF59E0B),
    ]
    for i, (k, val, frac, col) in enumerate(bars):
        by = py + 76 + i * 25
        draw_text_tl(im, 24, by, k, 13, "#334155", bold=True)
        draw_rr(im, (46, by + 5, 134, by + 13), 4, fill=hex_rgba(0xE2E8F0))
        draw_rr(im, (46, by + 5, 46 + int(88 * frac), by + 13), 4, fill=hex_rgba(col))
        draw_text_tr(im, 190, by, val, 12, "#475569")

    # Family cookbook card
    draw_rr(im, (10, py + 168, 202, py + 306), 22, fill=hex_rgba(0xFFFFFF, 246), outline=hex_rgba(0xFDE68A, 220))
    draw_text_tl(im, 24, py + 180, "家庭菜谱", 14, "#B45309", bold=True)
    draw_text_tr(im, 188, py + 181, "换一组 ›", 13, "#2563EB", bold=True)
    draw_text_tl(im, 24, py + 208, "· 番茄牛腩罗宋汤", 15, "#0F172A", bold=True)
    draw_text_tl(im, 24, py + 246, "· 东北酸菜炖五花肉", 15, "#0F172A", bold=True)
    return clip_pill(im)


def render_wf_health_body() -> Image.Image:
    im = Image.open(ASSETS / "bg_detail.png").convert("RGBA")
    _draw_detail_chrome(im, "睡眠与体征", "#0F172A", "实时", ["补剂", "饮食", "体征"], 2, "电94% · 同步09:40")

    py = 112
    # Sleep card
    draw_rr(im, (10, py + 2, 202, py + 128), 22, fill=hex_rgba(0xFFFFFF, 246), outline=hex_rgba(0xC7D2FE, 220))
    draw_text_tl(im, 24, py + 13, "昨晚睡眠", 14, "#4F46E5", bold=True)
    draw_text_tr(im, 188, py + 13, "71.4kg", 13, "#64748B")
    draw_text_tl(im, 24, py + 40, "7.6 小时", 26, "#0F172A", bold=True)
    draw_text_tl(im, 24, py + 88, "深睡24% · 静息58", 14, "#475569")

    # 2x2 real-time vitals tiles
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


# ==================== DARK VELA QUICKAPP SCREENS ====================

def render_rpk_health() -> Image.Image:
    im = Image.new("RGBA", (W, H), hex_rgba(0x000000))
    draw_text_top_mid(im, W / 2, 42, "个人健康", 22, "#F8FAFC", bold=True)
    draw_text_top_mid(im, W / 2, 72, "在线 · 09:40", 13, "#34D399")

    cards = [
        ("饮食 · 高碳日", "余 1620 kcal", "蛋98  碳184  脂46", 0x064E3B, 0x10B981),
        ("补剂打卡", "已完成 2 / 3", "待服：高纯度深海鱼油", 0x451A03, 0xF59E0B),
        ("昨晚睡眠", "7.6 小时", "深睡 24% · 静息 58 bpm", 0x1E1B4B, 0x818CF8),
        ("家庭菜谱", "今日推荐 5 道", "罗宋汤 · 酸菜炖五花肉", 0x1E293B, 0x38BDF8),
    ]
    for i, (t1, big, sub, bg, bdr) in enumerate(cards):
        y = 100 + i * 94
        draw_rr(im, (10, y, 202, y + 84), 20, fill=hex_rgba(bg, 220), outline=hex_rgba(bdr, 180))
        draw_text_tl(im, 22, y + 10, t1, 13, "#CBD5E1", bold=True)
        draw_text_tl(im, 22, y + 30, big, 19, "#FFFFFF", bold=True)
        draw_text_tl(im, 22, y + 57, sub, 12, "#94A3B8")
    return clip_pill(im)


def render_rpk_workbench() -> Image.Image:
    im = Image.new("RGBA", (W, H), hex_rgba(0x000000))
    draw_text_top_mid(im, W / 2, 42, "WorkBench", 22, "#F8FAFC", bold=True)
    draw_text_top_mid(im, W / 2, 72, "在线 · 09:40", 13, "#38BDF8")

    # Needs-me red alert card
    draw_rr(im, (10, 98, 202, 202), 20, fill=hex_rgba(0x3B0A18), outline=hex_rgba(0xF43F5E, 220))
    draw_text_tl(im, 22, 108, "待我 · 拍板", 13, "#FDA4AF", bold=True)
    draw_text_tl(im, 22, 128, "家庭网关端口收敛策略", 15, "#FFFFFF", bold=True)
    draw_text_tl(im, 22, 152, "推荐：保留内网回环映射", 12, "#FDE68A")
    draw_text_tl(im, 22, 176, "点按去拍板 ›", 12, "#FB7185", bold=True)

    # NOW card
    draw_rr(im, (10, 212, 202, 304), 20, fill=hex_rgba(0x0F254A), outline=hex_rgba(0x3B82F6, 220))
    draw_text_tl(im, 22, 222, "NOW 焦点", 13, "#93C5FD", bold=True)
    draw_text_tl(im, 22, 242, "补齐 SleepDetails v6\n解析与回填单测", 15, "#FFFFFF", bold=True, spacing=3)
    draw_text_tl(im, 22, 282, "点开可完成 / 清空", 11, "#60A5FA")

    # 3-stat row
    stats = [("1", "进行中", 0x1E3A8A), ("1", "待我", 0x7F1D1D), ("6", "待办", 0x1E293B)]
    for i, (num, lbl, bg) in enumerate(stats):
        sx = 10 + i * 66
        draw_rr(im, (sx, 314, sx + 60, 368), 16, fill=hex_rgba(bg))
        draw_text_center(im, sx + 30, 332, num, 18, "#FFFFFF", bold=True)
        draw_text_center(im, sx + 30, 354, lbl, 11, "#CBD5E1")

    # Next task card
    draw_text_tl(im, 14, 378, "高优待办", 13, "#94A3B8", bold=True)
    draw_rr(im, (10, 400, 202, 476), 18, fill=hex_rgba(0x111827), outline=hex_rgba(0x334155))
    draw_text_tl(im, 22, 410, "P1", 12, "#F87171", bold=True)
    draw_text_tr(im, 188, 410, "READY", 11, "#64748B")
    draw_text_tl(im, 22, 430, "升级离线队列自动回传\n与防抖节流策略", 14, "#F1F5F9", spacing=3)
    return clip_pill(im)


# ==================== SLEEK MI BAND 11 PILL DEVICE FRAME ====================

def frame_band11(screen: Image.Image) -> Image.Image:
    """Wrap a 212x520 pill screen in a refined matte-titanium Mi Band 11 bezel with shadow."""
    pad = 28
    bezel = 12
    fw = W + bezel * 2 + pad * 2
    fh = H + bezel * 2 + pad * 2
    canvas = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))

    # Soft studio drop shadow
    sh = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    sd.rounded_rectangle(
        (pad, pad + 10, fw - pad, fh - pad + 6),
        radius=R_PILL + bezel,
        fill=(15, 23, 42, 68),
    )
    sh = sh.filter(ImageFilter.GaussianBlur(14))
    canvas.alpha_composite(sh)

    # Outer metallic rim
    draw_rr(
        canvas,
        (pad - 2, pad - 2, fw - pad + 2, fh - pad + 2),
        R_PILL + bezel + 2,
        fill=(203, 213, 225, 255),
        outline=(148, 163, 184, 255),
        width=2,
    )
    # Deep obsidian glass bezel
    draw_rr(
        canvas,
        (pad + 2, pad + 2, fw - pad - 2, fh - pad - 2),
        R_PILL + bezel - 2,
        fill=(15, 23, 42, 255),
    )

    # Paste active AMOLED pill screen
    sx = pad + bezel
    sy = pad + bezel
    canvas.alpha_composite(screen, (sx, sy))

    # Subtle specular rim highlight on top glass arc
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
        title="个人中枢 v4.2 · 晨雾瓷白交互表盘",
        subtitle="Xiaomi Smart Band 11 (212×520) · Lua + LVGL · 4× 超采样底图 · 满屏圆弧利用",
        items=[
            (render_wf_home(alert_mode=False), "主表盘 · 静谧 NOW 态", "待我清零后 NOW 焦点自动置顶"),
            (render_wf_home(alert_mode=True), "主表盘 · 待我红警态", "有待拍板事项自动切换玫瑰红警示"),
            (render_wf_wb_needsme(), "WorkBench · 腕上拍板", "精简提炼推荐方案 · 防误触按钮"),
            (render_wf_wb_task_detail(), "WorkBench · 任务详情", "全文展示 · 一键设 NOW / 完成 / 推迟"),
        ],
        out_path=OUT_DIR / "hero-watchface.png",
        dark_stage=False,
    )

    compose_gallery(
        title="表盘内置「个人健康」三页签交互中枢",
        subtitle="离线可点按补剂打卡 · 营养余额与家庭菜谱 · SleepDetails v6 昨晚睡眠 + 实时传感器",
        items=[
            (render_wf_health_supp(), "补剂一键打卡", "点按即勾选并排队同步至 NAS"),
            (render_wf_health_diet(), "饮食与家庭菜谱", "剩余热量/三宏量进度条 + 菜谱翻页"),
            (render_wf_health_body(), "睡眠与实时体征", "v6 睡眠分期 + 心率/血氧/步数/千卡"),
        ],
        out_path=OUT_DIR / "health-hub.png",
        dark_stage=False,
    )

    compose_gallery(
        title="双定制 Vela 快应用（支持 0.45s 静默同步自动退回表盘）",
        subtitle="BT Classic SPP 直连 NAS · 变化检测触发同步 · 手动打开常驻交互",
        items=[
            (render_rpk_health(), "个人健康 v0.3.4", "5 页面完整健康管理与打卡回传"),
            (render_rpk_workbench(), "WorkBench v0.1.7", "待我处理拍板 + NOW 焦点 + 高优待办"),
        ],
        out_path=OUT_DIR / "quickapps-companion.png",
        dark_stage=True,
    )


if __name__ == "__main__":
    main()
