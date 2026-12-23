#!/usr/bin/env python3
"""mini-router — router mandiri di depan beberapa provider LLM.

Fitur:
  - Endpoint OpenAI-compatible: POST /v1/chat/completions, GET /v1/models
  - Model routes: alias -> {provider, upstream_model}
  - Import models: tarik /v1/models dari upstream, pilih mana yang mau diekspos
  - Round-robin multi-key per provider (tanpa fallback antar provider)
  - Wasit: jawaban yang cuma janji tanpa tool-call diminta ulang sekali
  - /v1/models expose alias yang terdaftar
  - Optional: suntik aturan per model (folder rules/)
"""

import http.client
import json
import pathlib
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote, parse_qs

CONFIG_PATH = pathlib.Path(__file__).resolve().parent / "config.json"
LOG_PATH    = pathlib.Path(__file__).resolve().parent / "proxy-log.jsonl"
STATE_PATH  = pathlib.Path(__file__).resolve().parent / "router-state.json"
USAGE_PATH  = pathlib.Path(__file__).resolve().parent / "usage-log.jsonl"
_USAGE_LOCK = threading.Lock()

MODEL_RE = re.compile(rb'"model"\s*:\s*"([^"]+)"')

# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def muat_config():
    with open(CONFIG_PATH) as f:
        return json.load(f)

def simpan_config(config):
    CONFIG_PATH.write_text(json.dumps(config, indent=2, ensure_ascii=False))

# ---------------------------------------------------------------------------
# Prefix provider: setiap model di /v1/models bernama "prefix/nama-model"
# ---------------------------------------------------------------------------

PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _kandidat_prefix(nama):
    """Kandidat prefix 3-4 huruf dari nama provider, urut dari yang paling alami."""
    dasar = re.sub(r"[^a-z0-9]", "", str(nama or "").lower()) or "prov"
    kandidat = []
    for n in (3, 4):
        k = dasar[:n]
        if k and k not in kandidat:
            kandidat.append(k)
    akar = dasar[:3] if len(dasar) >= 3 else dasar
    for i in range(1, 1000):
        k = f"{akar}{i}"
        if len(k) <= 4 and k not in kandidat:
            kandidat.append(k)
    return kandidat


def validasi_prefix(prefix):
    p = str(prefix or "").strip().lower()
    if not p:
        raise ValueError("prefix wajib diisi")
    if not PREFIX_RE.match(p):
        raise ValueError("prefix hanya boleh huruf kecil, angka, '-' atau '_' (maks 32, tanpa '/' atau spasi)")
    return p


def prefix_dari(prov):
    """Prefix provider; kalau entri lama belum punya prefix, turunkan dari nama."""
    if not isinstance(prov, dict):
        return ""
    p = str(prov.get("prefix") or "").strip().lower()
    if p:
        return p
    k = _kandidat_prefix(prov.get("name", ""))
    return k[0] if k else "prov"


def pastikan_prefix(config):
    """Lengkapi prefix provider yang belum punya + beri prefix pada kunci model_routes.

    Idempoten: return True hanya kalau ada yang diubah.
    """
    berubah = False
    providers = config.get("providers", [])
    terpakai = set()
    # 1. prefix yang sudah diisi: normalisasi + buang duplikat
    for p in providers:
        pfx = str(p.get("prefix") or "").strip().lower()
        if not pfx:
            continue
        try:
            pfx = validasi_prefix(pfx)
        except ValueError:
            pfx = ""
        if not pfx or pfx in terpakai:
            if p.get("prefix") is not None:
                p.pop("prefix", None)
                berubah = True
            continue
        if p.get("prefix") != pfx:
            p["prefix"] = pfx
            berubah = True
        terpakai.add(pfx)
    # 2. provider tanpa prefix: generate 3-4 huruf dari nama, unik
    for p in providers:
        if p.get("prefix"):
            continue
        for k in _kandidat_prefix(p.get("name", "")):
            if k not in terpakai:
                p["prefix"] = k
                terpakai.add(k)
                berubah = True
                break
    # 3. kunci model_routes ikut berprefix (prefix/alias)
    routes = config.get("model_routes")
    if isinstance(routes, dict):
        baru = {}
        for alias, r in routes.items():
            prov = cari_provider(config, (r or {}).get("provider"))
            pfx = prefix_dari(prov)
            target = alias
            if pfx and not alias.startswith(pfx + "/"):
                target = f"{pfx}/{alias}"
            if target in baru:
                print(f"PERINGATAN: alias '{alias}' bentrok dengan '{target}', dibiarkan nama lama",
                      file=sys.stderr)
                target = alias
                if target in baru:
                    target = f"{alias}__{len(baru)}"
            if target != alias:
                berubah = True
            baru[target] = r
        config["model_routes"] = baru
    return berubah

# ---------------------------------------------------------------------------
# Provider helpers
# ---------------------------------------------------------------------------

def _ganti_prefix_route(config, nama_provider, prefix_lama, prefix_baru):
    """Sesudah prefix provider berubah: ganti prefix di kunci model_routes provider itu."""
    routes = config.get("model_routes") or {}
    baru = {}
    ganti = {}
    for alias, r in routes.items():
        if (r or {}).get("provider") != nama_provider:
            baru[alias] = r
            continue
        if prefix_baru and alias.startswith(prefix_baru + "/"):
            target = alias
        else:
            sisa = alias
            if prefix_lama and alias.startswith(prefix_lama + "/"):
                sisa = alias[len(prefix_lama) + 1:]
            elif "/" in alias and not (prefix_lama and alias.startswith(prefix_lama + "/")):
                # alias sudah membawa prefix lain/segmen lain: biarkan utuh, tambal prefix baru
                sisa = alias
            target = f"{prefix_baru}/{sisa}" if prefix_baru else sisa
        if target in baru and target != alias:
            raise ValueError(f"alias '{target}' sudah dipakai route lain; pilih prefix lain")
        baru[target] = r
        if target != alias:
            ganti[alias] = target
    config["model_routes"] = baru
    if ganti:
        pl = config.get("planner")
        if isinstance(pl, dict):
            for k in ("worker", "planner", "alias"):
                if pl.get(k) in ganti:
                    pl[k] = ganti[pl[k]]
    return ganti


def simpan_provider(data):
    config = muat_config()
    nama = str(data.get("name") or "").strip()
    if not nama:
        raise ValueError("name wajib diisi")
    prefix = validasi_prefix(data.get("prefix"))
    providers = config.setdefault("providers", [])
    lama = next((p for p in providers if p.get("name") == nama), None)
    for p in providers:
        if p is lama:
            continue
        if prefix_dari(p) == prefix:
            raise ValueError(f"prefix '{prefix}' sudah dipakai provider '{p.get('name')}'")
    entri = {
        "name":      nama,
        "prefix":    prefix,
        "apis":      data.get("apis", []),
        "timeout_s": int(data.get("timeout_s", 60)),
        "retry_on":  data.get("retry_on", [429, 500, 502, 503, 504]),
    }
    ganti = {}
    if lama is not None:
        prefix_lama = lama.get("prefix") or prefix_dari(lama)
        if prefix_lama != prefix:
            ganti = _ganti_prefix_route(config, nama, prefix_lama, prefix)
        providers[providers.index(lama)] = entri
    else:
        providers.append(entri)
    simpan_config(config)
    if ganti:
        _webhook_hermes_sync()
    return ganti

def hapus_provider(nama):
    config = muat_config()
    sebelum = len(config.get("providers", []))
    config["providers"] = [p for p in config.get("providers", []) if p.get("name") != nama]
    # hapus juga model_routes yang menggunakan provider ini
    config["model_routes"] = {
        alias: r for alias, r in config.get("model_routes", {}).items()
        if r.get("provider") != nama
    }
    if len(config["providers"]) == sebelum:
        return False
    simpan_config(config)
    return True

def cari_provider(config, nama):
    for p in config.get("providers", []):
        if p.get("name") == nama:
            return p
    return None

# ---------------------------------------------------------------------------
# Model routes helpers
# alias -> {"provider": "...", "upstream_model": "...", "label": "...",
#           "context_length": int? (optional, exposed via /v1/models)}
# ---------------------------------------------------------------------------

def _webhook_hermes_sync():
    """Picu sync snapshot model ke config Hermes di latar belakang (fire-and-forget).

    Gagal sync TIDAK boleh menggagalkan simpan route: semua error ditelan.
    """
    try:
        skrip = pathlib.Path(__file__).resolve().parent / "hermes_model_sync.py"
        if not skrip.exists():
            return
        subprocess.Popen(
            [sys.executable, str(skrip), "--once"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass

def normalisasi_alias(config, alias, prov):
    """Alias route selalu berformat 'prefix/nama-model' sesuai prefix provider-nya."""
    alias = str(alias or "").strip()
    if not alias:
        raise ValueError("alias wajib diisi")
    pfx = prefix_dari(prov)
    if not pfx:
        raise ValueError("provider belum punya prefix")
    if alias.startswith(pfx + "/"):
        return alias
    for p in config.get("providers", []):
        lp = prefix_dari(p)
        if lp and lp != pfx and alias.startswith(lp + "/"):
            raise ValueError(
                f"alias '{alias}' memakai prefix '{lp}' milik provider '{p.get('name')}'; "
                f"provider ini berprefix '{pfx}'")
    return f"{pfx}/{alias}"


def resolve_route(config, nama):
    """Cari route dari nama yang diminta client.

    Return (kunci_alias, route_info, daftar_ambigu).
    Exact match dulu ('prefix/nama-model'); kalau tidak ada dan nama tanpa prefix,
    boleh cocok ke SATU route yang akhiran namanya sama (kompatibilitas nama lama).
    """
    routes = config.get("model_routes", {}) or {}
    if not nama:
        return None, None, []
    if nama in routes:
        return nama, routes[nama], []
    if "/" not in nama:
        cocok = [k for k in routes if k.rsplit("/", 1)[-1] == nama]
        if len(cocok) == 1:
            return cocok[0], routes[cocok[0]], []
        if len(cocok) > 1:
            return None, None, sorted(cocok)
    else:
        pfx, sisa = nama.split("/", 1)
        for k, r in routes.items():
            if "/" not in k and k == sisa:
                prov = cari_provider(config, (r or {}).get("provider"))
                if prefix_dari(prov) == pfx:
                    return k, r, []
    return None, None, []


def simpan_route(alias, provider_name, upstream_model, label="", context_length=None):
    config = muat_config()
    prov = cari_provider(config, provider_name)
    if not prov:
        raise ValueError(f"provider '{provider_name}' tidak ditemukan")
    alias = normalisasi_alias(config, alias, prov)
    # Merge semantics: mulai dari entri yang sudah ada, lalu override field
    # yang benar-benar diberikan. Supaya re-import / re-save TIDAK menghapus
    # context_length (atau label) yang sudah di-set sebelumnya.
    routes = config.setdefault("model_routes", {})
    entri = dict(routes.get(alias, {}))
    entri["provider"]       = provider_name
    entri["upstream_model"] = upstream_model
    if label:
        entri["label"] = label
    elif "label" not in entri:
        entri["label"] = upstream_model
    if context_length:
        entri["context_length"] = int(context_length)
    routes[alias] = entri
    simpan_config(config)
    _webhook_hermes_sync()

def hapus_route(alias):
    config = muat_config()
    if alias not in config.get("model_routes", {}):
        return False
    del config["model_routes"][alias]
    simpan_config(config)
    return True

# ---------------------------------------------------------------------------
# State, log, rules
# ---------------------------------------------------------------------------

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

# ---------------------------------------------------------------------------
# Usage (token) log + agregasi
# ---------------------------------------------------------------------------

def _angka(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return 0

def normalisasi_usage(u):
    """usage upstream -> {input, output, cache_read, cache_write}.

    input = SELURUH token prompt, cache dihitung bagian dari input:
    - OpenAI: prompt_tokens sudah termasuk cached_tokens
    - Anthropic: input_tokens BELUM termasuk cache -> dijumlahkan sendiri
    - DeepSeek: prompt_tokens sudah termasuk cache hit
    """
    if not isinstance(u, dict):
        return None
    det        = u.get("prompt_tokens_details")
    cache_baca = (det or {}).get("cached_tokens") if isinstance(det, dict) else None
    if cache_baca is None:
        cache_baca = u.get("cache_read_input_tokens", u.get("prompt_cache_hit_tokens"))
    cache_tulis = u.get("cache_creation_input_tokens")
    if "prompt_tokens" in u:
        inp = u.get("prompt_tokens")
    elif "input_tokens" in u:
        inp = _angka(u.get("input_tokens")) + _angka(cache_baca) + _angka(cache_tulis)
    else:
        inp = None
    out = u.get("completion_tokens", u.get("output_tokens"))
    if inp is None and out is None and cache_baca is None and cache_tulis is None:
        return None
    return {"input": _angka(inp), "output": _angka(out),
            "cache_read": _angka(cache_baca), "cache_write": _angka(cache_tulis)}

def ekstrak_usage(body):
    """Ambil usage dari body upstream: JSON biasa atau SSE (chunk terakhir yang punya usage)."""
    if not body:
        return None
    teks = body.decode("utf-8", "replace").strip()
    if not teks:
        return None
    if teks.startswith("data:") or "\ndata:" in teks:
        terakhir = None
        for baris in teks.splitlines():
            baris = baris.strip()
            if not baris.startswith("data:"):
                continue
            payload = baris[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                isi = json.loads(payload)
            except Exception:
                continue
            if isinstance(isi, dict) and isinstance(isi.get("usage"), dict):
                terakhir = isi["usage"]
        return normalisasi_usage(terakhir)
    try:
        isi = json.loads(teks)
    except Exception:
        return None
    return normalisasi_usage(isi.get("usage")) if isinstance(isi, dict) else None

def catat_usage(rec):
    baris = json.dumps(rec, ensure_ascii=False)
    with _USAGE_LOCK:
        with USAGE_PATH.open("a") as f:
            f.write(baris + "\n")

RENTANG = {"today": None, "24h": 24 * 3600, "7d": 7 * 86400, "30d": 30 * 86400}
_KOSONG = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
           "total": 0, "permintaan": 0}

def _batas_waktu(jendela, sekarang):
    if jendela == "today":
        lt = time.localtime(sekarang)
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                           0, 0, 0, lt.tm_wday, lt.tm_yday, -1))
    return sekarang - RENTANG[jendela]

def baca_usage(jendela="today", sekarang=None):
    """Agregasi usage-log untuk satu rentang waktu."""
    sekarang = time.time() if sekarang is None else sekarang
    if jendela not in RENTANG:
        jendela = "today"
    batas  = _batas_waktu(jendela, sekarang)
    total  = dict(_KOSONG)
    per    = {}
    try:
        f = USAGE_PATH.open()
    except Exception:
        f = None
    if f:
        with f:
            for baris in f:
                try:
                    rec = json.loads(baris)
                except Exception:
                    continue
                ts = rec.get("ts")
                if not isinstance(ts, (int, float)) or ts < batas:
                    continue
                nama = rec.get("model") or rec.get("upstream_model") or "?"
                hit  = per.setdefault(nama, dict(_KOSONG, upstream=rec.get("upstream_model")))
                for k in ("input", "output", "cache_read", "cache_write"):
                    v = _angka(rec.get(k))
                    hit[k] += v
                    total[k] += v
                hit["total"]  += _angka(rec.get("input")) + _angka(rec.get("output"))
                hit["permintaan"] += 1
                total["total"] += _angka(rec.get("input")) + _angka(rec.get("output"))
                total["permintaan"] += 1
    model = sorted(per.items(), key=lambda kv: kv[1]["total"], reverse=True)
    return {"range": jendela, "sejak": int(batas), "total": total,
            "model": [dict(v, model=k) for k, v in model]}

def baca_usage_terakhir(jumlah=15):
    """N catatan usage terakhir dari ekor file (terbaru dulu).

    Dibaca dari ekor 128 KB: file log sudah ~2 MB dan dipanggil tiap 5 detik
    oleh dashboard, jadi tidak perlu memindai seluruh file.
    """
    try:
        with USAGE_PATH.open("rb") as f:
            f.seek(0, 2)
            ukuran = f.tell()
            f.seek(max(0, ukuran - 131072))
            isi = f.read()
    except Exception:
        return []
    out = []
    for baris in isi.decode("utf-8", "replace").splitlines()[-jumlah:]:
        try:
            rec = json.loads(baris)
        except Exception:
            continue  # baris pertama potong (sebagian kalimat), atau baris rusak
        if not isinstance(rec, dict):
            continue
        out.append({"ts": rec.get("ts"), "model": rec.get("model"),
                    "upstream_model": rec.get("upstream_model"),
                    "provider": rec.get("provider"),
                    "input": _angka(rec.get("input")),
                    "output": _angka(rec.get("output"))})
    out.reverse()  # terbaru di atas
    return out


def muat_aturan(config, model, mode):
    """Aturan khusus satu model: rules/<model>.<chat|tools>.md (nama harus persis).

    Tidak ada file -> tidak ada suntikan.
    """
    if not config.get("inject_rules") or not model:
        return None
    nama = model.split("/")[-1]
    jalur = pathlib.Path(__file__).resolve().parent / "rules" / f"{nama}.{mode}.md"
    if not jalur.is_file():
        return None
    return re.findall(r"^\d+\.\s.*$", jalur.read_text(), re.M) or None

def _teks(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return ""


def sisipkan_aturan(body, aturan, penanda):
    try:
        isi = json.loads(body)
    except Exception:
        return body, False
    pesan = isi.get("messages")
    if not isinstance(pesan, list) or not aturan:
        return body, False
    blok = penanda + "\nPatuhi aturan berikut tanpa kecuali:\n" + "\n".join(aturan)
    # Dedupe hanya pada pesan system; penanda di user/assistant/tool jangan dihitung.
    if any(penanda in _teks(p.get("content")) for p in pesan
           if isinstance(p, dict) and p.get("role") == "system"):
        return body, False
    if pesan and isinstance(pesan[0], dict) and pesan[0].get("role") == "system":
        konten = pesan[0].get("content")
        if isinstance(konten, list):
            pesan[0]["content"] = konten + [{"type": "text", "text": "\n\n" + blok}]
        else:
            pesan[0]["content"] = (konten or "") + "\n\n" + blok
    else:
        pesan.insert(0, {"role": "system", "content": blok})
    isi["messages"] = pesan
    return json.dumps(isi).encode(), True

# ---------------------------------------------------------------------------
# Non-stream upstream -> SSE untuk client
# Dipakai untuk model yang tool-call streaming-nya rusak (argumen hilang dan
# finish_reason datang kepagian). Daftar: config "non_stream_tool_models".
# ---------------------------------------------------------------------------

def jadi_sse(data, minta_usage):
    """Ubah respons chat.completion (JSON) jadi SSE. None kalau tidak bisa."""
    try:
        isi = json.loads(data)
        dasar = {"id": isi.get("id"), "object": "chat.completion.chunk",
                 "created": isi.get("created"), "model": isi.get("model")}
        if not isi["choices"]:
            return None
        chunks = []
        for ch in isi["choices"]:
            idx = ch.get("index", 0)
            delta = {k: v for k, v in ch["message"].items() if v is not None}
            if delta.get("tool_calls"):
                delta["tool_calls"] = [dict(t, index=i) for i, t in enumerate(delta["tool_calls"])]
                # Agnes mengirim content "\n\n" bersama tool-call. Teks tanpa spasi
                # terlihat dibuang dan tool-call ikut tak dijalankan Hermes.
                if isinstance(delta.get("content"), str) and not delta["content"].strip():
                    delta["content"] = "."
            chunks.append(dict(dasar, choices=[{"index": idx, "delta": delta, "finish_reason": None}]))
            chunks.append(dict(dasar, choices=[{"index": idx, "delta": {},
                                                "finish_reason": ch.get("finish_reason")}]))
        if minta_usage and isi.get("usage"):
            chunks.append(dict(dasar, choices=[], usage=isi["usage"]))
        teks = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
        return (teks + "data: [DONE]\n\n").encode()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Wasit: model menjanjikan aksi ("aku akan cek ...") lalu berhenti tanpa tool-call
# ---------------------------------------------------------------------------

_KERJA = (r"(?:cek|periksa|lihat|liat|baca|jalankan|jalanin|kerjakan|kerjain|cari|ukur|audit|"
          r"buat|bikin|tulis|perbaiki|mulai|eksekusi|lanjut(?:kan)?|coba)")
_JANJI_RE = re.compile(
    r"(?<!yang )\b(?:aku|saya|gue|gua)\s+(?:(?:akan|bakal|mau)\s+)?" + _KERJA + r"\b"
    r"|\bakan\s+(?:aku|saya|gue|gua)\s+\w+"
    r"|\b(?:let me|i['’]ll|i will)\b", re.I)
# Tawaran / janji bersyarat memang menunggu user, jangan diulang.
_SYARAT_RE = re.compile(r"\b(?:kalau|kalo|jika|bila|bilang|nanti|if)\b", re.I)
_WASIT_MAKS_HURUF = 600

def cuma_janji(data):
    """True kalau chat.completion berhenti di pengumuman aksi tanpa tool-call."""
    try:
        ch = json.loads(data)["choices"][0]
        pesan = ch["message"]
        if pesan.get("tool_calls") or ch.get("finish_reason") != "stop":
            return False
        teks = _teks(pesan.get("content")).strip()
        if not teks or len(teks) > _WASIT_MAKS_HURUF or "?" in teks[-200:]:
            return False
        kalimat = [k for k in re.split(r"(?<=[.!…])\s+|\n+", teks) if k.strip()][-1]
        return bool(_JANJI_RE.search(kalimat)) and not _SYARAT_RE.search(kalimat)
    except Exception:
        return False


def respons_200_palsu(data):
    """Kalau 200 OK tapi body JSON-nya error tanpa 'choices' -> (status_pura2, pesan); selain itu None."""
    try:
        j = json.loads(data)
    except Exception:
        return None
    if not isinstance(j, dict) or "choices" in j or "error" not in j:
        return None
    err = j.get("error")
    teks = str(err.get("message", err) if isinstance(err, dict) else err)[:400]
    mentah = json.dumps(j, ensure_ascii=False)[:2000]
    kode = 503 if "all_providers_failed" in mentah else 502
    return kode, teks


def jawaban_kosong(data):
    """True kalau 200 OK, berhenti normal (finish_reason=stop), tanpa tool-call, tapi isinya
    kosong atau cuma "." (agnes kadang begini). Truncation (length) dan tool-call TIDAK dihitung."""
    try:
        txt = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else str(data)
        konten, ada_tool, selesai = [], False, False
        if txt.lstrip().startswith("data:"):
            for baris in txt.splitlines():
                if not baris.startswith("data:"):
                    continue
                isi = baris[5:].strip()
                if not isi or isi == "[DONE]":
                    continue
                j = json.loads(isi)
                for ch in j.get("choices") or []:
                    d = ch.get("delta") or ch.get("message") or {}
                    if d.get("tool_calls") or d.get("function_call"):
                        ada_tool = True
                    c = d.get("content")
                    if isinstance(c, str):
                        konten.append(c)
                    if ch.get("finish_reason") == "stop":
                        selesai = True
        else:
            j = json.loads(txt)
            ch = (j.get("choices") or [None])[0]
            if not ch:
                return False
            m = ch.get("message") or {}
            ada_tool = bool(m.get("tool_calls") or m.get("function_call"))
            konten = [_teks(m.get("content"))]
            selesai = ch.get("finish_reason") == "stop"
        return (not ada_tool) and selesai and "".join(konten).strip() in ("", ".")
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Upstream fetch: import models dari provider
# ---------------------------------------------------------------------------

def cek_koneksi_provider(prov, path_test=None):
    """Tes koneksi ke setiap endpoint API di provider.
    Return list of status per endpoint: {index, base_url, status, latency_ms, error, detail}
    """
    apis = prov.get("apis", [])
    results = []
    timeout = min(prov.get("timeout_s", 10), 10) # cepat untuk probe
    for idx, api in enumerate(apis):
        parsed = urlparse(api["base_url"])
        use_ssl = parsed.scheme == "https"
        host = parsed.hostname
        port = parsed.port or (443 if use_ssl else 80)
        base_path = parsed.path.rstrip("/")
        
        target_path = path_test
        if not target_path:
            target_path = base_path + ("/models" if not base_path.endswith("/v1") else "/models")

        headers = {}
        if api.get("api_key"):
            auth = api.get("auth_type", "bearer")
            if auth == "bearer":
                headers["Authorization"] = f"Bearer {api['api_key']}"
            elif auth == "apikey":
                headers["X-API-Key"] = api["api_key"]

        t0 = time.time()
        status = None
        err_msg = None
        detail = ""
        try:
            conn = (http.client.HTTPSConnection(host, port, timeout=timeout)
                    if use_ssl else
                    http.client.HTTPConnection(host, port, timeout=timeout))
            conn.request("GET", target_path, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            body_resp = resp.read()[:500]
            conn.close()
            latency = int((time.time() - t0) * 1000)
            if status >= 400:
                try:
                    err_json = json.loads(body_resp)
                    detail = err_json.get("error", {}).get("message") or str(err_json.get("error") or "")
                except Exception:
                    detail = body_resp.decode(errors="ignore")[:80]
            results.append({
                "index": idx,
                "base_url": api.get("base_url"),
                "status": status,
                "latency_ms": latency,
                "ok": 200 <= status < 400,
                "detail": detail
            })
        except Exception as e:
            latency = int((time.time() - t0) * 1000)
            results.append({
                "index": idx,
                "base_url": api.get("base_url"),
                "status": 0,
                "latency_ms": latency,
                "ok": False,
                "error": str(e)
            })
    return results

def sanitasi_provider(prov_target, body_parsed):
    """Koreksi param yang ditolak upstream tertentu. Return True bila body diubah.

    Subq (api.subq.ai): temperature WAJIB 1, dan thinking tidak boleh dimatikan
    (reasoning_effort "none" ditolak). Nilai effort lain (minimal/low/high) diterima.
    """
    if not prov_target or not isinstance(body_parsed, dict):
        return False
    if str(prov_target.get("name", "")).lower() != "subq":
        return False
    ubah = False
    if body_parsed.get("temperature") != 1:
        body_parsed["temperature"] = 1
        ubah = True
    if str(body_parsed.get("reasoning_effort", "")).lower() == "none":
        body_parsed.pop("reasoning_effort", None)
        ubah = True
    return ubah

def cek_model_via_chat(prov, upstream_model):
    """Probe ketersediaan MODEL (bukan cuma endpoint) lewat POST /chat.

    GET /models cuma membuktikan key-nya hidup; POST /chat membuktikan
    model-nya benar-benar bisa dipakai sekarang: langganan mencakup model
    (kalau tidak -> 400/404) dan kuota belum habis (kalau habis -> 402/429).
    Proba tiap api, berhenti di 2xx pertama (hemat token). Bentuk hasil per
    api sama dengan cek_koneksi_provider sehingga badge UI tetap jalan.
    """
    apis    = prov.get("apis", [])
    timeout = min(prov.get("timeout_s", 30), 30)
    body    = json.dumps({
        "model": upstream_model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
    }).encode()
    results = []
    for idx, api in enumerate(apis):
        parsed    = urlparse(api["base_url"])
        use_ssl   = parsed.scheme == "https"
        host      = parsed.hostname
        port      = parsed.port or (443 if use_ssl else 80)
        base_path = parsed.path.rstrip("/")
        target    = base_path + "/chat/completions"
        headers   = {"Content-Type": "application/json"}
        if api.get("api_key"):
            auth = api.get("auth_type", "bearer")
            if auth == "bearer":
                headers["Authorization"] = f"Bearer {api['api_key']}"
            elif auth == "apikey":
                headers["X-API-Key"] = api["api_key"]
        status = 0
        ok     = False
        detail = ""
        err    = None
        t0     = time.time()
        try:
            conn = (http.client.HTTPSConnection(host, port, timeout=timeout)
                    if use_ssl else
                    http.client.HTTPConnection(host, port, timeout=timeout))
            conn.request("POST", target, body=body, headers=headers)
            resp = conn.getresponse()
            raw  = resp.read()
            conn.close()
            status = resp.status
            ok = 200 <= status < 300
            if not ok:
                try:
                    ej = json.loads(raw)
                    e  = ej.get("error", ej)
                    detail = (e.get("message") or str(e))[:200] if isinstance(e, dict) else str(e)[:200]
                except Exception:
                    detail = raw.decode("utf-8", "replace")[:200]
        except Exception as ex:
            err = str(ex)[:200]
        latency = int((time.time() - t0) * 1000)
        results.append({
            "index": idx,
            "base_url": api.get("base_url"),
            "status": status,
            "ok": ok,
            "latency_ms": latency,
            "detail": detail,
            "error": err,
        })
        if ok:
            break  # sudah terbukti tersedia; jangan probe key lain (hemat)
    return {
        "model": upstream_model,
        "available": any(r["ok"] for r in results),
        "results": results,
    }

def fetch_upstream_models(provider):
    """Panggil /v1/models ke API pertama provider. Return list of {id, ...}."""
    apis = provider.get("apis", [])
    if not apis:
        return []
    api  = apis[0]
    timeout = provider.get("timeout_s", 30)
    parsed = urlparse(api["base_url"])
    use_ssl = parsed.scheme == "https"
    host = parsed.hostname
    port = parsed.port or (443 if use_ssl else 80)
    base_path = parsed.path.rstrip("/")
    path_up = base_path + ("/models" if not base_path.endswith("/v1") else "/models")
    # base_url berakhir /v1 → path_up = /v1/models (sudah benar)
    # base_url tanpa /v1  → path_up = .../models

    headers = {}
    if api.get("api_key"):
        auth = api.get("auth_type", "bearer")
        if auth == "bearer":
            headers["Authorization"] = f"Bearer {api['api_key']}"
        elif auth == "apikey":
            headers["X-API-Key"] = api["api_key"]

    try:
        conn = (http.client.HTTPSConnection(host, port, timeout=timeout)
                if use_ssl else
                http.client.HTTPConnection(host, port, timeout=timeout))
        conn.request("GET", path_up, headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        return data.get("data", [])
    except Exception:
        return []

# ---------------------------------------------------------------------------
# UI HTML
# ---------------------------------------------------------------------------

UI_HTML = r"""<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<title>mini-router</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
:root{--bg:#f8fafc;--card:#fff;--sub:#f1f5f9;--border:#e2e8f0;--bf:#3b82f6;--tx:#0f172a;--muted:#64748b;--dim:#94a3b8;--pri:#2563eb;--prih:#1d4ed8;--ok-bg:#ecfdf5;--ok-tx:#059669;--ok-bd:#a7f3d0;--warn-bg:#fffbeb;--warn-tx:#d97706;--warn-bd:#fde68a;--err-bg:#fef2f2;--err-tx:#dc2626;--err-bd:#fecaca;--r1:6px;--r2:10px;--r3:14px}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Plus Jakarta Sans',system-ui,sans-serif;background:var(--bg);color:var(--tx);line-height:1.5;min-height:100vh;display:flex;flex-direction:column}
header{background:#0f172a;color:#fff;padding:14px 20px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #1e293b}
.brand{display:flex;align-items:center;gap:10px}
.bi{width:28px;height:28px;background:linear-gradient(135deg,#3b82f6,#1d4ed8);border-radius:8px;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:14px;color:#fff}
.bn{font-size:16px;font-weight:700}
.bb{font-size:11px;color:#94a3b8;background:#1e293b;padding:2px 6px;border-radius:4px;font-family:'JetBrains Mono',monospace}
.sb{display:flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:600;background:#1e293b;color:#94a3b8}
.sb.on{background:rgba(16,185,129,.15);color:#34d399;border:1px solid rgba(16,185,129,.3)}
.sd{width:8px;height:8px;border-radius:50%;background:currentColor}
nav{background:var(--card);border-bottom:1px solid var(--border);display:flex;overflow-x:auto;padding:0 16px;scrollbar-width:none}
nav::-webkit-scrollbar{display:none}
nav a{padding:14px 16px;font-size:14px;font-weight:600;color:var(--muted);text-decoration:none;border-bottom:2px solid transparent;white-space:nowrap;display:flex;align-items:center;gap:6px;transition:all .15s}
nav a:hover{color:var(--tx)}
nav a.active{color:var(--pri);border-bottom-color:var(--pri)}
main{width:100%;max-width:1000px;margin:0 auto;padding:20px 16px 40px;flex:1;min-width:0}
/* Sidebar kiri: menu pindah ke kolom tetap, isi di kanan */
@media(min-width:900px){
  body{display:grid;grid-template-columns:216px minmax(0,1fr);grid-template-rows:auto minmax(0,1fr);grid-template-areas:"hdr hdr" "nav main"}
  header{grid-area:hdr}
  nav{grid-area:nav;flex-direction:column;overflow:visible;padding:14px 10px;gap:2px;border-right:1px solid var(--border);border-bottom:none;align-self:start;position:sticky;top:0}
  nav a{padding:10px 12px;border-radius:var(--r2);border-bottom:none;border-left:3px solid transparent;font-size:13.5px}
  nav a.active{background:#eff6ff;border-left-color:var(--pri)}
  nav a:hover{background:var(--sub)}
  main{grid-area:main;max-width:none;padding:22px 26px 48px}
}
.tc{display:none}.tc.active{display:block}
.card{background:var(--card);border:1px solid var(--border);border-radius:var(--r3);padding:20px;margin-bottom:20px}
.ct{font-size:18px;font-weight:700;letter-spacing:-.01em}
.cs{font-size:13px;color:var(--muted);margin-top:2px}
.fg{display:flex;flex-direction:column;gap:6px}
.fl{font-size:13px;font-weight:600}
.fc{width:100%;padding:10px 12px;font-family:inherit;font-size:14px;background:#fff;border:1px solid var(--border);border-radius:var(--r2);color:var(--tx);transition:border-color .15s,box-shadow .15s}
.fc:focus{outline:none;border-color:var(--bf);box-shadow:0 0 0 3px rgba(59,130,246,.15)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:9px 15px;font-family:inherit;font-size:13px;font-weight:600;border-radius:var(--r2);border:1px solid transparent;cursor:pointer;transition:all .15s;min-height:40px}
.bp{background:var(--pri);color:#fff}.bp:hover{background:var(--prih)}
.bs{background:#fff;color:var(--tx);border-color:var(--border)}.bs:hover{background:var(--sub)}
.bok{background:var(--ok-bg);color:var(--ok-tx);border-color:var(--ok-bd)}.bok:hover{background:#d1fae5}
.bd{background:var(--err-bg);color:var(--err-tx);border-color:var(--err-bd)}.bd:hover{background:#fee2e2}
.bsm{padding:5px 10px;min-height:30px;font-size:12px}
.bico{padding:5px 8px;min-height:30px;font-size:13px;line-height:1}
.bid{padding:4px 8px;font-size:12px;min-height:28px;background:transparent;color:var(--err-tx);border-radius:var(--r1)}.bid:hover{background:var(--err-bg)}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;padding:10px 12px;background:var(--sub);color:var(--muted);font-weight:600;border-bottom:1px solid var(--border);font-size:12px;text-transform:uppercase;letter-spacing:.03em}
td{padding:10px 12px;border-bottom:1px solid var(--border);vertical-align:middle}
tr:last-child td{border-bottom:none}
.tag{padding:2px 7px;border-radius:4px;font-size:11px;font-weight:600;text-transform:uppercase}
.tb{background:#dbeafe;color:#1e40af}.ta{background:#fef3c7;color:#92400e}
.tal{background:#ede9fe;color:#5b21b6;font-family:'JetBrains Mono',monospace;font-size:12px;padding:2px 8px;border-radius:4px}
.mono{font-family:'JetBrains Mono',monospace;font-size:12px;color:var(--pri)}
.cons{background:#090d16;color:#e2e8f0;border-radius:var(--r2);padding:14px;font-family:'JetBrains Mono',monospace;font-size:12px;line-height:1.6;max-height:480px;overflow-y:auto;border:1px solid #1e293b;white-space:pre-wrap;word-break:break-all}
.ov{display:none;position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:100;align-items:center;justify-content:center;padding:16px}
.ov.open{display:flex}
.modal{background:#fff;border-radius:var(--r3);box-shadow:0 20px 40px rgba(0,0,0,.2);width:100%;max-width:680px;max-height:90vh;overflow-y:auto}
.mh{padding:20px 20px 0;display:flex;align-items:center;justify-content:space-between}
.mt{font-size:16px;font-weight:700}
.mb{padding:20px}
.mf{padding:0 20px 20px;display:flex;justify-content:flex-end;gap:8px}
.ml{display:flex;flex-direction:column;gap:6px;max-height:380px;overflow-y:auto}
.mi{display:flex;align-items:center;gap:10px;padding:10px 12px;border:1px solid var(--border);border-radius:var(--r2);cursor:pointer;transition:background .1s}
.mi:hover{background:var(--sub)}
.mi input[type=checkbox]{width:16px;height:16px;cursor:pointer}
.mi-id{font-family:'JetBrains Mono',monospace;font-size:13px;flex:1}
.toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);padding:10px 18px;border-radius:var(--r2);font-size:13px;font-weight:500;color:#fff;box-shadow:0 10px 15px -3px rgba(0,0,0,.2);z-index:999;display:none}
.empty{padding:24px;text-align:center;color:var(--muted);font-size:14px}
.abox{background:var(--sub);border:1px solid var(--border);border-radius:var(--r2);padding:14px;margin-bottom:12px}
.abh{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.abt{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.abf{display:grid;gap:10px}
.stats{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}
.stat{background:var(--sub);border:1px solid var(--border);border-radius:var(--r2);padding:14px}
.stat .k{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.stat .v{font-size:22px;font-weight:700;letter-spacing:-.02em;margin-top:4px;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stat .s{font-size:11px;color:var(--dim);margin-top:2px}
/* Tabel rincian per model: desktop pakai tabel, HP pakai kartu bertumpuk */
#usageModels{overflow-x:auto}
.mobonly{display:none}
.mrow{padding:12px 2px;border-bottom:1px solid var(--border)}
.mrow:last-child{border-bottom:none}
.mhead{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px;flex-wrap:wrap}
.mreq{font-size:11.5px;color:var(--muted)}
.mgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 12px}
.mk{display:block;font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:var(--dim)}
.mv{font-size:13px;font-weight:600;font-variant-numeric:tabular-nums}
@media(max-width:700px){
  .tblonly{display:none}
  .mobonly{display:block}
  .stats{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
  .stat{padding:11px 12px}
  .stat .v{font-size:17px;letter-spacing:-.01em}
  .stat .s{font-size:10.5px;line-height:1.35}
  .tal{white-space:nowrap}
}
@media(max-width:380px){.stat .v{font-size:16px}.stat{padding:10px 11px}}
/* Kartu HP untuk tab Model Routes & Provider (pola sama dengan tab Usage) */
.mcard{background:var(--sub);border:1px solid var(--border);border-radius:var(--r2);padding:12px;margin-bottom:10px;min-width:0;overflow-wrap:anywhere}
.mcard:last-child{margin-bottom:0}
#routesWrap,#providersWrap{overflow-x:auto;min-width:0}
@media(max-width:700px){
  #provForm .fc,#apiList .fc,#apiList input,#apiList select{width:100%;min-width:0;max-width:100%;box-sizing:border-box}
  #apiList .abox{min-width:0}
}
.brainwrap{background:linear-gradient(180deg,#fbfdff,#f4f7fb);border:1px solid var(--border);border-radius:var(--r2);padding:2px 10px;overflow-x:auto}
.brainwrap svg{display:block;width:100%;height:auto}
@media(max-width:899px){.brainwrap svg{min-width:520px}}
.br-link{fill:none;stroke:#cbd5e1;stroke-width:1.2}
.br-link.on{stroke:var(--pri);stroke-width:1.8;stroke-dasharray:7 5;animation:brdash 1s linear infinite}
@keyframes brdash{to{stroke-dashoffset:-12}}
.br-halo{fill:none;stroke:#e6ecf4;stroke-width:1}
.br-node{fill:#fff;stroke:#cbd5e1;stroke-width:1}
.br-node.on{fill:#eff6ff;stroke:var(--pri);stroke-width:1.4}
.br-name{font:600 11px 'Plus Jakarta Sans',system-ui,sans-serif;fill:var(--tx)}
.br-name.on{fill:#1d4ed8}
.br-cnt{font:500 9.5px 'JetBrains Mono',monospace;fill:var(--dim)}
.br-core{fill:#eff6ff;stroke:#bfdbfe;stroke-width:1.4}
.br-core-t{font:700 12px 'Plus Jakarta Sans',system-ui,sans-serif;fill:var(--tx);text-anchor:middle}
.br-core-s{font:500 8.5px 'JetBrains Mono',monospace;fill:var(--muted);text-anchor:middle}
.br-ico{fill:none;stroke:var(--pri);stroke-width:1.6;stroke-linecap:round;stroke-linejoin:round}
.recentwrap{overflow:auto;border:1px solid var(--border);border-radius:var(--r2)}
.recentwrap thead th{position:sticky;top:0;z-index:1}
.row2{display:grid;gap:20px;grid-template-columns:minmax(0,1fr) minmax(0,1fr);align-items:stretch;margin-bottom:20px}
.row2 .card{display:flex;flex-direction:column;margin-bottom:0}
.brainwrap{flex:1;display:flex;align-items:center;justify-content:center}
.recentwrap .tal{white-space:nowrap}
.recentwrap td{padding:7px 10px;font-size:12.5px}
.recentwrap th{padding:8px 10px}
@media(max-width:1099px){.row2{grid-template-columns:minmax(0,1fr);margin-bottom:0}}

@media(min-width:640px){.abf{grid-template-columns:2fr 110px 2fr}}
</style>
</head>
<body>

<header>
  <div class="brand">
    <div class="bi">MR</div>
    <div><div class="bn">mini-router</div></div>
    <span class="bb">:20130</span>
  </div>
  <div class="sb" id="sb"><span class="sd"></span><span id="st">memeriksa...</span></div>
</header>

<nav>
  <a href="#models" onclick="showTab('models')" class="active">Model Routes</a>
  <a href="#providers" onclick="showTab('providers')">Provider</a>
  <a href="#logs" onclick="showTab('logs')">Log</a>
  <a href="#usage" onclick="showTab('usage')">Usage</a>
  <a href="#state" onclick="showTab('state')">State</a>
</nav>

<main>

<section id="models" class="tc active">
  <div class="card">
    <div style="display:flex;align-items:flex-start;justify-content:space-between;margin-bottom:18px;flex-wrap:wrap;gap:10px">
      <div><div class="ct">Model Routes</div><div class="cs">Alias yang dipanggil client (format prefix/nama-model) &rarr; provider + upstream model ID asli</div></div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn bok" onclick="openImport()">Import dari Provider</button>
        <button class="btn bp bsm" onclick="openAddManual()">+ Tambah Manual</button>
      </div>
    </div>
    <div id="routesWrap">memuat...</div>
  </div>
</section>

<section id="providers" class="tc">
  <div class="card">
    <div class="ct" style="margin-bottom:4px">Tambah / Edit Provider</div>
    <div class="cs" style="margin-bottom:16px">Endpoint upstream dan multi-key round-robin. Aktif langsung tanpa restart.</div>
    <div style="display:grid;gap:14px;margin-bottom:14px">
      <div style="display:grid;gap:14px" id="provForm">
        <div class="fg"><label class="fl">Nama Provider</label><input type="text" id="pName" class="fc" placeholder="misal: agnes, vansrouter"></div>
        <div class="fg"><label class="fl">Prefix Model (wajib)</label><input type="text" id="pPrefix" class="fc" placeholder="misal: agn (dipakai di id model: prefix/nama-model)" maxlength="32"></div>
        <div class="fg"><label class="fl">Timeout (detik)</label><input type="number" id="pTimeout" class="fc" value="60" min="5" max="300"></div>
      </div>
    </div>
    <div class="fg" style="margin-bottom:14px">
      <label class="fl">Daftar Kunci / Endpoint API (Round-Robin)</label>
      <div id="apiList"></div>
    </div>
    <div style="display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap">
      <button class="btn bs" onclick="addApiRow()">+ Tambah Kunci API</button>
      <button class="btn bp" onclick="saveProvider()">Simpan Provider</button>
    </div>
  </div>
  <div class="card">
    <div class="ct" style="margin-bottom:16px">Provider Terdaftar</div>
    <div id="providersWrap">memuat...</div>
  </div>
</section>

<section id="logs" class="tc">
  <div class="card">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;flex-wrap:wrap;gap:8px">
      <div><div class="ct">Log Permintaan</div><div class="cs">alias diminta &rarr; upstream model yang benar-benar menjawab</div></div>
      <div style="display:flex;align-items:center;gap:10px">
        <label style="display:flex;align-items:center;gap:6px;font-size:13px;color:var(--muted);cursor:pointer"><input type="checkbox" id="alChk" checked onchange="autoLogs=this.checked"> Auto-refresh</label>
        <button class="btn bs bsm" onclick="loadLogs()">Segarkan</button>
      </div>
    </div>
    <div class="cons" id="logsPre">memuat log...</div>
  </div>
</section>

<section id="usage" class="tc">
  <div class="card">
    <div style="display:flex;align-items:flex-start;justify-content:space-between;margin-bottom:16px;flex-wrap:wrap;gap:10px">
      <div><div class="ct">Penggunaan Token</div><div class="cs">Dari semua model yang dilayani router. Input = seluruh prompt (cache termasuk di dalamnya).</div></div>
      <div id="usageRange" style="display:flex;gap:6px;flex-wrap:wrap">
        <button class="btn bp bsm" data-r="today" onclick="loadUsage('today')">Hari ini</button>
        <button class="btn bs bsm" data-r="24h" onclick="loadUsage('24h')">24 jam</button>
        <button class="btn bs bsm" data-r="7d" onclick="loadUsage('7d')">7 hari</button>
        <button class="btn bs bsm" data-r="30d" onclick="loadUsage('30d')">30 hari</button>
      </div>
    </div>
    <div class="stats" id="usageTotals">memuat...</div>
    <div style="margin-top:18px" id="usageModels">memuat...</div>
  </div>
  <div class="row2">
    <div class="card">
      <div class="ct" style="margin-bottom:4px">AI Brain</div>
      <div class="cs" style="margin-bottom:14px">Router di tengah, provider seimbang di kiri dan kanan. Angka di tiap kotak = jumlah route.</div>
      <div class="brainwrap" id="brainWrap">memuat...</div>
    </div>
    <div class="card">
      <div class="ct">Permintaan Terakhir</div>
      <div class="cs">10 baris terakhir yang kelihatan, sisanya digeser di dalam kotak.</div>
      <div class="recentwrap" id="recentWrap" style="margin-top:14px">memuat...</div>
    </div>
  </div>
</section>

<section id="state" class="tc">
  <div class="card"><div class="ct" style="margin-bottom:12px">State Internal</div><div class="cons" id="statePre">memuat...</div></div>
</section>

</main>

<!-- Modal: Import -->
<div class="ov" id="importModal">
  <div class="modal">
    <div class="mh"><span class="mt">Import Model dari Provider</span><button class="btn bs bsm" onclick="closeM('importModal')">x</button></div>
    <div class="mb">
      <div class="fg" style="margin-bottom:14px">
        <label class="fl">Provider</label>
        <select class="fc" id="impProv" onchange="fetchModels()"><option value="">-- pilih --</option></select>
      </div>
      <div id="impStatus" style="font-size:13px;color:var(--muted);margin-bottom:8px"></div>
      <input type="text" class="fc" id="impSearch" placeholder="Cari model..." oninput="filterModels()" style="display:none;margin-bottom:10px">
      <div class="ml" id="impList"></div>
      <div class="fg" style="margin-top:12px">
        <label class="fl">Context Length (opsional, apply ke semua model terpilih, misal 524288)</label>
        <input type="number" id="impCtx" class="fc" placeholder="kosongkan = auto" min="4096" step="1">
      </div>
    </div>
    <div class="mf">
      <button class="btn bs" onclick="closeM('importModal')">Batal</button>
      <button class="btn bp" onclick="doImport()">Tambahkan Terpilih</button>
    </div>
  </div>
</div>

<!-- Modal: Tambah Manual -->
<div class="ov" id="manualModal">
  <div class="modal">
    <div class="mh"><span class="mt">Tambah Route Manual</span><button class="btn bs bsm" onclick="closeM('manualModal')">x</button></div>
    <div class="mb" style="display:flex;flex-direction:column;gap:12px">
      <div class="fg"><label class="fl">Nama Model (alias, dipanggil client)</label><input type="text" id="mAlias" class="fc" placeholder="misal: deepseek-v4-1-flash"><div class="cs" id="mAliasHint">Prefix provider ditambahkan otomatis.</div></div>
      <div class="fg"><label class="fl">Provider</label><select class="fc" id="mProv"></select></div>
      <div class="fg"><label class="fl">Upstream Model ID (nama asli di provider)</label><input type="text" id="mUpstream" class="fc" placeholder="misal: agn/agnes-3.0-flash"></div>
      <div class="fg"><label class="fl">Label (opsional)</label><input type="text" id="mLabel" class="fc" placeholder="misal: Agnes 3.0 Flash"></div>
      <div class="fg"><label class="fl">Context Length (opsional, misal 524288)</label><input type="number" id="mCtx" class="fc" placeholder="kosongkan = auto" min="4096" step="1"></div>
    </div>
    <div class="mf">
      <button class="btn bs" onclick="closeM('manualModal')">Batal</button>
      <button class="btn bp" onclick="doAddManual()">Simpan</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
let autoLogs=true, modelsCache=[], provPrefix={};
function showTab(id){
  document.querySelectorAll('.tc').forEach(s=>s.classList.remove('active'));
  document.querySelectorAll('nav a').forEach(a=>a.classList.remove('active'));
  document.getElementById(id)?.classList.add('active');
  document.querySelector('nav a[href="#'+id+'"]')?.classList.add('active');
}
function toast(msg,ok=true){const t=document.getElementById('toast');t.textContent=msg;t.style.background=ok?'#0f172a':'#991b1b';t.style.display='block';setTimeout(()=>t.style.display='none',2800);}
async function api(path,opts={}){
  const h={'Content-Type':'application/json',...(opts.headers||{})};
  const r=await fetch(path,{...opts,headers:h});
  const txt=await r.text();let d;try{d=txt?JSON.parse(txt):{};}catch(e){d={_raw:txt};}
  if(!r.ok) throw new Error(d.error||d._raw||'HTTP '+r.status);
  return d;
}
function esc(s){return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function mask(k){if(!k)return '(tanpa key)';if(k.length<=8)return 'xxxxxxxx';return k.slice(0,4)+'xxxx'+k.slice(-4);}

async function loadRoutes(){
  const w=document.getElementById('routesWrap');
  try{
    const d=await api('/api/model-routes');
    const r=d.routes||{},ks=Object.keys(r);
    if(!ks.length){w.innerHTML='<div class="empty">Belum ada model route. Klik "Import dari Provider" untuk mulai.</div>';return;}
    let h='<div class="tblonly"><table><thead><tr><th>Alias</th><th>Provider</th><th>Upstream Model ID</th><th>Label</th><th style="text-align:right">Aksi</th></tr></thead><tbody>';
    for(const a of ks.sort()){const v=r[a];
      const ctx=v.context_length?`<span style="color:var(--dim);font-size:11px">ctx ${v.context_length}</span>`:'';
      h+=`<tr><td><span class="tal">${esc(a)}</span></td><td><b>${esc(v.provider)}</b></td><td><span class="mono">${esc(v.upstream_model)}</span></td><td style="color:var(--muted);font-size:12px">${esc(v.label||'')} ${ctx}</td><td style="text-align:right;white-space:nowrap"><span data-rst="${esc(a)}" style="margin-right:6px"></span><button class="btn bs bico" title="Cek ketersediaan model via POST /chat (400=ga dilangganan, 402/429=kuota habis)" onclick="checkRouteConn('${esc(a)}')">⚡</button> <button class="btn bd bico" title="Hapus route" onclick="delRoute('${esc(a)}')">🗑️</button></td></tr>`;
    }
    h+='</tbody></table></div>';
    h+='<div class="mobonly">';
    for(const a of ks.sort()){const v=r[a];
      const ctx=v.context_length?`<span style="color:var(--dim);font-size:11px">ctx ${v.context_length}</span>`:'';
      h+=`<div class="mcard"><div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px"><span class="tal">${esc(a)}</span><span data-rst="${esc(a)}"></span></div><div style="font-size:12px;margin-bottom:4px"><span style="color:var(--muted)">Provider:</span> <b>${esc(v.provider)}</b></div><div style="font-size:12px;margin-bottom:4px"><span style="color:var(--muted)">Upstream:</span> <span class="mono" style="word-break:break-all">${esc(v.upstream_model)}</span></div><div style="color:var(--muted);font-size:12px;margin-bottom:8px">${esc(v.label||'')} ${ctx}</div><div style="display:flex;gap:8px;flex-wrap:wrap"><button class="btn bs bsm" onclick="checkRouteConn('${esc(a)}')">⚡ Cek</button> <button class="btn bd bsm" onclick="delRoute('${esc(a)}')">🗑️ Hapus</button></div></div>`;
    }
    h+='</div>';
    w.innerHTML=h;
  }catch(e){w.innerHTML=`<div style="color:var(--err-tx);font-size:13px">Gagal: ${esc(e.message)}</div>`;}
}

async function checkRouteConn(alias){
  // badge cek bisa muncul dua kali (tabel desktop + kartu HP), jadi tulis ke semua
  const els=[...document.querySelectorAll('[data-rst]')].filter(e=>e.dataset.rst===alias);
  const tulis=html=>els.forEach(e=>{e.innerHTML=html;});
  tulis('<span style="font-size:11px;color:var(--muted)">cek...</span>');
  try{
    const d=await api('/api/model-routes/'+encodeURIComponent(alias)+'/check');
    const res=d.results||[];
    if(!res.length){tulis('<span class="tag" style="background:#f1f5f9;color:var(--muted)">no ep</span>');return;}
    const badges=res.map(r=>{
      const ok=r.ok;
      const code=r.status||(r.error?'ERR':'?');
      const bg=ok?'var(--ok-bg)':(r.status===429?'var(--warn-bg)':'var(--err-bg)');
      const tx=ok?'var(--ok-tx)':(r.status===429?'var(--warn-tx)':'var(--err-tx)');
      const title=esc((ok?'OK':('HTTP '+code))+(r.latency_ms?` (${r.latency_ms}ms)`:'')+(r.detail?`: ${r.detail}`:'')+(r.error?`: ${r.error}`:''));
      return `<span class="tag" style="background:${bg};color:${tx}" title="${title}">#${r.index+1}: ${code}</span>`;
    }).join(' ');
    tulis(badges);
  }catch(e){
    tulis(`<span class="tag ta" title="${esc(e.message)}">ERR</span>`);
  }
}
async function delRoute(alias){
  if(!confirm('Hapus route "'+alias+'"?'))return;
  try{await api('/api/model-routes/'+encodeURIComponent(alias),{method:'DELETE'});await loadRoutes();toast('Route '+alias+' dihapus');}
  catch(e){toast('Gagal: '+e.message,false);}
}

async function openImport(){
  const sel=document.getElementById('impProv');
  sel.innerHTML='<option value="">-- pilih --</option>';
  const d=await api('/api/providers');
  provPrefix={};
  for(const p of (d.providers||[])){provPrefix[p.name]=p.prefix||'';sel.innerHTML+=`<option value="${esc(p.name)}">${esc(p.name)}${p.prefix?' ('+esc(p.prefix)+')':''}</option>`;}
  document.getElementById('impList').innerHTML='';
  document.getElementById('impStatus').textContent='';
  document.getElementById('impSearch').style.display='none';
  modelsCache=[];
  document.getElementById('importModal').classList.add('open');
}
async function fetchModels(){
  const pname=document.getElementById('impProv').value;
  const st=document.getElementById('impStatus'),li=document.getElementById('impList'),sr=document.getElementById('impSearch');
  if(!pname){li.innerHTML='';return;}
  st.textContent='Mengambil model dari upstream...';li.innerHTML='';sr.style.display='none';
  try{
    const d=await api('/api/providers/'+encodeURIComponent(pname)+'/import-models');
    modelsCache=d.models||[];
    const pref=provPrefix[pname]||'';
    st.textContent=modelsCache.length+' model tersedia'+(pref?' · alias jadi '+pref+'/<model>':'');
    sr.style.display='';sr.value='';
    renderModels(modelsCache);
  }catch(e){st.textContent='Gagal: '+e.message;modelsCache=[];}
}
function renderModels(list){
  const li=document.getElementById('impList');
  if(!list.length){li.innerHTML='<div style="padding:12px;color:var(--muted);font-size:13px">Tidak ada model.</div>';return;}
  li.innerHTML=list.map(m=>`<label class="mi"><input type="checkbox" value="${esc(m.id)}"><span class="mi-id">${esc(m.id)}</span></label>`).join('');
}
function filterModels(){
  const q=document.getElementById('impSearch').value.toLowerCase();
  renderModels(modelsCache.filter(m=>m.id.toLowerCase().includes(q)));
}
async function doImport(){
  const pname=document.getElementById('impProv').value;
  if(!pname){toast('Pilih provider dulu',false);return;}
  const checked=[...document.querySelectorAll('#impList input[type=checkbox]:checked')];
  if(!checked.length){toast('Pilih minimal 1 model',false);return;}
  const ctx=document.getElementById('impCtx').value.trim();
  const pref=provPrefix[pname]||'';
  let ok=0,fail=0;
  for(const cb of checked){
    const um=cb.value;
    const alias=(pref && !um.startsWith(pref+'/'))?pref+'/'+um:um;
    const payload={alias,provider:pname,upstream_model:um,label:um};
    if(ctx) payload.context_length=parseInt(ctx,10);
    try{await api('/api/model-routes',{method:'POST',body:JSON.stringify(payload)});ok++;}
    catch(e){fail++;toast('Gagal: '+e.message,false);}
  }
  closeM('importModal');await loadRoutes();
  toast(`${ok} model ditambahkan${fail?' ('+fail+' gagal)':''}`);
}

async function openAddManual(){
  const sel=document.getElementById('mProv');sel.innerHTML='';
  const d=await api('/api/providers');
  provPrefix={};
  for(const p of (d.providers||[])){provPrefix[p.name]=p.prefix||'';sel.innerHTML+=`<option value="${esc(p.name)}">${esc(p.name)}${p.prefix?' ('+esc(p.prefix)+')':''}</option>`;}
  const el=document.getElementById('mProv');
  const pfx=provPrefix[el.value]||'';
  document.getElementById('mAliasHint').textContent=pfx?`Prefix provider: ${pfx}/`:'Prefix provider ditambahkan otomatis.';
  if(el) el.onchange=()=>{const p=provPrefix[el.value]||'';document.getElementById('mAliasHint').textContent=p?`Prefix provider: ${p}/`:'Prefix provider ditambahkan otomatis.';};
  document.getElementById('mAlias').value='';
  document.getElementById('mUpstream').value='';
  document.getElementById('mLabel').value='';
  document.getElementById('mCtx').value='';
  document.getElementById('manualModal').classList.add('open');
}
async function doAddManual(){
  const aliasInput=document.getElementById('mAlias').value.trim();
  const prov=document.getElementById('mProv').value;
  const up=document.getElementById('mUpstream').value.trim();
  const label=document.getElementById('mLabel').value.trim();
  const ctx=document.getElementById('mCtx').value.trim();
  if(!aliasInput||!prov||!up){toast('Nama model, provider, upstream model wajib diisi',false);return;}
  const pref=provPrefix[prov]||'';
  const alias=(pref && !aliasInput.startsWith(pref+'/'))?pref+'/'+aliasInput:aliasInput;
  const payload={alias,provider:prov,upstream_model:up,label:label||up};
  if(ctx) payload.context_length=parseInt(ctx,10);
  try{await api('/api/model-routes',{method:'POST',body:JSON.stringify(payload)});closeM('manualModal');await loadRoutes();toast('Route '+alias+' ditambahkan');}
  catch(e){toast('Gagal: '+e.message,false);}
}

function closeM(id){document.getElementById(id).classList.remove('open');}
document.querySelectorAll('.ov').forEach(el=>el.addEventListener('click',e=>{if(e.target===el)el.classList.remove('open');}));

function addApiRow(val={}){
  const box=document.getElementById('apiList');
  const n=box.children.length+1;
  const d=document.createElement('div');d.className='abox';
  d.innerHTML=`<div class="abh"><span class="abt">Endpoint #${n}</span><button type="button" class="btn bid" title="Hapus endpoint" onclick="this.closest('.abox').remove()">🗑️ Hapus</button></div><div class="abf"><input type="text" class="fc" placeholder="Base URL" value="${esc(val.base_url||'')}"><select class="fc"><option value="bearer" ${val.auth_type==='bearer'?'selected':''}>Bearer</option><option value="apikey" ${val.auth_type==='apikey'?'selected':''}>X-API-Key</option></select><input type="password" class="fc" placeholder="API Key" value="${esc(val.api_key||'')}"></div>`;
  box.appendChild(d);
}
function getApiRows(){
  return [...document.querySelectorAll('#apiList .abox')].map(el=>{
    const inp=el.querySelectorAll('input,select');
    const base_url=inp[0].value.trim(),auth_type=inp[1].value,api_key=inp[2].value.trim();
    return base_url?{base_url,auth_type,api_key}:null;
  }).filter(Boolean);
}
async function saveProvider(){
  const name=document.getElementById('pName').value.trim();
  const prefix=document.getElementById('pPrefix').value.trim().toLowerCase();
  const timeout=parseInt(document.getElementById('pTimeout').value||'60',10);
  const apis=getApiRows();
  if(!name){toast('Nama provider wajib!',false);return;}
  if(!prefix){toast('Prefix provider wajib diisi!',false);return;}
  if(!apis.length){toast('Tambahkan minimal 1 endpoint!',false);return;}
  try{await api('/api/providers',{method:'POST',body:JSON.stringify({name,prefix,timeout_s:timeout,apis,retry_on:[429,500,502,503,504]})});await loadProviders();await loadRoutes();toast('Provider '+name+' tersimpan');}
  catch(e){toast('Gagal: '+e.message,false);}
}
async function loadProviders(){
  const w=document.getElementById('providersWrap');
  try{
    const d=await api('/api/providers');const list=d.providers||[];
    if(!list.length){w.innerHTML='<div class="empty">Belum ada provider.</div>';return;}
    let h='<div class="tblonly"><table><thead><tr><th>Nama</th><th>Prefix</th><th>Endpoints</th><th>Timeout</th><th style="text-align:right">Aksi</th></tr></thead><tbody>';
    for(const p of list){
      const eps=(p.apis||[]).map(a=>`<div style="font-size:12px;margin-bottom:4px"><span class="tag ${a.auth_type==='bearer'?'tb':'ta'}">${esc(a.auth_type||'bearer')}</span> <span class="mono">${esc(a.base_url)}</span> <span style="color:var(--dim)">${mask(a.api_key)}</span></div>`).join('');
      h+=`<tr><td><b>${esc(p.name)}</b></td><td><span class="tal">${esc(p.prefix||'-')}</span></td><td>${eps}</td><td>${p.timeout_s||60}s</td><td style="text-align:right;white-space:nowrap"><span data-pst="${esc(p.name)}" style="margin-right:6px"></span><button class="btn bs bico" title="Cek koneksi provider" onclick="checkProvConn('${esc(p.name)}')">⚡</button> <button class="btn bs bico" title="Ubah provider" onclick="editProv('${esc(p.name)}')">✏️</button> <button class="btn bd bico" title="Hapus provider" onclick="delProv('${esc(p.name)}')">🗑️</button></td></tr>`;
    }
    h+='</tbody></table></div>';
    h+='<div class="mobonly">';
    for(const p of list){
      const eps=(p.apis||[]).map(a=>`<div style="font-size:12px;margin-bottom:4px"><span class="tag ${a.auth_type==='bearer'?'tb':'ta'}">${esc(a.auth_type||'bearer')}</span> <span class="mono" style="word-break:break-all">${esc(a.base_url)}</span> <span style="color:var(--dim)">${mask(a.api_key)}</span></div>`).join('');
      h+=`<div class="mcard"><div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px"><span><b>${esc(p.name)}</b> <span class="tal">${esc(p.prefix||'-')}</span></span><span style="color:var(--dim);font-size:12px">${p.timeout_s||60}s</span></div><div style="margin-bottom:10px">${eps}</div><div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><span data-pst="${esc(p.name)}"></span><button class="btn bs bico" title="Cek koneksi provider" onclick="checkProvConn('${esc(p.name)}')">⚡</button> <button class="btn bs bico" title="Ubah provider" onclick="editProv('${esc(p.name)}')">✏️</button> <button class="btn bd bico" title="Hapus provider" onclick="delProv('${esc(p.name)}')">🗑️</button></div></div>`;
    }
    h+='</div>';
    w.innerHTML=h;
  }catch(e){w.innerHTML=`<div style="color:var(--err-tx);font-size:13px">Gagal: ${esc(e.message)}</div>`;}
}

async function checkProvConn(name){
  const els=[...document.querySelectorAll('[data-pst]')].filter(e=>e.dataset.pst===name);
  const tulis=html=>els.forEach(e=>{e.innerHTML=html;});
  tulis('<span style="font-size:11px;color:var(--muted)">cek...</span>');
  try{
    const d=await api('/api/providers/'+encodeURIComponent(name)+'/check');
    const res=d.results||[];
    if(!res.length){tulis('<span class="tag" style="background:#f1f5f9;color:var(--muted)">no ep</span>');return;}
    const badges=res.map(r=>{
      const ok=r.ok;
      const code=r.status||(r.error?'ERR':'?');
      const bg=ok?'var(--ok-bg)':(r.status===429?'var(--warn-bg)':'var(--err-bg)');
      const tx=ok?'var(--ok-tx)':(r.status===429?'var(--warn-tx)':'var(--err-tx)');
      const title=esc((ok?'OK':('HTTP '+code))+(r.latency_ms?` (${r.latency_ms}ms)`:'')+(r.detail?`: ${r.detail}`:'')+(r.error?`: ${r.error}`:''));
      return `<span class="tag" style="background:${bg};color:${tx}" title="${title}">#${r.index+1}: ${code}</span>`;
    }).join(' ');
    tulis(badges);
  }catch(e){
    tulis(`<span class="tag ta" title="${esc(e.message)}">ERR</span>`);
  }
}
async function delProv(name){
  if(!confirm('Hapus provider "'+name+'"? Route terkait ikut dihapus.'))return;
  try{await api('/api/providers/'+encodeURIComponent(name),{method:'DELETE'});await loadProviders();await loadRoutes();toast('Provider '+name+' dihapus');}
  catch(e){toast('Gagal: '+e.message,false);}
}
async function editProv(name){
  try{
    const d=await api('/api/providers');const p=(d.providers||[]).find(x=>x.name===name);if(!p)return;
    document.getElementById('pName').value=p.name;
    document.getElementById('pPrefix').value=p.prefix||'';
    document.getElementById('pTimeout').value=p.timeout_s||60;
    const box=document.getElementById('apiList');box.innerHTML='';for(const a of (p.apis||[])) addApiRow(a);
    showTab('providers');window.scrollTo({top:0,behavior:'smooth'});toast('Edit provider '+name);
  }catch(e){toast('Gagal',false);}
}
async function loadLogs(){
  const pre=document.getElementById('logsPre');
  try{
    const d=await api('/api/logs');const logs=d.logs||[];
    if(!logs.length){pre.textContent='(Belum ada log)';return;}
    pre.textContent=logs.map(l=>{
      const t=new Date(l.ts*1000).toLocaleTimeString('id-ID',{hour12:false});
      const ok=l.status===200?'OK':'!!';
      return `[${t}] ${ok} HTTP ${l.status} | alias:"${l.diminta||'-'}" -> upstream:"${l.upstream_model||l.jawab||'-'}" | prov:${l.provider||'-'} | ${l.byte||0}b${l.disuntik?' [injected]':''}`;
    }).reverse().join('\n');
  }catch(e){pre.textContent='Gagal: '+e.message;}
}
let usageRange='today';
function fmtN(n){return (Number(n)||0).toLocaleString('id-ID');}
function statBox(k,v,s){return `<div class="stat"><div class="k">${esc(k)}</div><div class="v">${fmtN(v)}</div>${s?`<div class="s">${esc(s)}</div>`:''}</div>`;}
async function loadUsage(r){
  if(r) usageRange=r;
  document.querySelectorAll('#usageRange button').forEach(b=>{
    const on=b.dataset.r===usageRange;
    b.className='btn bsm '+(on?'bp':'bs');
  });
  const t=document.getElementById('usageTotals'), m=document.getElementById('usageModels');
  try{
    const d=await api('/api/usage?range='+encodeURIComponent(usageRange));
    const tt=d.total||{};
    const cache=(tt.cache_read||0)+(tt.cache_write||0);
    t.innerHTML=statBox('Total',tt.total,`${fmtN(tt.permintaan)} permintaan`)
      +statBox('Input',tt.input,cache?`termasuk cache ${fmtN(tt.cache_read)}`:'')
      +statBox('Output',tt.output)
      +statBox('Cache',cache,`baca ${fmtN(tt.cache_read)} · tulis ${fmtN(tt.cache_write)}`);
    const rows=d.model||[];
    if(!rows.length){m.innerHTML='<div class="empty">Belum ada data pada rentang ini.</div>';return;}
    let ht='<div class="tblonly"><table><thead><tr><th>Model</th><th style="text-align:right">Permintaan</th><th style="text-align:right">Input</th><th style="text-align:right">Output</th><th style="text-align:right">Cache</th><th style="text-align:right">Total</th></tr></thead><tbody>';
    // semua nilai lewat esc()/fmtN() sebelum masuk innerHTML
    let hm='<div class="mobonly">';
    for(const r of rows){
      const cache=(r.cache_read||0)+(r.cache_write||0);
      ht+=`<tr><td><span class="tal">${esc(r.model)}</span> <span style="color:var(--dim);font-size:11px">${esc(r.upstream||'')}</span></td>
        <td style="text-align:right">${fmtN(r.permintaan)}</td>
        <td style="text-align:right">${fmtN(r.input)}</td>
        <td style="text-align:right">${fmtN(r.output)}</td>
        <td style="text-align:right">${fmtN(cache)}</td>
        <td style="text-align:right"><b>${fmtN(r.total)}</b></td></tr>`;
      hm+=`<div class="mrow">
        <div class="mhead"><span class="tal">${esc(r.model)}</span><span class="mreq">${fmtN(r.permintaan)} permintaan</span></div>
        <div class="mgrid">
          <div><span class="mk">Input</span><span class="mv">${fmtN(r.input)}</span></div>
          <div><span class="mk">Output</span><span class="mv">${fmtN(r.output)}</span></div>
          <div><span class="mk">Cache</span><span class="mv">${fmtN(cache)}</span></div>
          <div><span class="mk">Total</span><span class="mv">${fmtN(r.total)}</span></div>
        </div></div>`;
    }
    m.innerHTML=ht+'</tbody></table></div>'+hm+'</div>';
  }catch(e){t.innerHTML=m.innerHTML=`<div style="color:var(--err-tx);font-size:13px">Gagal: ${esc(e.message)}</div>`;}
}
function relTime(ts){
  const s=Math.max(0,Math.round(Date.now()/1000-Number(ts)));
  if(!isFinite(s))return '-';
  if(s<5)return 'baru saja';
  if(s<60)return s+' dtk lalu';
  const m=Math.floor(s/60);if(m<60)return m+' mnt lalu';
  const h=Math.floor(m/60);if(h<24)return h+' jam lalu';
  return Math.floor(h/24)+' hr lalu';
}
let recentCache=[];
function renderRecent(){
  const w=document.getElementById('recentWrap');
  if(!recentCache.length){w.style.maxHeight='none';w.innerHTML='<div class="empty">Belum ada permintaan tercatat.</div>';return;}
  let h='<table><thead><tr><th>Model</th><th style="text-align:right">In</th><th style="text-align:right">Out</th><th style="text-align:right">When</th></tr></thead><tbody>';
  for(const r of recentCache){
    h+=`<tr><td><span class="tal" title="${esc(r.upstream_model||r.model||'')} · ${esc(r.provider||'-')}">${esc(r.model||'?')}</span></td>
      <td style="text-align:right">${fmtN(r.input)}</td>
      <td style="text-align:right">${fmtN(r.output)}</td>
      <td class="when" data-ts="${Number(r.ts)||0}" style="text-align:right;color:var(--muted);white-space:nowrap">${relTime(r.ts)}</td></tr>`;
  }
  w.innerHTML=h+'</tbody></table>';
  // Kotak setinggi header + 10 baris; baris ke-11 dst digeser (scrollbar muncul sendiri).
  const tbl=w.querySelector('table'), tb=tbl&&tbl.tBodies[0], baris=tb&&tb.rows[0];
  if(baris){
    const head=tbl.tHead?tbl.tHead.offsetHeight:0;
    w.style.maxHeight=(head+baris.offsetHeight*10)+'px';
  }
}
async function loadRecent(){
  try{
    const d=await api('/api/usage/recent?limit=30');
    recentCache=d.recent||[];
    renderRecent();
    await loadBrain(new Set(recentCache.map(r=>r.provider).filter(Boolean)));
  }catch(e){const w=document.getElementById('recentWrap');w.style.maxHeight='none';w.innerHTML=`<div style="color:var(--err-tx);font-size:13px">Gagal: ${esc(e.message)}</div>`;}
}
async function loadBrain(aktif){
  const w=document.getElementById('brainWrap');
  try{
    const [dp,dr]=await Promise.all([api('/api/providers'),api('/api/model-routes')]);
    const provs=(dp.providers||[]).slice();
    const routes=dr.routes||{};
    const n_route={};
    for(const v of Object.values(routes))n_route[v.provider]=(n_route[v.provider]||0)+1;
    provs.sort((a,b)=>(n_route[b.name]||0)-(n_route[a.name]||0));
    // Perencanaan desain dari glm-5-4 (14-12): hub di TENGAH dengan ikon otak,
    // provider 3 kiri 3 kanan, pil sama lebar supaya kolom terasa seimbang,
    // konektor elbow halus. Panggung 520x300 ~ 1:1 dengan lebar kartu.
    const W=520,H=300,cx=W/2,cy=H/2;
    const hw=112,hh=88,px=204,py=106;      // kotak hub
    const pw=120,ph=30;                     // pil provider (lebar seragam)
    const kXR=150,kXL=30;                   // tepi dalam pil: kiri 30..150, kanan 370..490
    const barisY=[70,150,230];
    const kiri=[],kanan=[];
    provs.forEach((p,i)=>(i%2?kanan:kiri).push(p));
    let links='',nodes='';
    const taruh=(list,keKiri)=>{
      list.forEach((p,i)=>{
        const y=barisY[i]!==undefined?barisY[i]:cy;
        const x=keKiri?kXL:W-kXL-pw;
        const on=aktif&&aktif.has(p.name);
        const x1=keKiri?px:px+hw;           // sisi hub tempat garis keluar
        const xEnd=keKiri?kXR:W-kXR;        // tepi dalam pil
        links+=`<path class="br-link${on?' on':''}" d="M${x1} ${cy} C${x1+(keKiri?-28:28)} ${cy} ${x1+(keKiri?-28:28)} ${y} ${xEnd} ${y}"/>`;
        nodes+=`<rect class="br-node${on?' on':''}" x="${x}" y="${(y-ph/2).toFixed(1)}" width="${pw}" height="${ph}" rx="15"/>
        <circle cx="${x+11}" cy="${y}" r="3" fill="${on?'#2563eb':'#cbd5e1'}"/>
        <text class="br-name${on?' on':''}" x="${x+20}" y="${y+4}" text-anchor="start">${esc(p.name)}</text>
        <text class="br-cnt" x="${x+pw-9}" y="${y+3.5}" text-anchor="end">${n_route[p.name]||0}</text>`;
      });
    };
    taruh(kiri,true);
    taruh(kanan,false);
    w.innerHTML=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="AI Brain dan provider terdaftar">
      <ellipse class="br-halo" cx="${cx}" cy="${cy}" rx="${hw/2+22}" ry="${hh/2+16}"/>
      ${links}
      ${nodes}
      <rect class="br-core" x="${px}" y="${py}" width="${hw}" height="${hh}" rx="16"/>
      <g class="br-ico" transform="translate(${cx-15.4},${py+8}) scale(1.28)">
        <path d="M12 6.4C10.6 5 8 5.2 6.9 7c-.7 1.1-.6 2.3-.1 3.2-.9.7-1.3 1.9-.9 3 .3.9 1.1 1.5 2 1.6.2 1.4 1.4 2.4 2.9 2.4.9 0 1.7-.4 2.2-1"/>
        <path d="M12 6.4C13.4 5 16 5.2 17.1 7c.7 1.1.6 2.3.1 3.2.9.7 1.3 1.9.9 3-.3.9-1.1 1.5-2 1.6-.2 1.4-1.4 2.4-2.9 2.4-.9 0-1.7-.4-2.2-1"/>
        <path d="M12 6.4v11.8"/>
        <path d="M9 9.6c.8.6.8 1.6 0 2.2M15 9.6c-.8.6-.8 1.6 0 2.2"/>
      </g>
      <text class="br-core-t" x="${cx}" y="${py+66}">AI Brain</text>
      <text class="br-core-s" x="${cx}" y="${py+80}">mini-router :20130</text>
    </svg>`;
  }catch(e){w.innerHTML=`<div style="color:var(--err-tx);font-size:13px">Gagal: ${esc(e.message)}</div>`;}
}
async function loadState(){
  const pre=document.getElementById('statePre');
  try{const d=await api('/api/state');pre.textContent=JSON.stringify(d,null,2);}
  catch(e){pre.textContent='Gagal: '+e.message;}
}
async function checkHealth(){
  const b=document.getElementById('sb'),t=document.getElementById('st');
  try{const r=await fetch('/api/health');if(r.ok){b.className='sb on';t.textContent='online';}else{b.className='sb';t.textContent='error '+r.status;}}
  catch(e){b.className='sb';t.textContent='offline';}
}
(async()=>{
  addApiRow();
  await checkHealth();await loadRoutes();await loadProviders();await loadLogs();await loadState();await loadUsage();await loadRecent();
  setInterval(()=>{
    checkHealth();
    if(autoLogs&&document.getElementById('logs').classList.contains('active'))loadLogs();
    if(document.getElementById('usage').classList.contains('active')){loadUsage();loadRecent();}
    if(document.getElementById('state').classList.contains('active'))loadState();
  },5000);
  setInterval(()=>{
    document.querySelectorAll('#recentWrap td.when').forEach(td=>{td.textContent=relTime(td.dataset.ts);});
  },1000);
})();
</script>
</body>
</html>"""

# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------

class Router(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _teruskan(self, method, path, body=None):
        config    = muat_config()
        state     = baca_state()
        providers = config.get("providers", [])

        # 1. baca model yang diminta client
        model_diminta  = None
        body_parsed    = {}
        if body:
            try:
                body_parsed   = json.loads(body)
                model_diminta = body_parsed.get("model")
            except Exception:
                pass

        # 1b. alias planner (mis. "auto"). Error apa pun -> jatuh ke jalur biasa.
        pl = config.get("planner") or {}
        if (pl.get("enabled") and model_diminta == pl.get("alias")
                and path.endswith("/chat/completions")):
            try:
                if self._lewat_planner(config, pl, path, body_parsed):
                    return
            except Exception as e:
                catat({"ts": time.time(), "path": path, "status": 0,
                       "diminta": model_diminta, "alasan": "planner_error",
                       "galat": str(e)[:600]})

        # 2. resolve alias -> provider + upstream_model
        prov_target    = None
        upstream_model = model_diminta
        alias_route, route_info, ambigu = resolve_route(config, model_diminta)

        if route_info:
            prov_target    = cari_provider(config, route_info["provider"])
            upstream_model = route_info.get("upstream_model", model_diminta)
        else:
            # Model tanpa route = bukan milik mini-router. mini-router independen:
            # hanya alias yang terdaftar di GET /v1/models yang dilayani. Tanpa ini,
            # nama model dari app lain (mis. agness/agnes-3.0-flash milik vansproxy)
            # ikut diteruskan ke SEMUA provider dan membanjiri log/dashboard mereka.
            if ambigu:
                pesan = json.dumps(
                    {"error": f"model ambigu: {model_diminta}",
                     "note": "nama yang sama ada di beberapa provider; pakai prefix/nama-model",
                     "kandidat": ambigu},
                    ensure_ascii=False).encode()
            else:
                pesan = json.dumps(
                    {"error": f"model tidak dikenal: {model_diminta}",
                     "note": "mini-router hanya melayani alias di GET /v1/models"},
                    ensure_ascii=False).encode()
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(pesan)))
            self.end_headers()
            self.wfile.write(pesan)
            catat({"ts": time.time(), "path": path, "status": 404,
                   "diminta": model_diminta, "upstream_model": upstream_model,
                   "jawab": None, "alasan": "model_ambigu" if ambigu else "model_tanpa_route"})
            return

        # 3. rewrite body: ganti "model" ke upstream_model
        if body and upstream_model and upstream_model != model_diminta:
            try:
                body_parsed["model"] = upstream_model
                body = json.dumps(body_parsed).encode()
            except Exception:
                pass

        # 3b. sanitasi khusus sensenova: SenseNova menolak pesan assistant yang membawa
        # DUA field sekaligus "reasoning" + "reasoning_content" (400 invalid_request_error).
        # "reasoning" dipertahankan; reasoning_content hanya dibuang bila reasoning ada.
        if prov_target and "sensenova" in str(prov_target.get("name", "")).lower() and body_parsed:
            try:
                pesan_list = body_parsed.get("messages")
                if isinstance(pesan_list, list):
                    for m in pesan_list:
                        if isinstance(m, dict) and "reasoning" in m:
                            m.pop("reasoning_content", None)
                    body = json.dumps(body_parsed).encode()
            except Exception:
                pass

        # 3c. koreksi param yang ditolak upstream (Subq: temperature=1, thinking wajib nyala)
        if body_parsed and sanitasi_provider(prov_target, body_parsed):
            body = json.dumps(body_parsed).encode()

        # 4. suntik aturan milik model ini; request bertool dan chat biasa beda set
        disuntik = False
        alasan   = "tanpa_aturan"
        mode     = "tools" if body_parsed.get("tools") else "chat"
        aturan   = muat_aturan(config, upstream_model, mode)
        if aturan:
            body2, disuntik = sisipkan_aturan(body or b"", aturan, config.get("rule_marker", "[[ADAPTER]]"))
            alasan = f"disuntik_{mode}" if disuntik else "sudah_ada"
            if disuntik:
                body = body2

        # 4b. request bertool + stream ke model bermasalah -> upstream non-stream
        paksa       = False
        minta_usage = False
        if body and upstream_model in config.get("non_stream_tool_models", []):
            try:
                isi = json.loads(body)
                if isi.get("stream") and isi.get("tools"):
                    minta_usage = bool((isi.get("stream_options") or {}).get("include_usage"))
                    isi["stream"] = False
                    isi.pop("stream_options", None)
                    body  = json.dumps(isi).encode()
                    paksa = True
            except Exception:
                pass

        # 5. HANYA provider milik route. Isi percakapan tidak boleh terkirim ke provider
        # lain; fallback antar model diurus client (mis. fallback_providers Hermes).
        ordered = [prov_target] if prov_target else []

        last_error    = None
        status_gagal  = None
        percobaan     = []
        served        = None
        resp_status   = None
        body_resp     = b""
        total_byte    = 0
        api_digunakan = None
        berhasil      = False
        nama_provider = None

        for prov in ordered:
            apis = prov.get("apis", [])
            if not apis:
                continue
            timeout = prov.get("timeout_s", 60)
            if paksa:
                timeout = max(timeout, 240)
            pname   = prov.get("name", "?")
            key     = f"prov_{pname}"
            pos     = int(state.get("pointer", {}).get(key, 0)) % len(apis)
            for i in range(len(apis)):
                api_idx   = (pos + i) % len(apis)
                api_entry = apis[api_idx]
                api_digunakan = api_idx
                try:
                    status, body_resp, served_model = self._panggil_api(
                        api_entry, method, path, body, timeout
                    )
                    resp_status   = status
                    total_byte    = len(body_resp or b"")
                    served        = served_model
                    berhasil      = True
                    nama_provider = pname
                    state.setdefault("pointer", {})[key] = (api_idx + 1) % len(apis)
                    tulis_state(state)
                    break
                except Exception as e:
                    last_error = e
                    status_gagal = getattr(e, "status", None)
                    percobaan.append(f"{pname}#{api_idx}: {str(e)[:160]}")
                    catat({"ts": time.time(), "path": path, "status": 0,
                           "diminta": model_diminta, "upstream_model": upstream_model,
                           "jawab": None, "disuntik": disuntik, "alasan": alasan,
                           "provider_gagal": pname, "api_index": api_idx,
                           "galat": str(e)[:600]})
                    continue
            if berhasil:
                break

        if not berhasil:
            # Teruskan status asli upstream (429 tetap 429) supaya client tahu sebabnya.
            kode = status_gagal or 502
            pesan = json.dumps({"error": f"provider gagal: {last_error}",
                                "percobaan": percobaan}, ensure_ascii=False).encode()
            self.send_response(kode)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(pesan)))
            self.end_headers()
            self.wfile.write(pesan)
            catat({"ts": time.time(), "path": path, "status": kode,
                   "diminta": model_diminta, "upstream_model": upstream_model,
                   "jawab": None, "disuntik": disuntik, "alasan": alasan,
                   "galat": str(last_error)[:600], "percobaan": percobaan})
            return

        state.setdefault("terakhir_jawab", {})["global"] = served
        tulis_state(state)

        pemakaian = ekstrak_usage(body_resp)
        if pemakaian:
            _rec = dict(pemakaian, ts=time.time(),
                        model=model_diminta, upstream_model=upstream_model,
                        jawab=served, provider=nama_provider,
                        stream=bool(body_parsed.get("stream")))
            _sisa = getattr(self, "_plan_sisa", None)
            if _sisa not in (None, ""):
                try:
                    _rec["kenari_plan_remaining"] = float(_sisa)
                except ValueError:
                    pass
            catat_usage(_rec)

        # Wasit: minta ulang sekali dengan request yang sama. Gagal -> pakai jawaban pertama.
        wasit = None
        if paksa and resp_status == 200 and cuma_janji(body_resp):
            try:
                st2, data2, served2 = self._panggil_api(api_entry, method, path, body, timeout)
                wasit = "ulang_tetap_janji" if cuma_janji(data2) else "ulang_ok"
                resp_status, body_resp, served, total_byte = st2, data2, served2, len(data2)
                pemakaian2 = ekstrak_usage(data2)
                if pemakaian2:
                    catat_usage(dict(pemakaian2, ts=time.time(),
                                     model=model_diminta, upstream_model=upstream_model,
                                     jawab=served2, provider=nama_provider, stream=True))
            except Exception:
                wasit = "ulang_gagal"

        tipe = "application/json"
        if paksa and resp_status == 200:
            sse = jadi_sse(body_resp, minta_usage)
            if sse:
                body_resp, total_byte, tipe = sse, len(sse), "text/event-stream"

        self.send_response(resp_status)
        self.send_header("Content-Type", tipe)
        self.send_header("Content-Length", str(total_byte))
        self.end_headers()
        if body_resp:
            self.wfile.write(body_resp)

        catat({"ts": time.time(), "path": path, "status": resp_status,
               "diminta": model_diminta, "upstream_model": upstream_model,
               "jawab": served, "disuntik": disuntik, "alasan": alasan,
               "byte": total_byte, "provider": nama_provider,
               "api_index": api_digunakan, "non_stream": paksa, "wasit": wasit})

    def _lewat_planner(self, config, pl, path, isi):
        import planner

        def panggil(alias, req):
            _, rute, ambigu = resolve_route(config, alias)
            if not rute:
                raise ValueError(
                    f"route planner '{alias}' tidak ditemukan"
                    + (f" (ambigu: {', '.join(ambigu)})" if ambigu else ""))
            prov = cari_provider(config, rute["provider"])
            if not prov:
                raise ValueError(f"provider '{rute['provider']}' tidak ditemukan")
            up = rute.get("upstream_model", alias)
            req = dict(req, model=up)
            body = json.dumps(req).encode()
            mode = "tools" if req.get("tools") else "chat"
            aturan = muat_aturan(config, up, mode)
            if aturan:
                body, _ = sisipkan_aturan(body, aturan, config.get("rule_marker", "[[ADAPTER]]"))
            timeout = max(prov.get("timeout_s", 60), 180)
            status, data, served = self._panggil_api(prov["apis"][0], "POST", path, body, timeout)
            u = ekstrak_usage(data)
            if u:
                catat_usage(dict(u, ts=time.time(), model=alias, upstream_model=up,
                                 jawab=served, provider=prov.get("name"), stream=False))
            return status, data

        status, data, info = planner.jalankan(isi, pl, panggil)
        tipe = "application/json"
        if isi.get("stream"):
            sse = jadi_sse(data, bool((isi.get("stream_options") or {}).get("include_usage")))
            if not sse:
                return False
            data, tipe = sse, "text/event-stream"
        self.send_response(status)
        self.send_header("Content-Type", tipe)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        catat(dict(info, ts=time.time(), path=path, status=status,
                   diminta=isi.get("model"), alasan="planner"))
        return True

    def _panggil_api(self, api, method, path, body, timeout):
        parsed  = urlparse(api["base_url"])
        use_ssl = parsed.scheme == "https"
        host    = parsed.hostname
        port    = parsed.port or (443 if use_ssl else 80)
        base_path = parsed.path.rstrip("/")
        # Hindari double prefix: kalau base_url sudah ada /v1 dan path juga mulai /v1,
        # strip /v1 dari path supaya tidak jadi /v1/v1/chat/completions
        if base_path.endswith("/v1") and path.startswith("/v1"):
            path_up = base_path + path[len("/v1"):]
        else:
            path_up = base_path + path

        conn = (http.client.HTTPSConnection(host, port, timeout=timeout)
                if use_ssl else
                http.client.HTTPConnection(host, port, timeout=timeout))
        headers = {}
        if body is not None:
            headers["Content-Type"]   = "application/json"
            headers["Content-Length"] = str(len(body))
        if api.get("api_key"):
            auth = api.get("auth_type", "bearer")
            if auth == "bearer":
                headers["Authorization"] = f"Bearer {api['api_key']}"
            elif auth == "apikey":
                headers["X-API-Key"] = api["api_key"]
        for k in ("accept",):
            v = self.headers.get(k)
            if v:
                headers[k] = v

        conn.request(method, path_up, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        self._plan_sisa = resp.getheader("x-kenari-plan-remaining")
        conn.close()

        served = None
        m = MODEL_RE.search(data)
        if m:
            served = m.group(1).decode()

        retry_codes = set(api.get("retry_on", [429, 500, 502, 503, 504]))
        if resp.status >= 400 or resp.status in retry_codes:
            detail = ""
            try:
                err = json.loads(data).get("error", "")
                detail = str(err.get("message", err) if isinstance(err, dict) else err)[:400]
            except Exception:
                detail = data.decode("utf-8", "replace")[:400]
            galat = RuntimeError(f"HTTP {resp.status} dari {api['base_url']} | {detail}")
            galat.status = resp.status
            raise galat

        if resp.status == 200 and path.split("?")[0].endswith("/chat/completions"):
            palsu = respons_200_palsu(data)
            if palsu:
                galat = RuntimeError(f"200 palsu dari {api['base_url']} | {palsu[1]}")
                galat.status = palsu[0]
                raise galat
            if jawaban_kosong(data):
                galat = RuntimeError(f"jawaban_kosong dari {api['base_url']} | 200 OK tapi isi kosong atau cuma titik")
                galat.status = 502
                raise galat

        return resp.status, data, served

    # -- HTTP dispatch --

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/ui"):
            self._handle_ui()
        elif p == "/favicon.ico":
            # Browser/Dashboard minta favicon — kembalikan 204 kosong, jangan
            # di-forward ke provider LLM (akan 404 -> 502).
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif p == "/api/health":
            self._kirim_json({"status": "ok"})
        elif p == "/api/providers":
            self._kirim_json({"providers": muat_config().get("providers", [])})
        elif p.startswith("/api/providers/") and p.endswith("/import-models"):
            name = unquote(p[len("/api/providers/"):-len("/import-models")])
            self._handle_import_models(name)
        elif p.startswith("/api/providers/") and p.endswith("/check"):
            name = unquote(p[len("/api/providers/"):-len("/check")])
            self._handle_check_provider(name)
        elif p.startswith("/api/model-routes/") and p.endswith("/check"):
            alias = unquote(p[len("/api/model-routes/"):-len("/check")])
            self._handle_check_route(alias)
        elif p == "/api/model-routes":
            self._kirim_json({"routes": muat_config().get("model_routes", {})})
        elif p == "/api/logs":
            self._kirim_json({"logs": baca_logs(200)})
        elif p == "/api/usage":
            q = parse_qs(urlparse(self.path).query)
            self._kirim_json(baca_usage((q.get("range") or ["today"])[0]))
        elif p == "/api/usage/recent":
            q = parse_qs(urlparse(self.path).query)
            try:
                n = max(1, min(100, int((q.get("limit") or ["15"])[0])))
            except ValueError:
                n = 15
            self._kirim_json({"recent": baca_usage_terakhir(n)})
        elif p == "/api/state":
            self._kirim_json(baca_state())
        elif p == "/api/config":
            self._kirim_json(muat_config())
        elif p == "/v1/models":
            self._handle_v1_models()
        elif p == "/router/health":
            isi = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(isi)))
            self.end_headers()
            self.wfile.write(isi)
        else:
            # Path GET tak dikenal (probe /version, /props, /tags, /api/show,
            # dsb dari client model-discovery): jawab 404 dari router, JANGAN
            # forward ke provider LLM — 404 upstream-nya justru tercatat
            # sebagai kegagalan key & membanjiri log.
            self._kirim_json(
                {"error": "unknown endpoint",
                 "note": "mini-router melayani GET /v1/models + /api/*; sisanya tidak di-forward ke upstream"},
                404)

    def do_POST(self):
        n    = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        p    = self.path.split("?")[0]
        if p == "/api/providers":
            self._handle_save_provider(body)
        elif p == "/api/model-routes":
            self._handle_save_route(body)
        elif p == "/api/config":
            try:
                simpan_config(json.loads(body) if body else {})
                self._kirim_json({"ok": True})
            except Exception as e:
                self._kirim_json({"error": str(e)}, 400)
        else:
            self._teruskan("POST", self.path, body)

    def do_DELETE(self):
        p = self.path.split("?")[0]
        if p.startswith("/api/providers/") and not p.endswith("/import-models"):
            name = unquote(p[len("/api/providers/"):])
            if hapus_provider(name):
                self._kirim_json({"ok": True})
            else:
                self._kirim_json({"error": "provider tidak ditemukan"}, 404)
        elif p.startswith("/api/model-routes/"):
            alias = unquote(p[len("/api/model-routes/"):])
            if hapus_route(alias):
                self._kirim_json({"ok": True})
            else:
                self._kirim_json({"error": "route tidak ditemukan"}, 404)
        else:
            self._teruskan("DELETE", self.path)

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

    def _handle_save_provider(self, body):
        try:
            ganti = simpan_provider(json.loads(body) if body else {})
            note = "aktif langsung"
            if ganti:
                note = f"aktif langsung; {len(ganti)} alias model ikut diganti prefixnya"
            self._kirim_json({"ok": True, "note": note, "renamed": ganti})
        except Exception as e:
            self._kirim_json({"error": str(e)}, 400)

    def _handle_save_route(self, body):
        try:
            data     = json.loads(body) if body else {}
            alias    = data.get("alias", "").strip()
            provider = data.get("provider", "").strip()
            upstream = data.get("upstream_model", "").strip()
            label    = data.get("label", "").strip()
            ctx      = data.get("context_length")
            if not alias or not provider or not upstream:
                raise ValueError("alias, provider, dan upstream_model wajib diisi")
            simpan_route(alias, provider, upstream, label, context_length=ctx)
            self._kirim_json({"ok": True})
        except Exception as e:
            self._kirim_json({"error": str(e)}, 400)

    def _handle_check_provider(self, provider_name):
        config = muat_config()
        prov   = cari_provider(config, provider_name)
        if not prov:
            self._kirim_json({"error": "provider tidak ditemukan"}, 404)
            return
        results = cek_koneksi_provider(prov)
        self._kirim_json({"provider": provider_name, "results": results})

    def _handle_check_route(self, alias):
        config = muat_config()
        kunci, r_info, ambigu = resolve_route(config, alias)
        if not r_info:
            if ambigu:
                self._kirim_json({"error": f"route ambigu: {alias}; pakai prefix: {', '.join(ambigu)}"}, 400)
            else:
                self._kirim_json({"error": "route tidak ditemukan"}, 404)
            return
        prov_name = r_info.get("provider")
        prov = cari_provider(config, prov_name)
        if not prov:
            self._kirim_json({"error": f"provider '{prov_name}' tidak ditemukan"}, 404)
            return
        # Cek KETERSEDIAAN model, bukan cuma konektivitas endpoint: POST /chat
        # dengan upstream_model route ini. Model yang tidak dilangganan ->
        # 400/404; kuota habis -> 402/429. GET /models tidak menangkap keduanya.
        upstream_model = r_info.get("upstream_model", kunci)
        out = cek_model_via_chat(prov, upstream_model)
        self._kirim_json({"alias": kunci, "provider": prov_name,
                          "model": out["model"], "available": out["available"],
                          "results": out["results"]})

    def _handle_import_models(self, provider_name):
        config = muat_config()
        prov   = cari_provider(config, provider_name)
        if not prov:
            self._kirim_json({"error": "provider tidak ditemukan"}, 404)
            return
        models = fetch_upstream_models(prov)
        self._kirim_json({"provider": provider_name, "models": models})

    def _handle_v1_models(self):
        config = muat_config()
        routes = config.get("model_routes", {})
        now    = int(time.time())
        data   = []
        for alias, r in routes.items():
            prov = cari_provider(config, r.get("provider"))
            pfx  = prefix_dari(prov)
            mid  = alias if (not pfx or alias.startswith(pfx + "/")) else f"{pfx}/{alias}"
            entry = {
                "id":       mid,
                "object":   "model",
                "created":  now,
                "owned_by": r.get("provider", "mini-router"),
                "meta": {
                    "upstream_model": r.get("upstream_model"),
                    "provider":       r.get("provider"),
                    "prefix":         pfx,
                    "label":          r.get("label", alias),
                }
            }
            # Expose context_length so OpenAI-compatible clients auto-detect it
            if r.get("context_length"):
                entry["context_length"] = int(r["context_length"])
            data.append(entry)
        self._kirim_json({"object": "list", "data": data})


def main():
    config = muat_config()
    berubah = False
    if "model_routes" not in config:
        config["model_routes"] = {}
        berubah = True
    if pastikan_prefix(config):
        berubah = True
    if berubah:
        simpan_config(config)
    bind = config.get("bind", "127.0.0.1")
    port = int(config.get("port", 20130))
    print(f"mini-router dengar di http://{bind}:{port}")
    ThreadingHTTPServer((bind, port), Router).serve_forever()


if __name__ == "__main__":
    main()
