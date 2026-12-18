from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any
from urllib.parse import quote

import yaml


PANEL_W, PANEL_H = 64, 32
SOURCE_W, SOURCE_H = 72, 16

DEFAULT_ALLOWED_SUBNETS = (
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "::1/128",
    "fe80::/10",
    "fc00::/7",
)

_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
_VALID_MODES = ("manual", "auto", "schedule")
_VALID_AUTH_SCOPES = ("none", "write", "all")
_EDITABLE_SECTIONS = ("network", "layout", "brightness")


class ConfigValidationError(ValueError):
    """Raised when configuration fields fail schema or range validation."""

    def __init__(self, errors: dict[str, str]) -> None:
        self.errors = errors
        summary = "; ".join(f"{k}: {v}" for k, v in errors.items())
        super().__init__(f"Invalid configuration: {summary}")


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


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


def parse_allowed_subnets(raw: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Validate and normalize CIDR ranges from either a comma-separated string or sequence."""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    nets: list[str] = []
    for entry in items:
        item = str(entry).strip()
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


@dataclass(frozen=True)
class Secrets:
    """Sensitive credentials loaded from .env / environment variables only."""

    busybar_token: str = "<YOUR_BUSYBAR_PIN>"
    web_username: str = ""
    web_password: str = ""

    @property
    def has_busybar_token(self) -> bool:
        return bool(self.busybar_token) and self.busybar_token != "<YOUR_BUSYBAR_PIN>"

    @property
    def has_web_auth(self) -> bool:
        return bool(self.web_username and self.web_password)

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Secrets:
        merged = _load_merged_env(env_file)
        return cls(
            busybar_token=_env_str(merged, "BUSYBAR_TOKEN", "<YOUR_BUSYBAR_PIN>"),
            web_username=_env_str(merged, "WEB_USERNAME", ""),
            web_password=_env_str(merged, "WEB_PASSWORD", ""),
        )


@dataclass(frozen=True)
class Config:
    """Shareable, non-secret runtime configuration backed by config.yaml."""

    # Network
    busybar_ip: str = "192.168.1.2"
    panel_ip: str = "192.168.1.3"
    panel_port: int = 4048
    poll_interval: float = 0.25
    dry_run: bool = False

    # Fixed hardware dimensions
    panel_w: int = PANEL_W
    panel_h: int = PANEL_H
    source_w: int = SOURCE_W
    source_h: int = SOURCE_H

    # Layout / scaling
    enable_crop: bool = True
    crop_left: int = 3
    crop_right: int = 5
    crop_top: int = 0
    crop_bottom: int = 0
    target_w: int = 64
    target_h: int = 28
    offset_x: int = 0
    offset_y: int = 2

    # Brightness
    brightness_mode: str = "manual"
    manual_brightness: float = 0.7
    auto_brightness_min: float = 0.15
    auto_brightness_max: float = 0.85
    auto_sensor_min: int = 0
    auto_sensor_max: int = 100
    auto_brightness_gamma: float = 1.0
    off_schedule_enabled: bool = True
    off_start_hour: int = 2
    off_end_hour: int = 8
    evening_start_hour: int = 23
    evening_brightness: float = 0.4
    day_brightness: float = 0.7

    # Web server & security (non-editable via HTTP to prevent self-lockout)
    web_enabled: bool = True
    web_allow_config_edits: bool = True
    web_auth_scope: str = "none"  # "none" | "write" | "all"
    web_host: str = "0.0.0.0"
    web_port: int = 8080
    web_allowed_subnets: tuple[str, ...] = DEFAULT_ALLOWED_SUBNETS
    panel_ping_interval: float = 10.0

    def to_yaml_dict(self) -> dict[str, Any]:
        """Serialize to the canonical nested YAML/JSON config structure."""
        return {
            "network": {
                "busybar_ip": self.busybar_ip,
                "panel_ip": self.panel_ip,
                "panel_port": self.panel_port,
                "poll_interval": self.poll_interval,
                "dry_run": self.dry_run,
            },
            "layout": {
                "enable_crop": self.enable_crop,
                "crop_left": self.crop_left,
                "crop_right": self.crop_right,
                "crop_top": self.crop_top,
                "crop_bottom": self.crop_bottom,
                "target_w": self.target_w,
                "target_h": self.target_h,
                "offset_x": self.offset_x,
                "offset_y": self.offset_y,
            },
            "brightness": {
                "mode": self.brightness_mode,
                "manual": self.manual_brightness,
                "auto": {
                    "min": self.auto_brightness_min,
                    "max": self.auto_brightness_max,
                    "sensor_min": self.auto_sensor_min,
                    "sensor_max": self.auto_sensor_max,
                    "gamma": self.auto_brightness_gamma,
                },
                "off_schedule": {
                    "enabled": self.off_schedule_enabled,
                    "start_hour": self.off_start_hour,
                    "end_hour": self.off_end_hour,
                },
                "schedule": {
                    "evening_start_hour": self.evening_start_hour,
                    "evening_brightness": self.evening_brightness,
                    "day_brightness": self.day_brightness,
                },
            },
            "web": {
                "enabled": self.web_enabled,
                "allow_config_edits": self.web_allow_config_edits,
                "auth_scope": self.web_auth_scope,
                "host": self.web_host,
                "port": self.web_port,
                "allowed_subnets": list(self.web_allowed_subnets),
                "panel_ping_interval": self.panel_ping_interval,
            },
        }

    def to_editable_dict(self) -> dict[str, Any]:
        """Return only the sections editable from the web interface."""
        full = self.to_yaml_dict()
        return {section: full[section] for section in _EDITABLE_SECTIONS}

    def to_public_dict(self, secrets: Secrets | None = None) -> dict[str, Any]:
        """Return safe read-only summary for /api/status (never contains secrets)."""
        sec = secrets or Secrets()
        data = self.to_yaml_dict()
        data["hardware"] = {
            "panel_size": f"{self.panel_w}x{self.panel_h}",
            "source_size": f"{self.source_w}x{self.source_h}",
        }
        data["secrets"] = {
            "busybar_token": "configured (hidden)" if sec.has_busybar_token else "not configured",
            "web_basic_auth": "configured" if sec.has_web_auth else "not configured",
        }
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> Config:
        """Validate and construct a Config from a nested YAML/JSON dictionary."""
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConfigValidationError({"config": "must be a mapping/object"})

        defaults = cls().to_yaml_dict()
        errors: dict[str, str] = {}

        network = _section(raw, "network", defaults["network"], errors)
        layout = _section(raw, "layout", defaults["layout"], errors)
        brightness = _section(raw, "brightness", defaults["brightness"], errors)
        web = _section(raw, "web", defaults["web"], errors)

        auto_cfg = _section(brightness, "auto", defaults["brightness"]["auto"], errors, "brightness")
        off_cfg = _section(
            brightness, "off_schedule", defaults["brightness"]["off_schedule"], errors, "brightness"
        )
        sched_cfg = _section(
            brightness, "schedule", defaults["brightness"]["schedule"], errors, "brightness"
        )

        # Network
        busybar_ip = _check_host(network.get("busybar_ip"), "network.busybar_ip", errors)
        panel_ip = _check_host(network.get("panel_ip"), "network.panel_ip", errors)
        panel_port = _check_int(network.get("panel_port"), "network.panel_port", 1, 65535, errors)
        poll_interval = _check_float(
            network.get("poll_interval"), "network.poll_interval", 0.05, 60.0, errors
        )
        dry_run = _check_bool(network.get("dry_run"), "network.dry_run", errors)

        # Layout
        enable_crop = _check_bool(layout.get("enable_crop"), "layout.enable_crop", errors)
        crop_left = _check_int(layout.get("crop_left"), "layout.crop_left", 0, SOURCE_W - 1, errors)
        crop_right = _check_int(
            layout.get("crop_right"), "layout.crop_right", 0, SOURCE_W - 1, errors
        )
        crop_top = _check_int(layout.get("crop_top"), "layout.crop_top", 0, SOURCE_H - 1, errors)
        crop_bottom = _check_int(
            layout.get("crop_bottom"), "layout.crop_bottom", 0, SOURCE_H - 1, errors
        )
        target_w = _check_int(layout.get("target_w"), "layout.target_w", 1, PANEL_W, errors)
        target_h = _check_int(layout.get("target_h"), "layout.target_h", 1, PANEL_H, errors)
        offset_x = _check_int(layout.get("offset_x"), "layout.offset_x", -PANEL_W, PANEL_W, errors)
        offset_y = _check_int(layout.get("offset_y"), "layout.offset_y", -PANEL_H, PANEL_H, errors)

        if crop_left + crop_right >= SOURCE_W:
            errors["layout.crop_left"] = (
                f"crop_left + crop_right must be less than {SOURCE_W}"
            )
        if crop_top + crop_bottom >= SOURCE_H:
            errors["layout.crop_top"] = (
                f"crop_top + crop_bottom must be less than {SOURCE_H}"
            )

        # Brightness
        mode = _check_choice(brightness.get("mode"), "brightness.mode", _VALID_MODES, errors)
        manual = _check_float(brightness.get("manual"), "brightness.manual", 0.0, 1.0, errors)
        auto_min = _check_float(auto_cfg.get("min"), "brightness.auto.min", 0.0, 1.0, errors)
        auto_max = _check_float(auto_cfg.get("max"), "brightness.auto.max", 0.0, 1.0, errors)
        sensor_min = _check_int(
            auto_cfg.get("sensor_min"), "brightness.auto.sensor_min", 0, 100, errors
        )
        sensor_max = _check_int(
            auto_cfg.get("sensor_max"), "brightness.auto.sensor_max", 0, 100, errors
        )
        gamma = _check_float(auto_cfg.get("gamma"), "brightness.auto.gamma", 0.1, 5.0, errors)

        if auto_min > auto_max:
            errors["brightness.auto.min"] = "must be less than or equal to brightness.auto.max"
        if sensor_min > sensor_max:
            errors["brightness.auto.sensor_min"] = (
                "must be less than or equal to brightness.auto.sensor_max"
            )

        off_enabled = _check_bool(
            off_cfg.get("enabled"), "brightness.off_schedule.enabled", errors
        )
        off_start = _check_int(
            off_cfg.get("start_hour"), "brightness.off_schedule.start_hour", 0, 23, errors
        )
        off_end = _check_int(
            off_cfg.get("end_hour"), "brightness.off_schedule.end_hour", 0, 23, errors
        )

        evening_start = _check_int(
            sched_cfg.get("evening_start_hour"),
            "brightness.schedule.evening_start_hour",
            0,
            23,
            errors,
        )
        evening_b = _check_float(
            sched_cfg.get("evening_brightness"),
            "brightness.schedule.evening_brightness",
            0.0,
            1.0,
            errors,
        )
        day_b = _check_float(
            sched_cfg.get("day_brightness"),
            "brightness.schedule.day_brightness",
            0.0,
            1.0,
            errors,
        )

        # Web
        web_enabled = _check_bool(web.get("enabled"), "web.enabled", errors)
        allow_edits = _check_bool(
            web.get("allow_config_edits"), "web.allow_config_edits", errors
        )
        auth_scope = _check_choice(
            web.get("auth_scope"), "web.auth_scope", _VALID_AUTH_SCOPES, errors
        )
        web_host = _check_host(web.get("host"), "web.host", errors)
        web_port = _check_int(web.get("port"), "web.port", 1, 65535, errors)
        ping_interval = _check_float(
            web.get("panel_ping_interval"), "web.panel_ping_interval", 2.0, 3600.0, errors
        )

        raw_subnets = web.get("allowed_subnets")
        allowed_subnets: tuple[str, ...] = DEFAULT_ALLOWED_SUBNETS
        if isinstance(raw_subnets, (str, list, tuple)):
            try:
                allowed_subnets = parse_allowed_subnets(raw_subnets)
            except ValueError as exc:
                errors["web.allowed_subnets"] = str(exc)
        else:
            errors["web.allowed_subnets"] = "must be a list of CIDR strings"

        if errors:
            raise ConfigValidationError(errors)

        return cls(
            busybar_ip=busybar_ip,
            panel_ip=panel_ip,
            panel_port=panel_port,
            poll_interval=round(poll_interval, 4),
            dry_run=dry_run,
            enable_crop=enable_crop,
            crop_left=crop_left,
            crop_right=crop_right,
            crop_top=crop_top,
            crop_bottom=crop_bottom,
            target_w=target_w,
            target_h=target_h,
            offset_x=offset_x,
            offset_y=offset_y,
            brightness_mode=mode,
            manual_brightness=round(manual, 4),
            auto_brightness_min=round(auto_min, 4),
            auto_brightness_max=round(auto_max, 4),
            auto_sensor_min=sensor_min,
            auto_sensor_max=sensor_max,
            auto_brightness_gamma=round(gamma, 4),
            off_schedule_enabled=off_enabled,
            off_start_hour=off_start,
            off_end_hour=off_end,
            evening_start_hour=evening_start,
            evening_brightness=round(evening_b, 4),
            day_brightness=round(day_b, 4),
            web_enabled=web_enabled,
            web_allow_config_edits=allow_edits,
            web_auth_scope=auth_scope,
            web_host=web_host,
            web_port=web_port,
            web_allowed_subnets=allowed_subnets,
            panel_ping_interval=round(ping_interval, 2),
        )


def merge_editable_update(current: Config, patch: Any) -> Config:
    """Apply a partial or full editable config update from the web API and validate it."""
    if not isinstance(patch, dict) or not patch:
        raise ConfigValidationError({"body": "must be a non-empty JSON object"})

    errors: dict[str, str] = {}
    for key in patch:
        if key == "web":
            errors["web"] = "web settings are not editable via HTTP; edit config.yaml and restart"
        elif key not in _EDITABLE_SECTIONS:
            errors[key] = f"unknown or non-editable section (allowed: {', '.join(_EDITABLE_SECTIONS)})"
    if errors:
        raise ConfigValidationError(errors)

    merged = current.to_yaml_dict()
    _deep_merge_strict(merged, patch, errors)
    if errors:
        raise ConfigValidationError(errors)
    return Config.from_dict(merged)


def save_config_yaml(config: Config, path: Path) -> None:
    """Atomically persist config to YAML with owner-only permissions (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# Busy ReBar configuration (safe to share; keep secrets in .env)\n"
        "# Web UI edits update network, layout, and brightness sections automatically.\n"
    )
    rendered = header + yaml.safe_dump(
        config.to_yaml_dict(),
        sort_keys=False,
        default_flow_style=False,
    )

    fd, tmp_name = tempfile.mkstemp(prefix=".config.", suffix=".yaml.tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_config_and_secrets(
    config_path: Path | None = None,
    env_file: Path | None = None,
) -> tuple[Config, Secrets, Path]:
    """
    Load Secrets from .env/environment and Config from config.yaml.

    If config.yaml does not exist yet, falls back to built-in defaults (plus any legacy
    non-secret env vars so existing .env-only setups keep working until config.yaml is saved).
    """
    base_dir = Path(__file__).resolve().parent
    resolved_env = env_file if env_file is not None else base_dir / ".env"
    merged_env = _load_merged_env(resolved_env)

    secrets = Secrets(
        busybar_token=_env_str(merged_env, "BUSYBAR_TOKEN", "<YOUR_BUSYBAR_PIN>"),
        web_username=_env_str(merged_env, "WEB_USERNAME", ""),
        web_password=_env_str(merged_env, "WEB_PASSWORD", ""),
    )

    if config_path is not None:
        resolved_cfg = config_path
    else:
        env_cfg = _env_str(merged_env, "CONFIG_PATH", "")
        resolved_cfg = Path(env_cfg) if env_cfg else base_dir / "config.yaml"

    if resolved_cfg.is_file():
        try:
            loaded = yaml.safe_load(resolved_cfg.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigValidationError({"config.yaml": f"invalid YAML syntax: {exc}"}) from exc
        config = Config.from_dict(loaded if loaded is not None else {})
    else:
        config = _config_from_legacy_env(merged_env)

    return config, secrets, resolved_cfg


def _load_merged_env(env_file: Path | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_file is not None:
        merged.update(load_dotenv_file(env_file))
    merged.update(os.environ)
    return merged


def _env_str(env: dict[str, str], key: str, default: str) -> str:
    val = env.get(key)
    return default if val is None or val == "" else val


def _env_bool(env: dict[str, str], key: str, default: bool) -> bool:
    val = env.get(key)
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _config_from_legacy_env(env: dict[str, str]) -> Config:
    """Support bootstrapping from legacy .env variables when config.yaml does not exist yet."""
    base = Config().to_yaml_dict()

    def set_if(env_key: str, target: dict[str, Any], field: str, cast: Any) -> None:
        raw = env.get(env_key)
        if raw is not None and raw != "":
            target[field] = cast(raw)

    net = base["network"]
    set_if("BUSYBAR_IP", net, "busybar_ip", str)
    set_if("PANEL_IP", net, "panel_ip", str)
    set_if("PANEL_PORT", net, "panel_port", int)
    set_if("POLL_INTERVAL", net, "poll_interval", float)
    if "DRY_RUN" in env and env["DRY_RUN"] != "":
        net["dry_run"] = _env_bool(env, "DRY_RUN", False)

    lay = base["layout"]
    if "ENABLE_CROP" in env and env["ENABLE_CROP"] != "":
        lay["enable_crop"] = _env_bool(env, "ENABLE_CROP", True)
    set_if("CROP_LEFT", lay, "crop_left", int)
    set_if("CROP_RIGHT", lay, "crop_right", int)
    set_if("CROP_TOP", lay, "crop_top", int)
    set_if("CROP_BOTTOM", lay, "crop_bottom", int)
    set_if("TARGET_W", lay, "target_w", int)
    set_if("TARGET_H", lay, "target_h", int)
    set_if("OFFSET_X", lay, "offset_x", int)
    set_if("OFFSET_Y", lay, "offset_y", int)

    br = base["brightness"]
    set_if("BRIGHTNESS_MODE", br, "mode", lambda s: s.strip().lower())
    set_if("MANUAL_BRIGHTNESS", br, "manual", float)
    set_if("AUTO_BRIGHTNESS_MIN", br["auto"], "min", float)
    set_if("AUTO_BRIGHTNESS_MAX", br["auto"], "max", float)
    set_if("AUTO_SENSOR_MIN", br["auto"], "sensor_min", int)
    set_if("AUTO_SENSOR_MAX", br["auto"], "sensor_max", int)
    set_if("AUTO_BRIGHTNESS_GAMMA", br["auto"], "gamma", float)
    if "OFF_SCHEDULE_ENABLED" in env and env["OFF_SCHEDULE_ENABLED"] != "":
        br["off_schedule"]["enabled"] = _env_bool(env, "OFF_SCHEDULE_ENABLED", True)
    set_if("OFF_START_HOUR", br["off_schedule"], "start_hour", int)
    set_if("OFF_END_HOUR", br["off_schedule"], "end_hour", int)
    set_if("EVENING_START_HOUR", br["schedule"], "evening_start_hour", int)
    set_if("EVENING_BRIGHTNESS", br["schedule"], "evening_brightness", float)
    set_if("DAY_BRIGHTNESS", br["schedule"], "day_brightness", float)

    web = base["web"]
    if "WEB_ENABLED" in env and env["WEB_ENABLED"] != "":
        web["enabled"] = _env_bool(env, "WEB_ENABLED", True)
    if "WEB_ALLOW_CONFIG_EDITS" in env and env["WEB_ALLOW_CONFIG_EDITS"] != "":
        web["allow_config_edits"] = _env_bool(env, "WEB_ALLOW_CONFIG_EDITS", True)
    set_if("WEB_AUTH_SCOPE", web, "auth_scope", lambda s: s.strip().lower())
    set_if("WEB_HOST", web, "host", str)
    set_if("WEB_PORT", web, "port", int)
    if "WEB_ALLOWED_SUBNETS" in env and env["WEB_ALLOWED_SUBNETS"] != "":
        web["allowed_subnets"] = list(parse_allowed_subnets(env["WEB_ALLOWED_SUBNETS"]))
    set_if("PANEL_PING_INTERVAL", web, "panel_ping_interval", float)

    return Config.from_dict(base)


def _section(
    parent: dict[str, Any],
    name: str,
    defaults: dict[str, Any],
    errors: dict[str, str],
    prefix: str = "",
) -> dict[str, Any]:
    val = parent.get(name)
    full_key = f"{prefix}.{name}" if prefix else name
    if val is None:
        return dict(defaults)
    if not isinstance(val, dict):
        errors[full_key] = "must be a mapping/object"
        return dict(defaults)
    merged = dict(defaults)
    merged.update(val)
    return merged


def _deep_merge_strict(
    target: dict[str, Any],
    patch: dict[str, Any],
    errors: dict[str, str],
    prefix: str = "",
) -> None:
    for key, val in patch.items():
        path = f"{prefix}.{key}" if prefix else key
        if key not in target:
            errors[path] = "unknown configuration key"
            continue
        if isinstance(target[key], dict):
            if not isinstance(val, dict):
                errors[path] = "must be an object"
                continue
            _deep_merge_strict(target[key], val, errors, path)
        else:
            target[key] = val


def _check_host(val: Any, path: str, errors: dict[str, str]) -> str:
    if not isinstance(val, str) or not val.strip():
        errors[path] = "must be a non-empty IP address or hostname"
        return "127.0.0.1"
    cleaned = val.strip()
    try:
        ipaddress.ip_address(cleaned)
        return cleaned
    except ValueError:
        if _HOST_RE.match(cleaned):
            return cleaned
    errors[path] = "must be a valid IP address or hostname"
    return "127.0.0.1"


def _check_bool(val: Any, path: str, errors: dict[str, str]) -> bool:
    if isinstance(val, bool):
        return val
    errors[path] = "must be true or false"
    return False


def _check_int(
    val: Any, path: str, low: int, high: int, errors: dict[str, str]
) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        errors[path] = f"must be an integer between {low} and {high}"
        return low
    if val < low or val > high:
        errors[path] = f"must be between {low} and {high}"
        return int(clamp(val, low, high))
    return val


def _check_float(
    val: Any, path: str, low: float, high: float, errors: dict[str, str]
) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        errors[path] = f"must be a number between {low} and {high}"
        return low
    fval = float(val)
    if not math.isfinite(fval):
        errors[path] = "must be a finite number"
        return low
    if fval < low or fval > high:
        errors[path] = f"must be between {low} and {high}"
        return clamp(fval, low, high)
    return fval


def _check_choice(
    val: Any, path: str, choices: tuple[str, ...], errors: dict[str, str]
) -> str:
    if isinstance(val, str) and val.strip().lower() in choices:
        return val.strip().lower()
    errors[path] = f"must be one of: {', '.join(choices)}"
    return choices[0]
