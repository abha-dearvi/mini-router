"""Planner on-demand untuk alias tertentu (default "auto").

Worker menerima prompt + tool palsu `minta_rencana`. Kalau dipanggil, planner
menyusun rencana, rencana ditempel ke pesan user terakhir, worker diulang.
Tool palsu tidak pernah sampai ke client. Matikan: config planner.enabled=false.
"""
import copy, hashlib, json, re, time

_RENCANA = {}          # kunci giliran -> {"plan", "calls", "errors"}
_MAKS_ENTRI = 200
NAMA = "minta_rencana"
TOOL = {"type": "function", "function": {
    "name": NAMA,
    "description": ("Minta rencana dari model perencana SEBELUM mengerjakan tugas yang "
                    "banyak langkah, mengubah sistem/kode, atau berisiko. Jangan dipakai "
                    "untuk tanya jawab atau aksi 1-2 langkah. Panggil sendirian."),
    "parameters": {"type": "object",
                   "properties": {"alasan": {"type": "string"}},
                   "required": ["alasan"]}}}
SISTEM = ("Kamu perencana. Eksekutornya model lain yang memegang tool. Jangan "
          "mengeksekusi dan jangan menjawab user. Tulis rencana bernomor yang ringkas: "
          "langkah, tool yang dipakai, cara verifikasi, cara rollback, dan kapan harus "
          "berhenti lalu bertanya ke user. Jangan mengarang path atau nilai.")
PILAH = ("Nilai pesan user untuk agent yang memegang tool. Jawab SATU kata. RUMIT kalau "
         "butuh banyak langkah, audit/investigasi, mengubah sistem atau kode, atau berisiko. "
         "BIASA kalau tanya jawab, obrolan, atau aksi 1-3 langkah.")
_PAKSA = re.compile(r"(?im)^\s*pikir\s*:")
_GAGAL = re.compile(r'"exit_code"\s*:\s*-?[1-9]|"error"\s*:\s*"[^"]|"success"\s*:\s*false')


def _teks(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return ""


def _idx_user(pesan):
    for i in range(len(pesan) - 1, -1, -1):
        if pesan[i].get("role") == "user":
            return i
    return None


def _kunci(pesan, iu):
    isi = [(m.get("role"), _teks(m.get("content"))) for m in pesan[:iu + 1]
           if m.get("role") != "system"]
    return hashlib.sha256(json.dumps(isi).encode()).hexdigest()


def _tempel(pesan, iu, plan):
    blok = ("\n\n[RENCANA dari planner, ikuti; kalau faktanya beda, sesuaikan dan "
            "bilang ke user]\n" + plan)
    baru = copy.deepcopy(pesan)
    c = baru[iu].get("content")
    if isinstance(c, list):
        baru[iu]["content"] = c + [{"type": "text", "text": blok}]
    else:
        baru[iu]["content"] = (c or "") + blok
    return baru


def _ringkas(pesan, batas=24000):
    baris = []
    for m in pesan:
        if m.get("role") == "system":
            continue
        t = _teks(m.get("content"))[:3000]
        for tc in m.get("tool_calls") or []:
            f = tc.get("function", {})
            t += f"\n-> {f.get('name')} {str(f.get('arguments'))[:500]}"
        baris.append(f"{m.get('role')}: {t}")
    return "\n".join(baris)[-batas:]


def jalankan(isi, cfg, panggil):
    """isi = body request (dict). panggil(model_alias, body) -> (status, bytes).

    Return (status, bytes chat.completion non-stream, info untuk log).
    """
    worker, perencana = cfg["worker"], cfg["planner"]
    maks = int(cfg.get("max_calls", 2))
    dasar = {k: v for k, v in isi.items() if k not in ("stream", "stream_options")}
    dasar["stream"] = False
    pesan = dasar.get("messages") or []
    tools = dasar.get("tools")
    iu = _idx_user(pesan)
    info = {"rencana": "tidak"}
    if not tools or iu is None:
        st, data = panggil(worker, dasar)
        return st, data, info

    kunci = _kunci(pesan, iu)
    simpan = _RENCANA.get(kunci)
    errors = sum(1 for m in pesan[iu + 1:]
                 if m.get("role") == "tool" and _GAGAL.search(_teks(m.get("content"))))

    def rencanakan(alasan):
        nama_tool = ", ".join(t.get("function", {}).get("name", "") for t in tools)
        minta = {"model": "", "stream": False, "messages": [
            {"role": "system", "content": SISTEM},
            {"role": "user", "content": f"Tool tersedia: {nama_tool}\nAlasan minta rencana: "
                                        f"{alasan}\n\nPercakapan:\n{_ringkas(pesan)}"}]}
        try:
            _, data = panggil(perencana, minta)
            plan = _teks(json.loads(data)["choices"][0]["message"].get("content")).strip()
        except Exception as e:
            info["rencana"] = f"gagal: {str(e)[:200]}"
            plan = ""
        lama = _RENCANA.get(kunci, {"plan": "", "calls": 0})
        if len(_RENCANA) >= _MAKS_ENTRI:
            _RENCANA.pop(next(iter(_RENCANA)))
        _RENCANA[kunci] = {"plan": plan or lama["plan"], "calls": lama["calls"] + 1,
                           "errors": errors}
        if plan:
            info["rencana"] = "baru"
        return _RENCANA[kunci]

    def rumit():
        lalu = next((_teks(m.get("content"))[-600:] for m in reversed(pesan[:iu])
                     if m.get("role") == "assistant" and _teks(m.get("content"))), "")
        minta = {"model": "", "stream": False, "messages": [
            {"role": "system", "content": PILAH},
            {"role": "user", "content": f"Balasan sebelumnya: {lalu}\n\nPesan user: "
                                        f"{_teks(pesan[iu].get('content'))[:2000]}"}]}
        try:
            _, data = panggil(worker, minta)
            hasil = _teks(json.loads(data)["choices"][0]["message"].get("content"))
        except Exception as e:
            info["pilah"] = f"gagal: {str(e)[:120]}"
            return False
        info["pilah"] = "rumit" if "RUMIT" in hasil.upper() else "biasa"
        return info["pilah"] == "rumit"

    awal = not any(m.get("role") == "tool" for m in pesan[iu + 1:])
    if simpan is None and _PAKSA.search(_teks(pesan[iu].get("content"))):
        simpan = rencanakan("diminta user lewat pikir:")
    elif simpan is None and awal and rumit():
        simpan = rencanakan("dinilai rumit")
    elif errors - (simpan or {}).get("errors", 0) >= 2 and (simpan or {}).get("calls", 0) < maks:
        simpan = rencanakan("tool gagal berulang, susun ulang rencana")

    if simpan is None:
        coba = dict(dasar, tools=tools + [TOOL])
        st, data = panggil(worker, coba)
        try:
            calls = json.loads(data)["choices"][0]["message"].get("tool_calls") or []
        except Exception:
            calls = []
        palsu = [c for c in calls if c.get("function", {}).get("name") == NAMA]
        if not palsu:
            return st, data, info
        simpan = rencanakan(str(palsu[0]["function"].get("arguments"))[:500])
    elif info["rencana"] == "tidak" and simpan["plan"]:
        info["rencana"] = "pakai_ulang"

    if simpan["plan"]:
        dasar["messages"] = _tempel(pesan, iu, simpan["plan"])
    st, data = panggil(worker, dasar)
    return st, data, info
