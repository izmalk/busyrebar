from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from datetime import datetime
from http.server import ThreadingHTTPServer
import io
import logging
from pathlib import Path
import re
import signal
import socket
import subprocess
import threading
import time
from typing import Any

from PIL import Image

from config_store import (
    Config,
    PANEL_H,
    PANEL_W,
    SOURCE_H,
    SOURCE_W,
    Secrets,
    clamp,
    load_config_and_secrets,
    merge_editable_update,
    redact_secrets,
    save_config_yaml,
)
from web_ui import create_web_server

try:
    from busylib import AsyncBusyBar, BusyBar
except ImportError:  # pragma: no cover - allows importing/testing without busylib installed
    AsyncBusyBar = None  # type: ignore[assignment]
    BusyBar = None  # type: ignore[assignment]


logger = logging.getLogger("busyrebar")
_PING_TIME_RE = re.compile(r"time[=<]\s*([0-9.]+)\s*ms", re.IGNORECASE)
_BLANK_PANEL_BYTES = bytes(PANEL_W * PANEL_H * 3)
_BLANK_SOURCE_BYTES = bytes(SOURCE_W * SOURCE_H * 3)


def is_in_hour_window(hour: int, start_hour: int, end_hour: int) -> bool:
    """Return True if hour (0..23) falls inside [start_hour, end_hour), wrapping midnight."""
    hour %= 24
    start_hour %= 24
    end_hour %= 24
    if start_hour == end_hour:
        return False
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def map_auto_brightness(config: Config, sensor_brightness: int) -> float:
    """Map a factual Busy Bar actual_brightness reading (0..100) to panel brightness (0.0..1.0)."""
    span = config.auto_sensor_max - config.auto_sensor_min
    if span <= 0:
        normalized = 1.0 if sensor_brightness >= config.auto_sensor_max else 0.0
    else:
        normalized = clamp((sensor_brightness - config.auto_sensor_min) / span, 0.0, 1.0)

    curved = normalized ** max(0.1, config.auto_brightness_gamma)
    mapped = config.auto_brightness_min + curved * (
        config.auto_brightness_max - config.auto_brightness_min
    )
    return clamp(mapped, 0.0, 1.0)


def compute_brightness(
    config: Config,
    now_hour: int,
    sensor_brightness: int | None,
) -> tuple[float, str]:
    """
    Compute effective panel brightness (0.0..1.0) and a human-readable source label.

    Off-hours blackout (when enabled) takes precedence across all modes.
    """
    if config.off_schedule_enabled and is_in_hour_window(
        now_hour, config.off_start_hour, config.off_end_hour
    ):
        return 0.0, "off_schedule"

    if config.brightness_mode == "manual":
        return clamp(config.manual_brightness, 0.0, 1.0), "manual"

    if config.brightness_mode == "schedule":
        if is_in_hour_window(now_hour, config.evening_start_hour, config.off_end_hour):
            return clamp(config.evening_brightness, 0.0, 1.0), "schedule_evening"
        return clamp(config.day_brightness, 0.0, 1.0), "schedule_day"

    # Auto mode: map Busy Bar actual_brightness (0..100) into [min, max] with sensitivity curve
    if sensor_brightness is None:
        return clamp(config.manual_brightness, 0.0, 1.0), "auto_waiting_for_sensor"

    return map_auto_brightness(config, sensor_brightness), "auto_sensor"


def decode_source_image(raw_frame_bytes: bytes, config: Config) -> Image.Image:
    """Decode raw Busy Bar frame bytes (image container or raw RGB888) into an RGB PIL Image."""
    try:
        return Image.open(io.BytesIO(raw_frame_bytes)).convert("RGB")
    except Exception:
        return Image.frombytes("RGB", (config.source_w, config.source_h), raw_frame_bytes)


def transform_frame(raw_frame_bytes: bytes, config: Config | None = None) -> Image.Image:
    """Transform the Busy Bar frame into the 64x32 panel canvas."""
    cfg = config or Config()
    src = decode_source_image(raw_frame_bytes, cfg)
    return transform_source_image(src, cfg)


def transform_source_image(src: Image.Image, config: Config) -> Image.Image:
    canvas = Image.new("RGB", (config.panel_w, config.panel_h), (0, 0, 0))

    if config.enable_crop:
        box_left = config.crop_left
        box_top = config.crop_top
        box_right = config.source_w - config.crop_right
        box_bottom = config.source_h - config.crop_bottom

        cropped = src.crop((box_left, box_top, box_right, box_bottom))
        scaled = cropped.resize((config.target_w, config.target_h), Image.Resampling.NEAREST)
        canvas.paste(scaled, (config.offset_x, config.offset_y))
    else:
        scaled = src.resize((config.panel_w, 14), Image.Resampling.BILINEAR)
        canvas.paste(scaled, (config.offset_x, 9 + config.offset_y))

    return canvas


def image_to_rgb888_bytes(img: Image.Image, brightness_mult: float) -> bytes:
    """Scale an RGB image's raw bytes by brightness_mult (0.0..1.0)."""
    mult = clamp(brightness_mult, 0.0, 1.0)
    rgb = img.convert("RGB").tobytes()
    if mult <= 0.0:
        return bytes(len(rgb))
    if mult >= 1.0:
        return rgb
    return bytes(int(b * mult) for b in rgb)


def check_host_ping(host: str, timeout_s: int = 2) -> tuple[bool, float | None]:
    """Run a single ICMP ping to check whether the LED panel controller is reachable."""
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-W", str(max(1, int(timeout_s))), host],
            capture_output=True,
            text=True,
            timeout=timeout_s + 2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, None

    if proc.returncode != 0:
        return False, None

    match = _PING_TIME_RE.search(proc.stdout)
    latency_ms = float(match.group(1)) if match else None
    return True, latency_ms


def detect_local_ip(target_host: str) -> str | None:
    """Return the local source IP used to route toward target_host without sending packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target_host, 80))
            return str(s.getsockname()[0])
    except OSError:
        return None


def extract_brightness_from_ws_message(msg: Any) -> tuple[int, str] | None:
    """Extract (actual_brightness, mode) from a decoded /api/status/ws protobuf dict."""
    if not isinstance(msg, dict):
        return None
    updates = msg.get("updates")
    if not isinstance(updates, list):
        return None

    result: tuple[int, str] | None = None
    for update in updates:
        if not isinstance(update, dict):
            continue
        brightness = update.get("brightness")
        if not isinstance(brightness, dict):
            continue
        raw_actual = brightness.get("actual_brightness", 0)
        actual = int(raw_actual) if isinstance(raw_actual, (int, float)) else 0
        if "automatic" in brightness:
            mode = "automatic"
        elif "manual" in brightness:
            mode = "manual"
        else:
            mode = "unknown"
        result = (int(clamp(actual, 0, 100)), mode)
    return result


class BridgeState:
    """Thread-safe shared live config, telemetry, and latest rendered frames."""

    def __init__(
        self,
        config: Config,
        secrets: Secrets | None = None,
        config_path: Path | None = None,
        on_config_change: Callable[[Config, Config], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._config = config
        self._config_version = 1
        self.secrets = secrets or Secrets()
        self.config_path = config_path
        self._on_config_change = on_config_change
        self.started_at = time.time()
        self.server_ip = detect_local_ip(config.busybar_ip) or detect_local_ip(config.panel_ip)

        self.panel_frame = _BLANK_PANEL_BYTES
        self.preview_frame = _BLANK_PANEL_BYTES
        self.source_frame = _BLANK_SOURCE_BYTES
        self.frame_seq = 0
        self.frames_sent = 0
        self._frame_times: deque[float] = deque(maxlen=20)

        self.busybar_connected = False
        self.busybar_latency_ms: float | None = None
        self.busybar_last_frame_at: float | None = None
        self.busybar_last_error: str | None = None

        self.panel_reachable: bool | None = None
        self.panel_latency_ms: float | None = None
        self.panel_last_check_at: float | None = None
        self.panel_last_seen_at: float | None = None
        self.panel_last_udp_at: float | None = None
        self.panel_last_error: str | None = None

        self.effective_brightness = 0.0
        self.brightness_source = "initializing"
        self.sensor_brightness: int | None = None
        self.sensor_updated_at: float | None = None
        self.sensor_updated_local: str | None = None
        self.sensor_min_seen: int | None = None
        self.sensor_max_seen: int | None = None
        self.sensor_history: deque[dict[str, Any]] = deque(maxlen=60)
        self.bar_brightness_setting: str | None = None
        self.bar_brightness_mode: str | None = None
        self.ws_connected = False
        self.ws_error: str | None = None

    def get_config(self) -> Config:
        with self._lock:
            return self._config

    def get_config_version(self) -> int:
        with self._lock:
            return self._config_version

    def apply_config_update(self, patch: Any) -> tuple[Config, int]:
        """Validate, atomically save to config.yaml (if configured), and apply live."""
        with self._write_lock:
            old_cfg = self.get_config()
            new_cfg = merge_editable_update(old_cfg, patch)
            if self.config_path is not None:
                save_config_yaml(new_cfg, self.config_path)

            with self._lock:
                self._config = new_cfg
                self._config_version += 1
                version = self._config_version
                if new_cfg.panel_ip != old_cfg.panel_ip or new_cfg.panel_port != old_cfg.panel_port:
                    self.panel_reachable = None
                    self.panel_latency_ms = None
                    self.panel_last_error = None
                if new_cfg.busybar_ip != old_cfg.busybar_ip:
                    self.busybar_connected = False
                    self.busybar_latency_ms = None
                    self.busybar_last_error = None
                    self.sensor_brightness = None
                    self.sensor_updated_at = None
                    self.sensor_updated_local = None
                    self.sensor_min_seen = None
                    self.sensor_max_seen = None
                    self.sensor_history.clear()
                    self.server_ip = (
                        detect_local_ip(new_cfg.busybar_ip)
                        or detect_local_ip(new_cfg.panel_ip)
                        or self.server_ip
                    )

        if self._on_config_change is not None:
            self._on_config_change(old_cfg, new_cfg)
        return new_cfg, version

    def record_frame(
        self,
        *,
        panel_bytes: bytes,
        preview_bytes: bytes,
        source_bytes: bytes | None,
        brightness: float,
        brightness_source: str,
        udp_sent: bool,
    ) -> None:
        now = time.time()
        with self._lock:
            self.panel_frame = panel_bytes
            self.preview_frame = preview_bytes
            if source_bytes is not None:
                self.source_frame = source_bytes
            self.frame_seq += 1
            self.effective_brightness = brightness
            self.brightness_source = brightness_source
            self.busybar_connected = True
            self.busybar_last_frame_at = now
            self.busybar_last_error = None
            if udp_sent:
                self.frames_sent += 1
                self.panel_last_udp_at = now
                self.panel_last_error = None
            self._frame_times.append(now)

    def record_off_frame(self, *, udp_sent: bool) -> None:
        now = time.time()
        with self._lock:
            self.panel_frame = _BLANK_PANEL_BYTES
            self.preview_frame = _BLANK_PANEL_BYTES
            self.frame_seq += 1
            self.effective_brightness = 0.0
            self.brightness_source = "off_schedule"
            if udp_sent:
                self.frames_sent += 1
                self.panel_last_udp_at = now
                self.panel_last_error = None

    def record_panel_error(self, message: str) -> None:
        with self._lock:
            self.panel_last_error = message

    def record_busybar_error(self, message: str) -> None:
        safe_msg = redact_secrets(message, self.secrets.busybar_token)
        with self._lock:
            self.busybar_connected = False
            self.busybar_last_error = safe_msg

    def record_panel_ping(self, reachable: bool, latency_ms: float | None) -> None:
        now = time.time()
        with self._lock:
            self.panel_reachable = reachable
            self.panel_latency_ms = latency_ms
            self.panel_last_check_at = now
            if reachable:
                self.panel_last_seen_at = now

    def record_busybar_ping(self, latency_ms: float | None) -> None:
        with self._lock:
            self.busybar_latency_ms = latency_ms

    def _store_sensor_reading_unlocked(self, value: int, mode: str | None = None) -> None:
        clamped = int(clamp(value, 0, 100))
        now = time.time()
        local_str = datetime.now().strftime("%H:%M:%S")
        self.sensor_brightness = clamped
        self.sensor_updated_at = now
        self.sensor_updated_local = local_str
        if self.sensor_min_seen is None or clamped < self.sensor_min_seen:
            self.sensor_min_seen = clamped
        if self.sensor_max_seen is None or clamped > self.sensor_max_seen:
            self.sensor_max_seen = clamped
        self.sensor_history.append({"time": local_str, "value": clamped})
        if mode:
            self.bar_brightness_mode = mode

    def record_bar_brightness_setting(self, setting: str | None) -> None:
        with self._lock:
            self.bar_brightness_setting = setting
            if setting is not None and setting.isdigit():
                self._store_sensor_reading_unlocked(int(setting), "manual")
            elif setting == "auto":
                self.bar_brightness_mode = "automatic"

    def record_sensor_brightness(self, actual: int, mode: str | None = None) -> None:
        with self._lock:
            self._store_sensor_reading_unlocked(actual, mode)

    def record_ws_status(self, connected: bool, error: str | None = None) -> None:
        safe_err = redact_secrets(error, self.secrets.busybar_token)
        with self._lock:
            self.ws_connected = connected
            self.ws_error = safe_err

    def get_sensor_brightness(self) -> int | None:
        with self._lock:
            return self.sensor_brightness

    def get_frame(self, mode: str) -> tuple[bytes, int, int, int, float]:
        with self._lock:
            cfg = self._config
            if mode == "preview":
                return (
                    self.preview_frame,
                    cfg.panel_w,
                    cfg.panel_h,
                    self.frame_seq,
                    self.effective_brightness,
                )
            if mode == "source":
                return (
                    self.source_frame,
                    cfg.source_w,
                    cfg.source_h,
                    self.frame_seq,
                    self.effective_brightness,
                )
            return (
                self.panel_frame,
                cfg.panel_w,
                cfg.panel_h,
                self.frame_seq,
                self.effective_brightness,
            )

    def _compute_fps_unlocked(self, now: float) -> float:
        if len(self._frame_times) < 2:
            return 0.0
        if now - self._frame_times[-1] > max(3.0, self._config.poll_interval * 6):
            return 0.0
        dt = self._frame_times[-1] - self._frame_times[0]
        if dt <= 0:
            return 0.0
        return round((len(self._frame_times) - 1) / dt, 2)

    def to_status_dict(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cfg = self._config
            return {
                "timestamp": now,
                "local_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "uptime_s": round(now - self.started_at, 1),
                "server_ip": self.server_ip,
                "allow_config_edits": cfg.web_allow_config_edits,
                "readonly": not cfg.web_allow_config_edits,
                "config_version": self._config_version,
                "busybar": {
                    "connected": self.busybar_connected,
                    "latency_ms": (
                        round(self.busybar_latency_ms, 2)
                        if self.busybar_latency_ms is not None
                        else None
                    ),
                    "last_frame_age_s": (
                        round(now - self.busybar_last_frame_at, 2)
                        if self.busybar_last_frame_at is not None
                        else None
                    ),
                    "fps": self._compute_fps_unlocked(now),
                    "last_error": self.busybar_last_error,
                    "ws_connected": self.ws_connected,
                    "ws_error": self.ws_error,
                },
                "panel": {
                    "reachable": self.panel_reachable,
                    "latency_ms": (
                        round(self.panel_latency_ms, 2)
                        if self.panel_latency_ms is not None
                        else None
                    ),
                    "last_check_age_s": (
                        round(now - self.panel_last_check_at, 1)
                        if self.panel_last_check_at is not None
                        else None
                    ),
                    "last_seen_age_s": (
                        round(now - self.panel_last_seen_at, 1)
                        if self.panel_last_seen_at is not None
                        else None
                    ),
                    "last_udp_age_s": (
                        round(now - self.panel_last_udp_at, 2)
                        if self.panel_last_udp_at is not None
                        else None
                    ),
                    "last_error": self.panel_last_error,
                    "frames_sent": self.frames_sent,
                    "frame_seq": self.frame_seq,
                },
                "brightness": {
                    "mode": cfg.brightness_mode,
                    "source": self.brightness_source,
                    "effective": round(self.effective_brightness, 4),
                    "effective_percent": round(self.effective_brightness * 100.0, 1),
                    "sensor_brightness": self.sensor_brightness,
                    "sensor_age_s": (
                        round(now - self.sensor_updated_at, 1)
                        if self.sensor_updated_at is not None
                        else None
                    ),
                    "sensor_updated_local": self.sensor_updated_local,
                    "sensor_min_seen": self.sensor_min_seen,
                    "sensor_max_seen": self.sensor_max_seen,
                    "sensor_history": list(self.sensor_history),
                    "auto_preview_percent": (
                        round(map_auto_brightness(cfg, self.sensor_brightness) * 100.0, 1)
                        if self.sensor_brightness is not None
                        else None
                    ),
                    "bar_setting": self.bar_brightness_setting,
                    "bar_mode": self.bar_brightness_mode,
                },
                "settings": cfg.to_public_dict(self.secrets),
            }


class SensorStreamThread(threading.Thread):
    """Cancelable background listener for Busy Bar /api/status/ws brightness updates."""

    def __init__(
        self,
        busybar_ip: str,
        busybar_token: str,
        state: BridgeState,
        stop_event: threading.Event,
    ) -> None:
        super().__init__(name="busybar-sensor-ws", daemon=True)
        self.busybar_ip = busybar_ip
        self.busybar_token = busybar_token
        self.state = state
        self.stop_event = stop_event
        self._ctl_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None

    def request_stop(self) -> None:
        """Signal shutdown and immediately cancel any in-flight WebSocket/sleep await."""
        self.stop_event.set()
        with self._ctl_lock:
            if self._loop is not None and self._task is not None and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._task.cancel)

    def run(self) -> None:
        if AsyncBusyBar is None:
            if not self.stop_event.is_set():
                self.state.record_ws_status(False, "busylib is not installed")
            return
        asyncio.run(self._runner())

    async def _runner(self) -> None:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        with self._ctl_lock:
            self._loop = loop
            self._task = task
        try:
            await self._run_loop()
        except asyncio.CancelledError:
            pass
        finally:
            with self._ctl_lock:
                self._loop = None
                self._task = None

    async def _nudge_initial_brightness(self, bb: Any) -> None:
        """Re-apply 'auto' once after WS subscribe so the bar emits its live actual_brightness."""
        await asyncio.sleep(0.5)
        if self.stop_event.is_set() or self.state.get_sensor_brightness() is not None:
            return
        try:
            await bb.display_brightness_set("auto")
            logger.info("Requested initial actual_brightness from Busy Bar (auto mode).")
        except Exception as exc:
            logger.debug("Initial brightness nudge skipped: %s", exc)

    async def _run_loop(self) -> None:
        backoff = 2.0
        while not self.stop_event.is_set():
            nudge_task: asyncio.Task[None] | None = None
            try:
                async with AsyncBusyBar(self.busybar_ip, token=self.busybar_token) as bb:
                    bar_is_auto = False
                    try:
                        info = await bb.display_brightness()
                        if not self.stop_event.is_set():
                            self.state.record_bar_brightness_setting(info.value)
                            bar_is_auto = info.value == "auto"
                    except Exception:
                        pass

                    if self.stop_event.is_set():
                        break
                    self.state.record_ws_status(True, None)
                    backoff = 2.0

                    if bar_is_auto and self.state.get_sensor_brightness() is None:
                        nudge_task = asyncio.create_task(self._nudge_initial_brightness(bb))

                    async for msg in bb.stream_status_ws():
                        if self.stop_event.is_set():
                            break
                        parsed = extract_brightness_from_ws_message(msg)
                        if parsed is not None and not self.stop_event.is_set():
                            actual, mode = parsed
                            self.state.record_sensor_brightness(actual, mode)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self.stop_event.is_set():
                    break
                self.state.record_ws_status(False, str(exc))
                await asyncio.sleep(backoff)
                backoff = min(15.0, backoff * 1.5)
            finally:
                if nudge_task is not None and not nudge_task.done():
                    nudge_task.cancel()


class SensorStreamManager:
    """Dynamically starts, stops, or reconnects SensorStreamThread on live config changes."""

    def __init__(self, state: BridgeState, global_stop: threading.Event) -> None:
        self._lock = threading.Lock()
        self._state = state
        self._global_stop = global_stop
        self._active_thread: SensorStreamThread | None = None
        self._active_ip: str | None = None

    def sync(self, config: Config) -> None:
        with self._lock:
            # Keep the WS sensor stream active whenever auto mode OR the web UI is enabled,
            # so factual light-sensor readings stay visible even in manual/schedule modes.
            want = (
                (config.brightness_mode == "auto" or config.web_enabled)
                and not self._global_stop.is_set()
            )
            if not want:
                if self._active_thread is not None:
                    self._active_thread.request_stop()
                    self._active_thread = None
                    self._active_ip = None
                    self._state.record_ws_status(False, None)
                return

            if self._active_thread is not None and self._active_ip == config.busybar_ip:
                return

            if self._active_thread is not None:
                self._active_thread.request_stop()

            thread = SensorStreamThread(
                config.busybar_ip,
                self._state.secrets.busybar_token,
                self._state,
                threading.Event(),
            )
            self._active_thread = thread
            self._active_ip = config.busybar_ip
            thread.start()

    def stop_all(self) -> None:
        with self._lock:
            if self._active_thread is not None:
                self._active_thread.request_stop()
                self._active_thread = None
                self._active_ip = None


def _wait_until(stop_event: threading.Event, wake_event: threading.Event, timeout_s: float) -> None:
    """Wait up to timeout_s seconds, waking promptly on either stop_event or wake_event."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while not stop_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        if wake_event.wait(min(remaining, 0.25)):
            wake_event.clear()
            return


class PanelMonitorThread(threading.Thread):
    """Periodic ICMP reachability check for the LED panel controller (tracks live panel_ip)."""

    def __init__(
        self,
        state: BridgeState,
        stop_event: threading.Event,
        wake_event: threading.Event,
    ) -> None:
        super().__init__(name="panel-ping-monitor", daemon=True)
        self.state = state
        self.stop_event = stop_event
        self.wake_event = wake_event

    def run(self) -> None:
        while not self.stop_event.is_set():
            cfg = self.state.get_config()
            reachable, latency_ms = check_host_ping(cfg.panel_ip)
            self.state.record_panel_ping(reachable, latency_ms)
            _, bar_latency_ms = check_host_ping(cfg.busybar_ip)
            self.state.record_busybar_ping(bar_latency_ms)
            _wait_until(self.stop_event, self.wake_event, cfg.panel_ping_interval)


def run_bridge(
    config: Config,
    secrets: Secrets | None = None,
    config_path: Path | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    if BusyBar is None:
        raise RuntimeError("busylib is required to run the Busy ReBar bridge")

    stop = stop_event or threading.Event()
    loop_wake = threading.Event()
    ping_wake = threading.Event()
    sensor_mgr_holder: list[SensorStreamManager] = []

    def _on_config_change(old_cfg: Config, new_cfg: Config) -> None:
        loop_wake.set()
        if new_cfg.panel_ip != old_cfg.panel_ip or new_cfg.busybar_ip != old_cfg.busybar_ip:
            ping_wake.set()
        if sensor_mgr_holder:
            sensor_mgr_holder[0].sync(new_cfg)
        logger.info(
            "Live config updated: mode=%s, crop=%s, %s -> %s:%s",
            new_cfg.brightness_mode,
            new_cfg.enable_crop,
            new_cfg.busybar_ip,
            new_cfg.panel_ip,
            new_cfg.panel_port,
        )

    state = BridgeState(
        config,
        secrets=secrets,
        config_path=config_path,
        on_config_change=_on_config_change,
    )
    sensor_mgr = SensorStreamManager(state, stop)
    sensor_mgr_holder.append(sensor_mgr)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    web_server: ThreadingHTTPServer | None = None
    if config.web_enabled:
        web_server = create_web_server(state, config.web_host, config.web_port)
        threading.Thread(
            target=web_server.serve_forever,
            name="busybar-web-ui",
            daemon=True,
        ).start()
        mode_str = "configurable" if config.web_allow_config_edits else "read-only"
        logger.info(
            "Web UI (%s, auth_scope=%s) listening on http://%s:%s",
            mode_str,
            config.web_auth_scope,
            config.web_host,
            config.web_port,
        )

    PanelMonitorThread(state, stop, ping_wake).start()
    sensor_mgr.sync(config)

    logger.info(
        "Starting BusyRebar bridge: %s -> %s:%s (brightness_mode=%s, dry_run=%s)",
        config.busybar_ip,
        config.panel_ip,
        config.panel_port,
        config.brightness_mode,
        config.dry_run,
    )

    def _send_udp(payload: bytes, cfg: Config) -> bool:
        if cfg.dry_run:
            return False
        try:
            sock.sendto(payload, (cfg.panel_ip, cfg.panel_port))
            return True
        except OSError as exc:
            state.record_panel_error(f"UDP send to {cfg.panel_ip}:{cfg.panel_port} failed: {exc}")
            logger.warning("Panel UDP send error (%s:%s): %s", cfg.panel_ip, cfg.panel_port, exc)
            return False

    last_off_send = 0.0
    try:
        while not stop.is_set():
            cfg = state.get_config()
            connected_ip = cfg.busybar_ip
            try:
                with BusyBar(connected_ip, token=state.secrets.busybar_token) as bb:
                    try:
                        info = bb.display_brightness()
                        state.record_bar_brightness_setting(info.value)
                    except Exception:
                        pass

                    logger.info("Connected to Busy Bar at %s.", connected_ip)
                    while not stop.is_set():
                        cfg = state.get_config()
                        if cfg.busybar_ip != connected_ip:
                            logger.info("Busy Bar IP changed to %s; reconnecting...", cfg.busybar_ip)
                            break

                        now_hour = datetime.now().hour
                        brightness, source = compute_brightness(
                            cfg, now_hour, state.get_sensor_brightness()
                        )

                        if brightness <= 0.0 and source == "off_schedule":
                            now_ts = time.time()
                            if now_ts - last_off_send >= 10.0:
                                sent = _send_udp(_BLANK_PANEL_BYTES, cfg)
                                state.record_off_frame(udp_sent=sent)
                                last_off_send = now_ts
                            _wait_until(stop, loop_wake, 1.0)
                            continue

                        last_off_send = 0.0
                        frame_data = bb.screen("front")
                        src_img = decode_source_image(frame_data, cfg)
                        panel_img = transform_source_image(src_img, cfg)
                        preview_bytes = panel_img.tobytes()
                        panel_bytes = image_to_rgb888_bytes(panel_img, brightness)
                        sent = _send_udp(panel_bytes, cfg)

                        state.record_frame(
                            panel_bytes=panel_bytes,
                            preview_bytes=preview_bytes,
                            source_bytes=src_img.resize(
                                (cfg.source_w, cfg.source_h), Image.Resampling.NEAREST
                            ).tobytes(),
                            brightness=brightness,
                            brightness_source=source,
                            udp_sent=sent,
                        )
                        _wait_until(stop, loop_wake, cfg.poll_interval)
            except Exception as exc:
                state.record_busybar_error(str(exc))
                logger.warning("Busy Bar sync error: %s", exc)
                _wait_until(stop, loop_wake, 2.0)
    finally:
        sensor_mgr.stop_all()
        ping_wake.set()
        sock.close()
        if web_server is not None:
            web_server.shutdown()
            web_server.server_close()


def main() -> None:
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logger.setLevel(logging.INFO)
    config, secrets, config_path = load_config_and_secrets()
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    run_bridge(config, secrets=secrets, config_path=config_path, stop_event=stop_event)


if __name__ == "__main__":
    main()
