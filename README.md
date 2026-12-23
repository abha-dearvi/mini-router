# mini-router

Router LLM ringan dan mandiri, OpenAI-compatible: menerima `/v1/chat/completions`,
meneruskan ke beberapa provider upstream, dan mencatat apa yang diminta vs apa yang
benar-benar menjawab. Python stdlib murni, tanpa dependensi.

## Kenapa ada

- **Live hot-reload** — tambah/ubah/hapus provider atau route langsung berlaku, tanpa
  restart service.
- **Round-robin per provider** — satu provider boleh punya banyak API key; request
  dirotasi, jadi 429 dari satu key tidak menghentikan layanan.
- **Fallback** — API key gagal (status di `retry_on`) → coba key lain di provider yang
  sama → provider lain yang punya route model itu.
- **Prefix provider** — setiap provider punya `prefix` wajib; id model di `/v1/models`
  berformat `prefix/nama-model` (mis. `agn/agnes-3.0-flash`), jadi model bernama sama dari
  dua provider bisa hidup berdampingan dan providernya dipilih eksplisit.
- **Aturan per model** — `rules/<upstream_model>.chat.md` (tanpa tools) dan
  `rules/<upstream_model>.tools.md` (bertools) disuntikkan ke pesan `system` untuk model
  yang punya berkasnya. Tidak ada berkas = tidak disuntik, dan alasannya dicatat di log.
- **Planner opsional** — satu alias (default `auto`) bisa dijalankan dua tahap: model
  planner menyusun rencana, model worker mengerjakan. Gagal di mana pun → jatuh ke
  jalur biasa, bukan error ke client.
- **Catatan pemakaian** — `proxy-log.jsonl` (per request) dan `usage-log.jsonl`
  (token in/out/cache per model), plus agregat `today` / `24h` / `7d` / `30d`.
- **UI manajemen** — tambah provider, impor model, atur route, lihat log & pemakaian,
  bisa dibuka dari HP lewat tailnet.
- **Sinkron ke Hermes** — `hermes_model_sync.py` menambahkan model baru ke snapshot
  `providers.mini_router` di `~/.hermes/config.yaml` (add-only, tidak menghapus).

## Arsitektur

```
app lain (Hermes, Pi, OpenCode, MEPI, Chatbox, ...)
      │  base_url = http://127.0.0.1:20130/v1   (atau IP tailnet)
      ▼
┌──────────────┐  round-robin  ┌──────────────┐
│ mini-router  │ ────────────► │  provider    │  (Agnes, Kenari, Subq, ...)
│   :20130     │  + fallback   │  upstream    │
└──────────────┘               └──────────────┘
```

Berkas yang dibuat router di folder kerjanya:

| Berkas | Isi |
|---|---|
| `config.json` | provider, API key, model_routes, pengaturan suntik aturan & planner. **Berisi key asli, jangan di-commit.** |
| `router-state.json` | pointer round-robin per provider. |
| `proxy-log.jsonl` | satu baris per request: model diminta, upstream, status, alasan suntik. |
| `usage-log.jsonl` | token in/out/cache per request, sumber `/api/usage`. |

## Pasang

Panduan lengkap dari nol: **[DEPLOY.md](DEPLOY.md)**. Versi pendeknya:

```bash
git clone https://github.com/abha-dearvi/mini-router.git ~/mini-router
cd ~/mini-router
cp config.example.json config.json && chmod 600 config.json
# isi providers[].apis[].api_key dengan key asli, lalu jalankan:
python3 mini_router.py      # foreground, untuk uji cepat
curl -s http://127.0.0.1:20130/router/health    # -> ok
```

Untuk pemakaian sehari-hari pakai service systemd (unit-nya ada di DEPLOY.md §3,
sengaja tidak disalin ke sini supaya tidak ada dua versi yang berbeda).

## Config `config.json`

```json
{
  "port": 20130,
  "bind": "127.0.0.1",
  "inject_rules": true,
  "rule_marker": "[[ADAPTER]]",
  "providers": [
    {
      "name": "kenari",
      "prefix": "ken",
      "apis": [
        { "base_url": "https://kenari.id/v1", "api_key": "KEY1", "auth_type": "bearer" },
        { "base_url": "https://kenari.id/v1", "api_key": "KEY2", "auth_type": "bearer" }
      ],
      "timeout_s": 60,
      "retry_on": [429, 500, 502, 503, 504]
    }
  ],
  "model_routes": {
    "ken/glm-5-4": { "provider": "kenari", "upstream_model": "glm-5-4", "label": "glm-5-4", "context_length": 131072 },
    "ken/deepseek-v4-1-flash": { "provider": "kenari", "upstream_model": "deepseek-v4-1-flash", "label": "deepseek-v4-1-flash" }
  },
  "planner": { "enabled": true, "alias": "auto", "planner": "ken/glm-5-4", "worker": "ken/deepseek-v4-1-flash", "max_calls": 2 }
}
```

| Kunci | Arti |
|---|---|
| `bind` / `port` | Alamat dengar. `127.0.0.1` = lokal saja. `0.0.0.0` = terbuka — **router ini tidak punya autentikasi**, hanya aman di belakang firewall/tailnet. |
| `providers[].prefix` | **Wajib.** Prefix id model di `/v1/models` dan kunci `model_routes` (`prefix/nama-model`). Huruf kecil, angka, `-`, `_`; unik antar provider; maks 32. Entri lama tanpa prefix diisi otomatis 3-4 huruf dari nama provider saat start. |
| `providers[].apis[]` | Daftar key untuk provider yang sama, dirotasi round-robin. `auth_type`: `bearer` (Authorization: Bearer) atau `apikey` (X-API-Key). |
| `providers[].timeout_s` | Timeout per request ke upstream (default 60). |
| `providers[].retry_on` | Status yang memicu fallback (default 429 + 5xx). |
| `model_routes` | alias berformat `prefix/nama-model` → `{provider, upstream_model, label?, context_length?}`. Hanya alias di sini yang dilayani; alias tak dikenal dijawab 404, tidak di-fan-out ke semua provider. Nama polos tanpa prefix masih diterima kalau hanya cocok ke satu route; kalau ambigu dijawab 404 + daftar kandidat. |
| `inject_rules` | `true` = suntik aturan dari folder `rules/`. |
| `rule_marker` | Penanda blok aturan (default `[[ADAPTER]]`), dipakai untuk anti-dobel. |
| `non_stream_tool_models` | Daftar `upstream_model` yang tool-call streaming-nya rusak (argumen hilang, `finish_reason` kepagian). Untuk model di daftar ini, request bertools + stream diambil non-stream dari upstream lalu diubah router jadi SSE. |
| `planner.enabled` / `alias` | Alias mana yang dijalankan dua tahap. `alias` lain langsung ke provider. |
| `planner.planner` / `worker` | Nama alias model untuk tahap rencana dan tahap kerja. Nilai ini harus ada di `model_routes`. |
| `planner.max_calls` | Batas jumlah panggilan model per request (planner + worker). |

## Aturan per model

```
rules/<upstream_model>.chat.md    # dipakai saat request TANPA tools
rules/<upstream_model>.tools.md   # dipakai saat request DENGAN tools
```

Nama berkas mengikuti `upstream_model` di route (kalau mengandung `/`, yang dipakai segmen
terakhirnya), bukan alias berprefix. Kosong/tidak ada = tidak disuntik. Alasannya tercatat
di `proxy-log.jsonl` pada field `alasan`:

| `alasan` | Arti |
|---|---|
| `disuntik_chat` / `disuntik_tools` | Aturan alias itu disuntikkan. |
| `sudah_ada` | Penanda `[[ADAPTER]]` sudah ada di pesan system → dilewati (anti-dobel). |
| `tanpa_aturan` | `inject_rules` false atau tidak ada berkas aturan untuk alias itu. |

## Endpoint

| Endpoint | Fungsi |
|---|---|
| `POST /v1/chat/completions` | proxy ke upstream (streaming & non-streaming) |
| `GET /v1/models` | daftar model `prefix/nama-model` dari `model_routes` |
| `GET /router/health` | health check (`ok`) |
| `GET /` atau `/ui` | UI manajemen (provider, route, log, pemakaian, diagram) |
| `GET /api/health` | status router (JSON) |
| `GET /api/config` · `POST /api/config` | baca / tulis config (hot-reload) |
| `GET /api/providers` · `POST /api/providers` · `DELETE /api/providers/<nama>` | kelola provider |
| `GET /api/providers/<nama>/import-models` | tarik `/v1/models` upstream untuk dipilih |
| `GET /api/providers/<nama>/check` | cek ketersediaan provider |
| `GET /api/model-routes` · `POST /api/model-routes` · `DELETE /api/model-routes/<alias>` | kelola route |
| `GET /api/model-routes/<alias>/check` | cek model via `POST /chat` (400 = tidak dilangganan, 402/429 = kuota habis). Alias berprefix perlu URL-encode (`%2F`) |
| `GET /api/logs` | 200 baris log terakhir |
| `GET /api/state` | state round-robin |
| `GET /api/usage?range=today\|24h\|7d\|30d` | agregat token |
| `GET /api/usage/recent?limit=N` | N pemakaian terakhir |

Path `GET` lain (probe `/version`, `/props`, `/tags`, `/api/show` dari client
model-discovery) dijawab **404 lokal**, tidak di-forward ke upstream — upstream yang
membalas 404 dulu tercatat sebagai kegagalan key dan membanjiri log.

## Pakai dari app lain

Daftarkan sebagai provider OpenAI-compatible dengan base_url
`http://127.0.0.1:20130/v1` (atau `http://<ip-tailnet>:20130/v1`), model = id dari
`/v1/models` (format `prefix/nama-model`). Tidak ada API key di sisi router; isi apa saja.

```bash
# contoh Hermes
hermes config set providers.mini_router.api 'http://127.0.0.1:20130/v1'
hermes config set providers.mini_router.api_key 'x'
hermes config set providers.mini_router.default_model 'ken/glm-5-4'
```

`hermes_model_sync.py` menjaga daftar model di config Hermes tetap mengikuti router:

```bash
python3 hermes_model_sync.py --once          # sekali jalan (dipakai webhook router)
python3 hermes_model_sync.py --interval 10   # daemon, poll tiap 10 detik
```

## Akses dari HP via Tailscale

```bash
tailscale serve --bg --tcp 20130 tcp://127.0.0.1:20130
# buka http://<host>.ts.net:20130
```

Kalau mesin lain di tailnet perlu memanggil router ini, bind ke IP tailnet
(`"bind": "100.x.y.z"`) atau pakai `tailscale serve` seperti di atas. Jangan bind
`0.0.0.0` di VPS.

## Keamanan

- Router tidak punya autentikasi. Bind `127.0.0.1` atau IP tailnet, jangan ke internet.
- `config.json` berisi API key plaintext: mode `600`, ada di `.gitignore`, jangan
  pernah di-commit. UI menyamarkan key saat menampilkan.
- `config.json.bak-*` juga berisi key asli — sudah di-ignore.

## Lisensi

MIT
