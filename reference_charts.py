"""Reference charts: learn how good charts are written from the charts you
keep in an 'examples' folder (CustomsForge contest winners, reviewers'
charts...) and compare every build against them.

How it works
  1. Every .psarc in the folder is opened once with RS_Unpack.exe (a small
     helper next to RSDDC_Build2.exe that uses the same DLC Builder libraries)
     and its guitar and bass charts are cached as XML in
     %APPDATA%/RS Studio/reference/.
  2. Each chart is measured on the things CustomsForge reviewers look at:
     sustains, the gap after them, slides, hand positions, power chords,
     section lengths... Each measure is a share (0-100%) per arrangement.
  3. The middle 80% of the reference arrangements is "what good charts do".
     A built arrangement outside that range on a measure is reported, with
     a few example times.

Nothing here changes a chart: it tells you (and the app's developer) where
the charts RS Studio writes still differ from the ones you trust.
"""
import bisect
import hashlib
import json
import os
import statistics
import subprocess
import sys
import xml.etree.ElementTree as ET

import cf_standards as _S

VERSION = 2          # bump when a measure changes: cached profiles are redone
MIN_EVENTS = 5       # an arrangement needs this many cases to count on a measure
MIN_PARTS = 8        # a measure needs this many reference arrangements to be used
SLACK = 0.05         # tolerance outside the reference range before it's reported

# key: (what it measures, in plain words; which way is "more" - for the message)
MEASURES = {
    "ring_over":     "held notes still ringing when the next note starts",
    "gap_short":     "sustains ending less than a 1/32 note before the next note",
    "chord_sus":     "chords held a beat or more that show a sustain",
    "single_sus":    "single notes held 1 1/2 beats or more that show a sustain",
    "single_sus_sh": "single notes of half a beat or less that show a sustain",
    "bend_sus":      "bends that show a sustain",
    "slide_land":    "slides that land on a short note followed by the same fret again",
    "power_index":   "one-finger power chords with the hand position on their fret",
    "chord_anchor":  "chords whose lowest fret is the hand position",
    "single_in":     "single notes inside their hand position",
    "anchor_w4":     "hand positions 4 frets wide",
    "section_4":     "sections 4 measures long",
}
_BASS_ONLY_SKIP = {"power_index"}      # not a bass thing
# which way is a problem: "high" = reported when yours is above their range,
# "low" = when it's below (being at the good end is never reported)
BAD = {"ring_over": "high", "gap_short": "high", "chord_sus": "high", "single_sus": "low",
       "single_sus_sh": "high", "bend_sus": "low", "slide_land": "low", "power_index": "low",
       "chord_anchor": "low", "single_in": "low", "anchor_w4": "low", "section_4": "low"}


# ── where things are ───────────────────────────────────────────────────────

def cache_dir():
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    d = os.path.join(base, "RS Studio", "reference")
    os.makedirs(d, exist_ok=True)
    return d


def find_folder(gp_path="", override=""):
    """The examples folder: the one set for the song, else an 'examples'
    folder next to the tab (or one level up)."""
    cands = []
    if override:
        cands.append(override)
    if gp_path:
        d = os.path.dirname(os.path.abspath(gp_path))
        cands += [os.path.join(d, "examples"), os.path.join(os.path.dirname(d), "examples")]
    for c in cands:
        if c and os.path.isdir(c):
            return c
    return None


def find_unpacker(rsddc_exe=None):
    """RS_Unpack next to the packer. Returns the command to run (a list), or None."""
    dirs = []
    if rsddc_exe:
        dirs.append(os.path.dirname(rsddc_exe))
    here = os.path.dirname(os.path.abspath(__file__))
    dirs += [os.path.join(here, "RSDDC_Build2"), here]
    if getattr(sys, "frozen", False):
        ex = os.path.dirname(sys.executable)
        dirs += [os.path.join(ex, "tools", "RSDDC_Build2"), os.path.join(ex, "RSDDC_Build2"),
                 os.path.join(os.path.dirname(ex), "RSDDC_Build2")]
    for d in dirs:
        if os.name == "nt" and os.path.isfile(os.path.join(d, "RS_Unpack.exe")):
            return [os.path.join(d, "RS_Unpack.exe")]
        if os.path.isfile(os.path.join(d, "RS_Unpack.dll")):
            return ["dotnet", os.path.join(d, "RS_Unpack.dll")]
    return None


def _psarcs(folder):
    """The .psarc files to learn from: PC files, or the Mac file when that's
    all there is for a song."""
    names = sorted(f for f in os.listdir(folder) if f.lower().endswith(".psarc"))
    low = {n.lower() for n in names}
    out = []
    for n in names:
        if n.lower().endswith("_m.psarc") and (n[:-8] + "_p.psarc").lower() in low:
            continue
        out.append(os.path.join(folder, n))
    return out


def _key(path):
    st = os.stat(path)
    return hashlib.sha1(f"{os.path.basename(path)}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:16]


# ── unpacking ──────────────────────────────────────────────────────────────

def unpack(folder, rsddc_exe=None, log=print):
    """XML charts for every .psarc in the folder (cached). Returns
    {psarc name: [xml paths]}."""
    cmd = find_unpacker(rsddc_exe)
    root = os.path.join(cache_dir(), "xml")
    os.makedirs(root, exist_ok=True)
    out, todo = {}, []
    for p in _psarcs(folder):
        d = os.path.join(root, _key(p))
        done = os.path.join(d, ".done")
        if os.path.isfile(done):
            out[os.path.basename(p)] = sorted(os.path.join(d, x) for x in os.listdir(d) if x.endswith(".xml"))
        else:
            todo.append((p, d))
    if todo and cmd is None:
        log("  [reference] ⚠ RS_Unpack.exe isn't next to RSDDC_Build2.exe, so the "
            f"{len(todo)} new chart(s) in the examples folder can't be read yet.")
        return out
    flags = 0x08000000 if os.name == "nt" else 0        # no console window
    for k, (p, d) in enumerate(todo):
        os.makedirs(d, exist_ok=True)
        log(f"  [reference] reading {os.path.basename(p)} ({k + 1}/{len(todo)})")
        try:
            r = subprocess.run(cmd + [d, p], capture_output=True, text=True, timeout=300,
                               creationflags=flags)
            xs = [ln[4:].strip() for ln in r.stdout.splitlines() if ln.startswith("XML ")]
            bad = [ln for ln in r.stdout.splitlines() if ln.startswith("FAIL ")]
            if bad:
                log(f"  [reference] ⚠ couldn't read {os.path.basename(p)}: {bad[0][5:][-160:]}")
                continue
            open(os.path.join(d, ".done"), "w").close()
            out[os.path.basename(p)] = sorted(xs)
        except Exception as e:
            log(f"  [reference] ⚠ couldn't read {os.path.basename(p)}: {e}")
    return out


# ── measuring one arrangement ─────────────────────────────────────────────

def _plain(n):
    return not (n.get("linkNext") == "1" or _S._f(n, "bend") > 0 or _S._i(n, "slideTo") > 0
                or _S._i(n, "slideUnpitchTo") > 0 or n.get("vibrato") not in (None, "0")
                or n.get("tremolo") not in (None, "0") or n.get("palmMute") == "1"
                or n.get("mute") == "1")


def measure(xml_path):
    """{measure: [(time, counts_as_yes), ...]} for one arrangement, plus
    '_bass': bool. Times are chart times (seconds)."""
    root = ET.parse(xml_path).getroot()
    a = _S._A(root)
    m = {k: [] for k in MEASURES}
    # charts converted back from a .psarc don't say which instrument they are
    _nm = os.path.basename(xml_path).lower()
    m["_bass"] = a.bass or _nm.endswith("_bass.xml") or "_bass" in _nm.rsplit("__", 1)[-1]
    if not a.times:
        return m
    ts = a.times

    def nxt(t):
        j = bisect.bisect_right(ts, round(t, 4) + 1e-4)
        return ts[j] if j < len(ts) else None

    def beat(t):
        return a.beat(t) or 0.5

    chord_at = {round(_S._f(c, "time"), 4) for c in a.chords}
    singles = [(_S._f(n, "time"), n) for n in a.notes]
    by_string = {}
    for t, n in singles:
        by_string.setdefault(_S._i(n, "string"), []).append((t, n))
    for c in a.chords:
        for cn in c.findall("chordNote"):
            by_string.setdefault(_S._i(cn, "string"), []).append((_S._f(c, "time"), cn))
    for L in by_string.values():
        L.sort(key=lambda x: x[0])

    # sustains and their gaps
    items = singles + [(_S._f(c, "time"), cn) for c in a.chords for cn in c.findall("chordNote")]
    for t, n in items:
        s = _S._f(n, "sustain")
        if s <= 0 or n.get("linkNext") == "1":
            continue
        nx = nxt(t)
        if nx is None or nx - t > 4 * beat(t):
            continue
        m["ring_over"].append((t, t + s > nx + 0.02))
        if t + s <= nx + 0.02:
            m["gap_short"].append((t, nx - (t + s) < beat(t) / 8.0 - 0.004))
    # which notes show a sustain
    for t, n in singles:
        if not _plain(n) or round(t, 4) in chord_at:
            continue
        nx = nxt(t)
        if nx is None:
            continue
        d = (nx - t) / beat(t)
        if d >= 1.49:
            m["single_sus"].append((t, _S._f(n, "sustain") > 0))
        elif d <= 0.51:
            m["single_sus_sh"].append((t, _S._f(n, "sustain") > 0))
    for c in a.chords:
        t = _S._f(c, "time")
        cns = c.findall("chordNote")
        if not cns or not all(_plain(x) for x in cns) or c.get("palmMute") == "1":
            continue
        nx = nxt(t)
        if nx is not None and (nx - t) / beat(t) >= 0.99:
            m["chord_sus"].append((t, any(_S._f(x, "sustain") > 0 for x in cns)))
    for t, n in items:
        if _S._f(n, "bend") > 0:
            m["bend_sus"].append((t, _S._f(n, "sustain") > 0))
    # slides: a linked pitched slide, its landing note, then the same fret again
    for L in by_string.values():
        for k, (t, n) in enumerate(L):
            st = _S._i(n, "slideTo")
            if st <= 0 or n.get("linkNext") != "1" or k + 1 >= len(L):
                continue
            t1, land = L[k + 1]
            if _S._i(land, "fret") != st:
                continue
            after = L[k + 2] if k + 2 < len(L) else None
            if after is None or after[0] - t1 > 2 * beat(t1):
                continue
            m["slide_land"].append((t, _S._i(after[1], "fret") == st and after[0] - t1 <= beat(t1) + 0.01))
    # hand positions
    for at, fr, w in a.anchors:
        m["anchor_w4"].append((at, int(w) == 4))
    for t, n in singles:
        f = _S._i(n, "fret")
        if f <= 0 or n.get("tap") not in (None, "0"):
            continue
        an = a.anchor(t)
        if an:
            m["single_in"].append((t, an[1] <= f <= an[1] + max(an[2], 4) - 1))
    for c in a.chords:
        t = _S._f(c, "time")
        frets, _fg = a.chord_frets(c)
        fs = [x for x in frets if x > 0]
        an = a.anchor(t)
        if not fs or not an:
            continue
        m["chord_anchor"].append((t, min(fs) == an[1]))
        if not a.bass and len(fs) >= 2 and len(set(fs)) == 1 and not any(x == 0 for x in frets):
            m["power_index"].append((t, fs[0] == an[1]))
    # sections, and where the chart starts
    secs = sorted(((_S._f(s, "startTime"), (s.get("name") or "").lower())
                   for s in (root.find("sections") or [])), key=lambda s: s[0])
    end = a.bt[-1] if a.bt else 0.0
    for k, (t, nm) in enumerate(secs):
        if nm == "noguitar":
            continue
        e = secs[k + 1][0] if k + 1 < len(secs) else end
        n_m = a.measures_between(t, e)
        if n_m > 0:
            m["section_4"].append((t, n_m == 4))
    return m


def _rate(evs):
    return sum(1 for _t, y in evs if y) / len(evs) if evs else None


# ── the reference profile ─────────────────────────────────────────────────

def _pct(vals, q):
    v = sorted(vals)
    if not v:
        return None
    i = min(len(v) - 1, max(0, int(round(q * (len(v) - 1)))))
    return v[i]


def build_profile(folder, rsddc_exe=None, log=print):
    """What the reference charts do, per measure: {'songs', 'parts',
    'guitar': {measure: {...}}, 'bass': {...}, 'all': {...}}. Cached."""
    if not folder or not os.path.isdir(folder):
        return None
    files = _psarcs(folder)
    if not files:
        return None
    sig = hashlib.sha1((f"v{VERSION}|" + "|".join(_key(p) for p in files)).encode()).hexdigest()[:16]
    pf = os.path.join(cache_dir(), f"profile_{sig}.json")
    if os.path.isfile(pf):
        try:
            with open(pf, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    charts = unpack(folder, rsddc_exe, log)
    per = {"guitar": {k: [] for k in MEASURES}, "bass": {k: [] for k in MEASURES},
           "all": {k: [] for k in MEASURES}}
    n_parts = 0
    for name, xs in charts.items():
        for x in xs:
            try:
                m = measure(x)
            except Exception:
                continue
            n_parts += 1
            kind = "bass" if m.get("_bass") else "guitar"
            for k in MEASURES:
                evs = m.get(k) or []
                need = MIN_EVENTS
                if len(evs) >= need:
                    r = _rate(evs)
                    per[kind][k].append(r)
                    per["all"][k].append(r)
    prof = {"version": VERSION, "folder": folder, "songs": len(charts), "parts": n_parts}
    for kind, d in per.items():
        prof[kind] = {}
        for k, vals in d.items():
            if len(vals) >= MIN_PARTS:
                prof[kind][k] = {"n": len(vals), "lo": _pct(vals, 0.1), "med": statistics.median(vals),
                                 "hi": _pct(vals, 0.9)}
    try:
        with open(pf, "w", encoding="utf-8") as f:
            json.dump(prof, f, indent=1)
    except Exception:
        pass
    return prof


# ── comparing a build ─────────────────────────────────────────────────────

def compare(xml_path, prof):
    """[(measure, your rate, ref dict, example times)] where this
    arrangement sits outside what the reference charts do."""
    if not prof:
        return []
    m = measure(xml_path)
    kind = "bass" if m.get("_bass") else "guitar"
    out = []
    for k in MEASURES:
        if kind == "bass" and k in _BASS_ONLY_SKIP:
            continue
        ref = prof.get(kind, {}).get(k) or prof.get("all", {}).get(k)
        evs = m.get(k) or []
        need = MIN_EVENTS
        if not ref or len(evs) < need:
            continue
        r = _rate(evs)
        if BAD.get(k) == "high" and r > ref["hi"] + SLACK:
            ex = [t for t, y in evs if y]
        elif BAD.get(k) == "low" and r < ref["lo"] - SLACK:
            ex = [t for t, y in evs if not y]
        else:
            continue
        out.append((k, r, ref, ex[:3]))
    return out


def _mmss(t, offset):
    t = max(0.0, t - offset)
    return f"{int(t // 60)}:{t % 60:04.1f}"


def report(xml_paths, prof, log=print, offset=10.0):
    """Log lines for a build. xml_paths: [(path, label)]. `offset` is what
    to take off a chart time to get the time in the song's audio file."""
    if not prof:
        return []
    log(f"  [reference] compared with {prof['songs']} reference song(s), "
        f"{prof['parts']} arrangement(s) in {os.path.basename(prof.get('folder') or '') or 'examples'}")
    found = []
    for path, label in xml_paths:
        try:
            diffs = compare(path, prof)
        except Exception as e:
            log(f"  [reference] {label}: couldn't compare ({e})")
            continue
        if not diffs:
            log(f"  [reference] ✓ {label}: within what the reference charts do on every measure")
            continue
        log(f"  [reference] {label}: {len(diffs)} difference(s) from the reference charts")
        for k, r, ref, ex in diffs:
            where = (" - e.g. at " + ", ".join(_mmss(t, offset) for t in ex)) if ex else ""
            log(f"      - {MEASURES[k]}: yours {r:.0%}, theirs {ref['lo']:.0%}-{ref['hi']:.0%} "
                f"(usually {ref['med']:.0%}){where}")
            found.append((label, k, r, ref, ex))
    return found


if __name__ == "__main__":                   # python reference_charts.py <examples folder> [chart.xml ...]
    p = build_profile(sys.argv[1])
    if p:
        print(json.dumps({k: v for k, v in p.items() if k in ("songs", "parts")}))
        for kind in ("guitar", "bass"):
            for k, v in p[kind].items():
                print(f"{kind:6s} {k:14s} n={v['n']:3d} {v['lo']:.0%}-{v['hi']:.0%} (med {v['med']:.0%})")
    report([(x, os.path.basename(x)) for x in sys.argv[2:]], p)
