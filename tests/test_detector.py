"""Unit tests for ZONDRA signal processing, filtering, and grid classification."""

import math
from backend.detector import (
    ZondraDetector,
    classify_cell_severity,
    haversine_km,
)


def test_haversine_known_distance():
    # Larnaca (34.875, 33.625) to Beirut (33.821, 35.488) ~ 207 km
    d = haversine_km(34.875, 33.625, 33.821, 35.488)
    assert 195.0 < d < 220.0


def test_altitude_gate_filters_ground_and_below_10000():
    det = ZondraDetector()
    ac = [
        {"hex": "AAA001", "lat": 34.6, "lon": 34.1, "alt_baro": "ground", "nac_p": 0},
        {"hex": "AAA002", "lat": 34.6, "lon": 34.2, "alt_baro": 9999, "nac_p": 1},
        {"hex": "AAA003", "lat": 34.6, "lon": 34.3, "alt_baro": 10000, "nac_p": 9},
        {"hex": "AAA004", "lat": 34.6, "lon": 34.4, "alt_baro": 35000, "nac_p": 9},
    ]
    res = det.process_snapshot("east_med", ac, now_ts=1000.0)
    assert res["stats"]["raw_count"] == 4
    assert res["stats"]["altitude_filtered_count"] == 2
    assert res["stats"]["valid_count"] == 2


def test_chronic_faulty_transponder_filter():
    det = ZondraDetector()
    # Poll 1: Faulty transponder starts at nac_p=0; Normal aircraft starts at nac_p=9
    poll1 = [
        {"hex": "BAD000", "lat": 34.7, "lon": 34.2, "alt_baro": 32000, "nac_p": 0},
        {"hex": "GOOD01", "lat": 34.7, "lon": 34.3, "alt_baro": 33000, "nac_p": 9},
    ]
    res1 = det.process_snapshot("east_med", poll1, now_ts=1000.0)
    assert res1["stats"]["faulty_transponder_count"] == 1
    assert res1["stats"]["jammed_count"] == 0
    assert res1["stats"]["valid_count"] == 1

    # Poll 2: BAD000 still nac_p=0 (excluded), GOOD01 drops from 9 -> 0 (JAMMED!)
    poll2 = [
        {"hex": "BAD000", "lat": 34.71, "lon": 34.21, "alt_baro": 32000, "nac_p": 0},
        {"hex": "GOOD01", "lat": 34.71, "lon": 34.31, "alt_baro": 33000, "nac_p": 0},
    ]
    res2 = det.process_snapshot("east_med", poll2, now_ts=1045.0)
    assert res2["stats"]["faulty_transponder_count"] == 1
    assert res2["stats"]["jammed_count"] == 1
    assert res2["stats"]["valid_count"] == 1
    feat = res2["aircraft_geojson"]["features"][0]["properties"]
    assert feat["hex"] == "GOOD01"
    assert feat["status"] == "JAMMED"
    assert feat["dropped_from_valid_nacp"] is True


def test_kinematic_spoofing_detection():
    det = ZondraDetector()
    poll1 = [
        {
            "hex": "SPF001",
            "flight": "TEST99",
            "lat": 34.6,
            "lon": 34.1,
            "alt_baro": 36000,
            "nac_p": 10,
            "seen_pos": 0.0,
        }
    ]
    res1 = det.process_snapshot("east_med", poll1, now_ts=1000.0)
    assert res1["stats"]["spoofed_count"] == 0

    # Teleport ~65 km in 20 seconds (> 45 km in < 30s AND > 1,150 knots) while nac_p=10
    poll2 = [
        {
            "hex": "SPF001",
            "flight": "TEST99",
            "lat": 35.1,
            "lon": 34.5,
            "alt_baro": 36000,
            "nac_p": 10,
            "seen_pos": 0.0,
        }
    ]
    res2 = det.process_snapshot("east_med", poll2, now_ts=1020.0)
    assert res2["stats"]["spoofed_count"] == 1
    ac_props = res2["aircraft_geojson"]["features"][0]["properties"]
    assert ac_props["status"] == "SPOOFED"
    assert ac_props["implied_knots"] > 1150.0
    assert ac_props["jump_km"] > 45.0

    # Even 1 spoofed aircraft escalates its cell to SEVERE_EW (Red)
    cell_props = res2["grid_geojson"]["features"][0]["properties"]
    assert cell_props["severity"] == "SEVERE_EW"


def test_cell_severity_consensus_rules():
    # Single jammed aircraft -> NOMINAL (enforces multi-aircraft consensus)
    sev, _ = classify_cell_severity(affected_aircraft=1, total_valid_aircraft=5, spoofed_count=0)
    assert sev == "NOMINAL"

    # < 2% affected -> NOMINAL even if 2 affected out of 120
    sev, _ = classify_cell_severity(affected_aircraft=2, total_valid_aircraft=120, spoofed_count=0)
    assert sev == "NOMINAL"

    # >= 2 affected and 2%..15% -> DEGRADED (Amber)
    sev, _ = classify_cell_severity(affected_aircraft=2, total_valid_aircraft=20, spoofed_count=0)
    assert sev == "DEGRADED"

    # 2 affected out of 5 (40%, < 3 aircraft) -> DEGRADED (Amber, not skipped)
    sev, _ = classify_cell_severity(affected_aircraft=2, total_valid_aircraft=5, spoofed_count=0)
    assert sev == "DEGRADED"

    # >= 3 affected and > 15% -> SEVERE_EW (Red)
    sev, _ = classify_cell_severity(affected_aircraft=4, total_valid_aircraft=10, spoofed_count=0)
    assert sev == "SEVERE_EW"

    # Any confirmed spoof -> SEVERE_EW (Red)
    sev, _ = classify_cell_severity(affected_aircraft=1, total_valid_aircraft=50, spoofed_count=1)
    assert sev == "SEVERE_EW"


def test_grid_binning_geojson_structure():
    det = ZondraDetector()
    ac = [
        {"hex": f"J{i:05X}", "lat": 34.72, "lon": 34.25, "alt_baro": 32000, "nac_p": 2}
        for i in range(4)
    ] + [
        {"hex": f"N{i:05X}", "lat": 34.74, "lon": 34.26, "alt_baro": 33000, "nac_p": 9}
        for i in range(6)
    ]
    res = det.process_snapshot("east_med", ac, now_ts=2000.0)
    features = res["grid_geojson"]["features"]
    assert len(features) == 1
    f = features[0]
    assert f["geometry"]["type"] == "Polygon"
    ring = f["geometry"]["coordinates"][0]
    assert len(ring) == 5
    assert ring[0] == ring[-1]
    assert math.isclose(ring[0][0], 34.0)
    assert math.isclose(ring[0][1], 34.5)
    assert math.isclose(ring[2][0], 34.5)
    assert math.isclose(ring[2][1], 35.0)
    assert f["properties"]["severity"] == "SEVERE_EW"
    assert f["properties"]["degradation_pct"] == 40.0
