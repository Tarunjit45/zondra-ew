"""ZONDRA Signal Processing & Electronic Warfare Detection Engine.

Implements zero-dependency ADS-B telemetry filtering, GNSS jamming detection
(NACp degradation), kinematic spoofing detection (Haversine velocity/jump
sanity checks), chronic faulty-transponder filtering, and 0.5° x 0.5° spatial
grid binning into GeoJSON FeatureCollections.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional

# --- Detection & Filtering Thresholds ---
ALTITUDE_GATE_FT = 10000.0
VALID_NACP_THRESHOLD = 7
JAMMING_NACP_THRESHOLD = 5
SPOOF_SPEED_KNOTS = 1150.0
SPOOF_JUMP_KM = 45.0
SPOOF_JUMP_WINDOW_SEC = 30.0

GRID_STEP_DEG = 0.5
EARTH_RADIUS_KM = 6371.0088
KM_PER_NM = 1.852
TRACKER_TTL_SEC = 1800.0  # Prune aircraft unseen for 30 minutes to bound RAM


@dataclass(slots=True)
class AircraftTrackState:
    """Compact per-aircraft state across consecutive telemetry polls."""

    ever_valid_nacp: bool
    consecutive_zero_nacp: int
    poll_count: int
    last_nacp: Optional[int]
    last_lat: float
    last_lon: float
    last_pos_ts: float
    last_seen_ts: float


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in kilometers between two WGS84 points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi * 0.5) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda * 0.5) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_KM * c


def parse_altitude_ft(alt_baro: Any) -> Optional[float]:
    """Parse readsb barometric altitude; return None for 'ground' or invalid."""
    if alt_baro is None or isinstance(alt_baro, bool):
        return None
    if isinstance(alt_baro, str):
        cleaned = alt_baro.strip().lower()
        if not cleaned or cleaned == "ground":
            return None
        try:
            val = float(cleaned)
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    if isinstance(alt_baro, (int, float)):
        val = float(alt_baro)
        return val if math.isfinite(val) else None
    return None


def parse_nac_p(raw_nacp: Any) -> Optional[int]:
    """Parse Navigation Accuracy Category for Position (NACp) integer."""
    if raw_nacp is None or isinstance(raw_nacp, bool):
        return None
    try:
        val = int(raw_nacp)
        return val if 0 <= val <= 15 else None
    except (ValueError, TypeError):
        return None


def get_grid_cell_coords(lat: float, lon: float) -> tuple[float, float]:
    """Snap a WGS84 coordinate to the southwest corner of its 0.5° x 0.5° cell."""
    cell_lat = math.floor(lat * 2.0) / 2.0
    cell_lon = math.floor(lon * 2.0) / 2.0
    return round(cell_lat, 1), round(cell_lon, 1)


def make_cell_id(corridor_id: str, cell_lat: float, cell_lon: float) -> str:
    """Create a deterministic, URL-safe cell identifier."""
    return f"{corridor_id}_{cell_lat:.1f}_{cell_lon:.1f}"


def _format_coord_band(cell_lat: float, cell_lon: float) -> str:
    lat_hemi = "N" if cell_lat >= 0 else "S"
    lon_hemi = "E" if cell_lon >= 0 else "W"
    lat_lo = abs(cell_lat)
    lat_hi = abs(cell_lat + GRID_STEP_DEG)
    lon_lo = abs(cell_lon)
    lon_hi = abs(cell_lon + GRID_STEP_DEG)
    return (
        f"{min(lat_lo, lat_hi):.1f}°–{max(lat_lo, lat_hi):.1f}°{lat_hemi}, "
        f"{min(lon_lo, lon_hi):.1f}°–{max(lon_lo, lon_hi):.1f}°{lon_hemi}"
    )


def classify_cell_severity(
    affected_aircraft: int,
    total_valid_aircraft: int,
    spoofed_count: int,
) -> tuple[str, float]:
    """Classify a 0.5° x 0.5° grid cell according to ZONDRA consensus rules.

    Rules:
    - SEVERE_EW (Red): (>= 3 affected AND > 15% degradation) OR >= 1 SPOOFED event.
    - DEGRADED (Amber): >= 2 affected AND >= 2% degradation (up to 15%, or >15% with exactly 2 jammed).
    - NOMINAL (Green): < 2% affected OR <= 1 aircraft affected (when not spoofed).
    """
    ratio = (affected_aircraft / total_valid_aircraft) if total_valid_aircraft > 0 else 0.0

    if spoofed_count >= 1 or (affected_aircraft >= 3 and ratio > 0.15):
        return "SEVERE_EW", ratio
    if affected_aircraft >= 2 and ratio >= 0.02:
        return "DEGRADED", ratio
    return "NOMINAL", ratio


class ZondraDetector:
    """Stateful ADS-B EW detector enforcing ZONDRA's 5 signal processing rules."""

    def __init__(self, tracker_ttl_sec: float = TRACKER_TTL_SEC) -> None:
        self._tracks: dict[str, AircraftTrackState] = {}
        self._tracker_ttl_sec = tracker_ttl_sec

    @property
    def tracked_aircraft_count(self) -> int:
        return len(self._tracks)

    def clear_tracks(self) -> None:
        self._tracks.clear()

    def _prune_stale_tracks(self, now_ts: float) -> None:
        cutoff = now_ts - self._tracker_ttl_sec
        stale = [hex_id for hex_id, st in self._tracks.items() if st.last_seen_ts < cutoff]
        for hex_id in stale:
            del self._tracks[hex_id]

    def process_snapshot(
        self,
        corridor_id: str,
        aircraft_list: list[dict[str, Any]],
        now_ts: float,
    ) -> dict[str, Any]:
        """Process one readsb v2 aircraft array and emit GeoJSON + cell dossiers."""
        self._prune_stale_tracks(now_ts)

        raw_count = len(aircraft_list)
        altitude_filtered_count = 0
        faulty_transponder_count = 0
        nominal_count = 0
        jammed_count = 0
        spoofed_count = 0

        aircraft_features: list[dict[str, Any]] = []
        cells: dict[tuple[float, float], dict[str, Any]] = {}

        def _get_cell(clat: float, clon: float) -> dict[str, Any]:
            key = (clat, clon)
            if key not in cells:
                cells[key] = {
                    "cell_id": make_cell_id(corridor_id, clat, clon),
                    "corridor_id": corridor_id,
                    "cell_lat": clat,
                    "cell_lon": clon,
                    "total_valid_aircraft": 0,
                    "nominal_count": 0,
                    "jammed_count": 0,
                    "spoofed_count": 0,
                    "affected_aircraft": 0,
                    "faulty_excluded_count": 0,
                    "altitudes_ft": [],
                    "affected_records": [],
                    "all_records": [],
                }
            return cells[key]

        for ac in aircraft_list:
            hex_raw = ac.get("hex")
            if not hex_raw:
                continue
            hex_id = str(hex_raw).strip().upper()

            lat_raw = ac.get("lat")
            lon_raw = ac.get("lon")
            if lat_raw is None or lon_raw is None:
                continue
            try:
                lat = float(lat_raw)
                lon = float(lon_raw)
            except (ValueError, TypeError):
                continue
            if not (math.isfinite(lat) and math.isfinite(lon)):
                continue
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                continue

            # Rule 1: Altitude Gate (>= 10,000 ft and not "ground")
            alt_ft = parse_altitude_ft(ac.get("alt_baro"))
            if alt_ft is None or alt_ft < ALTITUDE_GATE_FT:
                altitude_filtered_count += 1
                continue

            nac_p = parse_nac_p(ac.get("nac_p"))
            seen_pos_raw = ac.get("seen_pos")
            try:
                seen_pos = max(0.0, float(seen_pos_raw)) if seen_pos_raw is not None else 0.0
            except (ValueError, TypeError):
                seen_pos = 0.0
            pos_ts = now_ts - seen_pos

            hist = self._tracks.get(hex_id)
            ever_valid_nacp = (hist.ever_valid_nacp if hist else False) or (
                nac_p is not None and nac_p >= VALID_NACP_THRESHOLD
            )

            cell_lat, cell_lon = get_grid_cell_coords(lat, lon)
            cell = _get_cell(cell_lat, cell_lon)

            # Rule 2: Chronic Faulty Transponder Filter
            # Continuous nac_p == 0 from first appearance without ever reporting nac_p >= 7.
            if nac_p == 0 and not ever_valid_nacp:
                consecutive_zero = (hist.consecutive_zero_nacp + 1) if hist else 1
                poll_count = (hist.poll_count + 1) if hist else 1
                self._tracks[hex_id] = AircraftTrackState(
                    ever_valid_nacp=False,
                    consecutive_zero_nacp=consecutive_zero,
                    poll_count=poll_count,
                    last_nacp=0,
                    last_lat=lat,
                    last_lon=lon,
                    last_pos_ts=pos_ts,
                    last_seen_ts=now_ts,
                )
                faulty_transponder_count += 1
                cell["faulty_excluded_count"] += 1
                continue

            # Rule 4: Kinematic Sanity Check (Spoofing Detection)
            is_spoofed = False
            implied_knots: Optional[float] = None
            jump_km: Optional[float] = None
            dt_sec: Optional[float] = None

            if hist is not None:
                dt = pos_ts - hist.last_pos_ts
                if dt > 0.0:
                    dist_km = haversine_km(hist.last_lat, hist.last_lon, lat, lon)
                    # Guard against sub-second seen_pos jitter on stationary updates
                    if dt >= 1.0 or dist_km > 2.0:
                        implied = (dist_km / KM_PER_NM) / (dt / 3600.0)
                        implied_knots = round(implied, 1)
                        jump_km = round(dist_km, 2)
                        dt_sec = round(dt, 1)
                        if implied > SPOOF_SPEED_KNOTS or (
                            dt < SPOOF_JUMP_WINDOW_SEC and dist_km > SPOOF_JUMP_KM
                        ):
                            is_spoofed = True

            # Rule 3: Jamming Detection (NACp < 5)
            is_jammed = nac_p is not None and nac_p < JAMMING_NACP_THRESHOLD
            dropped_from_valid = bool(is_jammed and hist is not None and hist.ever_valid_nacp)

            # Update per-aircraft tracker state
            consecutive_zero = (
                ((hist.consecutive_zero_nacp + 1) if hist else 1) if nac_p == 0 else 0
            )
            poll_count = (hist.poll_count + 1) if hist else 1
            self._tracks[hex_id] = AircraftTrackState(
                ever_valid_nacp=ever_valid_nacp,
                consecutive_zero_nacp=consecutive_zero,
                poll_count=poll_count,
                last_nacp=nac_p,
                last_lat=lat,
                last_lon=lon,
                last_pos_ts=pos_ts,
                last_seen_ts=now_ts,
            )

            if is_spoofed:
                status = "SPOOFED"
                spoofed_count += 1
            elif is_jammed:
                status = "JAMMED"
                jammed_count += 1
            else:
                status = "NOMINAL"
                nominal_count += 1

            callsign = str(ac.get("flight") or hex_id).strip() or hex_id
            track_deg = ac.get("track")
            try:
                track_val = round(float(track_deg), 1) if track_deg is not None else 0.0
            except (ValueError, TypeError):
                track_val = 0.0

            gs_raw = ac.get("gs")
            try:
                gs_val = round(float(gs_raw), 1) if gs_raw is not None else None
            except (ValueError, TypeError):
                gs_val = None

            alt_int = int(round(alt_ft))

            ac_record = {
                "hex": hex_id,
                "callsign": callsign,
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "altitude_ft": alt_int,
                "nac_p": nac_p,
                "track": track_val,
                "gs_knots": gs_val,
                "status": status,
                "is_jammed": is_jammed,
                "is_spoofed": is_spoofed,
                "dropped_from_valid_nacp": dropped_from_valid,
                "implied_knots": implied_knots,
                "jump_km": jump_km,
                "dt_sec": dt_sec,
                "cell_id": cell["cell_id"],
            }

            cell["total_valid_aircraft"] += 1
            cell["altitudes_ft"].append(alt_int)
            cell["all_records"].append(ac_record)
            if is_spoofed:
                cell["spoofed_count"] += 1
            if is_jammed:
                cell["jammed_count"] += 1
            if is_spoofed or is_jammed:
                cell["affected_aircraft"] += 1
                cell["affected_records"].append(ac_record)
            else:
                cell["nominal_count"] += 1

            aircraft_features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": [round(lon, 5), round(lat, 5)],
                    },
                    "properties": ac_record,
                }
            )

        # Rule 5: Spatial Grid Binning (0.5° x 0.5° GeoJSON Polygon features)
        grid_features: list[dict[str, Any]] = []
        dossiers: dict[str, dict[str, Any]] = {}
        cells_nominal = 0
        cells_degraded = 0
        cells_severe = 0

        for (clat, clon), cdata in sorted(cells.items()):
            total_valid = cdata["total_valid_aircraft"]
            affected = cdata["affected_aircraft"]
            c_spoofed = cdata["spoofed_count"]

            if total_valid == 0:
                # Only faulty transponders were in this cell; skip or keep nominal with 0 valid
                continue

            severity, ratio = classify_cell_severity(affected, total_valid, c_spoofed)
            if severity == "SEVERE_EW":
                cells_severe += 1
            elif severity == "DEGRADED":
                cells_degraded += 1
            else:
                cells_nominal += 1

            ratio_pct = round(ratio * 100.0, 1)
            altitudes = cdata["altitudes_ft"]
            affected_alts = [r["altitude_ft"] for r in cdata["affected_records"]] or altitudes
            min_alt = min(affected_alts)
            max_alt = max(affected_alts)
            alt_band = (
                f"FL{min_alt // 100:03d}–FL{max_alt // 100:03d} "
                f"({min_alt:,}–{max_alt:,} ft)"
            )

            # Sort affected aircraft: SPOOFED first, then JAMMED (lowest NACp first)
            affected_sorted = sorted(
                cdata["affected_records"],
                key=lambda r: (
                    0 if r["status"] == "SPOOFED" else 1,
                    r["nac_p"] if r["nac_p"] is not None else 99,
                    r["callsign"],
                ),
            )

            # Severity composite score (0 - 100) for OSINT prioritization
            severity_score = min(
                100,
                round(ratio * 100.0 + (c_spoofed * 35) + (cdata["jammed_count"] * 4)),
            )

            cell_id = cdata["cell_id"]
            coord_band = _format_coord_band(clat, clon)

            props = {
                "cell_id": cell_id,
                "corridor_id": corridor_id,
                "cell_lat": clat,
                "cell_lon": clon,
                "coord_band": coord_band,
                "severity": severity,
                "severity_score": severity_score,
                "degradation_ratio": round(ratio, 4),
                "degradation_pct": ratio_pct,
                "total_valid_aircraft": total_valid,
                "affected_aircraft": affected,
                "nominal_count": cdata["nominal_count"],
                "jammed_count": cdata["jammed_count"],
                "spoofed_count": c_spoofed,
                "faulty_excluded_count": cdata["faulty_excluded_count"],
                "altitude_band": alt_band,
                "min_altitude_ft": min_alt,
                "max_altitude_ft": max_alt,
            }

            lon0, lat0 = clon, clat
            lon1, lat1 = round(clon + GRID_STEP_DEG, 1), round(clat + GRID_STEP_DEG, 1)
            polygon_coords = [
                [
                    [lon0, lat0],
                    [lon1, lat0],
                    [lon1, lat1],
                    [lon0, lat1],
                    [lon0, lat0],
                ]
            ]

            grid_features.append(
                {
                    "type": "Feature",
                    "id": cell_id,
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": polygon_coords,
                    },
                    "properties": props,
                }
            )

            dossiers[cell_id] = {
                **props,
                "timestamp": now_ts,
                "affected_aircraft_list": affected_sorted,
            }

        return {
            "corridor_id": corridor_id,
            "timestamp": now_ts,
            "stats": {
                "raw_count": raw_count,
                "altitude_filtered_count": altitude_filtered_count,
                "faulty_transponder_count": faulty_transponder_count,
                "valid_count": nominal_count + jammed_count + spoofed_count,
                "nominal_count": nominal_count,
                "jammed_count": jammed_count,
                "spoofed_count": spoofed_count,
                "cells_total": len(grid_features),
                "cells_nominal": cells_nominal,
                "cells_degraded": cells_degraded,
                "cells_severe": cells_severe,
            },
            "grid_geojson": {
                "type": "FeatureCollection",
                "features": grid_features,
            },
            "aircraft_geojson": {
                "type": "FeatureCollection",
                "features": aircraft_features,
            },
            "dossiers": dossiers,
        }
