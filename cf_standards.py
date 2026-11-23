"""CustomsForge charting-standards audit for a built arrangement.

DLC Builder's own validity check (cdlc_check.py) catches what the game can't
load or shows wrong. This checks the rest of what the CustomsForge charting
standards ask for (ignition4.customsforge.com/kb -> Charting standards), in
the form the reviewers' own charts follow:

  timing      10 s of leading silence, a COUNT phrase of two empty measures
  sections    one roughly every 4 measures (2 in a solo on a lead part),
              every section is a phrase, "noguitar" where the part rests,
              under 100 phrases
  sustains    end at least a 1/32 note before the next note
  slides      a pitched slide links into its target note, and the target has
              a short sustain; an unpitched slide moves more than one fret
  chords      every fretted string has a finger, a finger never sits on two
              frets, fingers fit the hand position, repeated chords share a
              hand shape (the chord box shows on its first strum only), and
              the hand shape runs a little past its last strum
  positions   4 frets wide, every fretted note inside the position, no
              there-and-back detours, the same bar gets the same positions
  tones       a tone change sits before the note it's for, never on it
  lyrics      a capital at the start of each line, no punctuation at the end,
              words split into syllables

Every finding is (rule, time_seconds or None, message). Nothing here changes
a chart - gp2rs.py is where the chart is made to pass.
"""
import bisect
import re
import xml.etree.ElementTree as ET

RULES = {
    "silence":    "10 seconds of leading silence",
    "count":      "two empty count-in measures",
    "sec-long":   "a section every 4 measures or so",
    "sec-solo":   "a section every 2 measures in a solo",
    "sec-short":  "no sliver sections (well under one measure)",
    "sec-phrase": "every section starts a phrase",
    "sec-empty":  "a 'noguitar' section where the part rests",
    "ng-notes":   "no notes inside a 'noguitar' section",
    "phrases":    "fewer than 100 phrases",
    "sus-gap":    "a 1/32 gap after every sustain",
    "slide-link": "a pitched slide links into its target note",
    "slide-tail": "the note a slide lands on has a short sustain",
    "slide-1":    "an unpitched slide moves more than one fret",
    "fing-miss":  "every fretted string of a chord has a finger",
    "chord-imp":  "every chord can be held by one hand",
    "fing-dup":   "one finger, one fret",
    "fing-order": "higher frets get higher fingers",
    "fing-pos":   "chord fingers fit the hand position",
    "hs-miss":    "every chord sits in a hand shape",
    "hs-split":   "repeated chords share one hand shape",
    "hs-overlap": "hand shapes don't overlap",
    "hs-tail":    "a hand shape runs a little past its last strum",
    "fhp-width":  "hand positions are 4 frets wide",
    "fhp-out":    "every fretted note is inside the hand position",
    "fhp-held":   "the hand stays on a note that is still ringing",
    "fhp-flick":  "no there-and-back hand positions",
    "fhp-same":   "the same bar gets the same hand movements",
    "tone-on":    "a tone change sits before its note",
    "lyr-cap":    "each lyric line starts with a capital",
    "lyr-punct":  "no punctuation in the lyrics (apostrophes aside)",
    "lyr-long":   "lyric lines are short (40 characters at most)",
    "lyr-syl":    "lyrics are split into syllables",
}


def _f(el, name, default=0.0):
    try:
        return float(el.get(name, default))
    except (TypeError, ValueError):
        return default


def _i(el, name, default=-1):
    try:
        return int(float(el.get(name, default)))
    except (TypeError, ValueError):
        return default


class _A:
    def __init__(self, root):
        self.root = root
        self.eb = [(_f(e, "time"), _i(e, "measure", -1)) for e in root.find("ebeats")]
        self.bt = [e[0] for e in self.eb]
        self.mt = [t for t, m in self.eb if m >= 1]
        levels = list(root.find("levels"))
        self.tmpl = list(root.find("chordTemplates") or [])
        notes, chords, anchors, hs = [], [], [], []
        if len(levels) <= 1:
            lv = levels[0]
            notes, chords = list(lv.find("notes")), list(lv.find("chords"))
            anchors, hs = list(lv.find("anchors")), list(lv.find("handShapes"))
        else:
            # dynamic difficulty: each phrase's full chart is on its own top level
            ph = list(root.find("phrases") or [])
            its = sorted(((_f(p, "time"), _i(p, "phraseId")) for p in (root.find("phraseIterations") or [])),
                         key=lambda p: p[0])
            by_diff = {_i(l, "difficulty", 0): l for l in levels}
            for k, (t0, pid) in enumerate(its):
                t1 = its[k + 1][0] if k + 1 < len(its) else 1e9
                d = _i(ph[pid], "maxDifficulty", 0) if 0 <= pid < len(ph) else 0
                lv = by_diff.get(d) or levels[-1]
                notes += [n for n in lv.find("notes") if t0 - 1e-4 <= _f(n, "time") < t1 - 1e-4]
                chords += [c for c in lv.find("chords") if t0 - 1e-4 <= _f(c, "time") < t1 - 1e-4]
                anchors += [x for x in lv.find("anchors") if t0 - 1e-4 <= _f(x, "time") < t1 - 1e-4]
                hs += [h for h in lv.find("handShapes") if t0 - 1e-4 <= _f(h, "startTime") < t1 - 1e-4]
        self.notes = sorted(notes, key=lambda n: _f(n, "time"))
        self.chords = sorted(chords, key=lambda c: _f(c, "time"))
        _an = sorted(((_f(x, "time"), _i(x, "fret"), int(_f(x, "width", 4))) for x in anchors), key=lambda x: x[0])
        self.anchors = [x for k, x in enumerate(_an) if k == 0 or (x[1], x[2]) != (_an[k - 1][1], _an[k - 1][2])]
        self.at = [a[0] for a in self.anchors]
        self.hs = sorted(((_f(h, "startTime"), _f(h, "endTime"), _i(h, "chordId")) for h in hs),
                         key=lambda h: h[0])
        self.times = sorted({round(_f(n, "time"), 4) for n in self.notes} |
                            {round(_f(c, "time"), 4) for c in self.chords})
        self.bass = (root.findtext("arrangement") or "").strip().lower() == "bass"
        self.lead = (root.findtext("arrangement") or "").strip().lower() == "lead"

    def beat(self, t):
        if len(self.bt) < 2:
            return 0.5
        j = max(0, min(len(self.bt) - 2, bisect.bisect_right(self.bt, t + 1e-4) - 1))
        return self.bt[j + 1] - self.bt[j]

    def next_time(self, t):
        j = bisect.bisect_right(self.times, round(t, 4) + 1e-4)
        return self.times[j] if j < len(self.times) else None

    def anchor(self, t):
        j = bisect.bisect_right(self.at, t + 1e-3) - 1
        return self.anchors[j] if j >= 0 else None

    def measures_between(self, a, b):
        return bisect.bisect_left(self.mt, b - 1e-3) - bisect.bisect_left(self.mt, a - 1e-3)

    def chord_frets(self, c):
        cid = _i(c, "chordId")
        if not (0 <= cid < len(self.tmpl)):
            return [], []
        t = self.tmpl[cid]
        return ([_i(t, f"fret{s}") for s in range(6)], [_i(t, f"finger{s}") for s in range(6)])


def check_arrangement(xml_text_or_path, is_text=None):
    """[(rule, time, message)] for one instrumental arrangement XML."""
    if is_text is None:
        is_text = xml_text_or_path.lstrip().startswith("<")
    root = ET.fromstring(xml_text_or_path) if is_text else ET.parse(xml_text_or_path).getroot()
    a = _A(root)
    out = []

    def add(rule, t, msg):
        out.append((rule, None if t is None else round(t, 3), msg))

    # ── timing ────────────────────────────────────────────────────────────
    if a.bt and abs(a.bt[0] - 10.0) > 0.35:
        add("silence", a.bt[0], f"the first beat is at {a.bt[0]:.2f}s, not 10s")
    phrases = list(root.find("phrases") or [])
    pis = sorted(((_f(p, "time"), _i(p, "phraseId")) for p in (root.find("phraseIterations") or [])),
                 key=lambda p: p[0])
    names = [p.get("name", "") for p in phrases]
    if not pis or not (0 <= pis[0][1] < len(names)) or names[pis[0][1]].upper() != "COUNT":
        add("count", None, "the first phrase isn't COUNT")
    elif len(pis) > 1:
        n_m = a.measures_between(pis[0][0], pis[1][0])
        first_ev = a.times[0] if a.times else None
        if n_m != 2 and not (first_ev is not None and first_ev < pis[1][0] - 1e-3):
            add("count", pis[0][0], f"the count-in is {n_m} measures, not 2")
    if len(pis) >= 100:
        add("phrases", None, f"{len(pis)} phrases")

    def sus_items():
        for n in a.notes:
            yield _f(n, "time"), n
        for c in a.chords:
            for cn in c.findall("chordNote"):
                yield _f(c, "time"), cn

    # ── sections ──────────────────────────────────────────────────────────
    secs = sorted(((_f(s, "startTime"), (s.get("name") or "").lower()) for s in (root.find("sections") or [])),
                  key=lambda s: s[0])
    pit = [p[0] for p in pis]
    first_n = a.times[0] if a.times else None
    song_end = a.bt[-1] if a.bt else 0.0
    bpm = 60.0 / a.beat(secs[0][0]) if secs else 120.0
    for k, (t, nm) in enumerate(secs):
        end = secs[k + 1][0] if k + 1 < len(secs) else song_end
        has = bisect.bisect_left(a.times, round(t, 4) - 1e-3) < bisect.bisect_left(a.times, round(end, 4) - 1e-3)
        if not any(abs(t - p) < 0.002 for p in pit):
            add("sec-phrase", t, f"section '{nm}' doesn't start a phrase")
        n_m = a.measures_between(t, end)
        # a sliver of a section: Riff Repeater shows it as its own tiny block
        if k + 1 < len(secs) and len(a.mt) > 1:
            _j = max(0, min(len(a.mt) - 2, bisect.bisect_right(a.mt, t + 1e-3) - 1))
            _bar = a.mt[_j + 1] - a.mt[_j]
            if 0 < end - t < 0.75 * _bar and (has or nm != "noguitar"):
                add("sec-short", t, f"section '{nm}' is only {(end - t) / _bar:.1f} of a measure long")
        if nm == "noguitar":
            if has:
                add("ng-notes", t, "notes inside a 'noguitar' section")
            continue
        if not has:
            if first_n is not None and t > first_n:
                held = any(tt < t and tt + _f(n, "sustain") > t + 0.5 for tt, n in sus_items())
                if not held:
                    add("sec-empty", t, f"section '{nm}' has no notes - it should be 'noguitar'")
            continue
        fast = 60.0 / a.beat(t) >= 150.0
        limit = 9 if fast else 8
        if nm == "solo" and a.lead:
            if n_m > (8 if fast else 4):
                add("sec-solo", t, f"solo section is {n_m} measures long")
        elif n_m > limit:
            add("sec-long", t, f"section '{nm}' is {n_m} measures long")

    # ── sustains ──────────────────────────────────────────────────────────
    chord_ts = {round(_f(c, "time"), 4) for c in a.chords}
    single_at = {}
    for n in a.notes:
        single_at.setdefault(round(_f(n, "time"), 4), []).append(_i(n, "string"))

    def rings_on(t, n, s):
        """A single note held on purpose while other strings play (a unison
        bend, a drone): nothing else on its string and no chord until it
        ends. Returns the time it has to leave a gap before, or None."""
        if n.tag != "note" or _i(n, "fret") <= 0:
            return None
        end, beat = t + s, a.beat(t)
        j = bisect.bisect_right(a.times, round(t, 4) + 1e-4)
        if j >= len(a.times) or end - a.times[j] < beat / 2.0:
            return None
        while j < len(a.times) and a.times[j] < end - 0.02:
            tk = a.times[j]
            if tk in chord_ts or _i(n, "string") in single_at.get(tk, ()):
                return None
            j += 1
        return a.times[j] if j < len(a.times) else float("inf")

    for t, n in sus_items():
        s = _f(n, "sustain")
        if s <= 0 or n.get("linkNext") == "1":
            continue
        nx = a.next_time(t)
        if nx is not None and nx - t >= a.beat(t) / 4.0 - 0.002 and t + s > nx - a.beat(t) / 8.0 + 0.0015:
            add("sus-gap", t, f"sustain ends {max(0.0, nx - t - s) * 1000:.0f} ms before the next note")
    for t, n in sus_items():                # the hand can't leave a note that is still ringing
        s, fr = _f(n, "sustain"), _i(n, "fret")
        if s <= 0.1 or fr <= 0 or n.get("tap") not in (None, "0"):
            continue
        for at_, afr, aw in a.anchors:
            if t + 0.05 < at_ < t + s - 0.05 and not (afr <= fr <= afr + max(aw, 4) - 1):
                add("fhp-held", t, f"fret {fr} is still ringing when the hand moves to {afr}-{afr + aw - 1}")
                break

    # ── slides ────────────────────────────────────────────────────────────
    by_string = {}
    for n in a.notes:
        by_string.setdefault(_i(n, "string"), []).append((_f(n, "time"), _i(n, "fret"), n))
    for c in a.chords:
        for cn in c.findall("chordNote"):
            by_string.setdefault(_i(cn, "string"), []).append((_f(c, "time"), _i(cn, "fret"), cn))
    for s in by_string:
        by_string[s].sort(key=lambda x: x[0])
    for s, L in by_string.items():
        ts = [x[0] for x in L]
        for k, (t, fr, n) in enumerate(L):
            st = _i(n, "slideTo")
            if st > 0:
                end = t + _f(n, "sustain")
                nxt = L[k + 1] if k + 1 < len(L) else None
                lands = nxt is not None and abs(nxt[0] - end) < 0.02 and nxt[1] == st
                if lands and n.get("linkNext") != "1":
                    add("slide-link", t, f"slide to fret {st} isn't linked to the note it lands on")
                if lands and n.get("linkNext") == "1":
                    tgt = nxt[2]
                    if _f(tgt, "sustain") <= 0 and _i(tgt, "slideTo") <= 0 and _i(tgt, "slideUnpitchTo") <= 0:
                        nn = a.next_time(nxt[0])
                        room = (nn - nxt[0]) if nn is not None else 9.0
                        if room >= a.beat(nxt[0]) / 4.0 - 0.002:      # room for a 1/32 tail and a 1/32 gap
                            add("slide-tail", nxt[0], f"the note the slide lands on (fret {st}) has no sustain")
            su = _i(n, "slideUnpitchTo")
            if su >= 0 and abs(su - fr) == 1 and not (su < fr and fr <= 2):
                add("slide-1", t, f"unpitched slide from fret {fr} only goes to fret {su}")

    # ── chords and hand shapes ────────────────────────────────────────────
    hs_starts = [h[0] for h in a.hs]

    def hs_at(t):
        j = bisect.bisect_right(hs_starts, t + 1e-3) - 1
        while j >= 0:
            if a.hs[j][0] - 1e-3 <= t <= a.hs[j][1] + 1e-3:
                return j
            if a.hs[j][1] < t - 5:
                break
            j -= 1
        return None

    seen_tmpl = set()
    for c in a.chords:
        t = _f(c, "time")
        cid = _i(c, "chordId")
        frets, fingers = a.chord_frets(c)
        if not frets:
            continue
        if cid not in seen_tmpl:
            seen_tmpl.add(cid)
            pl = [(frets[s], fingers[s]) for s in range(6) if frets[s] > 0]
            if any(fi < 0 for _fr, fi in pl):
                add("fing-miss", t, f"chord {frets} has a fretted string with no finger")
            byf = {}
            for fr, fi in pl:
                if fi > 0:
                    byf.setdefault(fi, set()).add(fr)
            _ff = [fr for fr, _fi in pl]
            if len(set(_ff)) > 4 or (max(_ff) - min(_ff) > 5 if _ff else False):
                add("chord-imp", t, f"chord {frets} cannot be held by one hand as written - check the tab")
            elif any(len(v) > 1 for v in byf.values()):
                add("fing-dup", t, f"chord {frets} uses one finger on two frets ({fingers})")
            pr = sorted((fr, fi) for fr, fi in pl if fi > 0)
            if any(f2 < f1 for (r1, f1), (r2, f2) in zip(pr, pr[1:]) if r2 > r1):
                add("fing-order", t, f"chord {frets} has a lower finger on a higher fret ({fingers})")
        an = a.anchor(t)
        if an is not None:
            pl = [(fingers[s], frets[s]) for s in range(6) if frets[s] > 0 and fingers[s] > 0]
            if pl:
                fmin = min(fi for fi, _fr in pl)
                idx = min(fr for fi, fr in pl if fi == fmin) - (fmin - 1)
                if idx >= 1 and idx != an[1] and an[2] <= 4 and not any(fr < idx for _fi, fr in pl):
                    add("fing-pos", t, f"chord {frets} fingered {fingers} puts the index finger on fret {idx}, "
                                       f"but the hand position is fret {an[1]}")
        j = hs_at(t)
        if j is None:
            add("hs-miss", t, f"chord {frets} isn't inside a hand shape")

    for (h0, h1, _hid), (g0, _g1, _gid) in zip(a.hs, a.hs[1:]):
        if g0 < h1 - 0.002:
            add("hs-overlap", g0, "a hand shape starts before the last one ends")
    chord_ts = [_f(c, "time") for c in a.chords]
    for j, (h0, h1, hid) in enumerate(a.hs):
        lo = bisect.bisect_left(chord_ts, h0 - 1e-3)
        hi = bisect.bisect_left(chord_ts, h1 - 1e-3)
        inside = a.chords[lo:hi]
        last_t = None
        k0 = bisect.bisect_left(a.times, round(h0, 4) - 1e-3)
        k1 = bisect.bisect_left(a.times, round(h1, 4) - 1e-3)
        if k1 > k0:
            last_t = a.times[k1 - 1]
        if last_t is not None:
            nxt = a.next_time(last_t)
            want = a.beat(last_t) / 8.0
            room = (nxt - last_t) if nxt is not None else 9.0
            nxt_anchor = next((x for x in a.at if x > last_t + 1e-3), None)
            if nxt_anchor is not None:
                room = min(room, nxt_anchor - last_t)
            if h1 - last_t < want - 0.003 and room > want + 0.004:
                add("hs-tail", h0, f"hand shape ends {max(0.0, h1 - last_t) * 1000:.0f} ms after its last strum")
    # repeats that should share a shape: same chord, plain, close together, each in its own shape
    prev = None
    for c in a.chords:
        t = _f(c, "time")
        cid = _i(c, "chordId")
        j = hs_at(t)
        cn = c.findall("chordNote")
        plain = not any(x.get(k) not in (None, "0", "-1", "0.000")
                        for x in cn for k in ("bend", "slideTo", "slideUnpitchTo", "vibrato", "tremolo",
                                              "hammerOn", "pullOff", "tap", "harmonic", "harmonicPinch",
                                              "linkNext")) and c.get("linkNext") != "1" \
            and max([_f(x, "sustain") for x in cn] or [0.0]) <= a.beat(t) / 2.0
        if prev is not None:
            pt, pcid, pj, pplain = prev
            between = bisect.bisect_left(a.times, round(t, 4) - 1e-3) - bisect.bisect_right(a.times, round(pt, 4) + 1e-3)
            anchor_between = bisect.bisect_right(a.at, t + 1e-3) - bisect.bisect_right(a.at, pt + 1e-3)
            if (cid == pcid and plain and pplain and j is not None and pj is not None and j != pj
                    and between == 0 and anchor_between == 0 and t - pt <= a.beat(t) + 0.004):
                add("hs-split", t, "repeated chord has its own hand shape")
        prev = (t, cid, j, plain)

    # ── hand positions ────────────────────────────────────────────────────
    taps = {round(_f(n, "time"), 4) for n in a.notes if n.get("tap") not in (None, "0")}
    for t, fr, w in a.anchors:
        if w != 4:
            lo = bisect.bisect_left(a.times, round(t, 4) - 1e-3)
            nxt_a = next((x for x in a.at if x > t + 1e-3), 1e9)
            hi = bisect.bisect_left(a.times, round(nxt_a, 4) - 1e-3)
            span_ok = False
            for n in a.notes:
                nt = _f(n, "time")
                if t - 1e-3 <= nt < nxt_a and (round(nt, 4) in taps or _i(n, "fret") - fr >= 4):
                    span_ok = True
                    break
            if not span_ok:
                for c in a.chords:
                    ct = _f(c, "time")
                    if t - 1e-3 <= ct < nxt_a:
                        fs = [x for x in a.chord_frets(c)[0] if x > 0]
                        if fs and max(fs) - fr >= 4:
                            span_ok = True
                            break
            if not span_ok:                 # a note still ringing from before reaches that far
                for nt, n in sus_items():
                    if nt < t - 1e-3 and nt + _f(n, "sustain") > t + 0.05 and _i(n, "fret") - fr >= 4:
                        span_ok = True
                        break
            if not span_ok:
                add("fhp-width", t, f"hand position at fret {fr} is {w} frets wide")
    ev = []                                # (time, lo, hi, signature)
    for n in a.notes:
        fr = _i(n, "fret")
        if n.get("tap") not in (None, "0"):
            fr = 0
        ev.append((_f(n, "time"), fr, fr, (_i(n, "string"), _i(n, "fret"),
                                           _i(n, "slideTo", -1), _i(n, "slideUnpitchTo", -1))))
    for c in a.chords:
        frets, _fg = a.chord_frets(c)
        fs = [x for x in frets if x > 0]
        ev.append((_f(c, "time"), min(fs) if fs else 0, max(fs) if fs else 0,
                   tuple((s, frets[s]) for s in range(6) if frets[s] >= 0)))
    ev.sort(key=lambda e: e[0])
    slid_into = set()
    for s, L in by_string.items():
        for k, (t, fr, n) in enumerate(L):
            if (_i(n, "slideTo") > 0 or _i(n, "slideUnpitchTo") > 0) and k + 1 < len(L):
                slid_into.add(round(L[k + 1][0], 4))
    for t, lo, hi, _sig in ev:
        if hi <= 0:
            continue
        an = a.anchor(t)
        if an is None:
            add("fhp-out", t, "a note before the first hand position")
            continue
        if lo < an[1] or hi > an[1] + max(an[2], 4) - 1:
            if hi - lo > 3 and lo == an[1]:
                continue                    # a wide chord: the position sits on its lowest fret
            add("fhp-out", t, f"fret {lo if lo < an[1] else hi} is outside the hand position {an[1]}-{an[1] + an[2] - 1}")
    et = [e[0] for e in ev]
    for k in range(1, len(a.anchors) - 1):
        A, B, C = a.anchors[k - 1], a.anchors[k], a.anchors[k + 1]
        if A[1] != C[1] or A[2] != C[2] or B[1] == A[1]:
            continue
        seg = [e for e in ev[bisect.bisect_left(et, B[0] - 1e-3):bisect.bisect_left(et, C[0] - 1e-3)] if e[2] > 0]
        def _sets_position(e):              # a chord's fingering decides where the hand is
            if not (e[3] and isinstance(e[3][0], tuple)):
                return False
            fr = [x[1] for x in e[3] if x[1] > 0]
            ss = sorted(x[0] for x in e[3] if x[1] > 0)
            barre = len(set(fr)) == 1 and min(x[0] for x in e[3]) != 0 and ss == list(range(ss[0], ss[0] + len(ss)))
            return len(fr) >= 2 and not barre
        if seg and len(seg) <= 6 and all(A[1] <= e[1] and e[2] <= A[1] + A[2] - 1 for e in seg) \
                and not any(_sets_position(e) for e in seg):
            add("fhp-flick", B[0], f"hand position {A[1]} -> {B[1]} -> {A[1]} for {len(seg)} note(s) that fit at {A[1]}")
    # identical bars, identical positions
    bars = {}
    for t, lo, hi, sig in ev:
        j = bisect.bisect_right(a.mt, t + 1e-3) - 1
        if j < 0:
            continue
        m_end = a.mt[j + 1] if j + 1 < len(a.mt) else a.mt[j] + 4 * a.beat(t)
        pos = int(round((t - a.mt[j]) / max(1e-6, m_end - a.mt[j]) * 192))
        an = a.anchor(t)
        bars.setdefault(j, []).append((pos, sig, (an[1], an[2]) if (an and hi > 0) else None))
    groups = {}
    for j, items in bars.items():
        if sum(1 for x in items if x[2] is not None) >= 4:   # a real riff, not a note or two
            groups.setdefault(tuple((p, s) for p, s, _a in items), []).append(j)

    def _moves(items):
        """Where the hand moves inside the bar: (event index, fret) for every
        change after the first fretted note. The last note is left out - a move
        there is the hand getting ready for what comes next."""
        fr = [(k, x[2][0]) for k, x in enumerate(items) if x[2] is not None]
        return tuple((k, f) for (k, f), (_k0, f0) in zip(fr[1:-1], fr[:-2]) if f != f0)

    for sig, members in groups.items():
        if len(members) < 2:
            continue
        lays = {}
        for j in members:
            lays.setdefault(_moves(bars[j]), []).append(j)
        if len(lays) > 1:
            common = max(lays.values(), key=len)
            for lay, js in lays.items():
                if js is not common and lay:
                    for j in js:
                        add("fhp-same", a.mt[j], f"measure {j + 1} has the notes of measure {common[0] + 1} but the hand moves at different notes")

    # ── tones ─────────────────────────────────────────────────────────────
    tones = root.find("tones")
    if tones is not None:
        for tn in tones:
            tt = _f(tn, "time")
            if tt <= (a.times[0] if a.times else 0) + 1e-3:
                continue
            j = bisect.bisect_left(a.times, round(tt, 4) - 0.004)
            if j < len(a.times) and abs(a.times[j] - tt) < 0.004:
                add("tone-on", tt, "a tone change is exactly on a note")
    return out


_PUNCT_END = re.compile(r"[,.;:!?…]+$")


def check_vocals(xml_text_or_path, syllables=None, is_text=None):
    """[(rule, time, message)] for a vocals XML. `syllables(word) -> int`
    (optional) lets the check tell which words should have been split."""
    if is_text is None:
        is_text = xml_text_or_path.lstrip().startswith("<")
    root = ET.fromstring(xml_text_or_path) if is_text else ET.parse(xml_text_or_path).getroot()
    out = []
    line_start = True
    carry = ""                              # syllables of the word so far
    line_len = 0
    for v in root:
        t = _f(v, "time")
        raw = v.get("lyric", "")
        end = raw.endswith("+")
        txt = raw[:-1] if end else raw
        cont = txt.endswith("-")
        core = txt[:-1] if cont else txt
        if line_start and not carry:
            m = re.search(r"[^\W\d_]", core, re.UNICODE)
            if m and m.group(0) != m.group(0).upper():
                out.append(("lyr-cap", round(t, 3), f"line starts with '{core}'"))
        if re.search(r"[.,;:!?\"“”()\[\]…¡¿]", core):
            out.append(("lyr-punct", round(t, 3), f"'{core}' has punctuation"))
        line_len += len(core) + (0 if cont else 1)
        if end:
            if line_len - 1 > 40:
                out.append(("lyr-long", round(t, 3), f"a lyric line is {line_len - 1} characters long"))
            line_len = 0
        if syllables is not None and not cont and not carry:
            try:
                n = syllables(core)
            except Exception:
                n = 1
            if n >= 2:
                out.append(("lyr-syl", round(t, 3), f"'{core}' is {n} syllables on one note"))
        carry = (carry + core) if cont else ""
        line_start = end
    return out


def summarize(findings):
    """{rule: count}, in RULES order."""
    c = {}
    for r, _t, _m in findings:
        c[r] = c.get(r, 0) + 1
    return {r: c[r] for r in RULES if r in c}


def report(findings, log=print, name="", limit=4):
    """Plain-language report through `log`; True when nothing was found."""
    if not findings:
        log(f"  [standards] ✓ {name + ': ' if name else ''}meets the CustomsForge charting standards this check covers.")
        return True
    s = summarize(findings)
    log(f"  [standards] ⚠ {name + ': ' if name else ''}{len(findings)} thing(s) a CustomsForge reviewer would flag:")
    for rule, n in s.items():
        ex = [f for f in findings if f[0] == rule][:limit]
        where = ", ".join(f"{int(t) // 60}:{t % 60:04.1f}" for _r, t, _m in ex if t is not None)
        log(f"      - {RULES[rule]}: {n}x" + (f" (at {where}{', ...' if n > len(ex) else ''})" if where else "")
            + f" - e.g. {ex[0][2]}")
    return False
