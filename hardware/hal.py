import os
import platform
import time
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from abc import ABC, abstractmethod
from typing import Optional, Tuple

# Определяем, работаем ли мы на реальном железе (aarch64) или на Windows/Mac
IS_EDGE_DEVICE = platform.machine().lower() in ('aarch64', 'armv7l')

i2c_executor = ThreadPoolExecutor(max_workers=1)

# --- Climate Sensor ---
class ClimateSensor(ABC):
    @abstractmethod
    async def read_climate(self) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        pass

import logging
logger = logging.getLogger("hal")

class RealSHT30(ClimateSensor):
    def _read_sync(self):
        try:
            import smbus2
            with smbus2.SMBus(0) as bus:
                msg_w = smbus2.i2c_msg.write(0x44, [0x2C, 0x06])
                msg_r = smbus2.i2c_msg.read(0x44, 6)
                bus.i2c_rdwr(msg_w)
                time.sleep(0.04)
                bus.i2c_rdwr(msg_r)
                d = list(msg_r)
                t_c = -45.0 + (175.0 * ((d[0] << 8) | d[1]) / 65535.0)
                rh = 100.0 * (((d[3] << 8) | d[4]) / 65535.0)
                if -20.0 <= t_c <= 70.0 and 0.0 <= rh <= 100.0:
                    return round(float(t_c), 1), round(float(rh), 1), 3.30
        except Exception as e:
            logger.warning("[SHT30 Standby/Unreachable] %s", e)
        return None, None, None

    async def read_climate(self) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        return await asyncio.get_running_loop().run_in_executor(i2c_executor, self._read_sync)

class MockSHT30(ClimateSensor):
    async def read_climate(self) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        # На компьютере без физического SHT30 измерение отсутствует.
        # Не подставляем демонстрационные числа в журнал эксперимента.
        return None, None, None


# --- Soil Sensor ---
class SoilSensor(ABC):
    @abstractmethod
    async def read_moisture(self, group_name: str = '', allow_all_cohorts: bool = False) -> Tuple[Optional[float], Optional[float]]:
        pass

class RealADS1115(SoilSensor):
    def _read_sync(self, group_name: str = '', allow_all_cohorts: bool = False):
        try:
            from src.sensors_ads1115 import SoilMoistureReader
            return SoilMoistureReader().get_active_moisture(
                group_name,
                allow_all_cohorts=allow_all_cohorts,
            )
        except Exception as e:
            logger.warning("[ADS1115 Unreachable] %s", e)
            return None, None

    async def read_moisture(self, group_name: str = '', allow_all_cohorts: bool = False) -> Tuple[Optional[float], Optional[float]]:
        return await asyncio.get_running_loop().run_in_executor(
            i2c_executor, self._read_sync, group_name, allow_all_cohorts
        )

class MockADS1115(SoilSensor):
    async def read_moisture(self, group_name: str = '', allow_all_cohorts: bool = False) -> Tuple[Optional[float], Optional[float]]:
        # На не-edge хостах/CI физический АЦП ADS1115 отсутствует; синтетика в CSV запрещена
        return None, None

# Получение синглтонов
def get_climate_sensor() -> ClimateSensor:
    return RealSHT30() if IS_EDGE_DEVICE else MockSHT30()

def get_soil_sensor() -> SoilSensor:
    return RealADS1115() if IS_EDGE_DEVICE else MockADS1115()

from core.config import settings

# --- Relay Controller ---
class RelayController(ABC):
    @abstractmethod
    def set_nir(self, active: bool):
        pass

    @abstractmethod
    def set_red(self, active: bool):
        pass

    @abstractmethod
    def cleanup(self):
        pass

class RealGPIODRelay(RelayController):
    def __init__(self):
        self._req = None
        try:
            import gpiod
            from gpiod.line import Direction, Value
            
            line_settings = gpiod.LineSettings(
                direction=Direction.OUTPUT,
                output_value=Value.INACTIVE,
                active_low=settings.RELAY_ACTIVE_LOW
            )
            self._req = gpiod.request_lines(
                '/dev/gpiochip1',
                consumer='plant-stress-relay',
                config={
                    settings.RELAY_PIN_NIR: line_settings,
                    settings.RELAY_PIN_RED: line_settings
                }
            )
            # Ensure off
            self.set_nir(False)
            self.set_red(False)
            print('[HAL] GPIO Relay initialized.')
        except Exception as e:
            print(f'[HAL] GPIOD Init Error: {e}')

    def _set_pin(self, pin: int, active: bool):
        if not self._req:
            return
        from gpiod.line import Value
        val = Value.ACTIVE if active else Value.INACTIVE
        self._req.set_value(pin, val)

    def set_nir(self, active: bool):
        self._set_pin(settings.RELAY_PIN_NIR, active)

    def set_red(self, active: bool):
        self._set_pin(settings.RELAY_PIN_RED, active)

    def cleanup(self):
        if self._req:
            self.set_nir(False)
            self.set_red(False)
            self._req.release()
            self._req = None

class MockRelay(RelayController):
    def __init__(self):
        print('[HAL] Mock Relay initialized.')
    def set_nir(self, active: bool):
        pass
    def set_red(self, active: bool):
        pass
    def cleanup(self):
        pass

_relay_instance = None
def get_relay_controller() -> RelayController:
    global _relay_instance
    if not _relay_instance:
        _relay_instance = RealGPIODRelay() if IS_EDGE_DEVICE else MockRelay()
    return _relay_instance


# --- Experimental irrigation pump relay ---
class ExperimentalPumpRelay:
    """Legacy Orange Pi GPIO relay path; it does not control the ESP32-C3 pump installation."""
    MAX_RUN_SECONDS = 5

    def __init__(self):
        self._req = None
        self._line = settings.PUMP_GPIO_LINE
        self._timer = None
        self._ends_at = 0.0
        self._duration = 0
        self._lock = threading.RLock()

        # Do not guess the GPIO chip/line from the physical header number.
        if not IS_EDGE_DEVICE or not settings.PUMP_GPIO_CHIP or self._line < 0:
            return

        try:
            import gpiod
            from gpiod.line import Direction, Value
            line_settings = gpiod.LineSettings(
                direction=Direction.OUTPUT,
                output_value=Value.INACTIVE,
                active_low=settings.PUMP_RELAY_ACTIVE_LOW,
            )
            self._req = gpiod.request_lines(
                settings.PUMP_GPIO_CHIP,
                consumer="plant-stress-experimental-pump",
                config={self._line: line_settings},
            )
            self._req.set_value(self._line, Value.INACTIVE)
            logger.info("Experimental pump relay initialized on %s line %s", settings.PUMP_GPIO_CHIP, self._line)
        except Exception:
            logger.exception("Experimental pump relay initialization failed")
            self._req = None

    @property
    def available(self):
        return self._req is not None

    @property
    def configured(self):
        return bool(settings.PUMP_GPIO_CHIP) and self._line >= 0

    def status(self):
        with self._lock:
            remaining = max(0.0, self._ends_at - time.monotonic()) if self._ends_at > 0 else 0.0
            running = self._req is not None and remaining > 0
            if not running:
                self._ends_at = 0.0
                self._duration = 0
            return {
                "available": self.available,
                "configured": self.configured,
                "running": running,
                "remaining_seconds": round(remaining, 1) if running else 0.0,
                "duration_seconds": self._duration if running else 0,
                "max_seconds": self.MAX_RUN_SECONDS,
            }

    def start(self, seconds=MAX_RUN_SECONDS):
        if not self.available:
            raise RuntimeError(
                "Legacy GPIO-выход Orange Pi не настроен. Этот класс не управляет помпой на ESP32-C3; "
                "для неё требуется отдельный интерфейс связи с контроллером."
            )
        from gpiod.line import Value
        duration = max(1, min(int(seconds), self.MAX_RUN_SECONDS))
        with self._lock:
            self._cancel_timer()
            self._req.set_value(self._line, Value.ACTIVE)
            self._duration = duration
            self._ends_at = time.monotonic() + duration
            self._timer = threading.Timer(duration, self.stop)
            self._timer.daemon = True
            self._timer.start()
        return duration

    def _cancel_timer(self):
        timer = self._timer
        self._timer = None
        if timer is not None:
            timer.cancel()

    def stop(self):
        with self._lock:
            self._cancel_timer()
            self._ends_at = 0.0
            self._duration = 0
            if self._req is not None:
                from gpiod.line import Value
                self._req.set_value(self._line, Value.INACTIVE)

    def cleanup(self):
        with self._lock:
            self.stop()
            if self._req is not None:
                self._req.release()
                self._req = None


_pump_instance = None

def get_experimental_pump() -> ExperimentalPumpRelay:
    global _pump_instance
    if _pump_instance is None:
        _pump_instance = ExperimentalPumpRelay()
    return _pump_instance
