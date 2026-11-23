"""structure.py - find a song's sections (intro / verse / chorus / ...) from
the tab itself, for tabs that have no section markers.

Rocksmith's official charts split a song into short sections - mostly 4 or 8
bars - each named for the part of the song it is (intro, verse, chorus,
riff, solo, bridge, outro...), with "noguitar" where the instrument rests.
This works the same way:

1. Every bar gets a fingerprint: which notes are played where in the bar,
   across all the tab's tracks. Bars that repeat have matching fingerprints.
2. The bars are split into blocks (2-12 bars, mostly 4 or 8) where the music
   changes, where blocks repeat elsewhere in the song, and never in the middle
   of a sung lyric line.
3. Blocks with the same music are grouped, and the groups are named from the
   lyrics (lines that come back = chorus, other sung parts = verse, a sung part
   heard once late on = bridge) and from what's around them (before the
   singing = intro, after it = outro, busy lead with no singing = solo, other
   instrumental parts = riff).

Pure Python (no numpy) so it runs inside gp2rs directly.
"""
import math

# How long official sections are, in bars (from Rocksmith's own charts):
# 4 and 8 dominate, 2/3/5/6 are common, longer ones are rare.
_LEN_PRIOR = {1: 0.045, 2: 0.13, 3: 0.085, 4: 0.34, 5: 0.065, 6: 0.05, 7: 0.03,
              8: 0.14, 9: 0.02, 10: 0.008, 11: 0.004, 12: 0.006}
MAX_LEN = 12


def _jacc(a, b):
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def similarity(feats):
    n = len(feats)
    S = [[0.0] * n for _ in range(n)]
    for i in range(n):
        S[i][i] = 1.0
        for j in range(i + 1, n):
            S[i][j] = S[j][i] = _jacc(feats[i], feats[j])
    return S


def _novelty(S, w=4):
    n = len(S)
    nov = [0.0] * (n + 1)
    for b in range(1, n):
        lo, hi = max(0, b - w), min(n, b + w)
        same = cross = 0.0
        ns = nc = 0
        for i in range(lo, hi):
            for j in range(lo, hi):
                if i == j:
                    continue
                if (i < b) == (j < b):
                    same += S[i][j]; ns += 1
                else:
                    cross += S[i][j]; nc += 1
        nov[b] = (same / ns if ns else 0.0) - (cross / nc if nc else 0.0)
    return nov


def _diag_suffix(S):
    """P[i][j] = S[i][j] + S[i+1][j+1] + ... (to the edge)."""
    n = len(S)
    P = [[0.0] * (n + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        Si, Pi, Pn = S[i], P[i], P[i + 1]
        for j in range(n - 1, -1, -1):
            Pi[j] = Si[j] + Pn[j + 1]
    return P


def _repeat(P, n, a, L):
    """How well bars a..a+L-1 match the same-length run somewhere else."""
    best = 0.0
    Pa, PaL = P[a], P[a + L]
    for c in range(0, n - L + 1):
        if abs(c - a) < 1:
            continue
        v = (Pa[c] - PaL[c + L]) / L
        if v > best:
            best = v
    return best


def _crossing(bars, ends, lines, b):
    """1 if a sung line runs across the start of bar b (beyond a little slack)."""
    if b <= 0 or b >= len(bars):
        return 0.0
    t = bars[b]
    beat = (ends[b] - bars[b]) / 4.0
    for s, e, _txt in lines:
        if s < t - beat * 0.75 and e > t + beat * 0.5:
            return 1.0
    return 0.0


def _line_start(bars, ends, lines, b):
    """1 if a sung passage (a line after a pause) starts right at bar b."""
    if b <= 0 or b >= len(bars):
        return 0.0
    t = bars[b]
    beat = (ends[b] - bars[b]) / 4.0
    prev_end = None
    for s, e, _txt in lines:
        if t - 1.25 * beat <= s <= t + 0.75 * beat:
            if prev_end is None or s - prev_end >= 1.0 * beat:
                return 1.0
            return 0.5
        prev_end = e
    return 0.0


def segment(feats, bars, ends, lines=(), start=0, stop=None,
            w_len=0.5, w_rep=4.0, w_nov=4.0, w_lyr=0.0, w_ls=0.0, S=None):
    """Split bars[start:stop] into blocks. Returns the block start indices."""
    n = len(feats)
    stop = n if stop is None else stop
    S = S or similarity(feats)
    nov = _novelty(S)
    P = _diag_suffix(S)
    lp = {L: math.log(p) for L, p in _LEN_PRIOR.items()}
    NEG = -1e18
    best = {start: 0.0}
    prev = {}
    rep_cache = {}
    for b in range(start + 1, stop + 1):
        bscore = NEG
        arg = None
        edge = 0.0 if b == stop else (w_nov * nov[b] - w_lyr * _crossing(bars, ends, lines, b)
                                      + w_ls * _line_start(bars, ends, lines, b))
        for L in range(1, MAX_LEN + 1):
            a = b - L
            if a < start or a not in best:
                continue
            key = (a, L)
            r = rep_cache.get(key)
            if r is None:
                r = rep_cache[key] = _repeat(P, n, a, L)
            v = best[a] + w_len * lp[L] + w_rep * r * L / 4.0 + edge
            if v > bscore:
                bscore, arg = v, a
        if arg is not None:
            best[b] = bscore
            prev[b] = arg
    cuts = []
    b = stop
    while b > start and b in prev:
        b = prev[b]
        cuts.append(b)
    return sorted(cuts), S


def _block_sim(S, a0, a1, b0, b1):
    la, lb = a1 - a0, b1 - b0
    L = min(la, lb)
    if L <= 0:
        return 0.0
    v = sum(S[a0 + k][b0 + k] for k in range(L)) / L
    return v * (L / max(la, lb)) ** 0.5


def label(blocks, S, thresh=0.55):
    """Group blocks with the same music: returns a group id per block."""
    gid, reps = [], []
    for (a0, a1) in blocks:
        g = None
        best = thresh
        for k, (r0, r1) in enumerate(reps):
            v = _block_sim(S, a0, a1, r0, r1)
            if v >= best:
                best, g = v, k
        if g is None:
            reps.append((a0, a1))
            g = len(reps) - 1
        gid.append(g)
    return gid


def _norm_line(s):
    return "".join(ch for ch in (s or "").lower() if ch.isalnum() or ch == " ").strip()


def name_blocks(blocks, gid, bars, ends, lines, density, lead_density=None, loud=None):
    """Name every block. density[b] = notes this arrangement plays in bar b;
    lead_density, if given, is the lead guitar's (for spotting solos)."""
    nb = len(blocks)
    t0 = [bars[a] for a, _ in blocks]
    t1 = [ends[b - 1] for _, b in blocks]
    counts = {}
    for _s, _e, txt in lines:
        k = _norm_line(txt)
        if k:
            counts[k] = counts.get(k, 0) + 1
    sung, rep_lines = [0] * nb, [0] * nb
    for i in range(nb):
        for s, e, txt in lines:
            mid = (s + e) / 2
            if t0[i] - 0.05 <= mid < t1[i]:
                sung[i] += 1
                if counts.get(_norm_line(txt), 0) >= 2:
                    rep_lines[i] += 1
    plays = [sum(density[a:b]) for a, b in blocks]
    first_sung = next((i for i in range(nb) if sung[i]), None)
    last_sung = max((i for i in range(nb) if sung[i]), default=None)
    groups = {}
    for i, g in enumerate(gid):
        groups.setdefault(g, []).append(i)

    # 1. sung blocks: chorus where the words come back, verse where they don't
    kind = [None] * nb
    for i in range(nb):
        if sung[i]:
            kind[i] = "chorus" if rep_lines[i] / sung[i] >= 0.5 else "verse"
    # No words to go by (the lines are only "someone is singing here", heard
    # in the recording): the sung music that comes back and is loudest is the
    # chorus, the rest of the singing is verse.
    if any(sung) and not any(rep_lines) and not any(_norm_line(x[2]) for x in lines):
        # sung = the singing fills a fair part of the block (a stray shout or
        # a breath in the vocal track doesn't make a verse)
        for i in range(nb):
            cover = sum(max(0.0, min(e, t1[i]) - max(s_, t0[i])) for s_, e, _x in lines)
            sung[i] = 1 if cover >= 0.35 * max(1e-6, t1[i] - t0[i]) else 0
        was = list(sung)                   # a short sung block far from any other: a voice, not a verse
        for i in range(nb):
            if was[i] and blocks[i][1] - blocks[i][0] <= 4 \
                    and not any(was[j] for j in (i - 2, i - 1, i + 1, i + 2) if 0 <= j < nb):
                sung[i] = 0
        for i in range(nb):
            kind[i] = "verse" if sung[i] else None
        first_sung = next((i for i in range(nb) if sung[i]), None)
        last_sung = max((i for i in range(nb) if sung[i]), default=None)
    if any(sung) and not any(rep_lines):
        ch_g, ch_score = None, None
        sung_groups = {g for i, g in enumerate(gid) if sung[i]}
        for g in sung_groups:
            ix = [i for i in groups[g] if sung[i]]
            if len(ix) < 2:
                continue
            if loud is not None:
                sc = sum(loud(t0[i], t1[i]) for i in ix) / len(ix)
            else:
                sc = sum(plays[i] / max(1, blocks[i][1] - blocks[i][0]) for i in ix) / len(ix)
            if ch_score is None or sc > ch_score:
                ch_g, ch_score = g, sc
        if ch_g is not None and len(sung_groups) > 1:
            for i in range(nb):
                if sung[i]:
                    kind[i] = "chorus" if gid[i] == ch_g else "verse"
        # a short gap in the singing inside a verse or chorus is still that part
        if not any(_norm_line(x[2]) for x in lines):
            for i in range(1, nb - 1):
                if kind[i] is None and kind[i - 1] and kind[i + 1] and blocks[i][1] - blocks[i][0] <= 4 \
                        and (kind[i - 1] == kind[i + 1] or (kind[i - 1] == "verse" and kind[i + 1] == "chorus")):
                    kind[i] = kind[i - 1]
    # make each group of identical music agree (majority of its sung blocks)
    for g, ix in groups.items():
        ks = [kind[i] for i in ix if kind[i]]
        if ks:
            maj = max(set(ks), key=ks.count)
            for i in ix:
                if kind[i]:
                    kind[i] = maj
    # a sung part that keeps leading into the chorus, with its own music: prechorus
    if "chorus" in kind:
        for g, ix in groups.items():
            if any(kind[i] == "chorus" for i in ix) or not any(kind[i] for i in ix):
                continue
            before = sum(1 for i in ix if i + 1 < nb and kind[i + 1] == "chorus")
            if before >= 2 and before >= len(ix) / 2:
                for i in ix:
                    if kind[i]:
                        kind[i] = "prechorus"
        # a sung part heard once, late, between choruses: bridge
        last_ch = max(i for i in range(nb) if kind[i] == "chorus")
        for g, ix in groups.items():
            if len(ix) == 1 and kind[ix[0]] == "verse" and nb * 0.45 < ix[0] < last_ch:
                kind[ix[0]] = "bridge"

    names = []
    for i in range(nb):
        g = gid[i]
        if plays[i] == 0:
            names.append("noguitar")
        elif kind[i]:
            names.append(kind[i])
        elif first_sung is not None and i < first_sung:
            names.append("intro")
        elif last_sung is not None and i > last_sung:
            names.append("outro")
        elif first_sung is None and i == 0:
            names.append("intro")
        elif first_sung is None and i == nb - 1 and nb > 2:
            names.append("outro")
        elif lead_density is not None and _busy(lead_density, blocks[i], lead_density):
            names.append("solo")
        elif len(groups[g]) == 1 and first_sung is not None and i > first_sung:
            names.append("solo" if lead_density is not None else "riff")
        else:
            names.append("riff")
    return names


def _busy(dens, block, all_dens):
    a, b = block
    if b <= a:
        return False
    per_bar = sum(dens[a:b]) / (b - a)
    played = [d for d in all_dens if d > 0]
    if not played:
        return False
    played.sort()
    p75 = played[int(0.75 * (len(played) - 1))]
    return per_bar >= max(6, p75 * 1.1)


def detect(feats, bars, ends, density, lines=(), start=0, stop=None, lead_density=None):
    """Sections for one arrangement: [(bar_index, name), ...]."""
    stop = len(bars) if stop is None else stop
    cuts, S = segment(feats, bars, ends, lines, start, stop)
    blocks = [(c, cuts[k + 1] if k + 1 < len(cuts) else stop) for k, c in enumerate(cuts)]
    gid = label(blocks, S)
    names = name_blocks(blocks, gid, bars, ends, lines, density, lead_density)
    return [(a, n) for (a, _b), n in zip(blocks, names)], gid
