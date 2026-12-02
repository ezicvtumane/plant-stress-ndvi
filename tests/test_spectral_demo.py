"""Тесты нового режима спектральной лаборатории (4 канала + коллаж + хлороз/обесцвечивание)."""

import os
import sys
import zipfile
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.experiments as core_experiments
import web_station
from core.spectral_demo import SpectralDemoStorage, compute_spectral_demo_channels


def _synthetic_leaf(red_val: float, nir_val: float, shape=(240, 320)):
    red = np.full(shape, 5.0, dtype=np.float32)
    nir = np.full(shape, 8.0, dtype=np.float32)
    # Лист в центре ROI (x: 90..230, y: 50..180)
    red[50:180, 90:230] = red_val
    nir[50:180, 90:230] = nir_val
    return red, nir


def test_spectral_demo_segments_chlorosis_and_bleached_leaves():
    # Умеренный хлороз: NDVI ~ 0.36 (меньше порога 0.45 из Волны 2, но должен сегментироваться!)
    red_chl, nir_chl = _synthetic_leaf(red_val=60.0, nir_val=110.0)
    vis = np.full((240, 320, 3), 140, dtype=np.uint8)
    imgs_chl, m_chl = compute_spectral_demo_channels(
        red_chl, nir_chl, sample_label="Chlorosis_2", full_vis_bgr=vis, k_bal=1.150
    )
    assert m_chl["leaf_pixels"] > 5000
    assert m_chl["pla_cm2"] > 0
    assert 0.25 < m_chl["ndvi_mean"] < 0.45
    assert m_chl["has_full_vis"] is True
    assert set(imgs_chl.keys()) == {"ndvi", "red", "nir", "full", "quad"}

    # Обесцвеченный в этаноле лист: Red ~ NIR -> NDVI близок к 0.07
    red_bl, nir_bl = _synthetic_leaf(red_val=110.0, nir_val=110.0)
    imgs_bl, m_bl = compute_spectral_demo_channels(
        red_bl, nir_bl, sample_label="Ethanol_Bleached", full_vis_bgr=None, k_bal=1.150
    )
    assert m_bl["leaf_pixels"] > 5000
    assert m_bl["ndvi_mean"] < 0.15
    assert m_bl["has_full_vis"] is False
    # Проверяем коллаж 2x2
    assert imgs_bl["quad"].shape[0] >= 360 and imgs_bl["quad"].shape[1] >= 640


def test_spectral_demo_routes_and_full_capture_flow(tmp_path, monkeypatch):
    data_dir = Path(web_station.DATA_DIR)

    red_chl, nir_chl = _synthetic_leaf(red_val=55.0, nir_val=115.0)
    vis_bgr = np.full((240, 320, 3), 180, dtype=np.uint8)

    def _mock_strobe():
        return {
            "ret_n": True,
            "ret_r": True,
            "red_raw": red_chl,
            "nir_raw": nir_chl,
            "amb_red": np.zeros_like(red_chl),
            "amb_nir": np.zeros_like(nir_chl),
            "red_channel": red_chl,
            "nir_channel": nir_chl,
            "frame_red": np.clip(np.dstack([np.zeros_like(red_chl), np.zeros_like(red_chl), red_chl]), 0, 255).astype(np.uint8),
            "frame_nir": np.clip(np.dstack([nir_chl, nir_chl, nir_chl]), 0, 255).astype(np.uint8),
        }

    def _mock_full_vis():
        web_station.PENDING_FULL_VIS_FRAME = vis_bgr.copy()
        return True

    async def _mock_climate():
        return 23.4, 48.0, 0.0

    class _MockClimateSensor:
        async def read_climate(self):
            return await _mock_climate()

    monkeypatch.setattr(web_station, "_run_calibrated_dual_strobe", _mock_strobe)
    monkeypatch.setattr(web_station, "do_hardware_capture_full_vis", _mock_full_vis)
    monkeypatch.setattr(web_station, "get_climate_sensor", lambda: _MockClimateSensor())

    client = TestClient(web_station.app)

    # 1. Создаём серию spectral_demo
    resp = client.post(
        "/api/experiment/create",
        data={
            "name": "Хлороз огурца + этанол",
            "plant": "Огурец",
            "description": "4-канальная валидация",
            "design_type": "spectral_demo",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    home = client.get("/")
    assert home.status_code == 200
    assert "Спектральная лаборатория" in home.text

    # 2. Шаг 1: Живой кадр (VIS/Full)
    r_vis = client.post("/api/spectral_demo/capture_full_vis", follow_redirects=False)
    assert r_vis.status_code == 303
    assert "demo_vis_ok" in r_vis.headers["location"]

    # 3. Шаг 2: 660 + 850 + NDVI
    r_cap = client.post(
        "/api/spectral_demo/capture_and_save",
        data={"sample_label": "Chlorosis_2", "condition": "Умеренный хлороз", "notes": "Тест"},
        follow_redirects=False,
    )
    assert r_cap.status_code == 303
    assert "demo_saved" in r_cap.headers["location"]

    exp_mgr = core_experiments.get_experiment_manager(str(data_dir))
    active = exp_mgr.get_active_experiment()
    storage = SpectralDemoStorage(str(data_dir), active["folder"])
    rows = storage.load_all_records()
    assert len(rows) == 1
    row = rows[0]
    for col in ("Opt_File", "Red_File", "NIR_File", "Full_File", "Quad_File"):
        fname = row[col]
        assert os.path.isfile(os.path.join(storage.images_dir, fname))
        img_resp = client.get(f"/demo_image/{fname}")
        assert img_resp.status_code == 200

    # Проверяем raw_channels (.npz) и ZIP экспорт
    npz_files = os.listdir(storage.raw_dir)
    assert len(npz_files) == 1 and npz_files[0].endswith("_raw.npz")

    csv_resp = client.get("/download/spectral_demo_csv")
    assert csv_resp.status_code == 200
    assert "Chlorosis_2" in csv_resp.text

    zip_resp = client.get("/download/experiment_zip")
    assert zip_resp.status_code == 200
    zip_tmp = tmp_path / "out.zip"
    zip_tmp.write_bytes(zip_resp.content)
    with zipfile.ZipFile(zip_tmp) as zf:
        names = zf.namelist()
        assert any(n.endswith("_data.csv") for n in names)
        assert any(n.startswith("images/") and n.endswith("_quad.jpg") for n in names)
        assert any(n.startswith("raw_channels/") for n in names)

    # 4. Удаление записи
    r_del = client.post("/api/spectral_demo/delete_record", data={"record_id": row["ID"]}, follow_redirects=False)
    assert r_del.status_code == 303
    assert len(storage.load_all_records()) == 0
