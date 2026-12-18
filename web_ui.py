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
<title>BUSY ReBar web GUI</title>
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
    --cyan: #39d0d8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    padding: 18px 20px 28px;
  }
  .wrap { max-width: 1120px; margin: 0 auto; }

  /* Header & top-level navigation tabs */
  header {
    display: flex; flex-wrap: wrap; align-items: center;
    justify-content: space-between; gap: 12px; margin-bottom: 14px;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  h1 { margin: 0; font-size: 1.35rem; letter-spacing: 0.02em; }
  .header-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

  .main-tabs {
    display: flex; flex-wrap: wrap; gap: 6px;
    background: var(--card); border: 1px solid var(--border);
    border-radius: 10px; padding: 6px; margin-bottom: 16px;
  }
  .main-tab {
    background: transparent; color: var(--muted); border: 1px solid transparent;
    border-radius: 7px; padding: 8px 14px; font-size: 0.86rem; font-weight: 500;
    cursor: pointer; transition: all 0.15s ease;
  }
  .main-tab:hover { color: var(--text); background: #1c222b; }
  .main-tab.active {
    background: var(--accent); color: #08101c; font-weight: 600;
  }
  .tab-view { display: none; }
  .tab-view.active { display: block; }

  /* Badges & status dots */
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 0.76rem;
    background: #1f2630; border: 1px solid var(--border); color: var(--muted);
    white-space: nowrap;
  }
  .badge.dirty { color: var(--warn); border-color: rgba(210,153,34,0.5); background: rgba(210,153,34,0.12); }
  .badge.ok-pill { color: var(--ok); border-color: rgba(63,185,80,0.45); background: rgba(63,185,80,0.12); }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
  .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
  .dot.warn { background: var(--warn); }
  .dot.err { background: var(--err); box-shadow: 0 0 8px var(--err); }

  /* Cards & key-values */
  .card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; padding: 16px; min-width: 0;
  }
  .card h2 {
    margin: 0 0 12px; font-size: 0.88rem; text-transform: uppercase;
    letter-spacing: 0.06em; color: var(--muted);
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    flex-wrap: wrap;
  }
  .kv {
    display: flex; justify-content: space-between; align-items: center; gap: 10px;
    padding: 5px 0; border-bottom: 1px solid #21262d; font-size: 0.85rem;
  }
  .kv:last-child { border-bottom: none; }
  .kv span:first-child { color: var(--muted); flex-shrink: 0; }
  .kv span:last-child {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    text-align: right; min-width: 0; overflow-wrap: anywhere;
  }

  /* LED screen bezels & canvases */
  .bezel {
    background: #050608; padding: 10px; border-radius: 10px;
    border: 2px solid #262c36; box-shadow: inset 0 0 22px #000;
    width: 100%; display: flex; justify-content: center; align-items: center;
  }
  .bezel canvas {
    width: 100%; height: auto; display: block;
    image-rendering: pixelated; background: #07080a; border-radius: 4px;
  }
  .bezel-bar { max-width: 560px; margin: 0 auto; }
  .bezel-panel { max-width: 680px; margin: 0 auto; }

  .mini-controls {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 8px; margin-top: 10px;
  }
  .pill-group { display: inline-flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  button.tab, button.btn {
    background: #1f2630; color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 11px; font-size: 0.8rem; cursor: pointer;
  }
  button.tab.active {
    background: var(--accent); color: #08101c; border-color: var(--accent); font-weight: 600;
  }
  button.btn.primary {
    background: var(--ok); color: #07140a; border-color: var(--ok); font-weight: 600;
  }
  button.btn:disabled { opacity: 0.45; cursor: not-allowed; }

  /* === OVERVIEW STAGGERED PIPELINE === */
  .pipeline-stage {
    position: relative;
    display: grid;
    grid-template-columns: minmax(0, 1.75fr) 56px minmax(230px, 0.72fr);
    grid-template-rows: auto auto auto;
    align-items: start;
    row-gap: 24px;
  }
  .node-bar {
    grid-column: 1; grid-row: 1;
    z-index: 2;
  }
  .node-server {
    grid-column: 3; grid-row: 1 / 4;
    align-self: start;
    z-index: 2;
  }
  .node-panel {
    grid-column: 1; grid-row: 2 / 4;
    z-index: 2;
  }
  .bezel-bar, .bezel-panel { max-width: 100%; }

  .node-card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; padding: 14px 16px; min-width: 0;
    position: relative;
  }
  .node-head {
    display: flex; align-items: center; justify-content: space-between;
    gap: 8px; flex-wrap: wrap; margin-bottom: 10px;
  }
  .node-title {
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
    font-size: 0.9rem; font-weight: 600; letter-spacing: 0.03em; color: var(--text);
  }
  .node-sub {
    font-size: 0.74rem; color: var(--muted); font-weight: 400;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .node-metrics {
    display: flex; flex-wrap: wrap; gap: 8px 16px; margin-top: 10px;
    padding-top: 9px; border-top: 1px solid #21262d;
    font-size: 0.8rem; color: var(--muted);
  }
  .metric-chip {
    display: inline-flex; align-items: center; gap: 6px;
  }
  .metric-chip strong {
    color: var(--text); font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-weight: 600;
  }

  /* repeater.py server hub styling */
  .server-node {
    background: linear-gradient(155deg, #171f2b 0%, #121720 100%);
    border: 1px solid #304259;
    box-shadow: 0 0 0 1px rgba(88,166,255,0.08), 0 8px 24px rgba(0,0,0,0.28);
  }
  .server-rows { margin-top: 4px; }
  .server-rows .kv { padding: 7px 0; font-size: 0.84rem; }

  /* Dynamic SVG flow overlay */
  .flow-overlay {
    position: absolute; inset: 0; width: 100%; height: 100%;
    pointer-events: none; z-index: 1; overflow: visible;
  }
  .flow-track {
    fill: none; stroke: #243040; stroke-width: 3;
    stroke-linecap: round; stroke-linejoin: round;
  }
  .flow-stream {
    fill: none; stroke: var(--accent); stroke-width: 3;
    stroke-linecap: round; stroke-linejoin: round;
    stroke-dasharray: 9 15;
    animation: flowMove var(--flow-dur, 0.35s) linear infinite;
    filter: drop-shadow(0 0 5px rgba(88,166,255,0.6));
  }
  .flow-group.udp .flow-stream {
    stroke: var(--ok);
    filter: drop-shadow(0 0 5px rgba(63,185,80,0.6));
  }
  .flow-arrow { fill: var(--accent); opacity: 0.92; }
  .flow-group.udp .flow-arrow { fill: var(--ok); }
  .flow-dot {
    fill: #a5d6ff;
    filter: drop-shadow(0 0 6px var(--accent));
  }
  .flow-group.udp .flow-dot {
    fill: #7ee787;
    filter: drop-shadow(0 0 6px var(--ok));
  }
  .flow-group.state-paused .flow-stream {
    stroke: var(--warn); stroke-dasharray: 4 10; animation: none; opacity: 0.75; filter: none;
  }
  .flow-group.state-paused .flow-arrow { fill: var(--warn); }
  .flow-group.state-error .flow-stream {
    stroke: var(--err); stroke-dasharray: 4 8; animation: none; opacity: 0.9; filter: none;
  }
  .flow-group.state-error .flow-arrow { fill: var(--err); }
  .flow-group.state-paused .flow-dot,
  .flow-group.state-error .flow-dot { display: none; }

  .flow-label {
    position: absolute; z-index: 3; pointer-events: none;
    transform: translate(-50%, -50%);
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px;
    background: #0f151e; border: 1px solid #2e3d52;
    font-size: 0.74rem; color: #c4d3e3;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    white-space: nowrap;
    box-shadow: 0 2px 10px rgba(0,0,0,0.45);
  }
  .flow-label.state-error { border-color: rgba(248,81,73,0.55); color: #ffa198; }
  .flow-label.state-paused { border-color: rgba(210,153,34,0.55); color: #e3b341; }

  @keyframes flowMove {
    from { stroke-dashoffset: 24; }
    to { stroke-dashoffset: 0; }
  }

  @media (max-width: 820px) {
    .pipeline-stage {
      display: flex; flex-direction: column; align-items: stretch; gap: 64px;
    }
    .node-server { margin-top: 0; align-self: stretch; }
  }

  /* Lightbulb indicator */
  .sensor-readout { display: inline-flex; align-items: center; gap: 5px; }
  .bulb-icon {
    width: 18px; height: 18px; flex-shrink: 0; display: block;
    transition: filter 0.25s ease;
  }

  /* Configuration forms */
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
  .sub-section { margin-top: 14px; padding-top: 14px; border-top: 1px solid #21262d; }
  .sub-title {
    margin: 0 0 10px; font-size: 0.78rem; color: var(--accent);
    text-transform: uppercase; letter-spacing: 0.05em;
  }
  .mode-group { display: none; }
  .mode-group.active { display: block; }
  .live-strip {
    display: flex; flex-wrap: wrap; align-items: center; gap: 10px 18px;
    padding: 10px 12px; margin-bottom: 14px; border-radius: 8px;
    background: var(--panel); border: 1px solid #222833; font-size: 0.84rem;
  }
  .layout-preview-box {
    max-width: 440px; margin: 0 auto 14px;
  }
  .actions {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px; margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--border);
  }
  .msg { font-size: 0.83rem; padding: 7px 10px; border-radius: 6px; display: none; }
  .msg.ok {
    display: block; color: #aff5b4;
    background: rgba(63,185,80,0.14); border: 1px solid rgba(63,185,80,0.45);
  }
  .msg.err {
    display: block; color: #ffa198;
    background: rgba(248,81,73,0.14); border: 1px solid rgba(248,81,73,0.45);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .hint { font-size: 0.76rem; color: var(--muted); margin-top: 2px; }
  .err-box {
    margin-top: 8px; padding: 7px 10px; border-radius: 6px;
    background: rgba(248, 81, 73, 0.12); border: 1px solid rgba(248, 81, 73, 0.4);
    color: #ffa198; font-size: 0.78rem; font-family: monospace; word-break: break-word;
    display: none;
  }
  footer { margin-top: 18px; text-align: center; color: var(--muted); font-size: 0.78rem; }
  footer a { color: var(--muted); text-decoration: none; }
  footer a:hover { color: var(--accent); text-decoration: underline; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <h1>BUSY ReBar web GUI</h1>
      <span class="badge dirty" id="dirty-badge" style="display:none;">Unsaved changes</span>
    </div>
    <div class="header-right">
      <span class="badge" id="hdr-time">--</span>
    </div>
  </header>

  <nav class="main-tabs" role="tablist">
    <button class="main-tab active" data-tab="tab-overview">Overview</button>
    <button class="main-tab" data-tab="tab-layout">Layout</button>
    <button class="main-tab" data-tab="tab-brightness">Brightness Schedule</button>
    <button class="main-tab" data-tab="tab-network">Network</button>
    <button class="main-tab" data-tab="tab-security">Security</button>
  </nav>

  <!-- ==================== TAB 1: OVERVIEW ==================== -->
  <section class="tab-view active" id="tab-overview">
    <div class="pipeline-stage" id="pipeline-stage">
      <!-- Dynamic pixel-exact animated SVG conduits -->
      <svg class="flow-overlay" id="flow-svg" aria-hidden="true">
        <defs>
          <path id="mpath-http" d="" />
          <path id="mpath-udp" d="" />
        </defs>
        <g class="flow-group" id="link-http">
          <path class="flow-track" id="track-http" d="" />
          <path class="flow-stream" id="stream-http" d="" />
          <polygon class="flow-arrow" id="arrow-http" points="" />
          <circle class="flow-dot" r="3.6">
            <animateMotion id="anim-http-1" dur="0.55s" begin="0s" repeatCount="indefinite">
              <mpath href="#mpath-http" />
            </animateMotion>
          </circle>
          <circle class="flow-dot" r="3.6">
            <animateMotion id="anim-http-2" dur="0.55s" begin="-0.275s" repeatCount="indefinite">
              <mpath href="#mpath-http" />
            </animateMotion>
          </circle>
        </g>
        <g class="flow-group udp" id="link-udp">
          <path class="flow-track" id="track-udp" d="" />
          <path class="flow-stream" id="stream-udp" d="" />
          <polygon class="flow-arrow" id="arrow-udp" points="" />
          <circle class="flow-dot" r="3.6">
            <animateMotion id="anim-udp-1" dur="0.55s" begin="0s" repeatCount="indefinite">
              <mpath href="#mpath-udp" />
            </animateMotion>
          </circle>
          <circle class="flow-dot" r="3.6">
            <animateMotion id="anim-udp-2" dur="0.55s" begin="-0.275s" repeatCount="indefinite">
              <mpath href="#mpath-udp" />
            </animateMotion>
          </circle>
        </g>
      </svg>

      <!-- Floating conduit labels positioned dynamically along each path -->
      <span class="flow-label" id="lbl-http">HTTP + WebSocket</span>
      <span class="flow-label" id="lbl-udp">UDP • Port: 4048 • 6 KB</span>

      <!-- NODE 1: BUSY BAR (Top-Left) -->
      <div class="node-card node-bar" id="node-bar">
        <div class="node-head">
          <div class="node-title">BUSY Bar <span class="node-sub" id="ov-bar-ip">--</span></div>
          <span id="bar-pill" class="badge"><span class="dot warn"></span>Checking</span>
        </div>
        <div class="bezel bezel-bar">
          <canvas id="canvas-source" width="576" height="128"></canvas>
        </div>
        <div class="node-metrics">
          <span class="metric-chip">Ping <strong id="bar-lat">--</strong></span>
          <span class="metric-chip">Last Frame <strong id="bar-age">--</strong></span>
          <span class="metric-chip">
            Light Sensor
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
              <strong id="sensor-factual">--%</strong>
            </span>
          </span>
        </div>
        <div class="err-box" id="bar-err"></div>
      </div>

      <!-- NODE 2: SERVER repeater.py (Middle-Right, narrower & taller, one parameter per line) -->
      <div class="node-card server-node node-server" id="node-server">
        <div class="node-head" style="margin-bottom:6px;">
          <div>
            <div class="node-title">repeater.py</div>
            <div class="node-sub" id="srv-ip">Bridge Server</div>
          </div>
          <span class="badge ok-pill" id="bright-mode">--</span>
        </div>
        <div class="server-rows">
          <div class="kv"><span>Panel Brightness</span><span id="bright-eff">--</span></div>
          <div class="kv" id="bright-map-row" style="display:none;"><span>Auto Preview</span><span id="bright-map">--</span></div>
          <div class="kv"><span>FPS</span><span id="bar-fps">--</span></div>
          <div class="kv"><span>Frame number</span><span id="frame-seq">0</span></div>
          <div class="kv"><span>Uptime</span><span id="srv-uptime">--</span></div>
        </div>
      </div>

      <!-- NODE 3: LED SCREEN REPEATER (Bottom-Left) -->
      <div class="node-card node-panel" id="node-panel">
        <div class="node-head">
          <div class="node-title">LED Screen Repeater <span class="node-sub" id="panel-addr">--</span></div>
          <span id="panel-pill" class="badge"><span class="dot warn"></span>Checking</span>
        </div>
        <div class="bezel bezel-panel">
          <canvas id="canvas-panel" width="768" height="384"></canvas>
        </div>
        <div class="mini-controls">
          <div class="node-metrics" style="margin:0; padding:0; border:none;">
            <span class="metric-chip">Ping <strong id="panel-lat">--</strong></span>
            <span class="metric-chip">Last UDP <strong id="panel-udp">--</strong></span>
          </div>
          <div class="pill-group">
            <button type="button" class="tab active" data-panel-view="panel">Panel Output</button>
            <button type="button" class="tab" data-panel-view="preview">Full Brightness</button>
          </div>
        </div>
        <div class="err-box" id="panel-err"></div>
      </div>
    </div>
  </section>

  <!-- ==================== SHARED CONFIG FORM ACROSS CONFIG TABS ==================== -->
  <form id="cfg-form">
    <!-- TAB 2: LAYOUT -->
    <section class="tab-view" id="tab-layout">
      <div class="card">
        <h2>
          <span>Layout &amp; Crop</span>
          <span class="badge" id="cfg-edit-badge-layout">--</span>
        </h2>
        <div class="layout-preview-box">
          <div class="bezel">
            <canvas id="canvas-layout" width="512" height="256"></canvas>
          </div>
          <div class="hint" id="layout-preview-hint" style="text-align:center; margin-top:6px;">
            Live unsaved preview (64x32) — updates instantly as you adjust settings; click Save &amp; Apply to push to the LED panel.
          </div>
        </div>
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
    </section>

    <!-- TAB 3: BRIGHTNESS SCHEDULE -->
    <section class="tab-view" id="tab-brightness">
      <div class="card">
        <h2>
          <span>Brightness &amp; Schedule</span>
          <span class="badge" id="cfg-edit-badge-brightness">--</span>
        </h2>
        <div class="live-strip">
          <span>Light Sensor: <strong id="br-strip-sensor">--%</strong></span>
          <span>Effective Output: <strong id="br-strip-eff">--%</strong></span>
          <span>Active State: <strong id="br-strip-state">--</strong></span>
        </div>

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
            <div class="hint">Used in Manual mode, and as initial fallback in Auto mode.</div>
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
    </section>

    <!-- TAB 4: NETWORK -->
    <section class="tab-view" id="tab-network">
      <div class="card">
        <h2>
          <span>Network Settings</span>
          <span class="badge" id="cfg-edit-badge-network">--</span>
        </h2>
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
    </section>

    <!-- SHARED SAVE BAR (VISIBLE ON EDITABLE CONFIG TABS) -->
    <div class="card" id="cfg-actions-card" style="margin-top:14px; display:none; padding:12px 16px;">
      <div class="actions" style="margin:0; padding:0; border:none;">
        <div id="cfg-msg" class="msg"></div>
        <div style="display:flex; gap:8px; margin-left:auto;">
          <button type="button" class="btn" id="btn-reset">Reset</button>
          <button type="submit" class="btn primary" id="btn-save">Save &amp; Apply</button>
        </div>
      </div>
    </div>
  </form>

  <!-- ==================== TAB 5: SECURITY (READ-ONLY) ==================== -->
  <section class="tab-view" id="tab-security">
    <div class="card">
      <h2>
        <span>Web &amp; Security</span>
        <span class="badge">Read-Only</span>
      </h2>
      <div id="ro-web-list"></div>
      <div class="hint" style="margin-top:12px;">
        Web binding, access controls, and secrets (<code>.env</code>) are read-only here to prevent lockout. Edit <code>config.yaml</code> / <code>.env</code> on the server and restart to change them.
      </div>
    </div>
  </section>

  <footer>
    <a href="https://github.com/izmalk/busyrebar" target="_blank" rel="noopener noreferrer">GitHub</a>
    &nbsp;|&nbsp;
    <a href="https://github.com/izmalk/busyrebar/issues/new" target="_blank" rel="noopener noreferrer">Send Feedback</a>
  </footer>
</div>

<script>
const srcCanvas = document.getElementById("canvas-source");
const srcCtx = srcCanvas.getContext("2d");
const panelCanvas = document.getElementById("canvas-panel");
const panelCtx = panelCanvas.getContext("2d");
const layoutCanvas = document.getElementById("canvas-layout");
const layoutCtx = layoutCanvas.getContext("2d");
const form = document.getElementById("cfg-form");

let activeTab = "tab-overview";
let panelViewMode = "panel";
let allowEdits = false;
let dirty = false;
let loadedVersion = -1;
let lastServerConfig = null;
let sessionAuthHeader = null;
let lastFlowDotDur = 0;
let lastSourceFrame = null;

function $(id) { return document.getElementById(id); }

function isEditableTab(tabId) {
  return tabId === "tab-layout" || tabId === "tab-brightness" || tabId === "tab-network";
}

function updateSaveBarVisibility() {
  $("cfg-actions-card").style.display = (allowEdits && isEditableTab(activeTab)) ? "block" : "none";
}

// Top-level tab switching
document.querySelectorAll(".main-tab").forEach(btn => {
  btn.addEventListener("click", () => {
    activeTab = btn.dataset.tab;
    document.querySelectorAll(".main-tab").forEach(b => b.classList.remove("active"));
    document.querySelectorAll(".tab-view").forEach(v => v.classList.remove("active"));
    btn.classList.add("active");
    $(activeTab).classList.add("active");
    updateSaveBarVisibility();
    if (activeTab === "tab-overview") requestAnimationFrame(layoutFlowLines);
    if (activeTab === "tab-layout") renderDraftLayoutPreview();
    refreshFrames();
  });
});

// Pixel-exact dynamic SVG conduit routing between BUSY Bar -> repeater.py -> LED Screen Repeater
function layoutFlowLines() {
  const stage = $("pipeline-stage");
  if (!stage || stage.offsetParent === null) return;
  const sr = stage.getBoundingClientRect();
  if (sr.width === 0 || sr.height === 0) return;

  const rel = (el) => {
    const r = el.getBoundingClientRect();
    return {
      left: r.left - sr.left,
      right: r.right - sr.left,
      top: r.top - sr.top,
      bottom: r.bottom - sr.top,
      w: r.width,
      h: r.height,
      cx: r.left - sr.left + r.width / 2,
      cy: r.top - sr.top + r.height / 2,
    };
  };

  const barEl = $("node-bar");
  const srvEl = $("node-server");
  const pnlEl = $("node-panel");
  const bar = rel(barEl);
  let srv = rel(srvEl);
  const pnl = rel(pnlEl);
  const svg = $("flow-svg");

  const stacked = srv.left < bar.right - 10;

  if (stacked) {
    if (srvEl.style.marginTop) srvEl.style.marginTop = "";
  } else {
    // Center repeater.py vertically right at the midpoint between BUSY Bar and LED Screen Repeater
    const targetTop = Math.max(bar.cy + 42, Math.round((bar.cy + pnl.cy) / 2 - srv.h / 2));
    const curMargin = parseFloat(srvEl.style.marginTop || "0");
    if (Math.abs(curMargin - targetTop) > 1) {
      srvEl.style.marginTop = `${targetTop}px`;
      srv = rel(srvEl);
    }
  }

  const finalSr = stage.getBoundingClientRect();
  svg.setAttribute("viewBox", `0 0 ${finalSr.width.toFixed(1)} ${finalSr.height.toFixed(1)}`);

  let dHttp, arrowHttp, lblHttpX, lblHttpY;
  let dUdp, arrowUdp, lblUdpX, lblUdpY;

  if (stacked) {
    // Clean centered vertical arrows on mobile/narrow viewports
    const x1 = bar.cx;
    const y1a = bar.bottom + 2;
    const y1b = srv.top - 10;
    dHttp = `M ${x1} ${y1a} L ${x1} ${y1b}`;
    arrowHttp = `${x1 - 6},${y1b - 2} ${x1},${srv.top - 1} ${x1 + 6},${y1b - 2}`;
    lblHttpX = x1;
    lblHttpY = (y1a + srv.top) / 2;

    const x2 = srv.cx;
    const y2a = srv.bottom + 2;
    const y2b = pnl.top - 10;
    dUdp = `M ${x2} ${y2a} L ${x2} ${y2b}`;
    arrowUdp = `${x2 - 6},${y2b - 2} ${x2},${pnl.top - 1} ${x2 + 6},${y2b - 2}`;
    lblUdpX = x2;
    lblUdpY = (y2a + pnl.top) / 2;
  } else {
    // Symmetrical staggered desktop layout:
    // 1) Exit BUSY Bar right-center -> horizontal right -> rounded 90° bend -> enter repeater.py top-center
    const x1 = bar.right + 2;
    const y1 = Math.min(bar.cy, srv.top - 34);
    const x2 = srv.cx;
    const y2 = srv.top - 10;
    const r1 = Math.max(8, Math.min(24, (x2 - x1) * 0.25, (y2 - y1) * 0.45));
    dHttp = `M ${x1} ${y1} L ${x2 - r1} ${y1} Q ${x2} ${y1} ${x2} ${y1 + r1} L ${x2} ${y2}`;
    arrowHttp = `${x2 - 6},${y2 - 2} ${x2},${srv.top - 1} ${x2 + 6},${y2 - 2}`;
    lblHttpX = x1 + (x2 - x1 - r1) * 0.5;
    lblHttpY = y1;

    // 2) Exit repeater.py bottom-center -> vertical down -> rounded 90° bend -> enter LED Screen right-center
    const ux1 = srv.cx;
    const uy1 = srv.bottom + 2;
    const ux2 = pnl.right + 10;
    const uy2 = Math.max(pnl.cy, uy1 + 42);
    const r2 = Math.max(8, Math.min(24, (ux1 - ux2) * 0.25, (uy2 - uy1) * 0.45));
    dUdp = `M ${ux1} ${uy1} L ${ux1} ${uy2 - r2} Q ${ux1} ${uy2} ${ux1 - r2} ${uy2} L ${ux2} ${uy2}`;
    arrowUdp = `${ux2 + 2},${uy2 - 6} ${pnl.right + 1},${uy2} ${ux2 + 2},${uy2 + 6}`;
    lblUdpX = ux2 + (ux1 - r2 - ux2) * 0.5;
    lblUdpY = uy2;
  }

  $("track-http").setAttribute("d", dHttp);
  $("stream-http").setAttribute("d", dHttp);
  $("mpath-http").setAttribute("d", dHttp);
  $("arrow-http").setAttribute("points", arrowHttp);
  $("lbl-http").style.left = `${lblHttpX.toFixed(1)}px`;
  $("lbl-http").style.top = `${lblHttpY.toFixed(1)}px`;

  $("track-udp").setAttribute("d", dUdp);
  $("stream-udp").setAttribute("d", dUdp);
  $("mpath-udp").setAttribute("d", dUdp);
  $("arrow-udp").setAttribute("points", arrowUdp);
  $("lbl-udp").style.left = `${lblUdpX.toFixed(1)}px`;
  $("lbl-udp").style.top = `${lblUdpY.toFixed(1)}px`;
}

if (typeof ResizeObserver !== "undefined") {
  const ro = new ResizeObserver(() => requestAnimationFrame(layoutFlowLines));
  ro.observe($("pipeline-stage"));
  ro.observe($("node-bar"));
  ro.observe($("node-server"));
  ro.observe($("node-panel"));
}
window.addEventListener("resize", () => requestAnimationFrame(layoutFlowLines));

// Panel preview brightness toggle
document.querySelectorAll("button[data-panel-view]").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("button[data-panel-view]").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    panelViewMode = btn.dataset.panelView;
    refreshFrames();
  });
});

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

form.addEventListener("input", () => { updateConditionalFields(); markDirty(); renderDraftLayoutPreview(); });
form.addEventListener("change", () => { updateConditionalFields(); markDirty(); renderDraftLayoutPreview(); });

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
  renderDraftLayoutPreview();
}

function setFormEditable(editable) {
  allowEdits = editable;
  form.querySelectorAll("input, select").forEach(el => { el.disabled = !editable; });
  const label = editable ? "Live Editable (YAML)" : "Read-Only";
  const cls = editable ? "badge ok-pill" : "badge";
  ["cfg-edit-badge-layout", "cfg-edit-badge-brightness", "cfg-edit-badge-network"].forEach(id => {
    $(id).textContent = label;
    $(id).className = cls;
  });
  updateSaveBarVisibility();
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
    refreshFrames();
  } catch (err) {
    showMsg("err", String(err));
  } finally {
    $("btn-save").disabled = false;
  }
});

function drawMatrix(targetCanvas, targetCtx, bytes, w, h, pitch) {
  const radius = pitch * 0.37;
  if (targetCanvas.width !== w * pitch || targetCanvas.height !== h * pitch) {
    targetCanvas.width = w * pitch;
    targetCanvas.height = h * pitch;
  }
  targetCtx.fillStyle = "#07080a";
  targetCtx.fillRect(0, 0, targetCanvas.width, targetCanvas.height);

  let idx = 0;
  for (let y = 0; y < h; y++) {
    const cy = y * pitch + pitch / 2;
    for (let x = 0; x < w; x++) {
      const r = bytes[idx++];
      const g = bytes[idx++];
      const b = bytes[idx++];
      const cx = x * pitch + pitch / 2;
      targetCtx.fillStyle = (r === 0 && g === 0 && b === 0)
        ? "#14181f"
        : `rgb(${r},${g},${b})`;
      targetCtx.beginPath();
      targetCtx.arc(cx, cy, radius, 0, Math.PI * 2);
      targetCtx.fill();
    }
  }
}

function setLinkState(groupEl, labelEl, state) {
  groupEl.classList.remove("state-paused", "state-error");
  labelEl.classList.remove("state-paused", "state-error");
  if (state === "paused") {
    groupEl.classList.add("state-paused");
    labelEl.classList.add("state-paused");
  } else if (state === "error") {
    groupEl.classList.add("state-error");
    labelEl.classList.add("state-error");
  }
}

function updateFlowSpeed(fps) {
  const effectiveFps = (typeof fps === "number" && fps > 0.05) ? fps : 1.0;
  // Two staggered dots per conduit with dur = 2 / fps => exactly `fps` packets/sec crossing the link
  const dotDur = Math.max(0.22, Math.min(3.5, 2.0 / effectiveFps));
  const dashDur = Math.max(0.10, Math.min(2.0, 1.0 / effectiveFps));
  $("pipeline-stage").style.setProperty("--flow-dur", `${dashDur.toFixed(3)}s`);

  // Apply small hysteresis so tiny 3.6 <-> 3.7 fps jitter doesn't restart SVG motion every poll
  if (Math.abs(dotDur - lastFlowDotDur) >= 0.06) {
    lastFlowDotDur = dotDur;
    const durStr = `${dotDur.toFixed(3)}s`;
    const halfStr = `${(-dotDur / 2).toFixed(3)}s`;
    for (const prefix of ["anim-http", "anim-udp"]) {
      const a1 = $(`${prefix}-1`);
      const a2 = $(`${prefix}-2`);
      if (a1) a1.setAttribute("dur", durStr);
      if (a2) {
        a2.setAttribute("dur", durStr);
        a2.setAttribute("begin", halfStr);
      }
    }
  }
}

async function refreshStatus() {
  try {
    const res = await fetch("/api/status", { cache: "no-store", credentials: "same-origin" });
    if (!res.ok) return;
    const d = await res.json();

    $("hdr-time").textContent = d.local_time;
    $("srv-uptime").textContent = fmtUptime(d.uptime_s);
    $("srv-ip").textContent = d.server_ip || window.location.hostname || "Bridge Server";

    // BUSY Bar node + HTTP link
    const bPill = $("bar-pill");
    if (d.busybar.connected && d.busybar.ws_connected) setPill(bPill, "ok", "Connected");
    else if (d.busybar.connected) setPill(bPill, "warn", "Connected (no WS)");
    else if (d.busybar.last_error) setPill(bPill, "err", "Error");
    else setPill(bPill, "warn", "Connecting");

    $("ov-bar-ip").textContent = d.settings.network.busybar_ip;
    $("bar-lat").textContent = d.busybar.latency_ms !== null && d.busybar.latency_ms !== undefined
      ? `${d.busybar.latency_ms} ms`
      : "--";
    $("bar-fps").textContent = String(d.busybar.fps);
    $("bar-age").textContent = fmtAge(d.busybar.last_frame_age_s);
    updateFlowSpeed(d.busybar.fps);

    const errBox = $("bar-err");
    const barErrMsg = d.busybar.last_error || (d.busybar.ws_error ? `Sensor WS: ${d.busybar.ws_error}` : "");
    if (barErrMsg) { errBox.textContent = barErrMsg; errBox.style.display = "block"; }
    else { errBox.style.display = "none"; }

    const linkHttp = $("link-http");
    const lblHttp = $("lbl-http");
    if (!d.busybar.connected) setLinkState(linkHttp, lblHttp, d.busybar.last_error ? "error" : "paused");
    else if (d.brightness.source === "off_schedule") setLinkState(linkHttp, lblHttp, "paused");
    else setLinkState(linkHttp, lblHttp, "active");
    lblHttp.textContent = d.busybar.connected
      ? (d.busybar.ws_connected ? "HTTP + WebSocket" : "HTTP (no WebSocket)")
      : "HTTP disconnected";

    // repeater.py hub
    const br = d.brightness;
    const modeLabels = {
      off_schedule: "Off (Scheduled)",
      auto_sensor: "Auto",
      auto_waiting_for_sensor: "Auto (Fallback)",
      manual: "Manual",
      schedule_day: "Schedule (Day)",
      schedule_evening: "Schedule (Evening)",
    };
    const modeLabel = modeLabels[br.source] || br.mode;
    $("bright-mode").textContent = modeLabel;
    $("bright-eff").textContent = `${br.effective_percent}%`;
    $("frame-seq").textContent = String(d.panel.frame_seq);

    const mapRow = $("bright-map-row");
    if (br.sensor_brightness !== null && br.sensor_brightness !== undefined) {
      $("sensor-factual").textContent = `${br.sensor_brightness}%`;
      $("br-strip-sensor").textContent = `${br.sensor_brightness}%`;
      updateBulbIcon(br.sensor_brightness);
      const showPreview = br.mode !== "auto" && br.auto_preview_percent !== null;
      mapRow.style.display = showPreview ? "flex" : "none";
      if (showPreview) $("bright-map").textContent = `${br.auto_preview_percent}%`;
    } else {
      $("sensor-factual").textContent = "--%";
      $("br-strip-sensor").textContent = "--%";
      updateBulbIcon(0);
      mapRow.style.display = "none";
    }
    $("br-strip-eff").textContent = `${br.effective_percent}%`;
    $("br-strip-state").textContent = modeLabel;

    // LED Panel node + UDP link
    const pPill = $("panel-pill");
    if (d.panel.reachable === true) setPill(pPill, "ok", "Active");
    else if (d.panel.reachable === false) setPill(pPill, "err", "Offline");
    else setPill(pPill, "warn", "Checking");

    $("panel-addr").textContent = d.settings.network.panel_ip;
    $("panel-lat").textContent = d.panel.latency_ms !== null ? `${d.panel.latency_ms} ms` : "--";
    $("panel-udp").textContent = d.settings.network.dry_run ? "dry-run" : fmtAge(d.panel.last_udp_age_s);

    const pErr = $("panel-err");
    if (d.panel.last_error) { pErr.textContent = d.panel.last_error; pErr.style.display = "block"; }
    else { pErr.style.display = "none"; }

    const linkUdp = $("link-udp");
    const lblUdp = $("lbl-udp");
    if (d.panel.reachable === false || d.panel.last_error) setLinkState(linkUdp, lblUdp, "error");
    else if (d.settings.network.dry_run || br.source === "off_schedule") setLinkState(linkUdp, lblUdp, "paused");
    else setLinkState(linkUdp, lblUdp, "active");
    lblUdp.textContent = d.settings.network.dry_run
      ? `UDP • Port: ${d.settings.network.panel_port} • dry-run`
      : `UDP • Port: ${d.settings.network.panel_port} • 6 KB`;

    requestAnimationFrame(layoutFlowLines);

    setFormEditable(!!d.allow_config_edits);
    renderWebReadonly(d.settings);

    if (!dirty && d.config_version !== loadedVersion) {
      loadedVersion = d.config_version;
      populateForm(d.settings);
    }
  } catch (_) {}
}

function transformSourceBytesForDraft(srcBytes, srcW, srcH) {
  const PANEL_W = 64, PANEL_H = 32;
  const out = new Uint8Array(PANEL_W * PANEL_H * 3);
  const enableCrop = $("l-crop-en").checked;
  const offX = parseInt($("l-off-x").value, 10) || 0;
  const offY = parseInt($("l-off-y").value, 10) || 0;
  const hint = $("layout-preview-hint");

  if (enableCrop) {
    const cl = parseInt($("l-crop-l").value, 10) || 0;
    const cr = parseInt($("l-crop-r").value, 10) || 0;
    const ct = parseInt($("l-crop-t").value, 10) || 0;
    const cb = parseInt($("l-crop-b").value, 10) || 0;
    const tw = parseInt($("l-tw").value, 10) || 0;
    const th = parseInt($("l-th").value, 10) || 0;
    const cw = srcW - cl - cr;
    const ch = srcH - ct - cb;

    if (cl < 0 || cr < 0 || ct < 0 || cb < 0 || cw <= 0 || ch <= 0 || tw < 1 || tw > PANEL_W || th < 1 || th > PANEL_H) {
      if (hint) {
        hint.textContent = "Invalid crop or target size — adjust values so cropped area is > 0 and target fits 64x32.";
        hint.style.color = "#ffa198";
      }
      return out;
    }

    for (let dy = 0; dy < th; dy++) {
      const py = offY + dy;
      if (py < 0 || py >= PANEL_H) continue;
      const sy = ct + Math.min(ch - 1, Math.floor(((dy + 0.5) * ch) / th));
      for (let dx = 0; dx < tw; dx++) {
        const px = offX + dx;
        if (px < 0 || px >= PANEL_W) continue;
        const sx = cl + Math.min(cw - 1, Math.floor(((dx + 0.5) * cw) / tw));
        const si = (sy * srcW + sx) * 3;
        const di = (py * PANEL_W + px) * 3;
        out[di] = srcBytes[si];
        out[di + 1] = srcBytes[si + 1];
        out[di + 2] = srcBytes[si + 2];
      }
    }
  } else {
    // Full-width bilinear scale (72x16 -> 64x14) placed at (offX, 9 + offY)
    const tw = PANEL_W, th = 14;
    for (let dy = 0; dy < th; dy++) {
      const py = 9 + offY + dy;
      if (py < 0 || py >= PANEL_H) continue;
      const fy = Math.max(0, Math.min(srcH - 1, ((dy + 0.5) * srcH) / th - 0.5));
      const y0 = Math.floor(fy);
      const y1 = Math.min(srcH - 1, y0 + 1);
      const wy = fy - y0;
      for (let dx = 0; dx < tw; dx++) {
        const px = offX + dx;
        if (px < 0 || px >= PANEL_W) continue;
        const fx = Math.max(0, Math.min(srcW - 1, ((dx + 0.5) * srcW) / tw - 0.5));
        const x0 = Math.floor(fx);
        const x1 = Math.min(srcW - 1, x0 + 1);
        const wx = fx - x0;

        const i00 = (y0 * srcW + x0) * 3;
        const i10 = (y0 * srcW + x1) * 3;
        const i01 = (y1 * srcW + x0) * 3;
        const i11 = (y1 * srcW + x1) * 3;
        const di = (py * PANEL_W + px) * 3;
        for (let c = 0; c < 3; c++) {
          const top = srcBytes[i00 + c] * (1 - wx) + srcBytes[i10 + c] * wx;
          const bot = srcBytes[i01 + c] * (1 - wx) + srcBytes[i11 + c] * wx;
          out[di + c] = Math.round(top * (1 - wy) + bot * wy);
        }
      }
    }
  }

  if (hint) {
    hint.textContent = dirty
      ? "Live unsaved preview (64x32) — click Save & Apply below to push to the LED panel."
      : "Live preview (64x32) — adjust any layout field to preview instantly before saving.";
    hint.style.color = "";
  }
  return out;
}

function renderDraftLayoutPreview() {
  if (!lastSourceFrame) return;
  const { buf, w, h } = lastSourceFrame;
  const transformed = transformSourceBytesForDraft(buf, w, h);
  drawMatrix(layoutCanvas, layoutCtx, transformed, 64, 32, 8);
}

async function fetchFrameInto(mode, targetCanvas, targetCtx, pitch) {
  try {
    const res = await fetch(`/api/frame.rgb?mode=${mode}`, { cache: "no-store", credentials: "same-origin" });
    if (!res.ok) return;
    const w = parseInt(res.headers.get("X-Width") || "64", 10);
    const h = parseInt(res.headers.get("X-Height") || "32", 10);
    const buf = new Uint8Array(await res.arrayBuffer());
    if (buf.length === w * h * 3) {
      if (mode === "source") lastSourceFrame = { buf, w, h };
      if (targetCanvas && targetCtx) drawMatrix(targetCanvas, targetCtx, buf, w, h, pitch);
    }
  } catch (_) {}
}

async function refreshFrames() {
  if (activeTab === "tab-overview") {
    await Promise.all([
      fetchFrameInto("source", srcCanvas, srcCtx, 8),
      fetchFrameInto(panelViewMode, panelCanvas, panelCtx, 12),
    ]);
  } else if (activeTab === "tab-layout") {
    await fetchFrameInto("source", null, null, 8);
    renderDraftLayoutPreview();
  }
}

requestAnimationFrame(layoutFlowLines);
refreshStatus();
refreshFrames();
setInterval(refreshStatus, 1000);
setInterval(refreshFrames, 350);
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
