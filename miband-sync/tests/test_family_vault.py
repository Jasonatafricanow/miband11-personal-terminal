"""Unit tests for member-isolated family health vault reader & Apple Health streaming importer."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import zipfile
from pathlib import Path

from miband_sync.family_vault import build_family_member_overview, list_family_members, resolve_family_dir
from miband_sync.web_console import load_family_dashboard_html


def _load_importer_module():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "import_apple_health.py"
    spec = importlib.util.spec_from_file_location("import_apple_health", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_synthetic_apple_health_zip(zip_path: Path) -> None:
    xml_body = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="zh_CN">
  <ExportDate value="2026-06-15 10:00:00 +0800"/>
  <Me HKCharacteristicTypeIdentifierBiologicalSex="HKBiologicalSexFemale"/>
  <Record type="HKQuantityTypeIdentifierRestingHeartRate" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count/min" startDate="2025-03-10 08:00:00 +0800" endDate="2025-03-10 08:00:00 +0800" value="68"/>
  <Record type="HKQuantityTypeIdentifierHeartRateVariabilitySDNN" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="ms" startDate="2025-03-10 06:00:00 +0800" endDate="2025-03-10 06:00:00 +0800" value="35.5"/>
  <Record type="HKQuantityTypeIdentifierOxygenSaturation" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="%" startDate="2025-03-10 05:00:00 +0800" endDate="2025-03-10 05:00:00 +0800" value="0.97"/>
  <Record type="HKQuantityTypeIdentifierRespiratoryRate" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count/min" startDate="2025-03-10 05:00:00 +0800" endDate="2025-03-10 05:00:00 +0800" value="14.5"/>
  <Record type="HKQuantityTypeIdentifierVO2Max" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="mL/min·kg" startDate="2025-03-10 18:00:00 +0800" endDate="2025-03-10 18:00:00 +0800" value="31.2"/>
  <Record type="HKQuantityTypeIdentifierBodyMass" sourceName="Demo Scale" unit="kg" startDate="2025-03-10 09:00:00 +0800" endDate="2025-03-10 09:00:00 +0800" value="56.5"/>

  <!-- Night 1 (2025-03-10): clean monophasic sleep 01:00..08:00 with pre-sleep quiet and post-wake movement -->
  <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count" startDate="2025-03-10 00:25:00 +0800" endDate="2025-03-10 00:28:00 +0800" value="40"/>
  <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Demo Apple Watch" device="hardware:Watch6,1" startDate="2025-03-10 01:00:00 +0800" endDate="2025-03-10 02:00:00 +0800" value="HKCategoryValueSleepAnalysisAsleepDeep"/>
  <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Demo Apple Watch" device="hardware:Watch6,1" startDate="2025-03-10 02:00:00 +0800" endDate="2025-03-10 06:30:00 +0800" value="HKCategoryValueSleepAnalysisAsleepCore"/>
  <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Demo Apple Watch" device="hardware:Watch6,1" startDate="2025-03-10 06:30:00 +0800" endDate="2025-03-10 08:00:00 +0800" value="HKCategoryValueSleepAnalysisAsleepREM"/>
  <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count/min" startDate="2025-03-10 08:10:00 +0800" endDate="2025-03-10 08:10:00 +0800" value="72"/>
  <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count/min" startDate="2025-03-10 08:25:00 +0800" endDate="2025-03-10 08:25:00 +0800" value="75"/>
  <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count/min" startDate="2025-03-10 08:40:00 +0800" endDate="2025-03-10 08:40:00 +0800" value="78"/>
  <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count" startDate="2025-03-10 08:20:00 +0800" endDate="2025-03-10 08:22:00 +0800" value="65"/>

  <!-- Night 2 (2025-03-11): Watch-off / battery-dead truncation after 2.5h, zero HR after, first step +210m later -->
  <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Demo Apple Watch" device="hardware:Watch6,1" startDate="2025-03-11 01:00:00 +0800" endDate="2025-03-11 03:30:00 +0800" value="HKCategoryValueSleepAnalysisAsleepCore"/>
  <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Demo iPhone" unit="count" startDate="2025-03-11 07:00:00 +0800" endDate="2025-03-11 07:03:00 +0800" value="80"/>

  <!-- Night 3 (2025-03-12): Cross-timezone trip (HKTimeZone=Africa/Maputo UTC+2 vs +0800 export = -6h shift!) -->
  <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Demo Apple Watch" device="hardware:Watch6,1" startDate="2025-03-12 06:00:00 +0800" endDate="2025-03-12 14:00:00 +0800" value="HKCategoryValueSleepAnalysisAsleepCore">
    <MetadataEntry key="HKTimeZone" value="Africa/Maputo"/>
  </Record>
  <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count/min" startDate="2025-03-12 14:15:00 +0800" endDate="2025-03-12 14:15:00 +0800" value="70"/>
  <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count/min" startDate="2025-03-12 14:30:00 +0800" endDate="2025-03-12 14:30:00 +0800" value="72"/>
  <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count/min" startDate="2025-03-12 14:45:00 +0800" endDate="2025-03-12 14:45:00 +0800" value="74"/>
  <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Demo Apple Watch" device="hardware:Watch6,1" unit="count" startDate="2025-03-12 14:15:00 +0800" endDate="2025-03-12 14:18:00 +0800" value="50"/>

  <Workout workoutActivityType="HKWorkoutActivityTypeWalking" duration="32.5" durationUnit="min" totalDistance="2.6" totalDistanceUnit="km" totalEnergyBurned="140" totalEnergyBurnedUnit="kcal" sourceName="Demo Apple Watch" startDate="2025-03-10 17:30:00 +0800" endDate="2025-03-10 18:02:30 +0800"/>
</HealthData>
"""
    gpx_body = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><trkseg>
  <trkpt lat="30.2500" lon="120.1500"><ele>10</ele><time>2025-03-10T09:30:00Z</time></trkpt>
  <trkpt lat="30.2550" lon="120.1550"><ele>12</ele><time>2025-03-10T09:45:00Z</time></trkpt>
</trkseg></trk></gpx>
"""
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("apple_health_export/export.xml", xml_body.encode("utf-8"))
        zf.writestr("apple_health_export/workout-routes/route_demo.gpx", gpx_body.encode("utf-8"))


def test_apple_health_importer_and_readonly_family_vault(tmp_path: Path) -> None:
    importer = _load_importer_module()
    owner_data_dir = tmp_path / "data" / "miband"
    owner_data_dir.mkdir(parents=True)
    fam_dir = resolve_family_dir(owner_data_dir)
    member_dir = fam_dir / "member_demo"

    src_zip = tmp_path / "export.zip"
    _build_synthetic_apple_health_zip(src_zip)

    res = importer.build_apple_health_vault(
        src_zip,
        member_dir,
        member_id="member_demo",
        member_label="测试成员档案",
    )
    assert res["ok"] is True
    assert res["cleanedSleepNights"] == 3
    assert res["routes"] == 1
    assert (member_dir / "manifest.sha256").is_file()

    # Add synthetic life_phase_annotations to verify dynamic phase summaries
    db_path = Path(res["dbPath"])
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT OR REPLACE INTO profile_meta VALUES (?,?)",
        (
            "life_phase_annotations",
            json.dumps(
                {
                    "phases": [
                        {
                            "id": "2025_canonical_baseline",
                            "range": "2025-01..2025-12",
                            "label": "常态基线",
                            "signals": "合成基线阶段",
                        }
                    ]
                },
                ensure_ascii=False,
            ),
        ),
    )
    conn.commit()
    conn.close()

    # Verify strict read-only member discovery & overview
    members = list_family_members(owner_data_dir)
    assert len(members) == 1
    assert members[0]["memberId"] == "member_demo"

    ov = build_family_member_overview(owner_data_dir, member_id="member_demo")
    assert ov["ok"] is True
    assert ov["member"]["isolatedVault"] is True
    assert len(ov["phaseSummaries"]) == 1
    assert ov["phaseSummaries"][0]["isCanonical"] is True
    assert ov["phaseSummaries"][0]["sleep"]["cleanNights"] == 2
    assert ov["phaseSummaries"][0]["sleep"]["asleepMeanH"] == 7.5

    # Truncated night MUST be excluded from yearly clean mean (7.0h & 8.0h -> mean 7.5h, NOT dragged down!)
    yr_2025 = next(x for x in ov["yearlySleep"] if x["year"] == 2025)
    assert yr_2025["cleanNights"] == 2
    assert yr_2025["truncatedNights"] == 1
    assert yr_2025["asleepMeanH"] == 7.5

    # Cross-timezone night (06:00..14:00 +0800 with HKTimeZone=Africa/Maputo) auto-restored to 00:00..08:00 CAT!
    tz_row = next(r for r in ov["recentSleep"] if r["date"] == "2025-03-12")
    assert tz_row["onset"] == "00:00" and tz_row["wakeup"] == "08:00"

    # Truncated night appears in audit list with earliest movement lower bound
    trunc_row = next(r for r in ov["recentSleep"] if r["date"] == "2025-03-11")
    assert trunc_row["flag"] == "truncated_watch_off"
    assert trunc_row["estWakeLowerBound"] == "07:00"
    assert len(ov["routes"]) == 1

    # Path traversal protection
    bad = build_family_member_overview(owner_data_dir, member_id="../miband")
    assert bad["ok"] is False and bad["error"] == "member_not_found"

    # Dashboard HTML loads cleanly
    html = load_family_dashboard_html()
    assert "/api/family/overview" in html
    assert "物理隔离只读档案" in html
