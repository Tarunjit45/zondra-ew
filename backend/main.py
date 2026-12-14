"""ZONDRA (Zonal Orbital & Navigation Defense Radar Architecture) Backend.

Lightweight FastAPI server (< 90 MB RAM) providing:
- Live readsb v2 ADS-B ingestion (adsb.lol primary, adsb.fi fallback)
- Rate-limit backoff and stateful Tactical Simulation Mode fallback
- Rolling 24-hour SQLite WAL persistence
- Cached GeoJSON telemetry, corridor watchlist management, and OSINT exports
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import math
import os
import sqlite3
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from backend.detector import KM_PER_NM, ZondraDetector

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "zondra.db"

POLL_INTERVAL_SEC = 50
CACHE_TTL_SEC = 45.0
RETENTION_SEC = 86400.0  # 24-hour rolling SQLite history
QUERY_RADIUS_NM = 250

CORRIDORS: dict[str, dict[str, Any]] = {
    "east_med": {
        "id": "east_med",
        "name": "Eastern Mediterranean / Levant",
        "short_name": "East Med",
        "lat": 34.5,
        "lon": 34.0,
        "zoom": 6.3,
        "radius_nm": QUERY_RADIUS_NM,
        "jamming_centers": [(34.8, 34.8), (33.8, 35.2)],
        "spoof_center": (34.2, 34.7),
    },
    "baltic": {
        "id": "baltic",
        "name": "Baltic Sea / Kaliningrad Corridor",
        "short_name": "Baltic",
        "lat": 55.0,
        "lon": 19.5,
        "zoom": 6.0,
        "radius_nm": QUERY_RADIUS_NM,
        "jamming_centers": [(54.8, 20.2), (55.6, 19.3)],
        "spoof_center": (55.2, 18.8),
    },
    "black_sea": {
        "id": "black_sea",
        "name": "Black Sea Corridor",
        "short_name": "Black Sea",
        "lat": 43.5,
        "lon": 34.0,
        "zoom": 6.0,
        "radius_nm": QUERY_RADIUS_NM,
        "jamming_centers": [(44.2, 33.6), (43.4, 35.1)],
        "spoof_center": (43.8, 32.8),
    },
    "red_sea": {
        "id": "red_sea",
        "name": "Red Sea / Bab-el-Mandeb",
        "short_name": "Red Sea",
        "lat": 14.5,
        "lon": 42.5,
        "zoom": 6.2,
        "radius_nm": QUERY_RADIUS_NM,
        "jamming_centers": [(13.4, 43.1), (15.1, 42.2)],
        "spoof_center": (14.2, 42.7),
    },
}


def get_process_memory_mb() -> float:
    """Measure current process RSS / working set in MB with zero extra deps."""
    if sys.platform.startswith("win"):
        try:
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=False)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.K32GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
                wintypes.DWORD,
            ]
            k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            if k32.K32GetProcessMemoryInfo(
                k32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
            ):
                return round(counters.WorkingSetSize / (1024.0 * 1024.0), 1)
        except Exception:
            pass
    else:
        try:
            with open("/proc/self/statm", "r", encoding="utf-8") as fh:
                rss_pages = int(fh.read().split()[1])
                page_size = os.sysconf("SC_PAGE_SIZE")
                return round((rss_pages * page_size) / (1024.0 * 1024.0), 1)
        except Exception:
            pass
    return 0.0


class SnapshotStore:
    """Rolling 24-hour SQLite WAL store with bounded page cache."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._init_db()

    def _init_db(self) -> None:
        cur = self._conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA synchronous=NORMAL;")
        cur.execute("PRAGMA cache_size=-4000;")  # ~4 MB page cache cap
        cur.execute("PRAGMA temp_store=MEMORY;")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                corridor_id TEXT NOT NULL,
                recorded_at REAL NOT NULL,
                data_mode TEXT NOT NULL,
                stats_json TEXT NOT NULL,
                grid_json TEXT NOT NULL
            );
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_snapshots_corridor_time
            ON snapshots (corridor_id, recorded_at DESC);
            """
        )
        self._conn.commit()

    def save_snapshot(
        self,
        corridor_id: str,
        recorded_at: float,
        data_mode: str,
        stats: dict[str, Any],
        grid_geojson: dict[str, Any],
    ) -> None:
        cutoff = recorded_at - RETENTION_SEC
        cur = self._conn.cursor()
        cur.execute(
            """
            INSERT INTO snapshots (corridor_id, recorded_at, data_mode, stats_json, grid_json)
            VALUES (?, ?, ?, ?, ?);
            """,
            (
                corridor_id,
                recorded_at,
                data_mode,
                json.dumps(stats, separators=(",", ":")),
                json.dumps(grid_geojson, separators=(",", ":")),
            ),
        )
        cur.execute("DELETE FROM snapshots WHERE recorded_at < ?;", (cutoff,))
        self._conn.commit()

    def count_recent_snapshots(self, corridor_id: Optional[str] = None) -> int:
        cur = self._conn.cursor()
        if corridor_id:
            row = cur.execute(
                "SELECT COUNT(*) FROM snapshots WHERE corridor_id = ?;", (corridor_id,)
            ).fetchone()
        else:
            row = cur.execute("SELECT COUNT(*) FROM snapshots;").fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        self._conn.close()


class TacticalSimulator:
    """Deterministic, kinematics-consistent ADS-B simulator for offline/429 fallback."""

    _CALLSIGN_PREFIXES = (
        "THY",
        "DLH",
        "MEA",
        "SAS",
        "LOT",
        "BTI",
        "RYR",
        "QTR",
        "UAE",
        "ETH",
        "SVA",
        "AEE",
    )

    def __init__(self) -> None:
        self._fleets: dict[str, list[dict[str, Any]]] = {}
        self._last_tick_ts: dict[str, float] = {}
        self._tick_counter: dict[str, int] = {}

    def _init_corridor_fleet(self, corridor_id: str) -> None:
        cfg = CORRIDORS[corridor_id]
        base_lat = cfg["lat"]
        base_lon = cfg["lon"]
        jam_c1, jam_c2 = cfg["jamming_centers"]
        spoof_c = cfg["spoof_center"]

        fleet: list[dict[str, Any]] = []
        corridor_seed = sum(ord(ch) for ch in corridor_id)

        # 1. Normal commercial airliners across the 250nm sector (46 tracks)
        for i in range(46):
            angle = (i * 27.5 + corridor_seed) % 360.0
            dist_deg = 0.35 + ((i * 0.19) % 2.4)
            lat = base_lat + math.sin(math.radians(angle)) * dist_deg * 0.72
            lon = base_lon + math.cos(math.radians(angle)) * dist_deg
            heading = (angle + 95.0) % 360.0
            prefix = self._CALLSIGN_PREFIXES[(i + corridor_seed) % len(self._CALLSIGN_PREFIXES)]
            fleet.append(
                {
                    "hex": f"4{corridor_seed % 9:X}{i:04X}",
                    "flight": f"{prefix}{100 + i * 7}",
                    "lat": lat,
                    "lon": lon,
                    "alt_baro": 28000 + (i % 13) * 1000,
                    "gs": 430.0 + (i % 9) * 10.0,
                    "track": heading,
                    "nac_p": 9 + (i % 2),
                    "role": "normal",
                }
            )

        # 2. Severe EW jamming cluster around primary jammer (5 aircraft inside 0.5° cell)
        for j in range(5):
            lat = jam_c1[0] + (j - 2) * 0.06
            lon = jam_c1[1] + ((j % 3) - 1) * 0.08
            fleet.append(
                {
                    "hex": f"7A{corridor_seed % 9:X}{j:03X}",
                    "flight": f"RCH{410 + j}",
                    "lat": lat,
                    "lon": lon,
                    "alt_baro": 31000 + j * 1200,
                    "gs": 455.0,
                    "track": (65.0 + j * 22.0) % 360.0,
                    "nac_p": 2 if j % 2 == 0 else 1,
                    "role": "jammed_severe",
                }
            )

        # 3. Degraded / Probable jamming cluster around secondary jammer (2 jammed + 10 nominal nearby)
        for k in range(2):
            fleet.append(
                {
                    "hex": f"7B{corridor_seed % 9:X}{k:03X}",
                    "flight": f"EZY{720 + k}",
                    "lat": jam_c2[0] + (k * 0.08) - 0.04,
                    "lon": jam_c2[1] + (k * 0.09) - 0.04,
                    "alt_baro": 24000 + k * 2000,
                    "gs": 420.0,
                    "track": 140.0 + k * 35.0,
                    "nac_p": 3,
                    "role": "jammed_degraded",
                }
            )
        for m in range(10):
            fleet.append(
                {
                    "hex": f"7C{corridor_seed % 9:X}{m:03X}",
                    "flight": f"AFR{810 + m}",
                    "lat": jam_c2[0] + ((m % 4) - 1.5) * 0.09,
                    "lon": jam_c2[1] + ((m // 4) - 1.0) * 0.11,
                    "alt_baro": 35000 + (m % 4) * 1000,
                    "gs": 470.0,
                    "track": (290.0 + m * 12.0) % 360.0,
                    "nac_p": 9,
                    "role": "normal_near_jam",
                }
            )

        # 4. Active GNSS Spoofing targets (high NACp=10 while teleporting > 45km / > 1,150 kt)
        fleet.append(
            {
                "hex": f"8F{corridor_seed % 9:X}001",
                "flight": "SVA914",
                "lat": spoof_c[0],
                "lon": spoof_c[1],
                "anchor_lat": spoof_c[0],
                "anchor_lon": spoof_c[1],
                "alt_baro": 37000,
                "gs": 485.0,
                "track": 112.0,
                "nac_p": 10,
                "role": "spoofed",
            }
        )

        # 5. Chronic Faulty Transponders (NACp == 0 continuously from birth -> filtered)
        for f_idx in range(2):
            fleet.append(
                {
                    "hex": f"00DEAD{f_idx}",
                    "flight": f"OLD{30 + f_idx}",
                    "lat": base_lat - 0.8 + f_idx * 0.6,
                    "lon": base_lon - 0.7 + f_idx * 0.5,
                    "alt_baro": 26000 + f_idx * 2000,
                    "gs": 390.0,
                    "track": 180.0,
                    "nac_p": 0,
                    "role": "faulty",
                }
            )

        # 6. Low-altitude / ground traffic (filtered by 10,000 ft Altitude Gate)
        fleet.append(
            {
                "hex": f"11GND01",
                "flight": "GND01",
                "lat": base_lat + 0.1,
                "lon": base_lon + 0.1,
                "alt_baro": "ground",
                "gs": 15.0,
                "track": 90.0,
                "nac_p": 0,
                "role": "ground",
            }
        )
        fleet.append(
            {
                "hex": f"11LOW02",
                "flight": "LOW42",
                "lat": base_lat - 0.2,
                "lon": base_lon + 0.2,
                "alt_baro": 6400,
                "gs": 210.0,
                "track": 45.0,
                "nac_p": 2,
                "role": "low_alt",
            }
        )

        self._fleets[corridor_id] = fleet
        self._last_tick_ts[corridor_id] = 0.0
        self._tick_counter[corridor_id] = 0

    def generate_snapshot(self, corridor_id: str, now_ts: float) -> list[dict[str, Any]]:
        """Advance simulated aircraft kinematics and return a readsb v2 aircraft list."""
        if corridor_id not in self._fleets:
            self._init_corridor_fleet(corridor_id)

        fleet = self._fleets[corridor_id]
        prev_ts = self._last_tick_ts[corridor_id]
        dt = max(1.0, min(90.0, now_ts - prev_ts)) if prev_ts > 0.0 else 20.0
        self._last_tick_ts[corridor_id] = now_ts
        self._tick_counter[corridor_id] += 1
        tick = self._tick_counter[corridor_id]

        cfg = CORRIDORS[corridor_id]
        center_lat, center_lon = cfg["lat"], cfg["lon"]
        output: list[dict[str, Any]] = []

        for ac in fleet:
            if ac["role"] == "spoofed":
                # Oscillate across ~0.75° (~83 km) every poll while reporting NACp=10
                phase = 1.0 if tick % 2 == 0 else -0.45
                ac["lat"] = ac["anchor_lat"] + phase * 0.48
                ac["lon"] = ac["anchor_lon"] + phase * 0.62
            elif ac["role"] != "ground":
                dist_km = ac["gs"] * KM_PER_NM * (dt / 3600.0)
                rad_track = math.radians(ac["track"])
                d_lat = (dist_km * math.cos(rad_track)) / 111.32
                cos_lat = max(0.2, math.cos(math.radians(ac["lat"])))
                d_lon = (dist_km * math.sin(rad_track)) / (111.32 * cos_lat)
                ac["lat"] += d_lat
                ac["lon"] += d_lon

                # Soft boundary bounce within ~2.9° of corridor center
                if abs(ac["lat"] - center_lat) > 2.9 or abs(ac["lon"] - center_lon) > 3.2:
                    ac["track"] = (ac["track"] + 150.0) % 360.0

            output.append(
                {
                    "hex": ac["hex"],
                    "flight": ac["flight"],
                    "lat": round(ac["lat"], 5),
                    "lon": round(ac["lon"], 5),
                    "alt_baro": ac["alt_baro"],
                    "gs": ac["gs"],
                    "track": round(ac["track"], 1),
                    "nac_p": ac["nac_p"],
                    "seen_pos": 0.4,
                }
            )

        return output


class ZondraService:
    """Coordinates telemetry polling, caching, SQLite persistence, and EW detection."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.detector = ZondraDetector()
        self.store = SnapshotStore(db_path=db_path)
        self.simulator = TacticalSimulator()
        self.active_corridor: str = "east_med"
        self.force_simulation: bool = False
        self.cache: dict[str, dict[str, Any]] = {}
        self.dossier_index: dict[str, dict[str, Any]] = {}
        self.provider_backoff_until: dict[str, float] = {}
        self.provider_failures: dict[str, int] = {}
        self.adsb_lol_api_key: Optional[str] = os.environ.get("ADSB_LOL_API_KEY") or None
        self.last_error: Optional[str] = None
        self._poll_lock = asyncio.Lock()
        self._http_client: Optional[httpx.AsyncClient] = None
        self._poller_task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        self._http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(12.0, connect=6.0),
            headers={"User-Agent": "ZONDRA-EW-Monitor/1.0 (OSINT Defense Radar)"},
        )
        await self.poll_corridor(self.active_corridor, force=True)
        self._stop_event.clear()
        self._poller_task = asyncio.create_task(self._background_poll_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._poller_task is not None:
            self._poller_task.cancel()
            try:
                await self._poller_task
            except asyncio.CancelledError:
                pass
        if self._http_client is not None:
            await self._http_client.aclose()
        self.store.close()

    async def _background_poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=POLL_INTERVAL_SEC)
            except asyncio.TimeoutError:
                await self.poll_corridor(self.active_corridor, force=True)

    async def _fetch_live_aircraft(
        self, corridor_id: str
    ) -> tuple[Optional[list[dict[str, Any]]], float, str, Optional[str]]:
        """Query primary adsb.lol and keyless fallbacks adsb.fi & airplanes.live."""
        if self.force_simulation:
            return None, time.time(), "SIMULATION_MANUAL", "Manual simulation mode enabled"

        now = time.time()
        if self._http_client is None:
            return None, now, "SIMULATION_OFFLINE", "HTTP client uninitialized"

        cfg = CORRIDORS[corridor_id]
        lol_headers = {"x-api-key": self.adsb_lol_api_key} if self.adsb_lol_api_key else None
        endpoints: list[tuple[str, str, Optional[dict[str, str]]]] = [
            (
                "adsb.lol",
                f"https://api.adsb.lol/v2/point/{cfg['lat']}/{cfg['lon']}/{cfg['radius_nm']}",
                lol_headers,
            ),
            (
                "adsb.fi",
                f"https://opendata.adsb.fi/api/v2/lat/{cfg['lat']}/lon/{cfg['lon']}/dist/{cfg['radius_nm']}",
                None,
            ),
            (
                "airplanes.live",
                f"https://api.airplanes.live/v2/point/{cfg['lat']}/{cfg['lon']}/{cfg['radius_nm']}",
                None,
            ),
        ]

        errors: list[str] = []

        for provider_name, url, extra_headers in endpoints:
            backoff_until = self.provider_backoff_until.get(provider_name, 0.0)
            if now < backoff_until:
                wait_left = int(backoff_until - now)
                errors.append(f"{provider_name}: backoff ({wait_left}s)")
                continue

            try:
                resp = await self._http_client.get(url, headers=extra_headers)
                if resp.status_code == 429:
                    fails = self.provider_failures.get(provider_name, 0) + 1
                    self.provider_failures[provider_name] = fails
                    delay = min(900.0, 60.0 * (2 ** min(fails - 1, 4)))
                    self.provider_backoff_until[provider_name] = time.time() + delay
                    errors.append(f"{provider_name}: HTTP 429")
                    continue
                resp.raise_for_status()
                payload = resp.json()
                ac_list = payload.get("ac")
                if ac_list is None:
                    ac_list = payload.get("aircraft", [])
                if not isinstance(ac_list, list):
                    errors.append(f"{provider_name}: unexpected payload shape")
                    continue
                api_now = float(payload.get("now") or time.time())
                self.provider_failures[provider_name] = 0
                self.provider_backoff_until[provider_name] = 0.0
                return ac_list, api_now, f"LIVE ({provider_name})", None
            except Exception as exc:
                errors.append(f"{provider_name}: {type(exc).__name__}")

        return None, time.time(), "SIMULATION_FALLBACK", "; ".join(errors)

    def _run_simulation_snapshot(
        self, corridor_id: str, now_ts: float
    ) -> dict[str, Any]:
        """Run simulator; if corridor has no prior tracks, warm-up 1 tick for kinematic check."""
        if corridor_id not in self.simulator._fleets:
            warmup_ac = self.simulator.generate_snapshot(corridor_id, now_ts - 20.0)
            self.detector.process_snapshot(corridor_id, warmup_ac, now_ts - 20.0)
        sim_ac = self.simulator.generate_snapshot(corridor_id, now_ts)
        return self.detector.process_snapshot(corridor_id, sim_ac, now_ts)

    async def poll_corridor(self, corridor_id: str, force: bool = False) -> dict[str, Any]:
        """Return cached corridor telemetry or poll upstream if stale/forced."""
        if corridor_id not in CORRIDORS:
            raise KeyError(f"Unknown corridor: {corridor_id}")

        now = time.time()
        cached = self.cache.get(corridor_id)
        if not force and cached is not None and (now - cached["polled_at"]) < CACHE_TTL_SEC:
            return cached

        async with self._poll_lock:
            now = time.time()
            cached = self.cache.get(corridor_id)
            if not force and cached is not None and (now - cached["polled_at"]) < CACHE_TTL_SEC:
                return cached

            live_ac, api_now, source_label, err = await self._fetch_live_aircraft(corridor_id)
            if live_ac is not None:
                data_mode = "LIVE FEED"
                processed = self.detector.process_snapshot(corridor_id, live_ac, api_now)
                self.last_error = None
            else:
                data_mode = "SIMULATION FALLBACK"
                processed = self._run_simulation_snapshot(corridor_id, now)
                self.last_error = err

            polled_at = time.time()
            self.store.save_snapshot(
                corridor_id=corridor_id,
                recorded_at=polled_at,
                data_mode=data_mode,
                stats=processed["stats"],
                grid_geojson=processed["grid_geojson"],
            )

            # Update dossier lookup index (replace entries for this corridor)
            stale_keys = [
                k for k, v in self.dossier_index.items() if v.get("corridor_id") == corridor_id
            ]
            for k in stale_keys:
                del self.dossier_index[k]
            for cid, dossier in processed["dossiers"].items():
                self.dossier_index[cid] = {
                    **dossier,
                    "data_mode": data_mode,
                    "source_detail": source_label,
                    "corridor_name": CORRIDORS[corridor_id]["name"],
                }

            envelope = {
                "corridor": CORRIDORS[corridor_id],
                "corridor_id": corridor_id,
                "data_mode": data_mode,
                "source_detail": source_label,
                "fallback_reason": self.last_error,
                "polled_at": polled_at,
                "polled_iso": datetime.fromtimestamp(polled_at, tz=timezone.utc).isoformat(),
                "poll_interval_sec": POLL_INTERVAL_SEC,
                "next_poll_in_sec": POLL_INTERVAL_SEC,
                "ram_mb": get_process_memory_mb(),
                "sqlite_snapshots_24h": self.store.count_recent_snapshots(corridor_id),
                "stats": processed["stats"],
                "grid_geojson": processed["grid_geojson"],
                "aircraft_geojson": processed["aircraft_geojson"],
            }
            self.cache[corridor_id] = envelope
            return envelope


service = ZondraService()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await service.start()
    yield
    await service.stop()


app = FastAPI(
    title="ZONDRA EW Monitor",
    description="Zonal Orbital & Navigation Defense Radar Architecture",
    version="1.0.0",
    lifespan=lifespan,
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
async def root() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend index.html not found")
    return FileResponse(str(index_path))


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "active_corridor": service.active_corridor,
        "ram_mb": get_process_memory_mb(),
        "tracked_aircraft": service.detector.tracked_aircraft_count,
        "snapshots_24h": service.store.count_recent_snapshots(),
    }


@app.get("/api/corridors")
async def list_corridors() -> dict[str, Any]:
    return {
        "active_corridor": service.active_corridor,
        "poll_interval_sec": POLL_INTERVAL_SEC,
        "force_simulation": service.force_simulation,
        "corridors": [
            {
                "id": c["id"],
                "name": c["name"],
                "short_name": c["short_name"],
                "lat": c["lat"],
                "lon": c["lon"],
                "zoom": c["zoom"],
                "radius_nm": c["radius_nm"],
            }
            for c in CORRIDORS.values()
        ],
    }


@app.get("/api/telemetry")
async def get_telemetry(
    corridor: Optional[str] = Query(default=None, description="Corridor ID"),
    refresh: bool = Query(default=False, description="Force immediate upstream/sim poll"),
    sim: Optional[bool] = Query(default=None, description="Toggle manual simulation mode"),
) -> JSONResponse:
    if sim is not None:
        service.force_simulation = sim
        refresh = True

    target = corridor or service.active_corridor
    if target not in CORRIDORS:
        raise HTTPException(status_code=404, detail=f"Unknown corridor '{target}'")

    service.active_corridor = target
    envelope = await service.poll_corridor(target, force=refresh)

    elapsed = max(0.0, time.time() - envelope["polled_at"])
    next_poll_in = max(0, int(round(POLL_INTERVAL_SEC - elapsed)))

    payload = {
        **envelope,
        "next_poll_in_sec": next_poll_in,
        "ram_mb": get_process_memory_mb(),
        "force_simulation": service.force_simulation,
    }
    return JSONResponse(content=payload)


def format_markdown_report(dossier: dict[str, Any]) -> str:
    """Build an analyst-ready Markdown OSINT incident report for a grid cell."""
    ts_iso = datetime.fromtimestamp(dossier["timestamp"], tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )
    severity_label = {
        "SEVERE_EW": "RED — SEVERE EW (ACTIVE JAMMING / SPOOFING)",
        "DEGRADED": "AMBER — DEGRADED (PROBABLE RF JAMMING)",
        "NOMINAL": "GREEN — NOMINAL",
    }.get(dossier["severity"], dossier["severity"])

    lines = [
        f"## ZONDRA OSINT Electronic Warfare Incident Dossier",
        f"- **Sector / Corridor:** {dossier.get('corridor_name', dossier['corridor_id'])}",
        f"- **Grid Cell ID:** `{dossier['cell_id']}` ({dossier['coord_band']})",
        f"- **Observed At:** {ts_iso}",
        f"- **Ingestion Mode:** {dossier.get('data_mode', 'UNKNOWN')} ({dossier.get('source_detail', 'N/A')})",
        f"- **Assessment:** **{severity_label}** (Score: {dossier['severity_score']}/100)",
        f"- **Degradation Ratio:** {dossier['degradation_pct']}% ({dossier['affected_aircraft']} / {dossier['total_valid_aircraft']} valid aircraft >= 10,000 ft)",
        f"- **Breakdown:** RF Jammed: `{dossier['jammed_count']}` | Kinematic Spoofed: `{dossier['spoofed_count']}` | Nominal: `{dossier['nominal_count']}` | Faulty Transponders Excluded: `{dossier['faulty_excluded_count']}`",
        f"- **Affected Altitude Band:** {dossier['altitude_band']}",
        "",
        "### Affected Aircraft Telemetry",
        "| ICAO Hex | Callsign | Altitude (ft) | NACp | Status | Kinematic Note |",
        "| :--- | :--- | :---: | :---: | :--- | :--- |",
    ]

    affected = dossier.get("affected_aircraft_list", [])
    if not affected:
        lines.append("| — | — | — | — | NOMINAL | No degraded/spoofed aircraft |")
    else:
        for ac in affected:
            nacp_str = str(ac["nac_p"]) if ac["nac_p"] is not None else "N/A"
            note = (
                f"{ac['implied_knots']} kt / {ac['jump_km']} km in {ac['dt_sec']}s"
                if ac["is_spoofed"] and ac.get("implied_knots") is not None
                else ("Dropped from NACp >= 7" if ac.get("dropped_from_valid_nacp") else "NACp < 5")
            )
            lines.append(
                f"| `{ac['hex']}` | `{ac['callsign']}` | {ac['altitude_ft']:,} | {nacp_str} | **{ac['status']}** | {note} |"
            )

    lines.extend(
        [
            "",
            "*Generated by ZONDRA (Zonal Orbital & Navigation Defense Radar Architecture) — Filtered via 10,000 ft altitude gate & chronic NACp=0 transponder exclusion.*",
        ]
    )
    return "\n".join(lines)


@app.get("/api/export/{cell_id}")
async def export_cell_dossier(
    cell_id: str,
    format: str = Query(default="json", pattern="^(json|markdown)$"),
):
    dossier = service.dossier_index.get(cell_id)
    if dossier is None:
        raise HTTPException(
            status_code=404,
            detail=f"Grid cell '{cell_id}' not found in active telemetry cache.",
        )

    if format == "markdown":
        md = format_markdown_report(dossier)
        return PlainTextResponse(content=md, media_type="text/markdown; charset=utf-8")

    evidence_bundle = {
        "schema": "zondra.osint.dossier.v1",
        "exported_at": datetime.now(tz=timezone.utc).isoformat(),
        "methodology": {
            "altitude_gate_ft": 10000,
            "jamming_nacp_threshold": "< 5",
            "spoofing_kinematic_threshold": "> 1150 knots OR > 45 km in < 30s",
            "faulty_transponder_filter": "continuous nac_p == 0 without ever >= 7 excluded",
            "grid_resolution_deg": 0.5,
        },
        "dossier": dossier,
    }
    return JSONResponse(
        content=evidence_bundle,
        headers={
            "Content-Disposition": f'attachment; filename="zondra-evidence-{cell_id}.json"'
        },
    )
