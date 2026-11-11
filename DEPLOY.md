# DEPLOY.md — Deploy mini-router di VPS / mesin baru

Panduan untuk agen lain / operator: men-deploy mini-router dari repo ini ke
VPS atau mesin baru. Mini-router adalah proxy LLM OpenAI-compatible
(**Python stdlib saja, tanpa pip dependencies**).

---

## 0. Prasyarat

- Python 3.8+ (`python3 --version`).
- Akses `git clone` ke repo ini.
- API key provider LLM yang valid (contoh: Agnes, atau provider OpenAI-compatible
  lain). **Kunci ini TIDAK pernah ada di repo.**

## 1. Clone

```bash
git clone https://github.com/abha-dearvi/mini-router.git
cd mini-router
```

Pastikan file yang diharapkan ada:

```bash
ls mini_router.py rules.md config.example.json README.md
```

## 2. Buat config.json (wajib, berisi key nyata)

`config.json` di-gitignore — file ini tidak akan pernah ikut ter-commit.

```bash
cp config.example.json config.json
vi config.json
```

Yang WAJIB disesuaikan:

| Field | Keterangan |
|---|---|
| `providers[].apis[].base_url` | Endpoint upstream, mis. `https://apihub.agnes-ai.com/v1` |
| `providers[].apis[].api_key` | **Isi dengan key asli.** Placeholder `***` tidak akan bekerja. |
| `providers[].apis[].auth_type` | `bearer` (Authorization: Bearer) atau `apikey` (X-API-Key). |
| `bind` | `127.0.0.1` = aman, cuma lokal; `0.0.0.0` = bisa diakses dari luar **hanya jika ada firewall/nginx di depan**. Router ini tidak punya autentikasi sendiri. |
| `port` | Default `20130`. |
| `inject_rules` | `true` untuk menyuntik aturan (`rules.md`) ke `weak_models`; `false` untuk menonaktifkan. |
| `weak_models` | Daftar model yang dianggap "lemah" dan diberi aturan sistem. |
| `rule_marker` | Penanda blok aturan (default `[[ADAPTER]]`). |
| `rules_source` | Path file aturan. Default `rules.md` (bundled, relatif ke folder repo) — paling aman. |
| `rules_section` / `rules_end_marker` | Marker bagian teks di dalam file aturan yang diambil. |

> Jika tidak ada API key yang valid di tangan, **berhenti dan minta ke pemilik
> repo** — jangan menebak atau memakai key orang lain.

## 3. Jalankan

Foreground (debug):

```bash
python3 mini_router.py
# Output: "mini-router dengar di http://127.0.0.1:20130"
```

Background cepat:

```bash
nohup python3 mini_router.py > mini-router.log 2>&1 &
```

Systemd user unit (disarankan untuk produksi):

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/mini-router.service <<'EOF'
[Unit]
Description=mini-router LLM proxy
After=network-online.target

[Service]
WorkingDirectory=/path/ke/mini-router
ExecStart=/usr/bin/python3 /path/ke/mini-router/mini_router.py
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now mini-router.service
loginctl enable-linger $USER   # supaya lanjut jalan walau SSH putus
```

Cek status:

```bash
systemctl --user is-active mini-router.service   # -> active
```

## 4. Verifikasi

```bash
# Health
curl -s http://127.0.0.1:20130/router/health        # -> ok

# Daftar model (harus memuat alias yang terdaftar)
curl -s http://127.0.0.1:20130/v1/models | head -c 400

# Smoke test chat
curl -s http://127.0.0.1:20130/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"<alias-model>","messages":[{"role":"user","content":"Halo, balas satu kata."}],"max_tokens":10}'
# Harus return HTTP 200 + {"object":"chat.completion", ...}
```

## 5. Membaca log

Log JSONL per request di `proxy-log.jsonl` (selalu ditulis, tanpa key).

```bash
tail -n 5 proxy-log.jsonl
```

Field relevan: `diminta`, `upstream_model`, `status`, `disuntik`
(true/false), `alasan` — nilai yang mungkin:

| `alasan` | Arti |
|---|---|
| `disuntik` | Aturan berhasil disuntikkan. |
| `sudah_ada` | Penanda (`[[ADAPTER]]`) sudah ada di pesan **system** → dilewati (anti-dobel). |
| `model_kuat` | Model tidak termasuk `weak_models`, tidak disuntik. |
| `config_nonaktif` | `inject_rules` false / aturan kosong / tidak ketemu. |

Jika model lemah tidak mendapat aturan: cek `alasan` di log ini.

## 6. Troubleshooting singkat

| Gejala | Penyebab umum | Solusi |
|---|---|---|
| `python3: No module named ...` | Ada pip dependency? | Tidak seharusnya: gunakan stdlib murni. |
| `[Errno 98] Address already in use` | Port dipakai | Ganti `port` di config.json atau matikan proses lama. |
| `curl` timeout dari luar | `bind` 127.0.0.1 / firewall | Set `bind` ke `0.0.0.0` + firewall/nginx. |
| Health ok tapi chat 502 | API key salah / provider down | Cek `galat` di log, perbaiki `api_key`/`base_url`. |
| Model tidak dikenal | Alias belum di `model_routes` | Tambah route lewat `POST /api/model-routes` atau edit config.json. |
| `config.json` hilang | Belum dicopy | `cp config.example.json config.json`, lalu isi key. |

## 7. Aturan yang tidak boleh dilanggar

- **Jangan pernah commit `config.json`** (ada di .gitignore) dan jangan pernah
  mencetak `api_key` ke log/output/chat.
- Jangan mengubah `rules.md` tanpa koordinasi — itu dipakai sebagai fallback
  aturan.
- Jangan me-restart service saat ada request yang sedang berjalan (restart
  memutus request yang berjalan). Cek dulu `proxy-log.jsonl` hening beberapa
  menit.
