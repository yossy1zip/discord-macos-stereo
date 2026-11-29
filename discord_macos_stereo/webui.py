"""Native macOS WKWebView + Local Web UI for Discord Stereo Hub.

Replaces macOS's broken system Tk 8.5 with:
  1. A pure-stdlib local HTTP server bound strictly to 127.0.0.1 (ephemeral port)
     serving an Apple-HIG-styled macOS interface (Dark/Light auto-detection,
     SF Pro / Hiragino Sans typography, spring-eased toggle switches, segmented
     client selector, live verification drawer, and one-click TCC guide).
  2. A tiny native Cocoa + WKWebView window wrapper compiled once with ``swiftc``
     and cached in Application Support — giving a genuine macOS window with
     transparent titlebar and traffic lights. Automatically falls back to the
     default web browser if ``swiftc`` is unavailable.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import secrets
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __app_name__, __version__
from .macos_ops import (
    FLAVORS,
    DiscordInstall,
    data_dir,
    detect_permission_denied_flavors,
    discover_installs,
    get_mac_hardware_model,
    inspect_webrtc_logs,
    install_patch,
    renderer_has_disable_library_validation,
    revert_patch,
)
from .patcher import BinaryInspection, format_inspection_report, inspect_binary

# ------------------------------------------------- minimal native WKWebView --

SWIFT_WINDOW_SOURCE = r"""
import Cocoa
import WebKit

final class HubWindowDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let url: URL
    var window: NSWindow?

    init(url: URL) {
        self.url = url
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenu()

        let frame = NSRect(x: 0, y: 0, width: 540, height: 660)
        let style: NSWindow.StyleMask = [
            .titled, .closable, .miniaturizable, .resizable, .fullSizeContentView
        ]
        let win = NSWindow(contentRect: frame, styleMask: style, backing: .buffered, defer: false)
        win.minSize = NSSize(width: 480, height: 560)
        win.title = "Discord Stereo"
        win.titleVisibility = .hidden
        win.titlebarAppearsTransparent = true
        win.isMovableByWindowBackground = true
        win.delegate = self
        win.center()

        let config = WKWebViewConfiguration()
        let webView = WKWebView(frame: win.contentView?.bounds ?? frame, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.setValue(false, forKey: "drawsBackground")

        win.contentView?.addSubview(webView)
        webView.load(URLRequest(url: url))

        self.window = win
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    private func setupMenu() {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)

        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Quit Discord Stereo", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu

        NSApp.mainMenu = mainMenu
    }
}

guard CommandLine.arguments.count >= 2, let targetURL = URL(string: CommandLine.arguments[1]) else {
    fputs("Usage: stereo-hub-window <url>\n", stderr)
    exit(1)
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = HubWindowDelegate(url: targetURL)
app.delegate = delegate
app.run()
"""

# ----------------------------------------------------------- macOS Web UI ---

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Discord Stereo — macOS Audio Hub</title>
<style>
  :root {
    --bg: #f2f2f7;
    --bg-grad: radial-gradient(circle at 12% 0%, rgba(0, 122, 255, 0.08), transparent 45%),
               radial-gradient(circle at 92% 100%, rgba(52, 199, 89, 0.06), transparent 45%);
    --card: rgba(255, 255, 255, 0.86);
    --card-solid: #ffffff;
    --border: rgba(60, 60, 67, 0.12);
    --divider: rgba(60, 60, 67, 0.10);
    --shadow: 0 2px 12px rgba(0, 0, 0, 0.045), 0 0.5px 1px rgba(0, 0, 0, 0.05);
    --text: #1d1d1f;
    --text-sec: #6e6e73;
    --text-muted: #8e8e93;
    --accent: #007aff;
    --accent-hover: #0066d6;
    --accent-soft: rgba(0, 122, 255, 0.12);
    --green: #248a3d;
    --green-dot: #34c759;
    --green-soft: rgba(52, 199, 89, 0.15);
    --amber: #b25000;
    --amber-dot: #ff9500;
    --amber-soft: rgba(255, 149, 0, 0.15);
    --red: #d70015;
    --red-soft: rgba(255, 59, 48, 0.12);
    --seg-bg: rgba(118, 118, 128, 0.12);
    --seg-active: #ffffff;
    --seg-shadow: 0 1px 3px rgba(0, 0, 0, 0.10), 0 1px 1px rgba(0, 0, 0, 0.05);
    --switch-off: rgba(120, 120, 128, 0.28);
    --btn-sec: rgba(255, 255, 255, 0.9);
    --btn-sec-hover: #ffffff;
    --log-bg: rgba(246, 246, 249, 0.95);
    --code-bg: rgba(118, 118, 128, 0.10);
  }

  [data-theme="dark"] {
    --bg: #1c1c1e;
    --bg-grad: radial-gradient(circle at 12% 0%, rgba(10, 132, 255, 0.14), transparent 48%),
               radial-gradient(circle at 92% 100%, rgba(48, 209, 88, 0.08), transparent 45%);
    --card: rgba(40, 40, 44, 0.82);
    --card-solid: #262629;
    --border: rgba(255, 255, 255, 0.09);
    --divider: rgba(255, 255, 255, 0.08);
    --shadow: 0 4px 18px rgba(0, 0, 0, 0.28), inset 0 0.5px 0 rgba(255, 255, 255, 0.06);
    --text: #f5f5f7;
    --text-sec: #98989d;
    --text-muted: #6e6e73;
    --accent: #0a84ff;
    --accent-hover: #3b9eff;
    --accent-soft: rgba(10, 132, 255, 0.18);
    --green: #30d158;
    --green-dot: #30d158;
    --green-soft: rgba(48, 209, 88, 0.16);
    --amber: #ff9f0a;
    --amber-dot: #ff9f0a;
    --amber-soft: rgba(255, 159, 10, 0.16);
    --red: #ff453a;
    --red-soft: rgba(255, 69, 58, 0.16);
    --seg-bg: rgba(118, 118, 128, 0.22);
    --seg-active: #3a3a3e;
    --seg-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
    --switch-off: rgba(120, 120, 128, 0.36);
    --btn-sec: rgba(54, 54, 58, 0.88);
    --btn-sec-hover: rgba(68, 68, 74, 0.96);
    --log-bg: rgba(20, 20, 22, 0.92);
    --code-bg: rgba(255, 255, 255, 0.07);
  }

  * {
    box-sizing: border-box;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
  }

  html, body {
    margin: 0;
    padding: 0;
    min-height: 100vh;
    background-color: var(--bg);
    background-image: var(--bg-grad);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Hiragino Sans", "Hiragino Kaku Gothic ProN", sans-serif;
    font-size: 13px;
    line-height: 1.48;
    user-select: none;
  }

  .wrap {
    max-width: 520px;
    margin: 0 auto;
    padding: 26px 22px 24px;
  }
  body.native-window .wrap {
    padding-top: 38px;
  }

  /* Header */
  .header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 18px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 12px;
  }
  .app-icon {
    width: 44px;
    height: 44px;
    border-radius: 12px;
    background: linear-gradient(155deg, #2d9cff 0%, #0066eb 100%);
    box-shadow: 0 4px 12px rgba(0, 122, 255, 0.32), inset 0 1px 0 rgba(255,255,255,0.28);
    display: grid;
    place-items: center;
    flex-shrink: 0;
  }
  .brand-title {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Hiragino Sans", sans-serif;
    font-size: 19px;
    font-weight: 700;
    letter-spacing: -0.02em;
    line-height: 1.2;
  }
  .brand-sub {
    font-size: 11.5px;
    color: var(--text-sec);
    margin-top: 2px;
  }
  .header-right {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 11px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 600;
    background: var(--seg-bg);
    color: var(--text-sec);
    white-space: nowrap;
  }
  .badge .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--text-muted);
  }
  .badge.success { background: var(--green-soft); color: var(--green); }
  .badge.success .dot { background: var(--green-dot); }
  .badge.accent { background: var(--accent-soft); color: var(--accent); }
  .badge.accent .dot { background: var(--accent); }
  .badge.warning { background: var(--amber-soft); color: var(--amber); }
  .badge.warning .dot { background: var(--amber-dot); }
  .badge.danger { background: var(--red-soft); color: var(--red); }
  .badge.danger .dot { background: var(--red); }

  .icon-btn {
    width: 30px;
    height: 30px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--text-sec);
    display: grid;
    place-items: center;
    cursor: pointer;
    transition: background 0.15s, color 0.15s, transform 0.1s;
    font-size: 14px;
  }
  .icon-btn:hover { background: var(--btn-sec-hover); color: var(--text); }
  .icon-btn:active { transform: scale(0.95); }

  /* Glass Card */
  .card {
    background: var(--card);
    backdrop-filter: blur(20px);
    -webkit-backdrop-filter: blur(20px);
    border: 1px solid var(--border);
    border-radius: 14px;
    box-shadow: var(--shadow);
    padding: 15px 17px;
    margin-bottom: 14px;
  }
  .card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 10px;
  }
  .section-label {
    font-size: 11.5px;
    font-weight: 600;
    color: var(--text-sec);
    letter-spacing: 0.01em;
  }
  .link-btn {
    background: none;
    border: none;
    padding: 0;
    color: var(--accent);
    font: inherit;
    font-size: 11.5px;
    font-weight: 500;
    cursor: pointer;
  }
  .link-btn:hover { text-decoration: underline; }

  /* Segmented Control */
  .segmented {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 3px;
    padding: 3px;
    border-radius: 10px;
    background: var(--seg-bg);
    margin-bottom: 11px;
  }
  .seg-item {
    border: none;
    background: transparent;
    color: var(--text-sec);
    font: inherit;
    font-size: 12px;
    font-weight: 500;
    padding: 6px 8px;
    border-radius: 7.5px;
    cursor: pointer;
    transition: background 0.18s, color 0.18s, box-shadow 0.18s;
  }
  .seg-item.active {
    background: var(--seg-active);
    color: var(--text);
    font-weight: 600;
    box-shadow: var(--seg-shadow);
  }
  .seg-item:disabled {
    color: var(--text-muted);
    opacity: 0.48;
    cursor: default;
  }

  .meta-line {
    font-size: 12px;
    color: var(--text-sec);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .meta-pill {
    font-size: 10.5px;
    font-weight: 600;
    padding: 2px 7px;
    border-radius: 6px;
    background: var(--amber-soft);
    color: var(--amber);
  }

  /* Mode Switch Rows */
  .mode-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    cursor: pointer;
  }
  .mode-title {
    font-size: 13.5px;
    font-weight: 600;
    color: var(--text);
    display: flex;
    align-items: center;
    gap: 7px;
  }
  .tag {
    font-size: 10px;
    font-weight: 600;
    padding: 1.5px 6px;
    border-radius: 5px;
    background: var(--accent-soft);
    color: var(--accent);
  }
  .tag.opt {
    background: var(--seg-bg);
    color: var(--text-sec);
  }
  .mode-desc {
    font-size: 11.5px;
    color: var(--text-sec);
    margin-top: 3px;
  }
  .divider {
    height: 1px;
    background: var(--divider);
    margin: 14px 0;
  }

  /* Authentic macOS Switch */
  .switch {
    position: relative;
    width: 44px;
    height: 26px;
    flex-shrink: 0;
  }
  .switch input {
    opacity: 0;
    width: 0;
    height: 0;
    position: absolute;
  }
  .slider {
    position: absolute;
    inset: 0;
    border-radius: 999px;
    background: var(--switch-off);
    transition: background 0.22s ease;
    cursor: pointer;
  }
  .slider::before {
    content: "";
    position: absolute;
    width: 20px;
    height: 20px;
    left: 3px;
    top: 3px;
    border-radius: 50%;
    background: #ffffff;
    box-shadow: 0 1.5px 4px rgba(0, 0, 0, 0.24);
    transition: transform 0.22s cubic-bezier(0.32, 1.15, 0.4, 1);
  }
  .switch input:checked + .slider {
    background: var(--accent);
  }
  .switch input:checked + .slider::before {
    transform: translateX(18px);
  }

  /* Buttons */
  .btn {
    width: 100%;
    border: none;
    border-radius: 10px;
    font: inherit;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.15s, transform 0.08s, opacity 0.15s;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
  }
  .btn:active:not(:disabled) { transform: scale(0.988); }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }

  .btn-primary {
    height: 42px;
    font-size: 13.5px;
    background: var(--accent);
    color: #ffffff;
    box-shadow: 0 2px 10px rgba(0, 122, 255, 0.26);
    margin-bottom: 10px;
  }
  .btn-primary:hover:not(:disabled) { background: var(--accent-hover); }

  .btn-row {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
    margin-bottom: 12px;
  }
  .btn-sec {
    height: 35px;
    font-size: 12.5px;
    font-weight: 500;
    background: var(--btn-sec);
    color: var(--text);
    border: 1px solid var(--border);
  }
  .btn-sec:hover:not(:disabled) { background: var(--btn-sec-hover); }
  .btn-danger {
    height: 35px;
    font-size: 12.5px;
    font-weight: 500;
    background: var(--btn-sec);
    color: var(--red);
    border: 1px solid var(--border);
  }
  .btn-danger:hover:not(:disabled) {
    background: var(--red-soft);
    border-color: rgba(255, 69, 58, 0.35);
  }

  /* Feedback & Footer */
  .feedback {
    min-height: 18px;
    font-size: 12px;
    color: var(--text-sec);
    margin-bottom: 10px;
    transition: color 0.15s;
  }
  .feedback.ok { color: var(--green); }
  .feedback.err { color: var(--red); }
  .feedback.info { color: var(--accent); }

  .footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding-top: 2px;
  }
  .disclosure {
    background: none;
    border: none;
    padding: 0;
    color: var(--text-sec);
    font: inherit;
    font-size: 11.5px;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
  .disclosure:hover { color: var(--text); }

  /* Log Drawer */
  .log-panel {
    display: none;
    margin-top: 12px;
    border-radius: 11px;
    border: 1px solid var(--border);
    background: var(--log-bg);
    padding: 10px 12px;
    font-family: "SF Mono", ui-monospace, Menlo, Monaco, monospace;
    font-size: 10.8px;
    line-height: 1.5;
    color: var(--text-sec);
    max-height: 220px;
    overflow-y: auto;
    white-space: pre-wrap;
    word-break: break-word;
    user-select: text;
  }
  .log-panel.open { display: block; }

  /* Modal Sheet */
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.42);
    backdrop-filter: blur(6px);
    -webkit-backdrop-filter: blur(6px);
    display: none;
    align-items: center;
    justify-content: center;
    padding: 20px;
    z-index: 50;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    width: 100%;
    max-width: 440px;
    background: var(--card-solid);
    border: 1px solid var(--border);
    border-radius: 16px;
    box-shadow: 0 20px 50px rgba(0, 0, 0, 0.35);
    padding: 20px;
  }
  .modal h3 {
    margin: 0 0 8px;
    font-size: 15.5px;
    font-weight: 700;
  }
  .modal ol {
    margin: 0 0 12px;
    padding-left: 18px;
    font-size: 12px;
    color: var(--text-sec);
  }
  .modal li { margin-bottom: 5px; }
  .path-code {
    background: var(--code-bg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
    font-family: "SF Mono", ui-monospace, Menlo, monospace;
    font-size: 11px;
    word-break: break-all;
    user-select: text;
    margin-bottom: 14px;
  }
  .modal-actions {
    display: flex;
    gap: 8px;
    justify-content: flex-end;
  }
  .modal-actions .btn {
    width: auto;
    padding: 0 14px;
    height: 33px;
    font-size: 12px;
    margin: 0;
  }

  .spinner {
    width: 14px;
    height: 14px;
    border: 2px solid rgba(255,255,255,0.35);
    border-top-color: #ffffff;
    border-radius: 50%;
    animation: spin 0.7s linear infinite;
    display: none;
  }
  .busy .spinner { display: inline-block; }
  @keyframes spin { to { transform: rotate(360deg); } }
</style>
</head>
<body>
<div class="wrap">
  <header class="header">
    <div class="brand">
      <div class="app-icon" aria-hidden="true">
        <svg width="26" height="26" viewBox="0 0 26 26" fill="none">
          <circle cx="13" cy="13" r="2.7" fill="white"/>
          <path d="M9.1 9.1a5.5 5.5 0 0 0 0 7.8M16.9 9.1a5.5 5.5 0 0 1 0 7.8" stroke="white" stroke-width="2.1" stroke-linecap="round"/>
          <path d="M5.8 5.8a10.2 10.2 0 0 0 0 14.4M20.2 5.8a10.2 10.2 0 0 1 0 14.4" stroke="rgba(255,255,255,0.62)" stroke-width="1.8" stroke-linecap="round"/>
        </svg>
      </div>
      <div>
        <div class="brand-title">Discord Stereo</div>
        <div class="brand-sub">macOS Voice Audio Hub · v__VERSION__</div>
      </div>
    </div>
    <div class="header-right">
      <div id="statusBadge" class="badge"><span class="dot"></span><span id="statusText">検出中</span></div>
      <button id="themeBtn" class="icon-btn" title="外観を切替">☀</button>
    </div>
  </header>

  <section class="card">
    <div class="card-head">
      <span class="section-label">対象クライアント</span>
      <button id="rescanBtn" class="link-btn">再検出</button>
    </div>
    <div id="segControl" class="segmented"></div>
    <div id="clientMeta" class="meta-line">Discord を検索しています...</div>
  </section>

  <section class="card">
    <label class="mode-row" for="swPlayback">
      <div>
        <div class="mode-title">ステレオ再生修正 <span class="tag">推奨</span></div>
        <div class="mode-desc">MacBook Pro 内蔵スピーカーの右片寄り（_macBookProPanRight）を解除し、左右ステレオで再生します。</div>
      </div>
      <span class="switch">
        <input type="checkbox" id="swPlayback" checked />
        <span class="slider"></span>
      </span>
    </label>

    <div class="divider"></div>

    <label class="mode-row" for="swTransmit">
      <div>
        <div class="mode-title">ステレオ送信（2ch / 48kHz） <span class="tag opt">任意</span></div>
        <div class="mode-desc">BlackHole や 2ch オーディオ I/F からの入力をモノラル化せず、フィルタなしでステレオ送信します。</div>
      </div>
      <span class="switch">
        <input type="checkbox" id="swTransmit" />
        <span class="slider"></span>
      </span>
    </label>
  </section>

  <button id="applyBtn" class="btn btn-primary">
    <span class="spinner"></span>
    <span id="applyLabel">パッチを適用</span>
  </button>

  <div class="btn-row">
    <button id="verifyBtn" class="btn btn-sec">診断・検証</button>
    <button id="revertBtn" class="btn btn-danger">純正に戻す</button>
  </div>

  <div id="feedback" class="feedback"></div>

  <footer class="footer">
    <button id="logToggle" class="disclosure">▸ 詳細ログを表示</button>
    <button id="tccBtn" class="link-btn">画面共有の権限ガイド</button>
  </footer>

  <pre id="logPanel" class="log-panel"></pre>
</div>

<div id="tccModal" class="modal-backdrop">
  <div class="modal">
    <h3>画面共有（画面収録権限）の初回設定</h3>
    <ol>
      <li>Discord を完全に終了（Cmd+Q）する</li>
      <li>「システム設定を開く」を押して「画面収録とシステムオーディオ録音」を開く</li>
      <li>左下の <b>+</b> → <b>Cmd+Shift+G</b> を押し、コピーしたパスを貼り付けて追加する</li>
      <li>スイッチを ON にして Finder / Dock から Discord を起動する</li>
    </ol>
    <div id="tccPath" class="path-code">/Applications/Discord.app/Contents/MacOS/Discord</div>
    <div class="modal-actions">
      <button id="openSysBtn" class="btn btn-sec">システム設定を開く</button>
      <button id="copyPathBtn" class="btn btn-primary">パスをコピー</button>
      <button id="closeModalBtn" class="btn btn-sec">閉じる</button>
    </div>
  </div>
</div>

<script>
const TOKEN = "__TOKEN__";
const FLAVORS = [
  { key: "discord", label: "Stable" },
  { key: "discordptb", label: "PTB" },
  { key: "discordcanary", label: "Canary" },
  { key: "discorddevelopment", label: "Dev" }
];

if (new URLSearchParams(location.search).get("native") === "1") {
  document.body.classList.add("native-window");
}

// Theme init
let theme = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
function applyTheme(t) {
  theme = t;
  document.documentElement.setAttribute("data-theme", t);
  document.getElementById("themeBtn").textContent = t === "dark" ? "☀" : "☾";
}
applyTheme(theme);
document.getElementById("themeBtn").addEventListener("click", () => applyTheme(theme === "dark" ? "light" : "dark"));

let stateData = null;
let selectedKey = null;
let busy = false;
let logLines = [];

function addLog(msg) {
  const now = new Date();
  const ts = now.toTimeString().slice(0, 8);
  logLines.push(`[${ts}] ${msg}`);
  const panel = document.getElementById("logPanel");
  panel.textContent = logLines.join("\n");
  panel.scrollTop = panel.scrollHeight;
}

function setFeedback(msg, kind = "") {
  const el = document.getElementById("feedback");
  el.textContent = msg;
  el.className = "feedback " + kind;
}

function setBusy(v, label = "") {
  busy = v;
  const applyBtn = document.getElementById("applyBtn");
  applyBtn.classList.toggle("busy", v);
  if (label) document.getElementById("applyLabel").textContent = label;
  updateButtons();
}

async function api(path, body = null) {
  const opts = {
    method: body ? "POST" : "GET",
    headers: { "X-Hub-Token": TOKEN }
  };
  if (body) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok || data.error) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

function currentClient() {
  if (!stateData || !stateData.installs) return null;
  return stateData.installs.find(i => i.flavor_key === selectedKey) || null;
}

function renderSegmented() {
  const seg = document.getElementById("segControl");
  seg.innerHTML = "";
  const avail = new Set((stateData?.installs || []).map(i => i.flavor_key));
  for (const f of FLAVORS) {
    const btn = document.createElement("button");
    btn.className = "seg-item" + (f.key === selectedKey ? " active" : "");
    btn.textContent = f.label;
    btn.disabled = !avail.has(f.key);
    btn.addEventListener("click", () => {
      selectedKey = f.key;
      renderAll();
    });
    seg.appendChild(btn);
  }
}

function renderAll(syncSwitches = true) {
  renderSegmented();
  const badge = document.getElementById("statusBadge");
  const statusText = document.getElementById("statusText");
  const meta = document.getElementById("clientMeta");
  const c = currentClient();

  if (!c) {
    const blocked = stateData?.permission_denied || [];
    if (blocked.length > 0) {
      badge.className = "badge warning";
      statusText.textContent = "アクセス権限が必要";
      meta.innerHTML =
        `<span>macOS の保護により ${blocked.join(" / ")} のデータフォルダが読めません。</span>` +
        `<button class="link-btn" id="openFdaInline">フルディスクアクセス設定を開く</button>` +
        `<span>（ターミナルを ON → 再起動後に「再検出」）</span>`;
      const fdaBtn = document.getElementById("openFdaInline");
      if (fdaBtn) fdaBtn.addEventListener("click", () => api("/api/open-fda", {}).catch(() => {}));
    } else {
      badge.className = "badge warning";
      statusText.textContent = "未検出";
      meta.textContent = `Discord が見つかりません（Mac: ${stateData?.mac_model || "?"}）。Discord を一度起動してから「再検出」を押してください。`;
    }
    updateButtons();
    return;
  }

  document.getElementById("tccPath").textContent = c.main_executable || `/Applications/${c.app_name}.app/Contents/MacOS/${c.app_name}`;

  const archStr = (c.archs || []).join(" + ");
  const mbpNote = stateData?.is_macbook_pro ? `<span class="meta-pill">右スピーカー制限対象機種</span>` : "";
  meta.innerHTML = `<span>${c.app_name} ${c.version} · ${archStr}</span>${mbpNote}`;

  if (c.playback_active && c.transmit_active) {
    badge.className = "badge success";
    statusText.textContent = "再生＋送信 有効";
  } else if (c.playback_active) {
    badge.className = "badge success";
    statusText.textContent = "ステレオ再生 有効";
  } else if (c.transmit_active) {
    badge.className = "badge accent";
    statusText.textContent = "ステレオ送信 有効";
  } else {
    badge.className = "badge";
    statusText.textContent = "純正状態";
  }

  if (syncSwitches) {
    if (c.any_patched) {
      document.getElementById("swPlayback").checked = c.playback_active;
      document.getElementById("swTransmit").checked = c.transmit_active;
    } else {
      document.getElementById("swPlayback").checked = true;
      document.getElementById("swTransmit").checked = false;
    }
  }
  updateButtons();
}

function updateButtons() {
  const c = currentClient();
  const pb = document.getElementById("swPlayback").checked;
  const tx = document.getElementById("swTransmit").checked;
  document.getElementById("applyBtn").disabled = busy || !c || (!pb && !tx);
  document.getElementById("verifyBtn").disabled = busy || !c;
  document.getElementById("revertBtn").disabled = busy || !c;
  if (!busy) {
    document.getElementById("applyLabel").textContent =
      (c && c.any_patched) ? "設定を更新して再適用" : "パッチを適用";
  }
}

async function loadState(syncSwitches = true) {
  try {
    stateData = await api("/api/state");
    const keys = (stateData.installs || []).map(i => i.flavor_key);
    if (!keys.includes(selectedKey)) selectedKey = keys[0] || null;
    renderAll(syncSwitches);
    const c = currentClient();
    if (c) {
      addLog(`検出: ${c.app_name} ${c.version} (${c.archs.join("+")}) playback=${c.playback_active} transmit=${c.transmit_active}`);
    } else {
      addLog("Discord インストールが見つかりませんでした");
    }
  } catch (e) {
    setFeedback("状態取得エラー: " + e.message, "err");
    addLog("ERROR: " + e.message);
  }
}

document.getElementById("swPlayback").addEventListener("change", updateButtons);
document.getElementById("swTransmit").addEventListener("change", updateButtons);
document.getElementById("rescanBtn").addEventListener("click", () => {
  setFeedback("クライアントを再検索しています...", "info");
  loadState(true).then(() => setFeedback("再検出が完了しました。", "ok"));
});

document.getElementById("applyBtn").addEventListener("click", async () => {
  const c = currentClient();
  if (!c) return;
  const playback = document.getElementById("swPlayback").checked;
  const transmit = document.getElementById("swTransmit").checked;
  setBusy(true, "パッチを適用中...");
  setFeedback(`${c.app_name} を終了してパッチ適用＆再署名しています...`, "info");
  try {
    const res = await api("/api/apply", { flavor: c.flavor_key, playback, transmit });
    (res.logs || []).forEach(addLog);
    stateData = res.state;
    renderAll(true);
    const label = (playback && transmit) ? "再生＋送信" : (playback ? "ステレオ再生修正" : "ステレオ送信");
    setFeedback(`適用完了（${label}）— ${c.app_name} を再起動しました。`, "ok");
  } catch (e) {
    addLog("ERROR: " + e.message);
    setFeedback("適用エラー: " + e.message, "err");
  } finally {
    setBusy(false);
  }
});

document.getElementById("verifyBtn").addEventListener("click", async () => {
  const c = currentClient();
  if (!c) return;
  const panel = document.getElementById("logPanel");
  if (!panel.classList.contains("open")) {
    panel.classList.add("open");
    document.getElementById("logToggle").textContent = "▾ 詳細ログを隠す";
  }
  setBusy(true);
  setFeedback("バイナリ・署名・WebRTC ログを診断しています...", "info");
  try {
    const res = await api("/api/verify", { flavor: c.flavor_key });
    addLog("--- 診断レポート ---");
    (res.report || "").split("\n").forEach(ln => addLog(ln));
    setFeedback("診断完了 — 下の詳細ログを確認してください。", "ok");
  } catch (e) {
    addLog("ERROR: " + e.message);
    setFeedback("診断エラー: " + e.message, "err");
  } finally {
    setBusy(false);
  }
});

document.getElementById("revertBtn").addEventListener("click", async () => {
  const c = currentClient();
  if (!c) return;
  if (!confirm(`${c.app_name} を純正バックアップの状態に復元しますか？\n（Renderer Helper の署名も元に戻ります）`)) return;
  setBusy(true, "純正状態へ復元中...");
  setFeedback(`${c.app_name} を純正状態に復元しています...`, "info");
  try {
    const res = await api("/api/revert", { flavor: c.flavor_key });
    (res.logs || []).forEach(addLog);
    stateData = res.state;
    renderAll(true);
    setFeedback(`${c.app_name} を純正状態に復元しました。`, "ok");
  } catch (e) {
    addLog("ERROR: " + e.message);
    setFeedback("復元エラー: " + e.message, "err");
  } finally {
    setBusy(false);
  }
});

document.getElementById("logToggle").addEventListener("click", () => {
  const panel = document.getElementById("logPanel");
  const open = panel.classList.toggle("open");
  document.getElementById("logToggle").textContent = open ? "▾ 詳細ログを隠す" : "▸ 詳細ログを表示";
});

const tccModal = document.getElementById("tccModal");
document.getElementById("tccBtn").addEventListener("click", () => tccModal.classList.add("open"));
document.getElementById("closeModalBtn").addEventListener("click", () => tccModal.classList.remove("open"));
tccModal.addEventListener("click", (e) => { if (e.target === tccModal) tccModal.classList.remove("open"); });

document.getElementById("copyPathBtn").addEventListener("click", async () => {
  const text = document.getElementById("tccPath").textContent;
  const btn = document.getElementById("copyPathBtn");
  try {
    await api("/api/copy", { text });
  } catch (_) {
    if (navigator.clipboard) await navigator.clipboard.writeText(text);
  }
  btn.textContent = "コピーしました ✓";
  setTimeout(() => { btn.textContent = "パスをコピー"; }, 1800);
});

document.getElementById("openSysBtn").addEventListener("click", async () => {
  try { await api("/api/open-tcc", {}); } catch (_) {}
});

loadState(true);
</script>
</body>
</html>
"""


# ------------------------------------------------------------- API helpers --


def _serialize_install(inst: DiscordInstall) -> Dict[str, Any]:
    insp: Optional[BinaryInspection] = None
    err = ""
    try:
        insp = inspect_binary(inst.node_path.read_bytes())
    except Exception as exc:
        err = str(exc)

    return {
        "flavor_key": inst.flavor_key,
        "app_name": inst.app_name,
        "channel_label": inst.channel_label,
        "version": inst.version,
        "node_path": str(inst.node_path),
        "main_executable": str(inst.main_executable or ""),
        "archs": insp.archs if insp else [],
        "playback_active": insp.playback_active if insp else False,
        "transmit_active": insp.transmit_active if insp else False,
        "any_patched": insp.any_patched if insp else False,
        "error": err,
    }


def _collect_state() -> Dict[str, Any]:
    model = get_mac_hardware_model()
    installs = [_serialize_install(i) for i in discover_installs()]
    blocked = detect_permission_denied_flavors()
    return {
        "version": __version__,
        "mac_model": model,
        "is_macbook_pro": model.startswith("MacBookPro"),
        "permission_denied": blocked,
        "installs": installs,
    }


def _find_flavor(flavor_key: str) -> DiscordInstall:
    for inst in discover_installs():
        if inst.flavor_key == flavor_key:
            return inst
    raise RuntimeError(f"指定されたクライアントが見つかりません: {flavor_key}")


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_hub_server() -> Tuple[_ThreadedHTTPServer, str, str]:
    """Start the local 127.0.0.1 Hub HTTP server and return ``(server, url, token)``."""
    token = secrets.token_hex(16)
    html_bytes = (
        HTML_TEMPLATE.replace("__VERSION__", __version__)
        .replace("__TOKEN__", token)
        .encode("utf-8")
    )

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Dict[str, Any], code: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_token(self) -> bool:
            if self.headers.get("X-Hub-Token") != token:
                self._send_json({"error": "Invalid session token"}, 403)
                return False
            return True

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html_bytes)
                return
            if parsed.path == "/api/state":
                if not self._check_token():
                    return
                self._send_json(_collect_state())
                return
            self.send_error(404)

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_token():
                return
            parsed = urllib.parse.urlparse(self.path)
            try:
                body = self._read_json()
                if parsed.path == "/api/apply":
                    inst = _find_flavor(str(body.get("flavor", "")))
                    logs: List[str] = []
                    install_patch(
                        inst,
                        enable_playback=bool(body.get("playback", True)),
                        enable_transmit=bool(body.get("transmit", False)),
                        relaunch=True,
                        log=logs.append,
                    )
                    self._send_json({"ok": True, "logs": logs, "state": _collect_state()})
                    return

                if parsed.path == "/api/revert":
                    inst = _find_flavor(str(body.get("flavor", "")))
                    logs = []
                    revert_patch(inst, relaunch=True, log=logs.append)
                    self._send_json({"ok": True, "logs": logs, "state": _collect_state()})
                    return

                if parsed.path == "/api/verify":
                    inst = _find_flavor(str(body.get("flavor", "")))
                    insp = inspect_binary(inst.node_path.read_bytes())
                    lines = [format_inspection_report(insp)]
                    lv = renderer_has_disable_library_validation(inst)
                    if lv is not None:
                        lines.append(
                            f"\nRenderer Helper 署名: {'OK (disable-library-validation)' if lv else '未署名'}"
                        )
                    wlog = inspect_webrtc_logs(inst)
                    if wlog["found"]:
                        lines.append(
                            f"WebRTC ログ: pan_right_logged={wlog['pan_right_logged']}, "
                            f"rec_ch={wlog['recording_channels']}, proc_ch={wlog['processed_channels']}"
                        )
                    self._send_json({"ok": True, "report": "\n".join(lines)})
                    return

                if parsed.path == "/api/copy":
                    text = str(body.get("text", ""))
                    if sys.platform == "darwin" and shutil.which("pbcopy"):
                        subprocess.run(["pbcopy"], input=text, text=True, check=False)
                    self._send_json({"ok": True})
                    return

                if parsed.path == "/api/open-tcc":
                    if sys.platform == "darwin":
                        subprocess.run(
                            [
                                "open",
                                "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
                            ],
                            check=False,
                        )
                    self._send_json({"ok": True})
                    return

                if parsed.path == "/api/open-fda":
                    if sys.platform == "darwin":
                        subprocess.run(
                            [
                                "open",
                                "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
                            ],
                            check=False,
                        )
                    self._send_json({"ok": True})
                    return

                self._send_json({"error": "Unknown endpoint"}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

    server = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    return server, url, token


def _ensure_native_macos_window_binary() -> Optional[Path]:
    """Compile and cache the tiny native macOS WKWebView host if ``swiftc`` is available."""
    if sys.platform != "darwin":
        return None
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None

    digest = hashlib.sha256(SWIFT_WINDOW_SOURCE.encode("utf-8")).hexdigest()[:12]
    bin_dir = data_dir() / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / f"stereo-hub-window-{digest}"
    if exe.is_file() and os.access(exe, os.X_OK):
        return exe

    src = bin_dir / f"stereo-hub-window-{digest}.swift"
    src.write_text(SWIFT_WINDOW_SOURCE, encoding="utf-8")
    print(f"{__app_name__}: ネイティブ macOS ウィンドウを初回ビルドしています...")
    r = subprocess.run(
        [
            swiftc,
            "-swift-version", "5",
            "-O",
            "-framework", "Cocoa",
            "-framework", "WebKit",
            str(src),
            "-o", str(exe),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    src.unlink(missing_ok=True)
    if r.returncode != 0:
        sys.stderr.write(f"注: ネイティブウィンドウのビルドをスキップしブラウザ UI で開きます ({r.stderr.strip()})\n")
        return None
    os.chmod(exe, 0o755)
    return exe


def launch_webui(*, force_browser: bool = False) -> int:
    """Launch Discord Stereo Hub in a native macOS WKWebView window (or browser fallback)."""
    server, url, _ = create_hub_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        native_exe = None if force_browser else _ensure_native_macos_window_binary()
        if native_exe is not None:
            subprocess.run([str(native_exe), f"{url}?native=1"], check=False)
            return 0

        print(f"{__app_name__} UI をブラウザで開きます: {url}")
        print("終了するには Ctrl+C を押してください。")
        webbrowser.open(url)
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        server.shutdown()
        server.server_close()
