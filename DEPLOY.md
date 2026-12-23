# DEPLOY.md — pasang mini-router di mesin baru

Untuk agen lain atau operator. Mini-router adalah proxy LLM OpenAI-compatible berbasis
**Python stdlib saja** (tidak ada `pip install`).

Diuji pada Debian 13 / Ubuntu 24.04 dengan Python 3.12 tanpa dependensi. Python 3.8+ cukup.

---

## 0. Prasyarat

- `python3` (3.8+), `git`, `curl`.
- Akses clone ke repo ini.
- API key provider LLM yang valid. **Key tidak pernah ada di repo.**

## 1. Clone

```bash
git clone https://github.com/abha-dearvi/mini-router.git ~/mini-router
cd ~/mini-router
git log -1 --oneline          # catat commit yang dipasang
ls mini_router.py planner.py config.example.json rules/ README.md DEPLOY.md
```

`planner.py` dan folder `rules/` wajib ada. Clone yang tidak punya keduanya berasal dari
commit lama — pull dulu.

## 2. Buat config.json

```bash
cp config.example.json config.json
chmod 600 config.json
```

Yang wajib diisi/disesuaikan:

| Field | Keterangan |
|---|---|
| `providers[].prefix` | **Wajib.** Prefix id model di `/v1/models` (`prefix/nama-model`), mis. `ken`. Huruf kecil/angka/`-`/`_`, unik antar provider. Entri lama tanpa prefix diisi otomatis 3-4 huruf dari nama provider saat start. |
| `providers[].apis[].base_url` | Endpoint upstream, mis. `https://kenari.id/v1` |
| `providers[].apis[].api_key` | **Key asli.** Placeholder `ISI_...` tidak akan bekerja. |
| `providers[].apis[].auth_type` | `bearer` (Authorization: Bearer) atau `apikey` (X-API-Key) |
| `providers[].timeout_s` | default 60 detik |
| `providers[].retry_on` | default `[429,500,502,503,504]` |
| `model_routes` | alias berformat `prefix/nama-model` → `{provider, upstream_model, label, context_length}`. **Hanya alias di sini yang dilayani**; alias lain dijawab 404 (tidak di-fan-out ke semua provider). Nama polos tanpa prefix masih diterima kalau cocok ke satu route; kalau ambigu 404 + daftar kandidat. |
| `bind` | `127.0.0.1` = lokal saja; `0.0.0.0` = terbuka dan router ini **tanpa autentikasi**, hanya kalau ada firewall/tailnet di depan |
| `port` | default `20130` |
| `inject_rules` | `true` = suntik aturan dari `rules/` |
| `planner` | opsional. Kalau `enabled`, alias di `planner.alias` dijalankan dua tahap (planner lalu worker) |

> Tidak ada key valid di tangan? Berhenti dan minta ke pemilik repo. Jangan menebak,
> jangan memakai key orang lain.

Cek isi config tanpa membocorkan key:

```bash
python3 - <<'PY'
import json
c = json.load(open("config.json"))
print("provider:", len(c.get("providers", [])), "| route:", len(c.get("model_routes", {})))
for p in c.get("providers", []):
    for a in p.get("apis", []):
        k = a.get("api_key") or ""
        print(" ", p.get("name"), "panjang key", len(k), "->", "siap" if len(k) > 12 else "BELUM DIISI")
PY
```

## 3. Jalankan

Foreground dulu, untuk melihat error dengan mata sendiri:

```bash
python3 mini_router.py
# "mini-router dengar di http://127.0.0.1:20130"
```

Kalau sudah benar, pasang service systemd **user** (tanpa root):

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/mini-router.service <<'EOF'
[Unit]
Description=mini-router LLM proxy
After=network-online.target

[Service]
WorkingDirectory=/home/USER/mini-router
ExecStart=/usr/bin/python3 /home/USER/mini-router/mini_router.py
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now mini-router.service
sudo loginctl enable-linger USER      # tetap hidup setelah SSH putus
```

Ganti `USER` dan path-nya. `enable-linger` biasanya butuh sudo; kalau diblokir gate,
minta izin pemilik mesin.

## 4. Verifikasi — harus dibuktikan, bukan diasumsikan

```bash
systemctl --user is-active mini-router.service       # -> active
curl -s http://127.0.0.1:20130/router/health         # -> ok
curl -s http://127.0.0.1:20130/v1/models | python3 -c "import sys,json;print([m['id'] for m in json.load(sys.stdin)['data']])"
```

Smoke test chat (ganti `ALIAS` dengan alias yang ada di `model_routes`):

```bash
curl -s http://127.0.0.1:20130/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"ALIAS","messages":[{"role":"user","content":"Balas satu kata: siap"}],"max_tokens":8}'
# harapan: HTTP 200 + {"object":"chat.completion", ...}
```

Bukti aturan per model bekerja — pakai alias yang punya `rules/<alias>.chat.md`:

```bash
tail -n 1 ~/mini-router/proxy-log.jsonl | python3 -c "import sys,json;d=json.load(sys.stdin);print({k:d.get(k) for k in ('diminta','provider','status','disuntik','alasan')})"
# harapan: disuntik True, alasan disuntik_chat
```

`disuntik: false` dengan `alasan: tanpa_aturan` itu benar untuk alias yang tidak punya
berkas aturan — bukan bug.

## 5. Kalau ada beberapa mesin

- **Satu router per mesin yang butuh model.** Memakai router mesin lain lewat tailnet
  menambah satu kali pulang-pergi jaringan per request (terukur +350-500 ms untuk jarak
  Jakarta↔Eropa) dan membuat mesin ini bergantung pada mesin sana.
- Kalau memang perlu lintas mesin: bind ke IP tailnet mesin itu (`"bind": "100.x.y.z"`)
  atau `tailscale serve --bg --tcp 20130 tcp://127.0.0.1:20130`. Jangan `0.0.0.0` di VPS.
- Beberapa instance dengan config berbeda boleh jalan di mesin berbeda: state, log, dan
  usage ikut folder kerja masing-masing.

## 6. Operasional

| Kebutuhan | Perintah |
|---|---|
| status | `systemctl --user status mini-router` |
| restart | `systemctl --user restart mini-router` |
| log request terakhir | `tail -n 20 ~/mini-router/proxy-log.jsonl` |
| pemakaian token | `curl -s 'http://127.0.0.1:20130/api/usage?range=7d'` |
| UI | buka `http://127.0.0.1:20130/ui` |

Jangan restart saat ada request berjalan — restart memutus koneksi streaming yang aktif.
Cek dulu log hening beberapa menit.

## 7. Troubleshooting

| Gejala | Sebab umum | Solusi |
|---|---|---|
| `[Errno 98] Address already in use` | port 20130 dipakai | ganti `port`, atau matikan proses lama (`ss -ltnp \| grep 20130`) |
| health ok tapi chat 502 | key salah / provider down | cek `status` dan `galat` di `proxy-log.jsonl`, perbaiki `api_key`/`base_url` |
| chat 404 `model tidak dikenal` | alias tidak ada di `model_routes` | tambah route lewat UI atau `POST /api/model-routes` |
| chat 404 `model ambigu` | nama model sama ada di lebih dari satu provider | panggil dengan `prefix/nama-model` (lihat `GET /v1/models`) |
| `disuntik: false, alasan: tanpa_aturan` | tidak ada `rules/<alias>.chat.md` | buat berkasnya; nama harus persis sama dengan alias |
| `ModuleNotFoundError` | ada dependensi pip? | tidak seharusnya — router stdlib murni |
| service mati setelah SSH putus | `linger` belum aktif | `sudo loginctl enable-linger USER` |
| `GET /models` (tanpa `/v1`) balas 404 | memang begitu | pakai `/v1/models`; path GET lain dijawab 404 lokal, tidak di-forward ke upstream |
| `config.json` hilang | belum dicopy | `cp config.example.json config.json`, isi key |

## 8. Aturan yang tidak boleh dilanggar

- **Jangan pernah commit `config.json`** dan jangan cetak `api_key` ke log, output, atau
  chat. `config.json`, `config.json.bak-*`, `*.log`, `router-state.json`,
  `usage-log.jsonl` sudah ada di `.gitignore`.
- Jangan bind `0.0.0.0` di mesin ber-IP publik.
- Jangan mengubah isi `rules/` hanya untuk menyesuaikan selera mesin baru — isi aturan itu
  keputusan pemilik repo.
