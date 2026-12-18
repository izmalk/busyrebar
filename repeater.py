from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from PIL import Image

try:
    from busylib import AsyncBusyBar, BusyBar
except ImportError:  # pragma: no cover - allows importing/testing without busylib installed
    AsyncBusyBar = None  # type: ignore[assignment]
    BusyBar = None  # type: ignore[assignment]


# --- DEFAULT CONFIGURATION (override via environment variables or .env) ---
BUSYBAR_IP = "192.168.1.2"
BUSYBAR_TOKEN = "<YOUR_BUSYBAR_PIN>"
PANEL_IP = "192.168.1.3"
PANEL_PORT = 4048
POLL_INTERVAL = 0.25            # 4 FPS update rate

# Screen & Panel Dimensions
PANEL_W, PANEL_H = 64, 32       # Target LED matrix size
SOURCE_W, SOURCE_H = 72, 16     # Busy Bar raw frame capture size

# Flexibility & Layout Controls (Values = pixels to crop inward from each edge)
ENABLE_CROP = True              # True = use side crops, False = scale full width
CROP_LEFT = 3                   # Pixels to trim from the left edge (0 = no crop)
CROP_RIGHT = 5                  # Pixels to trim from the right edge (0 = no crop)
CROP_TOP = 0                    # Pixels to trim from the top edge (0 = no crop)
CROP_BOTTOM = 0                 # Pixels to trim from the bottom edge (0 = no crop)

TARGET_W = 64                   # Desired width after transformation
TARGET_H = 28                   # Target height when cropping
OFFSET_X = 0                    # Horizontal fine-tuning offset (-/+ pixels)
OFFSET_Y = 2                    # Vertical fine-tuning offset (-/+ pixels)

# Brightness Mode: "manual", "auto" (Busy Bar light sensor), or "schedule"
BRIGHTNESS_MODE = "manual"
MANUAL_BRIGHTNESS = 0.7         # Used in "manual" mode, and as initial fallback in "auto" mode

# Auto Brightness Sensitivity (maps Busy Bar actual_brightness 0..100 to panel brightness)
AUTO_BRIGHTNESS_MIN = 0.15      # Panel brightness floor (0.0..1.0)
AUTO_BRIGHTNESS_MAX = 0.85      # Panel brightness ceiling (0.0..1.0)
AUTO_SENSOR_MIN = 0             # Busy Bar brightness value mapped to AUTO_BRIGHTNESS_MIN (0..100)
AUTO_SENSOR_MAX = 100           # Busy Bar brightness value mapped to AUTO_BRIGHTNESS_MAX (0..100)
AUTO_BRIGHTNESS_GAMMA = 1.0     # Curve exponent (<1 brighter in dim light, >1 dimmer, 1.0 linear)

# Overnight / Quiet-Hours Blackout (applies to manual, auto, and schedule modes when enabled)
OFF_SCHEDULE_ENABLED = True
OFF_START_HOUR = 2              # Hour (0..23) when panel turns fully off
OFF_END_HOUR = 8                # Hour (0..23) when panel turns back on

# Optional Time-of-Day Schedule (used when BRIGHTNESS_MODE == "schedule")
EVENING_START_HOUR = 23
EVENING_BRIGHTNESS = 0.4
DAY_BRIGHTNESS = 0.7

# Read-Only Web Interface & Health Monitoring
WEB_ENABLED = True
WEB_HOST = "0.0.0.0"
WEB_PORT = 8080
WEB_ALLOWED_SUBNETS = (
    "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,"
    "::1/128,fe80::/10,fc00::/7"
)
WEB_USERNAME = ""               # Optional HTTP Basic Auth username (leave empty to disable)
WEB_PASSWORD = ""               # Optional HTTP Basic Auth password (leave empty to disable)
PANEL_PING_INTERVAL = 10.0      # Seconds between ICMP health checks to PANEL_IP
DRY_RUN = False                 # True = do not send UDP packets (useful for testing)
# --------------------------------------------------------------------------

_PING_TIME_RE = re.compile(r"time[=<]\s*([0-9.]+)\s*ms", re.IGNORECASE)
_BLANK_PANEL_BYTES = bytes(PANEL_W * PANEL_H * 3)
_BLANK_SOURCE_BYTES = bytes(SOURCE_W * SOURCE_H * 3)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def parse_allowed_subnets(raw: str) -> tuple[str, ...]:
    """Validate and normalize comma-separated CIDR ranges (or single IPs)."""
    nets: list[str] = []
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        net = ipaddress.ip_network(item, strict=False)
        nets.append(str(net))
    return tuple(nets)


def is_client_ip_allowed(client_ip: str, allowed_subnets: tuple[str, ...]) -> bool:
    """Return True if client_ip falls inside any configured CIDR subnet."""
    if not allowed_subnets:
        return False
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for cidr in allowed_subnets:
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if addr.version == net.version and addr in net:
            return True
    return False


def redact_secrets(text: str | None, *secret_values: str) -> str | None:
    """Remove any configured secret values (plain or URL-encoded) from diagnostic messages."""
    if text is None:
        return None
    sanitized = text
    for secret in secret_values:
        if not secret or secret == "<YOUR_BUSYBAR_PIN>":
            continue
        sanitized = sanitized.replace(secret, "[REDACTED]")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            sanitized = sanitized.replace(encoded, "[REDACTED]")
    return sanitized


def load_dotenv_file(path: Path) -> dict[str, str]:
    """Load simple KEY=VALUE pairs from a .env file without extra dependencies."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _env_str(env: dict[str, str], key: str, default: str) -> str:
    val = env.get(key)
    return default if val is None or val == "" else val


def _env_int(env: dict[str, str], key: str, default: int) -> int:
    val = env.get(key)
    return default if val is None or val == "" else int(val)


def _env_float(env: dict[str, str], key: str, default: float) -> float:
    val = env.get(key)
    return default if val is None or val == "" else float(val)


def _env_bool(env: dict[str, str], key: str, default: bool) -> bool:
    val = env.get(key)
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    busybar_ip: str = BUSYBAR_IP
    busybar_token: str = BUSYBAR_TOKEN
    panel_ip: str = PANEL_IP
    panel_port: int = PANEL_PORT
    poll_interval: float = POLL_INTERVAL

    panel_w: int = PANEL_W
    panel_h: int = PANEL_H
    source_w: int = SOURCE_W
    source_h: int = SOURCE_H

    enable_crop: bool = ENABLE_CROP
    crop_left: int = CROP_LEFT
    crop_right: int = CROP_RIGHT
    crop_top: int = CROP_TOP
    crop_bottom: int = CROP_BOTTOM
    target_w: int = TARGET_W
    target_h: int = TARGET_H
    offset_x: int = OFFSET_X
    offset_y: int = OFFSET_Y

    brightness_mode: str = BRIGHTNESS_MODE
    manual_brightness: float = MANUAL_BRIGHTNESS
    auto_brightness_min: float = AUTO_BRIGHTNESS_MIN
    auto_brightness_max: float = AUTO_BRIGHTNESS_MAX
    auto_sensor_min: int = AUTO_SENSOR_MIN
    auto_sensor_max: int = AUTO_SENSOR_MAX
    auto_brightness_gamma: float = AUTO_BRIGHTNESS_GAMMA

    off_schedule_enabled: bool = OFF_SCHEDULE_ENABLED
    off_start_hour: int = OFF_START_HOUR
    off_end_hour: int = OFF_END_HOUR

    evening_start_hour: int = EVENING_START_HOUR
    evening_brightness: float = EVENING_BRIGHTNESS
    day_brightness: float = DAY_BRIGHTNESS

    web_enabled: bool = WEB_ENABLED
    web_host: str = WEB_HOST
    web_port: int = WEB_PORT
    web_allowed_subnets: tuple[str, ...] = tuple(
        s.strip() for s in WEB_ALLOWED_SUBNETS.split(",") if s.strip()
    )
    web_username: str = WEB_USERNAME
    web_password: str = WEB_PASSWORD
    panel_ping_interval: float = PANEL_PING_INTERVAL
    dry_run: bool = DRY_RUN

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Config:
        merged: dict[str, str] = {}
        if env_file is None:
            env_file = Path(__file__).resolve().parent / ".env"
        merged.update(load_dotenv_file(env_file))
        merged.update(os.environ)

        mode = _env_str(merged, "BRIGHTNESS_MODE", BRIGHTNESS_MODE).strip().lower()
        if mode not in ("manual", "auto", "schedule"):
            raise ValueError(
                f"Invalid BRIGHTNESS_MODE={mode!r}; expected 'manual', 'auto', or 'schedule'"
            )

        auto_min = clamp(_env_float(merged, "AUTO_BRIGHTNESS_MIN", AUTO_BRIGHTNESS_MIN), 0.0, 1.0)
        auto_max = clamp(_env_float(merged, "AUTO_BRIGHTNESS_MAX", AUTO_BRIGHTNESS_MAX), 0.0, 1.0)
        if auto_min > auto_max:
            auto_min, auto_max = auto_max, auto_min

        sensor_min = int(clamp(_env_int(merged, "AUTO_SENSOR_MIN", AUTO_SENSOR_MIN), 0, 100))
        sensor_max = int(clamp(_env_int(merged, "AUTO_SENSOR_MAX", AUTO_SENSOR_MAX), 0, 100))
        if sensor_min > sensor_max:
            sensor_min, sensor_max = sensor_max, sensor_min

        return cls(
            busybar_ip=_env_str(merged, "BUSYBAR_IP", BUSYBAR_IP),
            busybar_token=_env_str(merged, "BUSYBAR_TOKEN", BUSYBAR_TOKEN),
            panel_ip=_env_str(merged, "PANEL_IP", PANEL_IP),
            panel_port=_env_int(merged, "PANEL_PORT", PANEL_PORT),
            poll_interval=max(0.05, _env_float(merged, "POLL_INTERVAL", POLL_INTERVAL)),
            enable_crop=_env_bool(merged, "ENABLE_CROP", ENABLE_CROP),
            crop_left=_env_int(merged, "CROP_LEFT", CROP_LEFT),
            crop_right=_env_int(merged, "CROP_RIGHT", CROP_RIGHT),
            crop_top=_env_int(merged, "CROP_TOP", CROP_TOP),
            crop_bottom=_env_int(merged, "CROP_BOTTOM", CROP_BOTTOM),
            target_w=_env_int(merged, "TARGET_W", TARGET_W),
            target_h=_env_int(merged, "TARGET_H", TARGET_H),
            offset_x=_env_int(merged, "OFFSET_X", OFFSET_X),
            offset_y=_env_int(merged, "OFFSET_Y", OFFSET_Y),
            brightness_mode=mode,
            manual_brightness=clamp(
                _env_float(merged, "MANUAL_BRIGHTNESS", MANUAL_BRIGHTNESS), 0.0, 1.0
            ),
            auto_brightness_min=auto_min,
            auto_brightness_max=auto_max,
            auto_sensor_min=sensor_min,
            auto_sensor_max=sensor_max,
            auto_brightness_gamma=max(
                0.1, _env_float(merged, "AUTO_BRIGHTNESS_GAMMA", AUTO_BRIGHTNESS_GAMMA)
            ),
            off_schedule_enabled=_env_bool(merged, "OFF_SCHEDULE_ENABLED", OFF_SCHEDULE_ENABLED),
            off_start_hour=_env_int(merged, "OFF_START_HOUR", OFF_START_HOUR) % 24,
            off_end_hour=_env_int(merged, "OFF_END_HOUR", OFF_END_HOUR) % 24,
            evening_start_hour=_env_int(merged, "EVENING_START_HOUR", EVENING_START_HOUR) % 24,
            evening_brightness=clamp(
                _env_float(merged, "EVENING_BRIGHTNESS", EVENING_BRIGHTNESS), 0.0, 1.0
            ),
            day_brightness=clamp(_env_float(merged, "DAY_BRIGHTNESS", DAY_BRIGHTNESS), 0.0, 1.0),
            web_enabled=_env_bool(merged, "WEB_ENABLED", WEB_ENABLED),
            web_host=_env_str(merged, "WEB_HOST", WEB_HOST),
            web_port=_env_int(merged, "WEB_PORT", WEB_PORT),
            web_allowed_subnets=parse_allowed_subnets(
                _env_str(merged, "WEB_ALLOWED_SUBNETS", WEB_ALLOWED_SUBNETS)
            ),
            web_username=_env_str(merged, "WEB_USERNAME", WEB_USERNAME),
            web_password=_env_str(merged, "WEB_PASSWORD", WEB_PASSWORD),
            panel_ping_interval=max(
                2.0, _env_float(merged, "PANEL_PING_INTERVAL", PANEL_PING_INTERVAL)
            ),
            dry_run=_env_bool(merged, "DRY_RUN", DRY_RUN),
        )

    def to_public_dict(self) -> dict[str, Any]:
        """Return read-only settings for the web UI with secrets masked."""
        has_token = bool(self.busybar_token) and self.busybar_token != "<YOUR_BUSYBAR_PIN>"
        return {
            "network": {
                "busybar_ip": self.busybar_ip,
                "busybar_token": "configured (hidden)" if has_token else "not configured",
                "panel_ip": self.panel_ip,
                "panel_port": self.panel_port,
                "poll_interval_s": self.poll_interval,
                "dry_run": self.dry_run,
            },
            "layout": {
                "panel_size": f"{self.panel_w}x{self.panel_h}",
                "source_size": f"{self.source_w}x{self.source_h}",
                "enable_crop": self.enable_crop,
                "crop_left": self.crop_left,
                "crop_right": self.crop_right,
                "crop_top": self.crop_top,
                "crop_bottom": self.crop_bottom,
                "target_size": f"{self.target_w}x{self.target_h}",
                "offset_x": self.offset_x,
                "offset_y": self.offset_y,
            },
            "brightness": {
                "mode": self.brightness_mode,
                "manual_brightness": self.manual_brightness,
                "auto_brightness_min": self.auto_brightness_min,
                "auto_brightness_max": self.auto_brightness_max,
                "auto_sensor_min": self.auto_sensor_min,
                "auto_sensor_max": self.auto_sensor_max,
                "auto_brightness_gamma": self.auto_brightness_gamma,
                "off_schedule_enabled": self.off_schedule_enabled,
                "off_start_hour": self.off_start_hour,
                "off_end_hour": self.off_end_hour,
                "evening_start_hour": self.evening_start_hour,
                "evening_brightness": self.evening_brightness,
                "day_brightness": self.day_brightness,
            },
            "web": {
                "enabled": self.web_enabled,
                "host": self.web_host,
                "port": self.web_port,
                "allowed_subnets": ", ".join(self.web_allowed_subnets) or "none",
                "basic_auth": "enabled" if (self.web_username and self.web_password) else "disabled",
                "panel_ping_interval_s": self.panel_ping_interval,
            },
        }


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

    span = config.auto_sensor_max - config.auto_sensor_min
    if span <= 0:
        normalized = 1.0 if sensor_brightness >= config.auto_sensor_max else 0.0
    else:
        normalized = clamp((sensor_brightness - config.auto_sensor_min) / span, 0.0, 1.0)

    curved = normalized ** max(0.1, config.auto_brightness_gamma)
    mapped = config.auto_brightness_min + curved * (
        config.auto_brightness_max - config.auto_brightness_min
    )
    return clamp(mapped, 0.0, 1.0), "auto_sensor"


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


class BridgeState:
    """Thread-safe shared telemetry and latest rendered frames for the web UI."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._lock = threading.Lock()
        self.started_at = time.time()

        self.panel_frame = _BLANK_PANEL_BYTES
        self.preview_frame = _BLANK_PANEL_BYTES
        self.source_frame = _BLANK_SOURCE_BYTES
        self.frame_seq = 0
        self.frames_sent = 0
        self._frame_times: deque[float] = deque(maxlen=20)

        self.busybar_connected = False
        self.busybar_last_frame_at: float | None = None
        self.busybar_last_error: str | None = None

        self.panel_reachable: bool | None = None
        self.panel_latency_ms: float | None = None
        self.panel_last_check_at: float | None = None
        self.panel_last_seen_at: float | None = None
        self.panel_last_udp_at: float | None = None

        self.effective_brightness = 0.0
        self.brightness_source = "initializing"
        self.sensor_brightness: int | None = None
        self.sensor_updated_at: float | None = None
        self.bar_brightness_setting: str | None = None
        self.bar_brightness_mode: str | None = None
        self.ws_connected = False
        self.ws_error: str | None = None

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

    def record_busybar_error(self, message: str) -> None:
        safe_msg = redact_secrets(message, self.config.busybar_token)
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

    def record_bar_brightness_setting(self, setting: str | None) -> None:
        with self._lock:
            self.bar_brightness_setting = setting
            if setting is not None and setting.isdigit():
                self.sensor_brightness = int(clamp(int(setting), 0, 100))
                self.sensor_updated_at = time.time()
                self.bar_brightness_mode = "manual"
            elif setting == "auto":
                self.bar_brightness_mode = "automatic"

    def record_sensor_brightness(self, actual: int, mode: str | None = None) -> None:
        with self._lock:
            self.sensor_brightness = int(clamp(actual, 0, 100))
            self.sensor_updated_at = time.time()
            if mode:
                self.bar_brightness_mode = mode

    def record_ws_status(self, connected: bool, error: str | None = None) -> None:
        safe_err = redact_secrets(error, self.config.busybar_token)
        with self._lock:
            self.ws_connected = connected
            self.ws_error = safe_err

    def get_sensor_brightness(self) -> int | None:
        with self._lock:
            return self.sensor_brightness

    def get_frame(self, mode: str) -> tuple[bytes, int, int, int, float]:
        with self._lock:
            if mode == "preview":
                return (
                    self.preview_frame,
                    self.config.panel_w,
                    self.config.panel_h,
                    self.frame_seq,
                    self.effective_brightness,
                )
            if mode == "source":
                return (
                    self.source_frame,
                    self.config.source_w,
                    self.config.source_h,
                    self.frame_seq,
                    self.effective_brightness,
                )
            return (
                self.panel_frame,
                self.config.panel_w,
                self.config.panel_h,
                self.frame_seq,
                self.effective_brightness,
            )

    def _compute_fps_unlocked(self, now: float) -> float:
        if len(self._frame_times) < 2:
            return 0.0
        if now - self._frame_times[-1] > max(3.0, self.config.poll_interval * 6):
            return 0.0
        dt = self._frame_times[-1] - self._frame_times[0]
        if dt <= 0:
            return 0.0
        return round((len(self._frame_times) - 1) / dt, 2)

    def to_status_dict(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            return {
                "timestamp": now,
                "local_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "uptime_s": round(now - self.started_at, 1),
                "readonly": True,
                "busybar": {
                    "connected": self.busybar_connected,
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
                    "frames_sent": self.frames_sent,
                    "frame_seq": self.frame_seq,
                },
                "brightness": {
                    "mode": self.config.brightness_mode,
                    "source": self.brightness_source,
                    "effective": round(self.effective_brightness, 4),
                    "effective_percent": round(self.effective_brightness * 100.0, 1),
                    "sensor_brightness": self.sensor_brightness,
                    "sensor_age_s": (
                        round(now - self.sensor_updated_at, 1)
                        if self.sensor_updated_at is not None
                        else None
                    ),
                    "bar_setting": self.bar_brightness_setting,
                    "bar_mode": self.bar_brightness_mode,
                },
                "settings": self.config.to_public_dict(),
            }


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


class SensorStreamThread(threading.Thread):
    """Background listener for Busy Bar /api/status/ws brightness updates."""

    def __init__(self, config: Config, state: BridgeState, stop_event: threading.Event) -> None:
        super().__init__(name="busybar-sensor-ws", daemon=True)
        self.config = config
        self.state = state
        self.stop_event = stop_event

    def run(self) -> None:
        if AsyncBusyBar is None:
            self.state.record_ws_status(False, "busylib is not installed")
            return
        asyncio.run(self._run_loop())

    async def _run_loop(self) -> None:
        backoff = 2.0
        while not self.stop_event.is_set():
            try:
                async with AsyncBusyBar(
                    self.config.busybar_ip, token=self.config.busybar_token
                ) as bb:
                    try:
                        info = await bb.display_brightness()
                        self.state.record_bar_brightness_setting(info.value)
                    except Exception:
                        pass

                    self.state.record_ws_status(True, None)
                    backoff = 2.0

                    async for msg in bb.stream_status_ws():
                        if self.stop_event.is_set():
                            break
                        parsed = extract_brightness_from_ws_message(msg)
                        if parsed is not None:
                            actual, mode = parsed
                            self.state.record_sensor_brightness(actual, mode)
            except Exception as exc:
                self.state.record_ws_status(False, str(exc))
                if self.stop_event.is_set():
                    break
                await asyncio.sleep(backoff)
                backoff = min(15.0, backoff * 1.5)


class PanelMonitorThread(threading.Thread):
    """Periodic ICMP reachability check for the LED panel controller."""

    def __init__(self, config: Config, state: BridgeState, stop_event: threading.Event) -> None:
        super().__init__(name="panel-ping-monitor", daemon=True)
        self.config = config
        self.state = state
        self.stop_event = stop_event

    def run(self) -> None:
        while not self.stop_event.is_set():
            reachable, latency_ms = check_host_ping(self.config.panel_ip)
            self.state.record_panel_ping(reachable, latency_ms)
            self.stop_event.wait(self.config.panel_ping_interval)


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Busy ReBar Monitor</title>
<style>
  :root {
    --bg: #0d1117;
    --card: #161b22;
    --border: #2a313c;
    --text: #e6edf3;
    --muted: #8b949e;
    --ok: #3fb950;
    --warn: #d29922;
    --err: #f85149;
    --accent: #58a6ff;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    padding: 20px;
  }
  .wrap { max-width: 980px; margin: 0 auto; }
  header {
    display: flex; flex-wrap: wrap; align-items: center;
    justify-content: space-between; gap: 12px; margin-bottom: 18px;
  }
  h1 { margin: 0; font-size: 1.35rem; letter-spacing: 0.02em; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 0.78rem;
    background: #1f2630; border: 1px solid var(--border); color: var(--muted);
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
  .dot.warn { background: var(--warn); }
  .dot.err { background: var(--err); box-shadow: 0 0 8px var(--err); }
  .grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 14px; margin-bottom: 16px;
  }
  .card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 10px; padding: 16px;
  }
  .card h2 {
    margin: 0 0 12px; font-size: 0.9rem; text-transform: uppercase;
    letter-spacing: 0.06em; color: var(--muted);
    display: flex; align-items: center; justify-content: space-between;
  }
  .kv {
    display: flex; justify-content: space-between; gap: 10px;
    padding: 5px 0; border-bottom: 1px solid #21262d; font-size: 0.88rem;
  }
  .kv:last-child { border-bottom: none; }
  .kv span:first-child { color: var(--muted); }
  .kv span:last-child { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; text-align: right; }
  .matrix-wrap {
    display: flex; flex-direction: column; align-items: center; gap: 12px;
  }
  .bezel {
    background: #050608; padding: 14px; border-radius: 12px;
    border: 2px solid #262c36; box-shadow: inset 0 0 24px #000;
    width: 100%; max-width: 760px; display: flex; justify-content: center;
  }
  canvas {
    width: 100%; height: auto; image-rendering: pixelated;
    background: #07080a; border-radius: 4px;
  }
  .controls {
    display: flex; flex-wrap: wrap; gap: 8px; justify-content: center;
  }
  button.tab {
    background: #1f2630; color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 12px; font-size: 0.82rem; cursor: pointer;
  }
  button.tab.active {
    background: var(--accent); color: #08101c; border-color: var(--accent); font-weight: 600;
  }
  .settings-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px;
  }
  .settings-group h3 {
    margin: 0 0 8px; font-size: 0.8rem; color: var(--accent);
    text-transform: uppercase; letter-spacing: 0.05em;
  }
  .err-box {
    margin-top: 8px; padding: 8px 10px; border-radius: 6px;
    background: rgba(248, 81, 73, 0.12); border: 1px solid rgba(248, 81, 73, 0.4);
    color: #ffa198; font-size: 0.8rem; font-family: monospace; word-break: break-word;
    display: none;
  }
  footer {
    margin-top: 16px; text-align: center; color: var(--muted); font-size: 0.78rem;
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Busy ReBar Bridge</h1>
    <div style="display:flex; gap:8px; flex-wrap:wrap;">
      <span class="badge">Read-Only Dashboard</span>
      <span class="badge" id="hdr-time">--</span>
    </div>
  </header>

  <div class="card" style="margin-bottom:16px;">
    <h2>
      <span>Live LED Screen Preview</span>
      <span id="frame-meta" style="font-size:0.78rem; font-weight:400; text-transform:none;">--</span>
    </h2>
    <div class="matrix-wrap">
      <div class="bezel">
        <canvas id="led-canvas" width="768" height="384"></canvas>
      </div>
      <div class="controls">
        <button class="tab active" data-mode="panel">Panel Output (64x32)</button>
        <button class="tab" data-mode="preview">Full-Brightness Preview (64x32)</button>
        <button class="tab" data-mode="source">Busy Bar Source (72x16)</button>
      </div>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <h2><span>LED Panel Controller</span><span id="panel-pill" class="badge"><span class="dot warn"></span>Checking</span></h2>
      <div class="kv"><span>Address</span><span id="panel-addr">--</span></div>
      <div class="kv"><span>Ping Latency</span><span id="panel-lat">--</span></div>
      <div class="kv"><span>Last UDP Sent</span><span id="panel-udp">--</span></div>
      <div class="kv"><span>Frames Sent</span><span id="panel-count">--</span></div>
    </div>

    <div class="card">
      <h2><span>Busy Bar Source</span><span id="bar-pill" class="badge"><span class="dot warn"></span>Checking</span></h2>
      <div class="kv"><span>Address</span><span id="bar-addr">--</span></div>
      <div class="kv"><span>Capture Rate</span><span id="bar-fps">--</span></div>
      <div class="kv"><span>Last Frame</span><span id="bar-age">--</span></div>
      <div class="kv"><span>Sensor Stream (WS)</span><span id="bar-ws">--</span></div>
      <div class="err-box" id="bar-err"></div>
    </div>

    <div class="card">
      <h2><span>Brightness</span><span id="bright-mode" class="badge">--</span></h2>
      <div class="kv"><span>Effective Output</span><span id="bright-eff">--</span></div>
      <div class="kv"><span>Active Source</span><span id="bright-src">--</span></div>
      <div class="kv"><span>Busy Bar Sensor</span><span id="bright-sensor">--</span></div>
      <div class="kv"><span>Off Schedule</span><span id="bright-off">--</span></div>
    </div>
  </div>

  <div class="card">
    <h2><span>Current Configuration</span><span class="badge">Read-Only</span></h2>
    <div class="settings-grid" id="settings-grid"></div>
  </div>

  <footer>
    Auto-refreshing status &amp; frame preview &bull; Uptime: <span id="uptime">--</span>
  </footer>
</div>

<script>
const canvas = document.getElementById("led-canvas");
const ctx = canvas.getContext("2d");
let viewMode = "panel";

document.querySelectorAll("button.tab").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("button.tab").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    viewMode = btn.dataset.mode;
    refreshFrame();
  });
});

function setPill(el, kind, text) {
  el.innerHTML = `<span class="dot ${kind}"></span>${text}`;
}

function fmtAge(sec) {
  if (sec === null || sec === undefined) return "never";
  if (sec < 1) return `${Math.round(sec * 1000)} ms ago`;
  if (sec < 60) return `${sec.toFixed(1)} s ago`;
  return `${Math.floor(sec / 60)}m ${Math.round(sec % 60)}s ago`;
}

function fmtUptime(sec) {
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = Math.floor(sec % 60);
  return `${h}h ${m}m ${s}s`;
}

function renderSettings(settings) {
  const grid = document.getElementById("settings-grid");
  grid.innerHTML = "";
  for (const [group, entries] of Object.entries(settings)) {
    const div = document.createElement("div");
    div.className = "settings-group";
    const h3 = document.createElement("h3");
    h3.textContent = group;
    div.appendChild(h3);
    for (const [k, v] of Object.entries(entries)) {
      const row = document.createElement("div");
      row.className = "kv";
      const ks = document.createElement("span");
      ks.textContent = k;
      const vs = document.createElement("span");
      vs.textContent = String(v);
      row.append(ks, vs);
      div.appendChild(row);
    }
    grid.appendChild(div);
  }
}

function drawMatrix(bytes, w, h) {
  const pitch = 12;
  const radius = 4.4;
  if (canvas.width !== w * pitch || canvas.height !== h * pitch) {
    canvas.width = w * pitch;
    canvas.height = h * pitch;
  }
  ctx.fillStyle = "#07080a";
  ctx.fillRect(0, 0, canvas.width, canvas.height);

  let idx = 0;
  for (let y = 0; y < h; y++) {
    const cy = y * pitch + pitch / 2;
    for (let x = 0; x < w; x++) {
      const r = bytes[idx++];
      const g = bytes[idx++];
      const b = bytes[idx++];
      const cx = x * pitch + pitch / 2;
      ctx.fillStyle = (r === 0 && g === 0 && b === 0)
        ? "#14181f"
        : `rgb(${r},${g},${b})`;
      ctx.beginPath();
      ctx.arc(cx, cy, radius, 0, Math.PI * 2);
      ctx.fill();
    }
  }
}

async function refreshStatus() {
  try {
    const res = await fetch("/api/status", { cache: "no-store" });
    if (!res.ok) return;
    const d = await res.json();

    document.getElementById("hdr-time").textContent = d.local_time;
    document.getElementById("uptime").textContent = fmtUptime(d.uptime_s);

    const pPill = document.getElementById("panel-pill");
    if (d.panel.reachable === true) setPill(pPill, "ok", "Active");
    else if (d.panel.reachable === false) setPill(pPill, "err", "Offline");
    else setPill(pPill, "warn", "Checking");

    document.getElementById("panel-addr").textContent =
      `${d.settings.network.panel_ip}:${d.settings.network.panel_port}`;
    document.getElementById("panel-lat").textContent =
      d.panel.latency_ms !== null ? `${d.panel.latency_ms} ms` : "--";
    document.getElementById("panel-udp").textContent =
      d.settings.network.dry_run ? "dry-run (disabled)" : fmtAge(d.panel.last_udp_age_s);
    document.getElementById("panel-count").textContent = String(d.panel.frames_sent);

    const bPill = document.getElementById("bar-pill");
    if (d.busybar.connected) setPill(bPill, "ok", "Connected");
    else if (d.busybar.last_error) setPill(bPill, "err", "Error");
    else setPill(bPill, "warn", "Connecting");

    document.getElementById("bar-addr").textContent = d.settings.network.busybar_ip;
    document.getElementById("bar-fps").textContent = `${d.busybar.fps} fps`;
    document.getElementById("bar-age").textContent = fmtAge(d.busybar.last_frame_age_s);
    document.getElementById("bar-ws").textContent =
      d.brightness.mode !== "auto" ? "n/a (manual)" : (d.busybar.ws_connected ? "connected" : "reconnecting");

    const errBox = document.getElementById("bar-err");
    if (d.busybar.last_error) {
      errBox.textContent = d.busybar.last_error;
      errBox.style.display = "block";
    } else {
      errBox.style.display = "none";
    }

    document.getElementById("bright-mode").textContent = d.brightness.mode;
    document.getElementById("bright-eff").textContent = `${d.brightness.effective_percent}%`;
    document.getElementById("bright-src").textContent = d.brightness.source;
    document.getElementById("bright-sensor").textContent =
      d.brightness.sensor_brightness !== null
        ? `${d.brightness.sensor_brightness}/100 (${fmtAge(d.brightness.sensor_age_s)})`
        : (d.brightness.bar_setting ? `bar=${d.brightness.bar_setting} (awaiting change)` : "--");
    const bs = d.settings.brightness;
    document.getElementById("bright-off").textContent = bs.off_schedule_enabled
      ? `${String(bs.off_start_hour).padStart(2,"0")}:00 - ${String(bs.off_end_hour).padStart(2,"0")}:00`
      : "disabled";

    renderSettings(d.settings);
  } catch (_) {}
}

async function refreshFrame() {
  try {
    const res = await fetch(`/api/frame.rgb?mode=${viewMode}`, { cache: "no-store" });
    if (!res.ok) return;
    const w = parseInt(res.headers.get("X-Width") || "64", 10);
    const h = parseInt(res.headers.get("X-Height") || "32", 10);
    const seq = res.headers.get("X-Frame-Seq") || "0";
    const bright = res.headers.get("X-Brightness") || "0";
    const buf = new Uint8Array(await res.arrayBuffer());
    if (buf.length === w * h * 3) {
      drawMatrix(buf, w, h);
      document.getElementById("frame-meta").textContent =
        `${w}x${h} • frame #${seq} • brightness ${Math.round(parseFloat(bright) * 100)}%`;
    }
  } catch (_) {}
}

refreshStatus();
refreshFrame();
setInterval(refreshStatus, 1000);
setInterval(refreshFrame, 350);
</script>
</body>
</html>
"""


def create_web_server(state: BridgeState, host: str, port: int) -> ThreadingHTTPServer:
    """Create the hardened read-only HTTP server exposing the dashboard and JSON/RGB endpoints."""
    allowed_subnets = state.config.web_allowed_subnets
    auth_user = state.config.web_username
    auth_pass = state.config.web_password
    require_auth = bool(auth_user and auth_pass)

    class Handler(BaseHTTPRequestHandler):
        def version_string(self) -> str:
            return "BusyReBar"

        def setup(self) -> None:
            self.request.settimeout(5.0)
            super().setup()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(
            self,
            payload: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
            status: int = HTTPStatus.OK,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "connect-src 'self'; img-src 'none'; frame-ancestors 'none'",
            )
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        def _check_access(self) -> bool:
            client_ip = self.client_address[0] if self.client_address else ""
            if not is_client_ip_allowed(client_ip, allowed_subnets):
                self._send_bytes(
                    json.dumps({"error": "forbidden"}).encode("utf-8"),
                    "application/json; charset=utf-8",
                    status=HTTPStatus.FORBIDDEN,
                )
                return False

            if require_auth:
                header = self.headers.get("Authorization", "")
                if not header.startswith("Basic "):
                    self._send_bytes(
                        json.dumps({"error": "authentication required"}).encode("utf-8"),
                        "application/json; charset=utf-8",
                        extra_headers={"WWW-Authenticate": 'Basic realm="Busy ReBar"'},
                        status=HTTPStatus.UNAUTHORIZED,
                    )
                    return False
                try:
                    decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
                    user, password = decoded.split(":", 1)
                except Exception:
                    user, password = "", ""
                user_ok = secrets.compare_digest(user, auth_user)
                pass_ok = secrets.compare_digest(password, auth_pass)
                if not (user_ok and pass_ok):
                    self._send_bytes(
                        json.dumps({"error": "invalid credentials"}).encode("utf-8"),
                        "application/json; charset=utf-8",
                        extra_headers={"WWW-Authenticate": 'Basic realm="Busy ReBar"'},
                        status=HTTPStatus.UNAUTHORIZED,
                    )
                    return False
            return True

        def do_GET(self) -> None:
            if not self._check_access():
                return

            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_bytes(
                    DASHBOARD_HTML.encode("utf-8"),
                    "text/html; charset=utf-8",
                )
                return

            if parsed.path == "/api/status":
                body = json.dumps(state.to_status_dict(), indent=2).encode("utf-8")
                self._send_bytes(body, "application/json; charset=utf-8")
                return

            if parsed.path == "/api/frame.rgb":
                qs = parse_qs(parsed.query)
                mode = qs.get("mode", ["panel"])[0]
                if mode not in ("panel", "preview", "source"):
                    mode = "panel"
                frame_bytes, w, h, seq, bright = state.get_frame(mode)
                self._send_bytes(
                    frame_bytes,
                    "application/octet-stream",
                    extra_headers={
                        "X-Width": str(w),
                        "X-Height": str(h),
                        "X-Frame-Seq": str(seq),
                        "X-Brightness": f"{bright:.4f}",
                    },
                )
                return

            self._send_bytes(
                json.dumps({"error": "not found"}).encode("utf-8"),
                "application/json; charset=utf-8",
                status=HTTPStatus.NOT_FOUND,
            )

    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return ReusableThreadingHTTPServer((host, port), Handler)


def run_bridge(config: Config, stop_event: threading.Event | None = None) -> None:
    if BusyBar is None:
        raise RuntimeError("busylib is required to run the Busy ReBar bridge")

    stop = stop_event or threading.Event()
    state = BridgeState(config)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    web_server: ThreadingHTTPServer | None = None
    if config.web_enabled:
        web_server = create_web_server(state, config.web_host, config.web_port)
        threading.Thread(
            target=web_server.serve_forever,
            name="busybar-web-ui",
            daemon=True,
        ).start()
        print(f"Read-only web UI listening on http://{config.web_host}:{config.web_port}")

    PanelMonitorThread(config, state, stop).start()
    if config.brightness_mode == "auto":
        SensorStreamThread(config, state, stop).start()

    print(
        f"Starting BusyRebar bridge: {config.busybar_ip} -> "
        f"{config.panel_ip}:{config.panel_port} "
        f"(brightness_mode={config.brightness_mode}, dry_run={config.dry_run})"
    )

    last_off_send = 0.0
    try:
        while not stop.is_set():
            try:
                with BusyBar(config.busybar_ip, token=config.busybar_token) as bb:
                    try:
                        info = bb.display_brightness()
                        state.record_bar_brightness_setting(info.value)
                    except Exception:
                        pass

                    print(f"Connected to Busy Bar at {config.busybar_ip}.")
                    while not stop.is_set():
                        now_hour = datetime.now().hour
                        brightness, source = compute_brightness(
                            config, now_hour, state.get_sensor_brightness()
                        )

                        if brightness <= 0.0 and source == "off_schedule":
                            now_ts = time.time()
                            if now_ts - last_off_send >= 10.0:
                                if not config.dry_run:
                                    sock.sendto(_BLANK_PANEL_BYTES, (config.panel_ip, config.panel_port))
                                state.record_off_frame(udp_sent=not config.dry_run)
                                last_off_send = now_ts
                            stop.wait(1.0)
                            continue

                        frame_data = bb.screen("front")
                        src_img = decode_source_image(frame_data, config)
                        panel_img = transform_source_image(src_img, config)
                        preview_bytes = panel_img.tobytes()
                        panel_bytes = image_to_rgb888_bytes(panel_img, brightness)

                        if not config.dry_run:
                            sock.sendto(panel_bytes, (config.panel_ip, config.panel_port))

                        state.record_frame(
                            panel_bytes=panel_bytes,
                            preview_bytes=preview_bytes,
                            source_bytes=src_img.resize(
                                (config.source_w, config.source_h), Image.Resampling.NEAREST
                            ).tobytes(),
                            brightness=brightness,
                            brightness_source=source,
                            udp_sent=not config.dry_run,
                        )
                        stop.wait(config.poll_interval)
            except Exception as exc:
                state.record_busybar_error(str(exc))
                print(f"Sync error: {exc}")
                stop.wait(2.0)
    finally:
        sock.close()
        if web_server is not None:
            web_server.shutdown()
            web_server.server_close()


def main() -> None:
    config = Config.from_env()
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    run_bridge(config, stop_event)


if __name__ == "__main__":
    main()
