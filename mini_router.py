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
<title>mini-router</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
* { box-sizing: border-box; }
body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; margin: 0; background: #f6f7f9; color: #111; }
header { background: #111827; color: #fff; padding: 12px 16px; display: flex; align-items: center; gap: 12px; }
header h1 { font-size: 16px; margin: 0; letter-spacing: 0.5px; }
header .pill { background: #374151; padding: 2px 8px; border-radius: 99px; font-size: 12px; }
nav { display: flex; background: #fff; border-bottom: 1px solid #e5e7eb; gap: 0; }
nav a { padding: 12px 18px; text-decoration: none; color: #374151; font-weight: 500; font-size: 14px; border-bottom: 2px solid transparent; }
nav a.active { color: #2563eb; border-bottom-color: #2563eb; }
nav a:hover { background: #f3f4f6; }
main { max-width: 900px; margin: 24px auto; padding: 0 16px; }
section { display: none; background: #fff; border: 1px solid #e5e7eb; border-radius: 10px; padding: 20px; margin-bottom: 16px; }
section.active { display: block; }
h2 { font-size: 18px; margin-top: 0; color: #111827; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid #eef2f5; vertical-align: top; }
th { color: #4b5563; font-weight: 600; white-space: nowrap; }
tr:hover { background: #f9fafb; }
.key-cell { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: #6b7280; word-break: break-all; max-width: 260px; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; }
.badge-ok { background: #dcfce7; color: #166534; }
.badge-bad { background: #fee2e2; color: #991b1b; }
.form-row { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 12px; }
@media (max-width: 640px) { .form-row { grid-template-columns: 1fr; } }
input, select, textarea { width: 100%; padding: 8px 10px; border: 1px solid #d1d5db; border-radius: 6px; font-size: 14px; }
button { background: #2563eb; color: #fff; border: none; padding: 8px 14px; border-radius: 6px; font-size: 14px; cursor: pointer; font-weight: 500; }
button.secondary { background: #e5e7eb; color: #111827; }
button:hover { opacity: 0.9; }
button.danger { background: #b91c1c; color: #fff; }
.label { font-size: 12px; color: #6b7280; margin-bottom: 4px; display: block; }
pre { background: #f3f4f6; padding: 12px; border-radius: 6px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; overflow-x: auto; max-height: 400px; overflow-y: auto; }
.alert { padding: 10px 12px; border-radius: 6px; margin-bottom: 12px; font-size: 13px; }
.alert.warn { background: #fef3c7; color: #92400e; border: 1px solid #f59e0b; }
.alert.ok { background: #d1fae5; color: #065f46; border: 1px solid #10b981; }
.row-btns { display: flex; gap: 6px; }
.api-row { background: #f9fafb; border: 1px solid #eef2f5; border-radius: 6px; padding: 10px 12px; margin-bottom: 8px; }
.api-row h4 { margin: 0 0 8px 0; font-size: 14px; color: #111827; }
.toast { position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%); background: #111827; color: #fff; padding: 10px 16px; border-radius: 6px; display: none; font-size: 13px; }
</style>
</head>
<body>
<header>
  <div style="font-weight:700;">mini-router</div>
  <span class="pill" id="status">memeriksa…</span>
</header>
<nav>
  <a href="#providers" onclick="show('providers')">Provider</a>
  <a href="#logs" onclick="show('logs')">Log</a>
  <a href="#state" onclick="show('state')">State</a>
  <a href="#health" onclick="show('health')">Health</a>
</nav>
<main>
<section id="providers" class="active">
  <h2>Provider</h2>
  <div class="alert warn" id="restartNote" style="display:none;">Konfigurasi berubah. <b>Restart service</b> mini-router agar berlaku: <code>systemctl --user restart mini-router</code></div>
  <div class="form-row">
    <input id="pName" placeholder="Nama provider (mis. agnes)">
    <input id="pTimeout" type="number" placeholder="Timeout detik" value="60">
  </div>
  <div class="label">API (bisa lebih dari satu — dipakai round-robin)</div>
  <div id="apiList"></div>
  <button type="button" onclick="addApiRow()">+ Tambah API</button>
  <button type="button" onclick="saveProvider()" style="margin-top:12px;">Simpan provider</button>
  <div id="providersTableWrap"></div>
</section>
<section id="logs">
  <h2>Log permintaan</h2>
  <div style="display:flex; gap:8px; align-items:center; margin-bottom:8px;">
    <button onclick="loadLogs()">Muat ulang</button>
    <span class="label" style="margin-left:auto;">Auto-refresh 5 detik</span>
    <label style="display:flex;align-items:center;gap:4px;"><input type="checkbox" id="autoLogs" checked> aktif</label>
  </div>
  <pre id="logsPre">memuat…</pre>
</section>
<section id="state">
  <h2>Router state</h2>
  <pre id="statePre">memuat…</pre>
</section>
<section id="health">
  <h2>Health</h2>
  <pre id="healthPre">memuat…</pre>
</section>
</main>
<div class="toast" id="toast"></div>
<script>
const BASE = '';
let autoLogs = true;
function show(id){
  document.querySelectorAll('section').forEach(s=>s.classList.remove('active'));
  document.querySelectorAll('nav a').forEach(a=>a.classList.remove('active'));
  document.getElementById(id).classList.add('active');
  document.querySelector('nav a[href="#'+id+'"]').classList.add('active');
}
function toast(msg, ok){
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.background = ok ? '#065f46' : '#991b1b';
  t.style.display = 'block';
  setTimeout(()=>t.style.display='none', 2500);
}
async function api(path, opts={}){
  const h = { 'Content-Type': 'application/json', ...opts.headers };
  const r = await fetch(path, { ...opts, headers: h });
  const txt = await r.text();
  let data; try { data = txt ? JSON.parse(txt) : {}; } catch(e){ data = { _raw: txt }; }
  if (!r.ok) throw new Error(data.error || data._raw || `HTTP ${r.status}`);
  return data;
}
function maskKey(k){
  if (!k) return '';
  return k.slice(0,4) + '••••••••' + k.slice(-4);
}
async function loadProviders(){
  const data = await api('/api/providers');
  const wrap = document.getElementById('providersTableWrap');
  wrap.innerHTML = '';
  if (!data.providers || data.providers.length===0){
    wrap.innerHTML = '<div style="color:#6b7280;">Belum ada provider.</div>';
    return;
  }
  let html = '<table><thead><tr><th style="width:22%">Nama</th><th>API</th><th style="width:14%">Timeout</th><th style="width:16%">Retry on</th><th style="width:16%">Aksi</th></tr></thead><tbody>';
  for (const p of data.providers){
    html += '<tr>';
    html += '<td><b>'+escapeHtml(p.name)+'</b></td>';
    html += '<td>';
    if (p.apis && p.apis.length){
      for (const a of p.apis){
        html += '<div class="api-row"><div style="display:flex;gap:8px;align-items:flex-start;flex-wrap:wrap;">';
        html += '<span style="font-family:monospace;font-size:12px;color:#2563eb;">'+escapeHtml(a.base_url||'')+'</span>';
        html += '<span class="badge '+(a.auth_type==='bearer'?'badge-ok':'badge-bad')+'">'+(a.auth_type||'-')+'</span>';
        html += '<span class="key-cell">'+maskKey(a.api_key)+'</span>';
        html += '</div></div>';
      }
    } else { html += '<span style="color:#9ca3af;">belum ada API</span>'; }
    html += '</td>';
    html += '<td>'+(p.timeout_s||60)+' dtk</td>';
    html += '<td>'+(p.retry_on&&p.retry_on.length? p.retry_on.join(','):'-')+'</td>';
    html += '<td><div class="row-btns"><button class="secondary" onclick="editProvider('+JSON.stringify(p).replace(/"/g,'&quot;')+')">Ubah</button><button class="danger" onclick="deleteProvider('+JSON.stringify(p.name).replace(/"/g,'&quot;')+')">Hapus</button></div></td>';
    html += '</tr>';
  }
  html += '</tbody></table>';
  wrap.innerHTML = html;
}
async function loadLogs(){
  try {
    const data = await api('/api/logs');
    const pre = document.getElementById('logsPre');
    if (!data.logs || data.logs.length===0){ pre.textContent = '(belum ada log)'; return; }
    const rows = data.logs.map(l => {
      const t = new Date(l.ts*1000).toLocaleString('id-ID');
      return `[${t}] ${l.status} diminta=${l.diminta} jawab=${l.jawab} provider=${l.provider||'-'} api=${l.api_index===undefined?'-':l.api_index} byte=${l.byte} ${l.disuntik?'[injeksi aturan]':''}`;
    }).join('\\n');
    pre.textContent = rows;
    pre.scrollTop = pre.scrollHeight;
  } catch(e){
    document.getElementById('logsPre').textContent = 'Gagal memuat log: '+e.message;
  }
}
async function loadState(){
  try {
    const data = await api('/api/state');
    document.getElementById('statePre').textContent = JSON.stringify(data, null, 2);
  } catch(e){ document.getElementById('statePre').textContent = 'Gagal: '+e.message; }
}
async function loadHealth(){
  try {
    const data = await api('/router/health');
    document.getElementById('healthPre').textContent = JSON.stringify(data, null, 2);
  } catch(e){
    try {
      const r = await fetch('/router/health');
      document.getElementById('healthPre').textContent = r.ok ? 'ok (HTTP 200)' : 'HTTP '+r.status;
    } catch(e2){ document.getElementById('healthPre').textContent = 'Gagal: '+e2.message; }
  }
}
function addApiRow(){
  const box = document.getElementById('apiList');
  const div = document.createElement('div');
  div.className = 'api-row';
  div.innerHTML = '<h4>API</h4>' +
    '<input type="text" placeholder="base_url (mis. https://api.agnes.example/v1)">' +
    '<select><option>bearer</option><option>apikey</option></select>' +
    '<input type="password" placeholder="api_key">' +
    '<button type="button" class="danger" onclick="this.parentElement.remove()">×</button>';
  box.appendChild(div);
}
function getFormApiRows(){
  const rows = [];
  const box = document.getElementById('apiList');
  for (const el of box.querySelectorAll('.api-row')){
    const inputs = el.querySelectorAll('input, select');
    rows.push({ base_url: inputs[0].value, auth_type: inputs[1].value, api_key: inputs[2].value });
  }
  return rows.filter(r => r.base_url);
}
async function saveProvider(){
  const name = document.getElementById('pName').value.trim();
  const timeout = parseInt(document.getElementById('pTimeout').value || '60');
  const apis = getFormApiRows();
  if (!name || !apis.length){ toast('Nama dan minimal 1 API wajib diisi', false); return; }
  const retry_on = [429,500,502,503,504];
  try {
    await api('/api/providers', { method:'POST', body: JSON.stringify({name, timeout_s: timeout, apis, retry_on}) });
    document.getElementById('restartNote').style.display = 'block';
    loadProviders();
    toast('Provider disimpan (butuh restart service)', true);
  } catch(e){ toast('Gagal: '+e.message, false); }
}
async function deleteProvider(name){
  if (!confirm('Hapus provider '+name+'?')) return;
  try {
    await api('/api/providers/'+encodeURIComponent(name), { method:'DELETE' });
    document.getElementById('restartNote').style.display = 'block';
    loadProviders();
    toast('Provider dihapus', true);
  } catch(e){ toast('Gagal: '+e.message, false); }
}
function editProvider(p){
  document.getElementById('pName').value = p.name;
  document.getElementById('pTimeout').value = p.timeout_s||60;
  const box = document.getElementById('apiList');
  box.innerHTML = '';
  for (const a of (p.apis||[])){
    addApiRow();
    const last = box.lastElementChild;
    const inputs = last.querySelectorAll('input, select');
    inputs[0].value = a.base_url||'';
    inputs[1].value = a.auth_type||'bearer';
    inputs[2].value = a.api_key||'';
  }
  window.scrollTo({top:0, behavior:'smooth'});
}
function escapeHtml(s){ return String(s||'').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":"&#39;"}[c])); }
// init
(async()=>{
  await loadProviders();
  await loadHealth();
  await loadState();
  const res = await fetch('/api/health');
  document.getElementById('status').textContent = res.ok ? 'hidup' : 'mati';
  document.getElementById('status').className = 'pill '+(res.ok?'badge-ok':'badge-bad');
  setInterval(()=>{
    if (autoLogs) loadLogs();
    loadHealth();
  }, 5000);
  loadLogs();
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
