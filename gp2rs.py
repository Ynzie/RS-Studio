#!/usr/bin/env python3
"""
gp2rs.py — Guitar Pro 7/8 (.gp) -> Rocksmith 2014 arrangement XML

Converts one track of a .gp file straight into a Rocksmith 2014 lead/rhythm
arrangement XML that DLC Builder (or the old Custom Song Toolkit) accepts.
Skips Editor on Fire entirely for charts whose GP tempo map matches the audio.

Supported: notes, chords (+templates/handshapes), sustains, ties, hammer-ons /
pull-offs, bends (multi-point), shift & legato slides, slide-outs (unpitched),
palm mutes, dead notes, accents, vibrato, tremolo, harmonics, sections ->
RS sections/phrases, tempo & time-signature map -> ebeats, anchors.

Bonus: --lrc file.lrc generates a Rocksmith vocals XML from a synced lyric file.

Usage:
  python3 gp2rs.py song.gp --list                       # show tracks
  python3 gp2rs.py song.gp --track 1 -o lead.xml        # convert track 1
  python3 gp2rs.py song.gp --track 1 --arr Rhythm --leadin 10 \
      --title ".CoDa." --artist "Dead Poet Society" --album "" --year 2021
  python3 gp2rs.py --lrc lyrics.lrc -o vocals.xml       # vocals only
"""
import argparse, bisect, math, re, zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from fractions import Fraction

STD_TUNING = [40, 45, 50, 55, 59, 64]  # EADGBE low->high (6 string)
STD_BASS = [28, 33, 38, 43]            # EADG bass

# The only characters Rocksmith's built-in lyrics font has (DLC Builder's
# VocalsChecker.LyricsCharset). Anything else renders blank in-game unless the
# CDLC ships a custom font, and DLC Builder reports it as issue V01.
LYRICS_CHARSET = (' !"#$%&\'()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[\\]^_'
                  'abcdefghijklmnopqrstuvwxyz{|}~¡¢¥¦§¨ª«°²³´•¸¹º»¼½¾¿ÀÁÂÄÅÆÇÈÉÊË'
                  'ÌÎÏÑÒÓÔÖØÙÚÛÜÞßàáâäåæçèéêëìíîïñòóôöøùúûüŒœŠšž„…€™␀★➨')

# Typographic punctuation that lyric sites love but the font lacks -> plain
# equivalents ("don’t" would otherwise show as "don t" in game).
_LYRIC_PUNCT = str.maketrans({
    "\u2019": "'", "\u2018": "'", "\u201a": "'", "\u2032": "'", "`": "'",
    "\u201c": '"', "\u201d": '"', "\u2033": '"',
    "\u2013": "-", "\u2014": "-", "\u2015": "-", "\u2212": "-", "\u2010": "-", "\u2011": "-",
    "\u00a0": " ", "\u2009": " ", "\u200a": " ", "\u202f": " ",
    "\u200b": None, "\u200c": None, "\u200d": None, "\ufeff": None,
    "\u2669": None, "\u266a": None, "\u266b": None, "\u266c": None, "\u266d": None,
    "\u266e": None, "\u266f": None, "\U0001F3B5": None, "\U0001F3B6": None,
})


def normalize_lyric(s):
    """Swap curly quotes / dashes / odd spaces for characters the lyric font has."""
    return (s or "").translate(_LYRIC_PUNCT)


def rs_tuning_offsets(tun, is_bass=False, erb=False):
    """Rocksmith per-string tuning offsets (always six values).

    * guitar: semitones from E standard; bass: from E standard bass.
    * Bass paths fill strings 5-6 with the 4th string's offset - DLC Builder
      needs all six set or tunings like Eb Drop Db show as "Custom Tuning"
      (Rocksmith Bass Guide).
    * erb: a 5/6-string bass charted on a guitar path (Bonus Rhythm) and
      played at A220 - offsets are from guitar standard an octave down, and a
      missing 6th string copies the 5th (B standard -> -5,-5,-5,-5,-4,-4)."""
    if erb:
        ref = [p - 12 for p in STD_TUNING]
    else:
        ref = STD_BASS if is_bass else STD_TUNING
    offs = [tun[i] - ref[i] for i in range(min(len(ref), len(tun)))] or [0]
    while len(offs) < 6:
        offs.append(offs[-1] if (is_bass or erb) else 0)
    return offs[:6]


def count_in_layout(gp, offset, bpm_scale=1.0, lead=10.0, min_measures=2):
    """Where to put bar 1 so the chart meets the CustomsForge standard: the first
    beat on the 10 s mark and at least `min_measures` empty count-in measures
    before bar 1.

    `offset` is where bar 1 falls in the ORIGINAL audio (the Sync page's track
    offset). Returns (pad, bar1, measures): pad = seconds of silence to put in
    front of the audio, bar1 = bar 1's time in the padded audio, measures = how
    many count-in measures fill the gap between `lead` and bar1."""
    bt, _ = gp.bar_times(0.0, bpm_scale=bpm_scale)
    if bt:
        mlen = bt[0][1] * 60.0 / bt[0][2]
    else:
        mlen = 2.0
    mlen = max(0.25, mlen)
    k = max(int(min_measures), int(math.ceil((offset - 1e-6) / mlen)) if offset > 0 else int(min_measures))
    pad = lead + k * mlen - offset
    return pad, lead + k * mlen, k

# Note names for the root pitch of the low string (used by tuning_name()).
_PITCH_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]


# Named 6-string alternate-tuning *shapes*, as semitone offsets from standard
# EADGBE (low to high). These are well-established, conventionally-fixed
# voicings (unlike e.g. "Open A" where different charts disagree on the exact
# strings), so they're safe to label confidently. Each shape can still sit at
# any overall transposition (e.g. "Open D" up a step is still recognizably
# the Open D *shape*, just like "Drop D" up a step becomes "Drop E") — we
# detect the shape, then name the root off the lowest string actually heard.
_NAMED_SHAPES = [
    # (offsets relative to EADGBE, semitones from the LOW STRING up to the
    # tuning's actual named root, name template; {root} = that root's name).
    # The named root isn't always the low string — e.g. Open G's low string
    # rings D (a 4th below the G major chord's root) by slide-guitar
    # convention, so it needs its own offset rather than reusing the low
    # string's pitch directly like Standard/Drop tunings do.
    ([-2, 0, 0, 0, 0, -2], 0, "Double Drop {root}"),
    # Open D shape (D A D F# A D), root = low string. Transposed +2 this is
    # also Open E (E B E G# B E) — one entry covers both via the
    # transposition search below; no separate "Open E" pattern needed.
    ([-2, 0, 0, -1, -2, -2], 0, "Open {root}"),
    # Open G shape (D G D G B D): low string is D, root is G, a 4th above.
    ([-2, -2, 0, 0, 0, -2], 5, "Open {root}"),
    ([-2, 0, 0, 0, -2, -2], 0, "DADGAD"),
]


def tuning_name(tuning, is_bass=False):
    """Map an absolute MIDI tuning list to a human-readable tuning name for
    upload purposes (e.g. 'E Standard', 'Eb Standard', 'Drop D', 'Drop C#',
    'Double Drop D', 'Open D', 'Open G', 'Open E', 'DADGAD').
    Falls back to 'Custom' when it doesn't match a known shape.

    `tuning` is the per-string MIDI list, low string first (as GP/RS store it).
    Note: only exact 6-string sets are checked against the alternate-tuning
    shapes below (7/8-string extended-range guitars fall back to Custom for
    those, same as before — they're still correctly detected as Standard/Drop
    if every string except the low one(s) matches).
    """
    if not tuning:
        return "Custom"
    ref = STD_BASS if is_bass else STD_TUNING
    n = min(len(ref), len(tuning))
    if n < (4 if is_bass else 6):
        return "Custom"
    offs = [tuning[i] - ref[i] for i in range(n)]

    # All strings shifted by the same amount -> "<root> Standard".
    if len(set(offs)) == 1:
        semis = offs[0]
        if semis == 0:
            return "E Standard"
        root_midi = (STD_BASS[0] if is_bass else STD_TUNING[0]) + semis
        root = _PITCH_NAMES[root_midi % 12]
        return f"{root} Standard"

    # Drop tunings: low string is 2 semitones below the rest, which are uniform.
    upper = offs[1:]
    if len(set(upper)) == 1 and offs[0] == upper[0] - 2:
        low_midi = (STD_BASS[0] if is_bass else STD_TUNING[0]) + offs[0]
        root = _PITCH_NAMES[low_midi % 12]
        return f"Drop {root}"

    # Named alternate-tuning shapes (guitar only — these are 6-string voicings).
    if not is_bass and n == 6 and len(tuning) == 6:
        for i in range(-3, 4):  # allow the whole shape to sit anywhere nearby
            shifted = [o - i for o in offs]
            for shape, root_offset, template in _NAMED_SHAPES:
                if shifted == shape:
                    root_midi = STD_TUNING[0] + offs[0] + root_offset
                    root = _PITCH_NAMES[root_midi % 12]
                    return template.format(root=root)

    return "Custom"

NOTE_VALUES = {"Whole": 4, "Half": 2, "Quarter": 1, "Eighth": Fraction(1, 2),
               "16th": Fraction(1, 4), "32nd": Fraction(1, 8), "64th": Fraction(1, 16),
               "128th": Fraction(1, 32)}

RS_SECTION_MAP = [  # (regex, rs name)
    (r"pre.?chorus", "prechorus"), (r"post.?chorus", "postchorus"),
    (r"chorus", "chorus"), (r"pre.?verse", "preverse"), (r"verse", "verse"),
    (r"intro", "intro"), (r"outro", "outro"), (r"bridge", "bridge"),
    (r"break", "breakdown"), (r"solo", "solo"), (r"interlude", "interlude"),
    (r"riff", "riff"), (r"hook", "hook"), (r"build", "buildup"),
    (r"tag", "tag"), (r"vamp", "vamp"), (r"melody", "melody"),
]


def f3(x):
    return f"{x:.3f}"


# ---------------------------------------------------------------- gp parsing
class Prop:
    """Flatten a gpif <Properties> block into a dict."""
    def __init__(self, el):
        self.d = {}
        if el is None:
            return
        for p in el.findall("Property"):
            name = p.get("name")
            child = list(p)
            if not child:
                self.d[name] = True
            else:
                c = child[0]
                self.d[name] = True if c.tag == "Enable" else (c.text or "").strip()

    def get(self, k, default=None):
        return self.d.get(k, default)

    def __contains__(self, k):
        return k in self.d


# Guitar Pro's gpif format stores explicit left-hand fingering (when the tab
# author set it) as a "LeftFingering" property with text matching PyGuitarPro's
# Fingering enum names. Map to Rocksmith chordTemplate finger numbers: 1-4 are
# unambiguous (index/middle/ring/pinky); thumb's exact numeric encoding isn't
# independently confirmed from a real Rocksmith chordTemplate sample, so 0 is
# a best-effort choice — chord_fingers() logs the first time it's used so it's
# easy to spot and verify in-game if it looks wrong.
_GP_FINGER_MAP = {"Open": -1, "NoFinger": -1, "Thumb": 0,
                   "Index": 1, "Middle": 2, "Annular": 3, "Little": 4}


class GPNote:
    __slots__ = ("string", "fret", "props", "tie_dest", "tie_orig", "accent", "finger")

    def __init__(self, el):
        self.props = Prop(el.find("Properties"))
        self.string = int(float(self.props.get("String", 0) or 0))
        self.fret = int(float(self.props.get("Fret", 0) or 0))
        tie = el.find("Tie")
        self.tie_dest = tie is not None and tie.get("destination") == "true"
        self.tie_orig = tie is not None and tie.get("origin") == "true"
        acc = el.findtext("Accent")
        self.accent = bool(acc and int(acc) & 0x08 or el.find("Accent") is not None)
        self.finger = _GP_FINGER_MAP.get(self.props.get("LeftFingering"))
        # Guitar Pro 7/8 keep a note's vibrato in its own <Vibrato> element
        # (not in the properties), so it used to be lost from .gp files.
        if "Vibrato" not in self.props and el.find("Vibrato") is not None:
            self.props.d["Vibrato"] = (el.findtext("Vibrato") or "Slight").strip()


class GPBeat:
    __slots__ = ("start", "dur", "notes", "props", "tremolo")

    def __init__(self, start, dur, notes, beat_el):
        self.start, self.dur, self.notes = start, dur, notes
        self.props = Prop(beat_el.find("Properties"))
        self.tremolo = beat_el.find("Tremolo") is not None


class GPSong:
    def __init__(self, path):
        with zipfile.ZipFile(path) as z:
            self.root = ET.fromstring(z.read("Content/score.gpif"))
        sc = self.root.find("Score")
        self.title = (sc.findtext("Title") or "").strip()
        self.artist = (sc.findtext("Artist") or "").strip()
        self.album = (sc.findtext("Album") or "").strip()
        self.tracks = list(self.root.find("Tracks"))
        self.masterbars = list(self.root.find("MasterBars"))
        self.bars = {b.get("id"): b for b in self.root.find("Bars")}
        self.voices = {v.get("id"): v for v in self.root.find("Voices")}
        self.beats = {b.get("id"): b for b in self.root.find("Beats")}
        self.notes = {n.get("id"): n for n in self.root.find("Notes")}
        self.rhythms = {r.get("id"): r for r in self.root.find("Rhythms")}
        # tempo automations: bar index -> (bpm, position-in-bar 0..1)
        self.tempos = []
        mt = self.root.find("MasterTrack")
        if mt is not None:
            for a in mt.iter("Automation"):
                if (a.findtext("Type") or "").strip() == "Tempo":
                    val = (a.findtext("Value") or "120 2").split()
                    bpm = float(val[0])
                    unit = int(val[1]) if len(val) > 1 else 2
                    # unit: 1=eighth 2=quarter 3=quarter-dot 4=half 5=half-dot
                    mult = {1: 0.5, 2: 1, 3: 1.5, 4: 2, 5: 3}.get(unit, 1)
                    self.tempos.append((int(a.findtext("Bar") or 0),
                                        float(a.findtext("Position") or 0),
                                        bpm * mult))
        if not self.tempos:
            self.tempos = [(0, 0.0, 120.0)]
        self.tempos.sort()

    def track_names(self):
        return [" ".join((t.findtext("Name") or "?").split()) for t in self.tracks]

    # Semitones added to every string's tuning (frets unchanged). Set when the
    # recording is a half step (or more) away from how the tab is written -
    # e.g. a song played in Eb standard but tabbed in E standard.
    tuning_shift = 0

    def raw_tuning(self, ti):
        """The tuning exactly as written in the file."""
        tr = self.tracks[ti]
        for p in tr.iter("Property"):
            if p.get("name") == "Tuning":
                return [int(x) for x in p.findtext("Pitches").split()]
        return list(STD_TUNING)

    def tuning(self, ti):
        """The tuning the chart uses: as written, plus any tuning_shift."""
        return [p + self.tuning_shift for p in self.raw_tuning(ti)]

    def capo(self, ti):
        for p in self.tracks[ti].iter("Property"):
            if p.get("name") == "CapoFret":
                return int(p.findtext("Fret") or 0)
        return 0

    def gp_sound(self, ti):
        """(MIDI program or None, the Guitar Pro sound's name) the tab asks for."""
        tr = self.tracks[ti]
        prog = None
        for el in tr.iter("Program"):
            try:
                prog = int((el.text or "").strip())
                break
            except ValueError:
                pass
        names = []
        for snd in tr.iter("Sound"):
            for tag in ("Name", "Label"):
                v = snd.findtext(tag)
                if v and v not in names:
                    names.append(v)
        return prog, " ".join(names)

    def track_kind(self, ti):
        """'bass', 'guitar', or None (drums/other)."""
        tr = self.tracks[ti]
        name = " ".join((tr.findtext("Name") or "").lower().split())
        short = " ".join((tr.findtext("ShortName") or "").lower().split())
        combined = name + " " + short

        _itype = (tr.findtext("InstrumentSet/Type") or "").lower()
        if "drum" in _itype or "perc" in _itype:
            return None
        # MIDI channel 9 (0-indexed) = percussion channel — always drums
        for mc in tr.iter("MidiConnection"):
            if (mc.findtext("Channel") or mc.get("channel") or "") in ("9", "10"):
                return None

        # Check GP instrument/sound name if present
        for sound_el in tr.iter("Sound"):
            sound_name = (sound_el.get("name") or sound_el.text or "").lower()
            if any(k in sound_name for k in ("drum", "perc", "sax", "trumpet",
                                              "trombone", "violin", "flute", "piano")):
                return None

        tun = self.raw_tuning(ti)
        if all(t == 0 for t in tun):
            return None

        # Non-guitar/bass instruments — exclude before falling through to "guitar"
        _non_guitar = ("drum", "perc", "kick", "snare", "hat", "cymbal",
                       "vocal", "voc", "voice", "choir", "lead vox",
                       "sax", "saxophone", "tenor", "alto", "soprano", "baritone",
                       "trumpet", "trombone", "horn", "brass", "wind",
                       "flute", "clarinet", "oboe", "violin", "viola",
                       "cello", "fiddle", "piano", "keys", "keyboard",
                       "organ", "synth", "strings", "orchestra",
                       "banjo", "mandolin", "ukulele", "uke")
        if any(k in combined for k in _non_guitar):
            return None
        if "bass" in name or len(tun) <= 5 and max(tun) < 50:
            return "bass"
        return "guitar"

    def effective_tuning(self, ti, max_strings=None):
        """Reduce 7/8-string guitars to their top 6 strings. With max_strings=4
        a 5/6-string bass keeps its top four (a normal Bass path can't show a
        5th string - the game draws lasers instead); notes on the dropped low
        strings are re-fretted by convert_track()."""
        tun = self.tuning(ti)
        limit = max_strings or (6 if self.track_kind(ti) == "guitar" else None)
        if limit and len(tun) > limit:
            return tun[len(tun) - limit:], len(tun) - limit  # (tuning, dropped low strings)
        return tun, 0

    def time_sig(self, mb):
        n, d = (mb.findtext("Time") or "4/4").split("/")
        return int(n), int(d)

    def rhythm_quarters(self, rid):
        r = self.rhythms[rid]
        nv = r.find("NoteValue").text.strip()
        dur = Fraction(NOTE_VALUES[nv])
        dot = r.find("AugmentationDot")
        if dot is not None:
            c = int(dot.get("count", 1))
            dur = dur * (2 - Fraction(1, 2 ** c))
        tup = r.find("PrimaryTuplet")
        if tup is not None:
            dur = dur * Fraction(int(tup.get("den")), int(tup.get("num")))
        return dur

    def bar_times(self, leadin, bpm_scale=1.0):
        """Return (start_seconds, quarters_per_bar, bpm) for each masterbar.

        bpm_scale > 1.0 speeds up the note chart so it fits a shorter audio file.
        e.g. bpm_scale = gp_duration / audio_duration compresses notes to match audio.
        """
        out, t = [], leadin
        bpm_idx = 0
        cur_bpm = self.tempos[0][2] * bpm_scale
        for i, mb in enumerate(self.masterbars):
            # tempo changes that land at the start of this bar
            while bpm_idx < len(self.tempos) and self.tempos[bpm_idx][0] <= i:
                cur_bpm = self.tempos[bpm_idx][2] * bpm_scale
                bpm_idx += 1
            n, d = self.time_sig(mb)
            quarters = n * 4 / d
            out.append((t, quarters, cur_bpm))
            t += quarters * 60.0 / cur_bpm
        return out, t  # t = song body end

    def track_beats(self, ti, leadin, bpm_scale=1.0):
        """Yield GPBeat list (merged voices, time-ordered) for a track."""
        bar_times, _ = self.bar_times(leadin, bpm_scale=bpm_scale)
        all_beats = []
        for i, mb in enumerate(self.masterbars):
            bar_id = mb.findtext("Bars").split()[ti]
            bar = self.bars[bar_id]
            t0, quarters, bpm = bar_times[i]
            spq = 60.0 / bpm
            for vid in (bar.findtext("Voices") or "").split():
                if vid == "-1":
                    continue
                pos = Fraction(0)
                for bid in (self.voices[vid].findtext("Beats") or "").split():
                    bel = self.beats[bid]
                    dq = self.rhythm_quarters(bel.find("Rhythm").get("ref"))
                    start = t0 + float(pos) * spq
                    dur = float(dq) * spq
                    nids = (bel.findtext("Notes") or "").split()
                    notes = [GPNote(self.notes[n]) for n in nids]
                    if notes:
                        all_beats.append(GPBeat(start, dur, notes, bel))
                    pos += dq
        all_beats.sort(key=lambda b: b.start)
        return all_beats, bar_times


# ------------------------------------------------------------ rs conversion
class RSNote:
    def __init__(self, t, dur, gpn, beat):
        self.time, self.dur = t, dur
        # length of the note the bend is written on; tied notes merged in
        # later lengthen self.dur, but the bend shape belongs to this part
        self.bend_dur = dur
        self.string, self.fret = gpn.string, gpn.fret
        self.finger = gpn.finger  # explicit GP fingering, if the tab author set it
        p = gpn.props
        self.palm = "PalmMuted" in p
        self.mute = "Muted" in p
        self.accent = gpn.accent
        self.vibrato = "Vibrato" in p
        self.tremolo = beat.tremolo
        self.harmonic = p.get("HarmonicType") == "Natural"
        # artificial / semi / tapped harmonics are charted as pinch harmonics
        # in the official songs (Rocksmith only has natural and pinch)
        self.pinch = p.get("HarmonicType") in ("Pinch", "Artificial", "Semi", "Tap")
        # taps (right hand "Tapped" and left hand "LeftHandTapped") and bass
        # slap / pop (beat-wide in Guitar Pro)
        self.tap = "Tapped" in p or "LeftHandTapped" in p
        self.tap_rh = "Tapped" in p   # picking-hand tap: the fret hand stays put
        _bp = getattr(beat, "props", None)
        self.slap = bool(_bp is not None and "Slapped" in _bp)
        self.pop = bool(_bp is not None and "Popped" in _bp)
        self.hopo_dest = "HopoDestination" in p
        self.tie_dest, self.tie_orig = gpn.tie_dest, gpn.tie_orig
        self.hammer = self.pull = False
        self.slide_to = self.uslide_to = -1
        self.link_next = False
        slide = int(p.get("Slide", 0)) if "Slide" in p else 0
        self.slide_flags = slide
        self.bend_pts = []  # (frac_of_dur 0..1, semitones)
        if "Bended" in p:
            def g(k):
                return float(p.get(k, 0) or 0)
            # gpif units: offsets 0..100 of the note, values 100 = full tone
            pts = [(g("BendOriginOffset") / 100, g("BendOriginValue") / 50)]
            # Middle points are optional (gp_convert / older files omit them);
            # treating a missing middle as (0, 0) turned a pre-bend-release into
            # an instant drop to 0 at the start of the note.
            if "BendMiddleValue" in p:
                pts.append((g("BendMiddleOffset1") / 100, g("BendMiddleValue") / 50))
                pts.append((g("BendMiddleOffset2") / 100, g("BendMiddleValue") / 50))
            pts.append((g("BendDestinationOffset") / 100 if "BendDestinationOffset" in p else 1.0,
                        g("BendDestinationValue") / 50))
            pts.sort(key=lambda ov: ov[0])
            seen, out = None, []
            for off, val in pts:
                val = round(val * 2) / 2  # snap to half-semitone
                if (off, val) != seen:
                    out.append((off, val))
                    seen = (off, val)
            # Drop leading zero points (RS ramps up from the note start), but keep
            # a zero that follows a raised point: that's a release, and without it
            # Rocksmith holds the bend for the rest of the sustain.
            first = next((i for i, (_, v) in enumerate(out) if v > 0), None)
            self.bend_pts = [] if first is None else out[first:]
        self.max_bend = max((v for _, v in self.bend_pts), default=0)


def convert_track(gp, ti, leadin, sustain_min=None, bpm_scale=1.0, max_strings=None):
    beats, bar_times = gp.track_beats(ti, leadin, bpm_scale=bpm_scale)
    tun = gp.tuning(ti)
    eff, dropped = gp.effective_tuning(ti, max_strings)
    notes = []
    for b in beats:
        for gpn in b.notes:
            n = RSNote(b.start, b.dur, gpn, b)
            if dropped:
                if n.string < dropped:
                    # note lives on a dropped low string: refret onto new lowest
                    midi = tun[n.string] + n.fret
                    f = midi - eff[0]
                    while f < 0:
                        f += 12
                    if f > 22:
                        continue  # unreachable; drop
                    n.string, n.fret = 0, f
                else:
                    n.string -= dropped
            notes.append(n)
    # merge tied notes into their origin
    by_string = {}
    keep = []
    for n in sorted(notes, key=lambda n: n.time):
        if n.tie_dest:
            prev = by_string.get(n.string)
            if (prev is not None and prev.fret == n.fret and not prev.bend_pts
                    and ((n.vibrato and not prev.vibrato) or n.bend_pts)):
                # vibrato that starts part-way through a held note: the held
                # part links (not re-picked) into a note carrying the vibrato -
                # merging the tie used to drop it, or put it on the whole note
                prev.dur = n.time - prev.time
                prev.link_next = True
                n.tie_dest = False
                by_string[n.string] = n
                keep.append(n)
                continue
            if prev is not None:
                prev.dur = (n.time + n.dur) - prev.time
            continue
        by_string[n.string] = n
        keep.append(n)
    notes = keep
    # hammer-on / pull-off resolution + pitched slide destinations
    prev_on_string = {}
    for n in notes:
        p = prev_on_string.get(n.string)
        if n.hopo_dest and p is not None:
            if n.fret > p.fret:
                n.hammer = True
            elif n.fret < p.fret:
                n.pull = True
        prev_on_string[n.string] = n
    nxt_on_string = {}
    for n in reversed(notes):
        if n.slide_flags & 0b11:  # shift or legato slide -> next note same string
            nx = nxt_on_string.get(n.string)
            if nx is not None and nx.fret != n.fret and nx.fret > 0:
                n.slide_to = nx.fret
                # legato slide (2): the next note isn't picked again; shift
                # slide (1): it is
                n.link_next = bool(n.slide_flags & 0b10)
            else:
                n.uslide_to = max(1, n.fret + (4 if n.slide_flags & 0b1000 else -4))
        if n.slide_flags & 0b0100:  # slide out down
            n.uslide_to = max(1, n.fret - 4)
        elif n.slide_flags & 0b1000:  # slide out up
            n.uslide_to = min(24, n.fret + 4)
        nxt_on_string[n.string] = n
    # CF charting standard: each sustain must leave at least a 1/32-note gap before
    # the next note on the SAME string, so sustains never visually run into the
    # following note. Trim (never extend) to honour that gap.
    def _bpm_at(t):
        bpm = 120.0
        for bt in bar_times:
            if bt[0] <= t:
                bpm = bt[2] or bpm
            else:
                break
        return bpm or 120.0

    def _bar_dur_at(t):
        """Length of a full measure (in seconds) at time t, e.g. 4 beats at the
        prevailing BPM/time-signature for a 4/4 bar — used as the sustain-trim
        threshold so it's correct at any tempo, not a single flat cutoff."""
        quarters, bpm = 4.0, 120.0
        for bt in bar_times:
            if bt[0] <= t:
                quarters, bpm = bt[1] or quarters, bt[2] or bpm
            else:
                break
        return (quarters * 60.0 / bpm) if bpm else 2.0

    # sustains: a note's sustain is only worth SHOWING if it lasts at least one
    # full bar (the CDLC community standard — shorter sustains just clutter
    # the highway) — UNLESS the note has a technique that needs a visible
    # sustain regardless of length (bend, slide, tremolo, vibrato).
    # `sustain_min`, if explicitly passed, overrides the bar-relative
    # threshold with a flat one (kept for callers/tests that want that).
    for n in notes:
        need = n.bend_pts or n.slide_to > 0 or n.uslide_to > 0 or n.tremolo or n.vibrato
        thresh = sustain_min if sustain_min is not None else _bar_dur_at(n.time)
        n.sustain = n.dur if (n.dur >= thresh or need) else 0.0
    # Notes struck together and held together are shown held together: a
    # bent note in a double-stop got its sustain (a bend needs one) while the
    # note held right next to it showed as a short stab.
    from collections import defaultdict as _dd0
    _grp = _dd0(list)
    for n in notes:
        _grp[round(n.time, 4)].append(n)
    for _g in _grp.values():
        if len(_g) < 2:
            continue
        _held = [n for n in _g if n.sustain > 0]
        if not _held:
            continue
        _ref = max(n.dur for n in _held)
        for n in _g:
            if n.sustain <= 0 and n.dur >= 0.6 * _ref:
                n.sustain = n.dur

    by_string = {}
    for n in notes:
        by_string.setdefault(n.string, []).append(n)
    for ns in by_string.values():
        ns.sort(key=lambda x: x.time)
        for i in range(len(ns)):
            cur = ns[i]
            nxt = ns[i + 1] if i + 1 < len(ns) else None
            if cur.link_next:
                # linkNext needs a real, adjacent next note on this string to
                # link into; otherwise DLC Builder flags it. Connect the sustain
                # to it (no 1/32 gap) and align the slide target to its fret.
                if nxt is None or (nxt.time - (cur.time + cur.dur)) > 2.0:
                    cur.link_next = False
                    if cur.slide_to > 0:
                        cur.uslide_to = cur.slide_to
                        cur.slide_to = -1
                    continue
                cur.sustain = max(cur.sustain, round(nxt.time - cur.time, 3))
                if cur.slide_to > 0 and nxt.fret > 0:
                    cur.slide_to = nxt.fret
                nxt.link_src = cur
                continue
            # normal notes: keep at least a 1/32-note gap before the next note
            if cur.sustain > 0 and nxt is not None:
                gap = (60.0 / _bpm_at(cur.time)) / 8.0
                max_end = nxt.time - gap
                if cur.time + cur.sustain > max_end:
                    cur.sustain = max(0.0, max_end - cur.time)
    # A link can't land in a chord (DLC Builder I03). The official charts
    # write a chord slide's arrival as single notes (group_chords keeps them
    # apart when every note of the arrival is linked); when only some notes
    # of a chord are linked into, unlink them and keep a plain slide.
    from collections import defaultdict as _dd
    _at = _dd(list)
    for n in notes:
        _at[round(n.time, 4)].append(n)
    for _g in _at.values():
        if len(_g) < 2:
            continue
        _dest = [n for n in _g if getattr(n, "link_src", None) is not None]
        if not _dest or len(_dest) == len(_g):
            continue
        for n in _dest:
            src = n.link_src
            src.link_next = False
            n.link_src = None
            gap = (60.0 / _bpm_at(src.time)) / 8.0
            src.sustain = max(0.02, min(src.sustain, n.time - src.time - gap))
    # Slides, vibrato and tremolo need a visible sustain (DLC Builder I40),
    # even on a very short note right before the next one.
    for ns in by_string.values():
        for i, cur in enumerate(ns):
            if cur.sustain >= 0.02 or cur.link_next:
                continue
            if cur.slide_to > 0 or cur.uslide_to > 0 or cur.vibrato or cur.tremolo or cur.bend_pts:
                nxt = ns[i + 1] if i + 1 < len(ns) else None
                room = (nxt.time - cur.time) if nxt is not None else cur.dur
                cur.sustain = round(max(0.02, min(cur.dur, room) * 0.5), 3)
    return notes, beats, bar_times


def group_chords(notes):
    """Group simultaneous notes into chords; returns (singles, chords, templates,
    finger_hints). finger_hints is a list parallel to templates: a 6-tuple of
    explicit GP-authored fingers (-1/None where the tab didn't specify one),
    used to override the chord_fingers() heuristic when available."""
    from collections import defaultdict
    by_time = defaultdict(list)
    for n in notes:
        by_time[round(n.time, 4)].append(n)
    singles, chords, templates, finger_hints, tindex = [], [], [], [], {}
    for t in sorted(by_time):
        grp = sorted(by_time[t], key=lambda n: n.string)
        if len(grp) == 1 or all(getattr(n, "link_src", None) is not None for n in grp):
            # a lone note - or the arrival of a chord slide, which the
            # official charts write as single linked notes, not a chord
            singles.extend(grp)
            continue
        frets = [-1] * 6
        hints = [None] * 6
        for n in grp:
            frets[n.string] = n.fret
            hints[n.string] = n.finger
        key = tuple(frets)
        if key not in tindex:
            tindex[key] = len(templates)
            templates.append(key)
            finger_hints.append(hints)
        else:
            # Same shape seen again — fill in any hint the first occurrence
            # was missing (a tab author may only finger some instances).
            existing = finger_hints[tindex[key]]
            for i in range(6):
                if existing[i] is None and hints[i] is not None:
                    existing[i] = hints[i]
        chords.append((grp[0].time, tindex[key], grp))
    return singles, chords, templates, finger_hints


try:
    import chord_fingerings as _CHORD_TABLE     # learned from official charts
except Exception:  # pragma: no cover - the heuristic below still works
    _CHORD_TABLE = None


def _shape_key(frets):
    base = min(f for f in frets if f > 0)
    return ",".join("x" if f < 0 else "o" if f == 0 else str(f - base) for f in frets), base


def chord_fingers(frets, hints=None, log=None, anchor=None):
    """Fingering for chord templates.

    1. Chord shapes Rocksmith's own charts use are looked up in a table
       learned from them (chord_fingerings.py) - keyed by the shape and by
       where it sits relative to the fret-hand position (`anchor`), since the
       same shape is fingered differently when the index finger is lower.
    2. Anything else falls back to the rule below: a real barre (finger 1
       across the base fret) only when there are NO open strings - otherwise
       DLC Builder flags "barre over open strings" - and otherwise every
       fretted note gets its own finger, low fret -> high.
    3. `hints` - fingers the GP tab author set per string (-1/None where
       unset) - always win on the strings they cover."""
    fingers = [-1] * 6
    pos = [(s, f) for s, f in enumerate(frets) if f > 0]
    if not pos:
        return fingers
    looked = None
    if _CHORD_TABLE is not None and len(pos) >= 2:
        key, base = _shape_key(frets)
        b = min(3, max(0, base - anchor)) if anchor else 0
        v = (_CHORD_TABLE.BY_POSITION.get(f"{key}|{b}") or _CHORD_TABLE.BY_SHAPE.get(key))
        if v and len(v) == 6:
            cand = [-1 if ch == "-" else int(ch) for ch in v]
            if all((cand[s] >= 0) == (frets[s] > 0) for s in range(6)):
                looked = cand
    if looked:
        fingers = looked
    else:
        has_open = any(f == 0 for f in frets)
        base = min(f for _s, f in pos)
        same_base = sum(1 for _s, f in pos if f == base)
        if same_base > 1 and not has_open:
            # genuine barre across the base fret; the other notes get the next
            # fingers in order (E-shape: 1 3 4 2 1 1, not two notes on finger 3)
            nxt = 2
            for s, f in sorted(pos, key=lambda sf: (sf[1], sf[0])):
                if f == base:
                    fingers[s] = 1
                else:
                    fingers[s] = min(4, max(nxt, f - base + 1))
                    nxt = fingers[s] + 1
        else:
            # distinct fingers, low fret -> high; bump on collision so no finger repeats
            used = set()
            for s, f in sorted(pos, key=lambda sf: (sf[1], sf[0])):
                fng = max(1, min(4, f - base + 1))
                while fng in used and fng < 4:
                    fng += 1
                used.add(fng)
                fingers[s] = fng

    # Overlay any explicit fingering the GP tab author actually set — only on
    # strings that are really fretted here, never guessed at.
    if hints:
        for s, f in pos:
            h = hints[s] if s < len(hints) else None
            if h is not None and h >= 0:
                fingers[s] = h
                if h == 0 and log:
                    log("  [chord] Using GP-authored thumb fingering on a chord "
                        "— RS Studio's best guess is finger value 0 for thumb; "
                        "double-check it shows correctly in-game/DLC Builder.")
    return fingers


# Fret-hand position model, tuned against the fret-hand positions in
# Rocksmith's own charts (1,000+ official arrangements): how likely a note
# is played by each finger above the hand position (index = 0), what a
# stretch beyond 4 frets costs, and what moving the hand costs (less when
# there's a pause to move in). Bass hands move a little more freely.
_ANCHOR_MODEL = {
    "guitar": dict(em=(0.0, 0.3, 0.8, 1.6), stretch=3.0, move=3.0, dist=0.5, gap_bonus=2.0),
    "bass":   dict(em=(0.0, 0.3, 0.2, 1.2), stretch=6.0, move=2.0, dist=0.5, gap_bonus=2.0),
}
_NPOS = 24


def build_anchors(items, last_time, bass=False):
    """items: list of (time, min_fret, max_fret). Returns [[time, fret, width], ...].

    Picks the fret-hand position for every note with a shortest-path search
    (Viterbi) over hand positions 1-24: each position costs more the further
    a note sits from the index finger (as official charts finger it), any
    stretch past 4 frets costs a lot, and moving the hand costs something -
    less after a pause, more the further it moves. So the hand stays put
    while the notes fit and moves where a player would. Open strings never
    move the hand."""
    P = _ANCHOR_MODEL["bass" if bass else "guitar"]
    em, stretch, move, dist, gap_bonus = P["em"], P["stretch"], P["move"], P["dist"], P["gap_bonus"]
    first_t = items[0][0] if items else 0.0
    evs = []
    for t, lo, hi in items:
        if hi is None or hi <= 0:
            continue
        lo = max(1, lo if (lo and lo > 0) else hi)
        evs.append((t, lo, max(hi, lo)))
    if not evs:
        return [[first_t, 1, 4]]
    INF = 1e9
    N = _NPOS

    def emis(lo, hi):
        out = [0.0] * N
        for A in range(N):
            c = 0.0
            for f in ((lo, hi) if hi != lo else (lo,)):
                o = f - (A + 1)
                if o < 0:
                    c = INF
                    break
                c += em[o] if o < 4 else em[3] + stretch * (o - 3)
            out[A] = c
        return out

    cost = emis(evs[0][1], evs[0][2])
    back = []
    for k in range(1, len(evs)):
        mv = move - gap_bonus * min(evs[k][0] - evs[k - 1][0], 1.0)
        # g[A] = min over B of cost[B] + dist*|A-B| (two sweeps), with its argmin
        g, arg = cost[:], list(range(N))
        for A in range(1, N):
            if g[A - 1] + dist < g[A]:
                g[A], arg[A] = g[A - 1] + dist, arg[A - 1]
        for A in range(N - 2, -1, -1):
            if g[A + 1] + dist < g[A]:
                g[A], arg[A] = g[A + 1] + dist, arg[A + 1]
        e = emis(evs[k][1], evs[k][2])
        new, bk = [0.0] * N, [0] * N
        for A in range(N):
            stay, mvc = cost[A], mv + g[A]
            if stay <= mvc:
                new[A], bk[A] = stay + e[A], A
            else:
                new[A], bk[A] = mvc + e[A], arg[A]
        back.append(bk)
        cost = new
    A = min(range(N), key=cost.__getitem__)
    path = [A]
    for bk in reversed(back):
        A = bk[A]
        path.append(A)
    path.reverse()
    anchors = []
    for (t, lo, hi), A in zip(evs, path):
        fret = A + 1
        if not anchors or anchors[-1][1] != fret:
            anchors.append([t, fret, 4])
        anchors[-1][2] = max(anchors[-1][2], min(6, hi - fret + 1))
    anchors[0][0] = min(anchors[0][0], first_t)
    return anchors


def _slides_keep_finger(anchors, singles, chords):
    """DLC Builder I32: a slide is played with one finger, so where the hand
    position changes right at the end of a slide, the new position is the old
    one moved by the slide. The model's own choice for that stretch starts on
    the next note instead."""
    import bisect as _b
    out = [list(a) for a in anchors]
    evts = sorted({n.time for n in singles if n.fret > 0} |
                  {t for t, _c, grp in chords if any(x.fret > 0 for x in grp)})
    for n in sorted((n for n in singles if n.slide_to > 0 and n.fret > 0), key=lambda n: n.time):
        end_t = n.time + (n.sustain or 0.0)
        ts = [a[0] for a in out]
        k = _b.bisect_left(ts, end_t - 0.0015)
        if k >= len(out) or abs(ts[k] - end_t) > 0.0015:
            continue                      # no position change at the slide's end
        i = _b.bisect_right(ts, n.time + 1e-4) - 1
        if i < 0 or i >= k:
            continue
        act = out[i]
        want = max(1, n.slide_to - (n.fret - act[1]))
        if out[k][1] == want and out[k][2] == act[2]:
            continue
        model = list(out[k])
        out[k] = [ts[k], want, act[2]]
        # the model's position takes over from the next note, if any before
        # the next change
        j = _b.bisect_right(evts, ts[k] + 0.0015)
        nxt_t = out[k + 1][0] if k + 1 < len(out) else float("inf")
        if j < len(evts) and evts[j] < nxt_t - 0.0015 and model[1] != want:
            out.insert(k + 1, [evts[j], model[1], model[2]])
    merged = [out[0]] if out else []
    for a in out[1:]:
        if a[1] == merged[-1][1] and a[2] == merged[-1][2]:
            continue
        merged.append(a)
    return merged


def _no_shift_on_pulloff(anchors, singles, chords):
    """DLC Builder I33: a pull-off is played by the fingers already down, so
    the hand can't move on it. A new position starts on the last note before
    it that isn't a pull-off itself (or the old position simply carries on)."""
    import bisect as _b
    pulls = sorted({n.time for n in singles if n.pull and n.fret > 0} |
                   {t for t, _c, grp in chords if any(x.pull and x.fret > 0 for x in grp)})
    if not pulls or len(anchors) < 2:
        return anchors
    evts = sorted({n.time for n in singles if n.fret > 0} |
                  {t for t, _c, grp in chords if any(x.fret > 0 for x in grp)})

    def is_pull(t):
        k = _b.bisect_left(pulls, t - 0.0015)
        return k < len(pulls) and abs(pulls[k] - t) <= 0.0015

    out = [list(a) for a in anchors]
    for _ in range(64):
        changed = False
        i = 1
        while i < len(out):
            if is_pull(out[i][0]):
                j = _b.bisect_left(evts, out[i][0] - 0.011) - 1
                while j >= 0 and is_pull(evts[j]):
                    j -= 1
                changed = True
                if j >= 0 and evts[j] > out[i - 1][0] + 0.011:
                    out[i][0] = evts[j]
                else:
                    # the previous position only covered notes leading here: take it over
                    out[i - 1][1], out[i - 1][2] = out[i][1], out[i][2]
                    del out[i]
                    continue
            i += 1
        merged = [out[0]]
        for a in out[1:]:
            if a[1] == merged[-1][1]:
                merged[-1][2] = max(merged[-1][2], a[2])
            else:
                merged.append(a)
        out = merged
        if not changed:
            break
    return out


def fhp_events(singles, chords):
    """One row per note/chord for fhp_model (see its docstring)."""
    import numpy as np

    def info(ns):
        f, sl, sus = 0, -1, 0.0
        for n in ns:
            if (getattr(n, "slide_to", -1) or -1) > 0 or (getattr(n, "uslide_to", -1) or -1) > 0:
                f |= 1
            if (getattr(n, "max_bend", 0) or 0) > 0:
                f |= 2
            if getattr(n, "hammer", False) or getattr(n, "pull", False):
                f |= 4
            if getattr(n, "tap", False):
                f |= 8
            if getattr(n, "harmonic", False) or getattr(n, "pinch", False):
                f |= 16
            if getattr(n, "palm", False) or getattr(n, "mute", False):
                f |= 32
            if getattr(n, "link_next", False):
                f |= 64
            if getattr(n, "vibrato", False):
                f |= 128
            sl = max(sl, getattr(n, "slide_to", -1) or -1)
            sus = max(sus, getattr(n, "sustain", 0.0) or 0.0)
        return f, sl, sus

    rows = []
    for n in singles:
        f, sl, sus = info([n])
        fr = n.fret if n.fret > 0 and not getattr(n, "tap_rh", False) else 0
        rows.append((n.time, fr, fr, 1, n.string, n.string, 0, f, sl, sus))
    for t, _cid, grp in chords:
        frs = [x.fret for x in grp if x.fret > 0 and not getattr(x, "tap_rh", False)]
        f, sl, sus = info(grp)
        rows.append((t, min(frs) if frs else 0, max(frs) if frs else 0, len(grp),
                     min(x.string for x in grp), max(x.string for x in grp), 1, f, sl, sus))
    rows.sort(key=lambda r: r[0])
    return np.array(rows, dtype=np.float32).reshape(-1, 10)


def detect_arpeggio_handshapes(singles, templates, finger_hints, anchor_ts, song_len,
                                max_gap=0.5, min_notes=3, max_span=3):
    """Detect a chord shape played one string at a time (a broken/rolled
    chord - e.g. a triad picked note-by-note instead of strummed together)
    and add a handShape spanning the run, WITHOUT changing how the notes
    themselves are written. This matches how official Rocksmith DLC
    represents arpeggios: the individual notes stay plain <note> elements
    (correct, since they really are played one at a time) - only the
    on-screen chord-box overlay needs a handShape pointing at a chordTemplate
    that matches the shape.

    A run of consecutive singles (sorted by time) qualifies when: each note
    lands on a string not already used earlier in the run (a real arpeggio
    moves across strings — it doesn't repeat one, which is what separates
    this from an ordinary scale/melodic run), consecutive notes are close
    together in time (<= max_gap seconds), there are at least `min_notes` of
    them, and the resulting fret shape is tight enough to be a real chord
    voicing (span <= max_span frets, excluding open strings).

    Reuses the same chordTemplate slot if this exact shape already exists
    elsewhere in the song (e.g. it's also played as a real simultaneous
    chord somewhere), otherwise registers a new one — mutates `templates`
    and `finger_hints` in place, same convention as group_chords().
    Returns a list of (chordId, startTime, endTime) handShape tuples.
    """
    import bisect as _bis
    tindex = {tuple(f): i for i, f in enumerate(templates)}
    new_handshapes = []
    ordered = sorted(singles, key=lambda nn: nn.time)
    _times = [nn.time for nn in ordered]
    i, n = 0, len(ordered)
    while i < n:
        run = [ordered[i]]
        used_strings = {ordered[i].string}
        j = i + 1
        while j < n:
            gap = ordered[j].time - run[-1].time
            if gap <= 0 or gap > max_gap:
                break
            if ordered[j].string in used_strings:
                break
            run.append(ordered[j])
            used_strings.add(ordered[j].string)
            j += 1
        if len(run) >= min_notes:
            fretted = [r.fret for r in run if r.fret > 0]
            _shape = {r.string: r.fret for r in run}
            # a melodic run (e.g. a descending lick over a pedal note) can cross
            # three strings without being a chord shape: if the notes right
            # around it on these strings are at other frets, it's not one
            _t0, _t1 = run[0].time - max_gap, run[-1].time + max_gap
            _lo = _bis.bisect_left(_times, _t0)
            _melodic = False
            for _k in range(_lo, n):
                _o = ordered[_k]
                if _o.time > _t1:
                    break
                if _o in run:
                    continue
                if _o.string in _shape and _o.fret != _shape[_o.string]:
                    _melodic = True
                    break
            if (not _melodic and len(fretted) >= 2
                    and (max(fretted) - min(fretted)) <= max_span):
                frets = [-1] * 6
                for r in run:
                    frets[r.string] = r.fret
                key = tuple(frets)
                if key not in tindex:
                    tindex[key] = len(templates)
                    templates.append(key)
                    hints = [None] * 6
                    for r in run:
                        hints[r.string] = getattr(r, "finger", None)
                    finger_hints.append(hints)
                cid = tindex[key]
                t0 = run[0].time
                last = run[-1]
                t1 = min(t0 + max(last.sustain or last.dur * 0.8, 0.05), song_len)
                _i2 = _bis.bisect_right(anchor_ts, t0 + 1e-4)
                if _i2 < len(anchor_ts):
                    t1 = min(t1, anchor_ts[_i2])
                if t1 > t0:
                    new_handshapes.append((cid, t0, t1))
        i = j
    return new_handshapes


def map_section(text):
    t = (text or "").strip().lower()
    for rx, name in RS_SECTION_MAP:
        if re.search(rx, t):
            return name
    return "riff"


def xml_escape(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def note_attrs(n, in_chord=False, mute_override=None):
    _mute = int(n.mute) if mute_override is None else int(mute_override)
    a = {
        "time": f3(n.time), "linkNext": int(n.link_next), "accent": int(n.accent),
        "bend": (f"{n.max_bend:g}" if n.max_bend else "0"), "fret": n.fret,
        "hammerOn": int(n.hammer), "harmonic": int(n.harmonic), "hopo": int(n.hammer or n.pull),
        "ignore": 0, "leftHand": -1, "mute": _mute, "palmMute": int(n.palm),
        "pluck": 1 if getattr(n, "pop", False) else -1, "pullOff": int(n.pull),
        "slap": 1 if getattr(n, "slap", False) else -1,
        "slideTo": n.slide_to, "string": n.string, "sustain": f3(n.sustain),
        "tremolo": int(n.tremolo), "harmonicPinch": int(n.pinch), "pickDirection": 0,
        "rightHand": -1, "slideUnpitchTo": n.uslide_to, "tap": int(getattr(n, "tap", False)), "vibrato": 80 if n.vibrato else 0,
    }
    return " ".join(f'{k}="{v}"' for k, v in a.items())


def bend_values_xml(n, indent):
    if not n.bend_pts:
        return ""
    sus = n.sustain or n.dur
    # A bend written on a note that's tied on happens during that first note
    # (a bend-and-release, then the released note rings) - spreading it over
    # the whole tie made it slow and late.
    span = min(getattr(n, "bend_dur", 0) or sus, sus)
    pts = []
    for off, val in n.bend_pts:
        if val <= 0 and not pts:
            continue  # leading zero; a zero after a bend is a release, keep it
        t = n.time + off * span
        if pts and t <= pts[-1][0]:
            t = pts[-1][0] + 0.001  # keep bendValue times strictly increasing
        pts.append((t, val))
    if not pts:
        return ""
    s = f'{indent}<bendValues count="{len(pts)}">\n'
    for t, v in pts:
        s += f'{indent}  <bendValue time="{f3(t)}" step="{v:g}"/>\n'
    s += f"{indent}</bendValues>\n"
    return s


def render_notes(singles, indent="        "):
    out = []
    for n in singles:
        bv = bend_values_xml(n, indent + "  ")
        if bv:
            out.append(f"{indent}<note {note_attrs(n)}>\n{bv}{indent}</note>")
        else:
            out.append(f"{indent}<note {note_attrs(n)}/>")
    return "\n".join(out)


def render_chords(chords, indent="        "):
    out = []
    for t, cid, grp in chords:
        palm = int(all(n.palm for n in grp))
        accent = int(any(n.accent for n in grp))
        chord_muted = all(n.mute for n in grp)
        mute = int(chord_muted)
        link = int(any(n.link_next for n in grp))
        head = (f'{indent}<chord time="{f3(t)}" linkNext="{link}" accent="{accent}" chordId="{cid}" '
                f'fretHandMute="{mute}" highDensity="0" ignore="0" palmMute="{palm}" hopo="0" strum="down">')
        body = ""
        # A single string must not be muted inside a non-muted chord
        # (DLC Builder: "muted string in non-muted chord").
        _mo = None if chord_muted else 0
        for n in grp:
            bv = bend_values_xml(n, indent + "    ")
            if bv:
                body += f"{indent}  <chordNote {note_attrs(n, True, _mo)}>\n{bv}{indent}  </chordNote>\n"
            else:
                body += f"{indent}  <chordNote {note_attrs(n, True, _mo)}/>\n"
        out.append(head + "\n" + body + f"{indent}</chord>")
    return "\n".join(out)


def apply_low_bass_fix(offs, is_bass, pitch):
    """Rocksmith low-bass-tuning workaround (matches DLC Builder's ApplyLowTuningFix):
    a bass tuned very low (TuningPitch > 230 and any string offset < -4) is raised
    an octave (+12 per string) with TuningPitch dropped to 220 Hz. Same sounding
    pitch, but the game detects it. Returns (offs, pitch)."""
    if is_bass and pitch > 230.0 and any(o < -4 for o in offs):
        offs = [o + 12 for o in offs]
        pitch = 220.0
    return offs, pitch


def vocals_lines(vxml):
    """Sung lines [(start, end, text)] from a Rocksmith vocals XML string
    (a word ending in '+' ends a line)."""
    lines, cur, t0, end = [], [], None, 0.0
    try:
        root = ET.fromstring(vxml)
    except Exception:
        return lines
    for v in root.iter("vocal"):
        try:
            t = float(v.get("time")); ln = float(v.get("length") or 0)
        except (TypeError, ValueError):
            continue
        w = v.get("lyric") or ""
        if t0 is None:
            t0 = t
        end = t + ln
        brk = w.endswith("+")
        w = w.rstrip("+")
        cur.append(w)
        if brk:
            lines.append((t0, end, " ".join(cur).replace("- ", "")))
            cur, t0 = [], None
    if cur:
        lines.append((t0, end, " ".join(cur).replace("- ", "")))
    return lines


def _song_structure(gp, leadin, bpm_scale, bar_times, lyric_lines):
    """Bar fingerprints over all of the tab's tracks and the split into
    blocks - the same for every arrangement, so it's worked out once."""
    import structure
    key = (round(leadin, 4), round(bpm_scale or 1.0, 6), len(lyric_lines or ()))
    cache = getattr(gp, "_structure_cache", None)
    if cache and cache[0] == key:
        return cache[1]
    starts = [bt[0] for bt in bar_times]
    ends = [bt[0] + bt[1] * 60.0 / bt[2] for bt in bar_times]
    feats = [set() for _ in starts]
    dens = {}
    for ti in range(len(gp.tracks)):
        if not gp.track_kind(ti):
            continue
        try:
            tn, _, _ = convert_track(gp, ti, leadin, bpm_scale=bpm_scale)
        except Exception:
            continue
        d = [0] * len(starts)
        for n in tn:
            b = bisect.bisect_right(starts, n.time + 1e-3) - 1
            if b < 0:
                continue
            L = (ends[b] - starts[b]) or 1.0
            feats[b].add((round(16 * (n.time - starts[b]) / L), n.string, n.fret, ti))
            d[b] += 1
        dens[ti] = d
    cuts, S = structure.segment(feats, starts, ends, lyric_lines or ())
    gp._structure_feats = (key, feats, S)
    blocks = [(c, cuts[k + 1] if k + 1 < len(cuts) else len(starts)) for k, c in enumerate(cuts)]
    gid = structure.label(blocks, S)
    res = (starts, ends, blocks, gid, dens)
    gp._structure_cache = (key, res)
    return res


# Practice pieces. In the official charts every section is one practice piece
# (what Riff Repeater and the section list step through), and they're short:
# mostly 4 or 8 bars (median ~9 s). A section of up to 6 bars is almost never
# split, an 8-bar one about half the time, a 16-bar one nearly always (2x8 or
# 4x4). A Guitar Pro marker usually covers a whole verse or chorus, so long
# marked sections are split where the music repeats or changes, with the
# weights that matched Ubisoft's own splits best (tested on 219 songs).
PRACTICE_MAX_BARS = 7
PRACTICE_SPLIT = dict(w_len=2.0, w_rep=4.0, w_nov=4.0, w_ls=1.0)


def _split_for_practice(gp, args, sec_starts, bar_times, leadin, bpm_scale):
    """Split long marked sections into practice-sized pieces (same name, so a
    16-bar verse becomes two or more 'verse' sections). Returns the new
    sec_starts and a phrase name per section: identical music shares one."""
    import structure
    lines = getattr(args, "lyric_lines", None) or ()
    starts, ends, blocks, gid, dens = _song_structure(gp, leadin, bpm_scale, bar_times, lines)
    _k, feats, S = gp._structure_feats
    nb = len(starts)
    bidx = [min(nb, bisect.bisect_left(starts, t - 1e-3)) for t, _n in sec_starts]
    out = []
    for k, ((t, name), a) in enumerate(zip(sec_starts, bidx)):
        b = bidx[k + 1] if k + 1 < len(bidx) else nb
        out.append((t, name, a))
        if b - a > PRACTICE_MAX_BARS:
            cuts, _S = structure.segment(feats, starts, ends, lines, a, b, S=S, **PRACTICE_SPLIT)
            for c in cuts:
                if a + 2 <= c <= b - 2:
                    out.append((starts[c], name, c))
    out.sort()
    if len(out) > 90:                      # DLC Builder: no more than 100 phrases
        out = [(t, n, a) for t, n, a in out if any(abs(t - t0) < 1e-6 for t0, _n in sec_starts)]
    pieces = [(o[2], out[i + 1][2] if i + 1 < len(out) else nb) for i, o in enumerate(out)]
    g = structure.label(pieces, S)
    pname, seen = [], {}
    for (t, nm, _a), gg in zip(out, g):
        key = (nm, gg)
        if key not in seen:
            n_same = sum(1 for kk in seen if kk[0] == nm)
            seen[key] = nm if n_same == 0 else f"{nm}{n_same + 1}"
        pname.append(seen[key])
    return [(t, nm) for t, nm, _a in out], pname


def _pickup_starts(sec_starts, note_times, bar_times):
    """A piece whose first bar is led into by a few pickup notes after a rest
    starts at the pickup instead of the bar line - what the official charts do
    in most such cases, so practising it you hear the pickup too."""
    if not note_times or len(sec_starts) < 2:
        return sec_starts
    bt = [b[0] for b in bar_times]
    out = [sec_starts[0]]
    for t, name in sec_starts[1:]:
        i = max(0, bisect.bisect_right(bt, t + 1e-3) - 1)
        spb = 60.0 / bar_times[i][2] if bar_times else 0.5
        k = bisect.bisect_left(note_times, t - 1e-3)
        new_t = t
        if k > 0 and t - note_times[k - 1] < spb:
            j = k - 1
            while j > 0 and note_times[j] - note_times[j - 1] < 0.6 * spb:
                j -= 1
            gap = note_times[j] - note_times[j - 1] if j > 0 else 1e9
            if gap >= spb and t - note_times[j] <= 2 * spb and note_times[j] > out[-1][0] + spb:
                new_t = note_times[j]
        out.append((new_t, name))
    return out


def _auto_sections(gp, args, notes, bar_times, leadin, bpm_scale):
    """Sections + phrase names for a tab without section markers."""
    import structure
    lines = getattr(args, "lyric_lines", None) or ()
    starts, ends, blocks, gid, dens = _song_structure(gp, leadin, bpm_scale, bar_times, lines)
    mine = [0] * len(starts)
    for n in notes:
        b = bisect.bisect_right(starts, n.time + 1e-3) - 1
        if b >= 0:
            mine[b] += 1
    guitars = [t for t in dens if gp.track_kind(t) == "guitar"]
    lead = max((dens[t] for t in guitars), key=sum) if guitars else None
    names = structure.name_blocks(blocks, gid, starts, ends, lines, mine, lead)
    sec_starts = [(starts[a], nm) for (a, _b), nm in zip(blocks, names)]
    # identical music shares a phrase name; different music under the same
    # section name gets its own (verse, verse2, ...)
    pname, seen = [], {}
    for nm, g in zip(names, gid):
        k = (nm, g)
        if k not in seen:
            n_same = sum(1 for kk in seen if kk[0] == nm)
            seen[k] = nm if n_same == 0 else f"{nm}{n_same + 1}"
        pname.append(seen[k])
    return sec_starts, pname


def make_arrangement(gp, ti, args):
    leadin = args.leadin
    bpm_scale = getattr(args, "bpm_scale", 1.0)
    is_bass = args.arr == "Bass"
    erb = bool(getattr(args, "erb", False))
    max_strings = 4 if is_bass else 6
    notes, beats, bar_times = convert_track(gp, ti, leadin, bpm_scale=bpm_scale,
                                            max_strings=max_strings)
    if not is_bass:
        for _n in notes:
            _n.slap = _n.pop = False
    # DLC Builder I13: a natural harmonic at the 7th fret mustn't have a sustain
    # (Rocksmith scores it wrong) - play it as a plain harmonic hit instead.
    for _n in notes:
        if getattr(_n, "harmonic", False) and not getattr(_n, "pinch", False) \
                and _n.fret == 7 and (getattr(_n, "sustain", 0.0) or 0.0) > 0:
            _n.sustain = 0.0
            for _attr in ("vibrato", "tremolo"):
                if getattr(_n, _attr, False):
                    setattr(_n, _attr, False)
    singles, chords, templates, finger_hints = group_chords(notes)
    body_end = bar_times[-1][0] + bar_times[-1][1] * 60.0 / bar_times[-1][2]
    # an over-full last bar (more beats than it holds) puts notes past the
    # bar's end: keep the END of the chart after the last note
    _last_end = max((n.time + max(getattr(n, "sustain", 0.0) or 0.0, 0.05) for n in notes), default=0.0)
    if _last_end + 0.05 > body_end:
        body_end = _last_end + 0.1
    # Use audio duration if available so SongLength always spans the full audio file.
    # Without this, GP files with fewer bars than the audio length cause notes to
    # cut off early in Rocksmith while the audio keeps playing.
    audio_dur = getattr(args, "audio_duration", None)
    if audio_dur and audio_dur > body_end + 3.0:
        song_len = audio_dur + 1.0   # tiny buffer so Rocksmith doesn't clip the tail
    else:
        song_len = body_end + 3.0
    # Make sure SongLength always covers the last note (+ its sustain) so DLC
    # Builder never flags "note after song end".
    _alln = list(singles) + [n for (_t, _c, grp) in chords for n in grp]
    last_note_end = max((n.time + (getattr(n, "sustain", 0.0) or 0.0) for n in _alln),
                        default=body_end)
    song_len = max(song_len, last_note_end + 0.5)

    # ebeats
    ebeats = []
    for i, (t0, quarters, bpm) in enumerate(bar_times):
        nbeats = max(1, round(quarters))
        spb = (quarters * 60.0 / bpm) / nbeats
        for b in range(nbeats):
            ebeats.append((t0 + b * spb, i + 1 if b == 0 else -1))
    # CST's SNG serializer builds a beat-time lookup array and crashes with
    # IndexOutOfRangeException if any phraseIteration/section time exceeds the
    # last ebeat.  body_end is one beat past the last ebeat (end of last bar),
    # so clamp everything to last_ebeat_t — exactly what CST does in its own
    # LoadFromFolder path.
    # Terminal ebeat at the end of the last bar so the trailing no-guitar section
    # / END phrase sit AFTER the final note (otherwise notes in the last beat fall
    # "inside" the no-guitar section).
    if not ebeats or ebeats[-1][0] < body_end - 1e-6:
        ebeats.append((body_end, -1))
    # Empty count-in measures in front of bar 1, at bar 1's tempo and metre
    # (CustomsForge: first beat at 10 s, at least one/two empty measures before
    # the music). The audio is padded to match in build_project().
    count_in = int(getattr(args, "count_in", 0) or 0)
    if count_in > 0 and bar_times:
        _t1, _q1, _b1 = bar_times[0]
        _nb = max(1, round(_q1))
        _ml = _q1 * 60.0 / _b1
        pre = []
        for _m in range(count_in):
            _m0 = _t1 - (count_in - _m) * _ml
            for _b in range(_nb):
                pre.append((_m0 + _b * _ml / _nb, _m + 1 if _b == 0 else -1))
        ebeats = pre + [(t, (m + count_in) if m > 0 else -1) for t, m in ebeats]
    first_beat_t = ebeats[0][0] if ebeats else leadin
    last_ebeat_t = ebeats[-1][0] if ebeats else body_end

    # sections & phrases
    sec_starts = []
    for i, mb in enumerate(gp.masterbars):
        sec = mb.find("Section")
        if sec is not None:
            sec_starts.append((bar_times[i][0], map_section(sec.findtext("Text"))))
    if not sec_starts or sec_starts[0][0] > leadin:
        sec_starts.insert(0, (leadin, "intro"))

    # If the GP file has no section markers (only the auto-inserted intro),
    # work the song's sections out from the music itself (structure.py):
    # repeated passages, where the music changes, and the lyrics. Falls back
    # to evenly spaced sections if that isn't available.
    sec_phrases = None
    if len(sec_starts) == 1 and sec_starts[0][1] == "intro":
        try:
            sec_starts, sec_phrases = _auto_sections(gp, args, notes, bar_times, leadin, bpm_scale)
        except Exception:
            sec_phrases = None
    elif len(sec_starts) > 1:
        # the tab has section markers: cut long ones into practice pieces
        try:
            sec_starts, sec_phrases = _split_for_practice(gp, args, sec_starts, bar_times, leadin, bpm_scale)
        except Exception:
            sec_phrases = None
    if len(sec_starts) == 1 and sec_starts[0][1] == "intro":
        seg_names = ["intro", "verse", "chorus", "verse", "chorus",
                     "bridge", "chorus", "outro"]
        seg_idx = 0
        interval = max(8, len(bar_times) // max(1, len(seg_names)))
        sec_starts = []
        for bar_i, (bt, _q, _bpm) in enumerate(bar_times):
            if bar_i == 0:
                sec_starts.append((bt, "intro"))
                seg_idx = 1
            elif bar_i > 0 and bar_i % interval == 0 and seg_idx < len(seg_names):
                sec_starts.append((bt, seg_names[seg_idx]))
                seg_idx += 1
    try:
        _nts = sorted({round(n.time, 4) for n in notes})
        sec_starts = _pickup_starts(sec_starts, _nts, bar_times)
    except Exception:
        pass
    # DLC Builder I10: a section can't start inside a linked note's sustain
    # (or on the note it slides into) - start it on the slide instead
    try:
        _links = sorted((n.time, n.time + (n.sustain or 0.0)) for n in notes if n.link_next)
        if _links:
            _fixed = []
            for _t, _nm in sec_starts:
                for _ in range(16):
                    _hit = next((a_ for a_, b_ in _links if a_ < _t - 1e-4 and _t <= b_ + 1e-4), None)
                    if _hit is None:
                        break
                    _t = _hit
                _fixed.append((_t, _nm))
            _fixed.sort(key=lambda x: x[0])
            sec_starts = []
            for _t, _nm in _fixed:
                if sec_starts and abs(_t - sec_starts[-1][0]) < 1e-3:
                    continue
                sec_starts.append((_t, _nm))
    except Exception:
        pass
    for _i, (_t, _nm) in enumerate(sec_starts):
        if _nm == "noguitar":
            _end = sec_starts[_i + 1][0] if _i + 1 < len(sec_starts) else body_end
            if any(_t - 1e-4 <= n.time < _end for n in notes):
                sec_starts[_i] = (_t, "riff")      # this part plays there
    counts = {}
    sections = []
    for t, name in sec_starts:
        counts[name] = counts.get(name, 0) + 1
        sections.append((name, counts[name], t))
    sections.append(("noguitar", 1, min(body_end, last_ebeat_t)))

    phrase_names, phrase_idx = [], {}
    def pid(name):
        if name not in phrase_idx:
            phrase_idx[name] = len(phrase_names)
            phrase_names.append(name)
        return phrase_idx[name]
    iters = [(first_beat_t if not sections else min(first_beat_t, sections[0][2]), pid("COUNT"))]
    for _si, (name, num, t) in enumerate(sections[:-1]):
        # automatic sections: identical music shares a phrase (verse, verse2...)
        iters.append((t, pid(sec_phrases[_si] if sec_phrases and _si < len(sec_phrases) else name)))
    iters.append((min(body_end, last_ebeat_t), pid("END")))

    # anchors from combined note/chord stream
    stream = []
    for n in singles:
        _f = 0 if getattr(n, "tap_rh", False) else n.fret
        stream.append((n.time, _f if _f > 0 else 0, _f))
    for t, cid, grp in chords:
        fr = [n.fret for n in grp if n.fret > 0 and not getattr(n, "tap_rh", False)]
        stream.append((t, min(fr) if fr else 0, max(fr) if fr else 0))
    stream.sort()
    # Fret-hand positions: the model learned from the official charts
    # (fhp_model.py - 87% the same as Ubisoft's on guitar parts of songs it
    # never saw, 81% on bass), with the older rule-based search as a fallback.
    anchors = None
    try:
        import fhp_model
        _ev = fhp_events(singles, chords)
        if len(_ev):
            _bt = [e[0] for e in ebeats]
            import statistics as _st
            _bpm = 60.0 / _st.median(b - a for a, b in zip(_bt, _bt[1:])) if len(_bt) > 2 else 120.0
            anchors = fhp_model.anchors(_ev, "bass" if is_bass else "guitar", _bpm,
                                        first_t=stream[0][0] if stream else None)
    except Exception:
        anchors = None
    if not anchors:
        anchors = build_anchors(stream, body_end, bass=is_bass)
    anchors = _slides_keep_finger(anchors, singles, chords)
    anchors = _no_shift_on_pulloff(anchors, singles, chords)

    # handshapes: one per chord. End at the chord's sustain, but never let a
    # handshape span an anchor change (DLC Builder flags "anchor inside
    # handshape"), so cap it at the next anchor after the chord.
    import bisect as _bis
    _anchor_ts = sorted(a[0] for a in anchors)
    handshapes = []
    for idx, (t, cid, grp) in enumerate(chords):
        end = min(t + max(n.sustain or n.dur * 0.8 for n in grp), song_len)
        _i = _bis.bisect_right(_anchor_ts, t + 1e-4)
        if _i < len(_anchor_ts):
            end = min(end, _anchor_ts[_i])
        if end <= t:
            end = t + 0.05
        handshapes.append((cid, t, end))

    # Arpeggiated chord shapes: notes picked one string at a time instead of
    # strummed together never get grouped by group_chords() (it only groups
    # exact-same-time notes), so a chord shape played that way was showing no
    # chord box at all in-game. Detect those runs and add matching handShapes
    # (templates/finger_hints are extended in place) without touching how the
    # underlying notes are written — they correctly stay individual notes.
    handshapes.extend(detect_arpeggio_handshapes(
        singles, templates, finger_hints, _anchor_ts, song_len))
    # Keep handshapes in time order like EOF does (the arpeggio ones were
    # appended after the chord ones; DLC Builder reads them in file order).
    handshapes.sort(key=lambda h: h[1])

    tun, _ = gp.effective_tuning(ti, max_strings)
    offs = rs_tuning_offsets(tun, is_bass, erb)
    offs, _lbp = apply_low_bass_fix(offs, is_bass, 440.0)
    avg_bpm = sum(b for _, _, b in bar_times) / len(bar_times)

    used = lambda f: int(any(f(n) for n in notes))

    # ── accurate chord/technique flags for <arrangementProperties> ──────────
    # CF "official looking" checks these match the actual chart content.
    def _pitch(nn):
        return tun[nn.string] + nn.fret if 0 <= nn.string < len(tun) else nn.fret
    has_barre = 0
    for _frets in templates:
        _ft = sorted({f for f in _frets if f > 0})
        if _ft and sum(1 for f in _frets if f == _ft[0]) >= 2:
            has_barre = 1
            break
    has_power = has_double = has_openchord = 0
    for _t, _cid, _grp in chords:
        _frets_only = [n.fret for n in _grp]
        if any(f == 0 for f in _frets_only) and any(f > 0 for f in _frets_only):
            has_openchord = 1
        _ps = sorted(_pitch(n) for n in _grp)
        if len(_grp) == 2:
            _iv = _ps[1] - _ps[0]
            if _iv in (7, 12):           # root + 5th / octave -> power chord
                has_power = 1
            else:
                has_double = 1
        elif len(_grp) == 3:
            _ivset = {_ps[1] - _ps[0], _ps[2] - _ps[1]}
            if _ivset <= {5, 7} or _ivset == {7, 5}:   # root-5th-octave shape
                has_power = 1
    has_fhmute = used(lambda n: getattr(n, "mute", False))

    title = args.title or gp.title or "Unknown"
    artist = args.artist or gp.artist or "Unknown"

    L = []
    A = L.append
    A('<?xml version="1.0" encoding="UTF-8"?>')
    A('<song version="8">')
    A(f"  <title>{xml_escape(title)}</title>")
    A(f"  <arrangement>{args.arr}</arrangement>")
    A("  <part>1</part>")
    A(f"  <offset>{f3(-first_beat_t)}</offset>")
    # true tuning: how many cents the recording sits off A440 (DLC Builder reads this)
    A(f"  <centOffset>{round(float(getattr(args, 'cent_offset', 0) or 0), 1):g}</centOffset>")
    A(f"  <songLength>{f3(song_len)}</songLength>")
    A(f"  <startBeat>{f3(first_beat_t)}</startBeat>")
    A(f"  <averageTempo>{avg_bpm:.3f}</averageTempo>")
    A("  <tuning " + " ".join(f'string{i}="{offs[i]}"' for i in range(6)) + "/>")
    A(f"  <capo>{gp.capo(ti)}</capo>")
    A(f"  <artistName>{xml_escape(artist)}</artistName>")
    A(f"  <albumName>{xml_escape(args.album or gp.album)}</albumName>")
    A(f"  <albumYear>{args.year}</albumYear>")
    A("  <crowdSpeed>1</crowdSpeed>")
    A('  <arrangementProperties represent="1" bonusArr="0" standardTuning="%d" '
      'nonStandardChords="0" barreChords="%d" powerChords="%d" dropDPower="0" '
      'openChords="%d" fingerPicking="0" pickDirection="0" doubleStops="%d" '
      'palmMutes="%d" harmonics="%d" pinchHarmonics="%d" hopo="%d" tremolo="%d" '
      'slides="%d" unpitchedSlides="%d" bends="%d" tapping="%d" vibrato="%d" '
      'fretHandMutes="%d" slapPop="%d" twoFingerPicking="0" fifthsAndOctaves="0" '
      'syncopation="0" bassPick="0" sustain="1" pathLead="%d" pathRhythm="%d" '
      'pathBass="%d" routeMask="%d"/>' % (
          int(all(o == 0 for o in offs)),
          has_barre, has_power, has_openchord, has_double,
          used(lambda n: n.palm), used(lambda n: n.harmonic), used(lambda n: n.pinch),
          used(lambda n: n.hammer or n.pull), used(lambda n: n.tremolo),
          used(lambda n: n.slide_to > 0), used(lambda n: n.uslide_to > 0),
          used(lambda n: n.max_bend > 0), used(lambda n: getattr(n, "tap", False)),
          used(lambda n: n.vibrato),
          has_fhmute, used(lambda n: getattr(n, "slap", False) or getattr(n, "pop", False)),
          int(args.arr == "Lead"), int(args.arr == "Rhythm"),
          int(args.arr == "Bass"),
          {"Lead": 1, "Rhythm": 2, "Bass": 4}.get(args.arr, 1)))
    A(f"  <lastConversionDateTime>{datetime.now().strftime('%m-%d-%y %H:%M')}</lastConversionDateTime>")
    # Tone names: DLC Builder matches each <tone> change to these by name.
    _tbase, _tslots = getattr(args, "tone_names", None) or ("", [])
    if _tbase:
        A(f"  <tonebase>{xml_escape(_tbase)}</tonebase>")
    for _tn, _tk in zip(("tonea", "toneb", "tonec", "toned"), _tslots):
        A(f"  <{_tn}>{xml_escape(_tk)}</{_tn}>")
    A(f'  <phrases count="{len(phrase_names)}">')
    for nm in phrase_names:
        # The arrangement below contains a SINGLE level (<levels count="1">, the
        # difficulty="0" full transcription). maxDifficulty is the highest level
        # index a phrase uses, so with one level it MUST be 0 for every phrase.
        # Stamping "5" while only level 0 exists makes the toolkit's SNG builder
        # index a non-existent difficulty and crash with
        # "Index was outside the bounds of the array."
        # (When DDC successfully expands the chart to multiple levels it rewrites
        # these maxDifficulty values itself, so 0 is the correct safe baseline.)
        _md = "0"
        A(f'    <phrase disparity="0" ignore="0" maxDifficulty="{_md}" name="{nm}" solo="0"/>')
    A("  </phrases>")
    A(f'  <phraseIterations count="{len(iters)}">')
    for t, p in iters:
        A(f'    <phraseIteration time="{f3(t)}" phraseId="{p}" variation=""/>')
    A("  </phraseIterations>")
    A('  <newLinkedDiffs count="0"/>')
    A('  <linkedDiffs count="0"/>')
    A('  <phraseProperties count="0"/>')
    # each chord shape is fingered for the hand position where it's first played
    _first_use = {}
    for _t, _cid, _grp in chords:
        _first_use[_cid] = min(_first_use.get(_cid, _t), _t)
    for _cid, _t0, _t1 in handshapes:
        _first_use[_cid] = min(_first_use.get(_cid, _t0), _t0)
    _a_ts = [a_[0] for a_ in anchors]

    def _anc_at(t):
        i_ = bisect.bisect_right(_a_ts, t + 1e-4) - 1
        return anchors[i_][1] if i_ >= 0 else None

    _tfing = [chord_fingers(list(frets), hints=finger_hints[_ci], anchor=_anc_at(_first_use.get(_ci, 0.0)))
              for _ci, frets in enumerate(templates)]

    # DLC Builder I20: a chord with a note on the hand position's fret has to
    # use the index finger there. When a shape is played under a hand position
    # its fingering doesn't suit (an open-A shape fingered 2-3 with the hand at
    # fret 2), it gets a copy fingered for that position - shifted down so the
    # lowest finger is the index, which is what the official charts do.
    def _i20(frets, fingers, anc):
        if anc is None or any(f in (0, 1) for f in fingers):
            return False
        return any(fr == anc and fi != -1 for fr, fi in zip(frets, fingers))

    _variant = {}

    def _fit_shape(cid, t):
        anc = _anc_at(t)
        frets = list(templates[cid])
        if not _i20(frets, _tfing[cid], anc):
            return cid
        if (cid, anc) in _variant:
            return _variant[(cid, anc)]
        fg = chord_fingers(list(frets), hints=finger_hints[cid], anchor=anc)
        if _i20(frets, fg, anc):
            used = [f for fr, f in zip(frets, fg) if fr > 0 and f > 0]
            d = (min(used) - 1) if used else 0
            fg = [(f - d if (fr > 0 and f > 0) else f) for fr, f in zip(frets, fg)]
            if _i20(frets, fg, anc):
                fg = [(-1 if fr <= 0 else max(1, min(4, fr - anc + 1))) for fr in frets]
        new = None
        for j in range(len(templates)):
            if list(templates[j]) == frets and list(_tfing[j]) == list(fg):
                new = j
                break
        if new is None:
            templates.append(type(templates[cid])(frets))
            finger_hints.append(finger_hints[cid])
            _tfing.append(fg)
            new = len(templates) - 1
        _variant[(cid, anc)] = new
        return new

    chords[:] = [(t_, _fit_shape(c_, t_), g_) for (t_, c_, g_) in chords]
    handshapes[:] = [(_fit_shape(c_, t0_), t0_, t1_) for (c_, t0_, t1_) in handshapes]

    # Chord names (chord_names.py): what the official charts would call each
    # shape - shown above the chord in game. Shapes only used for arpeggios
    # get "-arp" on the display name, and repeated names get trailing spaces
    # to keep them apart, both the way Ubisoft's charts do it.
    try:
        import chord_names as _cn
    except Exception:
        _cn = None
    _capo = gp.capo(ti)
    _in_chords = {c_ for _t, c_, _g in chords}
    _arp_only = {c_ for c_, _t0, _t1 in handshapes if c_ not in _in_chords}

    def _chord_name_for(frets):
        if _cn is None:
            return ""
        try:
            strs = [s_ for s_ in range(min(6, len(tun))) if frets[s_] >= 0]
            if is_bass and len(strs) < 3:
                return ""
            ps = [tun[s_] + (frets[s_] if frets[s_] > 0 else _capo) for s_ in strs]
            return _cn.name_chord(ps, offs, strs)
        except Exception:
            return ""

    _names_used = {}
    A(f'  <chordTemplates count="{len(templates)}">')
    for _ci, frets in enumerate(templates):
        fingers = _tfing[_ci]
        attrs = " ".join(f'fret{i}="{frets[i]}" finger{i}="{fingers[i]}"' for i in range(6))
        _nm = _chord_name_for(frets)
        _disp = (_nm + "-arp") if (_nm and _ci in _arp_only) else _nm
        if _nm:
            _k = _names_used.get(_disp, 0)
            _names_used[_disp] = _k + 1
            _nm, _disp = _nm + " " * _k, _disp + " " * _k
        A(f'    <chordTemplate chordName="{xml_escape(_nm)}" displayName="{xml_escape(_disp)}" {attrs}/>')
    A("  </chordTemplates>")
    A('  <fretHandMuteTemplates count="0"/>')
    A(f'  <ebeats count="{len(ebeats)}">')
    for t, m in ebeats:
        A(f'    <ebeat time="{f3(t)}" measure="{m}"/>')
    A("  </ebeats>")
    A(f'  <sections count="{len(sections)}">')
    for name, num, t in sections:
        A(f'    <section name="{name}" number="{num}" startTime="{f3(t)}"/>')
    A("  </sections>")
    # Tone-change events: each is (time_seconds, slot 0-3) where slot maps to
    # the arrangement's Tones[A..D] list in the .rs2dlc project (built by
    # build_project()). The tone active at song start is the project's
    # BaseTone and needs no event here — Rocksmith just starts on it.
    # DLC Builder only reads tone changes from <tones> (it ignored the old
    # "tone_a" events, so tone changes never happened in game).
    tone_events = [(t, s) for t, s in sorted(getattr(args, "tone_events", None) or [])
                   if 0 <= int(s) < len(_tslots)]
    if tone_events:
        # DLC Builder flags a tone change placed exactly on a note (I15): move
        # such a change 50 ms earlier so that note already has the new tone.
        _nt = sorted({round(n.time, 3) for n in singles} | {round(c[0], 3) for c in chords})

        def _on_note(t):
            i = bisect.bisect_left(_nt, t - 0.0015)
            return i < len(_nt) and abs(_nt[i] - t) < 0.0015

        _moved = []
        for t, s in tone_events:
            t = round(float(t), 3)
            if _on_note(t):
                t = round(t - 0.05, 3)
                while _on_note(t) and t > 0.01:
                    t = round(t - 0.01, 3)
            _moved.append((max(0.0, t), s))
        tone_events = _moved
    A('  <events count="0"/>')
    if tone_events:
        A(f'  <tones count="{len(tone_events)}">')
        for t, slot in tone_events:
            A(f'    <tone time="{f3(t)}" id="{int(slot)}" name="{xml_escape(_tslots[int(slot)])}"/>')
        A("  </tones>")

    def level_block(tag, diff):
        B = []
        B.append(f'  <{tag} difficulty="{diff}">')
        B.append(f'    <notes count="{len(singles)}">')
        if singles:
            B.append(render_notes(singles, "      "))
        B.append("    </notes>")
        B.append(f'    <chords count="{len(chords)}">')
        if chords:
            B.append(render_chords(chords, "      "))
        B.append("    </chords>")
        B.append(f'    <anchors count="{len(anchors)}">')
        for t, fret, width in anchors:
            B.append(f'      <anchor time="{f3(t)}" fret="{fret}" width="{f3(width)}"/>')
        B.append("    </anchors>")
        B.append(f'    <handShapes count="{len(handshapes)}">')
        for cid, t0, t1 in handshapes:
            B.append(f'      <handShape chordId="{cid}" endTime="{f3(t1)}" startTime="{f3(t0)}"/>')
        B.append("    </handShapes>")
        B.append(f"  </{tag}>")
        return "\n".join(B)

    A(level_block("transcriptionTrack", -1))
    A('  <levels count="1">')
    A(level_block("level", 0).replace("  <level", "    <level").replace("\n  ", "\n    ").replace("  </level", "    </level"))
    A("  </levels>")
    A("</song>")
    return "\n".join(L), len(notes), len(singles), len(chords)


# ----------------------------------------------------------------- vocals
def norm_header(s):
    s = re.sub(r"[^a-z]", "", s.lower())
    return s.rstrip("0123456789")


HEADER_EQUIV = {"prechorus": {"prechorus"}, "chorus": {"chorus", "postchorus"},
                "verse": {"verse", "preverse"}, "bridge": {"bridge", "breakdown", "interlude"},
                "intro": {"intro"}, "outro": {"outro", "noguitar"},
                "break": {"breakdown", "bridge", "interlude"},
                "breakdown": {"breakdown", "bridge"}, "hook": {"hook", "chorus"}}


def parse_lyric_blocks(path):
    """Plain text with [Verse 1]/[Chorus]... headers -> [(norm_header, [lines])]."""
    blocks, cur = [], None
    for raw in open(path, encoding="utf-8", errors="replace"):
        line = re.sub(r"\(https?://\S+\)", "", raw)        # markdown links
        line = re.sub(r"https?://\S+", "", line).strip()
        m = re.match(r"^\[([^\]]+)\]\s*(.*)$", line)
        if m and not re.search(r"\d:\d\d", m.group(1)):    # a [Header], not an LRC stamp
            cur = (norm_header(m.group(1)), [])
            blocks.append(cur)
            line = m.group(2).strip()
        line = line.strip("[]").strip()
        if not line or "you might also like" in line.lower():
            continue
        if cur is None:
            cur = ("verse", [])
            blocks.append(cur)
        cur[1].append(line)
    return [b for b in blocks if b[1]]


def lyrics_txt_to_vocals(path, gp, leadin, bpm_scale=1.0):
    """Match [Section] blocks to GP section markers; spread lines across each."""
    bar_times, body_end = gp.bar_times(leadin, bpm_scale=bpm_scale)
    secs = []
    for i, mb in enumerate(gp.masterbars):
        s = mb.find("Section")
        if s is not None:
            secs.append((bar_times[i][0], map_section(s.findtext("Text"))))
    ends = [secs[j + 1][0] if j + 1 < len(secs) else body_end for j in range(len(secs))]
    blocks = parse_lyric_blocks(path)

    def match(b, s):
        return 1 if s in HEADER_EQUIV.get(b, {b}) else 0

    m, n = len(blocks), len(secs)
    # f[i][j]: best #matches placing first i blocks within first j sections,
    # assignments non-decreasing (blocks may share a section)
    f = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m + 1):
        for j in range(n + 1):
            if j:
                f[i][j] = f[i][j - 1]
            if i and j:
                f[i][j] = max(f[i][j], f[i - 1][j] + match(blocks[i - 1][0], secs[j - 1][1]))
    assign, i, j = [0] * m, m, n
    while i > 0:
        sc = match(blocks[i - 1][0], secs[j - 1][1]) if j else 0
        if j and f[i][j] == f[i - 1][j] + sc and (sc or j == 1 or f[i][j] != f[i][j - 1]):
            assign[i - 1] = j - 1
            i -= 1
        else:
            j -= 1

    vocals = []
    from collections import defaultdict
    per_sec = defaultdict(list)
    for bi, si in enumerate(assign):
        per_sec[si].append(bi)
    for si, bis in per_sec.items():
        t0, t1 = secs[si][0], ends[si]
        total = sum(len(blocks[b][1]) for b in bis)
        per_line = (t1 - t0) * 0.95 / max(1, total)
        line_no = 0
        for b in bis:
            for line in blocks[b][1]:
                lt = t0 + line_no * per_line
                line_no += 1
                words = line.split()
                step = (per_line * 0.9) / max(1, len(words))
                for w, word in enumerate(words):
                    word = re.sub(r'[<>&"]', "", word)[:32]
                    mark = word + ("+" if w == len(words) - 1 else "")
                    vocals.append((lt + w * step, min(max(step * 0.9, 0.2), 2.0), mark))
    vocals.sort()
    out = ['<?xml version="1.0" encoding="UTF-8"?>', f'<vocals count="{len(vocals)}">']
    for t, ln, w in vocals:
        out.append(f'  <vocal time="{f3(t)}" note="254" length="{f3(ln)}" lyric="{xml_escape(normalize_lyric(w))}"/>')
    out.append("</vocals>")
    return "\n".join(out)


def warp_time(t, anchors):
    """Charter-style piecewise-linear time warp. `anchors` is a list of
    (orig_t, new_t) pairs; times between anchors are linearly interpolated, and
    times outside the range are shifted by the nearest anchor's delta. Used to
    re-time lyrics after the user drags individual cues without disturbing the
    rest."""
    if not anchors:
        return t
    pts = sorted((float(o), float(n)) for o, n in anchors)
    if t <= pts[0][0]:
        return t + (pts[0][1] - pts[0][0])
    if t >= pts[-1][0]:
        return t + (pts[-1][1] - pts[-1][0])
    for i in range(1, len(pts)):
        o0, n0 = pts[i - 1]
        o1, n1 = pts[i]
        if o0 <= t <= o1:
            if o1 == o0:
                return n1
            f = (t - o0) / (o1 - o0)
            return n0 + (n1 - n0) * f
    return t


def lrc_is_beat_relative(path):
    """pdf2gp writes its .lrc timed from the TAB (t=0 at bar 1) and tags it
    [re:pdf2gp]; every other .lrc (lrclib, AI timestamps, the Sync page) is
    timed against the original audio. The two need different offsets."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(400)
        return "[re:pdf2gp]" in head or "[re:tab-vocals]" in head
    except Exception:
        return False


def _word_times_for(entries, raw_t, txt, used):
    """Word offsets from the line start for one .lrc line, taken from the
    forced-alignment entries: same text, aligned within 2 s of this time."""
    key = " ".join(txt.split())
    best, bd = None, 2.0
    for i, e in enumerate(entries):
        if i in used or e[1] != key:
            continue
        d = abs(e[0] - raw_t)
        if d < bd:
            best, bd = i, d
    if best is None:
        return None
    t0, _k, words = entries[best]
    if len(words) != len(txt.split()):
        return None
    used.add(best)
    offs = [None if not w else (float(w[0]) - t0, float(w[1]) - t0) for w in words]
    if all(o is None for o in offs):
        return None
    return offs


def lrc_to_vocals(path, leadin=0.0, lrc_offset=0.0, warp_anchors=None, time_scale=1.0,
                  word_times=None):
    """Synced .lrc -> Rocksmith vocals XML (words spread evenly across each line).

    .lrc timestamps are relative to the ORIGINAL (un-padded) audio, i.e. t=0 is
    the first sample of the song. Every other chart element (notes, sections,
    offset/startBeat) is relative to the PADDED audio, where bar 1 / the song
    body starts at t=leadin. So `leadin` must be added here too, or every lyric
    cue fires `leadin` seconds early relative to the music.
    lrc_offset shifts all lyrics earlier (negative) or later (positive).
    word_times: the forced-alignment entries lyric_sync saves next to the .lrc
    (.wordtimes.json) - words then sit where they're sung instead of being
    spread evenly over the line."""
    entries = []
    for e in (word_times or []):
        try:
            entries.append((float(e["t"]), " ".join(str(e["text"]).split()), list(e.get("words") or [])))
        except Exception:
            pass
    used = set()
    lines = []
    rx = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)")
    for raw in open(path, encoding="utf-8", errors="replace"):
        m = rx.match(raw.strip())
        if not m:
            continue
        t0 = (int(m.group(1)) * 60 + float(m.group(2))) * time_scale
        if warp_anchors:
            t0 = warp_time(t0, warp_anchors)
        t = max(0.0, t0 + leadin + lrc_offset)
        # lrclib marks instrumental breaks with a lone "♪" - not a lyric, and not
        # in Rocksmith's lyric font (DLC Builder V01). Keep the time (it ends
        # the line before) but no text.
        txt = re.sub(r"[\u2669-\u266f\U0001F3B5\U0001F3B6]", "", m.group(3)).strip()
        raw = int(m.group(1)) * 60 + float(m.group(2))
        lines.append((t, txt, raw))
    lines.sort()
    vocals = []
    for i, (t, txt, raw) in enumerate(lines):
        if not txt:
            continue
        end = lines[i + 1][0] if i + 1 < len(lines) else t + 4.0
        words = txt.split()
        offs = (_word_times_for(entries, raw, txt, used)
                if entries and not warp_anchors else None)
        if offs and time_scale != 1.0:
            offs = [None if o is None else (o[0] * time_scale, o[1] * time_scale) for o in offs]
        if offs:
            # words the aligner couldn't read go between their neighbours
            known = [k for k, o in enumerate(offs) if o is not None]
            starts = []
            for k, o in enumerate(offs):
                if o is not None:
                    starts.append(o[0])
                    continue
                p = max([j for j in known if j < k], default=None)
                q = min([j for j in known if j > k], default=None)
                if p is None:
                    starts.append(offs[q][0] - 0.25 * (q - k))
                elif q is None:
                    starts.append(offs[p][1] + 0.25 * (k - p - 1))
                else:
                    starts.append(offs[p][0] + (offs[q][0] - offs[p][0]) * (k - p) / (q - p))
            base = min(0.0, starts[0])
            starts = [s - base for s in starts]
            if all(b > a for a, b in zip(starts, starts[1:])):
                for w, word in enumerate(words):
                    st = t + starts[w]
                    nxt_st = (t + starts[w + 1]) if w + 1 < len(words) else end
                    ln = (offs[w][1] - offs[w][0]) if offs[w] is not None else 0.3
                    ln = max(0.08, min(ln, 1.4, nxt_st - st - 0.02))
                    mark = word + ("+" if w == len(words) - 1 else "")
                    vocals.append((st, ln, mark))
                continue
        span = max(0.5, (end - t) - 0.2)
        # Cap word spacing: if there's a long gap to the next line, don't smear the
        # words across the whole gap (that makes each word hang on screen forever).
        step = min(span / max(1, len(words)), 0.5)
        for w, word in enumerate(words):
            mark = word + ("+" if w == len(words) - 1 else "")
            vocals.append((t + w * step, min(step * 0.9, 1.4), mark))
    out = ['<?xml version="1.0" encoding="UTF-8"?>', f'<vocals count="{len(vocals)}">']
    for t, ln, w in vocals:
        out.append(f'  <vocal time="{f3(t)}" note="254" length="{f3(ln)}" lyric="{xml_escape(normalize_lyric(w))}"/>')
    out.append("</vocals>")
    return "\n".join(out)


def gp_embedded_lyrics(gp):
    """Find lyrics embedded in the .gp itself (Official UG / many GP files carry
    them). Returns (track_index, [(offset_bar, text), ...]) for the first track
    that has a <Lyrics> block, else (None, []).

    Defensive about tag names across GP versions: looks for <Lyrics>/<Line> with
    <Text> and a bar offset in <Offset>/<Bar> or an attribute."""
    def _line_offset(line):
        for tag in ("Offset", "Bar", "StartBar", "bar", "offset"):
            v = line.findtext(tag) if tag[0].isupper() else line.get(tag)
            if v not in (None, ""):
                try:
                    return int(float(v))
                except Exception:
                    pass
        for a in ("offset", "bar", "startBar"):
            if line.get(a):
                try:
                    return int(float(line.get(a)))
                except Exception:
                    pass
        return 0

    for ti, tr in enumerate(gp.tracks):
        lyr = tr.find("Lyrics")
        if lyr is None:
            # some files nest it deeper
            lyr = next((e for e in tr.iter() if e.tag == "Lyrics"), None)
        if lyr is None:
            continue
        lines = []
        for line in lyr.iter("Line"):
            text = (line.findtext("Text") or "").strip()
            if text:
                lines.append((_line_offset(line), text))
        if lines:
            return ti, lines
    return None, []


def _syllabify(text):
    """Split a GP lyric line into (syllable, is_word_final) tokens.
    GP marks syllable breaks within a word with '-', words with spaces, and the
    occasional '+' elision (treated here as a word break)."""
    out = []
    for word in text.replace("+", " ").split():
        sylls = [s for s in word.split("-") if s != ""]
        for k, s in enumerate(sylls):
            out.append((s, k == len(sylls) - 1))
    return out


def gp_lyric_lines(gp, leadin, bpm_scale=1.0):
    """[(start_time, line_text), ...] for the embedded lyrics — used by the Sync
    preview's karaoke strip. Each line is timed to the first note at/after its
    offset bar."""
    import bisect
    ti, lines = gp_embedded_lyrics(gp)
    if ti is None:
        return []
    beats, bar_times = gp.track_beats(ti, leadin, bpm_scale=bpm_scale)
    starts = [b.start for b in beats]
    out = []
    for off, text in lines:
        bt = bar_times[off][0] if 0 <= off < len(bar_times) else (
            bar_times[0][0] if bar_times else leadin)
        i = bisect.bisect_left(starts, bt - 1e-6)
        t = starts[i] if i < len(starts) else bt
        plain = re.sub(r"\s+", " ", text.replace("-", "").replace("+", " ")).strip()
        out.append((t, plain))
    out.sort()
    return out


def gp_lyrics_to_vocals(gp, leadin, bpm_scale=1.0):
    """Build a Rocksmith vocals XML straight from the lyrics embedded in the .gp,
    timing each syllable to the lyric track's note onsets. Returns the XML, or
    None if the file has no embedded lyrics."""
    import bisect
    ti, lines = gp_embedded_lyrics(gp)
    if ti is None:
        return None
    beats, bar_times = gp.track_beats(ti, leadin, bpm_scale=bpm_scale)
    if not beats:
        return None
    starts = [b.start for b in beats]
    n = len(beats)
    vocals = []
    for off, text in lines:
        toks = _syllabify(text)
        if not toks:
            continue
        bt = bar_times[off][0] if 0 <= off < len(bar_times) else bar_times[0][0]
        start_idx = bisect.bisect_left(starts, bt - 1e-6)
        for k, (syl, final) in enumerate(toks):
            bi = start_idx + k
            if bi >= n:
                break
            t = beats[bi].start
            nxt = beats[bi + 1].start if bi + 1 < n else t + (beats[bi].dur or 0.4)
            length = max(0.15, min(nxt - t, 2.0))
            syl = re.sub(r'[<>&"]', "", syl)[:32]
            mark = syl + ("" if final else "-")   # '-' = hyphenated continuation
            vocals.append((t, length, mark))
    if not vocals:
        return None
    vocals.sort()
    out = ['<?xml version="1.0" encoding="UTF-8"?>', f'<vocals count="{len(vocals)}">']
    for t, ln, w in vocals:
        out.append(f'  <vocal time="{f3(t)}" note="254" length="{f3(ln)}" lyric="{xml_escape(normalize_lyric(w))}"/>')
    out.append("</vocals>")
    return "\n".join(out)


def main(args=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("gpfile", nargs="?")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--track", type=int, default=None)
    ap.add_argument("--all", action="store_true",
                    help="auto-export every guitar/bass track as Lead/Rhythm/Bass")
    ap.add_argument("--arr", default="Lead", choices=["Lead", "Rhythm", "Bass", "Combo"])
    ap.add_argument("--leadin", type=float, default=5.0,
                    help="seconds of silence before bar 1 (pad your audio to match)")
    ap.add_argument("--title", default="")
    ap.add_argument("--artist", default="")
    ap.add_argument("--album", default="")
    ap.add_argument("--year", default="")
    ap.add_argument("--lrc", default=None, help="synced .lrc lyrics -> vocals XML")
    ap.add_argument("--lyrics-txt", default=None,
                    help="plain lyrics with [Section] headers -> vocals XML timed via GP sections")
    ap.add_argument("-o", "--out", default=None)
    if args is None:
        args = ap.parse_args()

    if args.lrc and not args.gpfile:
        out = args.out or "vocals.xml"
        open(out, "w", encoding="utf-8").write(lrc_to_vocals(args.lrc, args.leadin))
        print(f"wrote {out}")
        return

    gp = GPSong(args.gpfile)
    if args.list or (args.track is None and not args.all):
        for i, nm in enumerate(gp.track_names()):
            kind = gp.track_kind(i) or "skip"
            print(f"  track {i}: {nm}  [{kind}]  (tuning {gp.tuning(i)})")
        if args.track is None and not args.all:
            print("\nre-run with --track N or --all")
            return

    base = (args.out or "arrangement.xml").rsplit(".", 1)[0]
    jobs = []  # (track_index, arr_name, outfile)
    if args.all:
        guitars = [i for i in range(len(gp.tracks)) if gp.track_kind(i) == "guitar"]
        basses = [i for i in range(len(gp.tracks)) if gp.track_kind(i) == "bass"]
        if len(guitars) >= 2:
            def chordiness(i):
                notes, _, _ = convert_track(gp, i, args.leadin)
                _, ch, _, _ = group_chords(notes)
                return len(ch) / max(1, len(notes))
            ranked = sorted(guitars, key=chordiness)
            jobs.append((ranked[0], "Lead", f"{base}_lead.xml"))
            jobs.append((ranked[-1], "Rhythm", f"{base}_rhythm.xml"))
            for extra in ranked[1:-1]:
                jobs.append((extra, "Lead", f"{base}_lead{extra}.xml"))
        elif guitars:
            jobs.append((guitars[0], "Lead", f"{base}_lead.xml"))
        if basses:
            jobs.append((basses[0], "Bass", f"{base}_bass.xml"))
    else:
        jobs.append((args.track, args.arr, args.out or "arrangement.xml"))

    for ti, arr, out in jobs:
        args.arr = arr
        xml, n_notes, n_single, n_chord = make_arrangement(gp, ti, args)
        open(out, "w", encoding="utf-8").write(xml)
        name = " ".join((gp.tracks[ti].findtext("Name") or "").split())
        print(f"wrote {out} [{arr} <- track {ti} '{name}']: "
              f"{n_notes} notes -> {n_single} singles + {n_chord} chords")

    if args.lyrics_txt:
        vout = f"{base}_vocals.xml"
        open(vout, "w", encoding="utf-8").write(
            lyrics_txt_to_vocals(args.lyrics_txt, gp, args.leadin))
        print(f"wrote {vout} (auto-timed from GP section markers)")
    elif args.lrc:
        vout = f"{base}_vocals.xml"
        open(vout, "w", encoding="utf-8").write(lrc_to_vocals(args.lrc, args.leadin))
        print(f"wrote {vout}")


def _auto_invocation():
    """Drag-and-drop / double-click support:
    - gp2rs.exe song.gp  (file dragged onto the exe) -> full --all conversion
    - gp2rs.exe          (double-clicked)            -> ask for the file path
    Outputs land next to the .gp file. A lyrics file named like the song is auto-used for LRC timestamps.
    """
    import os
    import sys as _sys
    argv = _sys.argv[1:]
    # Real CLI use (flags or several args, e.g. "song.gp --track 1 -o lead.xml"
    # or "--lrc lyrics.lrc -o vocals.xml") goes straight to the normal parser.
    # Only a bare path / no args gets the drag-and-drop --all behaviour.
    if len(argv) > 1 or any(a.startswith("-") for a in argv):
        main()
        return
    if not argv:
        try:
            path = input("Drag a .gp file here (or type path): ").strip().strip('"')
        except (EOFError, KeyboardInterrupt):
            return
    else:
        path = argv[0]
    if not path or not os.path.isfile(path):
        print(f"File not found: {path!r}")
        return
    # Run through main()'s own parser so every option gets its default
    # (the old hand-built Namespace lacked lrc/leadin/out/... and crashed).
    _sys.argv = [_sys.argv[0], path, "--all", "-o", os.path.splitext(path)[0] + ".xml"]
    main()


if __name__ == "__main__":
    _auto_invocation()


# ── Lyrics timed from the tab's vocal-melody track ─────────────────────────
# Songsterr-style tabs often carry the sung melody as its own track (named
# "Vocals", "Voice", "Melody"...; Songsterr plays it with a sax or similar)
# but no lyric text. Each note of that track is a sung syllable at exactly the
# tab's timing, so lining the lyric words up with those notes gives lyrics that
# are as well synced as the guitar - no audio analysis needed.

_MELODY_NAME = re.compile(r"\b(vocals?|voice|vox|singer|sing|singing|melody|lyrics?)\b", re.I)


def gp_melody_track(gp, min_notes=30):
    """Index of the tab's vocal-melody track, or None."""
    for i, t in enumerate(gp.tracks):
        name = (t.findtext("Name") or "") + " " + (t.findtext("ShortName") or "")
        if not _MELODY_NAME.search(name):
            continue
        try:
            if gp.track_kind(i) == "drums":
                continue
            beats, _bt = gp.track_beats(i, 0.0)
        except Exception:
            continue
        n = sum(1 for b in beats if b.notes and not all(x.tie_dest for x in b.notes))
        if n >= min_notes:
            return i
    return None


def _eng_syllables(word):
    """Rough English syllable count (good enough to line words up with notes)."""
    w = re.sub(r"[^a-z]", "", word.lower().replace("'", ""))
    if not w:
        return 1 if re.search(r"\d", word) else 0
    n = len(re.findall(r"[aeiouy]+", w))
    if n > 1 and w.endswith("e") and not w.endswith(("le", "ee", "ye", "ie")):
        n -= 1                                     # silent e: "wall", "decide"
    elif n > 1 and w.endswith("es") and not re.search(r"(s|x|z|ch|sh|ce|ge)es$", w):
        n -= 1                                     # "tonnes", "times"
    elif n > 1 and w.endswith("ed") and not re.search(r"[td]ed$", w):
        n -= 1                                     # "shaped"
    return max(1, n)


def lyric_text_lines(path):
    """The sung lines of a lyrics file (.txt or .lrc), without timestamps,
    [Section] headers, blank lines or '♪' breaks."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            s = re.sub(r"^(\[\d+:\d+(?:\.\d+)?\])+", "", raw.strip()).strip()
            s = re.sub(r"[♩-♯\U0001F3B5\U0001F3B6]", "", s).strip()
            if not s or re.match(r"^\[.{0,40}\]$", s) or re.match(r"^\[[a-z]{2,6}:.*\]$", s, re.I):
                continue
            out.append(" ".join(s.split()))
    return out


def melody_lyric_timing(gp, lines, ti=None):
    """Line the lyric words up with the notes of the tab's vocal-melody track.

    Returns {"lines": [(t, text, [(word_start, word_end), ...]), ...],
             "quality": 0..1, "track": ti} in TAB time (bar 1 = 0, tab tempo),
    or None when the tab has no melody track or the words don't fit it."""
    if ti is None:
        ti = gp_melody_track(gp)
    if ti is None or not lines:
        return None
    beats, _bt = gp.track_beats(ti, 0.0)
    notes = []                                   # [start, end] of each sung note
    for b in beats:
        if not b.notes:
            continue
        if all(x.tie_dest for x in b.notes):     # tied on: the syllable goes on
            if notes:
                notes[-1][1] = b.start + b.dur
            continue
        notes.append([b.start, b.start + b.dur])
    if len(notes) < 10:
        return None
    gaps = [99.0] + [max(0.0, notes[j][0] - notes[j - 1][1]) for j in range(1, len(notes))]

    # syllables: (line index, word index, first syllable of its line?)
    syl = []
    words = []
    for li, text in enumerate(lines):
        ws = text.split()
        words.append(ws)
        first = True
        for wi, w in enumerate(ws):
            for _k in range(_eng_syllables(w)):
                syl.append((li, wi, first))
                first = False
    S, N = len(syl), len(notes)
    if S < 5 or S > 3 * N or N > 4 * S:
        return None

    SKIP, SHARE, MAXSKIP = 0.6, 1.1, 16
    INF = float("inf")

    def place_cost(i, j):
        line_start = syl[i][2]
        g = gaps[j]
        if line_start:
            return 0.0 if g >= 0.2 else (0.6 if g >= 0.08 else 1.6)
        if g >= 1.2:
            return 2.5          # a long rest in the middle of a line
        if g >= 0.45:
            return 0.9
        return 0.0

    # dp[i][j]: syllable i sung on note j (j may equal the previous syllable's
    # note - two syllables squeezed onto one note, i.e. we over-counted)
    dp = [[INF] * N for _ in range(S)]
    bk = [[-1] * N for _ in range(S)]
    for j in range(N):
        dp[0][j] = SKIP * 0.5 * j + place_cost(0, j)   # vocal ad-libs before the first line are cheap-ish
    for i in range(1, S):
        prev, cur, cb = dp[i - 1], dp[i], bk[i]
        for j in range(N):
            pc = place_cost(i, j)
            best, bj = prev[j] + SHARE + (1.5 if syl[i][2] else 0.0), j
            for jp in range(max(0, j - MAXSKIP), j):
                v = prev[jp]
                if v == INF:
                    continue
                v += SKIP * (j - jp - 1) + pc
                if v < best:
                    best, bj = v, jp
            cur[j], cb[j] = best, bj
    end = min(range(N), key=lambda j: dp[S - 1][j] + SKIP * 0.5 * (N - 1 - j))
    total = dp[S - 1][end] + SKIP * 0.5 * (N - 1 - end)
    path = [0] * S
    j = end
    for i in range(S - 1, -1, -1):
        path[i] = j
        j = bk[i][j] if i > 0 else j

    # quality: share of lines that start right after a rest, and of syllables
    # that got a note of their own
    starts = [i for i in range(S) if syl[i][2]]
    on_rest = sum(1 for i in starts if gaps[path[i]] >= 0.2) / max(1, len(starts))
    own = sum(1 for i in range(1, S) if path[i] != path[i - 1]) / max(1, S - 1)
    used = len(set(path)) / N
    quality = round(0.5 * on_rest + 0.3 * own + 0.2 * used, 3)

    # word times: a word starts on its first syllable's note and ends with its
    # last syllable's note (or just before the next word)
    out = []
    i = 0
    for li, ws in enumerate(words):
        wt = []
        for wi in range(len(ws)):
            idx = [k for k in range(i, S) if syl[k][0] == li and syl[k][1] == wi]
            if not idx:
                wt.append(None)
                continue
            a, b = path[idx[0]], path[idx[-1]]
            wt.append([notes[a][0], notes[b][1], a])
            i = idx[-1] + 1
        # two words on one note: spread them over that note
        k = 0
        while k < len(wt):
            if wt[k] is None:
                k += 1
                continue
            m = k
            while m + 1 < len(wt) and wt[m + 1] is not None and wt[m + 1][2] == wt[k][2]:
                m += 1
            if m > k:
                s0, e0 = wt[k][0], wt[m][1]
                step = (e0 - s0) / (m - k + 1)
                for q in range(k, m + 1):
                    wt[q] = [s0 + step * (q - k), s0 + step * (q - k + 1), wt[q][2]]
            k = m + 1
        known = [w for w in wt if w is not None]
        if not known:
            continue
        for k, w in enumerate(wt):
            if w is None:                        # no syllables (e.g. "&"): borrow a neighbour
                nb = next((x for x in wt[k + 1:] if x is not None), known[-1])
                wt[k] = [nb[0], nb[0], nb[2]]
        for k in range(len(wt) - 1):
            wt[k][1] = min(wt[k][1], wt[k + 1][0] - 0.02) if wt[k + 1][0] > wt[k][0] else wt[k][1]
        out.append((wt[0][0], lines[li], [(round(w[0], 3), round(max(w[0] + 0.05, w[1]), 3)) for w in wt]))
    return {"lines": out, "quality": quality, "line_on_rest": round(on_rest, 3),
            "own_note": round(own, 3), "notes_used": round(used, 3),
            "cost": round(total / max(1, S), 3), "track": ti}


def write_tab_timed_lrc(result, lrc_path):
    """Save melody_lyric_timing() output as a tab-timed .lrc (+ word timings)."""
    import json as _json, os
    rows = ["[re:tab-vocals]"]
    entries = []
    for t, text, wt in result["lines"]:
        t2 = round(max(0.0, t), 2)
        m = int(t2) // 60
        rows.append(f"[{m:02d}:{t2 - m * 60:05.2f}]{text}")
        entries.append({"t": t2, "text": text, "words": [[s, e] for s, e in wt]})
    with open(lrc_path, "w", encoding="utf-8") as f:
        f.write("\n".join(rows) + "\n")
    with open(os.path.splitext(lrc_path)[0] + ".wordtimes.json", "w", encoding="utf-8") as f:
        _json.dump(entries, f)
    return lrc_path
