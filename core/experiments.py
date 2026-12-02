import os
import json
import csv
import shutil
import time
import zipfile
import tempfile
import threading
import logging

logger = logging.getLogger("core.experiments")
_REGISTRY_LOCK = threading.RLock()

CSV_HEADER = [
    'ID', 'Timestamp', 'Group', 'Weight_g', 'T_Air_C', 'RH_Air_Pct',
    'Moisture_V', 'Moisture_Pct', 'T_Leaf_C', 'Delta_T_C', 'VPD_kPa',
    'NDVI_Mean', 'NDVI_Std', 'Leaf_Area_cm2', 'Opt_File', 'Thermal_File',
    'C1', 'C2', 'C3', 'C4', 'C5', 'C6', 'C7', 'C8', 'C9'
]

class ExperimentManager:
    def __init__(self, base_data_dir: str):
        self.base_data_dir = base_data_dir
        self.exp_base_dir = os.path.join(base_data_dir, 'experiments')
        self.registry_file = os.path.join(self.exp_base_dir, 'experiments.json')
        self.legacy_csv = os.path.join(base_data_dir, 'measurements.csv')
        self._init_storage()

    def _init_storage(self):
        os.makedirs(self.exp_base_dir, exist_ok=True)
        if not os.path.exists(self.registry_file):
            now_str = time.strftime('%Y-%m-%d %H:%M')
            # Initialize exp_1
            exp1_dir = os.path.join(self.exp_base_dir, 'exp_1')
            os.makedirs(os.path.join(exp1_dir, 'images'), exist_ok=True)
            exp1_csv = os.path.join(exp1_dir, 'measurements.csv')

            # If legacy CSV exists and has data, copy it to exp_1
            if os.path.exists(self.legacy_csv) and os.path.getsize(self.legacy_csv) > 50:
                shutil.copy2(self.legacy_csv, exp1_csv)
            else:
                self._write_csv_header(exp1_csv)

            # Initialize exp_2 for the 2nd plant
            exp2_dir = os.path.join(self.exp_base_dir, 'exp_2')
            os.makedirs(os.path.join(exp2_dir, 'images'), exist_ok=True)
            exp2_csv = os.path.join(exp2_dir, 'measurements.csv')
            self._write_csv_header(exp2_csv)

            registry = {
                'active_id': 'exp_1',
                'experiments': [
                    {
                        'id': 'exp_1',
                        'name': 'Серия #1 (Растение 1)',
                        'plant': 'Растение 1',
                        'created_at': now_str,
                        'description': 'Основная серия замеров первой культуры',
                        'folder': 'exp_1'
                    },
                    {
                        'id': 'exp_2',
                        'name': 'Серия #2 (Растение 2)',
                        'plant': 'Растение 2',
                        'created_at': now_str,
                        'description': 'Серия замеров второй культуры',
                        'folder': 'exp_2'
                    }
                ]
            }
            self._save_registry(registry)

    def _write_csv_header(self, filepath: str):
        with open(filepath, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(CSV_HEADER)

    def _load_registry(self) -> dict:
        with _REGISTRY_LOCK:
            if not os.path.exists(self.registry_file):
                return {'active_id': 'exp_1', 'experiments': []}
            try:
                with open(self.registry_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    if isinstance(data, dict) and 'experiments' in data:
                        return data
                    logger.warning(f"[ExperimentManager] Registry format unexpected in {self.registry_file}")
            except Exception as e:
                logger.error(f"[ExperimentManager] Failed to read registry {self.registry_file}: {e}")
                bak_path = self.registry_file + ".bak"
                if os.path.exists(bak_path):
                    try:
                        with open(bak_path, 'r', encoding='utf-8') as bf:
                            data = json.load(bf)
                            if isinstance(data, dict) and 'experiments' in data:
                                logger.warning(f"[ExperimentManager] Restored registry from backup {bak_path}")
                                return data
                    except Exception as be:
                        logger.error(f"[ExperimentManager] Backup {bak_path} also unreadable: {be}")
            return {'active_id': 'exp_1', 'experiments': []}

    def _save_registry(self, data: dict):
        with _REGISTRY_LOCK:
            dir_name = os.path.dirname(self.registry_file)
            os.makedirs(dir_name, exist_ok=True)
            # Атомарная запись через временный файл в том же каталоге (гарантирует атомарность os.replace)
            temp_fd, temp_path = tempfile.mkstemp(
                dir=dir_name,
                prefix="experiments_",
                suffix=".tmp"
            )
            try:
                with os.fdopen(temp_fd, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())

                os.replace(temp_path, self.registry_file)

                # Синхронизируем проверенный резервный файл .bak с актуальным состоянием
                bak_path = self.registry_file + ".bak"
                try:
                    shutil.copy2(self.registry_file, bak_path)
                except Exception as e:
                    logger.warning(f"[ExperimentManager] Backup creation warning: {e}")
            except Exception as e:
                if os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except Exception:
                        pass
                logger.error(f"[ExperimentManager] Failed atomic write to {self.registry_file}: {e}")
                raise

    @staticmethod
    def _count_csv_rows(csv_path: str) -> int:
        if not csv_path or not os.path.exists(csv_path):
            return 0
        try:
            with open(csv_path, 'r', encoding='utf-8') as f:
                lines = [l for l in f if l.strip()]
                return max(0, len(lines) - 1)
        except Exception:
            return 0

    def get_experiments(self) -> list:
        with _REGISTRY_LOCK:
            reg = self._load_registry()
            active_id = reg.get('active_id', 'exp_1')
            res = []
            for exp in reg.get('experiments', []):
                exp_copy = dict(exp)
                exp_dir = os.path.join(self.exp_base_dir, exp['folder'])
                wave2_csv = os.path.join(exp_dir, 'measurements_wave2.csv')
                demo_csv = os.path.join(exp_dir, 'spectral_demo.csv')
                std_csv = os.path.join(exp_dir, 'measurements.csv')
                count = (
                    self._count_csv_rows(wave2_csv)
                    or self._count_csv_rows(demo_csv)
                    or self._count_csv_rows(std_csv)
                )
                exp_copy['count'] = count
                exp_copy['is_active'] = (exp['id'] == active_id)
                exp_copy['abs_path'] = exp_dir
                res.append(exp_copy)
            return res

    def get_active_experiment(self) -> dict:
        with _REGISTRY_LOCK:
            reg = self._load_registry()
            active_id = reg.get('active_id', 'exp_1')
            for exp in self.get_experiments():
                if exp['id'] == active_id:
                    return exp
            exps = self.get_experiments()
            return exps[0] if exps else {}

    def set_active_experiment(self, exp_id: str) -> bool:
        with _REGISTRY_LOCK:
            reg = self._load_registry()
            found = any(e['id'] == exp_id for e in reg.get('experiments', []))
            if found:
                reg['active_id'] = exp_id
                self._save_registry(reg)
                return True
            return False

    def create_experiment(self, name: str, plant: str = '', description: str = '', design_type: str = 'standard') -> dict:
        with _REGISTRY_LOCK:
            reg = self._load_registry()
            dtype = 'spectral_demo' if str(design_type).strip().lower() == 'spectral_demo' else 'standard'
            prefix = 'exp_demo_' if dtype == 'spectral_demo' else 'exp_'
            exp_id = f"{prefix}{int(time.time())}"
            folder_name = exp_id
            exp_dir = os.path.join(self.exp_base_dir, folder_name)
            os.makedirs(os.path.join(exp_dir, 'images'), exist_ok=True)
            if dtype == 'spectral_demo':
                from core.spectral_demo import SPECTRAL_DEMO_CSV_HEADER
                os.makedirs(os.path.join(exp_dir, 'raw_channels'), exist_ok=True)
                demo_csv = os.path.join(exp_dir, 'spectral_demo.csv')
                with open(demo_csv, 'w', newline='', encoding='utf-8') as f:
                    csv.writer(f).writerow(SPECTRAL_DEMO_CSV_HEADER)
            else:
                csv_path = os.path.join(exp_dir, 'measurements.csv')
                self._write_csv_header(csv_path)

            now_str = time.strftime('%Y-%m-%d %H:%M')
            new_exp = {
                'id': exp_id,
                'name': name.strip() or f'Серия {len(reg.get("experiments", [])) + 1}',
                'plant': plant.strip() or 'Культура',
                'created_at': now_str,
                'description': description.strip(),
                'folder': folder_name,
                'design_type': dtype,
            }
            reg.setdefault('experiments', []).append(new_exp)
            reg['active_id'] = exp_id
            self._save_registry(reg)
            return new_exp

    def get_active_csv_path(self) -> str:
        active = self.get_active_experiment()
        folder = active.get('folder', 'exp_1')
        exp_dir = os.path.join(self.exp_base_dir, folder)
        wave2_csv = os.path.join(exp_dir, 'measurements_wave2.csv')
        if os.path.isfile(wave2_csv):
            return wave2_csv
        demo_csv = os.path.join(exp_dir, 'spectral_demo.csv')
        if os.path.isfile(demo_csv):
            return demo_csv
        csv_path = os.path.join(exp_dir, 'measurements.csv')
        if not os.path.exists(csv_path):
            self._write_csv_header(csv_path)
        return csv_path

    def get_active_images_dir(self) -> str:
        active = self.get_active_experiment()
        folder = active.get('folder', 'exp_1')
        img_dir = os.path.join(self.exp_base_dir, folder, 'images')
        os.makedirs(img_dir, exist_ok=True)
        return img_dir

    def save_measurement_row(self, row: list):
        with _REGISTRY_LOCK:
            # 1. Save to active experiment's CSV
            active_csv = self.get_active_csv_path()
            with open(active_csv, 'a', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                writer.writerow(row)

            # 2. Also keep global legacy CSV updated for safety/compatibility
            try:
                with open(self.legacy_csv, 'a', newline='', encoding='utf-8') as f:
                    writer = csv.writer(f)
                    writer.writerow(row)
            except Exception as e:
                logger.debug(f"[ExperimentManager] Legacy CSV mirror write notice: {e}")

    def copy_file_to_active(self, src_path: str):
        if not src_path or not os.path.exists(src_path):
            return
        try:
            with _REGISTRY_LOCK:
                dst_dir = self.get_active_images_dir()
            fname = os.path.basename(src_path)
            shutil.copy2(src_path, os.path.join(dst_dir, fname))
        except Exception as e:
            logger.warning(f"[ExperimentManager] Copy image error: {e}")

    def generate_zip(self, exp_id: str, out_zip_path: str) -> str:
        reg = self._load_registry()
        target_exp = None
        for exp in reg.get('experiments', []):
            if exp['id'] == exp_id:
                target_exp = exp
                break
        if not target_exp:
            target_exp = self.get_active_experiment()

        folder = target_exp.get('folder', 'exp_1')
        exp_dir = os.path.join(self.exp_base_dir, folder)
        wave2_csv = os.path.join(exp_dir, 'measurements_wave2.csv')
        demo_csv = os.path.join(exp_dir, 'spectral_demo.csv')
        if self._count_csv_rows(wave2_csv) > 0:
            csv_file = wave2_csv
        elif os.path.exists(demo_csv):
            csv_file = demo_csv
        else:
            csv_file = os.path.join(exp_dir, 'measurements.csv')
        img_dir = os.path.join(exp_dir, 'images')
        raw_dir = os.path.join(exp_dir, 'raw_channels')

        with zipfile.ZipFile(out_zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            if os.path.exists(csv_file):
                zf.write(csv_file, arcname=f"{target_exp.get('name', 'experiment')}_data.csv")
            if os.path.exists(img_dir):
                for f in sorted(os.listdir(img_dir)):
                    full_p = os.path.join(img_dir, f)
                    if os.path.isfile(full_p):
                        zf.write(full_p, arcname=f"images/{f}")
            if os.path.exists(raw_dir):
                for f in sorted(os.listdir(raw_dir)):
                    full_p = os.path.join(raw_dir, f)
                    if os.path.isfile(full_p):
                        zf.write(full_p, arcname=f"raw_channels/{f}")
        return out_zip_path

# Global singleton helper
_exp_manager = None
def get_experiment_manager(base_data_dir: str = None) -> ExperimentManager:
    global _exp_manager
    if _exp_manager is None:
        if base_data_dir is None:
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            base_data_dir = os.path.join(base_dir, 'data')
        _exp_manager = ExperimentManager(base_data_dir)
    return _exp_manager
