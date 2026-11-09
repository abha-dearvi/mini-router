#!/usr/bin/env python3
"""mini-router — router mandiri di depan beberapa provider LLM.

Fitur:
  - Endpoint OpenAI-compatible: POST /v1/chat/completions, GET /v1/models
  - Setiap provider boleh punya lebih dari 1 API, dipakai lewat round-robin
  - Fallback: kalau API gagal (429/5xx/timeout), coba API lain di provider yang sama,
    baru provider lain
  - Catat model diminta vs model yang benar-benar menjawab (mirip vansproxy)
  - Optional: suntik aturan sistem ke model yang dianggap lemah
"""

import http.client
import json
import pathlib
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

CONFIG_PATH = pathlib.Path(__file__).resolve().parent / "config.json"
LOG_PATH = pathlib.Path(__file__).resolve().parent / "proxy-log.jsonl"
STATE_PATH = pathlib.Path(__file__).resolve().parent / "router-state.json"

MODEL_RE = re.compile(rb'"model"\s*:\s*"([^"]+)"')

# ---------- UI ----------
UI_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<title>mini-router — Dashboard</title>
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
:root {
  --bg-page: #f8fafc;
  --bg-card: #ffffff;
  --bg-subtle: #f1f5f9;
  --border: #e2e8f0;
  --border-focus: #3b82f6;
  --text-main: #0f172a;
  --text-muted: #64748b;
  --text-dim: #94a3b8;
  --primary: #2563eb;
  --primary-hover: #1d4ed8;
  --success-bg: #ecfdf5;
  --success-text: #059669;
  --success-border: #a7f3d0;
  --warn-bg: #fffbeb;
  --warn-text: #d97706;
  --warn-border: #fde68a;
  --danger-bg: #fef2f2;
  --danger-text: #dc2626;
  --danger-border: #fecaca;
  --radius-sm: 6px;
  --radius-md: 10px;
  --radius-lg: 14px;
  --shadow-sm: 0 1px 2px 0 rgba(0, 0, 0, 0.05);
  --shadow-md: 0 4px 6px -1px rgba(0, 0, 0, 0.07), 0 2px 4px -2px rgba(0, 0, 0, 0.05);
}

* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: 'Plus Jakarta Sans', system-ui, -apple-system, sans-serif;
  background: var(--bg-page);
  color: var(--text-main);
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}

/* Header */
header {
  background: #0f172a;
  color: #fff;
  padding: 14px 20px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  border-bottom: 1px solid #1e293b;
}
.brand {
  display: flex;
  align-items: center;
  gap: 10px;
}
.brand-icon {
  width: 28px;
  height: 28px;
  background: linear-gradient(135deg, #3b82f6, #1d4ed8);
  border-radius: 8px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-weight: 700;
  font-size: 14px;
  color: #fff;
}
.brand-name {
  font-size: 16px;
  font-weight: 700;
  letter-spacing: -0.01em;
}
.brand-badge {
  font-size: 11px;
  color: #94a3b8;
  background: #1e293b;
  padding: 2px 6px;
  border-radius: 4px;
  font-family: 'JetBrains Mono', monospace;
}

.status-badge {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  background: #1e293b;
  color: #94a3b8;
}
.status-badge.online {
  background: rgba(16, 185, 129, 0.15);
  color: #34d399;
  border: 1px solid rgba(16, 185, 129, 0.3);
}
.status-badge.offline {
  background: rgba(239, 68, 68, 0.15);
  color: #f87171;
  border: 1px solid rgba(239, 68, 68, 0.3);
}
.status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: currentColor;
}

/* Nav */
nav {
  background: var(--bg-card);
  border-bottom: 1px solid var(--border);
  display: flex;
  overflow-x: auto;
  padding: 0 16px;
  scrollbar-width: none;
}
nav::-webkit-scrollbar { display: none; }
nav a {
  padding: 14px 16px;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-muted);
  text-decoration: none;
  border-bottom: 2px solid transparent;
  white-space: nowrap;
  display: flex;
  align-items: center;
  gap: 6px;
  transition: all 0.15s ease;
}
nav a:hover {
  color: var(--text-main);
}
nav a.active {
  color: var(--primary);
  border-bottom-color: var(--primary);
}

/* Layout */
main {
  width: 100%;
  max-width: 960px;
  margin: 0 auto;
  padding: 20px 16px 40px;
  flex: 1;
}

.tab-content {
  display: none;
}
.tab-content.active {
  display: block;
}

/* Card */
.card {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
  padding: 20px;
  margin-bottom: 20px;
}
.card-header {
  margin-bottom: 18px;
}
.card-title {
  font-size: 18px;
  font-weight: 700;
  color: var(--text-main);
  letter-spacing: -0.01em;
}
.card-subtitle {
  font-size: 13px;
  color: var(--text-muted);
  margin-top: 2px;
}

/* Alerts */
.alert {
  padding: 12px 14px;
  border-radius: var(--radius-md);
  font-size: 13px;
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-bottom: 18px;
  line-height: 1.4;
}
.alert-warn {
  background: var(--warn-bg);
  color: var(--warn-text);
  border: 1px solid var(--warn-border);
}

/* Form */
.form-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
  margin-bottom: 16px;
}
@media (min-width: 640px) {
  .form-grid-2 {
    grid-template-columns: 2fr 1fr;
  }
}
.form-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.form-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-main);
}
.form-control {
  width: 100%;
  padding: 10px 12px;
  font-family: inherit;
  font-size: 14px;
  background: #fff;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  color: var(--text-main);
  transition: border-color 0.15s, box-shadow 0.15s;
}
.form-control:focus {
  outline: none;
  border-color: var(--border-focus);
  box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.15);
}

/* API Items */
.apis-container {
  margin: 16px 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.api-box {
  background: var(--bg-subtle);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 14px;
}
.api-box-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}
.api-box-title {
  font-size: 12px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--text-muted);
}
.api-box-fields {
  display: grid;
  grid-template-columns: 1fr;
  gap: 10px;
}
@media (min-width: 640px) {
  .api-box-fields {
    grid-template-columns: 2fr 110px 2fr;
  }
}

/* Buttons */
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 9px 15px;
  font-family: inherit;
  font-size: 13px;
  font-weight: 600;
  border-radius: var(--radius-md);
  border: 1px solid transparent;
  cursor: pointer;
  transition: all 0.15s ease;
  min-height: 40px;
}
.btn-primary {
  background: var(--primary);
  color: #fff;
}
.btn-primary:hover {
  background: var(--primary-hover);
}
.btn-secondary {
  background: #fff;
  color: var(--text-main);
  border-color: var(--border);
}
.btn-secondary:hover {
  background: var(--bg-subtle);
}
.btn-danger {
  background: var(--danger-bg);
  color: var(--danger-text);
  border-color: var(--danger-border);
}
.btn-danger:hover {
  background: #fee2e2;
}
.btn-icon-danger {
  padding: 4px 8px;
  font-size: 12px;
  min-height: 28px;
  background: transparent;
  color: var(--danger-text);
  border-radius: var(--radius-sm);
}
.btn-icon-danger:hover {
  background: var(--danger-bg);
}

.actions-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-top: 14px;
}

/* Providers List (Responsive Stack on Mobile, Table on Desktop) */
.provider-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 16px;
  margin-bottom: 12px;
  background: #fff;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.provider-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border);
}
.provider-name {
  font-size: 15px;
  font-weight: 700;
  color: var(--text-main);
}
.provider-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--text-muted);
}
.provider-apis-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.api-pill-item {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  background: var(--bg-subtle);
  border-radius: var(--radius-sm);
  font-size: 12px;
}
.api-url {
  font-family: 'JetBrains Mono', monospace;
  color: var(--primary);
  font-weight: 500;
  word-break: break-all;
}
.api-key-masked {
  font-family: 'JetBrains Mono', monospace;
  color: var(--text-muted);
  background: #fff;
  padding: 2px 6px;
  border-radius: 4px;
  border: 1px solid var(--border);
}
.tag-badge {
  padding: 2px 7px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 600;
  text-transform: uppercase;
}
.tag-bearer { background: #dbeafe; color: #1e40af; }
.tag-apikey { background: #fef3c7; color: #92400e; }

.provider-actions {
  display: flex;
  gap: 8px;
  margin-top: 4px;
}

/* Desktop Table (hidden on mobile) */
.desktop-table-wrap {
  display: none;
  overflow-x: auto;
}
@media (min-width: 768px) {
  .mobile-cards-wrap { display: none; }
  .desktop-table-wrap { display: block; }
}

table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
th {
  text-align: left;
  padding: 10px 12px;
  background: var(--bg-subtle);
  color: var(--text-muted);
  font-weight: 600;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
  text-transform: uppercase;
  letter-spacing: 0.03em;
}
td {
  padding: 12px;
  border-bottom: 1px solid var(--border);
  vertical-align: middle;
}
tr:last-child td { border-bottom: none; }

/* Log Console */
.log-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}
.console-box {
  background: #090d16;
  color: #e2e8f0;
  border-radius: var(--radius-md);
  padding: 14px;
  font-family: 'JetBrains Mono', monospace;
  font-size: 12px;
  line-height: 1.6;
  max-height: 480px;
  overflow-y: auto;
  border: 1px solid #1e293b;
  white-space: pre-wrap;
  word-break: break-all;
}

/* Toast */
.toast {
  position: fixed;
  bottom: 20px;
  left: 50%;
  transform: translateX(-50%);
  padding: 10px 18px;
  border-radius: var(--radius-md);
  font-size: 13px;
  font-weight: 500;
  color: #fff;
  box-shadow: 0 10px 15px -3px rgba(0, 0, 0, 0.2);
  z-index: 999;
  display: none;
  animation: fadeIn 0.2s ease;
}
@keyframes fadeIn {
  from { opacity: 0; transform: translate(-50%, 10px); }
  to { opacity: 1; transform: translate(-50%, 0); }
}
</style>
</head>
<body>

<header>
  <div class="brand">
    <div class="brand-icon">MR</div>
    <div>
      <div class="brand-name">mini-router</div>
    </div>
    <span class="brand-badge">:20130</span>
  </div>
  <div class="status-badge" id="statusBadge">
    <span class="status-dot"></span>
    <span id="statusText">memeriksa…</span>
  </div>
</header>

<nav>
  <a href="#providers" onclick="showTab('providers')" class="active">Provider</a>
  <a href="#logs" onclick="showTab('logs')">Log Aktivitas</a>
  <a href="#state" onclick="showTab('state')">State Router</a>
  <a href="#health" onclick="showTab('health')">Status Server</a>
</nav>

<main>
  <!-- TAB PROVIDERS -->
  <section id="providers" class="tab-content active">
    <div class="card">
      <div class="card-header">
        <h2 class="card-title">Tambah / Edit Provider</h2>
        <p class="card-subtitle">Konfigurasikan endpoint provider upstream dan multi-key untuk round-robin.</p>
      </div>

      <div class="alert alert-warn" id="restartNote" style="display:none;">
        <div>⚠️ <b>Perubahan tersimpan.</b> Restart service agar konfigurasi baru aktif:
          <br><code style="font-family:'JetBrains Mono',monospace;font-size:12px;background:rgba(0,0,0,0.06);padding:2px 4px;border-radius:4px;">systemctl --user restart mini-router</code>
        </div>
      </div>

      <div class="form-grid form-grid-2">
        <div class="form-group">
          <label class="form-label" for="pName">Nama Provider</label>
          <input type="text" id="pName" class="form-control" placeholder="misal: agnes, kenari, grok" autocomplete="off">
        </div>
        <div class="form-group">
          <label class="form-label" for="pTimeout">Timeout (Detik)</label>
          <input type="number" id="pTimeout" class="form-control" value="60" min="5" max="300">
        </div>
      </div>

      <div class="form-group" style="margin-top: 14px;">
        <label class="form-label">Daftar Kunci / Endpoint API (Round-Robin)</label>
        <div class="apis-container" id="apiList"></div>
      </div>

      <div class="actions-bar">
        <button type="button" class="btn btn-secondary" onclick="addApiRow()">+ Tambah Kunci API</button>
        <button type="button" class="btn btn-primary" onclick="saveProvider()">Simpan Konfigurasi</button>
      </div>
    </div>

    <!-- DAFTAR PROVIDER TERSIMPAN -->
    <div class="card">
      <div class="card-header">
        <h2 class="card-title">Provider Terdaftar</h2>
        <p class="card-subtitle">Semua upstream provider yang siap menerima request chat/completions.</p>
      </div>
      <div id="providersWrap">memuat data…</div>
    </div>
  </section>

  <!-- TAB LOGS -->
  <section id="logs" class="tab-content">
    <div class="card">
      <div class="log-toolbar">
        <div>
          <h2 class="card-title">Log Permintaan</h2>
          <p class="card-subtitle">Memantau model yang diminta vs model yang benar-benar menjawab.</p>
        </div>
        <div style="display:flex;align-items:center;gap:10px;">
          <label style="display:flex;align-items:center;gap:6px;font-size:13px;color:var(--text-muted);cursor:pointer;">
            <input type="checkbox" id="autoLogs" checked onchange="autoLogs=this.checked"> Auto-refresh (5s)
          </label>
          <button class="btn btn-secondary" onclick="loadLogs()">Segarkan</button>
        </div>
      </div>
      <div class="console-box" id="logsPre">memuat log…</div>
    </div>
  </section>

  <!-- TAB STATE -->
  <section id="state" class="tab-content">
    <div class="card">
      <div class="card-header">
        <h2 class="card-title">Status State Internal</h2>
        <p class="card-subtitle">Posisi pointer round-robin per provider dan model respons terakhir.</p>
      </div>
      <div class="console-box" id="statePre">memuat state…</div>
    </div>
  </section>

  <!-- TAB HEALTH -->
  <section id="health" class="tab-content">
    <div class="card">
      <div class="card-header">
        <h2 class="card-title">Status Health Endpoint</h2>
        <p class="card-subtitle">Verifikasi langsung kesiapan service mini-router.</p>
      </div>
      <div class="console-box" id="healthPre">memuat health…</div>
    </div>
  </section>
</main>

<div class="toast" id="toast"></div>

<script>
let autoLogs = true;

function showTab(id) {
  document.querySelectorAll('.tab-content').forEach(s => s.classList.remove('active'));
  document.querySelectorAll('nav a').forEach(a => a.classList.remove('active'));
  const target = document.getElementById(id);
  if (target) target.classList.add('active');
  const navItem = document.querySelector('nav a[href="#' + id + '"]');
  if (navItem) navItem.classList.add('active');
}

function toast(msg, isOk = true) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.background = isOk ? '#0f172a' : '#991b1b';
  t.style.display = 'block';
  setTimeout(() => { t.style.display = 'none'; }, 2500);
}

async function api(path, opts = {}) {
  const h = { 'Content-Type': 'application/json', ...opts.headers };
  const r = await fetch(path, { ...opts, headers: h });
  const txt = await r.text();
  let data;
  try { data = txt ? JSON.parse(txt) : {}; } catch(e) { data = { _raw: txt }; }
  if (!r.ok) throw new Error(data.error || data._raw || ('HTTP ' + r.status));
  return data;
}

function maskKey(k) {
  if (!k) return '(tanpa key)';
  if (k.length <= 8) return '••••••••';
  return k.slice(0, 4) + '••••••••' + k.slice(-4);
}

function escapeHtml(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

function addApiRow(val = {}) {
  const box = document.getElementById('apiList');
  const count = box.children.length + 1;
  const div = document.createElement('div');
  div.className = 'api-box';
  div.innerHTML = `
    <div class="api-box-header">
      <span class="api-box-title">Endpoint / Kunci #${count}</span>
      <button type="button" class="btn btn-icon-danger" onclick="this.closest('.api-box').remove()">Hapus</button>
    </div>
    <div class="api-box-fields">
      <input type="text" class="form-control" placeholder="Base URL (mis. https://api.agnes.example/v1)" value="${escapeHtml(val.base_url || '')}">
      <select class="form-control">
        <option value="bearer" ${val.auth_type === 'bearer' ? 'selected' : ''}>Bearer</option>
        <option value="apikey" ${val.auth_type === 'apikey' ? 'selected' : ''}>X-API-Key</option>
      </select>
      <input type="password" class="form-control" placeholder="API Key" value="${escapeHtml(val.api_key || '')}">
    </div>
  `;
  box.appendChild(div);
}

function getFormApiRows() {
  const rows = [];
  const box = document.getElementById('apiList');
  for (const el of box.querySelectorAll('.api-box')) {
    const inputs = el.querySelectorAll('input, select');
    const base_url = inputs[0].value.trim();
    const auth_type = inputs[1].value;
    const api_key = inputs[2].value.trim();
    if (base_url) {
      rows.push({ base_url, auth_type, api_key });
    }
  }
  return rows;
}

async function loadProviders() {
  const wrap = document.getElementById('providersWrap');
  try {
    const data = await api('/api/providers');
    const list = data.providers || [];
    if (list.length === 0) {
      wrap.innerHTML = '<div style="color:var(--text-muted);font-size:14px;padding:10px 0;">Belum ada provider terdaftar. Silakan tambahkan di form atas.</div>';
      return;
    }

    // Render mobile cards
    let mHtml = '<div class="mobile-cards-wrap">';
    for (const p of list) {
      mHtml += `
        <div class="provider-card">
          <div class="provider-header">
            <span class="provider-name">${escapeHtml(p.name)}</span>
            <div class="provider-meta">
              <span>⏱ ${p.timeout_s || 60}s</span>
              <span>•</span>
              <span>Retry: ${(p.retry_on || []).join(', ')}</span>
            </div>
          </div>
          <div class="provider-apis-list">
      `;
      for (const a of (p.apis || [])) {
        mHtml += `
          <div class="api-pill-item">
            <span class="tag-badge ${a.auth_type === 'bearer' ? 'tag-bearer' : 'tag-apikey'}">${escapeHtml(a.auth_type || 'bearer')}</span>
            <span class="api-url">${escapeHtml(a.base_url || '')}</span>
            <span class="api-key-masked">${maskKey(a.api_key)}</span>
          </div>
        `;
      }
      mHtml += `
          </div>
          <div class="provider-actions">
            <button class="btn btn-secondary" style="flex:1" onclick="editProvider('${escapeHtml(p.name)}')">Ubah</button>
            <button class="btn btn-danger" onclick="deleteProvider('${escapeHtml(p.name)}')">Hapus</button>
          </div>
        </div>
      `;
    }
    mHtml += '</div>';

    // Render desktop table
    let dHtml = `
      <div class="desktop-table-wrap">
        <table>
          <thead>
            <tr>
              <th style="width:18%">Nama Provider</th>
              <th>Daftar API (Round-Robin)</th>
              <th style="width:12%">Timeout</th>
              <th style="width:16%">Retry Codes</th>
              <th style="width:140px;text-align:right;">Aksi</th>
            </tr>
          </thead>
          <tbody>
    `;
    for (const p of list) {
      dHtml += `
        <tr>
          <td><b style="font-size:14px;">${escapeHtml(p.name)}</b></td>
          <td>
            <div style="display:flex;flex-direction:column;gap:6px;">
      `;
      for (const a of (p.apis || [])) {
        dHtml += `
          <div style="display:flex;align-items:center;gap:8px;font-size:12px;">
            <span class="tag-badge ${a.auth_type === 'bearer' ? 'tag-bearer' : 'tag-apikey'}">${escapeHtml(a.auth_type || 'bearer')}</span>
            <span style="font-family:'JetBrains Mono',monospace;color:var(--primary);">${escapeHtml(a.base_url || '')}</span>
            <span class="api-key-masked">${maskKey(a.api_key)}</span>
          </div>
        `;
      }
      dHtml += `
            </div>
          </td>
          <td>${p.timeout_s || 60} dtk</td>
          <td><span style="font-size:12px;color:var(--text-muted);">${(p.retry_on || []).join(', ')}</span></td>
          <td style="text-align:right;">
            <div style="display:inline-flex;gap:6px;">
              <button class="btn btn-secondary" style="padding:4px 10px;min-height:30px;font-size:12px;" onclick="editProvider('${escapeHtml(p.name)}')">Ubah</button>
              <button class="btn btn-danger" style="padding:4px 10px;min-height:30px;font-size:12px;" onclick="deleteProvider('${escapeHtml(p.name)}')">Hapus</button>
            </div>
          </td>
        </tr>
      `;
    }
    dHtml += `
          </tbody>
        </table>
      </div>
    `;

    wrap.innerHTML = mHtml + dHtml;
  } catch(e) {
    wrap.innerHTML = `<div style="color:var(--danger-text);font-size:13px;">Gagal memuat provider: ${escapeHtml(e.message)}</div>`;
  }
}

async function saveProvider() {
  const name = document.getElementById('pName').value.trim();
  const timeout = parseInt(document.getElementById('pTimeout').value || '60', 10);
  const apis = getFormApiRows();

  if (!name) {
    toast('Nama provider wajib diisi!', false);
    document.getElementById('pName').focus();
    return;
  }
  if (!apis.length) {
    toast('Tambahkan minimal 1 endpoint API!', false);
    return;
  }

  const retry_on = [429, 500, 502, 503, 504];
  try {
    await api('/api/providers', {
      method: 'POST',
      body: JSON.stringify({ name, timeout_s: timeout, apis, retry_on })
    });
    document.getElementById('restartNote').style.display = 'block';
    await loadProviders();
    toast('Provider ' + name + ' tersimpan!');
    window.scrollTo({ top: document.getElementById('providersWrap').offsetTop - 80, behavior: 'smooth' });
  } catch(e) {
    toast('Gagal menyimpan: ' + e.message, false);
  }
}

async function deleteProvider(name) {
  if (!confirm('Yakin ingin menghapus provider "' + name + '"?')) return;
  try {
    await api('/api/providers/' + encodeURIComponent(name), { method: 'DELETE' });
    document.getElementById('restartNote').style.display = 'block';
    await loadProviders();
    toast('Provider ' + name + ' telah dihapus');
  } catch(e) {
    toast('Gagal menghapus: ' + e.message, false);
  }
}

async function editProvider(name) {
  try {
    const data = await api('/api/providers');
    const p = (data.providers || []).find(x => x.name === name);
    if (!p) return;

    document.getElementById('pName').value = p.name;
    document.getElementById('pTimeout').value = p.timeout_s || 60;
    const box = document.getElementById('apiList');
    box.innerHTML = '';
    for (const a of (p.apis || [])) {
      addApiRow(a);
    }
    window.scrollTo({ top: 0, behavior: 'smooth' });
    toast('Silakan edit data ' + name);
  } catch(e) {
    toast('Gagal mengambil data provider', false);
  }
}

async function loadLogs() {
  const pre = document.getElementById('logsPre');
  try {
    const data = await api('/api/logs');
    const logs = data.logs || [];
    if (!logs.length) {
      pre.textContent = '(Belum ada riwayat permintaan)';
      return;
    }
    const lines = logs.map(l => {
      const d = new Date(l.ts * 1000);
      const timeStr = d.toLocaleTimeString('id-ID', { hour12: false });
      const statusColor = l.status === 200 ? '✓' : '✗';
      const inj = l.disuntik ? ' [adapter-injected]' : '';
      return `[${timeStr}] ${statusColor} HTTP ${l.status} | model: "${l.diminta || '-'}" -> "${l.jawab || '-'}" | prov: ${l.provider || '-'} (api #${l.api_index !== undefined ? l.api_index : '-'}) | ${l.byte || 0} bytes${inj}`;
    }).reverse().join('\\n');
    pre.textContent = lines;
  } catch(e) {
    pre.textContent = 'Gagal memuat log: ' + e.message;
  }
}

async function loadState() {
  const pre = document.getElementById('statePre');
  try {
    const data = await api('/api/state');
    pre.textContent = JSON.stringify(data, null, 2);
  } catch(e) {
    pre.textContent = 'Gagal memuat state: ' + e.message;
  }
}

async function loadHealth() {
  const pre = document.getElementById('healthPre');
  try {
    const res = await fetch('/router/health');
    const txt = await res.text();
    pre.textContent = `Status: HTTP ${res.status}\\nBody: ${txt}\\nTimestamp: ${new Date().toISOString()}`;
  } catch(e) {
    pre.textContent = 'Gagal terhubung ke /router/health: ' + e.message;
  }
}

async function checkServerHealth() {
  const badge = document.getElementById('statusBadge');
  const text = document.getElementById('statusText');
  try {
    const r = await fetch('/api/health');
    if (r.ok) {
      badge.className = 'status-badge online';
      text.textContent = 'online';
    } else {
      badge.className = 'status-badge offline';
      text.textContent = 'error ' + r.status;
    }
  } catch(e) {
    badge.className = 'status-badge offline';
    text.textContent = 'offline';
  }
}

// Inisialisasi awal
(async () => {
  addApiRow(); // default 1 row
  await checkServerHealth();
  await loadProviders();
  await loadLogs();
  await loadState();
  await loadHealth();

  setInterval(() => {
    checkServerHealth();
    if (autoLogs && document.getElementById('logs').classList.contains('active')) {
      loadLogs();
    }
  }, 5000);
})();
</script>
</body>
</html>"""

def simpan_config(config):
    CONFIG_PATH.write_text(json.dumps(config, indent=2))


def baca_logs(limit=200):
    try:
        baris = LOG_PATH.read_text().strip().split("\n")
    except Exception:
        return []
    out = []
    for b in baris[-limit:]:
        try:
            out.append(json.loads(b))
        except Exception:
            continue
    return out


def hapus_provider(nama):
    config = muat_config()
    sebelum = len(config.get("providers", []))
    config["providers"] = [p for p in config.get("providers", []) if p.get("name") != nama]
    if len(config["providers"]) == sebelum:
        return False
    simpan_config(config)
    return True


def simpan_provider(data):
    config = muat_config()
    nama = data.get("name")
    if not nama:
        raise ValueError("name wajib diisi")
    entri = {
        "name": nama,
        "apis": data.get("apis", []),
        "timeout_s": int(data.get("timeout_s", 60)),
        "retry_on": data.get("retry_on", [429, 500, 502, 503, 504]),
    }
    providers = config.setdefault("providers", [])
    for i, p in enumerate(providers):
        if p.get("name") == nama:
            providers[i] = entri
            simpan_config(config)
            return
    providers.append(entri)
    simpan_config(config)


def muat_config():
    with open(CONFIG_PATH) as f:
        return json.load(f)


def muat_aturan(config):
    """Baca aturan dari skill prompt-adapter kalau inject_rules nyala."""
    if not config.get("inject_rules"):
        return None
    jalur = pathlib.Path(config.get("rules_source", "")).expanduser()
    if not jalur.exists():
        return None
    teks = jalur.read_text()
    awal = teks.find(config.get("rules_section", "## Isi aturan"))
    if awal < 0:
        return None
    akhir = teks.find(config.get("rules_end_marker", "## Cara isi"), awal)
    if akhir < 0:
        akhir = len(teks)
    blok = teks[awal:akhir]
    aturan = re.findall(r"^\d+\.\s.*$", blok, re.M)
    return aturan or None


def baca_state():
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {"pointer": {}, "terakhir_jawab": {}}


def tulis_state(state):
    STATE_PATH.write_text(json.dumps(state, indent=2))


def catat(rec):
    with LOG_PATH.open("a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def model_efektif(diminta, state):
    """Model yang kemungkinan besar menjawab: nama yang diminta kalau konkret,
    kalau tidak (auto/combo) pakai model yang terakhir benar-benar menjawab."""
    if not diminta:
        return state.get("terakhir_jawab", {}).get("global")
    inti = diminta.split("/", 1)[-1]
    if inti.lower() in ("auto", "combo", "default") or "combo" in inti.lower():
        return state.get("terakhir_jawab", {}).get("global")
    return inti


def lemah_menurut_daftar(nama, daftar):
    if not nama:
        return False
    nl = nama.lower()
    for m in daftar:
        if m.lower() in nl or nl in m.lower():
            return True
    return False


def sisipkan_aturan(body, aturan, penanda):
    """Tempel aturan sebagai pesan sistem. Kembalikan (body_baru, disuntik)."""
    try:
        isi = json.loads(body)
    except Exception:
        return body, False
    pesan = isi.get("messages")
    if not isinstance(pesan, list) or not aturan:
        return body, False
    blok = penanda + "\nPatuhi aturan berikut tanpa kecuali:\n" + "\n".join(aturan)
    if any(penanda in (p.get("content") or "") for p in pesan if isinstance(p, dict)):
        return body, False  # sudah ada, jangan dobel
    if pesan and isinstance(pesan[0], dict) and pesan[0].get("role") == "system":
        pesan[0]["content"] = (pesan[0].get("content") or "") + "\n\n" + blok
    else:
        pesan.insert(0, {"role": "system", "content": blok})
    isi["messages"] = pesan
    return json.dumps(isi).encode(), True


class Router(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ---------- routing inti ----------

    def _teruskan(self, method, path, body=None):
        config = muat_config()
        aturan = muat_aturan(config)
        state = baca_state()
        bind = config.get("bind", "127.0.0.1")
        port = config.get("port", 20130)
        retry_on = set()
        for prov in config.get("providers", []):
            for code in prov.get("retry_on", [429, 500, 502, 503, 504]):
                retry_on.add(code)

        model_diminta = None
        if body:
            try:
                model_diminta = json.loads(body).get("model")
            except Exception:
                model_diminta = None

        efektif = model_efektif(model_diminta, state)
        disuntik = False
        lemah = lemah_menurut_daftar(efektif, config.get("weak_models", []))

        if aturan and efektif and lemah:
            body2, disuntik = sisipkan_aturan(body or b"", aturan, config.get("rule_marker", "[[ADAPTER]]"))
            if disuntik:
                body = body2

        # coba provider per provider, api per api (round-robin dalam provider)
        last_error = None
        served = None
        resp_status = None
        total_byte = 0
        api_digunakan = None
        berhasil = False

        # urutan provider: mulai dari provider pertama, coba semua
        providers = config.get("providers", [])
        pidx = -1
        for pidx, prov in enumerate(providers):
            apis = prov.get("apis", [])
            if not apis:
                continue
            timeout = prov.get("timeout_s", 60)
            # round-robin mulai dari posisi tersimpan
            key = f"prov_{pidx}"
            pos = int(state.get("pointer", {}).get(key, 0)) % len(apis)
            for i in range(len(apis)):
                api_idx = (pos + i) % len(apis)
                api = apis[api_idx]
                api_digunakan = (pidx, api_idx)
                try:
                    status, body_resp, served_model = self._panggil_api(api, method, path, body, timeout)
                    resp_status = status
                    total_byte = len(body_resp or b"")
                    served = served_model
                    berhasil = True
                    # sukses: advance pointer ke api berikutnya dan keluar
                    state.setdefault("pointer", {})[key] = (api_idx + 1) % len(apis)
                    tulis_state(state)
                    break
                except Exception as e:
                    last_error = e
                    # coba api berikutnya di provider yang sama
                    continue
            if berhasil:
                break

        if not berhasil:
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            pesan = json.dumps({"error": f"semua provider gagal: {last_error}"}).encode()
            self.send_header("Content-Length", str(len(pesan)))
            self.end_headers()
            self.wfile.write(pesan)
            catat({
                "ts": time.time(), "path": path, "status": 502,
                "diminta": model_diminta, "jawab": None, "efektif": efektif,
                "disuntik": disuntik, "galat": str(last_error)[:200],
            })
            return

        # update state terakhir jawab
        state.setdefault("terakhir_jawab", {})["global"] = served
        tulis_state(state)

        # kirim respons ke klien
        ctype = "application/json"
        self.send_response(resp_status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(total_byte))
        self.end_headers()
        if body_resp:
            self.wfile.write(body_resp)

        catat({
            "ts": time.time(), "path": path, "status": resp_status,
            "diminta": model_diminta, "jawab": served, "efektif": efektif,
            "disuntik": disuntik, "byte": total_byte,
            "provider": providers[pidx]["name"] if pidx < len(providers) else None,
            "api_index": api_digunakan[1] if api_digunakan else None,
        })

    def _panggil_api(self, api, method, path, body, timeout):
        """Panggil satu upstream API. Balas (status, body_bytes, model_atau_None)."""
        parsed = urlparse(api["base_url"])
        use_ssl = parsed.scheme == "https"
        host = parsed.hostname
        port = parsed.port or (443 if use_ssl else 80)
        path_prefix = parsed.path.rstrip("/")
        path_up = path_prefix + path if path_prefix else path

        conn = http.client.HTTPSConnection(host, port, timeout=timeout) if use_ssl else http.client.HTTPConnection(host, port, timeout=timeout)
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body))
        if api.get("api_key"):
            auth = api.get("auth_type", "bearer")
            if auth == "bearer":
                headers["Authorization"] = f"Bearer {api['api_key']}"
            elif auth == "apikey":
                headers["X-API-Key"] = api["api_key"]
        # forward relevant headers
        for k in ("accept", "accept-encoding"):
            v = self.headers.get(k)
            if v:
                headers[k] = v

        conn.request(method, path_up, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()

        # coba ekstrak model dari response
        served = None
        m = MODEL_RE.search(data)
        if m:
            served = m.group(1).decode()

        # kalau status >= 400, raise supaya coba api/provider berikutnya (fallback)
        retry_codes = set(api.get("retry_on", [429, 500, 502, 503, 504]))
        if resp.status >= 400 or resp.status in retry_codes:
            raise RuntimeError(f"HTTP {resp.status} dari {api['base_url']}")

        return resp.status, data, served

    # ---------- HTTP handlers ----------

    def do_GET(self):
        if self.path == "/ui" or self.path == "/":
            self._handle_ui()
        elif self.path == "/api/health":
            self._kirim_json({"status": "ok"})
        elif self.path == "/api/providers":
            self._handle_api_providers("GET")
        elif self.path == "/api/logs":
            self._handle_api_logs()
        elif self.path == "/api/state":
            self._handle_api_state()
        elif self.path == "/api/config":
            self._handle_api_config("GET")
        elif self.path == "/v1/models":
            self._handle_models()
        elif self.path == "/router/health":
            isi = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(isi)))
            self.end_headers()
            self.wfile.write(isi)
        else:
            self._teruskan("GET", self.path)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        if self.path == "/api/providers":
            self._handle_api_providers("POST", body)
        elif self.path == "/api/config":
            self._handle_api_config("POST", body)
        else:
            self._teruskan("POST", self.path, body)

    def do_DELETE(self):
        if self.path.startswith("/api/providers/"):
            nama = self.path.split("/api/providers/", 1)[1]
            self._handle_api_delete_provider(nama)
        else:
            self._teruskan("DELETE", self.path)

    # ---------- API + UI handlers ----------

    def _kirim_json(self, data, status=200):
        isi = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(isi)))
        self.end_headers()
        self.wfile.write(isi)

    def _handle_ui(self):
        isi = UI_HTML.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(isi)))
        self.end_headers()
        self.wfile.write(isi)

    def _handle_api_providers(self, method, body=None):
        config = muat_config()
        if method == "GET":
            self._kirim_json({"providers": config.get("providers", [])})
        elif method == "POST":
            try:
                data = json.loads(body) if body else {}
                simpan_provider(data)
                self._kirim_json({"ok": True, "note": "restart service agar berlaku"})
            except Exception as e:
                self._kirim_json({"error": str(e)}, 400)

    def _handle_api_delete_provider(self, nama):
        ok = hapus_provider(nama)
        if ok:
            self._kirim_json({"ok": True, "note": "restart service agar berlaku"})
        else:
            self._kirim_json({"error": "provider tidak ditemukan"}, 404)

    def _handle_api_logs(self):
        self._kirim_json({"logs": baca_logs(200)})

    def _handle_api_state(self):
        self._kirim_json(baca_state())

    def _handle_api_config(self, method, body=None):
        if method == "GET":
            self._kirim_json(muat_config())
        elif method == "POST":
            try:
                data = json.loads(body) if body else {}
                simpan_config(data)
                self._kirim_json({"ok": True, "note": "restart service agar berlaku"})
            except Exception as e:
                self._kirim_json({"error": str(e)}, 400)

    def _handle_models(self):
        """Gabungkan daftar model dari semua provider (baca config, bukan live fetch)."""
        config = muat_config()
        model_set = set()
        for prov in config.get("providers", []):
            for api in prov.get("apis", []):
                # tanpa live fetch, kita belum tahu model upstream; balas daftar kosong + provider
                pass
        # Karena kita nggak bisa tahu model upstream tanpa panggil /v1/models tiap provider,
        # balas daftar kosong tapi sertakan info provider supaya klien tahu router hidup.
        isi = json.dumps({"object": "list", "data": [], "note": "model di-resolve langsung ke upstream"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(isi)))
        self.end_headers()
        self.wfile.write(isi)


def main():
    config = muat_config()
    bind = config.get("bind", "127.0.0.1")
    port = int(config.get("port", 20130))
    print(f"mini-router dengar di http://{bind}:{port} -> provider lewat config.json")
    ThreadingHTTPServer((bind, port), Router).serve_forever()


if __name__ == "__main__":
    main()
