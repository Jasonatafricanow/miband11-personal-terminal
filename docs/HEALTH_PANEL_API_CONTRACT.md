# Unified Clinical Ledger & Spine — Frontend API Contract (v1)

> Frozen backend contract for `/app/health/` (served via fnOS `:8001/app/health/` AND HomeHub `:8780/app/health/` / Tailscale `:8443/app/health/`, zero new ports).
> Approved UI Direction: **Direction 1 — 临床检视台（Clinical Ledger & Spine）** (`design-demos/dir-1.html`, `design-demos/direction-approved.md`).

## 1. Entry & Prefix Rewrite Discipline

Both **fnOS `health` shim** (`fnos_health_shim.py`) and **HomeHub `zhongshu-gateway`** (`gateway.py`) expose `/app/health/` with:
- Main target (`/*`): `127.0.0.1:8788` (`miband-sync`, stripped prefix `/app/health`)
- Sub-route (`/nutrition/*`): `127.0.0.1:3456` (`nutrition-tracker-mcp`, stripped prefix `/app/health/nutrition`)
- HTML/JS/CSS link rewriting covers: `api`, `nutrition`, `tracks`, `family`, `football`, `console`, `assets`, `static`.

**Frontend URL Rule**:
- Always call literal root-relative paths `fetch("/api/...")` and `fetch("/nutrition/api/...")` (and `new EventSource("/nutrition/api/stream?memberId=...")`).
- Never hardcode `:8788`, `:3456`, or `/app/health` inside JS strings — both gateways rewrite leading `"/api/` and `"/nutrition/` cleanly.
- Cross-panel `.pb-hub` bar stays present on desktop (`#1D1D1C`) and is auto-hidden inside `HomeHub-Android` `HubWebPane`.

## 2. Authentication & Multi-User Isolation (Server-Enforced)

- **fnOS Entry**: `trim_http_cgi` injects `X-Trim-UserId` (e.g. `2001` Member A / `2002` Member B), `X-Trim-Username`, `X-Trim-IsAdmin`; `fnos_health_shim.py` verifies & signs `X-Health-Auth-*` (HMAC-SHA256).
- **HomeHub App Entry**: `zhongshu-gateway` verifies WorkBench Owner Token and signs `X-Health-Auth-*` (`source=homehub`, `member=owner`).
- **Strict Adult Isolation**:
  - `owner` (Member A): allowed views `["owner", "kid"]`. Accessing `partner` returns `403 FORBIDDEN_MEMBER`.
  - `partner` (Member B): allowed views `["partner", "kid"]`. Accessing `owner`, `/api/data`, `/api/sports/*`, `/api/tracks/*` returns `403 FORBIDDEN_MEMBER`.
  - Unmapped fnOS user (e.g. UID `2003`): fails closed with `403 UNMAPPED_USER`.
- **Background Agent Anomalies & Canonical Interpretation Skill**: `GET /api/agent/family-anomalies` + `GET /api/agent/interpretation-guide` (`?format=markdown`, service token only; `403` for browser users; canonical skill `health-data-interpretation`) + `nutrition-tracker-mcp :3457` MCP (`MCP_HTTP_TOKEN`).

## 3. Bootstrap & Perspective Switching

### `GET /api/me?as=<memberId>`
Returns active authenticated identity, allowed child co-management switcher, and capability flags driving module visibility:

```json
{
  "ok": true,
  "assistantName": "Assistant",
  "actor": { "memberId": "owner", "name": "Member A", "role": "guardian", "mode": "performance", "source": "fnos", "isAdmin": true },
  "viewAs": "owner",
  "viewMember": { "memberId": "owner", "name": "Member A", "role": "guardian", "mode": "performance" },
  "allowedViews": [
    { "memberId": "owner", "name": "Member A", "role": "guardian", "mode": "performance", "relation": "self" },
    { "memberId": "kid", "name": "Child", "role": "child", "mode": "general", "relation": "child" }
  ],
  "capabilities": {
    "physioLive": true,
    "appleHealthArchive": false,
    "proSports": true,
    "football": true,
    "tracksVault": true,
    "nutrition": true,
    "nutritionPerformance": true,
    "sharedKitchen": true
  },
  "routes": { "nutritionBase": "/nutrition", "physioBase": "" }
}
```

- When switching spine switcher to `kid` (`?as=kid`), re-fetch `/api/me?as=kid`, `/api/member/physio?as=kid`, `/nutrition/api/snapshot?memberId=kid`, and `/nutrition/api/household?view=timeline&memberId=kid`.

## 4. Personal Physiology, Sports & Tracks APIs (`miband-sync :8788`)

| Endpoint | Scope | Purpose |
|---|---|---|
| `GET /api/member/physio?as=<id>&days=45` | `allowed` | Unified member physiology: `kind="live_wearable"` (owner: `data` incl. `ewmaReadiness`/`illnessRecovery`/`circadianRisk`/`hrMotionResiduals`/`workoutTelemetry`/`loadTrend`/`recovery`/`matches`/`pre`/`tests`, `deskStatus`, `timelineDay`), `kind="apple_health_archive"` (`partner`: sanitized `member_b_apple_health` life phases, sleep audit, yearly vitals, workouts, routes), `kind="child_profile"` (`kid`). |
| `GET /api/data` | `owner` | Live wearable + football dashboard data (now includes `ewmaReadiness`). |
| `GET /api/desk-status` | `owner` | Live band state (`bandState`) & SmartSpO2 scheduler (`spo2Scheduler`). |
| `GET /api/mobile/timeline/day?date=YYYY-MM-DD` | `owner` | 7-source all-day physiological & behavioral timeline. |
| `GET /api/sports/pro-profile?days=90` | `owner` | 472-session PMC (CTL/ATL/TSB), Foster Monotony/Strain, Seiler 80/20, Uth VO2max, Daniels VDOT, sport mix, aerobic decoupling. |
| `GET /api/sports/workout-track?start_ts_ms=<ms>&max_points=500` | `owner` | Phase-tagged 1 Hz workout GPS points (`lat`, `lon`, `gcjLat`, `gcjLon`, `speedKmh`, `hr`, `cadence`, `altM`, `phase`, `phaseIdx`), `region`, `needsGcj02`, `phases`, `telemetrySummary`, and `availableGpsWorkouts`. Omit `start_ts_ms` to auto-select latest GPS workout. |
| `GET /api/tracks/overview?region=&year=&category=` | `owner` | 8-year GPS trajectory vault (421 tracks, 200 clusters, 65 mine sites) for shared Leaflet map tab. |
| `POST /api/upload-gpx`, `/api/quick-match`, `/api/calibrate-pitch`, `/api/delete-match`, `/api/delete-test` | `owner` | Football FIT/GPX upload, quick match, satellite pitch drag calibration (4-path cross-52m recomputation), deletion. |
| `POST /api/tracks/{snap-osrm,clusters/calibrate,clusters/label,mines/upsert,mines/delete,mines/import,mines/rematch,import-google-timeline}` | `owner` | Shared trajectory map calibration & 3-format import (FIT/GPX, Google Timeline JSON, KML/KMZ/GeoJSON). |

## 5. Personal Nutrition & Shared Kitchen/Pantry/Meds APIs (`nutrition-tracker-mcp :3456` via `/nutrition`)

| Endpoint | Scope | Purpose |
|---|---|---|
| `GET /nutrition/api/session` | authenticated | Returns `{ csrfToken, hubTitle, navLinks, actor }`. Send `X-Nutrition-CSRF: <csrfToken>` on writes. |
| `GET /nutrition/api/snapshot?memberId=<id>` | `allowed` | Full personal ledger snapshot for `owner`, `partner`, or `kid` (today intake/targets, macros, meals, supplements, 14-day history, profile, carb cycling). |
| `GET /nutrition/api/advisory?memberId=<id>` | `allowed` | Optional carb-cycling & training template advisory (`performance` mode only). |
| `GET /nutrition/api/stream?memberId=<id>` | `allowed` | Per-member isolated SSE real-time stream (zero cross-member leakage). |
| `GET /nutrition/api/household?view=pantry\|pantry_alerts\|kitchen\|cookbook\|menu` | **shared household** | Shared fridge inventory, expiry alerts, menus, cookbook. |
| `GET /nutrition/api/household?view=meals\|meds\|timeline\|workouts&memberId=<id>` | `allowed` | Member-filtered meals, recent doses (with shared `cabinet`), symptom/dose timeline, manual workouts. |
| `POST /nutrition/api/mcp-dispatch` (`{ memberId, tool, args }`) | `allowed` | Personal writes (`log_meal_items`, `delete_meal_item`, `update_meal_item`, `add_food_to_library`, `update_supplement_stack`, `manage_supplement_plan`, `log_morning_checkin`, `set_profile`, `set_day_context`, `update_weekly_schedule`, `calibrate_metabolic_tdee`, `mark_intake_complete`). |
| `POST /nutrition/api/mcp-dispatch` (`{ op, args }`) | **shared** (`med` fix checked against `allowed`) | Shared kitchen/pantry writes (`pantry`, `menu`, `kitchen_pref`, `kitchen_recipe`, `food_add`) automatically stamped with authenticated actor's name (`Member A` / `Member B`); `med` dose/symptom fix/remove strictly checks target record belongs to `allowed`. |

## 6. UI Layout & Role-Adaptive Visibility (Clinical Ledger & Spine)

1. **Left Sticky Spine (`264px`; collapses to compact top summary strip on `< 960px` mobile)**:
   - Perspective switcher pill: shows ONLY `allowedViews` (`[Member A | Child · 共管]` or `[Member B | Child · 共管]`; never shows other adults).
   - Current person's primary status numeral (Owner: Readiness Score + RHR/Sleep/Remaining kcal; Member B: Canonical vs Recent 30d RHR & Sleep + Remaining kcal; Child: Recent meals + active symptom/dose status).
   - Active clinical alerts + fridge expiry alert pill.
   - Quick actions: 记一餐 / 补剂打卡 / 刷新.
2. **Right Main Content (4 Top Tabs, dynamically gated by `capabilities`)**:
   - **Tab 1 · 今日总览（生理 × 能量耦合）**:
     - Owner: 24h physiological timeline ruler + sleep/RHR/SpO2 + Brage 3-tier residuals + today's calorie/macro quota + quick meal log + supplement stack.
     - Member B: Apple Watch life-phase baseline selector + sleep quality audit + today's daily nutrition & supplements (general view, no forced carb-cycling).
     - Child: Recent meals + symptom/dose timeline + daily supplements.
   - **Tab 2 · 饮食与代谢**:
     - Meal table (edit grams / delete), custom food library add, 14-day ledger, morning checkin.
     - `capabilities.nutritionPerformance === true` expands carb-cycling weekly plan + TDEE damped calibration; hidden cleanly in `general` mode.
   - **Tab 3 · 运动与轨迹** (shown when `capabilities.proSports || capabilities.appleHealthArchive`; hidden for `kid`):
     - Owner: 472-session PMC/ACWR/VO2max/VDOT + **Shared Leaflet Map** supporting 3 modes: (a) 1 Hz phased workout tracks (`/api/sports/workout-track`, phase/HR/speed coloring + clickable phase rows), (b) Football specialist (dynamic `metabolic.pitch_mode` / `sprint_thresh_kmh` / `hsr_thresh_kmh`, satellite drag calibration, `metrics_recomputed=false` warning), (c) 8-year track & mine vault (`/api/tracks/overview`) + unified 3-format import (FIT/GPX, Google Timeline, KML/GeoJSON).
     - Member B: Apple Watch workout breakdown + **Shared Leaflet Map** rendering their `archive.routes` polylines.
   - **Tab 4 · 厨房与药箱（家庭共享）**:
     - Explicit "家庭共享 · 操作自动署名" banner, fridge expiry banner + category-grouped collapsible pantry + quick add/edit/use/discard, menus & cookbook, shared medicine cabinet + current-perspective dose/symptom timeline & correction.
