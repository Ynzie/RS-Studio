"""autosync.py - line a Guitar Pro tab up with the real recording automatically.

Finds where bar 1 of the tab falls in the audio (the Sync page's track offset)
and, optionally, a small BPM scale correction, by matching the tab's note
onsets against the onsets heard in the audio:

  1. decode the audio (ffmpeg -> mono 22.05 kHz) and build an onset-strength
     envelope (spectral flux on a log spectrogram, ~43 frames/s);
  2. take every note start from the tab's guitar/bass tracks;
  3. slide the tab's onset pattern along the envelope (FFT cross-correlation)
     and keep the offset where the most tab notes land on audio onsets.

Onset matching pins the timing within a beat very precisely; because music
repeats, which beat/bar is right is decided by your current offset (if
you've lined it up roughly) or by checking the tab's harmony against the
recording's (truetune.py chroma). The BPM scale, if asked
for, is chosen by how well the whole song lines up. Needs numpy.
"""
import subprocess

import numpy as np

SR = 22050
HOP = 512
NFFT = 2048
FPS = SR / HOP
# Each STFT frame is centred half a window after its start, so an onset shows
# up in the envelope about this much "early" - add it back to every offset.
FRAME_DELAY = NFFT / (2.0 * SR)
CREATE_NO_WINDOW = 0x08000000 if __import__("os").name == "nt" else 0


def _decode(audio_path, ffmpeg):
    r = subprocess.run([ffmpeg, "-v", "error", "-i", audio_path, "-ac", "1", "-ar", str(SR),
                        "-f", "s16le", "-"], capture_output=True, timeout=600,
                       creationflags=CREATE_NO_WINDOW)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("ffmpeg couldn't decode the audio: " +
                           (r.stderr or b"").decode("utf-8", "replace")[-200:])
    return np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0


_LAST_RMS = {}


def onset_envelope(audio_path, ffmpeg):
    """Onset strength per frame (z-scored), frames at FPS per second."""
    x = _decode(audio_path, ffmpeg)
    # loudness per frame, kept for music_start()
    nfr = len(x) // HOP
    _LAST_RMS["rms"] = np.sqrt(np.mean(x[:nfr * HOP].reshape(nfr, HOP) ** 2, axis=1) + 1e-12)
    if len(x) < NFFT * 4:
        raise RuntimeError("audio is too short")
    n = 1 + (len(x) - NFFT) // HOP
    win = np.hanning(NFFT).astype(np.float32)
    env = np.zeros(n, dtype=np.float32)
    prev = None
    # chunked STFT so a long song doesn't need a huge matrix at once
    for start in range(0, n, 2048):
        idx = np.arange(start, min(n, start + 2048))
        frames = np.lib.stride_tricks.as_strided(
            x[idx[0] * HOP:], shape=(len(idx), NFFT), strides=(HOP * 4, 4))
        mag = np.abs(np.fft.rfft(frames * win, axis=1))[:, 2:700]   # ~20 Hz - 7.5 kHz
        logm = np.log1p(100.0 * mag)
        if prev is None:
            prev = logm[:1]
        d = np.diff(np.vstack([prev, logm]), axis=0)
        env[idx] = np.maximum(d, 0).sum(axis=1)
        prev = logm[-1:]
    # remove the slowly varying loudness so quiet and loud parts count alike
    k = int(FPS * 0.5) | 1
    padded = np.pad(env, k // 2, mode="edge")      # no fake onsets at the file edges
    local = np.convolve(padded, np.ones(k) / k, mode="valid")
    env = np.maximum(env - local, 0)
    env = np.convolve(env, np.array([0.25, 0.5, 1.0, 0.5, 0.25]), mode="same")  # +/- ~45 ms tolerance
    sd = env.std() or 1.0
    return (env - env.mean()) / sd


def chart_onsets(gp, track_indices, convert_track):
    """Unique note-start times (seconds from bar 1) over the given tracks."""
    ts = set()
    for ti in track_indices:
        try:
            notes, _, _ = convert_track(gp, ti, 0.0)
        except Exception:
            continue
        for n in notes:
            ts.add(round(n.time, 2))
    return np.array(sorted(ts), dtype=np.float64)


def _scores(env, frames, max_lag):
    """score[lag] = mean envelope at (onset frames + lag), lag in 0..max_lag."""
    L = int(frames.max()) + 1
    train = np.zeros(L, dtype=np.float32)
    np.add.at(train, frames, 1.0)
    size = 1
    while size < len(env) + L:
        size *= 2
    corr = np.fft.irfft(np.fft.rfft(env, size) * np.conj(np.fft.rfft(train, size)), size)
    return corr[:max_lag + 1] / max(1, len(frames))


def _peaks(sc, min_sep):
    """Local maxima of sc, at least min_sep frames apart, strongest first."""
    order = np.argsort(sc)[::-1]
    picks = []
    for l in order[:4000]:
        if all(abs(int(l) - p) >= min_sep for p in picks):
            picks.append(int(l))
        if len(picks) >= 40:
            break
    return picks


def _refine(sc, lag):
    if 0 < lag < len(sc) - 1:
        a, b, c = sc[lag - 1], sc[lag], sc[lag + 1]
        den = a - 2 * b + c
        return lag + (0.5 * (a - c) / den if den else 0.0)
    return float(lag)


def music_start(env=None):
    """Where the music begins: the first moment the audio gets within ~16 dB of
    its loud parts (from the loudness measured in onset_envelope())."""
    rms = _LAST_RMS.get("rms")
    if rms is None or not len(rms):
        return 0.0
    above = np.nonzero(rms > 0.15 * float(np.percentile(rms, 95)))[0]
    return float(above[0] * HOP / SR) if len(above) else 0.0


def _chroma_fit(C, notes, offset, scale, hop, cen, shifts=(0,)):
    """How well the tab's notes match the recording's harmony at this
    alignment: mean correlation between the tab's pitch classes and the
    audio's chroma, frame by frame, over the frames where the tab plays (best
    over `shifts`, in case the tab is written a semitone or two off).
    C: (frames, 12) chroma of the recording (truetune.analyze()["C"]);
    notes: (N, 3) array of (time from bar 1, midi pitch, duration)."""
    n = len(C)
    a = np.floor((notes[:, 0] / scale + offset - cen) / hop).astype(np.int64)
    b = np.floor((notes[:, 0] / scale + offset - cen + np.maximum(0.1, notes[:, 2] / scale)) / hop).astype(np.int64)
    # notes that would land before/after the recording count as misses, so a
    # shifted alignment can't win by pushing the parts that don't fit off the end
    inside = float(np.mean((a >= 0) & (a < n)))
    a = np.clip(a, 0, n); b = np.clip(b, -1, n - 1)
    ln = np.maximum(0, b - a + 1)
    keep = ln > 0
    if keep.sum() < 10:
        return -1.0
    rows = np.repeat(a[keep], ln[keep]) + (np.arange(ln[keep].sum()) - np.repeat(np.cumsum(ln[keep]) - ln[keep], ln[keep]))
    cols = np.repeat((notes[keep, 1].astype(np.int64)) % 12, ln[keep])
    T = np.zeros((n, 12))
    np.add.at(T, (rows, cols), 1.0)
    use = T.sum(1) > 0
    if use.sum() < 20:
        return -1.0
    X = C[use] - C[use].mean(1, keepdims=True)
    X /= np.linalg.norm(X, axis=1, keepdims=True) + 1e-9
    best = -1.0
    for k in shifts:
        Y = np.roll(T[use], k, axis=1)
        Y = Y - Y.mean(1, keepdims=True)
        Y /= np.linalg.norm(Y, axis=1, keepdims=True) + 1e-9
        best = max(best, float((X * Y).sum(1).mean()))
    return best * inside


def align(env, onsets, audio_dur, scales=(1.0,), bar_len=None, beat_len=None, current=None,
          max_offset=None, chroma=None, notes=None, hop=None, cen=None):
    """Best (offset_seconds, scale, confidence) for bar 1 of the tab.

    Matching note onsets nails the timing WITHIN a beat very precisely, but
    music repeats, so offsets a beat or a bar apart can score almost the same.
      * current given (you already lined it up roughly by ear): only offsets
        within half a beat of it are considered - a precise snap;
      * with the recording's chroma and the tab's pitches: every strong onset
        match is checked against the harmony (do the tab's chords line up with
        the chords heard?) and the best one wins, then fine-tuned within a
        beat the same way. Tested on 334 official Rocksmith songs: right to
        50 ms on ~87%, versus ~46% picking by onsets alone;
      * otherwise: the strongest onset match.
    confidence is a z-score; above ~2.5 is a real match."""
    if len(onsets) < 8:
        raise RuntimeError("the tab has too few notes to line up")
    if max_offset is None:
        max_offset = max(5.0, audio_dur - min(audio_dur * 0.5, onsets[-1] * 0.5))
    max_lag = max(1, min(len(env) - 1, int(max_offset * FPS)))
    use_chroma = chroma is not None and notes is not None and len(notes) >= 10
    if use_chroma:
        notes = np.asarray(notes, dtype=float)
        shifts = tuple(range(-5, 3))
        if len(scales) > 1 and current is None:
            # the tempo is chosen on note onsets alone (fast); the harmony check
            # then only runs at that tempo
            s_best = align(env, onsets, audio_dur, scales, bar_len, beat_len, None, max_offset)[1]
            scales = (s_best,)
    best = None
    for s in scales:
        on = onsets / s
        fr = np.round((on - on[0]) * FPS).astype(np.int64)
        sc = _scores(env, fr, max_lag)
        z = (sc - np.median(sc)) / (sc.std() or 1.0)
        bl = (bar_len / s) if bar_len else 2.0
        btl = (beat_len / s) if beat_len else bl / 4.0

        def off_of(l):
            return _refine(sc, l) / FPS - on[0] + FRAME_DELAY

        if current is not None:
            c = int(round((current - FRAME_DELAY + on[0]) * FPS))
            w = max(2, int(0.5 * btl * FPS))
            lo, hi = max(0, c - w), min(len(sc) - 1, c + w)
            lag = lo + int(np.argmax(sc[lo:hi + 1]))
            fit = float(z[lag])
        elif use_chroma:
            peaks = _peaks(sc, max(2, int(0.25 * bl * FPS)))
            top = z[peaks[0]]
            cands = {p for p in peaks if z[p] >= top - 3.5}
            # plus every beat across the search range, in step with the best
            # onset match: steady strumming makes the onset peaks nearly equal
            # everywhere, so the harmony has to pick among all of them
            beat_f = btl * FPS
            p0 = peaks[0]
            for k in range(-int(p0 / beat_f), int((len(sc) - 1 - p0) / beat_f) + 1):
                c = int(round(p0 + k * beat_f))
                lo, hi = max(0, c - 2), min(len(sc) - 1, c + 2)
                if hi >= lo:
                    cands.add(lo + int(np.argmax(sc[lo:hi + 1])))
            scored = [(_chroma_fit(chroma, notes, off_of(p), s, hop, cen, shifts) + 0.02 * z[p], p)
                      for p in cands]
            fit, lag = max(scored)
            # fine-tune within a beat: onset peaks around it, checked the same way
            w = int(0.75 * btl * FPS)
            lo = max(0, lag - w)
            local = [lo + q for q in _peaks(sc[lo:lag + w + 1], 2)][:6]
            for p in local:
                v = _chroma_fit(chroma, notes, off_of(p), s, hop, cen, shifts) + 0.02 * z[p]
                if v > fit:
                    fit, lag = v, p
        else:
            lag = int(np.argmax(sc))
            fit = float(z[lag])
        offset = off_of(lag)
        # the tempo (scale) is judged on the whole song's note onsets - the
        # harmony check is too coarse to tell 0.5% tempo differences apart
        allf = np.round((on + offset - FRAME_DELAY) * FPS).astype(np.int64)
        allf = allf[(allf >= 0) & (allf < len(env))]
        full = float(env[allf].mean()) if len(allf) else -1e9
        cand = (full if len(scales) > 1 else fit, offset, s, float(z[lag]))
        if best is None or cand[0] > best[0]:
            best = cand
    _, offset, s, conf = best
    return float(offset), float(s), float(conf)


def auto_align(audio_path, gp, track_indices, convert_track, ffmpeg, fit_tempo=False,
               current=None, scale=1.0, log=print, analysis=None):
    """Used by the Sync page. Returns (offset, scale, confidence).
    fit_tempo also searches BPM scales 0.96-1.04; otherwise `scale` (the Sync
    page's current BPM scale) is used as is. analysis = truetune.analyze() of
    the same recording (computed here if not given) - its chroma lets the
    tab's harmony pick the right beat/bar."""
    env = onset_envelope(audio_path, ffmpeg)
    chroma = notes = hop = cen = None
    if current is None:
        try:
            import truetune
            if analysis is None:
                analysis = truetune.analyze(audio_path, ffmpeg)
            notes = truetune.tab_notes(gp, track_indices)
            chroma, hop, cen = analysis["C"], analysis["hop"], analysis["cen"]
        except Exception as ex:
            log(f"  [autosync] harmony check unavailable ({ex}) - using note onsets only")
            chroma = notes = None
    audio_dur = len(env) / FPS
    onsets = chart_onsets(gp, track_indices, convert_track)
    bt, _ = gp.bar_times(0.0)
    bar_len = bt[0][1] * 60.0 / bt[0][2] if bt else 2.0
    try:
        n, d = gp.time_sig(gp.masterbars[0])
        beat_len = bar_len / max(1, n)
    except Exception:
        beat_len = bar_len / 4.0
    scales = tuple(np.round(np.arange(0.96, 1.0401, 0.0025), 4)) if fit_tempo else (float(scale or 1.0),)
    off, s, z = align(env, onsets, audio_dur, scales, bar_len=bar_len, beat_len=beat_len,
                      current=current, chroma=chroma, notes=notes, hop=hop, cen=cen)
    log(f"  [autosync] bar 1 at {off:.3f}s, BPM scale x{s:.4f}, match strength {z:.1f}")
    return off, s, z
