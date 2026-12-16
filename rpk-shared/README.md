# `rpk-shared/` — Shared Vela QuickApp Interconnect Library

Common `@system.interconnect` lifecycle, JSON frame parsing, watchface bridge field sanitization, and silent `autoClose` helpers shared by all 4 Xiaomi Smart Band 11 QuickApps:

- `band-health-rpk` (`src/common/store.js`)
- `band-workbench-rpk` (`src/common/store.js`)
- `band-focus-rpk` (`src/pages/index/index.ux`)
- `band-football-rpk` (`src/pages/index/index.ux`)

Verified to bundle cleanly with Xiaomi Vela `aiot-toolkit` (`npm run build`).
