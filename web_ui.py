from __future__ import annotations

import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

from config_store import (
    Config,
    ConfigValidationError,
    Secrets,
    is_client_ip_allowed,
)

MAX_POST_BYTES = 16 * 1024
CSRF_HEADER_NAME = "X-Requested-With"
CSRF_HEADER_VALUE = "BusyReBar"


class WebBridgeState(Protocol):
    secrets: Secrets

    def get_config(self) -> Config: ...
    def get_config_version(self) -> int: ...
    def apply_config_update(self, patch: Any) -> tuple[Config, int]: ...
    def to_status_dict(self) -> dict[str, Any]: ...
    def get_frame(self, mode: str) -> tuple[bytes, int, int, int, float]: ...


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
    --panel: #11161d;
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
  .badge.dirty { color: var(--warn); border-color: rgba(210,153,34,0.5); background: rgba(210,153,34,0.12); }
  .badge.ok-pill { color: var(--ok); border-color: rgba(63,185,80,0.45); background: rgba(63,185,80,0.12); }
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
    border-radius: 10px; padding: 16px; min-width: 0;
  }
  .card h2 {
    margin: 0 0 12px; font-size: 0.9rem; text-transform: uppercase;
    letter-spacing: 0.06em; color: var(--muted);
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    flex-wrap: wrap;
  }
  .kv {
    display: flex; justify-content: space-between; gap: 10px;
    padding: 5px 0; border-bottom: 1px solid #21262d; font-size: 0.88rem;
  }
  .kv:last-child { border-bottom: none; }
  .kv span:first-child { color: var(--muted); flex-shrink: 0; }
  .kv span:last-child { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; text-align: right; min-width: 0; overflow-wrap: anywhere; }
  .matrix-wrap { display: flex; flex-direction: column; align-items: center; gap: 12px; }
  .bezel {
    background: #050608; padding: 14px; border-radius: 12px;
    border: 2px solid #262c36; box-shadow: inset 0 0 24px #000;
    width: 100%; max-width: 760px; display: flex; justify-content: center;
  }
  canvas {
    width: 100%; height: auto; image-rendering: pixelated;
    background: #07080a; border-radius: 4px;
  }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; justify-content: center; }
  button.tab, button.btn {
    background: #1f2630; color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 12px; font-size: 0.82rem; cursor: pointer;
  }
  button.tab.active {
    background: var(--accent); color: #08101c; border-color: var(--accent); font-weight: 600;
  }
  button.btn.primary {
    background: var(--ok); color: #07140a; border-color: var(--ok); font-weight: 600;
  }
  button.btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .cfg-tabs {
    display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 14px;
    border-bottom: 1px solid var(--border); padding-bottom: 10px;
  }
  .cfg-pane { display: none; }
  .cfg-pane.active { display: block; }
  .form-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 12px 16px;
  }
  .field {
    display: flex; flex-direction: column; gap: 6px;
    min-width: 0; overflow: hidden;
    background: var(--panel); border: 1px solid #222833;
    border-radius: 8px; padding: 10px 12px;
  }
  .field label {
    font-size: 0.78rem; color: var(--muted);
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    flex-wrap: wrap;
  }
  .field label strong { color: var(--text); font-weight: 600; }
  .field input[type="text"],
  .field input[type="number"],
  .field select {
    width: 100%; min-width: 0; max-width: 100%;
    background: var(--bg); color: var(--text);
    border: 1px solid var(--border); border-radius: 6px;
    padding: 6px 8px; font-size: 0.88rem;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .field input:disabled, .field select:disabled { opacity: 0.6; cursor: not-allowed; }
  .slider-row {
    display: flex; align-items: center; gap: 8px;
    width: 100%; min-width: 0;
  }
  .slider-row input[type="range"] {
    flex: 1 1 0; min-width: 0; width: 100%; margin: 0;
    accent-color: var(--accent);
  }
  .field .slider-row input[type="number"] {
    flex: 0 0 72px; width: 72px; min-width: 0;
  }
  .toggle-row {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    font-size: 0.86rem;
  }
  .toggle-row input[type="checkbox"] {
    width: 18px; height: 18px; flex-shrink: 0; accent-color: var(--accent);
  }
  .sub-section {
    margin-top: 12px; padding-top: 12px; border-top: 1px solid #21262d;
  }
  .sub-title {
    margin: 0 0 10px; font-size: 0.78rem; color: var(--accent);
    text-transform: uppercase; letter-spacing: 0.05em;
  }
  .mode-group { display: none; }
  .mode-group.active { display: block; }
  .actions {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px; margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border);
  }
  .msg {
    font-size: 0.83rem; padding: 7px 10px; border-radius: 6px; display: none;
  }
  .msg.ok {
    display: block; color: #aff5b4;
    background: rgba(63,185,80,0.14); border: 1px solid rgba(63,185,80,0.45);
  }
  .msg.err {
    display: block; color: #ffa198;
    background: rgba(248,81,73,0.14); border: 1px solid rgba(248,81,73,0.45);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .hint { font-size: 0.76rem; color: var(--muted); margin-top: 4px; }
  .err-box {
    margin-top: 8px; padding: 8px 10px; border-radius: 6px;
    background: rgba(248, 81, 73, 0.12); border: 1px solid rgba(248, 81, 73, 0.4);
    color: #ffa198; font-size: 0.8rem; font-family: monospace; word-break: break-word;
    display: none;
  }
  .sensor-readout {
    display: inline-flex; align-items: center; gap: 6px;
  }
  .bulb-icon {
    width: 18px; height: 18px; flex-shrink: 0; display: block;
    transition: filter 0.25s ease;
  }
  footer { margin-top: 16px; text-align: center; color: var(--muted); font-size: 0.78rem; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Busy ReBar Bridge</h1>
    <span class="badge" id="hdr-time">--</span>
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
        <button class="tab active" data-view="panel">Panel Output (64x32)</button>
        <button class="tab" data-view="preview">Full-Brightness Preview (64x32)</button>
        <button class="tab" data-view="source">Busy Bar Source (72x16)</button>
      </div>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <h2><span>LED Panel Controller</span><span id="panel-pill" class="badge"><span class="dot warn"></span>Checking</span></h2>
      <div class="kv"><span>Address</span><span id="panel-addr">--</span></div>
      <div class="kv"><span>Ping Latency</span><span id="panel-lat">--</span></div>
      <div class="kv"><span>Last UDP Sent</span><span id="panel-udp">--</span></div>
      <div class="err-box" id="panel-err"></div>
    </div>

    <div class="card">
      <h2><span>Busy Bar Source</span><span id="bar-pill" class="badge"><span class="dot warn"></span>Checking</span></h2>
      <div class="kv"><span>Address</span><span id="bar-addr">--</span></div>
      <div class="kv"><span>Capture Rate</span><span id="bar-fps">--</span></div>
      <div class="kv"><span>Last Frame</span><span id="bar-age">--</span></div>
      <div class="err-box" id="bar-err"></div>
    </div>

    <div class="card">
      <h2><span>Brightness &amp; Light Sensor</span><span id="bright-mode" class="badge">--</span></h2>
      <div class="kv">
        <span>Busy Bar Light Sensor</span>
        <span class="sensor-readout">
          <svg class="bulb-icon" id="bulb-icon" viewBox="0 0 24 24" aria-hidden="true">
            <defs>
              <clipPath id="bulb-globe-clip">
                <path d="M9 16 C9 14.4 6.8 13 6.2 10.6 A6 6 0 1 1 17.8 10.6 C17.2 13 15 14.4 15 16 Z" />
              </clipPath>
              <linearGradient id="bulb-grad" x1="0" y1="1" x2="0" y2="0">
                <stop offset="0%" stop-color="#f59e0b" />
                <stop offset="100%" stop-color="#fde047" />
              </linearGradient>
            </defs>
            <path d="M9 16 C9 14.4 6.8 13 6.2 10.6 A6 6 0 1 1 17.8 10.6 C17.2 13 15 14.4 15 16 Z" fill="#1b222c" />
            <g clip-path="url(#bulb-globe-clip)">
              <rect id="bulb-fill" x="4" y="16" width="16" height="0" fill="url(#bulb-grad)" />
            </g>
            <path d="M9 16 C9 14.4 6.8 13 6.2 10.6 A6 6 0 1 1 17.8 10.6 C17.2 13 15 14.4 15 16 Z" fill="none" stroke="#9aa4b2" stroke-width="1.6" stroke-linejoin="round" />
            <line x1="9.5" y1="18.6" x2="14.5" y2="18.6" stroke="#9aa4b2" stroke-width="1.6" stroke-linecap="round" />
            <line x1="10.4" y1="21.2" x2="13.6" y2="21.2" stroke="#9aa4b2" stroke-width="1.6" stroke-linecap="round" />
          </svg>
          <span id="sensor-factual">--%</span>
        </span>
      </div>
      <div class="kv"><span>Panel Output</span><span id="bright-eff">--</span></div>
      <div class="kv" id="bright-map-row" style="display:none;"><span>Auto Preview</span><span id="bright-map">--</span></div>
      <div class="kv"><span>Sensor Range / Updated</span><span id="bright-range">--</span></div>
    </div>
  </div>

  <div class="card">
    <h2>
      <span>Configuration</span>
      <span style="display:flex; gap:8px; align-items:center;">
        <span class="badge dirty" id="dirty-badge" style="display:none;">Unsaved changes</span>
        <span class="badge" id="cfg-edit-badge">--</span>
      </span>
    </h2>

    <div class="cfg-tabs">
      <button class="tab active" data-pane="pane-brightness">Brightness</button>
      <button class="tab" data-pane="pane-layout">Layout &amp; Crop</button>
      <button class="tab" data-pane="pane-network">Network</button>
      <button class="tab" data-pane="pane-web">Web &amp; Security (Read-Only)</button>
    </div>

    <form id="cfg-form">
      <!-- BRIGHTNESS -->
      <div class="cfg-pane active" id="pane-brightness">
        <div class="form-grid">
          <div class="field">
            <label for="b-mode"><strong>Brightness Mode</strong></label>
            <select id="b-mode">
              <option value="manual">Manual (Fixed)</option>
              <option value="auto">Auto (Busy Bar Light Sensor)</option>
              <option value="schedule">Time Schedule (Day / Evening)</option>
            </select>
            <div class="hint">Changes apply immediately on the next frame.</div>
          </div>

          <div class="field">
            <label for="b-manual"><strong>Manual / Fallback Brightness</strong><span id="b-manual-lbl">70%</span></label>
            <div class="slider-row">
              <input type="range" id="b-manual-range" min="0" max="1" step="0.01" />
              <input type="number" id="b-manual" min="0" max="1" step="0.01" />
            </div>
            <div class="hint">Used in Manual mode, and while Auto waits for its first sensor event.</div>
          </div>
        </div>

        <div class="sub-section mode-group" id="group-auto">
          <h3 class="sub-title">Auto Sensor Limits &amp; Sensitivity</h3>
          <div class="form-grid">
            <div class="field">
              <label for="b-auto-min"><strong>Low Output Limit</strong><span id="b-auto-min-lbl">15%</span></label>
              <div class="slider-row">
                <input type="range" id="b-auto-min-range" min="0" max="1" step="0.01" />
                <input type="number" id="b-auto-min" min="0" max="1" step="0.01" />
              </div>
            </div>
            <div class="field">
              <label for="b-auto-max"><strong>High Output Limit</strong><span id="b-auto-max-lbl">85%</span></label>
              <div class="slider-row">
                <input type="range" id="b-auto-max-range" min="0" max="1" step="0.01" />
                <input type="number" id="b-auto-max" min="0" max="1" step="0.01" />
              </div>
            </div>
            <div class="field">
              <label for="b-sensor-min"><strong>Sensor Min (0–100)</strong></label>
              <input type="number" id="b-sensor-min" min="0" max="100" step="1" />
            </div>
            <div class="field">
              <label for="b-sensor-max"><strong>Sensor Max (0–100)</strong></label>
              <input type="number" id="b-sensor-max" min="0" max="100" step="1" />
            </div>
            <div class="field">
              <label for="b-gamma"><strong>Sensitivity Gamma</strong><span id="b-gamma-lbl">1.0</span></label>
              <div class="slider-row">
                <input type="range" id="b-gamma-range" min="0.2" max="3.0" step="0.05" />
                <input type="number" id="b-gamma" min="0.1" max="5.0" step="0.05" />
              </div>
              <div class="hint">&lt;1.0 brighter in dim light &bull; 1.0 linear &bull; &gt;1.0 dimmer</div>
            </div>
          </div>
        </div>

        <div class="sub-section mode-group" id="group-schedule">
          <h3 class="sub-title">Day / Evening Schedule</h3>
          <div class="form-grid">
            <div class="field">
              <label for="b-day"><strong>Day Brightness</strong><span id="b-day-lbl">70%</span></label>
              <div class="slider-row">
                <input type="range" id="b-day-range" min="0" max="1" step="0.01" />
                <input type="number" id="b-day" min="0" max="1" step="0.01" />
              </div>
            </div>
            <div class="field">
              <label for="b-evening"><strong>Evening Brightness</strong><span id="b-evening-lbl">40%</span></label>
              <div class="slider-row">
                <input type="range" id="b-evening-range" min="0" max="1" step="0.01" />
                <input type="number" id="b-evening" min="0" max="1" step="0.01" />
              </div>
            </div>
            <div class="field">
              <label for="b-evening-hour"><strong>Evening Start Hour (0–23)</strong></label>
              <input type="number" id="b-evening-hour" min="0" max="23" step="1" />
            </div>
          </div>
        </div>

        <div class="sub-section">
          <h3 class="sub-title">Quiet / Off Hours (Applies to All Modes)</h3>
          <div class="form-grid">
            <div class="field">
              <div class="toggle-row">
                <label for="b-off-en" style="margin:0;"><strong>Turn Screen Fully Off Overnight</strong></label>
                <input type="checkbox" id="b-off-en" />
              </div>
              <div class="hint">Forces 0% output during the window below, even in Auto or Manual mode.</div>
            </div>
            <div class="field">
              <label for="b-off-start"><strong>Off Start Hour (0–23)</strong></label>
              <input type="number" id="b-off-start" min="0" max="23" step="1" />
            </div>
            <div class="field">
              <label for="b-off-end"><strong>Off End Hour (0–23)</strong></label>
              <input type="number" id="b-off-end" min="0" max="23" step="1" />
            </div>
          </div>
        </div>
      </div>

      <!-- LAYOUT -->
      <div class="cfg-pane" id="pane-layout">
        <div class="form-grid">
          <div class="field">
            <div class="toggle-row">
              <label for="l-crop-en" style="margin:0;"><strong>Enable Inward Cropping</strong></label>
              <input type="checkbox" id="l-crop-en" />
            </div>
            <div class="hint">Off = bilinear scale full 72x16 to 64x14. On = crop edges &amp; resize.</div>
          </div>
          <div class="field">
            <label for="l-off-x"><strong>Offset X (-64..64)</strong></label>
            <input type="number" id="l-off-x" min="-64" max="64" step="1" />
          </div>
          <div class="field">
            <label for="l-off-y"><strong>Offset Y (-32..32)</strong></label>
            <input type="number" id="l-off-y" min="-32" max="32" step="1" />
          </div>
          <div class="field crop-only">
            <label for="l-crop-l"><strong>Crop Left (px)</strong></label>
            <input type="number" id="l-crop-l" min="0" max="71" step="1" />
          </div>
          <div class="field crop-only">
            <label for="l-crop-r"><strong>Crop Right (px)</strong></label>
            <input type="number" id="l-crop-r" min="0" max="71" step="1" />
          </div>
          <div class="field crop-only">
            <label for="l-crop-t"><strong>Crop Top (px)</strong></label>
            <input type="number" id="l-crop-t" min="0" max="15" step="1" />
          </div>
          <div class="field crop-only">
            <label for="l-crop-b"><strong>Crop Bottom (px)</strong></label>
            <input type="number" id="l-crop-b" min="0" max="15" step="1" />
          </div>
          <div class="field crop-only">
            <label for="l-tw"><strong>Target Width (1–64)</strong></label>
            <input type="number" id="l-tw" min="1" max="64" step="1" />
          </div>
          <div class="field crop-only">
            <label for="l-th"><strong>Target Height (1–32)</strong></label>
            <input type="number" id="l-th" min="1" max="32" step="1" />
          </div>
        </div>
      </div>

      <!-- NETWORK -->
      <div class="cfg-pane" id="pane-network">
        <div class="form-grid">
          <div class="field">
            <label for="n-bar-ip"><strong>Busy Bar IP / Host</strong></label>
            <input type="text" id="n-bar-ip" />
          </div>
          <div class="field">
            <label for="n-panel-ip"><strong>LED Panel IP / Host</strong></label>
            <input type="text" id="n-panel-ip" />
          </div>
          <div class="field">
            <label for="n-panel-port"><strong>LED Panel UDP Port</strong></label>
            <input type="number" id="n-panel-port" min="1" max="65535" step="1" />
          </div>
          <div class="field">
            <label for="n-poll"><strong>Poll Interval (seconds)</strong></label>
            <input type="number" id="n-poll" min="0.05" max="60" step="0.05" />
          </div>
          <div class="field">
            <div class="toggle-row">
              <label for="n-dry" style="margin:0;"><strong>Dry-Run (Suppress UDP)</strong></label>
              <input type="checkbox" id="n-dry" />
            </div>
            <div class="hint">Keep capturing &amp; previewing without sending packets to the LED panel.</div>
          </div>
        </div>
      </div>

      <!-- WEB & SECURITY (READ-ONLY) -->
      <div class="cfg-pane" id="pane-web">
        <div id="ro-web-list"></div>
        <div class="hint" style="margin-top:10px;">
          Web binding, access controls, and secrets (<code>.env</code>) are read-only here to prevent lockout. Edit <code>config.yaml</code> / <code>.env</code> on the server and restart to change them.
        </div>
      </div>

      <div class="actions" id="cfg-actions">
        <div id="cfg-msg" class="msg"></div>
        <div style="display:flex; gap:8px; margin-left:auto;">
          <button type="button" class="btn" id="btn-reset">Reset</button>
          <button type="submit" class="btn primary" id="btn-save">Save &amp; Apply</button>
        </div>
      </div>
    </form>
  </div>

  <footer>
    Auto-refreshing status &amp; frame preview &bull; Uptime: <span id="uptime">--</span>
  </footer>
</div>

<script>
const canvas = document.getElementById("led-canvas");
const ctx = canvas.getContext("2d");
const form = document.getElementById("cfg-form");
let viewMode = "panel";
let allowEdits = false;
let dirty = false;
let loadedVersion = -1;
let lastServerConfig = null;
let sessionAuthHeader = null;

function $(id) { return document.getElementById(id); }

function bindSlider(rangeId, numId, labelId, isPct) {
  const r = $(rangeId), n = $(numId), lbl = $(labelId);
  const updateLbl = (v) => {
    if (!lbl) return;
    lbl.textContent = isPct ? `${Math.round(parseFloat(v || 0) * 100)}%` : String(v);
  };
  r.addEventListener("input", () => { n.value = r.value; updateLbl(r.value); markDirty(); });
  n.addEventListener("input", () => { r.value = n.value; updateLbl(n.value); markDirty(); });
}

bindSlider("b-manual-range", "b-manual", "b-manual-lbl", true);
bindSlider("b-auto-min-range", "b-auto-min", "b-auto-min-lbl", true);
bindSlider("b-auto-max-range", "b-auto-max", "b-auto-max-lbl", true);
bindSlider("b-gamma-range", "b-gamma", "b-gamma-lbl", false);
bindSlider("b-day-range", "b-day", "b-day-lbl", true);
bindSlider("b-evening-range", "b-evening", "b-evening-lbl", true);

document.querySelectorAll("button[data-view]").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("button[data-view]").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    viewMode = btn.dataset.view;
    refreshFrame();
  });
});

document.querySelectorAll("button[data-pane]").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("button[data-pane]").forEach(b => b.classList.remove("active"));
    document.querySelectorAll(".cfg-pane").forEach(p => p.classList.remove("active"));
    btn.classList.add("active");
    $(btn.dataset.pane).classList.add("active");
  });
});

function updateConditionalFields() {
  const mode = $("b-mode").value;
  $("group-auto").classList.toggle("active", mode === "auto");
  $("group-schedule").classList.toggle("active", mode === "schedule");
  const cropOn = $("l-crop-en").checked;
  document.querySelectorAll(".crop-only").forEach(el => {
    el.style.opacity = cropOn ? "1" : "0.45";
  });
}

function markDirty() {
  if (!allowEdits) return;
  dirty = true;
  $("dirty-badge").style.display = "inline-flex";
}

function clearDirty() {
  dirty = false;
  $("dirty-badge").style.display = "none";
}

form.addEventListener("input", () => { updateConditionalFields(); markDirty(); });
form.addEventListener("change", () => { updateConditionalFields(); markDirty(); });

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

function showMsg(kind, text) {
  const box = $("cfg-msg");
  box.className = `msg ${kind}`;
  box.textContent = text;
}

function populateForm(settings) {
  lastServerConfig = settings;
  const b = settings.brightness;
  $("b-mode").value = b.mode;
  $("b-manual").value = b.manual; $("b-manual-range").value = b.manual; $("b-manual-lbl").textContent = `${Math.round(b.manual * 100)}%`;
  $("b-auto-min").value = b.auto.min; $("b-auto-min-range").value = b.auto.min; $("b-auto-min-lbl").textContent = `${Math.round(b.auto.min * 100)}%`;
  $("b-auto-max").value = b.auto.max; $("b-auto-max-range").value = b.auto.max; $("b-auto-max-lbl").textContent = `${Math.round(b.auto.max * 100)}%`;
  $("b-sensor-min").value = b.auto.sensor_min;
  $("b-sensor-max").value = b.auto.sensor_max;
  $("b-gamma").value = b.auto.gamma; $("b-gamma-range").value = b.auto.gamma; $("b-gamma-lbl").textContent = String(b.auto.gamma);
  $("b-off-en").checked = !!b.off_schedule.enabled;
  $("b-off-start").value = b.off_schedule.start_hour;
  $("b-off-end").value = b.off_schedule.end_hour;
  $("b-day").value = b.schedule.day_brightness; $("b-day-range").value = b.schedule.day_brightness; $("b-day-lbl").textContent = `${Math.round(b.schedule.day_brightness * 100)}%`;
  $("b-evening").value = b.schedule.evening_brightness; $("b-evening-range").value = b.schedule.evening_brightness; $("b-evening-lbl").textContent = `${Math.round(b.schedule.evening_brightness * 100)}%`;
  $("b-evening-hour").value = b.schedule.evening_start_hour;

  const l = settings.layout;
  $("l-crop-en").checked = !!l.enable_crop;
  $("l-crop-l").value = l.crop_left;
  $("l-crop-r").value = l.crop_right;
  $("l-crop-t").value = l.crop_top;
  $("l-crop-b").value = l.crop_bottom;
  $("l-tw").value = l.target_w;
  $("l-th").value = l.target_h;
  $("l-off-x").value = l.offset_x;
  $("l-off-y").value = l.offset_y;

  const n = settings.network;
  $("n-bar-ip").value = n.busybar_ip;
  $("n-panel-ip").value = n.panel_ip;
  $("n-panel-port").value = n.panel_port;
  $("n-poll").value = n.poll_interval;
  $("n-dry").checked = !!n.dry_run;

  updateConditionalFields();
  clearDirty();
}

function setFormEditable(editable) {
  allowEdits = editable;
  form.querySelectorAll("input, select").forEach(el => { el.disabled = !editable; });
  $("cfg-actions").style.display = editable ? "flex" : "none";
  $("cfg-edit-badge").textContent = editable ? "Live Editable (YAML)" : "Read-Only";
  $("cfg-edit-badge").className = editable ? "badge ok-pill" : "badge";
}

function renderWebReadonly(settings) {
  const container = $("ro-web-list");
  container.innerHTML = "";
  const rows = [
    ["web.host", settings.web.host],
    ["web.port", settings.web.port],
    ["web.allow_config_edits", settings.web.allow_config_edits],
    ["web.auth_scope", settings.web.auth_scope],
    ["web.allowed_subnets", (settings.web.allowed_subnets || []).join(", ")],
    ["web.panel_ping_interval", `${settings.web.panel_ping_interval}s`],
    ["secrets.busybar_token", settings.secrets.busybar_token],
    ["secrets.web_basic_auth", settings.secrets.web_basic_auth],
  ];
  for (const [k, v] of rows) {
    const div = document.createElement("div");
    div.className = "kv";
    const s1 = document.createElement("span"); s1.textContent = k;
    const s2 = document.createElement("span"); s2.textContent = String(v);
    div.append(s1, s2);
    container.appendChild(div);
  }
}

function collectPayload() {
  return {
    network: {
      busybar_ip: $("n-bar-ip").value.trim(),
      panel_ip: $("n-panel-ip").value.trim(),
      panel_port: parseInt($("n-panel-port").value, 10),
      poll_interval: parseFloat($("n-poll").value),
      dry_run: $("n-dry").checked,
    },
    layout: {
      enable_crop: $("l-crop-en").checked,
      crop_left: parseInt($("l-crop-l").value, 10),
      crop_right: parseInt($("l-crop-r").value, 10),
      crop_top: parseInt($("l-crop-t").value, 10),
      crop_bottom: parseInt($("l-crop-b").value, 10),
      target_w: parseInt($("l-tw").value, 10),
      target_h: parseInt($("l-th").value, 10),
      offset_x: parseInt($("l-off-x").value, 10),
      offset_y: parseInt($("l-off-y").value, 10),
    },
    brightness: {
      mode: $("b-mode").value,
      manual: parseFloat($("b-manual").value),
      auto: {
        min: parseFloat($("b-auto-min").value),
        max: parseFloat($("b-auto-max").value),
        sensor_min: parseInt($("b-sensor-min").value, 10),
        sensor_max: parseInt($("b-sensor-max").value, 10),
        gamma: parseFloat($("b-gamma").value),
      },
      off_schedule: {
        enabled: $("b-off-en").checked,
        start_hour: parseInt($("b-off-start").value, 10),
        end_hour: parseInt($("b-off-end").value, 10),
      },
      schedule: {
        evening_start_hour: parseInt($("b-evening-hour").value, 10),
        evening_brightness: parseFloat($("b-evening").value),
        day_brightness: parseFloat($("b-day").value),
      },
    },
  };
}

$("btn-reset").addEventListener("click", () => {
  if (lastServerConfig) {
    populateForm(lastServerConfig);
    $("cfg-msg").className = "msg";
  }
});

form.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  if (!allowEdits) return;
  $("btn-save").disabled = true;
  showMsg("ok", "Saving...");
  const payload = JSON.stringify(collectPayload());

  const sendSave = async (authHeader) => {
    const hdrs = {
      "Content-Type": "application/json",
      "X-Requested-With": "BusyReBar",
    };
    if (authHeader) hdrs["Authorization"] = authHeader;
    return fetch("/api/config", {
      method: "POST",
      credentials: "same-origin",
      headers: hdrs,
      body: payload,
    });
  };

  try {
    let res = await sendSave(sessionAuthHeader);
    if (res.status === 401) {
      const user = window.prompt("Enter web username to save settings:");
      if (user !== null) {
        const pass = window.prompt("Enter web password:");
        if (pass !== null) {
          sessionAuthHeader = "Basic " + btoa(`${user}:${pass}`);
          res = await sendSave(sessionAuthHeader);
          if (res.status === 401) sessionAuthHeader = null;
        }
      }
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const detail = data.fields
        ? Object.entries(data.fields).map(([k, v]) => `${k}: ${v}`).join(" | ")
        : (data.error || `HTTP ${res.status}`);
      showMsg("err", detail);
      return;
    }
    loadedVersion = data.config_version ?? (loadedVersion + 1);
    if (lastServerConfig && data.config) {
      populateForm({ ...lastServerConfig, ...data.config });
    } else {
      clearDirty();
    }
    showMsg("ok", "Saved to config.yaml and applied live.");
    refreshStatus();
    refreshFrame();
  } catch (err) {
    showMsg("err", String(err));
  } finally {
    $("btn-save").disabled = false;
  }
});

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

function updateBulbIcon(pct) {
  const fill = $("bulb-fill");
  const icon = $("bulb-icon");
  const clamped = (pct === null || pct === undefined) ? 0 : Math.max(0, Math.min(100, pct));
  const globeTop = 2;
  const globeBottom = 16;
  const h = (clamped / 100) * (globeBottom - globeTop);
  fill.setAttribute("y", (globeBottom - h).toFixed(2));
  fill.setAttribute("height", h.toFixed(2));
  icon.style.filter = clamped > 0
    ? `drop-shadow(0 0 ${(2 + (clamped / 100) * 5).toFixed(1)}px rgba(250, 204, 21, ${(0.25 + (clamped / 100) * 0.55).toFixed(2)}))`
    : "none";
}

async function refreshStatus() {
  try {
    const res = await fetch("/api/status", { cache: "no-store", credentials: "same-origin" });
    if (!res.ok) return;
    const d = await res.json();

    $("hdr-time").textContent = d.local_time;
    $("uptime").textContent = fmtUptime(d.uptime_s);

    const pPill = $("panel-pill");
    if (d.panel.reachable === true) setPill(pPill, "ok", "Active");
    else if (d.panel.reachable === false) setPill(pPill, "err", "Offline");
    else setPill(pPill, "warn", "Checking");

    $("panel-addr").textContent = `${d.settings.network.panel_ip}:${d.settings.network.panel_port}`;
    $("panel-lat").textContent = d.panel.latency_ms !== null ? `${d.panel.latency_ms} ms` : "--";
    $("panel-udp").textContent = d.settings.network.dry_run ? "dry-run (disabled)" : fmtAge(d.panel.last_udp_age_s);
    const pErr = $("panel-err");
    if (d.panel.last_error) {
      pErr.textContent = d.panel.last_error;
      pErr.style.display = "block";
    } else {
      pErr.style.display = "none";
    }

    const bPill = $("bar-pill");
    if (d.busybar.connected && d.busybar.ws_connected) setPill(bPill, "ok", "Connected");
    else if (d.busybar.connected) setPill(bPill, "warn", "Connected (no WS)");
    else if (d.busybar.last_error) setPill(bPill, "err", "Error");
    else setPill(bPill, "warn", "Connecting");

    $("bar-addr").textContent = d.settings.network.busybar_ip;
    $("bar-fps").textContent = `${d.busybar.fps} fps`;
    $("bar-age").textContent = fmtAge(d.busybar.last_frame_age_s);

    const errBox = $("bar-err");
    const barErrMsg = d.busybar.last_error || (d.busybar.ws_error ? `Sensor WS: ${d.busybar.ws_error}` : "");
    if (barErrMsg) {
      errBox.textContent = barErrMsg;
      errBox.style.display = "block";
    } else {
      errBox.style.display = "none";
    }

    const br = d.brightness;
    const modeLabels = {
      off_schedule: "Off (Scheduled)",
      auto_sensor: "Auto",
      auto_waiting_for_sensor: "Auto (Fallback)",
      manual: "Manual",
      schedule_day: "Schedule (Day)",
      schedule_evening: "Schedule (Evening)",
    };
    $("bright-mode").textContent = modeLabels[br.source] || br.mode;
    $("bright-eff").textContent = `${br.effective_percent}%`;

    const mapRow = $("bright-map-row");
    if (br.sensor_brightness !== null && br.sensor_brightness !== undefined) {
      $("sensor-factual").textContent = `${br.sensor_brightness}%`;
      updateBulbIcon(br.sensor_brightness);
      const showPreview = br.mode !== "auto" && br.auto_preview_percent !== null;
      mapRow.style.display = showPreview ? "flex" : "none";
      if (showPreview) $("bright-map").textContent = `${br.auto_preview_percent}%`;
      const rangeStr = (br.sensor_min_seen !== null && br.sensor_max_seen !== null)
        ? `${br.sensor_min_seen}%–${br.sensor_max_seen}%`
        : "--";
      const timeStr = br.sensor_updated_local ? `${br.sensor_updated_local} (${fmtAge(br.sensor_age_s)})` : fmtAge(br.sensor_age_s);
      $("bright-range").textContent = `${rangeStr} • ${timeStr}`;
    } else {
      $("sensor-factual").textContent = "--%";
      updateBulbIcon(0);
      mapRow.style.display = "none";
      $("bright-range").textContent = "no readings yet";
    }

    setFormEditable(!!d.allow_config_edits);
    renderWebReadonly(d.settings);

    if (!dirty && d.config_version !== loadedVersion) {
      loadedVersion = d.config_version;
      populateForm(d.settings);
    }
  } catch (_) {}
}

async function refreshFrame() {
  try {
    const res = await fetch(`/api/frame.rgb?mode=${viewMode}`, { cache: "no-store", credentials: "same-origin" });
    if (!res.ok) return;
    const w = parseInt(res.headers.get("X-Width") || "64", 10);
    const h = parseInt(res.headers.get("X-Height") || "32", 10);
    const seq = res.headers.get("X-Frame-Seq") || "0";
    const bright = res.headers.get("X-Brightness") || "0";
    const buf = new Uint8Array(await res.arrayBuffer());
    if (buf.length === w * h * 3) {
      drawMatrix(buf, w, h);
      $("frame-meta").textContent = `Frame #${seq}`;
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


def create_web_server(state: WebBridgeState, host: str, port: int) -> ThreadingHTTPServer:
    """Create the hardened HTTP server exposing dashboard, telemetry, and live config editing."""
    startup_cfg = state.get_config()
    allowed_subnets = startup_cfg.web_allowed_subnets
    allow_config_edits = startup_cfg.web_allow_config_edits
    auth_scope = startup_cfg.web_auth_scope
    auth_user = state.secrets.web_username
    auth_pass = state.secrets.web_password
    has_auth_creds = state.secrets.has_web_auth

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
            try:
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
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return

        def _send_json(
            self,
            obj: dict[str, Any],
            status: int = HTTPStatus.OK,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(obj, indent=2).encode("utf-8")
            self._send_bytes(body, "application/json; charset=utf-8", extra_headers, status)

        def _check_access(self, *, is_write: bool) -> bool:
            client_ip = self.client_address[0] if self.client_address else ""
            if not is_client_ip_allowed(client_ip, allowed_subnets):
                self._send_json({"error": "forbidden"}, status=HTTPStatus.FORBIDDEN)
                return False

            need_auth = auth_scope == "all" or (auth_scope == "write" and is_write)
            if need_auth:
                if not has_auth_creds:
                    self._send_json(
                        {
                            "error": (
                                f"web.auth_scope={auth_scope!r} requires WEB_USERNAME and "
                                "WEB_PASSWORD in .env"
                            )
                        },
                        status=HTTPStatus.SERVICE_UNAVAILABLE,
                    )
                    return False

                header = self.headers.get("Authorization", "")
                if not header.startswith("Basic "):
                    self._send_json(
                        {"error": "authentication required"},
                        status=HTTPStatus.UNAUTHORIZED,
                        extra_headers={"WWW-Authenticate": 'Basic realm="Busy ReBar"'},
                    )
                    return False
                try:
                    decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
                    user, password = decoded.split(":", 1)
                except Exception:
                    user, password = "", ""
                if not (
                    secrets.compare_digest(user, auth_user)
                    and secrets.compare_digest(password, auth_pass)
                ):
                    self._send_json(
                        {"error": "invalid credentials"},
                        status=HTTPStatus.UNAUTHORIZED,
                        extra_headers={"WWW-Authenticate": 'Basic realm="Busy ReBar"'},
                    )
                    return False

            return True

        def _check_csrf(self) -> bool:
            ctype = self.headers.get("Content-Type", "")
            if not ctype.lower().startswith("application/json"):
                self._send_json(
                    {"error": "Content-Type must be application/json"},
                    status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                )
                return False

            if self.headers.get(CSRF_HEADER_NAME) != CSRF_HEADER_VALUE:
                self._send_json(
                    {"error": f"missing or invalid {CSRF_HEADER_NAME} header"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return False

            origin = self.headers.get("Origin")
            host_header = self.headers.get("Host")
            if origin and host_header:
                parsed_origin = urlparse(origin)
                if parsed_origin.netloc.lower() != host_header.lower():
                    self._send_json(
                        {"error": "cross-origin request blocked"},
                        status=HTTPStatus.FORBIDDEN,
                    )
                    return False
            return True

        def do_GET(self) -> None:
            if not self._check_access(is_write=False):
                return

            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_bytes(
                    DASHBOARD_HTML.encode("utf-8"),
                    "text/html; charset=utf-8",
                )
                return

            if parsed.path == "/api/status":
                self._send_json(state.to_status_dict())
                return

            if parsed.path == "/api/config":
                cfg = state.get_config()
                self._send_json(
                    {
                        "editable": allow_config_edits,
                        "config_version": state.get_config_version(),
                        "config": cfg.to_editable_dict(),
                    }
                )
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

            self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/api/config":
                if not self._check_access(is_write=True):
                    return
                self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)
                return

            if not self._check_access(is_write=True):
                return

            if not allow_config_edits:
                self._send_json(
                    {"error": "configuration editing is disabled (read-only mode)"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return

            if not self._check_csrf():
                return

            raw_len = self.headers.get("Content-Length", "0")
            try:
                content_length = int(raw_len)
            except ValueError:
                self._send_json({"error": "invalid Content-Length"}, status=HTTPStatus.BAD_REQUEST)
                return
            if content_length <= 0:
                self._send_json({"error": "empty request body"}, status=HTTPStatus.BAD_REQUEST)
                return
            if content_length > MAX_POST_BYTES:
                self._send_json(
                    {"error": "request body too large"},
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
                return

            def _reject_non_finite(token: str) -> Any:
                raise ValueError(f"non-finite JSON constant not allowed: {token}")

            try:
                raw_body = self.rfile.read(content_length)
                patch = json.loads(
                    raw_body.decode("utf-8"),
                    parse_constant=_reject_non_finite,
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(
                    {"error": f"invalid JSON: {exc}"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return

            try:
                updated_cfg, version = state.apply_config_update(patch)
            except ConfigValidationError as exc:
                self._send_json(
                    {"error": "validation failed", "fields": exc.errors},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            except OSError as exc:
                self._send_json(
                    {"error": f"failed to persist config.yaml: {exc}"},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return

            self._send_json(
                {
                    "ok": True,
                    "config_version": version,
                    "config": updated_cfg.to_editable_dict(),
                }
            )

    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True
        request_queue_size = 16

    return ReusableThreadingHTTPServer((host, port), Handler)
