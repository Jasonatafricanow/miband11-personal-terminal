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


def format_health_kv(summary: dict) -> str:
    """Format band_bridge.build_band_summary() into structured key=value lines for Lua watchface."""
    d = summary.get("diet") or {}
    s = summary.get("sleep") or {}
    supps = (summary.get("supplements") or [])[:10]
    todo = [_clean_kv(x.get("name")) for x in supps if not x.get("taken")]
    done = len(supps) - len(todo)
    cb = ((summary.get("recipes") or {}).get("cookbook") or [])[:6]
    recs = [_clean_kv(x.get("name")) for x in cb if _clean_kv(x.get("name"))]

    def _v(x: object, default: str = "--") -> str:
        if x is None or x == "":
            return default
        return _clean_kv(x)

    lines = [
        f"updated={_v(summary.get('updatedAt'), '--:--')}",
        f"date={_v(d.get('date'), '')}",
        f"carb={_v(d.get('carb'), '常规')}",
        f"rem_kcal={_v(d.get('remKcal'))}",
        f"intake_kcal={_v(d.get('intakeKcal'))}",
        f"target_kcal={_v(d.get('targetKcal'))}",
        f"rem_p={_v(d.get('remP'))}",
        f"rem_c={_v(d.get('remC'))}",
        f"rem_f={_v(d.get('remF'))}",
        f"target_p={_v(d.get('targetP'))}",
        f"target_c={_v(d.get('targetC'))}",
        f"target_f={_v(d.get('targetF'))}",
        f"supp_done={done}",
        f"supp_total={len(supps)}",
        f"supp_todo={' / '.join(todo[:4]) if todo else '今日已全部完成'}",
        f"sleep_h={_v(s.get('hours'))}",
        f"deep_pct={_v(s.get('deepPct'))}",
        f"rhr={_v(s.get('rhr'))}",
        f"weight_kg={_v(s.get('weightKg'))}",
        f"recipes={' / '.join(recs[:3]) if recs else '暂无菜谱'}",
        f"supp_count={len(supps)}",
        f"rec_count={len(recs)}",
    ]
    for idx, it in enumerate(supps, start=1):
        name = _clean_kv(it.get("name"))
        dose = _clean_kv(it.get("dose") or it.get("timing") or "1份")
        taken = "1" if it.get("taken") else "0"
        full = _clean_kv(it.get("fullName") or name)
        lines.append(f"s{idx}={name}|{dose}|{taken}|{full}")
    for idx, rname in enumerate(recs, start=1):
        lines.append(f"r{idx}={rname}")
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
        "updated_seq=0",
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

local render_home -- forward declare
local function show_view(idx)
    cur_view = idx
    set_hidden(view_home, idx ~= 0)
    set_hidden(view_health, idx ~= 1)
    set_hidden(view_wb, idx ~= 2)
    if idx == 0 and render_home then render_home() end
end

-- ==================== VIEW 0: PORCELAIN LIGHT HOME ====================
local bg_home = add_img(view_home, "bg_home_calm.png", 0, 0)
local cur_home_bg = "bg_home_calm.png"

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

-- Live vitals inside frosted porcelain capsule (y=106..134)
local lbl_vitals = add_label(view_home, "--% · 心-- · 0步", "#334155", 16, {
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

-- 3 sub-panes inside view_health (y=84..426, clear of top back pill and bottom dock)
local pane_supp = add_box(view_health, { x = 0, y = 84, w = W, h = 342, bg_color = 0xFFFFFF, bg_opa = 0 })
local pane_diet = add_box(view_health, { x = 0, y = 84, w = W, h = 342, bg_color = 0xFFFFFF, bg_opa = 0 })
local pane_body = add_box(view_health, { x = 0, y = 84, w = W, h = 342, bg_color = 0xFFFFFF, bg_opa = 0 })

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
    local name_lbl = add_label(card, "--", "#0F172A", 19, { x = 56, y = 12, w = 128, h = 26 }, true)
    local dose_lbl = add_label(card, "--", "#64748B", 15, { x = 56, y = 42, w = 128, h = 22 }, false)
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

-- --- Health Tab 1: 饮食 & 家庭菜谱 ---
local diet_card = add_box(pane_diet, {
    x = 10, y = 4, w = 192, h = 166, radius = 24,
    bg_color = 0xFFFFFF, bg_opa = 242,
    border_width = 1, border_color = 0xA7F3D0, border_opa = 210,
})
local d_title = add_label(diet_card, "今日饮食 · 常规", "#047857", 17, { x = 14, y = 10 }, true)
local d_kcal  = add_label(diet_card, "已-- / 余-- kcal", "#0F172A", 18, { x = 14, y = 36 }, true)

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

-- --- Health Tab 2: 睡眠 & 手环实时体征 ---
local sleep_card = add_box(pane_body, {
    x = 10, y = 4, w = 192, h = 136, radius = 24,
    bg_color = 0xFFFFFF, bg_opa = 242,
    border_width = 1, border_color = 0xDDD6FE, border_opa = 220,
})
add_label(sleep_card, "昨晚睡眠", "#6D28D9", 17, { x = 14, y = 10 }, true)
local b_weight = add_label(sleep_card, "--kg", "#64748B", 15, {
    align = { type = lvgl.ALIGN.TOP_RIGHT, x_ofs = -14, y_ofs = 12 },
}, false)
local b_sleep_h = add_label(sleep_card, "待今晚同步", "#0F172A", 28, { x = 14, y = 40 }, true)
local b_sleep_sub = add_label(sleep_card, "深睡-- · 静息--", "#475569", 16, { x = 14, y = 90 }, false)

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
local lbl_h_apex = add_label(view_health, "--% · 同步 --:--", "#64748B", 14, {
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
    if h_data.date and #h_data.date > 0 then return h_data.date end
    if st.mon > 0 and st.day > 0 then return string.format("%02d-%02d", st.mon, st.day) end
    return "today"
end

local function load_local_supp_state()
    local kv = parse_kv_file(SUPP_STATE_FILE)
    if not kv then return end
    if kv._date ~= today_key() then
        local_supp_ov = {}
        return
    end
    local ov = {}
    for k, v in pairs(kv) do
        if k ~= "_date" then
            ov[k] = (v == "1")
        end
    end
    local_supp_ov = ov
end

local function save_local_supp_state()
    pcall(function()
        local f = io.open(SUPP_STATE_FILE, "w")
        if not f then return end
        f:write("_date=" .. today_key() .. "\n")
        for k, v in pairs(local_supp_ov) do
            f:write(k .. "=" .. (v and "1" or "0") .. "\n")
        end
        f:close()
    end)
end

local function queue_dose_for_quickapp(full_name, dose)
    pcall(function()
        local f = io.open(PENDING_DOSE_FILE, "a")
        if not f then return end
        f:write(tostring(full_name or "") .. "|" .. tostring(dose or "1份") .. "\n")
        f:close()
    end)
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
        local upd = (w_data.updated and #w_data.updated > 0 and w_data.updated ~= "--:--")
            and w_data.updated or (h_data.updated or "--:--")
        local rhr_s = (h_data.rhr and h_data.rhr ~= "--") and (" · 静" .. tostring(h_data.rhr)) or ""
        lbl_home_apex:set({ text = "同步" .. upd .. rhr_s })
        lbl_w_apex:set({ text = "进行" .. (w_data.doing or "0") .. " · 待办" .. (w_data.active_next or tostring(#task_list)) })
    end)
end

local function render_health_detail()
    pcall(function()
        set_hidden(pane_supp, health_tab ~= 0)
        set_hidden(pane_diet, health_tab ~= 1)
        set_hidden(pane_body, health_tab ~= 2)

        for i = 1, 3 do
            local active = (health_tab == (i - 1))
            h_tabs[i].box:set({ bg_opa = active and 255 or 0 })
            h_tabs[i].lbl:set({ text_color = active and "#1D4ED8" or "#64748B" })
        end

        -- Tab 0: Supplements
        local s_done, s_tot = count_supps()
        local max_pg = math.max(1, math.ceil(#supp_list / 3))
        if supp_page > max_pg then supp_page = 1 end
        if supp_page < 1 then supp_page = max_pg end
        lbl_sp_hdr:set({ text = "补剂打卡 " .. tostring(s_done) .. "/" .. tostring(s_tot) })
        lbl_sp_pg:set({ text = tostring(supp_page) .. "/" .. tostring(max_pg) })

        local base = (supp_page - 1) * 3
        for i = 1, 3 do
            local item = supp_list[base + i]
            local row = supp_rows[i]
            if item then
                set_hidden(row.card, false)
                row.name:set({
                    text = trim_utf8(item.name, 9),
                    text_color = item.taken and "#047857" or "#0F172A",
                })
                row.dose:set({
                    text = trim_utf8(item.dose, 12),
                    text_color = item.taken and "#059669" or "#64748B",
                })
                if item.taken then
                    row.card:set({ bg_color = 0xECFDF5, border_color = 0x10B981, border_opa = 180 })
                    row.chk:set({ bg_color = 0x10B981, border_color = 0x059669 })
                    row.chk_lbl:set({ text = "✓" })
                else
                    row.card:set({ bg_color = 0xFFFFFF, border_color = 0xCBD5E1, border_opa = 180 })
                    row.chk:set({ bg_color = 0xF1F5F9, border_color = 0x94A3B8 })
                    row.chk_lbl:set({ text = "" })
                end
            else
                set_hidden(row.card, true)
            end
        end

        -- Tab 1: Diet & Recipes
        d_title:set({ text = "今日饮食 · " .. (h_data.carb or "常规") .. "日" })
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

        -- Tab 2: Sleep & Live Vitals
        b_weight:set({ text = (h_data.weight_kg and h_data.weight_kg ~= "--") and (h_data.weight_kg .. "kg") or "" })
        if h_data.sleep_h and h_data.sleep_h ~= "--" then
            b_sleep_h:set({ text = h_data.sleep_h .. " 小时" })
        else
            b_sleep_h:set({ text = "待今晚同步" })
        end
        b_sleep_sub:set({
            text = "深睡" .. (h_data.deep_pct or "--") .. "% · 静息" .. (h_data.rhr or "--"),
        })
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
    render_health_detail()
end

open_health_hub = function()
    health_tab = 0
    supp_page = 1
    render_health_detail()
    show_view(1)
end

toggle_supp_slot = function(slot)
    local idx = (supp_page - 1) * 3 + slot
    local item = supp_list[idx]
    if not item then return end
    item.taken = not item.taken
    local_supp_ov[item.name] = item.taken
    save_local_supp_state()
    if item.taken then
        queue_dose_for_quickapp(item.full, item.dose)
    end
    render_health_detail()
    render_home()
end

make_clickable(btn_sp_prev, function()
    local max_pg = math.max(1, math.ceil(#supp_list / 3))
    supp_page = (supp_page <= 1) and max_pg or (supp_page - 1)
    render_health_detail()
end)
make_clickable(btn_sp_next, function()
    local max_pg = math.max(1, math.ceil(#supp_list / 3))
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

-- ==================== CLOCK & FILE REFRESH ====================
local function draw_clock()
    pcall(function()
        local hh_s = string.format("%02d", st.h)
        local mm_s = string.format("%02d", st.m)
        local hm_s = hh_s .. ":" .. mm_s
        lbl_hh:set({ text = hh_s })
        lbl_mm:set({ text = mm_s })
        lbl_h_time:set({ text = hm_s })
        lbl_w_time:set({ text = hm_s })
        local wk_s = WEEK_CN[st.wk % 7] or ""
        if st.mon > 0 and st.day > 0 then
            lbl_date:set({ text = string.format("%d/%d %s", st.mon, st.day, wk_s) })
        else
            lbl_date:set({ text = wk_s })
        end
        lbl_vitals:set({ text = string.format("%d%% · 心%d · %d步", st.bat, st.hr, st.steps) })
        lbl_h_apex:set({ text = string.format("电%d%% · 同步%s", st.bat, h_data.updated or "--:--") })
        if cur_view == 1 and health_tab == 2 then
            render_health_detail()
        end
    end)
end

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

local function load_dashboard_files()
    local h_seed = parse_kv_file(DIR .. "health_seed.txt")
    local h_live = parse_kv_file("/data/quickapp/files/com.jason.healthband/wf_data.txt")
    h_data = merge_kv(h_seed, h_live)

    local w_seed = parse_kv_file(DIR .. "wb_seed.txt")
    local w_live = parse_kv_file("/data/quickapp/files/com.jason.workbench/wf_data.txt")
    w_data = merge_kv(w_seed, w_live)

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
                local taken = (parts[3] == "1")
                if local_supp_ov[nm] ~= nil then taken = local_supp_ov[nm] end
                supp_list[#supp_list + 1] = {
                    name = nm,
                    dose = (parts[2] and #parts[2] > 0) and parts[2] or "1份",
                    taken = taken,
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

if ok_dm and dataman and dataman.subscribe then
    local function sub(name, fn)
        pcall(dataman.subscribe, name, root, function(_, v) pcall(fn, v) end)
    end
    sub("timeHour", function(v) st.h = math.floor(v / 256); draw_clock() end)
    sub("timeMinute", function(v) st.m = math.floor(v / 256); draw_clock() end)
    sub("dateMonth", function(v) st.mon = math.floor(v / 256); draw_clock() end)
    sub("dateDay", function(v) st.day = math.floor(v / 256); draw_clock() end)
    sub("dateWeek", function(v) st.wk = math.floor(v / 256); draw_clock() end)
    sub("systemStatusBattery", function(v) st.bat = math.floor(v / 256); draw_clock() end)
    sub("healthHeartRate", function(v) st.hr = math.floor(v / 256); draw_clock() end)
    sub("healthStepCount", function(v) st.steps = math.floor(v / 256); draw_clock() end)
    sub("healthOxygenSpO2", function(v) st.spo2 = math.floor(v / 256); draw_clock() end)
    sub("healthCalorie", function(v) st.cal = math.floor(v / 256); draw_clock() end)
end

show_view(0)
draw_clock()
load_dashboard_files()

if lvgl.Timer then
    pcall(function()
        lvgl.Timer({
            period = 4000,
            cb = function()
                load_dashboard_files()
            end,
        })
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
    for asset_name in ("bg_home_calm.png", "bg_home_alert.png", "bg_detail.png"):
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
