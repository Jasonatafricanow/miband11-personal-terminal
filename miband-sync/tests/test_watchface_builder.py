"""Unit tests for pure-Python WatchFace V2 Lua compiler."""

from __future__ import annotations

import struct
from pathlib import Path

from miband_sync.watchface_builder import (
    build_band11_probe_watchface,
    build_dashboard_watchface,
)


def test_build_band11_probe_watchface_binary_layout(tmp_path: Path) -> None:
    out = build_band11_probe_watchface(tmp_path / "probe.face", wf_id="167299011")
    d = out.read_bytes()
    assert d[:4] == b"\x5a\xa5\x34\x12"
    assert struct.unpack_from("<I", d, 0x10)[0] == 0x800
    assert struct.unpack_from("<H", d, 0x1C)[0] == 1
    assert d[0x28:0x68].split(b"\x00", 1)[0] == b"167299011"
    assert d[0x68:0xA8].split(b"\x00", 1)[0] == b"LuaProbe11"

    preview_off = struct.unpack_from("<I", d, 0x20)[0]
    assert preview_off > 0x120
    # Sec0 count=1 @ 0x100, Sec5 count=1 @ 0x110
    assert struct.unpack_from("<II", d, 0xB0) == (1, 0x100)
    assert struct.unpack_from("<II", d, 0xD8) == (1, 0x110)

    # Elem0 points to (idx=0, type=5)
    e0_off, e0_len = struct.unpack_from("<II", d, 0x108)
    assert e0_len == 16
    assert d[e0_off : e0_off + 4] == bytes([0, 0, 0, 5])

    # Sec5[0] holds lua/main.lua
    s5_off, s5_len = struct.unpack_from("<II", d, 0x118)
    n = struct.unpack_from("<I", d, s5_off)[0] & 0xFFFFFF
    name_len = d[s5_off + 3]
    name = d[s5_off + 20 : s5_off + 20 + name_len]
    assert name == b"lua/main.lua"
    body = d[s5_off + 20 + name_len : s5_off + 20 + name_len + n]
    assert b"BAND 11 LUA OK" in body
    assert s5_len == 20 + name_len + n

    # Preview block matches 212x520 uncompressed indexed
    w, h, plen = struct.unpack_from("<HHI", d, preview_off + 4)
    assert (w, h) == (212, 520)
    assert preview_off + 12 + plen == len(d)


def test_build_dashboard_watchface_with_live_seeds(tmp_path: Path) -> None:
    health = {
        "updatedAt": "03:20",
        "diet": {
            "date": "2026-12-13",
            "carb": "高碳",
            "remKcal": 3186,
            "intakeKcal": 0,
            "targetKcal": 3186,
            "remP": 180,
            "remC": 360,
            "remF": 80,
            "meals": [
                {"slot": "晚餐", "name": "清炖羊肉", "g": 120, "kcal": 242, "runMin": 24, "ballMin": 28, "walkMin": 52},
            ],
        },
        "supplements": [
            {"name": "一水肌酸", "dose": "5g", "taken": False, "fullName": "一水肌酸 (Creatine)"},
            {"name": "鱼油", "dose": "2000mg", "taken": True, "fullName": "高纯度鱼油"},
        ],
        "recipes": {"cookbook": [{"name": "酸菜炖冻豆腐"}, {"name": "芹菜炒香干"}]},
        "sleep": {"hours": 7.5, "deepPct": 24, "rhr": 62, "weightKg": 73.8},
    }
    wb = {
        "updatedAt": "03:20",
        "counts": {"doing": 6, "needsMe": 1, "activeNext": 34},
        "needsMeItems": [
            {
                "id": "hum-1",
                "itemType": "human_action",
                "kind": "拍板",
                "title": "收回暴露端口",
                "digest": "确认 8791 取舍",
                "rec": "推荐：留 8791",
            }
        ],
        "nowSlot": {"id": "t-1", "title": "吃透核心项目代码"},
        "items": [
            {"id": "t-1", "prio": 1, "title": "吃透核心项目代码"},
            {"id": "t-2", "prio": 2, "title": "少儿医保缴费"},
        ],
    }
    out = build_dashboard_watchface(tmp_path / "hub.face", health_summary=health, wb_summary=wb, wf_id="167299106")
    d = out.read_bytes()
    assert d[:4] == b"\x5a\xa5\x34\x12"
    assert d[0x28:0x68].split(b"\x00", 1)[0] == b"167299106"
    assert d[0x68:0xA8].split(b"\x00", 1)[0] == "个人中枢".encode("utf-8")
    # 9 section-5 files: main.lua + 2 seeds + 3 porcelain PNG backgrounds + 3 battery arc overlays
    assert struct.unpack_from("<II", d, 0xD8) == (9, 0x110)
    assert "rem_kcal=3186".encode("utf-8") in d
    assert "meal_count=1".encode("utf-8") in d
    assert "m1=晚餐|清炖羊肉|120|242|24|28|52".encode("utf-8") in d
    assert "消耗这份热量约需".encode("utf-8") in d
    assert "s1=一水肌酸|5g|0|一水肌酸 (Creatine)".encode("utf-8") in d
    assert "nm1=拍板|收回暴露端口|确认 8791 取舍|推荐：留 8791|hum-1|human_action".encode("utf-8") in d
    assert b"lua/bg_home_calm.png" in d
    assert b"lua/bg_home_alert.png" in d
    assert b"lua/bg_detail.png" in d
    assert b"\x89PNG\r\n\x1a\n" in d


def test_dashboard_lua_stays_under_lua_200_local_limit() -> None:
    import re
    from miband_sync.watchface_builder import DASHBOARD_LUA_SOURCE

    top_locals = [
        line for line in DASHBOARD_LUA_SOURCE.splitlines() if re.match(r"^local\s+", line)
    ]
    assert len(top_locals) < 190, f"Lua chunk has {len(top_locals)} top-level locals (Lua limit is 200)"


def test_dashboard_lua_uses_25s_poll_and_on_demand_undo_timer() -> None:
    from miband_sync.watchface_builder import DASHBOARD_LUA_SOURCE

    assert "period = 25000" in DASHBOARD_LUA_SOURCE
    assert "MUI.poll_tmr = lvgl.Timer(" in DASHBOARD_LUA_SOURCE
    assert "MUI.undo_tmr = lvgl.Timer(" in DASHBOARD_LUA_SOURCE
    assert "MUI.arm_undo_tmr()" in DASHBOARD_LUA_SOURCE
    assert "MUI.idle_undo_tmr()" in DASHBOARD_LUA_SOURCE
    assert "MUI.undo_skip_first" in DASHBOARD_LUA_SOURCE
    # Must never count 25x 1Hz ticks permanently in the background
    assert "MUI.tick_n" not in DASHBOARD_LUA_SOURCE



