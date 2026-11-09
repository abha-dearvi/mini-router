# mini-router

Router LLM ringan dan mandiri, OpenAI-compatible — menerima `/v1/chat/completions` dan meneruskan ke beberapa provider upstream. Dibangun dari pembelajaran vansproxy (mencatat model yang diminta vs yang menjawab) + round-robin per provider + fallback antar API/provider.

## Kenapa ada

- **Live Hot-Reload**: penambahan, pengubahan, atau penghapusan provider dan kunci API langsung aktif seketika (realtime) tanpa perlu restart server atau service.
- **Round-robin per provider**: satu provider bisa punya banyak API key (mis. Agnes 4 API). Request dirotasi merata antar key untuk menghindari 429.
- **Fallback**: kalau API balas 429/5xx/timeout, otomatis coba API lain di provider yang sama, lalu provider lain.
- **Fungsi vansproxy**: setiap request dicatat ke log (`model diminta` vs `model yang benar-benar menjawab`), plus opsional menyuntik aturan sistem ke model yang dianggap lemah.
- **UI manajemen**: tambah/ubah/hapus provider, lihat log & state, dari HP lewat Tailscale.

## Arsitektur

```
app lain (Hermes, Pi, OpenCode, DeepSeek, MEPI, Chatbox, ...)
      │  base_url = http://127.0.0.1:20130/v1 (atau IP tailnet)
      ▼
┌─────────────┐   forward   ┌─────────────┐
│  mini-router │ ─────────► │   upstream   │  (Agnes, Kenari, Vansrouter, ...)
│  (20130)     │   round-    │  provider    │
└─────────────┘   robin +    └─────────────┘
                  fallback
```

- Server: Python stdlib (`http.server`), tanpa dependensi eksternal.
- Config: `config.json` (providers, apis, timeout, retry_on, aturan suntik).
- State round-robin: `router-state.json`.
- Log: `proxy-log.jsonl`.

## Mulai cepat

```bash
mkdir -p ~/mini-router && cd ~/mini-router
# salin mini_router.py + config.json + systemd service dari folder ini

# jalankan manual
python3 mini_router.py
# atau via systemd user
systemctl --user daemon-reload
systemctl --user enable --now mini-router.service
```

## Config `config.json`

```json
{
  "port": 20130,
  "bind": "127.0.0.1",
  "providers": [
    {
      "name": "agnes",
      "apis": [
        { "base_url": "https://.../v1", "api_key": "KEY1", "auth_type": "bearer" },
        { "base_url": "https://.../v1", "api_key": "KEY2", "auth_type": "bearer" }
      ],
      "timeout_s": 60,
      "retry_on": [429, 500, 502, 503, 504]
    }
  ],
  "inject_rules": true,
  "rules_source": "~/.hermes/skills/prompt-adapter/SKILL.md",
  "weak_models": ["mercury-3", "agnes-3.0-flash"]
}
```

- `providers[].apis[]` — daftar API key untuk provider yang sama; dirotasi round-robin.
- `retry_on` — HTTP status yang memicu fallback (default 429/5xx).
- `inject_rules` + `weak_models` — suntik aturan sistem ke model lemah (fungsi vansproxy).

## Endpoint

| Endpoint | Fungsi |
|----------|--------|
| `POST /v1/chat/completions` | proxy ke upstream (streaming & non-streaming) |
| `GET /v1/models` | daftar model (di-resolve ke upstream) |
| `GET /router/health` | health check |
| `GET /ui` | halaman manajemen provider/log/state |
| `GET /api/providers` | daftar provider |
| `POST /api/providers` | tambah/ubah provider |
| `DELETE /api/providers/<nama>` | hapus provider |
| `GET /api/logs` | log terakhir |
| `GET /api/state` | state round-robin |
| `GET /api/health` | status router |

## Pakai dari app lain

Daftarkan mini-router sebagai provider OpenAI-compatible:

```bash
# contoh Hermes
hermes config set custom_providers.mini_router.base_url 'http://127.0.0.1:20130/v1'
hermes config set custom_providers.mini_router.api_key 'x'
hermes config set custom_providers.mini_router.models.auto {}
```

Untuk app lain (Pi, OpenCode, MEPI, Chatbox, dll): arahkan base_url ke `http://127.0.0.1:20130/v1` (atau IP tailnet), tanpa API key (local only).

## Akses dari HP via Tailscale

```bash
tailscale serve --bg --tcp 20130 tcp://127.0.0.1:20130
# lalu buka http://<host>.ts.net:20130 dari HP
```

## Keamanan

- App bind `127.0.0.1` + Tailscale (tailnet only) — jangan expose ke internet publik tanpa auth.
- API key tersimpan plaintext di `config.json`; di UI dipersembunyikan (`maskKey`).
- UI tidak punya login (local only) — batasi akses jaringan.

## Lisensi

MIT
