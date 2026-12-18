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

## 🖥️ Web Monitor

`repeater.py` serves a built-in, read-only dashboard at `http://<server>:8080` showing a live LED matrix preview, LED panel and BUSY Bar connection health, brightness telemetry, and active configuration (restricted to LAN subnets by default, with the API PIN hidden).

![Busy ReBar Web Dashboard](images/web_dashboard.png)

## 🚀 Quick Start

### 1. The Receiver (LED Panel)

1. Flash your Pimoroni Interstate 75 W (RP2350) with the latest official MicroPython firmware.
2. Update the Wi-Fi credentials in `main.py`.
3. Save `main.py` to the Interstate 75 W using Thonny.
4. Plug the board into a reliable **5V/3A** power supply (a standard 1A/2A phone charger may not be enough, leading to controller restart and Wi-Fi connection dropping).

### 2. The Bridge (Linux Host)

1. Install requirements: `pip install Pillow requests busylib`
2. Update `repeater.py` with your BUSY Bar's IP and API PIN.
3. Run the script: `python3 repeater.py`

## ⚙️ Configuration Reference

### MicroPython Config (`main.py`)

Found at the top of `main.py`:

* `WIFI_SSID` / `WIFI_PASSWORD`: Your 2.4GHz Wi-Fi network credentials.
* `UDP_PORT`: Port to listen on (Default `4048`).
* `STATIC_IP` / `SUBNET_MASK` / `GATEWAY` / `DNS_SERVER`: **Crucial for stability.** Static network configuration for the receiver. `STATIC_IP` must match `PANEL_IP` in `repeater.py` (Default `192.168.1.3`). This bypasses router DHCP assignment delays. Alternatively, make sure to setup Static DHCP on your router.

### Linux Bridge Config (`repeater.py` / `.env`)

Defaults live at the top of `repeater.py` and can be overridden via environment variables or a `.env` file placed next to `repeater.py` (see `.env.example`):

* **Network Setup:**
  * `BUSYBAR_IP` & `BUSYBAR_TOKEN`: The local IP and HTTP API PIN of your source BUSY Bar.
  * `PANEL_IP` & `PANEL_PORT`: The Static IP you assigned to your Interstate 75 W.
* **Scaling & Cropping:**
  * `ENABLE_CROP`: Set to `False` to smoothly scale the full screen. Set to `True` to crop the edges.
  * `CROP_LEFT` / `CROP_RIGHT` / `CROP_TOP` / `CROP_BOTTOM`: If `ENABLE_CROP` is `True`, these define how many pixels to slice inwards from each edge (e.g., `4` on left and right trims a 72px wide image down to 64px).
  * `OFFSET_X` / `OFFSET_Y`: Fine-tune the horizontal and vertical placement of the final image on the 64x32 black canvas.
* **Brightness Modes:**
  * `BRIGHTNESS_MODE`: `"manual"` (fixed `MANUAL_BRIGHTNESS`), `"auto"` (follows the BUSY Bar's ambient light sensor via `/api/status/ws` `actual_brightness`), or `"schedule"` (day/evening schedule).
  * **Auto Sensitivity:** `AUTO_BRIGHTNESS_MIN` / `AUTO_BRIGHTNESS_MAX` set the LED panel's low and high output limits (`0.0`–`1.0`); `AUTO_SENSOR_MIN` / `AUTO_SENSOR_MAX` (`0`–`100`) and `AUTO_BRIGHTNESS_GAMMA` tune how aggressively the panel responds to sensor changes.
  * **Off Schedule (all modes):** `OFF_SCHEDULE_ENABLED`, `OFF_START_HOUR`, and `OFF_END_HOUR` turn the panel fully off during quiet/overnight hours—even in `auto` and `manual` modes.
* **Read-Only Web Dashboard:**
  * `WEB_ENABLED` (`True`), `WEB_HOST` (`0.0.0.0` or your server's LAN IP), `WEB_PORT` (`8080`), `PANEL_PING_INTERVAL` (`10`s).
  * **LAN Security:** `WEB_ALLOWED_SUBNETS` restricts access by CIDR (private/LAN subnets only by default); optional HTTP Basic Auth via `WEB_USERNAME` & `WEB_PASSWORD`; responses include CSP/`X-Frame-Options`/`nosniff` headers and redact the API PIN from status/errors. If `ufw` is enabled on the server, scope the firewall rule to your LAN subnet (e.g., `sudo ufw allow from <LAN_CIDR> to any port 8080 proto tcp`).
  * Open `http://<server>:8080` to view LED controller reachability (ICMP ping + UDP stats), BUSY Bar connection status, a live LED matrix visualization (`Panel Output`, `Full-Brightness Preview`, and `Busy Bar Source`), brightness telemetry, and read-only configuration (API PIN masked).
  * Exposes JSON `/api/status` and binary `/api/frame.rgb?mode=panel|preview|source`.

## 🔄 Autostart & Updating

### Autostart the Bridge on Linux (`systemd --user`)

1. Create a virtual environment and install dependencies:
   ```bash
   python3 -m venv ~/busybar-repeater
   ~/busybar-repeater/bin/pip install Pillow busylib
   cp repeater.py ~/busybar-repeater/repeater.py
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

### Updating the Server Bridge (`repeater.py`)

1. Edit `repeater.py` (keeping your local IPs and API PIN intact).
2. Deploy to the server:
   ```bash
   scp repeater.py <server>:~/busybar-repeater/repeater.py
   ```
3. *(If dependencies changed)* Install new packages into the venv:
   ```bash
   ssh <server> '~/busybar-repeater/bin/pip install <package>'
   ```
4. Restart the service and check logs:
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
