"""Integration tests for ZONDRA FastAPI endpoints, caching, and SQLite WAL."""

from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import backend.main as zondra_main


def test_api_endpoints_and_simulation_fallback(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "zondra_test.db"
    test_service = zondra_main.ZondraService(db_path=test_db)
    test_service.force_simulation = True  # Deterministic offline integration test

    monkeypatch.setattr(zondra_main, "service", test_service)

    with TestClient(zondra_main.app) as client:
        # 1. Root serves tactical HTML with CARTO Dark Matter style
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert "ZONDRA" in root_resp.text
        assert "maplibre-gl" in root_resp.text
        assert "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json" in root_resp.text

        # 2. Corridors endpoint returns 4 strategic corridors
        corr_resp = client.get("/api/corridors")
        assert corr_resp.status_code == 200
        corr_data = corr_resp.json()
        assert len(corr_data["corridors"]) == 4
        ids = {c["id"] for c in corr_data["corridors"]}
        assert ids == {"east_med", "baltic", "black_sea", "red_sea"}

        # 3. Telemetry returns cached GeoJSON, filtered hygiene stats, and EW cells
        tel_resp = client.get("/api/telemetry?corridor=baltic")
        assert tel_resp.status_code == 200
        tel = tel_resp.json()
        assert tel["corridor_id"] == "baltic"
        assert tel["data_mode"] == "SIMULATION FALLBACK"
        assert tel["stats"]["altitude_filtered_count"] == 2
        assert tel["stats"]["faulty_transponder_count"] == 2
        assert tel["stats"]["spoofed_count"] >= 1
        assert tel["stats"]["cells_severe"] >= 1
        assert tel["sqlite_snapshots_24h"] >= 1

        # 4. Find a SEVERE_EW cell and test JSON & Markdown export endpoints
        severe_cells = [
            f["properties"]["cell_id"]
            for f in tel["grid_geojson"]["features"]
            if f["properties"]["severity"] == "SEVERE_EW"
        ]
        assert severe_cells
        target_cell = severe_cells[0]

        exp_json = client.get(f"/api/export/{target_cell}?format=json")
        assert exp_json.status_code == 200
        bundle = exp_json.json()
        assert bundle["schema"] == "zondra.osint.dossier.v1"
        assert bundle["dossier"]["cell_id"] == target_cell

        exp_md = client.get(f"/api/export/{target_cell}?format=markdown")
        assert exp_md.status_code == 200
        assert "ZONDRA OSINT Electronic Warfare Incident Dossier" in exp_md.text
        assert target_cell in exp_md.text

        # 5. Health endpoint
        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_provider_rotation_on_429_to_airplanes_live(tmp_path: Path):
    svc = zondra_main.ZondraService(db_path=tmp_path / "rot.db")
    called_urls: list[str] = []

    async def fake_get(url: str, headers=None):
        called_urls.append(url)
        req = httpx.Request("GET", url)
        if "adsb.lol" in url or "adsb.fi" in url:
            return httpx.Response(429, request=req)
        return httpx.Response(
            200,
            request=req,
            json={
                "now": 1700000000.0,
                "ac": [
                    {
                        "hex": "ABC123",
                        "flight": "TEST1",
                        "lat": 34.6,
                        "lon": 34.2,
                        "alt_baro": 35000,
                        "nac_p": 9,
                        "track": 90.0,
                    }
                ],
            },
        )

    svc._http_client = httpx.AsyncClient()
    svc._http_client.get = AsyncMock(side_effect=fake_get)
    try:
        envelope = await svc.poll_corridor("east_med", force=True)
        assert envelope["data_mode"] == "LIVE FEED"
        assert envelope["source_detail"] == "LIVE (airplanes.live)"
        assert len(called_urls) == 3
        assert "api.adsb.lol/v2/point/34.5/34.0/250" in called_urls[0]
        assert "opendata.adsb.fi/api/v2/lat/34.5/lon/34.0/dist/250" in called_urls[1]
        assert "api.airplanes.live/v2/point/34.5/34.0/250" in called_urls[2]
        assert "adsb.lol" in svc.provider_backoff_until
        assert "adsb.fi" in svc.provider_backoff_until
    finally:
        await svc._http_client.aclose()
        svc.store.close()
