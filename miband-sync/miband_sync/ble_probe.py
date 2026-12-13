"""Phase 2 Step 1: Safe, read-only BLE scanner & GATT inspector for Mi Band 11 on NAS hci0.

Usage (on NAS after `sudo apt install -y bluez && sudo systemctl enable --now bluetooth`):
    python3 -m miband_sync.ble_probe --adapter hci0 --mac-suffix EE:FF --inspect-gatt

Safety guarantee:
    This tool ONLY scans BLE advertisements and reads GATT service/characteristic metadata.
    It NEVER writes characteristics, NEVER initiates unbind/reset, and NEVER modifies the band.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from .miwear_ble import KNOWN_XIAOMI_UUIDS


async def scan_devices(
    adapter: str = "hci0",
    mac: str = "",
    mac_suffix: str = "EE:FF",
    timeout: float = 12.0,
) -> list[dict[str, Any]]:
    try:
        from bleak import BleakScanner
    except ImportError as exc:
        raise RuntimeError(
            "bleak is required for BLE operations. Install with: pip install -e '.[ble]'"
        ) from exc

    target_mac = mac.strip().upper()
    target_suffix = mac_suffix.strip().upper()

    discovered = await BleakScanner.discover(timeout=timeout, adapter=adapter, return_adv=True)
    matches: list[dict[str, Any]] = []
    for addr, (dev, adv) in discovered.items():
        addr_u = addr.upper()
        name = dev.name or adv.local_name or ""
        service_uuids = [u.lower() for u in (adv.service_uuids or [])]
        is_match = False
        if target_mac and addr_u == target_mac:
            is_match = True
        elif target_suffix and addr_u.endswith(target_suffix):
            is_match = True
        elif any(k in name.lower() for k in ("xiaomi", "smart band 11", "mi band")):
            is_match = True
        elif any(u in service_uuids for u in ("0000fe95-0000-1000-8000-00805f9b34fb", "0000fdab-0000-1000-8000-00805f9b34fb")):
            is_match = True

        if is_match:
            matches.append(
                {
                    "address": addr_u,
                    "name": name,
                    "rssi": adv.rssi,
                    "service_uuids": service_uuids,
                    "manufacturer_ids": sorted(list((adv.manufacturer_data or {}).keys())),
                    "service_data_uuids": sorted(list((adv.service_data or {}).keys())),
                }
            )
    matches.sort(key=lambda item: (item["rssi"] is None, -(item["rssi"] or -999)))
    return matches


async def inspect_gatt_readonly(address: str, adapter: str = "hci0", timeout: float = 15.0) -> dict[str, Any]:
    try:
        from bleak import BleakClient
    except ImportError as exc:
        raise RuntimeError(
            "bleak is required for BLE operations. Install with: pip install -e '.[ble]'"
        ) from exc

    services_out: list[dict[str, Any]] = []
    async with BleakClient(address, adapter=adapter, timeout=timeout) as client:
        for svc in client.services:
            chars_out = []
            for ch in svc.characteristics:
                uuid_l = ch.uuid.lower()
                chars_out.append(
                    {
                        "uuid": uuid_l,
                        "known_role": KNOWN_XIAOMI_UUIDS.get(uuid_l),
                        "properties": list(ch.properties),
                        "handle": ch.handle,
                    }
                )
            svc_u = svc.uuid.lower()
            services_out.append(
                {
                    "uuid": svc_u,
                    "known_role": KNOWN_XIAOMI_UUIDS.get(svc_u),
                    "characteristics": chars_out,
                }
            )
    return {
        "address": address.upper(),
        "adapter": adapter,
        "service_count": len(services_out),
        "services": services_out,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe read-only BLE probe for Mi Band 11 on NAS hci0")
    parser.add_argument("--adapter", default="hci0", help="BlueZ HCI adapter (default: hci0)")
    parser.add_argument("--mac", default="", help="Exact MAC address (optional)")
    parser.add_argument("--mac-suffix", default="EE:FF", help="MAC suffix filter (default: EE:FF)")
    parser.add_argument("--timeout", type=float, default=12.0, help="Scan timeout in seconds")
    parser.add_argument(
        "--inspect-gatt",
        action="store_true",
        help="Connect read-only to the strongest matching device and list GATT services/characteristics",
    )
    args = parser.parse_args(argv)

    async def _run() -> dict[str, Any]:
        found = await scan_devices(
            adapter=args.adapter,
            mac=args.mac,
            mac_suffix=args.mac_suffix,
            timeout=args.timeout,
        )
        out: dict[str, Any] = {"adapter": args.adapter, "matches": found}
        if args.inspect_gatt and found:
            target = found[0]["address"]
            out["gatt"] = await inspect_gatt_readonly(target, adapter=args.adapter)
        return out

    try:
        result = asyncio.run(_run())
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
