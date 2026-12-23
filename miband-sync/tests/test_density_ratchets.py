"""Anti-entropy ratchets guarding dehydrated module LOC ceilings and Ruff baseline invariants."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "miband_sync"
BASELINE_PATH = ROOT / "scripts" / "ruff-baseline.json"

# Hard LOC ceilings for dehydrated & extracted modules (prevents AI re-bloating).
_MODULE_LOC_CEILINGS: dict[str, int] = {
    "config.py": 260,
    "cli.py": 1200,
    "web_console.py": 1420,
    "mobile_bridge.py": 2200,
    "mobile_timeline.py": 1320,
    "football_store.py": 2800,
    "football_geo.py": 450,
}

# Newly extracted submodules must remain permanently debt-free in the Ruff baseline.
_ZERO_DEBT_MODULES: tuple[str, ...] = (
    "miband_sync/football_geo.py",
    "miband_sync/mobile_timeline.py",
)

_ZERO_DEBT_CODES: frozenset[str] = frozenset(
    {
        "F401",
        "F841",
        "SLF001",
        "I001",
        "UP012",
        "UP035",
        "UP037",
        "B007",
        "B008",
        "B011",
        "B023",
        "B905",
        "E401",
        "E402",
        "E731",
    }
)


def test_dehydrated_module_loc_ceilings() -> None:
    for filename, max_lines in _MODULE_LOC_CEILINGS.items():
        path = PKG_DIR / filename
        assert path.is_file(), f"expected module missing: {filename}"
        actual = len(path.read_text(encoding="utf-8").splitlines())
        assert actual <= max_lines, f"{filename} regressed above LOC ratchet: {actual} > {max_lines}"


def test_ruff_baseline_ratchet_invariants() -> None:
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    entries: dict[str, int] = {str(k): int(v) for k, v in data["entries"].items()}

    assert sum(entries.values()) <= 726
    ble_total = sum(v for k, v in entries.items() if k.endswith("|BLE001"))
    assert ble_total <= 6, f"BLE001 baseline regressed: {ble_total} > 6"

    for key, count in entries.items():
        file_rel, code = key.rsplit("|", 1)
        assert count > 0
        assert code not in _ZERO_DEBT_CODES, f"Eliminated Ruff code re-entered baseline: {key}"
        assert file_rel not in _ZERO_DEBT_MODULES, f"Extracted submodule must stay debt-free: {key}"


def test_redline_modules_remain_intact() -> None:
    import miband_sync.imu_denoiser as imu_denoiser
    import miband_sync.vault_merger as vault_merger

    assert hasattr(imu_denoiser, "lever_arm_compensate")
    assert hasattr(vault_merger, "merge_historical_archives_into_master")
