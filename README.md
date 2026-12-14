# ZONDRA — Zonal Orbital & Navigation Defense Radar Architecture

**ZONDRA** is a lightweight, real-time OSINT and Electronic Warfare (EW) telemetry monitor that ingests live public `readsb` v2 ADS-B aircraft data to detect, classify, and map active **GNSS RF Noise Jamming** and **Kinematic GPS Spoofing** across strategic airspace corridors.

Engineered specifically for strict hardware budgets (AMD Ryzen 5 5500U, 5.85 GB usable RAM, integrated Radeon GPU, Windows 11), ZONDRA uses **no heavy frontend bundlers, no Docker, no external database servers, and no C-compiled GIS libraries** — keeping backend RAM under **90 MB** and total browser + server footprint well under **350 MB**.

---

## Key Capabilities & Differentiation

1. **Jamming vs. Spoofing Classification**
   - **RF Noise Jamming (`JAMMED`):** Detects sudden drops in Navigation Accuracy Category for Position (`nac_p < 5`), tracking prior `nac_p >= 7` baselines.
   - **GNSS Spoofing (`SPOOFED`):** Performs Haversine kinematic sanity checks across consecutive polls, flagging aircraft whose implied groundspeed exceeds **1,150 knots** or whose position jumps **> 45 km in under 30 seconds** — even when `nac_p` remains artificially high (`>= 7`).
2. **False-Positive Elimination Pipeline**
   - **Altitude Gate:** Discards aircraft below `10,000 ft` or marked `"ground"` to eliminate airport receiver dropouts and terrain shadowing.
   - **Chronic Faulty Transponder Filter:** Tracks `hex` IDs over consecutive polls; aircraft reporting `nac_p == 0` continuously from first appearance without ever reporting `nac_p >= 7` are flagged `FAULTY_TRANSPONDER` and excluded from sector interference scoring.
   - **Multi-Aircraft Consensus:** Single jammed aircraft never turn a `0.5° × 0.5°` grid cell Amber or Red (only confirmed kinematic spoofing triggers immediate Red alert on single target).
3. **OSINT Incident Dossiers & Exports**
   - Click any degraded/severe grid cell on the WebGL MapLibre canvas to open a sector dossier with coordinates, severity score, jamming vs. spoofing counts, altitude band, affected aircraft table, and one-click **JSON Evidence Export** or **Markdown OSINT Report** copy.

---

## Project Structure

```text
zondra-ew/
├── requirements.txt          # Minimal dependencies: fastapi, uvicorn, httpx
├── backend/
│   ├── __init__.py
│   ├── detector.py           # Haversine math, transponder filter, jamming/spoofing classifier, GeoJSON grid
│   └── main.py               # FastAPI server, SQLite WAL history, async poller, simulator, REST API
├── static/
│   └── index.html            # Zero-build MapLibre GL JS tactical UI + Dossier drawer + Exports
├── tests/
│   ├── test_detector.py      # Unit tests for all 5 signal processing rules
│   └── test_api.py           # Integration tests for FastAPI endpoints & SQLite WAL
└── README.md
```

---

## Quickstart

### 1. Install Dependencies
```powershell
cd "c:\Users\tarun\OneDrive\Desktop\GITHUB AUTOMATION\repos\zondra-ew"
python -m pip install -r requirements.txt
```

### 2. Run ZONDRA Server
```powershell
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```
Open **`http://127.0.0.1:8000`** (or **`http://localhost:8000`**) in your browser.

### 3. Run Automated Verification Tests
```powershell
python -m pytest -v
```

---

## Architecture & Data Flow

1. **Smart Caching Proxy (`backend/main.py`):**
   - Polls only the active strategic corridor (`east_med`, `baltic`, `black_sea`, or `red_sea`) every **50 seconds** using 100% keyless `readsb` v2 endpoints with automatic rotation on HTTP `429` or failure:
     1. **Primary (`adsb.lol`):** `https://api.adsb.lol/v2/point/{lat}/{lon}/250` (keyless 500 req/day, or optional `ADSB_LOL_API_KEY` env var)
     2. **Fallback 1 (`adsb.fi`):** `https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/250`
     3. **Fallback 2 (`airplanes.live`):** `https://api.airplanes.live/v2/point/{lat}/{lon}/250`
   - Applies per-provider exponential backoff on HTTP `429` and switches seamlessly to **Tactical Simulation Mode** if all three providers are unavailable or rate-limited.
   - Serves cached GeoJSON at `/api/telemetry` (45-second cache TTL + single-flight `asyncio.Lock`) so browser refreshes generate **zero** extra upstream API calls.
   - Persists rolling 24-hour snapshots in `data/zondra.db` using SQLite **WAL mode** with a bounded 4 MB page cache (`PRAGMA cache_size=-4000`).
2. **GPU-Offloaded Frontend (`static/index.html`):**
   - Renders `0.5° × 0.5°` severity polygons and heading-rotated aircraft icons directly on the AMD Radeon GPU via **MapLibre GL JS** (`4.7.1`) using the keyless CARTO Dark Matter style (`https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json`).
   - Nominal (Green) grid cells are hidden by default to eliminate visual clutter and can be toggled on from the command bar.

---

## Critic-Proof Methodology Notes

| Rule / Threshold | Engineering Rationale |
| :--- | :--- |
| **`alt_baro >= 10,000 ft` & not `"ground"`** | Eliminates low-altitude ADS-B coverage gaps near runways and terrain obstructions that mimic GNSS dropouts. |
| **Chronic `nac_p == 0` Exclusion** | Legacy Mode-S / misconfigured GA transponders frequently emit `nac_p = 0` permanently; requiring either `nac_p in [1..4]` or a prior `nac_p >= 7` baseline prevents stationary false-positive blobs. |
| **Kinematic Spoof (`> 1,150 kt` or `> 45 km / < 30s`)** | Exceeds Mach 1.75 civilian cruise envelope; detects spoofed GPS positions even when spoofers inject synthetic `nac_p = 9–11`. |
| **Multi-Aircraft Consensus** | Requires `>= 2` affected aircraft (`2%–15%`) for **DEGRADED (Amber)** and `>= 3` (`> 15%`) for **SEVERE EW (Red)** (unless a confirmed kinematic spoof occurs), preventing a single avionics fault from coloring an entire `0.5° × 0.5°` sector. |
| **0.5° × 0.5° Grid (~55 km × 45 km)** | Standardizes regional binning without requiring H3/GDAL C extensions, keeping backend RAM under 90 MB. |
