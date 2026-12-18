# Busy ReBar: Wireless BUSY Bar Repeater

![BusyRebar Hero Image](images/BUSY_hero.png)

**Busy ReBar** (BUSY Bar REpeater) is a wireless, real-time LED matrix repeater for the Flipper Devices BUSY Bar. 

The goal of this project is to accommodate situations where you cannot easily place the main color screen of the BUSY Bar facing visitors or colleagues. This often happens if turning the bar outward makes it inconvenient for you to control the buttons and read the secondary screen, if your monitors are oriented perpendicular to the direction you want the status shown, or if you need people to see your status from entirely outside the room.

Just like physical rebar reinforces and extends the structural strength of a building, BusyRebar reinforces and extends the visual reach of your BUSY Bar across your home or office.

## How It Works (Architecture)

BusyRebar offloads the heavy lifting (fetching HTTP images, resizing, and brightness scheduling) to a local Linux host, which then streams raw pixel data to a dumb Wi-Fi receiver attached to the LED matrix.

```mermaid
sequenceDiagram
    participant B as BUSY Bar (72x16)
    participant H as Linux Host (Bridge)
    participant P as Interstate 75 W (Receiver)
    participant M as LED Matrix (64x32)

    loop Every 0.25s (4 FPS)
        H->>B: HTTP GET (Fetch Framebuffer)
        B-->>H: Returns raw 72x16 RGB image bytes
        Note over H: Scales to 64x14 (Bilinear)<br/>Applies brightness schedule
        H->>P: UDP Push (6,144 bytes on Port 4048)
        P->>M: Writes directly to HUB75 LEDs
    end
```

## 📺 Hardware & Screen Scaling

The BUSY Bar's native screen resolution is **72x16 pixels**. However, standard off-the-shelf HUB75 LED matrices come in powers of two, with **64x32 pixels** (like the P4 64x32 panel) being the most common and affordable.

Because 72 pixels are too wide to fit onto a 64-pixel display, `repeater.py` offers two ways to handle the conversion:

1. **Full-Width Bilinear Scaling (Default):** Smoothly resizes the entire 72x16 image down to 64x14. It uses bilinear interpolation to ensure the thin vertical strokes of countdown numbers don't get distorted or dropped. Works OK-ish.
2. **Inward Cropping:** Trims the left/right edges off the original image to make it fit, keeping the center pixels exactly 1-to-1.

## 🖥️ Web Monitor & Settings

`repeater.py` serves a built-in web dashboard at `http://<server>:8080` showing a live LED matrix preview, LED panel and BUSY Bar connection health, brightness telemetry, and live-editable settings saved to `config.yaml` (can be locked to read-only or disabled in `config.yaml`; restricted to LAN subnets by default with the API PIN kept in `.env`).

![Busy ReBar Web Dashboard](images/web_dashboard.png)

## 🚀 Quick Start

### 1. The Receiver (LED Panel)

1. Flash your Pimoroni Interstate 75 W (RP2350) with the latest official MicroPython firmware.
2. Update the Wi-Fi credentials in `main.py`.
3. Save `main.py` to the Interstate 75 W using Thonny.
4. Plug the board into a reliable **5V/3A** power supply (a standard 1A/2A phone charger may not be enough, leading to controller restart and Wi-Fi connection dropping).

### 2. The Bridge (Linux Host)

1. Install requirements: `pip install -r requirements.txt`
2. Copy `config.example.yaml` to `config.yaml` (network/layout/brightness/web settings) and `.env.example` to `.env` (`BUSYBAR_TOKEN` and optional web password).
3. Run the script: `python3 repeater.py`

## ⚙️ Configuration Reference

### MicroPython Config (`main.py`)

Found at the top of `main.py`:

* `WIFI_SSID` / `WIFI_PASSWORD`: Your 2.4GHz Wi-Fi network credentials.
* `UDP_PORT`: Port to listen on (Default `4048`).
* `STATIC_IP` / `SUBNET_MASK` / `GATEWAY` / `DNS_SERVER`: **Crucial for stability.** Static network configuration for the receiver. `STATIC_IP` must match `PANEL_IP` in `repeater.py` (Default `192.168.1.3`). This bypasses router DHCP assignment delays. Alternatively, make sure to setup Static DHCP on your router.

### Linux Bridge Config (`config.yaml` + `.env`)

Configuration is split into two files next to `repeater.py`:

* **`config.yaml`** *(see `config.example.yaml`)* — shareable, non-secret settings (automatically updated atomically when saving from the web UI):
  * `network`: `busybar_ip`, `panel_ip`, `panel_port`, `poll_interval`, `dry_run`.
  * `layout`: `enable_crop`, `crop_left`/`crop_right`/`crop_top`/`crop_bottom`, `target_w`/`target_h`, `offset_x`/`offset_y`.
  * `brightness`: `mode` (`manual`, `auto`, or `schedule`), `manual`, `auto` (`min`, `max`, `sensor_min`, `sensor_max`, `gamma`), `off_schedule` (`enabled`, `start_hour`, `end_hour` — applies across all modes), and `schedule` (`evening_start_hour`, `evening_brightness`, `day_brightness`).
  * `web` *(non-editable via HTTP to prevent lockout)*:
    * `enabled`: `true` / `false` (disable the entire web server).
    * `allow_config_edits`: `true` / `false` (disable only writes to make the dashboard strictly read-only).
    * `auth_scope`: `none`, `write` (require Basic Auth only to save config), or `all` (require Basic Auth for the entire dashboard).
    * `host`, `port`, `allowed_subnets` (CIDR allowlist), `panel_ping_interval`.
* **`.env`** *(see `.env.example`, `chmod 600`)* — secrets only:
  * `BUSYBAR_TOKEN`: Your BUSY Bar HTTP API PIN.
  * `WEB_USERNAME` & `WEB_PASSWORD`: Optional HTTP Basic Auth credentials (required when `web.auth_scope` is `write` or `all`).
  * `CONFIG_PATH`: Optional custom path to `config.yaml`.

> Web API endpoints: `GET /api/status`, `GET/POST /api/config` (CSRF-protected JSON, applied live without restart), and `GET /api/frame.rgb?mode=panel|preview|source`. If `ufw` is enabled, scope access to your LAN subnet (e.g., `sudo ufw allow from <LAN_CIDR> to any port 8080 proto tcp`).

## 🔄 Autostart & Updating

### Autostart the Bridge on Linux (`systemd --user`)

1. Create a virtual environment and install dependencies:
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
3. Enable, start, and allow boot autostart without an active login:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now busybar-repeater.service
   loginctl enable-linger "$USER"
   ```

> Moving the bridge to a different Linux host requires no changes on the LED controller—it listens on `0.0.0.0:4048` and accepts frames from any sender on the LAN.

### Updating the Server Bridge

1. Deploy the updated Python modules (leaving `config.yaml` and `.env` untouched on the server):
   ```bash
   scp repeater.py config_store.py web_ui.py <server>:~/busybar-repeater/
   ```
2. *(If dependencies changed)* Install new packages into the venv:
   ```bash
   ssh <server> '~/busybar-repeater/bin/pip install <package>'
   ```
3. Restart the service and check logs:
   ```bash
   ssh <server> 'systemctl --user restart busybar-repeater.service && journalctl --user -u busybar-repeater.service -n 20'
   ```

### Updating the LED Controller (`main.py` / Firmware)

1. Unplug the 5V/3A power supply and connect the Interstate 75 W over USB-C.
2. Upload the updated `main.py` (keeping your local Wi-Fi credentials and static IP):
   * **Thonny:** Open `main.py` → **File → Save copy → MicroPython device → `main.py`**, then soft-reboot (`Ctrl+D`).
   * **CLI (`mpremote`):**
     ```bash
     mpremote connect auto fs cp main.py :main.py + reset
     ```
3. Disconnect USB and reconnect the 5V/3A power supply.
