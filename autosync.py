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
# patch_autosync_cal_v1: on 334 official songs the line-up lands bar 1 a
# median 14 ms early (spread about +-5 ms) - added back to every result.
CALIBRATION = 0.014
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
    return _envelope(_decode(audio_path, ffmpeg))


def _envelope(x):
    """onset_envelope() of decoded mono samples at SR."""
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
    # a pickup bar 1 isn't a whole bar: use bar 2's metre
    _q = bt[1][1] if (len(bt) > 1 and bt[1][1] > bt[0][1] + 1e-6) else (bt[0][1] if bt else 4.0)
    bar_len = _q * 60.0 / bt[0][2] if bt else 2.0
    try:
        n, d = gp.time_sig(gp.masterbars[1 if (len(bt) > 1 and bt[1][1] > bt[0][1] + 1e-6) else 0])
        beat_len = bar_len / max(1, n)
    except Exception:
        beat_len = bar_len / 4.0
    scales = tuple(np.round(np.arange(0.96, 1.0401, 0.0025), 4)) if fit_tempo else (float(scale or 1.0),)
    off, s, z = align(env, onsets, audio_dur, scales, bar_len=bar_len, beat_len=beat_len,
                      current=current, chroma=chroma, notes=notes, hop=hop, cen=cen)
    off = off + CALIBRATION
    log(f"  [autosync] bar 1 at {off:.3f}s, BPM scale x{s:.4f}, match strength {z:.1f}")
    return off, s, z


# ---------------------------------------------------------------- tempo follow
# patch_follow_v1: a band that didn't record to a click speeds up and slows
# down; a tab has one steady tempo (or a few marks). Lined up as a whole, such
# a song drifts seconds out of sync. follow_tempo() finds where every bar of
# the tab starts in the recording instead, from the split guitar and bass
# (note onsets + which pitches sound), with the tempo allowed to change only
# smoothly from bar to bar. Checked against 6 songs charted by hand (CF staff
# beat maps): songs recorded to a click keep the steady line-up (it's already
# within ~10 ms); for the 4 without one, bars land a median ~15-20 ms from the
# hand-made beat map instead of 0.2-2 s.
FOLLOW_WIN = 4.0        # how far (s) a bar may sit from the steady line-up
FOLLOW_RATIOS = (0.8, 1.25, 31)   # bar length vs the tab's, searched
FOLLOW_TEMPO_W = 5.0    # cost of a bar's tempo differing from the tab's
FOLLOW_SMOOTH_W = 3000.0  # cost of the tempo changing from one bar to the next
FOLLOW_MIN_GAIN = 0.4   # how much better the followed timing must fit (onset strength)


def _mono(paths, ffmpeg):
    x = None
    for p in paths:
        y = _decode(p, ffmpeg)
        if x is None:
            x = y.copy()
        else:
            n = min(len(x), len(y))
            x = x[:n] + y[:n]
    return x


def _chroma(x):
    """Frame chroma (unit length per frame) of decoded mono samples, with the
    recording's own tuning taken out; (C, hop, centre offset) in seconds."""
    import truetune
    mids, wts = truetune.spectral_peaks(x)
    frames = truetune.spectral_peaks.frames
    cents, _conf = truetune.estimate_cents(mids, wts)
    nfr = int(frames.max()) + 1 if len(frames) else 1
    C = np.zeros((nfr, 12))
    np.add.at(C, (frames, np.round(mids - cents / 100.0).astype(np.int64) % 12), np.sqrt(wts))
    C /= (np.linalg.norm(C, axis=1, keepdims=True) + 1e-9)
    return C, truetune.HOP / truetune.SR, truetune.NFFT / 2.0 / truetune.SR


def _bar_notes(gp, tracks, scale):
    """Per played bar: [(place in bar 0..1, pitch class, length in bars)], plus
    each bar's start (s after bar 1) and length at the steady line-up."""
    import truetune
    bt, _ = gp.bar_times(0.0, bpm_scale=scale)
    st = np.array([b[0] for b in bt])
    du = np.array([b[1] * 60.0 / b[2] for b in bt])
    per = [[] for _ in bt]
    for t, p, d in truetune.tab_notes(gp, tracks):
        t = t / scale
        b = int(np.searchsorted(st, t + 1e-6) - 1)
        if 0 <= b < len(bt):
            per[b].append(((t - st[b]) / du[b], int(p) % 12, (d / scale) / du[b]))
    return st, du, per


def _bar_scores(env, C, hop, cen, notes, T0, D):
    """How well a bar's notes fit the recording for every start in T0 and
    length in D: onset strength + pitch-class presence, each z-scored."""
    fr = np.array([x[0] for x in notes]); pc = np.array([x[1] for x in notes])
    dd = np.array([x[2] for x in notes])
    T = T0[:, None, None] + fr[None, None, :] * D[None, :, None]
    fi = np.clip(np.rint((T - FRAME_DELAY) * FPS).astype(int), 0, len(env) - 1)
    e = env[fi].mean(-1)
    cs = 0.0
    for k in range(3):
        Tk = T + np.minimum(dd[None, None, :] * D[None, :, None], 0.4) * (k + 0.5) / 3
        ci = np.clip(np.rint((Tk - cen) / hop).astype(int), 0, len(C) - 1)
        cs = cs + C[ci, np.broadcast_to(pc, Tk.shape)].mean(-1)
    z = lambda v: (v - v.mean()) / (v.std() + 1e-9)
    return z(e) + z(cs)


def _onset_fit(env, per, starts, ends):
    vals = []
    for b, notes in enumerate(per):
        if not notes:
            continue
        fr = np.array([x[0] for x in notes])
        T = starts[b] + fr * (ends[b] - starts[b])
        vals.append(env[np.clip(np.rint((T - FRAME_DELAY) * FPS).astype(int), 0, len(env) - 1)].mean())
    return float(np.mean(vals)) if vals else 0.0


def follow_tempo(stem_paths, gp, tracks, offset, scale, ffmpeg, log=print):
    """Bar start times from the recording. stem_paths: the split guitar and
    bass (notecheck.ensure_stems). offset/scale: the steady line-up (bar 1 in
    seconds, BPM scale). Returns (bar1, warp) - warp[i] = where played bar i
    starts, seconds after bar1, one extra entry for the end of the last bar -
    or None when the steady line-up fits the recording as well (a song
    recorded to a click), or there's nothing to go on."""
    old_warp = getattr(gp, "warp", None)
    gp.warp = None
    try:
        st, du, per = _bar_notes(gp, tracks, scale)
    finally:
        gp.warp = old_warp
    if len(du) < 4 or sum(1 for p in per if p) < 4:
        return None
    x = _mono(stem_paths, ffmpeg)
    env = _envelope(x)
    C, hop, cen = _chroma(x)
    del x
    nb = len(du)
    W = int(FOLLOW_WIN * FPS)
    offs = np.arange(-W, W + 1)
    S = len(offs)
    lo, hi, nr = FOLLOW_RATIOS
    lr = np.linspace(np.log(lo), np.log(hi), nr)
    rs = np.exp(lr)
    pen2 = FOLLOW_SMOOTH_W * (lr[None, :] - lr[:, None]) ** 2
    pred = offset + st
    rng = np.random.default_rng(0)
    cost = np.zeros((S, nr))
    back = []
    for b in range(nb):
        t0 = pred[b] + offs / FPS
        d = du[b] * rs
        notes = per[b]
        if len(notes) > 32:
            notes = [notes[i] for i in sorted(rng.choice(len(notes), 32, replace=False))]
        sc = _bar_scores(env, C, hop, cen, notes, t0, d) if notes else np.zeros((S, nr))
        if b == 0:
            M = np.zeros((S, nr)); A = np.zeros((S, nr), dtype=int)
        else:
            X = cost[:, :, None] - pen2[None, :, :]
            A = np.argmax(X, axis=1)
            M = np.take_along_axis(X, A[:, None, :], 1)[:, 0, :]
        tot = M + sc - FOLLOW_TEMPO_W * lr[None, :] ** 2
        nxt = pred[b] + du[b] if b + 1 >= nb else pred[b + 1]
        k = np.rint((t0[:, None] + d[None, :] - nxt) * FPS).astype(int) + W
        ok = (k >= 0) & (k < S)
        ss, rr = np.nonzero(ok)
        key = k[ok] * nr + rr
        vv = tot[ok]
        order = np.lexsort((vv, key))
        last = np.r_[key[order][1:] != key[order][:-1], True]
        sel = order[last]
        new = np.full(S * nr, -np.inf); arg = np.full(S * nr, -1)
        new[key[sel]] = vv[sel]
        arg[key[sel]] = ss[sel] * nr + A[ss[sel], rr[sel]]
        back.append(arg)
        cost = new.reshape(S, nr)
    s, r = divmod(int(np.argmax(cost)), nr)
    end = pred[-1] + du[-1] + offs[s] / FPS
    out = np.zeros(nb)
    for b in range(nb - 1, -1, -1):
        a = int(back[b][s * nr + r])
        if a < 0:
            return None
        s0, rp = divmod(a, nr)
        out[b] = pred[b] + offs[s0] / FPS
        s, r = s0, rp
    # smooth out the frame-by-frame steps (+-1 bar)
    o = out - pred
    o = np.array([o[max(0, i - 1): i + 2].mean() for i in range(nb)])
    out = pred + o
    ends = np.r_[out[1:], end]
    steady_ends = np.r_[pred[1:], pred[-1] + du[-1]]
    fit_steady = _onset_fit(env, per, pred, steady_ends)
    fit_follow = _onset_fit(env, per, out, ends)
    drift = float(np.max(np.abs(o)))
    log(f"  [sync] following the recording's tempo: bars fit {fit_follow:.2f} vs "
        f"{fit_steady:.2f} at a steady tempo (bars up to {drift:.2f}s apart)")
    if fit_follow - fit_steady < FOLLOW_MIN_GAIN:
        return None
    bar1 = float(out[0])
    warp = [float(t - bar1) for t in out] + [float(end - bar1)]
    if any(b <= a for a, b in zip(warp, warp[1:])):
        return None
    return bar1, warp
