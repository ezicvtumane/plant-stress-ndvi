"""
Модуль спектральной лаборатории (режим multi-channel демонстрации и калибровки).
Сохраняет все каналы (NDVI, Red 660 нм, NIR 850 нм, живой снимок полного/видимого спектра)
и собирает сводный коллаж 2x2 для экспериментов с хлорозом и экстракцией пигментов.
"""

import csv
import html
import logging
import os
import shutil
import tempfile
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

from core.wave2_manager import (
    AGRONOMIC_NDVI_LUT,
    WAVE2_EXPERIMENT_META,
    _compute_adaptive_nir_threshold,
    detect_aruco_scale_on_floor,
)

logger = logging.getLogger("core.spectral_demo")
_DEMO_LOCK = threading.RLock()


def safe_imwrite(path: str, img: np.ndarray, quality: int = 92) -> bool:
    """Надёжная запись изображения (работает и с кириллическими путями в Windows)."""
    if img is None:
        return False
    ext = os.path.splitext(path)[1] or ".jpg"
    params = [cv2.IMWRITE_JPEG_QUALITY, quality] if ext.lower() in (".jpg", ".jpeg") else []
    ok, buf = cv2.imencode(ext, img, params)
    if not ok:
        return False
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as f:
        f.write(buf.tobytes())
    return True

SPECTRAL_DEMO_CSV_HEADER = [
    "ID",
    "Timestamp",
    "Sample_Label",
    "Condition",
    "NDVI_Mean",
    "NDVI_Std",
    "Red_Mean",
    "NIR_Mean",
    "PLA_cm2",
    "T_Air_C",
    "RH_Air_Pct",
    "VPD_kPa",
    "Opt_File",
    "Red_File",
    "NIR_File",
    "Full_File",
    "Quad_File",
    "Notes",
]

SAMPLE_PRESETS = [
    ("Healthy_Ctrl", "Здоровый контроль (тёмно-зелёный)"),
    ("Chlorosis_1", "Лёгкий хлороз"),
    ("Chlorosis_2", "Умеренный хлороз"),
    ("Chlorosis_3", "Сильный хлороз"),
    ("Ethanol_Bleached", "Обесцвечен в этаноле"),
]


class SpectralDemoStorage:
    """Хранилище замеров и 4-канальных снимков для эксперимента спектральной верификации."""

    def __init__(self, base_data_dir: str, exp_folder: str):
        self.base_data_dir = base_data_dir
        self.exp_folder = exp_folder
        self.exp_dir = os.path.join(base_data_dir, "experiments", exp_folder)
        self.images_dir = os.path.join(self.exp_dir, "images")
        self.raw_dir = os.path.join(self.exp_dir, "raw_channels")
        self.csv_path = os.path.join(self.exp_dir, "spectral_demo.csv")
        os.makedirs(self.images_dir, exist_ok=True)
        os.makedirs(self.raw_dir, exist_ok=True)
        self._ensure_csv()

    def _ensure_csv(self) -> None:
        with _DEMO_LOCK:
            if not os.path.exists(self.csv_path):
                with open(self.csv_path, "w", newline="", encoding="utf-8") as f:
                    csv.writer(f).writerow(SPECTRAL_DEMO_CSV_HEADER)

    def load_all_records(self) -> List[Dict[str, str]]:
        with _DEMO_LOCK:
            self._ensure_csv()
            with open(self.csv_path, "r", encoding="utf-8") as f:
                return list(csv.DictReader(f))

    def _write_all_records(self, rows: List[Dict[str, Any]]) -> None:
        with _DEMO_LOCK:
            fd, tmp_path = tempfile.mkstemp(dir=self.exp_dir, prefix="demo_", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=SPECTRAL_DEMO_CSV_HEADER)
                    writer.writeheader()
                    for row in rows:
                        writer.writerow({k: row.get(k, "") for k in SPECTRAL_DEMO_CSV_HEADER})
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.csv_path)
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise

    def append_record(self, row: Dict[str, Any]) -> Dict[str, Any]:
        with _DEMO_LOCK:
            rows = self.load_all_records()
            next_id = 1
            if rows:
                ids = []
                for r in rows:
                    try:
                        ids.append(int(r.get("ID", 0)))
                    except (TypeError, ValueError):
                        pass
                next_id = (max(ids) + 1) if ids else (len(rows) + 1)
            row_copy = dict(row)
            row_copy["ID"] = str(next_id)
            rows.append(row_copy)
            self._write_all_records(rows)
            return row_copy

    def delete_record(self, record_id: str) -> bool:
        with _DEMO_LOCK:
            rows = self.load_all_records()
            filtered = [r for r in rows if str(r.get("ID", "")) != str(record_id)]
            if len(filtered) == len(rows):
                return False
            self._write_all_records(filtered)
            return True


def _render_channel_visual(channel_f32: np.ndarray, mode: str) -> np.ndarray:
    """Контрастная визуализация монохроматического канала (Red 660 нм или NIR 850 нм)."""
    p_high = float(np.percentile(channel_f32, 99.5)) if channel_f32.size else 0.0
    scale = max(p_high, 40.0)
    norm_u8 = np.clip((channel_f32 / scale) * 255.0, 0, 255).astype(np.uint8)
    smooth = cv2.bilateralFilter(norm_u8, d=5, sigmaColor=15, sigmaSpace=5)
    if mode == "red":
        # Тёплый красно-янтарный оттенок для наглядности поглощения 660 нм
        bgr = np.zeros((*smooth.shape, 3), dtype=np.uint8)
        bgr[:, :, 2] = smooth
        bgr[:, :, 1] = (smooth.astype(np.float32) * 0.25).astype(np.uint8)
        return bgr
    return cv2.cvtColor(smooth, cv2.COLOR_GRAY2BGR)


def _draw_panel_label(img: np.ndarray, title: str, subtitle: str = "") -> np.ndarray:
    out = img.copy()
    h, w = out.shape[:2]
    cv2.rectangle(out, (0, 0), (w, 46 if subtitle else 28), (15, 23, 42), -1)
    cv2.putText(out, title, (10, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (255, 255, 255), 2)
    if subtitle:
        cv2.putText(out, subtitle, (10, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.44, (148, 226, 213), 1)
    return out


def compute_spectral_demo_channels(
    red_channel: np.ndarray,
    nir_channel: np.ndarray,
    sample_label: str = "Sample",
    full_vis_bgr: Optional[np.ndarray] = None,
    k_bal: float = 1.150,
    z_camera_cm: float = 24.5,
    h_pot_cm: float = 7.5,
) -> Tuple[Dict[str, np.ndarray], Dict[str, Any]]:
    """
    Рассчитывает NDVI и формирует 4 демонстрационных кадра + коллаж 2x2:
    В отличие от Волны 2, маска листа строится исключительно по отражению в NIR (без отсечки ndvi > 0.45),
    чтобы хлорозные и обесцвеченные в этаноле листья не пропадали из сегментации.
    """
    h, w = red_channel.shape[:2]
    red_f = red_channel.astype(np.float32)
    nir_f = nir_channel.astype(np.float32)

    numerator = (k_bal * nir_f) - red_f
    denominator = (k_bal * nir_f) + red_f + 1e-6
    ndvi_clamped = np.clip(numerator / denominator, -1.0, 1.0)

    px_per_cm_floor = detect_aruco_scale_on_floor(nir_channel, secondary_img=red_channel)

    margin_x = int(w * 0.16)
    margin_top = int(h * 0.05)
    margin_bottom = int(h * 0.14)
    roi_mask = np.zeros((h, w), dtype=bool)
    roi_mask[margin_top:h - margin_bottom, margin_x:w - margin_x] = True

    if getattr(px_per_cm_floor, "detected", False) and getattr(px_per_cm_floor, "corners", None) is not None:
        pts = np.asarray(px_per_cm_floor.corners, dtype=np.float32)
        side_px = float(getattr(px_per_cm_floor, "side_px", 0.0) or 60.0)
        pad = max(14, int(round(side_px * 0.55)))
        ax1 = max(0, int(np.floor(np.min(pts[:, 0]))) - pad)
        ay1 = max(0, int(np.floor(np.min(pts[:, 1]))) - pad)
        ax2 = min(w, int(np.ceil(np.max(pts[:, 0]))) + pad)
        ay2 = min(h, int(np.ceil(np.max(pts[:, 1]))) + pad)
        roi_mask[ay1:ay2, ax1:ax2] = False

    nir_smooth = cv2.GaussianBlur(nir_f, (5, 5), 0)
    nir_thresh = _compute_adaptive_nir_threshold(
        nir_smooth,
        roi_mask,
        nir_floor_dn=WAVE2_EXPERIMENT_META["nir_threshold_dn"],
        nir_synthetic_min_dn=WAVE2_EXPERIMENT_META["nir_synthetic_min_dn"],
    )

    # Сегментация по NIR без порога NDVI — сохраняет и жёлтые, и обесцвеченные листья
    raw_mask = roi_mask & (nir_smooth > nir_thresh)
    mask_u8 = raw_mask.astype(np.uint8) * 255
    mask_u8 = cv2.morphologyEx(mask_u8, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
    mask_u8 = cv2.morphologyEx(mask_u8, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))

    num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(mask_u8, connectivity=8)
    clean_mask = np.zeros_like(mask_u8)
    min_px = WAVE2_EXPERIMENT_META["min_leaf_component_px"]
    plant_boxes = []
    for label in range(1, num_labels):
        area = stats[label, cv2.CC_STAT_AREA]
        if area >= min_px:
            cx, cy = centroids[label]
            if cx < w * 0.18 or cx > w * 0.82 or cy > h * 0.86:
                continue
            clean_mask[labels == label] = 255
            x = stats[label, cv2.CC_STAT_LEFT]
            y = stats[label, cv2.CC_STAT_TOP]
            wb = stats[label, cv2.CC_STAT_WIDTH]
            hb = stats[label, cv2.CC_STAT_HEIGHT]
            plant_boxes.append((x, y, x + wb, y + hb))

    valid_px = int(np.count_nonzero(clean_mask))
    z_ratio = z_camera_cm / max(1.0, (z_camera_cm - h_pot_cm))
    cm2_per_px = 1.0 / ((px_per_cm_floor * z_ratio) ** 2)
    pla_cm2 = round(float(valid_px * cm2_per_px), 2)

    if valid_px > 0:
        leaf_ndvi = ndvi_clamped[clean_mask > 0]
        # Отбрасываем только край -1/+1, сохраняя околонулевые и отрицательные значения при хлорозе/обесцвечивании
        finite_ndvi = leaf_ndvi[(leaf_ndvi > -0.99) & (leaf_ndvi < 0.999)]
        calc_ndvi = finite_ndvi if len(finite_ndvi) > 0 else leaf_ndvi
        ndvi_mean = round(float(np.mean(calc_ndvi)), 3)
        ndvi_std = round(float(np.std(calc_ndvi)), 3)
        red_mean = round(float(np.mean(red_f[clean_mask > 0])), 1)
        nir_mean = round(float(np.mean(nir_f[clean_mask > 0])), 1)
    else:
        ndvi_mean = 0.0
        ndvi_std = 0.0
        red_mean = 0.0
        nir_mean = 0.0

    # 1. Карта NDVI (шкала 0.25..0.90 делает градацию хлороза от жёлто-оранжевого до сочно-зелёного)
    ndvi_disp = np.clip((ndvi_clamped - 0.25) / 0.65 * 255.0, 0, 255).astype(np.uint8)
    ndvi_color = cv2.LUT(cv2.cvtColor(ndvi_disp, cv2.COLOR_GRAY2BGR), AGRONOMIC_NDVI_LUT)
    ndvi_color[clean_mask == 0] = [28, 22, 34]
    for x1, y1, x2, y2 in plant_boxes:
        cv2.rectangle(ndvi_color, (x1, y1), (x2, y2), (255, 255, 255), 2)
    ndvi_img = _draw_panel_label(
        ndvi_color,
        f"NDVI Map | {sample_label}",
        f"NDVI={ndvi_mean:.3f} (+/-{ndvi_std:.3f})  PLA={pla_cm2:.2f} cm2",
    )

    # 2. Канал Red 660 нм
    red_vis = _render_channel_visual(red_f, mode="red")
    for x1, y1, x2, y2 in plant_boxes:
        cv2.rectangle(red_vis, (x1, y1), (x2, y2), (255, 255, 255), 1)
    red_img = _draw_panel_label(
        red_vis,
        f"RED 660 nm | {sample_label}",
        f"Mean Red={red_mean:.1f} DN (Chlorophyll absorption)",
    )

    # 3. Канал NIR 850 нм
    nir_vis = _render_channel_visual(nir_f, mode="nir")
    for x1, y1, x2, y2 in plant_boxes:
        cv2.rectangle(nir_vis, (x1, y1), (x2, y2), (0, 255, 180), 1)
    nir_img = _draw_panel_label(
        nir_vis,
        f"NIR 850 nm | {sample_label}",
        f"Mean NIR={nir_mean:.1f} DN (Mesophyll structure)",
    )

    # 4. Полный спектр / живой кадр
    if full_vis_bgr is not None and full_vis_bgr.size > 0:
        vis_resized = cv2.resize(full_vis_bgr, (w, h)) if full_vis_bgr.shape[:2] != (h, w) else full_vis_bgr.copy()
        full_img = _draw_panel_label(vis_resized, f"FULL / VIS VIEW | {sample_label}", "NoIR 400-1000 nm (LEDs off, Auto Exp/WB)")
        has_full = True
    else:
        placeholder = np.zeros((h, w, 3), dtype=np.uint8)
        placeholder[:] = (30, 36, 46)
        cv2.putText(placeholder, "No VIS/Full frame captured (Step 1 skipped)", (40, h // 2),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.75, (180, 195, 210), 2)
        full_img = _draw_panel_label(placeholder, f"FULL / VIS VIEW | {sample_label}", "Open door + white LED -> Step 1")
        has_full = False

    # 5. Коллаж 2x2
    tw, th = max(320, w // 2), max(180, h // 2)
    q1 = cv2.resize(full_img, (tw, th))
    q2 = cv2.resize(red_img, (tw, th))
    q3 = cv2.resize(nir_img, (tw, th))
    q4 = cv2.resize(ndvi_img, (tw, th))
    quad_img = np.vstack([np.hstack([q1, q2]), np.hstack([q3, q4])])

    images = {
        "ndvi": ndvi_img,
        "red": red_img,
        "nir": nir_img,
        "full": full_img,
        "quad": quad_img,
    }
    metrics = {
        "ndvi_mean": ndvi_mean,
        "ndvi_std": ndvi_std,
        "red_mean": red_mean,
        "nir_mean": nir_mean,
        "pla_cm2": pla_cm2,
        "leaf_pixels": valid_px,
        "nir_thresh": round(float(nir_thresh), 1),
        "k_bal": round(float(k_bal), 3),
        "has_full_vis": has_full,
    }
    return images, metrics


def render_spectral_demo_card(
    climate: Dict[str, Any],
    has_pending_full_vis: bool = False,
    last_label: str = "",
) -> str:
    """Карточка управления 2-шаговой съёмкой спектральной лаборатории."""
    t_air = climate.get("t_c")
    t_str = f"{t_air:.1f}" if isinstance(t_air, (int, float)) else "--"
    rh = climate.get("rh_pct")
    rh_str = f"{rh:.1f}%" if isinstance(rh, (int, float)) else "--"

    vis_badge = (
        '<span style="background:#dcfce7; color:#166534; border:1px solid #86efac; padding:3px 9px; border-radius:6px; font-size:11px; font-weight:700;">✅ Живой кадр (VIS/Full) готов к привязке</span>'
        if has_pending_full_vis
        else '<span style="background:#f1f5f9; color:#475569; border:1px solid #cbd5e1; padding:3px 9px; border-radius:6px; font-size:11px; font-weight:600;">ℹ️ Живой кадр ещё не снят (Шаг 1 опционален)</span>'
    )

    presets_html = "".join(
        f'<button type="button" onclick="setDemoSample(\'{html.escape(k)}\', \'{html.escape(desc)}\')" '
        f'style="background:#f0fdfa; border:1px solid #99f6e4; color:#0f766e; padding:4px 9px; border-radius:6px; font-size:11px; font-weight:700; cursor:pointer;">{html.escape(k)}</button>'
        for k, desc in SAMPLE_PRESETS
    )

    default_lbl = html.escape(last_label or "Chlorosis_1")
    return f'''
    <div style="background:#ffffff; border:2px solid #00a499; border-radius:14px; padding:18px; box-shadow:0 4px 18px rgba(0,164,153,0.10);">
        <div style="display:flex; justify-content:space-between; align-items:center; border-bottom:1.5px solid #e2e8f0; padding-bottom:10px; margin-bottom:12px; flex-wrap:wrap; gap:8px;">
            <div>
                <h2 style="margin:0; font-size:17px; color:#0f766e;">🔬 Спектральная лаборатория: 4 канала (VIS + 660 + 850 + NDVI)</h2>
                <div style="font-size:11.5px; color:#475569; margin-top:2px;">Сегментация по NIR без отсечки NDVI &gt; 0.45 — подходит для жёлтого хлороза и обесцвеченных листьев</div>
            </div>
            <div style="font-size:11.5px; font-weight:700; color:#334155; background:#f8fafc; padding:5px 10px; border-radius:8px; border:1px solid #cbd5e1;">
                🌡️ {t_str} °C &nbsp;|&nbsp; 💧 {rh_str}
            </div>
        </div>

        <div style="background:#fffbeb; border:1px solid #fde68a; border-radius:8px; padding:10px 12px; margin-bottom:12px; font-size:11.5px; color:#78350f;">
            <strong>💡 Как снять «полный спектр / как выглядит лист» на NoIR-камере (400–1000 нм):</strong><br>
            1) Приоткройте магнитную дверцу и подсветите лист <b>белым светодиодным фонариком / настольной LED-лампой</b> (белый LED почти не даёт ИК — цвета будут близки к глазу; под дневным светом камера снимет весь диапазон 400–1000 нм) → нажмите <b>Шаг 1</b>.<br>
            2) Закройте магнитную дверцу (темновой бокс) → нажмите <b>Шаг 2</b>: станция снимет <b>RED 660 нм</b>, <b>NIR 850 нм</b>, посчитает <b>NDVI</b> и сохранит все 4 фото + коллаж 2×2.
        </div>

        <div style="display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; margin-bottom:14px; padding:10px 12px; background:#f8fafc; border-radius:10px; border:1px solid #e2e8f0;">
            <div>{vis_badge}</div>
            <form action="/api/spectral_demo/capture_full_vis" method="post" style="margin:0;">
                <button type="submit" style="background:#0284c7; color:#ffffff; border:none; padding:8px 14px; border-radius:8px; font-size:12.5px; font-weight:700; cursor:pointer; box-shadow:0 2px 6px rgba(2,132,199,0.28);">
                    📸 Шаг 1: Снять живой кадр (VIS / Full Spectrum)
                </button>
            </form>
        </div>

        <form action="/api/spectral_demo/capture_and_save" method="post">
            <div style="margin-bottom:10px;">
                <div style="font-size:11px; font-weight:700; color:#475569; margin-bottom:5px;">Быстрый выбор образца:</div>
                <div style="display:flex; gap:6px; flex-wrap:wrap;">{presets_html}</div>
            </div>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-bottom:10px;">
                <div>
                    <label style="display:block; font-size:11px; font-weight:700; color:#334155; margin-bottom:4px;">ID / Метка образца:</label>
                    <input type="text" id="demo_sample_label" name="sample_label" value="{default_lbl}" required
                           style="width:100%; padding:8px 10px; border:1.5px solid #00a499; border-radius:6px; font-size:13px; font-weight:700; box-sizing:border-box;">
                </div>
                <div>
                    <label style="display:block; font-size:11px; font-weight:700; color:#334155; margin-bottom:4px;">Состояние / Стадия:</label>
                    <input type="text" id="demo_condition" name="condition" placeholder="Например: Умеренный хлороз / OD=0.42"
                           style="width:100%; padding:8px 10px; border:1.5px solid #cbd5e1; border-radius:6px; font-size:13px; box-sizing:border-box;">
                </div>
            </div>
            <div style="margin-bottom:12px;">
                <label style="display:block; font-size:11px; font-weight:700; color:#334155; margin-bottom:4px;">Примечание (опционально):</label>
                <input type="text" name="notes" placeholder="Комментарий к листу, фону или вытяжке этанола"
                       style="width:100%; padding:7px 10px; border:1.5px solid #cbd5e1; border-radius:6px; font-size:12.5px; box-sizing:border-box;">
            </div>
            <button type="submit" style="width:100%; background:linear-gradient(135deg, #00a499, #059669); color:#ffffff; border:none; padding:11px 16px; border-radius:9px; font-size:14px; font-weight:800; cursor:pointer; box-shadow:0 4px 12px rgba(0,164,153,0.3);">
                🔬 Шаг 2: Снять 660 + 850 + NDVI и сохранить все 4 канала
            </button>
        </form>
    </div>
    <script>
    function setDemoSample(lbl, cond) {{
        var el = document.getElementById('demo_sample_label');
        var ec = document.getElementById('demo_condition');
        if (el) el.value = lbl;
        if (ec) ec.value = cond;
    }}
    </script>
    '''


def render_spectral_demo_channels_card(t_now: int) -> str:
    """Превью-карточка 4 каналов последнего замера."""
    cards = [
        ("last_full_vis.jpg", "1. Живой вид (VIS / Full)", "#0284c7"),
        ("last_red.jpg", "2. Канал Red 660 нм", "#dc2626"),
        ("last_nir.jpg", "3. Канал NIR 850 нм", "#475569"),
        ("last_ndvi.jpg", "4. Карта NDVI (RdYlGn)", "#059669"),
    ]
    items = ""
    for fname, label, col in cards:
        items += f'''
        <div style="border:1.5px solid #e2e8f0; border-radius:10px; overflow:hidden; background:#0f172a;">
            <div style="background:{col}; color:#ffffff; font-size:11px; font-weight:700; padding:5px 8px;">{label}</div>
            <img src="/static/{fname}?v={t_now}" onclick="openLightbox('/static/{fname}?v={t_now}', '{label}')"
                 style="width:100%; height:145px; object-fit:cover; display:block; cursor:zoom-in;" alt="{label}">
        </div>
        '''
    return f'''
    <div style="background:#ffffff; border:1.5px solid #cbd5e1; border-radius:14px; padding:16px; box-shadow:0 4px 14px rgba(15,23,42,0.06);">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
            <h3 style="margin:0; font-size:15px; color:#0f172a;">🖼️ Последний 4-канальный снимок</h3>
            <span style="font-size:11px; color:#64748b;">Клик по кадру — увеличение</span>
        </div>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px;">
            {items}
        </div>
    </div>
    '''


def render_spectral_demo_table(records: List[Dict[str, str]]) -> str:
    """Таблица сохранённых замеров с миниатюрами всех 4 каналов и коллажа."""
    if not records:
        return '<div style="padding:28px; text-align:center; color:#64748b; font-size:13px;">Пока нет сохранённых образцов. Сделайте Шаг 1 и Шаг 2 выше — все 4 канала появятся здесь и в архиве серии (.ZIP).</div>'

    rows_html = []
    for r in reversed(records):
        rid = html.escape(str(r.get("ID", "")))
        ts = html.escape(str(r.get("Timestamp", "")))
        lbl = html.escape(str(r.get("Sample_Label", "")))
        cond = html.escape(str(r.get("Condition", "")))
        notes = html.escape(str(r.get("Notes", "")))
        ndvi_m = html.escape(str(r.get("NDVI_Mean", "--")))
        ndvi_s = html.escape(str(r.get("NDVI_Std", "--")))
        red_m = html.escape(str(r.get("Red_Mean", "--")))
        nir_m = html.escape(str(r.get("NIR_Mean", "--")))
        pla = html.escape(str(r.get("PLA_cm2", "--")))

        def _thumb(col_name: str, badge: str) -> str:
            fn = str(r.get(col_name, "")).strip()
            if not fn or fn == "--":
                return '<span style="color:#94a3b8; font-size:10px;">—</span>'
            efn = html.escape(fn)
            url = f"/demo_image/{efn}"
            return (
                f'<div style="display:inline-block; text-align:center;">'
                f'<img src="{url}" onclick="openLightbox(\'{url}\', \'{lbl} — {badge}\')" '
                f'style="width:74px; height:52px; object-fit:cover; border-radius:5px; border:1px solid #cbd5e1; cursor:zoom-in; display:block;">'
                f'<span style="font-size:9.5px; color:#475569; font-weight:700;">{badge}</span>'
                f'</div>'
            )

        thumbs = " ".join([
            _thumb("Full_File", "Full/VIS"),
            _thumb("Red_File", "Red 660"),
            _thumb("NIR_File", "NIR 850"),
            _thumb("Opt_File", "NDVI"),
            _thumb("Quad_File", "Коллаж 2x2"),
        ])

        rows_html.append(f'''
        <tr>
            <td style="text-align:center; font-weight:700;">#{rid}</td>
            <td style="font-size:11px; color:#475569;">{ts}</td>
            <td>
                <div style="font-weight:800; color:#0f172a;">{lbl}</div>
                <div style="font-size:11px; color:#0f766e;">{cond}</div>
                {f'<div style="font-size:10.5px; color:#64748b; font-style:italic;">{notes}</div>' if notes else ''}
            </td>
            <td style="text-align:center; font-weight:800; color:#059669; font-size:13px;">{ndvi_m}<br><span style="font-size:10px; color:#64748b; font-weight:400;">±{ndvi_s}</span></td>
            <td style="text-align:center; font-weight:700; color:#dc2626;">{red_m}</td>
            <td style="text-align:center; font-weight:700; color:#334155;">{nir_m}</td>
            <td style="text-align:center; font-weight:700;">{pla}</td>
            <td><div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center;">{thumbs}</div></td>
            <td style="text-align:center;">
                <form action="/api/spectral_demo/delete_record" method="post" onsubmit="return confirm('Удалить замер #{rid}?');" style="margin:0;">
                    <input type="hidden" name="record_id" value="{rid}">
                    <button type="submit" style="background:#fee2e2; color:#b91c1c; border:1px solid #fecaca; border-radius:5px; padding:4px 8px; font-size:11px; font-weight:700; cursor:pointer;">🗑️</button>
                </form>
            </td>
        </tr>
        ''')

    return f'''
    <table>
        <thead>
            <tr>
                <th style="width:44px;">№</th>
                <th style="width:115px;">Время</th>
                <th style="width:170px;">Образец / Стадия</th>
                <th style="width:82px;">NDVI</th>
                <th style="width:72px;">Red 660</th>
                <th style="width:72px;">NIR 850</th>
                <th style="width:72px;">PLA (см²)</th>
                <th>Все 4 канала + коллаж 2×2</th>
                <th style="width:54px;">Удал.</th>
            </tr>
        </thead>
        <tbody>
            {''.join(rows_html)}
        </tbody>
    </table>
    '''
