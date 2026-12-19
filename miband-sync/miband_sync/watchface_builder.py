"""Pure-Python Xiaomi Vela Lua WatchFace V2 (.face) compiler (Band 10 / Band 11, 212x520).

Generates bit-for-bit structurally valid 0x5A 0xA5 0x34 0x12 WatchFace V2 binaries
matching EasyFace / band-face-pack / band10-toolkit layout:
- Main header: 0xA8 bytes (magic 5A A5 34 12, flags 0x800, faceCount=1, previewOff, id@0x28, name@0x68)
- Face header: 0x58 bytes (sec0 count=1 @ 0x100, sec5 count=N @ 0x110)
- Definition table: 16B * (1 + N)
- Element 0: 16B pointing to (main_lua_idx, type=5)
- Section 5 file records (4-byte aligned): [u24 size | u8 nameLen | 16B zero | name | data]
- Preview block @ previewOff: uncompressed 8-bit indexed 212x520 (sign=0x10, compress=0)
"""

from __future__ import annotations

import struct
import time
import zlib
from pathlib import Path


MAIN_HEADER_SIZE = 0xA8
FACE_HEADER_SIZE = 0x58
DEFINITION_SIZE = 16
WF_ASSETS_DIR = Path(__file__).resolve().parent / "wf_assets"


def _align4(n: int) -> int:
    return (n + 3) & ~3


def _build_indexed_preview(width: int = 212, height: int = 520, *, use_bundled_art: bool = True) -> bytes:
    """Build a valid uncompressed 8-bit indexed WatchFace V2 preview block (sign=0x10, compress=0).

    Uses the pre-rendered Aurora Glass preview bitmap (wf_assets/preview_indexed.zlib) when
    available for 212x520, falling back to a procedural bitmap otherwise.
    """
    if use_bundled_art and (width, height) == (212, 520):
        zpath = WF_ASSETS_DIR / "preview_indexed.zlib"
        if zpath.is_file():
            raw = zlib.decompress(zpath.read_bytes())
            if len(raw) == 12 + 256 * 4 + width * height:
                return raw

    palette = bytearray(256 * 4)
    palette[0:4] = bytes([0x15, 0x0A, 0x06, 0xFF])  # deep midnight navy
    palette[4:8] = bytes([0x36, 0x26, 0x12, 0xFF])  # aurora glass
    palette[8:12] = bytes([0x99, 0xD3, 0x34, 0xFF])  # emerald accent
    palette[12:16] = bytes([0xFA, 0xA5, 0x60, 0xFF])  # sky accent
    palette[16:20] = bytes([0xFF, 0xFF, 0xFF, 0xFF])  # crisp white

    pixels = bytearray(width * height)
    for y in range(height):
        row = y * width
        if 56 <= y <= 116:
            for x in range(36, width - 36):
                pixels[row + x] = 4 if (y in (56, 116) or x in (36, width - 37)) else 1
        elif 156 <= y <= 310:
            for x in range(10, width - 10):
                pixels[row + x] = 2 if y <= 162 else 1
        elif 322 <= y <= 496:
            for x in range(10, width - 10):
                pixels[row + x] = 3 if y <= 328 else 1

    payload = bytes(palette) + bytes(pixels)
    header = struct.pack("<BBBBHHI", 0x10, 0x00, 0x00, 0x00, width, height, len(payload))
    return header + payload


def build_lua_watchface(
    *,
    wf_id: str,
    name: str,
    files: dict[str, bytes],
    main_entry: str = "lua/main.lua",
    width: int = 212,
    height: int = 520,
    use_bundled_preview: bool = True,
) -> bytes:
    """Compile a dict of {relative_path: raw_bytes} into a WatchFace V2 .face binary."""
    if not wf_id.isdigit():
        raise ValueError(f"Watchface ID must be ASCII digits, got {wf_id!r}")
    if main_entry not in files:
        raise ValueError(f"Main Lua entry {main_entry!r} not found in files")

    ordered_names = list(files.keys())
    main_idx = ordered_names.index(main_entry)
    n_files = len(ordered_names)

    def_table_start = MAIN_HEADER_SIZE + FACE_HEADER_SIZE  # 0x100
    sec5_def_start = def_table_start + DEFINITION_SIZE      # 0x110
    elem0_offset = def_table_start + (1 + n_files) * DEFINITION_SIZE
    sec5_data_start = elem0_offset + 16

    # Build Section 5 file records (4-byte aligned)
    sec5_records: list[tuple[int, int, bytes]] = []
    cur_off = sec5_data_start
    sec5_blob = bytearray()
    for fname in ordered_names:
        raw = files[fname]
        name_bytes = fname.encode("ascii")
        if len(name_bytes) > 255:
            raise ValueError(f"Filename too long: {fname}")
        if len(raw) >= (1 << 24):
            raise ValueError(f"File too large: {fname}")
        size_and_len = (len(raw) & 0xFFFFFF) | ((len(name_bytes) & 0xFF) << 24)
        rec = struct.pack("<I", size_and_len) + bytes(16) + name_bytes + raw
        rec_len = len(rec)
        padded_len = _align4(rec_len)
        sec5_records.append((cur_off, rec_len, rec + bytes(padded_len - rec_len)))
        sec5_blob.extend(sec5_records[-1][2])
        cur_off += padded_len

    preview_offset = cur_off
    preview_block = _build_indexed_preview(width=width, height=height, use_bundled_art=use_bundled_preview)

    # 1. Main header (0xA8 bytes)
    main_hdr = bytearray(MAIN_HEADER_SIZE)
    main_hdr[0:4] = b"\x5a\xa5\x34\x12"
    struct.pack_into("<I", main_hdr, 0x10, 0x800)
    struct.pack_into("<HH", main_hdr, 0x1C, 1, 0)  # faceCount=1, styleCount=0
    struct.pack_into("<I", main_hdr, 0x20, preview_offset)
    id_b = wf_id.encode("ascii")[:63]
    main_hdr[0x28 : 0x28 + len(id_b)] = id_b
    name_b = name.encode("utf-8")[:63]
    main_hdr[0x68 : 0x68 + len(name_b)] = name_b

    # 2. Face header (0x58 bytes @ 0xA8)
    face_hdr = bytearray(FACE_HEADER_SIZE)
    struct.pack_into("<II", face_hdr, 0x00, 0, preview_offset)
    struct.pack_into("<II", face_hdr, 0x08, 1, def_table_start)       # sec0 (elements)
    struct.pack_into("<II", face_hdr, 0x10, 0, sec5_def_start)        # sec1
    struct.pack_into("<II", face_hdr, 0x18, 0, sec5_def_start)        # sec2
    struct.pack_into("<II", face_hdr, 0x20, 0, sec5_def_start)        # sec3
    struct.pack_into("<II", face_hdr, 0x28, 0, sec5_def_start)        # sec4
    struct.pack_into("<II", face_hdr, 0x30, n_files, sec5_def_start)  # sec5 (Lua + assets)
    struct.pack_into("<II", face_hdr, 0x38, 0, elem0_offset)          # sec6
    struct.pack_into("<II", face_hdr, 0x40, 0, elem0_offset)          # sec7
    struct.pack_into("<II", face_hdr, 0x48, 0, elem0_offset)          # sec8
    struct.pack_into("<II", face_hdr, 0x50, 0, elem0_offset)          # sec9

    # 3. Definition table
    defs = bytearray()
    defs.extend(struct.pack("<HBBIII", 0, 0, 0, 0, elem0_offset, 16))
    for idx, (rec_off, rec_len, _padded) in enumerate(sec5_records):
        defs.extend(struct.pack("<HBBIII", idx, 0, 5, 0, rec_off, rec_len))

    # 4. Element 0 (16B): points to (main_idx, type=5)
    elem0 = bytearray(16)
    elem0[0] = main_idx & 0xFF
    elem0[1] = (main_idx >> 8) & 0xFF
    elem0[2] = (main_idx >> 16) & 0xFF
    elem0[3] = 5

    return bytes(main_hdr) + bytes(face_hdr) + bytes(defs) + bytes(elem0) + bytes(sec5_blob) + preview_block


PROBE_LUA_SOURCE = r'''
local lvgl = require("lvgl")
local ok_dm, dataman = pcall(require, "dataman")

local W = lvgl.HOR_RES and lvgl.HOR_RES() or 212
local H = lvgl.VER_RES and lvgl.VER_RES() or 520

local root = lvgl.Object(nil, {
    w = W,
    h = H,
    bg_color = 0x000000,
    bg_opa = 255,
    border_width = 0,
    pad_all = 0,
})
if root.clear_flag and lvgl.FLAG then
    pcall(function() root:clear_flag(lvgl.FLAG.SCROLLABLE) end)
end

local function make_label(parent, text, color, y_ofs)
    return lvgl.Label(parent, {
        text = text,
        text_color = color,
        align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = y_ofs },
    })
end

local lbl_time = make_label(root, "--:--", "#FFFFFF", 64)
local lbl_ok   = make_label(root, "BAND 11 LUA OK", "#4ADE80", 122)
local lbl_meta = make_label(root, "BAT --%  HR --", "#93C5FD", 164)

local fs_status = "FS: UNKNOWN"
local function probe_fs()
    local paths = {
        "/data/quickapp/files/com.jason.healthband/summary.json",
        "/data/quickapp/files/com.jason.healthband",
        "/data/quickapp/app/com.jason.healthband/manifest.json",
    }
    for i = 1, #paths do
        local ok, f = pcall(io.open, paths[i], "r")
        if ok and f then
            f:close()
            return "FS OK #" .. tostring(i)
        end
    end
    local ok_w, fw = pcall(io.open, "/data/wf_probe.txt", "w")
    if ok_w and fw then
        fw:write("ok")
        fw:close()
        return "FS WRITE OK"
    end
    return "FS: NO MATCH"
end
local ok_fs, res_fs = pcall(probe_fs)
if ok_fs then fs_status = res_fs else fs_status = "FS ERR" end

local lbl_fs = make_label(root, fs_status, "#FBBF24", 210)
local lbl_sp = make_label(root, tostring(SCRIPT_PATH or "no-path"):sub(1, 24), "#94A3B8", 248)

local taps = 0
local btn = lvgl.Object(root, {
    w = 160,
    h = 56,
    radius = 28,
    bg_color = 0x2563EB,
    bg_opa = 255,
    border_width = 0,
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 310 },
})
if btn.add_flag and lvgl.FLAG then
    pcall(function() btn:add_flag(lvgl.FLAG.CLICKABLE) end)
end
local btn_lbl = lvgl.Label(btn, {
    text = "TAP TEST (0)",
    text_color = "#FFFFFF",
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
})
if btn.onevent and lvgl.EVENT then
    pcall(function()
        btn:onevent(lvgl.EVENT.PRESSED, function()
            taps = taps + 1
            pcall(function() btn_lbl:set({ text = "TAP TEST (" .. tostring(taps) .. ")" }) end)
        end)
    end)
end

local st = { h = 0, m = 0, bat = 0, hr = 0 }
local function refresh()
    pcall(function()
        lbl_time:set({ text = string.format("%02d:%02d", st.h, st.m) })
        lbl_meta:set({ text = string.format("BAT %d%%  HR %d", st.bat, st.hr) })
    end)
end

if ok_dm and dataman and dataman.subscribe then
    local function sub(name, fn)
        pcall(dataman.subscribe, name, root, function(_, v) pcall(fn, v) end)
    end
    sub("timeHour", function(v) st.h = math.floor(v / 256); refresh() end)
    sub("timeMinute", function(v) st.m = math.floor(v / 256); refresh() end)
    sub("systemStatusBattery", function(v) st.bat = math.floor(v / 256); refresh() end)
    sub("healthHeartRate", function(v) st.hr = math.floor(v / 256); refresh() end)
end
'''


def build_band11_probe_watchface(output_path: Path, wf_id: str = "167299011") -> Path:
    data = build_lua_watchface(
        wf_id=wf_id,
        name="LuaProbe11",
        files={"lua/main.lua": PROBE_LUA_SOURCE.lstrip().encode("utf-8")},
        main_entry="lua/main.lua",
        use_bundled_preview=False,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(data)
    return output_path


def _clean_kv(val: object) -> str:
    return str("" if val is None else val).replace("\r", " ").replace("\n", " ").replace("|", " ").strip()


def _calc_ex_min(kcal: object, weight_kg: object) -> tuple[int, int, int]:
    try:
        k = float(kcal) if kcal not in (None, "", "--") else 0.0
    except (TypeError, ValueError):
        k = 0.0
    if k <= 0:
        return 0, 0, 0
    try:
        w = float(weight_kg) if weight_kg not in (None, "", "--") else 70.0
    except (TypeError, ValueError):
        w = 70.0
    w = max(40.0, min(150.0, w))
    return (
        max(1, int(round(k / (8.3 * w / 60.0)))),
        max(1, int(round(k / (7.0 * w / 60.0)))),
        max(1, int(round(k / (3.8 * w / 60.0)))),
    )


def format_health_kv(summary: dict) -> str:
    """Format band_bridge.build_band_summary() into structured key=value lines for Lua watchface."""
    d = summary.get("diet") or {}
    s = summary.get("sleep") or {}
    supps = (summary.get("supplements") or [])[:10]
    todo = [_clean_kv(x.get("name")) for x in supps if not x.get("taken")]
    done = len(supps) - len(todo)
    cb = ((summary.get("recipes") or {}).get("cookbook") or [])[:6]
    recs = [_clean_kv(x.get("name")) for x in cb if _clean_kv(x.get("name"))]
    meals = (d.get("meals") or [])[:12]
    meals_scope = _clean_kv(d.get("mealsScope") or "today")
    cyc = summary.get("cycle") or {}
    wat = summary.get("water") or {}
    weight_kg = s.get("weightKg")
    tot_run, tot_ball, tot_walk = _calc_ex_min(d.get("intakeKcal"), weight_kg)
    intake_run = d.get("intakeRunMin") if d.get("intakeRunMin") is not None else tot_run
    intake_ball = d.get("intakeBallMin") if d.get("intakeBallMin") is not None else tot_ball
    intake_walk = d.get("intakeWalkMin") if d.get("intakeWalkMin") is not None else tot_walk
    lm_kcal = int(d.get("lastMealKcal") or 0)
    lm_r, lm_b, lm_w = _calc_ex_min(lm_kcal, weight_kg)
    lm_run = d.get("lastMealRunMin") if d.get("lastMealRunMin") is not None else lm_r
    lm_ball = d.get("lastMealBallMin") if d.get("lastMealBallMin") is not None else lm_b
    lm_walk = d.get("lastMealWalkMin") if d.get("lastMealWalkMin") is not None else lm_w

    def _v(x: object, default: str = "--") -> str:
        if x is None or x == "":
            return default
        return _clean_kv(x)

    lines = [
        f"updated={_v(summary.get('updatedAt'), '--:--')}",
        f"updated_seq={int(time.time() * 1000)}",
        f"date={_v(d.get('date'), '')}",
        f"cycle_key={_clean_kv(cyc.get('key') or '')}",
        f"cycle_label={_clean_kv(cyc.get('anchorLabel') or '')}",
        f"water_count={int(wat.get('count') or 0)}",
        f"water_target={int(wat.get('target') or 8)}",
        f"carb={_v(d.get('carb'), '常规')}",
        f"rem_kcal={_v(d.get('remKcal'))}",
        f"intake_kcal={_v(d.get('intakeKcal'))}",
        f"intake_run_min={int(intake_run or 0)}",
        f"intake_ball_min={int(intake_ball or 0)}",
        f"intake_walk_min={int(intake_walk or 0)}",
        f"target_kcal={_v(d.get('targetKcal'))}",
        f"rem_p={_v(d.get('remP'))}",
        f"rem_c={_v(d.get('remC'))}",
        f"rem_f={_v(d.get('remF'))}",
        f"target_p={_v(d.get('targetP'))}",
        f"target_c={_v(d.get('targetC'))}",
        f"target_f={_v(d.get('targetF'))}",
        f"meals_scope={meals_scope}",
        f"last_meal_date={_clean_kv(d.get('lastMealDate') or '')}",
        f"last_meal_time={_clean_kv(d.get('lastMealTime') or '')}",
        f"last_meal_slot={_clean_kv(d.get('lastMealSlot') or '')}",
        f"last_meal_ago={_clean_kv(d.get('lastMealAgo') or '')}",
        f"last_meal_ts={int(d.get('lastMealTs') or 0)}",
        f"last_meal_kcal={lm_kcal}",
        f"last_meal_run_min={int(lm_run or 0)}",
        f"last_meal_ball_min={int(lm_ball or 0)}",
        f"last_meal_walk_min={int(lm_walk or 0)}",
        f"supp_done={done}",
        f"supp_total={len(supps)}",
        f"supp_todo={' / '.join(todo[:4]) if todo else '今日已全部完成'}",
        f"sleep_h={_v(s.get('hours'))}",
        f"sleep_start={_clean_kv(s.get('start') or '')}",
        f"sleep_wake={_clean_kv(s.get('wake') or '')}",
        f"last_sleep_end_ts={int(s.get('lastSleepEndTs') or 0)}",
        f"last_sleep_ago={_clean_kv(s.get('lastSleepAgo') or '')}",
        f"extra_sleep_scope={_clean_kv(s.get('extraSleepsScope') or 'since_main')}",
        f"extra_sleep_count={len((s.get('extraSleeps') or [])[:5])}",
        f"deep_pct={int(round(float(s['deepPct']))) if isinstance(s.get('deepPct'), (int, float)) else _v(s.get('deepPct'))}",
        f"rhr={_v(s.get('rhr'))}",
        f"stress={_v(s.get('stress'))}",
        f"stress_level={_clean_kv(s.get('stressLevel') or 'none')}",
        f"stress_hint={_clean_kv(s.get('stressHint') or '')}",
        f"weight_kg={_v(s.get('weightKg'))}",
        f"recipes={' / '.join(recs[:3]) if recs else '暂无菜谱'}",
        f"supp_count={len(supps)}",
        f"rec_count={len(recs)}",
        f"meal_count={len(meals)}",
    ]
    for idx, it in enumerate(supps, start=1):
        name = _clean_kv(it.get("name"))
        dose = _clean_kv(it.get("dose") or it.get("timing") or "1份")
        taken = "1" if it.get("taken") else "0"
        full = _clean_kv(it.get("fullName") or name)
        lines.append(f"s{idx}={name}|{dose}|{taken}|{full}")
    for idx, rname in enumerate(recs, start=1):
        lines.append(f"r{idx}={rname}")
    for idx, m in enumerate(meals, start=1):
        slot = _clean_kv(m.get("slot") or "")
        mname = _clean_kv(m.get("name") or "")
        mg = "" if m.get("g") is None else _clean_kv(m.get("g"))
        mkcal = "" if m.get("kcal") is None else _clean_kv(m.get("kcal"))
        r_m, b_m, w_m = _calc_ex_min(m.get("kcal"), weight_kg)
        run_min = int(m.get("runMin") or r_m)
        ball_min = int(m.get("ballMin") or b_m)
        walk_min = int(m.get("walkMin") or w_m)
        lines.append(f"m{idx}={slot}|{mname}|{mg}|{mkcal}|{run_min}|{ball_min}|{walk_min}")
    for idx, es in enumerate((s.get("extraSleeps") or [])[:5], start=1):
        es_s = _clean_kv(es.get("s") or "")
        es_e = _clean_kv(es.get("e") or "")
        es_m = int(es.get("m") or 0)
        es_d = _clean_kv(es.get("d") or "")
        lines.append(f"es{idx}={es_s}|{es_e}|{es_m}|{es_d}")
    return "\n".join(lines) + "\n"


def format_workbench_kv(wb: dict) -> str:
    """Format workbench_bridge.build_workbench_summary() into structured key=value lines for Lua watchface."""
    c = wb.get("counts") or {}
    now_slot = wb.get("nowSlot") or {}
    items = (wb.get("items") or [])[:6]
    nm_items = (wb.get("needsMeItems") or [])[:6]
    needs_me_n = len(nm_items) if "needsMeItems" in wb else int(c.get("needsMe") or 0)
    lines = [
        f"updated={_clean_kv(wb.get('updatedAt') or '--:--')}",
        f"updated_seq={int(time.time() * 1000)}",
        f"doing={int(c.get('doing') or 0)}",
        f"needs_me={needs_me_n}",
        f"active_next={int(c.get('activeNext') or 0)}",
        f"now_id={_clean_kv(now_slot.get('id') or '')}",
        f"now_title={_clean_kv(now_slot.get('fullTitle') or now_slot.get('title') or '')}",
        f"now_due={_clean_kv(now_slot.get('due') or '')}",
        f"nm_count={len(nm_items)}",
        f"t_count={len(items)}",
    ]
    for idx, nm in enumerate(nm_items, start=1):
        kind = _clean_kv(nm.get("kind") or "待处理")
        title = _clean_kv(nm.get("title") or "")
        digest = _clean_kv(nm.get("digest") or nm.get("fullTitle") or title)
        rec = _clean_kv(nm.get("rec") or "")
        rid = _clean_kv(nm.get("id") or "")
        itype = _clean_kv(nm.get("itemType") or "human_action")
        lines.append(f"nm{idx}={kind}|{title}|{digest}|{rec}|{rid}|{itype}")
    for idx, it in enumerate(items, start=1):
        tid = _clean_kv(it.get("id") or "")
        prio = it.get("prio") or 2
        title = _clean_kv(it.get("fullTitle") or it.get("title") or "")
        due = _clean_kv(it.get("due") or "")
        nxt = _clean_kv(it.get("next") or "")
        lines.append(f"t{idx}={tid}|{prio}|{title}|{due}|{nxt}")
    return "\n".join(lines) + "\n"


DASHBOARD_LUA_SOURCE = r'''
-- 个人中枢 v3.0 — Aurora Glass Interactive Hub for Xiaomi Smart Band 11 (212x520)
local lvgl = require("lvgl")
local ok_dm, dataman = pcall(require, "dataman")

local W = (lvgl.HOR_RES and lvgl.HOR_RES()) or 212
local H = (lvgl.VER_RES and lvgl.VER_RES()) or 520

local _fonts = {}
local function font(sz, bold)
    local key = tostring(sz) .. (bold and "b" or "r")
    if _fonts[key] == nil then
        local names = bold
            and { "MiSans-Demibold", "MiSans-Medium", "MiSans-Bold", "MiSans-Regular", "montserrat" }
            or  { "MiSans-Regular", "MiSans-Medium", "montserrat" }
        local found = false
        for i = 1, #names do
            local ok, f = pcall(lvgl.Font, names[i], sz)
            if ok and f then found = f; break end
        end
        _fonts[key] = found
    end
    return _fonts[key] or nil
end

local function script_dir()
    if type(SCRIPT_PATH) == "string" and #SCRIPT_PATH > 0 then
        local d = SCRIPT_PATH:match("^(.*[/\\])")
        if d then return d end
        return SCRIPT_PATH .. "/"
    end
    return "/"
end
local DIR = script_dir()

local function split_pipe(s)
    local out = {}
    if not s then return out end
    local start = 1
    while true do
        local pos = s:find("|", start, true)
        if not pos then
            out[#out + 1] = s:sub(start)
            break
        end
        out[#out + 1] = s:sub(start, pos - 1)
        start = pos + 1
    end
    return out
end

local function parse_kv_file(path)
    local ok, f = pcall(io.open, path, "r")
    if not ok or not f then return nil end
    local ok_r, content = pcall(function() return f:read("*a") end)
    pcall(function() f:close() end)
    if not ok_r or not content or #content == 0 then return nil end
    local t = {}
    for line in content:gmatch("[^\r\n]+") do
        local k, v = line:match("^([^=]+)=(.*)$")
        if k then t[k] = v end
    end
    return t
end

local function read_raw_file(path)
    local ok, f = pcall(io.open, path, "r")
    if not ok or not f then return "" end
    local ok_r, content = pcall(function() return f:read("*a") end)
    pcall(function() f:close() end)
    if not ok_r or not content then return "" end
    return content
end

local function parse_kv_str(content)
    if not content or #content == 0 then return nil end
    local t = {}
    for line in content:gmatch("[^\r\n]+") do
        local k, v = line:match("^([^=]+)=(.*)$")
        if k then t[k] = v end
    end
    return t
end

local function wrap_utf8(s, max_units, max_lines)
    if not s or #s == 0 then return "" end
    local lines = {}
    local cur = {}
    local units = 0
    local i, n = 1, #s
    while i <= n do
        local b = s:byte(i)
        local step = 1
        if b >= 240 then step = 4
        elseif b >= 224 then step = 3
        elseif b >= 192 then step = 2 end
        local ch = s:sub(i, i + step - 1)
        if ch == "\n" or ch == "\r" then
            lines[#lines + 1] = table.concat(cur)
            cur = {}
            units = 0
            if #lines >= max_lines then break end
        else
            local u = (step >= 3) and 1.0 or 0.56
            if units + u > max_units and #cur > 0 then
                if #lines + 1 >= max_lines then
                    -- Truncate cleanly with ellipsis on last allowed line
                    if #cur > 1 then cur[#cur] = "…" else cur[#cur + 1] = "…" end
                    lines[#lines + 1] = table.concat(cur)
                    cur = {}
                    break
                end
                lines[#lines + 1] = table.concat(cur)
                cur = { ch }
                units = u
            else
                cur[#cur + 1] = ch
                units = units + u
            end
        end
        i = i + step
    end
    if #cur > 0 and #lines < max_lines then
        lines[#lines + 1] = table.concat(cur)
    end
    return table.concat(lines, "\n")
end

local function trim_utf8(s, max_chars)
    if not s or #s == 0 then return "" end
    local chars, i, n = 0, 1, #s
    while i <= n do
        local b = s:byte(i)
        local step = 1
        if b >= 240 then step = 4
        elseif b >= 224 then step = 3
        elseif b >= 192 then step = 2 end
        chars = chars + 1
        if chars > max_chars then
            return s:sub(1, i - 1) .. "…"
        end
        i = i + step
    end
    return s
end

-- ==================== LVGL HELPERS ====================
local FLAG = lvgl.FLAG or {}
local EVENT = lvgl.EVENT or {}

local function bubble_only(o)
    if not o then return end
    if o.clear_flag and FLAG.SCROLLABLE then pcall(function() o:clear_flag(FLAG.SCROLLABLE) end) end
    if o.clear_flag and FLAG.CLICKABLE then pcall(function() o:clear_flag(FLAG.CLICKABLE) end) end
    if o.add_flag and FLAG.EVENT_BUBBLE then pcall(function() o:add_flag(FLAG.EVENT_BUBBLE) end) end
end

local function make_instant_btn(o, fn)
    if not o then return end
    if o.clear_flag and FLAG.SCROLLABLE then pcall(function() o:clear_flag(FLAG.SCROLLABLE) end) end
    if o.clear_flag and FLAG.EVENT_BUBBLE then pcall(function() o:clear_flag(FLAG.EVENT_BUBBLE) end) end
    if o.add_flag and FLAG.CLICKABLE then pcall(function() o:add_flag(FLAG.CLICKABLE) end) end
    if fn and o.onevent then
        pcall(function()
            o:onevent(EVENT.PRESSED or EVENT.CLICKED, function() pcall(fn) end)
        end)
    end
end

local function make_clickable(o, fn)
    if not o then return end
    if o.clear_flag and FLAG.SCROLLABLE then pcall(function() o:clear_flag(FLAG.SCROLLABLE) end) end
    if o.add_flag and FLAG.CLICKABLE then pcall(function() o:add_flag(FLAG.CLICKABLE) end) end
    if o.add_flag and FLAG.EVENT_BUBBLE then pcall(function() o:add_flag(FLAG.EVENT_BUBBLE) end) end
    if fn and o.onevent then
        pcall(function()
            o:onevent(EVENT.CLICKED or EVENT.PRESSED, function() pcall(fn) end)
        end)
    end
end

local function set_hidden(obj, hide)
    if not obj or not FLAG.HIDDEN then return end
    pcall(function()
        if hide then obj:add_flag(FLAG.HIDDEN)
        else obj:clear_flag(FLAG.HIDDEN) end
    end)
end

local function add_img(parent, fname, x, y)
    local o = nil
    local ok, res = pcall(function() return parent:Image({ src = DIR .. fname }) end)
    if ok and res then
        o = res
    elseif lvgl.Image then
        local ok2, res2 = pcall(lvgl.Image, parent, { src = DIR .. fname })
        if ok2 and res2 then o = res2 end
    end
    if o then
        pcall(function() o:set({ x = x or 0, y = y or 0 }) end)
        bubble_only(o)
    end
    return o
end

local function add_label(parent, text, color, sz, props, bold)
    local p = { text = text, text_color = color }
    local f = font(sz, bold)
    if f then p.text_font = f end
    if props then
        for k, v in pairs(props) do p[k] = v end
    end
    local l = lvgl.Label(parent, p)
    bubble_only(l)
    return l
end

local function add_box(parent, props)
    local p = { border_width = 0, pad_all = 0 }
    for k, v in pairs(props) do p[k] = v end
    local o = lvgl.Object(parent, p)
    bubble_only(o)
    return o
end

-- ==================== ROOT & 3 VIEWS ====================
local root = lvgl.Object(nil, {
    w = W, h = H,
    bg_color = 0xEEF4FC, bg_opa = 255,
    border_width = 0, pad_all = 0,
})
bubble_only(root)

local function make_layer()
    local p = lvgl.Object(root, {
        w = W, h = H, x = 0, y = 0,
        bg_color = 0xEEF4FC, bg_opa = 0,
        border_width = 0, pad_all = 0,
    })
    bubble_only(p)
    return p
end

local view_home = make_layer()
local view_health = make_layer()
local view_wb = make_layer()

local cur_view = 0
local health_tab = 0   -- 0=补剂打卡, 1=饮食菜谱, 2=睡眠体征
local supp_page = 1
local rec_page = 1
local wb_mode = 0      -- 0=待我处理, 1=可推进任务
local wb_page = 1
local MST = { view = 0, page = 1, sel = 1, list = {}, sview = 0, spage = 1, slist = {} } -- view: 0=饮食概览, 1=已吃明细, 2=单品详情; sview: 0=体征概览, 1=小睡明细
local MUI = {}

local render_home -- forward declare
local function show_view(idx)
    cur_view = idx
    set_hidden(view_home, idx ~= 0)
    set_hidden(view_health, idx ~= 1)
    set_hidden(view_wb, idx ~= 2)
    if MUI.load_files then pcall(MUI.load_files, false) end
    if MUI.draw_clock then pcall(MUI.draw_clock, true) end
    if idx == 0 and render_home then render_home() end
end

-- ==================== VIEW 0: PORCELAIN LIGHT HOME ====================
local bg_home = add_img(view_home, "bg_home_calm.png", 0, 0)
local cur_home_bg = "bg_home_calm.png"

-- Live top-dome battery progress arc (220..320 deg, 1 deg = 1% battery via clipped 4x PNG)
MUI.bat_clip = add_box(view_home, {
    x = 26, y = 0, w = 160, h = 50,
    bg_color = 0xFFFFFF, bg_opa = 0,
})
bubble_only(MUI.bat_clip)
MUI.img_bat_arc = add_img(MUI.bat_clip, "arc_bat_hi.png", 0, 0)
MUI.bat_arc_src = "arc_bat_hi.png"

-- Top date pill snugly inside luminous dome (non-clickable for smooth system long-press)
local lbl_date = add_label(view_home, "--/-- 周日", "#334155", 17, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 18 },
}, true)

-- Two-tone editorial giant clock (obsidian ink HH, azure colon, royal cobalt MM)
local lbl_hh = add_label(view_home, "--", "#0F172A", 58, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = -44, y_ofs = 38 },
}, true)
local lbl_col = add_label(view_home, ":", "#0284C7", 54, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 36 },
}, true)
local lbl_mm = add_label(view_home, "--", "#1D4ED8", 58, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 44, y_ofs = 38 },
}, true)

-- Live vitals inside frosted porcelain capsule (y=106..134): HR · SpO2 · Steps (clean 3 items!)
local lbl_vitals = add_label(view_home, "心-- · 氧-- · 0步", "#334155", 15, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 110 },
}, false)

-- ----- MODULE 1: HEALTH PORCELAIN COMPLICATION (x=8, y=144, w=196, h=164) -----
local hit_health = lvgl.Object(view_home, {
    x = 8, y = 144, w = 196, h = 164,
    radius = 28, bg_color = 0xFFFFFF, bg_opa = 0, border_width = 0, pad_all = 0,
})
local open_health_hub -- forward declare
make_clickable(hit_health, function() if open_health_hub then open_health_hub() end end)

local pill_carb = add_box(hit_health, {
    x = 12, y = 12, w = 66, h = 26, radius = 13,
    bg_color = 0xD1FAE5, bg_opa = 255,
})
local lbl_carb = add_label(pill_carb, "常规日", "#047857", 16, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

local pill_supp = add_box(hit_health, {
    x = 96, y = 12, w = 88, h = 26, radius = 13,
    bg_color = 0xFEF3C7, bg_opa = 255,
})
local lbl_supp = add_label(pill_supp, "补剂 0/0", "#B45309", 16, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

local lbl_kcal = add_label(hit_health, "--", "#0F172A", 38, {
    x = 14, y = 46,
}, true)
local lbl_kcal_u = add_label(hit_health, "余kcal", "#64748B", 17, {
    align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -14, y_ofs = 64 },
}, false)

-- Graphical calorie balance progress bar
local bar_kcal_bg = add_box(hit_health, {
    x = 14, y = 100, w = 168, h = 8, radius = 4,
    bg_color = 0xCBD5E1, bg_opa = 220,
})
local bar_kcal_fg = add_box(bar_kcal_bg, {
    x = 0, y = 0, w = 84, h = 8, radius = 4,
    bg_color = 0x10B981, bg_opa = 255,
})

local lbl_macros = add_label(hit_health, "蛋-- · 碳-- · 脂--", "#334155", 17, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 122 },
}, false)

-- ----- MODULE 2: FULL-BLEED WORKBENCH PORCELAIN CARD (x=8, y=318, w=196, h=192) -----
local hit_wb = lvgl.Object(view_home, {
    x = 8, y = 318, w = 196, h = 192,
    radius = 28, bg_color = 0xFFFFFF, bg_opa = 0, border_width = 0, pad_all = 0,
})
local open_wb_hub -- forward declare
make_clickable(hit_wb, function() if open_wb_hub then open_wb_hub() end end)

local pill_wb_mode = add_box(hit_wb, {
    x = 14, y = 14, w = 96, h = 26, radius = 13,
    bg_color = 0xDBEAFE, bg_opa = 255,
})
local lbl_wb_mode = add_label(pill_wb_mode, "● 可推进", "#1D4ED8", 15, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

local pill_wb_badge = add_box(hit_wb, {
    x = 134, y = 14, w = 48, h = 26, radius = 13,
    bg_color = 0x2563EB, bg_opa = 255,
})
local lbl_wb_badge = add_label(pill_wb_badge, "NOW", "#FFFFFF", 15, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

-- Clipped body container strictly inside the straight upper half of the card (zero overflow!)
local wb_body_clip = add_box(hit_wb, {
    x = 16, y = 48, w = 164, h = 76,
    bg_color = 0xFFFFFF, bg_opa = 0,
})
local lbl_wb_body = add_label(wb_body_clip, "加载中…", "#0F172A", 18, {
    x = 0, y = 0, w = 164,
}, true)

local lbl_wb_foot = add_label(hit_wb, "进行0 · 可做0", "#475569", 15, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 132 },
}, false)

-- Bottom curved dome status stamp (hugs lower pill apex cleanly!)
local lbl_home_apex = add_label(hit_wb, "--:-- · 静--", "#64748B", 14, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 158 },
}, false)

-- ==================== VIEW 1: INTERACTIVE HEALTH HUB (LIGHT) ====================
add_img(view_health, "bg_detail.png", 0, 0)

-- Live mini clock inside top curved dome
local lbl_h_time = add_label(view_health, "--:--", "#0F172A", 16, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 11 },
}, true)

local btn_h_back = add_box(view_health, {
    x = 24, y = 34, w = 164, h = 44, radius = 22,
    bg_color = 0xFFFFFF, bg_opa = 242,
    border_width = 1, border_color = 0xCBD5E1, border_opa = 200,
})
make_instant_btn(btn_h_back, function() show_view(0) end)
add_label(btn_h_back, "< 返回表盘", "#0F172A", 18, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

-- 3+2 sub-panes inside view_health (y=84..426, clear of top back pill and bottom dock)
local pane_supp = add_box(view_health, { x = 0, y = 84, w = W, h = 342, bg_color = 0xFFFFFF, bg_opa = 0 })
local pane_diet = add_box(view_health, { x = 0, y = 84, w = W, h = 342, bg_color = 0xFFFFFF, bg_opa = 0 })
MUI.pane_meals = add_box(view_health, { x = 0, y = 84, w = W, h = 342, bg_color = 0xFFFFFF, bg_opa = 0 })
MUI.pane_meal_one = add_box(view_health, { x = 0, y = 84, w = W, h = 342, bg_color = 0xFFFFFF, bg_opa = 0 })
local pane_body = add_box(view_health, { x = 0, y = 84, w = W, h = 342, bg_color = 0xFFFFFF, bg_opa = 0 })
MUI.pane_sleep_more = add_box(view_health, { x = 0, y = 84, w = W, h = 342, bg_color = 0xFFFFFF, bg_opa = 0 })

-- --- Health Tab 0: 补剂打卡 (Interactive checkboxes + pagination!) ---
local lbl_sp_hdr = add_label(pane_supp, "补剂打卡 0/0", "#B45309", 18, { x = 14, y = 2 }, true)
local lbl_sp_pg  = add_label(pane_supp, "1/1", "#64748B", 16, {
    align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -14, y_ofs = 4 },
}, false)

local supp_rows = {}
local toggle_supp_slot -- forward declare
for i = 1, 3 do
    local y = 28 + (i - 1) * 84
    local card = add_box(pane_supp, {
        x = 10, y = y, w = 192, h = 76, radius = 20,
        bg_color = 0xFFFFFF, bg_opa = 240,
        border_width = 1, border_color = 0xCBD5E1, border_opa = 180,
    })
    make_clickable(card, function() if toggle_supp_slot then toggle_supp_slot(i) end end)
    local chk = add_box(card, {
        x = 12, y = 21, w = 34, h = 34, radius = 17,
        bg_color = 0xF1F5F9, bg_opa = 255,
        border_width = 2, border_color = 0x94A3B8, border_opa = 220,
    })
    local chk_lbl = add_label(chk, "", "#FFFFFF", 18, {
        align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
    }, true)
    local name_lbl = add_label(card, "--", "#0F172A", 19, { x = 56, y = 12, w = 132, h = 26 }, true)
    local dose_lbl = add_label(card, "--", "#64748B", 14, { x = 56, y = 43, w = 132, h = 22 }, false)
    supp_rows[i] = { card = card, chk = chk, chk_lbl = chk_lbl, name = name_lbl, dose = dose_lbl }
end

local btn_sp_prev = add_box(pane_supp, {
    x = 12, y = 286, w = 90, h = 42, radius = 21,
    bg_color = 0xFFFFFF, bg_opa = 235,
    border_width = 1, border_color = 0xCBD5E1, border_opa = 180,
})
local btn_sp_next = add_box(pane_supp, {
    x = 110, y = 286, w = 90, h = 42, radius = 21,
    bg_color = 0xFFFFFF, bg_opa = 235,
    border_width = 1, border_color = 0xCBD5E1, border_opa = 180,
})
add_label(btn_sp_prev, "< 上页", "#1E293B", 17, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)
add_label(btn_sp_next, "下页 >", "#1E293B", 17, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)

do
    MUI.supp_toast = add_label(pane_supp, "", "#047857", 15, {
        align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 296 },
    }, true)
    MUI.supp_cycle = add_label(pane_supp, "", "#64748B", 13, {
        align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 298 },
    }, false)
    MUI.supp_pend = {}
    MUI.water_pend = 0
    MUI.water_local = 0
    MUI.last_ck = ""
    MUI.supp_toast_sec = 0
end

-- --- Health Tab 1: 饮食 & 家庭菜谱 ---
local diet_card = add_box(pane_diet, {
    x = 10, y = 4, w = 192, h = 166, radius = 24,
    bg_color = 0xFFFFFF, bg_opa = 242,
    border_width = 1, border_color = 0xA7F3D0, border_opa = 210,
})
make_clickable(diet_card, function() if MUI.open_meals then MUI.open_meals() end end)
local d_title = add_label(diet_card, "饮食 · 常规日", "#047857", 16, { x = 14, y = 10 }, true)
MUI.d_hint = add_label(diet_card, "明细 ›", "#059669", 14, {
    align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -12, y_ofs = 11 },
}, true)
local d_kcal  = add_label(diet_card, "已-- / 余-- kcal", "#0F172A", 17, { x = 14, y = 36 }, true)

local macro_bars = {}
local macro_meta = {
    { lbl = "蛋", col = 0xF43F5E, y = 70 },
    { lbl = "碳", col = 0x0EA5E9, y = 100 },
    { lbl = "脂", col = 0xF59E0B, y = 130 },
}
for i = 1, 3 do
    local m = macro_meta[i]
    add_label(diet_card, m.lbl, "#334155", 16, { x = 14, y = m.y - 2 }, true)
    local trk = add_box(diet_card, {
        x = 40, y = m.y + 4, w = 96, h = 10, radius = 5,
        bg_color = 0xE2E8F0, bg_opa = 255,
    })
    local fg = add_box(trk, {
        x = 0, y = 0, w = 48, h = 10, radius = 5,
        bg_color = m.col, bg_opa = 255,
    })
    local val = add_label(diet_card, "--g", "#334155", 16, {
        align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -12, y_ofs = m.y - 2 },
    }, false)
    macro_bars[i] = { fg = fg, val = val }
end

local rec_card = add_box(pane_diet, {
    x = 10, y = 178, w = 192, h = 152, radius = 24,
    bg_color = 0xFFFFFF, bg_opa = 242,
    border_width = 1, border_color = 0xBFDBFE, border_opa = 210,
})
local cycle_recipes -- forward declare
make_clickable(rec_card, function() if cycle_recipes then cycle_recipes() end end)
add_label(rec_card, "家庭菜谱", "#0369A1", 18, { x = 14, y = 10 }, true)
local rec_pg_lbl = add_label(rec_card, "1/1", "#64748B", 16, {
    align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -14, y_ofs = 12 },
}, false)
local rec_item1 = add_label(rec_card, "--", "#0F172A", 18, { x = 14, y = 40, w = 164, h = 38 }, true)
local rec_item2 = add_label(rec_card, "", "#334155", 18, { x = 14, y = 80, w = 164, h = 38 }, false)
add_label(rec_card, "点按卡片换下一组", "#2563EB", 15, {
    align = { type = lvgl.ALIGN.BOTTOM_MID, x_ofs = 0, y_ofs = -10 },
}, false)

-- --- Health Tab 1 Sub-view A: 今日已吃明细 + 等价运动量 (y=0..342 inside MUI.pane_meals) ---
do
    local pm = MUI.pane_meals
    local hdr = add_box(pm, {
        x = 10, y = 2, w = 192, h = 66, radius = 20,
        bg_color = 0xECFDF5, bg_opa = 245,
        border_width = 1, border_color = 0x6EE7B7, border_opa = 220,
    })
    MUI.hdr_card = hdr
    make_clickable(hdr, function() if MUI.close_meals then MUI.close_meals() end end)
    MUI.m_hdr_title = add_label(hdr, "已吃 0 kcal", "#047857", 16, { x = 12, y = 8 }, true)
    MUI.m_hdr_back = add_label(hdr, "‹ 返回", "#059669", 14, {
        align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -12, y_ofs = 10 },
    }, true)
    MUI.m_hdr_ex = add_label(hdr, "今日暂无饮食记录", "#0F172A", 14, { x = 12, y = 36, w = 168 }, false)

    local emp = add_box(pm, {
        x = 10, y = 78, w = 192, h = 156, radius = 22,
        bg_color = 0xFFFFFF, bg_opa = 242,
        border_width = 1, border_color = 0xCBD5E1, border_opa = 200,
    })
    make_clickable(emp, function() if MUI.close_meals then MUI.close_meals() end end)
    add_label(emp, "今日还没记录餐食", "#0F172A", 17, {
        align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 34 },
    }, true)
    add_label(emp, "记录饮食同步后\n可看每道菜热量与\n等价慢跑/踢球/快走", "#64748B", 15, {
        align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 70 },
    }, false)
    MUI.meals_empty = emp

    MUI.rows = {}
    for i = 1, 3 do
        local y = 74 + (i - 1) * 74
        local card = add_box(pm, {
            x = 10, y = y, w = 192, h = 68, radius = 18,
            bg_color = 0xFFFFFF, bg_opa = 244,
            border_width = 1, border_color = 0xCBD5E1, border_opa = 190,
        })
        make_clickable(card, function() if MUI.open_one then MUI.open_one(i) end end)
        local nm_lbl = add_label(card, "--", "#0F172A", 16, { x = 12, y = 10, w = 118, h = 24 }, true)
        local kc_lbl = add_label(card, "--卡", "#EA580C", 16, {
            align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -10, y_ofs = 10 },
        }, true)
        local sub_lbl = add_label(card, "--", "#475569", 14, { x = 12, y = 39, w = 168, h = 22 }, false)
        MUI.rows[i] = { card = card, name = nm_lbl, kcal = kc_lbl, sub = sub_lbl }
    end

    MUI.btn_prev = add_box(pm, {
        x = 10, y = 298, w = 68, h = 38, radius = 19,
        bg_color = 0xFFFFFF, bg_opa = 240,
        border_width = 1, border_color = 0xCBD5E1, border_opa = 190,
    })
    add_label(MUI.btn_prev, "‹ 上页", "#1E293B", 15, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)
    MUI.lbl_pg = add_label(pm, "1/1", "#64748B", 15, {
        align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 307 },
    }, false)
    MUI.btn_next = add_box(pm, {
        x = 134, y = 298, w = 68, h = 38, radius = 19,
        bg_color = 0xFFFFFF, bg_opa = 240,
        border_width = 1, border_color = 0xCBD5E1, border_opa = 190,
    })
    add_label(MUI.btn_next, "下页 ›", "#1E293B", 15, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)

    MUI.btn_back_one = add_box(pm, {
        x = 24, y = 298, w = 164, h = 38, radius = 19,
        bg_color = 0xFFFFFF, bg_opa = 240,
        border_width = 1, border_color = 0xCBD5E1, border_opa = 190,
    })
    add_label(MUI.btn_back_one, "‹ 返回饮食概览", "#1E293B", 15, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)

    -- --- Health Tab 1 Sub-view B: 单品热量 & 运动量换算详情 (tap card to exit back to list!) ---
    local po = MUI.pane_meal_one
    local moc = add_box(po, {
        x = 10, y = 4, w = 192, h = 282, radius = 24,
        bg_color = 0xFFFFFF, bg_opa = 246,
        border_width = 1, border_color = 0xA7F3D0, border_opa = 220,
    })
    make_clickable(moc, function() if MUI.close_one then MUI.close_one() end end)
    MUI.mo_slot = add_label(moc, "● 餐食", "#047857", 15, { x = 14, y = 12 }, true)
    MUI.mo_pct  = add_label(moc, "", "#64748B", 14, {
        align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -12, y_ofs = 13 },
    }, false)
    local mn_clip = add_box(moc, { x = 14, y = 36, w = 164, h = 50, bg_color = 0xFFFFFF, bg_opa = 0 })
    MUI.mo_name = add_label(mn_clip, "--", "#0F172A", 18, { x = 0, y = 0, w = 164 }, true)

    local kb = add_box(moc, {
        x = 12, y = 92, w = 168, h = 46, radius = 16,
        bg_color = 0xFFF7ED, bg_opa = 255,
        border_width = 1, border_color = 0xFDBA74, border_opa = 220,
    })
    MUI.mo_kcal = add_label(kb, "-- kcal", "#EA580C", 24, {
        align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
    }, true)

    add_label(moc, "消耗这份热量约需", "#64748B", 14, { x = 14, y = 148 }, false)
    MUI.mo_ex1 = add_label(moc, "● 慢跑  约 -- 分钟", "#0F172A", 16, { x = 14, y = 174 }, true)
    MUI.mo_ex2 = add_label(moc, "● 踢球  约 -- 分钟", "#0369A1", 16, { x = 14, y = 202 }, true)
    MUI.mo_ex3 = add_label(moc, "● 快走  约 -- 分钟", "#047857", 16, { x = 14, y = 230 }, true)
    MUI.mo_wt  = add_label(moc, "按体重估算 · 点卡返回", "#94A3B8", 13, {
        align = { type = lvgl.ALIGN.BOTTOM_MID, x_ofs = 0, y_ofs = -8 },
    }, false)

    MUI.btn_mo_back = add_box(po, {
        x = 10, y = 294, w = 192, h = 42, radius = 21,
        bg_color = 0xFFFFFF, bg_opa = 242,
        border_width = 1, border_color = 0xCBD5E1, border_opa = 200,
    })
    add_label(MUI.btn_mo_back, "‹ 返回已吃明细", "#1E293B", 16, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)
end

-- --- Health Tab 2: 睡眠 & 手环实时体征 ---
local sleep_card = add_box(pane_body, {
    x = 10, y = 4, w = 192, h = 136, radius = 24,
    bg_color = 0xFFFFFF, bg_opa = 242,
    border_width = 1, border_color = 0xDDD6FE, border_opa = 220,
})
make_clickable(sleep_card, function() if MUI.open_sleep_more then MUI.open_sleep_more() end end)
add_label(sleep_card, "主睡眠 ›", "#6D28D9", 16, { x = 14, y = 10 }, true)
MUI.b_sleep_ago = add_label(sleep_card, "", "#0284C7", 14, {
    align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -12, y_ofs = 12 },
}, true)
local b_sleep_h = add_label(sleep_card, "待同步", "#0F172A", 22, { x = 14, y = 40 }, true)
local b_weight = add_label(sleep_card, "--kg", "#64748B", 14, {
    align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -12, y_ofs = 46 },
}, true)
local b_sleep_sub = add_label(sleep_card, "深睡-- · 静息--", "#475569", 14, { x = 14, y = 76 }, false)
MUI.b_sleep_hint = add_label(sleep_card, "点按查看额外小睡 ›", "#6D28D9", 13, { x = 14, y = 104 }, false)

-- --- Health Tab 2 Sub-view: 上次主睡眠之间/之后的额外睡眠明细 (y=0..342 inside MUI.pane_sleep_more) ---
do
    local ps = MUI.pane_sleep_more
    local shdr = add_box(ps, {
        x = 10, y = 2, w = 192, h = 66, radius = 20,
        bg_color = 0xF5F3FF, bg_opa = 245,
        border_width = 1, border_color = 0xDDD6FE, border_opa = 220,
    })
    make_clickable(shdr, function() if MUI.close_sleep_more then MUI.close_sleep_more() end end)
    MUI.s_hdr_title = add_label(shdr, "主睡 --h", "#6D28D9", 15, { x = 12, y = 9 }, true)
    add_label(shdr, "‹ 返回", "#7C3AED", 14, {
        align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -12, y_ofs = 10 },
    }, true)
    MUI.s_hdr_sub = add_label(shdr, "--:-- · 距--", "#0284C7", 13, { x = 12, y = 38 }, true)

    local semp = add_box(ps, {
        x = 10, y = 76, w = 192, h = 164, radius = 22,
        bg_color = 0xFFFFFF, bg_opa = 242,
        border_width = 1, border_color = 0xDDD6FE, border_opa = 210,
    })
    make_clickable(semp, function() if MUI.close_sleep_more then MUI.close_sleep_more() end end)
    MUI.s_emp_title = add_label(semp, "暂无额外小睡", "#0F172A", 16, {
        align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 38 },
    }, true)
    MUI.s_emp_sub = add_label(semp, "如白天补觉或分段睡\n同步后会按时段列在这里", "#64748B", 14, {
        align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 76 },
    }, false)
    MUI.s_empty = semp

    MUI.s_rows = {}
    for i = 1, 3 do
        local y = 74 + (i - 1) * 72
        local card = add_box(ps, {
            x = 10, y = y, w = 192, h = 66, radius = 18,
            bg_color = 0xFFFFFF, bg_opa = 244,
            border_width = 1, border_color = 0xDDD6FE, border_opa = 210,
        })
        local tag_l = add_label(card, "第1次小睡", "#6D28D9", 14, { x = 12, y = 10 }, true)
        local dur_l = add_label(card, "2.5h", "#0F172A", 16, {
            align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -12, y_ofs = 9 },
        }, true)
        local rng_l = add_label(card, "07:00 - 09:30", "#475569", 15, { x = 12, y = 37 }, false)
        MUI.s_rows[i] = { card = card, tag = tag_l, dur = dur_l, rng = rng_l }
    end

    MUI.btn_s_back = add_box(ps, {
        x = 10, y = 294, w = 192, h = 42, radius = 21,
        bg_color = 0xFFFFFF, bg_opa = 242,
        border_width = 1, border_color = 0xCBD5E1, border_opa = 200,
    })
    make_clickable(MUI.btn_s_back, function() if MUI.close_sleep_more then MUI.close_sleep_more() end end)
    MUI.lbl_s_back = add_label(MUI.btn_s_back, "‹ 返回体征", "#1E293B", 16, {
        align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
    }, true)

    MUI.s_pg_lbl = add_label(ps, "1/1", "#64748B", 14, {
        align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 304 },
    }, true)
    MUI.btn_s_next = add_box(ps, {
        x = 136, y = 294, w = 66, h = 42, radius = 21,
        bg_color = 0xEDE9FE, bg_opa = 242,
        border_width = 1, border_color = 0xC4B5FD, border_opa = 220,
    })
    make_clickable(MUI.btn_s_next, function() if MUI.next_sleep_pg then MUI.next_sleep_pg() end end)
    add_label(MUI.btn_s_next, "下页 ›", "#6D28D9", 15, {
        align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
    }, true)
end

local function make_vital_tile(x, y, title, col)
    local t = add_box(pane_body, {
        x = x, y = y, w = 92, h = 86, radius = 20,
        bg_color = 0xFFFFFF, bg_opa = 242,
        border_width = 1, border_color = col, border_opa = 210,
    })
    add_label(t, title, "#64748B", 15, { x = 12, y = 10 }, false)
    local v = add_label(t, "--", "#0F172A", 24, { x = 12, y = 38 }, true)
    return v
end
local v_hr    = make_vital_tile(10, 148, "实时心率", 0xFDA4AF)
local v_spo2  = make_vital_tile(110, 148, "血氧 %", 0x7DD3FC)
local v_steps = make_vital_tile(10, 242, "今日步数", 0x6EE7B7)
local v_cal   = make_vital_tile(110, 242, "活动千卡", 0xFCD34D)

-- Bottom Health Tab Dock (y=435, sits inside bg_detail frosted porcelain tray)
local h_tabs = {}
local h_tab_names = { "补剂", "饮食", "体征" }
local switch_health_tab -- forward declare
for i = 1, 3 do
    local x = 18 + (i - 1) * 60
    local tb = add_box(view_health, {
        x = x, y = 435, w = 56, h = 38, radius = 19,
        bg_color = 0xDBEAFE, bg_opa = 0,
    })
    local tl = add_label(tb, h_tab_names[i], "#64748B", 17, {
        align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
    }, true)
    make_clickable(tb, function() if switch_health_tab then switch_health_tab(i - 1) end end)
    h_tabs[i] = { box = tb, lbl = tl }
end

-- Bottom curved dome status inside view_health (y=484)
local lbl_h_apex = add_label(view_health, "同步 --:--", "#64748B", 14, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 484 },
}, false)

-- ==================== VIEW 2: WORKBENCH INTERACTIVE HUB (LIGHT) ====================
add_img(view_wb, "bg_detail.png", 0, 0)

-- Live mini clock inside top curved dome
local lbl_w_time = add_label(view_wb, "--:--", "#0F172A", 16, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 11 },
}, true)

local btn_w_back = add_box(view_wb, {
    x = 24, y = 34, w = 164, h = 44, radius = 22,
    bg_color = 0xFFFFFF, bg_opa = 242,
    border_width = 1, border_color = 0xCBD5E1, border_opa = 200,
})
make_instant_btn(btn_w_back, function() show_view(0) end)
add_label(btn_w_back, "< 返回表盘", "#0F172A", 18, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

local lbl_wb_hdr = add_label(view_wb, "待我处理 (0)", "#BE123C", 18, { x = 14, y = 84 }, true)
local lbl_wb_pg  = add_label(view_wb, "1/1", "#64748B", 16, {
    align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -14, y_ofs = 86 },
}, false)

-- Mode 0 pane: Distilled single-focus 待我处理 card + REAL direct decision buttons!
local pane_nm = add_box(view_wb, { x = 0, y = 108, w = W, h = 318, bg_color = 0xFFFFFF, bg_opa = 0 })

local nm_focus_card = add_box(pane_nm, {
    x = 10, y = 2, w = 192, h = 158, radius = 24,
    bg_color = 0xFFF5F7, bg_opa = 245,
    border_width = 1, border_color = 0xFDA4AF, border_opa = 220,
})
local nm_tag = add_label(nm_focus_card, "● 拍板", "#BE123C", 16, { x = 14, y = 10 }, true)
local nm_title_clip = add_box(nm_focus_card, { x = 14, y = 34, w = 164, h = 46, bg_color = 0xFFFFFF, bg_opa = 0 })
local nm_title_lbl = add_label(nm_title_clip, "--", "#0F172A", 18, { x = 0, y = 0, w = 164 }, true)
local nm_rec_clip = add_box(nm_focus_card, { x = 14, y = 82, w = 164, h = 68, bg_color = 0xFFFFFF, bg_opa = 0 })
local nm_rec_lbl = add_label(nm_rec_clip, "--", "#B45309", 16, { x = 0, y = 0, w = 164 }, false)

-- Spacious mis-tap-proof layout: full-width primary pill + well-separated secondary row + breathing margin above dock
local btn_nm_ok = add_box(pane_nm, {
    x = 10, y = 172, w = 192, h = 48, radius = 24,
    bg_color = 0x16A34A, bg_opa = 255,
})
local lbl_nm_ok = add_label(btn_nm_ok, "✓ 按推荐拍板", "#FFFFFF", 18, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

local btn_nm_no = add_box(pane_nm, {
    x = 10, y = 232, w = 88, h = 44, radius = 22,
    bg_color = 0xFFE4E6, bg_opa = 255,
    border_width = 1, border_color = 0xFDA4AF, border_opa = 220,
})
add_label(btn_nm_no, "驳回", "#BE123C", 16, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

local btn_nm_snooze = add_box(pane_nm, {
    x = 114, y = 232, w = 88, h = 44, radius = 22,
    bg_color = 0xFFFFFF, bg_opa = 240,
    border_width = 1, border_color = 0xF59E0B, border_opa = 200,
})
add_label(btn_nm_snooze, "暂缓置顶", "#B45309", 16, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

local lbl_wb_toast = add_label(pane_nm, "", "#047857", 15, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 286 },
}, true)

-- Mode 1 pane: 3 spacious clickable task cards (tap any card -> Task Detail view!)
local pane_do = add_box(view_wb, { x = 0, y = 108, w = W, h = 318, bg_color = 0xFFFFFF, bg_opa = 0 })
local do_cards = {}
local open_task_detail -- forward declare
for i = 1, 3 do
    local y = 2 + (i - 1) * 102
    local c = add_box(pane_do, {
        x = 10, y = y, w = 192, h = 94, radius = 22,
        bg_color = 0xFFFFFF, bg_opa = 242,
        border_width = 1, border_color = 0xBFDBFE, border_opa = 210,
    })
    make_clickable(c, function() if open_task_detail then open_task_detail(i) end end)
    local tag = add_label(c, "P1", "#2563EB", 15, { x = 14, y = 10 }, true)
    local due = add_label(c, "", "#64748B", 14, {
        align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -14, y_ofs = 11 },
    }, false)
    local clip = add_box(c, { x = 14, y = 32, w = 164, h = 54, bg_color = 0xFFFFFF, bg_opa = 0 })
    local txt = add_label(clip, "--", "#0F172A", 18, { x = 0, y = 0, w = 164 }, false)
    do_cards[i] = { card = c, tag = tag, due = due, txt = txt }
end

-- Mode 2 pane: Full Task Detail View (tap card again to return to list!)
local pane_td = add_box(view_wb, { x = 0, y = 108, w = W, h = 318, bg_color = 0xFFFFFF, bg_opa = 0 })
local td_card = add_box(pane_td, {
    x = 10, y = 2, w = 192, h = 158, radius = 24,
    bg_color = 0xFFFFFF, bg_opa = 246,
    border_width = 1, border_color = 0x93C5FD, border_opa = 220,
})
local close_task_detail -- forward declare
make_clickable(td_card, function() if close_task_detail then close_task_detail() end end)
local td_tag = add_label(td_card, "P1", "#2563EB", 16, { x = 14, y = 10 }, true)
local td_due = add_label(td_card, "", "#64748B", 14, {
    align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -14, y_ofs = 12 },
}, false)
local td_title_clip = add_box(td_card, { x = 14, y = 34, w = 164, h = 114, bg_color = 0xFFFFFF, bg_opa = 0 })
local td_title_lbl = add_label(td_title_clip, "--", "#0F172A", 18, { x = 0, y = 0, w = 164 }, true)
local td_next_clip = add_box(td_card, { x = 14, y = 106, w = 164, h = 44, bg_color = 0xFFFFFF, bg_opa = 0 })
local td_next_lbl = add_label(td_next_clip, "", "#475569", 15, { x = 0, y = 0, w = 164 }, false)

local btn_t_now = add_box(pane_td, {
    x = 10, y = 172, w = 192, h = 48, radius = 24,
    bg_color = 0x2563EB, bg_opa = 255,
})
local lbl_t_now = add_label(btn_t_now, "★ 设为 NOW", "#FFFFFF", 18, {
    align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 },
}, true)

local btn_t_done = add_box(pane_td, {
    x = 10, y = 232, w = 88, h = 44, radius = 22,
    bg_color = 0x16A34A, bg_opa = 255,
})
add_label(btn_t_done, "✓ 完成", "#FFFFFF", 16, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)

local btn_t_defer = add_box(pane_td, {
    x = 114, y = 232, w = 88, h = 44, radius = 22,
    bg_color = 0xFFFFFF, bg_opa = 240,
    border_width = 1, border_color = 0xCBD5E1, border_opa = 220,
})
add_label(btn_t_defer, "之后做", "#475569", 16, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)

local lbl_td_toast = add_label(pane_td, "", "#047857", 15, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 286 },
}, true)

-- Bottom WorkBench Dock: [ 待我 ] [ 可做 ] [ 下页 ]
local w_tab_nm = add_box(view_wb, { x = 18, y = 435, w = 56, h = 38, radius = 19, bg_color = 0xFFE4E6, bg_opa = 0 })
local w_tab_nm_l = add_label(w_tab_nm, "待我", "#BE123C", 17, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)

local w_tab_do = add_box(view_wb, { x = 78, y = 435, w = 56, h = 38, radius = 19, bg_color = 0xDBEAFE, bg_opa = 0 })
local w_tab_do_l = add_label(w_tab_do, "可做", "#64748B", 17, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)

local w_tab_pg = add_box(view_wb, { x = 138, y = 435, w = 56, h = 38, radius = 19, bg_color = 0xE2E8F0, bg_opa = 220 })
local w_tab_pg_l = add_label(w_tab_pg, "下页", "#0F172A", 17, { align = { type = lvgl.ALIGN.CENTER, x_ofs = 0, y_ofs = 0 } }, true)

-- Bottom curved dome status inside view_wb (y=484)
local lbl_w_apex = add_label(view_wb, "进行0 · 待办0", "#64748B", 14, {
    align = { type = lvgl.ALIGN.TOP_MID, x_ofs = 0, y_ofs = 484 },
}, false)

-- ==================== DATA STATE & INTERACTIVE LOGIC ====================
local st = { h = 0, m = 0, mon = 0, day = 0, wk = 0, bat = 0, hr = 0, steps = 0, spo2 = 0, cal = 0 }
local WEEK_CN = { [0] = "周日", "周一", "周二", "周三", "周四", "周五", "周六" }

local h_data = {}
local w_data = {}
local supp_list = {}      -- { name, dose, taken, full }
local rec_list = {}       -- { name }
local nm_list = {}        -- { kind, title, digest, rec, id, itemType }
local task_list = {}      -- { id, prio, title, due, next, isNow }
local local_supp_ov = {}  -- [name] = true/false (persisted daily in /data/wf_supp_state.txt)
local local_wb_done = {}  -- [id] = true (persisted in /data/wf_wb_done.txt)
local local_now_id = ""
local local_now_title = ""
local local_now_op = ""      -- "" | "set" | "clear"
local local_base_seq = ""    -- w_data seq/updated when local override was set
local sel_task_idx = 1

local SUPP_STATE_FILE = "/data/quickapp/files/com.jason.healthband/wf_supp_local.txt"
local WB_DONE_FILE = "/data/quickapp/files/com.jason.workbench/wf_wb_local.txt"
local PENDING_DOSE_FILE = "/data/quickapp/files/com.jason.healthband/wf_pending_dose.txt"
local PENDING_WB_FILE = "/data/quickapp/files/com.jason.workbench/wf_pending_wb.txt"

local function cur_wb_seq()
    local s = w_data.updated_seq
    if s and #s > 0 and s ~= "0" then return s end
    return w_data.updated or ""
end

local function get_effective_now()
    if local_now_op == "clear" then return "", "" end
    if local_now_op == "set" and #local_now_title > 0 then
        return local_now_id, local_now_title
    end
    return (w_data.now_id or ""), (w_data.now_title or "")
end

local function load_local_wb_done()
    local kv = parse_kv_file(WB_DONE_FILE)
    if not kv then return end
    local out = {}
    local_now_id = kv._now_id or ""
    local_now_title = kv._now_title or ""
    local_now_op = kv._now_op or ((#local_now_title > 0) and "set" or "")
    local_base_seq = kv._base_seq or ""
    for k, v in pairs(kv) do
        if k ~= "_now_id" and k ~= "_now_title" and k ~= "_now_op" and k ~= "_base_seq" and v == "1" then
            out[k] = true
        end
    end
    local_wb_done = out
end

local function save_local_wb_done()
    pcall(function()
        local f = io.open(WB_DONE_FILE, "w")
        if not f then return end
        if #local_now_op > 0 then f:write("_now_op=" .. local_now_op .. "\n") end
        if #local_base_seq > 0 then f:write("_base_seq=" .. local_base_seq .. "\n") end
        if #local_now_id > 0 then f:write("_now_id=" .. local_now_id .. "\n") end
        if #local_now_title > 0 then f:write("_now_title=" .. local_now_title .. "\n") end
        for k, v in pairs(local_wb_done) do
            if v then f:write(tostring(k) .. "=1\n") end
        end
        f:close()
    end)
end

local function queue_wb_pending(line)
    pcall(function()
        local f = io.open(PENDING_WB_FILE, "a")
        if not f then return end
        f:write(line .. "\n")
        f:close()
    end)
end

local function today_key()
    if h_data.cycle_key and #h_data.cycle_key > 0 then return h_data.cycle_key end
    if h_data.date and #h_data.date > 0 then return h_data.date end
    if st.mon > 0 and st.day > 0 then return string.format("%02d-%02d", st.mon, st.day) end
    return "today"
end

local function save_local_supp_state()
    pcall(function()
        local f = io.open(SUPP_STATE_FILE, "w")
        if not f then return end
        f:write("_cycle=" .. today_key() .. "\n")
        f:write("_water=" .. tostring(math.floor(tonumber(MUI.water_local or 0) or 0)) .. "\n")
        for k, v in pairs(local_supp_ov) do
            f:write(k .. "=" .. (v and "1" or "0") .. "\n")
        end
        f:close()
    end)
end

local function load_local_supp_state()
    local cur_ck = today_key()
    -- Only clear active in-memory countdowns when the biological cycle actually changed mid-session!
    if MUI.last_ck and #MUI.last_ck > 0 and MUI.last_ck ~= cur_ck then
        local_supp_ov = {}
        MUI.water_local = 0
        MUI.supp_pend = {}
        MUI.water_pend = 0
        MUI.last_ck = cur_ck
        save_local_supp_state()
        return
    end
    MUI.last_ck = cur_ck

    local kv = parse_kv_file(SUPP_STATE_FILE)
    if not kv then return end
    local saved_ck = kv._cycle or kv._date or ""
    if saved_ck ~= cur_ck then
        -- Stale cycle file on disk (e.g. old _date format or prior sleep): migrate disk once without aborting active countdown
        local_supp_ov = {}
        MUI.water_local = 0
        save_local_supp_state()
        return
    end
    local ov = {}
    local disk_w = math.floor(tonumber(kv._water or "0") or 0)
    if disk_w > (MUI.water_local or 0) then MUI.water_local = disk_w end
    for k, v in pairs(kv) do
        if k ~= "_date" and k ~= "_cycle" and k ~= "_water" then
            ov[k] = (v == "1")
        end
    end
    local_supp_ov = ov
end

local function queue_dose_for_quickapp(full_name, dose)
    pcall(function()
        local f = io.open(PENDING_DOSE_FILE, "a")
        if not f then return end
        f:write(tostring(full_name or "") .. "|" .. tostring(dose or "1份") .. "\n")
        f:close()
    end)
end

function MUI.queue_water()
    pcall(function()
        local f = io.open(PENDING_DOSE_FILE, "a")
        if not f then return end
        f:write("__WATER__|1|" .. today_key() .. "\n")
        f:close()
    end)
end

function MUI.water_info()
    local tgt = math.floor(tonumber(h_data.water_target or "8") or 8)
    local srv = math.floor(tonumber(h_data.water_count or "0") or 0)
    local loc = math.floor(tonumber(MUI.water_local or 0) or 0)
    local cnt = (loc > srv) and loc or srv
    return cnt, tgt, (tgt - cnt)
end

local function count_supps()
    local done, total = 0, #supp_list
    for i = 1, total do
        if supp_list[i].taken then done = done + 1 end
    end
    if total == 0 then
        done = tonumber(h_data.supp_done or "0") or 0
        total = tonumber(h_data.supp_total or "0") or 0
    end
    return done, total
end

render_home = function()
    pcall(function()
        -- 1. Health card (Light Mode pastel ceramic pills)
        local carb = h_data.carb or "常规"
        lbl_carb:set({ text = carb .. "日" })
        if carb == "高碳" then
            pill_carb:set({ bg_color = 0xD1FAE5, bg_opa = 255 })
            lbl_carb:set({ text_color = "#047857" })
        elseif carb == "低碳" then
            pill_carb:set({ bg_color = 0xE0F2FE, bg_opa = 255 })
            lbl_carb:set({ text_color = "#0369A1" })
        else
            pill_carb:set({ bg_color = 0xCCFBF1, bg_opa = 255 })
            lbl_carb:set({ text_color = "#0F766E" })
        end

        local s_done, s_tot = count_supps()
        if s_tot > 0 and s_done >= s_tot then
            pill_supp:set({ bg_color = 0xD1FAE5, bg_opa = 255 })
            lbl_supp:set({ text = "补剂全服", text_color = "#047857" })
        else
            pill_supp:set({ bg_color = 0xFEF3C7, bg_opa = 255 })
            lbl_supp:set({ text = "补剂 " .. tostring(s_done) .. "/" .. tostring(s_tot), text_color = "#B45309" })
        end

        local rem_k = tonumber(h_data.rem_kcal)
        local tgt_k = tonumber(h_data.target_kcal)
        local int_k = tonumber(h_data.intake_kcal)
        lbl_kcal:set({ text = h_data.rem_kcal or "--" })
        local ratio = 0.65
        if tgt_k and tgt_k > 0 and rem_k then
            ratio = math.max(0.06, math.min(1.0, rem_k / tgt_k))
        elseif int_k and rem_k and (int_k + rem_k) > 0 then
            ratio = math.max(0.06, math.min(1.0, rem_k / (int_k + rem_k)))
        end
        bar_kcal_fg:set({ w = math.max(10, math.floor(168 * ratio)) })
        lbl_macros:set({
            text = "蛋" .. (h_data.rem_p or "--") .. " · 碳" .. (h_data.rem_c or "--") .. " · 脂" .. (h_data.rem_f or "--"),
        })

        -- 2. WorkBench card (STRICT: 待我处理 FIRST; when empty, NOW prominently takes over home card!)
        local need_n = #nm_list
        local _eff_id, active_now = get_effective_now()
        local want_bg = (need_n > 0) and "bg_home_alert.png" or "bg_home_calm.png"
        if bg_home and cur_home_bg ~= want_bg then
            pcall(function() bg_home:set({ src = DIR .. want_bg }) end)
            cur_home_bg = want_bg
        end

        if need_n > 0 then
            pill_wb_mode:set({ bg_color = 0xFFE4E6, bg_opa = 255 })
            lbl_wb_mode:set({ text = "● 待我处理", text_color = "#BE123C" })
            pill_wb_badge:set({ bg_color = 0xE11D48, bg_opa = 255, w = 38, x = 146 })
            lbl_wb_badge:set({ text = tostring(need_n), text_color = "#FFFFFF" })
            local first = nm_list[1]
            local line1 = first and first.title or "有待处理事项"
            local line2 = first and ((first.rec and #first.rec > 0) and first.rec or first.digest) or ""
            local body_txt = (#line2 > 0) and (line1 .. "\n" .. line2) or line1
            lbl_wb_body:set({ text = wrap_utf8(body_txt, 8.6, 3), text_color = "#1E293B" })
            if #active_now > 0 then
                lbl_wb_foot:set({ text = "NOW:" .. trim_utf8(active_now, 7), text_color = "#9F1239" })
            else
                lbl_wb_foot:set({ text = "点按拍板 · 共" .. tostring(need_n) .. "项", text_color = "#9F1239" })
            end
        else
            local has_now = (#active_now > 0)
            if has_now then
                pill_wb_mode:set({ bg_color = 0x2563EB, bg_opa = 255 })
                lbl_wb_mode:set({ text = "★ 当前 NOW", text_color = "#FFFFFF" })
                pill_wb_badge:set({ bg_color = 0xDBEAFE, bg_opa = 255, w = 50, x = 134 })
                lbl_wb_badge:set({ text = "置顶", text_color = "#1D4ED8" })
            else
                pill_wb_mode:set({ bg_color = 0xDBEAFE, bg_opa = 255 })
                lbl_wb_mode:set({ text = "● 可推进", text_color = "#1D4ED8" })
                pill_wb_badge:set({ bg_color = 0x2563EB, bg_opa = 255, w = 50, x = 134 })
                lbl_wb_badge:set({ text = "推荐", text_color = "#FFFFFF" })
            end
            local body_txt = has_now and active_now or (task_list[1] and task_list[1].title or "暂无待推进任务")
            lbl_wb_body:set({ text = wrap_utf8(body_txt, 8.6, 3), text_color = "#0F172A" })
            lbl_wb_foot:set({
                text = "进行" .. (w_data.doing or "0") .. " · 可做" .. tostring(#task_list),
                text_color = "#475569",
            })
        end
        if MUI.draw_home_apex then MUI.draw_home_apex(true) end
        lbl_w_apex:set({ text = "进行" .. (w_data.doing or "0") .. " · 待办" .. (w_data.active_next or tostring(#task_list)) })
    end)
end

function MUI.calc_ex(kcal)
    local k = tonumber(kcal) or 0
    if k <= 0 then return 0, 0, 0 end
    local w = tonumber(h_data.weight_kg) or 70
    if w < 40 then w = 40 elseif w > 150 then w = 150 end
    local r = math.max(1, math.floor(k / (8.3 * w / 60.0) + 0.5))
    local b = math.max(1, math.floor(k / (7.0 * w / 60.0) + 0.5))
    local wk = math.max(1, math.floor(k / (3.8 * w / 60.0) + 0.5))
    return r, b, wk
end

function MUI.short_slot(slot)
    if not slot or #slot == 0 then return "" end
    if slot:find("早", 1, true) then return "早" end
    if slot:find("午", 1, true) then return "午" end
    if slot:find("晚", 1, true) then return "晚" end
    if slot:find("前", 1, true) then return "前" end
    if slot:find("后", 1, true) then return "后" end
    if slot:find("加", 1, true) then return "加" end
    return trim_utf8(slot, 1)
end

function MUI.fmt_ago()
    local ts = tonumber(h_data.last_meal_ts or "0") or 0
    if ts > 1700000000 and os and os.time then
        local ok_t, now = pcall(os.time)
        if ok_t and type(now) == "number" and now > 1700000000 and now >= ts then
            local sec = math.floor(now - ts)
            if sec < 60 then return "刚刚" end
            local mins = math.floor(sec / 60)
            if mins < 60 then return tostring(mins) .. "分钟前" end
            local hrs = math.floor(mins / 60)
            local rmin = mins % 60
            if hrs < 24 then
                if hrs < 10 and rmin >= 5 then
                    return tostring(hrs) .. "时" .. tostring(rmin) .. "分前"
                end
                return tostring(hrs) .. "小时前"
            end
            local days = math.floor(hrs / 24)
            local rhr = hrs % 24
            if rhr > 0 then return tostring(days) .. "天" .. tostring(rhr) .. "小时前" end
            return tostring(days) .. "天前"
        end
    end
    return h_data.last_meal_ago or ""
end

function MUI.fmt_ago_short()
    local ts = tonumber(h_data.last_meal_ts or "0") or 0
    if ts > 1700000000 and os and os.time then
        local ok_t, now = pcall(os.time)
        if ok_t and type(now) == "number" and now > 1700000000 and now >= ts then
            local sec = math.floor(now - ts)
            if sec < 60 then return "刚刚" end
            local mins = math.floor(sec / 60)
            if mins < 60 then return tostring(mins) .. "分前" end
            local hrs10 = math.floor((mins * 10) / 60 + 0.5)
            if hrs10 < 240 then
                if hrs10 < 100 and (hrs10 % 10) ~= 0 then
                    return string.format("%.1fh前", hrs10 / 10)
                end
                return tostring(math.floor(hrs10 / 10)) .. "h前"
            end
            return tostring(math.floor(mins / 1440)) .. "天前"
        end
    end
    local fb = h_data.last_meal_ago or ""
    if #fb > 0 and #fb <= 12 then return fb end
    return ""
end

function MUI.fmt_sleep_ago_short()
    local ts = tonumber(h_data.last_sleep_end_ts or "0") or 0
    if ts > 1700000000 and os and os.time then
        local ok_t, now = pcall(os.time)
        if ok_t and type(now) == "number" and now > 1700000000 and now >= ts then
            local mins = math.floor((now - ts) / 60)
            if mins < 60 then return tostring(math.max(1, mins)) .. "m" end
            local hrs10 = math.floor((mins * 10) / 60 + 0.5)
            if hrs10 < 480 then
                if hrs10 < 240 and (hrs10 % 10) ~= 0 then
                    return string.format("%.1fh", hrs10 / 10)
                end
                return tostring(math.floor(hrs10 / 10)) .. "h"
            end
            return tostring(math.floor(mins / 1440)) .. "天"
        end
    end
    local fb = h_data.last_sleep_ago or ""
    if #fb > 0 and #fb <= 12 then return fb:gsub("小时前", "h"):gsub("分钟前", "m"):gsub("前", "") end
    return ""
end

function MUI.vis_supps()
    local vis = {}
    local pending_supps = 0
    for i = 1, #supp_list do
        local it = supp_list[i]
        if not it.taken then
            vis[#vis + 1] = it
            pending_supps = pending_supps + 1
        end
    end
    if pending_supps == 0 and #supp_list > 0 then
        local nas_ok = true
        for i = 1, #supp_list do
            if not supp_list[i].serverTaken then nas_ok = false; break end
        end
        vis[#vis + 1] = { isDoneBanner = true, nasOk = nas_ok, total = #supp_list }
    end
    vis[#vis + 1] = { isWater = true }
    return vis, pending_supps
end

function MUI.undo_is_active()
    return (next(MUI.supp_pend) ~= nil) or ((MUI.water_pend or 0) > 0) or ((MUI.supp_toast_sec or 0) > 0)
end

function MUI.tmr_method(t, name)
    local ok, fn = pcall(function() return t[name] end)
    if ok and type(fn) == "function" then return fn end
    return nil
end

function MUI.arm_undo_tmr()
    local t = MUI.undo_tmr
    if not t or MUI.undo_running then return end
    local fn_pause = MUI.tmr_method(t, "pause")
    local fn_resume = MUI.tmr_method(t, "resume")
    local fn_sp = MUI.tmr_method(t, "set_period")
    local fn_set = MUI.tmr_method(t, "set")
    local fn_reset = MUI.tmr_method(t, "reset")
    local ok = false
    if fn_pause and fn_resume then
        ok = pcall(fn_resume, t)
    elseif fn_sp then
        ok = pcall(fn_sp, t, 1000)
    elseif fn_set then
        ok = pcall(fn_set, t, { period = 1000 })
    else
        ok = true
    end
    if ok then
        MUI.undo_running = true
        local did_reset = false
        if fn_reset then
            did_reset = pcall(fn_reset, t)
        end
        -- Vela luavgl lv_timer_resume()/set({period}) leaves last_run stale when reset() is absent,
        -- causing an immediate (~16ms) tick that would cut 1s off the 5s undo / 3s toast.
        MUI.undo_skip_first = (not did_reset)
    end
end

function MUI.idle_undo_tmr()
    local t = MUI.undo_tmr
    if not t or not MUI.undo_running then return end
    local fn_pause = MUI.tmr_method(t, "pause")
    local fn_resume = MUI.tmr_method(t, "resume")
    local fn_sp = MUI.tmr_method(t, "set_period")
    local fn_set = MUI.tmr_method(t, "set")
    local ok = false
    if fn_pause and fn_resume then
        ok = pcall(fn_pause, t)
    elseif fn_sp then
        ok = pcall(fn_sp, t, 25000)
    elseif fn_set then
        ok = pcall(fn_set, t, { period = 25000 })
    end
    if ok then
        MUI.undo_running = false
        MUI.undo_skip_first = false
    end
end

function MUI.set_supp_toast(msg, secs, col)
    MUI.supp_toast_sec = secs or 3
    pcall(function()
        MUI.supp_toast:set({ text = msg or "", text_color = col or "#047857" })
        set_hidden(MUI.supp_cycle, (MUI.supp_toast_sec > 0))
    end)
    if MUI.supp_toast_sec > 0 then
        MUI.arm_undo_tmr()
    end
end

function MUI.tick_supp_1s()
    if MUI.undo_skip_first then
        MUI.undo_skip_first = false
        return
    end
    if not MUI.undo_is_active() then
        MUI.idle_undo_tmr()
        return
    end
    pcall(function()
        local changed = false
        local committed = {}
        for nm, sec in pairs(MUI.supp_pend) do
            local nsec = sec - 1
            if nsec <= 0 then
                MUI.supp_pend[nm] = nil
                committed[#committed + 1] = nm
                changed = true
            else
                MUI.supp_pend[nm] = nsec
                changed = true
            end
        end
        if MUI.water_pend and MUI.water_pend > 0 then
            MUI.water_pend = MUI.water_pend - 1
            changed = true
            if MUI.water_pend <= 0 then
                MUI.water_pend = 0
                local cur_cnt = MUI.water_info()
                MUI.water_local = math.floor(cur_cnt) + 1
                save_local_supp_state()
                MUI.queue_water()
                MUI.set_supp_toast("✓ 已记喝水 · 共" .. tostring(MUI.water_local) .. "杯", 4, "#0284C7")
                render_home()
            end
        end
        if #committed > 0 then
            local last_nm = ""
            for k = 1, #committed do
                local nm = committed[k]
                for i = 1, #supp_list do
                    local it = supp_list[i]
                    if it.name == nm and not it.taken then
                        it.taken = true
                        local_supp_ov[it.name] = true
                        queue_dose_for_quickapp(it.full, it.dose)
                        last_nm = it.name
                        break
                    end
                end
            end
            save_local_supp_state()
            if #last_nm > 0 then
                MUI.set_supp_toast("✓ 已记入 " .. trim_utf8(last_nm, 7), 4, "#047857")
            end
            render_home()
        end
        if MUI.supp_toast_sec > 0 then
            MUI.supp_toast_sec = MUI.supp_toast_sec - 1
            if MUI.supp_toast_sec <= 0 then
                MUI.supp_toast:set({ text = "" })
                changed = true
            end
        end
        if changed and cur_view == 1 and health_tab == 0 then
            render_health_detail()
        end
    end)
    if not MUI.undo_is_active() then
        MUI.idle_undo_tmr()
    end
end

local function render_health_detail()
    pcall(function()
        set_hidden(pane_supp, health_tab ~= 0)
        set_hidden(pane_diet, not (health_tab == 1 and MST.view == 0))
        set_hidden(MUI.pane_meals, not (health_tab == 1 and MST.view == 1))
        set_hidden(MUI.pane_meal_one, not (health_tab == 1 and MST.view == 2))
        set_hidden(pane_body, not (health_tab == 2 and MST.sview == 0))
        set_hidden(MUI.pane_sleep_more, not (health_tab == 2 and MST.sview == 1))

        for i = 1, 3 do
            local active = (health_tab == (i - 1))
            h_tabs[i].box:set({ bg_opa = active and 255 or 0 })
            h_tabs[i].lbl:set({ text_color = active and "#1D4ED8" or "#64748B" })
        end

        -- Tab 0: Supplements + Permanent Water x8 (5s undo countdown, negative overflow supported!)
        local s_done, s_tot = count_supps()
        local vis, pend_supps = MUI.vis_supps()
        local vis_n = #vis
        local w_cnt, w_tgt, w_rem = MUI.water_info()
        local max_pg = math.max(1, math.ceil(vis_n / 3))
        if supp_page > max_pg then supp_page = 1 end
        if supp_page < 1 then supp_page = max_pg end
        if pend_supps == 0 and s_tot > 0 then
            lbl_sp_hdr:set({ text = "补剂全服 · 喝水", text_color = "#047857" })
        else
            lbl_sp_hdr:set({ text = "待服 " .. tostring(pend_supps) .. "/" .. tostring(s_tot) .. " · 喝水", text_color = "#B45309" })
        end
        lbl_sp_pg:set({ text = tostring(supp_page) .. "/" .. tostring(max_pg) })

        local show_sp_pager = (vis_n > 3)
        set_hidden(btn_sp_prev, not show_sp_pager)
        set_hidden(btn_sp_next, not show_sp_pager)
        local has_toast = (MUI.supp_toast_sec and MUI.supp_toast_sec > 0)
        set_hidden(MUI.supp_toast, show_sp_pager or not has_toast)
        local cyc_lbl = h_data.cycle_label or ""
        set_hidden(MUI.supp_cycle, show_sp_pager or has_toast or #cyc_lbl == 0)
        if #cyc_lbl > 0 then
            MUI.supp_cycle:set({ text = "周期 " .. cyc_lbl })
        end

        local base = (supp_page - 1) * 3
        for i = 1, 3 do
            local item = vis[base + i]
            local row = supp_rows[i]
            if item then
                set_hidden(row.card, false)
                if item.isDoneBanner then
                    row.name:set({ text = "补剂 " .. tostring(item.total) .. "/" .. tostring(item.total) .. " 全服", text_color = "#047857" })
                    row.dose:set({
                        text = item.nasOk and "NAS已确认 · 主睡重置" or "已排队 · 同步入库",
                        text_color = item.nasOk and "#059669" or "#B45309",
                    })
                    row.card:set({ bg_color = 0xECFDF5, border_color = 0x6EE7B7, border_opa = 220 })
                    row.chk:set({ bg_color = 0x10B981, border_color = 0x059669 })
                    row.chk_lbl:set({ text = "✓" })
                elseif item.isWater then
                    local wp = MUI.water_pend or 0
                    row.name:set({
                        text = "喝水 ×" .. tostring(w_rem),
                        text_color = (wp > 0) and "#047857" or "#0369A1",
                    })
                    if wp > 0 then
                        row.dose:set({
                            text = tostring(wp) .. "秒后+1 · 点按撤销",
                            text_color = "#059669",
                        })
                        row.card:set({ bg_color = 0xECFDF5, border_color = 0x10B981, border_opa = 230 })
                        row.chk:set({ bg_color = 0x10B981, border_color = 0x059669 })
                        row.chk_lbl:set({ text = "✓" })
                    else
                        local sub_w = "已喝 " .. tostring(w_cnt) .. " 杯 · 点按+1"
                        if w_rem < 0 then
                            sub_w = "已喝 " .. tostring(w_cnt) .. " 杯 · 超额+" .. tostring(-w_rem)
                        elseif w_rem == 0 then
                            sub_w = "已达 8 杯 · 可继续"
                        end
                        row.dose:set({ text = sub_w, text_color = "#0284C7" })
                        row.card:set({ bg_color = 0xF0F9FF, border_color = 0x7DD3FC, border_opa = 220 })
                        row.chk:set({ bg_color = 0xE0F2FE, border_color = 0x38BDF8 })
                        row.chk_lbl:set({ text = "" })
                    end
                else
                    local p_sec = MUI.supp_pend[item.name]
                    row.name:set({
                        text = trim_utf8(item.name, 9),
                        text_color = p_sec and "#047857" or "#0F172A",
                    })
                    if p_sec then
                        row.dose:set({
                            text = tostring(p_sec) .. "秒入库 · 点按撤销",
                            text_color = "#059669",
                        })
                        row.card:set({ bg_color = 0xECFDF5, border_color = 0x10B981, border_opa = 220 })
                        row.chk:set({ bg_color = 0x10B981, border_color = 0x059669 })
                        row.chk_lbl:set({ text = "✓" })
                    else
                        row.dose:set({
                            text = trim_utf8(item.dose, 12),
                            text_color = "#64748B",
                        })
                        row.card:set({ bg_color = 0xFFFFFF, border_color = 0xCBD5E1, border_opa = 180 })
                        row.chk:set({ bg_color = 0xF1F5F9, border_color = 0x94A3B8 })
                        row.chk_lbl:set({ text = "" })
                    end
                end
            else
                set_hidden(row.card, true)
            end
        end

        -- Tab 1: Diet & Recipes
        local ml = MST.list
        local is_last = (h_data.meals_scope == "last" and #ml > 0)
        local ago_s = (#ml > 0) and MUI.fmt_ago() or ""
        local ago_sh = (#ml > 0) and MUI.fmt_ago_short() or ""
        d_title:set({ text = "饮食 · " .. (h_data.carb or "常规") .. "日" })
        if is_last then
            local hint_t = (#ago_sh > 0) and (ago_sh .. " ›") or "上次 ›"
            MUI.d_hint:set({ text = hint_t, text_color = "#D97706" })
        elseif #ml > 0 then
            local hint_t = (#ago_sh > 0) and (ago_sh .. " ›") or ("已吃" .. tostring(#ml) .. " ›")
            MUI.d_hint:set({ text = hint_t, text_color = "#059669" })
        else
            MUI.d_hint:set({ text = "明细 ›", text_color = "#059669" })
        end
        d_kcal:set({ text = "已" .. (h_data.intake_kcal or "--") .. " · 余" .. (h_data.rem_kcal or "--") })
        local m_vals = {
            { rem = tonumber(h_data.rem_p), tgt = tonumber(h_data.target_p) or 180, raw = h_data.rem_p },
            { rem = tonumber(h_data.rem_c), tgt = tonumber(h_data.target_c) or 260, raw = h_data.rem_c },
            { rem = tonumber(h_data.rem_f), tgt = tonumber(h_data.target_f) or 80,  raw = h_data.rem_f },
        }
        for i = 1, 3 do
            local mv = m_vals[i]
            local frac = 0.5
            if mv.rem and mv.tgt > 0 then
                frac = math.max(0.06, math.min(1.0, mv.rem / mv.tgt))
            end
            macro_bars[i].fg:set({ w = math.max(8, math.floor(96 * frac)) })
            macro_bars[i].val:set({ text = tostring(mv.raw or "--") .. "g" })
        end

        local r_pages = math.max(1, math.ceil(#rec_list / 2))
        if rec_page > r_pages then rec_page = 1 end
        rec_pg_lbl:set({ text = tostring(rec_page) .. "/" .. tostring(r_pages) })
        local r1 = rec_list[(rec_page - 1) * 2 + 1]
        local r2 = rec_list[(rec_page - 1) * 2 + 2]
        rec_item1:set({ text = r1 and wrap_utf8("· " .. r1, 8.8, 2) or "暂无家庭菜谱" })
        rec_item2:set({ text = r2 and wrap_utf8("· " .. r2, 8.8, 2) or "" })

        -- Tab 1 Sub-view A: 今日已吃明细 / 上次进食回看
        if is_last then
            local lm_k = tonumber(h_data.last_meal_kcal) or 0
            if lm_k <= 0 then
                for i = 1, #ml do lm_k = lm_k + (ml[i].kcal or 0) end
            end
            local lr = tonumber(h_data.last_meal_run_min) or 0
            if lm_k > 0 and lr <= 0 then lr = MUI.calc_ex(lm_k) end
            MUI.hdr_card:set({ bg_color = 0xFFFBEB, border_color = 0xFCD34D })
            MUI.m_hdr_back:set({ text_color = "#D97706" })
            local h_ttl = (#ago_s > 0) and ("上次·" .. ago_s) or "上次进食"
            MUI.m_hdr_title:set({ text = h_ttl, text_color = "#B45309" })
            local ld = h_data.last_meal_date or ""
            local ls = MUI.short_slot(h_data.last_meal_slot or "")
            local pfx = (#ld > 0) and (ld .. ((#ls > 0) and (" " .. ls) or "")) or ((#ls > 0) and ls or "上次")
            if lm_k > 0 then
                MUI.m_hdr_ex:set({ text = pfx .. " · " .. tostring(lm_k) .. "卡 ≈跑" .. tostring(lr) .. "分" })
            else
                MUI.m_hdr_ex:set({ text = pfx .. " · 今日未记录" })
            end
        else
            local tot_k = tonumber(h_data.intake_kcal) or 0
            if tot_k <= 0 and #ml > 0 then
                for i = 1, #ml do tot_k = tot_k + (ml[i].kcal or 0) end
            end
            local tr = tonumber(h_data.intake_run_min) or 0
            local tb = tonumber(h_data.intake_ball_min) or 0
            local tw = tonumber(h_data.intake_walk_min) or 0
            if tot_k > 0 and tr <= 0 then tr, tb, tw = MUI.calc_ex(tot_k) end
            MUI.hdr_card:set({ bg_color = 0xECFDF5, border_color = 0x6EE7B7 })
            MUI.m_hdr_back:set({ text_color = "#059669" })
            MUI.m_hdr_title:set({ text = "已吃 " .. tostring(tot_k) .. " kcal", text_color = "#047857" })
            if tot_k > 0 and #ago_s > 0 then
                MUI.m_hdr_ex:set({ text = "距上次 " .. ago_s:gsub("前$", "") .. " · 跑" .. tostring(tr) .. "分" })
            elseif tot_k > 0 then
                MUI.m_hdr_ex:set({ text = "≈ 跑" .. tostring(tr) .. "分 · 踢球" .. tostring(tb) .. "分" })
            else
                MUI.m_hdr_ex:set({ text = "今日暂无热量记录" })
            end
        end

        local m_cnt = #ml
        set_hidden(MUI.meals_empty, m_cnt > 0)
        local m_pages = math.max(1, math.ceil(m_cnt / 3))
        if MST.page > m_pages then MST.page = 1 end
        if MST.page < 1 then MST.page = m_pages end
        local show_pager = (m_cnt > 3)
        set_hidden(MUI.btn_prev, not show_pager)
        set_hidden(MUI.lbl_pg, not show_pager)
        set_hidden(MUI.btn_next, not show_pager)
        set_hidden(MUI.btn_back_one, show_pager)
        MUI.lbl_pg:set({ text = tostring(MST.page) .. "/" .. tostring(m_pages) })

        local m_base = (MST.page - 1) * 3
        for i = 1, 3 do
            local it = ml[m_base + i]
            local row = MUI.rows[i]
            if it then
                set_hidden(row.card, false)
                local sp = MUI.short_slot(it.slot)
                local title_txt = (#sp > 0) and (sp .. "·" .. trim_utf8(it.name, 5)) or trim_utf8(it.name, 7)
                row.name:set({ text = title_txt })
                row.kcal:set({ text = (it.kcal and it.kcal > 0) and (tostring(it.kcal) .. "卡") or "--卡" })
                local g_s = (it.g and it.g > 0) and (tostring(it.g) .. "g · ") or ""
                if it.runMin and it.runMin > 0 then
                    row.sub:set({ text = g_s .. "≈跑" .. tostring(it.runMin) .. "分 走" .. tostring(it.walkMin) .. "分" })
                else
                    row.sub:set({ text = (#g_s > 0) and (tostring(it.g) .. "g · 热量待估") or "点按查看详情" })
                end
            else
                set_hidden(row.card, true)
            end
        end

        -- Tab 1 Sub-view B: 单品热量 & 运动换算详情
        if MST.view == 2 then
            local it = ml[MST.sel]
            if not it then
                MST.view = 1
                set_hidden(MUI.pane_meals, false)
                set_hidden(MUI.pane_meal_one, true)
            else
                local sl = (#it.slot > 0) and it.slot or "餐食"
                local gs = (it.g and it.g > 0) and (" · " .. tostring(it.g) .. "g") or ""
                if is_last then
                    MUI.mo_slot:set({ text = "● " .. sl .. gs, text_color = "#B45309" })
                    local r_tag = (#ago_s > 0) and ago_s or (h_data.last_meal_date or "")
                    MUI.mo_pct:set({ text = r_tag, text_color = "#D97706" })
                else
                    MUI.mo_slot:set({ text = "● " .. sl .. gs, text_color = "#047857" })
                    local tgt_k = tonumber(h_data.target_kcal) or 0
                    if tgt_k > 0 and it.kcal and it.kcal > 0 then
                        local pct = math.floor(it.kcal * 100 / tgt_k + 0.5)
                        MUI.mo_pct:set({ text = "日标" .. tostring(pct) .. "%", text_color = "#64748B" })
                    else
                        MUI.mo_pct:set({ text = "", text_color = "#64748B" })
                    end
                end
                MUI.mo_name:set({ text = wrap_utf8(it.name, 8.6, 2) })
                if it.kcal and it.kcal > 0 then
                    MUI.mo_kcal:set({ text = tostring(it.kcal) .. " kcal" })
                    MUI.mo_ex1:set({ text = "● 慢跑   约 " .. tostring(it.runMin) .. " 分钟" })
                    MUI.mo_ex2:set({ text = "● 踢球   约 " .. tostring(it.ballMin) .. " 分钟" })
                    MUI.mo_ex3:set({ text = "● 快走   约 " .. tostring(it.walkMin) .. " 分钟" })
                else
                    MUI.mo_kcal:set({ text = "-- kcal" })
                    MUI.mo_ex1:set({ text = "● 慢跑   暂无热量" })
                    MUI.mo_ex2:set({ text = "● 踢球   暂无热量" })
                    MUI.mo_ex3:set({ text = "● 快走   暂无热量" })
                end
                local wt_s = (h_data.weight_kg and h_data.weight_kg ~= "--") and (h_data.weight_kg .. "kg") or "70kg"
                MUI.mo_wt:set({ text = "按" .. wt_s .. "估算 · 点卡返回" })
            end
        end

        -- Tab 2: Sleep & Live Vitals (+ drill-down into extra/intervening sleeps)
        local es_list = MST.slist or {}
        local es_n = #es_list
        local sl_ago = MUI.fmt_sleep_ago_short()
        local dp_n = tonumber(h_data.deep_pct or "")
        local dp_s = dp_n and tostring(math.floor(dp_n + 0.5)) or (h_data.deep_pct or "--")
        if #sl_ago > 0 then
            MUI.b_sleep_ago:set({ text = "距睡" .. sl_ago })
        else
            MUI.b_sleep_ago:set({ text = "" })
        end
        if h_data.sleep_h and h_data.sleep_h ~= "--" then
            b_sleep_h:set({ text = h_data.sleep_h .. " 小时" })
        else
            b_sleep_h:set({ text = "待同步" })
        end
        if es_n > 0 then
            b_weight:set({ text = "+" .. tostring(es_n) .. "小睡", text_color = "#7C3AED" })
        else
            b_weight:set({
                text = (h_data.weight_kg and h_data.weight_kg ~= "--") and (h_data.weight_kg .. "kg") or "",
                text_color = "#64748B",
            })
        end
        b_sleep_sub:set({
            text = "深睡" .. dp_s .. "% · 静息" .. (h_data.rhr or "--"),
        })
        local rng_s = ""
        if h_data.sleep_start and #h_data.sleep_start > 0 and h_data.sleep_wake and #h_data.sleep_wake > 0 then
            rng_s = h_data.sleep_start .. "-" .. h_data.sleep_wake
        end
        if es_n > 0 then
            if #rng_s > 0 then
                MUI.b_sleep_hint:set({ text = rng_s .. " · +" .. tostring(es_n) .. "次 ›" })
            else
                MUI.b_sleep_hint:set({ text = "额外" .. tostring(es_n) .. "次小睡 · 点看 ›" })
            end
        elseif #rng_s > 0 then
            MUI.b_sleep_hint:set({ text = rng_s .. " · 详情 ›" })
        else
            MUI.b_sleep_hint:set({ text = "点按查看睡眠详情 ›" })
        end

        if health_tab == 2 and MST.sview == 1 then
            local sh_txt = (h_data.sleep_h and h_data.sleep_h ~= "--") and (h_data.sleep_h .. "h") or "--h"
            MUI.s_hdr_title:set({ text = "主睡 " .. sh_txt })
            local sub_t = ""
            if #rng_s > 0 and #sl_ago > 0 then
                sub_t = rng_s .. " · 距" .. sl_ago
            elseif #sl_ago > 0 then
                sub_t = "距上次睡 " .. sl_ago
            elseif #rng_s > 0 then
                sub_t = rng_s
            else
                sub_t = "额外 " .. tostring(es_n) .. " 次"
            end
            MUI.s_hdr_sub:set({ text = sub_t })

            local has_es = (es_n > 0)
            set_hidden(MUI.s_empty, has_es)
            if not has_es then
                local wt_s = (h_data.weight_kg and h_data.weight_kg ~= "--") and (" · " .. h_data.weight_kg .. "kg") or ""
                MUI.s_emp_title:set({ text = "暂无额外小睡" })
                MUI.s_emp_sub:set({ text = "主睡 " .. ((#rng_s > 0) and rng_s or "--") .. "\n深睡" .. dp_s .. "% · 静息" .. (h_data.rhr or "--") .. wt_s })
            end
            local max_spg = math.max(1, math.ceil(es_n / 3))
            if MST.spage > max_spg then MST.spage = 1 end
            if MST.spage < 1 then MST.spage = max_spg end
            local base_s = (MST.spage - 1) * 3
            for i = 1, 3 do
                local it = es_list[base_s + i]
                local r = MUI.s_rows[i]
                if it then
                    set_hidden(r.card, false)
                    local idx_g = base_s + i
                    local d_tag = (it.d and #it.d > 0) and ("第" .. tostring(idx_g) .. "次 · " .. it.d) or ("第" .. tostring(idx_g) .. "次小睡")
                    r.tag:set({ text = d_tag })
                    if it.m >= 60 then
                        r.dur:set({ text = string.format("%.1fh", it.m / 60.0) })
                    else
                        r.dur:set({ text = tostring(it.m) .. "分" })
                    end
                    r.rng:set({ text = it.s .. " - " .. it.e })
                else
                    set_hidden(r.card, true)
                end
            end
            local show_sp = (es_n > 3)
            set_hidden(MUI.s_pg_lbl, not show_sp)
            set_hidden(MUI.btn_s_next, not show_sp)
            if show_sp then
                MUI.btn_s_back:set({ w = 82 })
                MUI.lbl_s_back:set({ text = "‹ 返回" })
                MUI.s_pg_lbl:set({ text = tostring(MST.spage) .. "/" .. tostring(max_spg) })
            else
                MUI.btn_s_back:set({ w = 192 })
                MUI.lbl_s_back:set({ text = "‹ 返回体征" })
            end
        end

        v_hr:set({ text = (st.hr > 0) and tostring(st.hr) or "--" })
        v_spo2:set({ text = (st.spo2 > 0) and tostring(st.spo2) or "--" })
        v_steps:set({ text = tostring(st.steps) })
        v_cal:set({ text = (st.cal > 0) and tostring(st.cal) or "--" })
    end)
end

local function render_wb_detail()
    pcall(function()
        set_hidden(pane_nm, wb_mode ~= 0)
        set_hidden(pane_do, wb_mode ~= 1)
        set_hidden(pane_td, wb_mode ~= 2)

        w_tab_nm:set({ bg_opa = (wb_mode == 0) and 255 or 0 })
        w_tab_nm_l:set({ text_color = (wb_mode == 0) and "#BE123C" or "#64748B" })
        w_tab_do:set({ bg_opa = (wb_mode == 1 or wb_mode == 2) and 255 or 0 })
        w_tab_do_l:set({ text_color = (wb_mode == 1 or wb_mode == 2) and "#1D4ED8" or "#64748B" })
        w_tab_pg_l:set({ text = (wb_mode == 2) and "返回" or "下页" })

        if wb_mode == 0 then
            local max_pg = math.max(1, #nm_list)
            if wb_page > max_pg then wb_page = 1 end
            lbl_wb_hdr:set({ text = "待我处理 (" .. tostring(#nm_list) .. ")", text_color = "#BE123C" })
            lbl_wb_pg:set({ text = tostring(wb_page) .. "/" .. tostring(max_pg) })

            local it = nm_list[wb_page]
            if not it then
                nm_focus_card:set({ bg_color = 0xECFDF5, border_color = 0x6EE7B7, border_opa = 220 })
                nm_tag:set({ text = "✓ 全部清空", text_color = "#047857" })
                nm_title_lbl:set({ text = "暂无待我拍板事项", text_color = "#065F46" })
                nm_rec_lbl:set({ text = wrap_utf8("可点下方「可做」查看并操作可执行任务。", 9.4, 3), text_color = "#047857" })
                set_hidden(btn_nm_ok, true)
                set_hidden(btn_nm_no, true)
                set_hidden(btn_nm_snooze, true)
            else
                nm_focus_card:set({ bg_color = 0xFFF5F7, border_color = 0xFDA4AF, border_opa = 220 })
                nm_tag:set({ text = "● " .. it.kind, text_color = "#BE123C" })
                nm_title_lbl:set({ text = wrap_utf8(it.title, 8.6, 2), text_color = "#0F172A" })
                local sub_txt = (it.rec and #it.rec > 0) and it.rec or it.digest
                if it.digest and #it.digest > 0 and it.rec and #it.rec > 0 then
                    sub_txt = it.rec .. "\n" .. it.digest
                end
                nm_rec_lbl:set({ text = wrap_utf8(sub_txt, 9.4, 3), text_color = "#B45309" })
                lbl_nm_ok:set({ text = (it.kind == "审批") and "✓ 批准执行" or "✓ 按推荐拍板" })
                set_hidden(btn_nm_ok, false)
                set_hidden(btn_nm_no, false)
                set_hidden(btn_nm_snooze, false)
            end
        elseif wb_mode == 1 then
            local max_pg = math.max(1, math.ceil(#task_list / 3))
            if wb_page > max_pg then wb_page = 1 end
            lbl_wb_hdr:set({ text = "可推进 (" .. tostring(#task_list) .. ")", text_color = "#1D4ED8" })
            lbl_wb_pg:set({ text = tostring(wb_page) .. "/" .. tostring(max_pg) })
            local base = (wb_page - 1) * 3
            for i = 1, 3 do
                local t = task_list[base + i]
                local c = do_cards[i]
                if t then
                    set_hidden(c.card, false)
                    if t.isNow then
                        c.card:set({ bg_color = 0xEFF6FF, border_width = 2, border_color = 0x2563EB })
                        c.tag:set({ text = "★ NOW", text_color = "#1D4ED8" })
                    else
                        c.card:set({ bg_color = 0xFFFFFF, border_width = 1, border_color = 0xBFDBFE })
                        c.tag:set({ text = "P" .. tostring(t.prio), text_color = (t.prio <= 1) and "#DC2626" or "#D97706" })
                    end
                    c.due:set({ text = t.due or "" })
                    c.txt:set({ text = wrap_utf8(t.title, 8.6, 2) })
                else
                    set_hidden(c.card, true)
                end
            end
        else
            -- Mode 2: Full Task Detail View
            local t = task_list[sel_task_idx]
            if not t then
                wb_mode = 1
                render_wb_detail()
                return
            end
            lbl_wb_hdr:set({ text = "任务详情", text_color = "#1D4ED8" })
            lbl_wb_pg:set({ text = t.isNow and "★ NOW" or ("P" .. tostring(t.prio)) })
            td_tag:set({
                text = t.isNow and "★ NOW 焦点" or ("P" .. tostring(t.prio) .. " 待推进"),
                text_color = t.isNow and "#1D4ED8" or "#DC2626",
            })
            td_due:set({ text = t.due or "" })
            local has_next = (t.next and #t.next > 0)
            if has_next then
                td_title_clip:set({ h = 72 })
                td_title_lbl:set({ text = wrap_utf8(t.title, 8.6, 3) })
                set_hidden(td_next_clip, false)
                td_next_lbl:set({ text = wrap_utf8("下一步：" .. t.next, 9.8, 2) })
            else
                td_title_clip:set({ h = 120 })
                td_title_lbl:set({ text = wrap_utf8(t.title, 8.6, 5) })
                set_hidden(td_next_clip, true)
                td_next_lbl:set({ text = "" })
            end
            if t.isNow then
                btn_t_now:set({ bg_color = 0x475569 })
                lbl_t_now:set({ text = "取消 NOW" })
            else
                btn_t_now:set({ bg_color = 0x2563EB })
                lbl_t_now:set({ text = "★ 设为 NOW" })
            end
        end
    end)
end

-- Wire interactive handlers
switch_health_tab = function(tab)
    health_tab = tab
    MST.view = 0
    MST.sview = 0
    render_health_detail()
end

open_health_hub = function()
    health_tab = 0
    MST.view = 0
    MST.sview = 0
    supp_page = 1
    MST.page = 1
    MST.spage = 1
    render_health_detail()
    show_view(1)
end

MUI.open_sleep_more = function()
    health_tab = 2
    MST.sview = 1
    MST.spage = 1
    render_health_detail()
end

MUI.close_sleep_more = function()
    MST.sview = 0
    render_health_detail()
end

MUI.next_sleep_pg = function()
    local max_pg = math.max(1, math.ceil(#(MST.slist or {}) / 3))
    MST.spage = (MST.spage >= max_pg) and 1 or (MST.spage + 1)
    render_health_detail()
end

MUI.open_meals = function()
    health_tab = 1
    MST.view = 1
    MST.page = 1
    render_health_detail()
end

MUI.close_meals = function()
    MST.view = 0
    render_health_detail()
end

MUI.open_one = function(slot)
    local idx = (MST.page - 1) * 3 + slot
    if MST.list[idx] then
        MST.sel = idx
        MST.view = 2
        render_health_detail()
    end
end

MUI.close_one = function()
    MST.view = 1
    render_health_detail()
end

make_clickable(MUI.btn_prev, function()
    local max_pg = math.max(1, math.ceil(#MST.list / 3))
    MST.page = (MST.page <= 1) and max_pg or (MST.page - 1)
    render_health_detail()
end)
make_clickable(MUI.btn_next, function()
    local max_pg = math.max(1, math.ceil(#MST.list / 3))
    MST.page = (MST.page >= max_pg) and 1 or (MST.page + 1)
    render_health_detail()
end)
make_instant_btn(MUI.btn_back_one, function() MUI.close_meals() end)
make_instant_btn(MUI.btn_mo_back, function() MUI.close_one() end)

toggle_supp_slot = function(slot)
    local vis = MUI.vis_supps()
    local idx = (supp_page - 1) * 3 + slot
    local item = vis[idx]
    if not item or item.isDoneBanner then return end
    if item.isWater then
        if MUI.water_pend and MUI.water_pend > 0 then
            MUI.water_pend = 0
            MUI.set_supp_toast("已撤销本次喝水", 3, "#B45309")
        else
            MUI.water_pend = 5
            MUI.set_supp_toast("5秒后记喝水 · 再点撤销", 3, "#0284C7")
        end
        if MUI.undo_is_active() then
            MUI.arm_undo_tmr()
        end
        render_health_detail()
        return
    end
    if MUI.supp_pend[item.name] then
        MUI.supp_pend[item.name] = nil
        MUI.set_supp_toast("已撤销 " .. trim_utf8(item.name, 7), 3, "#B45309")
    else
        MUI.supp_pend[item.name] = 5
        MUI.set_supp_toast("5秒后自动记入 · 再点撤销", 3, "#059669")
    end
    if MUI.undo_is_active() then
        MUI.arm_undo_tmr()
    end
    render_health_detail()
end

make_clickable(btn_sp_prev, function()
    local vis = MUI.vis_supps()
    local max_pg = math.max(1, math.ceil(#vis / 3))
    supp_page = (supp_page <= 1) and max_pg or (supp_page - 1)
    render_health_detail()
end)
make_clickable(btn_sp_next, function()
    local vis = MUI.vis_supps()
    local max_pg = math.max(1, math.ceil(#vis / 3))
    supp_page = (supp_page >= max_pg) and 1 or (supp_page + 1)
    render_health_detail()
end)

cycle_recipes = function()
    local r_pages = math.max(1, math.ceil(#rec_list / 2))
    rec_page = (rec_page >= r_pages) and 1 or (rec_page + 1)
    render_health_detail()
end

open_wb_hub = function()
    wb_mode = (#nm_list > 0) and 0 or 1
    wb_page = 1
    pcall(function() lbl_wb_toast:set({ text = "" }) end)
    render_wb_detail()
    show_view(2)
end

local function act_on_current_nm(decision, label)
    local it = nm_list[wb_page]
    if not it then return end
    local key = (it.id and #it.id > 0) and it.id or it.title
    local_wb_done[key] = true
    save_local_wb_done()
    if decision ~= "snooze" and it.id and #it.id > 0 then
        queue_wb_pending("dec|" .. it.id .. "|" .. (it.itemType or "human_action") .. "|" .. decision .. "|" .. label)
    end
    table.remove(nm_list, wb_page)
    pcall(function() lbl_wb_toast:set({ text = label }) end)
    render_home()
    render_wb_detail()
end

make_instant_btn(btn_nm_ok, function()
    local it = nm_list[wb_page]
    local dec = (it and it.kind == "审批") and "approve" or "approve_rec"
    local lbl = (it and it.kind == "审批") and "✓ 已批准" or "✓ 已按推荐拍板"
    act_on_current_nm(dec, lbl)
end)
make_instant_btn(btn_nm_no, function()
    local it = nm_list[wb_page]
    local dec = (it and it.kind == "审批") and "reject" or "decline"
    act_on_current_nm(dec, "已驳回")
end)
make_instant_btn(btn_nm_snooze, function()
    act_on_current_nm("snooze", "已暂缓置顶")
end)

close_task_detail = function()
    wb_mode = 1
    render_wb_detail()
end

open_task_detail = function(slot)
    local idx = (wb_page - 1) * 3 + slot
    if task_list[idx] then
        sel_task_idx = idx
        wb_mode = 2
        pcall(function() lbl_td_toast:set({ text = "" }) end)
        render_wb_detail()
    end
end

local function act_on_selected_task(act, toast_txt)
    local t = task_list[sel_task_idx]
    if not t then return end
    if act == "toggle_now" then
        if t.isNow then
            if t.id and #t.id > 0 then queue_wb_pending("act|clear_now|" .. t.id) end
            t.isNow = false
            local_now_op = "clear"
            local_base_seq = cur_wb_seq()
            local_now_id = ""
            local_now_title = ""
            w_data.now_id = ""
            w_data.now_title = ""
            save_local_wb_done()
            pcall(function() lbl_td_toast:set({ text = "已取消 NOW" }) end)
        else
            if t.id and #t.id > 0 then queue_wb_pending("act|set_now|" .. t.id) end
            for i = 1, #task_list do task_list[i].isNow = false end
            t.isNow = true
            local_now_op = "set"
            local_base_seq = cur_wb_seq()
            local_now_id = t.id or ""
            local_now_title = t.title
            w_data.now_id = t.id or ""
            w_data.now_title = t.title
            save_local_wb_done()
            -- Promote NOW task to #1 in list immediately!
            if sel_task_idx > 1 then
                table.remove(task_list, sel_task_idx)
                table.insert(task_list, 1, t)
                sel_task_idx = 1
                wb_page = 1
            end
            pcall(function() lbl_td_toast:set({ text = "★ 已设 NOW" }) end)
        end
    else
        if t.id and #t.id > 0 then
            queue_wb_pending("act|" .. act .. "|" .. t.id)
        end
        local key = (t.id and #t.id > 0) and t.id or t.title
        local_wb_done[key] = true
        if t.isNow then
            local_now_op = "clear"
            local_base_seq = cur_wb_seq()
            local_now_id = ""
            local_now_title = ""
            w_data.now_id = ""
            w_data.now_title = ""
        end
        save_local_wb_done()
        table.remove(task_list, sel_task_idx)
        wb_mode = 1
        pcall(function() lbl_td_toast:set({ text = toast_txt }) end)
    end
    render_home()
    render_wb_detail()
end

make_instant_btn(btn_t_now, function() act_on_selected_task("toggle_now", "★ 已设 NOW") end)
make_instant_btn(btn_t_done, function() act_on_selected_task("done", "✓ 已完成") end)
make_instant_btn(btn_t_defer, function() act_on_selected_task("defer_later", "已推迟") end)

make_clickable(w_tab_nm, function() wb_mode = 0; wb_page = 1; render_wb_detail() end)
make_clickable(w_tab_do, function() wb_mode = 1; wb_page = 1; render_wb_detail() end)
make_clickable(w_tab_pg, function()
    if wb_mode == 2 then
        wb_mode = 1
        render_wb_detail()
        return
    end
    local cnt = (wb_mode == 0) and #nm_list or #task_list
    local per = (wb_mode == 0) and 1 or 3
    local max_pg = math.max(1, math.ceil(cnt / per))
    wb_page = (wb_page >= max_pg) and 1 or (wb_page + 1)
    render_wb_detail()
end)

function MUI.draw_home_apex(force)
    pcall(function()
        local upd = (w_data.updated and #w_data.updated > 0 and w_data.updated ~= "--:--")
            and w_data.updated or (h_data.updated or "--:--")
        local sv = tonumber(h_data.stress or "")
        local slv = h_data.stress_level or "none"
        local sl_ago = MUI.fmt_sleep_ago_short()
        local sh_v = (h_data.sleep_h and h_data.sleep_h ~= "--") and (h_data.sleep_h .. "h") or ""
        local txt, col
        if sv and sv > 0 and (slv == "high" or sv >= 75) then
            txt, col = "压" .. tostring(sv) .. " · 需放松", "#BE123C"
        elseif sv and sv > 0 and (slv == "warn" or sv >= 60) then
            txt, col = "压" .. tostring(sv) .. " · 建议小休", "#D97706"
        elseif #sl_ago > 0 and #sh_v > 0 then
            txt, col = "睡" .. sh_v .. " · 距" .. sl_ago, "#475569"
        elseif #sl_ago > 0 then
            txt, col = "距睡 " .. sl_ago, "#475569"
        elseif sv and sv > 0 then
            txt, col = "压" .. tostring(sv) .. " · " .. upd, "#64748B"
        else
            txt, col = "同步 " .. upd, "#64748B"
        end
        local key = txt .. "|" .. col
        if force or MUI.clk_apex ~= key then
            MUI.clk_apex = key
            lbl_home_apex:set({ text = txt, text_color = col })
        end
    end)
end

function MUI.draw_bat_arc(force)
    pcall(function()
        local pct = math.max(0, math.min(100, math.floor(tonumber(st.bat) or 0)))
        if not force and MUI.clk_bat_pct == pct then return end
        MUI.clk_bat_pct = pct
        if not MUI.bat_clip then return end
        if pct <= 0 then
            set_hidden(MUI.bat_clip, true)
            return
        end
        set_hidden(MUI.bat_clip, false)
        local ang = math.rad(220 + pct)
        local cw = math.max(6, math.min(160, math.floor(106 + 98 * math.cos(ang) - 26 + 3)))
        MUI.bat_clip:set({ w = cw })
        local want = (pct <= 20) and "arc_bat_low.png" or ((pct <= 50) and "arc_bat_mid.png" or "arc_bat_hi.png")
        if MUI.img_bat_arc and MUI.bat_arc_src ~= want then
            MUI.bat_arc_src = want
            MUI.img_bat_arc:set({ src = DIR .. want })
        end
    end)
end

-- ==================== CLOCK & FILE REFRESH ====================
local function draw_clock(force)
    pcall(function()
        local hh_s = string.format("%02d", st.h)
        local mm_s = string.format("%02d", st.m)
        local hm_s = hh_s .. ":" .. mm_s
        if cur_view == 0 then
            if force or MUI.clk_hm ~= hm_s then
                MUI.clk_hm = hm_s
                lbl_hh:set({ text = hh_s })
                lbl_mm:set({ text = mm_s })
            end
            local wk_s = WEEK_CN[st.wk % 7] or ""
            local date_s = (st.mon > 0 and st.day > 0) and string.format("%d/%d %s", st.mon, st.day, wk_s) or wk_s
            if force or MUI.clk_date ~= date_s then
                MUI.clk_date = date_s
                lbl_date:set({ text = date_s })
            end
            local hr_s = (st.hr and st.hr >= 30 and st.hr <= 230) and tostring(st.hr) or "--"
            local spo2_s = (st.spo2 and st.spo2 >= 50 and st.spo2 <= 100) and tostring(st.spo2) or "--"
            local stp_s = (st.steps >= 10000) and string.format("%.1f万步", st.steps / 10000) or (tostring(st.steps) .. "步")
            local vit_s = string.format("心%s · 氧%s · %s", hr_s, spo2_s, stp_s)
            if force or MUI.clk_vit ~= vit_s then
                MUI.clk_vit = vit_s
                lbl_vitals:set({ text = vit_s })
            end
            MUI.draw_bat_arc(force)
            MUI.draw_home_apex(force)
        elseif cur_view == 1 then
            if force or MUI.clk_h_hm ~= hm_s then
                MUI.clk_h_hm = hm_s
                lbl_h_time:set({ text = hm_s })
            end
            local hapex = "同步 " .. (h_data.updated or "--:--")
            if force or MUI.clk_h_apex ~= hapex then
                MUI.clk_h_apex = hapex
                lbl_h_apex:set({ text = hapex })
            end
            if health_tab == 2 then
                render_health_detail()
            end
        elseif cur_view == 2 then
            if force or MUI.clk_w_hm ~= hm_s then
                MUI.clk_w_hm = hm_s
                lbl_w_time:set({ text = hm_s })
            end
        end
    end)
end
MUI.draw_clock = draw_clock

local function merge_kv(base_t, live_t)
    local out = {}
    if base_t then
        for k, v in pairs(base_t) do out[k] = v end
    end
    if live_t then
        for k, v in pairs(live_t) do out[k] = v end
    end
    return out
end

local function load_dashboard_files(force)
    if not MUI.h_seed_loaded then
        MUI.h_seed = parse_kv_file(DIR .. "health_seed.txt")
        MUI.w_seed = parse_kv_file(DIR .. "wb_seed.txt")
        MUI.h_seed_loaded = true
    end
    local h_raw = read_raw_file("/data/quickapp/files/com.jason.healthband/wf_data.txt")
    local w_raw = read_raw_file("/data/quickapp/files/com.jason.workbench/wf_data.txt")
    local sig = h_raw .. "\0" .. w_raw
    if not force and MUI.last_file_sig == sig then
        return
    end
    MUI.last_file_sig = sig

    local h_live = parse_kv_str(h_raw)
    local hs_seq = tonumber((MUI.h_seed and MUI.h_seed.updated_seq) or "0") or 0
    local hl_seq = tonumber(h_live.updated_seq or "0") or 0
    if hl_seq > 0 and hl_seq >= hs_seq then
        h_data = merge_kv(MUI.h_seed, h_live)
    elseif hs_seq > 0 then
        h_data = merge_kv(nil, MUI.h_seed)
    else
        h_data = merge_kv(MUI.h_seed, h_live)
    end

    local w_live = parse_kv_str(w_raw)
    local ws_seq = tonumber((MUI.w_seed and MUI.w_seed.updated_seq) or "0") or 0
    local wl_seq = tonumber(w_live.updated_seq or "0") or 0
    if wl_seq > 0 and wl_seq >= ws_seq then
        w_data = merge_kv(MUI.w_seed, w_live)
    elseif ws_seq > 0 then
        w_data = merge_kv(nil, MUI.w_seed)
    else
        w_data = merge_kv(MUI.w_seed, w_live)
    end

    load_local_supp_state()
    load_local_wb_done()

    -- If QuickApp/NAS pushed a newer wf_data.txt (updated_seq changed), authoritative NOW wins!
    local live_seq = cur_wb_seq()
    if #local_now_op > 0 and #local_base_seq > 0 and #live_seq > 0 and live_seq ~= local_base_seq then
        local_now_op = ""
        local_now_id = ""
        local_now_title = ""
        local_base_seq = ""
        save_local_wb_done()
    end

    -- Parse supplements
    supp_list = {}
    local sc = tonumber(h_data.supp_count or "0") or 0
    for i = 1, math.min(sc, 10) do
        local raw = h_data["s" .. tostring(i)]
        if raw and #raw > 0 then
            local parts = split_pipe(raw)
            local nm = parts[1] or ""
            if #nm > 0 then
                local srv_taken = (parts[3] == "1")
                local taken = srv_taken
                if local_supp_ov[nm] ~= nil then taken = local_supp_ov[nm] end
                supp_list[#supp_list + 1] = {
                    name = nm,
                    dose = (parts[2] and #parts[2] > 0) and parts[2] or "1份",
                    taken = taken,
                    serverTaken = srv_taken,
                    full = (parts[4] and #parts[4] > 0) and parts[4] or nm,
                }
            end
        end
    end

    -- Parse recipes
    rec_list = {}
    local rc = tonumber(h_data.rec_count or "0") or 0
    for i = 1, math.min(rc, 6) do
        local r = h_data["r" .. tostring(i)]
        if r and #r > 0 then rec_list[#rec_list + 1] = r end
    end

    -- Parse today's logged meals (format: slot|name|g|kcal|runMin|ballMin|walkMin)
    local ml = {}
    local mc = tonumber(h_data.meal_count or "0") or 0
    for i = 1, math.min(mc, 12) do
        local raw = h_data["m" .. tostring(i)]
        if raw and #raw > 0 then
            local parts = split_pipe(raw)
            local mname = parts[2] or ""
            if #mname > 0 then
                local mk = tonumber(parts[4] or "") or 0
                local rm = tonumber(parts[5] or "") or 0
                local bm = tonumber(parts[6] or "") or 0
                local wm = tonumber(parts[7] or "") or 0
                if mk > 0 and rm <= 0 then
                    rm, bm, wm = MUI.calc_ex(mk)
                end
                ml[#ml + 1] = {
                    slot = parts[1] or "",
                    name = mname,
                    g = tonumber(parts[3] or "") or 0,
                    kcal = mk,
                    runMin = rm,
                    ballMin = bm,
                    walkMin = wm,
                }
            end
        end
    end
    MST.list = ml

    -- Parse extra/intervening sleeps since/between main sleep (format: start|end|min|mm-dd)
    local esl = {}
    local esc = tonumber(h_data.extra_sleep_count or "0") or 0
    for i = 1, math.min(esc, 5) do
        local raw = h_data["es" .. tostring(i)]
        if raw and #raw > 0 then
            local parts = split_pipe(raw)
            local es_s = parts[1] or ""
            local es_e = parts[2] or ""
            local es_m = tonumber(parts[3] or "0") or 0
            if #es_s > 0 and #es_e > 0 then
                esl[#esl + 1] = {
                    s = es_s,
                    e = es_e,
                    m = es_m,
                    d = parts[4] or "",
                }
            end
        end
    end
    MST.slist = esl

    -- Parse WorkBench needs_me items (distilled format: kind|title|digest|rec|id|itemType)
    nm_list = {}
    local nc = tonumber(w_data.nm_count or "0") or 0
    for i = 1, math.min(nc, 6) do
        local raw = w_data["nm" .. tostring(i)]
        if raw and #raw > 0 then
            local parts = split_pipe(raw)
            local rid = parts[5] or ""
            local ttl = parts[2] or raw
            local key = (#rid > 0) and rid or ttl
            if not local_wb_done[key] then
                nm_list[#nm_list + 1] = {
                    kind = (parts[1] and #parts[1] > 0) and parts[1] or "待处理",
                    title = ttl,
                    digest = (parts[3] and #parts[3] > 0) and parts[3] or ttl,
                    rec = parts[4] or "",
                    id = rid,
                    itemType = (parts[6] and #parts[6] > 0) and parts[6] or "human_action",
                }
            end
        end
    end

    -- Parse actionable tasks (format: id|prio|fullTitle|due|next) with NOW promoted to #1
    task_list = {}
    local active_now_id, active_now_t = get_effective_now()
    local now_entry = nil
    local others = {}
    for i = 1, 6 do
        local raw = w_data["t" .. tostring(i)]
        if raw and #raw > 0 then
            local parts = split_pipe(raw)
            local tid, prio, ttl, due, nxt = "", "2", raw, "", ""
            if #parts >= 3 then
                tid, prio, ttl = parts[1], parts[2], parts[3]
                due = parts[4] or ""
                nxt = parts[5] or ""
            end
            local key = (#tid > 0) and tid or ttl
            if not local_wb_done[key] then
                local is_now = ((#active_now_id > 0 and tid == active_now_id) or (#active_now_t > 0 and ttl == active_now_t))
                local obj = {
                    id = tid,
                    prio = tonumber(prio) or 2,
                    title = ttl,
                    due = due,
                    next = nxt,
                    isNow = is_now,
                }
                if is_now and not now_entry then
                    now_entry = obj
                else
                    others[#others + 1] = obj
                end
            end
        end
    end
    if not now_entry and #active_now_t > 0 then
        local nkey = (#active_now_id > 0) and active_now_id or active_now_t
        if not local_wb_done[nkey] then
            now_entry = {
                id = active_now_id,
                prio = 0,
                title = active_now_t,
                due = w_data.now_due or "",
                next = "",
                isNow = true,
            }
        end
    end
    if now_entry then task_list[#task_list + 1] = now_entry end
    for i = 1, #others do task_list[#task_list + 1] = others[i] end

    render_home()
    if cur_view == 1 then render_health_detail() end
    if cur_view == 2 then render_wb_detail() end
end
MUI.load_files = load_dashboard_files

if ok_dm and dataman and dataman.subscribe then
    local function sub(name, fn)
        pcall(dataman.subscribe, name, root, function(_, v) pcall(fn, v) end)
    end
    sub("timeHour", function(v) local x = math.floor(v / 256); if x >= 0 and x <= 23 then st.h = x; draw_clock() end end)
    sub("timeMinute", function(v) local x = math.floor(v / 256); if x >= 0 and x <= 59 then st.m = x; draw_clock() end end)
    sub("dateMonth", function(v) local x = math.floor(v / 256); if x >= 1 and x <= 12 then st.mon = x; draw_clock() end end)
    sub("dateDay", function(v) local x = math.floor(v / 256); if x >= 1 and x <= 31 then st.day = x; draw_clock() end end)
    sub("dateWeek", function(v) local x = math.floor(v / 256); if x >= 0 and x <= 7 then st.wk = x; draw_clock() end end)
    sub("systemStatusBattery", function(v) local x = math.floor(v / 256); if x >= 0 and x <= 100 then st.bat = x; draw_clock() end end)
    sub("healthHeartRate", function(v) local x = math.floor(v / 256); st.hr = (x >= 30 and x <= 230) and x or 0; draw_clock() end)
    sub("healthStepCount", function(v) local x = math.floor(v / 256); if x >= 0 and x <= 200000 then st.steps = x; draw_clock() end end)
    sub("healthOxygenSpO2", function(v) local x = math.floor(v / 256); st.spo2 = (x >= 50 and x <= 100) and x or 0; draw_clock() end)
    sub("healthCalorie", function(v) local x = math.floor(v / 256); if x >= 0 and x <= 20000 then st.cal = x; draw_clock() end end)
end

show_view(0)
draw_clock(true)
load_dashboard_files(true)

if lvgl.Timer then
    pcall(function()
        MUI.poll_tmr = lvgl.Timer({
            period = 25000,
            cb = function()
                pcall(load_dashboard_files, false)
            end,
        })
        MUI.undo_tmr = lvgl.Timer({
            period = 1000,
            cb = function()
                MUI.tick_supp_1s()
            end,
        })
        MUI.undo_running = true
        if not MUI.undo_is_active() then
            MUI.idle_undo_tmr()
        end
    end)
end
'''


def build_dashboard_watchface(
    output_path: Path,
    *,
    health_summary: dict,
    wb_summary: dict,
    wf_id: str = "167299114",
    name: str = "个人中枢",
) -> Path:
    files: dict[str, bytes] = {
        "lua/main.lua": DASHBOARD_LUA_SOURCE.lstrip().encode("utf-8"),
        "lua/health_seed.txt": format_health_kv(health_summary).encode("utf-8"),
        "lua/wb_seed.txt": format_workbench_kv(wb_summary).encode("utf-8"),
    }
    for asset_name in (
        "bg_home_calm.png",
        "bg_home_alert.png",
        "bg_detail.png",
        "arc_bat_hi.png",
        "arc_bat_mid.png",
        "arc_bat_low.png",
    ):
        ap = WF_ASSETS_DIR / asset_name
        if ap.is_file():
            files[f"lua/{asset_name}"] = ap.read_bytes()

    data = build_lua_watchface(
        wf_id=wf_id,
        name=name,
        files=files,
        main_entry="lua/main.lua",
        use_bundled_preview=True,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(data)
    return output_path
