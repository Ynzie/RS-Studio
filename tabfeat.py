"""tabfeat.py - a handful of numbers describing how a part is played
(chords vs single notes, palm mutes, bends, sustain, power chords, capo...),
read from a Rocksmith arrangement XML at its hardest difficulty."""
import xml.etree.ElementTree as ET

STD = [0, 5, 10, 15, 19, 24]


def _f(el, k, d=0.0):
    v = el.get(k)
    try:
        return float(v) if v not in (None, "") else d
    except ValueError:
        return d


def _i(el, k, d=-1):
    v = el.get(k)
    try:
        return int(float(v)) if v not in (None, "") else d
    except ValueError:
        return d


def _flatten(root):
    phrases = [_i(p, "maxDifficulty", 0) for p in root.find("phrases")]
    pis = [(_f(p, "time"), _i(p, "phraseId", 0)) for p in root.find("phraseIterations")]
    levels = {}
    for lv in root.find("levels"):
        levels[_i(lv, "difficulty", 0)] = lv
    ds = sorted(levels)
    if not ds:
        return [], []
    if not pis:
        lv = levels[ds[-1]]
        return list(lv.find("notes")), list(lv.find("chords"))
    notes, chords = [], []
    for k, (t0, pid) in enumerate(pis):
        t1 = pis[k + 1][0] if k + 1 < len(pis) else 1e9
        want = phrases[pid] if pid < len(phrases) else 0
        d = max([x for x in ds if x <= want] or [ds[0]])
        lv = levels[d]
        notes += [n for n in lv.find("notes") if t0 <= _f(n, "time") < t1]
        chords += [c for c in lv.find("chords") if t0 <= _f(c, "time") < t1]
    return notes, chords


def parse(xml_path):
    """(notes, chords, templates, tuning, capo) at the hardest difficulty.
    Takes a file path or the XML text itself."""
    if xml_path.lstrip().startswith("<"):
        root = ET.fromstring(xml_path.encode("utf-8") if xml_path.lstrip().startswith("<?xml") else xml_path)
    else:
        root = ET.parse(xml_path).getroot()
    tun = root.find("tuning")
    tuning = [_i(tun, f"string{s}", 0) for s in range(6)] if tun is not None else [0] * 6
    capo_el = root.find("capo")
    capo = int(capo_el.text or 0) if capo_el is not None and (capo_el.text or "").strip() else 0
    templates = []
    ct_root = root.find("chordTemplates")
    for ct in (ct_root if ct_root is not None else []):
        templates.append([_i(ct, f"fret{s}") for s in range(6)])
    notes, chords = _flatten(root)
    return notes, chords, templates, tuning, capo


def sections(xml_text_or_path):
    """[(name, start_seconds), ...] from the arrangement's <sections>."""
    s = xml_text_or_path
    if s.lstrip().startswith("<"):
        root = ET.fromstring(s.encode("utf-8") if s.lstrip().startswith("<?xml") else s)
    else:
        root = ET.parse(s).getroot()
    el = root.find("sections")
    out = [(x.get("name") or "", _f(x, "startTime")) for x in (el if el is not None else [])]
    return sorted(out, key=lambda q: q[1])


def features(xml_path, t0=None, t1=None, parsed=None):
    """Feature dict for the whole part, or only the stretch t0..t1 (seconds)."""
    notes, chords, templates, tuning, capo = parsed or parse(xml_path)
    if t0 is not None:
        notes = [n for n in notes if t0 <= _f(n, "time") < t1]
        chords = [c for c in chords if t0 <= _f(c, "time") < t1]
    ev = len(notes) + len(chords)
    if ev < 8:
        return None
    times = sorted([_f(n, "time") for n in notes] + [_f(c, "time") for c in chords])
    span = max(1.0, times[-1] - times[0])

    def frac(items, key):
        return sum(1 for x in items if _f(x, key) > 0) / max(1, len(items))

    nn = max(1, len(notes))
    sus = [_f(n, "sustain") for n in notes]
    strings = [_i(n, "string", 0) for n in notes]
    frets = [_i(n, "fret", 0) for n in notes]
    pm = (sum(1 for x in notes if _f(x, "palmMute") > 0) + sum(1 for x in chords if _f(x, "palmMute") > 0)) / ev
    mute = (sum(1 for x in notes if _f(x, "mute") > 0) + sum(1 for x in chords if _f(x, "fretHandMute") > 0)) / ev
    acc = (sum(1 for x in notes if _f(x, "accent") > 0) + sum(1 for x in chords if _f(x, "accent") > 0)) / ev
    # chord kinds
    power = openc = big = 0
    sizes = []
    for c in chords:
        cid = _i(c, "chordId", 0)
        if not (0 <= cid < len(templates)):
            continue
        fr = templates[cid]
        played = [(s, f) for s, f in enumerate(fr) if f >= 0]
        if not played:
            continue
        sizes.append(len(played))
        pitches = [STD[s] + tuning[s] + f for s, f in played]
        lo = min(pitches)
        iv = {(p - lo) % 12 for p in pitches}
        if len(played) <= 4 and iv <= {0, 7}:
            power += 1
        elif any(f == 0 for s, f in played) and len(played) >= 3:
            openc += 1
        if len(played) >= 5:
            big += 1
    nc = max(1, len(chords))
    gaps = [b - a for a, b in zip(times, times[1:])]
    fast = sum(1 for g in gaps if g < 0.13) / max(1, len(gaps))
    return {
        "density": ev / span,
        "chord_frac": len(chords) / ev,
        "power_frac": power / nc,
        "open_frac": openc / nc,
        "big_frac": big / nc,
        "chord_size": sum(sizes) / max(1, len(sizes)),
        "pm": pm, "mute": mute, "accent": acc,
        "bend": frac(notes, "bend"), "vibrato": frac(notes, "vibrato"),
        "slide": frac(notes, "slideTo") + frac(notes, "slideUnpitchTo"),
        "hopo": (sum(1 for x in notes if _f(x, "hopo") > 0 or _f(x, "hammerOn") > 0 or _f(x, "pullOff") > 0)) / nn,
        "tremolo": frac(notes, "tremolo"),
        "harmonic": frac(notes, "harmonic") + frac(notes, "harmonicPinch"),
        "pinch": frac(notes, "harmonicPinch"),
        "tap": frac(notes, "tap"),
        "sustain_mean": sum(sus) / nn,
        "sustain_long": sum(1 for s in sus if s >= 0.5) / nn,
        "string_mean": sum(strings) / nn,
        "high_strings": sum(1 for s in strings if s >= 3) / nn,
        "fret_mean": sum(frets) / nn,
        "fret_high": sum(1 for f in frets if f >= 12) / nn,
        "open_notes": sum(1 for f in frets if f == 0) / nn,
        "fast": fast,
        "capo": float(capo > 0),
        "drop": float(tuning[0] - tuning[1] <= -2),
        "tune_low": float(min(tuning)),
    }


KEYS = ["density", "chord_frac", "power_frac", "open_frac", "big_frac", "chord_size", "pm", "mute",
        "accent", "bend", "vibrato", "slide", "hopo", "tremolo", "harmonic", "pinch", "tap",
        "sustain_mean", "sustain_long", "string_mean", "high_strings", "fret_mean", "fret_high",
        "open_notes", "fast", "capo", "drop", "tune_low"]
