"""Тесты API и панели ручного экспериментального полива на веб-станции."""

import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import web_station


class _FakePump:
    MAX_RUN_SECONDS = 5

    def __init__(self, available: bool = True):
        self.available = available
        self.configured = available
        self._ends_at = 0.0
        self._duration = 0
        self.stopped = False

    def status(self):
        remaining = max(0.0, self._ends_at - time.monotonic()) if self._ends_at > 0 else 0.0
        running = self.available and remaining > 0
        return {
            "available": self.available,
            "configured": self.configured,
            "running": running,
            "remaining_seconds": round(remaining, 1) if running else 0.0,
            "duration_seconds": self._duration if running else 0,
            "max_seconds": self.MAX_RUN_SECONDS,
        }

    def start(self, seconds: int = 5) -> int:
        if not self.available:
            raise RuntimeError("Выход помпы пока не настроен.")
        duration = max(1, min(int(seconds), self.MAX_RUN_SECONDS))
        self._duration = duration
        self._ends_at = time.monotonic() + duration
        self.stopped = False
        return duration

    def stop(self) -> None:
        self._ends_at = 0.0
        self._duration = 0
        self.stopped = True


def test_pump_status_and_503_when_unconfigured(monkeypatch):
    monkeypatch.setattr(web_station, "get_experimental_pump", lambda: _FakePump(available=False))
    client = TestClient(web_station.app)

    st = client.get("/api/pump/status")
    assert st.status_code == 200
    body = st.json()
    assert body["status"] == "ok"
    assert body["available"] is False
    assert body["running"] is False
    assert body["max_seconds"] == 5

    res = client.post("/api/pump/start")
    assert res.status_code == 503
    assert res.json()["available"] is False


def test_pump_start_status_stop_cycle(monkeypatch):
    fake = _FakePump(available=True)
    monkeypatch.setattr(web_station, "get_experimental_pump", lambda: fake)
    client = TestClient(web_station.app)

    start_resp = client.post("/api/pump/start")
    assert start_resp.status_code == 200
    sdata = start_resp.json()
    assert sdata["running"] is True
    assert sdata["duration_seconds"] == 5

    st_resp = client.get("/api/pump/status")
    assert st_resp.status_code == 200
    assert st_resp.json()["running"] is True
    assert st_resp.json()["remaining_seconds"] > 0

    stop_resp = client.post("/api/pump/stop")
    assert stop_resp.status_code == 200
    assert stop_resp.json()["running"] is False
    assert fake.stopped is True
    assert client.get("/api/pump/status").json()["running"] is False


def test_dashboard_renders_harmonious_pump_controls():
    client = TestClient(web_station.app)
    resp = client.get("/")
    assert resp.status_code == 200
    for marker in (
        'id="pumpPanel"',
        'id="pumpStartBtn"',
        'id="pumpStopBtn"',
        'id="pumpStatusText"',
        'id="pumpProgressBar"',
        "/api/pump/status",
    ):
        assert marker in resp.text
