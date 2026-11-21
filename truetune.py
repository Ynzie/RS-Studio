"""truetune.py - work out a recording's true tuning automatically.

Two questions, both answered from the audio itself:

1. How many cents is the recording off concert pitch (A440)? Plenty of songs
   are a little sharp or flat (old tape speed, a band tuning to a piano, a
   master that was sped up). Rocksmith handles that with the arrangement's
   tuning pitch ("true tuning"): A440 * 2^(cents/1200).
   How: find the strong spectral peaks in the music, see how far each one sits
   from the nearest equal-tempered note, and take the most common offset.

2. Is the whole recording a semitone or two away from what the tab says? Tabs
   for songs played half a step down are often written in E standard. Then the
   tab's notes and the notes heard in the recording are the same pattern
   shifted by a semitone; comparing the tab's pitch classes with the audio's
   (a chroma profile) finds the shift, and the tuning can be lowered to match -
   the fret numbers stay the same, only the strings are tuned differently.

Needs numpy. Uses ffmpeg to decode (same as autosync.py).
"""
import math
import subprocess

import numpy as np

SR = 22050
NFFT = 8192
HOP = 2048
FMIN, FMAX = 65.0, 1050.0          # fundamentals of guitar / bass / voice and their octaves
CREATE_NO_WINDOW = 0x08000000 if __import__("os").name == "nt" else 0


def _decode(audio_path, ffmpeg, start=None, dur=None):
    cmd = [ffmpeg, "-v", "error"]
    if start:
        cmd += ["-ss", f"{start:.2f}"]
    if dur:
        cmd += ["-t", f"{dur:.2f}"]
    cmd += ["-i", audio_path, "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=600, creationflags=CREATE_NO_WINDOW)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("ffmpeg couldn't decode the audio: " +
                           (r.stderr or b"").decode("utf-8", "replace")[-200:])
    return np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def spectral_peaks(x):
    """(midi_float, weight) for the strong tonal peaks of every frame."""
    if len(x) < NFFT * 2:
        raise RuntimeError("audio is too short")
    win = np.hanning(NFFT).astype(np.float32)
    n = 1 + (len(x) - NFFT) // HOP
    freqs = np.fft.rfftfreq(NFFT, 1.0 / SR)
    lo, hi = np.searchsorted(freqs, FMIN), np.searchsorted(freqs, FMAX)
    mids, wts, frames_idx = [], [], []
    for start in range(0, n, 256):
        idx = np.arange(start, min(n, start + 256))
        seg = x[start * HOP: int(idx[-1]) * HOP + NFFT]
        frames = np.lib.stride_tricks.as_strided(
            seg, shape=(len(idx), NFFT), strides=(seg.strides[0] * HOP, seg.strides[0]),
            writeable=False)
        mag = np.abs(np.fft.rfft(frames * win, axis=1))[:, lo - 1:hi + 1]
        lm = np.log(mag + 1e-9)
        c = lm[:, 1:-1]
        is_peak = (c > lm[:, :-2]) & (c >= lm[:, 2:])
        # only the loud peaks of each frame (tonal partials, not noise)
        thresh = np.max(c, axis=1, keepdims=True) - np.log(20.0)      # within 26 dB of the frame max
        is_peak &= c > thresh
        fr, b = np.nonzero(is_peak)
        if not len(fr):
            continue
        a, m, z = lm[fr, b], lm[fr, b + 1], lm[fr, b + 2]
        den = a - 2 * m + z
        delta = np.where(np.abs(den) > 1e-9, 0.5 * (a - z) / den, 0.0)   # parabolic interpolation
        delta = np.clip(delta, -0.5, 0.5)
        f = (lo + b + delta) * SR / NFFT
        mids.append(69 + 12 * np.log2(f / 440.0))
        wts.append(mag[fr, b + 1])
        frames_idx.append(idx[fr])
    if not mids:
        raise RuntimeError("no tonal content found")
    spectral_peaks.frames = np.concatenate(frames_idx)
    return np.concatenate(mids), np.concatenate(wts)


def estimate_cents(mids, wts):
    """Most common offset from the equal-tempered grid, in cents (-50..+50),
    and how peaked that choice is (0..1)."""
    res = (mids - np.round(mids)) * 100.0                # -50..+50
    w = np.sqrt(wts)
    hist, edges = np.histogram(res, bins=100, range=(-50, 50), weights=w)
    # circular smoothing (+/- 3 cents) so the -50/+50 wrap is handled
    k = np.exp(-0.5 * (np.arange(-6, 7) / 3.0) ** 2)
    sm = np.convolve(np.concatenate([hist[-6:], hist, hist[:6]]), k, mode="same")[6:-6]
    i = int(np.argmax(sm))
    # refine with the weighted circular mean of the peaks near the winner
    centre = edges[i] + 0.5
    d = (res - centre + 50.0) % 100.0 - 50.0
    near = np.abs(d) < 12
    cents = centre + (float(np.average(d[near], weights=w[near])) if near.any() else 0.0)
    cents = (cents + 50.0) % 100.0 - 50.0
    conf = float(sm[i] / (sm.mean() + 1e-9))   # 1 = flat histogram, higher = clear peak
    return float(cents), conf


def audio_chroma(mids, wts, cents):
    pc = np.round(mids - cents / 100.0).astype(np.int64) % 12
    ch = np.bincount(pc, weights=np.sqrt(wts), minlength=12)
    return ch / (ch.sum() or 1.0)


def tab_chroma(gp, track_indices):
    """Pitch-class profile of the tab (sounding pitch, weighted by duration)."""
    ch = np.zeros(12)
    for ti in track_indices:
        try:
            tun = getattr(gp, "raw_tuning", gp.tuning)(ti)   # as written in the tab
            capo = gp.capo(ti)
            beats, _ = gp.track_beats(ti, 0.0)
        except Exception:
            continue
        for b in beats:
            for n in getattr(b, "notes", []):
                try:
                    midi = tun[n.string] + n.fret + capo
                except Exception:
                    continue
                ch[midi % 12] += max(0.05, float(getattr(b, "dur", 0.25) or 0.25))
    return ch / (ch.sum() or 1.0)


def semitone_shift(a_ch, t_ch, shifts=range(-5, 3)):
    """Shift k (semitones) that makes the tab's profile match the audio's:
    audio pitch class = tab pitch class + k. Returns (k, corr_k, corr_0)."""
    def corr(a, b):
        a, b = a - a.mean(), b - b.mean()
        return float((a * b).sum() / (math.sqrt((a * a).sum() * (b * b).sum()) or 1.0))
    scores = {k: corr(a_ch, np.roll(t_ch, k)) for k in shifts}
    best = max(scores, key=scores.get)
    return best, scores[best], scores[0], scores


WIN = 1.0      # seconds per comparison window for the aligned check


def audio_chroma_windows(mids, wts, frames, cents, n_win):
    """12-bin chroma per WIN-second window of the recording."""
    w = (frames * HOP / SR / WIN).astype(np.int64)
    pc = np.round(mids - cents / 100.0).astype(np.int64) % 12
    ok = w < n_win
    M = np.zeros((n_win, 12))
    np.add.at(M, (w[ok], pc[ok]), np.sqrt(wts[ok]))
    return M


def tab_chroma_windows(notes, n_win):
    """notes: (time_in_recording, midi_pitch, duration). 12-bin chroma per window."""
    M = np.zeros((n_win, 12))
    for t, midi, dur in notes:
        a = int(t / WIN)
        b = int((t + max(0.1, dur)) / WIN)
        for k in range(max(0, a), min(n_win, b + 1)):
            M[k, int(midi) % 12] += 1.0
    return M


def aligned_shift(A, T, shifts=range(-5, 3)):
    """Compare the tab with the recording window by window (both already on
    the recording's timeline). For each shift k, the mean correlation between
    the audio's chroma and the tab's chroma moved by k semitones, over the
    windows where the tab plays. Unlike a whole-song key profile this can't
    be fooled by a fourth/fifth (the chords have to line up in time).
    Returns (best_k, score_best, score_0, scores)."""
    use = (T.sum(1) > 0) & (A.sum(1) > 0)
    if use.sum() < 8:
        return 0, 0.0, 0.0, {}
    A = A[use]; T = T[use]
    A = A - A.mean(1, keepdims=True)
    A /= (np.linalg.norm(A, axis=1, keepdims=True) + 1e-9)
    scores = {}
    for k in shifts:
        Tk = np.roll(T, k, axis=1)
        Tk = Tk - Tk.mean(1, keepdims=True)
        Tk /= (np.linalg.norm(Tk, axis=1, keepdims=True) + 1e-9)
        scores[k] = float((A * Tk).sum(1).mean())
    best = max(scores, key=scores.get)
    return best, scores[best], scores[0], scores


def analyze(audio_path, ffmpeg, start=None, dur=None):
    """Audio only: cents off A440 and the chroma profile."""
    x = _decode(audio_path, ffmpeg, start, dur)
    mids, wts = spectral_peaks(x)
    frames = spectral_peaks.frames
    cents, conf = estimate_cents(mids, wts)
    n_win = int(len(x) / SR / WIN) + 1
    nfr = int(frames.max()) + 1 if len(frames) else 1
    C = np.zeros((nfr, 12))
    np.add.at(C, (frames, np.round(mids - cents / 100.0).astype(np.int64) % 12), np.sqrt(wts))
    return {"cents": cents, "cents_conf": conf, "chroma": audio_chroma(mids, wts, cents),
            "windows": audio_chroma_windows(mids, wts, frames, cents, n_win), "n_win": n_win,
            # frame-level chroma: frame i is centred at i*hop + cen seconds
            "C": C, "hop": HOP / SR, "cen": NFFT / 2.0 / SR}


def tab_notes(gp, track_indices):
    """(time from bar 1, sounding midi pitch, duration) for every note of the
    given tracks, with the tuning as written in the tab."""
    out = []
    for ti in track_indices:
        try:
            tun = getattr(gp, "raw_tuning", gp.tuning)(ti)
            capo = gp.capo(ti)
            beats, _ = gp.track_beats(ti, 0.0)
        except Exception:
            continue
        for b in beats:
            for n in getattr(b, "notes", []):
                try:
                    out.append((float(b.start), tun[n.string] + n.fret + capo,
                                float(getattr(b, "dur", 0.25) or 0.25)))
                except Exception:
                    continue
    out.sort()
    return out


# When to act (checked against 334 official Rocksmith songs):
#  * true tuning only when the recording is clearly 8+ cents off and the
#    estimate is clear (clarity >= 1.8). Below that, Rocksmith's charts stay
#    at A440 (the in-game tuner tolerates a few cents) - a 3-cent rule would
#    have retuned a third of the songs Ubisoft left at A440;
#  * a semitone shift only when, lined up with the recording, the tab moved
#    by k semitones matches the harmony far better than as written (margin
#    0.3): that found all 51 Eb/D/C#/... songs re-written in E standard with
#    no wrong shifts on correctly-tuned tabs.
CENTS_MIN, CLARITY_MIN = 8.0, 1.8
SHIFT_MARGIN = 0.3


def detect(audio_path, gp, track_indices, ffmpeg, log=print, align=None, analysis=None):
    """Full check against a tab. align = (bar1_seconds, bpm_scale) from
    autosync (needed for the reliable, time-aligned semitone check).
    Returns {cents, a4, shift, cents_conf, ...}; shift is 0 unless the
    recording clearly sits whole semitones away from the tab."""
    r = analysis or analyze(audio_path, ffmpeg)
    notes = tab_notes(gp, track_indices)
    shift = 0
    k = 0
    score_k = score_0 = 0.0
    if align is not None and notes:
        off, sc = align
        rec = [(off + t / sc, m, d / sc) for t, m, d in notes]
        T = tab_chroma_windows(rec, r["n_win"])
        k, score_k, score_0, _ = aligned_shift(r["windows"], T)
        if k != 0 and score_k >= 0.3 and score_k - score_0 >= SHIFT_MARGIN:
            shift = k
    elif notes:
        # no alignment: whole-song key profile, very strict
        tch = np.zeros(12)
        for t, m, d in notes:
            tch[int(m) % 12] += d
        tch /= tch.sum() or 1.0
        k, score_k, score_0, _ = semitone_shift(r["chroma"], tch)
        if k != 0 and score_k >= 0.7 and score_k - score_0 >= 0.4:
            shift = k
    raw = r["cents"]
    cents = raw if abs(raw) >= CENTS_MIN and r["cents_conf"] >= CLARITY_MIN else 0.0
    a4 = round(440.0 * 2 ** (cents / 1200.0), 2)
    log(f"  [tuning] recording is {raw:+.1f} cents from A440 (clarity {r['cents_conf']:.1f}); "
        f"tab-vs-recording harmony {score_0:.2f} as written"
        + (f", {score_k:.2f} shifted {k:+d} semitone(s)" if k != 0 else ""))
    return {"cents": round(cents, 1), "raw_cents": round(raw, 1), "a4": a4, "shift": shift,
            "cents_conf": r["cents_conf"], "shift_corr": score_k, "corr0": score_0, "best_k": k}
