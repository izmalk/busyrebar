# Busy ReBar: Wireless BUSY Bar Repeater

![BusyRebar Hero Image](images/BUSY_hero.png)

**Busy ReBar** (*BUSY Bar REpeater*) mirrors your Flipper Devices BUSY Bar screen wirelessly in real time onto a larger 64×32 HUB75 LED matrix. It lets you keep the BUSY Bar facing you for easy button access while projecting your status across a room, desk, or hallway.

## How It Works

![How Busy ReBar Works](images/how_it_works.png)

A local Linux bridge (`repeater.py`) polls the BUSY Bar's framebuffer over HTTP, tracks its ambient light sensor over WebSocket, applies cropping/scaling and brightness rules, and streams raw RGB pixels over UDP to a Pimoroni Interstate 75 W Wi-Fi receiver driving the LED panel.

```mermaid
sequenceDiagram
    participant B as BUSY Bar (72x16)
    participant H as Linux Bridge (repeater.py)
    participant P as Interstate 75 W
    participant M as LED Matrix (64x32)

    B-->>H: WebSocket (/api/status/ws) light sensor brightness
    loop Every 0.25s (4 FPS)
        H->>B: HTTP GET /api/screen
        B-->>H: Raw 72x16 RGB frame
        Note over H: Crop or bilinear scale<br/>Apply brightness / off-schedule
        H->>P: UDP Push (6,144 bytes, Port 4048)
        P->>M: Render to HUB75 LEDs
    end
```

## 🖥️ Web GUI

`repeater.py` serves a built-in 5-tab web dashboard at `http://<server>:8080`:

* **Overview:** Live `72×16` BUSY Bar and `64×32` LED repeater previews connected by FPS-synced animated streams, ping latencies, and an inline light-sensor bulb indicator.
* **Layout:** Crop, scaling mode, target size, and X/Y offsets with **instant unsaved live preview** before clicking *Save & Apply*.
* **Brightness Schedule:** `Manual`, `Auto` (tracks the BUSY Bar light sensor with configurable min/max output, sensor range, and gamma), or `Schedule` modes, plus an overnight off-window across all modes.
* **Network & Security:** Live-editable device IPs/ports/polling and a read-only security overview (LAN CIDR allowlist, optional Basic Auth, and secret status).

![BUSY ReBar Overview Pipeline](images/web_overview.gif)

| Layout (Instant Live Preview) | Brightness & Sensor Schedule |
| :---: | :---: |
| ![Layout Tab](images/web_layout.png) | ![Brightness Schedule Tab](images/web_brightness.png) |

## 📺 Hardware & Screen Scaling

The BUSY Bar screen is **72×16**, while common HUB75 matrices are **64×32** (e.g., P4 64×32). `repeater.py` converts between them in two ways:

1. **Inward Cropping (Default):** Trims left/right edges (e.g., 3 px left, 5 px right) and scales cleanly onto the 64×32 canvas.
2. **Full-Width Bilinear Scaling:** Scales the full 72×16 image down to 64×14 using bilinear interpolation so nothing is clipped.

## 🚀 Quick Start

### 1. LED Receiver (`main.py` on Interstate 75 W)

1. Flash your Pimoroni Interstate 75 W (RP2350) with the latest MicroPython firmware.
2. Edit Wi-Fi credentials and `STATIC_IP` at the top of `main.py` (or assign a static DHCP lease on your router).
3. Save `main.py` to the board using Thonny or `mpremote`.
4. Power the board with a reliable **5V/3A** supply (underpowered 1A/2A chargers cause Wi-Fi drops and reboots).

### 2. Linux Bridge (`repeater.py`)

```bash
pip install -r requirements.txt
cp config.example.yaml config.yaml   # set BUSY Bar IP, panel IP, layout, brightness, web options
cp .env.example .env && chmod 600 .env   # set BUSYBAR_TOKEN (and optional web credentials)
python3 repeater.py
```

Open `http://<server>:8080` from your LAN to view the live pipeline and tune settings.

## ⚙️ Configuration

* **Controller (`main.py`):** `WIFI_SSID`, `WIFI_PASSWORD`, `UDP_PORT` (default `4048`), and static IP fields (`STATIC_IP` must match `network.panel_ip` in `config.yaml`).
* **Bridge (`config.yaml`, shareable & non-secret):** See `config.example.yaml` for all options (`network`, `layout`, `brightness`, and `web`). Settings saved in the web GUI are validated, written atomically to `config.yaml`, and applied immediately without restarting.
  * `web.enabled`: Disable the entire web UI (`false`).
  * `web.allow_config_edits`: Lock the web UI to read-only (`false`).
  * `web.auth_scope`: `none`, `write` (HTTP Basic Auth for saves only), or `all` (protect entire UI).
  * `web.allowed_subnets`: CIDR allowlist (private LAN subnets by default). `web.*` is never editable over HTTP to prevent lockout.
* **Secrets (`.env`, `chmod 600`):** `BUSYBAR_TOKEN`, optional `WEB_USERNAME` / `WEB_PASSWORD`, and optional `CONFIG_PATH`.

> **Firewall note:** If `ufw` is enabled on your Linux host, restrict the web UI to your LAN: `sudo ufw allow from <LAN_CIDR> to any port 8080 proto tcp`.

## 🔄 Autostart & Updating

### Autostart on Linux (`systemd --user`)

1. Install into a virtual environment:
   ```bash
   python3 -m venv ~/busybar-repeater
   ~/busybar-repeater/bin/pip install -r requirements.txt
   cp repeater.py config_store.py web_ui.py ~/busybar-repeater/
   cp config.example.yaml ~/busybar-repeater/config.yaml
   cp .env.example ~/busybar-repeater/.env && chmod 600 ~/busybar-repeater/.env
   ```
2. Create `~/.config/systemd/user/busybar-repeater.service`:
   ```ini
   [Unit]
   Description=Busy Bar LED Panel Repeater Bridge
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=simple
   WorkingDirectory=%h/busybar-repeater
   Environment=TZ=<Your/Timezone>
   Environment=PYTHONUNBUFFERED=1
   ExecStart=%h/busybar-repeater/bin/python3 %h/busybar-repeater/repeater.py
   Restart=always
   RestartSec=5

   [Install]
   WantedBy=default.target
   ```
3. Enable, start, and allow boot autostart without login:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now busybar-repeater.service
   loginctl enable-linger "$USER"
   ```

> Moving `repeater.py` to another Linux host requires no changes on the Interstate 75 W—it listens on `0.0.0.0:4048` and accepts frames from any LAN sender.

### Updating the Bridge

```bash
scp repeater.py config_store.py web_ui.py <server>:~/busybar-repeater/
ssh <server> 'systemctl --user restart busybar-repeater.service && journalctl --user -u busybar-repeater.service -n 15'
```

*(Install new dependencies first if `requirements.txt` changed: `ssh <server> '~/busybar-repeater/bin/pip install -r requirements.txt'`.)*

### Updating the LED Controller (`main.py`)

1. Disconnect the 5V/3A supply and connect the Interstate 75 W via USB-C.
2. Upload `main.py` (preserving your Wi-Fi credentials and static IP):
   * **Thonny:** File → Save copy → MicroPython device → `main.py`, then reboot (`Ctrl+D`).
   * **CLI:** `mpremote connect auto fs cp main.py :main.py + reset`
3. Unplug USB and reconnect the 5V/3A supply.
