# miband11-personal-terminal Agent Instructions

Concise engineering contract for code-changing agents working across `miband-sync/`, `rpk-shared/`, `band-*-rpk/`, and `android-bridge/`.

## Core Invariants & SSOT
- **Shared watch SSOT**: `rpk-shared/` (`interconnect.js`, `kettlebell.js`) is the single source of truth shared across all 4 `band-*-rpk` QuickApps; never fork shared protocol or rep-counting logic per watch app.
- **Governed 3-tool MCP**: Preserve the 3-tool JSON-RPC surface (`miband.query`, `miband.memory`, `miband.intervene` in `miband-sync/miband_sync/mcp_server.py`), owner-token memory admission, fail-closed purge rollback, and non-bypassable 6-layer guardrails (`intervention_agent.py`, `memory_governance.py`).
- **No silent swallows in sync core**: Do not introduce bare `except Exception: pass` or silent fallbacks in sync, calibration, SpO2 scheduling, or governance logic.

## Untrusted Boundaries
- Validate framing, lengths, paths, auth tokens, and schemas once at ingress/egress:
  - BLE/SPPv2 frames (`miwear_ble.py`, `xiaomi_v2.py`, `xiaomi_proto.py`, `android-bridge/`).
  - HTTP consoles & bridges (`server.py`, `web_console.py`, `mobile_bridge.py`, `football_web.py`, `http_utils.py`).
  - Archive & binary imports (`vault_merger.py`, `garmin_fit.py`, `gb_importer.py`) — cap ZIP/file sizes and prevent path traversal.
  - Watch RPK/watchface bridge payloads (`band_bridge.py`, `watchface_builder.py`, `rpk-shared/`).

## Testing Law
- Cover protocol frames, imports, guardrails, and biomechanical invariants (`node rpk-shared/kettlebell.test.mjs`, `pytest` in `miband-sync/`, and `python scripts/demo_agent_closed_loop.py`) using real fixtures and boundary fakes.
- Do not patch private `_methods` in new tests; never weaken assertions or add silent skips.

## Static Ratchets & Net LOC
- `miband-sync/scripts/check_ruff_baseline.py` enforces `E, F, I, UP, B, BLE001, C901` across `miband_sync/` and `tests/`, plus `SLF001` on `miband_sync/`, against `miband-sync/scripts/ruff-baseline.json`.
- Never add `BLE001`, `C901`, or `SLF001` to global Ruff `ignore`; existing debt may only shrink monotonically.
- Review Net LOC on bugfixes and refactors (prefer shrinking or neutral diffs); minimize indirection.
