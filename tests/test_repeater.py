from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image
import yaml

import config_store
import repeater
import web_ui


def _post_config(
    port: int,
    payload: dict,
    *,
    headers: dict[str, str] | None = None,
    raw_body: bytes | None = None,
):
    req_headers = {
        "Content-Type": "application/json",
        "X-Requested-With": "BusyReBar",
    }
    if headers is not None:
        req_headers.update(headers)
    body = raw_body if raw_body is not None else json.dumps(payload).encode("utf-8")
    req = Request(
        f"http://127.0.0.1:{port}/api/config",
        data=body,
        headers=req_headers,
        method="POST",
    )
    return urlopen(req, timeout=3)


class BrightnessTests(unittest.TestCase):
    def test_hour_window_normal_and_midnight_wrap(self) -> None:
        self.assertTrue(repeater.is_in_hour_window(2, 2, 8))
        self.assertTrue(repeater.is_in_hour_window(7, 2, 8))
        self.assertFalse(repeater.is_in_hour_window(8, 2, 8))
        self.assertFalse(repeater.is_in_hour_window(1, 2, 8))

        self.assertTrue(repeater.is_in_hour_window(23, 23, 7))
        self.assertTrue(repeater.is_in_hour_window(0, 23, 7))
        self.assertTrue(repeater.is_in_hour_window(6, 23, 7))
        self.assertFalse(repeater.is_in_hour_window(7, 23, 7))
        self.assertFalse(repeater.is_in_hour_window(22, 23, 7))

        self.assertFalse(repeater.is_in_hour_window(5, 5, 5))

    def test_manual_mode_and_off_schedule(self) -> None:
        cfg = config_store.Config(
            brightness_mode="manual",
            manual_brightness=0.65,
            off_schedule_enabled=True,
            off_start_hour=2,
            off_end_hour=8,
        )
        self.assertEqual(repeater.compute_brightness(cfg, 14, 90), (0.65, "manual"))
        self.assertEqual(repeater.compute_brightness(cfg, 3, 90), (0.0, "off_schedule"))

        cfg_no_off = config_store.Config(
            brightness_mode="manual",
            manual_brightness=0.65,
            off_schedule_enabled=False,
        )
        self.assertEqual(repeater.compute_brightness(cfg_no_off, 3, 90), (0.65, "manual"))

    def test_auto_mode_limits_sensitivity_fallback_and_off_schedule(self) -> None:
        cfg = config_store.Config(
            brightness_mode="auto",
            manual_brightness=0.5,
            auto_brightness_min=0.1,
            auto_brightness_max=0.9,
            auto_sensor_min=20,
            auto_sensor_max=80,
            auto_brightness_gamma=1.0,
            off_schedule_enabled=True,
            off_start_hour=2,
            off_end_hour=8,
        )
        self.assertEqual(repeater.compute_brightness(cfg, 4, 75), (0.0, "off_schedule"))
        self.assertEqual(repeater.compute_brightness(cfg, 12, None), (0.5, "auto_waiting_for_sensor"))

        b_low, src = repeater.compute_brightness(cfg, 12, 10)
        self.assertEqual(src, "auto_sensor")
        self.assertAlmostEqual(b_low, 0.1)

        b_mid, _ = repeater.compute_brightness(cfg, 12, 50)
        self.assertAlmostEqual(b_mid, 0.5)

        b_high, _ = repeater.compute_brightness(cfg, 12, 95)
        self.assertAlmostEqual(b_high, 0.9)

        cfg_bright_curve = config_store.Config(
            brightness_mode="auto",
            auto_brightness_min=0.0,
            auto_brightness_max=1.0,
            auto_sensor_min=0,
            auto_sensor_max=100,
            auto_brightness_gamma=0.5,
            off_schedule_enabled=False,
        )
        cfg_dim_curve = config_store.Config(
            brightness_mode="auto",
            auto_brightness_min=0.0,
            auto_brightness_max=1.0,
            auto_sensor_min=0,
            auto_sensor_max=100,
            auto_brightness_gamma=2.0,
            off_schedule_enabled=False,
        )
        self.assertGreater(repeater.compute_brightness(cfg_bright_curve, 12, 50)[0], 0.5)
        self.assertLess(repeater.compute_brightness(cfg_dim_curve, 12, 50)[0], 0.5)

    def test_schedule_mode_and_ws_extraction(self) -> None:
        cfg = config_store.Config(
            brightness_mode="schedule",
            day_brightness=0.7,
            evening_brightness=0.4,
            evening_start_hour=23,
            off_schedule_enabled=True,
            off_start_hour=2,
            off_end_hour=8,
        )
        self.assertEqual(repeater.compute_brightness(cfg, 12, None), (0.7, "schedule_day"))
        self.assertEqual(repeater.compute_brightness(cfg, 23, None), (0.4, "schedule_evening"))
        self.assertEqual(repeater.compute_brightness(cfg, 3, None), (0.0, "off_schedule"))

        self.assertEqual(
            repeater.extract_brightness_from_ws_message(
                {"updates": [{"brightness": {"automatic": {}, "actual_brightness": 64}}]}
            ),
            (64, "automatic"),
        )
        self.assertEqual(
            repeater.extract_brightness_from_ws_message(
                {"updates": [{"brightness": {"automatic": {}}}]}
            ),
            (0, "automatic"),
        )
        self.assertIsNone(
            repeater.extract_brightness_from_ws_message({"updates": [{"frame": {"width": 72}}]})
        )


class ConfigStoreTests(unittest.TestCase):
    def test_yaml_save_load_atomic_and_secret_separation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.yaml"
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "BUSYBAR_TOKEN=pin9876\nWEB_USERNAME=admin\nWEB_PASSWORD=secretpw\n",
                encoding="utf-8",
            )

            cfg = config_store.Config(
                busybar_ip="10.0.0.10",
                panel_ip="10.0.0.11",
                brightness_mode="auto",
                auto_brightness_min=0.2,
                auto_brightness_max=0.8,
                web_allow_config_edits=True,
                web_auth_scope="write",
                web_allowed_subnets=("127.0.0.1/32", "10.0.0.0/24"),
            )
            config_store.save_config_yaml(cfg, cfg_path)

            # Verify 0600 permissions and no secrets leaked into config.yaml
            mode = stat.S_IMODE(cfg_path.stat().st_mode)
            self.assertEqual(mode, 0o600)
            raw_yaml = cfg_path.read_text(encoding="utf-8")
            self.assertNotIn("pin9876", raw_yaml)
            self.assertNotIn("secretpw", raw_yaml)

            with mock.patch.dict(os.environ, {}, clear=True):
                loaded_cfg, loaded_secrets, resolved_path = config_store.load_config_and_secrets(
                    config_path=cfg_path, env_file=env_path
                )

            self.assertEqual(resolved_path, cfg_path)
            self.assertEqual(loaded_cfg, cfg)
            self.assertEqual(loaded_secrets.busybar_token, "pin9876")
            self.assertTrue(loaded_secrets.has_web_auth)

            public = loaded_cfg.to_public_dict(loaded_secrets)
            self.assertNotIn("pin9876", json.dumps(public))
            self.assertNotIn("secretpw", json.dumps(public))
            self.assertEqual(public["secrets"]["busybar_token"], "configured (hidden)")

    def test_validation_rejects_bad_ranges_and_web_edits(self) -> None:
        cfg = config_store.Config()

        # Reversed auto limits
        with self.assertRaises(config_store.ConfigValidationError) as ctx:
            config_store.merge_editable_update(
                cfg, {"brightness": {"auto": {"min": 0.9, "max": 0.2}}}
            )
        self.assertIn("brightness.auto.min", ctx.exception.errors)

        # Excessive crop (>= 72 width)
        with self.assertRaises(config_store.ConfigValidationError) as ctx:
            config_store.merge_editable_update(
                cfg, {"layout": {"crop_left": 40, "crop_right": 32}}
            )
        self.assertIn("layout.crop_left", ctx.exception.errors)

        # Attempting to modify web section over HTTP
        with self.assertRaises(config_store.ConfigValidationError) as ctx:
            config_store.merge_editable_update(cfg, {"web": {"port": 9999}})
        self.assertIn("web", ctx.exception.errors)

        # Unknown nested key
        with self.assertRaises(config_store.ConfigValidationError) as ctx:
            config_store.merge_editable_update(cfg, {"brightness": {"nonexistent": 1}})
        self.assertIn("brightness.nonexistent", ctx.exception.errors)

        # Non-finite floats (NaN / Inf) must be rejected
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(config_store.ConfigValidationError) as ctx:
                config_store.merge_editable_update(cfg, {"brightness": {"manual": bad_val}})
            self.assertIn("brightness.manual", ctx.exception.errors)

    def test_malformed_yaml_raises_validation_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_yaml = Path(tmp) / "config.yaml"
            bad_yaml.write_text("network:\n  busybar_ip: [unterminated\n", encoding="utf-8")
            with self.assertRaises(config_store.ConfigValidationError) as ctx:
                config_store.load_config_and_secrets(config_path=bad_yaml, env_file=Path(tmp) / ".env")
            self.assertIn("config.yaml", ctx.exception.errors)

    def test_example_yaml_is_valid(self) -> None:
        example_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
        parsed = yaml.safe_load(example_path.read_text(encoding="utf-8"))
        cfg = config_store.Config.from_dict(parsed)
        self.assertEqual(cfg.brightness_mode, "auto")

    def test_transform_frame_and_brightness_scaling(self) -> None:
        src = Image.new("RGB", (72, 16), (200, 100, 50))
        raw = src.tobytes()

        for enable_crop in (True, False):
            cfg = config_store.Config(enable_crop=enable_crop)
            out_img = repeater.transform_frame(raw, cfg)
            self.assertEqual(out_img.size, (64, 32))
            full_bytes = repeater.image_to_rgb888_bytes(out_img, 1.0)
            half_bytes = repeater.image_to_rgb888_bytes(out_img, 0.5)
            zero_bytes = repeater.image_to_rgb888_bytes(out_img, 0.0)
            self.assertEqual(len(full_bytes), 64 * 32 * 3)
            self.assertEqual(zero_bytes, bytes(64 * 32 * 3))
            center_idx = (16 * 64 + 32) * 3
            self.assertEqual(full_bytes[center_idx : center_idx + 3], bytes([200, 100, 50]))
            self.assertEqual(half_bytes[center_idx : center_idx + 3], bytes([100, 50, 25]))


class WebInterfaceAndLiveConfigTests(unittest.TestCase):
    def _start_server(self, state: repeater.BridgeState):
        srv = web_ui.create_web_server(state, "127.0.0.1", 0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, port

    def test_live_config_update_persists_yaml_and_fires_callback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.yaml"
            cfg = config_store.Config(
                busybar_ip="192.0.2.10",
                panel_ip="192.0.2.11",
                brightness_mode="manual",
                manual_brightness=0.5,
                web_allow_config_edits=True,
                web_auth_scope="none",
                web_allowed_subnets=("127.0.0.1/32",),
            )
            config_store.save_config_yaml(cfg, cfg_path)
            sec = config_store.Secrets(busybar_token="secret1234")
            callbacks: list[tuple[config_store.Config, config_store.Config]] = []

            state = repeater.BridgeState(
                cfg,
                secrets=sec,
                config_path=cfg_path,
                on_config_change=lambda old, new: callbacks.append((old, new)),
            )
            state.record_panel_ping(True, 2.34)
            src = Image.new("RGB", (72, 16), (100, 200, 50))
            panel_img = repeater.transform_source_image(src, cfg)
            state.record_frame(
                panel_bytes=repeater.image_to_rgb888_bytes(panel_img, 0.5),
                preview_bytes=panel_img.tobytes(),
                source_bytes=src.tobytes(),
                brightness=0.5,
                brightness_source="manual",
                udp_sent=True,
            )

            srv, port = self._start_server(state)
            try:
                # GET dashboard + status + config + frames
                with urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("BUSY ReBar web GUI", resp.read().decode("utf-8"))
                    self.assertEqual(resp.headers["Server"], "BusyReBar")
                    self.assertEqual(resp.headers["X-Frame-Options"], "DENY")

                with urlopen(f"http://127.0.0.1:{port}/api/config", timeout=3) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(data["editable"])
                    self.assertEqual(data["config"]["brightness"]["mode"], "manual")

                # POST live update -> switches to auto + changes offset_y + off schedule
                patch = {
                    "brightness": {
                        "mode": "auto",
                        "auto": {"min": 0.2, "max": 0.9, "gamma": 1.25},
                        "off_schedule": {"enabled": True, "start_hour": 1, "end_hour": 7},
                    },
                    "layout": {"offset_y": 3},
                }
                with _post_config(port, patch) as resp:
                    self.assertEqual(resp.status, 200)
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["config_version"], 2)
                    self.assertEqual(res["config"]["brightness"]["mode"], "auto")
                    self.assertEqual(res["config"]["layout"]["offset_y"], 3)

                # Confirm live memory updated, callback fired, and config.yaml persisted on disk
                self.assertEqual(len(callbacks), 1)
                self.assertEqual(state.get_config().brightness_mode, "auto")
                self.assertEqual(state.get_config().offset_y, 3)

                reloaded = config_store.Config.from_dict(
                    yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
                )
                self.assertEqual(reloaded.brightness_mode, "auto")
                self.assertAlmostEqual(reloaded.auto_brightness_max, 0.9)
                self.assertEqual(reloaded.off_start_hour, 1)
                self.assertEqual(reloaded.offset_y, 3)

                # Invalid update returns 400 with field errors and leaves config intact
                with self.assertRaises(HTTPError) as ctx:
                    _post_config(port, {"brightness": {"auto": {"min": 0.95, "max": 0.1}}})
                self.assertEqual(ctx.exception.code, 400)
                err_body = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertIn("brightness.auto.min", err_body["fields"])
                self.assertEqual(state.get_config_version(), 2)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_readonly_mode_blocks_writes(self) -> None:
        cfg = config_store.Config(
            web_allow_config_edits=False,
            web_auth_scope="none",
            web_allowed_subnets=("127.0.0.1/32",),
        )
        state = repeater.BridgeState(cfg)
        srv, port = self._start_server(state)
        try:
            with urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as resp:
                status = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(status["readonly"])
                self.assertFalse(status["allow_config_edits"])

            with self.assertRaises(HTTPError) as ctx:
                _post_config(port, {"brightness": {"manual": 0.5}})
            self.assertEqual(ctx.exception.code, 403)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_auth_scope_write_only_vs_all_and_fail_closed(self) -> None:
        # 1) auth_scope="write": GET open, POST requires Basic Auth
        cfg_write = config_store.Config(
            web_allow_config_edits=True,
            web_auth_scope="write",
            web_allowed_subnets=("127.0.0.1/32",),
        )
        sec = config_store.Secrets(web_username="admin", web_password="pw!")
        state_w = repeater.BridgeState(cfg_write, secrets=sec)
        srv_w, port_w = self._start_server(state_w)
        try:
            with urlopen(f"http://127.0.0.1:{port_w}/api/status", timeout=3) as resp:
                self.assertEqual(resp.status, 200)

            with self.assertRaises(HTTPError) as ctx:
                _post_config(port_w, {"brightness": {"manual": 0.4}})
            self.assertEqual(ctx.exception.code, 401)

            creds = base64.b64encode(b"admin:pw!").decode("ascii")
            with _post_config(
                port_w,
                {"brightness": {"manual": 0.4}},
                headers={"Authorization": f"Basic {creds}"},
            ) as resp:
                self.assertEqual(resp.status, 200)
                self.assertAlmostEqual(state_w.get_config().manual_brightness, 0.4)
        finally:
            srv_w.shutdown()
            srv_w.server_close()

        # 2) auth_scope="all": GET also requires Basic Auth
        cfg_all = config_store.Config(
            web_allow_config_edits=True,
            web_auth_scope="all",
            web_allowed_subnets=("127.0.0.1/32",),
        )
        state_a = repeater.BridgeState(cfg_all, secrets=sec)
        srv_a, port_a = self._start_server(state_a)
        try:
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"http://127.0.0.1:{port_a}/api/status", timeout=3)
            self.assertEqual(ctx.exception.code, 401)
        finally:
            srv_a.shutdown()
            srv_a.server_close()

        # 3) auth_scope="write" with missing credentials -> fail closed (503)
        state_nocreds = repeater.BridgeState(cfg_write, secrets=config_store.Secrets())
        srv_n, port_n = self._start_server(state_nocreds)
        try:
            with self.assertRaises(HTTPError) as ctx:
                _post_config(port_n, {"brightness": {"manual": 0.4}})
            self.assertEqual(ctx.exception.code, 503)
        finally:
            srv_n.shutdown()
            srv_n.server_close()

    def test_csrf_ip_allowlist_and_secret_redaction(self) -> None:
        self.assertTrue(config_store.is_client_ip_allowed("192.168.1.42", ("192.168.1.0/24",)))
        self.assertFalse(config_store.is_client_ip_allowed("8.8.8.8", ("192.168.1.0/24",)))

        cfg = config_store.Config(
            web_allow_config_edits=True,
            web_auth_scope="none",
            web_allowed_subnets=("127.0.0.1/32",),
        )
        sec = config_store.Secrets(busybar_token="topsecret99")
        state = repeater.BridgeState(cfg, secrets=sec)
        state.record_ws_status(False, "ws://192.0.2.1/api/status/ws?x-api-token=topsecret99 failed")
        self.assertNotIn("topsecret99", json.dumps(state.to_status_dict()))
        self.assertIn("[REDACTED]", state.to_status_dict()["busybar"]["ws_error"])

        srv, port = self._start_server(state)
        try:
            # Missing X-Requested-With -> 403
            with self.assertRaises(HTTPError) as ctx:
                _post_config(port, {"brightness": {"manual": 0.4}}, headers={"X-Requested-With": ""})
            self.assertEqual(ctx.exception.code, 403)

            # Cross-origin Origin header -> 403
            with self.assertRaises(HTTPError) as ctx:
                _post_config(
                    port,
                    {"brightness": {"manual": 0.4}},
                    headers={"Origin": "http://evil.example"},
                )
            self.assertEqual(ctx.exception.code, 403)

            # Wrong Content-Type -> 415
            with self.assertRaises(HTTPError) as ctx:
                _post_config(
                    port,
                    {"brightness": {"manual": 0.4}},
                    headers={"Content-Type": "text/plain"},
                )
            self.assertEqual(ctx.exception.code, 415)

            # Oversized body -> 413
            with self.assertRaises(HTTPError) as ctx:
                _post_config(port, {}, raw_body=b"x" * (web_ui.MAX_POST_BYTES + 1))
            self.assertEqual(ctx.exception.code, 413)

            # Non-finite JSON constant (NaN) -> 400
            with self.assertRaises(HTTPError) as ctx:
                _post_config(port, {}, raw_body=b'{"brightness": {"manual": NaN}}')
            self.assertEqual(ctx.exception.code, 400)
        finally:
            srv.shutdown()
            srv.server_close()

        # Disallowed IP -> 403
        cfg_blocked = config_store.Config(web_allowed_subnets=("192.168.99.0/24",))
        srv_b, port_b = self._start_server(repeater.BridgeState(cfg_blocked))
        try:
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"http://127.0.0.1:{port_b}/api/status", timeout=3)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            srv_b.shutdown()
            srv_b.server_close()

    def test_panel_error_isolation_and_clear_on_success(self) -> None:
        cfg = config_store.Config()
        state = repeater.BridgeState(cfg)
        state.record_frame(
            panel_bytes=bytes(64 * 32 * 3),
            preview_bytes=bytes(64 * 32 * 3),
            source_bytes=bytes(72 * 16 * 3),
            brightness=0.7,
            brightness_source="manual",
            udp_sent=True,
        )
        state.record_panel_error("UDP send failed: host unreachable")
        status = state.to_status_dict()
        # Busy Bar remains connected; panel error is isolated
        self.assertTrue(status["busybar"]["connected"])
        self.assertIsNone(status["busybar"]["last_error"])
        self.assertIn("UDP send failed", status["panel"]["last_error"])

        # Subsequent successful UDP send clears panel.last_error
        state.record_frame(
            panel_bytes=bytes(64 * 32 * 3),
            preview_bytes=bytes(64 * 32 * 3),
            source_bytes=None,
            brightness=0.7,
            brightness_source="manual",
            udp_sent=True,
        )
        self.assertIsNone(state.to_status_dict()["panel"]["last_error"])

    def test_factual_light_sensor_telemetry_history_and_auto_preview(self) -> None:
        cfg = config_store.Config(
            brightness_mode="manual",
            manual_brightness=0.7,
            auto_brightness_min=0.15,
            auto_brightness_max=0.85,
            auto_sensor_min=0,
            auto_sensor_max=100,
            auto_brightness_gamma=1.0,
        )
        state = repeater.BridgeState(cfg)
        state.record_sensor_brightness(60, "automatic")
        state.record_sensor_brightness(20, "automatic")
        state.record_sensor_brightness(80, "automatic")

        br = state.to_status_dict()["brightness"]
        self.assertEqual(br["sensor_brightness"], 80)
        self.assertEqual(br["sensor_min_seen"], 20)
        self.assertEqual(br["sensor_max_seen"], 80)
        self.assertIsNotNone(br["sensor_updated_local"])
        self.assertEqual([pt["value"] for pt in br["sensor_history"]], [60, 20, 80])
        # Auto mapped preview works even while panel is in manual mode: 0.15 + 0.8 * 0.7 = 0.71
        self.assertAlmostEqual(br["auto_preview_percent"], 71.0)

        # Changing busybar_ip clears stale sensor history
        state.apply_config_update({"network": {"busybar_ip": "192.0.2.99"}})
        br_after = state.to_status_dict()["brightness"]
        self.assertIsNone(br_after["sensor_brightness"])
        self.assertIsNone(br_after["sensor_min_seen"])
        self.assertEqual(br_after["sensor_history"], [])


if __name__ == "__main__":
    unittest.main()
