"""tonematch.py - pick Rocksmith tones that suit a song, automatically.

tone_library.json was made from the official Rocksmith songs in your own
Rocksmith 2014 folder. For every official guitar/bass part it holds the
part's main tone (amp, cab, pedals and knob settings exactly as Ubisoft made
them), the separate solo tone if that part switches tone for its solos, and a
short description of the song (how the recording sounds + how the part is
played). It also holds a small decision-tree model trained on those parts that
tells clean / overdrive / distortion / acoustic apart.

For a new song:
  1. the recording is measured (spectrum shape, how gritty/noisy the top end
     is, peaks vs valleys in each octave, how punchy the attacks are),
  2. each guitar part is measured from its chart (chords vs single notes,
     power chords, palm mutes, bends, sustain, capo, ...),
  3. the model picks the kind of sound for each part (a track name such as
     "Acoustic Guitar" or a Guitar Pro "Clean/Overdrive/Distortion Guitar"
     sound wins over the model),
  4. the official part of that kind whose song is most alike donates its tone
     - and, for a lead part with a solo, its matching solo tone.

Needs numpy + ffmpeg.
"""
import json
import os
import subprocess

import numpy as np

import tabfeat

SR = 22050
NFFT = 2048
HOP = 1024
NB = 24
EDGES = np.geomspace(60.0, 10000.0, NB + 1)
OCT = [(100, 200), (200, 400), (400, 800), (800, 1600), (1600, 3200), (3200, 6400), (6400, 11000)]
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
FAMILY_LABEL = {"clean": "Clean", "overdrive": "Overdrive", "distortion": "Distortion",
                "acoustic": "Acoustic", "bass": "Bass"}


def _decode(path, ffmpeg):
    cmd = [ffmpeg, "-v", "error", "-i", path, "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=600, creationflags=CREATE_NO_WINDOW)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("ffmpeg couldn't decode the audio")
    return np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def frame_features(x, step=0.5, extra=False):
    """Per `step`-second block: 24 band levels (dB), 1-6 kHz spectral flatness
    and loudness (dB). With extra=True also returns the per-octave
    peak-vs-valley contrast and attack (spectral flux) summary of the loud part."""
    win = np.hanning(NFFT).astype(np.float32)
    n = 1 + (len(x) - NFFT) // HOP
    if n < 8:
        raise RuntimeError("audio is too short")
    freqs = np.fft.rfftfreq(NFFT, 1.0 / SR)
    band_idx = np.clip(np.searchsorted(EDGES, freqs) - 1, -1, NB)
    hi = (freqs >= 1000) & (freqs <= 6000)
    oct_idx = [np.where((freqs >= a) & (freqs < b))[0] for a, b in OCT]
    per = max(1, int(round(step * SR / HOP)))
    B, F, L, C, FL = [], [], [], [], []
    prev = None
    for start in range(0, n, 512):
        idx = np.arange(start, min(n, start + 512))
        seg = x[start * HOP: int(idx[-1]) * HOP + NFFT]
        fr = np.lib.stride_tricks.as_strided(seg, shape=(len(idx), NFFT),
                                             strides=(seg.strides[0] * HOP, seg.strides[0]),
                                             writeable=False)
        M = np.abs(np.fft.rfft(fr * win, axis=1))
        P = M ** 2 + 1e-12
        bands = np.zeros((len(idx), NB))
        for b in range(NB):
            m = band_idx == b
            bands[:, b] = P[:, m].sum(1)
        flat = np.exp(np.mean(np.log(P[:, hi]), 1)) / np.mean(P[:, hi], 1)
        B.append(bands); F.append(flat); L.append(P.sum(1))
        if extra:
            lm = np.log(M + 1e-7)
            con = []
            for ix in oct_idx:
                s = np.sort(lm[:, ix], axis=1)
                q = max(1, len(ix) // 5)
                con.append(s[:, -q:].mean(1) - s[:, :q].mean(1))
            C.append(np.stack(con, 1))
            d = np.diff(np.vstack([lm[:1] if prev is None else prev, lm]), axis=0)
            FL.append(np.maximum(d, 0).mean(1))
            prev = lm[-1:]
    B = np.concatenate(B); F = np.concatenate(F); L = np.concatenate(L)
    ex = None
    if extra:
        C = np.concatenate(C); FL = np.concatenate(FL)
        lo = 10 * np.log10(L)
        loud = lo >= np.percentile(lo, 30)
        fl = FL[loud]
        ex = np.concatenate([C[loud].mean(0), C[loud].std(0),
                             [fl.mean(), fl.std(), np.percentile(fl, 90) / (np.median(fl) + 1e-6)]])
    k = len(L) // per
    if k < 2:
        k, per = 1, len(L)
    B = 10 * np.log10(B[:k * per].reshape(k, per, NB).mean(1))
    F = F[:k * per].reshape(k, per).mean(1)
    L = 10 * np.log10(L[:k * per].reshape(k, per).mean(1))
    t = (np.arange(k) * per * HOP + NFFT / 2) / SR
    return (t, B, F, L, ex) if extra else (t, B, F, L)


def summarize(B, F, L):
    """One fingerprint vector for a stretch of music (loud blocks only)."""
    loud = L >= np.percentile(L, 30)
    if loud.sum() < 2:
        loud = np.ones(len(L), bool)
    Bl, Fl, Ll = B[loud], F[loud], L[loud]
    shape = Bl - Bl.mean(1, keepdims=True)            # spectral shape, loudness removed
    return np.concatenate([shape.mean(0), shape.std(0) * 0.5,
                           [10 * np.log10(np.mean(Fl) + 1e-9), np.std(Ll) / 10.0,
                            (np.percentile(Ll, 95) - np.percentile(Ll, 50)) / 10.0]])


def song_features(audio_path, ffmpeg):
    """Sound description of the whole recording (one vector)."""
    x = _decode(audio_path, ffmpeg)
    t, B, F, L, ex = frame_features(x, extra=True)
    return np.concatenate([summarize(B, F, L), ex])


# ── the library ──────────────────────────────────────────────────────────────
_LIB = None


def library():
    global _LIB
    if _LIB is None:
        import sys
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "tone_library.json")
        if not os.path.isfile(path) and getattr(sys, "_MEIPASS", None):
            path = os.path.join(sys._MEIPASS, "tone_library.json")
        with open(path, encoding="utf-8") as f:
            _LIB = json.load(f)
        for grp in ("guitar", "bass"):
            _LIB["_" + grp] = np.array([e["z"] for e in _LIB[grp]], dtype=float)
    return _LIB


def family_of(descriptors):
    d = " ".join(descriptors or []).upper()
    if "ACOUSTIC" in d:
        return "acoustic"
    if "BASS" in d:
        return "bass"
    if any(k in d for k in ("HIGH GAIN", "DISTORTION", "FUZZ", "LEAD")):
        return "distortion"
    if any(k in d for k in ("OVERDRIVE", "CRUNCH")):
        return "overdrive"
    return "clean"


def _forest_proba(x):
    m = library()["model"]
    acc = np.zeros(len(m["classes"]))
    for t in m["trees"]:
        i = 0
        f, th, l, r = t["f"], t["t"], t["l"], t["r"]
        while l[i] != -1:
            i = l[i] if x[f[i]] <= th[i] else r[i]
        acc += t["p"][i]
    acc /= max(1, len(m["trees"]))
    return {c: float(p) for c, p in zip(m["classes"], acc)}


def hint_family(track_name="", gp_program=None, sound_name=""):
    """The sound the tab itself asks for, or None: the track's name ("Acoustic
    Guitar", "Clean Gtr"...), the Guitar Pro sound ("Distortion Guitar"...) or
    its MIDI instrument. "Steel Guitar" / program 25 is Guitar Pro's default for
    any new guitar track, so it says nothing."""
    def from_text(n, sound=False):
        n = " ".join((n or "").lower().replace("-", " ").replace("_", " ").split())
        words = set(n.replace(".", " ").split())
        if any(k in n for k in ("acoustic", "nylon", "classical", "12 string", "12string")) \
                or (not sound and "steel string" in n) or words & {"acou", "ac", "acg", "nyl"}:
            return "acoustic"
        if "clean" in n or "jazz" in words or "cln" in words:
            return "clean"
        if any(k in n for k in ("overdrive", "crunch")) or words & {"od", "drive"}:
            return "overdrive"
        if any(k in n for k in ("distortion", "distorted", "high gain")) or words & {"dist", "metal"}:
            return "distortion"
        return None
    h = from_text(track_name) or from_text(sound_name, sound=True)
    if h:
        return h
    try:
        p = int(gp_program) if gp_program is not None else None
    except (TypeError, ValueError):
        p = None
    return {24: "acoustic", 26: "clean", 27: "clean", 29: "overdrive", 30: "distortion"}.get(p)


def _nearest(group, z, ok, exclude=None):
    L = library()
    Z = L["_" + group]
    d = np.sqrt(((Z - z) ** 2).sum(1))
    best, bd = None, 1e18
    for i in np.argsort(d):
        e = L[group][i]
        if e["song"] == exclude or not ok(e):
            continue
        best, bd = e, float(d[i])
        break
    return best, bd


def _tone(tid):
    return json.loads(json.dumps(library()["tones"][tid]))


def choose(parts, song_vec, exclude=None):
    """parts: list of dicts {"id", "part": "lead"|"rhythm"|"bass", "tab": feature
    dict from tabfeat (guitar), "hint": family or None, "has_solo": bool}.
    song_vec: song_features(...). Returns {id: result} where result has
    family, confidence, probs, main (tone dict), solo (tone dict or None),
    donor ("Title - Artist")."""
    L = library()
    keys = tabfeat.KEYS
    guitar_tabs = {p["id"]: np.array([p["tab"][k] for k in keys])
                   for p in parts if p["part"] != "bass" and p.get("tab")}
    out = {}
    for p in parts:
        pid = p["id"]
        if p["part"] == "bass":
            nn = L["bass_nn"]
            z = (np.asarray(song_vec) - np.array(nn["mean"])) / np.array(nn["std"])
            e, d = _nearest("bass", z, lambda e: True, exclude)
            if e:
                out[pid] = {"family": "bass", "confidence": 1.0, "probs": {}, "main": _tone(e["main"]),
                            "solo": None, "donor": f"{e['title']} - {e['artist']}"}
            continue
        tab = guitar_tabs.get(pid)
        if tab is None:
            continue
        others = [v for k, v in guitar_tabs.items() if k != pid]
        oth = np.mean(others, 0) if others else tab
        x = np.concatenate([tab, song_vec, oth, [1.0 if p["part"] == "lead" else 0.0]])
        probs = _forest_proba(x)
        fam = max(probs, key=probs.get)
        conf = probs[fam]
        if p.get("hint") in probs:
            fam, conf = p["hint"], 1.0
        nn = L["nn"]
        z = (np.concatenate([song_vec, tab]) - np.array(nn["mean"])) / np.array(nn["std"])
        part = p["part"]
        e, d = _nearest("guitar", z, lambda e: e["part"] == part and e["fam"] == fam, exclude)
        if e is None:
            e, d = _nearest("guitar", z, lambda e: e["fam"] == fam, exclude)
        if e is None:
            continue
        if part == "lead" and p.get("has_solo") and not e.get("solo"):
            # the closest part has no separate solo tone: take a part that has
            # one (main + solo tone together, so they belong with each other)
            # if it's nearly as close a match
            e2, d2 = _nearest("guitar", z, lambda e: e["part"] == "lead" and e["fam"] == fam and e["solo"],
                              exclude)
            if e2 is not None and d2 <= 1.25 * d:
                e = e2
        # the closest tone of each other kind, for parts of the song where the
        # guitar's sound changes (clean verse, distorted chorus)
        alts = {}
        for fam2 in probs:
            if fam2 == fam:
                continue
            e3, _d3 = _nearest("guitar", z, lambda e: e["part"] == part and e["fam"] == fam2, exclude)
            if e3 is None:
                e3, _d3 = _nearest("guitar", z, lambda e: e["fam"] == fam2, exclude)
            if e3 is not None:
                alts[fam2] = _tone(e3["main"])
        out[pid] = {"family": fam, "confidence": conf, "probs": probs, "alts": alts, "main": _tone(e["main"]),
                    "solo": _tone(e["solo"]) if (e.get("solo") and p.get("has_solo") and part == "lead") else None,
                    "donor": f"{e['title']} - {e['artist']}"}
    return out


def describe(tone):
    """'Marshall Plexi amp + 2 pedals' style one-liner for the log."""
    gl = tone.get("GearList") or {}
    amp = (gl.get("Amp") or {}).get("Key", "")
    amp = amp.replace("Bass_Amp_", "").replace("Amp_", "")
    ped = [g.get("Key", "") for s, g in gl.items() if s not in ("Amp", "Cabinet") and g]
    return f"{amp} amp" + (f" + {len(ped)} pedal/rack" + ("s" if len(ped) != 1 else "") if ped else "")
