"""Chord names for Rocksmith chord shapes, written the way the official
Rocksmith 2014 charts write them (and following Ubisoft's Rocksmith Workshop
chord-naming rules): C5, C, Cm, Csus2, C7, CMaj7, Cm7, C(add9), C7(no 3),
C/E ... Learned from the ~30,000 named chord shapes in the official songs
(chord_names_data.json): which notes make which chord, which note is the root,
when the bass note gets a slash, and how notes are spelled (the official charts
use flats - Db, Gb, Cb - in songs tuned down a half step).

name_chord(midi_notes, tuning_offsets, strings) -> "" when the shape isn't a
chord Rocksmith names (most two-note shapes, or notes no chord fits)."""
import json
import math
import os
import sys

DATA = None

# Fallback when a note set never appeared in the official charts: Ubisoft's
# Rocksmith Workshop chord table (intervals above the root -> suffix).
_FORMULAS = {
    (0, 7): "5", (0, 4, 7): "", (0, 3, 7): "m", (0, 3, 6): "dim", (0, 4, 8): "aug",
    (0, 2, 7): "sus2", (0, 5, 7): "sus4", (0, 4, 7, 9): "6", (0, 3, 7, 9): "m6",
    (0, 4, 7, 10): "7", (0, 4, 7, 11): "Maj7", (0, 3, 7, 10): "m7", (0, 3, 7, 11): "mMaj7",
    (0, 3, 6, 10): "m7(b5)", (0, 3, 6, 9): "dim7", (0, 2, 7, 11): "Maj7sus2",
    (0, 5, 7, 11): "Maj7sus4", (0, 2, 7, 10): "7sus2", (0, 5, 7, 10): "7sus4",
    (0, 2, 4, 7, 10): "9", (0, 2, 3, 7, 10): "m9", (0, 2, 4, 7, 11): "Maj9",
    (0, 2, 3, 7, 11): "mMaj9", (0, 4, 5, 7, 10): "11", (0, 4, 5, 7, 11): "Maj11",
    (0, 3, 5, 7, 10): "m11", (0, 4, 6, 7, 11): "Maj7(#11)", (0, 4, 7, 9, 11): "Maj13",
    (0, 4, 7, 9, 10): "13", (0, 3, 7, 9, 10): "m13", (0, 2, 4, 7, 9): "6/9",
    (0, 2, 3, 7, 9): "m6/9", (0, 2, 4, 7): "(add9)", (0, 4, 5, 7): "(add11)",
    (0, 2, 3, 7): "m(add9)", (0, 3, 5, 7): "m(add11)", (0, 4, 6, 10): "7(b5)",
    (0, 4, 8, 10): "7(#5)", (0, 1, 4, 7, 10): "7(b9)", (0, 3, 4, 7, 10): "7(#9)",
    (0, 7, 10): "7(no 3)", (0, 4, 11): "Maj7(no 5)", (0, 4, 10): "7(no 5)",
}
_DEFAULT_SPELL = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
_FLAT_SPELL = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"]


def _data():
    global DATA
    if DATA is None:
        here = os.path.dirname(os.path.abspath(__file__))
        for d in (here, getattr(sys, "_MEIPASS", None)):
            p = os.path.join(d, "chord_names_data.json") if d else None
            if p and os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    DATA = json.load(f)
                break
        else:
            DATA = {"quality": {}, "spell": {}, "slash": {}}
    return DATA


def _tclass(tuning_offsets):
    t = list(tuning_offsets or [0] * 6)
    return str(t[1]) if len(set(t[1:])) == 1 else "mixed"


def spell(pc, tuning_offsets=None):
    d = _data()
    tab = d["spell"].get(_tclass(tuning_offsets)) or d["spell"].get("0") or {}
    s = tab.get(str(pc % 12))
    if s:
        return s
    flat = (tuning_offsets or [0])[0] < 0
    return (_FLAT_SPELL if flat else _DEFAULT_SPELL)[pc % 12]


ROOT_IN_BASS = 2.5      # a chord is usually named from its lowest note
ROOT_ABSENT = -2.5      # and its root is usually played


def name_chord(midi_notes, tuning_offsets=None, strings=None, bass_part=False):
    """midi_notes: the sounding pitches of the shape. strings: the string index
    (0 = lowest) of each note, if known - a two-note fifth only gets a name
    ("A5") on the three lowest strings, like a power chord; higher up it's a
    lead double-stop and the official charts leave it unnamed."""
    ns = sorted(set(int(n) for n in midi_notes))
    if len(ns) < 2:
        return ""
    pcs = {n % 12 for n in ns}
    bass_pc = ns[0] % 12
    if len(ns) == 2:
        if ns[1] - ns[0] == 7 and (strings is None or min(strings) <= 2):
            return spell(bass_pc, tuning_offsets) + "5"
        return ""
    if len(pcs) == 1:
        return ""                                   # octaves only
    d = _data()
    best = None
    for root in range(12):
        key = tuple(sorted({(n - root) % 12 for n in ns}))
        e = d["quality"].get(",".join(map(str, key)))
        if e:
            q, cnt = e
            score = math.log(cnt + 1)
        elif key in _FORMULAS:
            q, score = _FORMULAS[key], 0.0
        else:
            continue
        score += (ROOT_IN_BASS if root == bass_pc else 0.0) + (0.0 if root in pcs else ROOT_ABSENT)
        if best is None or score > best[0]:
            best = (score, root, q)
    if best is None:
        return ""
    _, root, q = best
    name = spell(root, tuning_offsets) + q
    if root != bass_pc:
        p = d["slash"].get(f"{(bass_pc - root) % 12},{int(root in pcs)}", 0.5)
        if p >= 0.5:
            name += "/" + _spell_tone(name, bass_pc, (bass_pc - root) % 12, tuning_offsets)
    return name


_LETTERS = "CDEFGAB"
_NAT = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
# letter steps above the root for each interval: 2nd/9th +1, 3rd +2, 4th +3,
# 5th +4, 6th +5, 7th +6 (a b5 is still a fifth)
_STEPS = {1: 1, 2: 1, 3: 2, 4: 2, 5: 3, 6: 4, 7: 4, 8: 5, 9: 5, 10: 6, 11: 6}


def _spell_tone(chord_name, pc, interval, tuning_offsets):
    """The bass note of a slash chord spelled as the chord tone it is
    (the third of E is G#, so E/G#), when that needs at most one sharp/flat."""
    root = chord_name[:2] if len(chord_name) > 1 and chord_name[1] in "#b" else chord_name[:1]
    try:
        letter = _LETTERS[(_LETTERS.index(root[0]) + _STEPS[interval]) % 7]
    except (KeyError, ValueError, IndexError):
        return spell(pc, tuning_offsets)
    diff = (pc - _NAT[letter] + 6) % 12 - 6
    if diff == 0:
        return letter
    if diff == 1:
        return letter + "#"
    if diff == -1:
        return letter + "b"
    return spell(pc, tuning_offsets)
