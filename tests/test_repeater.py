from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image

import repeater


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
        cfg = repeater.Config(
            brightness_mode="manual",
            manual_brightness=0.65,
            off_schedule_enabled=True,
            off_start_hour=2,
            off_end_hour=8,
        )
        self.assertEqual(repeater.compute_brightness(cfg, 14, 90), (0.65, "manual"))
        self.assertEqual(repeater.compute_brightness(cfg, 3, 90), (0.0, "off_schedule"))

        cfg_no_off = repeater.Config(
            brightness_mode="manual",
            manual_brightness=0.65,
            off_schedule_enabled=False,
        )
        self.assertEqual(repeater.compute_brightness(cfg_no_off, 3, 90), (0.65, "manual"))

    def test_auto_mode_limits_sensitivity_fallback_and_off_schedule(self) -> None:
        cfg = repeater.Config(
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
        # Off schedule overrides auto mode
        self.assertEqual(repeater.compute_brightness(cfg, 4, 75), (0.0, "off_schedule"))

        # Waiting for first sensor event falls back to manual_brightness
        self.assertEqual(repeater.compute_brightness(cfg, 12, None), (0.5, "auto_waiting_for_sensor"))

        # Clamped low, midpoint, clamped high
        b_low, src = repeater.compute_brightness(cfg, 12, 10)
        self.assertEqual(src, "auto_sensor")
        self.assertAlmostEqual(b_low, 0.1)

        b_mid, _ = repeater.compute_brightness(cfg, 12, 50)
        self.assertAlmostEqual(b_mid, 0.5)

        b_high, _ = repeater.compute_brightness(cfg, 12, 95)
        self.assertAlmostEqual(b_high, 0.9)

        # Gamma < 1 boosts low/mid light; gamma > 1 keeps mid light dimmer
        cfg_bright_curve = repeater.Config(
            brightness_mode="auto",
            auto_brightness_min=0.0,
            auto_brightness_max=1.0,
            auto_sensor_min=0,
            auto_sensor_max=100,
            auto_brightness_gamma=0.5,
            off_schedule_enabled=False,
        )
        cfg_dim_curve = repeater.Config(
            brightness_mode="auto",
            auto_brightness_min=0.0,
            auto_brightness_max=1.0,
            auto_sensor_min=0,
            auto_sensor_max=100,
            auto_brightness_gamma=2.0,
            off_schedule_enabled=False,
        )
        b_boost, _ = repeater.compute_brightness(cfg_bright_curve, 12, 50)
        b_dim, _ = repeater.compute_brightness(cfg_dim_curve, 12, 50)
        self.assertGreater(b_boost, 0.5)
        self.assertLess(b_dim, 0.5)

    def test_schedule_mode(self) -> None:
        cfg = repeater.Config(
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
        self.assertEqual(repeater.compute_brightness(cfg, 1, None), (0.4, "schedule_evening"))
        self.assertEqual(repeater.compute_brightness(cfg, 3, None), (0.0, "off_schedule"))

    def test_ws_brightness_extraction(self) -> None:
        self.assertEqual(
            repeater.extract_brightness_from_ws_message(
                {"updates": [{"brightness": {"automatic": {}, "actual_brightness": 64}}]}
            ),
            (64, "automatic"),
        )
        # Proto3 omits default 0 values
        self.assertEqual(
            repeater.extract_brightness_from_ws_message(
                {"updates": [{"brightness": {"automatic": {}}}]}
            ),
            (0, "automatic"),
        )
        self.assertEqual(
            repeater.extract_brightness_from_ws_message(
                {"updates": [{"brightness": {"manual": {"brightness": 30}, "actual_brightness": 30}}]}
            ),
            (30, "manual"),
        )
        self.assertIsNone(
            repeater.extract_brightness_from_ws_message({"updates": [{"frame": {"width": 72}}]})
        )


class ConfigAndFrameTests(unittest.TestCase):
    def test_config_from_env_and_secret_masking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "BUSYBAR_IP=10.0.0.10",
                        "BUSYBAR_TOKEN=supersecret",
                        "PANEL_IP=10.0.0.11",
                        "BRIGHTNESS_MODE=auto",
                        "AUTO_BRIGHTNESS_MIN=0.8",
                        "AUTO_BRIGHTNESS_MAX=0.2",  # intentionally reversed to verify swap
                        "OFF_SCHEDULE_ENABLED=true",
                        "OFF_START_HOUR=1",
                        "OFF_END_HOUR=6",
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"WEB_PORT": "9090"}, clear=True):
                cfg = repeater.Config.from_env(env_file=env_path)

        self.assertEqual(cfg.busybar_ip, "10.0.0.10")
        self.assertEqual(cfg.panel_ip, "10.0.0.11")
        self.assertEqual(cfg.brightness_mode, "auto")
        self.assertAlmostEqual(cfg.auto_brightness_min, 0.2)
        self.assertAlmostEqual(cfg.auto_brightness_max, 0.8)
        self.assertEqual(cfg.web_port, 9090)

        public = cfg.to_public_dict()
        self.assertNotIn("supersecret", json.dumps(public))
        self.assertEqual(public["network"]["busybar_token"], "configured (hidden)")

    def test_transform_frame_and_brightness_scaling(self) -> None:
        src = Image.new("RGB", (72, 16), (200, 100, 50))
        raw = src.tobytes()

        for enable_crop in (True, False):
            cfg = repeater.Config(enable_crop=enable_crop)
            out_img = repeater.transform_frame(raw, cfg)
            self.assertEqual(out_img.size, (64, 32))
            full_bytes = repeater.image_to_rgb888_bytes(out_img, 1.0)
            half_bytes = repeater.image_to_rgb888_bytes(out_img, 0.5)
            zero_bytes = repeater.image_to_rgb888_bytes(out_img, 0.0)
            self.assertEqual(len(full_bytes), 64 * 32 * 3)
            self.assertEqual(len(half_bytes), 64 * 32 * 3)
            self.assertEqual(zero_bytes, bytes(64 * 32 * 3))
            # Center pixel should be lit and dimmed to half
            center_idx = (16 * 64 + 32) * 3
            self.assertEqual(full_bytes[center_idx : center_idx + 3], bytes([200, 100, 50]))
            self.assertEqual(half_bytes[center_idx : center_idx + 3], bytes([100, 50, 25]))


class WebInterfaceTests(unittest.TestCase):
    def test_readonly_web_endpoints(self) -> None:
        cfg = repeater.Config(
            busybar_ip="192.0.2.10",
            busybar_token="1234",
            panel_ip="192.0.2.11",
            brightness_mode="auto",
        )
        state = repeater.BridgeState(cfg)
        state.record_panel_ping(True, 2.34)
        state.record_sensor_brightness(55, "automatic")

        src = Image.new("RGB", (72, 16), (100, 200, 50))
        panel_img = repeater.transform_source_image(src, cfg)
        state.record_frame(
            panel_bytes=repeater.image_to_rgb888_bytes(panel_img, 0.5),
            preview_bytes=panel_img.tobytes(),
            source_bytes=src.tobytes(),
            brightness=0.5,
            brightness_source="auto_sensor",
            udp_sent=True,
        )

        server = repeater.create_web_server(state, "127.0.0.1", 0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("Busy ReBar Bridge", html)
                self.assertIn("led-canvas", html)

            with urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                status = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(status["readonly"])
                self.assertTrue(status["panel"]["reachable"])
                self.assertAlmostEqual(status["panel"]["latency_ms"], 2.34)
                self.assertTrue(status["busybar"]["connected"])
                self.assertEqual(status["brightness"]["sensor_brightness"], 55)
                self.assertEqual(status["brightness"]["source"], "auto_sensor")
                self.assertEqual(status["settings"]["network"]["busybar_token"], "configured (hidden)")
                self.assertNotIn("1234", json.dumps(status))

            with urlopen(f"http://127.0.0.1:{port}/api/frame.rgb?mode=panel", timeout=3) as resp:
                panel_data = resp.read()
                self.assertEqual(len(panel_data), 64 * 32 * 3)
                self.assertEqual(resp.headers["X-Width"], "64")
                self.assertEqual(resp.headers["X-Height"], "32")

            with urlopen(f"http://127.0.0.1:{port}/api/frame.rgb?mode=preview", timeout=3) as resp:
                preview_data = resp.read()
                self.assertEqual(len(preview_data), 64 * 32 * 3)
                self.assertNotEqual(preview_data, panel_data)

            with urlopen(f"http://127.0.0.1:{port}/api/frame.rgb?mode=source", timeout=3) as resp:
                source_data = resp.read()
                self.assertEqual(len(source_data), 72 * 16 * 3)
                self.assertEqual(resp.headers["X-Width"], "72")
                self.assertEqual(resp.headers["X-Height"], "16")

            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"http://127.0.0.1:{port}/does-not-exist", timeout=3)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_security_headers_ip_allowlist_basic_auth_and_redaction(self) -> None:
        self.assertTrue(repeater.is_client_ip_allowed("192.168.1.42", ("192.168.1.0/24",)))
        self.assertTrue(repeater.is_client_ip_allowed("::ffff:192.168.1.42", ("192.168.1.0/24",)))
        self.assertFalse(repeater.is_client_ip_allowed("8.8.8.8", ("192.168.1.0/24", "127.0.0.1/32")))
        self.assertFalse(repeater.is_client_ip_allowed("127.0.0.1", ()))

        # Verify token redaction in error telemetry
        cfg_blocked = repeater.Config(
            busybar_token="topsecret99",
            web_allowed_subnets=("192.168.99.0/24",),
        )
        state_blocked = repeater.BridgeState(cfg_blocked)
        state_blocked.record_ws_status(False, "ws://192.0.2.1/api/status/ws?x-api-token=topsecret99 failed")
        self.assertNotIn("topsecret99", json.dumps(state_blocked.to_status_dict()))
        self.assertIn("[REDACTED]", state_blocked.to_status_dict()["busybar"]["ws_error"])

        # Disallowed client IP -> 403 Forbidden
        srv_blocked = repeater.create_web_server(state_blocked, "127.0.0.1", 0)
        port_b = srv_blocked.server_address[1]
        threading.Thread(target=srv_blocked.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"http://127.0.0.1:{port_b}/api/status", timeout=3)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            srv_blocked.shutdown()
            srv_blocked.server_close()

        # Basic Auth enabled + security headers
        cfg_auth = repeater.Config(
            web_allowed_subnets=("127.0.0.1/32",),
            web_username="admin",
            web_password="pw!",
        )
        state_auth = repeater.BridgeState(cfg_auth)
        srv_auth = repeater.create_web_server(state_auth, "127.0.0.1", 0)
        port_a = srv_auth.server_address[1]
        threading.Thread(target=srv_auth.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"http://127.0.0.1:{port_a}/api/status", timeout=3)
            self.assertEqual(ctx.exception.code, 401)

            creds = base64.b64encode(b"admin:pw!").decode("ascii")
            req = Request(
                f"http://127.0.0.1:{port_a}/api/status",
                headers={"Authorization": f"Basic {creds}"},
            )
            with urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
                self.assertIn("frame-ancestors 'none'", resp.headers["Content-Security-Policy"])
                self.assertEqual(resp.headers["Server"], "BusyReBar")
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["settings"]["web"]["basic_auth"], "enabled")
                self.assertNotIn("pw!", json.dumps(body))
        finally:
            srv_auth.shutdown()
            srv_auth.server_close()


if __name__ == "__main__":
    unittest.main()
