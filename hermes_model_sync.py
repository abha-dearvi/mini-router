#!/usr/bin/env python3
"""Sync satu arah: daftar model mini-router -> snapshot `models:` config Hermes.

Sumber kebenaran daftar model adalah GET /v1/models milik mini-router. Blok
`custom_providers` -> `name: mini_router` di ~/.hermes/config.yaml hanya
menyimpan snapshot; skrip ini menambahkan model yang ada di router tapi belum
ada di snapshot (ADD-ONLY: model yang hilang dari router TIDAK dihapus, hanya
dicatat di log).

`config.yaml` adalah berkas HIDUP milik Hermes (autosave bisa menulis kapan
saja), jadi:
  - edit berbasis TEKS terlokalisasi pada blok mini_router, bukan yaml.safe_dump
    seluruh berkas (tidak ada reformat besar);
  - dikunci flock (~/.hermes/.config-sync.lock);
  - guard mtime/size/ino sebelum menulis, retry 3x kalau berkas berubah;
  - hasil edit divalidasi yaml.safe_load (hanya models: yang boleh beda);
  - tulis atomik: tmp + fsync + os.replace, mode berkas dipertahankan.

Mode:
  --once        sekali jalan (dipakai webhook dari mini-router)
  (default)     daemon, poll tiap --interval detik (default 10)
"""
import argparse
import copy
import fcntl
import json
import os
import pathlib
import re
import stat
import sys
import tempfile
import time
import urllib.request

import yaml

HERMES_HOME   = pathlib.Path(os.environ.get("HERMES_HOME") or pathlib.Path.home() / ".hermes")
CONFIG_PATH   = HERMES_HOME / "config.yaml"
LOCK_PATH     = HERMES_HOME / ".config-sync.lock"
LOG_PATH      = HERMES_HOME / "hermes-model-sync.log"
STATE_PATH    = HERMES_HOME / "hermes-model-sync-state.json"
ROUTER_BASE   = os.environ.get("MINI_ROUTER_URL", "http://127.0.0.1:20130").rstrip("/")
PROVIDER_NAME = "mini_router"
BASE_URL_HINT = "127.0.0.1:20130"

_satu_error = None


def log(pesan):
    baris = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {pesan}"
    print(baris, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(baris + "\n")
    except OSError:
        pass


def catat_error(pesan):
    """Log galat daemon sekali per jenis, supaya poll tiap 10 detik tidak spam."""
    global _satu_error
    if pesan != _satu_error:
        log(pesan)
        _satu_error = pesan


def ambil_model_router():
    """[(id, context_length|None)] dari GET /v1/models mini-router."""
    with urllib.request.urlopen(f"{ROUTER_BASE}/v1/models", timeout=5) as r:
        data = json.load(r)
    hasil = []
    for m in data.get("data") or []:
        if isinstance(m, dict) and m.get("id"):
            hasil.append((str(m["id"]), m.get("context_length")))
    return hasil


# ---------------------------------------------------------------------------
# Cari blok mini_router di config.yaml (berbasis teks)
# ---------------------------------------------------------------------------

def cari_blok(lines):
    """(dash_indent, start, end, models_idx) untuk entri mini_router, atau None."""
    start = None
    # Layout baru: pemetaan `providers:` -> `  mini_router:` (indent 2, di bawah `providers:` tingkat atas)
    dalam_providers = False
    for i, line in enumerate(lines):
        if re.match(r'^providers:\s*(#.*)?$', line):
            dalam_providers = True
            continue
        if dalam_providers and line.strip() and not line.startswith((" ", "\t", "#")):
            dalam_providers = False
        if dalam_providers and re.match(r'^  ["\']?mini_router["\']?:\s*(#.*)?$', line):
            start = i
            break
    # Layout lama: daftar `custom_providers:` -> `- name: mini_router`
    if start is None:
        for i, line in enumerate(lines):
            if re.match(r'^\s*-\s+name:\s*["\']?mini_router["\']?\s*(#.*)?$', line):
                start = i
                break
    if start is None:
        for i, line in enumerate(lines):
            if re.match(r'^\s*-\s+', line) and BASE_URL_HINT in line:
                start = i
                break
    if start is None:
        return None
    dash_indent = len(lines[start]) - len(lines[start].lstrip())
    end = len(lines)
    for j in range(start + 1, len(lines)):
        s = lines[j]
        if not s.strip():
            continue
        if len(s) - len(s.lstrip()) <= dash_indent:
            end = j
            break
    models_idx = None
    for j in range(start + 1, end):
        m = re.match(r'^(\s*)models:\s*(#.*)?$', lines[j])
        if m and len(m.group(1)) > dash_indent:
            models_idx = j
            break
    return dash_indent, start, end, models_idx


def akhir_models(lines, models_idx):
    """Indeks baris terakhir milik blok models (baris isi terakhir)."""
    indent = len(lines[models_idx]) - len(lines[models_idx].lstrip())
    last = models_idx
    for j in range(models_idx + 1, len(lines)):
        s = lines[j]
        if not s.strip():
            break
        if len(s) - len(s.lstrip()) <= indent:
            break
        last = j
    return last


def render_key(k):
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]*", k) and not k.endswith(":"):
        return k
    return "'" + k.replace("'", "''") + "'"


def entri_baru(kunci, ctx, indent):
    pad = " " * indent
    if ctx:
        return [f"{pad}{render_key(kunci)}:\n", f"{pad}  context_length: {int(ctx)}\n"]
    return [f"{pad}{render_key(kunci)}: {{}}\n"]


# ---------------------------------------------------------------------------
# Satu siklus sync
# ---------------------------------------------------------------------------

def blok_dari(cfg, idx):
    """Entri provider dari cfg: idx str = kunci di `providers:`, int = indeks di `custom_providers:`."""
    if isinstance(idx, str):
        return cfg["providers"][idx]
    return cfg["custom_providers"][idx]


def ambil_blok_provider(cfg):
    prov = cfg.get("providers")
    if isinstance(prov, dict):
        e = prov.get(PROVIDER_NAME)
        if isinstance(e, dict):
            return PROVIDER_NAME, e
        for k, e in prov.items():
            if isinstance(e, dict) and BASE_URL_HINT in str(e.get("api") or e.get("base_url") or ""):
                return k, e
    for i, entry in enumerate(cfg.get("custom_providers") or []):
        if isinstance(entry, dict) and (
                entry.get("name") == PROVIDER_NAME or BASE_URL_HINT in str(entry.get("base_url", ""))):
            return i, entry
    return None, None


def sinkron_sekali():
    router_models = ambil_model_router()
    ids_router = [m[0] for m in router_models]

    for percobaan in range(3):
        st = CONFIG_PATH.stat()
        teks_lama = CONFIG_PATH.read_text(encoding="utf-8")
        cfg_lama = yaml.safe_load(teks_lama)
        idx, entry = ambil_blok_provider(cfg_lama if isinstance(cfg_lama, dict) else {})
        if idx is None:
            log(f"SKIP: blok providers/custom_providers '{PROVIDER_NAME}' tidak ditemukan di {CONFIG_PATH}")
            return 0

        models_lama = entry.get("models") if isinstance(entry.get("models"), dict) else {}
        missing = [(k, c) for k, c in router_models if k not in models_lama]
        hilang_di_router = [k for k in models_lama if k not in ids_router]

        if not missing:
            if hilang_di_router:
                log(f"info: {len(hilang_di_router)} model ada di config tapi tidak di router (tidak dihapus): "
                    + ", ".join(hilang_di_router))
            simpan_state(ids_router, hilang_di_router, [])
            return 0

        lines = teks_lama.splitlines(keepends=True)
        blok = cari_blok(lines)
        if blok is None:
            log("SKIP: blok teks mini_router tidak ditemukan walau YAML punya entrinya")
            return 1
        dash_indent, start, end, models_idx = blok
        if models_idx is None:
            log("SKIP: blok mini_router tidak punya bagian models:")
            return 1
        sisip = akhir_models(lines, models_idx) + 1
        indent = len(lines[models_idx]) - len(lines[models_idx].lstrip()) + 2
        tambahan = []
        for kunci, ctx in missing:
            tambahan.extend(entri_baru(kunci, ctx, indent))
        teks_baru = "".join(lines[:sisip] + tambahan + lines[sisip:])

        # validasi: hasil edit harus YAML sah, dan SATU-SATUNYA beda dari lama = models provider ini
        try:
            cfg_baru = yaml.safe_load(teks_baru)
            if not isinstance(cfg_baru, dict):
                raise ValueError("hasil edit bukan mapping YAML")
            cfg_probe = copy.deepcopy(cfg_baru)
            idx2, entry2 = ambil_blok_provider(cfg_probe)
            if idx2 != idx or entry2 is None:
                raise ValueError("entri mini_router berpindah/hilang setelah edit")
            entry2["models"] = copy.deepcopy(entry.get("models"))
            if cfg_probe != cfg_lama:
                raise ValueError("edit mengubah bagian lain config, bukan hanya models mini_router")
            models_baru = blok_dari(cfg_baru, idx).get("models") or {}
            kurang = [k for k, _ in missing if k not in models_baru]
            if kurang:
                raise ValueError(f"model belum masuk setelah edit: {kurang}")
        except Exception as e:
            log(f"BATAL: validasi gagal, config tidak ditulis: {e}")
            return 1

        st2 = CONFIG_PATH.stat()
        if (st2.st_mtime_ns, st2.st_size, st2.st_ino) != (st.st_mtime_ns, st.st_size, st.st_ino):
            log(f"config.yaml berubah saat kami menyusun edit (percobaan {percobaan + 1}/3), ulangi")
            continue

        tulis_atomik(teks_baru, stat.S_IMODE(st.st_mode))
        log(f"OK: +{len(missing)} model ke snapshot mini_router: " + ", ".join(k for k, _ in missing))
        simpan_state(ids_router, hilang_di_router, [k for k, _ in missing])
        return 0

    log("GAGAL: config.yaml terus berubah, tidak ditulis")
    return 1


def tulis_atomik(teks, mode):
    fd, tmp = tempfile.mkstemp(dir=CONFIG_PATH.parent, prefix=".config-sync-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(teks)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, CONFIG_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def simpan_state(ids_router, hilang_di_router, ditambah):
    state = {"last_run": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
             "router_models": len(ids_router), "added": ditambah,
             "in_config_not_in_router": hilang_di_router}
    try:
        fd, tmp = tempfile.mkstemp(dir=STATE_PATH.parent, prefix=".sync-state-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE_PATH)
    except OSError:
        pass


def dengan_lock():
    f = open(LOCK_PATH, "a+")
    fcntl.flock(f, fcntl.LOCK_EX)
    try:
        return sinkron_sekali()
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="sekali jalan lalu keluar (dipakai webhook)")
    ap.add_argument("--interval", type=int, default=10, help="detik antar-poll di mode daemon")
    args = ap.parse_args()

    if args.once:
        try:
            return dengan_lock()
        except Exception as e:
            log(f"GAGAL: {type(e).__name__}: {e}")
            return 1
    while True:
        try:
            dengan_lock()
            _satu_error_reset()
        except Exception as e:
            catat_error(f"GAGAL poll: {type(e).__name__}: {e}")
        time.sleep(max(1, args.interval))


def _satu_error_reset():
    global _satu_error
    _satu_error = None


if __name__ == "__main__":
    sys.exit(main())
