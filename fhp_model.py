"""fhp_model.py - fret-hand positions learned from the official Rocksmith charts.

For every note or chord, each hand position it could be played from (index
finger on the lowest fretted note, or one to four frets below it) is scored by
a small decision-tree model (fhp_model.json). It looks at the note itself
(how wide the chord is, which strings, slides, bends, hammer-ons...) and at
the music around it: how much of what's played in the next/last half second,
second, two and four seconds would fit under the hand at that position, how
far the notes before and after are, and the tempo. Then the positions for the
whole part are chosen together (Viterbi): a move costs what moves cost in the
official charts (cheaper after a pause, dearer the further it goes), so the
hand only moves when it should.

events: numpy array, one row per note/chord, columns
  0 time, 1 lowest fretted fret (0 = only open strings), 2 highest fret,
  3 number of notes, 4 lowest string, 5 highest string, 6 chord (0/1),
  7 technique bits (1 slide, 2 bend, 4 hammer-on/pull-off, 8 tap,
     16 harmonic, 32 palm/fret-hand mute, 64 linkNext, 128 vibrato),
  8 slide target fret (-1 none), 9 sustain (s)
"""
import json
import math
import os

import numpy as np

NPOS = 24
MAX_BELOW = 4          # index finger up to 4 frets below the lowest note
WINDOWS = (0.5, 1.0, 2.0, 4.0, 8.0)
GAP_EDGES = (0.15, 0.3, 0.6, 1.2, 2.5)


def candidates(lo, hi):
    if hi <= 0:
        return []
    lo = lo if lo > 0 else hi
    return [a for a in range(max(1, lo - MAX_BELOW), lo + 1) if hi - a <= 6]


def _ctx(ev):
    t = ev[:, 0]
    fr = ev[:, 2] > 0
    lo = np.where(ev[:, 1] > 0, ev[:, 1], ev[:, 2])
    hi = ev[:, 2]
    return t, fr, lo, hi


def features(ev, kind, bpm, rows):
    """Feature matrix for (event index, candidate position) pairs in rows."""
    t, fr, lo, hi = _ctx(ev)
    ft = t[fr]
    flo = lo[fr]
    fhi = hi[fr]
    fidx = np.nonzero(fr)[0]
    n = len(ev)
    X = np.zeros((len(rows), N_FEAT), dtype=np.float32)
    pos_in_fr = np.full(n, -1)
    pos_in_fr[fidx] = np.arange(len(fidx))
    bass = 1.0 if kind == "bass" else 0.0
    spb = 60.0 / max(40.0, min(300.0, bpm or 120.0))
    win_cache = {}
    for r, (i, a) in enumerate(rows):
        e = ev[i]
        L, H = lo[i], hi[i]
        f = int(e[7])
        x = X[r]
        x[0] = L - a
        x[1] = H - a
        x[2] = H - L
        x[3] = e[3]
        x[4] = e[4]
        x[5] = e[5]
        x[6] = e[6]
        for b in range(8):
            x[7 + b] = (f >> b) & 1
        x[15] = (e[8] - a) if e[8] > 0 else -9
        x[16] = min(e[9], 4.0)
        x[17] = a
        x[18] = bass
        x[19] = spb
        k = 20
        for w in WINDOWS:
            key = (i, w)
            if key not in win_cache:
                j0 = np.searchsorted(ft, t[i] - w, "left")
                j1 = np.searchsorted(ft, t[i] + w, "right")
                win_cache[key] = (flo[j0:j1], fhi[j0:j1])
            wl, wh = win_cache[key]
            if len(wl):
                x[k] = np.mean((wl >= a) & (wh <= a + 3))
                x[k + 1] = np.mean(wl < a)
                x[k + 2] = np.mean(wh > a + 3)
                x[k + 3] = wl.min() - a
                x[k + 4] = wh.max() - a
            else:
                x[k:k + 5] = (1, 0, 0, 0, 0)
            k += 5
        p = pos_in_fr[i]
        for d in (-3, -2, -1, 1, 2, 3):
            q = p + d
            if 0 <= q < len(fidx):
                x[k] = flo[q] - a
                x[k + 1] = fhi[q] - a
                x[k + 2] = min(abs(ft[q] - t[i]), 8.0) / spb
            else:
                x[k:k + 3] = (0, 0, 16)
            k += 3
    return X


N_FEAT = 20 + 5 * len(WINDOWS) + 3 * 6


def build_rows(ev):
    t, fr, lo, hi = _ctx(ev)
    rows = []
    for i in range(len(ev)):
        for a in candidates(int(lo[i]), int(hi[i])):
            rows.append((i, a))
    return rows


# ── tree ensemble (exported HistGradientBoosting) ───────────────────────────
_M = {}


def model():
    if not _M:
        import sys
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "fhp_model.json")
        if not os.path.isfile(path) and getattr(sys, "_MEIPASS", None):
            path = os.path.join(sys._MEIPASS, "fhp_model.json")
        with open(path, encoding="utf-8") as f:
            m = json.load(f)
        for kind, mk in m["models"].items():
            mk["_trees"] = [tuple(np.array(v) for v in (tr["f"], tr["t"], tr["l"], tr["r"], tr["v"], tr["leaf"], tr["nl"]))
                            for tr in mk["trees"]]
        _M.update(m)
    return _M


def tree_scores(X, mk):
    out = np.full(len(X), mk["base"], dtype=np.float64)
    rows = np.arange(len(X))
    for f, th, l, r, v, leaf, nl in mk["_trees"]:
        idx = np.zeros(len(X), dtype=np.int64)
        for _ in range(64):
            act = ~leaf[idx]
            if not act.any():
                break
            ii = idx[act]
            xv = X[rows[act], f[ii]]
            go_left = np.where(np.isnan(xv), nl[ii], xv <= th[ii])
            idx[act] = np.where(go_left, l[ii], r[ii])
        out += v[idx]
    return out


def emission(ev, kind, bpm, mk=None):
    """log P(position) per event over NPOS positions (-inf where impossible)."""
    rows = build_rows(ev)
    E = np.zeros((len(ev), NPOS))
    has = np.zeros(len(ev), bool)
    if rows:
        X = features(ev, kind, bpm, rows)
        mk = mk or model()["models"][kind]
        s = tree_scores(X, mk)
        by = {}
        for (i, a), v in zip(rows, s):
            by.setdefault(i, []).append((a, v))
        for i, lst in by.items():
            has[i] = True
            vs = np.array([v for _, v in lst])
            lse = vs.max() + math.log(np.exp(vs - vs.max()).sum())
            E[i, :] = -np.inf
            for a, v in lst:
                E[i, a - 1] = v - lse
    return E, has


def decode(ev, E, has, trans, w_e=1.0):
    """Viterbi over hand positions; trans = learned move costs."""
    t = ev[:, 0]
    idx = np.nonzero(has)[0]
    if len(idx) == 0:
        return np.zeros(len(ev), dtype=np.int16)
    P = np.arange(NPOS)
    D = np.abs(P[:, None] - P[None, :])
    dist_cost = np.array(trans["dist"])[np.clip(D, 0, len(trans["dist"]) - 1)]
    stay = np.array(trans["stay"]); move = np.array(trans["move"])
    cost = -w_e * E[idx[0]]
    back = np.zeros((len(idx), NPOS), dtype=np.int16)
    for k in range(1, len(idx)):
        gap = t[idx[k]] - t[idx[k - 1]]
        b = int(np.searchsorted(GAP_EDGES, gap, "right"))
        tr = np.where(D == 0, stay[b], move[b] + dist_cost)      # [new, old]
        tot = cost[None, :] + tr
        bk = tot.argmin(1)
        cost = tot[P, bk] - w_e * E[idx[k]]
        back[k] = bk
    s = int(cost.argmin())
    path = np.zeros(len(idx), dtype=np.int16)
    path[-1] = s
    for k in range(len(idx) - 1, 0, -1):
        s = int(back[k][s])
        path[k - 1] = s
    out = np.zeros(len(ev), dtype=np.int16)
    out[idx] = path + 1
    # open-string-only events keep the hand where it was
    last = 0
    for i in range(len(ev)):
        if out[i] == 0:
            out[i] = last
        else:
            last = out[i]
    first = next((v for v in out if v > 0), 1)
    out[out == 0] = first
    return out


def positions(ev, kind="guitar", bpm=120.0):
    m = model()
    mk = m["models"][kind]
    E, has = emission(ev, kind, bpm, mk)
    return decode(ev, E, has, mk["trans"], mk.get("w_e", 1.0))


_CACHE = {}


def anchors(ev, kind="guitar", bpm=120.0, first_t=None):
    """[[time, fret, width], ...] like gp2rs.build_anchors. The positions
    only depend on the notes and their spacing, so moving bar 1 (the Sync
    page nudges) reuses the last answer instead of working it out again."""
    ev = np.asarray(ev, dtype=np.float32)
    rel = ev.copy()
    if len(rel):
        rel[:, 0] -= rel[0, 0]
    key = (kind, round(float(bpm or 120.0), 2), rel.round(4).tobytes())
    pos = _CACHE.get(key)
    if pos is None:
        pos = positions(ev, kind, bpm)
        if len(_CACHE) > 32:
            _CACHE.clear()
        _CACHE[key] = pos
    out = []
    for i in range(len(ev)):
        if ev[i, 2] <= 0 and out:
            continue
        a = int(pos[i])
        if not out or out[-1][1] != a:
            out.append([float(ev[i, 0]), a, 4])
        if ev[i, 2] > 0:
            out[-1][2] = max(out[-1][2], min(6, int(ev[i, 2]) - a + 1))
    if not out:
        out = [[float(ev[0, 0]) if len(ev) else 0.0, 1, 4]]
    if first_t is not None:
        out[0][0] = min(out[0][0], first_t)
    return out
