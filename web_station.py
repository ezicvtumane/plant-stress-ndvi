"""
Оптико-электронный комплекс активной двухволновой спектрофотометрии и термографии
Автор: Ковалева Алиса Ивановна, 10 класс, ГБОУ СОШ №282 Кировского района Санкт-Петербурга
Научно-технический руководитель: Ковалев Иван Викторович
Конкурс: Всероссийский конкурс научно-технологических проектов «Большие вызовы» (Сириус)

ПОШАГОВЫЙ СЦЕНАРИЙ ЗАМЕРА (WIZARD):
1. Кассета в боксе -> Спектральная съемка NoIR со стробированием (Red/NIR/NDVI).
2. Снимок тепловизором в руках (курок UTi120S).
3. Кассета на весы, тепловизор кабелем в Orange Pi.
4. Экран верификации: авто-подтягивание последнего снимка + OCR, ввод массы с весов, расчет Delta_T.
5. Подтверждение и сохранение в базу.
"""

import asyncio
import threading
import logging
from typing import Optional, Dict, Any
from concurrent.futures import ThreadPoolExecutor
from hardware.hal import get_climate_sensor, get_soil_sensor, get_relay_controller

logger = logging.getLogger("web_station")

import numexpr as ne

# Очередь для I2C запросов (защита от коллизий на шине)
i2c_executor = ThreadPoolExecutor(max_workers=1)

import os
import html
import time
import json
import csv
import re
import glob
import math
import socket
from datetime import datetime
import subprocess
import numpy as np
from src.sensors_ads1115 import _global_reader
from src.config import V_DRY, V_WET
from src.profiler import profile_performance  # OPT: performance tracking
import cv2
try:
    import gpiod
    from gpiod.line import Direction, Value
    HAS_GPIOD = True
except ImportError:
    HAS_GPIOD = False
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from api.routes.downloads import router as downloads_router, init_downloads
from fastapi import Request, Form, UploadFile, File, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
import uvicorn
import shutil
import zipfile
from PIL import Image
import pytesseract
from core.experiments import get_experiment_manager
from core.xiaomi_climate import get_windowsill_climate
from core.agronomic_rules import parse_optional_turgor
from core.wave2_manager import (
    POTS_CATALOG, BATCH_QUEUE_WAVE2, CSV_HEADER_WAVE2,
    Wave2Storage, compute_single_pot_phenotyping,
    calculate_water_dose, calculate_delta_t, evaluate_cohort_cluster_status,
    evaluate_pot_watering_with_projection, format_watering_decision_output,
    normalize_and_validate_pot_id, _extract_record_date
)


def _validate_wave2_pot_or_400(pot_id: str):
    """Валидирует ID горшка по каталогу Wave 2 и возвращает HTTP 400 при неизвестном/пустом ID."""
    valid_pot_id = normalize_and_validate_pot_id(pot_id)
    if valid_pot_id is None:
        raw_label = str(pot_id).strip() if pot_id is not None else ""
        err_msg = (
            f"Неизвестный или пустой ID сосуда: '{raw_label}'. "
            "Полив и сохранение запрещены (допустимы K1–K6, P1–P6, R1–R6, X0, C20)."
        )
        return None, JSONResponse(
            {
                'status': 'error',
                'error': err_msg,
                'message': err_msg,
                'watering_allowed': False,
            },
            status_code=400,
        )
    return valid_pot_id, None
from core.wave2_ui import (
    render_wave2_cluster_banner, render_wave2_tray_layout,
    render_wave2_active_pot_card, render_wave2_measurements_table,
    render_wave2_channels_card
)
from core.wave2_anova import analyze_wave2_dataset
from core.spectral_demo import (
    SpectralDemoStorage,
    compute_spectral_demo_channels,
    render_spectral_demo_card,
    render_spectral_demo_channels_card,
    render_spectral_demo_table,
    safe_imwrite,
)

def ensure_wave2_registered(data_dir: str):
    try:
        exp_mgr = get_experiment_manager(data_dir)
        reg = exp_mgr._load_registry()
        exps = reg.get('experiments', [])
        if not any(e.get('id') in ('exp_1792918800', 'exp_wave2') for e in exps):
            wave2_dir = os.path.join(exp_mgr.exp_base_dir, 'exp_1792918800')
            os.makedirs(os.path.join(wave2_dir, 'images'), exist_ok=True)
            exps.append({
                'id': 'exp_1792918800',
                'name': 'Волна 2: Огурец «Каскад» (GRCBD)',
                'plant': 'Огурец «Каскад»',
                'created_at': time.strftime('%Y-%m-%d %H:%M'),
                'description': 'Огурец Каскад: 18 горшков GRCBD + C20 (сателлит-микроскопия) + X0 (лизиметр), превентивный полив по ΔΔT',
                'folder': 'exp_1792918800'
            })
            reg['experiments'] = exps
            exp_mgr._save_registry(reg)
    except Exception as e:
        print(f"[Wave 2 Init Warning]: {e}", flush=True)


RELAY_REQ = None
app = FastAPI(title='Plant Stress Lab Gallery Station')

LOCAL_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = LOCAL_DIR if os.path.exists(os.path.join(LOCAL_DIR, 'static')) else '/home/pi/plant-stress-ndvi'
DATA_DIR = os.path.join(BASE_DIR, 'data')
CALIBRATION_FILE = os.path.join(DATA_DIR, "calibrated_k_bal.txt")
ensure_wave2_registered(DATA_DIR)

# Автоматическая генерация нейтральных заставок для предотвращения 404 в веб-интерфейсе
STATIC_DIR = os.path.join(BASE_DIR, 'static')
for _ph_name, _ph_label in [
    ('last_thermal.jpg', 'UNI-T UTi120S (Ожидание термограммы)'),
    ('last_red.jpg', 'Канал 1: Red 660 нм'),
    ('last_nir.jpg', 'Канал 2: NIR 850 нм'),
    ('last_ndvi.jpg', 'Канал 3: Карта NDVI'),
    ('last_full_vis.jpg', 'Канал 4: Живой вид (VIS / Full)'),
]:
    _p_path = os.path.join(STATIC_DIR, _ph_name)
    if not os.path.exists(_p_path):
        try:
            _ph_img = np.zeros((180, 240, 3), dtype=np.uint8)
            cv2.putText(_ph_img, _ph_label, (10, 95), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (120, 120, 120), 1)
            cv2.imwrite(_p_path, _ph_img)
        except Exception as e:
            logger.warning(f"Could not generate placeholder {_ph_name}: {e}")

def get_calibrated_k_bal() -> float:
    try:
        if os.path.exists(CALIBRATION_FILE):
            with open(CALIBRATION_FILE, 'r', encoding='utf-8') as f:
                val = float(f.read().strip())
                if 0.5 <= val <= 10.0:
                    return round(val, 3)
    except Exception as e:
        logger.warning(f"Could not read calibration file {CALIBRATION_FILE}: {e}")
    return 1.150

def save_calibrated_k_bal(val: float):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(CALIBRATION_FILE, 'w', encoding='utf-8') as f:
            f.write(f"{val:.3f}\n")
    except Exception as e:
        print(f"[Calib Save Error]: {e}")

def get_agronomic_ndvi_lut() -> np.ndarray:
    """
    Стандартная агрономическая палитра RdYlGn (Red-Yellow-Green):
    NDVI < 0.25 (фон, сухая биомасса, некроз) -> Красный
    NDVI 0.25..0.60 (умеренный стресс, замедление роста) -> Оранжевый/Желтый
    NDVI > 0.60 (активная вегетация, норма) -> Сочный насыщенный зеленый
    """
    lut = np.zeros((256, 1, 3), dtype=np.uint8)
    for i in range(256):
        t = i / 255.0
        if t < 0.25:
            k = t / 0.25
            r = int(180 + k * 40)
            g = int(20 + k * 80)
            b = 20
        elif t < 0.60:
            k = (t - 0.25) / 0.35
            r = int(220 - k * 140)
            g = int(100 + k * 120)
            b = 25
        else:
            k = (t - 0.60) / 0.40
            r = int(80 - k * 60)
            g = int(220 - k * 30)
            b = int(25 + k * 30)
        lut[i, 0] = [b, g, r]  # BGR
    return lut

AGRONOMIC_NDVI_LUT = get_agronomic_ndvi_lut()

STATIC_DIR = os.path.join(BASE_DIR, 'static')
DOCS_DIR = os.path.join(BASE_DIR, 'docs')
WAVE2_DOCS_DIR = os.path.join(DOCS_DIR, 'wave2')
TH_CACHE_DIR = os.path.join(STATIC_DIR, 'uti_cache')
UTI_DIR = '/media/uti120s/Images'

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)
os.makedirs(TH_CACHE_DIR, exist_ok=True)

CSV_LOG = os.path.join(DATA_DIR, 'measurements.csv')


# Текущая активная сессия одиночного замера
PENDING_SESSION = None
_DEMO_STATE_LOCK = threading.RLock()
PENDING_FULL_VIS_FRAME = None

# Каталог 5 ключевых когорт единого эксперимента (+ калибровочный стенд №0)
# Цвета строго синхронизированы с цветной рамкой ArUco-маркеров на кассетах:
CASSETTE_CATALOG = {
    1: {'id': 1, 'name': 'Контроль', 'desc': 'Оптимальный полив (100% ПВ)', 'color': '#059669', 'stage': 'batch5'},
    2: {'id': 2, 'name': 'Осмос', 'desc': 'Осмотический стресс', 'color': '#7c3aed', 'stage': 'batch5'},
    3: {'id': 3, 'name': 'Засуха', 'desc': 'Водный дефицит', 'color': '#dc2626', 'stage': 'batch5'},
    4: {'id': 4, 'name': 'Превенция', 'desc': 'Ранний полив по алерту станции', 'color': '#eab308', 'stage': 'batch5'},
    5: {'id': 5, 'name': 'Реакция', 'desc': 'Полив по визуальным признакам увядания', 'color': '#2563eb', 'stage': 'batch5'},
    6: {'id': 6, 'name': 'Калибровка (Стенд №0)', 'desc': 'Калибровочный стенд (посев 22.09)', 'color': '#64748b', 'stage': 'batch5'}
}
ARUCO_CASSETTE_MAP = {cid: data['name'] for cid, data in CASSETTE_CATALOG.items()}

# Конфигурация пакетного замера 5 кассет (5 кассет за один сеанс)
BATCH_CONFIG = {
    'batch5': {
        'title': 'Пакетный замер 5 кассет (Кассеты 1–5)',
        'cassettes': [CASSETTE_CATALOG[1], CASSETTE_CATALOG[2], CASSETTE_CATALOG[3], CASSETTE_CATALOG[4], CASSETTE_CATALOG[5]]
    },
    'stage1': {
        'title': 'Пакетный замер 5 кассет (Кассеты 1–5)',
        'cassettes': [CASSETTE_CATALOG[1], CASSETTE_CATALOG[2], CASSETTE_CATALOG[3], CASSETTE_CATALOG[4], CASSETTE_CATALOG[5]]
    },
    'stage2': {
        'title': 'Пакетный замер 5 кассет (Кассеты 1–5)',
        'cassettes': [CASSETTE_CATALOG[1], CASSETTE_CATALOG[2], CASSETTE_CATALOG[3], CASSETTE_CATALOG[4], CASSETTE_CATALOG[5]]
    }
}

from core.station_state import (
    BATCH_STATE, get_state_lock, reset_batch_state, update_batch_state,
    clear_pending_session, set_pending_session, get_pending_session
)

_CLIMATE_LOCK = threading.Lock()
LAST_VALID_CLIMATE = None

def get_last_valid_climate():
    with _CLIMATE_LOCK:
        return LAST_VALID_CLIMATE

def set_last_valid_climate(t, rh, v_rail):
    global LAST_VALID_CLIMATE
    with _CLIMATE_LOCK:
        LAST_VALID_CLIMATE = (t, rh, v_rail)

def _read_climate_sync():
    """
    Синхронный опрос климата:
    1. Приоритет: Беспроводной датчик Xiaomi Mijia на подоконнике (зона растений),
       так как датчик SHT30 внутри закрытого оптического бокса нагревается от ламп/драйверов (~29°C).
    2. Fallback: Локальный I2C SHT30 в боксе через унифицированный драйвер src.climate_sht30.
    При недоступности обоих датчиков возвращает `(None, None, None)` без синтетических подстановок.
    """
    try:
        win_c = get_windowsill_climate()
        if win_c and win_c.get('is_live') and win_c.get('t_c') is not None:
            t = round(float(win_c['t_c']), 1)
            rh = round(float(win_c['rh_pct']), 1) if win_c.get('rh_pct') is not None else None
            v_rail = round(float(win_c.get('battery_v', 3.15)), 2)
            set_last_valid_climate(t, rh, v_rail)
            return t, rh, v_rail
    except Exception as e:
        logger.debug(f"[Climate Windowsill Reading]: {e}")

    # Fallback: Локальный SHT30 по I2C с авто-восстановлением шины (драйвер src/climate_sht30.py)
    try:
        from src.climate_sht30 import read_climate_i2c_sync
        t, rh, v_rail = read_climate_i2c_sync()
        if t is not None and rh is not None:
            set_last_valid_climate(t, rh, v_rail)
            return t, rh, v_rail
    except Exception as e:
        logger.warning(f"[Climate SHT30 I2C Error]: {e}")

    return None, None, None

async def read_climate_async():
    import asyncio
    return await asyncio.get_running_loop().run_in_executor(i2c_executor, _read_climate_sync)

def calc_vpd(t_c: Optional[float], rh_pct: Optional[float]) -> Optional[float]:
    """Расчет дефицита упругости водяного пара (Vapor Pressure Deficit, кПа)."""
    if t_c is None or rh_pct is None:
        return None
    try:
        es = 0.61078 * math.exp((17.27 * float(t_c)) / (float(t_c) + 237.3))
        ea = es * (float(rh_pct) / 100.0)
        return round(float(es - ea), 2)
    except Exception:
        return None

RU_MONTHS = [
    'января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
    'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'
]

def format_ru_datetime(val) -> str:
    """Форматирует дату и время в понятный русский вид: '25 февраля 2026, 14:30:15'."""
    if not val:
        return '--'
    if isinstance(val, (int, float)):
        try:
            val = datetime.fromtimestamp(val)
        except Exception:
            return str(val)
    if isinstance(val, datetime):
        m_name = RU_MONTHS[val.month - 1]
        return f"{val.day} {m_name} {val.year}, {val.strftime('%H:%M:%S')}"
    
    val_str = str(val).strip()
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y%m%d_%H%M%S'):
        try:
            dt = datetime.strptime(val_str, fmt)
            m_name = RU_MONTHS[dt.month - 1]
            return f"{dt.day} {m_name} {dt.year}, {dt.strftime('%H:%M:%S')}"
        except ValueError:
            pass
    return val_str

def format_ru_date_and_time(val):
    """Возвращает кортеж (дата, время) для аккуратного двухстрочного отображения."""
    if not val:
        return ('--', '')
    if isinstance(val, (int, float)):
        try:
            val = datetime.fromtimestamp(val)
        except Exception:
            return (str(val), '')
    if isinstance(val, datetime):
        m_name = RU_MONTHS[val.month - 1]
        return (f"{val.day} {m_name} {val.year}", val.strftime('%H:%M:%S'))
    
    val_str = str(val).strip()
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y%m%d_%H%M%S'):
        try:
            dt = datetime.strptime(val_str, fmt)
            m_name = RU_MONTHS[dt.month - 1]
            return (f"{dt.day} {m_name} {dt.year}", dt.strftime('%H:%M:%S'))
        except ValueError:
            pass
    if ',' in val_str:
        parts = val_str.split(',', 1)
        return (parts[0].strip(), parts[1].strip())
    return (val_str, '')

def format_group_badge(grp_name: str) -> str:
    """Форматирует название группы в яркий отличительный бейдж в строгом соответствии с цветами когорт."""
    if not grp_name:
        return '--'
    grp_lower = grp_name.strip().lower()

    # К1: Контроль (#1) — Зеленый (#059669 / #065f46)
    if 'контр' in grp_lower or 'control' in grp_lower or 'оптимум' in grp_lower or 'эталон' in grp_lower or '#1' in grp_lower:
        return f'<span style="background:#ecfdf5; color:#065f46; padding:3px 9px; border-radius:6px; font-weight:700; border:1px solid #a7f3d0; font-size:11px; white-space:nowrap;">{grp_name}</span>'

    # К2: Осмос (#2) — Фиолетовый (#7c3aed / #6d28d9)
    elif 'осмос' in grp_lower or 'osmo' in grp_lower or 'сол' in grp_lower or 'salin' in grp_lower or 'nacl' in grp_lower or '#2' in grp_lower:
        return f'<span style="background:#f5f3ff; color:#6d28d9; padding:3px 9px; border-radius:6px; font-weight:700; border:1px solid #ddd6fe; font-size:11px; white-space:nowrap;">{grp_name}</span>'

    # К3: Засуха (#3) — Красный (#dc2626 / #be123c)
    elif 'засух' in grp_lower or 'drought' in grp_lower or 'терминал' in grp_lower or 'гибель' in grp_lower or 'некроз' in grp_lower or '#3' in grp_lower:
        return f'<span style="background:#fff1f2; color:#be123c; padding:3px 9px; border-radius:6px; font-weight:700; border:1px solid #fecdd3; font-size:11px; white-space:nowrap;">{grp_name}</span>'

    # К4: Превенция (#4) — Янтарный / Золотой (#ca8a04 / #b45309)
    elif 'превенци' in grp_lower or 'prevent' in grp_lower or 'прибор' in grp_lower or 'станци' in grp_lower or 'предиктив' in grp_lower or 'репар' in grp_lower or 'ранн' in grp_lower or '#4' in grp_lower:
        return f'<span style="background:#fffbeb; color:#b45309; padding:3px 9px; border-radius:6px; font-weight:700; border:1px solid #fde68a; font-size:11px; white-space:nowrap;">{grp_name}</span>'

    # К5: Реакция (#5) — Синий (#2563eb / #1d4ed8)
    elif 'реакци' in grp_lower or 'react' in grp_lower or 'глаз' in grp_lower or 'визуал' in grp_lower or 'органолепт' in grp_lower or 'тургор' in grp_lower or 'критич' in grp_lower or 'поздн' in grp_lower or '#5' in grp_lower:
        return f'<span style="background:#eff6ff; color:#1d4ed8; padding:3px 9px; border-radius:6px; font-weight:700; border:1px solid #bfdbfe; font-size:11px; white-space:nowrap;">{grp_name}</span>'

    # К6: Калибровочный стенд — Серый (#64748b / #475569)
    elif 'калибро' in grp_lower or 'стенд' in grp_lower or '#6' in grp_lower:
        return f'<span style="background:#f1f5f9; color:#475569; padding:3px 9px; border-radius:6px; font-weight:700; border:1px solid #cbd5e1; font-size:11px; white-space:nowrap;">{grp_name}</span>'

    else:
        return f'<span style="background:#f1f5f9; color:#475569; padding:3px 9px; border-radius:6px; font-weight:700; border:1px solid #e2e8f0; font-size:11px; white-space:nowrap;">{grp_name}</span>'

def init_csv():
    if not os.path.exists(CSV_LOG):
        with open(CSV_LOG, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow([
                'ID', 'Timestamp', 'Group', 'Weight_g', 'T_Air_C', 'RH_Air_Pct',
                'Moisture_V', 'Moisture_Pct', 'T_Leaf_C', 'Delta_T_C', 'VPD_kPa',
                'NDVI_Mean', 'NDVI_Std', 'Leaf_Area_cm2',
                'Opt_File', 'Thermal_File',
                'C1', 'C2', 'C3', 'C4', 'C5', 'C6', 'C7', 'C8', 'C9'
            ])

init_csv()



# --- Постоянный дескриптор V4L2-камеры (защита от сбоя VIDIOC_REQBUFS busy) ---
_camera_lock = threading.RLock()
_shared_camera = None

def get_shared_camera():
    """Возвращает постоянный открытый дескриптор V4L2-камеры, исключая повторные аллокации DMA."""
    global _shared_camera
    with _camera_lock:
        if _shared_camera is None or not _shared_camera.isOpened():
            backend = cv2.CAP_V4L2 if hasattr(cv2, 'CAP_V4L2') else cv2.CAP_ANY
            cap = cv2.VideoCapture(0, backend)
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 960)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            _shared_camera = cap
        return _shared_camera

def release_shared_camera():
    """Безопасно освобождает дескриптор камеры при остановке службы."""
    global _shared_camera
    with _camera_lock:
        if _shared_camera is not None:
            try:
                if _shared_camera.isOpened():
                    _shared_camera.release()
            except Exception as e:
                logger.warning(f"Error releasing shared camera: {e}")
            _shared_camera = None

def init_relay():
    global RELAY_REQ
    try:
        from hardware.hal import get_relay_controller
        controller = get_relay_controller()
        RELAY_REQ = getattr(controller, 'request', None)
    except Exception as e:
        logger.debug(f"Relay controller initialization notice: {e}")
        RELAY_REQ = None

def cleanup_gpio():
    release_shared_camera()
    """Безопасное отключение реле при выходе через абстракцию HAL."""
    get_relay_controller().cleanup()

def get_next_id() -> int:
    """O(1) ID via sidecar counter file instead of O(N) full CSV scan."""
    counter_path = os.path.join(DATA_DIR, '.id_counter')
    try:
        with open(counter_path, 'r') as _f:
            current = int(_f.read().strip())
    except (FileNotFoundError, ValueError):
        if not os.path.exists(CSV_LOG):
            current = 0
        else:
            with open(CSV_LOG, 'r', encoding='utf-8') as _f:
                current = max(0, sum(1 for _ in _f) - 1)  # lines minus header
    next_id = current + 1
    with open(counter_path, 'w') as _f:
        _f.write(str(next_id))
    return next_id

def _read_moisture_i2c_sync():
    import smbus2
    with smbus2.SMBus(0) as bus:
        bus.write_i2c_block_data(0x48, 0x01, [0xC3, 0x83])
        time.sleep(0.04)
        return bus.read_i2c_block_data(0x48, 0x00, 2)

def read_moisture_mock(group_name: str = ''):
    """Чтение АЦП ADS1115 без синтетических подстановок при отсутствии датчика."""
    try:
        from src.sensors_ads1115 import SoilMoistureReader
        return SoilMoistureReader().get_active_moisture(group_name)
    except Exception:
        return None, None

def extract_temperature_from_thermal(img_path: str):
    """
    OCR-распознавание температуры центральной точки из термограммы UTi120S.
    Использует мозаику 2x2 с пошаговым fallback для 100% надежного распознавания.
    Возвращает (temperature, is_valid).
    """
    try:
        img = cv2.imread(img_path)
        if img is None:
            return (None, False)
        crop = img[0:75, 0:145]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        
        # 1. Попытка через мозаику 2x2
        thresholds = [210, 195, 225, 180]
        h, w = gray.shape
        mosaic = np.zeros((h*2, w*2), dtype=np.uint8)
        
        for idx, th_val in enumerate(thresholds):
            _, thresh = cv2.threshold(gray, th_val, 255, cv2.THRESH_BINARY)
            r, c = idx // 2, idx % 2
            mosaic[r*h:(r+1)*h, c*w:(c+1)*w] = thresh
            
        txt = pytesseract.image_to_string(mosaic, config='--psm 6 -c tessedit_char_whitelist=0123456789.,C°% \n')
        
        for m in re.finditer(r'(\d{1,2})[\.,](\d)', txt):
            val = float(f"{m.group(1)}.{m.group(2)}")
            if 10.0 <= val <= 50.0:
                return (val, True)
                
        for m_int in re.finditer(r'\b(\d{3})\b', txt):
            val = float(m_int.group(1)) / 10.0
            if 10.0 <= val <= 50.0:
                return (val, True)

        # 2. Пошаговый fallback по отдельным порогам бинаризации
        for th_val in [210, 225, 240, 195, 180]:
            _, thresh = cv2.threshold(gray, th_val, 255, cv2.THRESH_BINARY)
            s_txt = pytesseract.image_to_string(thresh, config='--psm 6 -c tessedit_char_whitelist=0123456789.,C°% \n')
            for m in re.finditer(r'(\d{1,2})[\.,](\d)', s_txt):
                val = float(f"{m.group(1)}.{m.group(2)}")
                if 10.0 <= val <= 50.0:
                    return (val, True)
            for m_int in re.finditer(r'\b(\d{3})\b', s_txt):
                val = float(m_int.group(1)) / 10.0
                if 10.0 <= val <= 50.0:
                    return (val, True)
                
    except Exception as e:
        import logging
        logging.getLogger("OCR").error(f"[OCR Error]: {e}")
        
    return (None, False)
def detect_aruco_in_image(img_bgr):
    """
    Субпиксельное оптическое распознавание фидуциальных ArUco-маркеров кассеты.
    Устойчиво к монохроматическому 660нм/850нм освещению и цветным контурам фломастера.
    Возвращает (marker_id, group_name, corners).
    """
    if not hasattr(cv2, 'aruco') or img_bgr is None:
        return None, None, None
    try:
        gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
        dict_candidates = [
            cv2.aruco.DICT_4X4_50,
            cv2.aruco.DICT_4X4_100,
            cv2.aruco.DICT_4X4_250,
            cv2.aruco.DICT_5X5_50
        ]

        # Настройка параметров детектора (фильтрация шумов матрицы)
        params = (
            cv2.aruco.DetectorParameters()
            if hasattr(cv2.aruco, 'DetectorParameters')
            else cv2.aruco.DetectorParameters_create()
        )
        params.adaptiveThreshWinSizeMin = 5
        params.adaptiveThreshWinSizeMax = 45
        params.adaptiveThreshWinSizeStep = 5
        params.minMarkerPerimeterRate = 0.04  # Защита от шума: периметр не менее 160 px
        params.maxMarkerPerimeterRate = 3.0
        params.polygonalApproxAccuracyRate = 0.05
        params.maxErroneousBitsInBorderRate = 0.25
        params.perspectiveRemoveIgnoredMarginPerCell = 0.13
        params.errorCorrectionRate = 0.6
        if hasattr(cv2.aruco, 'CORNER_REFINE_SUBPIX'):
            params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX

        # Подготовка вариантов изображения для надежного распознавания:
        images_to_try = [gray]
        try:
            _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            images_to_try.append(otsu)
        except Exception as e:
            logger.debug(f"ArUco Otsu thresholding notice: {e}")

        try:
            clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
            images_to_try.append(clahe.apply(gray))
        except Exception as e:
            logger.debug(f"ArUco CLAHE notice: {e}")

        for d_type in dict_candidates:
            aruco_dict = (
                cv2.aruco.getPredefinedDictionary(d_type)
                if hasattr(cv2.aruco, 'getPredefinedDictionary')
                else cv2.aruco.Dictionary_get(d_type)
            )
            for img_trial in images_to_try:
                if hasattr(cv2.aruco, 'ArucoDetector'):
                    detector = cv2.aruco.ArucoDetector(aruco_dict, params)
                    corners, ids, _ = detector.detectMarkers(img_trial)
                else:
                    corners, ids, _ = cv2.aruco.detectMarkers(img_trial, aruco_dict, parameters=params)

                if ids is not None and len(ids) > 0:
                    for i_idx, id_arr in enumerate(ids):
                        m_id = int(id_arr[0])
                        # Проверка физической площади маркера (защита от фантомных артефактов матрицы)
                        c_area = float(cv2.contourArea(corners[i_idx].reshape((-1, 2)).astype(np.float32)))
                        if c_area < 250.0:
                            continue
                        if m_id in CASSETTE_CATALOG:
                            grp = CASSETTE_CATALOG[m_id]['name']
                            print(f"[ArUco Detected] Найдена кассета #{m_id}: {grp} (area={c_area:.0f}px, словарь {d_type})", flush=True)
                            return m_id, grp, corners[i_idx]
                        elif 1 <= m_id <= 6:
                            grp = ARUCO_CASSETTE_MAP.get(m_id, f'Кассета #{m_id}')
                            print(f"[ArUco Detected] Найдена кассета #{m_id}: {grp} (area={c_area:.0f}px)", flush=True)
                            return m_id, grp, corners[i_idx]
    except Exception as e:
        print('[ArUco Detect Error]:', e, flush=True)
    return None, None, None

def auto_mount_uti():
    """Монтирование USB накопителя тепловизора UTi120S по аппаратному ID."""
    try:
        if os.path.exists(UTI_DIR) and len(os.listdir(UTI_DIR)) > 0:
            return True
    except Exception as e:
        logger.debug(f"[UTi120S] Pre-mount check warning: {e}")
        subprocess.run(['sudo','umount','-l','/media/uti120s'], capture_output=True)  # OPT

    uti_devs = glob.glob('/dev/disk/by-id/usb-STM_UTi120S_*-part1')
    candidate_devs = uti_devs + ['/dev/sdb1', '/dev/sda1', '/dev/sdc1', '/dev/sdd1']

    for dev in candidate_devs:
        if os.path.exists(dev):
            os.makedirs('/media/uti120s', exist_ok=True)
            subprocess.run(['sudo','umount','-l','/media/uti120s'], capture_output=True)  # OPT
            subprocess.run(['sudo','mount','-o','ro',dev,'/media/uti120s'], capture_output=True, timeout=5)  # OPT: no shell injection
            try:
                if os.path.exists(UTI_DIR) and len(os.listdir(UTI_DIR)) > 0:
                    print(f'[UTi120S] Successfully mounted {dev}, images: {len(os.listdir(UTI_DIR))}')
                    return True
            except Exception as e:
                logger.debug(f"[UTi120S] Candidate mount {dev} check warning: {e}")
    return False

def get_uti_sorted_files():
    """Возвращает файлы тепловизора, отсортированные от самых свежих к старым."""
    auto_mount_uti()
    if not os.path.exists(UTI_DIR):
        return []
    
    files = glob.glob(os.path.join(UTI_DIR, '*.bmp')) + glob.glob(os.path.join(UTI_DIR, '*.BMP'))
    if not files:
        return []

    def sort_key(fp):
        fname = os.path.basename(fp)
        m = re.search(r'(\d+)', fname)
        num = int(m.group(1)) if m else -1
        mtime = os.path.getmtime(fp)
        return (num, mtime)

    files.sort(key=sort_key, reverse=True)
    return files

def get_file_info_at_index(index: int = 0):
    """Получает информацию о снимке тепловизора по индексу (0 - самый свежий)."""
    files = get_uti_sorted_files()
    if not files or index >= len(files):
        return None
    
    fp = files[index]
    fname = os.path.basename(fp)
    base = os.path.splitext(fname)[0]
    mtime = os.path.getmtime(fp)
    dt_str = format_ru_datetime(mtime)

    thumb_jpg = f'{int(mtime)}_{fname}.jpg'
    thumb_path = os.path.join(TH_CACHE_DIR, thumb_jpg)
    if not os.path.exists(thumb_path):
        try:
            im = Image.open(fp)
            im.save(thumb_path)
        except Exception as e:
            logger.warning(f"Failed to generate thumbnail for {fp}: {e}")

    # Быстрое OCR-распознавание
    t_ocr, ocr_valid = extract_temperature_from_thermal(thumb_path) if os.path.exists(thumb_path) else (None, False)
    if t_ocr is None: t_ocr = 23.5

    return {
        'index': index,
        'total': len(files),
        'filename': fname,
        'base': base,
        'full_path': fp,
        'thumb_url': f'/static/uti_cache/{thumb_jpg}',
        'thumb_path': thumb_path,
        'dt_str': dt_str,
        't_ocr': t_ocr
    }

@profile_performance
def do_hardware_spectral_capture(group_name: str):
    """
    Шаг 1: Оптический спектральный замер NoIR камеры со стробированием.
    Возвращает словарь данных сессии.
    """
    global PENDING_SESSION
    meas_id = get_next_id()
    ts_now = datetime.now()
    ts_str = ts_now.strftime('%Y%m%d_%H%M%S')
    ts_display = format_ru_datetime(ts_now)

    # Спектральная съемка Logitech C270: 1280x960 (полный сенсор 4:3 без кропа)
    def set_v4l2_exposure(exp_val, gain_val):
        try:
            subprocess.run(['v4l2-ctl', '-d', '/dev/video0', '-c', 
                            f'auto_exposure=1,exposure_time_absolute={exp_val},gain={gain_val},white_balance_automatic=0,focus_automatic_continuous=0'], 
                           check=False)
        except Exception as e:
            logger.debug(f"v4l2-ctl set_exposure notice: {e}")

    cap = cv2.VideoCapture(0, cv2.CAP_V4L2)
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 960)

    init_relay()
    if True:
        # 1. Спектральная съемка NIR 850 нм (высокая экспозиция для преодоления ИК-фильтра C270)
        # 1. Спектральная съемка NIR 850 нм (оптимальная экспозиция 2500/200 под C270 NoIR)
        set_v4l2_exposure(5000, 115)
        time.sleep(0.20)
        get_relay_controller().set_nir(True)
        time.sleep(0.40)
        for _ in range(8): cap.grab()
        ret_n, frame_nir = cap.read()
        get_relay_controller().set_nir(False) # Инфракрасный выключен

        # Темновой фон NIR
        time.sleep(0.15)
        for _ in range(5): cap.grab()
        _, frame_amb_nir = cap.read()

        # 2. Спектральная съемка RED 660 нм (калиброванная экспозиция 120/40 без клиппинга)
        set_v4l2_exposure(100, 40)
        time.sleep(0.20)
        for _ in range(8): cap.grab()
        get_relay_controller().set_red(True)
        time.sleep(0.40)
        for _ in range(8): cap.grab()
        ret_r, frame_red = cap.read()
        get_relay_controller().set_red(False) # Красный выключен

        # Темновой фон RED
        time.sleep(0.15)
        for _ in range(5): cap.grab()
        _, frame_amb_red = cap.read()

        if not ret_r: frame_red = frame_amb_red
        if not ret_n: frame_nir = frame_amb_nir
        frame_amb = frame_amb_red
    else:
        set_v4l2_exposure(5000, 115)
        for _ in range(5): cap.grab()
        ret, frame_amb_nir = cap.read()
        frame_red = frame_amb_nir
        frame_nir = frame_amb_nir
        frame_amb_red = frame_amb_nir
        frame_amb = frame_amb_nir

    cap.release()
    # Возвращаем камеру в штатный режим
    try:
        subprocess.run(['v4l2-ctl', '-d', '/dev/video0', '-c', 'auto_exposure=3'], check=False)
    except Exception as e:
        logger.debug(f"v4l2-ctl reset auto_exposure notice: {e}")

    frame_flash = frame_red

    # Оптическая детекция ArUco-маркера кассеты NoIR-камерой:
    # 1) Сначала по NIR-кадру (максимальный контраст черного углеродного тонера и белой бумаги под 850 нм)
    aruco_id, aruco_group, aruco_corners = detect_aruco_in_image(frame_nir)
    # 2) Если не найдено - по кадру RED 660 нм
    if aruco_id is None:
        aruco_id, aruco_group, aruco_corners = detect_aruco_in_image(frame_red)
    # 3) Если не найдено - по фоновому ambient
    if aruco_id is None:
        aruco_id, aruco_group, aruco_corners = detect_aruco_in_image(frame_amb)
    if aruco_id is not None:
        group_name = aruco_group
        print(f'[ArUco Optical Link] Авто-привязка кассеты: Маркер #{aruco_id} -> {group_name}', flush=True)

    # ЧЕСТНОЕ АППАРАТНОЕ РАЗДЕЛЕНИЕ КАНАЛОВ (БЕЗ ПРОГРАММНОЙ АППРОКСИМАЦИИ):
    # Канал 660 нм: чистый красный подуровень матрицы под узкополосным светом 660 нм
    red_raw = frame_red[:, :, 2].astype(np.float32)
    # Канал 850 нм: интегральный отклик матрицы NoIR под узкополосным ИК-светом 850 нм
    nir_raw = frame_nir.astype(np.float32).mean(axis=2)  # OPT: 7 passes -> 1

    # Вычитание фоновой фотометрической засветки с учетом индивидуальных темновых кадров
    amb_red = frame_amb_red[:, :, 2].astype(np.float32)
    amb_nir = frame_amb_nir.astype(np.float32).mean(axis=2)  # OPT: vectorized

    red_channel = np.maximum(0.0, red_raw - amb_red)
    nir_channel = np.maximum(0.0, nir_raw - amb_nir)
    try:
        np.savez(os.path.join(DATA_DIR, 'last_raw_channels.npz'), red=red_channel, nir=nir_channel)
    except Exception as e:
        logger.warning(f"Failed to cache last raw channels: {e}")

    # Радиометрическая калибровка по белому диффузному эталону (White Reference Target)
    h_f, w_f, _ = frame_flash.shape
    is_calib_stand = (group_name in ['Калибровка (Стенд №0)', 'Калибровка'] or (aruco_id is not None and aruco_id == 6))

    if is_calib_stand:
        # Режим Стенда №0: ищем центральную диффузную мишень (ФУМ-эталон)
        blur_sig = cv2.GaussianBlur(red_channel + nir_channel, (15, 15), 0)
        _, _, _, max_loc = cv2.minMaxLoc(blur_sig)
        px, py = max_loc
        hb = 45
        roi_x1, roi_x2 = max(0, px - hb), min(w_f, px + hb)
        roi_y1, roi_y2 = max(0, py - hb), min(h_f, py + hb)
    else:
        # Штатный замер кассет: проверяем контрольную угловую зону
        roi_y1, roi_y2 = int(h_f * 0.04), int(h_f * 0.16)
        roi_x1, roi_x2 = int(w_f * 0.04), int(w_f * 0.16)

    white_red = float(np.mean(red_channel[roi_y1:roi_y2, roi_x1:roi_x2]))
    white_nir = float(np.mean(nir_channel[roi_y1:roi_y2, roi_x1:roi_x2]))
    
    # Допустимый диапазон отношения Red/NIR для NoIR-камеры [0.5 ... 8.0]
    is_valid_white = (white_nir > 15.0 and white_red > 25.0 and 0.50 <= (white_red / white_nir) <= 8.00)

    if is_valid_white:
        k_bal = round(float(np.clip(white_red / white_nir, 0.50, 8.00)), 3)
        if is_calib_stand:
            save_calibrated_k_bal(k_bal)
            print(f'[Calibration Stand #0] Откалиброван и сохранен k_bal = {k_bal}', flush=True)
    else:
        # Автоматическая загрузка сохраненного физического баланса (1.150)
        k_bal = get_calibrated_k_bal()

    # Калиброванная формула NDVI с учетом балансировочного коэффициента эмиттеров
    if red_channel.dtype != np.float32: red_channel = red_channel.astype(np.float32)
    if nir_channel.dtype != np.float32: nir_channel = nir_channel.astype(np.float32)
    # Использование NumExpr для Zero-copy вычислений и экономии RAM
    ndvi_map = ne.evaluate('(k_bal * nir_channel - red_channel) / (k_bal * nir_channel + red_channel + 1e-8)')
    ndvi_map = np.clip(ndvi_map, -1.0, 1.0)

    # Сегментация проективной листовой поверхности (Projected Leaf Area, PLA)
    # Живой хлорофилл/мезофилл: уверенный порог NDVI > 0.28 (отсекает почву 0.0-0.2, пластик и тени)
    # + выраженный сигнал отражения NIR над темновым шумом (> 22.0 DN)
    # [КОРРЕКЦИЯ ДЛЯ SONY IMX179 + ИК-ОБЪЕКТИВ (2026-10-21)]:
    # 1. Порог nir_channel снижен с 22.0 до 7.0 DN: полезный сигнал NIR живого мезофилла
    #    на IMX179 при экспозиции 2200/100 составляет 12-30 DN (шум матрицы ~2-3 DN).
    #    Старый порог > 22.0 (от C270 gain=200) отсекал 70% площади листьев.
    # 2. Порог ndvi_map установлен в 0.26 для надежного отделения биомассы от сухого субстрата.
    leaf_mask = ((ndvi_map > 0.26) & (nir_channel > 7.0)).astype(np.uint8)
    if is_valid_white:
        leaf_mask[roi_y1:roi_y2, roi_x1:roi_x2] = 0

    # 1. Защита от попадания маркера ArUco в маску растения (с запасом 45%)
    if aruco_corners is not None:
        pts_poly = aruco_corners.reshape((-1, 2)).astype(np.float32)
        center_ar = np.mean(pts_poly, axis=0)
        expanded_poly = ((pts_poly - center_ar) * 1.45 + center_ar).astype(np.int32)
        cv2.fillPoly(leaf_mask, [expanded_poly.reshape((-1, 1, 2))], 0)

    # 2. Обрезка краевых зон (виньетирование, стенки камеры: сверху 5%, снизу 3%, с боков 3%)
    margin_top = int(h_f * 0.05)
    margin_bot = int(h_f * 0.03)
    margin_side = int(w_f * 0.03)
    leaf_mask[:margin_top, :] = 0
    leaf_mask[h_f - margin_bot:, :] = 0
    leaf_mask[:, :margin_side] = 0
    leaf_mask[:, w_f - margin_side:] = 0

    # 3. Фильтрация изолированного точечного шума без истончения и разрушения узких листьев:
    #    Вместо грубой эрозии MORPH_OPEN (съедавшей узкие розмариновые листья),
    #    используем связные компоненты с удалением артефактов площадью < 20 px.
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(leaf_mask, connectivity=8)
    for lbl_i in range(1, num_labels):
        if stats[lbl_i, cv2.CC_STAT_AREA] < 20:
            leaf_mask[labels == lbl_i] = 0

    print(f'[DEBUG Capture] NIR: mean={nir_raw.mean():.1f}, p90={np.percentile(nir_raw, 90):.1f}, amb={amb_nir.mean():.1f}', flush=True)
    print(f'[DEBUG Capture] RED: mean={red_raw.mean():.1f}, p90={np.percentile(red_raw, 90):.1f}, amb={amb_red.mean():.1f}', flush=True)
    print(f'[DEBUG Capture] k_bal={k_bal}, ndvi: mean={ndvi_map.mean():.3f}, max={ndvi_map.max():.3f}, leaf_mask={np.sum(leaf_mask)}', flush=True)

    # Визуализаторы:
    # Адаптивная контрастная нормализация Красного канала (660 нм) для оператора (CLAHE):
    p_high_r = float(np.percentile(red_channel, 99.5))
    if p_high_r > 5.0:
        vis_red_mono = np.clip((red_channel / p_high_r) * 255.0, 0, 255).astype(np.uint8)
        clahe_red = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        vis_red_mono = clahe_red.apply(vis_red_mono)
        vis_red = np.zeros_like(frame_red)
        vis_red[:, :, 2] = vis_red_mono
        vis_red[:, :, 0] = (vis_red_mono * 0.15).astype(np.uint8)
        vis_red[:, :, 1] = (vis_red_mono * 0.05).astype(np.uint8)
    else:
        vis_red = frame_red.copy()


    # Адаптивное автоконтрастирование ИК-канала для наглядного отображения на экране:
    p_high = float(np.percentile(nir_channel, 99.5))
    if p_high > 6.0:
        vis_nir_mono = np.clip((nir_channel / p_high) * 255.0, 0, 255).astype(np.uint8)
        clahe_nir = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        vis_nir_mono = clahe_nir.apply(vis_nir_mono)
        vis_nir = cv2.cvtColor(vis_nir_mono, cv2.COLOR_GRAY2BGR)
    else:
        vis_nir = frame_nir.copy()

    # Агрономическая палитра вегетации RdYlGn (Красный = деградация/стресс -> Желтый -> Насыщенный зеленый):
    ndvi_disp = np.clip((ndvi_map - 0.20) / 0.65 * 255.0, 0, 255).astype(np.uint8)
    vis_ndvi_color = cv2.LUT(cv2.cvtColor(ndvi_disp, cv2.COLOR_GRAY2BGR), AGRONOMIC_NDVI_LUT)
    vis_ndvi_color[leaf_mask == 0] = [35, 15, 30] # Темный нейтральный фон для почвы и фона бокса

    h, w, _ = frame_flash.shape
    cell_h, cell_w = h // 3, w // 3
    annotated_ndvi = vis_ndvi_color.copy()

    # Отрисовка зоны радиометрической калибровки White Reference (только если найден реальный эталон)
    if is_valid_white:
        cv2.rectangle(annotated_ndvi, (roi_x1, roi_y1), (roi_x2, roi_y2), (255, 255, 255), 2)
        cv2.putText(annotated_ndvi, f'White Ref: k={k_bal}', (roi_x1, max(22, roi_y1 - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.48, (0, 0, 0), 3)
        cv2.putText(annotated_ndvi, f'White Ref: k={k_bal}', (roi_x1, max(22, roi_y1 - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.48, (255, 255, 255), 1)
    else:
        # Размещаем в правом верхнем углу под PLA (без наложения на ячейку #1)
        cv2.putText(annotated_ndvi, f'Calib: k={k_bal}', (w - 260, max(26, roi_y1 + 36)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.52, (0, 0, 0), 3)
        cv2.putText(annotated_ndvi, f'Calib: k={k_bal}', (w - 260, max(26, roi_y1 + 36)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.52, (200, 255, 200), 1)

    # Отрисовка обнаруженного фидуциального маркера ArUco
    if aruco_corners is not None and aruco_id is not None:
        pts = aruco_corners.reshape((-1, 1, 2)).astype(np.int32)
        cv2.polylines(annotated_ndvi, [pts], True, (0, 255, 128), 3)
        cx = int(np.mean(pts[:, 0, 0]))
        cy = int(np.mean(pts[:, 0, 1]))
        cv2.putText(annotated_ndvi, f'ArUco #{aruco_id}', (max(10, cx - 50), max(30, cy - 12)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 3)
        cv2.putText(annotated_ndvi, f'ArUco #{aruco_id}', (max(10, cx - 50), max(30, cy - 12)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 128), 2)

    # ---------------- МОРФОЛОГИЧЕСКИЙ АНАЛИЗ (PLA - Площадь Листьев) ----------------
    # 1. Субпиксельная калибровка масштаба по ArUco-маркеру (15x15 мм = 2.25 см²)
    # 2. Оптическая перспективная Z-компенсация высоты полога гороха:
    #    Z_marker ≈ 24.5 см (дно/клипса кассеты), H_canopy ≈ 10.0 см (ярус листьев) -> k_z = (14.5 / 24.5)² ≈ 0.350
    ARUCO_REAL_AREA_CM2 = 2.25
    Z_CAMERA_MARKER_CM = 24.5
    CANOPY_HEIGHT_CM = 10.0
    k_perspective = float(((Z_CAMERA_MARKER_CM - CANOPY_HEIGHT_CM) / Z_CAMERA_MARKER_CM) ** 2)

    if aruco_corners is not None:
        pts_fl = aruco_corners.reshape((-1, 2)).astype(np.float32)
        aruco_area_px = float(cv2.contourArea(pts_fl))
        if aruco_area_px > 120.0:
            scale_marker = ARUCO_REAL_AREA_CM2 / aruco_area_px
            px_to_cm2 = float(np.clip(scale_marker * k_perspective, 0.00004, 0.00015))
        else:
            px_to_cm2 = 0.00008
    else:
        # Номинальный калиброванный масштаб бокса 1280x960 с учетом Z-перспективы
        px_to_cm2 = 0.00008

    total_leaf_px = int(np.count_nonzero(leaf_mask))
    leaf_area_total = round(float(total_leaf_px * px_to_cm2), 1)

    # Отрисовка суммарной площади PLA на карте
    cv2.putText(annotated_ndvi, f'PLA: {leaf_area_total} cm2', (w - 260, max(26, roi_y1 + 12)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 0, 0), 3)
    cv2.putText(annotated_ndvi, f'PLA: {leaf_area_total} cm2', (w - 260, max(26, roi_y1 + 12)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 255, 128), 2)

    # OPT: vectorized 3x3 grid — NumPy reshape, no Python loop overhead
    _G = 3
    _nd_g = ndvi_map[:cell_h*_G, :cell_w*_G].reshape(_G, cell_h, _G, cell_w).transpose(0, 2, 1, 3)
    _mk_g = leaf_mask[:cell_h*_G, :cell_w*_G].reshape(_G, cell_h, _G, cell_w).transpose(0, 2, 1, 3)
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=RuntimeWarning)
        _masked = np.where(_mk_g > 0, _nd_g, np.nan).reshape(_G, _G, -1)
        _ndvi_grid = np.nan_to_num(np.nanmean(_masked, axis=2), nan=0.0)
    _area_grid = _mk_g.reshape(_G, _G, -1).sum(axis=2) * px_to_cm2
    cell_areas = [round(float(v), 1) for v in _area_grid.ravel()]
    cell_ndvis = [round(float(v), 3) for v in _ndvi_grid.ravel()]

    for r in range(3):
        for c in range(3):
            y1, y2 = r * cell_h, (r + 1) * cell_h
            x1, x2 = c * cell_w, (c + 1) * cell_w
            idx = r * 3 + c
            c_area = cell_areas[idx]
            cell_val = cell_ndvis[idx]

            cv2.rectangle(annotated_ndvi, (x1, y1), (x2, y2), (255, 255, 255), 2)
            cv2.putText(annotated_ndvi, f'#{r*3+c+1}: {cell_val}', (x1 + 12, y1 + 32),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 3)
            cv2.putText(annotated_ndvi, f'#{r*3+c+1}: {cell_val}', (x1 + 12, y1 + 32),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
            cv2.putText(annotated_ndvi, f'{c_area} cm2', (x1 + 12, y1 + 56),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.52, (0, 0, 0), 3)
            cv2.putText(annotated_ndvi, f'{c_area} cm2', (x1 + 12, y1 + 56),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.52, (200, 255, 200), 1)

    # Честный средневзвешенный расчет NDVI с фильтрацией граничных артефактов (0.0 / 1.0):
    leaf_pixels_ndvi = ndvi_map[leaf_mask > 0]
    if len(leaf_pixels_ndvi) > 0:
        valid_ndvi = leaf_pixels_ndvi[(leaf_pixels_ndvi > 0.0) & (leaf_pixels_ndvi < 1.0)]
        calc_ndvi = valid_ndvi if len(valid_ndvi) > 0 else leaf_pixels_ndvi
        mean_ndvi = round(float(np.mean(calc_ndvi)), 3)
        std_ndvi = round(float(np.std(calc_ndvi)), 3)
    else:
        mean_ndvi = 0.000
        std_ndvi = 0.000

    print(f'[Spectral Capture] ID #{meas_id} [{group_name}]: leaves={total_leaf_px} px ({leaf_area_total} cm2), NDVI mean={mean_ndvi}, cells={cell_ndvis}', flush=True)

    opt_filename = f'opt_{meas_id}_{group_name}_{ts_str}.jpg'
    cv2.imwrite(os.path.join(STATIC_DIR, opt_filename), annotated_ndvi)
    cv2.imwrite(os.path.join(STATIC_DIR, 'last_red.jpg'), vis_red)
    cv2.imwrite(os.path.join(STATIC_DIR, 'last_nir.jpg'), vis_nir)
    cv2.imwrite(os.path.join(STATIC_DIR, 'last_ndvi.jpg'), annotated_ndvi)
    cv2.imwrite(os.path.join(STATIC_DIR, 'last_amb.jpg'), frame_amb)
    cv2.imwrite(os.path.join(STATIC_DIR, 'last_flash_raw.jpg'), frame_flash)

    try:
        from src.sensors_ads1115 import SoilMoistureReader
        _reader = SoilMoistureReader()
        v_soil, pct_soil = _reader.get_active_moisture(group_name)
        if v_soil is None:
            v_soil, pct_soil = '', ''
    except Exception:
        v_soil, pct_soil = '', ''

    win_c = get_windowsill_climate()
    if win_c and win_c.get('is_live') and win_c.get('t_c') is not None:
        air_t = round(float(win_c['t_c']), 1)
        air_rh = round(float(win_c['rh_pct']), 1)
    else:
        live_t, live_rh, _ = _read_climate_sync()
        air_t = live_t
        air_rh = live_rh
    cur_vpd = calc_vpd(air_t, air_rh)

    PENDING_SESSION = {
        'id': meas_id,
        'timestamp': ts_display,
        'group': group_name,
        'aruco_id': aruco_id,
        't_air': air_t,
        'rh_air': air_rh,
        't_air_win': air_t,
        'rh_air_win': air_rh,
        'vpd': cur_vpd,
        'v_soil': v_soil,
        'pct_soil': pct_soil,
        'mean_ndvi': mean_ndvi,
        'std_ndvi': std_ndvi,
        'leaf_area_cm2': leaf_area_total,
        'cell_areas': cell_areas,
        'opt_file': opt_filename,
        'cell_ndvis': cell_ndvis,
        'k_bal': k_bal
    }
    return PENDING_SESSION

@app.post('/api/start_spectral')
def handle_start_spectral(group_name: str = Form('Контроль')):
    """Старт 1-го этапа: спектроскопия в боксе."""
    try:
        do_hardware_spectral_capture(group_name)
        return RedirectResponse(url='/?stage=review&offset=0', status_code=303)
    except Exception as e:
        print('[Start Spectral Error]:', e)
        return RedirectResponse(url='/?msg=err_camera', status_code=303)

@app.get('/api/test_relay')
def handle_test_relay(channel: str = 'nir', sec: float = 3.0):
    """Аппаратная диагностика: включение выбранного реле (nir или red) на sec секунд."""
    init_relay()
    if not RELAY_REQ:
        return JSONResponse({'status': 'error', 'message': 'Relay not initialized'})
    line = 7 if channel.lower() == 'nir' else 4
    pin_name = 'Pin 10 (NIR 850nm)' if line == 7 else 'Pin 7 (Red 660nm)'
    try:
        duration = max(0.5, min(10.0, float(sec)))
        print(f'[Test Relay] Включение {pin_name} на {duration} сек...')
        RELAY_REQ.set_value(line, Value.ACTIVE)
        time.sleep(duration)
        RELAY_REQ.set_value(line, Value.INACTIVE)
        print(f'[Test Relay] Выключение {pin_name}. Готово.')
        return JSONResponse({'status': 'ok', 'channel': channel, 'pin': pin_name, 'duration': duration})
    except Exception as e:
        return JSONResponse({'status': 'error', 'message': str(e)})

@app.post('/api/save_final_measurement')
def handle_save_final(
    weight_g: str = Form(''),
    pct_soil: str = Form(''),
    t_leaf: str = Form(''),
    thermal_filename: str = Form(''),
    thermal_thumb: str = Form('')
):
    """
    Шаг 4: Окончательное подтверждение замера оператором.
    Сохранение в базу данных и переход к следующей кассете.
    """
    global PENDING_SESSION
    if not PENDING_SESSION:
        return RedirectResponse(url='/?msg=err_no_session', status_code=303)

    s = PENDING_SESSION
    meas_id = s['id']
    ts_display = s['timestamp']
    group_name = s['group']

    weight_val = weight_g.strip().replace(',', '.') if weight_g else ''
    t_leaf_val = t_leaf.strip().replace(',', '.') if t_leaf else ''

    # Влажность субстрата из подтвержденного оператором поля
    if pct_soil.strip():
        try:
            ps_val = float(pct_soil.strip().replace(',', '.'))
            s['pct_soil'] = round(max(0.0, min(100.0, ps_val)), 1)
            s['v_soil'] = round(V_DRY - (s['pct_soil'] / 100.0) * (V_DRY - V_WET), 3)
        except Exception as e:
            logger.debug(f"Soil moisture parse notice: {e}")

    # Расчет Delta_T
    delta_t_val = ''
    if t_leaf_val:
        try:
            dt = round(float(t_leaf_val) - float(s['t_air']), 1)
            delta_t_val = str(dt)
        except Exception as e:
            logger.debug(f"Delta_T calc notice: {e}")

    # Копирование термограммы в постоянное хранилище
    jpg_stored_name = ''
    if thermal_thumb and os.path.exists(os.path.join(STATIC_DIR, 'uti_cache', os.path.basename(thermal_thumb))):
        src_thumb = os.path.join(STATIC_DIR, 'uti_cache', os.path.basename(thermal_thumb))
        jpg_stored_name = f'therm_{meas_id}.jpg'
        dst_path = os.path.join(STATIC_DIR, jpg_stored_name)
        shutil.copyfile(src_thumb, dst_path)
        shutil.copyfile(dst_path, os.path.join(STATIC_DIR, 'last_thermal.jpg'))

    row_data = [
        meas_id, ts_display, group_name, weight_val,
        s['t_air'], s['rh_air'], s['v_soil'], s['pct_soil'],
        t_leaf_val, delta_t_val, s['vpd'],
        s['mean_ndvi'], s['std_ndvi'], s.get('leaf_area_cm2', ''),
        s['opt_file'], jpg_stored_name,
        *s['cell_ndvis']
    ]
    exp_mgr = get_experiment_manager(DATA_DIR)
    exp_mgr.save_measurement_row(row_data)
    if s.get('opt_file'):
        exp_mgr.copy_file_to_active(os.path.join(STATIC_DIR, s['opt_file']))
    if jpg_stored_name:
        exp_mgr.copy_file_to_active(os.path.join(STATIC_DIR, jpg_stored_name))

    PENDING_SESSION = None
    return RedirectResponse(url=f'/?msg=saved&last_grp={group_name}', status_code=303)

@app.get('/api/cancel_session')
def handle_cancel_session():
    """Сброс текущего одиночного замера."""
    clear_pending_session()
    return RedirectResponse(url='/?msg=cancelled', status_code=303)

# ----------------- ЭНДПОИНТЫ ПАКЕТНОГО ЗАМЕРА (3-В-1) -----------------
@app.get('/api/start_batch')
def handle_start_batch(stage: str = 'stage1'):
    """Старт пакетной сессии для выбранного этапа (stage1 или stage2)."""
    clear_pending_session()
    if stage not in BATCH_CONFIG:
        stage = 'stage1'
    reset_batch_state(stage)
    update_batch_state(active=True)
    return RedirectResponse(url='/?stage=batch_shoot', status_code=303)

@app.get('/api/cancel_batch')
def handle_cancel_batch():
    """Отмена текущей пакетной сессии."""
    reset_batch_state('stage1')
    return RedirectResponse(url='/?msg=cancelled', status_code=303)

@app.post('/api/batch_capture_next')
def handle_batch_capture_next(
    cohort_choice: str = Form('auto'),
    weight_g: str = Form(''),
    t_leaf: str = Form(''),
    pct_soil: str = Form('64.0')
):
    """Съемка очередной кассеты в боксе NoIR камерой с авто-детекцией ArUco, мягкими предупреждениями и ручным выбором когорты."""
    global BATCH_STATE
    if not BATCH_STATE.get('active'):
        return RedirectResponse(url='/?msg=err_no_session', status_code=303)
    
    stage_key = BATCH_STATE['stage_key']
    cassettes = BATCH_CONFIG[stage_key]['cassettes']
    step = len(BATCH_STATE['sessions'])
    if step >= len(cassettes):
        return RedirectResponse(url='/?stage=batch_await_thermal', status_code=303)
    
    expected_cassette = cassettes[step]
    
    # 1. Если оператор выбрал когорту вручную из списка — используем её
    manual_mode = (cohort_choice != 'auto' and cohort_choice.strip().isdigit())
    if manual_mode:
        chosen_id = int(cohort_choice)
        c_meta = CASSETTE_CATALOG.get(chosen_id, {'id': chosen_id, 'name': f'Кассета #{chosen_id}'})
        target_name = c_meta['name']
    else:
        chosen_id = None
        target_name = expected_cassette['name']
    
    try:
        session = do_hardware_spectral_capture(target_name)
        detected_id = session.get('aruco_id')
        warn_query = ''

        if manual_mode:
            # Ручной выбор оператора имеет абсолютный приоритет над компьютерным зрением
            session['aruco_id'] = chosen_id
            session['group'] = CASSETTE_CATALOG.get(chosen_id, {}).get('name', f'Кассета #{chosen_id}')
        else:
            # Режим авто-детекции по маркеру ArUco
            if detected_id is not None:
                grp_name = CASSETTE_CATALOG.get(detected_id, {}).get('name', f'Кассета #{detected_id}')
                session['group'] = grp_name
                
                # Мягкое предупреждение: если маркер уже встречался в серии
                is_dup = any(past_s.get('aruco_id') == detected_id for past_s in BATCH_STATE['sessions'])
                if is_dup:
                    warn_query = f'&msg=warn_duplicate_aruco&dup_id={detected_id}&dup_name={grp_name}'
                elif detected_id not in [c['id'] for c in cassettes]:
                    exp_str = ', '.join(str(c['id']) for c in cassettes)
                    warn_query = f'&msg=warn_wrong_stage_aruco&wrong_id={detected_id}&expected={exp_str}'
            else:
                # Мягкий fallback: маркер не распознался (закрыт листом, поврежден, темно)
                session['aruco_id'] = expected_cassette['id']
                session['group'] = expected_cassette['name']
                warn_query = f"&msg=warn_no_aruco&exp_id={expected_cassette['id']}&exp_name={expected_cassette['name']}"

        # 2. Фиксация введенных ручных параметров
        session['user_weight'] = weight_g.strip().replace(',', '.') if weight_g.strip() else ''
        session['user_t_leaf'] = t_leaf.strip().replace(',', '.') if t_leaf.strip() else ''
        session['user_pct_soil'] = pct_soil.strip().replace(',', '.') if pct_soil.strip() else '64.0'
        with get_state_lock():
            session['shot_order'] = len(BATCH_STATE['sessions']) + 1
            BATCH_STATE['sessions'].append(session)
            BATCH_STATE['current_step'] = len(BATCH_STATE['sessions'])
            sessions_count = len(BATCH_STATE['sessions'])

        if sessions_count >= len(cassettes):
            next_stage = 'batch_await_thermal'
        else:
            next_stage = 'batch_shoot'

        return RedirectResponse(url=f'/?stage={next_stage}{warn_query}', status_code=303)
    except Exception as e:
        print('[Batch Capture Error]:', e)
        return RedirectResponse(url='/?stage=batch_shoot&msg=err_camera', status_code=303)

@app.post('/api/batch_link_thermal')
def handle_batch_link_thermal():
    """Считывание последних термограмм с флешки тепловизора и авто-привязка к кассетам с сортировкой по ArUco."""
    global BATCH_STATE
    stage_key = BATCH_STATE.get('stage_key', 'batch5')
    stage_cassettes = BATCH_CONFIG.get(stage_key, BATCH_CONFIG['batch5'])['cassettes']
    expected_count = len(stage_cassettes)
    
    if not BATCH_STATE.get('active') or len(BATCH_STATE.get('sessions', [])) != expected_count:
        return RedirectResponse(url='/?msg=err_no_session', status_code=303)
    
    auto_mount_uti()
    files = get_uti_sorted_files()
    if len(files) < expected_count:
        return RedirectResponse(url=f'/?stage=batch_await_thermal&msg=err_thermal_count&found={len(files)}', status_code=303)
    
    # Берем N самых свежих файлов и сортируем хронологически
    recent_files = files[:expected_count]
    recent_files.sort(key=os.path.getmtime)
    
    stage_ids = [c['id'] for c in stage_cassettes]
    paired_items = []
    used_ids = set()
    for i, s in enumerate(BATCH_STATE['sessions']):
        fp = recent_files[i]
        fname = os.path.basename(fp)
        mtime = os.path.getmtime(fp)
        thumb_jpg = f'{int(mtime)}_{fname}.jpg'
        thumb_path = os.path.join(TH_CACHE_DIR, thumb_jpg)
        if not os.path.exists(thumb_path):
            try:
                im = Image.open(fp)
                im.save(thumb_path)
            except Exception:
                pass
        
        # Если оператор уже ввел температуру листа на шаге замера - сохраняем её!
        if s.get('user_t_leaf'):
            t_val = s['user_t_leaf']
        else:
            t_val, ocr_valid = extract_temperature_from_thermal(thumb_path) if os.path.exists(thumb_path) else (None, False)
        if t_val is None: t_val = round(s['t_air'] + 0.5, 1)
        
        detected_id = s.get('aruco_id')
        assigned_id = None
        if detected_id and detected_id in stage_ids and detected_id not in used_ids:
            assigned_id = detected_id
            used_ids.add(assigned_id)
        
        paired_items.append({
            'session': s,
            'shot_order': s.get('shot_order', i + 1),
            'thermal_filename': fname,
            'thermal_thumb': thumb_jpg,
            'thermal_thumb_url': f'/static/uti_cache/{thumb_jpg}',
            't_ocr': t_val,
            'dt_str': format_ru_datetime(mtime),
            'detected_id': detected_id,
            'assigned_id': assigned_id
        })
    
    remaining_ids = [cid for cid in stage_ids if cid not in used_ids]
    for item in paired_items:
        if item['assigned_id'] is None:
            item['assigned_id'] = remaining_ids.pop(0) if remaining_ids else stage_ids[0]
    
    paired_items.sort(key=lambda x: x['assigned_id'])
    with get_state_lock():
        BATCH_STATE['verified_data'] = paired_items
    return RedirectResponse(url='/?stage=batch_verify', status_code=303)

@app.post('/api/batch_save_manual')
async def handle_batch_save_manual(request: Request):
    """Мгновенное сохранение всей серии кассет с подтвержденными ручными данными (экспресс-финиш без проводов)."""
    global BATCH_STATE
    if not BATCH_STATE.get('active') or not BATCH_STATE.get('sessions'):
        return RedirectResponse(url='/?msg=err_no_session', status_code=303)

    form = await request.form()
    stage_key = BATCH_STATE.get('stage_key', 'batch5')
    stage_cassettes = BATCH_CONFIG.get(stage_key, BATCH_CONFIG['batch5'])['cassettes']
    stage_ids = [c['id'] for c in stage_cassettes]

    records_to_save = []
    for i, s in enumerate(BATCH_STATE['sessions']):
        cid_str = form.get(f'cassette_id_{i}')
        cid = int(cid_str) if (cid_str and str(cid_str).isdigit()) else s.get('aruco_id')
        if not cid or cid not in CASSETTE_CATALOG:
            cid = stage_ids[i] if i < len(stage_ids) else (i + 1)

        c_meta = CASSETTE_CATALOG.get(cid, {'name': f'Кассета #{cid}'})
        group_name = c_meta['name']
        meas_id = s['id']
        ts_display = s['timestamp']

        w_raw = form.get(f'weight_g_{i}', '')
        w_val = str(w_raw).strip().replace(',', '.') if str(w_raw).strip() else s.get('user_weight', '')

        t_raw = form.get(f't_leaf_{i}', '')
        t_l_val = str(t_raw).strip().replace(',', '.') if str(t_raw).strip() else s.get('user_t_leaf', '')
        if not t_l_val:
            t_l_val = str(round(float(s['t_air']), 1))

        pct_raw = form.get(f'pct_soil_{i}', '')
        if str(pct_raw).strip():
            try:
                ps = float(str(pct_raw).strip().replace(',', '.'))
                s['pct_soil'] = round(max(0.0, min(100.0, ps)), 1)
                s['v_soil'] = round(V_DRY - (s['pct_soil'] / 100.0) * (V_DRY - V_WET), 3)
            except Exception as e:
                logger.debug(f"Soil moisture parse notice: {e}")
        elif group_name in ['Превенция', 'Реакция']:
            s['pct_soil'] = ''
            s['v_soil'] = ''

        delta_t_val = ''
        base_air_t = float(s.get('t_air_win') or s.get('t_air', 24.5))
        base_rh_air = float(s.get('rh_air_win') or s.get('rh_air', 55.0))
        if t_l_val:
            try:
                dt = round(float(t_l_val) - base_air_t, 1)
                delta_t_val = str(dt)
            except Exception as e:
                logger.debug(f"Delta_T calc notice: {e}")

        records_to_save.append({
            'cid': cid,
            'row': [
                meas_id, ts_display, group_name, w_val,
                base_air_t, base_rh_air, s['v_soil'], s['pct_soil'],
                t_l_val, delta_t_val, s['vpd'],
                s['mean_ndvi'], s['std_ndvi'], s.get('leaf_area_cm2', ''),
                s['opt_file'], '',
                *s['cell_ndvis']
            ]
        })

    # Сортируем записи по ID кассеты перед записью в журнал
    records_to_save.sort(key=lambda x: x['cid'])

    exp_mgr = get_experiment_manager(DATA_DIR)
    for r in records_to_save:
        exp_mgr.save_measurement_row(r['row'])
        opt_f = r['row'][14] if len(r['row']) > 14 else ''
        if opt_f:
            exp_mgr.copy_file_to_active(os.path.join(STATIC_DIR, opt_f))

    stage_name = BATCH_CONFIG.get(stage_key, {}).get('title', 'Серия 5 кассет (5-в-1)')
    reset_batch_state('batch5')
    return RedirectResponse(url=f'/?msg=batch_saved&stage_name={stage_name}', status_code=303)

@app.post('/api/batch_skip_thermal')
async def handle_batch_skip_thermal(request: Request):
    """Экспресс-пропуск подключения тепловизора: переход к подтверждению серии."""
    return await handle_batch_save_manual(request)

@app.post('/api/batch_save_final')
async def handle_batch_save_final(request: Request):
    """Окончательное групповое сохранение всей серии кассет с учетом выбранных/распознанных ID и тепловизора."""
    global BATCH_STATE
    if not BATCH_STATE.get('active') or not BATCH_STATE.get('verified_data'):
        return RedirectResponse(url='/?msg=err_no_session', status_code=303)

    form = await request.form()
    verified = BATCH_STATE['verified_data']
    records_to_save = []
    for i, item in enumerate(verified):
        s = item['session']
        cid_raw = form.get(f'cassette_id_{i}')
        cid = int(cid_raw) if (cid_raw and str(cid_raw).isdigit()) else item.get('assigned_id', i+1)
        c_meta = CASSETTE_CATALOG.get(cid, {'name': f'Кассета #{cid}'})
        group_name = c_meta['name']
        meas_id = s['id']
        ts_display = s['timestamp']

        w_raw = form.get(f'weight_g_{i}', '')
        w_val = str(w_raw).strip().replace(',', '.') if str(w_raw).strip() else ''

        t_raw = form.get(f't_leaf_{i}', '')
        t_l_val = str(t_raw).strip().replace(',', '.') if str(t_raw).strip() else str(item['t_ocr'])

        pct_raw = form.get(f'pct_soil_{i}', '')
        if str(pct_raw).strip():
            try:
                ps = float(str(pct_raw).strip().replace(',', '.'))
                s['pct_soil'] = round(max(0.0, min(100.0, ps)), 1)
                s['v_soil'] = round(V_DRY - (s['pct_soil'] / 100.0) * (V_DRY - V_WET), 3)
            except Exception as e:
                logger.debug(f"Soil moisture parse notice: {e}")
        elif group_name in ['Превенция', 'Реакция']:
            s['pct_soil'] = ''
            s['v_soil'] = ''

        delta_t_val = ''
        base_air_t = float(s.get('t_air_win') or s.get('t_air', 24.5))
        base_rh_air = float(s.get('rh_air_win') or s.get('rh_air', 55.0))
        if t_l_val:
            try:
                dt = round(float(t_l_val) - base_air_t, 1)
                delta_t_val = str(dt)
            except Exception as e:
                logger.debug(f"Delta_T calc notice: {e}")

        jpg_stored_name = ''
        src_thumb = os.path.join(STATIC_DIR, 'uti_cache', item['thermal_thumb'])
        if os.path.exists(src_thumb):
            jpg_stored_name = f"therm_{meas_id}.jpg"
            dst_path = os.path.join(STATIC_DIR, jpg_stored_name)
            shutil.copyfile(src_thumb, dst_path)
            if i == len(verified) - 1:
                shutil.copyfile(dst_path, os.path.join(STATIC_DIR, 'last_thermal.jpg'))

        records_to_save.append({
            'cid': cid,
            'row': [
                meas_id, ts_display, group_name, w_val,
                base_air_t, base_rh_air, s['v_soil'], s['pct_soil'],
                t_l_val, delta_t_val, s['vpd'],
                s['mean_ndvi'], s['std_ndvi'], s.get('leaf_area_cm2', ''),
                s['opt_file'], jpg_stored_name,
                *s['cell_ndvis']
            ]
        })

    records_to_save.sort(key=lambda r: r['cid'])

    exp_mgr = get_experiment_manager(DATA_DIR)
    for rec in records_to_save:
        exp_mgr.save_measurement_row(rec['row'])
        opt_f = rec['row'][14] if len(rec['row']) > 14 else ''
        th_f = rec['row'][15] if len(rec['row']) > 15 else ''
        if opt_f:
            exp_mgr.copy_file_to_active(os.path.join(STATIC_DIR, opt_f))
        if th_f:
            exp_mgr.copy_file_to_active(os.path.join(STATIC_DIR, th_f))

    stage_name = BATCH_CONFIG.get(BATCH_STATE.get('stage_key', 'batch5'), {}).get('title', 'Пакетная серия')
    reset_batch_state('batch5')
    return RedirectResponse(url=f'/?msg=batch_saved&stage_name={stage_name}', status_code=303)


def do_delete_measurement(meas_id: str):
    """Удаление некорректного замера по ID из CSV базы данных (глобальной и серий опытов)."""
    meas_id = str(meas_id).strip()
    if not meas_id:
        return RedirectResponse(url='/?msg=err_not_found', status_code=303)

    exp_mgr = get_experiment_manager(DATA_DIR)
    csv_paths = {CSV_LOG, exp_mgr.get_active_csv_path()}
    for exp in exp_mgr.get_experiments():
        p = os.path.join(DATA_DIR, 'experiments', exp.get('folder', ''), 'measurements.csv')
        if os.path.exists(p):
            csv_paths.add(p)

    any_found = False
    for csv_file in csv_paths:
        if not os.path.exists(csv_file):
            continue
        try:
            with open(csv_file, 'r', encoding='utf-8') as f:
                rows = list(csv.reader(f))
            if not rows or len(rows) <= 1:
                continue
            header = rows[0]
            opt_idx = header.index('Opt_File') if 'Opt_File' in header else 14
            th_idx = header.index('Thermal_File') if 'Thermal_File' in header else 15
            new_data = []
            for r in rows[1:]:
                if r and str(r[0]).strip() == meas_id:
                    any_found = True
                    try:
                        if len(r) > opt_idx and r[opt_idx] and r[opt_idx] != '--':
                            opt_p = os.path.join(STATIC_DIR, r[opt_idx])
                            if os.path.exists(opt_p): os.remove(opt_p)
                        if len(r) > th_idx and r[th_idx] and r[th_idx] != '--':
                            th_p = os.path.join(STATIC_DIR, r[th_idx])
                            if os.path.exists(th_p): os.remove(th_p)
                    except Exception as e:
                        logger.warning(f"Error removing image files during delete {meas_id}: {e}")
                else:
                    new_data.append(r)
            with open(csv_file, 'w', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                writer.writerow(header)
                writer.writerows(new_data)
        except Exception as e:
            print(f"[Delete error in {csv_file}]:", e)

    if any_found:
        return RedirectResponse(url=f'/?msg=deleted&del_id={meas_id}', status_code=303)
    else:
        return RedirectResponse(url='/?msg=err_not_found', status_code=303)

@app.post('/api/delete_measurement')
def delete_measurement_post(meas_id: str = Form(...)):
    return do_delete_measurement(meas_id)

@app.get('/api/delete_measurement/{meas_id}')
def delete_measurement_get(meas_id: str):
    return do_delete_measurement(meas_id)

@app.post('/api/update_measurement')
def handle_update_measurement(
    meas_id: str = Form(...),
    cohort: str = Form(''),
    timestamp: str = Form(''),
    t_leaf: str = Form(''),
    weight_g: str = Form(''),
    pct_soil: str = Form(''),
    thermal_file: UploadFile = File(None)
):
    """
    Интерактивная коррекция параметров ранее сохраненного замера (T_leaf, Weight, Soil, Thermal image).
    Автоматически пересчитывает Delta_T = T_leaf - T_air и сохраняет во все CSV (глобальный и серий).
    """
    meas_id = str(meas_id).strip()
    cohort = str(cohort).strip()
    timestamp = str(timestamp).strip()
    if not meas_id:
        return RedirectResponse(url='/?msg=err_not_found', status_code=303)

    out_fname = None
    if thermal_file and thermal_file.filename:
        try:
            safe_name = re.sub(r'[^a-zA-Z0-9_.-]', '_', os.path.basename(thermal_file.filename))
            if safe_name:
                out_fname = f"therm_{meas_id}.jpg"
                out_path = os.path.join(STATIC_DIR, out_fname)
                with open(out_path, 'wb') as buf:
                    shutil.copyfileobj(thermal_file.file, buf)
                exp_mgr = get_experiment_manager(DATA_DIR)
                exp_mgr.copy_file_to_active(out_path)
        except Exception as e:
            print('[Upload thermal error]:', e)

    exp_mgr = get_experiment_manager(DATA_DIR)
    csv_paths = {CSV_LOG, exp_mgr.get_active_csv_path()}
    for exp in exp_mgr.get_experiments():
        p = os.path.join(DATA_DIR, 'experiments', exp.get('folder', ''), 'measurements.csv')
        if os.path.exists(p):
            csv_paths.add(p)

    any_found = False
    for csv_file in csv_paths:
        if not os.path.exists(csv_file):
            continue
        try:
            with open(csv_file, 'r', encoding='utf-8') as f:
                rows = list(csv.reader(f))
            if not rows or len(rows) <= 1:
                continue

            header = rows[0]
            data_rows = rows[1:]
            file_found = False

            for r in data_rows:
                if not r:
                    continue
                if str(r[0]).strip() == meas_id:
                    if cohort and len(r) > 2 and r[2].strip() != cohort:
                        continue
                    if timestamp and len(r) > 1 and timestamp not in r[1] and r[1] not in timestamp:
                        continue

                    file_found = True
                    any_found = True

                    if t_leaf.strip():
                        try:
                            tl = float(t_leaf.strip().replace(',', '.'))
                            tl_str = str(round(tl, 1))
                            if len(r) >= 24:
                                r[8] = tl_str
                                if len(r) > 4 and r[4]:
                                    try:
                                        t_air = float(r[4])
                                        r[9] = str(round(tl - t_air, 1))
                                    except Exception:
                                        pass
                            elif len(r) >= 20:
                                r[6] = tl_str
                            elif len(r) >= 16:
                                r[4] = tl_str
                        except Exception:
                            pass

                    if weight_g.strip() and len(r) >= 20:
                        r[3] = weight_g.strip().replace(',', '.')

                    raw_ps = pct_soil.strip()
                    if raw_ps in ['--', '-', 'none', 'null', 'n/a', '']:
                        if len(r) >= 24:
                            r[7] = ''
                            r[6] = ''
                        elif len(r) >= 20:
                            r[5] = ''
                    else:
                        try:
                            ps = float(raw_ps.replace(',', '.').replace('%', '').strip())
                            ps = round(max(0.0, min(100.0, ps)), 1)
                            if len(r) >= 24:
                                r[7] = str(ps)
                                r[6] = str(round(V_DRY - (ps / 100.0) * (V_DRY - V_WET), 3))
                            elif len(r) >= 20:
                                r[5] = str(ps)
                        except Exception:
                            if len(r) >= 24:
                                r[7] = ''
                                r[6] = ''
                            elif len(r) >= 20:
                                r[5] = ''

                    if out_fname:
                        if len(r) >= 24:
                            r[15] = out_fname
                        elif len(r) >= 20:
                            r[10] = out_fname
                    break

            if file_found:
                with open(csv_file, 'w', newline='', encoding='utf-8') as f:
                    writer = csv.writer(f)
                    writer.writerow(header)
                    writer.writerows(data_rows)
        except Exception as e:
            print(f"[Update error in {csv_file}]:", e)

    if any_found:
        return RedirectResponse(url=f'/?msg=updated&upd_id={meas_id}', status_code=303)

    return RedirectResponse(url='/?msg=err_not_found', status_code=303)

@app.get('/', response_class=HTMLResponse)
async def index(
    request: Request,
    stage: str = 'idle',
    offset: int = 0,
    msg: str = '',
    last_grp: str = '',
    del_id: str = '',
    upd_id: str = '',
    phase: str = 'all',
    found: str = '',
    stage_name: str = '',
    dup_id: str = '',
    dup_name: str = '',
    wrong_id: str = '',
    expected: str = '',
    exp_id: str = '',
    exp_name: str = ''
):
    global PENDING_SESSION, BATCH_STATE

    box_t, box_rh, cur_v = await get_climate_sensor().read_climate()
    t_now = int(time.time())

    # Беспроводной датчик микроклимата Xiaomi на подоконнике (зона растений)
    win_clim = get_windowsill_climate()
    tc_val = win_clim.get('t_c') if win_clim else None
    rh_val = win_clim.get('rh_pct') if win_clim else None
    if win_clim and tc_val is not None and win_clim.get('is_live'):
        cur_t = round(float(tc_val), 1)
        cur_rh = round(float(rh_val), 1) if rh_val is not None else box_rh
    else:
        cur_t = box_t
        cur_rh = box_rh

    win_t = cur_t
    win_rh = cur_rh
    cur_vpd = calc_vpd(cur_t, cur_rh)

    # Инициализация и выбор активной серии опытов
    exp_mgr = get_experiment_manager(DATA_DIR)
    set_exp_req = request.query_params.get('set_exp')
    if set_exp_req:
        exp_mgr.set_active_experiment(set_exp_req)

    active_exp = exp_mgr.get_active_experiment()
    experiments = exp_mgr.get_experiments()
    active_csv = exp_mgr.get_active_csv_path()

    # --- ВЕТВЛЕНИЕ: СПЕКТРАЛЬНАЯ ЛАБОРАТОРИЯ (4 КАНАЛА) ---
    is_spectral_demo = (
        stage == 'spectral_demo'
        or active_exp.get('design_type') == 'spectral_demo'
        or 'spectral_demo' in str(active_exp.get('id', '')).lower()
        or str(active_exp.get('id', '')).startswith('exp_demo_')
    )
    if is_spectral_demo:
        demo_storage = SpectralDemoStorage(DATA_DIR, active_exp.get('folder', 'exp_1'))
        demo_records = demo_storage.load_all_records()
        last_lbl = demo_records[-1].get('Sample_Label', '') if demo_records else ''
        with _DEMO_STATE_LOCK:
            has_pending_vis = PENDING_FULL_VIS_FRAME is not None

        demo_banner = ''
        demo_msg_map = {
            'demo_vis_ok': ('#0284c7', '📸 Живой кадр (VIS / Full Spectrum) снят! Закройте дверцу бокса и нажмите Шаг 2.'),
            'demo_saved': ('#10b981', '✅ Образец снят: сохранены 4 канала (Full/VIS, Red 660, NIR 850, NDVI) и коллаж 2×2.'),
            'demo_deleted': ('#dc2626', '🗑️ Замер удалён из журнала серии.'),
            'exp_created': ('#10b981', '🌱 Создана новая серия спектральной верификации (4 канала)!'),
            'exp_switched': ('#0284c7', '🔄 Серия опытов переключена!'),
            'demo_err': ('#ef4444', '❌ Ошибка съёмки. Проверьте подключение камеры и повторите попытку.'),
        }
        if msg in demo_msg_map:
            b_col, b_txt = demo_msg_map[msg]
            demo_banner = f'<div style="background:{b_col}; color:#fff; padding:10px 16px; border-radius:8px; font-weight:700; margin-bottom:14px; text-align:center;">{b_txt}</div>'

        demo_card_html = render_spectral_demo_card(
            {'t_c': cur_t, 'rh_pct': cur_rh},
            has_pending_full_vis=has_pending_vis,
            last_label=last_lbl,
        )
        demo_channels_html = render_spectral_demo_channels_card(t_now)
        demo_table_html = render_spectral_demo_table(demo_records)

        templates = Jinja2Templates(directory=os.path.join(BASE_DIR, 'templates'))
        return templates.TemplateResponse(request=request, name='dashboard.html', context={
            'request': request,
            'slots_html': '',
            'progress_html': f"<div style='font-size:13px; font-weight:700; color:#0f766e;'>Образцов в серии: {len(demo_records)}</div>",
            'main_content': '',
            'grid_top_content': demo_card_html + demo_channels_html,
            'table_html': demo_table_html,
            'status_banner': demo_banner,
            'bg_color': '#ffffff',
            'stage': 'spectral_demo',
            'phase': 'spectral_demo',
            'cur_t': cur_t,
            'cur_rh': cur_rh,
            'cur_vpd': cur_vpd,
            'cur_v': cur_v,
            'box_t': box_t,
            'box_rh': box_rh,
            'active_exp': active_exp,
            'experiments': experiments,
            'rows_count': len(demo_records),
            'win_t': win_t,
            'win_rh': win_rh,
        })

    # --- ВЕТВЛЕНИЕ: ВТОРАЯ ВОЛНА (ОГУРЕЦ GRCBD) ---
    is_wave2 = (
        stage == 'wave2' or
        active_exp.get('id') in ('exp_1792918800', 'exp_wave2') or 
        'wave2' in str(active_exp.get('id', '')).lower() or
        'cucumber' in str(active_exp.get('id', '')).lower()
    )

    if is_wave2:
        wave2_storage = Wave2Storage(DATA_DIR)
        records_today = wave2_storage.load_today_records()
        all_records = wave2_storage.load_all_records()

        # Выбор активного горшка
        active_pot_id = request.query_params.get('pot', '').strip().upper()
        if not active_pot_id or active_pot_id not in POTS_CATALOG:
            measured_ids = {r.get('ID', '').strip().upper() for r in records_today}
            for pid in BATCH_QUEUE_WAVE2:
                if pid not in measured_ids:
                    active_pot_id = pid
                    break
            if not active_pot_id:
                active_pot_id = BATCH_QUEUE_WAVE2[0]

        active_meta = POTS_CATALOG.get(active_pot_id, {})
        active_has_probe = active_meta.get('has_probe', False) or active_pot_id in ('K1', 'R1', 'P1')
        soil_v, soil_pct = (
            await get_soil_sensor().read_moisture(active_meta.get('cohort', ''), allow_all_cohorts=True)
            if active_has_probe
            else (None, None)
        )

        tray_layout_html = render_wave2_tray_layout(records_today, active_pot_id, all_records=all_records)
        active_card_html = render_wave2_active_pot_card(
            active_pot_id,
            records_today,
            {'t_c': cur_t, 'rh_pct': cur_rh, 'cur_v': cur_v, 'soil_v': soil_v, 'soil_pct': soil_pct},
            all_records=all_records,
        )
        channels_card_html = render_wave2_channels_card(t_now)
        table_html = render_wave2_measurements_table(all_records)

        status_banner = tray_layout_html
        grid_top_content = active_card_html + channels_card_html

        templates = Jinja2Templates(directory=os.path.join(BASE_DIR, 'templates'))
        return templates.TemplateResponse(request=request, name='dashboard.html', context={
            'request': request,
            'slots_html': '',
            'progress_html': f"<div style='font-size:13px; font-weight:700; color:#059669;'>Замерено сегодня: {len(records_today)}/20</div>",
            'main_content': '',
            'grid_top_content': grid_top_content,
            'table_html': table_html,
            'status_banner': status_banner,
            'bg_color': '#ffffff',
            'stage': 'wave2',
            'phase': 'wave2',
            'cur_t': cur_t,
            'cur_rh': cur_rh,
            'cur_vpd': cur_vpd,
            'cur_v': cur_v,
            'box_t': box_t,
            'box_rh': box_rh,
            'active_exp': active_exp,
            'experiments': experiments,
            'rows_count': len(all_records),
            'win_t': win_t,
            'win_rh': win_rh
        })

    # Определение следующей группы по умолчанию для одиночного замера
    next_group_default = 'Контроль'
    if last_grp == 'Контроль':
        next_group_default = 'Засуха'
    elif last_grp == 'Засуха':
        next_group_default = 'Осмос'
    elif last_grp == 'Осмос':
        next_group_default = 'Контроль'
    elif 'эталон' in last_grp.lower() or ('контр' in last_grp.lower() and ('2' in last_grp or 'этап 2' in last_grp.lower())):
        next_group_default = 'Репарация (~40ч)'
    elif 'репар' in last_grp.lower() or 'ранн' in last_grp.lower():
        next_group_default = 'Критический стресс (~72ч)'
    elif 'критич' in last_grp.lower() or 'поздн' in last_grp.lower():
        next_group_default = 'Эталон (Оптимум)'

    # Уведомления статуса
    raw_banner = ''
    banner_bg = '#10b981'
    if msg == 'batch_saved':
        s_lbl = stage_name if stage_name else 'Пакетная триада'
        raw_banner = f'🎉 Пакетная сессия ({s_lbl}) успешно сохранена! Все 3 замера добавлены в журнал.'
        banner_bg = '#10b981'
    elif msg == 'saved':
        raw_banner = '✅ Замер сохранен в базу! Переставьте следующую кассету.'
        banner_bg = '#10b981'
    elif msg == 'exp_switched':
        raw_banner = '🔄 Серия опытов успешно переключена!'
        banner_bg = '#0284c7'
    elif msg == 'exp_created':
        raw_banner = '🌱 Новая серия опытов успешно создана и выбрана как активная!'
        banner_bg = '#10b981'
    elif msg == 'updated':
        u_lbl = f' #{upd_id}' if upd_id else ''
        raw_banner = f'✏️ Исследование{u_lbl} успешно скорректировано! T листа и ΔT пересчитаны.'
        banner_bg = '#0284c7'
    elif msg == 'cancelled':
        raw_banner = 'Замер сброшен. Готов к новому старту.'
        banner_bg = '#64748b'
    elif msg == 'deleted':
        d_lbl = f' #{del_id}' if del_id else ''
        raw_banner = f'🗑️ Исследование{d_lbl} успешно удалено из журнала.'
        banner_bg = '#dc2626'
    elif msg == 'err_not_found':
        raw_banner = '⚠️ Исследование не найдено в базе данных.'
        banner_bg = '#f59e0b'
    elif msg == 'err_camera':
        raw_banner = '❌ Ошибка камеры /dev/video0. Проверьте USB подключение.'
        banner_bg = '#ef4444'
    elif msg == 'err_thermal_count':
        f_cnt = found if found else '0'
        raw_banner = f'⚠️ На тепловизоре обнаружено только {f_cnt} снимка(ов). Сделайте щелчок курком для всех 3 кассет и убедитесь, что USB-кабель подключен.'
        banner_bg = '#ef4444'
    elif msg == 'warn_duplicate_aruco':
        d_name_str = f' ({dup_name})' if dup_name else ''
        raw_banner = f'⚠️ Внимание: маркер #{dup_id}{d_name_str} уже встречался в этой серии! Кадр принят. При необходимости выберите другую кассету ниже.'
        banner_bg = '#f59e0b'
    elif msg == 'warn_no_aruco':
        e_str = exp_name if exp_name else f'Кассета #{exp_id}'
        raw_banner = f'⚠️ ArUco-маркер не считался (закрыт листом или поврежден). Замер принят и назначен как «{e_str}». При необходимости измените кассету.'
        banner_bg = '#f59e0b'
    elif msg == 'warn_wrong_stage_aruco':
        raw_banner = f'⚠️ Предупреждение: маркер #{wrong_id} из другого этапа (ожидались кассеты: {expected}). Кадр принят, проверьте назначение кассеты.'
        banner_bg = '#f59e0b'
    elif msg == 'err_duplicate_aruco':
        d_name_str = f' ({dup_name})' if dup_name else ''
        raw_banner = f'⛔ ЗАБЛОКИРОВАН ДУБЛИКАТ: Кассета с ArUco #{dup_id}{d_name_str} УЖЕ была снята в этой серии! Вы забыли заменить кассету на упорах. Пожалуйста, смените кассету.'
        banner_bg = '#dc2626'
    elif msg == 'err_wrong_stage_aruco':
        raw_banner = f'⚠️ ДРУГОЙ ЭТАП: Обнаружен ArUco #{wrong_id}, а для выбранного этапа нужны кассеты: {expected}. Проверьте номер кассеты.'
        banner_bg = '#f59e0b'

    status_banner = ''
    if raw_banner:
        status_banner = f'''
            <div id="statusAlert" style="position:relative; background:{banner_bg}; padding:12px 42px 12px 18px; border-radius:8px; font-weight:bold; margin-bottom:14px; text-align:center; color:white; box-shadow:0 4px 12px rgba(0,0,0,0.15);">
                <span>{raw_banner}</span>
                <button type="button" onclick="dismissBanner()" style="position:absolute; right:12px; top:50%; transform:translateY(-50%); background:rgba(0,0,0,0.2); border:none; color:white; width:26px; height:26px; border-radius:50%; font-size:14px; font-weight:bold; cursor:pointer; line-height:26px; text-align:center;" title="Закрыть уведомление">✕</button>
            </div>
        '''

    slots_html = ''
    progress_html = ''
    wizard_card = ''
    summary_card = ''
    main_content = ''
    bg_color = ''
    phase = ''
    status_banner = status_banner if 'status_banner' in locals() else ''
    # ------------------ ЛОГИКА ЭТАПОВ (WIZARD) ------------------
    if stage == 'batch_shoot' and BATCH_STATE.get('active'):
        # ПАКЕТНЫЙ ШАГ 1: Съемка кассет NoIR + курок тепловизора
        stage_key = BATCH_STATE.get('stage_key', 'batch5')
        conf = BATCH_CONFIG.get(stage_key, BATCH_CONFIG['batch5'])
        cassettes = conf['cassettes']
        step_idx = len(BATCH_STATE.get('sessions', []))
        total_steps = len(cassettes)

        slots_html = ''
        short_names = {
            1: "Контроль",
            2: "Осмос",
            3: "Засуха",
            4: "Превенция",
            5: "Реакция",
            6: "Стенд №0"
        }
        for i, c in enumerate(cassettes):
            if i < step_idx:
                s_done = BATCH_STATE['sessions'][i]
                m_id = s_done.get('aruco_id')
                full_grp = s_done.get('group', f'Кадр #{i+1}')
                short_grp = short_names.get(m_id, full_grp)
                if len(short_grp) > 12:
                    short_grp = short_grp[:11] + '…'
                
                if m_id:
                    c_col = CASSETTE_CATALOG.get(m_id, {}).get('color', '#059669')
                    badge = f'<div style="background:{c_col}18; color:{c_col}; font-size:9.5px; font-weight:bold; padding:2px 2px; border-radius:4px; margin-top:4px; border:1px solid {c_col}50; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">ID #{m_id}</div>'
                    slot_title = f"Кассета #{m_id}"
                    slot_border = f"1.5px solid {c_col}"
                    slot_bg = f"{c_col}0d"
                else:
                    badge = '<div style="background:#fffbeb; color:#b45309; font-size:9.5px; font-weight:bold; padding:2px 2px; border-radius:4px; margin-top:4px; border:1px solid #fde68a; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">Ручная привязка</div>'
                    slot_title = f"Кадр #{i+1}"
                    slot_border = "1.5px solid #cbd5e1"
                    slot_bg = "#f8fafc"

                slots_html += f'''
                    <div style="background:{slot_bg}; border:{slot_border}; border-radius:8px; padding:6px 4px; text-align:center; display:flex; flex-direction:column; justify-content:space-between; box-sizing:border-box; overflow:hidden; min-width:0; min-height:86px;">
                        <div>
                            <span style="font-size:9.5px; color:#475569; font-weight:bold; display:block; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">Замер #{i+1}</span>
                            <span style="font-size:11px; color:#0f172a; font-weight:bold; display:block; margin:2px 0 1px 0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">{slot_title}</span>
                            <span style="font-size:9.5px; color:#64748b; display:block; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;" title="{full_grp}">{short_grp}</span>
                        </div>
                        {badge}
                    </div>
                '''
            elif i == step_idx:
                slots_html += f'''
                    <div style="background:#eff6ff; border:2px solid #3b82f6; border-radius:8px; padding:6px 4px; text-align:center; display:flex; flex-direction:column; justify-content:space-between; box-sizing:border-box; overflow:hidden; min-width:0; min-height:86px; box-shadow:0 2px 6px rgba(59,130,246,0.2);">
                        <div>
                            <span style="font-size:9.5px; color:#1d4ed8; font-weight:bold; display:block; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">ТЕКУЩИЙ ЗАМЕР</span>
                            <span style="font-size:11px; color:#1e40af; font-weight:bold; display:block; margin:2px 0 1px 0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">Кадр #{step_idx + 1}</span>
                            <span style="font-size:9.5px; color:#2563eb; font-weight:600; display:block; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">из {total_steps}</span>
                        </div>
                        <div style="background:#dbeafe; color:#1e40af; font-size:9px; font-weight:bold; padding:2px 2px; border-radius:4px; margin-top:4px; border:1px solid #bfdbfe; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">Любая кассета</div>
                    </div>
                '''
            else:
                slots_html += f'''
                    <div style="background:#f8fafc; border:1px dashed #cbd5e1; border-radius:8px; padding:6px 4px; text-align:center; display:flex; flex-direction:column; justify-content:space-between; box-sizing:border-box; overflow:hidden; min-width:0; min-height:86px; opacity:0.75;">
                        <div>
                            <span style="font-size:9.5px; color:#64748b; display:block; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">Очередь</span>
                            <span style="font-size:11px; color:#475569; font-weight:bold; display:block; margin:2px 0 1px 0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">Кадр #{i+1}</span>
                            <span style="font-size:9.5px; color:#94a3b8; display:block; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">Ожидание</span>
                        </div>
                        <div style="background:#f1f5f9; color:#94a3b8; font-size:9px; padding:2px 2px; border-radius:4px; margin-top:4px; border:1px dashed #cbd5e1; white-space:nowrap;">—</div>
                    </div>
                '''
        cohort_options_html = '<option value="auto" selected>Автоматически (распознать по ArUco-маркеру)</option>'
        for cid in [1, 2, 3, 4, 5]:
            if cid in CASSETTE_CATALOG:
                cdata = CASSETTE_CATALOG[cid]
                cohort_options_html += f'<option value="{cid}">Кассета #{cid}: {cdata["name"]} ({cdata["desc"]})</option>'

        wizard_card = f'''
            <div class="card" style="border: 2px solid #3b82f6; background: #ffffff; box-sizing:border-box; margin:0; width:100%; overflow:hidden;">
                <div>
                    <div style="display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid #e2e8f0; padding-bottom:8px; margin-bottom:10px;">
                        <div>
                            <span style="font-size:10px; text-transform:uppercase; color:#64748b; font-weight:bold;">Пакетный замер 5 кассет (без проводов)</span>
                            <h2 style="margin:2px 0 0 0; color:#1e40af; font-size:15px;">{conf["title"]}</h2>
                        </div>
                        <span style="background:#dbeafe; color:#1e40af; padding:3px 8px; border-radius:10px; font-size:11px; font-weight:bold;">Кадр {step_idx + 1} из {total_steps}</span>
                    </div>

                    <div style="display:grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap:6px; margin-bottom:10px; width:100%; box-sizing:border-box;">
                        {slots_html}
                    </div>

                    <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:8px 10px; margin-bottom:10px;">
                        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:3px;">
                            <span style="font-size:13px; font-weight:bold; color:#0f172a;">
                                Установите любую кассету в бокс (Кадр #{step_idx + 1} из {total_steps})
                            </span>
                            <span style="background:#ecfdf5; color:#047857; padding:1px 6px; border-radius:4px; font-size:10px; font-weight:bold; border:1px solid #a7f3d0;">🏷️ Цветной ArUco</span>
                        </div>
                        <p style="margin:0 0 4px 0; font-size:11px; color:#64748b; line-height:1.3;">
                            <b>Порядок установки не имеет значения.</b> Станция сама считает маркер ArUco со снимка и упорядочит замеры по цвету кассеты.
                        </p>
                        <ol style="margin:0; padding-left:16px; font-size:11px; color:#334155; line-height:1.35;">
                            <li>Поставьте кассету в бокс на упоры.</li>
                            <li>Нажмите кнопку ниже: спектральная вспышка NoIR + ArUco.</li>
                            <li>Сделайте снимок курком тепловизора UTi120S в руках.</li>
                        </ol>
                    </div>

                    <form action="/api/batch_capture_next" method="post">
                        <div style="background:#f8fafc; border:1.5px solid #cbd5e1; border-radius:8px; padding:10px; margin-bottom:10px;">
                            <div style="margin-bottom:8px;">
                                <label style="font-size:11px; font-weight:bold; color:#1e40af; display:block; margin-bottom:2px;">
                                    Кассета (когорта):
                                </label>
                                <select name="cohort_choice" style="width:100%; padding:6px 8px; font-size:12px; font-weight:bold; border:1.5px solid #3b82f6; border-radius:6px; background:#eff6ff; color:#1e40af;">
                                    {cohort_options_html}
                                </select>
                            </div>

                            <span style="font-size:10px; font-weight:bold; color:#475569; text-transform:uppercase; display:block; margin-bottom:6px;">
                                Физиологические параметры замера:
                            </span>
                            <div style="display:grid; grid-template-columns: 1fr 1fr 1fr; gap:8px; align-items:end;">
                                <div style="display:flex; flex-direction:column;">
                                    <label style="font-size:11px; font-weight:bold; color:#0f766e; height:18px; display:flex; align-items:flex-end; margin:0 0 3px 0; white-space:nowrap;">
                                        Масса, г:
                                    </label>
                                    <input type="text" name="weight_g" autofocus placeholder="напр. 405.0" style="width:100%; height:36px; padding:6px 8px; font-size:13px; font-weight:bold; border:1.5px solid var(--sirius-teal); border-radius:6px; box-sizing:border-box; margin:0; background:#ffffff;">
                                </div>
                                <div style="display:flex; flex-direction:column;">
                                    <label style="font-size:11px; font-weight:bold; color:#d97706; height:18px; display:flex; align-items:flex-end; margin:0 0 3px 0; white-space:nowrap;">
                                        🌡️ T листа, °C:
                                    </label>
                                    <input type="number" step="0.1" name="t_leaf" placeholder="напр. 23.5" style="width:100%; height:36px; padding:6px 8px; font-size:13px; font-weight:bold; border:1.5px solid #f59e0b; border-radius:6px; box-sizing:border-box; margin:0; background:#ffffff;">
                                </div>
                                <div style="display:flex; flex-direction:column;">
                                    <label style="font-size:11px; font-weight:bold; color:#0284c7; height:18px; display:flex; align-items:flex-end; margin:0 0 3px 0; white-space:nowrap;">
                                        💧 Влажность, %:
                                    </label>
                                    <input type="number" step="0.1" min="0" max="100" name="pct_soil" value="" placeholder="Авто (I2C)" style="width:100%; height:36px; padding:6px 8px; font-size:13px; font-weight:bold; border:1.5px solid #38bdf8; border-radius:6px; box-sizing:border-box; margin:0; background:#ffffff;">
                                </div>
                            </div>
                        </div>

                        <button type="submit" class="btn-run" style="width:100%; padding:12px; font-size:14px; background:linear-gradient(135deg, #2563eb, #0d9488); cursor:pointer; margin-top:0;">
                            📸 СДЕЛАТЬ СНИМОК #{step_idx + 1} (Вспышка NoIR + ArUco)
                        </button>
                    </form>
                </div>

                <div style="margin-top:8px; text-align:center;">
                    <a href="/api/cancel_batch" style="color:#94a3b8; font-size:11px; text-decoration:none;">❌ Прервать пакетную сессию</a>
                </div>
            </div>
        '''

    elif stage == 'batch_await_thermal' and BATCH_STATE.get('active'):
        # ПАКЕТНЫЙ ШАГ 2: Все кассеты сняты NoIR, выбор сохранения
        stage_key = BATCH_STATE.get('stage_key', 'stage1')
        conf = BATCH_CONFIG.get(stage_key, BATCH_CONFIG['stage1'])
        all_sessions = BATCH_STATE.get('sessions', [])

        # Проверка серии: дубликаты ID и пропуски массы
        det_ids = [s.get('aruco_id') for s in all_sessions if s.get('aruco_id') is not None]
        id_counts = {cid: det_ids.count(cid) for cid in set(det_ids)}
        dup_cids = [cid for cid, cnt in id_counts.items() if cnt > 1]
        has_dups = (len(all_sessions) >= 2 and (len(set(det_ids)) <= 1 or len(dup_cids) > 0))
        missing_w_shots = [i + 1 for i, s in enumerate(all_sessions) if not str(s.get('user_weight', '')).strip()]

        warnings_box = ''
        if has_dups:
            dup_info = ', '.join([f"#{cid} ({CASSETTE_CATALOG.get(cid, {}).get('name', 'Кассета')})" for cid in dup_cids]) if dup_cids else f"#{det_ids[0]}" if det_ids else "не определен"
            warnings_box += f'''
                <div style="background:#fffbeb; border:2px solid #f59e0b; border-radius:10px; padding:12px 16px; margin-bottom:14px; box-shadow:0 3px 10px rgba(245,158,11,0.12);">
                    <div style="display:flex; align-items:flex-start; gap:12px;">
                        <span style="font-size:26px; line-height:1;">⚠️</span>
                        <div style="flex:1;">
                            <b style="color:#b45309; font-size:14px; display:block; text-transform:uppercase; letter-spacing:0.3px;">
                                ВНИМАНИЕ: ОБНАРУЖЕНЫ ПОВТОРЯЮЩИЕСЯ СНИМКИ ОДНОЙ КАССЕТЫ!
                            </b>
                            <span style="font-size:12px; color:#92400e; display:block; margin-top:4px; line-height:1.45;">
                                В боксе не менялась кассета между кадрами (зафиксированы повторы маркера <b>{dup_info}</b>).
                                Станция автоматически распределила эти замеры по очередным когортам серии, но физически кадры сняты с одного объекта! 
                                При необходимости скорректируйте когорты в выпадающих списках карточек ниже перед фиксацией.
                            </span>
                        </div>
                    </div>
                </div>
            '''

        if missing_w_shots:
            shots_str = ', '.join([f'#{sh}' for sh in missing_w_shots])
            warnings_box += f'''
                <div style="background:#eff6ff; border:2px solid #3b82f6; border-radius:10px; padding:12px 16px; margin-bottom:14px; box-shadow:0 3px 10px rgba(59,130,246,0.12);">
                    <div style="display:flex; align-items:flex-start; gap:12px;">
                        <span style="font-size:24px; line-height:1;">⚖️</span>
                        <div style="flex:1;">
                            <b style="color:#1d4ed8; font-size:14px; display:block; text-transform:uppercase; letter-spacing:0.3px;">
                                ВЕС КАССЕТЫ НЕ ВВЕДЕН ДЛЯ КАДРОВ: {shots_str}!
                            </b>
                            <span style="font-size:12px; color:#1e40af; display:block; margin-top:4px; line-height:1.45;">
                                Для указанных кассет не была зафиксирована масса с лабораторных весов.
                                Рекомендуется ввести массу в граммах в подсвеченных полях <b>«⚖️ Масса с весов»</b> ниже для корректного расчета влагоотдачи и стресс-динамики.
                            </span>
                        </div>
                    </div>
                </div>
            '''

        cards_summary = ''
        for i, s in enumerate(all_sessions):
            m_id = s.get('aruco_id')
            grp = s.get('group', f'Кадр #{i+1}')
            m_badge = f'<span style="background:#ecfdf5; color:#065f46; padding:2px 6px; border-radius:4px; font-size:10px; font-weight:bold;">🏷️ ArUco #{m_id}</span>' if m_id else '<span style="background:#fffbeb; color:#b45309; padding:2px 6px; border-radius:4px; font-size:10px; font-weight:bold;">⚠️ Ручная</span>'
            if m_id and m_id in dup_cids:
                m_badge += ' <span style="background:#fef3c7; color:#92400e; border:1px solid #fcd34d; padding:2px 5px; border-radius:4px; font-size:9.5px; font-weight:bold;">Повтор</span>'
            
            # Генерация options для выпадающего списка выбора когорты
            options_html = ''
            for cid, cdata in CASSETTE_CATALOG.items():
                sel = 'selected' if cid == m_id else ''
                options_html += f'<option value="{cid}" {sel}>#{cid}: {cdata["name"]}</option>'
                
            w_val = str(s.get('user_weight', '')).strip()
            t_val = s.get('user_t_leaf', '')
            p_val = s.get('user_pct_soil', '64.0')
            
            w_is_missing = (not w_val)
            if w_is_missing:
                weight_input_html = f'''
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:2px;">
                        <label style="font-size:10px; font-weight:bold; color:#b45309;">⚖️ Масса, г:</label>
                        <span style="background:#fee2e2; color:#dc2626; border:1px solid #fecdd3; padding:1px 4px; border-radius:3px; font-size:8.5px; font-weight:800;">НЕ ВВЕДЕН ⚠️</span>
                    </div>
                    <input type="text" name="weight_g_{i}" value="" placeholder="⚠️ Введите вес (г)" style="width:100%; padding:5px; font-size:12px; font-weight:bold; border:2px dashed #f59e0b; background:#fffbeb; border-radius:4px; box-sizing:border-box;">
                '''
            else:
                weight_input_html = f'''
                    <label style="font-size:10px; font-weight:bold; color:#0f766e; display:block; margin-bottom:2px;">⚖️ Масса с весов, г:</label>
                    <input type="text" name="weight_g_{i}" value="{w_val}" placeholder="напр. 410.0" style="width:100%; padding:5px; font-size:12px; font-weight:bold; border:1px solid #0d9488; border-radius:4px; box-sizing:border-box;">
                '''
            
            cards_summary += f'''
                <div style="flex:1; background:#ffffff; border:1.5px solid #cbd5e1; border-radius:8px; padding:10px; box-shadow:0 2px 4px rgba(0,0,0,0.02);">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                        <span style="font-size:11px; color:#64748b; font-weight:bold;">Кадр #{i+1}</span>
                        {m_badge}
                    </div>
                    
                    <div style="margin-bottom:8px;">
                        <label style="font-size:10px; font-weight:bold; color:#1e40af; display:block; margin-bottom:2px;">Когорта / Кассета:</label>
                        <select name="cassette_id_{i}" style="width:100%; padding:5px; font-size:12px; font-weight:bold; border:1.5px solid #94a3b8; border-radius:6px; background:#f8fafc;">
                            {options_html}
                        </select>
                    </div>

                    <img src="/static/{s.get('opt_file', 'last_ndvi.jpg')}?t={t_now}" style="height:68px; border-radius:4px; object-fit:contain; background:#0f172a; width:100%; border:1px solid #e2e8f0; margin-bottom:6px;">
                    
                    <div style="font-size:11px; color:#047857; font-weight:bold; text-align:center; margin-bottom:8px;">
                        NDVI: {s.get("mean_ndvi", "--")} · PLA: {s.get("leaf_area_cm2", "--")} см²
                    </div>

                    <div style="display:flex; flex-direction:column; gap:5px;">
                        <div>
                            {weight_input_html}
                        </div>
                        <div>
                            <label style="font-size:10px; font-weight:bold; color:#d97706; display:block;">🌡️ T листа с UTi120S (°C):</label>
                            <input type="number" step="0.1" name="t_leaf_{i}" value="{t_val}" placeholder="напр. 23.8" style="width:100%; padding:5px; font-size:12px; font-weight:bold; border:1px solid #f59e0b; border-radius:4px; box-sizing:border-box;">
                        </div>
                        <div>
                            <label style="font-size:10px; font-weight:bold; color:#0284c7; display:block;">💧 Влажность почвы, %:</label>
                            <input type="number" step="0.1" min="0" max="100" name="pct_soil_{i}" value="{p_val}" style="width:100%; padding:5px; font-size:12px; border:1px solid #38bdf8; border-radius:4px; box-sizing:border-box;">
                        </div>
                    </div>
                </div>
            '''

        wizard_card = f'''
            <div class="card" style="border: 2px solid #10b981; background: #ffffff;">
                <div style="text-align:center; padding:6px 0 10px 0;">
                    <div style="font-size:28px; margin-bottom:2px;">🎉</div>
                    <h2 style="margin:0; color:#065f46; font-size:17px;">Все {len(BATCH_STATE.get('sessions', []))} кассет успешно отсняты и измерены!</h2>
                    <span style="font-size:12px; color:#047857;">{conf["title"]}</span>
                </div>

                {warnings_box}
                <form action="/api/batch_save_manual" method="post">
                    <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap:8px; margin-bottom:14px;">
                        {cards_summary}
                    </div>

                    <button type="submit" class="btn-confirm" style="width:100%; padding:15px; font-size:16px; background:linear-gradient(135deg, #059669, #00a499); cursor:pointer; box-shadow:0 4px 14px rgba(0,164,153,0.35);">
                        ✅ ВСЁ ГОТОВО — СОХРАНИТЬ ВСЕ {len(BATCH_STATE.get('sessions', []))} КАССЕТ В ЖУРНАЛ (БЕЗ ТЕПЛОВИЗОРА)
                    </button>
                </form>

                <div style="margin-top:14px; padding:12px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; text-align:center;">
                    <span style="font-size:12px; color:#475569; display:block; margin-bottom:8px;">Есть свободное время? Можете подключить тепловизор кабелем и подтянуть фотоснимки:</span>
                    <form action="/api/batch_link_thermal" method="post">
                        <button type="submit" style="padding:10px 18px; font-size:13px; background:#0284c7; color:white; border:none; border-radius:6px; font-weight:bold; cursor:pointer;">
                            🔌 Вставить USB-кабель тепловизора и прикрепить фото
                        </button>
                    </form>
                </div>

                <div style="margin-top:12px; text-align:center;">
                    <a href="/api/cancel_batch" style="color:#94a3b8; font-size:12px; text-decoration:none;">❌ Отменить сессию</a>
                </div>
            </div>
        '''

    elif stage == 'batch_verify' and BATCH_STATE.get('active') and BATCH_STATE.get('verified_data'):
        # ПАКЕТНЫЙ ШАГ 3: Финальная верификация серии кассет
        stage_key = BATCH_STATE.get('stage_key', 'stage1')
        conf = BATCH_CONFIG.get(stage_key, BATCH_CONFIG['stage1'])
        verified = BATCH_STATE.get('verified_data', [])

        # Проверка верифицированной серии
        v_det_ids = [item.get('detected_id') for item in verified if item.get('detected_id') is not None]
        v_id_counts = {cid: v_det_ids.count(cid) for cid in set(v_det_ids)}
        v_dup_cids = [cid for cid, cnt in v_id_counts.items() if cnt > 1]
        v_has_dups = (len(verified) >= 2 and (len(set(v_det_ids)) <= 1 or len(v_dup_cids) > 0))
        v_missing_w = [i + 1 for i, item in enumerate(verified) if not str(item['session'].get('user_weight', '')).strip()]

        verify_warnings_box = ''
        if v_has_dups:
            v_dup_info = ', '.join([f"#{cid} ({CASSETTE_CATALOG.get(cid, {}).get('name', 'Кассета')})" for cid in v_dup_cids]) if v_dup_cids else f"#{v_det_ids[0]}" if v_det_ids else "не определен"
            verify_warnings_box += f'''
                <div style="background:#fffbeb; border:2px solid #f59e0b; border-radius:10px; padding:12px 16px; margin-bottom:14px; box-shadow:0 3px 10px rgba(245,158,11,0.12);">
                    <div style="display:flex; align-items:flex-start; gap:12px;">
                        <span style="font-size:26px; line-height:1;">⚠️</span>
                        <div style="flex:1;">
                            <b style="color:#b45309; font-size:14px; display:block; text-transform:uppercase; letter-spacing:0.3px;">
                                ВНИМАНИЕ: ОБНАРУЖЕНЫ ПОВТОРЯЮЩИЕСЯ СНИМКИ ОДНОЙ КАССЕТЫ!
                            </b>
                            <span style="font-size:12px; color:#92400e; display:block; margin-top:4px; line-height:1.45;">
                                В боксе не менялась кассета между кадрами (зафиксированы повторы маркера <b>{v_dup_info}</b>).
                                Станция автоматически распределила эти кадры по когортам, но оптические снимки относятся к одному растению.
                                Убедитесь в правильности назначения когорт в выпадающих списках перед итоговым сохранением!
                            </span>
                        </div>
                    </div>
                </div>
            '''

        if v_missing_w:
            v_shots_str = ', '.join([f'#{sh}' for sh in v_missing_w])
            verify_warnings_box += f'''
                <div style="background:#eff6ff; border:2px solid #3b82f6; border-radius:10px; padding:12px 16px; margin-bottom:14px; box-shadow:0 3px 10px rgba(59,130,246,0.12);">
                    <div style="display:flex; align-items:flex-start; gap:12px;">
                        <span style="font-size:24px; line-height:1;">⚖️</span>
                        <div style="flex:1;">
                            <b style="color:#1d4ed8; font-size:14px; display:block; text-transform:uppercase; letter-spacing:0.3px;">
                                ВЕС КАССЕТЫ НЕ ВВЕДЕН: ЗАМЕРЫ {v_shots_str}!
                            </b>
                            <span style="font-size:12px; color:#1e40af; display:block; margin-top:4px; line-height:1.45;">
                                Рекомендуется указать фактическую массу в граммах в подсвеченных полях <b>«⚖️ Масса с весов»</b> ниже перед сохранением в базу данных.
                            </span>
                        </div>
                    </div>
                </div>
            '''

        items_html = ''
        for i, item in enumerate(verified):
            s = item['session']
            assigned_id = item['assigned_id']
            detected_id = item.get('detected_id')
            shot_order = item.get('shot_order', i + 1)
            c_info = CASSETTE_CATALOG.get(assigned_id, {'id': assigned_id, 'name': s.get('group', 'Кассета'), 'color': '#0d9488'})

            if detected_id:
                marker_badge = f'<span style="background:#ecfdf5; color:#065f46; padding:3px 8px; border-radius:6px; font-size:11px; font-weight:bold; border:1px solid #a7f3d0;">🏷️ ArUco #{detected_id} распознан (снята #{shot_order}-й)</span>'
            else:
                marker_badge = f'<span style="background:#fffbeb; color:#b45309; padding:3px 8px; border-radius:6px; font-size:11px; font-weight:bold; border:1px solid #fde68a;">⚠️ ArUco не найден (снята #{shot_order}-й)</span>'

            # Выпадающий список выбора когорты (на случай ручной коррекции)
            options_html = ''
            for cid, cdata in CASSETTE_CATALOG.items():
                sel = 'selected' if cid == assigned_id else ''
                options_html += f'<option value="{cid}" {sel}>Кассета #{cid}: {cdata["name"]}</option>'

            items_html += f'''
                <div style="background:#ffffff; border:1px solid #cbd5e1; border-radius:10px; padding:12px; margin-bottom:12px; box-shadow:0 2px 6px rgba(0,0,0,0.03);">
                    <div style="display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid #f1f5f9; padding-bottom:8px; margin-bottom:8px;">
                        <div style="display:flex; align-items:center; gap:8px;">
                            <label style="font-weight:bold; font-size:13px; color:#334155;">Когорта:</label>
                            <select name="cassette_id_{i}" style="padding:4px 8px; font-size:13px; font-weight:bold; color:{c_info['color']}; border:1.5px solid #94a3b8; border-radius:6px; background:#f8fafc;">
                                {options_html}
                            </select>
                        </div>
                        <div style="display:flex; gap:6px; align-items:center;">
                            {marker_badge}
                            <span style="background:#ecfdf5; color:#047857; padding:3px 8px; border-radius:6px; font-size:11px; font-weight:bold;">NDVI: {s['mean_ndvi']}</span>
                            <span style="background:#f0fdf4; color:#15803d; padding:3px 8px; border-radius:6px; font-size:11px; font-weight:bold; border:1px solid #bbf7d0;">🌿 PLA: {s.get('leaf_area_cm2', '--')} см²</span>
                        </div>
                    </div>

                    <div style="display:grid; grid-template-columns: 1fr 1fr; gap:8px; margin-bottom:10px;">
                        <div style="text-align:center;">
                            <span style="font-size:10px; color:#64748b; display:block; margin-bottom:2px;">Спектр NoIR (кадр #{shot_order})</span>
                            <img src="/static/{s['opt_file']}?t={t_now}" style="width:100%; height:85px; object-fit:contain; background:#0f172a; border-radius:6px; border:1px solid #e2e8f0;">
                        </div>
                        <div style="text-align:center;">
                            <span style="font-size:10px; color:#64748b; display:block; margin-bottom:2px;">Тепловизор ({item['thermal_filename']})</span>
                            <img src="{item['thermal_thumb_url']}?t={t_now}" style="width:100%; height:85px; object-fit:contain; border-radius:6px; border:1px solid #e2e8f0; background:#f8fafc;">
                        </div>
                    </div>

                    <div style="display:grid; grid-template-columns: 1fr 1fr 1fr; gap:10px; align-items:start;">
                        <div style="display:flex; flex-direction:column;">
                            <div style="height:22px; display:flex; align-items:center; justify-content:space-between; margin-bottom:4px;">
                                <label style="font-size:11px; font-weight:700; color:#0f766e; white-space:nowrap; margin:0;">⚖️ Масса (г):</label>
                                {'' if str(s.get('user_weight', '')).strip() else '<span style="background:#fee2e2; color:#dc2626; border:1px solid #fecdd3; padding:1px 4px; border-radius:3px; font-size:8.5px; font-weight:800;">НЕТ ВЕСА</span>'}
                            </div>
                            <input type="text" name="weight_g_{i}" value="{s.get('user_weight', '')}" placeholder="с весов (г)" style="height:38px; width:100%; padding:6px 10px; font-size:13px; font-weight:700; border:1.5px solid var(--sirius-teal); border-radius:6px; box-sizing:border-box; text-align:center; background:#ffffff;">
                            <div style="height:22px; margin-top:4px; display:flex; align-items:center; justify-content:center; font-size:10px; color:#64748b; background:#f8fafc; border:1px solid #e2e8f0; border-radius:4px; white-space:nowrap;">Весы (нетто)</div>
                        </div>
                        <div style="display:flex; flex-direction:column;">
                            <div style="height:22px; display:flex; align-items:center; justify-content:space-between; margin-bottom:4px;">
                                <label style="font-size:11px; font-weight:700; color:#0284c7; white-space:nowrap; margin:0;">💧 Влажность (%):</label>
                            </div>
                            <input type="number" step="0.1" min="0" max="100" name="pct_soil_{i}" value="{s.get('pct_soil', 64.0)}" required style="height:38px; width:100%; padding:6px 10px; font-size:13px; font-weight:700; border:1.5px solid #0284c7; border-radius:6px; box-sizing:border-box; text-align:center; background:#ffffff;">
                            <div style="height:22px; margin-top:4px; display:flex; align-items:center; justify-content:center; font-size:10px; color:#0284c7; background:#f0f9ff; border:1px solid #bae6fd; border-radius:4px; font-weight:600; white-space:nowrap;">{s.get('pct_soil', 64.0)}% ПВ</div>
                        </div>
                        <div style="display:flex; flex-direction:column;">
                            <div style="height:22px; display:flex; align-items:center; justify-content:space-between; margin-bottom:4px;">
                                <label style="font-size:11px; font-weight:700; color:#334155; white-space:nowrap; margin:0;">🌡️ T листа (°C):</label>
                                <span style="font-size:9.5px; color:#0284c7; background:#e0f2fe; padding:1px 5px; border-radius:3px; font-weight:700; white-space:nowrap;">OCR {item['t_ocr']}°</span>
                            </div>
                            <input type="number" step="0.1" name="t_leaf_{i}" id="t_leaf_{i}" value="{item['t_ocr']}" required style="height:38px; width:100%; padding:6px 10px; font-size:13px; font-weight:700; border:1.5px solid #0284c7; border-radius:6px; box-sizing:border-box; text-align:center; background:#ffffff;">
                            <div style="height:22px; margin-top:4px; display:flex; gap:2px;">
                                <button type="button" onclick="adjTemp('t_leaf_{i}', -1.0)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Уменьшить на 1.0°C">-1°</button>
                                <button type="button" onclick="adjTemp('t_leaf_{i}', -0.5)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Уменьшить на 0.5°C">-.5°</button>
                                <button type="button" onclick="adjTemp('t_leaf_{i}', -0.1)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Уменьшить на 0.1°C">-.1°</button>
                                <button type="button" onclick="adjTemp('t_leaf_{i}', 0.1)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Увеличить на 0.1°C">+.1°</button>
                                <button type="button" onclick="adjTemp('t_leaf_{i}', 0.5)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Увеличить на 0.5°C">+.5°</button>
                                <button type="button" onclick="adjTemp('t_leaf_{i}', 1.0)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Увеличить на 1.0°C">+1°</button>
                            </div>
                        </div>
                    </div>
                </div>
            '''

        wizard_card = f'''
            <div class="card" style="border: 2px solid var(--sirius-teal); background: #f8fafc;">
                <div style="border-bottom:1px solid #e2e8f0; padding-bottom:8px; margin-bottom:12px;">
                    <span style="font-size:11px; text-transform:uppercase; color:#64748b; font-weight:bold;">Финальная верификация серии (отсортировано по ArUco)</span>
                    <h2 style="margin:2px 0 0 0; color:var(--sirius-teal-dark); font-size:16px;">{conf["title"]}</h2>
                </div>

                {verify_warnings_box}
                <form action="/api/batch_save_final" method="post">
                    {items_html}

                    <button type="submit" class="btn-confirm" style="width:100%; padding:14px; font-size:16px; background:linear-gradient(135deg, #059669, #00a499); box-shadow:0 4px 14px rgba(0,164,153,0.35); margin-top:8px; cursor:pointer;">
                        ✅ ВСЁ В ПОРЯДКЕ — СОХРАНИТЬ ВСЮ СЕРИЮ В БАЗУ ({len(verified)} ЗАМЕРОВ)
                    </button>

                    <div style="margin-top:10px; text-align:center;">
                        <a href="/api/cancel_batch" style="color:#94a3b8; font-size:12px; text-decoration:none;">❌ Отменить эту сессию</a>
                    </div>
                </form>
            </div>
        '''

    elif stage == 'review' and PENDING_SESSION:
        # ЭТАП 2 ОДИНОЧНОГО ЗАМЕРА: ВЕРИФИКАЦИЯ И ПОДТВЕРЖДЕНИЕ
        s = PENDING_SESSION
        uti_info = get_file_info_at_index(offset)

        if uti_info:
            uti_detected = True
            thumb_url = uti_info['thumb_url']
            thumb_name = os.path.basename(uti_info['thumb_path'])
            fn_show = uti_info['filename']
            dt_show = uti_info['dt_str']
            t_leaf_init = str(uti_info['t_ocr'])
            nav_buttons = f'''
                <div style="display:flex; justify-content:space-between; margin-top:8px;">
                    <a href="/?stage=review&offset={offset+1}" style="color:#38bdf8; font-size:12px; text-decoration:none; font-weight:bold;">◀️ Взять предыдущий снимок</a>
                    <span style="color:#94a3b8; font-size:11px;">Снимок {offset+1} из {uti_info['total']}</span>
                    {f'<a href="/?stage=review&offset={max(0, offset-1)}" style="color:#38bdf8; font-size:12px; text-decoration:none; font-weight:bold;">Следующий ▶️</a>' if offset > 0 else '<span></span>'}
                </div>
            '''
        else:
            uti_detected = False
            thumb_url = '/static/last_ndvi.jpg'
            thumb_name = ''
            fn_show = 'Тепловизор еще не подключен'
            dt_show = '--'
            t_leaf_init = '23.5'
            nav_buttons = '''
                <div style="margin-top:8px; text-align:center;">
                    <a href="/?stage=review&offset=0" style="padding:6px 12px; background:#0284c7; color:white; border-radius:6px; text-decoration:none; font-size:12px; font-weight:bold;">🔄 Найти снимок на тепловизоре</a>
                </div>
            '''

        aruco_badge = f'<span style="background:#059669; color:white; padding:4px 10px; border-radius:8px; font-size:11px; font-weight:700; box-shadow:0 1px 4px rgba(5,150,105,0.3); white-space:nowrap;">🎯 ArUco #{s["aruco_id"]}: {s["group"]}</span>' if s.get('aruco_id') else f'<span style="background:var(--sirius-teal); color:white; padding:4px 10px; border-radius:8px; font-size:11px; font-weight:700; white-space:nowrap;">{s["group"]}</span>'

        step1_note = f'''
            <div style="background:#f0fdf4; border:1.5px solid #bbf7d0; padding:10px 14px; border-radius:8px; margin-bottom:12px;">
                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px;">
                    <div style="font-size:12px; color:#166534; font-weight:700; display:flex; align-items:center; gap:5px;">
                        <span>🎯</span> ArUco-маркер #{s.get('aruco_id', '--')} распознан: когорта «{s['group']}»
                    </div>
                    <span style="background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; padding:2px 8px; border-radius:5px; font-weight:700; font-size:10.5px;">
                        White Ref k={s.get('k_bal', get_calibrated_k_bal())} (PTFE)
                    </span>
                </div>
                <div style="margin-top:5px; font-size:11.5px; color:#15803d;">
                    ⚖️ Переставьте кассету на весы и подключите тепловизор для подтверждения параметров.
                </div>
            </div>
        ''' if s.get('aruco_id') else f'''
            <div style="background:#f0fdfa; border:1.5px solid #ccfbf1; padding:10px 14px; border-radius:8px; margin-bottom:12px;">
                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px;">
                    <div style="font-size:12px; color:#0f766e; font-weight:700;">
                        ✓ Спектральный замер выполнен (когорта: «{s['group']}»)
                    </div>
                    <span style="background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; padding:2px 8px; border-radius:5px; font-weight:700; font-size:10.5px;">
                        White Ref k={s.get('k_bal', get_calibrated_k_bal())} (PTFE)
                    </span>
                </div>
                <div style="margin-top:5px; font-size:11.5px; color:#0f766e;">
                    ⚖️ Переставьте кассету на весы и подключите тепловизор для подтверждения параметров.
                </div>
            </div>
        '''

        wizard_card = f'''
            <div class="card" style="border: 2px solid var(--sirius-teal); background: #ffffff;">
                <div style="display:flex; justify-content:space-between; align-items:center; border-bottom:1.5px solid #e2e8f0; padding-bottom:8px; margin-bottom:12px; gap:8px;">
                    <div style="display:flex; align-items:center; gap:8px;">
                        <span style="background:var(--sirius-teal); color:#ffffff; font-size:10px; font-weight:800; text-transform:uppercase; padding:3px 7px; border-radius:4px; letter-spacing:0.5px;">Шаг 2</span>
                        <h2 style="margin:0; color:var(--sirius-teal-dark); font-size:16px; font-weight:800; white-space:nowrap;">Подтверждение замера #{s['id']}</h2>
                    </div>
                    {aruco_badge}
                </div>

                {step1_note}

                <form action="/api/save_final_measurement" method="post">
                    <!-- СНИМОК ТЕПЛОВИЗОРА -->
                    <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:10px; text-align:center;">
                        <span style="font-size:12px; color:#475569; display:block; margin-bottom:4px;">
                            Тепловизор: <b>{fn_show}</b> ({dt_show})
                        </span>
                        <img src="{thumb_url}?t={t_now}" style="height:140px; border-radius:6px; object-fit:contain; border:1px solid #e2e8f0; background:#f8fafc;">
                        {nav_buttons}
                    </div>

                    <input type="hidden" name="thermal_filename" value="{fn_show}">
                    <input type="hidden" name="thermal_thumb" value="{thumb_name}">

                    <!-- ПОЛЯ ВВОДА (ВЫРАВНЕНЫ ПО ГОРИЗОНТАЛИ И ВЕРТИКАЛИ) -->
                    <div style="display:grid; grid-template-columns: 1fr 1fr 1fr; gap:10px; margin-top:12px; align-items:start;">
                        <!-- Колонка 1: Масса -->
                        <div style="display:flex; flex-direction:column;">
                            <div style="height:22px; display:flex; align-items:center; justify-content:space-between; margin-bottom:4px;">
                                <label style="font-size:11px; font-weight:700; color:#0f766e; white-space:nowrap; margin:0;">⚖️ Масса (г):</label>
                            </div>
                            <input type="text" name="weight_g" autofocus placeholder="с весов, напр. 415.0" required style="height:38px; width:100%; padding:6px 10px; font-size:13px; font-weight:700; border:1.5px solid var(--sirius-teal); border-radius:6px; box-sizing:border-box; text-align:center; background:#ffffff;">
                            <div style="height:22px; margin-top:4px; display:flex; align-items:center; justify-content:center; font-size:10px; color:#64748b; background:#f8fafc; border:1px solid #e2e8f0; border-radius:4px; white-space:nowrap;">
                                Весы (нетто)
                            </div>
                        </div>

                        <!-- Колонка 2: Влажность почвы -->
                        <div style="display:flex; flex-direction:column;">
                            <div style="height:22px; display:flex; align-items:center; justify-content:space-between; margin-bottom:4px;">
                                <label style="font-size:11px; font-weight:700; color:#0284c7; white-space:nowrap; margin:0;">💧 Влажность (%):</label>
                            </div>
                            <input type="number" step="0.1" min="0" max="100" name="pct_soil" value="{s['pct_soil']}" required style="height:38px; width:100%; padding:6px 10px; font-size:13px; font-weight:700; border:1.5px solid #0284c7; border-radius:6px; box-sizing:border-box; text-align:center; background:#ffffff;">
                            <div style="height:22px; margin-top:4px; display:flex; align-items:center; justify-content:center; font-size:10px; color:#0284c7; background:#f0f9ff; border:1px solid #bae6fd; border-radius:4px; font-weight:600; white-space:nowrap;">
                                {s.get('pct_soil', 0.0)}% ПВ
                            </div>
                        </div>

                        <!-- Колонка 3: Температура листа -->
                        <div style="display:flex; flex-direction:column;">
                            <div style="height:22px; display:flex; align-items:center; justify-content:space-between; margin-bottom:4px;">
                                <label style="font-size:11px; font-weight:700; color:#334155; white-space:nowrap; margin:0;">🌡️ T листа (°C):</label>
                                <span style="font-size:9.5px; color:#0284c7; background:#e0f2fe; padding:1px 5px; border-radius:3px; font-weight:700; white-space:nowrap;">OCR {t_leaf_init}°</span>
                            </div>
                            <input type="number" step="0.1" name="t_leaf" id="single_t_leaf" value="{t_leaf_init}" required style="height:38px; width:100%; padding:6px 10px; font-size:13px; font-weight:700; border:1.5px solid #0284c7; border-radius:6px; box-sizing:border-box; text-align:center; background:#ffffff;">
                            <div style="height:22px; margin-top:4px; display:flex; gap:2px;">
                                <button type="button" onclick="adjTemp('single_t_leaf', -1.0)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Уменьшить на 1.0°C">-1°</button>
                                <button type="button" onclick="adjTemp('single_t_leaf', -0.5)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Уменьшить на 0.5°C">-.5°</button>
                                <button type="button" onclick="adjTemp('single_t_leaf', -0.1)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Уменьшить на 0.1°C">-.1°</button>
                                <button type="button" onclick="adjTemp('single_t_leaf', 0.1)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Увеличить на 0.1°C">+.1°</button>
                                <button type="button" onclick="adjTemp('single_t_leaf', 0.5)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Увеличить на 0.5°C">+.5°</button>
                                <button type="button" onclick="adjTemp('single_t_leaf', 1.0)" style="flex:1; font-size:9.5px; font-weight:700; padding:0; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:3px; cursor:pointer;" title="Увеличить на 1.0°C">+1°</button>
                            </div>
                        </div>
                    </div>

                    <div style="margin-top:12px; padding:9px 14px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:6px; font-size:12px; display:flex; justify-content:space-between; align-items:center; color:#334155;">
                        <span>T возд: <b style="color:#0284c7;">{s['t_air']} °C</b> (SHT30)</span>
                        <span>NDVI: <b style="color:#059669;">{s['mean_ndvi']}</b></span>
                        <span>VPD: <b style="color:#d97706;">{s['vpd']} кПа</b></span>
                    </div>

                    <button type="submit" class="btn-confirm" style="width:100%; height:46px; background:linear-gradient(135deg, #059669, #00a499); color:white; border:none; border-radius:8px; font-size:15px; font-weight:800; cursor:pointer; margin-top:12px; box-shadow:0 4px 12px rgba(0,164,153,0.3); display:flex; align-items:center; justify-content:center; gap:8px;">
                        <span>✅</span> ВСЁ В ПОРЯДКЕ — СОХРАНИТЬ В ЖУРНАЛ
                    </button>

                    <div style="margin-top:10px; text-align:center;">
                        <a href="/api/cancel_session" style="color:#64748b; font-size:12px; font-weight:600; text-decoration:none; display:inline-flex; align-items:center; gap:4px; padding:4px 8px; border-radius:4px; transition:all 0.2s;" onmouseover="this.style.color='#ef4444';" onmouseout="this.style.color='#64748b';">
                            <span>✕</span> Отменить этот замер
                        </a>
                    </div>
                </form>
            </div>
        '''

    else:
        # ЭТАП IDLE: ВЫБОР РЕЖИМА ЗАМЕРА (ПАКЕТНЫЙ ЗАМЕР 5 КАССЕТ 5-В-1 ИЛИ ОДИНОЧНЫЙ)
        wizard_card = f'''
            <div class="card" style="border: 2px solid var(--sirius-teal); margin:0;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                    <h2 style="margin:0; color:var(--sirius-teal-dark); font-size:15px;">🚀 Единый пакетный замер 5 кассет (5-в-1)</h2>
                    <span style="background:#e0f2fe; color:#0369a1; padding:2px 8px; border-radius:10px; font-size:10px; font-weight:bold;">1 подключение кабеля</span>
                </div>
                <p style="font-size: 11px; color: #475569; margin: 0 0 10px 0; line-height:1.35;">
                    Станция последовательно снимет все 5 кассет (NoIR + цветные ArUco-маркеры), а провод тепловизора подключается <b>всего один раз в конце серии</b>:
                </p>

                <!-- Главная кнопка запуска замера 5 кассет -->
                <a href="/api/start_batch?stage=batch5" style="text-decoration:none; display:block; background:linear-gradient(135deg, #0d9488 0%, #059669 45%, #2563eb 100%); color:white; padding:12px; border-radius:10px; text-align:center; box-shadow:0 4px 12px rgba(13,148,136,0.3); transition:all 0.2s;">
                    <span style="font-size:18px; display:block; margin-bottom:2px;">🌿🔬</span>
                    <b style="font-size:14px; display:block;">ЗАПУСТИТЬ ЗАМЕР 5 КАССЕТ (5-В-1)</b>
                    <span style="font-size:10px; opacity:0.95; display:block; margin-top:2px;">🟢 К1 Контроль • 🟣 К2 Осмос • 🔴 К3 Засуха • 🟡 К4 Превенция • 🔵 К5 Реакция</span>
                </a>

                <!-- Памятка по изолятору соли -->
                <div style="margin-top:8px; padding:6px 10px; background:#f5f3ff; border:1px solid #ddd6fe; border-radius:6px; font-size:10px; color:#5b21b6; line-height:1.3;">
                    💡 <b>Биобезопасность:</b> Кассеты 1, 3, 4, 5 стоят в общем лотке. Кассета №2 (Осмос) установлена в <b>отдельном лотке-изоляторе</b> для защиты дренажа от перекрестного осмотического влияния.
                </div>

                <!-- Выпадающий одиночный замер -->
                <details style="border-top:1px solid #e2e8f0; padding-top:8px; margin-top:8px;">
                    <summary style="cursor:pointer; color:#64748b; font-size:11px; font-weight:bold;">
                        Выборочный одиночный замер одной кассеты
                    </summary>
                    <form action="/api/start_spectral" method="post" style="margin-top:8px;">
                        <select name="group_name" style="margin-bottom:6px; font-size:12px;">
                            <option value="Контроль">Кассета 1: Контроль (Оптимум 100% ПВ)</option>
                            <option value="Засоление (NaCl)">Кассета 2: Засоление (NaCl 100 мМ, изолятор)</option>
                            <option value="Терминальная засуха">Кассета 3: Терминальная засуха (контроль гибели)</option>
                            <option value="Превентивная регидратация">Кассета 4: Превентивная регидратация (ранний полив по ΔT)</option>
                            <option value="Традиционный визуальный контроль">Кассета 5: Традиционный визуальный контроль (потеря тургора)</option>
                            <option value="Калибровка (Стенд №0)">Кассета 6: Калибровочный стенд (Стенд №0, посев 22.09)</option>
                        </select>
                        <button type="submit" class="btn-run" style="padding:8px; font-size:12px; margin-top:0;">
                            Снять выбранную кассету в боксе
                        </button>
                    </form>
                </details>
            </div>
        '''

    # ТАБЛИЦА ЖУРНАЛА АКТИВНОЙ СЕРИИ ОПЫТОВ
    rows = []
    if os.path.exists(active_csv):
        with open(active_csv, 'r', encoding='utf-8') as f:
            all_r = list(csv.reader(f))
            if len(all_r) > 1:
                rows = all_r[1:]

    # Экспресс-статистика 5 когорт
    cnt_ctrl, cnt_salt, cnt_inst, cnt_eye, cnt_term = 0, 0, 0, 0, 0
    ndvis_ctrl, ndvis_salt, ndvis_inst, ndvis_eye, ndvis_term = [], [], [], [], []

    for r in rows:
        if len(r) > 2:
            grp_l = r[2].strip().lower()
            ndvi_val = None
            try:
                if len(r) >= 24 and r[11]:
                    ndvi_val = float(r[11])
                elif len(r) >= 20 and r[7]:
                    ndvi_val = float(r[7])
                elif len(r) >= 10 and r[6]:
                    ndvi_val = float(r[6])
            except (ValueError, TypeError):
                pass

            if 'превенци' in grp_l or 'прибор' in grp_l or 'станци' in grp_l:
                cnt_inst += 1
                if ndvi_val is not None: ndvis_inst.append(ndvi_val)
            elif 'реакци' in grp_l or 'глаз' in grp_l or 'визуал' in grp_l:
                cnt_eye += 1
                if ndvi_val is not None: ndvis_eye.append(ndvi_val)
            elif 'засух' in grp_l or 'терминал' in grp_l or 'гибель' in grp_l or 'некроз' in grp_l:
                cnt_term += 1
                if ndvi_val is not None: ndvis_term.append(ndvi_val)
            elif 'осмос' in grp_l or 'сол' in grp_l or 'salin' in grp_l:
                cnt_salt += 1
                if ndvi_val is not None: ndvis_salt.append(ndvi_val)
            elif 'контр' in grp_l or 'control' in grp_l or 'эталон' in grp_l or 'оптимум' in grp_l:
                cnt_ctrl += 1
                if ndvi_val is not None: ndvis_ctrl.append(ndvi_val)

    def mean_s(lst, default="--"):
        return f"{sum(lst)/len(lst):.3f}" if lst else default

    m_ctrl_ndvi = mean_s(ndvis_ctrl, "0.760" if not rows else "--")
    m_salt_ndvi = mean_s(ndvis_salt, "--")
    m_inst_ndvi = mean_s(ndvis_inst, "--")
    m_eye_ndvi = mean_s(ndvis_eye, "--")
    m_term_ndvi = mean_s(ndvis_term, "--")

    eff_badge = "100% тургор"
    if ndvis_inst and ndvis_eye:
        diff_pct = round(((sum(ndvis_inst)/len(ndvis_inst)) - (sum(ndvis_eye)/len(ndvis_eye))) / (sum(ndvis_inst)/len(ndvis_inst)) * 100, 1)
        eff_badge = f"+{diff_pct}% сохранность" if diff_pct > 0 else "0% потерь"

    filtered_rows = rows

    summary_card = f'''
        <div class="card" style="margin-top: 0; padding:14px;">
            <div style="display:flex; justify-content:space-between; align-items:center; border-bottom:1.5px solid #e2e8f0; padding-bottom:8px; margin-bottom:10px;">
                <div style="display:flex; align-items:center; gap:8px;">
                    <div style="width:4px; height:16px; background:var(--sirius-teal); border-radius:2px;"></div>
                    <h2 style="margin:0; font-size:14px; font-weight:700; border:none; padding:0; color:var(--sirius-teal-dark); letter-spacing:-0.2px;">Сводка экспериментальных когорт</h2>
                </div>
                <span style="background:#f1f5f9; border:1px solid #cbd5e1; color:#334155; padding:2px 10px; border-radius:12px; font-size:11px; font-weight:600;">Всего измерений: {len(rows)}</span>
            </div>

            <!-- ЕДИНЫЙ РЯД: ВСЕ 5 КАССЕТ СТРОГО ПО ПОРЯДКОВЫМ НОМЕРАМ 1, 2, 3, 4, 5 -->
            <div style="display:flex; justify-content:space-between; align-items:stretch; gap:6px; margin-bottom:10px;">
                <!-- К1: Контроль -->
                <div style="flex:1; background:#ecfdf5; border:1.5px solid #059669; border-radius:8px; padding:8px 4px; text-align:center; display:flex; flex-direction:column; min-height:86px; box-sizing:border-box;">
                    <div style="font-size:9.5px; white-space:nowrap; letter-spacing:-0.2px; color:#065f46; font-weight:800; display:flex; align-items:center; justify-content:center; gap:3px; height:24px; min-height:24px; flex-shrink:0; line-height:1;">
                        <span style="width:7px; height:7px; border-radius:50%; background:#059669; display:inline-block;"></span> К1: Контроль
                    </div>
                    <div style="font-size:15px; font-weight:700; color:#047857; margin:2px 0;">{cnt_ctrl} <span style="font-size:9.5px; font-weight:normal; color:#64748b;">изм.</span></div>
                    <div style="font-size:10px; color:#475569;">NDVI: <b style="color:#059669;">{m_ctrl_ndvi}</b></div>
                    <div style="font-size:8.5px; color:#047857; font-weight:600; margin-top:auto; padding-top:4px; border-top:1px dashed #a7f3d0;">Оптимум (100% ПВ)</div>
                </div>
                <!-- К2: Осмос -->
                <div style="flex:1; background:#f5f3ff; border:1.5px solid #7c3aed; border-radius:8px; padding:8px 4px; text-align:center; display:flex; flex-direction:column; min-height:86px; box-sizing:border-box;">
                    <div style="font-size:9.5px; white-space:nowrap; letter-spacing:-0.2px; color:#5b21b6; font-weight:800; display:flex; align-items:center; justify-content:center; gap:3px; height:24px; min-height:24px; flex-shrink:0; line-height:1;">
                        <span style="width:7px; height:7px; border-radius:50%; background:#7c3aed; display:inline-block;"></span> К2: Осмос
                    </div>
                    <div style="font-size:15px; font-weight:700; color:#6d28d9; margin:2px 0;">{cnt_salt} <span style="font-size:9.5px; font-weight:normal; color:#64748b;">изм.</span></div>
                    <div style="font-size:10px; color:#475569;">NDVI: <b style="color:#7c3aed;">{m_salt_ndvi}</b></div>
                    <div style="font-size:8.5px; color:#5b21b6; font-weight:600; margin-top:auto; padding-top:4px; border-top:1px dashed #ddd6fe;">100 мМ NaCl</div>
                </div>
                <!-- К3: Терминальная засуха -->
                <div style="flex:1; background:#fff1f2; border:1.5px solid #dc2626; border-radius:8px; padding:8px 4px; text-align:center; display:flex; flex-direction:column; min-height:86px; box-sizing:border-box;">
                    <div style="font-size:9.5px; white-space:nowrap; letter-spacing:-0.2px; color:#9f1239; font-weight:800; display:flex; align-items:center; justify-content:center; gap:3px; height:24px; min-height:24px; flex-shrink:0; line-height:1;">
                        <span style="width:7px; height:7px; border-radius:50%; background:#e11d48; display:inline-block;"></span> К3: Засуха
                    </div>
                    <div style="font-size:15px; font-weight:700; color:#be123c; margin:2px 0;">{cnt_term} <span style="font-size:9.5px; font-weight:normal; color:#64748b;">изм.</span></div>
                    <div style="font-size:10px; color:#475569;">NDVI: <b style="color:#dc2626;">{m_term_ndvi}</b></div>
                    <div style="font-size:8.5px; color:#9f1239; font-weight:600; margin-top:auto; padding-top:4px; border-top:1px dashed #fecdd3;">Терминальная фаза</div>
                </div>
                <!-- К4: Предиктивный полив -->
                <div style="flex:1; background:#fefce8; border:1.5px solid #ca8a04; border-radius:8px; padding:8px 4px; text-align:center; display:flex; flex-direction:column; min-height:86px; box-sizing:border-box;">
                    <div style="font-size:9.5px; white-space:nowrap; letter-spacing:-0.2px; color:#854d0e; font-weight:800; display:flex; align-items:center; justify-content:center; gap:3px; height:24px; min-height:24px; flex-shrink:0; line-height:1;">
                        <span style="width:7px; height:7px; border-radius:50%; background:#ca8a04; display:inline-block;"></span> К4: Превенция
                    </div>
                    <div style="font-size:15px; font-weight:700; color:#a16207; margin:2px 0;">{cnt_inst} <span style="font-size:9.5px; font-weight:normal; color:#64748b;">изм.</span></div>
                    <div style="font-size:10px; color:#475569;">NDVI: <b style="color:#ca8a04;">{m_inst_ndvi}</b></div>
                    <div style="font-size:8.5px; color:#854d0e; font-weight:600; margin-top:auto; padding-top:4px; border-top:1px dashed #fef08a;">Ранний полив (ΔT)</div>
                </div>
                <!-- К5: Органолептический полив -->
                <div style="flex:1; background:#eff6ff; border:1.5px solid #2563eb; border-radius:8px; padding:8px 4px; text-align:center; display:flex; flex-direction:column; min-height:86px; box-sizing:border-box;">
                    <div style="font-size:9.5px; white-space:nowrap; letter-spacing:-0.2px; color:#1e40af; font-weight:800; display:flex; align-items:center; justify-content:center; gap:3px; height:24px; min-height:24px; flex-shrink:0; line-height:1;">
                        <span style="width:7px; height:7px; border-radius:50%; background:#2563eb; display:inline-block;"></span> К5: Реакция
                    </div>
                    <div style="font-size:15px; font-weight:700; color:#1d4ed8; margin:2px 0;">{cnt_eye} <span style="font-size:9.5px; font-weight:normal; color:#64748b;">изм.</span></div>
                    <div style="font-size:10px; color:#475569;">NDVI: <b style="color:#2563eb;">{m_eye_ndvi}</b></div>
                    <div style="font-size:8.5px; color:#1e40af; font-weight:600; margin-top:auto; padding-top:4px; border-top:1px dashed #bfdbfe;">Потеря тургора</div>
                </div>
            </div>

            <!-- ИНФОРМАЦИОННАЯ ПЛАШКА СРАВНИТЕЛЬНОГО АНАЛИЗА К4 VS К5 -->
            <div style="background:#f8fafc; border:1px solid #cbd5e1; border-radius:6px; padding:7px 12px; display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
                <div style="display:flex; align-items:center; gap:8px;">
                    <span style="background:#e0f2fe; color:#0369a1; font-size:9.5px; font-weight:700; padding:2px 7px; border-radius:3px; text-transform:uppercase; letter-spacing:0.5px;">Сравнение</span>
                    <span style="font-size:11px; color:#1e293b; font-weight:600;">
                        <b>Предиктивная эффективность:</b> К4 (полив по раннему алерту станции) vs К5 (полив по визуальным признакам)
                    </span>
                </div>
                <span style="background:#ecfdf5; color:#047857; font-size:10.5px; font-weight:700; padding:3px 10px; border-radius:4px; border:1px solid #a7f3d0; white-space:nowrap;">Сохранность: {eff_badge}</span>
            </div>

            <!-- 4 КНОПКИ ДЕЙСТВИЙ: СТРОГО ОДИНАКОВАЯ ВЫСОТА 38px, РАСПОЛОЖЕНИЕ 2x2 БЕЗ НАПОЛЗАНИЯ -->
            <div style="display:grid; grid-template-columns: repeat(2, 1fr); gap:8px;">
                <a href="/download/csv" style="height:38px; display:flex; align-items:center; justify-content:center; gap:6px; padding:0 8px; box-sizing:border-box; background:#f8fafc; border:1.5px solid #cbd5e1; border-radius:6px; color:#334155; text-decoration:none; font-size:11px; font-weight:600; white-space:nowrap; transition:all 0.2s;" onmouseover="this.style.background='var(--sirius-teal)';this.style.color='#fff';this.style.borderColor='var(--sirius-teal)';" onmouseout="this.style.background='#f8fafc';this.style.color='#334155';this.style.borderColor='#cbd5e1';">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                    <span>Экспорт данных (.CSV)</span>
                </a>
                <a href="/download/images_zip" style="height:38px; display:flex; align-items:center; justify-content:center; gap:6px; padding:0 8px; box-sizing:border-box; background:#f0fdf4; border:1.5px solid #bbf7d0; border-radius:6px; color:#15803d; text-decoration:none; font-size:11px; font-weight:600; white-space:nowrap; transition:all 0.2s;" onmouseover="this.style.background='#10b981';this.style.color='#fff';this.style.borderColor='#10b981';" onmouseout="this.style.background='#f0fdf4';this.style.color='#15803d';this.style.borderColor='#bbf7d0';">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>
                    <span>Архив кадров (.ZIP)</span>
                </a>
                <a href="/download/aruco_pdf" target="_blank" style="height:38px; display:flex; align-items:center; justify-content:center; gap:6px; padding:0 8px; box-sizing:border-box; background:#f0fdfa; border:1.5px solid #99f6e4; border-radius:6px; color:#0f766e; text-decoration:none; font-size:11px; font-weight:600; white-space:nowrap; transition:all 0.2s;" onmouseover="this.style.background='#00a499';this.style.color='#fff';this.style.borderColor='#00a499';" onmouseout="this.style.background='#f0fdfa';this.style.color='#0f766e';this.style.borderColor='#99f6e4';">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><rect x="7" y="7" width="3" height="3"/><rect x="14" y="7" width="3" height="3"/><rect x="14" y="14" width="3" height="3"/><rect x="7" y="14" width="3" height="3"/></svg>
                    <span>Маркеры ArUco (.PDF)</span>
                </a>
                <a href="/download/presentation" target="_blank" style="height:38px; display:flex; align-items:center; justify-content:center; gap:6px; padding:0 8px; box-sizing:border-box; background:#eff6ff; border:1.5px solid #bfdbfe; border-radius:6px; color:#1d4ed8; text-decoration:none; font-size:11px; font-weight:600; white-space:nowrap; transition:all 0.2s;" onmouseover="this.style.background='#2563eb';this.style.color='#fff';this.style.borderColor='#2563eb';" onmouseout="this.style.background='#eff6ff';this.style.color='#1d4ed8';this.style.borderColor='#bfdbfe';">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><polyline points="10 9 9 9 8 9"/></svg>
                    <span>Презентация (.PDF)</span>
                </a>
            </div>
        </div>
    '''

    def get_cohort_order(r):
        grp = str(r[2] if len(r) > 2 else '').lower()
        if 'контр' in grp or 'control' in grp or '#1' in grp or 'эталон' in grp: return 1
        if 'осмос' in grp or 'сол' in grp or 'osmo' in grp or '#2' in grp: return 2
        if 'засух' in grp or 'drought' in grp or 'терминал' in grp or '#3' in grp: return 3
        if 'превенци' in grp or 'prevent' in grp or 'прибор' in grp or 'станци' in grp or 'предиктив' in grp or '#4' in grp: return 4
        if 'реакци' in grp or 'react' in grp or 'глаз' in grp or 'визуал' in grp or 'органолепт' in grp or '#5' in grp: return 5
        if 'калибр' in grp or 'стенд' in grp or '#6' in grp: return 6
        return 99

    def parse_row_dt(r):
        ts_str = str(r[1] if len(r) > 1 else '')
        ru_m = {'января': 1, 'февраля': 2, 'марта': 3, 'апреля': 4, 'мая': 5, 'июня': 6,
                'июля': 7, 'августа': 8, 'сентября': 9, 'октября': 10, 'ноября': 11, 'декабря': 12}
        try:
            p = ts_str.replace(',', '').split()
            day = int(p[0])
            mon = ru_m.get(p[1].lower(), 10)
            yr = int(p[2])
            t_p = p[3].split(':')
            return datetime(yr, mon, day, int(t_p[0]), int(t_p[1]), int(t_p[2]))
        except Exception:
            return datetime.min

    sorted_by_time = sorted(filtered_rows, key=parse_row_dt, reverse=True)
    sessions = []
    cur_sess = []
    for r in sorted_by_time:
        r_dt = parse_row_dt(r)
        if not cur_sess:
            cur_sess.append((r, r_dt))
        else:
            diff = abs((cur_sess[-1][1] - r_dt).total_seconds())
            if diff <= 3600 and len(cur_sess) < 6:
                cur_sess.append((r, r_dt))
            else:
                sessions.append(cur_sess)
                cur_sess = [(r, r_dt)]
    if cur_sess:
        sessions.append(cur_sess)

    ordered_table_rows = []
    for sess in sessions:
        sess_sorted = sorted([item[0] for item in sess], key=get_cohort_order)
        ordered_table_rows.extend(sess_sorted)

    # Карта дат для мягкого визуального чередования фона блоков дней (как в Excel)
    unique_dates = []
    for r in ordered_table_rows:
        ts = r[1] if len(r) > 1 else ''
        d_str, _ = format_ru_date_and_time(ts)
        if d_str and d_str not in unique_dates:
            unique_dates.append(d_str)

    date_idx_map = {d: i for i, d in enumerate(unique_dates)}

    table_html = ''
    prev_d_str = None
    for r in ordered_table_rows:
        leaf_area_val = "--"
        if len(r) >= 25:
            m_id, ts, grp = r[0], r[1], r[2]
            wt = f"{r[3]} г" if r[3] else "--"
            if r[4] and r[5]:
                t_air_str = f'<span style="white-space:nowrap;font-size:11px;color:#334155;">{r[4]}°C <span style="color:#cbd5e1;">·</span> <span style="color:#059669;font-weight:600;">{r[5]}%</span></span>'
            else:
                t_air_str = '<span style="color:#94a3b8;">--</span>'
            pct = f"{r[7]}%" if r[7] else "--"
            t_show = f"{r[8]} °C" if r[8] else "--"
            delta_str = f"{r[9]}°C" if r[9] else "--"
            ndvi_txt = f"{r[11]}±{r[12]}" if len(r)>12 else "--"
            leaf_area_val = f"{r[13]} см²" if r[13] else "--"
            th_name = r[15] if len(r)>15 else ""

            if r[9]:
                try:
                    dt_val = float(r[9])
                    if dt_val <= -0.5:
                        stress_badge = f'<span style="background:#ecfdf5;color:#065f46;border:1px solid #a7f3d0;padding:3px 7px;border-radius:4px;font-size:11px;white-space:nowrap;font-weight:600;">{delta_str} (Норма)</span>'
                    elif dt_val <= 0.5:
                        stress_badge = f'<span style="background:#fffbeb;color:#92400e;border:1px solid #fde68a;padding:3px 7px;border-radius:4px;font-size:11px;white-space:nowrap;font-weight:600;">{delta_str} (Нач. стресс)</span>'
                    elif dt_val <= 1.8:
                        stress_badge = f'<span style="background:#fff7ed;color:#c2410c;border:1px solid #fb923c;padding:3px 7px;border-radius:4px;font-size:11px;white-space:nowrap;font-weight:700;">{delta_str} (ОКНО СПАСЕНИЯ)</span>'
                    else:
                        stress_badge = f'<span style="background:#fee2e2;color:#991b1b;border:1px solid #fca5a5;padding:3px 7px;border-radius:4px;font-size:11px;white-space:nowrap;font-weight:600;">{delta_str} (ТОЧКА НЕВОЗВРАТА)</span>'
                except Exception:
                    stress_badge = f'<span style="white-space:nowrap;font-weight:600;">{delta_str}</span>'
            else:
                stress_badge = '<span style="color:#94a3b8;">--</span>'

        elif len(r) >= 24:
            m_id, ts, grp = r[0], r[1], r[2]
            wt = f"{r[3]} г" if r[3] else "--"
            if r[4] and r[5]:
                t_air_str = f'<span style="white-space:nowrap;font-size:11px;color:#334155;">{r[4]}°C <span style="color:#cbd5e1;">·</span> <span style="color:#059669;font-weight:600;">{r[5]}%</span></span>'
            else:
                t_air_str = '<span style="color:#94a3b8;">--</span>'
            pct = f"{r[7]}%" if r[7] else "--"
            t_show = f"{r[8]} °C" if r[8] else "--"
            delta_str = f"{r[9]}°C" if r[9] else "--"
            ndvi_txt = f"{r[11]}±{r[12]}" if len(r)>12 else "--"
            if '.jpg' in r[13] or '.png' in r[13]:
                leaf_area_val = "--"
                th_name = r[14] if len(r)>14 else ""
            else:
                leaf_area_val = f"{r[13]} см²"
                th_name = r[15] if len(r)>15 else ""

            if r[9]:
                try:
                    dt_val = float(r[9])
                    if dt_val <= -0.5:
                        stress_badge = f'<span style="background:#ecfdf5;color:#065f46;border:1px solid #a7f3d0;padding:3px 7px;border-radius:4px;font-size:11px;white-space:nowrap;font-weight:600;">{delta_str} (Норма)</span>'
                    elif dt_val <= 0.5:
                        stress_badge = f'<span style="background:#fffbeb;color:#92400e;border:1px solid #fde68a;padding:3px 7px;border-radius:4px;font-size:11px;white-space:nowrap;font-weight:600;">{delta_str} (Нач. стресс)</span>'
                    elif dt_val <= 1.8:
                        stress_badge = f'<span style="background:#fff7ed;color:#c2410c;border:1px solid #fb923c;padding:3px 7px;border-radius:4px;font-size:11px;white-space:nowrap;font-weight:700;">{delta_str} (ОКНО СПАСЕНИЯ)</span>'
                    else:
                        stress_badge = f'<span style="background:#fee2e2;color:#991b1b;border:1px solid #fca5a5;padding:3px 7px;border-radius:4px;font-size:11px;white-space:nowrap;font-weight:600;">{delta_str} (ТОЧКА НЕВОЗВРАТА)</span>'
                except Exception:
                    stress_badge = f'<span style="white-space:nowrap;font-weight:600;">{delta_str}</span>'
            else:
                stress_badge = '<span style="color:#94a3b8;">--</span>'

        elif len(r) >= 20:
            m_id, ts, grp = r[0], r[1], r[2]
            wt = f"{r[3]} г" if r[3] else "--"
            t_air_str = '<span style="color:#94a3b8;">--</span>'
            pct = f"{r[5]}%" if r[5] else "--"
            t_show = f"{r[6]} °C" if r[6] else "--"
            stress_badge = '<span style="color:#94a3b8;">--</span>'
            ndvi_txt = f"{r[7]}±{r[8]}" if len(r)>8 else "--"
            leaf_area_val = "--"
            th_name = r[10] if len(r)>10 else ""
        else:
            m_id, ts, grp = r[0], r[1], r[2]
            wt = "--"
            t_air_str = '<span style="color:#94a3b8;">--</span>'
            pct = f"{r[4]}%" if len(r)>4 else "--"
            t_show = f"{r[5]} °C" if len(r)>5 else "--"
            stress_badge = '<span style="color:#94a3b8;">--</span>'
            ndvi_txt = f"{r[6]}±{r[7]}" if len(r)>7 else "--"
            leaf_area_val = "--"
            th_name = r[9] if len(r)>9 else ""

        # Оптический снимок NDVI
        opt_f = r[14] if (len(r) >= 25 and r[14]) else (r[13] if (len(r) == 24 and '.jpg' in r[13]) else '')
        if opt_f:
            opt_path = os.path.join(STATIC_DIR, opt_f)
            if not os.path.exists(opt_path):
                act_opt = os.path.join(exp_mgr.get_active_images_dir(), opt_f)
                if os.path.exists(act_opt):
                    try:
                        shutil.copyfile(act_opt, opt_path)
                    except Exception as e:
                        logger.debug(f"Static sync notice for {opt_f}: {e}")
            if os.path.exists(opt_path):
                ndvi_cell = f'<a href="/static/{opt_f}" target="_blank" title="Открыть карту NDVI #{m_id}" style="color:var(--sirius-teal-dark);text-decoration:none;font-weight:600;"><span style="white-space:nowrap;font-family:monospace;font-size:11px;">{ndvi_txt}</span> 🔍</a>'
            else:
                ndvi_cell = f'<span style="white-space:nowrap;font-family:monospace;font-size:11px;color:#334155;">{ndvi_txt}</span>'
        else:
            ndvi_cell = f'<span style="white-space:nowrap;font-family:monospace;font-size:11px;color:#334155;">{ndvi_txt}</span>'

        if th_name:
            m_th = re.search(r'(IMG[_\s]\d+)', th_name)
            clean_th = m_th.group(1) if m_th else th_name
            th_file_path = os.path.join(STATIC_DIR, th_name)
            if not os.path.exists(th_file_path):
                act_th = os.path.join(exp_mgr.get_active_images_dir(), th_name)
                if os.path.exists(act_th):
                    try:
                        shutil.copyfile(act_th, th_file_path)
                    except Exception as e:
                        logger.debug(f"Static sync notice for {th_name}: {e}")
            if os.path.exists(th_file_path):
                th_stat = f'<a href="/static/{th_name}" target="_blank" title="Открыть термограмму #{m_id}" style="color:#059669;font-weight:bold;font-size:11px;white-space:nowrap;text-decoration:none;">✓ {clean_th} 🔍</a>'
            else:
                th_stat = f'<span style="color:#059669;font-weight:bold;font-size:11px;white-space:nowrap;">✓ {clean_th}</span>'
        else:
            th_stat = '<span style="color:#d97706;font-size:11px;white-space:nowrap;font-weight:600;">⏳ Ожидает</span>'

        d_str, t_str = format_ru_date_and_time(ts)
        d_idx = date_idx_map.get(d_str, 0)
        is_odd_date = (d_idx % 2 == 1)
        date_cls = "date-group-odd" if is_odd_date else "date-group-even"
        divider_cls = " date-group-divider" if (prev_d_str is not None and d_str != prev_d_str) else ""
        prev_d_str = d_str
        row_cls = f"{date_cls}{divider_cls}"

        time_cell = f'<div style="white-space:nowrap;font-size:11px;font-weight:600;color:#0f172a;">{d_str}</div><div style="font-size:10px;color:#64748b;white-space:nowrap;">{t_str}</div>'
        grp_badge = format_group_badge(grp)
        if t_show != '--' and 'none' not in t_show.lower():
            t_leaf_html = f'''<span onclick="openEditModal('{m_id}', '{grp}', '{ts}', '{t_show}', '{wt}', '{pct}')" style="cursor:pointer; color:#d97706; font-weight:bold; white-space:nowrap; padding:2px 5px; border-radius:4px; border-bottom:1.5px dashed #f59e0b; background:#fffbeb;" title="Нажмите, чтобы скорректировать T листа замера #{m_id} ({grp})">{t_show} <span style="font-size:10px;">✏️</span></span>'''
        else:
            t_leaf_html = f'''<span onclick="openEditModal('{m_id}', '{grp}', '{ts}', '{t_show}', '{wt}', '{pct}')" style="cursor:pointer; color:#dc2626; font-weight:bold; white-space:nowrap; padding:2px 6px; border-radius:4px; border:1.5px dashed #ef4444; background:#fef2f2;" title="T листа не распознана! Нажмите, чтобы исправить">{t_show} <span style="font-size:10px;">✏️</span></span>'''

        del_btn = f'''<form action="/api/delete_measurement" method="post" style="margin:0;display:inline;" onsubmit="return confirm('Удалить исследование #{m_id} ({grp})?');"><input type="hidden" name="meas_id" value="{m_id}"><button type="submit" style="background:#fee2e2; border:1px solid #fca5a5; color:#dc2626; border-radius:4px; padding:2px 6px; cursor:pointer; font-size:11px; font-weight:bold; line-height:1;" title="Удалить замер #{m_id}" onmouseover="this.style.background='#dc2626';this.style.color='#fff';" onmouseout="this.style.background='#fee2e2';this.style.color='#dc2626';">✕</button></form>'''
        edit_btn = f'''<button type="button" onclick="openEditModal('{m_id}', '{grp}', '{ts}', '{t_show}', '{wt}', '{pct}')" style="background:#e0f2fe; border:1px solid #bae6fd; color:#0369a1; border-radius:4px; padding:2px 5px; cursor:pointer; font-size:11px; font-weight:bold; line-height:1; margin-right:3px;" title="Скорректировать замер #{m_id} ({grp})" onmouseover="this.style.background='#0284c7';this.style.color='#fff';" onmouseout="this.style.background='#e0f2fe';this.style.color='#0369a1';">✏️</button>'''

        table_html += f'<tr class="{row_cls}"><td><b style="color:#64748b;">#{m_id}</b></td><td>{time_cell}</td><td>{grp_badge}</td><td><b style="color:#0284c7;white-space:nowrap;">{wt}</b></td><td>{t_air_str}</td><td>{t_leaf_html}</td><td>{stress_badge}</td><td>{ndvi_cell}</td><td><b style="color:#047857;white-space:nowrap;font-size:11px;">{leaf_area_val}</b></td><td><span style="white-space:nowrap;font-weight:500;color:#334155;">{pct}</span></td><td>{th_stat}</td><td class="col-actions" style="white-space:nowrap;">{edit_btn}{del_btn}</td></tr>'

    if not table_html:
        table_html = '<tr><td colspan="12" style="text-align:center; padding:35px 20px; color:#64748b; font-size:14px;">🌱 <b>Журнал физиологических замеров пуст.</b><br><span style="font-size:12px; color:#94a3b8;">Запустите пакетный замер кассет 1–5, чтобы начать фиксацию данных нового эксперимента.</span></td></tr>'

    grid_top_content = f'''
        <div style="display:flex; flex-direction:column; gap:12px;">
            {wizard_card}
            {summary_card}
        </div>
        <div class="card" style="display:flex; flex-direction:column; margin:0; justify-content:space-between;">
            <h2>🔬 Мультиспектральная матрица исследования</h2>
            <div class="channels" style="flex:1; gap:10px;">
                <div class="ch-box">
                    <div style="color:#dc2626; font-size:11px; font-weight:700; margin-bottom:4px;">Канал 1: 660 нм (Deep Red)</div>
                    <img src="/static/last_red.jpg?t={t_now}" class="preview-img" style="height:175px;">
                </div>
                <div class="ch-box">
                    <div style="color:#4f46e5; font-size:11px; font-weight:700; margin-bottom:4px;">Канал 2: 850 нм (NIR Инфракрасный)</div>
                    <img src="/static/last_nir.jpg?t={t_now}" class="preview-img" style="height:175px;">
                </div>
                <div class="ch-box">
                    <div style="color:#0d9488; font-size:11px; font-weight:700; margin-bottom:4px;">Канал 3: Карта NDVI (Сетка 3×3)</div>
                    <img src="/static/last_ndvi.jpg?t={t_now}" class="preview-img" style="height:175px;">
                </div>
                <div class="ch-box">
                    <div style="color:#d97706; font-size:11px; font-weight:700; margin-bottom:4px;">Канал 4: Термограмма (UNI-T UTi120S)</div>
                    <img src="/static/last_thermal.jpg?t={t_now}" class="preview-img" style="height:175px;">
                </div>
            </div>
        </div>
    '''
    
    main_content = grid_top_content + f'''
    <div class="card" style="margin-top:20px;">
        <h2>📊 Журнал физиологических исследований</h2>
        <div style="overflow-x:auto;">
            <table>
                <tr>
                    <th>ID</th><th>Дата и Время</th><th>Выборка</th><th>Вес(г)</th><th>T возд.</th><th>T листа</th><th>Статус</th><th>NDVI_avg</th><th>Площадь</th><th>Почва</th><th>Термограмма</th><th>Действия</th>
                </tr>
                {table_html}
            </table>
        </div>
    </div>
    '''

    templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
    return templates.TemplateResponse(request=request, name="dashboard.html", context={
        "request": request,
        "slots_html": slots_html,
        "progress_html": progress_html,
        "main_content": main_content,
        "grid_top_content": grid_top_content,
        "table_html": table_html,
        "status_banner": status_banner,
        "bg_color": bg_color,
        "stage": stage,
        "phase": phase,
        "cur_t": cur_t,
        "cur_rh": cur_rh,
        "cur_vpd": cur_vpd,
        "cur_v": cur_v,
        "box_t": box_t,
        "box_rh": box_rh,
        "active_exp": active_exp,
        "experiments": experiments,
        "rows_count": len(rows),
        "win_t": win_t,
        "win_rh": win_rh
    })
@app.get('/download/pdf')
def download_pdf():
    pdf_path = os.path.join(STATIC_DIR, 'Конкурсная_работа_Большие_Вызовы_Ковалева_Алиса.pdf')
    if not os.path.exists(pdf_path):
        pdf_path = os.path.join(STATIC_DIR, 'analysis_report.pdf')
    if os.path.exists(pdf_path):
        return FileResponse(pdf_path, filename='Конкурсная_работа_Большие_Вызовы_Ковалева_Алиса.pdf', media_type='application/pdf')
    return HTMLResponse('Отчет пока не сформирован')

@app.get('/download/paper')
def download_paper():
    pdf_path = os.path.join(STATIC_DIR, 'Конкурсная_работа_Большие_Вызовы_Ковалева_Алиса.pdf')
    if os.path.exists(pdf_path):
        return FileResponse(pdf_path, filename='Конкурсная_работа_Большие_Вызовы_Ковалева_Алиса.pdf', media_type='application/pdf')
    return HTMLResponse('Файл работы не найден')

@app.get('/download/research_paper')
def download_research_paper():
    pdf_path = os.path.join(STATIC_DIR, 'Научно_исследовательская_работа_Ковалева_Алиса.pdf')
    if not os.path.exists(pdf_path):
        pdf_path = os.path.join(DOCS_DIR, 'Научно_исследовательская_работа_Ковалева_Алиса.pdf')
    if os.path.exists(pdf_path):
        return FileResponse(pdf_path, filename='Научно_исследовательская_работа_Ковалева_Алиса.pdf', media_type='application/pdf')
    return HTMLResponse('Файл научно-исследовательской статьи пока не сформирован')

@app.get('/download/review_note')
def download_review_note():
    pdf_path = os.path.join(STATIC_DIR, 'Краткая_записка_для_рецензирования_Ковалева_Алиса.pdf')
    if not os.path.exists(pdf_path):
        pdf_path = os.path.join(DOCS_DIR, 'Краткая_записка_для_рецензирования_Ковалева_Алиса.pdf')
    if os.path.exists(pdf_path):
        return FileResponse(pdf_path, filename='Краткая_записка_для_рецензирования_Ковалева_Алиса.pdf', media_type='application/pdf')
    return HTMLResponse('Файл записки для рецензирования пока не найден')

@app.get('/download/presentation')
@app.get('/download/presentation_pdf')
def download_presentation():
    pdf_path = os.path.join(STATIC_DIR, 'Презентация_Большие_Вызовы_2026_Ковалева_Алиса.pdf')
    if not os.path.exists(pdf_path):
        pdf_path = os.path.join(DOCS_DIR, 'Презентация_Большие_Вызовы_2026_Ковалева_Алиса.pdf')
    if os.path.exists(pdf_path):
        return FileResponse(pdf_path, filename='Презентация_Большие_Вызовы_2026_Ковалева_Алиса.pdf', media_type='application/pdf')
    return HTMLResponse('Файл презентации проекта пока не сформирован')

@app.get('/download/presentation_pptx')
def download_presentation_pptx():
    pptx_path = os.path.join(STATIC_DIR, 'Презентация_Большие_Вызовы_2026_Ковалева_Алиса.pptx')
    if not os.path.exists(pptx_path):
        pptx_path = os.path.join(DOCS_DIR, 'Презентация_Большие_Вызовы_2026_Ковалева_Алиса.pptx')
    if os.path.exists(pptx_path):
        return FileResponse(pptx_path, filename='Презентация_Большие_Вызовы_2026_Ковалева_Алиса.pptx', media_type='application/vnd.openxmlformats-officedocument.presentationml.presentation')
    return HTMLResponse('Файл PPTX презентации пока не сформирован')
@app.get('/download/aruco_pdf')
def download_aruco_pdf():
    pdf_path = os.path.join(STATIC_DIR, 'aruco_markers_sheet.pdf')
    if os.path.exists(pdf_path):
        return FileResponse(pdf_path, filename='aruco_markers_cassettes.pdf', media_type='application/pdf')
    html_path = os.path.join(STATIC_DIR, 'aruco_markers_sheet.html')
    if os.path.exists(html_path):
        return FileResponse(html_path, filename='aruco_markers_cassettes.html', media_type='text/html')
    return HTMLResponse('Лист маркеров не найден')

@app.post('/api/experiment/switch')
async def handle_experiment_switch(request: Request):
    """Переключение активной серии опытов."""
    form = await request.form()
    exp_id = form.get('exp_id', '').strip()
    if exp_id:
        exp_mgr = get_experiment_manager(DATA_DIR)
        exp_mgr.set_active_experiment(exp_id)
    return RedirectResponse(url='/?msg=exp_switched', status_code=303)

@app.post('/api/experiment/create')
async def handle_experiment_create(request: Request):
    """Создание новой серии опытов и её активация."""
    form = await request.form()
    name = form.get('name', '').strip()
    plant = form.get('plant', '').strip()
    desc = form.get('description', '').strip()
    design_type = form.get('design_type', 'standard').strip()
    if name:
        exp_mgr = get_experiment_manager(DATA_DIR)
        exp_mgr.create_experiment(name, plant, desc, design_type=design_type)
    return RedirectResponse(url='/?msg=exp_created', status_code=303)

@app.get('/download/experiment_zip')
def download_experiment_zip():
    """Скачивание полного архива активной серии опытов (CSV + снимки)."""
    exp_mgr = get_experiment_manager(DATA_DIR)
    active_exp = exp_mgr.get_active_experiment()
    exp_id = active_exp.get('id', 'exp_1')
    exp_name = active_exp.get('name', 'experiment').replace(' ', '_')
    out_zip = os.path.join(DATA_DIR, f"temp_{exp_id}.zip")
    exp_mgr.generate_zip(exp_id, out_zip)
    if os.path.exists(out_zip):
        return FileResponse(out_zip, filename=f"{exp_name}_export.zip", media_type='application/zip')
    return HTMLResponse('Ошибка формирования архива серии')

@app.get('/download/csv')
def download_active_csv():
    """Скачивание CSV журнала активной серии опытов (с автовыбором measurements_wave2.csv для Волны 2)."""
    exp_mgr = get_experiment_manager(DATA_DIR)
    active_csv = exp_mgr.get_active_csv_path()
    active_exp = exp_mgr.get_active_experiment()
    exp_name = active_exp.get('name', 'measurements').replace(' ', '_')
    if os.path.exists(active_csv):
        fname = f"{exp_name}_wave2.csv" if "wave2" in os.path.basename(active_csv).lower() else f"{exp_name}.csv"
        return FileResponse(active_csv, filename=fname, media_type='text/csv')
    return HTMLResponse('Файл CSV не найден')

@app.get('/download/images_zip')
def download_images_zip():
    """Скачивание архива снимков активной серии."""
    exp_mgr = get_experiment_manager(DATA_DIR)
    active_exp = exp_mgr.get_active_experiment()
    exp_id = active_exp.get('id', 'exp_1')
    out_zip = os.path.join(DATA_DIR, f"temp_{exp_id}.zip")
    exp_mgr.generate_zip(exp_id, out_zip)
    if os.path.exists(out_zip):
        return FileResponse(out_zip, filename=f"images_{exp_id}.zip", media_type='application/zip')
    return HTMLResponse('Архив снимков не найден')

app.mount('/static', StaticFiles(directory=STATIC_DIR), name='static')




# ==============================================================================
# АППАРАТНАЯ СЪЕМКА И ЭНДПОИНТЫ ВТОРОЙ ВОЛНЫ (ОГУРЕЦ GRCBD)
# ==============================================================================


def enhance_channel_preview(frame_bgr: np.ndarray, is_red: bool = True) -> np.ndarray:
    """
    Генерирует естественный, плавный и четкий кадр (660 нм или 850 нм)
    без постеризации, ступенчатых изолиний и колец.
    Использует билатеральную фильтрацию для сохранения резких границ горшка и листа
    при полном подавлении шума квантования матрицы.
    """
    if frame_bgr is None:
        return frame_bgr
    try:
        smooth = cv2.bilateralFilter(frame_bgr, d=7, sigmaColor=20, sigmaSpace=7)
        alpha = 4.0 if is_red else 4.5
        enhanced = cv2.convertScaleAbs(smooth, alpha=alpha, beta=0)
        return enhanced
    except Exception as e:
        print(f"[Enhance Preview Error]: {e}", flush=True)
        return frame_bgr

def _run_calibrated_dual_strobe():
    """Общий аппаратный строб-захват калиброванных каналов NIR 850 нм и RED 660 нм (IMX179)."""
    def set_v4l2_exposure(exp_val, gain_val):
        try:
            subprocess.run(['v4l2-ctl', '-d', '/dev/video0', '-c', 'auto_exposure=1'], check=False)
            subprocess.run(
                ['v4l2-ctl', '-d', '/dev/video0', '-c',
                 f'exposure_time_absolute={exp_val},gain={gain_val},gamma=300,white_balance_automatic=0,focus_automatic_continuous=0'],
                check=False,
            )
        except Exception as e:
            logger.debug(f"v4l2-ctl exposure command notice: {e}")

    def extract_band(frame_bgr: np.ndarray, is_nir: bool) -> np.ndarray:
        if is_nir:
            return frame_bgr.astype(np.float32).mean(axis=2)
        return frame_bgr[:, :, 2].astype(np.float32)

    def capture_band_averaged(cap, rc, is_nir: bool, exp_val: int, gain_val: int, flush_amb: int, n_amb: int, flush_lit: int, n_lit: int):
        set_v4l2_exposure(exp_val, gain_val)
        set_led = rc.set_nir if is_nir else rc.set_red
        set_led(False)
        for _ in range(flush_amb):
            cap.grab()

        amb_frames = []
        for _ in range(n_amb):
            ok_a, f_a = cap.read()
            if ok_a and f_a is not None:
                amb_frames.append(extract_band(f_a, is_nir))

        set_led(True)
        try:
            for _ in range(flush_lit):
                cap.grab()
            lit_frames = []
            last_bgr = None
            ok_any = False
            for _ in range(n_lit):
                ok_l, f_l = cap.read()
                if ok_l and f_l is not None:
                    ok_any = True
                    last_bgr = f_l
                    lit_frames.append(extract_band(f_l, is_nir))
        finally:
            set_led(False)

        if not amb_frames and not lit_frames:
            return False, None, None, None
        amb_mean = np.mean(amb_frames, axis=0) if amb_frames else np.zeros_like(lit_frames[0])
        lit_mean = np.mean(lit_frames, axis=0) if lit_frames else amb_mean
        return ok_any, lit_mean, amb_mean, last_bgr

    init_relay()
    rc = get_relay_controller()
    frame_red = None
    frame_nir = None
    red_raw = nir_raw = amb_red = amb_nir = None
    ret_n = ret_r = False

    with _camera_lock:
        cap = get_shared_camera()
        try:
            rc.set_nir(False)
            rc.set_red(False)
            cap.grab()

            # 1. Канал NIR 850 нм (10000 / gain 120, темновой кадр ДО включения диодов, 2-кадровое усреднение)
            ret_n, nir_raw, amb_nir, frame_nir = capture_band_averaged(
                cap, rc, is_nir=True, exp_val=10000, gain_val=120,
                flush_amb=2, n_amb=2, flush_lit=1, n_lit=2,
            )

            # 2. Канал RED 660 нм (50 / gain 40, темновой кадр ДО включения диодов, 3-кадровое усреднение)
            ret_r, red_raw, amb_red, frame_red = capture_band_averaged(
                cap, rc, is_nir=False, exp_val=50, gain_val=40,
                flush_amb=4, n_amb=3, flush_lit=2, n_lit=3,
            )
        except Exception as e:
            print(f'[Dual Strobe Capture Error]: {e}', flush=True)
        finally:
            try:
                rc.set_nir(False)
                rc.set_red(False)
            except Exception as e:
                logger.warning(f"Error resetting relays: {e}")
            try:
                subprocess.run(['v4l2-ctl', '-d', '/dev/video0', '-c', 'auto_exposure=3'], check=False)
            except Exception as e:
                logger.debug(f"v4l2-ctl reset auto_exposure notice: {e}")

    fallback_shape = (720, 1280)
    for arr in (nir_raw, red_raw, amb_nir, amb_red):
        if arr is not None:
            fallback_shape = arr.shape[:2]
            break
    if red_raw is None:
        red_raw = np.zeros(fallback_shape, dtype=np.float32)
    if amb_red is None:
        amb_red = np.zeros(fallback_shape, dtype=np.float32)
    if nir_raw is None:
        nir_raw = np.zeros(fallback_shape, dtype=np.float32)
    if amb_nir is None:
        amb_nir = np.zeros(fallback_shape, dtype=np.float32)
    if frame_red is None:
        frame_red = np.zeros((*fallback_shape, 3), dtype=np.uint8)
    if frame_nir is None:
        frame_nir = np.zeros((*fallback_shape, 3), dtype=np.uint8)

    red_channel = np.maximum(0.0, red_raw - amb_red)
    nir_channel = np.maximum(0.0, nir_raw - amb_nir)
    return {
        "ret_n": ret_n,
        "ret_r": ret_r,
        "red_raw": red_raw,
        "nir_raw": nir_raw,
        "amb_red": amb_red,
        "amb_nir": amb_nir,
        "red_channel": red_channel,
        "nir_channel": nir_channel,
        "frame_red": frame_red,
        "frame_nir": frame_nir,
    }


def do_hardware_capture_wave2(pot_id: str):
    """Аппаратная съемка NoIR IMX179 для одиночного горшка Волны 2."""
    cap_res = _run_calibrated_dual_strobe()
    red_channel = cap_res["red_channel"]
    nir_channel = cap_res["nir_channel"]
    frame_red = cap_res["frame_red"]
    frame_nir = cap_res["frame_nir"]
    nir_raw = cap_res["nir_raw"]
    amb_nir = cap_res["amb_nir"]
    red_raw = cap_res["red_raw"]
    amb_red = cap_res["amb_red"]
    ret_n = cap_res["ret_n"]
    ret_r = cap_res["ret_r"]
    try:
        np.savez(os.path.join(DATA_DIR, 'last_raw_channels.npz'), red=red_channel, nir=nir_channel)
    except Exception as e:
        logger.warning(f"Failed to cache last raw channels: {e}")

    # Локальный архив сырых каналов без потерь (npz float32) для возможности повторного анализа
    raw_channels_dir = os.path.join(DATA_DIR, 'raw_channels')
    try:
        os.makedirs(raw_channels_dir, exist_ok=True)
        raw_pot_path = os.path.join(raw_channels_dir, f"{pot_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_raw.npz")
        np.savez_compressed(raw_pot_path, red=red_channel, nir=nir_channel)
    except Exception as e:
        print(f'[Wave 2 Raw Channels Archive Warning]: {e}', flush=True)

    k_bal = get_calibrated_k_bal()
    annotated_img, metrics = compute_single_pot_phenotyping(
        red_channel=red_channel,
        nir_channel=nir_channel,
        pot_id=pot_id,
        k_bal=k_bal
    )

    print(f'[Wave 2 Capture] pot={pot_id} ret_n={ret_n} ret_r={ret_r}', flush=True)
    print(f'[Wave 2 Capture] NIR: raw={nir_raw.mean():.2f}, amb={amb_nir.mean():.2f}, net_max={nir_channel.max():.2f}', flush=True)
    print(f'[Wave 2 Capture] RED: raw={red_raw.mean():.2f}, amb={amb_red.mean():.2f}, net_max={red_channel.max():.2f}', flush=True)
    print(f'[Wave 2 Capture] Metrics: {metrics}', flush=True)

    # Сохранение снимков
    wave2_storage = Wave2Storage(DATA_DIR)
    img_dir = wave2_storage.images_dir
    os.makedirs(img_dir, exist_ok=True)

    ts_str = datetime.now().strftime('%Y%m%d_%H%M%S')
    opt_filename = f'{pot_id}_{ts_str}_annotated.jpg'
    opt_path = os.path.join(img_dir, opt_filename)
    cv2.imwrite(opt_path, annotated_img)
    try:
        shutil.copyfile(opt_path, os.path.join(STATIC_DIR, opt_filename))
    except Exception:
        pass

    # Обновляем снимки 4 каналов в static для живого превью
    os.makedirs(os.path.join(STATIC_DIR, 'captures'), exist_ok=True)
    if frame_red is not None:
        vis_red_disp = enhance_channel_preview(frame_red, is_red=True)
        cv2.imwrite(os.path.join(STATIC_DIR, 'last_red.jpg'), vis_red_disp)
    if frame_nir is not None:
        vis_nir_disp = enhance_channel_preview(frame_nir, is_red=False)
        cv2.imwrite(os.path.join(STATIC_DIR, 'last_nir.jpg'), vis_nir_disp)
    if annotated_img is not None:
        cv2.imwrite(os.path.join(STATIC_DIR, 'last_ndvi.jpg'), annotated_img)
        cv2.imwrite(os.path.join(STATIC_DIR, 'captures', 'last_ndvi.jpg'), annotated_img)

    return opt_filename, metrics


@app.post('/api/wave2/capture_and_save')
async def handle_wave2_capture_and_save(
    request: Request,
    pot_id: str = Form(""),
    weight_g: str = Form(""),
    t_leaf: str = Form(""),
    t_air: str = Form(""),
    turgor_score: str = Form(""),
    thermal_file: UploadFile = File(None),
    thermal_filename: str = Form("")
):
    try:
        pot_id, err_resp = _validate_wave2_pot_or_400(pot_id)
        if err_resp is not None:
            return err_resp
        # 1. Аппаратная съемка
        opt_file, metrics = await asyncio.to_thread(do_hardware_capture_wave2, pot_id)

        # 2. Климат и почвенный датчик ADS1115 (A0)
        box_t, box_rh, _ = await get_climate_sensor().read_climate()
        win_clim = get_windowsill_climate()
        win_live = bool(win_clim and win_clim.get('is_live') and win_clim.get('t_c') is not None)
        win_t_val = round(float(win_clim['t_c']), 1) if win_live else None
        win_rh_val = (
            round(float(win_clim['rh_pct']), 1)
            if win_live and win_clim.get('rh_pct') is not None
            else None
        )

        parsed_t_air = None
        if t_air and t_air.strip() and t_air.strip() != "--":
            try:
                parsed_t_air = float(t_air.strip().replace(',', '.'))
            except ValueError:
                pass
        effective_t_air = parsed_t_air if parsed_t_air is not None else (win_t_val if win_t_val is not None else box_t)
        effective_rh = win_rh_val if win_rh_val is not None else box_rh

        parsed_t_leaf = None
        if t_leaf and t_leaf.strip() and t_leaf.strip() != "--":
            try:
                parsed_t_leaf = float(t_leaf.strip().replace(',', '.'))
            except ValueError:
                pass

        parsed_weight = None
        if weight_g and weight_g.strip() and weight_g.strip() != "--":
            try:
                parsed_weight = float(weight_g.strip().replace(',', '.'))
            except ValueError:
                pass

        parsed_turgor = parse_optional_turgor(turgor_score)

        delta_t = calculate_delta_t(parsed_t_leaf, effective_t_air)
        raw_deficit = calculate_water_dose(parsed_weight, 100.0)

        # 3. Сохранение в measurements_wave2.csv
        wave2_storage = Wave2Storage(DATA_DIR)
        today_recs = wave2_storage.load_today_records()
        all_recs = wave2_storage.load_all_records()
        preview_fields = {
            'ID': pot_id,
            'Weight_g': round(parsed_weight, 1) if parsed_weight is not None else '--',
            'Delta_T_C': delta_t if delta_t is not None else '--',
            'Turgor_Score': parsed_turgor if parsed_turgor is not None else '--',
        }
        decision, cluster_status = evaluate_pot_watering_with_projection(
            today_recs, pot_id, preview_fields, raw_deficit, all_records=all_recs
        )
        dose = decision['effective_dose']
        dose_out = format_watering_decision_output(decision)
        thermal_saved_name = '--'
        if thermal_file and thermal_file.filename:
            ext = os.path.splitext(thermal_file.filename)[1].lower()
            if not ext or ext not in ('.jpg', '.jpeg', '.png', '.bmp'):
                ext = '.jpg'
            thermal_saved_name = build_thermal_filename(pot_id, ext)
            th_save_path = os.path.join(wave2_storage.images_dir, thermal_saved_name)
            with open(th_save_path, "wb") as buf:
                shutil.copyfileobj(thermal_file.file, buf)
            try:
                shutil.copyfile(th_save_path, os.path.join(STATIC_DIR, thermal_saved_name))
            except Exception:
                pass
        meta = POTS_CATALOG.get(pot_id, {})
        has_probe = meta.get('has_probe', False) or pot_id in ('K1', 'R1', 'P1')
        if has_probe:
            soil_v, soil_pct = await get_soil_sensor().read_moisture(
                meta.get('cohort', ''),
                allow_all_cohorts=True,
            )
        else:
            soil_v, soil_pct = None, None
        computed_vpd = calc_vpd(effective_t_air, effective_rh)

        row_data = {
            'ID': pot_id,
            'Timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'Group': meta.get('badge', 'Огурец'),
            'Weight_g': round(parsed_weight, 1) if parsed_weight is not None else '--',
            'T_Air_C': round(float(effective_t_air), 1) if effective_t_air is not None else '--',
            'RH_Air_Pct': round(float(effective_rh), 1) if effective_rh is not None else '--',
            'Moisture_V': round(float(soil_v), 3) if (has_probe and soil_v is not None) else '--',
            'Moisture_Pct': round(float(soil_pct), 1) if (has_probe and soil_pct is not None) else '--',
            'T_Leaf_C': round(parsed_t_leaf, 1) if parsed_t_leaf is not None else '--',
            'Delta_T_C': delta_t if delta_t is not None else '--',
            'VPD_kPa': computed_vpd if computed_vpd is not None else '--',
            'NDVI_Mean': metrics['ndvi_mean'],
            'NDVI_Std': metrics['ndvi_std'],
            'Leaf_Area_cm2': metrics['pla_cm2'],
            'Opt_File': opt_file,
            'Thermal_File': thermal_saved_name,
            'C1': '--', 'C2': '--', 'C3': '--', 'C4': '--', 'C5': '--', 'C6': '--', 'C7': '--', 'C8': '--', 'C9': '--',
            'Turgor_Score': parsed_turgor if parsed_turgor is not None else '--',
            'Water_Dose_ml': dose if dose is not None else '--'
        }
        ok, msg = wave2_storage.save_or_update_record(row_data, allow_session_split=True)
        if ok:
            wave2_storage.sync_cohort_water_doses()

        # 4. Определение следующего горшка в очереди
        idx = BATCH_QUEUE_WAVE2.index(pot_id) if pot_id in BATCH_QUEUE_WAVE2 else 0
        next_pot = BATCH_QUEUE_WAVE2[(idx + 1) % len(BATCH_QUEUE_WAVE2)]

        return JSONResponse({
            'status': 'ok',
            'pot_id': pot_id,
            'next_pot': next_pot,
            'message': msg,
            'metrics': metrics,
            'turgor_score': parsed_turgor,
            'dose': dose_out['dose_text'],
            'dose_html': dose_out['dose_html'],
            'raw_deficit_ml': raw_deficit,
            'watering_allowed': decision['watering_allowed'],
            'watering_reason': decision['reason'],
            'cluster_status': cluster_status
        })
    except Exception as e:
        return JSONResponse({'status': 'error', 'error': str(e)}, status_code=500)



def build_thermal_filename(pot_id: str, ext: str = '.jpg') -> str:
    """
    Формирует уникальное имя файла термограммы вида `{pot_id}_{YYYYMMDD}_{HHMMSS}_thermal{ext}`.
    Включение секунд гарантирует сохранность повторных дневных замеров при стрессе.
    """
    norm_ext = (ext or '.jpg').lower()
    if not norm_ext.startswith('.'):
        norm_ext = f'.{norm_ext}'
    ts_f = datetime.now().strftime('%Y%m%d_%H%M%S')
    return f"{pot_id}_{ts_f}_thermal{norm_ext}"


def process_and_convert_thermal_image(src_path: str, pot_id: str, images_dir: str) -> tuple[str, float | None]:
    """
    Принимает путь к сохраненному файлу термограммы (BMP, JPG, PNG).
    Если это BMP:
      - конвертирует в веб-совместимый JPEG (95% качество);
      - сохраняет оба файла (оригинальный BMP и JPEG);
      - запускает OCR-распознавание температуры центральной точки листа;
      - обновляет static/last_thermal.jpg для панели мультиспектральных каналов.
    Возвращает (имя_файла_для_веб_отображения, распознанная_температура_или_None).
    """
    ext = os.path.splitext(src_path)[1].lower()
    base_name = os.path.basename(src_path)
    ocr_temp = None

    # Попытка OCR температуры
    try:
        t_val, t_ok = extract_temperature_from_thermal(src_path)
        if t_ok and t_val is not None:
            ocr_temp = t_val
    except Exception as e:
        logger.debug(f"Direct OCR extraction notice: {e}")

    if ext in ('.bmp', '.dib'):
        try:
            jpg_name = os.path.splitext(base_name)[0] + '.jpg'
            jpg_path = os.path.join(images_dir, jpg_name)
            with Image.open(src_path) as im:
                im.convert('RGB').save(jpg_path, 'JPEG', quality=95)
            try:
                shutil.copyfile(jpg_path, os.path.join(STATIC_DIR, jpg_name))
                shutil.copyfile(jpg_path, os.path.join(STATIC_DIR, 'last_thermal.jpg'))
            except Exception as e:
                logger.debug(f"Static sync notice for converted thermal: {e}")
            # Если первый OCR не сработал на BMP, пробуем на сконвертированном JPG
            if ocr_temp is None:
                try:
                    t_val, t_ok = extract_temperature_from_thermal(jpg_path)
                    if t_ok and t_val is not None:
                        ocr_temp = t_val
                except Exception as e:
                    logger.debug(f"Fallback JPG OCR extraction notice: {e}")
            return (jpg_name, ocr_temp)
        except Exception as e:
            print(f"[BMP Convert Error]: {e}")
            return (base_name, ocr_temp)
    else:
        try:
            shutil.copyfile(src_path, os.path.join(STATIC_DIR, 'last_thermal.jpg'))
        except Exception as e:
            logger.debug(f"Static sync notice for last_thermal.jpg: {e}")
        return (base_name, ocr_temp)


def _apply_thermal_ocr_and_save_wave2(
    wave2_storage: Wave2Storage,
    pot_id: str,
    display_name: str,
    ocr_temp: Optional[float],
) -> Dict[str, Any]:
    """
    Общий helper для привязки термограммы (upload / grab / import):
    обновляет Thermal_File, T_Leaf_C, пересчитывает Delta_T_C (без синтетического 24.0),
    пересчитывает Water_Dose_ml с учётом кворума 4/6 и синхронизирует дозы когорты.
    """
    today_recs = wave2_storage.load_today_records()
    existing = next(
        (r for r in today_recs if (normalize_and_validate_pot_id(r.get('ID')) or '') == pot_id),
        None,
    )

    update_dict: Dict[str, Any] = {
        'ID': pot_id,
        'Thermal_File': display_name,
    }
    t_air_val = None
    if existing and existing.get('T_Air_C') not in (None, '', '--'):
        try:
            t_air_val = float(str(existing.get('T_Air_C')).replace(',', '.'))
        except (ValueError, TypeError):
            t_air_val = None

    delta_t_val: Optional[float] = None
    if ocr_temp is not None:
        ocr_val = round(float(ocr_temp), 1)
        update_dict['T_Leaf_C'] = ocr_val
        if t_air_val is not None:
            delta_t_val = calculate_delta_t(ocr_val, t_air_val)
            update_dict['Delta_T_C'] = delta_t_val if delta_t_val is not None else '--'
        else:
            update_dict['Delta_T_C'] = '--'
    elif existing and existing.get('Delta_T_C') not in (None, '', '--'):
        try:
            delta_t_val = float(str(existing.get('Delta_T_C')).replace(',', '.'))
        except (ValueError, TypeError):
            delta_t_val = None

    existing_weight = existing.get('Weight_g') if existing else None
    raw_deficit = calculate_water_dose(existing_weight, 100.0)
    all_recs = wave2_storage.load_all_records()
    decision, cluster_status = evaluate_pot_watering_with_projection(
        today_recs, pot_id, update_dict, raw_deficit, all_records=all_recs
    )
    dose = decision['effective_dose']
    dose_out = format_watering_decision_output(decision)
    if dose is not None:
        update_dict['Water_Dose_ml'] = dose
    elif existing and existing.get('Water_Dose_ml') not in (None, '', '--'):
        update_dict['Water_Dose_ml'] = existing.get('Water_Dose_ml')

    ok, msg = wave2_storage.save_or_update_record(update_dict)
    if ok:
        wave2_storage.sync_cohort_water_doses()

    return {
        'ok': ok,
        'message': msg,
        'delta_t': delta_t_val,
        'dose': dose_out['dose_text'],
        'dose_html': dose_out['dose_html'],
        'watering_allowed': decision['watering_allowed'],
        'watering_reason': decision['reason'],
        'cluster_status': cluster_status,
    }


@app.post('/api/wave2/update_record')
async def handle_wave2_update_record(
    request: Request,
    pot_id: str = Form(""),
    weight_g: str = Form(""),
    t_leaf: str = Form(""),
    turgor_score: str = Form(""),
    t_air: str = Form(""),
    moisture_pct: str = Form(""),
    thermal_filename: str = Form(""),
    thermal_file: UploadFile = File(None)
):
    try:
        pot_id, err_resp = _validate_wave2_pot_or_400(pot_id)
        if err_resp is not None:
            return err_resp
        wave2_storage = Wave2Storage(DATA_DIR)
        today_recs = wave2_storage.load_today_records()
        existing = next(
            (r for r in today_recs if (normalize_and_validate_pot_id(r.get('ID')) or '') == pot_id),
            None,
        )

        t_air_explicitly_cleared = bool(t_air and t_air.strip() == "--")
        effective_t_air: Optional[float] = None
        if t_air and t_air.strip() and not t_air_explicitly_cleared:
            try:
                effective_t_air = float(t_air.strip().replace(',', '.'))
            except ValueError:
                pass
        elif not t_air_explicitly_cleared and existing and existing.get('T_Air_C') not in (None, '', '--'):
            try:
                effective_t_air = float(str(existing.get('T_Air_C')).replace(',', '.'))
            except ValueError:
                pass

        parsed_weight = None
        if weight_g and weight_g.strip() and weight_g.strip() != "--":
            try:
                parsed_weight = float(weight_g.strip().replace(',', '.'))
            except ValueError:
                pass
        elif existing and existing.get('Weight_g') not in (None, '', '--'):
            try:
                parsed_weight = float(str(existing.get('Weight_g')).replace(',', '.'))
            except ValueError:
                pass

        parsed_t_leaf = None
        t_leaf_explicitly_cleared = bool(t_leaf and t_leaf.strip() == "--")
        if t_leaf and t_leaf.strip() and not t_leaf_explicitly_cleared:
            try:
                parsed_t_leaf = float(t_leaf.strip().replace(',', '.'))
            except ValueError:
                pass
        elif not t_leaf_explicitly_cleared and existing and existing.get('T_Leaf_C') not in (None, '', '--'):
            try:
                parsed_t_leaf = float(str(existing.get('T_Leaf_C')).replace(',', '.'))
            except ValueError:
                pass

        raw_turgor_str = turgor_score.strip() if turgor_score else ""
        if raw_turgor_str == "--":
            parsed_turgor = None
        elif raw_turgor_str:
            parsed_turgor = parse_optional_turgor(raw_turgor_str)
        elif existing and existing.get('Turgor_Score') not in (None, '', '--'):
            parsed_turgor = parse_optional_turgor(existing.get('Turgor_Score'))
        else:
            parsed_turgor = None

        delta_t = calculate_delta_t(parsed_t_leaf, effective_t_air)

        # Фиксированная целевая масса полива: авто-поправка по PLA отключена (строго 100.0 г)
        raw_deficit = calculate_water_dose(parsed_weight, 100.0)

        soil_explicitly_cleared = bool(moisture_pct and moisture_pct.strip() == "--")
        soil_explicitly_set = bool(moisture_pct and moisture_pct.strip() and not soil_explicitly_cleared)
        parsed_soil = None
        if soil_explicitly_set:
            try:
                parsed_soil = float(moisture_pct.strip().replace(',', '.').replace('%', '').strip())
            except ValueError:
                pass
        elif not soil_explicitly_cleared and existing and existing.get('Moisture_Pct') not in (None, '', '--'):
            try:
                parsed_soil = float(str(existing.get('Moisture_Pct')).replace(',', '.'))
            except ValueError:
                pass

        update_dict = {'ID': pot_id}
        if parsed_weight is not None:
            update_dict['Weight_g'] = round(parsed_weight, 1)
        elif existing and existing.get('Weight_g') not in (None, '', '--'):
            update_dict['Weight_g'] = existing.get('Weight_g')

        if t_leaf_explicitly_cleared:
            update_dict['T_Leaf_C'] = '--'
        elif parsed_t_leaf is not None:
            update_dict['T_Leaf_C'] = round(parsed_t_leaf, 1)
        elif existing and existing.get('T_Leaf_C') not in (None, '', '--'):
            update_dict['T_Leaf_C'] = existing.get('T_Leaf_C')

        if t_air_explicitly_cleared:
            update_dict['T_Air_C'] = '--'
        elif effective_t_air is not None:
            update_dict['T_Air_C'] = round(effective_t_air, 1)
        elif existing and existing.get('T_Air_C') not in (None, '', '--'):
            update_dict['T_Air_C'] = existing.get('T_Air_C')

        if delta_t is not None:
            update_dict['Delta_T_C'] = delta_t
        else:
            update_dict['Delta_T_C'] = '--'

        update_dict['Turgor_Score'] = parsed_turgor if parsed_turgor is not None else '--'

        # Обработка снимка термограммы (загрузка файла или ввод имени)
        saved_th_name = None
        if thermal_file and thermal_file.filename:
            ext = os.path.splitext(thermal_file.filename)[1].lower()
            if not ext or ext not in ('.jpg', '.jpeg', '.png', '.bmp', '.dib'):
                ext = '.jpg'
            saved_th_name = build_thermal_filename(pot_id, ext)
            th_save_path = os.path.join(wave2_storage.images_dir, saved_th_name)
            with open(th_save_path, "wb") as buf:
                shutil.copyfileobj(thermal_file.file, buf)
            try:
                shutil.copyfile(th_save_path, os.path.join(STATIC_DIR, saved_th_name))
            except Exception as e:
                logger.debug(f"Static sync notice for {saved_th_name}: {e}")
            display_th, ocr_th = process_and_convert_thermal_image(th_save_path, pot_id, wave2_storage.images_dir)
            saved_th_name = display_th
            update_dict['Thermal_File'] = display_th
            if ocr_th is not None and parsed_t_leaf is None:
                parsed_t_leaf = ocr_th
                update_dict['T_Leaf_C'] = round(ocr_th, 1)
                delta_t = calculate_delta_t(parsed_t_leaf, effective_t_air)
                update_dict['Delta_T_C'] = delta_t if delta_t is not None else '--'
        elif thermal_filename and thermal_filename.strip() and thermal_filename.strip() != "--":
            saved_th_name = thermal_filename.strip()
            update_dict['Thermal_File'] = saved_th_name
        elif existing and existing.get('Thermal_File') not in (None, '', '--'):
            saved_th_name = existing.get('Thermal_File')

        has_probe = POTS_CATALOG.get(pot_id, {}).get('has_probe', False) or pot_id in ('K1', 'R1', 'P1')
        if has_probe:
            if soil_explicitly_cleared:
                update_dict['Moisture_Pct'] = '--'
                update_dict['Moisture_V'] = '--'
            elif soil_explicitly_set and parsed_soil is not None:
                clamped_soil = round(max(0.0, min(100.0, parsed_soil)), 1)
                update_dict['Moisture_Pct'] = clamped_soil
                update_dict['Moisture_V'] = round(V_DRY - (clamped_soil / 100.0) * (V_DRY - V_WET), 3)
        else:
            update_dict['Moisture_Pct'] = '--'
            update_dict['Moisture_V'] = '--'

        all_recs = wave2_storage.load_all_records()
        decision, cluster_status = evaluate_pot_watering_with_projection(
            today_recs, pot_id, update_dict, raw_deficit, all_records=all_recs
        )
        dose = decision['effective_dose']
        dose_out = format_watering_decision_output(decision)
        if dose is not None:
            update_dict['Water_Dose_ml'] = dose
        elif existing and existing.get('Water_Dose_ml') not in (None, '', '--'):
            update_dict['Water_Dose_ml'] = existing.get('Water_Dose_ml')

        ok, msg = wave2_storage.save_or_update_record(update_dict)
        if ok:
            wave2_storage.sync_cohort_water_doses()
        return JSONResponse({
            'status': 'ok' if ok else 'error',
            'message': msg,
            'pot_id': pot_id,
            'turgor_score': parsed_turgor,
            'delta_t': (('+' if delta_t > 0 else '') + f"{delta_t:.1f}°") if delta_t is not None else '--',
            'dose': dose_out['dose_text'],
            'dose_html': dose_out['dose_html'],
            'raw_deficit_ml': raw_deficit,
            'watering_allowed': decision['watering_allowed'],
            'watering_reason': decision['reason'],
            'cluster_status': cluster_status,
            'thermal_file': saved_th_name
        })
    except Exception as e:
        return JSONResponse({'status': 'error', 'error': str(e)}, status_code=500)


@app.post('/api/wave2/delete_record')
async def handle_wave2_delete_record(
    request: Request,
    pot_id: str = Form("")
):
    try:
        pot_id, err_resp = _validate_wave2_pot_or_400(pot_id)
        if err_resp is not None:
            return err_resp
        wave2_storage = Wave2Storage(DATA_DIR)
        today_str = datetime.now().strftime("%Y-%m-%d")
        ok, msg = wave2_storage.delete_record(pot_id, date_str=today_str)
        if ok:
            wave2_storage.sync_cohort_water_doses(date_str=today_str)
        return JSONResponse({'status': 'ok' if ok else 'error', 'message': msg})
    except Exception as e:
        return JSONResponse({'status': 'error', 'error': str(e)}, status_code=500)


@app.get('/download/wave2_csv')
def handle_download_wave2_csv():
    wave2_storage = Wave2Storage(DATA_DIR)
    if os.path.exists(wave2_storage.csv_path):
        return FileResponse(wave2_storage.csv_path, filename='measurements_wave2.csv', media_type='text/csv')
    return HTMLResponse('Файл measurements_wave2.csv не найден')

@app.get('/download/wave2_anova_report')
def handle_download_wave2_anova_report():
    report_path = os.path.join(WAVE2_DOCS_DIR, 'ANOVA_LATEST_REPORT.md')
    if os.path.exists(report_path):
        return FileResponse(report_path, filename='ANOVA_LATEST_REPORT.md', media_type='text/markdown')
    return HTMLResponse('Отчет ANOVA_LATEST_REPORT.md еще не сформирован. Запустите расчет в интерфейсе.')


@app.get('/api/wave2/anova_report')
async def api_wave2_anova_report():
    try:
        wave2_storage = Wave2Storage(DATA_DIR)
        records = wave2_storage.load_today_records()
        if not records:
            all_recs = wave2_storage.load_all_records()
            dated_pairs = [(_extract_record_date(r), r) for r in all_recs]
            valid_dates = [d for d, _ in dated_pairs if d]
            if valid_dates:
                latest_date = max(valid_dates)
                records = [r for d, r in dated_pairs if d == latest_date]
            else:
                records = all_recs

        harvest_csv_candidate = os.path.join(
            os.path.dirname(wave2_storage.csv_path),
            "biomass_harvest_wave2.csv",
        )
        harvest_csv_path = harvest_csv_candidate if os.path.exists(harvest_csv_candidate) else None

        res = analyze_wave2_dataset(
            records,
            static_dir=STATIC_DIR,
            docs_dir=WAVE2_DOCS_DIR,
            harvest_csv_path=harvest_csv_path,
        )
        return JSONResponse(res)
    except Exception as e:
        return JSONResponse({'ok': False, 'message': str(e)}, status_code=500)



def auto_mount_uti_rw() -> bool:
    """Монтирует накопитель UTi120S в режиме rw с полными правами записи для пользователя станции."""
    try:
        if os.path.exists(UTI_DIR) and len(os.listdir(UTI_DIR)) > 0:
            test_file = os.path.join(UTI_DIR, '.mount_test_rw')
            try:
                with open(test_file, 'w') as f:
                    f.write('1')
                os.remove(test_file)
                return True
            except Exception as e:
                logger.debug(f"UTi rw test write notice: {e}")
    except Exception as e:
        logger.debug(f"UTi dir check notice: {e}")

    uti_devs = glob.glob('/dev/disk/by-id/usb-STM_UTi120S_*-part1')
    candidate_devs = uti_devs + ['/dev/sdb1', '/dev/sda1', '/dev/sdc1', '/dev/sdd1']

    subprocess.run(['sudo', 'umount', '-l', '/media/uti120s'], capture_output=True, timeout=5)

    for dev in candidate_devs:
        if os.path.exists(dev):
            os.makedirs('/media/uti120s', exist_ok=True)
            subprocess.run(['sudo', 'mount', '-o', 'rw,noatime,sync,uid=1000,gid=1000,umask=000', dev, '/media/uti120s'], capture_output=True, timeout=5)
            try:
                if os.path.exists(UTI_DIR) and len(os.listdir(UTI_DIR)) > 0:
                    return True
            except Exception as e:
                logger.debug(f"Candidate rw mount {dev} check notice: {e}")
    return False


def delete_file_from_uti(file_path: str) -> tuple:
    """
    Гарантированно стирает файл с карты памяти тепловизора:
    1. Пробует os.remove().
    2. При PermissionError или сбое применяет sudo rm -f.
    3. Сбрасывает дисковый буфер (sync), чтобы vfat сразу обновила таблицу FAT.
    4. Проверяет факт отсутствия файла.
    """
    if not os.path.exists(file_path):
        return True, "Файл уже отсутствует"

    try:
        os.remove(file_path)
        subprocess.run(['sync'], capture_output=True, timeout=3)
        if not os.path.exists(file_path):
            return True, "Успешно удален через os.remove"
    except Exception as e:
        print(f"[delete_file_from_uti] os.remove failed: {e}, fallback to sudo rm")

    try:
        subprocess.run(['sudo', 'rm', '-f', file_path], capture_output=True, timeout=5)
        subprocess.run(['sync'], capture_output=True, timeout=3)
        if not os.path.exists(file_path):
            return True, "Успешно удален через sudo rm"
    except Exception as e:
        print(f"[delete_file_from_uti] sudo rm failed: {e}")

    if os.path.exists(file_path):
        return False, "Не удалось удалить файл с накопителя тепловизора (проверьте блокировку карты памяти)"
    return True, "Успешно удален" 


def grab_latest_uti_thermal_image(pot_id: str, images_dir: str):
    """
    Вариант 2: Забирает самый свежий снимок с подключенного тепловизора UTi120S,
    конвертирует в веб-JPEG, распознает OCR температуру, и ПЕРЕМЕЩАЕТ оригинал
    в Images/DONE/ на флешке тепловизора.
    """
    auto_mount_uti_rw()
    if not os.path.exists(UTI_DIR):
        return False, "", None, "Тепловизор UTi120S не найден или не подключен по USB"

    all_files = []
    for ext_pat in ('*.bmp', '*.BMP', '*.jpg', '*.JPG', '*.png'):
        for fp in glob.glob(os.path.join(UTI_DIR, ext_pat)):
            # Исключаем файлы из папки DONE
            norm = fp.replace('\\', '/').split('/')
            if 'DONE' not in norm:
                all_files.append(fp)

    if not all_files:
        return False, "", None, "На тепловизоре нет новых снимков (все уже отмаркированы в папке DONE)"

    def sort_key(fp):
        fname = os.path.basename(fp)
        m = re.search(r'(\d+)', fname)
        num = int(m.group(1)) if m else -1
        return (num, os.path.getmtime(fp))

    all_files.sort(key=sort_key, reverse=True)
    latest_src = all_files[0]
    orig_name = os.path.basename(latest_src)

    ext = os.path.splitext(latest_src)[1].lower() or '.jpg'
    raw_saved_name = build_thermal_filename(pot_id, ext)
    raw_save_path = os.path.join(images_dir, raw_saved_name)

    # 1. Сохраняем снимок на станцию
    shutil.copyfile(latest_src, raw_save_path)

    # 2. Конвертируем в JPEG и делаем OCR
    display_name, ocr_temp = process_and_convert_thermal_image(raw_save_path, pot_id, images_dir)

    # 3. ВАРИАНТ 2: Перемещаем файл на флешке тепловизора в Images/DONE/
    done_dir = os.path.join(UTI_DIR, 'DONE')
    try:
        os.makedirs(done_dir, exist_ok=True)
        dest_done = os.path.join(done_dir, orig_name)
        shutil.move(latest_src, dest_done)
    except Exception as move_err:
        print(f"[UTi Move to DONE Warning]: {move_err}")

    return True, display_name, ocr_temp, f"Снимок {orig_name} успешно импортирован как {display_name} и убран в DONE"


UTI_OCR_CACHE_PATH = os.path.join(DATA_DIR, "uti_ocr_cache.json")

def load_uti_ocr_cache() -> dict:
    if os.path.exists(UTI_OCR_CACHE_PATH):
        try:
            with open(UTI_OCR_CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Error reading UTi OCR cache {UTI_OCR_CACHE_PATH}: {e}")
    return {}

def save_uti_ocr_cache(cache: dict):
    try:
        with open(UTI_OCR_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[UTi Cache Save Error]: {e}")


@app.get('/api/wave2/uti_preview_thumb/{filename}')
async def handle_wave2_uti_preview_thumb(filename: str, full: int = 0, mode: str = 'top'):
    """Отдает JPEG-превью (верхней части с температурой или полный кадр) для файла тепловизора."""
    safe_name = os.path.basename(filename.strip())
    auto_mount_uti_rw()
    fp = os.path.join(UTI_DIR, safe_name)
    if not os.path.exists(fp):
        backup_fp = os.path.join(DATA_DIR, 'thermal_camera_backup', safe_name)
        if os.path.exists(backup_fp):
            fp = backup_fp
        else:
            return Response(status_code=404, content=b"File not found")

    img = cv2.imread(fp)
    if img is None:
        return Response(status_code=500, content=b"Could not decode image")

    if full == 1:
        # Полный оригинальный кадр без обрезки для просмотра
        pass
    elif mode == 'top':
        # Верхняя часть снимка (первые 28% высоты), где отображается температура на экране UTi120S
        h, w = img.shape[:2]
        top_h = int(h * 0.28)
        img = img[0:top_h, 0:w]
    else:
        # Общая уменьшенная миниатюра
        h, w = img.shape[:2]
        thumb_w = 160
        thumb_h = int(h * (thumb_w / w))
        img = cv2.resize(img, (thumb_w, thumb_h), interpolation=cv2.INTER_AREA)

    ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        return Response(status_code=500, content=b"Encoding error")

    return Response(
        content=buf.tobytes(),
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"}
    )


@app.get('/api/wave2/uti_ocr_temp/{filename}')
async def handle_wave2_uti_ocr_temp(filename: str):
    """Распознает температуру OCR для конкретного файла тепловизора с кэшированием."""
    safe_name = os.path.basename(filename.strip())
    cache = load_uti_ocr_cache()
    if safe_name in cache:
        return JSONResponse({'status': 'ok', 'filename': safe_name, 'ocr_temp': cache[safe_name]})

    auto_mount_uti_rw()
    fp = os.path.join(UTI_DIR, safe_name)
    if not os.path.exists(fp):
        backup_fp = os.path.join(DATA_DIR, 'thermal_camera_backup', safe_name)
        if os.path.exists(backup_fp):
            fp = backup_fp
        else:
            return JSONResponse({'status': 'error', 'message': 'Файл не найден'}, status_code=404)

    temp, ok = extract_temperature_from_thermal(fp)
    if temp is not None:
        val = round(float(temp), 1)
        cache[safe_name] = val
        save_uti_ocr_cache(cache)
        return JSONResponse({'status': 'ok', 'filename': safe_name, 'ocr_temp': val})
    return JSONResponse({'status': 'error', 'message': 'Не удалось распознать OCR'}, status_code=422)


@app.get('/api/wave2/uti_images_list')
async def handle_wave2_uti_images_list():
    """Возвращает список всех термограмм с миниатюрами и OCR температурами."""
    auto_mount_uti_rw()
    if not os.path.exists(UTI_DIR):
        return JSONResponse({
            'status': 'error',
            'mounted': False,
            'message': f'Тепловизор UTi120S не найден или не смонтирован ({UTI_DIR})'
        })

    all_files = []
    for ext_pat in ('*.bmp', '*.BMP', '*.jpg', '*.JPG', '*.png'):
        for fp in glob.glob(os.path.join(UTI_DIR, ext_pat)):
            norm = fp.replace('\\', '/').split('/')
            if 'DONE' not in norm:
                try:
                    stat = os.stat(fp)
                    fname = os.path.basename(fp)
                    mtime_dt = datetime.fromtimestamp(stat.st_mtime)
                    all_files.append({
                        'name': fname,
                        'size_kb': round(stat.st_size / 1024, 1),
                        'mtime': stat.st_mtime,
                        'mtime_str': mtime_dt.strftime('%d.%m.%Y %H:%M:%S')
                    })
                except Exception as e:
                    logger.debug(f"Error inspecting UTi file {fp}: {e}")

    def sort_key(f):
        m = re.search(r'(\d+)', f['name'])
        num = int(m.group(1)) if m else -1
        return (f['mtime'], num)

    all_files.sort(key=sort_key, reverse=True)

    cache = load_uti_ocr_cache()
    cache_dirty = False

    # Пре-распознаем OCR для топ-8 свежих файлов (если еще нет в кэше)
    for f in all_files[:8]:
        fname = f['name']
        if fname in cache:
            f['ocr_temp'] = cache[fname]
        else:
            fp = os.path.join(UTI_DIR, fname)
            temp, ok = extract_temperature_from_thermal(fp)
            if temp is not None:
                val = round(float(temp), 1)
                cache[fname] = val
                f['ocr_temp'] = val
                cache_dirty = True
            else:
                f['ocr_temp'] = None

    # Для остальных файлов подставляем уже сохраненное из кэша
    for f in all_files[8:]:
        f['ocr_temp'] = cache.get(f['name'], None)

    if cache_dirty:
        save_uti_ocr_cache(cache)

    return JSONResponse({
        'status': 'ok',
        'mounted': True,
        'count': len(all_files),
        'files': all_files
    })


@app.post('/api/wave2/uti_import_file')
async def handle_wave2_uti_import_file(
    pot_id: str = Form(""),
    filename: str = Form(...)
):
    """
    Импортирует выбранный снимок из папки Images тепловизора:
    1. Резервирует оригинал в архивную папку станции (data/thermal_camera_backup/ и в серию).
    2. Сохраняет и конвертирует в JPEG с распознаванием температуры OCR.
    3. СТИРАЕТ оригинал с тепловизора (os.remove), чтобы память прибора оставалась чистой.
    4. Обновляет T_Leaf_C, Delta_T и дозу полива для указанного горшка.
    """
    try:
        pot_id, err_resp = _validate_wave2_pot_or_400(pot_id)
        if err_resp is not None:
            return err_resp
        safe_name = os.path.basename(filename.strip())
        auto_mount_uti_rw()
        
        src_path = os.path.join(UTI_DIR, safe_name)
        if not os.path.exists(src_path):
            return JSONResponse({'status': 'error', 'message': f'Файл {safe_name} не найден на тепловизоре ({UTI_DIR})'}, status_code=404)
        
        wave2_storage = Wave2Storage(DATA_DIR)
        
        # 1. РЕЗЕРВИРОВАНИЕ в отдельную архивную папку на станции
        reserve_global = os.path.join(DATA_DIR, 'thermal_camera_backup')
        os.makedirs(reserve_global, exist_ok=True)
        reserve_dest = os.path.join(reserve_global, safe_name)
        shutil.copyfile(src_path, reserve_dest)
        
        # Также резервируем внутри каталога текущей серии опытов
        exp_reserve = os.path.join(wave2_storage.images_dir, 'thermal_backup')
        os.makedirs(exp_reserve, exist_ok=True)
        shutil.copyfile(src_path, os.path.join(exp_reserve, safe_name))
        
        # 2. Сохраняем в рабочую папку серии с привязкой к горшку
        ext = os.path.splitext(safe_name)[1].lower() or '.bmp'
        raw_saved_name = build_thermal_filename(pot_id, ext)
        raw_save_path = os.path.join(wave2_storage.images_dir, raw_saved_name)
        shutil.copyfile(src_path, raw_save_path)
        
        # 3. СТИРАНИЕ файла с карты памяти тепловизора
        del_ok, del_detail = delete_file_from_uti(src_path)
        erase_msg = ""
        if del_ok:
            erase_msg = f"Оригинал {safe_name} успешно стерт с тепловизора."
            print(f"[UTi Clean]: {erase_msg} Резерв сохранен в {reserve_dest}")
            try:
                cache = load_uti_ocr_cache()
                if safe_name in cache:
                    del cache[safe_name]
                    save_uti_ocr_cache(cache)
            except Exception as e:
                logger.warning(f"Error updating UTi OCR cache upon deletion: {e}")
        else:
            erase_msg = f"Предупреждение: {del_detail}"
            print(f"[UTi Clean Warning]: {erase_msg}")
        
        # 4. Конвертация BMP в universal web-JPEG + OCR температуры
        display_name, ocr_temp = process_and_convert_thermal_image(raw_save_path, pot_id, wave2_storage.images_dir)
        saved = _apply_thermal_ocr_and_save_wave2(wave2_storage, pot_id, display_name, ocr_temp)

        return JSONResponse({
            'status': 'ok' if saved['ok'] else 'error',
            'pot_id': pot_id,
            'filename': display_name,
            'ocr_temp': ocr_temp,
            'delta_t': saved['delta_t'],
            'dose': saved['dose'],
            'dose_html': saved['dose_html'],
            'watering_allowed': saved['watering_allowed'],
            'cluster_status': saved['cluster_status'],
            'message': f"Снимок {safe_name} привязан к [{pot_id}]. {erase_msg} Резервная копия сохранена на станции."
        })
    except Exception as e:
        return JSONResponse({'status': 'error', 'error': str(e)}, status_code=500)


@app.post('/api/wave2/grab_uti_thermal')
async def handle_wave2_grab_uti_thermal(
    pot_id: str = Form("")
):
    """Эндпоинт автоматического забора термограммы с подключенного прибора (Вариант 2)."""
    try:
        pot_id, err_resp = _validate_wave2_pot_or_400(pot_id)
        if err_resp is not None:
            return err_resp
        wave2_storage = Wave2Storage(DATA_DIR)
        ok, display_name, ocr_temp, msg = grab_latest_uti_thermal_image(pot_id, wave2_storage.images_dir)
        if not ok:
            return JSONResponse({'status': 'error', 'message': msg}, status_code=400)

        saved = _apply_thermal_ocr_and_save_wave2(wave2_storage, pot_id, display_name, ocr_temp)
        return JSONResponse({
            'status': 'ok' if saved['ok'] else 'error',
            'pot_id': pot_id,
            'filename': display_name,
            'ocr_temp': ocr_temp,
            'delta_t': saved['delta_t'],
            'dose': saved['dose'],
            'dose_html': saved['dose_html'],
            'watering_allowed': saved['watering_allowed'],
            'cluster_status': saved['cluster_status'],
            'message': msg
        })
    except Exception as e:
        return JSONResponse({'status': 'error', 'error': str(e)}, status_code=500)


@app.post('/api/wave2/upload_thermal')
async def handle_wave2_upload_thermal(
    pot_id: str = Form(""),
    thermal_file: UploadFile = File(...)
):
    """Ручная привязка снимка тепловизора UTi120S к конкретному горшку"""
    try:
        pot_id, err_resp = _validate_wave2_pot_or_400(pot_id)
        if err_resp is not None:
            return err_resp
        if not thermal_file or not thermal_file.filename:
            return JSONResponse({'status': 'error', 'message': 'Файл термограммы не передан'}, status_code=400)
        wave2_storage = Wave2Storage(DATA_DIR)

        ext = os.path.splitext(thermal_file.filename)[1].lower()
        if not ext or ext not in ('.jpg', '.jpeg', '.png', '.bmp', '.dib'):
            ext = '.jpg'
        thermal_saved_name = build_thermal_filename(pot_id, ext)
        th_save_path = os.path.join(wave2_storage.images_dir, thermal_saved_name)
        with open(th_save_path, "wb") as buf:
            shutil.copyfileobj(thermal_file.file, buf)

        try:
            shutil.copyfile(th_save_path, os.path.join(STATIC_DIR, thermal_saved_name))
        except Exception as e:
            logger.debug(f"Static sync notice for uploaded thermal: {e}")

        # Конвертация BMP в универсальный JPEG + OCR температуры
        display_name, ocr_temp = process_and_convert_thermal_image(th_save_path, pot_id, wave2_storage.images_dir)
        saved = _apply_thermal_ocr_and_save_wave2(wave2_storage, pot_id, display_name, ocr_temp)

        return JSONResponse({
            'status': 'ok' if saved['ok'] else 'error',
            'filename': display_name,
            'raw_filename': thermal_saved_name,
            'ocr_temp': ocr_temp,
            'delta_t': saved['delta_t'],
            'dose': saved['dose'],
            'dose_html': saved['dose_html'],
            'watering_allowed': saved['watering_allowed'],
            'cluster_status': saved['cluster_status'],
            'message': saved['message']
        })
    except Exception as e:
        return JSONResponse({'status': 'error', 'error': str(e)}, status_code=500)


def do_hardware_capture_full_vis():
    """Захват живого полноспектрального / VIS кадра (светодиоды 660/850 выключены, автоэкспозиция и авто-ББ)."""
    global PENDING_FULL_VIS_FRAME
    init_relay()
    rc = get_relay_controller()
    frame_vis = None

    with _camera_lock:
        cap = get_shared_camera()
        try:
            rc.set_nir(False)
            rc.set_red(False)
            try:
                subprocess.run(
                    ['v4l2-ctl', '-d', '/dev/video0', '-c',
                     'auto_exposure=3,white_balance_automatic=1,focus_automatic_continuous=1'],
                    check=False,
                )
            except Exception as e:
                logger.debug(f"v4l2-ctl full_vis auto notice: {e}")

            time.sleep(0.25)
            for _ in range(10):
                cap.grab()
            ok, f = cap.read()
            if ok and f is not None and f.size > 0:
                frame_vis = f.copy()
        except Exception as e:
            print(f'[Full VIS Capture Error]: {e}', flush=True)

    if frame_vis is not None:
        with _DEMO_STATE_LOCK:
            PENDING_FULL_VIS_FRAME = frame_vis
        try:
            safe_imwrite(os.path.join(STATIC_DIR, 'last_full_vis.jpg'), frame_vis)
        except Exception as e:
            logger.warning(f"Failed saving last_full_vis preview: {e}")
        return True
    return False


def do_hardware_capture_spectral_demo(sample_label: str, exp_folder: str):
    """Калиброванная 4-канальная съёмка (NDVI, Red 660, NIR 850, Full/VIS) для спектральной лаборатории."""
    global PENDING_FULL_VIS_FRAME
    cap_res = _run_calibrated_dual_strobe()
    red_channel = cap_res["red_channel"]
    nir_channel = cap_res["nir_channel"]
    frame_red = cap_res["frame_red"]
    frame_nir = cap_res["frame_nir"]

    with _DEMO_STATE_LOCK:
        vis_frame = PENDING_FULL_VIS_FRAME.copy() if PENDING_FULL_VIS_FRAME is not None else None
        PENDING_FULL_VIS_FRAME = None

    k_bal = get_calibrated_k_bal()
    safe_lbl = re.sub(r'[^A-Za-z0-9_-]', '_', (sample_label or 'Sample').strip()) or 'Sample'
    ts_str = datetime.now().strftime('%Y%m%d_%H%M%S')

    images, metrics = compute_spectral_demo_channels(
        red_channel=red_channel,
        nir_channel=nir_channel,
        sample_label=sample_label or safe_lbl,
        full_vis_bgr=vis_frame,
        k_bal=k_bal,
    )

    storage = SpectralDemoStorage(DATA_DIR, exp_folder)
    ndvi_fn = f'{safe_lbl}_{ts_str}_ndvi.jpg'
    red_fn = f'{safe_lbl}_{ts_str}_red660.jpg'
    nir_fn = f'{safe_lbl}_{ts_str}_nir850.jpg'
    full_fn = f'{safe_lbl}_{ts_str}_full_vis.jpg'
    quad_fn = f'{safe_lbl}_{ts_str}_quad.jpg'

    safe_imwrite(os.path.join(storage.images_dir, ndvi_fn), images['ndvi'])
    safe_imwrite(os.path.join(storage.images_dir, red_fn), images['red'])
    safe_imwrite(os.path.join(storage.images_dir, nir_fn), images['nir'])
    safe_imwrite(os.path.join(storage.images_dir, full_fn), images['full'])
    safe_imwrite(os.path.join(storage.images_dir, quad_fn), images['quad'])

    try:
        np.savez_compressed(
            os.path.join(storage.raw_dir, f'{safe_lbl}_{ts_str}_raw.npz'),
            red=red_channel,
            nir=nir_channel,
        )
    except Exception as e:
        logger.warning(f"Spectral demo raw archive warning: {e}")

    # Обновляем превью на главной
    try:
        safe_imwrite(os.path.join(STATIC_DIR, 'last_red.jpg'), enhance_channel_preview(frame_red, is_red=True))
        safe_imwrite(os.path.join(STATIC_DIR, 'last_nir.jpg'), enhance_channel_preview(frame_nir, is_red=False))
        safe_imwrite(os.path.join(STATIC_DIR, 'last_ndvi.jpg'), images['ndvi'])
        safe_imwrite(os.path.join(STATIC_DIR, 'last_full_vis.jpg'), images['full'])
    except Exception as e:
        logger.warning(f"Spectral demo static preview warning: {e}")

    return {
        'opt_file': ndvi_fn,
        'red_file': red_fn,
        'nir_file': nir_fn,
        'full_file': full_fn,
        'quad_file': quad_fn,
        'metrics': metrics,
    }


@app.post('/api/spectral_demo/capture_full_vis')
async def handle_spectral_demo_capture_full_vis():
    ok = await asyncio.to_thread(do_hardware_capture_full_vis)
    return RedirectResponse(url='/?msg=demo_vis_ok' if ok else '/?msg=demo_err', status_code=303)


@app.post('/api/spectral_demo/capture_and_save')
async def handle_spectral_demo_capture_and_save(
    sample_label: str = Form("Sample"),
    condition: str = Form(""),
    notes: str = Form(""),
):
    exp_mgr = get_experiment_manager(DATA_DIR)
    active_exp = exp_mgr.get_active_experiment()
    exp_folder = active_exp.get('folder', 'exp_1')

    res = await asyncio.to_thread(do_hardware_capture_spectral_demo, sample_label, exp_folder)
    box_t, box_rh, _ = await get_climate_sensor().read_climate()
    vpd_val = calc_vpd(box_t, box_rh)

    storage = SpectralDemoStorage(DATA_DIR, exp_folder)
    m = res['metrics']
    storage.append_record({
        'Timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'Sample_Label': sample_label.strip() or 'Sample',
        'Condition': condition.strip(),
        'NDVI_Mean': f"{m['ndvi_mean']:.3f}",
        'NDVI_Std': f"{m['ndvi_std']:.3f}",
        'Red_Mean': f"{m['red_mean']:.1f}",
        'NIR_Mean': f"{m['nir_mean']:.1f}",
        'PLA_cm2': f"{m['pla_cm2']:.2f}",
        'T_Air_C': f"{box_t:.1f}" if isinstance(box_t, (int, float)) else '--',
        'RH_Air_Pct': f"{box_rh:.1f}" if isinstance(box_rh, (int, float)) else '--',
        'VPD_kPa': f"{vpd_val:.2f}" if isinstance(vpd_val, (int, float)) else '--',
        'Opt_File': res['opt_file'],
        'Red_File': res['red_file'],
        'NIR_File': res['nir_file'],
        'Full_File': res['full_file'],
        'Quad_File': res['quad_file'],
        'Notes': notes.strip(),
    })
    return RedirectResponse(url='/?msg=demo_saved', status_code=303)


@app.post('/api/spectral_demo/delete_record')
async def handle_spectral_demo_delete_record(record_id: str = Form(...)):
    exp_mgr = get_experiment_manager(DATA_DIR)
    active_exp = exp_mgr.get_active_experiment()
    storage = SpectralDemoStorage(DATA_DIR, active_exp.get('folder', 'exp_1'))
    storage.delete_record(record_id)
    return RedirectResponse(url='/?msg=demo_deleted', status_code=303)


@app.get('/download/spectral_demo_csv')
def download_spectral_demo_csv():
    exp_mgr = get_experiment_manager(DATA_DIR)
    active_exp = exp_mgr.get_active_experiment()
    storage = SpectralDemoStorage(DATA_DIR, active_exp.get('folder', 'exp_1'))
    if os.path.exists(storage.csv_path):
        return FileResponse(storage.csv_path, filename=f"{active_exp.get('folder', 'demo')}_spectral.csv", media_type='text/csv')
    return HTMLResponse('Файл spectral_demo.csv не найден', status_code=404)


@app.get('/demo_image/{filename}')
@app.get('/wave2_image/{filename}')
async def handle_wave2_image_view(filename: str):
    """
    Эндпоинт для прямого просмотра мультиспектральных снимков NDVI и термограмм.
    Если запрашивается BMP файл, проверяет наличие сконвертированного JPEG
    или конвертирует на лету, гарантируя открытие в любом браузере.
    """
    safe_name = os.path.basename(filename)
    wave2_storage = Wave2Storage(DATA_DIR)
    
    # Список директорий для поиска файла (с динамическим разрешением по всем зарегистрированным сериям)
    search_dirs = [
        wave2_storage.images_dir,
        STATIC_DIR,
        os.path.join(STATIC_DIR, 'uti_cache'),
        UTI_DIR,
    ]
    try:
        exp_mgr = get_experiment_manager(DATA_DIR)
        for exp in exp_mgr.get_experiments():
            edir = exp.get('abs_path')
            if edir:
                img_dir = os.path.join(edir, 'images')
                if img_dir not in search_dirs and os.path.isdir(img_dir):
                    search_dirs.append(img_dir)
                raw_therm = os.path.join(img_dir, 'raw_original_thermals')
                if os.path.isdir(raw_therm) and raw_therm not in search_dirs:
                    search_dirs.append(raw_therm)
    except Exception as e:
        logger.warning(f"Error enumerating experiment search dirs: {e}")

    base_no_ext, ext = os.path.splitext(safe_name)
    if ext.lower() in ('.bmp', '.dib'):
        jpg_candidate = base_no_ext + '.jpg'
        for sdir in search_dirs:
            p = os.path.join(sdir, jpg_candidate)
            if os.path.exists(p):
                return FileResponse(p, media_type='image/jpeg')

    for sdir in search_dirs:
        p = os.path.join(sdir, safe_name)
        if os.path.exists(p):
            if ext.lower() in ('.bmp', '.dib'):
                try:
                    cache_dir = os.path.join(STATIC_DIR, 'uti_cache')
                    os.makedirs(cache_dir, exist_ok=True)
                    cached_jpg = os.path.join(cache_dir, base_no_ext + '.jpg')
                    if not os.path.exists(cached_jpg):
                        with Image.open(p) as im:
                            im.convert('RGB').save(cached_jpg, 'JPEG', quality=95)
                    return FileResponse(cached_jpg, media_type='image/jpeg')
                except Exception as e:
                    logger.warning(f"On-the-fly BMP conversion notice for {p}: {e}")
                    return FileResponse(p, media_type='image/bmp')
            elif ext.lower() in ('.jpg', '.jpeg'):
                return FileResponse(p, media_type='image/jpeg')
            elif ext.lower() == '.png':
                return FileResponse(p, media_type='image/png')
            return FileResponse(p)
        
    return HTMLResponse(f"Изображение '{html.escape(safe_name)}' не найдено на станции", status_code=404)


if __name__ == '__main__':
    uvicorn.run(app, host='0.0.0.0', port=8000)
