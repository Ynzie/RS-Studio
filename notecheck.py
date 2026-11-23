"""Note check: the tab against the recording.

RS Studio splits the recording into instruments (demucs, run in the separate
Python the AI Timestamps use) and listens to the bass and guitar on their own
at every note of the tab:

  * a note the recording plays at another pitch      -> the fret is corrected
  * a note the recording doesn't play                -> it is taken out
  * a note the recording plays where the tab rests   -> it is added (bass)
  * bars where the guitars are silent                -> their notes are taken out

Only clear cases are changed, each one is listed on the Editor page and can be
switched off there. Everything is numpy-only so it runs inside the .exe; the
separation itself runs out of process (see ensure_stems).
"""
import bisect
import hashlib
import json
import math
import os
import subprocess
import sys
import wave

import numpy as np

NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
VERSION = 7


# ───────────────────────────── audio helpers ─────────────────────────────
def load_mono(path):
    """(sample rate, float32 mono) from a 16/24/32-bit PCM wav."""
    with wave.open(path, "rb") as w:
        sr, ch, sw, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    if sw == 2:
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 4:
        x = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    elif sw == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        x = ((v ^ 0x800000) - 0x800000).astype(np.float32) / 8388608.0
    else:
        raise ValueError("unsupported wav sample width")
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return sr, x


class Stem:
    """One instrument of the recording, with what the check asks of it."""

    def __init__(self, sr, x):
        self.sr, self.x = sr, x
        self.nfft = 1 << 16
        self.df = sr / self.nfft

    def seg(self, t0, t1):
        a, b = max(0, int(t0 * self.sr)), min(len(self.x), int(t1 * self.sr))
        return self.x[a:b]

    def level(self, t0, t1):
        s = self.seg(t0, t1)
        if len(s) < 16:
            return -120.0
        return 20.0 * math.log10(float(np.sqrt(np.mean(s * s))) + 1e-9)

    def spectrum(self, t0, t1):
        s = self.seg(t0, t1)
        if len(s) < 256:
            return None
        s = s[: self.nfft]
        return np.abs(np.fft.rfft(s * np.hanning(len(s)), self.nfft))

    def salience(self, S, lo, hi, nharm):
        """{midi: score} - how strongly each pitch's harmonics stand out."""
        out = {}
        for m in range(lo, hi + 1):
            f = 440.0 * 2.0 ** ((m - 69) / 12.0)
            tot = 0.0
            for h in range(1, nharm + 1):
                fh = f * h
                if fh > self.sr / 2 - 50:
                    break
                i = int(round(fh / self.df))
                w = max(2, int(round(fh * 0.012 / self.df)))
                tot += float(S[max(0, i - w): i + w + 1].max()) / math.sqrt(h)
            out[m] = tot
        return out


def find_peaks(st, S, fmin, fmax, rel=0.10):
    """[(frequency, size)] of the spectrum's peaks between fmin and fmax, the
    frequency read between the bins (a short note's peak is wide, but its top
    is in the right place)."""
    a, b = max(2, int(fmin / st.df)), min(len(S) - 2, int(fmax / st.df))
    P = S[a:b]
    if len(P) < 8:
        return []
    top = float(P.max())
    if top <= 0:
        return []
    idx = np.where((P[1:-1] > P[:-2]) & (P[1:-1] >= P[2:]) & (P[1:-1] >= rel * top))[0] + 1
    out = []
    for i in idx:
        y0, y1, y2 = float(P[i - 1]), float(P[i]), float(P[i + 1])
        d = y0 - 2.0 * y1 + y2
        off = 0.5 * (y0 - y2) / d if d != 0 else 0.0
        out.append(((a + i + off) * st.df, y1))
    return out


def peak_salience(peaks, lo, hi, nharm, cents=40.0):
    """{midi: score}: each peak counts for the notes it is a harmonic of, by
    how well in tune it is with them."""
    out = {}
    for m in range(lo, hi + 1):
        f0 = 440.0 * 2.0 ** ((m - 69) / 12.0)
        tot = 0.0
        for f, a in peaks:
            h = int(round(f / f0))
            if h < 1 or h > nharm:
                continue
            c = 1200.0 * math.log2(f / (h * f0))
            tot += a * math.exp(-0.5 * (c / cents) ** 2) / math.sqrt(h)
        out[m] = tot
    return out


def pitch_classes(sal):
    """{pitch class: best score over the octaves}"""
    pc = {}
    for m, v in sal.items():
        if v > pc.get(m % 12, 0.0):
            pc[m % 12] = v
    return pc


# ───────────────────────────── the check itself ─────────────────────────────
def _covered(peaks, midi, cents=45.0):
    """Share of the peaks (by size) that are harmonics of this note."""
    f0 = 440.0 * 2.0 ** ((midi - 69) / 12.0)
    tot = hit = 0.0
    for f, a in peaks:
        tot += a
        h = int(round(f / f0))
        if h >= 1 and abs(1200.0 * math.log2(f / (h * f0))) <= cents:
            hit += a
    return hit / tot if tot > 0 else 0.0


def harmonicity(peaks, pc, lo):
    """How much of what sounds belongs to one note of pitch class `pc` (taken
    at its lowest octave, whose harmonics include the higher octaves'). A real
    note scores high; a thump, a muted hit or two notes at once don't."""
    m0 = next(m for m in range(lo, lo + 12) if m % 12 == pc)
    return _covered(peaks, m0)


def _has_peak(peaks, f, cents=45.0, rel=0.0, top=1.0):
    return any(abs(1200.0 * math.log2(pf / f)) <= cents and a >= rel * top for pf, a in peaks)


def _note_absent(m, midi):
    """The tab's exact note is not sounding: neither its fundamental nor its
    octave harmonic is among the peaks. (Another note a third, fourth or
    fifth away shares its higher harmonics with it, never these two.)"""
    peaks = m["peaks"]
    if not peaks:
        return False
    top = max(a for _f, a in peaks)
    f0 = 440.0 * 2.0 ** ((midi - 69) / 12.0)
    if f0 >= 52.0 and _has_peak(peaks, f0, rel=0.05, top=top):
        return False
    return not _has_peak(peaks, 2.0 * f0, rel=0.05, top=top)


def _pick_octave(m, pc, lo, hi, near):
    """The octave of pitch class `pc` that is sounding. An octave counts when
    its own fundamental is among the peaks (for the lowest notes, whose
    fundamental is too low to place, its third harmonic); of the ones that
    score about as well as the best, the one nearest the tab's note. None
    when that is more than an octave away - then it isn't clear what is played."""
    peaks, sal = m["peaks"], m["sal"]
    if not peaks:
        return None
    top = max(a for _f, a in peaks)
    ok = []
    for c in range(lo, hi + 1):
        if c % 12 != pc:
            continue
        f0 = 440.0 * 2.0 ** ((c - 69) / 12.0)
        # below 52 Hz the fundamental can't be placed: the note shows by its
        # overtones - the third, or (a bass string often gives only the even
        # ones) the second together with the fourth
        own = (_has_peak(peaks, f0, rel=0.08, top=top) if f0 >= 52.0 else
               (_has_peak(peaks, 3.0 * f0, rel=0.08, top=top)
                or (_has_peak(peaks, 2.0 * f0, rel=0.08, top=top) and _has_peak(peaks, 4.0 * f0, rel=0.05, top=top))))
        if own:
            ok.append(c)
    if not ok:
        return None
    # a third harmonic can't come from the octave above: the lowest octave
    # that has one is the note
    proven = [c for c in ok if _has_peak(peaks, 3.0 * 440.0 * 2.0 ** ((c - 69) / 12.0), rel=0.08, top=top)]
    if proven:
        pick = min(proven)
    else:
        best = max(sal.get(c, 0.0) for c in ok)
        ok = [c for c in ok if sal.get(c, 0.0) >= 0.8 * best]
        pick = min(ok, key=lambda c: abs(c - near))
    # the same note an octave lower also fits what sounds: take the octave
    # that sits where the part is played
    while pick - near > 12 and (pick - 12) in ok:
        pick -= 12
    return pick if abs(pick - near) <= 12 else None


def _own_sound(st, rival, S, t0, t1, midi):
    """Is the note in `st` this instrument's own, not another one leaking in?
    dB by which its strongest harmonic beats the same frequency in the other
    instrument's stem (None when there is no other stem)."""
    if rival is None:
        return None
    R = rival.spectrum(t0, t1)
    if R is None:
        return None
    f = 440.0 * 2.0 ** ((midi - 69) / 12.0)
    best = None
    for h in range(1, 5):
        fh = f * h
        i = int(round(fh / st.df))
        w = max(2, int(round(fh * 0.02 / st.df)))
        a = float(S[max(0, i - w): i + w + 1].max())
        if best is None or a > best[0]:
            j = int(round(fh / rival.df))
            w2 = max(2, int(round(fh * 0.02 / rival.df)))
            best = (a, float(R[max(0, j - w2): j + w2 + 1].max()))
    return 20.0 * math.log10((best[0] + 1e-9) / (best[1] + 1e-9))


LOW_HZ = 50.0     # below this a bass note's own pitch hardly sounds
VERY_LOW_HZ = 40.0  # bass notes below this: see "how well the lowest notes can be heard"
LOW_AGREE = 0.85   # Perfume 97%, Heavy Is The Crown 98%, Devil In I 73%
LOW_STATS = {}


def _hz(midi):
    return 440.0 * 2.0 ** ((midi - 69) / 12.0)


def _octaves_ring(st, S, midi, low_hz=50.0, need_db=10.0):
    """True for a low note (fundamental under low_hz) whose 2nd or 4th
    harmonic stands out in the spectrum S."""
    f = 440.0 * 2.0 ** ((midi - 69) / 12.0)
    if f >= low_hz or S is None:
        return False
    for h in (2, 4):
        fh = f * h
        i = int(round(fh / st.df))
        w = max(2, int(round(fh * 0.02 / st.df)))
        lo, hi = int(round(fh / 1.12 / st.df)), int(round(fh * 1.12 / st.df))
        if lo <= 0 or hi >= len(S):
            continue
        peak = float(S[max(0, i - w): i + w + 1].max())
        ref = float(np.median(S[lo:hi + 1])) + 1e-9
        if 20.0 * math.log10(peak / ref + 1e-12) >= need_db:
            return True
    return False


RIVAL_PROMINENCE = 12.0   # dB a pitch must stand out in the other stem


def _heard_in(rival, t0, t1, midis):
    """patch_bassleak_v1: a bass note the bass stem hears as silence can still
    be playing - high notes, tapping and chords up the neck often end up in the
    guitar stem when the recording is split. True when every pitch of the note
    stands out in that other stem (a clear peak at its fundamental or 2nd
    harmonic), so the note isn't taken out."""
    if rival is None or not midis:
        return False
    R = rival.spectrum(t0, t1)
    if R is None:
        return False
    for midi in midis:
        f = 440.0 * 2.0 ** ((midi - 69) / 12.0)
        ok = False
        for h in (1, 2):
            fh = f * h
            i = int(round(fh / rival.df))
            w = max(2, int(round(fh * 0.02 / rival.df)))
            lo, hi = int(round(fh / 1.12 / rival.df)), int(round(fh * 1.12 / rival.df))
            if hi >= len(R) or lo <= 0:
                continue
            peak = float(R[max(0, i - w): i + w + 1].max())
            ref = float(np.median(R[lo:hi + 1])) + 1e-9
            if 20.0 * math.log10(peak / ref + 1e-12) >= RIVAL_PROMINENCE:
                ok = True
                break
        if not ok:
            return False
    return True


def _place(midi, tuning, near_string, near_fret, max_fret=24):
    """(string, fret) for a pitch, as close to where the hand is as it gets."""
    best = None
    for s, open_m in enumerate(tuning):
        f = midi - open_m
        if 0 <= f <= max_fret:
            cost = (abs(f - near_fret) if near_fret is not None and f > 0 else (f * 0.5)) \
                   + (0.0 if s == near_string else 1.5) + (4.0 if f > 14 else 0.0)
            if best is None or cost < best[0]:
                best = (cost, s, f)
    return (best[1], best[2]) if best else None


def _related(a, b):
    """Pitch classes a fifth/fourth apart share harmonics."""
    return (a - b) % 12 in (5, 7)


def _measure(st, t0, t1, lo, hi, nharm):
    S = st.spectrum(t0, t1)
    if S is None:
        return None
    f_lo = 440.0 * 2.0 ** ((lo - 69) / 12.0)
    f_hi = 440.0 * 2.0 ** ((hi - 69) / 12.0)
    # (below 50 Hz a short note's peak can't be placed to the semitone - the
    # lowest bass notes are told apart by their harmonics)
    pk = find_peaks(st, S, max(50.0, f_lo * 0.9), min(st.sr / 2 - 100, f_hi * (nharm + 0.5)))
    sal = peak_salience(pk, lo, hi, nharm)
    return {"S": S, "peaks": pk, "sal": sal, "pc": pitch_classes(sal), "level": st.level(t0, t1),
            "t0": t0, "t1": t1}


def _tstr(t):
    return f"{int(t) // 60}:{t % 60:04.1f}"


RING_RATIO, RING_RANK, RING_HARM = 20.0, 5, 0.1   # "the tab's note is plainly not there"
OWN_DB = 15.0          # a note must beat the other instrument's stem by this much to count as its own
HARMONIC = 0.75        # ...and this share of what sounds must sit on its harmonics


def check_track(notes, bar_times, tuning, stem, kind="bass", label="", prefix="", rival=None,
                others=()):
    """Compare one part with its instrument in the recording.

    notes: gp2rs notes with .time in AUDIO time (convert_track(gp, ti, leadin)
    with the line-up's bar-1 time), bar_times likewise; tuning: open-string
    MIDI numbers, lowest first. Returns the changes the recording asks for:
    [{"id", "kind": "pitch"|"drop"|"add", "bar", "pos", "string", "fret",
      "new_string", "new_fret", "time", "text"}], bar counted from 1 and pos
    in 1/960 of the bar."""
    if not notes or not bar_times:
        return []
    bass = kind == "bass"
    nharm = 8 if bass else 5
    lo, hi = min(tuning) - 1, max(tuning) + (26 if bass else 26)

    def clear(m, pc, midi):
        """One clean note of this instrument, not a thump or a neighbour's spill."""
        if harmonicity(m["peaks"], pc, lo) < HARMONIC:
            return False
        own = _own_sound(stem, rival, m["S"], m["t0"], m["t1"], midi)
        return own is None or own >= OWN_DB
    bts = [b[0] for b in bar_times]

    def bar_of(t):
        return max(0, bisect.bisect_right(bts, t + 1e-4) - 1)

    def bar_len(bi):
        return bar_times[bi][1] * 60.0 / bar_times[bi][2]

    def pos_of(t, bi):
        return int(round((t - bts[bi]) / max(1e-6, bar_len(bi)) * 960))

    # what the other parts on the same instrument play (their notes are in
    # this stem too): [(start, end, pitch class)]
    spans = []
    for o_notes, o_tuning in others:
        for n in o_notes:
            if n.fret >= 0 and n.string < len(o_tuning):
                spans.append((n.time, n.time + max(getattr(n, "sustain", 0.0) or 0.0,
                                                   getattr(n, "dur", 0.0) or 0.0, 0.12),
                              (o_tuning[n.string] + n.fret) % 12))
    spans.sort()
    span_t = [x[0] for x in spans]

    def others_play(t0, t1):
        """Pitch classes the other parts sound in this window (None: nothing)."""
        if not spans:
            return None
        out = set()
        for a, b, pc in spans[max(0, bisect.bisect_left(span_t, t0 - 4.0)): bisect.bisect_right(span_t, t1)]:
            if b > t0 and a < t1:
                out.add(pc)
        return out or None

    by_t = {}
    for n in notes:
        by_t.setdefault(round(n.time, 4), []).append(n)
    times = sorted(by_t)
    ev = []                                # one row per onset
    for k, t in enumerate(times):
        grp = by_t[t]
        nxt = times[k + 1] if k + 1 < len(times) else t + 0.5
        t0, t1 = t + 0.02, min(nxt, t + 0.28) - 0.01
        row = {"t": t, "grp": grp, "nxt": nxt, "bar": bar_of(t), "m": None,
               "plain": len(grp) == 1 and not (grp[0].slide_to > 0 or grp[0].uslide_to > 0 or grp[0].bend_pts
                                               or grp[0].mute or grp[0].harmonic or grp[0].pinch
                                               or getattr(grp[0], "tap", False) or grp[0].fret < 0)}
        if t1 - t0 >= 0.07:
            row["m"] = _measure(stem, t0, t1, lo, hi, nharm)
        ev.append(row)
    lv = [r["m"]["level"] for r in ev if r["m"]]
    if len(lv) < 8:
        return []
    med = float(np.median(lv))

    # identical bars back each other up
    sig = {}
    for r in ev:
        sig.setdefault(r["bar"], []).append((pos_of(r["t"], r["bar"]),
                                             tuple(sorted((n.string, n.fret) for n in r["grp"]))))
    groups = {}
    for bi, items in sig.items():
        groups.setdefault(tuple(items), []).append(bi)
    mates = {bi: g for g in groups.values() for bi in g}

    props = []                             # proposals before the vote
    # guitars play soft and loud, so one quiet note proves nothing: only a
    # whole bar with next to nothing in it counts as "not played"
    dead_bars = set()
    if not bass:
        per_bar = {}
        for r in ev:
            if r["m"]:
                per_bar.setdefault(r["bar"], []).append(r["m"]["level"])
        dead_bars = {b for b, v in per_bar.items() if len(v) >= 2 and max(v) <= med - 30.0}
        # ...and a bar where the guitars are faint, the tab's notes can't be
        # made out and the bass is louder than them on those very notes is
        # offered as "maybe they rest here"
        faint = {}
        for r in ev:
            m = r["m"]
            if not m or r["bar"] in dead_bars:
                continue
            exps = [tuning[n.string] + n.fret for n in r["grp"] if n.fret >= 0]
            if not exps:
                continue
            order = sorted(m["pc"], key=m["pc"].get, reverse=True)
            own = _own_sound(stem, rival, m["S"], m["t0"], m["t1"], min(exps))
            faint.setdefault(r["bar"], []).append((m["level"], min(order.index(e % 12) for e in exps) < 3,
                                                   own if own is not None else 0.0))
        maybe_rest = {b for b, v in faint.items()
                      if len(v) >= 4 and float(np.mean([x[0] for x in v])) <= med - 12.0
                      and max(x[0] for x in v) <= med - 7.0
                      and sum(1 for x in v if x[1]) <= 0.5 * len(v)
                      and float(np.median([x[2] for x in v])) <= -15.0}

    # ── how well the lowest notes can be heard in this recording ──────────
    # (patch_verylow_v1) Under ~40 Hz - a bass tuned down to A - a note's
    # own pitch is barely in the recording and its upper harmonics decide what
    # is "heard". Some recordings still make it out (on Perfume's the check
    # put 4 in 5 broken notes back); on others it can't (on Slipknot's it
    # "corrected" 14 of 15 right notes). Which one this is shows in how often
    # the low notes of the tab are heard as written: when that's under
    # LOW_AGREE, changes involving such notes are only offered.
    low_unreliable = False
    if bass:
        lo_n = lo_ok = 0
        for r in ev:
            m = r["m"]
            if not m or not r["plain"] or len(r["grp"]) != 1 or r["grp"][0].fret < 0:
                continue
            mm = tuning[r["grp"][0].string] + r["grp"][0].fret
            if _hz(mm) >= VERY_LOW_HZ or not m["pc"]:
                continue
            lo_n += 1
            top = sorted(m["pc"], key=m["pc"].get, reverse=True)[:2]
            lo_ok += (mm % 12) in top
        LOW_STATS[label] = (lo_n, lo_ok)
        low_unreliable = lo_n >= 20 and lo_ok < LOW_AGREE * lo_n

    # ── silent stretches and wrong pitches ────────────────────────────────
    for k, r in enumerate(ev):
        m = r["m"]
        if m is None:
            continue
        near = [x["m"]["level"] for x in ev[max(0, k - 8): k + 9] if x["m"] and x is not r]
        loc = float(np.median(near)) if near else med
        n0 = r["grp"][0]
        if bass and len(r["grp"]) == 1 \
                and (m["level"] <= med - 18.0 or (m["level"] <= loc - 11.0 and m["level"] <= med - 9.0)) \
                and not _heard_in(rival, m["t0"], m["t1"],
                                  [tuning[n.string] + n.fret for n in r["grp"] if n.fret >= 0]):
            for n in r["grp"]:
                props.append({"kind": "drop", "row": r, "n": n, "strong": m["level"] <= med - 18.0,
                              "why": "the recording is silent there"})
            continue
        if not bass and (r["bar"] in dead_bars or r["bar"] in maybe_rest):
            continue                       # handled a bar at a time, below
        if not r["plain"] or n0.fret < 0:
            continue
        exp = (tuning[n0.string] + n0.fret) % 12
        pc = m["pc"]
        order = sorted(pc, key=pc.get, reverse=True)
        if not bass:
            # another guitar is in this stem too: what it plays (and the fifths
            # above, which its harmonics fill in) can't be held against this part
            op = others_play(m["t0"], m["t1"]) or ()
            cand = [q for q in order if q == exp or not (q in op or any((q - x) % 12 == 7 for x in op))]
            if not cand or cand[0] == exp:
                continue
            best = cand[0]
            # a note's third harmonic is the fifth above it: when the runner-up
            # is that fifth below, it is the note
            if len(cand) > 1 and (best - cand[1]) % 12 == 7 and pc[cand[1]] >= 0.5 * pc[best] and cand[1] != exp:
                best = cand[1]
        else:
            best = order[0]
        if best == exp:
            continue
        # patch_lowfifth_v1: a very low bass note (below ~50 Hz, e.g. the
        # open A of an A-standard bass) barely sounds its own pitch - its 3rd
        # harmonic, the fifth above, is the loudest. Its 2nd and 4th
        # harmonics (octaves of the note) give it away: a real fifth has none.
        if bass and (best - exp) % 12 == 7 and (
                (low_unreliable and _hz(tuning[n0.string] + n0.fret) < LOW_HZ)
                or _octaves_ring(stem, m["S"], tuning[n0.string] + n0.fret)):
            # measured on 6 songs charted by CF staff: on a recording whose
            # lowest notes can't be made out, an open A0 (27.5 Hz) was
            # "corrected" to E 26 times out of 26, every one wrong
            continue
        ratio = pc[best] / max(1e-9, pc.get(exp, 0.0))
        rank = order.index(exp) + 1
        # the note before, still ringing (or this one played a touch late)?
        if k > 0 and len(ev[k - 1]["grp"]) == 1 and ev[k - 1]["grp"][0].fret >= 0:
            pn = ev[k - 1]["grp"][0]
            if (tuning[pn.string] + pn.fret) % 12 == best and r["t"] - ev[k - 1]["t"] < 0.6:
                # ...unless the tab's own note can't be found at all: then the
                # player hit the same note again (bass lines repeat notes all
                # the time). Measured by breaking a good tab on purpose: this
                # one test used to hide 7 in 10 wrong bass notes.
                if not (bass and ((RING_RATIO <= ratio and RING_RANK <= rank
                                   and harmonicity(m["peaks"], exp, lo) <= RING_HARM)
                                  or (_note_absent(m, tuning[n0.string] + n0.fret)
                                      and harmonicity(m["peaks"], best, lo) >= 0.8))):
                    continue
        step = min((best - exp) % 12, (exp - best) % 12)
        need = 6.0 if _related(best, exp) else 3.0
        if not bass:
            # guitars share their stem, so only the plainest cases are changed
            # (measured on a tab with known mistakes: these were right 8 times
            # in 10 and never broke a right note); the rest are suggestions
            hm = harmonicity(m["peaks"], best, lo)
            if rank >= 4 and ratio >= 2.5 and hm >= 0.6 and m["level"] >= med - 12.0:
                props.append({"kind": "pitch", "row": r, "n": n0, "pc": best, "ratio": ratio,
                              "strong": ratio >= 5.0 and hm >= 0.8 and (step >= 2 or harmonicity(m["peaks"], exp, lo) <= 0.2),
                              "suggest": True, "weak_ok": False})
            continue
        # A note a third, fourth or fifth off shares harmonics with the right
        # one, so the loudness ratio says little there. What settles it is
        # whether the tab's own note sounds at all (its fundamental and octave
        # harmonic) while the other one is a clean note.
        gone = (_note_absent(m, tuning[n0.string] + n0.fret)
                and harmonicity(m["peaks"], best, lo) >= 0.8)
        if ((ratio >= 2.0 and rank >= 3) or gone) and m["level"] >= med - 8.0:
            # a semitone out can be a slide into the note or a string bent
            # sharp: that takes the same finding in a twin bar
            # ...unless the tab's note plainly isn't there and the other one is
            clean = (ratio >= 6.0 and harmonicity(m["peaks"], best, lo) >= 0.8
                     and harmonicity(m["peaks"], exp, lo) <= 0.2)
            prop = {"kind": "pitch", "row": r, "n": n0, "pc": best, "ratio": ratio,
                    "strong": (ratio >= need and rank >= 4 and (step >= 2 or clean))
                              or (gone and step >= 2),
                    "weak_ok": not _related(best, exp)}
            old_m = tuning[n0.string] + n0.fret
            new_m = min((12 * o + best for o in range(0, 10) if 12 * o + best >= tuning[0]),
                        key=lambda x: abs(x - old_m))
            if low_unreliable and min(_hz(old_m), _hz(new_m)) < VERY_LOW_HZ:
                # patch_verylow_v1: under ~40 Hz (the lowest notes of a bass
                # tuned down to A) the note itself is barely in the recording
                # and its upper harmonics (a 7th harmonic sounds like the
                # note a tone below) decide what's "heard". Measured on 6
                # songs charted by CF staff: 14 of 15 changes there were
                # wrong. Offered, not changed.
                prop.update(strong=False, weak_ok=False, suggest=True)
            props.append(prop)

    # ── notes the tab doesn't have (bass: one note at a time, so it's clear) ──
    if bass:
        by_bar = {}
        for r in ev:
            by_bar.setdefault(r["bar"], []).append(r)
        for bi, rows in by_bar.items():
            if len(rows) < 2:
                continue
            step = min(b["t"] - a["t"] for a, b in zip(rows, rows[1:]))
            beat = 60.0 / bar_times[bi][2]
            if not (beat / 4.0 - 1e-3 <= step <= beat + 1e-3):
                continue
            nslots = int(round(bar_len(bi) / step))
            blv = [x["m"]["level"] for x in rows if x["m"]]
            if not blv:
                continue
            bmed = float(np.median(blv))
            for s in range(nslots):
                t = bts[bi] + s * step
                if any(abs(x["t"] - t) < 0.25 * step for x in rows):
                    continue
                prev = [x for x in ev if x["t"] < t - 1e-4]
                p = prev[-1] if prev else None
                if p is not None and any(n.time + (getattr(n, "dur", 0.0) or 0.0) > t + 0.5 * step for n in p["grp"]):
                    continue               # the tab holds a note through this spot
                t0, t1 = t + 0.02, t + min(step, 0.28) - 0.01
                if t1 - t0 < 0.07:
                    continue
                m = _measure(stem, t0, t1, lo, hi, nharm)
                if m is None or m["level"] < bmed - 7.0 or m["level"] < med - 9.0:
                    continue
                pc = m["pc"]
                order = sorted(pc, key=pc.get, reverse=True)
                best = order[0]
                other_pc = next((q for q in order[1:] if not _related(q, best)), order[1])
                dom = pc[best] / max(1e-9, pc[other_pc])
                if dom < 2.0:
                    continue
                props.append({"kind": "add", "bar": bi, "t": t, "slot": s, "step": step, "pc": best,
                              "m": m, "dom": dom, "prev": p, "strong": dom >= 3.0})

    bend_fixes = []
    if not bass:
        for k, r in enumerate(ev):
            n0 = r["grp"][0]
            if not r["plain"] or n0.fret < 1 or n0.vibrato or n0.hammer or n0.pull or n0.link_next \
                    or getattr(n0, "tie_dest", False) or r["bar"] in dead_bars or r["bar"] in maybe_rest:
                continue
            d = min(r["nxt"] - r["t"], max(n0.dur or 0.0, n0.sustain or 0.0))
            if d < 0.30:
                continue
            late = _measure(stem, r["t"] + 0.5 * d, r["t"] + min(d, 0.9) - 0.01, lo, hi, nharm)
            if late is None or late["level"] < med - 12.0:
                continue
            exp = (tuning[n0.string] + n0.fret) % 12
            op = others_play(late["t0"], late["t1"]) or ()
            pc = late["pc"]
            order = sorted(pc, key=pc.get, reverse=True)
            cand = [q for q in order if q == exp or not (q in op or any((q - x) % 12 == 7 for x in op))]
            if not cand or cand[0] == exp:
                continue
            up = (cand[0] - exp) % 12
            if up not in (1, 2):
                continue
            ratio = pc[cand[0]] / max(1e-9, pc.get(exp, 0.0))
            hm = harmonicity(late["peaks"], cand[0], lo)
            if ratio < 3.0 or hm < 0.6 or order.index(exp) < 3:
                continue
            bi = r["bar"]
            sure_b = False                 # (no tab with known missing bends to prove it on yet)
            bend_fixes.append({"kind": "bend", "bar": bi + 1, "pos": pos_of(r["t"], bi), "string": n0.string,
                               "fret": n0.fret, "bend": float(up), "time": r["t"], "sure": sure_b,
                               "conf": ratio,
                               "text": f"{NOTE_NAMES[exp]} (string {len(tuning) - n0.string} fret {n0.fret}) rises to "
                                       f"{NOTE_NAMES[cand[0]]} in the recording: bent up "
                                       f"{'a half step' if up == 1 else 'a whole step'}"})
    bent = {(f["bar"], f["pos"], f["string"]) for f in bend_fixes}

    # ── bass: a thump where the tab rests may be a muted (dead) note ──────
    ghost_fixes = []
    if bass:
        cand_g = {}
        by_bar2 = {}
        for r in ev:
            by_bar2.setdefault(r["bar"], []).append(r)
        for bi, rows in by_bar2.items():
            if len(rows) < 3:
                continue
            step = min(b["t"] - a["t"] for a, b in zip(rows, rows[1:]))
            beat = 60.0 / bar_times[bi][2]
            if not (beat / 4.0 - 1e-3 <= step <= beat + 1e-3):
                continue
            blv = [x["m"]["level"] for x in rows if x["m"]]
            if not blv:
                continue
            bmed = float(np.median(blv))
            for sidx in range(int(round(bar_len(bi) / step))):
                t = bts[bi] + sidx * step
                if any(abs(x["t"] - t) < 0.25 * step for x in rows):
                    continue
                prev = [x for x in ev if x["t"] < t - 1e-4]
                p0 = prev[-1] if prev else None
                if p0 is None or len(p0["grp"]) != 1 or t - p0["t"] > 1.5 * step:
                    continue
                if any(n.time + (getattr(n, "dur", 0.0) or 0.0) > t + 0.5 * step for n in p0["grp"]):
                    continue
                m = _measure(stem, t + 0.02, t + min(step, 0.28) - 0.01, lo, hi, nharm)
                if m is None or m["level"] < bmed - 4.0 or not m["peaks"]:
                    continue
                best = max(m["pc"], key=m["pc"].get)
                if harmonicity(m["peaks"], best, lo) >= 0.6:
                    continue               # it has a pitch: the "added note" check's business
                cand_g.setdefault(int(round((t - bts[bi]) / max(1e-6, bar_len(bi)) * 960)), []).append((bi, t, p0, step))
        for pos, hits in cand_g.items():
            if len(hits) < 3:              # a habit of the player's, not a one-off noise
                continue
            for bi, t, p0, step in hits:
                pn = p0["grp"][0]
                ghost_fixes.append({"kind": "add", "bar": bi + 1, "pos": pos, "string": pn.string,
                                    "fret": max(0, pn.fret), "new_string": pn.string,
                                    "new_fret": max(0, pn.fret), "mute": True, "time": t, "dur": step,
                                    "sure": False, "conf": 1.0,
                                    "text": f"a muted hit can be heard where the tab rests ({len(hits)} bars have "
                                            f"it): tick to add a dead note on string {len(tuning) - pn.string}"})

    bar_fixes = []
    if not bass:
        for b in sorted(dead_bars | maybe_rest):
            sure_b = b in dead_bars
            bar_fixes.append({"kind": "dropbar", "bar": b + 1, "pos": 0, "string": 0, "fret": 0,
                              "time": bts[b], "sure": sure_b, "conf": 50.0 if sure_b else 8.0,
                              "text": ("took the notes out of this bar: the guitars are silent in the recording"
                                       if sure_b else
                                       "the guitars can hardly be heard in this bar - if they rest here, tick "
                                       "this to take its notes out")})

    # ── the vote: a clear case stands alone, a fair one needs a twin ──────
    def key(p):
        if p["kind"] == "add":
            return ("add", int(round((p["t"] - bts[p["bar"]]) / max(1e-6, bar_len(p["bar"])) * 960)), p["pc"])
        r = p["row"]
        return (p["kind"], pos_of(r["t"], r["bar"]), p["n"].string, p.get("pc"))

    votes = {}
    for p in props:
        bi = p["bar"] if p["kind"] == "add" else p["row"]["bar"]
        g = tuple(sorted(mates.get(bi, [bi])))
        votes.setdefault((g, key(p)), set()).add(bi)

    fixes = []
    last_pc_at = {}                         # time -> pitch class after corrections
    added = []                              # (time, pc, level, midi, string, fret) of added notes
    for p in sorted(props, key=lambda p: (p["t"] if p["kind"] == "add" else p["row"]["t"])):
        bi = p["bar"] if p["kind"] == "add" else p["row"]["bar"]
        g = tuple(sorted(mates.get(bi, [bi])))
        twins = len(votes[(g, key(p))])
        ok = p["strong"] or (twins >= 2 and p.get("weak_ok", True))
        sure = ok
        if not ok:
            if not p.get("suggest"):
                continue
        n_before = len(fixes)
        if p["kind"] == "pitch" and (bi + 1, pos_of(p["row"]["t"], bi), p["n"].string) in bent:
            continue
        if p["kind"] == "drop":
            n, r = p["n"], p["row"]
            fixes.append({"kind": "drop", "bar": bi + 1, "pos": pos_of(r["t"], bi), "string": n.string,
                          "fret": n.fret, "time": r["t"],
                          "text": f"took out the note on string {len(tuning) - n.string} fret {n.fret}: "
                                  f"{p['why']}"})
        elif p["kind"] == "pitch":
            n, r = p["n"], p["row"]
            old = tuning[n.string] + n.fret
            new = _pick_octave(r["m"], p["pc"], lo, hi, old)
            if new is None or new == old:
                continue
            if not clear(r["m"], p["pc"], new):
                if not p.get("suggest"):
                    continue
                sure = False
            spot = _place(new, tuning, n.string, n.fret if n.fret > 0 else None)
            if spot is None:
                continue
            last_pc_at[round(r["t"], 4)] = p["pc"]
            fixes.append({"kind": "pitch", "bar": bi + 1, "pos": pos_of(r["t"], bi), "string": n.string,
                          "fret": n.fret, "new_string": spot[0], "new_fret": spot[1], "time": r["t"],
                          "text": f"{NOTE_NAMES[old % 12]} (string {len(tuning) - n.string} fret {n.fret}) is "
                                  f"{NOTE_NAMES[new % 12]} in the recording: now string "
                                  f"{len(tuning) - spot[0]} fret {spot[1]}"})
        else:
            prev = p["prev"]
            if prev is not None:
                pn = prev["grp"][0]
                ppc = last_pc_at.get(round(prev["t"], 4), (tuning[pn.string] + pn.fret) % 12 if pn.fret >= 0 else -1)
                plv = prev["m"]["level"] if prev["m"] else None
                near_m = tuning[pn.string] + max(0, pn.fret)
                ns, nf = pn.string, (pn.fret if pn.fret > 0 else None)
                pt = prev["t"]
                if added and added[-1][0] > pt:          # a note this check just added comes last
                    pt, ppc, plv, near_m, ns, nf = added[-1]
                if ppc == p["pc"] and p["t"] - pt < 2.5 * p["step"]:
                    # the same note again: played again if it's as loud as the
                    # one before - a note left ringing fades
                    if plv is None or p["m"]["level"] < plv - 1.5:
                        continue
            else:
                near_m, ns, nf = tuning[0] + 5, 0, None
            new = _pick_octave(p["m"], p["pc"], lo, hi, near_m)
            if new is None or not clear(p["m"], p["pc"], new):
                continue
            spot = _place(new, tuning, ns, nf)
            if spot is None:
                continue
            last_pc_at[round(p["t"], 4)] = p["pc"]
            added.append((p["t"], p["pc"], p["m"]["level"], new, spot[0], spot[1] if spot[1] > 0 else None))
            # added notes are only offered: on 6 songs charted by CF staff
            # all 21 notes the check added on its own were wrong
            sure = False
            fixes.append({"kind": "add", "bar": bi + 1,
                          "pos": int(round((p["t"] - bts[bi]) / max(1e-6, bar_len(bi)) * 960)),
                          "string": spot[0], "fret": spot[1], "new_string": spot[0], "new_fret": spot[1],
                          "time": p["t"], "dur": p["step"],
                          "text": f"added {NOTE_NAMES[new % 12]} (string {len(tuning) - spot[0]} fret {spot[1]}): "
                                  f"the recording plays a note where the tab rests"})
        for f in fixes[n_before:]:
            f["sure"] = bool(sure)
            f["conf"] = float(p.get("ratio") or p.get("dom") or 9.0)
            # why it was proposed (for measuring the check against hand-made charts)
            f["basis"] = {"strong": bool(p["strong"]), "twins": int(twins), "path": p.get("path", ""),
                          "suggest": bool(p.get("suggest"))}
    fixes.extend(bar_fixes)
    fixes.extend(bend_fixes)
    fixes.extend(ghost_fixes)
    fixes.sort(key=lambda f: f["time"])
    for f in fixes:
        f["id"] = f"{prefix}note:{f['bar']}:{f['pos']}:{f['string']}:{f['kind']}"
        f["part"] = label
    # suggestions: the likeliest ones only
    sugg = sorted((f for f in fixes if not f["sure"]), key=lambda f: -f["conf"])[:60]
    keep = {id(f) for f in sugg}
    return [f for f in fixes if f["sure"] or id(f) in keep]


# ───────────────────────────── the separation ─────────────────────────────
MODEL = "htdemucs_6s"          # the demucs model with a guitar stem
STEMS = ("bass", "guitar", "vocals")

# Runs in the separate Python (never inside the .exe): reads a 44.1 kHz stereo
# 16-bit wav, writes one mono 16-bit wav per wanted stem. No torchaudio / ffmpeg
# needed on that side.
_RUNNER = r'''
import sys, wave
import numpy as np
src, out_dir, model_name, wanted = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4].split(",")
import torch
from demucs.pretrained import get_model
from demucs.apply import apply_model
w = wave.open(src, "rb")
sr, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
x = np.frombuffer(w.readframes(n), dtype="<i2").astype(np.float32) / 32768.0
w.close()
x = x.reshape(-1, ch).T
if ch == 1:
    x = np.repeat(x, 2, axis=0)
print("PROGRESS loading the model", flush=True)
model = get_model(model_name)
model.eval()
if sr != model.samplerate:
    raise SystemExit("sample rate %d, model wants %d" % (sr, model.samplerate))
wav = torch.from_numpy(np.ascontiguousarray(x[:2]))
ref = wav.mean(0)
wav = (wav - ref.mean()) / (ref.std() + 1e-8)
print("PROGRESS separating the instruments", flush=True)
with torch.no_grad():
    out = apply_model(model, wav[None], device="cpu", shifts=0, split=True, overlap=0.25, progress=False)[0]
out = out * (ref.std() + 1e-8) + ref.mean()
import os
for name, s in zip(model.sources, out):
    if name not in wanted:
        continue
    mono = s.mean(0).numpy()
    pcm = (np.clip(mono, -1.0, 1.0) * 32767.0).astype("<i2")
    o = wave.open(os.path.join(out_dir, name + ".wav"), "wb")
    o.setnchannels(1); o.setsampwidth(2); o.setframerate(sr)
    o.writeframes(pcm.tobytes()); o.close()
print("DONE", flush=True)
'''

_NOWIN = 0x08000000 if os.name == "nt" else 0


def _python():
    """The separate Python that runs the heavy audio tools (the one the AI
    Timestamps use). None when the PC has no Python 3.10-3.13."""
    try:
        import lyrics_align
        return lyrics_align.real_python()
    except Exception:
        return None if getattr(sys, "frozen", False) else sys.executable


def engine_state(py=None):
    """'ready', 'missing' (Python is there, demucs isn't) or 'no-python'."""
    py = py or _python()
    if not py:
        return "no-python"
    try:
        r = subprocess.run([py, "-c", "import importlib.util,sys;"
                                      "sys.exit(0 if importlib.util.find_spec('demucs') and "
                                      "importlib.util.find_spec('torch') else 1)"],
                           capture_output=True, timeout=30, creationflags=_NOWIN)
        return "ready" if r.returncode == 0 else "missing"
    except Exception:
        return "missing"


def install_engine(log=print, py=None):
    """One-time download of the separation engine (demucs + torch, about 1 GB)
    into the separate Python. True when it's ready afterwards."""
    py = py or _python()
    if not py:
        log("  [notes] The note check needs Python 3.10-3.13 on this PC (python.org) - none was found.")
        return False
    log("  [notes] Downloading the listening engine (demucs, about 1 GB, one time only)…")
    try:
        r = subprocess.run([py, "-m", "pip", "install", "--quiet", "demucs"],
                           capture_output=True, text=True, errors="replace", timeout=3600,
                           creationflags=_NOWIN)
        if r.returncode != 0:
            log(f"  [notes] The download failed: {(r.stderr or r.stdout or '')[-400:]}")
    except Exception as e:
        log(f"  [notes] The download failed: {e}")
    ok = engine_state(py) == "ready"
    log("  [notes] ✓ Listening engine ready." if ok else "  [notes] The listening engine isn't installed.")
    return ok


def audio_key(audio_path):
    """Changes when the audio file does."""
    try:
        s = os.stat(audio_path)
        raw = f"{os.path.abspath(audio_path)}|{s.st_size}|{int(s.st_mtime)}|{MODEL}"
    except OSError:
        raw = audio_path
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]


def stems_ready(audio_path, cache_dir):
    d = os.path.join(cache_dir, "stems_" + audio_key(audio_path))
    paths = {s: os.path.join(d, s + ".wav") for s in STEMS}
    return paths if all(os.path.isfile(p) and os.path.getsize(p) > 1000 for p in paths.values()) else None


def ensure_stems(audio_path, cache_dir, ffmpeg, log=print, py=None):
    """{'bass': path, 'guitar': path} - the recording's bass and guitars on
    their own, made once per audio file and kept in cache_dir. None when it
    can't be done (the reason is logged)."""
    have = stems_ready(audio_path, cache_dir)
    if have:
        return have
    py = py or _python()
    st = engine_state(py)
    if st != "ready":
        log("  [notes] The note check isn't set up yet - open the Editor page and press "
            "\"Set up the note check\" (one-time download)." if st == "missing" else
            "  [notes] The note check needs Python 3.10-3.13 on this PC (python.org).")
        return None
    if not ffmpeg or not os.path.isfile(ffmpeg):
        log("  [notes] ffmpeg wasn't found - the note check needs it to read the audio.")
        return None
    d = os.path.join(cache_dir, "stems_" + audio_key(audio_path))
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, "_in.wav")
    try:
        r = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", audio_path, "-ar", "44100", "-ac", "2",
                            "-c:a", "pcm_s16le", tmp], capture_output=True, text=True, errors="replace",
                           timeout=600, creationflags=_NOWIN)
        if r.returncode != 0 or not os.path.isfile(tmp):
            log(f"  [notes] couldn't read the audio: {(r.stderr or '')[-200:]}")
            return None
        log("  [notes] Splitting the recording into instruments (once per song - a few minutes)…")
        script = os.path.join(d, "_separate.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(_RUNNER)
        # stderr goes to a file: the model download's progress bars would
        # otherwise fill the pipe and stall the separation on its first run
        errp = os.path.join(d, "_separate.log")
        with open(errp, "w", encoding="utf-8", errors="replace") as ef:
            p = subprocess.Popen([py, script, tmp, d, MODEL, ",".join(STEMS)], stdout=subprocess.PIPE,
                                 stderr=ef, text=True, errors="replace", creationflags=_NOWIN)
            for line in p.stdout:
                line = line.strip()
                if line.startswith("PROGRESS"):
                    log("  [notes] …" + line[8:].strip())
            p.wait()
        try:
            with open(errp, encoding="utf-8", errors="replace") as ef:
                err = ef.read()
        except OSError:
            err = ""
        if p.returncode != 0:
            log(f"  [notes] the separation failed: {(err or '')[-400:]}")
            return None
    except Exception as e:
        log(f"  [notes] the separation failed: {e}")
        return None
    finally:
        for junk in (tmp, os.path.join(d, "_separate.py"), os.path.join(d, "_separate.log")):
            try:
                os.remove(junk)
            except OSError:
                pass
    return stems_ready(audio_path, cache_dir)


# ───────────────────────────── whole song ─────────────────────────────
def tab_key(gp_path):
    try:
        with open(gp_path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:16]
    except OSError:
        return ""


def check_song(gp, tracks, stems, leadin, bpm_scale=1.0, log=print):
    """Every part of the tab against its instrument in the recording.

    gp: gp2rs.GPSong; tracks: [{"index", "label", "kind": "bass"|"guitar",
    "strings": 4|6}] (the parts being built); stems: {"bass": wav, "guitar":
    wav}; leadin: where bar 1 falls in the audio file (the line-up), seconds.
    Returns {track index: [fix, ...]} (see check_track)."""
    import gp2rs
    loaded = {}
    for k in ("bass", "guitar"):
        try:
            loaded[k] = Stem(*load_mono(stems[k]))
        except Exception as e:
            log(f"  [notes] couldn't read the {k} stem: {e}")
            loaded[k] = None
    parts = {}
    for t in tracks:
        try:
            notes, _beats, bar_times = gp2rs.convert_track(gp, t["index"], leadin, bpm_scale=bpm_scale,
                                                           max_strings=t["strings"])
            parts[t["index"]] = (notes, bar_times, list(gp.effective_tuning(t["index"], t["strings"])[0]))
        except Exception as e:
            log(f"  [notes] couldn't read {t.get('label', t['index'])}: {e}")
    out = {}
    for t in tracks:
        ti = t["index"]
        if ti not in parts:
            continue
        kind = t["kind"]
        stem = loaded.get(kind)
        if stem is None:
            continue
        notes, bar_times, tuning = parts[ti]
        others = [(parts[o["index"]][0], parts[o["index"]][2]) for o in tracks
                  if o["kind"] == kind and o["index"] != ti and o["index"] in parts]
        try:
            out[ti] = check_track(notes, bar_times, tuning, stem, kind, t.get("label", ""), f"t{ti}:",
                                  rival=loaded.get("guitar" if kind == "bass" else "bass"), others=others)
        except Exception as e:
            log(f"  [notes] the check of {t.get('label', ti)} failed: {e}")
    return out


def cached_check(cache_dir, audio_path, gp_path, tracks, leadin, bpm_scale, extra=None):
    """The saved result for exactly this tab, audio, line-up and set of parts,
    or None."""
    p = os.path.join(cache_dir, "check_" + audio_key(audio_path) + ".json")
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return None
    want = _stamp(gp_path, tracks, leadin, bpm_scale, extra)
    if d.get("stamp") != want:
        return None
    return {int(k): v for k, v in (d.get("fixes") or {}).items()}


def save_check(cache_dir, audio_path, gp_path, tracks, leadin, bpm_scale, fixes, extra=None):
    os.makedirs(cache_dir, exist_ok=True)
    p = os.path.join(cache_dir, "check_" + audio_key(audio_path) + ".json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"stamp": _stamp(gp_path, tracks, leadin, bpm_scale, extra),
                   "fixes": {str(k): v for k, v in fixes.items()}}, f)


def _stamp(gp_path, tracks, leadin, bpm_scale, extra=None):
    st = [VERSION, tab_key(gp_path), round(float(leadin), 3), round(float(bpm_scale), 5),
          [[t["index"], t["kind"], t["strings"]] for t in tracks]]
    if extra is not None:          # e.g. bar timing followed from the recording
        st.append(extra)
    return st


def summary(fixes):
    """(changes, suggestions) over all parts."""
    allf = [f for v in fixes.values() for f in v]
    return sum(1 for f in allf if f.get("sure")), sum(1 for f in allf if not f.get("sure"))


# ───────────────────── what the stems say about the song ─────────────────────
def vocal_spans(vocals_wav):
    """[(start, end)] in audio time where someone sings (for naming sections
    when there are no lyrics to go by)."""
    sr, x = load_mono(vocals_wav)
    hop = int(sr * 0.05)
    n = len(x) // hop
    if n < 20:
        return []
    e = np.sqrt(np.mean(x[: n * hop].reshape(n, hop) ** 2, axis=1)) + 1e-9
    db = 20.0 * np.log10(e)
    k = 9
    sm = np.convolve(db, np.ones(k) / k, mode="same")
    thr = float(np.percentile(sm, 95)) - 22.0
    on = sm > thr
    spans, start = [], None
    for i, v in enumerate(on):
        if v and start is None:
            start = i
        elif not v and start is not None:
            spans.append([start * 0.05, i * 0.05])
            start = None
    if start is not None:
        spans.append([start * 0.05, n * 0.05])
    merged = []
    for a, b in spans:
        if merged and a - merged[-1][1] < 0.7:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    out = []
    for a, b in merged:
        if b - a < 0.5:
            continue
        t = a
        while b - t > 6.0:                 # a long stretch of singing: several lines
            out.append((t, t + 4.0))
            t += 4.0
        out.append((t, b))
    return out


def loudness(wav):
    """f(t0, t1) -> level in dB of a stem between two audio times."""
    st = Stem(*load_mono(wav))
    return st.level


def guitar_grit(guitar_wav):
    """f(t0, t1) -> (level dB, grit dB) of the guitars between two audio times.
    Grit is how much of their sound sits above 2 kHz: a distorted guitar is
    full of high harmonics, a clean one isn't. None when too short."""
    st = Stem(*load_mono(guitar_wav))
    win = 4096
    w = np.hanning(win)
    f = np.fft.rfftfreq(win, 1.0 / st.sr)
    lo_band = (f >= 100) & (f < 2000)
    hi_band = (f >= 2000) & (f < 6000)

    def grit(t0, t1):
        seg = st.seg(t0, t1)
        if len(seg) < win * 4:
            return None
        hop = win // 2
        fr = np.lib.stride_tricks.sliding_window_view(seg, win)[::hop] * w
        P = np.abs(np.fft.rfft(fr, axis=1)) ** 2
        e = P[:, lo_band].sum(1) + P[:, hi_band].sum(1)
        keep = e >= np.percentile(e, 40)            # the frames where the guitars play
        lo = float(P[keep][:, lo_band].sum()) + 1e-12
        hi = float(P[keep][:, hi_band].sum()) + 1e-12
        return st.level(t0, t1), 10.0 * math.log10(hi / lo)
    return grit


# ---------------------------------------------------------------- missing parts
# patch_gaps_v1: bars where the recording plays (guitar or bass) but every
# part of the tab rests - the tab is likely missing that part there. Measured
# on 6 songs charted by CF staff: of 39 bars flagged, CF staff chart notes in 36
# (a faint intro, 8-9 dB under the rest of the song, is left alone).
GAP_DB = 6.0


def played_rests(gp, tracks, stems, leadin, bpm_scale=1.0):
    """{"guitar"|"bass": [(first bar, last bar, start s, end s), ...]} - runs
    of bars (1-based) where all tab parts of that instrument rest yet its
    stem is about as loud as where they play. Times in the audio file."""
    import gp2rs
    out = {}
    bt, end = gp.bar_times(leadin, bpm_scale=bpm_scale)
    starts = [b[0] for b in bt] + [end]
    for kind in ("guitar", "bass"):
        ids = [t["index"] for t in tracks if t["kind"] == kind]
        if not ids or not stems.get(kind):
            continue
        try:
            stem = Stem(*load_mono(stems[kind]))
        except Exception:
            continue
        busy = set()
        for ti in ids:
            notes, _b, _bt = gp2rs.convert_track(gp, ti, leadin, bpm_scale=bpm_scale,
                                                 max_strings=4 if kind == "bass" else 6)
            for n in notes:
                i = bisect.bisect_right(starts, n.time + 1e-6) - 1
                e = bisect.bisect_right(starts, n.time + max(n.sustain or 0.0, 0.0) - 1e-3) - 1
                if 0 <= i < len(bt):
                    busy.update(range(i, min(len(bt) - 1, max(i, e)) + 1))
        if not busy:
            continue
        lv = [stem.level(starts[i], starts[i + 1]) for i in range(len(bt))]
        med = float(np.median([lv[i] for i in busy]))
        runs, cur = [], None
        for i in range(len(bt)):
            hit = i not in busy and lv[i] >= med - GAP_DB
            if hit and cur is None:
                cur = [i, i]
            elif hit:
                cur[1] = i
            elif cur is not None:
                runs.append(cur); cur = None
        if cur is not None:
            runs.append(cur)
        out[kind] = [(a + 1, b + 1, starts[a], starts[b + 1]) for a, b in runs]
    return out


# ────────────────────────────────────────────────────────────────────────────
# patch_tabq_v1: is this tab any good for this recording?
# ────────────────────────────────────────────────────────────────────────────
TABQ_GOOD = 0.60        # share of a part's notes heard in its instrument: fine
TABQ_BAD = 0.45         # ...below this in every key: the part isn't in the recording
TABQ_KEY_GAIN = 0.15    # another key has to beat the written one by this much


def tab_quality(gp, tracks, stems, leadin, bpm_scale=1.0):
    """How much of each part can be heard in its instrument of the recording,
    in the written key and in the 11 others. A good part is heard clearly in
    its own key only; a part written in the wrong key is heard in another one;
    a part that isn't what the instrument plays is heard in none.
    Returns [{"index", "label", "kind", "heard", "best_shift", "best", "notes",
    "verdict": "good" | "key" | "bad" | "unsure"}]."""
    import gp2rs
    loaded = {}
    out = []
    for t in tracks:
        kind = t["kind"]
        if kind not in loaded:
            try:
                loaded[kind] = Stem(*load_mono(stems[kind]))
            except Exception:
                loaded[kind] = None
        st = loaded[kind]
        if st is None:
            continue
        try:
            notes, _b, _bt = gp2rs.convert_track(gp, t["index"], leadin, bpm_scale=bpm_scale,
                                                 max_strings=t["strings"])
            tuning = list(gp.effective_tuning(t["index"], t["strings"])[0])
        except Exception:
            continue
        lo, hi, nh = (23, 67, 6) if kind == "bass" else (38, 88, 5)
        grp = {}
        for n in notes:
            if getattr(n, "tie_dest", False) or n.fret < 0 or getattr(n, "mute", False):
                continue
            grp.setdefault(round(n.time, 3), []).append((tuning[n.string] + n.fret) % 12)
        ts = sorted(grp)
        if len(ts) > 1500:                       # a long part: every other moment is plenty
            ts = ts[::(len(ts) // 1500 + 1)]
        hits = [0] * 12
        tot = 0
        for i, t0 in enumerate(ts):
            nx = ts[i + 1] if i + 1 < len(ts) else t0 + 0.3
            t1 = min(t0 + 0.25, max(t0 + 0.08, nx))
            m = _measure(st, t0, t1, lo, hi, nh)
            pcs = grp[t0]
            tot += len(pcs)
            if m is None or m["level"] < -50:
                continue
            pc = m["pc"]
            top = set(sorted(range(12), key=lambda k: -pc[k])[:3 + len(pcs) - 1])
            for d in range(12):
                hits[d] += sum(1 for p in pcs if (p + d) % 12 in top)
        if tot < 40:
            continue                             # too little to judge
        share = [h / tot for h in hits]
        best_d = max(range(12), key=lambda d: share[d])
        shift = best_d if best_d <= 6 else best_d - 12
        heard = share[0]
        if heard >= TABQ_GOOD and share[best_d] - heard < TABQ_KEY_GAIN:
            verdict = "good"
        elif best_d != 0 and share[best_d] >= TABQ_GOOD and share[best_d] - heard >= TABQ_KEY_GAIN:
            verdict = "key"
        elif max(share) < TABQ_BAD:
            verdict = "bad"
        else:
            verdict = "unsure"
        out.append({"index": t["index"], "label": t.get("label", ""), "kind": kind, "heard": round(heard, 3),
                    "best_shift": shift, "best": round(share[best_d], 3), "notes": tot, "verdict": verdict})
    return out
