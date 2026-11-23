"""cdlc_check.py - DLC Builder's arrangement validation, for RS Studio builds.

CustomsForge's charting standards (2025) require fixing every issue DLC
Builder's validity check reports before uploading. RS Studio packs with
RSDDC_Build2, which doesn't run those checks, so this is a straight port of
Rocksmith2014.NET's checkers (XML.Processing/Checkers/InstrumentalChecker.fs,
VocalsChecker.fs and DLCBuilder.Domain checkBassTuning), using the same issue
codes (I01-I42, V01-V03) so they can be looked up in DLC Builder's docs.

Usage:
    issues = check_instrumental("song_lead.xml")
    issues = check_vocals("song_vocals.xml")
    issues = check_build(xml_list, vocals, log)   # what build_project() calls
Each issue is (code, message, time_ms or None).
"""
import os
import re
import xml.etree.ElementTree as ET

try:
    from gp2rs import LYRICS_CHARSET
except Exception:  # pragma: no cover
    LYRICS_CHARSET = None

MESSAGES = {
    "I01": "Applause start event without an end event",
    "I02": "Crowd event between the intro applause events",
    "I03": "Note linked to a chord",
    "I04": "LinkNext with no note after it on the same string",
    "I05": "LinkNext slide doesn't end on the next note's fret",
    "I06": "LinkNext into a note on a different fret",
    "I07": "LinkNext bend doesn't match the next note's bend",
    "I08": "Incorrect LinkNext (next note isn't at the end of the sustain)",
    "I09": "Unpitched slide with LinkNext",
    "I10": "Phrase starts on a LinkNext note's sustain",
    "I11": "Note is both a harmonic and a pinch harmonic",
    "I13": "7th fret harmonic with sustain",
    "I14": "Bend with no bend values",
    "I15": "Tone change placed exactly on a note",
    "I16": "Note inside a 'noguitar' section",
    "I18": "LinkNext chord without LinkNext chord notes",
    "I20": "Chord fingering doesn't match the fret-hand position",
    "I21": "Fret-hand position change inside a handshape",
    "I22": "Fret-hand position change inside a handshape at a phrase boundary",
    "I23": "Fret-hand position right at the end of an unpitched slide",
    "I25": "Notes inside the first (COUNT) phrase",
    "I26": "No END phrase",
    "I27": "Possibly wrong chord fingering",
    "I28": "Barre over open strings",
    "I29": "Muted string in a non-muted chord",
    "I30": "More than 100 phrases",
    "I31": "Hammer-on/pull-off into the same note",
    "I32": "Finger change during a slide",
    "I33": "Position shift into a pull-off",
    "I34": "Overlapping bend values",
    "I35": "Natural harmonic with a bend",
    "I36": "Note on a 5th/6th string in a bass arrangement",
    "I37": "Incorrect mover1 phrase",
    "I38": "Fret number above 24",
    "I39": "Note after the end of the song (END phrase)",
    "I40": "Vibrato/tremolo/slide note without sustain",
    "I41": "Low bass tuning without the low tuning fix (A220)",
    "I42": "Negative bass tuning values with A220 tuning pitch",
    "V01": "Lyric character not in the font",
    "V02": "Lyric too long (over 47 bytes)",
    "V03": "Lyrics have no line breaks",
}


def _ms(v):
    try:
        return int(round(float(v) * 1000))
    except Exception:
        return 0


def _i(el, name, default=0):
    try:
        return int(float(el.get(name, default)))
    except Exception:
        return default


class _Note:
    __slots__ = ("time", "string", "fret", "sustain", "link_next", "slide_to", "slide_unpitch_to",
                 "harmonic", "pinch", "hammer", "pull", "tremolo", "vibrato", "ignore", "mute",
                 "bend_values")

    def __init__(self, el):
        self.time = _ms(el.get("time"))
        self.string = _i(el, "string")
        self.fret = _i(el, "fret")
        self.sustain = _ms(el.get("sustain", 0))
        self.link_next = _i(el, "linkNext") != 0
        self.slide_to = _i(el, "slideTo", -1)
        self.slide_unpitch_to = _i(el, "slideUnpitchTo", -1)
        self.harmonic = _i(el, "harmonic") != 0
        self.pinch = _i(el, "harmonicPinch") != 0
        self.hammer = _i(el, "hammerOn") != 0
        self.pull = _i(el, "pullOff") != 0
        self.tremolo = _i(el, "tremolo") != 0
        self.vibrato = _i(el, "vibrato") != 0
        self.ignore = _i(el, "ignore") != 0
        self.mute = _i(el, "mute") != 0
        self.bend_values = [(_ms(b.get("time")), float(b.get("step", 0) or 0))
                            for b in el.iter("bendValue")]

    is_bend = property(lambda s: len(s.bend_values) > 0)
    is_slide = property(lambda s: s.slide_to != -1)
    is_uslide = property(lambda s: s.slide_unpitch_to != -1)
    is_hopo = property(lambda s: s.hammer or s.pull)


class _Chord:
    def __init__(self, el):
        self.time = _ms(el.get("time"))
        self.chord_id = _i(el, "chordId")
        self.link_next = _i(el, "linkNext") != 0
        self.fhmute = _i(el, "fretHandMute") != 0
        self.high_density = _i(el, "highDensity") != 0
        self.ignore = _i(el, "ignore") != 0
        self.notes = [_Note(cn) for cn in el.findall("chordNote")]


class _Level:
    def __init__(self, el):
        # file order throughout, exactly as DLC Builder reads them
        self.notes = [_Note(n) for n in el.findall("notes/note")]
        self.chords = [_Chord(c) for c in el.findall("chords/chord")]
        self.anchors = [(_ms(a.get("time")), _i(a, "fret"), float(a.get("width", 4) or 4))
                        for a in el.findall("anchors/anchor")]
        # file order, like DLC Builder (its neighbour checks use list order)
        self.handshapes = [(_i(h, "chordId"), _ms(h.get("startTime")), _ms(h.get("endTime")))
                           for h in el.findall("handShapes/handShape")]

    def anchor_at(self, t):
        for a in self.anchors:
            if a[0] == t:
                return a
        return None

    def active_anchor(self, t):
        """tryFindActiveAnchor: last anchor at or before t (the first one if none)."""
        if not self.anchors:
            return None
        found = self.anchors[0]
        for a in self.anchors:
            if a[0] > t:
                break
            found = a
        return found


class _Arr:
    def __init__(self, path):
        root = ET.parse(path).getroot()
        self.song_length = _ms(root.findtext("songLength") or 0)
        props = root.find("arrangementProperties")
        self.path_bass = props is not None and _i(props, "pathBass") == 1
        self.phrases = [p.get("name", "") for p in root.findall("phrases/phrase")]
        self.iters = [(_ms(p.get("time")), _i(p, "phraseId")) for p in root.findall("phraseIterations/phraseIteration")]
        self.sections = [(s.get("name", ""), _ms(s.get("startTime"))) for s in root.findall("sections/section")]
        self.events = [(_ms(e.get("time")), e.get("code", "")) for e in root.findall("events/event")]
        self.tone_changes = [_ms(t.get("time")) for t in root.findall("tones/tone")]
        self.templates = []
        for ct in root.findall("chordTemplates/chordTemplate"):
            self.templates.append(([_i(ct, f"fret{i}", -1) for i in range(6)],
                                   [_i(ct, f"finger{i}", -1) for i in range(6)]))
        self.levels = [_Level(l) for l in root.findall("levels/level")]


def _issue(code, t=None):
    return (code, MESSAGES.get(code, code), t)


# ── helpers (Utils.fs) ───────────────────────────────────────────────────────
def _prev_same_string(notes, idx):
    start = notes[idx]
    diff_between = False
    i = idx - 1
    while i >= 0:
        n = notes[i]
        if n.time == start.time:
            i -= 1
            continue
        if n.string != start.string:
            diff_between = True
            i -= 1
            continue
        return n, diff_between
    return None, diff_between


def _next_same_string(notes, idx, note):
    if idx == -1:
        for n in notes:
            if n.time > note.time and n.string == note.string:
                return n
        return None
    for n in notes[idx + 1:]:
        if n.string == note.string:
            return n
    return None


def _fret_or_slide_end(n):
    if n.is_slide:
        return n.slide_to
    if n.is_uslide:
        return n.slide_unpitch_to
    return n.fret


def _prev_chord_using_string(arr, chords, string, t):
    for c in reversed(chords):
        if c.time >= t:
            continue
        if 0 <= c.chord_id < len(arr.templates) and arr.templates[c.chord_id][0][string] > -1:
            for cn in c.notes:
                if cn.string == string:
                    return c, _fret_or_slide_end(cn)
            return c, arr.templates[c.chord_id][0][string]
    return None


def _ng_sections(arr):
    out = []
    for i, (name, t) in enumerate(arr.sections):
        end = arr.sections[i + 1][1] if i + 1 < len(arr.sections) else arr.song_length
        if name.startswith("noguitar"):
            out.append((t, end))
    return out


def _end_time(arr):
    if arr.iters:
        t, pid = arr.iters[-1]
        if 0 <= pid < len(arr.phrases) and arr.phrases[pid].upper() == "END":
            return t
    return arr.song_length


def _overlapping_bend(bvs):
    for a, b in zip(bvs, bvs[1:]):
        if a[0] == b[0]:
            return _issue("I34", b[0])
    return None


def _check_link_next(level, idx, note):
    if any(c.time == note.time + note.sustain and c.notes and any(cn.string == note.string for cn in c.notes)
           for c in level.chords):
        return _issue("I03", note.time)
    nxt = _next_same_string(level.notes, idx, note)
    if nxt is None:
        return _issue("I04", note.time)
    if nxt.time - (note.time + note.sustain) > 1:
        return _issue("I08", note.time)
    if note.fret != nxt.fret:
        slide_to = note.slide_unpitch_to if note.slide_to == -1 else note.slide_to
        if slide_to == nxt.fret:
            return None
        if slide_to != -1:
            return _issue("I05", note.time)
        return _issue("I06", nxt.time)
    if note.is_bend:
        last = note.bend_values[-1][1]
        first = nxt.bend_values[0][1] if (nxt.is_bend and nxt.time == nxt.bend_values[0][0]) else 0.0
        if last != first:
            return _issue("I07", nxt.time)
    return None


def _phrase_change_on_sustain(arr, note):
    return any(note.time < t <= note.time + note.sustain and not arr.phrases[pid].startswith("mover")
               for t, pid in arr.iters if 0 <= pid < len(arr.phrases))


# ── checks (InstrumentalChecker.fs) ──────────────────────────────────────────
def _check_crowd_events(arr):
    start = next((e for e in arr.events if e[1] == "E3"), None)
    end = next((e for e in arr.events if e[1] == "E13"), None)
    if start is None:
        return []
    if end is None:
        return [_issue("I01", start[0])]
    rx = re.compile(r"e[0-2]|E3|D3$")
    return [_issue("I02", t) for t, c in arr.events if start[0] < t < end[0] and rx.search(c)]


def _check_notes(arr, level):
    out = []
    ng = _ng_sections(arr)
    end_t = _end_time(arr)
    notes = level.notes
    for i, n in enumerate(notes):
        t = n.time
        prev, diff_between = _prev_same_string(notes, i)
        if n.link_next and n.is_uslide:
            out.append(_issue("I09", t))
        if n.link_next and _phrase_change_on_sustain(arr, n):
            out.append(_issue("I10", t))
        if n.harmonic and n.pinch:
            out.append(_issue("I11", t))
        if not n.ignore and n.fret == 7 and n.harmonic and n.sustain > 0:
            out.append(_issue("I13", t))
        if n.is_bend:
            if n.harmonic:
                out.append(_issue("I35", t))
            if not any(step != 0.0 for _, step in n.bend_values):
                out.append(_issue("I14", t))
            ob = _overlapping_bend(n.bend_values)
            if ob:
                out.append(ob)
        if t in arr.tone_changes:
            out.append(_issue("I15", t))
        if n.link_next:
            ln = _check_link_next(level, i, n)
            if ln:
                out.append(ln)
        if any(a <= t < b for a, b in ng):
            out.append(_issue("I16", t))
        if n.is_hopo and not diff_between:
            pc = _prev_chord_using_string(arr, level.chords, n.string, t)
            if prev is None and pc is not None and pc[1] == n.fret:
                out.append(_issue("I31", t))
            elif prev is not None and pc is not None and pc[0].time > prev.time:
                if pc[1] == n.fret:
                    out.append(_issue("I31", t))
            elif prev is not None:
                if _fret_or_slide_end(prev) == n.fret:
                    out.append(_issue("I31", t))
        if n.is_slide:
            slide_anchor = level.anchor_at(n.time + n.sustain)
            active = level.active_anchor(t)
            if slide_anchor is not None and active is not None:
                cannot = (slide_anchor[2] != active[2] and slide_anchor[2] > 4
                          and n.slide_to != slide_anchor[1] + slide_anchor[2])
                if not cannot:
                    def finger(anchor, fret):
                        return max(1, min(4, 1 + fret - (anchor[2] - 4)))
                    start_f = finger(active, n.fret - active[1])
                    end_f = finger(slide_anchor, n.slide_to - slide_anchor[1])
                    low = active[1] == 1 and active[1] - end_f < 0
                    if not low and start_f != end_f:
                        out.append(_issue("I32", t))
        at = level.anchor_at(t)
        if at is not None:
            prev_a = level.active_anchor(t - 10)
            if prev_a is not None and prev_a != at and n.pull and n.fret > 0:
                out.append(_issue("I33", t))
        if arr.path_bass and n.string >= 4:
            out.append(_issue("I36", t))
        if n.fret > 24:
            out.append(_issue("I38", t))
        if t >= end_t:
            out.append(_issue("I39", t))
        if n.sustain < 5 and (n.tremolo or n.vibrato or n.is_slide or n.is_uslide):
            out.append(_issue("I40", t))
    return out


def _strange_fingering(arr, chord):
    if not (0 <= chord.chord_id < len(arr.templates)):
        return False
    frets, fingers = arr.templates[chord.chord_id]
    lowest = next((f for f in sorted(fingers) if f > 0), None)
    if lowest is None:
        return False
    filtered = [fr for i, fr in enumerate(frets) if not (fingers[i] == 0 or fr <= 0)]
    lowest_fret = frets[fingers.index(lowest)]
    return any(fr < lowest_fret for fr in filtered)


def _barre_over_open(arr, chord):
    if not (0 <= chord.chord_id < len(arr.templates)):
        return False
    frets, fingers = arr.templates[chord.chord_id]
    for f in range(0, 5):
        if f in fingers:
            lo = fingers.index(f)
            hi = len(fingers) - 1 - fingers[::-1].index(f)
            if hi > lo and 0 in frets[lo:hi]:
                return True
    return False


def _check_chords(arr, level):
    out = []
    ng = _ng_sections(arr)
    end_t = _end_time(arr)
    for c in level.chords:
        t = c.time
        cns = c.notes
        if cns:
            if not c.ignore and any(cn.sustain > 0 and cn.fret == 7 and cn.harmonic for cn in cns):
                out.append(_issue("I13", t))
            if any(cn.link_next and cn.is_uslide for cn in cns):
                out.append(_issue("I09", t))
            if any(cn.harmonic and cn.pinch for cn in cns):
                out.append(_issue("I11", t))
            if any(cn.is_bend and not any(s != 0.0 for _, s in cn.bend_values) for cn in cns):
                out.append(_issue("I14", t))
            if any(cn.sustain < 5 and (cn.tremolo or cn.vibrato or cn.is_slide or cn.is_uslide) for cn in cns):
                out.append(_issue("I40", t))
            for cn in cns:
                if cn.is_bend:
                    ob = _overlapping_bend(cn.bend_values)
                    if ob:
                        out.append(ob)
                        break
            for cn in cns:
                if cn.link_next:
                    ln = _check_link_next(level, -1, cn)
                    if ln:
                        out.append(ln)
            at = level.anchor_at(t)
            if at is not None:
                prev_a = level.active_anchor(t - 10)
                if prev_a is not None and prev_a != at and any(cn.pull and cn.fret > 0 for cn in cns):
                    out.append(_issue("I33", t))
            if arr.path_bass and any(cn.string >= 4 for cn in cns):
                out.append(_issue("I36", t))
        if c.link_next and (not cns or all(not cn.link_next for cn in cns)):
            out.append(_issue("I18", t))
        if t in arr.tone_changes:
            out.append(_issue("I15", t))
        if cns and not c.high_density:
            if _strange_fingering(arr, c):
                out.append(_issue("I27", t))
            if _barre_over_open(arr, c):
                out.append(_issue("I28", t))
            if (not c.fhmute and any(cn.mute for cn in cns) and not all(cn.mute for cn in cns)):
                out.append(_issue("I29", t))
        if any(a <= t < b for a, b in ng):
            out.append(_issue("I16", t))
        if t >= end_t:
            out.append(_issue("I39", t))
    return out


def _check_handshapes(arr, level):
    out = []
    hss = level.handshapes

    def last_anchor_before(t):
        found = None
        for a in level.anchors:
            if a[0] <= t:
                found = a
        return found

    def same_anchor_1st_finger(nb, active):
        if nb is None or not (0 <= nb[0] < len(arr.templates)):
            return False
        return 1 in arr.templates[nb[0]][1] and last_anchor_before(nb[1]) == active

    for i, hs in enumerate(hss):
        if not (0 <= hs[0] < len(arr.templates)):
            continue
        prev = hss[i - 1] if i > 0 else None
        nxt = hss[i + 1] if i + 1 < len(hss) else None
        active = last_anchor_before(hs[1])
        frets, fingers = arr.templates[hs[0]]
        if not any(f in (0, 1) for f in fingers) and active is not None:
            bad = any(fr == active[1] and fi != -1 for fr, fi in zip(frets, fingers))
            if bad and not (same_anchor_1st_finger(prev, active) or same_anchor_1st_finger(nxt, active)):
                out.append(_issue("I20", hs[1]))
    return out


def _check_anchors(arr, level):
    mover_times = [t for t, pid in arr.iters
                   if 0 <= pid < len(arr.phrases) and arr.phrases[pid].startswith("mover")]

    def is_mover(t):
        return any(abs(m - t) <= 1 for m in mover_times)
    phrase_times = {t for t, _ in arr.iters} | {t for _, t in arr.sections}
    out = []
    for a in level.anchors:
        if any(a[0] > hs[1] and a[0] < hs[2] for hs in level.handshapes) and not is_mover(a[0]):
            out.append(_issue("I22" if a[0] in phrase_times else "I21", a[0]))
    slide_ends = [n.time + n.sustain for n in level.notes if n.is_uslide]
    for a in level.anchors:
        if any(abs(a[0] - t) < 4 for t in slide_ends) and not is_mover(a[0]):
            out.append(_issue("I23", a[0]))
    return out


def _check_phrases(arr):
    if len(arr.iters) < 2:
        return []
    out = []
    first_note = None
    for lvl in arr.levels:
        if lvl.notes or lvl.chords:
            cands = ([lvl.notes[0].time] if lvl.notes else []) + ([lvl.chords[0].time] if lvl.chords else [])
            first_note = min(cands)
            break
    if first_note is not None and first_note < arr.iters[1][0]:
        out.append(_issue("I25", first_note))
    if not any(p.upper() == "END" for p in arr.phrases):
        out.append(_issue("I26"))
    if len(arr.iters) > 100:
        out.append(_issue("I30"))
    if arr.levels:
        lvl = arr.levels[0]
        times = {n.time for n in lvl.notes} | {c.time for c in lvl.chords}
        for t, pid in arr.iters:
            if 0 <= pid < len(arr.phrases) and arr.phrases[pid].lower() == "mover1" and t in times:
                out.append(_issue("I37", t))
    return out


def check_instrumental(path):
    """All of DLC Builder's instrumental checks. Returns sorted (code, msg, time_ms)."""
    arr = _Arr(path)
    issues = _check_crowd_events(arr) + _check_phrases(arr)
    for lvl in arr.levels:
        issues += _check_notes(arr, lvl) + _check_chords(arr, lvl)
        issues += _check_handshapes(arr, lvl) + _check_anchors(arr, lvl)
    seen, out = set(), []
    for iss in issues:
        if iss not in seen:
            seen.add(iss)
            out.append(iss)
    return sorted(out, key=lambda x: -1 if x[2] is None else x[2])


def check_bass_tuning(tuning, pitch):
    """DLC Builder's bass-arrangement tuning check (I41 / I42)."""
    out = []
    if pitch > 230.0 and any(t < -4 for t in tuning):
        out.append(_issue("I41"))
    if pitch <= 220.0 and any(t < 0 for t in tuning):
        out.append(_issue("I42"))
    return out


def check_vocals(path, custom_charset=None):
    """DLC Builder's vocals checks (V01-V03)."""
    root = ET.parse(path).getroot()
    vocals = [(_ms(v.get("time")), v.get("lyric", "")) for v in root.findall("vocal")]
    out = []
    for t, lyric in vocals:
        if len(lyric.encode("utf-8")) > 47:
            out.append(("V02", f"{MESSAGES['V02']}: {lyric!r}", t))
    if vocals and not any(l.endswith("+") for _, l in vocals[:-1]):
        out.append(_issue("V03"))
    charset = custom_charset if custom_charset is not None else LYRICS_CHARSET
    if charset:
        for t, lyric in vocals:
            actual = lyric[:-1] if lyric.endswith(("-", "+")) else lyric
            bad = next((ch for ch in actual if ch not in charset), None)
            if bad is not None:
                out.append(("V01", f"{MESSAGES['V01']}: {bad!r} in {lyric!r}", t))
                break
    return out


def _glyph_charset(font_path):
    """Characters in a custom font (<name>.glyphs.xml next to the .dds)."""
    if not font_path:
        return None
    gpath = os.path.splitext(font_path)[0] + ".glyphs.xml"
    if not os.path.isfile(gpath):
        return None
    try:
        root = ET.parse(gpath).getroot()
        return "".join(g.get("Symbol", "") for g in root.iter("GlyphDefinition"))
    except Exception:
        return None


def fmt_time(ms):
    if ms is None:
        return "     -   "
    s = ms / 1000.0
    return f"{int(s // 60)}:{s % 60:06.3f}"


def check_build(xmls, vocals=None, log=print):
    """Check every arrangement of a build and log the results.
    xmls: [(xml_path, arrangement_label, is_bass, tuning_offsets, tuning_pitch)]
    vocals: (xml_path, custom_font_filename_or_None) or None.
    Returns a flat list of (label, code, message, time_ms)."""
    found = []
    for path, label, is_bass, tuning, pitch in xmls:
        try:
            iss = check_instrumental(path)
            if is_bass:
                iss = check_bass_tuning(tuning, pitch) + iss
        except Exception as e:
            log(f"  [check] {label}: couldn't check ({e})")
            continue
        found += [(label, c, m, t) for c, m, t in iss]
    if vocals:
        vpath, font = vocals
        try:
            cs = _glyph_charset(os.path.join(os.path.dirname(vpath), font)) if font else None
            found += [("Vocals", c, m, t) for c, m, t in check_vocals(vpath, cs)]
        except Exception as e:
            log(f"  [check] Vocals: couldn't check ({e})")
    if not found:
        log("  [check] ✓ DLC Builder validation: no issues.")
        return found
    log(f"  [check] ⚠ DLC Builder validation found {len(found)} issue(s) "
        "(CustomsForge requires these fixed before uploading):")
    for label, code, msg, t in found[:60]:
        log(f"  [check]   {label:<12} {fmt_time(t)}  {code}  {msg}")
    if len(found) > 60:
        log(f"  [check]   ...and {len(found) - 60} more")
    return found


if __name__ == "__main__":
    import sys
    for p in sys.argv[1:]:
        res = check_vocals(p) if "vocal" in os.path.basename(p).lower() else check_instrumental(p)
        print(f"{p}: {len(res)} issue(s)")
        for code, msg, t in res:
            print(f"  {fmt_time(t)}  {code}  {msg}")


# ── audio quality ────────────────────────────────────────────────────────────
def audio_bandwidth(path, ffmpeg, seconds=90.0):
    """Where the recording's high end stops (Hz), or None if it runs to the
    top. Lossy copies have a brick-wall cut: ~16 kHz for 128k MP3/AAC, ~20 kHz
    for YouTube's Opus; a CD-quality original keeps going to ~22 kHz.
    Looks for the sharpest drop (>= 25 dB within ~1 kHz) between 10 and 21 kHz."""
    import subprocess
    import numpy as np
    sr, n = 44100, 4096
    flags = 0x08000000 if os.name == "nt" else 0
    try:
        probe = os.path.join(os.path.dirname(ffmpeg), os.path.basename(ffmpeg).replace("ffmpeg", "ffprobe"))
        dur = float(subprocess.run([probe, "-v", "error", "-show_entries",
                                    "format=duration", "-of", "csv=p=0", path],
                                   capture_output=True, text=True, timeout=30,
                                   creationflags=flags).stdout.strip() or 0)
    except Exception:
        dur = 0.0
    start = max(0.0, dur / 2 - seconds / 2) if dur > seconds else 0.0
    r = subprocess.run([ffmpeg, "-v", "error", "-ss", f"{start:.1f}", "-t", f"{seconds:.1f}", "-i", path,
                        "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
                       capture_output=True, timeout=180, creationflags=flags)
    x = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    if len(x) < sr * 2:
        return None
    fr = x[: (len(x) // n) * n].reshape(-1, n)
    fr = fr[np.sqrt((fr ** 2).mean(axis=1)) > 1e-3]          # skip silence
    if not len(fr):
        return None
    spec = (np.abs(np.fft.rfft(fr * np.hanning(n), axis=1)) ** 2).mean(axis=0)
    db = 10 * np.log10(spec + 1e-20)
    f = np.fft.rfftfreq(n, 1.0 / sr)
    df = f[1]
    k = max(1, int(150 / df))
    sm = np.convolve(db, np.ones(2 * k + 1) / (2 * k + 1), mode="same")
    best, best_drop = None, 0.0
    w0, w1 = int(200 / df), int(1000 / df)
    for i in range(int(10000 / df), int(21000 / df)):
        below = sm[i - w1:i - w0].mean()
        above = sm[i + w0:i + w1].mean()
        drop = below - above
        if drop > best_drop:
            best, best_drop = f[i], drop
    return float(best) if best is not None and best_drop >= 25.0 else None


def audio_quality_note(path, ffmpeg):
    """One plain-language line about the source audio's quality."""
    try:
        bw = audio_bandwidth(path, ffmpeg)
    except Exception as ex:
        return f"  [audio] quality check skipped: {ex}"
    if bw is None:
        return "  [audio] ✓ Full-range audio - no lossy cut-off found."
    khz = bw / 1000.0
    if khz < 17.0:
        return (f"  [audio] ⚠ This audio stops at {khz:.1f} kHz - it's a low-bitrate copy (like a 128k MP3 or a "
                "re-upload). It works, but it sounds duller in game, and CustomsForge asks for official audio. "
                "A better source fixes it (the artist's own upload / 'Topic' channel, Bandcamp, a CD rip) - "
                "'upscaling' can't put back detail that isn't there.")
    if khz < 19.5:
        return (f"  [audio] Streaming-quality audio (detail up to {khz:.1f} kHz) - fine to play; CustomsForge "
                "uploads need official audio.")
    return f"  [audio] ✓ Good audio - detail up to {khz:.1f} kHz (high-quality stream or better)."


# ────────────────────────────────────────────────────────────────────────────
# Charter's rules (github.com/Lordszynencja/Charter - its Errors tab) that DLC
# Builder's check doesn't have. The staff charts pass all of these.
# ────────────────────────────────────────────────────────────────────────────
CHARTER_MESSAGES = {
    "NO_SECTIONS": "no sections",
    "NO_COUNT_PHRASE": "no COUNT phrase",
    "NO_END_PHRASE": "no END phrase",
    "SECTION_WITHOUT_PHRASE": "a section doesn't start on a phrase",
    "FHP_TOO_CLOSE": "two hand positions less than 5 ms apart",
    "FHP_TOP_FRET_TOO_HIGH": "hand position reaches past fret 24",
    "FHP_BELOW_CAPO": "hand position at or below the capo",
    "NOTE_WITHOUT_FHP": "note before the first hand position",
    "NOTE_IN_WRONG_FHP": "note outside the hand position's frets",
    "FIRST_FINGER_NOT_ON_FIRST_FHP_FRET": "chord's index finger isn't on the hand position's fret",
    "SLIDE_FROM_OPEN_STRING": "slide from an open string",
    "PITCHED_SLIDE_NOT_LINKED": "slide to a fret that isn't linked to the note it lands on",
    "HAMMER_ON_ON_FRET_ZERO": "hammer-on onto an open string",
    "TAP_ON_FRET_ZERO": "tap on an open string",
    "PULL_OFF_WITHOUT_NOTE_BEFORE": "pull-off with no note before it on that string",
    "PULL_OFF_ON_HIGHER_EQUAL_FRET": "pull-off to the same or a higher fret",
    "LINKED_NOTE_HAS_NO_LENGTH": "linked note with no length",
    "SOUND_PAST_LAST_PHRASE": "note after the last phrase",
    "SOUND_SPLIT_BY_PHRASE": "note still ringing when the next phrase starts",
    "CHORD_WITH_NOTE_TAILS": "chord of 3+ notes with tails but no technique on them",
    "TEMPLATE_FIRST_FINGER_NOT_LOWEST": "chord shape: index finger isn't on the lowest fret",
    "TEMPLATE_FINGER_ON_OPEN": "chord shape: a finger set on an open string",
    "TEMPLATE_FRETTED_NO_FINGER": "chord shape: a fretted string without a finger",
}

import collections, bisect
import xml.etree.ElementTree as ET
def _cF(e,k,d=0.0):
    v=e.get(k); return float(v) if v not in (None,'') else d
def _cI(e,k,d=0):
    v=e.get(k); return int(float(v)) if v not in (None,'') else d
def _charter_raw(path):
    r=ET.parse(path).getroot(); out=collections.Counter(); ex={}
    def add(code,t):
        out[code]+=1; ex.setdefault(code,[]).append(round(t,2))
    capo=_cI(r.find('capo'),'',0) if False else int(float((r.findtext('capo') or 0)))
    tmpl=[]
    for ct in r.find('chordTemplates') if r.find('chordTemplates') is not None else []:
        tmpl.append(([_cI(ct,'fret%d'%s,-1) for s in range(6)],[_cI(ct,'finger%d'%s,-1) for s in range(6)],ct.get('chordName','')))
    if r.find('phraseIterations') is None: return collections.Counter({'NOT_ARRANGEMENT':1}),{}
    phrases=sorted(_cF(p,'time') for p in r.find('phraseIterations'))
    ph_names=[p.get('name') for p in r.find('phrases')]
    it=[(_cF(p,'time'),ph_names[_cI(p,'phraseId')]) for p in r.find('phraseIterations')]
    secs=[(_cF(s,'startTime'),s.get('name')) for s in r.find('sections')]
    if not secs: add('NO_SECTIONS',0)
    if not any(n=='COUNT' for _,n in it): add('NO_COUNT_PHRASE',0)
    if not any(n=='END' for _,n in it): add('NO_END_PHRASE',0)
    pt=set(round(t,3) for t,_ in it)
    for t,n in secs:
        if round(t,3) not in pt: add('SECTION_WITHOUT_PHRASE',t)
    levels=r.find('levels')
    lv=max(levels,key=lambda l:len(l.find('notes'))+len(l.find('chords')))
    anchors=sorted((_cF(a,'time'),_cI(a,'fret'),_cI(a,'width',4)) for a in lv.find('anchors'))
    at=[a[0] for a in anchors]
    hs=sorted((_cF(h,'startTime'),_cF(h,'endTime'),_cI(h,'chordId')) for h in lv.find('handShapes'))
    for i in range(len(anchors)-1):
        if anchors[i+1][0]-anchors[i][0]<0.005: add('FHP_TOO_CLOSE',anchors[i][0])
    for t,f,w in anchors:
        if f+w-1>24: add('FHP_TOP_FRET_TOO_HIGH',t)
        if f<=capo and capo: add('FHP_BELOW_CAPO',t)
    # sounds: per-string note list
    snd=[]
    for n in lv.find('notes'):
        snd.append((_cF(n,'time'),'n',[n],None))
    for c in lv.find('chords'):
        cid=_cI(c,'chordId'); cn=list(c.findall('chordNote'))
        snd.append((_cF(c,'time'),'c',cn,cid))
    snd.sort(key=lambda x:x[0])
    _ons=[x[0] for x in snd]
    last={}   # string -> (fret, note el)
    for t,kind,notes,cid in snd:
        i=bisect.bisect_right(at,t+1e-4)-1
        fhp=anchors[i] if i>=0 else None
        if kind=='c':
            fr,fg,_=tmpl[cid]
            strs=[s for s in range(6) if fr[s]>=0]
            nn={_cI(n,'string'):n for n in notes}
            def fret(s): return fr[s]
        if fhp is None: add('NOTE_WITHOUT_FHP',t)
        else:
            lo,hi=fhp[1],fhp[1]+fhp[2]-1
            if kind=='n':
                f=_cI(notes[0],'fret')
                if f>capo and (f<lo or f>hi): add('NOTE_IN_WRONG_FHP',t)
            else:
                bad=False; ff=False
                for s in strs:
                    if fg[s]==1 and fr[s]!=lo: ff=True
                    if fr[s]>capo and (fr[s]<lo or fr[s]>hi): bad=True
                if ff: add('FIRST_FINGER_NOT_ON_FIRST_FHP_FRET',t)
                elif bad: add('NOTE_IN_WRONG_FHP',t)
        _open_chord = kind=='c' and any(fr[s]==0 for s in strs)
        items=[(_cI(n,'string'),_cI(n,'fret'),n) for n in notes] if kind=='n' or notes else [(s,fr[s],None) for s in strs]
        for s,f,n in items:
            if n is None: last[s]=(f,None); continue
            sus=_cF(n,'sustain'); st=_cI(n,'slideTo',-1); su=_cI(n,'slideUnpitchTo',-1); ln=_cI(n,'linkNext')
            if st>0:
                if f==0: add('SLIDE_FROM_OPEN_STRING',t)
                # a chord sliding around a ringing open string is written
                # unlinked in many official charts - not flagged
                if not ln and not _open_chord: add('PITCHED_SLIDE_NOT_LINKED',t)
            if _cI(n,'hammerOn') and f==0: add('HAMMER_ON_ON_FRET_ZERO',t)
            if _cI(n,'tap') and f==0: add('TAP_ON_FRET_ZERO',t)
            if _cI(n,'pullOff'):
                if s not in last: add('PULL_OFF_WITHOUT_NOTE_BEFORE',t)
                elif last[s][0]<=f: add('PULL_OFF_ON_HIGHER_EQUAL_FRET',t)
            if s in last and last[s][1] is not None and _cI(last[s][1],'linkNext') and sus<=0: add('LINKED_NOTE_HAS_NO_LENGTH',t)
            end=t+sus
            j=bisect.bisect_right(phrases,t+1e-4)
            if j>=len(phrases): add('SOUND_PAST_LAST_PHRASE',t)
            elif end>phrases[j]+0.002:
                # a last note left ringing into a part with nothing to play is fine
                _pe = phrases[j+1] if j+1<len(phrases) else 1e9
                if bisect.bisect_left(_ons,_pe-1e-3) > bisect.bisect_left(_ons,phrases[j]-1e-3):
                    add('SOUND_SPLIT_BY_PHRASE',t)
            last[s]=(f,n)
        if kind=='c' and len(notes)>2 and not _open_chord:
            for n in notes:
                if _cF(n,'sustain')>0 and not (_cI(n,'linkNext') or _cI(n,'tremolo') or _cI(n,'vibrato') or _cI(n,'slideTo',-1)>0 or _cI(n,'slideUnpitchTo',-1)>0 or n.find('bendValues') is not None):
                    add('CHORD_WITH_NOTE_TAILS',t); break
    used=set(c for _,k,_,c in snd if k=='c')
    for cid in used:
        fr,fg,nm=tmpl[cid]
        fretted=[fr[s] for s in range(6) if fr[s]>capo]
        lowest=min(fretted) if fretted else 0
        for s in range(6):
            if fr[s]<0: continue
            if fr[s]>lowest and fg[s]==1: add('TEMPLATE_FIRST_FINGER_NOT_LOWEST',cid); continue
            op=fr[s]<=capo; has=fg[s]>=0
            if op and has: add('TEMPLATE_FINGER_ON_OPEN',cid)
            if not op and not has: add('TEMPLATE_FRETTED_NO_FINGER',cid)
    return out,ex


def check_charter(path):
    """Charter's extra rules for one arrangement XML -> [(code, message, [times])]."""
    counts, ex = _charter_raw(path)
    return [(c, CHARTER_MESSAGES.get(c, c), ex.get(c, [])) for c in counts if c != "NOT_ARRANGEMENT"]


def charter_report(xmls, log=print):
    """Log Charter's extra rules for every arrangement of a build.
    xmls: the same list check_build takes. Returns [(label, code, message, times)]."""
    def _mmss(t):
        return "%d:%04.1f" % (int(t // 60), t % 60)
    found = []
    for item in xmls:
        path, label = item[0], item[1]
        try:
            for code, msg, times in check_charter(path):
                found.append((label, code, msg, times))
        except Exception as e:
            log(f"  [charter] {label}: couldn't check ({e})")
    if not found:
        log("  [charter] ✓ Charter's rules: no issues.")
        return found
    log(f"  [charter] ⚠ Charter (the chart editor) would flag {sum(len(f[3]) for f in found)} thing(s):")
    for label, code, msg, times in found:
        _tpl = code.startswith("TEMPLATE_")
        where = "" if _tpl else " at " + ", ".join(_mmss(t) for t in times[:4]) + (" ..." if len(times) > 4 else "")
        log(f"  [charter]   {label:<12} {len(times)}x {msg}{where}")
    return found
