#!/usr/bin/env python3
"""
gp2rs_studio.py - GP2Rocksmith Studio (Spotify-Vibe Edition)

A dark, sleek GUI that turns a Guitar Pro 7/8 (.gp) file into a
ready-to-build Rocksmith DLC Builder project.
Features cinematic embedded video previews, zero-click auto-fetching,
and 100% automated dependency management.
"""
import json
import numpy as np
import math
import os
import random
import re
import shutil
import sys
import threading
import traceback
import urllib.request
import urllib.parse
import uuid
import zipfile
import io
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gp2rs  # noqa: E402
import subprocess  # noqa: E402
try:
    import wwise_convert
except Exception:
    wwise_convert = None
try:
    import tone_designer
except Exception:
    tone_designer = None
try:
    import notecheck  # the tab against the recording (bass / guitar stems)
except Exception:
    notecheck = None
try:
    import chart_editor  # Chart Editor page: sections + automatic fixes
except Exception:
    chart_editor = None
try:
    import glass_ui  # ClipVault-style glossy buttons + seamless title bar
    glass_ui.palette = lambda: COL
except Exception:
    glass_ui = None
try:
    import pdf2gp  # PDF tab -> .gp5 import (needs opencv/pikepdf/pdfplumber; see _ensure_pdf2gp_deps)
    PDF2GP_IMPORT_ERROR = None
except Exception as _pdf2gp_e:
    import traceback as _pdf2gp_tb
    pdf2gp = None
    # Keep the real reason (e.g. a missing DLL inside a frozen build) instead
    # of silently swallowing it — surfaced later by _ensure_pdf2gp_deps so a
    # bundled-but-broken import doesn't look identical to "not bundled at all".
    PDF2GP_IMPORT_ERROR = "".join(_pdf2gp_tb.format_exception(
        type(_pdf2gp_e), _pdf2gp_e, _pdf2gp_e.__traceback__))

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False
    # Attempt silent background install of Pillow so art features work.
    # CRITICAL: never do this in a frozen build — there sys.executable is
    # RS STUDIO.exe itself, so "sys.executable -m pip ..." RELAUNCHES the app,
    # and every relaunch does it again (infinite windows). Only run from source.
    import sys as _sys
    if not getattr(_sys, "frozen", False):
        def _try_install_pillow():
            try:
                import subprocess as _sp
                _sp.run([_sys.executable, "-m", "pip", "install", "Pillow", "--quiet"],
                        capture_output=True, timeout=60)
            except Exception:
                pass
        import threading as _th
        _th.Thread(target=_try_install_pillow, daemon=True).start()

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

class _SkipBlock(Exception):
    """Lightweight control-flow sentinel for bailing out of a try block early
    (e.g. skipping lyrics auto-fetch when lyrics already exist) without
    disturbing that block's own exception handling for real errors."""
    pass

def _config_path():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "RS Studio")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "settings.json")

def _win_clipboard_text():
    """What's on the Windows clipboard right now (or None).

    Tk keeps its own copy of anything copied inside the app and could keep
    handing that back on Ctrl+V even after something new was copied in the
    browser - so paste asks Windows directly."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
        u32.GetClipboardData.restype = wintypes.HANDLE
        u32.GetClipboardData.argtypes = [wintypes.UINT]
        u32.OpenClipboard.argtypes = [wintypes.HWND]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        import time as _t
        for _ in range(10):
            if u32.OpenClipboard(None):
                break
            _t.sleep(0.02)
        else:
            return None
        try:
            h = u32.GetClipboardData(13)          # CF_UNICODETEXT
            if not h:
                return None
            ptr = k32.GlobalLock(h)
            if not ptr:
                return None
            try:
                return ctypes.wstring_at(ptr)
            finally:
                k32.GlobalUnlock(h)
        finally:
            u32.CloseClipboard()
    except Exception:
        return None


def _install_fresh_paste(root):
    """Ctrl+V / right-click paste in every text box use _win_clipboard_text()."""
    if sys.platform != "win32":
        return

    def _paste(ev):
        txt = _win_clipboard_text()
        if txt is None:
            return None                  # let Tk paste the normal way
        w = ev.widget
        txt = txt.replace("\r\n", "\n")
        try:
            if w.winfo_class() == "Text":
                try:
                    w.delete("sel.first", "sel.last")
                except Exception:
                    pass
                w.insert("insert", txt)
                w.see("insert")
            else:
                if str(w.cget("state")) in ("disabled", "readonly"):
                    return "break"
                txt = txt.replace("\n", " ").strip() if "\n" in txt.strip() else txt.strip("\n")
                try:
                    if w.selection_present():
                        w.delete("sel.first", "sel.last")
                except Exception:
                    pass
                w.insert("insert", txt)
        except Exception:
            return None
        return "break"

    for cls in ("Entry", "TEntry", "Text", "TCombobox", "Spinbox", "TSpinbox"):
        try:
            root.bind_class(cls, "<<Paste>>", _paste)
        except Exception:
            pass


# Bar 1 may come before the recording starts (the recording cuts in late):
# the build then adds that much more silence in front of the audio.
BAR1_MIN = -30.0


def _bare_tab_check(xml, arr_name, log):
    """Some tabs leave the techniques out (everything picked, no slides...).
    Measured on the official charts: of lead parts with 300+ notes only about
    1 in 18 has no slide, bend, hammer-on/pull-off or vibrato at all (rhythm
    and bass parts are plain far more often, so they aren't checked)."""
    if arr_name != "Lead":
        return
    try:
        import re as _re
        lvl = xml[xml.find("<levels"):]
        notes = _re.findall(r"<(?:note|chordNote) [^>]*>", lvl)
        if len(notes) < 300:
            return
        pats = (r'slideTo="(?!-1)\d', r'slideUnpitchTo="(?!-1)\d', r' bend="(?!0")',
                r'hammerOn="1"', r'pullOff="1"', r'vibrato="(?!0")', r' tap="1"')
        if any(_re.search(pt, n) for n in notes for pt in pats):
            return
        log(f"  [tab] ⚠ The Lead part has {len(notes)} notes but no slides, bends, hammer-ons/"
            "pull-offs or vibrato at all. Only about 1 in 18 official lead parts that long is "
            "like that, so this tab probably left them out - worth checking against the "
            "recording or trying another tab.")
    except Exception:
        pass


def load_settings():
    try:
        with open(_config_path(), "r", encoding="utf-8") as f: return json.load(f)
    except Exception: return {}

def _ai_timestamps_ready():
    """AI Timestamps (stable-ts / faster-whisper) are installed - in this
    Python, or (for the .exe) in the separate Python setup put them in."""
    import importlib.util
    try:
        if (importlib.util.find_spec("stable_whisper") is not None or
                importlib.util.find_spec("faster_whisper") is not None):
            return True
    except Exception:
        pass
    st = load_settings()
    py = st.get("ai_timestamps_python") or ""
    if py and os.path.isfile(py):
        return True
    if st.get("ai_timestamps_unavailable"):
        return True                       # no Python to install into: don't nag
    return False


def _ai_timestamps_check_external(py=None):
    """Look in the separate Python once and remember the answer."""
    try:
        import lyrics_align as _la
        py = py or _la.real_python()
        if not py:
            return False
        for m in ("stable_whisper", "faster_whisper"):
            _la._PROBE_CACHE.pop((py, m), None)
        if _la._have("stable_whisper", py) or _la._have("faster_whisper", py):
            save_settings({"ai_timestamps_python": py})
            return True
    except Exception:
        pass
    return False


def save_settings(d):
    try:
        existing = load_settings()
        existing.update(d)
        with open(_config_path(), "w", encoding="utf-8") as f: json.dump(existing, f, indent=2)
    except Exception: pass

# ─── COLOR THEMES (ClipVault's set) ─────────────────────────────────────────
# key: (label, accent, accent2, page bg, panel) - same keys and colours as ClipVault
THEMES = {
    "ynzie":  ("Cotton Candy", "#ff7ac8", "#7fd6ff", "#0b0b10", "#14141c"),
    "kara":   ("Royal Purple", "#a970ff", "#e3b3ff", "#0c0911", "#16111f"),
    "kaleb":  ("Crimson",      "#ff3b4e", "#ff9aa5", "#0b0909", "#171112"),
    "james":  ("Toxic Green",  "#3dff8b", "#b6ffd3", "#080c0a", "#101813"),
    "dnarte": ("Deep Blue",    "#3d7bff", "#9ec0ff", "#07090f", "#0f1422"),
    "medal":  ("Lime",         "#c6f432", "#eaffb0", "#0a0b08", "#141611"),
}

def _hx(c):
    c = c.lstrip("#")[:6]
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))

def _mixhex(a, b, t):
    (r1, g1, b1), (r2, g2, b2) = _hx(a), _hx(b)
    return "#%02x%02x%02x" % (round(r1 + (r2 - r1) * t), round(g1 + (g2 - g1) * t),
                              round(b1 + (b2 - b1) * t))

def theme_palette(key, accent=None):
    """The app's colour keys for a theme, from ClipVault's palette(): page = bg,
    sidebar + cards = panel, fields = panel2, and its text / muted / faint."""
    _label, a1, a2, bg, panel = THEMES.get(key, THEMES["ynzie"])
    if accent:
        a1, a2 = accent, _mixhex(accent, "#ffffff", .45)
    panel2, panel3 = _mixhex(panel, "#ffffff", .04), _mixhex(panel, "#ffffff", .08)
    return {
        "bg": bg, "surface": bg, "side": panel, "card": panel, "card2": panel2,
        "field": panel2, "panel": panel, "panel2": panel2, "panel3": panel3,
        "border": _mixhex(panel, "#ffffff", .09), "border_hi": _mixhex(panel, "#ffffff", .18),
        "fg": "#ecebf3", "muted": "#8d8b9c", "dim": "#5d5b6b",
        "ok": "#3ddc84", "warn": "#ffb547", "danger": "#ff4d5e",
        "accent": a1, "accent_hi": _mixhex(a1, "#ffffff", .22), "accent2": a2,
        "accent_glow": a1 + "33",
    }

CURRENT_THEME = ["ynzie"]
COL = {}

def apply_palette(key, accent=None):
    CURRENT_THEME[0] = key if key in THEMES else "ynzie"
    COL.update(theme_palette(CURRENT_THEME[0], accent))

def _closest_theme(accent):
    """Older RS Studio saved only an accent colour: start on the theme whose
    accent is nearest to it."""
    try:
        a = _hx(accent)
    except Exception:
        return "ynzie"
    return min(THEMES, key=lambda k: sum((x - y) ** 2 for x, y in zip(a, _hx(THEMES[k][1]))))

_saved = load_settings()
_tkey = _saved.get("theme")
if _tkey not in THEMES:
    _tkey = _closest_theme(_saved["accent"]) if _saved.get("accent") else "ynzie"
apply_palette(_tkey, _saved.get("custom_accent") or None)

# ─── DYNAMIC THEME ENGINE ───────────────────────────────────────────────────

_STYLED_WIDGETS = []

def styled(widget, **color_keys):
    _STYLED_WIDGETS.append((widget, color_keys))
    cfg = {k: COL[v] for k, v in color_keys.items() if v in COL}
    if cfg: widget.configure(**cfg)
    return widget

_GLASS_SIG = [None]

def refresh_theme(root, ttk):
    for w, kwargs in _STYLED_WIDGETS:
        try: w.configure(**{k: COL[v] for k, v in kwargs.items() if v in COL})
        except Exception: pass
    apply_ttk_theme(root, ttk)
    # Glass buttons / nav / title bars only need redrawing when the colours
    # changed (refresh_theme also runs on every page switch).
    if glass_ui is not None:
        sig = tuple(sorted(COL.items()))
        if sig != _GLASS_SIG[0]:
            _GLASS_SIG[0] = sig
            glass_ui.GlassButton.refresh_all()
            glass_ui.GlassNav.refresh_all()
            glass_ui.RoundCorners.refresh_all()
            glass_ui.ThemeCard.refresh_all()
            glass_ui.style_all_windows(root, lambda: COL["bg"], lambda: COL["fg"])

def apply_ttk_theme(root, ttk):
    style = ttk.Style(root)
    try: style.theme_use("clam")
    except Exception: pass
    root.configure(bg=COL["bg"])
    base_font = ("Segoe UI", 10)
    style.configure(".", background=COL["surface"], foreground=COL["fg"], fieldbackground=COL["field"], bordercolor=COL["border"], font=base_font, relief="flat", borderwidth=0)
    style.configure("TScrollbar", background=COL.get("panel3", COL["card"]), troughcolor=COL["bg"], borderwidth=0, arrowsize=12)
    style.map("TScrollbar", background=[("active", COL["border_hi"])])
    style.configure("TCombobox", fieldbackground=COL["field"], background=COL["card2"], foreground=COL["fg"], arrowcolor=COL["muted"], borderwidth=0, padding=(8, 5))
    style.map("TCombobox", fieldbackground=[("readonly", COL["field"])], foreground=[("readonly", COL["fg"])], arrowcolor=[("active", COL["accent_hi"])])
    style.configure("TCheckbutton", background=COL["card"], foreground=COL["fg"], focusthickness=0)
    style.map("TCheckbutton", background=[("active", COL["card"])])
    # Sliders (volume, BPM scale, waveform zoom) — dark groove + accent handle to
    # match the app instead of the default washed-out clam look.
    for _sc in ("Horizontal.TScale", "Vertical.TScale"):
        style.configure(_sc, background=COL["accent"], troughcolor=COL["field"],
                        borderwidth=0, lightcolor=COL["accent"], darkcolor=COL["accent"])
        style.map(_sc, background=[("active", COL["accent_hi"]), ("disabled", COL["border"])])
    root.option_add("*TCombobox*Listbox.background", COL["card2"])
    root.option_add("*TCombobox*Listbox.foreground", COL["fg"])
    root.option_add("*TCombobox*Listbox.selectBackground", COL["accent"])
    if glass_ui is not None:
        try: glass_ui.style_ttk(root, style, COL)
        except Exception: pass

# ─── CORE LOGIC ────────────────────────────────────────────────────────────

TONE_PRESETS = json.loads(r'''{"Clean - Twin": {"GearList": {"Amp": {"Type": "Amps", "KnobValues": {"Amp_TW40_Gain": 18, "Amp_TW40_Bass": 80, "Amp_TW40_Mid": 80, "Amp_TW40_Treble": 80, "Amp_TW40_Pres": 69}, "Key": "Amp_TW40"}, "Cabinet": {"Type": "Cabinets", "KnobValues": {}, "Key": "Cab_TW410C_57_Cone"}}, "ToneDescriptors": ["$[35720]CLEAN"], "NameSeparator": " - ", "IsCustom": true, "Volume": "-18.0", "Key": "clean_twin", "Name": "clean_twin"}, "Crunch - Orange": {"GearList": {"Amp": {"Type": "Amps", "KnobValues": {"Amp_OrangeAD50_Gain": 60, "Amp_OrangeAD50_Bass": 75, "Amp_OrangeAD50_Treble": 66, "Amp_OrangeAD50_Mid": 66}, "Key": "Amp_OrangeAD50"}, "Cabinet": {"Type": "Cabinets", "KnobValues": {}, "Key": "Cab_OrangePPC212OB_57_Cone"}}, "ToneDescriptors": ["$[35716]CRUNCH"], "NameSeparator": " - ", "IsCustom": true, "Volume": "-18.0", "Key": "crunch_orange", "Name": "crunch_orange"}, "Distortion - JCM800": {"GearList": {"Amp": {"Type": "Amps", "KnobValues": {"Amp_MarshallJCM800_Gain": 80, "Amp_MarshallJCM800_Bass": 75, "Amp_MarshallJCM800_Mid": 66, "Amp_MarshallJCM800_Treble": 66, "Amp_MarshallJCM800_Pres": 30}, "Key": "Amp_MarshallJCM800"}, "Cabinet": {"Type": "Cabinets", "KnobValues": {}, "Key": "Cab_Marshall1960a_57_Cone"}}, "ToneDescriptors": ["$[35722]DISTORTION", "$[35723]LEAD"], "NameSeparator": " - ", "IsCustom": true, "Volume": "-18.0", "Key": "dist_jcm", "Name": "dist_jcm"}, "Bass - Rock": {"GearList": {"Amp": {"Type": "Amps", "KnobValues": {"Bass_Amp_CH350B_Gain": 45, "Bass_Amp_CH350B_Bass": 6, "Bass_Amp_CH350B_Treble": 88, "Bass_Amp_CH350B_30": 6, "Bass_Amp_CH350B_90": -4, "Bass_Amp_CH350B_250": -6, "Bass_Amp_CH350B_800": 3, "Bass_Amp_CH350B_2500": -5, "Bass_Amp_CH350B_7500": 4, "Bass_Amp_CH350B_15000": 6}, "Key": "Bass_Amp_CH350B"}, "Cabinet": {"Type": "Cabinets", "KnobValues": {}, "Key": "Bass_Cab_TW215BC_57_Cone"}}, "ToneDescriptors": ["$[35715]BASS"], "NameSeparator": " - ", "IsCustom": true, "Volume": "-20.0", "Key": "bass_rock", "Name": "bass_rock"}}''')
PRESET_LABELS = list(TONE_PRESETS)
GUITAR_PRESETS = [p for p in PRESET_LABELS if not p.startswith("Bass")]
BASS_PRESETS = [p for p in PRESET_LABELS if p.startswith("Bass")]
# (ArrangementName enum, RouteMask). "Bonus Rhythm"/"Bonus Lead" are second
# guitar paths (same name/route as Rhythm/Lead) flagged as bonus in the manifest.
ARR_ENUM = {"Lead": (0, 1), "Rhythm": (2, 2), "Bass": (3, 4),
            "Bonus Rhythm": (2, 2), "Bonus Lead": (0, 1)}
# Which arrangements are guitar-type vs bass-type (used by auto-fill + build).
ARR_KIND = {"Lead": "guitar", "Rhythm": "guitar", "Bonus Rhythm": "guitar",
            "Bonus Lead": "guitar", "Bass": "bass"}
# What a bonus arrangement reports as (valid RS name) when built.
ARR_BONUS_BASE = {"Bonus Rhythm": "Rhythm", "Bonus Lead": "Lead"}

def _arr_slug(arr):
    """Filename/tone-key-safe token for an arrangement label."""
    return arr.lower().replace(" ", "_")

def _guess_bonus_kind(track_name):
    """An extra guitar beyond Lead+Rhythm: pick Bonus Lead for lead-ish tracks
    (lead/solo/melody/harmony) else Bonus Rhythm. User can still override."""
    n = (track_name or "").lower()
    if any(k in n for k in ("lead", "solo", "melody", "harmony", "lick")):
        return "Bonus Lead"
    return "Bonus Rhythm"

def auto_preset(name):
    n = name.lower()
    if "bass" in n: return "Bass - Rock"
    if "clean" in n or "acoustic" in n: return "Clean - Twin"
    if "overdrive" in n or "crunch" in n: return "Crunch - Orange"
    return "Distortion - JCM800"


# ── Automatic tones ─────────────────────────────────────────────────────────
# "Auto" (the default for every track) borrows a real tone from the official
# Rocksmith songs: tonematch.py picks the kind of sound (clean / overdrive /
# distortion / acoustic) from the recording + how the part is played, then the
# most alike official part of that kind donates its amp/cab/pedal settings -
# plus its solo tone, which Lead parts switch to for their solo sections.
try:
    import tonematch
except Exception:
    tonematch = None
# Optional song info from Spotify (your own account + app key; see spotify_meta.py)
try:
    import spotify_meta
except Exception:
    spotify_meta = None
TONE_AUTO = "Auto"


def fallback_preset(track_name, is_bass):
    """Preset used when the automatic pick can't run (e.g. no audio)."""
    if is_bass:
        return "Bass - Rock"
    p = auto_preset(track_name or "")
    return p if p in TONE_PRESETS and not p.startswith("Bass") else "Distortion - JCM800"


def _clean_dirty_spans(secs, grit, pad, family):
    """Sections where the guitars' sound is plainly the other kind from the
    part's main tone: (alt family, [(start, end or None)] in chart time), or
    (None, []). secs: [(name, chart time)]; grit: notecheck.guitar_grit."""
    rows = []
    for k, (nm, t) in enumerate(secs):
        if k + 1 >= len(secs):
            break
        r = None if nm in ("noguitar", "solo") else grit(t - pad, secs[k + 1][1] - pad)
        rows.append((nm, t, secs[k + 1][1], r))
    vals = [r for _n, _a, _b, r in rows if r]
    if len(vals) < 4:
        return None, []
    lv = float(np.median([v[0] for v in vals]))
    gr = float(np.median([v[1] for v in vals]))
    dirty_main = family not in ("clean", "acoustic")
    spans, total, song = [], 0.0, 0.0
    for nm, a, b, r in rows:
        song += b - a
        if not r or r[0] < lv - 10.0:
            continue
        # 14 dB: the same distorted tone moves about 10 dB between sections
        if (r[1] <= gr - 14.0) if dirty_main else (r[1] >= gr + 14.0):
            if spans and abs(spans[-1][1] - a) < 1e-3:
                spans[-1][1] = b
            else:
                spans.append([a, b])
            total += b - a
    if total < 8.0 or total > 0.6 * song:
        return None, []
    return ("clean" if dirty_main else "distortion"), [(a, b) for a, b in spans]


def plan_auto_tones(gp, specs, args, audio_path, log=print, pad=0.0, guitar_stem=None):
    """specs: [{"index", "arr"}] for every track going into the build. Writes
    each guitar part's chart once (to see how it's played and where its solos
    are), measures the recording and lets tonematch choose. Returns
    {track_index: choice}; choice["solo_spans"] = [(start, end or None)] in
    chart time, choice["hinted"] = the tab named the sound itself."""
    if tonematch is None or not audio_path or not os.path.isfile(audio_path):
        return {}
    ff = _find_exe("ffmpeg")
    if not ff:
        return {}
    import tabfeat
    parts, spans, secs_by = [], {}, {}
    for sp in specs:
        ti, arr = sp["index"], sp["arr"]
        is_bass = ARR_KIND.get(arr) == "bass"
        erb = (not is_bass) and gp.track_kind(ti) == "bass"
        base = ARR_BONUS_BASE.get(arr, arr)
        part = "bass" if (is_bass or erb) else ("lead" if base == "Lead" else "rhythm")
        p = {"id": ti, "part": part, "tab": None, "hint": None, "has_solo": False}
        if part != "bass":
            name = " ".join((gp.tracks[ti].findtext("Name") or "").split())
            try:
                prog, snd = gp.gp_sound(ti)
            except Exception:
                prog, snd = None, ""
            p["hint"] = tonematch.hint_family(name, prog, snd)
            a = SimpleNamespace(**vars(args))
            a.arr, a.erb, a.tone_events, a.tone_names = base, erb, [], None
            try:
                xml = gp2rs.make_arrangement(gp, ti, a)[0]
                p["tab"] = tabfeat.features(xml)
                secs = tabfeat.sections(xml)
            except Exception as ex:
                log(f"  [tone] couldn't read track {ti} for the tone pick: {ex}")
                secs = []
            sol, i = [], 0
            while i < len(secs):
                if secs[i][0] == "solo":
                    j = i
                    while j + 1 < len(secs) and secs[j + 1][0] == "solo":
                        j += 1
                    sol.append((secs[i][1], secs[j + 1][1] if j + 1 < len(secs) else None))
                    i = j + 1
                else:
                    i += 1
            spans[ti] = sol
            secs_by[ti] = secs
            p["has_solo"] = bool(sol) and part == "lead"
        parts.append(p)
    song_vec = tonematch.song_features(audio_path, ff)
    res = tonematch.choose(parts, song_vec)
    for p in parts:
        if p["id"] in res:
            res[p["id"]]["solo_spans"] = spans.get(p["id"], []) if res[p["id"]].get("solo") else []
            res[p["id"]]["hinted"] = bool(p.get("hint"))
    # where the guitars' sound itself changes (clean verse / distorted chorus):
    # heard in the split recording, section by section
    if guitar_stem and notecheck is not None:
        try:
            _grit = notecheck.guitar_grit(guitar_stem)
            for p in parts:
                c = res.get(p["id"])
                if not c or p["part"] == "bass" or not c.get("alts"):
                    continue
                fam2, sp2 = _clean_dirty_spans(secs_by.get(p["id"], []), _grit, pad, c["family"])
                if fam2 and fam2 in c["alts"]:
                    c["alt"], c["alt_family"], c["alt_spans"] = c["alts"][fam2], fam2, sp2
        except Exception as _ge:
            log(f"  [tone] couldn't listen for clean/distorted changes: {_ge}")
    return res


def auto_tone_note(c):
    """One plain line about an automatic pick, for the log / Tone page."""
    lab = tonematch.FAMILY_LABEL.get(c["family"], c["family"].title())
    why = ("the tab names this sound" if c.get("hinted") else
           "matched to the recording" if c["family"] == "bass" else
           f"matched to the recording and the part, {round(100 * c['confidence'])}% sure")
    t = f"{lab} - from the official '{c['donor']}' ({tonematch.describe(c['main'])}; {why})"
    n = len(c.get("solo_spans") or [])
    if n:
        t += f", with its solo tone for {n} solo section{'s' if n != 1 else ''}"
    return t

# ── FIX 1: Missing helper functions (were called but never defined) ──────────

def sort_value(s):
    """Strip leading 'The '/'A ' for Rocksmith sort fields."""
    s = s.strip()
    for prefix in ("The ", "the ", "A ", "a "):
        if s.startswith(prefix):
            return s[len(prefix):]
    return s

def clean_title_for_api(s):
    """Remove clutter from GP title/artist strings before a YouTube search."""
    s = re.sub(r"\(.*?\)|\[.*?\]", "", s)
    s = re.sub(r"[^A-Za-z0-9 '&]+", " ", s)
    return " ".join(s.split()).strip()

def detect_gp_bpm(path):
    """
    Best-effort extraction of the initial tempo (BPM) from a Guitar Pro 7/8
    .gp file. GP7/8 files are zip archives containing a score.gpif XML where
    the MasterTrack lists Tempo automations as e.g. <Value>120 2</Value>.
    Returns a float BPM, or None if it can't be determined.
    """
    try:
        with zipfile.ZipFile(path) as z:
            gpif_name = next((n for n in z.namelist() if n.lower().endswith("score.gpif")), None)
            if not gpif_name:
                return None
            data = z.read(gpif_name)
        import xml.etree.ElementTree as ET
        root_el = ET.fromstring(data)
        for automation in root_el.iter("Automation"):
            type_el = automation.find("Type")
            if type_el is None or (type_el.text or "").strip() != "Tempo":
                continue
            val_el = automation.find("Value")
            if val_el is None or not (val_el.text or "").strip():
                continue
            parts = re.split(r"[,\s]+", val_el.text.strip())
            try:
                bpm = float(parts[0])
            except (ValueError, IndexError):
                continue
            if 20.0 <= bpm <= 400.0:
                return bpm
        return None
    except Exception:
        return None


def get_wav_duration(path):
    """Return duration of an audio file in seconds using ffmpeg, or None."""
    ff = _find_exe("ffmpeg")
    if not ff or not path or not os.path.exists(path):
        return None
    try:
        r = subprocess.run([ff, "-i", path], capture_output=True, text=True, errors="replace",
                           timeout=10, creationflags=CREATE_NO_WINDOW)
        m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
        if m:
            h, mi, s = m.groups()
            return int(h) * 3600 + int(mi) * 60 + float(s)
    except Exception:
        pass
    return None


def get_gp_content_duration(gp_path):
    """Length of the GP chart up to the LAST masterbar that contains actual
    notes — trailing empty bars (common in GP files) are ignored.
    Returns seconds, or None on failure."""
    try:
        gp = gp2rs.GPSong(gp_path)
        last_content_bar = -1
        for mi, mb in enumerate(gp.masterbars):
            bar_ids = (mb.findtext("Bars") or "").split()
            has_note = False
            for bar_id in bar_ids:
                if has_note: break
                bar_el = gp.bars.get(bar_id)
                if not bar_el: continue
                for vid in (bar_el.findtext("Voices") or "").split():
                    if has_note: break
                    voice_el = gp.voices.get(vid)
                    if not voice_el: continue
                    for bid in (voice_el.findtext("Beats") or "").split():
                        beat_el = gp.beats.get(bid)
                        if beat_el and (beat_el.findtext("Notes") or "").strip():
                            has_note = True
                            break
            if has_note:
                last_content_bar = mi

        if last_content_bar < 0:
            return None
        bar_times_list, _ = gp.bar_times(0.0, bpm_scale=1.0)
        if last_content_bar < len(bar_times_list):
            t_start, quarters, bpm = bar_times_list[last_content_bar]
            return t_start + quarters * 60.0 / bpm
        return None
    except Exception:
        return None


# ────────────────────────────────────────────────────────────────────────────

def _find_previous_release(o, log=print):
    """The project file (.rs2dlc) of an earlier release of this song that you
    made (RS Studio / GP2Rocksmith / your charter name), or None."""
    import glob, difflib
    def _n(s_): return re.sub(r"[^a-z0-9]", "", (s_ or "").lower())
    def _val(v): return (v or {}).get("Value", "") if isinstance(v, dict) else (v or "")
    want_t, want_a = _n(o.title), _n(o.artist)
    if not want_t:
        return None
    mine = {_n(getattr(o, "charter", "")), "gp2rocksmith", "rsstudio", ""}
    out_dir = os.path.abspath(o.out_dir or ".")
    dirs = [d for d in (getattr(o, "psarc_out", ""), o.out_dir) if d and os.path.isdir(d)]
    best = None
    seen = set()
    for d in dirs:
        for pat in ("*.rs2dlc", "*/*.rs2dlc", "*/*/*.rs2dlc"):
            for pth in glob.glob(os.path.join(d, pat))[:3000]:
                ap = os.path.abspath(pth)
                if ap in seen:
                    continue
                seen.add(ap)
                try:
                    with open(pth, encoding="utf-8-sig") as f_:
                        data = json.load(f_)
                except Exception:
                    continue
                if _n(_val(data.get("Title"))) != want_t:
                    continue
                a = _n(_val(data.get("ArtistName")))
                if a != want_a and difflib.SequenceMatcher(None, a, want_a).ratio() < 0.75:
                    continue
                own = ap.startswith(out_dir + os.sep) or _n(data.get("Author")) in mine
                if not own or not data.get("DLCKey"):
                    continue
                rank = (a == want_a, os.path.getmtime(pth))
                if best is None or rank > best[0]:
                    data["_path"] = pth
                    best = (rank, data)
    return best[1] if best else None


def _next_version(prev, want):
    """The version for a rebuild of a song that was already built as `prev`:
    one step up (1.3 -> 1.4), unless `want` is already higher than `prev`."""
    def key(v):
        m = re.fullmatch(r"\s*v?(\d+)(?:\.(\d+))?\s*", str(v or ""), re.I)
        return (int(m.group(1)), int(m.group(2) or 0)) if m else None
    kp, kw = key(prev), key(want)
    if kp is None:
        return want
    if kw is not None and kw > kp:
        return want
    return f"{kp[0]}.{kp[1] + 1}"


def _remove_old_versions(o, dirs, log=print):
    """Delete this song's .psarc files of any other version from `dirs`, so
    only the version just built is left ("Artist - Title - 1.3_p.psarc")."""
    def _san(s_): return re.sub(r'[\\/:*?"<>|]', "", str(s_)).strip()
    head = f"{_san(o.artist)} - {_san(o.title)} - ".lower()
    keep = str(getattr(o, "version", "") or "")
    gone, seen = [], set()
    for d in dirs:
        if not d or not os.path.isdir(d) or os.path.abspath(d).lower() in seen:
            continue
        seen.add(os.path.abspath(d).lower())
        for fn in os.listdir(d):
            low = fn.lower()
            if not low.startswith(head):
                continue
            m = re.fullmatch(r"(\d+(?:\.\d+)?)_[pm]\.psarc", low[len(head):])
            if not m or m.group(1) == keep:
                continue
            try:
                os.remove(os.path.join(d, fn))
                gone.append(fn)
            except Exception as e_:
                log(f"  [update] couldn't delete the old {fn}: {e_}")
    if gone:
        log(f"  [update] deleted the previous version: {', '.join(sorted(gone))}")
    return gone


def _reuse_release_ids(project, prev, log=print):
    """Give the new build's arrangements the IDs of the earlier release's
    matching ones (same type, in order), so players' scores carry over."""
    def _fields(a):
        f = a.get("Fields") or [{}]
        return f[0] if f else {}
    old = {}
    for a in prev.get("Arrangements") or []:
        f = _fields(a)
        k = (a.get("Case"), f.get("Name"), f.get("RouteMask"), bool(f.get("BonusArr")))
        old.setdefault(k, []).append(f)
    n = 0
    for a in project.get("Arrangements") or []:
        f = _fields(a)
        k = (a.get("Case"), f.get("Name"), f.get("RouteMask"), bool(f.get("BonusArr")))
        if old.get(k):
            o_ = old[k].pop(0)
            for idk in ("MasterID", "PersistentID"):
                if o_.get(idk):
                    f[idk] = o_[idk]
            n += 1
    return n


def make_dlc_key(artist, title, charter=""):
    """Unique DLC key. With a charter name it starts with that signature, as the
    DLC Builder Guide recommends (e.g. "DellDaftPunkGetLucky"), so your build
    can't collide with someone else's chart of the same song."""
    sig = re.sub(r"[^A-Za-z0-9]", "", charter or "")[:12]
    key = (sig + re.sub(r"[^A-Za-z0-9]", "", (artist + title)))[:40]
    return key if (key and key[0].isalpha()) else "Song" + key

def _app_dir():
    """Directory that contains the running exe (or script in dev mode)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

def _get_tools_dir():
    """Returns (and creates) the tools/ folder next to the executable."""
    d = os.path.join(_app_dir(), "tools")
    os.makedirs(d, exist_ok=True)
    return d

def _find_exe(name):
    # 1. tools/ folder next to exe (always right location in both dev & frozen)
    tp = os.path.join(_app_dir(), "tools", f"{name}.exe")
    if os.path.exists(tp): return tp
    # 2. PATH
    p = shutil.which(name) or shutil.which(f"{name}.exe")
    if p: return p
    # 3. App directory itself (legacy location)
    lp = os.path.join(_app_dir(), f"{name}.exe")
    if os.path.exists(lp): return lp
    return None

def _probe_sample_rate(ffmpeg, path):
    try:
        r = subprocess.run([ffmpeg, "-i", path], capture_output=True, text=True, errors="replace", timeout=60, creationflags=CREATE_NO_WINDOW)
        m = re.search(r"(\d+)\s*Hz", (r.stderr or ""))
        return int(m.group(1)) if m else None
    except Exception: return None

# Lossy formats where a quoted "kb/s" actually reflects encoded quality. WAV/
# FLAC/AIFF are lossless containers — their raw PCM bitrate is meaningless as
# a quality signal, so they're never bitrate-checked.
_LOSSY_AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".webm"}
MIN_AUDIO_BITRATE_KBPS = 120  # CDLC community standard floor for source audio

def _probe_bitrate_kbps(ffmpeg, path):
    """Read the encoded bitrate ffmpeg reports for the (first) audio stream."""
    try:
        r = subprocess.run([ffmpeg, "-i", path], capture_output=True, text=True, errors="replace",
                           timeout=60, creationflags=CREATE_NO_WINDOW)
        # Prefer the per-stream rate ("Stream #0:0: Audio: ..., 128 kb/s") over
        # the overall container bitrate, which can include video/other streams.
        m = re.search(r"Stream #\d+:\d+.*?Audio:.*?(\d+)\s*kb/s", (r.stderr or ""))
        if not m:
            m = re.search(r"bitrate:\s*(\d+)\s*kb/s", (r.stderr or ""))
        return int(m.group(1)) if m else None
    except Exception:
        return None

def check_audio_quality(audio_path, log=print):
    """Warn (don't block) when a lossy source is below the CDLC community's
    120kbps floor — per the guide, low source quality is audible after the
    OGG/WEM re-encode even though RS Studio's own pipeline can't fix it."""
    try:
        ext = os.path.splitext(audio_path)[1].lower()
        if ext not in _LOSSY_AUDIO_EXTS:
            return None
        ff = _find_exe("ffmpeg")
        if not ff:
            return None
        kbps = _probe_bitrate_kbps(ff, audio_path)
        if kbps is not None and kbps < MIN_AUDIO_BITRATE_KBPS:
            log(f"  [audio] ⚠ Source audio is ~{kbps}kbps — below the "
                f"{MIN_AUDIO_BITRATE_KBPS}kbps CDLC quality floor. It'll still "
                f"build, but expect audible compression artifacts after the "
                f"OGG/WEM re-encode. Try a higher-quality source if you can.")
        return kbps
    except Exception:
        return None

# CustomsForge charting standard: 10s of lead-in silence + ~2s tail silence.
LEAD_SILENCE = 10.0   # fixed audio silence before the song (also covers count-in)
TAIL_SILENCE = 2.0    # silence padded onto the end of the track
COUNT_IN_MEASURES = 2 # empty measures before bar 1 (CF: "2 empty measures before the audio starts")


def ensure_wav(audio_path, dest_dir, log, leadin=0.0, tail=0.0):
    ff = _find_exe("ffmpeg")
    ext = os.path.splitext(audio_path)[1].lower()
    rate = _probe_sample_rate(ff, audio_path) if ff else None
    if ext == ".wav" and rate == 48000 and leadin <= 0 and tail <= 0: return audio_path
    if not ff: raise ValueError("Requires ffmpeg.exe for audio normalization.")
    out = os.path.join(dest_dir, os.path.splitext(os.path.basename(audio_path))[0] + "_48k.wav")
    delay_ms = int(round(max(0.0, leadin) * 1000))
    # Only ADD silence. The Sync page times everything (track offset, lyrics,
    # tone changes) against the untouched audio file, so trimming its leading
    # silence here shifted the whole song early in game relative to what you
    # lined up - one of the reasons tabs and lyrics never quite matched.
    chain = []
    if delay_ms > 0:
        chain.append(f"adelay={delay_ms}|{delay_ms}")
    if tail and tail > 0:
        chain.append(f"apad=pad_dur={tail}")
    chain.append("aresample=resampler=soxr")
    af = ",".join(chain)
    r = subprocess.run([ff, "-y", "-i", audio_path, "-ar", "48000", "-ac", "2", "-sample_fmt", "s16", "-af", af, out], capture_output=True, text=True, errors="replace", timeout=300, creationflags=CREATE_NO_WINDOW)
    if r.returncode != 0 or not os.path.exists(out):
        chain2 = []
        if delay_ms > 0:
            chain2.append(f"adelay={delay_ms}|{delay_ms}")
        if tail and tail > 0:
            chain2.append(f"apad=pad_dur={tail}")
        af2 = ",".join(chain2) if chain2 else "anull"
        subprocess.run([ff, "-y", "-i", audio_path, "-ar", "48000", "-ac", "2", "-sample_fmt", "s16", "-af", af2, out], capture_output=True, creationflags=CREATE_NO_WINDOW)
    return out

def _auto_volume(audio_path, log=print, start=None, dur=None):
    """Match DLC Builder's auto-volume: BS.1770 integrated loudness with a -16 LUFS
    reference -> volume = round(-16 - I, 1). Measured via ffmpeg's ebur128 filter.
    start/dur measure just one stretch (used for the preview clip)."""
    ff = _find_exe("ffmpeg")
    if not (ff and audio_path and os.path.isfile(audio_path)):
        return None
    try:
        _seek = (["-ss", f"{start:.3f}", "-t", f"{dur:.3f}"] if start is not None and dur else [])
        r = subprocess.run([ff, "-hide_banner", "-nostats", *_seek, "-i", audio_path,
                            "-af", "ebur128", "-f", "null", "-"],
                           capture_output=True, text=True, errors="replace", timeout=300,
                           creationflags=CREATE_NO_WINDOW)
        out = (r.stderr or "") + (r.stdout or "")
        import re as _rev
        vals = _rev.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", out)  # last = integrated summary
        if not vals:
            return None
        I = float(vals[-1])
        if I <= -70:                      # silence / unmeasurable
            return None
        vol = round(-16.0 - I, 1)
        log(f"  [volume] auto: integrated={I:.1f} LUFS -> volume={vol} dB")
        return vol
    except Exception as e:
        log(f"  [volume] auto-volume failed: {e}")
        return None


def _pick_clean_audio(json_lines, target_dur=None, search_title=None, search_artist=None):
    """From yt-dlp --dump-json candidate lines, pick the best audio source.

    Three factors: (1) cleanliness — avoid official music videos / live /
    remixes whose intro SFX & crowd noise wreck transcription and sync;
    prefer Topic / official-audio / lyric / visualizer uploads. (2) LENGTH
    MATCH — when `target_dur` (the GP tab's content length in seconds) is
    given, strongly prefer the candidate whose duration is closest, since
    Songsterr tabs are timed to a specific master recording and the
    closest-length upload is usually the right one (no end-stretching
    needed). (3) TITLE RELEVANCE — when `search_title`/`search_artist` are
    given, heavily penalize candidates whose title doesn't actually look like
    the requested song. This matters because the "lyric video" bonus below is
    large enough that a wrong song by the right artist which happens to be
    labeled a lyric video could otherwise outscore a correct-but-plainer
    upload of the real song."""
    BAD = ("official video", "official music video", "music video", "m/v", "official mv",
           "video oficial", "vídeo oficial", "videoclip", "video musical", "musica oficial",
           "(live", "live at", "live in", "live performance", "performance",
           "en vivo", "en directo", "reaction", " cover", "remix", "sped up", "slowed",
           "nightcore", "8d audio", "fan made", "amv", "trailer", "behind the scenes")
    _STOPWORDS = {"a", "an", "the", "of", "and", "to", "in", "on"}
    def _title_words(s):
        s = re.sub(r"[^a-z0-9 ]", "", (s or "").lower())
        return [w for w in s.split() if w not in _STOPWORDS and len(w) > 1]
    def _title_relevance(cand_title):
        """Fraction of the search title's real words found in the candidate
        title. Word-containment rather than whole-string similarity ratio —
        a plain ratio() gets diluted by uploader tags/suffixes ("Official
        Lyric Video" etc.) enough that even a totally wrong song can score
        ~0.35-0.4 against a short search title, which isn't a low enough
        signal to reliably catch. Containment doesn't have that problem:
        either the song's actual title words are in there or they aren't."""
        sw = _title_words(search_title)
        if not sw:
            return None
        cw = set(_title_words(cand_title))
        hits = sum(1 for w in sw if w in cw or any(w.startswith(c) or c.startswith(w) for c in cw))
        return hits / len(sw)
    best, best_sc = None, None
    for i, ln in enumerate(json_lines):
        try:
            d = json.loads(ln)
        except Exception:
            continue
        chan = (str(d.get("uploader", "")) + " " + str(d.get("channel", ""))).lower()
        cand_title = str(d.get("title", ""))
        hay = (cand_title + " " + chan).lower()
        sc = 0.0
        if "lyric" in hay or "letra" in hay:   # LYRIC VIDEO (incl. Spanish "letra"/"con letra")
            sc += 4
        if "visualizer" in hay:
            sc += 5
        if "topic" in chan:              # "Artist - Topic" = the label's album master:
            sc += 10                     # best quality, no video intro/outro to throw off sync
        for g in ("official audio", "audio)", "audio]", " audio", "provided to youtube"):
            if g in hay:
                sc += 2
        for b in BAD:
            if b in hay:
                sc -= 5
        # Title relevance: a wrong song shouldn't be able to win just because
        # it's tagged "lyric video" and the real song isn't — the title still
        # has to actually resemble what was searched for.
        rel = _title_relevance(cand_title)
        if rel is not None:
            if rel < 0.5:
                sc -= 20       # missing over half the real title's words — different song
            elif rel < 1.0:
                sc -= 6        # partial/truncated title match
        # Length match against the GP tab — the strongest single signal when
        # available. Closest duration wins; far-off lengths are penalised.
        if target_dur and target_dur > 0:
            try:
                cd = float(d.get("duration") or 0)
            except Exception:
                cd = 0.0
            if cd > 0:
                diff = abs(cd - target_dur)
                if diff <= 3:    sc += 9
                elif diff <= 6:  sc += 6
                elif diff <= 12: sc += 3
                elif diff <= 25: sc += 0
                else:            sc -= min(8.0, diff / 15.0)
        sc -= i * 0.1                     # tie-break toward higher-ranked hits
        if best_sc is None or sc > best_sc:
            best_sc, best = sc, d
    if best is None:
        for ln in json_lines:
            try:
                return json.loads(ln)
            except Exception:
                continue
        raise Exception("No parseable video data.")
    return best


def itunes_metadata(artist, title, timeout=10):
    """Authoritative song metadata from the keyless iTunes Search API.

    Returns {title, artist, album, year, art_url} for the best scored match,
    or {} on a miss. Mirrors the proven flow: YouTube for audio, iTunes for the
    real title/artist/album/year (which then feeds a clean lyrics lookup)."""
    import urllib.request as _ur, urllib.parse as _up, json as _j, re as _re
    def _norm(s): return _re.sub(r"[^a-z0-9]+", "", (s or "").lower())
    def _clean(s): return _re.sub(r"^[^a-zA-Z0-9]+|[^a-zA-Z0-9]+$", "", s or "").strip()
    def _core(s):
        # the title without "(feat. X)" / "(Remastered)" / "- Live" parts
        s2 = _re.sub(r"\s*[(\[][^)\]]*[)\]]", "", s or "")
        return _norm(_re.split(r"\s+[-\u2013]\s+", s2)[0]) or _norm(s)
    def _title_same(a, b):
        x, y = _core(a), _core(b)
        if not x or not y:
            return False
        if x == y:
            return True
        return (x in y or y in x) and min(len(x), len(y)) >= 0.6 * max(len(x), len(y))
    st, sa = _clean(title), _clean(artist)
    if not st and not sa:
        return {}
    tl, al = _norm(title), _norm(artist)
    term = _up.quote(f"{sa} {st}".strip())
    url = f"https://itunes.apple.com/search?term={term}&entity=song&limit=15"
    try:
        req = _ur.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with _ur.urlopen(req, timeout=timeout) as r:
            data = _j.loads(r.read().decode("utf-8"))
    except Exception:
        return {}
    best = None
    for res in data.get("results", []):
        tn, an = _norm(res.get("trackName", "")), _norm(res.get("artistName", ""))
        # The title has to match: a result by the same artist but a different
        # song (searching "CoDa" gave "Hollywood On Fire") renamed the song,
        # and its album, year and cover were wrong too.
        if not (tl and _title_same(res.get("trackName", ""), title)):
            continue
        artist_ok = bool(al) and (al in an or (len(an) >= 4 and an in al))
        rank = (2 if artist_ok else 1) + (0.5 if _core(res.get("trackName", "")) == _core(title) else 0.0)
        if best is None or rank > best[0]:
            best = (rank, res)
    if not best:
        return {}
    score, res = (2 if best[0] >= 2 else 1), best[1]
    album = _re.sub(
        r"\s*[\-\(]\s*(Single|EP|Live|Acoustic|Deluxe(\s+Edition)?|"
        r"Remastered?(\s+Edition)?|\d{4}\s+Remaster)[\)\s]*$",
        "", res.get("collectionName", ""), flags=_re.IGNORECASE).strip()
    art = (res.get("artworkUrl100", "")
           .replace("100x100bb", "600x600bb").replace("100x100", "600x600"))
    return {
        "title":   res.get("trackName", "").strip(),
        "artist":  res.get("artistName", "").strip(),
        "album":   album,
        "year":    str(res.get("releaseDate", ""))[:4],
        "art_url": art,
        # 2 = both title+artist substring-matched the query, 1 = title only.
        # The caller uses this so it doesn't second-guess an already-confident
        # iTunes match using a noisy YouTube-parsed seed string.
        "match_score": score,
    }


_SPOTIFY_PICK = {}     # the Spotify track this project is using (a pasted link / the search's pick)


def _with_wiki_art(m, log=print):
    """Album art from Wikipedia first (what CustomsForge asks for)."""
    if not m:
        return m
    try:
        import wiki_art
        url, page = wiki_art.cover(m.get("artist"), m.get("album"), m.get("title"))
        if url:
            m["art_url_alt"] = m.get("art_url", "")
            m["art_url"], m["art_page"] = url, page
            log(f"  [art] cover from Wikipedia: {page}")
    except Exception:
        pass
    return m


def song_info(artist, title, log=print):
    """Real title / artist / album / year / cover (and length) for a song:
    from Spotify when it's connected (it knows far more songs, and a pasted
    Spotify link decides), otherwise from iTunes. Covers come from Wikipedia
    when it has the album. {} when nothing finds the song."""
    if spotify_meta is not None and spotify_meta.connected(load_settings):
        p = _SPOTIFY_PICK
        if p and (p.get("_from_link") or spotify_meta.title_matches(p.get("title", ""), title or p.get("title", ""))):
            return _with_wiki_art(dict(p), log)
        try:
            m = spotify_meta.lookup(artist, title, load_settings, save_settings, log=log)
        except Exception as e:
            m = {}
            log(f"  [spotify] lookup failed: {e}")
        if m:
            _SPOTIFY_PICK.clear(); _SPOTIFY_PICK.update(m)
            return _with_wiki_art(m, log)
        log("  [spotify] not on Spotify - trying iTunes")
    m = itunes_metadata(artist, title) or {}
    if m:
        m.setdefault("source", "iTunes")
    return _with_wiki_art(m, log)


def _find_rsddc(o=None):
    """Locate RSDDC_Build2.exe (our DLC Builder-based packer). Returns path or None."""
    cands = []
    if o is not None and getattr(o, "rsddc_path", ""):
        cands.append(o.rsddc_path)
    # Search every plausible base. IMPORTANT: when frozen, __file__ lives inside
    # the PyInstaller temp bundle, NOT next to the .exe — so include the exe's
    # own folder and its parent (RSDDC_Build2 usually sits next to / above dist).
    bases = []
    try:
        bases.append(_get_tools_dir())
    except Exception:
        pass
    try:
        bases.append(os.path.dirname(os.path.abspath(sys.argv[0])))
    except Exception:
        pass
    if getattr(sys, "frozen", False):
        bases.append(os.path.dirname(sys.executable))
        bases.append(os.path.dirname(os.path.dirname(sys.executable)))
    try:
        bases.append(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass
    bases.append(os.getcwd())
    for b in bases:
        if not b:
            continue
        cands += [os.path.join(b, "RSDDC_Build2.exe"),
                  os.path.join(b, "RSDDC_Build2", "RSDDC_Build2.exe"),
                  os.path.join(b, "tools", "RSDDC_Build2", "RSDDC_Build2.exe")]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def _run_rsddc(exe, proj_path, proj_dir, key, result, log, platform="pc", author=""):
    """Run RSDDC_Build2.exe on a .rs2dlc for one platform; return True if its
    .psarc was produced."""
    # --ml: DLC Builder's ML model for DD level counts - the DLC Builder Guide
    # recommends it over "Simple" (fewer crashes in Score Attack / Riff Repeater).
    # It needs MLModel.zip next to the packer; without it every build would fail.
    cmd = [exe, proj_path]
    if os.path.isfile(os.path.join(os.path.dirname(exe), "MLModel.zip")):
        cmd.append("--ml")
    else:
        log("  [psarc] MLModel.zip missing next to RSDDC_Build2 - using Simple DD level counts.")
    if author:
        cmd += ["--author", author]
    if platform == "mac":
        cmd += ["--platform", "mac"]
    log(f"  [psarc] RSDDC_Build2 ({platform}): \"{os.path.basename(proj_path)}\"")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", cwd=proj_dir,
                           creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        log(f"  [psarc] RSDDC_Build2 error: {e}")
        return False
    for line in (r.stdout or "").splitlines():
        if line.strip():
            log(f"  [rsddc] {line.rstrip()}")
    for line in (r.stderr or "").splitlines():
        if line.strip():
            log(f"  [rsddc:err] {line.rstrip()}")
    suf = "_m.psarc" if platform == "mac" else "_p.psarc"
    p = os.path.join(proj_dir, f"{key}{suf}")
    if os.path.isfile(p):
        result["psarc_mac" if platform == "mac" else "psarc"] = p
        log(f"  [psarc] BUILT via RSDDC_Build2: {os.path.basename(p)}")
        return True
    log(f"  [psarc] RSDDC_Build2 ({platform}) produced no .psarc (rc={r.returncode}).")
    return False


def _try_rsddc_build(o, project, proj_path, proj_dir, key, audio_path, audio_rel, result, log,
                     preview_start=30.0):
    """Build the .psarc with RSDDC_Build2. Ensures the audio is a .wem and the
    .rs2dlc points at it (the tool does no audio conversion on its own).
    Returns True on success, False on failure (failure reason is always logged
    — there's no fallback packer anymore, so this is the only build path)."""
    exe = _find_rsddc(o)
    if not exe:
        log("  [psarc] RSDDC_Build2.exe not found — PSARC not built.")
        log("  [psarc] Expected at tools/RSDDC_Build2/RSDDC_Build2.exe next to the app "
            "(or RSDDC_Build2.exe / RSDDC_Build2/RSDDC_Build2.exe). Re-run the app's "
            "auto-setup or reinstall it if it's missing.")
        return False
    log(f"  [psarc] Using RSDDC_Build2 (DLC Builder packer + DD): {exe}")
    wem_rel = audio_rel
    if audio_rel and not audio_rel.lower().endswith(".wem"):
        # Try to pre-make a .wem (needs CST's Wwise template). If that's not
        # available, DON'T bail — RSDDC_Build2 bundles Rocksmith2014.Conversion
        # and converts the WAV itself, so just leave the project pointing at the
        # .wav and let the packer handle it.
        converted = False
        if wwise_convert is not None:
            try:
                dest_wem = os.path.join(proj_dir, os.path.splitext(audio_rel)[0] + ".wem")
                wem, prev = wwise_convert.wav_to_wem(
                    os.path.join(proj_dir, audio_rel), dest_wem, work_root=proj_dir,
                    ffmpeg=_find_exe("ffmpeg"), log=log, preview_start=preview_start)
                wem_rel = os.path.basename(wem)
                project["AudioFile"]["Path"] = wem_rel
                project["AudioPreviewFile"]["Path"] = os.path.basename(prev)
                with open(proj_path, "w", encoding="utf-8") as f:
                    json.dump(project, f, indent=2)
                converted = True
            except Exception as e:
                log(f"  [psarc] Wwise→wem unavailable ({e}).")
        if not converted:
            log("  [psarc] Letting RSDDC_Build2 convert the WAV internally "
                "(no CST Wwise template needed).")
            # project already references the .wav (audio_rel) — leave it as-is
    _author = (getattr(o, "charter", "") or "").strip()
    ok = _run_rsddc(exe, proj_path, proj_dir, key, result, log, "pc", _author)
    if ok and getattr(o, "build_mac", True):
        # CF encourages a Mac _m.psarc too; build it from the same project.
        _run_rsddc(exe, proj_path, proj_dir, key, result, log, "mac", _author)
    return ok


def _chart_vocals(o, gp, _chart_lead, _pad, bpm_scale, log=print):
    """The song's lyrics as Rocksmith vocals XML (or None) and their plain
    text - shared by the build and the Chart Editor, so both see the same
    lyric lines when sections are named."""
    _vxml = None
    _voc_source_text = None     # plain lyric text, for custom-font detection
    # Prefer lyrics EMBEDDED in the .gp — Official tabs carry them already timed
    # to the beats, so no fetch / Whisper-align / manual drag is needed.
    try:
        _emb = gp2rs.gp_lyrics_to_vocals(gp, _chart_lead, bpm_scale=bpm_scale)
    except Exception as _ee:
        _emb = None
        log(f"  [vocals] embedded-lyric read failed: {_ee}")
    if _emb:
        _vxml = _emb
        log("  [vocals] Using lyrics embedded in the GP (beat-aligned).")
        try:
            _ti_e, _lines_e = gp2rs.gp_embedded_lyrics(gp)
            _voc_source_text = "\n".join(t for _o, t in _lines_e)
        except Exception:
            _voc_source_text = None
    elif o.lyrics_path:
        _lrc_off = getattr(o, "lrc_offset", 0.0)
        # Prefer .lrc over .txt — Whisper may have finished after vars_ was snapshotted
        _eff_lyrics = o.lyrics_path
        if not _eff_lyrics.lower().endswith(".lrc"):
            _adj_lrc = os.path.splitext(_eff_lyrics)[0] + ".lrc"
            if os.path.isfile(_adj_lrc):
                _eff_lyrics = _adj_lrc
                log(f"  [vocals] Using adjacent LRC: {os.path.basename(_adj_lrc)}")
        if _eff_lyrics.lower().endswith(".lrc"):
            if gp2rs.lrc_is_beat_relative(_eff_lyrics):
                # pdf2gp's .lrc, or lyrics lined up with the tab's vocal melody:
                # timed from the tab (bar 1 = 0)
                log("  [vocals] Lyrics are timed from the tab - placing them from bar 1.")
                _wt_b = None
                _wt_bp = os.path.splitext(_eff_lyrics)[0] + ".wordtimes.json"
                if os.path.isfile(_wt_bp):
                    try:
                        with open(_wt_bp, encoding="utf-8") as _wf:
                            _wt_b = json.load(_wf)
                        log("  [vocals] Using word-by-word timing from the tab's vocal melody.")
                    except Exception:
                        _wt_b = None
                _vxml = gp2rs.lrc_to_vocals(_eff_lyrics, _chart_lead, lrc_offset=_lrc_off,
                                            time_scale=1.0 / (bpm_scale or 1.0), word_times=_wt_b)
            else:
                # lrclib / AI timestamps / Sync page: timed against the original
                # audio, so only the added silence applies - NOT the note offset
                # (adding it put every lyric late by the offset).
                # word-by-word timing from forced alignment, when lyric_sync made it
                _wt_path = os.path.splitext(_eff_lyrics)[0] + ".wordtimes.json"
                _wt = None
                if os.path.isfile(_wt_path):
                    try:
                        with open(_wt_path, encoding="utf-8") as _wf:
                            _wt = json.load(_wf)
                        log("  [vocals] Using word-by-word timing from the forced alignment.")
                    except Exception:
                        _wt = None
                _vxml = gp2rs.lrc_to_vocals(_eff_lyrics, _pad, lrc_offset=_lrc_off, word_times=_wt)
        else:
            _vxml = gp2rs.lyrics_txt_to_vocals(_eff_lyrics, gp, _chart_lead, bpm_scale=bpm_scale)
        try:
            with open(_eff_lyrics, "r", encoding="utf-8", errors="replace") as _vf:
                _voc_source_text = _vf.read()
        except Exception:
            _voc_source_text = None

    # CustomsForge lyric form, whatever the lyrics came from: capital at the
    # start of each line, no punctuation, words split into syllables, short lines
    if _vxml:
        try:
            _vxml = gp2rs.vocals_to_standard(_vxml)
        except Exception as _le:
            log(f"  [vocals] couldn't tidy the lyrics ({_le}) - using them as they are.")
    return _vxml, _voc_source_text


def _notecheck_dir():
    d = os.path.join(os.path.dirname(_config_path()), "notecheck")
    os.makedirs(d, exist_ok=True)
    return d


def _note_tracks(gp, o):
    """The parts being built, as the note check wants them."""
    out = []
    for t in o.tracks:
        if not t["include"] or t["arr"] == "Skip":
            continue
        out.append({"index": t["index"], "label": t["arr"],
                    "kind": "bass" if gp.track_kind(t["index"]) == "bass" else "guitar",
                    "strings": 4 if ARR_KIND.get(t["arr"]) == "bass" else 6})
    return out


_NOTE_LOCK = threading.Lock()
TEMPO_VERSION = 1


def _tab_gaps(o, gp, bar1, bpm, log):
    """patch_gaps_v1: tell where the recording plays but the tab rests (the
    tab is missing a part there - worth finding a fuller tab)."""
    if notecheck is None or not getattr(o, "audio_path", ""):
        return
    stems = notecheck.stems_ready(o.audio_path, _notecheck_dir())
    if not stems:
        return
    tracks = _note_tracks(gp, o)
    gaps = notecheck.played_rests(gp, tracks, stems, bar1, bpm)
    for kind, runs in gaps.items():
        if not runs:
            continue
        nbar = sum(b - a + 1 for a, b, _s, _e in runs)
        where = ", ".join((f"bar {a}" if a == b else f"bars {a}-{b}") +
                          f" ({int(s0) // 60}:{int(s0) % 60:02d})" for a, b, s0, _e in runs[:8])
        more = f" and {len(runs) - 8} more" if len(runs) > 8 else ""
        word = "guitar" if kind == "guitar" else "bass"
        log(f"  [tab] ⚠ the recording has {word} in {nbar} bar(s) where every {word} part of the tab "
            f"rests: {where}{more}. The tab is probably missing a part there - a fuller tab would chart it.")
    # patch_tabq_v1: is each part of this tab what the recording plays?
    try:
        for q in notecheck.tab_quality(gp, tracks, stems, bar1, bpm):
            pct = int(round(q["heard"] * 100))
            word = "bass" if q["kind"] == "bass" else "guitar"
            if q["verdict"] == "good":
                log(f"  [tab] ✓ {q['label']}: {pct}% of its notes are heard in the recording's {word} - a good match.")
            elif q["verdict"] == "key":
                d = q["best_shift"]
                log(f"  [tab] ⚠ {q['label']}: only {pct}% of its notes are heard in the recording's {word}, but "
                    f"{int(round(q['best'] * 100))}% would be {abs(d)} semitone(s) {'higher' if d > 0 else 'lower'}. "
                    f"The tab looks written in a different key or tuning than the recording (a capo, or a "
                    f"different version of the song).")
            elif q["verdict"] == "bad":
                log(f"  [tab] ⚠ {q['label']}: only {pct}% of its notes are heard in the recording's {word} - about "
                    f"what a random tab would get. This part isn't what the {word} plays on this recording "
                    f"(a different arrangement, or a bad tab). Look for a better tab for it.")
            else:
                log(f"  [tab] ? {q['label']}: {pct}% of its notes are heard in the recording's {word} - "
                    f"not a clear match. Worth a listen against the tab before trusting it.")
    except Exception as _qe:
        log(f"  [tab] quality check skipped: {_qe}")


FILL_PARTNER = {"Lead": "Rhythm", "Bonus Lead": "Bonus Rhythm"}


def _fill_source(o, trk, gp):
    """patch_fill_v1: the track whose notes fill the bars where this Lead part
    rests - the Rhythm part (Bonus Lead: the Bonus Rhythm part), when it's in
    the build and a guitar track (gp2rs also wants the same tuning and capo).
    None when switched off (o.fill_lead_rests = False)."""
    if getattr(o, "fill_lead_rests", True) is False:
        return None
    want = FILL_PARTNER.get(trk.get("arr"))
    if not want:
        return None
    # patch_fill2_v1: every rhythm guitar in the build can fill, best first -
    # the one that sounds like this lead (driven / clean), then its partner
    def _driven(i):
        try:
            return int(gp.tracks[i].findtext("GeneralMidi/Program") or 29) >= 29
        except Exception:
            return True
    mine = _driven(trk["index"])
    cands = []
    for t in getattr(o, "tracks", None) or []:
        if t.get("include") and t.get("arr") in ("Rhythm", "Bonus Rhythm") and t["index"] != trk["index"] \
                and gp.track_kind(t["index"]) == "guitar":
            cands.append((0 if _driven(t["index"]) == mine else 1, 0 if t.get("arr") == want else 1, t["index"]))
    if not cands:
        return None
    return [c[2] for c in sorted(cands)]


def recording_timing(o, gp, log=print, run=True):
    """patch_follow_v1: for a song not recorded to a click, where each bar of
    the tab starts in the recording (autosync.follow_tempo) - sets gp.warp and
    returns bar 1's time in the original audio, the build's new note offset.
    None (and gp keeps the steady tempo) when the steady line-up fits as well,
    when it's switched off (o.follow_tempo = False), or with no audio. Saved
    per audio + tab + line-up next to the note check's results; with
    run=False only a saved result is used."""
    if notecheck is None or getattr(o, "follow_tempo", True) is False:
        return None
    ap = getattr(o, "audio_path", "") or ""
    if not ap or not os.path.isfile(ap) or not os.path.isfile(o.gp_path):
        return None
    leadin = float(getattr(o, "leadin", 0) or 0)
    bpm = float(getattr(o, "bpm_factor", 1.0) or 1.0)
    idx = sorted({t["index"] for t in _note_tracks(gp, o)})
    if not idx:
        return None
    d = _notecheck_dir()
    p = os.path.join(d, "tempo_" + notecheck.audio_key(ap) + ".json")
    stamp = [TEMPO_VERSION, notecheck.tab_key(o.gp_path), round(leadin, 3), round(bpm, 5), idx]
    got = None
    try:
        with open(p, encoding="utf-8") as f:
            saved = json.load(f)
        if saved.get("stamp") == stamp:
            got = saved
    except Exception:
        got = None
    if got is None:
        if not run:
            return None
        import autosync
        with _NOTE_LOCK:
            stems = notecheck.ensure_stems(ap, d, _find_exe("ffmpeg"), log)
            if not stems or not stems.get("guitar") or not stems.get("bass"):
                return None
            r = autosync.follow_tempo([stems["guitar"], stems["bass"]], gp, idx, leadin, bpm,
                                      _find_exe("ffmpeg"), log=log)
        got = {"stamp": stamp, "bar1": r[0] if r else None, "warp": r[1] if r else None}
        try:
            os.makedirs(d, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(got, f)
        except Exception as _e:
            log(f"  [sync] couldn't save the bar timing: {_e}")
        if r:
            _w = r[1]
            _moves = [abs((r[0] + _w[i]) - (leadin + bt[0])) for i, bt in
                      enumerate(_steady_bars(gp, bpm))]
            log(f"  [sync] ✓ the band speeds up and slows down - every bar is placed where it's "
                f"played (up to {max(_moves):.2f}s from a steady tempo). Bar 1 at {r[0]:.3f}s.")
        else:
            log("  [sync] steady tempo - the line-up fits the whole song.")
    if not got.get("warp") or len(got["warp"]) != len(gp.masterbars) + 1:
        return None
    gp.warp = list(got["warp"])
    return float(got["bar1"])


def _steady_bars(gp, bpm):
    w = gp.warp
    gp.warp = None
    try:
        return gp.bar_times(0.0, bpm_scale=bpm)[0]
    finally:
        gp.warp = w


def note_check(o, log=print, gp=None, run=True):
    """What the recording says about the tab's notes: {track index: [fix]}.
    Saved per audio file + tab + line-up, so only the first time for a song
    takes minutes (the recording is split into instruments). With run=False
    only a saved result is returned (None when there is none). {} when the
    check can't run (no audio, or the listening engine isn't set up)."""
    if notecheck is None:
        return {} if run else None
    ap = getattr(o, "audio_path", "") or ""
    if not ap or not os.path.isfile(ap) or not os.path.isfile(o.gp_path):
        return {} if run else None
    if gp is None:
        gp = gp2rs.GPSong(o.gp_path)
        gp.tuning_shift = int(getattr(o, "tune_shift", 0) or 0)
    tracks = _note_tracks(gp, o)
    leadin = float(getattr(o, "leadin", 0) or 0)
    bpm = float(getattr(o, "bpm_factor", 1.0) or 1.0)
    d = _notecheck_dir()
    # listen where each bar is really played (a song without a click track)
    _extra = None
    try:
        _b1 = recording_timing(o, gp, log, run=run)
    except Exception as _te:
        _b1 = None
        log(f"  [sync] following the tempo skipped: {_te}")
    if _b1 is not None:
        leadin = _b1
        _extra = round(sum(gp.warp), 3)
    got = notecheck.cached_check(d, ap, o.gp_path, tracks, leadin, bpm, _extra)
    if got is not None or not run:
        return got
    with _NOTE_LOCK:                       # one separation at a time
        got = notecheck.cached_check(d, ap, o.gp_path, tracks, leadin, bpm, _extra)
        if got is not None:
            return got
        stems = notecheck.ensure_stems(ap, d, _find_exe("ffmpeg"), log)
        if not stems:
            return {}
        log("  [notes] Comparing the tab with the recording…")
        fixes = notecheck.check_song(gp, tracks, stems, leadin, bpm, log)
        try:
            notecheck.save_check(d, ap, o.gp_path, tracks, leadin, bpm, fixes, _extra)
        except Exception as _e:
            log(f"  [notes] couldn't save the result: {_e}")
        _n, _s = notecheck.summary(fixes)
        log(f"  [notes] ✓ {_n} change(s) from the recording" + (f", {_s} more suggestion(s)" if _s else "")
            + " - listed on the Editor page.")
        return fixes


def _sections_from_audio(o, _pad, lyric_lines, log=None):
    """For a tab with no section markers: where the singing is (when there are
    no timed lyrics) and how loud each stretch is, from the split recording -
    so the automatic sections can be told apart as verse / chorus. Returns
    (lyric_lines, loud function in chart time or None)."""
    if notecheck is None:
        return lyric_lines, None
    ap = getattr(o, "audio_path", "") or ""
    try:
        stems = notecheck.stems_ready(ap, _notecheck_dir()) if ap and os.path.isfile(ap) else None
        if not stems:
            return lyric_lines, None
        if not lyric_lines:
            lyric_lines = [(a + _pad, b + _pad, "") for a, b in notecheck.vocal_spans(stems["vocals"])]
            if lyric_lines and log:
                log("  [sections] no timed lyrics - using where the singing is in the recording to tell "
                    "verses from choruses.")
        _lv = notecheck.loudness(stems["guitar"])
        return lyric_lines, (lambda t0, t1: _lv(t0 - _pad, t1 - _pad))
    except Exception as _e:
        if log:
            log(f"  [sections] couldn't use the recording for section names: {_e}")
        return lyric_lines, None


def chart_review(o, log=None):
    """What the Chart Editor shows for the loaded tab: the song's sections
    (as the build would make them) and the automatic fixes for every part.
    {"sections": [(bar, time, name)], "bars", "bar_starts", "by_hand",
     "markers", "fixes": [{"id", "part", "bar", "time", "text", "on"}]}"""
    _log = log or (lambda *_a, **_k: None)
    gp = gp2rs.GPSong(o.gp_path)
    gp.tuning_shift = int(getattr(o, "tune_shift", 0) or 0)
    bpm_scale = float(getattr(o, "bpm_factor", 1.0) or 1.0)
    try:
        _b1 = recording_timing(o, gp, _log, run=False)
    except Exception:
        _b1 = None
    _pad, _chart_lead, _count_in = gp2rs.count_in_layout(
        gp, _b1 if _b1 is not None else float(getattr(o, "leadin", 0) or 0), bpm_scale,
        lead=LEAD_SILENCE, min_measures=COUNT_IN_MEASURES)
    try:
        _vxml, _txt = _chart_vocals(o, gp, _chart_lead, _pad, bpm_scale, lambda *_a, **_k: None)
    except Exception:
        _vxml = None
    _lines = gp2rs.vocals_lines(_vxml) if _vxml else []
    _lines, _loud = _sections_from_audio(o, _pad, _lines)
    out = {"sections": [], "fixes": [], "bars": 0, "bar_starts": [], "by_hand": False, "markers": 0,
           "pad": float(_pad or 0.0)}      # chart time - pad = time in the audio file
    try:
        _nf = note_check(o, _log, gp, run=False)
    except Exception:
        _nf = None
    out["notes"] = "done" if _nf is not None else "none"
    tracks = [t for t in o.tracks if t["include"] and t["arr"] != "Skip"]
    # the lead part first: its sections are the ones listed
    tracks.sort(key=lambda t: (ARR_KIND.get(t["arr"]) == "bass", ARR_BONUS_BASE.get(t["arr"], t["arr"]) != "Lead"))
    for k, trk in enumerate(tracks):
        arr = trk["arr"]
        is_bass = ARR_KIND.get(arr) == "bass"
        args = SimpleNamespace(arr=ARR_BONUS_BASE.get(arr, arr), leadin=_chart_lead, title="", artist="",
                               album="", year="", bpm_scale=bpm_scale, audio_duration=None,
                               count_in=_count_in, cent_offset=0.0, lyric_lines=_lines,
                               erb=(not is_bass) and gp.track_kind(trk["index"]) == "bass",
                               fhp_power_chords=getattr(o, "fhp_power_chords", ""),
                               section_overrides=getattr(o, "section_overrides", None),
                               fixes_off=getattr(o, "fixes_off", None),
                               fixes_on=getattr(o, "fixes_on", None), note_fixes=_nf or {},
                               section_loud=_loud, _review={})
        args.fill_from = _fill_source(o, trk, gp)
        try:
            gp2rs.make_arrangement(gp, trk["index"], args)
        except Exception as _e:
            _log(f"  [editor] couldn't read {arr}: {_e}")
            continue
        rev = args._review
        if not out["sections"] and rev.get("sections"):
            for _k2 in ("sections", "bars", "bar_starts", "by_hand", "markers"):
                out[_k2] = rev.get(_k2, out[_k2])
        elif rev.get("sections"):
            # a section the lead sits out takes its name from a part that plays it
            _nm = {b: n for b, _t, n in rev["sections"] if n != "noguitar"}
            out["sections"] = [(b, t, (_nm.get(b, n) if n == "noguitar" else n)) for b, t, n in out["sections"]]
        for f in rev.get("fixes", []):
            out["fixes"].append(dict(f, part=arr))
    return out


def build_project(o, log=print):
    # keep every line of this build, to save as build_log.txt with the chart
    _log_outer, _log_lines = log, []

    def log(msg="", *a, **k):
        try:
            _log_lines.append(str(msg))
        except Exception:
            pass
        return _log_outer(msg, *a, **k)
    gp = gp2rs.GPSong(o.gp_path)
    # A recording a half step (or more) away from how the tab is written:
    # every string is retuned by that much, frets stay the same.
    gp.tuning_shift = int(getattr(o, "tune_shift", 0) or 0)
    if gp.tuning_shift:
        log(f"  [tuning] strings shifted {gp.tuning_shift:+d} semitone(s) to match the recording")
    # CustomsForge posting guidelines (cf_check.py)
    _cf_feat, _cf_official = "", None
    try:
        import cf_check
        _v = cf_check.clean_version(getattr(o, "version", "1.0"))
        if _v is None:
            log(f"  [cf] ⚠ version '{getattr(o, 'version', '')}' isn't numbers with one period "
                "(like 1.0 or 2.1) - using 1.0")
            _v = "1.0"
        o.version = _v
        _t2, _rm, _cf_feat = cf_check.clean_title(o.title)
        if _rm and _t2:
            log(f"  [cf] title '{o.title}' -> '{_t2}' (CustomsForge: no {', '.join(_rm)} in the title"
                + (f"; '{_cf_feat}' goes in the Features field" if _cf_feat else "") + ")")
            o.title = _t2
        _cf_official = cf_check.official_match(o.artist, o.title)
        if _cf_official:
            log(f"  [cf] ⚠ '{_cf_official[0]} - {_cf_official[1]}' is an official Rocksmith song "
                f"({_cf_official[2]}). CustomsForge doesn't allow CDLC of official songs - fine for "
                "your own use, but don't upload it.")
    except Exception as _cfe:
        log(f"  [cf] checks skipped: {_cfe}")
    key = make_dlc_key(o.artist, o.title, getattr(o, "charter", ""))
    # An update of a song you already released keeps that release's DLC key
    # (and, below, its arrangement IDs): it then replaces the old one in game.
    _prev_release = None
    try:
        _prev_release = _find_previous_release(o, log)
        if _prev_release:
            _pver = str(_prev_release.get("Version") or "").strip()
            _nver = _next_version(_pver, getattr(o, "version", "1.0"))
            if _nver != getattr(o, "version", "1.0"):
                log(f"  [update] this song was already built as version {_pver}: "
                    f"this build is version {_nver}")
                o.version = _nver
            log(f"  [update] earlier release found: {os.path.basename(_prev_release['_path'])} "
                f"(version {_prev_release.get('Version') or '?'}) - keeping its DLC key "
                f"{_prev_release['DLCKey']} so version {getattr(o, 'version', '1.0')} replaces it in game")
            key = _prev_release["DLCKey"]
            _pv = lambda v: (v or {}).get("Value", "") if isinstance(v, dict) else (v or "")
            _pa, _pt = _pv(_prev_release.get("ArtistName")), _pv(_prev_release.get("Title"))
            if (_pa, _pt) != (o.artist, o.title):
                log(f"  [update] ⚠ the earlier release says '{_pa} - {_pt}', this build '{o.artist} - "
                    f"{o.title}' - keep the spelling the same as your CustomsForge entry")
    except Exception as _pe:
        log(f"  [update] earlier-release check skipped: {_pe}")
    _folder = getattr(o, "song_folder", "") or key
    proj_dir = os.path.join(o.out_dir, _folder)
    os.makedirs(proj_dir, exist_ok=True)
    log(f"Building Project: {proj_dir}")
    result = {"proj_dir": proj_dir, "psarc": None, "packer_failed": False, "packer_output": "",
              "version": getattr(o, "version", "1.0")}
    # CustomsForge timing standard: the first beat on the 10 s mark, empty
    # count-in measures before the music (2 by default), ~2 s of silence after.
    # The NOTE OFFSET field is where bar 1 falls in the ORIGINAL audio (what the
    # Sync page lines up), so the silence put in front of the audio is
    # whatever makes bar 1 land right after those count-in measures:
    #   _pad        silence added before the audio
    #   _chart_lead bar 1 in the padded audio (= _pad + offset)
    # Anything timed against the original audio (.lrc from lrclib / AI
    # timestamps / the Sync page, tone-change times) is shifted by _pad;
    # anything timed from the tab (notes, embedded lyrics) starts at _chart_lead.
    _offset = float(getattr(o, "leadin", 0) or 0)
    bpm_scale = float(getattr(o, "bpm_factor", 1.0) or 1.0)
    # a band that didn't play to a click: place every bar where it's played
    # (needs the split recording - the note check below uses the same split)
    try:
        _b1 = recording_timing(o, gp, log) if o.audio_path else None
    except Exception as _te:
        _b1 = None
        log(f"  [sync] following the tempo skipped: {_te}")
    if _b1 is not None:
        _offset = _b1
    _pad, _chart_lead, _count_in = gp2rs.count_in_layout(
        gp, _offset, bpm_scale, lead=LEAD_SILENCE, min_measures=COUNT_IN_MEASURES)
    log(f"  [timing] first beat at {LEAD_SILENCE:.0f}s, {_count_in} empty count-in "
        f"measures, bar 1 at {_chart_lead:.2f}s ({_pad:.2f}s of silence added before the audio)")
    if o.audio_path:
        check_audio_quality(o.audio_path, log)
        if (getattr(o, "audio_url", "") or "").strip():
            log("  [audio] Note: this audio came from a YouTube/web rip. CustomsForge asks for a decent "
                "audio file - ideally from the band's site or Bandcamp, but that isn't required. "
                "Check it's the full song and sounds clean.")
    audio_path = ensure_wav(o.audio_path, proj_dir, log, leadin=_pad, tail=TAIL_SILENCE) if o.audio_path else None

    # Auto volume (DLC Builder parity): measure the ORIGINAL audio's loudness and
    # set the Rocksmith volume to match ODLC, unless the user disabled it.
    _vol = float(o.volume)
    if getattr(o, "auto_volume", True) and o.audio_path:
        _av = _auto_volume(o.audio_path, log)
        if _av is not None:
            _vol = _av

    # Compare chart length to audio length using only bars that actually contain
    # notes (get_gp_content_duration ignores trailing empty bars).
    if o.audio_path and os.path.exists(o.audio_path):
        gp_dur  = get_gp_content_duration(o.gp_path)
        aud_dur = get_wav_duration(o.audio_path)
        if gp_dur and aud_dur and aud_dur > 1.0:
            _scale_note = f"BPM scale x{bpm_scale:.3f} applied" if bpm_scale != 1.0 else "no BPM scaling applied"
            log(f"  [sync] GP content={gp_dur:.1f}s  Audio={aud_dur:.1f}s  ({_scale_note})")

    arrangements, tones, used = [], [], set()
    # SongLength must match the audio the game plays - the PADDED file. (It used
    # to read the original file's length, ~12 s short, so the end of the song
    # was cut off in game whenever the tab ended before the recording did.)
    _audio_dur_for_xml = None
    if audio_path and os.path.exists(audio_path):
        _audio_dur_for_xml = get_wav_duration(audio_path)
    _vxml, _voc_source_text = _chart_vocals(o, gp, _chart_lead, _pad, bpm_scale, log)
    # Sung lines in chart time - used to name automatic sections (chorus =
    # lines that come back) when the tab has no section markers.
    _lyric_lines = gp2rs.vocals_lines(_vxml) if _vxml else []
    args = SimpleNamespace(arr="Lead", leadin=_chart_lead, title=o.title, artist=o.artist,
                           album=o.album, year=o.year, bpm_scale=bpm_scale,
                           audio_duration=_audio_dur_for_xml, count_in=_count_in,
                           cent_offset=1200.0 * math.log2(max(1.0, float(o.pitch or 440.0)) / 440.0),
                           lyric_lines=_lyric_lines,
                           fhp_power_chords=getattr(o, "fhp_power_chords", ""),
                           section_overrides=getattr(o, "section_overrides", None),
                           fixes_off=getattr(o, "fixes_off", None),
                           fixes_on=getattr(o, "fixes_on", None))
    # the tab against the recording (notecheck.py): wrong / missing / extra notes
    try:
        args.note_fixes = note_check(o, log, gp) if o.audio_path else {}
    except Exception as _ne:
        args.note_fixes = {}
        log(f"  [notes] check skipped: {_ne}")
    try:
        _tab_gaps(o, gp, _offset, bpm_scale, log)
    except Exception as _ge:
        log(f"  [tab] missing-part check skipped: {_ge}")
    try:
        args.lyric_lines, args.section_loud = _sections_from_audio(o, _pad, _lyric_lines, log)
    except Exception:
        args.section_loud = None
    if args.section_overrides:
        log(f"  [sections] using the {len(args.section_overrides)} sections set on the Editor page.")
    # Automatic tones for every track left on "Auto" (see plan_auto_tones).
    _auto_plan = {}
    _in_build = [t for t in o.tracks if t["include"] and t["arr"] != "Skip"]
    if any(t.get("tone_label") == TONE_AUTO for t in _in_build):
        try:
            _gst = None
            try:
                _gst = (notecheck.stems_ready(o.audio_path, _notecheck_dir()) or {}).get("guitar") \
                    if notecheck is not None else None
            except Exception:
                _gst = None
            _auto_plan = plan_auto_tones(gp, [{"index": t["index"], "arr": t["arr"]} for t in _in_build],
                                         args, o.audio_path, log, pad=_pad, guitar_stem=_gst)
        except Exception as _te:
            log(f"  [tone] automatic tone pick failed ({_te}) - using the standard presets.")
            _auto_plan = {}
    for trk in o.tracks:
        if not trk["include"] or trk["arr"] == "Skip": continue
        arr = trk["arr"]
        is_bonus = arr in ARR_BONUS_BASE
        is_bass  = (ARR_KIND.get(arr) == "bass")
        slug = _arr_slug(arr)
        # A bonus path charts as its base type (Rhythm/Lead), flagged bonus.
        args.arr = ARR_BONUS_BASE.get(arr, arr)
        # A bass TRACK on a guitar path = extended-range bass (Rocksmith Bass
        # Guide: 5/6-string bass goes on a Bonus Rhythm path, A220, negative values).
        _trk_kind = gp.track_kind(trk["index"])
        erb = (not is_bass) and _trk_kind == "bass"
        args.erb = erb
        _nstr = len(gp.tuning(trk["index"]))
        if is_bass and _trk_kind == "bass" and _nstr > 4:
            log(f"  [bass] {arr}: {_nstr}-string bass - notes on the extra low string(s) are "
                f"moved up an octave so this path plays on a 4-string. Add the same track as "
                f"'Bonus Rhythm' too for a full {_nstr}-string path.")
        tone_key = f"{key.lower()}_{slug}"
        _plan = _auto_plan.get(trk["index"]) if trk.get("tone_label") == TONE_AUTO else None
        if tone_key not in used:
            if _plan:
                t = json.loads(json.dumps(_plan["main"]))
                log(f"  [tone] {arr}: {auto_tone_note(_plan)}")
            else:
                _lbl = trk.get("tone_label")
                if _lbl not in TONE_PRESETS:
                    _lbl = fallback_preset(gp.tracks[trk["index"]].findtext("Name") or "", is_bass or erb)
                    if trk.get("tone_label") == TONE_AUTO:
                        log(f"  [tone] {arr}: no automatic pick (needs the audio) - using '{_lbl}'.")
                t = json.loads(json.dumps(TONE_PRESETS[_lbl]))
            t["Key"] = t["Name"] = tone_key
            tones.append(t)
            used.add(tone_key)

        # ── Tone changes: Rocksmith allows up to 4 named tones (slots A-D) on
        # top of the BaseTone (the one active when the song starts — it can
        # never be explicitly re-selected later, only switched AWAY from).
        # trk["tone_changes"] is [{"time": seconds, "tone_label": preset_name}],
        # entered on the Main tab. Slots are assigned in order of first
        # appearance so repeated switches to the same preset reuse one slot.
        _changes = sorted((trk.get("tone_changes") or []), key=lambda e: e["time"])
        _slot_labels = []
        for _ev in _changes:
            if _ev["tone_label"] not in _slot_labels:
                _slot_labels.append(_ev["tone_label"])
        if len(_slot_labels) > 4:
            log(f"  [tone] {arr}: {len(_slot_labels)} different tone-change presets, "
                f"Rocksmith only supports 4 — keeping the first 4 used "
                f"({', '.join(_slot_labels[:4])}), dropping the rest.")
            _slot_labels = _slot_labels[:4]
        _slot_keys = []
        for _si, _label in enumerate(_slot_labels):
            _skey = f"{tone_key}_{'abcd'[_si]}"
            if _skey not in used:
                _st = json.loads(json.dumps(TONE_PRESETS[_label]))
                _st["Key"] = _st["Name"] = _skey
                tones.append(_st)
                used.add(_skey)
            _slot_keys.append(_skey)
        # Tone-change times are entered as heard in the original audio -> shift
        # them by the silence added in front (they used to land ~10 s early).
        args.tone_events = [(_pad + _ev["time"], _slot_labels.index(_ev["tone_label"]))
                             for _ev in _changes if _ev["tone_label"] in _slot_labels]
        args.tone_names = (tone_key, list(_slot_keys))
        # Automatic solo tone: like the official songs, a Lead part switches to
        # its matching solo tone for each solo and back after it. Tone A is the
        # main tone itself (that's how Ubisoft sets it up) so it can be switched
        # back to. Manual tone changes, if any were added, win.
        if not _changes and _plan and _plan.get("solo") and _plan.get("solo_spans"):
            _solo_key = f"{tone_key}_solo"
            if _solo_key not in used:
                _st = json.loads(json.dumps(_plan["solo"]))
                _st["Key"] = _st["Name"] = _solo_key
                tones.append(_st)
                used.add(_solo_key)
            _slot_keys = [tone_key, _solo_key]
            args.tone_events = []
            for _s0, _s1 in _plan["solo_spans"]:
                args.tone_events.append((_s0, 1))
                if _s1 is not None:
                    args.tone_events.append((_s1, 0))
            args.tone_names = (tone_key, list(_slot_keys))
        # Automatic clean/distorted change: where the recording's guitars
        # plainly switch sound, the part switches to the nearest tone of that
        # kind and back (heard in the split recording).
        if not _changes and _plan and _plan.get("alt") and _plan.get("alt_spans"):
            _alt_key = f"{tone_key}_{_plan.get('alt_family', 'alt')}"
            if _alt_key not in used:
                _st = json.loads(json.dumps(_plan["alt"]))
                _st["Key"] = _st["Name"] = _alt_key
                tones.append(_st)
                used.add(_alt_key)
            if len(_slot_keys) < 2 or _slot_keys[0] != tone_key:
                _slot_keys = [tone_key]
                args.tone_events = []
            _slot_keys = list(_slot_keys) + [_alt_key]
            _ai = len(_slot_keys) - 1
            for _s0, _s1 in _plan["alt_spans"]:
                args.tone_events.append((_s0, _ai))
                if _s1 is not None:
                    args.tone_events.append((_s1, 0))
            args.tone_events = sorted(args.tone_events)
            args.tone_names = (tone_key, list(_slot_keys))
            log(f"  [tone] {arr}: the guitars turn {_plan.get('alt_family')} in {len(_plan['alt_spans'])} "
                "stretch(es) of the recording - tone changes added there.")

        args._review = {}
        args.fill_from = None if is_bass else _fill_source(o, trk, gp)
        xml, _, _, _ = gp2rs.make_arrangement(gp, trk["index"], args)
        if args.fill_from is not None:
            _fr = getattr(args, "fill_report", None)
            _partner = FILL_PARTNER.get(arr, "Rhythm")
            _many = isinstance(args.fill_from, (list, tuple)) and len(args.fill_from) > 1
            if _fr and _fr[1]:
                log(f"  [parts] {arr}: plays the {'rhythm guitars' if _many else _partner + ' part'} in the "
                    f"{_fr[0]} bar(s) where the lead guitar rests ({_fr[1]} notes), like CF staff charts.")
            elif _fr is None:
                log(f"  [parts] {arr}: the {'rhythm parts are' if _many else _partner + ' part is'} tuned "
                    f"differently - its rests stay empty.")
        for _fx in args._review.get("fixes", []):
            _ft = _fx["time"]
            if not _fx.get("sure", True) and not _fx.get("on"):
                continue                  # a suggestion nobody ticked
            _ft = max(0.0, _ft - _pad)        # time in the song, as on the Editor page
            if _fx.get("on"):
                log(f"  [fix] {arr}, bar {_fx['bar']} ({int(_ft) // 60}:{int(_ft) % 60:02d}): {_fx['text']}."
                    + ("" if result.get("_fix_hint") else
                       " (Untick a change on the Editor page to keep the tab as written.)"))
                result["_fix_hint"] = True
            else:
                log(f"  [fix] {arr}, bar {_fx['bar']}: left as written (switched off on the Editor page).")
        args._review = None
        _bare_tab_check(xml, args.arr, log)
        xml_name = f"{key}_{slug}.xml"
        xml_full = os.path.join(proj_dir, xml_name)
        with open(xml_full, "w", encoding="utf-8") as f: f.write(xml)
        tun, _ = gp.effective_tuning(trk["index"], 4 if is_bass else 6)
        offs = gp2rs.rs_tuning_offsets(tun, is_bass, erb)
        # Low-bass-tuning workaround (matches make_arrangement + DLC Builder): a
        # very low bass is raised an octave with TuningPitch dropped to 220 Hz.
        # Extended-range bass on a guitar path always plays at A220.
        _pitch_in = float(o.pitch) / 2.0 if erb else float(o.pitch)
        offs, _pitch = gp2rs.apply_low_bass_fix(offs, is_bass, _pitch_in)
        result.setdefault("xmls", []).append((xml_full, arr, is_bass, offs, _pitch))
        _arr_fields = {
            "XML": xml_name, "Name": ARR_ENUM[arr][0], "RouteMask": ARR_ENUM[arr][1],
            "ScrollSpeed": float(o.scroll_speed), "TuningPitch": _pitch,
            "Tuning": offs, "BaseTone": tone_key, "Tones": _slot_keys,
            "MasterID": random.randint(1, 2**31 - 1), "PersistentID": str(uuid.uuid4())
        }
        if is_bonus:
            _arr_fields["BonusArr"] = 1   # mark as a bonus (second same-type) path
        arrangements.append({"Case": "Instrumental", "Fields": [_arr_fields]})
    if _vxml:
        vname = f"{key}_vocals.xml"
        with open(os.path.join(proj_dir, vname), "w", encoding="utf-8") as f: f.write(_vxml)
        # Non-Latin lyrics (Japanese/Cyrillic/etc.) need a custom glyph atlas, or
        # they render blank in-game. Generate one and point the Vocals CustomFont
        # at it; the build packs it. Default lyrics.dds only covers Latin.
        _voc_fields = {"XML": vname, "Japanese": False,
                       "MasterID": random.randint(1, 2**31 - 1),
                       "PersistentID": str(uuid.uuid4())}
        try:
            import lyric_font as _lf
            # "lyric_font": true in the project file makes the song's own lyric
            # font for plain English lyrics too (tighter letter spacing than
            # Rocksmith's built-in font)
            if _voc_source_text and (_lf.needs_custom_font(gp2rs.normalize_lyric(_voc_source_text))
                                     or getattr(o, "lyric_font", False)):
                _plain = [ln.strip() for ln in gp2rs.normalize_lyric(_voc_source_text).splitlines() if ln.strip()]
                _res = _lf.generate(_plain, proj_dir, f"{key}_lyricfont", log)
                if _res:
                    # NOT marked "Japanese": Rocksmith only shows Japanese lyrics
                    # (JVocals) when that's switched on in its settings, so marking
                    # them made the lyrics vanish in game. A plain lyrics track can
                    # use a custom font just the same.
                    _voc_fields["Japanese"] = False
                    _voc_fields["CustomFont"] = os.path.basename(_res["dds"])
        except Exception as _fe:
            log(f"  [vocals] custom font generation skipped: {_fe}")
        arrangements.append({"Case": "Vocals", "Fields": [_voc_fields]})
        result["vocals_xml"] = (os.path.join(proj_dir, vname), _voc_fields.get("CustomFont"))
    audio_rel, preview_rel, art_rel = "", "", ""
    if audio_path:
        audio_rel = os.path.basename(audio_path)
        if os.path.abspath(audio_path) != os.path.abspath(os.path.join(proj_dir, audio_rel)): shutil.copy2(audio_path, os.path.join(proj_dir, audio_rel))
        if o.preview_path:
            preview_rel = os.path.basename(o.preview_path)
            if os.path.abspath(o.preview_path) != os.path.abspath(os.path.join(proj_dir, preview_rel)): shutil.copy2(o.preview_path, os.path.join(proj_dir, preview_rel))
    if o.art_path:
        art_rel = os.path.basename(o.art_path)
        if os.path.abspath(o.art_path) != os.path.abspath(os.path.join(proj_dir, art_rel)): shutil.copy2(o.art_path, os.path.join(proj_dir, art_rel))
    # Preview: DLC Builder Guide - start just before the chorus (or another
    # iconic part); its volume is measured on that clip, like DLC Builder does.
    _preview_start = None
    try:
        _bt_prev, _ = gp.bar_times(_chart_lead, bpm_scale=bpm_scale)
        for _i, _mb in enumerate(gp.masterbars):
            _sec = _mb.find("Section")
            if _sec is not None and gp2rs.map_section(_sec.findtext("Text")) == "chorus":
                _preview_start = max(0.0, _bt_prev[_i][0] - 0.5)
                break
    except Exception:
        _preview_start = None
    _total = _audio_dur_for_xml or 0.0
    if _preview_start is None:
        _preview_start = max(_chart_lead, _total * 0.33) if _total else 30.0
    if _total > 31.0:
        _preview_start = max(0.0, min(_preview_start, _total - 30.5))
    log(f"  [preview] preview clip starts at {_preview_start:.1f}s")
    _prev_vol = None
    if audio_path and getattr(o, "auto_volume", True):
        _prev_vol = _auto_volume(audio_path, lambda m: log(m.replace("[volume]", "[preview volume]")),
                                 start=_preview_start, dur=30.0)
    project = {
        "Version": getattr(o, "version", "1.0"), "DLCKey": key, "AppId": str(o.appid),
        "ArtistName": {"Value": o.artist, "SortValue": sort_value(o.artist)},
        "Title": {"Value": o.title, "SortValue": sort_value(o.title)},
        "AlbumName": {"Value": o.album, "SortValue": sort_value(o.album)},
        "Year": int(o.year) if str(o.year).isdigit() else 2026, "AlbumArtFile": art_rel,
        "AudioFile": {"Path": audio_rel, "Volume": _vol},
        "AudioPreviewFile": {"Path": preview_rel, "Volume": _prev_vol if _prev_vol is not None else _vol},
        "Arrangements": arrangements, "Tones": tones
    }
    # Like a project saved by DLC Builder: CustomsForge reads the upload page's
    # fields (and locks them) from this file, which new creators send with
    # every submission.
    _author = (getattr(o, "charter", "") or "").strip()
    if _author:
        project["Author"] = _author
    else:
        log("  [cf] ⚠ no charter name set (Main page, Advanced Packer Settings) - put your CustomsForge "
            "name there: it's the author in the CDLC and in the project file CustomsForge reads")
    if _audio_dur_for_xml:
        project["AudioFileLength"] = round(float(_audio_dur_for_xml), 3)
    project["IgnoredIssues"] = []
    if _prev_release:
        try:
            _nid = _reuse_release_ids(project, _prev_release, log)
            log(f"  [update] {_nid} arrangement(s) keep the earlier release's IDs (players keep their scores)")
        except Exception as _ie:
            log(f"  [update] keeping arrangement IDs skipped: {_ie}")
    proj_path = os.path.join(proj_dir, f"{key}.rs2dlc")
    with open(proj_path, "w", encoding="utf-8") as f: json.dump(project, f, indent=2)
    result["rs2dlc"] = proj_path
    # Same checks DLC Builder runs when it imports the XMLs ("Validate
    # Arrangements"). CustomsForge requires every reported issue to be fixed.
    try:
        import cdlc_check
        result["issues"] = cdlc_check.check_build(result.get("xmls", []),
                                                  result.get("vocals_xml"), log)
        # Charter's (the chart editor's) own rules on top of DLC Builder's
        try:
            result["charter"] = cdlc_check.charter_report(result.get("xmls", []), log)
        except Exception as _che:
            log(f"  [charter] check skipped: {_che}")
    except Exception as _ce:
        log(f"  [check] validation skipped: {_ce}")
    # CustomsForge charting standards (cf_standards.py): what a reviewer looks
    # at beyond DLC Builder's own check - sections, hand positions, chord
    # fingerings, slides, sustains, hand shapes, lyrics.
    try:
        import cf_standards
        _std = []
        for _xp, _lbl, _ib, _to, _tp in result.get("xmls", []):
            _fnd = cf_standards.check_arrangement(_xp, is_text=False)
            cf_standards.report(_fnd, log, _lbl)
            _std += [(_lbl,) + tuple(_x) for _x in _fnd]
        if result.get("vocals_xml"):
            with open(result["vocals_xml"][0], encoding="utf-8") as _vf2:
                _vtxt = _vf2.read()
            _fnd = cf_standards.check_vocals(_vtxt, syllables=gp2rs.lyric_syllable_counter(_vtxt), is_text=True)
            cf_standards.report(_fnd, log, "Lyrics")
            _std += [("Lyrics",) + tuple(_x) for _x in _fnd]
        result["standards"] = _std
        try:
            _nmark = sum(1 for _mb in gp.masterbars if _mb.find("Section") is not None)
        except Exception:
            _nmark = 99
        if _nmark < 3:
            log("  [standards] ⚠ This tab has no section markers (Intro, Verse, Chorus...), so the "
                "sections were worked out from the music. A reviewer checks that they follow the "
                "song - add the markers in Guitar Pro (or check the section list) before uploading.")
        log("  [standards] Not something the app can check: that the notes match the recording, "
            "and that the tones sound like the song.")
    except Exception as _se:
        log(f"  [standards] check skipped: {_se}")
    # Reference charts: compare with the charts in the 'examples' folder next
    # to the tab (or the song's "reference_charts" folder) - see reference_charts.py
    try:
        import reference_charts
        _rdir = reference_charts.find_folder(getattr(o, "gp_path", ""), getattr(o, "reference_dir", ""))
        if _rdir:
            _rprof = reference_charts.build_profile(_rdir, _find_rsddc(o), log)
            if _rprof and _rprof.get("parts"):
                result["reference"] = reference_charts.report(
                    [(_xp, _lbl) for _xp, _lbl, _ib, _to, _tp in result.get("xmls", [])],
                    _rprof, log, offset=float(_pad or 0.0))
        else:
            log("  [reference] no 'examples' folder next to the tab - put .psarc files of charts you "
                "trust there and every build is compared with them")
    except Exception as _rfe:
        log(f"  [reference] comparison skipped: {_rfe}")
    # Source-audio quality (lossy cut-off) - a plain note on the Log page.
    try:
        import cdlc_check as _cq
        _ffq = _find_exe("ffmpeg")
        if _ffq and o.audio_path and os.path.isfile(o.audio_path):
            log(_cq.audio_quality_note(o.audio_path, _ffq))
    except Exception as _qe:
        log(f"  [audio] quality check skipped: {_qe}")
    if getattr(o, "make_psarc", False):
        # RSDDC_Build2 (DLC Builder's packer) is the only build path — it
        # generates Dynamic Difficulty itself, so there's no separate DDC step
        # and nothing to fall back to. Failure reasons are logged inside
        # _try_rsddc_build / _run_rsddc so they're always visible here.
        _did_rsddc = _try_rsddc_build(o, project, proj_path, proj_dir, key,
                                      audio_path, audio_rel, result, log,
                                      preview_start=_preview_start)
        if not _did_rsddc:
            log("  [psarc] PSARC not built — see the [psarc]/[rsddc] lines above for why.")
            result["packer_failed"] = True

    # CF upload naming: rename outputs to "Artist - Song Title - Version" while
    # keeping the required _p.psarc / _m.psarc suffix.
    import re as _rn
    def _san(s): return _rn.sub(r'[\\/:*?"<>|]', "", str(s)).strip()
    _cf_base = f"{_san(o.artist)} - {_san(o.title)} - {getattr(o, 'version', '1.0')}"
    for _k, _suf in (("psarc", "_p.psarc"), ("psarc_mac", "_m.psarc")):
        _p = result.get(_k)
        if _p and os.path.isfile(_p):
            _np = os.path.join(os.path.dirname(_p), _cf_base + _suf)
            try:
                if os.path.abspath(_np) != os.path.abspath(_p):
                    if os.path.exists(_np):
                        os.remove(_np)
                    os.replace(_p, _np)
                    result[_k] = _np
                    log(f"  [psarc] renamed -> {os.path.basename(_np)}")
            except Exception as _re:
                log(f"  [psarc] rename failed: {_re}")

    # An update replaces the earlier version: once the new .psarc exists, the
    # old version's files go (this song's folder and the earlier build's).
    try:
        if result.get("psarc") and os.path.isfile(result["psarc"]) and not result.get("packer_failed"):
            _old_dirs = [proj_dir, os.path.dirname(result["psarc"])]
            if _prev_release and _prev_release.get("_path"):
                _old_dirs.append(os.path.dirname(_prev_release["_path"]))
            result["old_removed"] = _remove_old_versions(o, _old_dirs, log)
    except Exception as _oe:
        log(f"  [update] old-version cleanup skipped: {_oe}")

    # What CustomsForge's upload page asks for, gathered from this build
    try:
        import cf_check
        _std, _bstd = [40, 45, 50, 55, 59, 64], [28, 33, 38, 43]
        _tl = []
        for _x, _a, _isb, _offs, _ptch in result.get("xmls", []):
            _midi = [b_ + o_ for b_, o_ in zip(_bstd if _isb else _std, _offs)]
            _tn = gp2rs.tuning_name(_midi, _isb)
            _tl.append(f"{_a}: {_tn}" + (f" (A = {_ptch:g} Hz)" if abs(float(_ptch) - 440.0) > 0.01 else ""))
        _inc = [t_["index"] for t_ in o.tracks if t_.get("include") and t_.get("arr") != "Skip"]
        _capo = max([gp.capo(i_) for i_ in _inc] or [0])
        _whammy = any(b_.find(".//Property[@name='WhammyBar']") is not None for b_ in gp.beats.values())
        _56 = any(gp.track_kind(i_) == "bass" and len(gp.raw_tuning(i_)) > 4 for i_ in _inc)
        _dur = get_wav_duration(o.audio_path) if o.audio_path and os.path.isfile(o.audio_path) else None
        try:
            import wiki_art
            _art_link = wiki_art.cover(o.artist, o.album, o.title)[0] or ""
        except Exception:
            _art_link = ""
        _txt = cf_check.upload_info(o, gp, result, _dur, _cf_feat, _cf_official, _tl, _capo, _whammy, _56,
                                    art_link=_art_link)
        _ip = os.path.join(proj_dir, "CustomsForge upload info.txt")
        with open(_ip, "w", encoding="utf-8") as _f:
            _f.write(_txt)
        log(f"  [cf] upload page details written to {os.path.basename(_ip)}")
        log(f"  [cf] project file for the CustomsForge upload: {os.path.basename(proj_path)} "
            "(in the same folder - fix anything in DLC Builder and import it again)")
    except Exception as _ue:
        log(f"  [cf] upload info skipped: {_ue}")

    log(f"\nDONE. Project saved to {proj_dir}")
    try:
        import datetime as _dtl
        with open(os.path.join(proj_dir, "build_log.txt"), "w", encoding="utf-8") as _lf:
            _lf.write(f"RS Studio build - {_dtl.datetime.now():%Y-%m-%d %H:%M} - version "
                      f"{getattr(o, 'version', '')}\n\n" + "\n".join(_log_lines) + "\n")
    except Exception:
        pass
    return result


# ─── GUI ────────────────────────────────────────────────────────────────────


def _load_logo(size=80):
    """Load rs_studio.png from same dir as exe/script, return PhotoImage or None."""
    try:
        from PIL import Image, ImageTk
        import sys as _sys_l
        _base = os.path.dirname(getattr(_sys_l, "executable", __file__))
        _png = os.path.join(_base, "rs_studio.png")
        if not os.path.isfile(_png):
            _png = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rs_studio.png")
        if not os.path.isfile(_png):
            return None
        img = Image.open(_png).convert("RGBA")
        img = img.resize((size, size), Image.LANCZOS)
        return ImageTk.PhotoImage(img)
    except Exception:
        return None

def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk, colorchooser
    GlassButton = glass_ui.GlassButton if glass_ui is not None else tk.Button

    root = tk.Tk()
    root.title("RS STUDIO")
    root.minsize(1000, 700)
    try:
        root.state("zoomed")          # start maximised on Windows
    except Exception:
        pass

    # patch_errlog_v1: an error inside a click (opening a project, a button)
    # used to vanish - the exe has no console - so the click just did nothing.
    # Now it's written to 'RS Studio errors.log' next to the app and shown.
    def _error_log_path():
        return os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "RS Studio errors.log")

    def _record_error(where, exc, val, tb):
        import traceback as _tbx
        import datetime as _dtx
        text = "".join(_tbx.format_exception(exc, val, tb))
        try:
            with open(_error_log_path(), "a", encoding="utf-8") as _f:
                _f.write(f"\n=== {_dtx.datetime.now():%Y-%m-%d %H:%M:%S}  ({where})\n{text}")
        except Exception:
            pass
        return text

    def _tk_error(exc, val, tb):
        text = _record_error("window", exc, val, tb)
        try:
            messagebox.showerror("Something went wrong",
                                 f"{val}\n\nThe details are saved in 'RS Studio errors.log' next to the app.\n\n"
                                 + text[-900:])
        except Exception:
            pass
    root.report_callback_exception = _tk_error
    try:
        import threading as _thx
        _thx.excepthook = lambda a: _record_error("background", a.exc_type, a.exc_value, a.exc_traceback)
    except Exception:
        pass

    try:
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        ico = os.path.join(base, "rs_studio.ico")
        if sys.platform == "win32":
            import ctypes
            myappid = 'ynzie.rsstudio.app.final'
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(myappid)
        if os.path.exists(ico): root.iconbitmap(default=ico)
    except Exception: pass

    apply_ttk_theme(root, ttk)
    # Seamless top bar: paint the Windows title bar (and every dialog's) in the
    # app background colour, like ClipVault.
    if glass_ui is not None:
        glass_ui.style_all_windows(root, lambda: COL["bg"], lambda: COL["fg"])

    _install_fresh_paste(root)
    vars_ = {k: tk.StringVar() for k in ["gp", "lyrics", "audio", "preview_audio", "art", "out", "psarc_out", "title", "artist", "album", "year", "leadin", "volume", "audio_url", "appid", "scroll_speed", "pitch", "bpm", "bpm_factor", "lrc_offset", "charter", "tune_shift", "version"]}
    vars_["leadin"].set("0.0"); vars_["volume"].set("-8.0"); vars_["year"].set("2026"); vars_["bpm"].set("120"); vars_["bpm_factor"].set("1.000"); vars_["lrc_offset"].set("0.0")
    vars_["appid"].set("248750"); vars_["scroll_speed"].set("1.3"); vars_["pitch"].set("440.0"); vars_["tune_shift"].set("0")
    vars_["version"].set("1.0")
    # Status of the automatic tab-to-audio line-up (shown on Main + Sync pages)
    align_status_var = tk.StringVar(value="Found automatically once the tab and audio are loaded.")
    # Status of the automatic true-tuning check (DLC Output card + sidebar)
    tune_status_var = tk.StringVar(value="Tuning is checked against the recording automatically.")
    # Status of the automatic tone pick (sidebar + Tone page)
    tone_auto_var = tk.StringVar(value="")
    _tone_ctx = {}
    # Restore persisted paths from settings
    _s = load_settings()
    # Your own fixed settings, e.g. {"charter": "Ynzie"}: personal_defaults.json
    # next to RS Studio - never bundled into the .exe or committed to git.
    _personal = {}
    for _pd_dir in (_app_dir(), os.path.dirname(_app_dir())):
        try:
            with open(os.path.join(_pd_dir, "personal_defaults.json"), encoding="utf-8-sig") as _pf:
                _personal = json.load(_pf)
            break
        except Exception:
            continue
    for _k in ("out", "psarc_out", "appid", "scroll_speed", "volume", "charter"):
        if _s.get(_k): vars_[_k].set(_s[_k])
    # Default project folder to <exe dir>/RS Studio Projects if never set
    if not vars_["out"].get():
        _default_out = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "RS Studio Projects")
        os.makedirs(_default_out, exist_ok=True)
        vars_["out"].set(_default_out)

    for _pk_, _pv_ in (_personal or {}).items():
        if _pk_ in vars_ and str(_pv_).strip():
            vars_[_pk_].set(str(_pv_).strip())
    psarc_var = tk.BooleanVar(value=True)

    # Tools are downloaded on the startup screen (see _show_setup_screen below)

    track_rows = []; current_page = tk.StringVar(value="main")
    main_vid_state = {"process": None, "url": None, "thumb_obj": None}
    _gp_ref = [None]   # mutable slot so Sync Tuner can read the loaded GP object

    root.columnconfigure(1, weight=1); root.rowconfigure(0, weight=1)

    # ══════════════════════════════════════════════════════════════════════
    # DEPENDENCY MANAGER
    # ══════════════════════════════════════════════════════════════════════
    def ensure_dependencies_then_run(callback):
        """Run callback once all tools are ready. If still downloading, poll silently."""
        needed = ("ffmpeg", "ffplay", "yt-dlp")
        if all(_find_exe(t) for t in needed):
            if callback: callback()
            return
        # Tools are being downloaded in the background — wait and retry
        log("  [tools] Tools still downloading, please wait a moment…")
        def _poll():
            if all(_find_exe(t) for t in needed):
                if callback: callback()
            else:
                root.after(2000, _poll)
        root.after(2000, _poll)

    def _ensure_pdf2gp_deps(callback):
        """Make sure pdf2gp.py (PDF tab -> .gp5 import) can be imported, then run
        callback() on the UI thread. In a frozen .exe build these packages are
        bundled at compile time (see build_exe.bat) — if the import still fails
        there, the build was made without pdf2gp.py present. When running from
        source, missing packages (opencv-python, pikepdf, pdfplumber,
        pdfminer.six) are pip-installed silently on first use, same as Pillow."""
        if pdf2gp is not None:
            callback()
            return
        if getattr(sys, "frozen", False):
            if PDF2GP_IMPORT_ERROR:
                # pdf2gp.py WAS bundled but failed to import at runtime (e.g. a
                # missing DLL for cv2/pikepdf inside the frozen build) — show the
                # real reason instead of the generic "not bundled" message so
                # this doesn't get mistaken for the same issue again.
                messagebox.showerror(
                    "PDF import unavailable",
                    "pdf2gp was bundled into this build but failed to load:\n\n"
                    + PDF2GP_IMPORT_ERROR)
            else:
                messagebox.showerror(
                    "PDF import unavailable",
                    "This build was compiled without PDF-to-GP support.\n"
                    "Re-run build_exe.bat with pdf2gp.py present in the app folder to enable it.")
            return
        log("  [pdf2gp] installing PDF-import dependencies (first use only)…")

        def _worker():
            global pdf2gp
            try:
                subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--quiet",
                     "opencv-python", "numpy", "pikepdf", "pdfplumber",
                     "pdfminer.six", "pyguitarpro"],
                    creationflags=CREATE_NO_WINDOW)
            except Exception as e:
                root.after(0, lambda e=e: messagebox.showerror("Install failed", str(e)))
                return
            try:
                import importlib
                pdf2gp = importlib.import_module("pdf2gp")
            except Exception as e:
                root.after(0, lambda e=e: messagebox.showerror(
                    "PDF import unavailable", f"Couldn't load PDF-to-GP support:\n{e}"))
                return
            root.after(0, callback)
        threading.Thread(target=_worker, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════
    # SIDEBAR
    # ══════════════════════════════════════════════════════════════════════
    sidebar = tk.Frame(root, width=240)
    styled(sidebar, bg="side"); sidebar.grid(row=0, column=0, sticky="nsew"); sidebar.grid_propagate(False); sidebar.columnconfigure(0, weight=1)

    # thin divider between the sidebar and the page, like ClipVault
    styled(tk.Frame(sidebar, width=1), bg="border").place(relx=1.0, x=-1, y=0, relheight=1.0, width=1)

    logo_frame = styled(tk.Frame(sidebar), bg="side"); logo_frame.grid(row=0, column=0, sticky="ew", padx=20, pady=(24, 0))
    styled(tk.Label(logo_frame, text="RS", font=("Segoe UI Black", 26)), fg="accent", bg="side").pack(side="left")
    styled(tk.Label(logo_frame, text=" STUDIO", font=("Segoe UI", 17, "bold")), fg="fg", bg="side").pack(side="left")
    styled(tk.Label(sidebar, text="Automated CDLC Pipeline", font=("Segoe UI", 8)), fg="muted", bg="side").grid(row=1, column=0, sticky="w", padx=22, pady=(0, 14))

    # Song card (ClipVault's status card): what's loaded, and whether the
    # automatic line-up and lyrics are done.
    side_card = styled(tk.Frame(sidebar, highlightthickness=1), bg="card", highlightbackground="border")
    side_card.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 4))
    _sc_in = styled(tk.Frame(side_card), bg="card"); _sc_in.pack(fill="x", padx=14, pady=10)
    side_title = styled(tk.Label(_sc_in, text="No song loaded", font=("Segoe UI Semibold", 10), anchor="w"), fg="fg", bg="card")
    side_title.pack(fill="x")
    side_artist = styled(tk.Label(_sc_in, text="Load a tab to start", font=("Segoe UI", 8), anchor="w"), fg="muted", bg="card")
    side_artist.pack(fill="x")
    _side_rows = {}
    for _sk in ("align", "lyrics", "tune", "tones"):
        _sr = styled(tk.Frame(_sc_in), bg="card"); _sr.pack(fill="x", pady=((5, 0) if _sk == "align" else 0))
        _sd = styled(tk.Label(_sr, text="●", font=("Segoe UI", 8), fg=COL["dim"]), bg="card"); _sd.pack(side="left")
        _st = styled(tk.Label(_sr, text="", font=("Segoe UI", 8), anchor="w"), fg="muted", bg="card"); _st.pack(side="left", padx=(4, 0))
        _side_rows[_sk] = (_sd, _st)

    def _tune_short():
        try:
            k = int(float(vars_["tune_shift"].get() or 0)); a4 = float(vars_["pitch"].get() or 440)
        except ValueError:
            return "Tuning checked"
        t = "In tune (A440)" if abs(a4 - 440.0) < 0.05 else f"True tuning A={a4:.1f}"
        return t + (f", strings {k:+d}" if k else "")

    def _side_refresh(*_):
        has = bool(vars_["gp"].get().strip())
        side_title.configure(text=(vars_["title"].get().strip() or "Untitled song") if has else "No song loaded")
        side_artist.configure(text=(vars_["artist"].get().strip() or "Unknown artist") if has else "Load a tab to start")

        def _state(msg, ok_txt, busy_txt, wait_txt, fail_txt):
            if not has:
                return "dim", wait_txt
            if msg.startswith("✓"):
                return "ok", ok_txt
            if msg.startswith("⏳"):
                return "warn", busy_txt
            if msg.startswith(("Couldn't", "No lyrics")):
                return "danger", fail_txt
            return "dim", wait_txt
        try: am = align_status_var.get()
        except NameError: am = ""
        try: lm = _lyr_status_var.get()
        except NameError: lm = ""
        for _k, (_c, _t) in (("align", _state(am, "Lined up with the audio", "Lining up…",
                                               "Waiting for the audio" if not vars_["audio"].get().strip() else "Waiting to line up",
                                               "Check timing on Sync")),
                             ("lyrics", _state(lm, "Lyrics ready", "Working on lyrics…",
                                               "Lyrics: waiting for audio", "Lyrics need a look")),
                             ("tune", _state(tune_status_var.get(), _tune_short(), "Checking tuning…",
                                             "Tuning: waiting for audio", "Tuning: check it")),
                             ("tones", _state(tone_auto_var.get(), tone_auto_var.get()[1:].strip(), "Picking tones…",
                                              "Tones: waiting for audio", "Tones: standard presets"))):
            _d, _l = _side_rows[_k]
            _d.configure(fg=COL[_c]); _l.configure(text=_t)
    for _sk in ("gp", "title", "artist", "audio"):
        vars_[_sk].trace_add("write", _side_refresh)
    align_status_var.trace_add("write", _side_refresh)
    tune_status_var.trace_add("write", _side_refresh)
    tone_auto_var.trace_add("write", _side_refresh)

    def _side_section(row, text):
        styled(tk.Label(sidebar, text="\u2009".join(text), font=("Segoe UI", 7, "bold"), anchor="w"),
               fg="dim", bg="side").grid(row=row, column=0, sticky="w", padx=24, pady=(12, 2))

    _nav_items = {}
    _NAV_KEYS = {"bg": "side", "card": "panel3"}

    def nav_label(parent, row, icon, text, target_page):
        if glass_ui is not None:
            n = glass_ui.GlassNav(parent, icon, text, lambda: show_page(target_page),
                                  colors=lambda k: COL.get(_NAV_KEYS.get(k, k), "#888888"))
            n.grid(row=row, column=0, sticky="ew", padx=12, pady=1)
            _nav_items[target_page] = n
            return n
        f = styled(tk.Frame(parent, cursor="hand2"), bg="side"); f.grid(row=row, column=0, sticky="ew", padx=16, pady=2)
        icon_lbl = styled(tk.Label(f, text=icon, font=("Segoe UI", 12), width=2, cursor="hand2"), fg="accent_hi", bg="side"); icon_lbl.pack(side="left")
        text_lbl = styled(tk.Label(f, text=text, font=("Segoe UI Semibold", 10), cursor="hand2"), fg="fg", bg="side"); text_lbl.pack(side="left", padx=(6, 0))
        def _enter(_e=None): f.configure(bg=COL["panel3"]); icon_lbl.configure(bg=COL["panel3"]); text_lbl.configure(bg=COL["panel3"])
        def _leave(_e=None):
            if current_page.get() != target_page: f.configure(bg=COL["side"]); icon_lbl.configure(bg=COL["side"]); text_lbl.configure(bg=COL["side"])
        for w in (f, icon_lbl, text_lbl): w.bind("<Enter>", _enter); w.bind("<Leave>", _leave); w.bind("<Button-1>", lambda e: show_page(target_page))
        return f

    _side_section(3, "PROJECT")
    nav_label(sidebar, 4, "⬡", "Main", "main")
    nav_label(sidebar, 5, "🎯", "Sync & Verify", "sync")
    nav_label(sidebar, 6, "🎚", "Tone", "tone")
    nav_label(sidebar, 7, "✎", "Editor", "editor")
    _side_section(9, "APP")
    nav_label(sidebar, 10, "◐", "Theme", "theme"); nav_label(sidebar, 11, "≡", "Log", "log")
    nav_label(sidebar, 12, "?", "Help", "help")

    sidebar.rowconfigure(13, weight=1)

    _editor_api = [None]
    _notes_bg = [None]                    # starts the background note check (set by the Editor page)
    page_container = styled(tk.Frame(root), bg="surface")
    page_container.grid(row=0, column=1, sticky="nsew"); page_container.rowconfigure(0, weight=1); page_container.columnconfigure(0, weight=1)
    pages = {}

    def show_page(name):
        # Stop sync page playback when leaving
        try:
            if current_page.get() == "sync" and name != "sync":
                _sync_play_stop_if_running()
        except (NameError, Exception):
            pass
        for pg in pages.values(): pg.pack_forget()
        if name in pages: pages[name].pack(fill="both", expand=True)
        current_page.set(name)
        for _pg, _nav in _nav_items.items():
            _nav.select(_pg == name)
        if name == "editor" and _editor_api[0] is not None:
            try: _editor_api[0].refresh()
            except Exception: pass
        refresh_theme(root, ttk)
        # Player bar only makes sense on the main page
        try:
            if name == "main":
                player_bar.grid(row=1, column=0, columnspan=2, sticky="ew")
            else:
                player_bar.grid_remove()
        except Exception:
            pass
        # Auto-load the Sync page when switching to it. This used to call
        # _sync_load, which never existed, so it silently did nothing. Only
        # (re)load when the GP/audio/lyrics changed since the last load, so
        # flipping tabs doesn't throw away lyric lines you've dragged.
        if name == "sync":
            try:
                _key = (vars_["gp"].get(), vars_["audio"].get(), vars_["lyrics"].get())
                if _sv.get("gp") is None or _sv.get("_loaded_key") != _key:
                    root.after(100, _sv_load)
            except Exception:
                pass

    def _persist_settings(*_):
        save_settings({k: vars_[k].get() for k in ("out","psarc_out","appid","scroll_speed","volume","charter")})
    for _pk in ("out","psarc_out","appid","scroll_speed","volume","charter"):
        vars_[_pk].trace_add("write", _persist_settings)

    def page_header(parent, text):
        hdr = styled(tk.Frame(parent), bg="bg"); hdr.pack(fill="x")
        inner = styled(tk.Frame(hdr), bg="bg"); inner.pack(fill="x", padx=32, pady=(28, 20))
        styled(tk.Label(inner, text=text, font=("Segoe UI", 17, "bold")), fg="fg", bg="bg").pack(side="left")
        styled(tk.Frame(hdr, height=1), bg="border").pack(fill="x")
        return hdr

    # ══════════════════════════════════════════════════════════════════════
    # PAGE: MAIN
    # ══════════════════════════════════════════════════════════════════════
    main_page = styled(tk.Frame(page_container), bg="surface"); pages["main"] = main_page

    # Main header with inline "New Project" button
    _main_hdr = styled(tk.Frame(main_page), bg="bg"); _main_hdr.pack(fill="x")
    _main_inner = styled(tk.Frame(_main_hdr), bg="bg"); _main_inner.pack(fill="x", padx=32, pady=(28, 20))
    styled(tk.Label(_main_inner, text="Project Configuration", font=("Segoe UI", 17, "bold")),
           fg="fg", bg="bg").pack(side="left")

    def _do_new_project():
        # (the old `"_stop_all_media" in dir()` check looked at this function's
        # own locals, so it was always False and New Project never stopped playback)
        try: _stop_all_media()
        except Exception: pass
        for k in ["gp","lyrics","audio","preview_audio","art",
                  "title","artist","audio_url"]:
            vars_[k].set("")
        # the previous song's folder, bar 1, tempo, lyric offset and lyric
        # box edits all belong to that song - start clean
        _reset_song_state()
        vars_["album"].set("Single")
        vars_["year"].set("2026")
        try:
            for w in arr_grid.winfo_children(): w.destroy()
            track_rows.clear()
        except Exception: pass
        try: _update_player_ui()
        except Exception: pass

    def _next_step():
        gp  = vars_["gp"].get().strip()
        aud = vars_["audio"].get().strip()
        if not gp or not os.path.exists(gp):
            # No GP — open file dialog to load one
            p = filedialog.askopenfilename(
                title="Open GP File",
                filetypes=[("Guitar Pro", "*.gp *.gp3 *.gp4 *.gp5 *.gpx *.gp7"), ("All files", "*.*")])
            if p:
                load_gp(p)
        elif not aud or not os.path.exists(aud):
            # GP loaded, no audio — fetch it
            ensure_dependencies_then_run(_show_media_inspector)
        else:
            # All set — go to Sync tab to verify before building
            # (show_page loads it automatically when anything changed)
            show_page("sync")

    _next_btn = GlassButton(_main_inner, text="Next  →", cursor="hand2",
                          font=("Segoe UI Semibold", 9), relief="flat", bd=0,
                          padx=14, pady=5, fg="white",
                          bg=COL["accent"], activebackground=COL["accent_hi"],
                          command=_next_step)
    _next_btn.pack(side="right", padx=(8, 0))

    # Quick build straight from the Main page (the Help page and README point
    # here; the old button lived on a page that could no longer be opened)
    GlassButton(_main_inner, text="⚡ Build", cursor="hand2",
              font=("Segoe UI", 9), relief="flat", bd=0, padx=12, pady=5,
              fg=COL["fg"], bg=COL["card2"], activebackground=COL["border_hi"],
              command=lambda: do_build()).pack(side="right", padx=(8, 0))

    GlassButton(_main_inner, text="＋  New Project", cursor="hand2",
              font=("Segoe UI Semibold", 9), relief="flat", bd=0,
              padx=14, pady=5,
              bg=COL["card2"], fg=COL["fg"],
              activebackground=COL["border_hi"],
              command=_do_new_project).pack(side="right")

    def _load_gp_dialog():
        """Open a .gp you downloaded yourself (e.g. from Ultimate Guitar in your
        own browser) and load it."""
        p = filedialog.askopenfilename(
            title="Open Guitar Pro file",
            filetypes=[("Guitar Pro", "*.gp *.gp3 *.gp4 *.gp5 *.gpx *.gp7"),
                       ("All files", "*.*")])
        if p:
            load_gp(p)

    GlassButton(_main_inner, text="📁  Load .gp", cursor="hand2",
              font=("Segoe UI Semibold", 9), relief="flat", bd=0,
              padx=14, pady=5,
              bg=COL["card2"], fg=COL["fg"],
              activebackground=COL["border_hi"],
              command=_load_gp_dialog).pack(side="right", padx=(0, 8))

    def _import_pdf_dialog():
        """Build a .gp5 straight from Ultimate Guitar print-to-PDF tab(s) — no
        Guitar Pro app needed — then load it, same as picking a .gp file.
        Lyrics are handled automatically (auto-fetched from lrclib.net, falling
        back to OCR text) — no extra prompt. Power users can still drop a
        matching lyrics .txt next to the PDFs beforehand for the cleanest
        result; pdf2gp picks that up on its own without being asked."""
        paths = filedialog.askopenfilenames(
            title="Select 1-3 print-to-PDF tabs for ONE song (bass/lead/rhythm)",
            filetypes=[("PDF tabs", "*.pdf"), ("All files", "*.*")])
        if not paths:
            return
        paths = list(paths)
        _ensure_pdf2gp_deps(lambda: _run_pdf2gp(paths))

    def _run_pdf2gp(pdf_paths):
        btn_import_pdf.configure(text="Converting…", state="disabled")
        log(f"  [pdf2gp] converting {len(pdf_paths)} PDF tab(s)…")

        def _worker():
            import contextlib, io as _io
            buf = _io.StringIO()
            out_path = None
            err = None
            try:
                out_dir = os.path.dirname(os.path.abspath(pdf_paths[0]))
                # NOTE: redirect_stdout is process-wide for the duration of the
                # call — fine here since this is the only thing printing during
                # a PDF import (mirrors the CLI tool's own print()-based logging).
                with contextlib.redirect_stdout(buf):
                    out_path = pdf2gp.convert(pdf_paths, out_path=os.path.join(out_dir, "song.gp5"))
            except Exception as e:
                err = e
            for line in buf.getvalue().splitlines():
                if line.strip():
                    root.after(0, lambda l=line: log(f"  [pdf2gp] {l}"))
            root.after(0, lambda: btn_import_pdf.configure(text="📄  Import PDF Tab", state="normal"))
            if err is not None:
                root.after(0, lambda e=err: messagebox.showerror("PDF conversion failed", str(e)))
                root.after(0, lambda e=err: log(f"  [pdf2gp] ERROR: {e}"))
            else:
                lrc_path = os.path.splitext(out_path)[0] + ".lrc"
                def _load_with_lyrics(_gp=out_path, _lrc=lrc_path):
                    load_gp(_gp)
                    # load_gp() clears the lyrics field for a fresh project, so set
                    # this AFTER it — and before any auto-fetch dialog can run — so
                    # RS Studio uses the .lrc pdf2gp already built from the tab
                    # instead of re-fetching/regenerating lyrics from scratch.
                    if os.path.exists(_lrc):
                        vars_["lyrics"].set(_lrc)
                        log(f"  [pdf2gp] using lyrics from {os.path.basename(_lrc)} (auto-fetch will skip lyrics)")
                root.after(0, _load_with_lyrics)
        threading.Thread(target=_worker, daemon=True).start()

    btn_import_pdf = GlassButton(_main_inner, text="📄  Import PDF Tab", cursor="hand2",
              font=("Segoe UI Semibold", 9), relief="flat", bd=0,
              padx=14, pady=5,
              bg=COL["card2"], fg=COL["fg"],
              activebackground=COL["border_hi"],
              command=_import_pdf_dialog)
    btn_import_pdf.pack(side="right", padx=(0, 8))

    def _update_next_btn(*_):
        gp  = vars_["gp"].get().strip()
        aud = vars_["audio"].get().strip()
        if not gp or not os.path.exists(gp):
            _next_btn.configure(text="Load GP File  →")
        elif not aud or not os.path.exists(aud):
            _next_btn.configure(text="Fetch Audio  →")
        else:
            _next_btn.configure(text="Sync & Verify  →")
    for _pk in ("gp", "audio"):
        vars_[_pk].trace_add("write", _update_next_btn)

    styled(tk.Frame(_main_hdr, height=1), bg="border").pack(fill="x")

    # ── STARTUP / RECENT BUILDS OVERLAY ───────────────────────────────────
    startup_overlay = tk.Frame(main_page, bg=COL["surface"])

    def _get_recent_projects():
        return load_settings().get("recent_projects", [])

    def _save_project_to_history(title, artist, gp_path, psarc_path, art_path):
        import datetime
        entry = {
            "title":         title,
            "artist":        artist,
            "gp":            gp_path,
            "psarc":         psarc_path or "",
            "art":           art_path or "",
            "audio":         vars_["audio"].get() or "",
            "preview_audio": vars_["preview_audio"].get() or "",
            "lyrics":        vars_["lyrics"].get() or "",
            "leadin":        vars_["leadin"].get() or "",
            "bpm_factor":    vars_["bpm_factor"].get() or "",
            "lrc_offset":    vars_["lrc_offset"].get() or "",
            "pitch":         vars_["pitch"].get() or "",
            "tune_shift":    vars_["tune_shift"].get() or "",
            "version":       vars_["version"].get() or "1.0",
            "out":           vars_["out"].get() or "",
            "ts":            datetime.datetime.now().strftime("%b %d %Y, %I:%M %p"),
        }
        existing = _get_recent_projects()
        # remove duplicates by gp path, keep newest
        existing = [e for e in existing if e.get("gp") != gp_path]
        existing.insert(0, entry)
        save_settings({"recent_projects": existing[:10]})

    def _get_pinned_gps():
        return load_settings().get("pinned_gps", [])

    def _toggle_pin(gp_path):
        pinned = load_settings().get("pinned_gps", [])
        if gp_path in pinned:
            pinned.remove(gp_path)
        else:
            pinned.insert(0, gp_path)
            pinned = pinned[:10]
        save_settings({"pinned_gps": pinned})
        _show_startup_overlay()

    def _show_setup_screen():
        """First-time setup: download missing tools with progress bar, then show normal splash."""
        # Run at most once per session. Without this, a tool that can't auto-
        # install (e.g. pip unavailable) would leave the gate unsatisfied and the
        # setup screen — and any warnings — would reopen on every loop.
        if _setup_ran[0]:
            _overlay_shown[0] = False
            root.after(0, _show_startup_overlay)
            return
        _setup_ran[0] = True
        for w in startup_overlay.winfo_children():
            w.destroy()
        startup_overlay.place(x=0, y=0, relwidth=1, relheight=1)
        startup_overlay.lift()

        outer = tk.Frame(startup_overlay, bg=COL["surface"])
        outer.place(relx=0.5, rely=0.5, anchor="center")

        logo_row = tk.Frame(outer, bg=COL["surface"])
        logo_row.pack(pady=(0, 4))
        _setup_logo = _load_logo(100)
        if _setup_logo:
            _sl = tk.Label(logo_row, image=_setup_logo, bg=COL["surface"]); _sl.image = _setup_logo; _sl.pack(side="left", padx=(0,12), anchor="center")
            tk.Label(logo_row, text="STUDIO", font=("Segoe UI", 38, "bold"), fg=COL["fg"], bg=COL["surface"]).pack(side="left", anchor="center")
        else:
            tk.Label(logo_row, text="RS", font=("Segoe UI Black", 38), fg=COL["accent"], bg=COL["surface"]).pack(side="left")
            tk.Label(logo_row, text=" STUDIO", font=("Segoe UI", 38, "bold"), fg=COL["fg"], bg=COL["surface"]).pack(side="left")
        tk.Label(outer, text="First Time Setup  —  Downloading required tools",
                 font=("Segoe UI", 11), fg=COL["muted"], bg=COL["surface"]).pack(pady=(0, 24))

        tools_frame = tk.Frame(outer, bg=COL["surface"])
        tools_frame.pack(fill="x", pady=(0, 16), padx=8)

        def _whisper_ok():
            return _ai_timestamps_ready()

        # NOTE: standalone DDC (ddc.exe) is intentionally NOT here — Dynamic
        # Difficulty is generated by the DLC Builder packer (RSDDC_Build2), so the
        # old, often-unavailable ddc.exe is not required.
        _TOOL_ROWS = [
            ("ytdlp",   "yt-dlp",          lambda: bool(_find_exe("yt-dlp"))),
            ("ffmpeg",  "ffmpeg + ffplay",  lambda: bool(_find_exe("ffmpeg") and _find_exe("ffplay"))),
            ("whisper", "AI Timestamps",    _whisper_ok),
        ]
        tv, tl = {}, {}
        for key, label, _ in _TOOL_ROWS:
            tv[key] = tk.StringVar()
            row = tk.Frame(tools_frame, bg=COL["surface"])
            row.pack(fill="x", pady=3)
            tl[key] = tk.Label(row, textvariable=tv[key], font=("Segoe UI", 10),
                                fg=COL["muted"], bg=COL["surface"], anchor="w", width=36)
            tl[key].pack(side="left")

        status_var = tk.StringVar(value="Starting…")
        tk.Label(outer, textvariable=status_var, font=("Segoe UI", 9),
                 fg=COL["dim"], bg=COL["surface"]).pack()
        pb = ttk.Progressbar(outer, mode="determinate", length=400, maximum=100)
        pb.pack(pady=(6, 0))

        # Initialise labels
        for key, label, is_done in _TOOL_ROWS:
            if is_done():
                tv[key].set(f"✓  {label}")
                tl[key].configure(fg=COL["ok"])
            else:
                tv[key].set(f"⏳  {label}")

        def _mark_ok(key, label):
            root.after(0, lambda: tv[key].set(f"✓  {label}"))
            root.after(0, lambda: tl[key].configure(fg=COL["ok"]))

        def _mark_skip(key, label):
            root.after(0, lambda: tv[key].set(f"~  {label}  (skipped)"))

        def _mark_err(key, label):
            root.after(0, lambda: tv[key].set(f"✗  {label}  (failed)"))
            root.after(0, lambda: tl[key].configure(fg=COL["warn"]))

        def _set_status(msg):
            root.after(0, lambda: status_var.set(msg))

        def _set_pb(val):
            root.after(0, lambda: pb.configure(value=val))

        def _worker():
            tools = _get_tools_dir()
            _FFMPEG_EXES = {"ffmpeg.exe", "ffprobe.exe", "ffplay.exe"}

            # Pick a Python to pip-install into. NEVER use sys.executable when
            # frozen — there it's RS STUDIO.exe, and "exe -m pip ..." relaunches
            # the app (infinite windows). When frozen, install into the external
            # real Python instead; if none, skip pip steps entirely.
            import sys as _sysp
            _pip_py = _sysp.executable
            if getattr(_sysp, "frozen", False):
                _pip_py = None
                try:
                    import lyrics_align as _la_pip
                    _pip_py = _la_pip.real_python()
                except Exception:
                    _pip_py = None

            # --- yt-dlp ---
            if not _find_exe("yt-dlp"):
                root.after(0, lambda: tv["ytdlp"].set("⬇  yt-dlp…"))
                _set_status("Downloading yt-dlp…")
                try:
                    urllib.request.urlretrieve(
                        "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
                        os.path.join(tools, "yt-dlp.exe"))
                    _mark_ok("ytdlp", "yt-dlp")
                    log("  [setup] ✓ yt-dlp")
                except Exception as e:
                    _mark_err("ytdlp", "yt-dlp")
                    log(f"  [setup] yt-dlp failed: {e}")
            _set_pb(30)

            # --- ffmpeg + ffplay ---
            if not _find_exe("ffmpeg") or not _find_exe("ffplay"):
                root.after(0, lambda: tv["ffmpeg"].set("⬇  ffmpeg + ffplay  (large file)…"))
                _set_status("Downloading ffmpeg…")
                try:
                    zip_path = os.path.join(tools, "_ffmpeg_tmp.zip")
                    urllib.request.urlretrieve(
                        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
                        zip_path)
                    _set_status("Extracting ffmpeg…")
                    _set_pb(55)
                    with zipfile.ZipFile(zip_path, "r") as z:
                        for info in z.infolist():
                            bn = os.path.basename(info.filename)
                            if bn in _FFMPEG_EXES:
                                with z.open(info) as zf, open(os.path.join(tools, bn), "wb") as f:
                                    shutil.copyfileobj(zf, f)
                    try: os.remove(zip_path)
                    except Exception: pass
                    # Fallback for ffplay if not in that zip
                    if not _find_exe("ffplay"):
                        _set_status("Fetching ffplay from alternate source…")
                        zip2 = os.path.join(tools, "_ff2_tmp.zip")
                        urllib.request.urlretrieve(
                            "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip", zip2)
                        with zipfile.ZipFile(zip2, "r") as z2:
                            for info in z2.infolist():
                                bn = os.path.basename(info.filename)
                                if bn in _FFMPEG_EXES and not os.path.exists(os.path.join(tools, bn)):
                                    with z2.open(info) as zf, open(os.path.join(tools, bn), "wb") as f:
                                        shutil.copyfileobj(zf, f)
                        try: os.remove(zip2)
                        except Exception: pass
                    _mark_ok("ffmpeg", "ffmpeg + ffplay")
                    log("  [setup] ✓ ffmpeg + ffplay")
                except Exception as e:
                    _mark_err("ffmpeg", "ffmpeg + ffplay")
                    log(f"  [setup] ffmpeg failed: {e}")
            _set_pb(82)

            # Dynamic Difficulty is handled by the DLC Builder packer
            # (RSDDC_Build2) at build time — no standalone ddc.exe needed, so
            # there's nothing to download or warn about here.

            # --- stable-ts + faster-whisper ---
            if not _whisper_ok():
                if not _pip_py:
                    save_settings({"ai_timestamps_unavailable": True})
                    _mark_skip("whisper", "AI Timestamps")
                    log("  [setup] AI Timestamps: install via an external Python "
                        "(pip install stable-ts faster-whisper).")
                else:
                  root.after(0, lambda: tv["whisper"].set("⬇  AI Timestamps…"))
                  _set_status("Installing stable-ts + faster-whisper…")
                  try:
                    subprocess.run([_pip_py, "-m", "pip", "install", "--quiet",
                                    "stable-ts", "faster-whisper"],
                                   check=False, creationflags=CREATE_NO_WINDOW)
                    import importlib as _il2, sys as _sys2
                    _il2.invalidate_caches()
                    for _k in list(_sys2.modules.keys()):
                        if "stable_whisper" in _k or "faster_whisper" in _k: del _sys2.modules[_k]
                    if _whisper_ok() or _ai_timestamps_check_external(_pip_py):
                        _mark_ok("whisper", "AI Timestamps"); log("  [setup] ✓ AI Timestamps ready")
                    else:
                        _mark_err("whisper", "AI Timestamps")
                        # don't bring First Time Setup back on every launch for it
                        save_settings({"ai_timestamps_unavailable": True})
                        log("  [setup] AI Timestamps didn't install - lyrics are still timed from the recording without it.")
                  except Exception as _we:
                    _mark_err("whisper", "AI Timestamps"); log(f"  [setup] stable-ts install error: {_we}")
            _set_pb(92)

            _set_pb(100)

            _set_status("✓ All done!")
            _overlay_shown[0] = False
            root.after(1000, _show_startup_overlay)

        threading.Thread(target=_worker, daemon=True).start()

    _overlay_shown = [False]   # guard — only show once per session
    _setup_ran = [False]       # guard — run the setup screen at most once
    _yt_meta_cache = [{}]      # stores last YouTube artist/title for lyrics fetch

    def _show_startup_overlay():
        """After Effects-style startup overlay: large logo, two-column layout."""
        if _overlay_shown[0]:
            return
        _overlay_shown[0] = True
        # First-time setup: show setup screen if any required tool is missing
        def _whisper_installed():
            # remembered after the first setup; checked once in the separate
            # Python for setups done before this was remembered
            return _ai_timestamps_ready() or (
                getattr(sys, "frozen", False) and _ai_timestamps_check_external())
        if not _setup_ran[0] and (
                not (_find_exe("yt-dlp") and _find_exe("ffmpeg") and _find_exe("ffplay"))
                or not _whisper_installed()):
            _show_setup_screen()
            return

        for w in startup_overlay.winfo_children():
            w.destroy()
        startup_overlay.place(x=0, y=0, relwidth=1, relheight=1)
        startup_overlay.lift()

        outer = tk.Frame(startup_overlay, bg=COL["surface"])
        outer.place(relx=0.5, rely=0.5, anchor="center")

        # ── Logo ────────────────────────────────────────────────────────────
        logo_row = tk.Frame(outer, bg=COL["surface"])
        logo_row.pack(pady=(0, 2))
        _splash_logo = _load_logo(120)
        if _splash_logo:
            _spl = tk.Label(logo_row, image=_splash_logo, bg=COL["surface"]); _spl.image = _splash_logo; _spl.pack(side="left", padx=(0,14), anchor="center")
            tk.Label(logo_row, text="STUDIO", font=("Segoe UI", 44, "bold"),
                     fg=COL["fg"], bg=COL["surface"]).pack(side="left", anchor="center")
        else:
            tk.Label(logo_row, text="RS", font=("Segoe UI Black", 44),
                     fg=COL["accent"], bg=COL["surface"]).pack(side="left")
            tk.Label(logo_row, text=" STUDIO", font=("Segoe UI", 44, "bold"),
                     fg=COL["fg"], bg=COL["surface"]).pack(side="left")
        tk.Label(outer, text="Automated CDLC Pipeline",
                 font=("Segoe UI", 11), fg=COL["muted"],
                 bg=COL["surface"]).pack(pady=(0, 30))

        # ── Two-column body ─────────────────────────────────────────
        body = tk.Frame(outer, bg=COL["surface"])
        body.pack(fill="x")

        # Left – action buttons (natural sizing, no pack_propagate)
        left_col = tk.Frame(body, bg=COL["surface"])
        left_col.pack(side="left", anchor="n", padx=(0, 0))

        def _new_project():
            startup_overlay.place_forget(); player_bar.grid()

        def _open_existing():
            gp = filedialog.askopenfilename(
                title="Open GP File",
                filetypes=[("Guitar Pro", "*.gp *.gp5 *.gp4 *.gp3 *.gpx"),
                           ("All files", "*.*")])
            if not gp:
                return
            startup_overlay.place_forget(); player_bar.grid()
            root.after(50, lambda: load_gp(gp))

        _bkw = dict(font=("Segoe UI Semibold", 11), cursor="hand2",
                    relief="flat", bd=0, pady=13)
        GlassButton(left_col, text="＋  Start New Project",
                  fg="white", bg=COL["accent"],
                  activebackground=COL["accent_hi"],
                  command=_new_project, **_bkw).pack(fill="x", pady=(0, 10), ipadx=26)
        GlassButton(left_col, text="📂  Open Existing Project",
                  fg=COL["fg"], bg=COL["card2"],
                  activebackground=COL["border_hi"],
                  command=_open_existing, **_bkw).pack(fill="x", ipadx=26)

        # Divider
        tk.Frame(body, width=1, bg=COL["border"]).pack(
            side="left", fill="y", padx=28)

        # Right – pinned + recent (natural sizing, no pack_propagate)
        right_col = tk.Frame(body, bg=COL["surface"])
        right_col.pack(side="left", anchor="n", fill="x", expand=True)

        pinned_gps     = _get_pinned_gps()
        all_recent     = _get_recent_projects()
        pinned_entries = [e for e in all_recent
                          if e.get("gp","") in pinned_gps][:5]
        recent_entries = [e for e in all_recent
                          if e.get("gp","") not in pinned_gps][:5]

        def _make_project_row(parent, entry, is_pinned):
            gp     = entry.get("gp","")
            title  = (entry.get("title","Unknown") or "Unknown")[:32]
            artist = (entry.get("artist","") or "")[:28]
            ts     = entry.get("ts","")
            psarc  = entry.get("psarc","")
            has_p  = bool(psarc and os.path.exists(psarc))

            row = tk.Frame(parent, bg=COL["surface"], cursor="hand2")
            row.pack(fill="x", pady=2)

            # Pin toggle
            pin_lbl = tk.Label(
                row,
                text="📌" if is_pinned else "·",
                font=("Segoe UI", 14 if is_pinned else 20),
                fg=COL["accent"] if is_pinned else COL["dim"],
                bg=COL["surface"], cursor="hand2", width=2, anchor="center")
            pin_lbl.pack(side="left", padx=(0, 8))

            # Text info
            info = tk.Frame(row, bg=COL["surface"])
            info.pack(side="left", fill="x", expand=True)

            name_str = title + (f"  —  {artist}" if artist else "")
            name_lbl = tk.Label(info, text=name_str,
                                font=("Segoe UI Semibold", 10),
                                fg=COL["fg"], bg=COL["surface"], anchor="w")
            name_lbl.pack(fill="x")

            meta_str = ts + ("  ✓ PSARC" if has_p else "")
            tk.Label(info, text=meta_str, font=("Segoe UI", 8),
                     fg=COL["dim"], bg=COL["surface"], anchor="w").pack(fill="x")

            # Open-in-Explorer icon (if psarc exists)
            if has_p:
                def _open_p(e=None, p=psarc):
                    try: subprocess.Popen(["explorer", "/select,",
                                          os.path.abspath(p)])
                    except Exception: pass
                ob = tk.Label(row, text="📂", font=("Segoe UI", 11),
                              fg=COL["muted"], bg=COL["surface"],
                              cursor="hand2")
                ob.pack(side="right", padx=(4, 0))
                ob.bind("<Button-1>", _open_p)

            # Click → load project (restore all saved paths so auto-fetch is skipped)
            def _load(e=None, g=gp,
                      a=entry.get("art",""),
                      aud=entry.get("audio",""),
                      prev=entry.get("preview_audio",""),
                      lrc=entry.get("lyrics",""),
                      out=entry.get("out",""),
                      ld=entry.get("leadin",""),
                      bf=entry.get("bpm_factor",""),
                      lo=entry.get("lrc_offset",""),
                      pt=entry.get("pitch",""),
                      tsh=entry.get("tune_shift",""),
                      ver=entry.get("version","")):
                if not g or not os.path.exists(g):
                    return messagebox.showwarning("File not found",
                        f"GP file not found:\n{g}")
                startup_overlay.place_forget(); player_bar.grid()
                # Restore previously saved file paths before load_gp runs
                if a    and os.path.exists(a):    vars_["art"].set(a)
                if lrc  and os.path.exists(lrc):  vars_["lyrics"].set(lrc)
                if aud  and os.path.exists(aud):
                    vars_["audio"].set(aud)
                else:
                    # Fallback: scan GP folder and out folder for audio file
                    _search_dirs = [os.path.dirname(g)]
                    if out and os.path.isdir(out): _search_dirs.append(out)
                    for _sd in _search_dirs:
                        for _ext in (".ogg", ".wav", ".mp3", ".flac"):
                            _cands = [f for f in os.listdir(_sd) if f.lower().endswith(_ext)]
                            if _cands:
                                vars_["audio"].set(os.path.join(_sd, _cands[0]))
                                break
                        if vars_["audio"].get(): break
                if prev and os.path.exists(prev): vars_["preview_audio"].set(prev)
                if out  and os.path.isdir(out):   vars_["out"].set(out)
                def _restore_timing():
                    if not _read_project_file(g):
                        vars_["version"].set(ver or "1.0")
                    # Keep the line-up saved with this project instead of re-detecting it
                    # (patch_projtiming_v1: 0 means it was saved before the line-up ran)
                    try:
                        _ld_ok = bool(ld) and abs(float(ld)) > 1e-9
                    except ValueError:
                        _ld_ok = False
                    if _ld_ok:
                        vars_["leadin"].set(ld); vars_["bpm_factor"].set(bf or "1.000")
                        vars_["lrc_offset"].set(lo or "0.0")
                        vars_["pitch"].set(pt or "440.0"); vars_["tune_shift"].set(tsh or "0")
                        tune_status_var.set("✓ Using this project's saved tuning.")
                        _align["key"] = (vars_["gp"].get(), vars_["audio"].get())
                        try: _bar1 = f"{float(ld):.2f}s"
                        except ValueError: _bar1 = ld
                        align_status_var.set(f"✓ Using this project's saved line-up (bar 1 at {_bar1}).")
                    _pf2 = _read_project_file(g)
                    if _pf2:
                        _apply_project_timing(_pf2)
                root.after(50, lambda: (load_gp(g, _keep_media=True), _restore_timing()))

            for w in (row, info, name_lbl):
                w.bind("<Button-1>", _load)

            # Pin toggle click
            def _pin_tog(e=None, g=gp):
                _toggle_pin(g)
            pin_lbl.bind("<Button-1>", _pin_tog)

            # Hover highlight
            all_w = [row, info, name_lbl]
            def _henter(e, ws=all_w):
                for w in ws: w.configure(bg=COL["card"])
            def _hleave(e, ws=all_w):
                for w in ws: w.configure(bg=COL["surface"])
            for w in all_w:
                w.bind("<Enter>", _henter); w.bind("<Leave>", _hleave)

        if pinned_entries:
            tk.Label(right_col, text="PINNED",
                     font=("Segoe UI Semibold", 8),
                     fg=COL["accent"], bg=COL["surface"],
                     anchor="w").pack(fill="x", pady=(0, 4))
            for e in pinned_entries:
                _make_project_row(right_col, e, is_pinned=True)
            if recent_entries:
                tk.Frame(right_col, height=1,
                         bg=COL["border"]).pack(fill="x", pady=10)

        if recent_entries:
            lbl = "RECENT" if pinned_entries else "RECENT PROJECTS"
            tk.Label(right_col, text=lbl,
                     font=("Segoe UI Semibold", 8),
                     fg=COL["dim"], bg=COL["surface"],
                     anchor="w").pack(fill="x", pady=(0, 4))
            for e in recent_entries:
                _make_project_row(right_col, e, is_pinned=False)

        if not pinned_entries and not recent_entries:
            tk.Label(right_col,
                     text="No recent projects yet.\nLoad a .gp file to get started.",
                     font=("Segoe UI", 10), fg=COL["dim"],
                     bg=COL["surface"], justify="left").pack(anchor="w")

    mw = tk.Frame(main_page, bg=COL["surface"]); mw.pack(fill="both", expand=True)
    canvas = styled(tk.Canvas(mw, highlightthickness=0, bd=0), bg="surface")
    vsb = ttk.Scrollbar(mw, orient="vertical", command=canvas.yview); canvas.configure(yscrollcommand=vsb.set)
    canvas.pack(side="left", fill="both", expand=True); vsb.pack(side="right", fill="y")
    scroll_frame = styled(tk.Frame(canvas), bg="surface"); scroll_win = canvas.create_window((0, 0), window=scroll_frame, anchor="nw")
    scroll_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=(0, 0, e.width, e.height)))
    canvas.bind("<Configure>", lambda e: canvas.itemconfig(scroll_win, width=e.width))

    def _mouse_scroll(e):
        pg = current_page.get()
        if pg == "main":
            if canvas.yview()[0] == 0.0 and e.delta > 0: return
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        elif pg == "help":
            help_canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        elif pg == "editor" and _editor_api[0] is not None:
            _editor_api[0].scroll(e.delta)
    root.bind_all("<MouseWheel>", _mouse_scroll)
    root._rs_test = SimpleNamespace(show_page=show_page, vars=vars_, editor=_editor_api,
                                    load_gp=lambda _p: load_gp(_p))

    content = styled(tk.Frame(scroll_frame), bg="surface"); content.pack(fill="both", expand=True, padx=28, pady=20)

    def _hl(frame, key):
        """Field focus ring: recolour the border and its rounded corners."""
        frame.config(highlightbackground=COL[key])
        rc = getattr(frame, "_round", None)
        if rc is not None:
            rc.refresh()

    def make_card(parent, title=None, subtitle=None, pady=(0, 18)):
        """ClipVault-style card: rounded (see glass_ui.round_all), title and an
        optional muted line inside the card."""
        outer = styled(tk.Frame(parent, highlightthickness=1), bg="card", highlightbackground="border"); outer.pack(fill="x", pady=pady)
        if title:
            hd = styled(tk.Frame(outer), bg="card"); hd.pack(fill="x", padx=18, pady=(14, 0))
            styled(tk.Label(hd, text=title, font=("Segoe UI Semibold", 11)), fg="fg", bg="card").pack(anchor="w")
            if subtitle:
                styled(tk.Label(hd, text=subtitle, font=("Segoe UI", 9)), fg="muted", bg="card").pack(anchor="w")
        inner = styled(tk.Frame(outer), bg="card"); inner.pack(fill="both", expand=True, padx=18, pady=((6 if title else 16), 16))
        return inner

    def section_header(parent, text, pady=(10, 8)):
        f = styled(tk.Frame(parent), bg="surface"); f.pack(fill="x", pady=pady)
        styled(tk.Label(f, text=text, font=("Segoe UI Semibold", 12)), fg="fg", bg="surface").pack(side="left")
        styled(tk.Frame(f, height=1), bg="border").pack(side="left", fill="x", expand=True, padx=(12, 0), pady=6)
        return f

    def browse(var, kinds, save_dir=False, after_cb=None):
        def cb():
            p = filedialog.askdirectory() if save_dir else filedialog.askopenfilename(filetypes=kinds)
            if p: var.set(p); (after_cb(p) if after_cb else None)
        return cb

    def file_field(parent, row, col, var, kinds, save_dir=False, after_cb=None, padx=(0, 0), pady=(0, 8), colspan=1):
        ef = styled(tk.Frame(parent, highlightthickness=1), bg="field", highlightbackground="border")
        ef.grid(row=row, column=col, columnspan=colspan, sticky="ew", pady=pady, padx=padx, ipady=1)
        e = styled(tk.Entry(ef, textvariable=var, relief="flat", font=("Segoe UI", 10), bd=4, highlightthickness=0), bg="field", fg="fg", insertbackground="accent_hi")
        e.pack(side="left", fill="x", expand=True)
        GlassButton(ef, text="⋯", command=browse(var, kinds, save_dir, after_cb), font=("Segoe UI", 9),
                    padx=8, pady=1, bg=COL["card2"], fg=COL["fg"]).pack(side="right", padx=2, pady=2)
        e.bind("<FocusIn>", lambda ev: _hl(ef, "accent")); e.bind("<FocusOut>", lambda ev: _hl(ef, "border"))

    def plain_field(parent, row, col, var, padx=(0, 0), pady=(0, 8), width=None):
        ef = styled(tk.Frame(parent, highlightthickness=1), bg="field", highlightbackground="border")
        ef.grid(row=row, column=col, sticky="ew", pady=pady, padx=padx, ipady=1)
        e = styled(tk.Entry(ef, textvariable=var, relief="flat", font=("Segoe UI", 10), bd=4, highlightthickness=0, width=width if width else 0), bg="field", fg="fg", insertbackground="accent_hi")
        e.pack(fill="x", expand=True)
        e.bind("<FocusIn>", lambda ev: _hl(ef, "accent")); e.bind("<FocusOut>", lambda ev: _hl(ef, "border"))

    def col_label(parent, text, row, col, padx=(0, 0)):
        styled(tk.Label(parent, text=text, font=("Segoe UI", 8)), fg="muted", bg="card").grid(row=row, column=col, sticky="w", padx=padx, pady=(6, 2))

    # --- SECTION 1: FILES ---
    files_card = make_card(content, "Files", "The tab, the recording, and everything that goes with them.")
    files_split = styled(tk.Frame(files_card), bg="card"); files_split.pack(fill="both", expand=True)
    files_left = styled(tk.Frame(files_split), bg="card"); files_left.pack(side="left", fill="both", expand=True)
    files_right = styled(tk.Frame(files_split), bg="card"); files_right.pack(side="right", fill="y", padx=(20, 0))
    files_left.columnconfigure(1, weight=1)

    def _after_gp(p): load_gp(p)

    col_label(files_left, "GUITAR PRO FILE", 0, 0)
    file_field(files_left, 1, 0, vars_["gp"], [("Guitar Pro", "*.gp")], after_cb=_after_gp, colspan=2)

    col_label(files_left, "AUDIO URL (YouTube / Soundcloud etc.)", 2, 0)
    url_row = styled(tk.Frame(files_left), bg="card"); url_row.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 8))
    url_ef = styled(tk.Frame(url_row, highlightthickness=1), bg="field", highlightbackground="border"); url_ef.pack(side="left", fill="x", expand=True, ipady=1)
    url_e = styled(tk.Entry(url_ef, textvariable=vars_["audio_url"], relief="flat", font=("Segoe UI", 10), bd=4, highlightthickness=0), bg="field", fg="fg", insertbackground="accent_hi"); url_e.pack(fill="x", expand=True)
    url_e.bind("<FocusIn>", lambda ev: _hl(url_ef, "accent")); url_e.bind("<FocusOut>", lambda ev: _hl(url_ef, "border"))

    fetch_btn = GlassButton(url_row, text="⚡ Auto-Fetch Media", fg="white", relief="flat", bd=0, font=("Segoe UI Semibold", 9), cursor="hand2", padx=10, pady=4, command=lambda: ensure_dependencies_then_run(_show_media_inspector))
    styled(fetch_btn, bg="accent", activebackground="accent_hi"); fetch_btn.pack(side="right", padx=(8, 0))

    col_label(files_left, "PROJECT FOLDER  (xml, wav, etc.)", 4, 0); col_label(files_left, "AUDIO FILE (.wav / .mp3 / .ogg)", 4, 1, padx=(16, 0))
    file_field(files_left, 5, 0, vars_["out"], [], save_dir=True)
    file_field(files_left, 5, 1, vars_["audio"], [("Audio", "*.wav *.ogg *.mp3 *.flac")], padx=(16, 0))

    col_label(files_left, "PSARC OUTPUT FOLDER  (where finished .psarc files land — your Rocksmith DLC folder)", 6, 0)
    psarc_out_row = styled(tk.Frame(files_left), bg="card"); psarc_out_row.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(0, 8))
    ef_po = styled(tk.Frame(psarc_out_row, highlightthickness=1), bg="field", highlightbackground="border")
    ef_po.pack(side="left", fill="x", expand=True, ipady=1)
    e_po = styled(tk.Entry(ef_po, textvariable=vars_["psarc_out"], relief="flat", font=("Segoe UI", 10), bd=4, highlightthickness=0), bg="field", fg="fg", insertbackground="accent_hi")
    e_po.pack(fill="x", expand=True)
    e_po.bind("<FocusIn>", lambda ev: _hl(ef_po, "accent"))
    e_po.bind("<FocusOut>", lambda ev: _hl(ef_po, "border"))
    def _browse_psarc_out():
        p = filedialog.askdirectory(title="Select PSARC output / Rocksmith DLC folder")
        if p: vars_["psarc_out"].set(p)
    def _open_psarc_out():
        p = vars_["psarc_out"].get().strip()
        if p and os.path.isdir(p):
            subprocess.Popen(["explorer", p] if sys.platform == "win32" else ["xdg-open", p])
    GlassButton(psarc_out_row, text="⋯", font=("Segoe UI", 9), cursor="hand2",
              command=_browse_psarc_out, relief="flat", bd=0, padx=8, pady=4,
              bg=COL["card2"], fg=COL["fg"], activebackground=COL["border_hi"]).pack(side="left", padx=(4, 2))
    GlassButton(psarc_out_row, text="📂 Open Builds", font=("Segoe UI", 8), cursor="hand2",
              command=_open_psarc_out, relief="flat", bd=0, padx=10, pady=4,
              bg=COL["card2"], fg=COL["accent"], activebackground=COL["border_hi"]).pack(side="left", padx=(0, 2))
    styled(tk.Label(psarc_out_row,
                    text="Tip: set this to your Rocksmith\\dlc folder — finished PSARCs drop here automatically",
                    font=("Segoe UI", 7)),
           fg="dim", bg="card").pack(side="left", padx=(6, 0))

    col_label(files_left, "ALBUM ART (optional)", 8, 0); col_label(files_left, "LYRICS (.lrc or .txt)", 8, 1, padx=(16, 0))
    file_field(files_left, 9, 0, vars_["art"], [("Images", "*.png *.jpg *.jpeg")])
    file_field(files_left, 9, 1, vars_["lyrics"], [("Lyrics", "*.txt *.lrc")], padx=(16, 0))

    # ── Lyrics fetch + AI Timestamp buttons (below lyrics field) ─────
    _lyr_status_var = tk.StringVar(value="Lyrics are found and timed automatically once the audio is in.")

    def _do_fetch_lyrics():
        """Search lrclib.net for synced (LRC) or plain lyrics using artist+title."""
        # Prefer the UI/GP artist+title (authoritative); fall back to YouTube cache
        # only when a field is blank, so we don't search on wrong YouTube-parsed text.
        _yt = _yt_meta_cache[0]
        artist = (vars_["artist"].get().strip() or _yt.get("artist", "")).strip()
        title  = (vars_["title"].get().strip()  or _yt.get("title",  "")).strip()
        if not artist or not title:
            return _lyr_status_var.set("Fill in Artist and Title so the lyrics can be looked up.")
        out_dir = vars_["out"].get().strip()
        if not out_dir:
            return _lyr_status_var.set("Set a Project Folder so the lyrics can be saved.")

        _lyr_status_var.set("⏳ Looking up the lyrics online…")

        def _worker():
            import urllib.request, urllib.parse, json, unicodedata
            def _slug(s):
                s = unicodedata.normalize("NFKD", s)
                s = s.encode("ascii", "ignore").decode()
                return s.strip()

            base = "https://lrclib.net/api"
            found_lrc  = None
            found_plain = None

            # ── lrclib.net (synced LRC preferred) ──────────────────
            def _lrc_pick(hits_list):
                _s, _p = None, None
                for h in hits_list:
                    if h.get("syncedLyrics") and not _s: _s = h["syncedLyrics"]
                    if h.get("plainLyrics")  and not _p: _p = h["plainLyrics"]
                return _s, _p

            def _fuzzy_score(search_title, hit_title):
                """Score based on word overlap — prefix match handles GP truncations (deca→decay)."""
                sw = _slug(search_title).lower().split()
                hw = set(_slug(hit_title).lower().split())
                score = 0
                for w in sw:
                    if w in hw or any(h.startswith(w) or w.startswith(h) for h in hw):
                        score += 1
                return score

            try:
                # Pass 1 — exact artist + title
                q1 = urllib.parse.urlencode({
                    "artist_name": _slug(artist),
                    "track_name":  _slug(title),
                })
                with urllib.request.urlopen(base + "/search?" + q1, timeout=15) as r:
                    found_lrc, found_plain = _lrc_pick(json.loads(r.read()))

                # Pass 2 — keyword: artist + title
                if not found_lrc and not found_plain:
                    q2 = urllib.parse.urlencode({"q": _slug(artist) + " " + _slug(title)})
                    with urllib.request.urlopen(base + "/search?" + q2, timeout=15) as r:
                        found_lrc, found_plain = _lrc_pick(json.loads(r.read()))

                # Pass 3 — artist + raw YouTube video title (strips "[Official Video]" etc.)
                _raw = _yt_meta_cache[0].get("raw_title", "")
                import re as _re_lrc
                _clean_raw = _re_lrc.sub(r"[\[\(][^\]\)]*[\]\)]", "", _raw).strip(" -|")
                if not found_lrc and not found_plain and _clean_raw and _clean_raw != title:
                    q3 = urllib.parse.urlencode({"q": _slug(artist) + " " + _slug(_clean_raw)})
                    with urllib.request.urlopen(base + "/search?" + q3, timeout=15) as r:
                        found_lrc, found_plain = _lrc_pick(json.loads(r.read()))
                    if found_lrc or found_plain:
                        log("  [lyrics] matched via raw video title: " + _clean_raw)

                # Pass 4 — artist-only search, pick best fuzzy title match
                if not found_lrc and not found_plain:
                    q4 = urllib.parse.urlencode({"q": _slug(artist)})
                    with urllib.request.urlopen(base + "/search?" + q4, timeout=15) as r:
                        all_hits = json.loads(r.read())
                    best_score, best_hit = 0, None
                    for h in all_hits:
                        sc = _fuzzy_score(title, h.get("trackName", ""))
                        if sc > best_score:
                            best_score, best_hit = sc, h
                    if best_hit and best_score >= 2:
                        found_lrc, found_plain = _lrc_pick([best_hit])
                        log("  [lyrics] fuzzy match: " + best_hit.get("trackName",""))

            except Exception as _lrc_e:
                log("  [lyrics] lrclib.net failed: " + str(_lrc_e) + " — trying lyrics.ovh")

            # ── lyrics.ovh fallback (plain text) ────────────────────────
            if not found_lrc and not found_plain:
                try:
                    _ovh_url = ("https://api.lyrics.ovh/v1/"
                                + urllib.parse.quote(_slug(artist)) + "/"
                                + urllib.parse.quote(_slug(title)))
                    with urllib.request.urlopen(_ovh_url, timeout=15) as r:
                        _ovh_data = json.loads(r.read())
                    if _ovh_data.get("lyrics"):
                        found_plain = _ovh_data["lyrics"]
                        log("  [lyrics] Got plain lyrics from lyrics.ovh")
                except Exception as _ovh_e:
                    log("  [lyrics] lyrics.ovh also failed: " + str(_ovh_e))

            if not found_lrc and not found_plain:
                root.after(0, lambda: _lyr_status_var.set("No lyrics found online - drop a .txt or .lrc file in the Lyrics box."))
                return

            # Save to per-song subfolder. IMPORTANT: reuse the folder name that the
            # auto-download step already locked in (_sv["song_key"]). The iTunes
            # title-correction fires AFTER that folder is created and changes `title`,
            # so recomputing the slug here used to scatter the .lrc into a second,
            # differently-named folder than the audio + the build folder.
            def _sfn(s): return re.sub(r"[^\w\- ]", "", s).strip().replace(" ", "_")[:40]
            _sk = (_sv.get("song_key") or "").strip() or (_sfn(artist) + "_" + _sfn(title))
            song_dir = os.path.join(out_dir, _sk)
            os.makedirs(song_dir, exist_ok=True)

            if found_lrc:
                dest = os.path.join(song_dir, _sk + ".lrc")
                with open(dest, "w", encoding="utf-8") as f:
                    f.write(found_lrc)
                root.after(0, lambda d=dest: vars_["lyrics"].set(d))
                root.after(0, lambda: _lyr_status_var.set("✓ Found synced lyrics (lrclib.net)."))
                log("  [lyrics] ✓ Synced LRC saved → " + dest)
            else:
                # Plain text only — save it then auto-run Whisper
                dest = os.path.join(song_dir, _sk + "_lyrics.txt")
                with open(dest, "w", encoding="utf-8") as f:
                    f.write(found_plain)
                root.after(0, lambda d=dest: vars_["lyrics"].set(d))
                log("  [lyrics] Plain lyrics saved → " + dest)
                root.after(0, lambda: _lyr_status_var.set("⏳ Found the lyrics - timing them to the vocals next…"))

        _lyr_auto["busy"] = True
        def _guarded():
            try:
                _worker()
            finally:
                _lyr_auto["busy"] = False
                root.after(0, _auto_lyrics_tick)
        threading.Thread(target=_guarded, daemon=True).start()

    # Lyrics are fetched and timed automatically (_auto_lyrics_run below);
    # this line just says what's happening instead of offering buttons for it.
    _lyr_status_lbl = styled(tk.Label(files_left, textvariable=_lyr_status_var,
                                      font=("Segoe UI", 8), justify="left", anchor="w",
                                      wraplength=460), fg="dim", bg="card")
    _lyr_status_lbl.grid(row=10, column=1, sticky="w", padx=(16, 0), pady=(0, 2))

    def _do_ai_timestamps():
        """Run faster-whisper on current audio, align with existing lyrics, write .lrc."""
        # Prevent the startup splash from appearing mid-install
        _overlay_shown[0] = True
        try:
            startup_overlay.place_forget(); player_bar.grid()
        except Exception:
            pass

        audio_path  = vars_["audio"].get()
        lyrics_path = vars_["lyrics"].get()
        if not audio_path or not os.path.isfile(audio_path):
            return _lyr_status_var.set("Lyrics found - they'll be timed to the vocals once the audio is in.")
        _audio_exts = ('.wav', '.mp3', '.ogg', '.flac', '.m4a', '.aac', '.opus')
        if not audio_path.lower().endswith(_audio_exts):
            return _lyr_status_var.set("The Audio box doesn't point to an audio file (.wav/.mp3/.ogg).")
        if not lyrics_path or not os.path.isfile(lyrics_path):
            return

        _lyr_status_var.set("⏳ Timing the lyrics to the vocals (a minute or two)…")

        def _status(msg):
            root.after(0, lambda m=msg: _lyr_status_var.set(m))
            root.after(0, lambda m=msg: log("  [whisper] " + m))

        def _worker():
            try:
                # ── NEW: route through the demucs/energy-VAD engine ───────────
                # lyric_sync isolates vocals (demucs), times the lyric LINES from
                # the stem's phrase onsets (energy VAD — no CUDA), and only falls
                # back to whisper if VAD can't run. It keeps the real lyric words
                # and writes the .lrc itself.
                import importlib as _il3
                _il3.invalidate_caches()
                try:
                    import lyric_sync as _ls
                    _il3.reload(_ls)
                except Exception as _imp:
                    log(f"  [align] lyric timing engine missing: {_imp}")
                    root.after(0, lambda: _lyr_status_var.set("Couldn't time the lyrics automatically - drag them into place on Sync & Verify."))
                    return
                _wd = os.path.join(os.path.dirname(lyrics_path) or ".", "_align_work")
                _res = _ls.align_lyrics(audio_path, lyrics_path, _wd, log, _status)
                if not _res:
                    root.after(0, lambda: _lyr_status_var.set("Couldn't time the lyrics automatically - drag them into place on Sync & Verify."))
                    return
                _lrc_dest = _res["lrc"]; _n = _res["lines"]; _src = _res.get("source", "?")
                root.after(0, lambda: vars_["lyrics"].set(_lrc_dest))
                _chk = _res.get("check") or []
                _msg = (f"✓ {_n} lyric lines timed to the vocals"
                        + (", word by word." if _res.get("word_by_word") else "."))
                if _chk:
                    _msg += (f" {len(_chk)} line{'s' if len(_chk) != 1 else ''} sound unclear - give "
                             f"{'them' if len(_chk) != 1 else 'it'} a listen on Sync & Verify ("
                             + ", ".join(f"{int(t) // 60}:{int(t) % 60:02d}" for t in _chk[:5])
                             + (", ..." if len(_chk) > 5 else "") + ").")
                root.after(0, lambda m=_msg: _lyr_status_var.set(m))
                log(f"  [align] ✓ Saved {_lrc_dest} ({_n} lines, source={_src})")
            except Exception as _e:
                import traceback as _tb2
                root.after(0, lambda: _lyr_status_var.set("Couldn't time the lyrics automatically - drag them into place on Sync & Verify."))
                log(f"  [align] Error: {_e}\n{_tb2.format_exc()}")

        _lyr_auto["busy"] = True
        def _guarded():
            try:
                _worker()
            finally:
                _lyr_auto["busy"] = False
                root.after(0, _auto_lyrics_tick)
        threading.Thread(target=_guarded, daemon=True).start()

    # ── Automatic lyrics ─────────────────────────────────────────────────
    # Once a tab + audio are loaded: use the tab's own lyrics if it has them;
    # otherwise look them up online, and if only plain text turns up, time it
    # to the vocals. Each step runs once per song/file - clearing the Lyrics
    # box (or loading a different file) makes it try again.
    _lyr_auto = {"fetch_tried": set(), "timed": set(), "melody_tried": set(), "busy": False,
                 "media_busy": False, "pending": None}

    def _lyr_has_embedded():
        gp = _gp_ref[0]
        if gp is None:
            return False
        try:
            return bool(gp2rs.gp_embedded_lyrics(gp)[1])
        except Exception:
            return False

    def _try_melody_lyrics(gp_path, lyr):
        """Many tabs (Songsterr especially) have the sung melody as its own
        track. Its notes are the syllables at the tab's exact timing - and the
        tab is already lined up with the audio - so lining the lyric words up
        with those notes beats timing them from the recording. Writes
        <name>_tab.lrc (timed from bar 1, moves with the bar-1 nudge) and
        switches the Lyrics box to it. Returns True if it did."""
        key = (gp_path, lyr)
        if key in _lyr_auto["melody_tried"]:
            return False
        _lyr_auto["melody_tried"].add(key)
        base = os.path.splitext(lyr)[0]
        if base.lower().endswith("_tab"):
            return False            # ours, possibly hand-edited on Sync & Verify since
        if base.lower().endswith("_lyrics"):
            base = base[:-len("_lyrics")]
        dest = base + "_tab.lrc"
        if os.path.isfile(dest):
            return False            # made once already; the user picked this file instead
        gp = _gp_ref[0]
        if gp is None:
            return False
        try:
            ti = gp2rs.gp_melody_track(gp)
            if ti is None:
                return False
            lines = gp2rs.lyric_text_lines(lyr)
            res = gp2rs.melody_lyric_timing(gp, lines, ti)
        except Exception as _me:
            log(f"  [lyrics] Couldn't use the tab's vocal melody: {_me}")
            return False
        _tn = gp.tracks[ti].findtext("Name") or f"track {ti + 1}"
        if not res:
            log(f"  [lyrics] The tab has a vocal melody ('{_tn}') but the lyrics don't fit it.")
            return False
        log(f"  [lyrics] Tab vocal melody '{_tn}': fit {res['quality']:.2f} "
            f"(lines starting after a rest {res['line_on_rest']:.0%}, "
            f"syllables on their own note {res['own_note']:.0%})")
        if res["quality"] < 0.75 or res["line_on_rest"] < 0.6:
            log("  [lyrics] Fit too loose - timing the lyrics from the recording instead.")
            return False
        try:
            gp2rs.write_tab_timed_lrc(res, dest)
        except Exception as _we:
            log(f"  [lyrics] Couldn't save {dest}: {_we}")
            return False
        log(f"  [lyrics] ✓ {len(res['lines'])} lines lined up with the tab's vocal melody → {dest}")
        _lyr_status_var.set("✓ Lyrics lined up with the vocal melody in the tab - synced like the notes.")
        vars_["lyrics"].set(dest)
        return True

    def _auto_lyrics_tick(*_):
        if _lyr_auto["pending"] is not None:
            try: root.after_cancel(_lyr_auto["pending"])
            except Exception: pass
        _lyr_auto["pending"] = root.after(700, _auto_lyrics_run)

    def _auto_lyrics_run():
        _lyr_auto["pending"] = None
        if _lyr_auto["busy"] or _lyr_auto["media_busy"]:
            return
        gp_path = vars_["gp"].get().strip()
        if not gp_path or not os.path.isfile(gp_path):
            return
        if _lyr_has_embedded():
            _lyr_status_var.set("✓ Using the lyrics built into the tab (already timed to the notes).")
            return
        lyr = vars_["lyrics"].get().strip()
        audio = vars_["audio"].get().strip()
        has_audio = bool(audio) and os.path.isfile(audio)
        if (lyr and os.path.isfile(lyr) and lyr.lower().endswith((".txt", ".lrc"))
                and not gp2rs.lrc_is_beat_relative(lyr)):
            if _try_melody_lyrics(gp_path, lyr):
                return
        if not lyr:
            # patch_tablrc_v1: lyrics that came with the tab (the PDF import
            # writes "<tab>.lrc", timed to the tab's own bars) beat anything
            # found online - those are often timed to a different release
            try:
                _b = os.path.splitext(gp_path)[0]
                for _c in (_b + ".lrc", re.sub(r"_converted$", "", _b) + ".lrc"):
                    if os.path.isfile(_c) and gp2rs.lrc_is_beat_relative(_c):
                        vars_["lyrics"].set(_c)
                        _lyr_status_var.set("✓ Using the lyrics that came with the tab (already timed to its bars).")
                        return
            except Exception:
                pass
            if not has_audio:
                _lyr_status_var.set("Lyrics are found and timed automatically once the audio is in.")
                return
            artist, title = vars_["artist"].get().strip(), vars_["title"].get().strip()
            key = (artist.lower(), title.lower())
            if artist and title and vars_["out"].get().strip() and key not in _lyr_auto["fetch_tried"]:
                _lyr_auto["fetch_tried"].add(key)
                _do_fetch_lyrics()
            return
        if not os.path.isfile(lyr):
            return
        if lyr.lower().endswith(".txt"):
            if not has_audio:
                _lyr_status_var.set("Lyrics found - they'll be timed to the vocals once the audio is in.")
                return
            key = (lyr, audio)
            if key not in _lyr_auto["timed"]:
                _lyr_auto["timed"].add(key)
                _do_ai_timestamps()
        elif not _lyr_status_var.get().startswith("✓"):
            _lyr_status_var.set("✓ Timed lyrics ready - fine-tune them on Sync & Verify if needed.")

    for _lk in ("gp", "audio", "lyrics", "out"):
        vars_[_lk].trace_add("write", _auto_lyrics_tick)
    _lyr_status_var.trace_add("write", _side_refresh)
    _side_refresh()


    # Album art preview (top-right): the cover that actually goes into the CDLC.
    # (This used to show the YouTube video's thumbnail with a video player,
    # which isn't the album art - the Media Inspector previews videos.)
    styled(tk.Label(files_right, text="ALBUM ART  (shown in Rocksmith)", font=("Segoe UI", 8)),
           fg="muted", bg="card").pack(anchor="w", pady=(6, 2))
    art_box = styled(tk.Frame(files_right, highlightthickness=1, width=200, height=200),
                     bg="field", highlightbackground="border")
    art_box.pack(anchor="n"); art_box.pack_propagate(False)
    art_preview = styled(tk.Label(art_box, text="", font=("Segoe UI", 9), wraplength=170), bg="field", fg="dim")
    art_preview.pack(expand=True, fill="both")
    art_src_lbl = styled(tk.Label(files_right, text="", font=("Segoe UI", 8), wraplength=200, justify="left"), bg="card")
    art_src_lbl.pack(anchor="w", pady=(6, 0))

    def _refresh_art_preview(*_):
        p = vars_["art"].get().strip()
        if p and os.path.isfile(p) and HAS_PIL:
            try:
                img = Image.open(p).convert("RGB")
                w, h = img.size; side = min(w, h); x0, y0 = (w - side) // 2, (h - side) // 2
                img = img.crop((x0, y0, x0 + side, y0 + side)).resize((198, 198), Image.Resampling.LANCZOS)
                ph = ImageTk.PhotoImage(img)
                art_preview.configure(image=ph, text=""); art_preview._photo = ph
                base = os.path.basename(p).lower()
                if base == "cover_yt.jpg":
                    art_src_lbl.configure(fg=COL["warn"], text="This is the YouTube thumbnail - no iTunes cover "
                                          "was found. Drop the real cover in the Album Art box.")
                else:
                    art_src_lbl.configure(fg=COL["dim"], text="Cover from iTunes." if base == "cover.jpg" else "Your image.")
                return
            except Exception:
                pass
        art_preview.configure(image="", text="No album art yet - it's fetched with the audio, "
                                             "or drop an image in the Album Art box.")
        art_src_lbl.configure(text="")
    _refresh_art_preview()
    vars_["art"].trace_add("write", lambda *_: root.after(50, _refresh_art_preview))

    # --- SECTION 2: SONG INFO ---
    meta_card = make_card(content, "Song Info", "Filled in from the tab and iTunes - edit anything that's wrong.")
    meta_card.columnconfigure(0, weight=1); meta_card.columnconfigure(1, weight=1)

    col_label(meta_card, "TITLE", 0, 0); col_label(meta_card, "ARTIST", 0, 1, padx=(12, 0))
    col_label(meta_card, "YEAR", 0, 2, padx=(12, 0)); col_label(meta_card, "VOLUME (dB)", 0, 3, padx=(12, 0))
    plain_field(meta_card, 1, 0, vars_["title"]); plain_field(meta_card, 1, 1, vars_["artist"], padx=(12, 0))
    plain_field(meta_card, 1, 2, vars_["year"], padx=(12, 0), width=6); plain_field(meta_card, 1, 3, vars_["volume"], padx=(12, 0), width=7)

    col_label(meta_card, "ALBUM", 2, 0); plain_field(meta_card, 3, 0, vars_["album"])

    styled(tk.Frame(meta_card, height=1), bg="border").grid(row=4, column=0, columnspan=4, sticky="ew", pady=(6, 10))
    col_label(meta_card, "BAR 1 STARTS AT (sec)", 5, 0)
    col_label(meta_card, "SONG TEMPO (BPM)", 5, 1, padx=(12, 0))
    plain_field(meta_card, 6, 0, vars_["leadin"], width=9)

    bpm_row = styled(tk.Frame(meta_card), bg="card")
    bpm_row.grid(row=6, column=1, sticky="w", padx=(12, 0), pady=(0, 8))
    ef_bpm = styled(tk.Frame(bpm_row, highlightthickness=1), bg="field", highlightbackground="border")
    ef_bpm.pack(side="left", ipady=1)
    e_bpm = styled(tk.Entry(ef_bpm, textvariable=vars_["bpm"], relief="flat", font=("Segoe UI", 10), bd=4, highlightthickness=0, width=9), bg="field", fg="fg", insertbackground="accent_hi")
    e_bpm.pack(side="left")
    e_bpm.bind("<FocusIn>", lambda ev: _hl(ef_bpm, "accent")); e_bpm.bind("<FocusOut>", lambda ev: _hl(ef_bpm, "border"))

    styled(tk.Label(meta_card, textvariable=align_status_var, font=("Segoe UI", 8), justify="left", wraplength=300), fg="dim", bg="card").grid(row=7, column=0, sticky="w", pady=(2, 0))
    styled(tk.Label(meta_card, text="Read from the tab's tempo map.", font=("Segoe UI", 8), justify="left", wraplength=300), fg="dim", bg="card").grid(row=7, column=1, sticky="w", padx=(12, 0), pady=(2, 0))


    # --- SECTION 3: ARRANGEMENTS ---
    arr_card = make_card(content, "Arrangements & Tones", "Which parts go in, and their tones - Auto borrows a matching tone from the official Rocksmith songs.")
    arr_hint = styled(tk.Label(arr_card, text="Load a .gp file above to see tracks.", font=("Segoe UI", 9)), fg="muted", bg="card"); arr_hint.pack(anchor="w")
    arr_grid = styled(tk.Frame(arr_card), bg="card"); arr_grid.pack(fill="x", pady=(8, 0))

    # --- SECTION 4: DLC CONFIGURATION ---
    cfg_card = make_card(content, "DLC Output Configuration", "Rocksmith settings stored in the song.")
    cfg_f = styled(tk.Frame(cfg_card), bg="card"); cfg_f.pack(fill="x")

    styled(tk.Label(cfg_f, text="APP ID", font=("Segoe UI", 8)), fg="muted", bg="card").pack(side="left")
    _ae_ef = styled(tk.Frame(cfg_f, highlightthickness=1), bg="field", highlightbackground="border"); _ae_ef.pack(side="left", padx=(6, 20))
    ae = styled(tk.Entry(_ae_ef, textvariable=vars_["appid"], font=("Segoe UI", 10), width=10, relief="flat", bd=4, highlightthickness=0), bg="field", fg="fg", insertbackground="accent_hi")
    ae.pack()
    ae.bind("<FocusIn>", lambda ev, f=_ae_ef: _hl(f, "accent")); ae.bind("<FocusOut>", lambda ev, f=_ae_ef: _hl(f, "border"))

    styled(tk.Label(cfg_f, text="GLOBAL SCROLL SPEED", font=("Segoe UI", 8)), fg="muted", bg="card").pack(side="left")
    _se_ef = styled(tk.Frame(cfg_f, highlightthickness=1), bg="field", highlightbackground="border"); _se_ef.pack(side="left", padx=(6, 20))
    se = styled(tk.Entry(_se_ef, textvariable=vars_["scroll_speed"], font=("Segoe UI", 10), width=5, relief="flat", bd=4, highlightthickness=0), bg="field", fg="fg", insertbackground="accent_hi")
    se.pack()
    se.bind("<FocusIn>", lambda ev, f=_se_ef: _hl(f, "accent")); se.bind("<FocusOut>", lambda ev, f=_se_ef: _hl(f, "border"))

    styled(tk.Label(cfg_f, text="PITCH (Hz)", font=("Segoe UI", 8)), fg="muted", bg="card").pack(side="left")
    _pe_ef = styled(tk.Frame(cfg_f, highlightthickness=1), bg="field", highlightbackground="border"); _pe_ef.pack(side="left", padx=(6, 20))
    pe = styled(tk.Entry(_pe_ef, textvariable=vars_["pitch"], font=("Segoe UI", 10), width=6, relief="flat", bd=4, highlightthickness=0), bg="field", fg="fg", insertbackground="accent_hi")
    pe.pack()
    pe.bind("<FocusIn>", lambda ev, f=_pe_ef: _hl(f, "accent")); pe.bind("<FocusOut>", lambda ev, f=_pe_ef: _hl(f, "border"))

    styled(tk.Label(cfg_f, text="TUNING SHIFT (semitones)", font=("Segoe UI", 8)), fg="muted", bg="card").pack(side="left")
    _ts_ef = styled(tk.Frame(cfg_f, highlightthickness=1), bg="field", highlightbackground="border"); _ts_ef.pack(side="left", padx=(6, 20))
    tse = styled(tk.Entry(_ts_ef, textvariable=vars_["tune_shift"], font=("Segoe UI", 10), width=4, relief="flat", bd=4, highlightthickness=0), bg="field", fg="fg", insertbackground="accent_hi")
    tse.pack()
    tse.bind("<FocusIn>", lambda ev, f=_ts_ef: _hl(f, "accent")); tse.bind("<FocusOut>", lambda ev, f=_ts_ef: _hl(f, "border"))
    styled(tk.Label(cfg_card, textvariable=tune_status_var, font=("Segoe UI", 8), justify="left", anchor="w",
                    wraplength=1000), fg="dim", bg="card").pack(anchor="w", pady=(8, 0))

    # --- SECTION 5: PACKER ---
    out_card = make_card(content, "Advanced Packer Settings", "How the .psarc is built and signed.")
    psarc_row = styled(tk.Frame(out_card), bg="card"); psarc_row.pack(fill="x", pady=(0, 6))
    ttk.Checkbutton(psarc_row, variable=psarc_var, text="Build final .psarc (via RSDDC_Build2)", style="TCheckbutton").pack(side="left")
    # Charter name (DLC Builder Guide): signs every chart and starts the DLC key
    # so your builds never clash with another chart of the same song.
    charter_row = styled(tk.Frame(out_card), bg="card"); charter_row.pack(fill="x", pady=(4, 0))
    charter_row.columnconfigure(0, weight=1)
    col_label(charter_row, "CHARTER NAME  (your signature - shown as the chart's author and used in the DLC key)", 0, 0)
    plain_field(charter_row, 1, 0, vars_["charter"], width=28)
    # CustomsForge: numbers with one period, and the version on the site has
    # to match the file's - raise it for every update you upload
    col_label(charter_row, "VERSION  (numbers and one period, e.g. 1.0 - raise it for each update you upload to CustomsForge)", 2, 0)
    plain_field(charter_row, 3, 0, vars_["version"], width=8)

    # --- SECTION 6: SPOTIFY (optional) ---
    sp_card = make_card(content, "Song Info from Spotify  (optional)",
                        "Better song names, albums, covers - and the real length to pick the right YouTube upload.")
    styled(tk.Label(sp_card, text=(
        "Connected, RS Studio asks Spotify for each song's title, artist, album, year, cover and "
        "length (Spotify knows far more songs than Apple's list, which it uses otherwise). The audio "
        "still comes from YouTube - Spotify doesn't allow downloading songs. It needs Spotify Premium "
        "and your own free Spotify app key; both stay on this PC, so everyone sets up their own."),
        font=("Segoe UI", 9), justify="left", anchor="w", wraplength=980),
        fg="muted", bg="card").pack(anchor="w", pady=(0, 6))
    sp_row = styled(tk.Frame(sp_card), bg="card"); sp_row.pack(fill="x")
    sp_row.columnconfigure(0, weight=1)
    col_label(sp_row, "SPOTIFY CLIENT ID  (from your app on developer.spotify.com)", 0, 0)
    _sp_id_var = tk.StringVar(value=(load_settings().get("spotify_client_id") or ""))
    plain_field(sp_row, 1, 0, _sp_id_var, width=40)
    sp_btns = styled(tk.Frame(sp_card), bg="card"); sp_btns.pack(fill="x", pady=(2, 0))
    _sp_status = tk.StringVar()
    _sp_busy = [False]

    def _sp_show_status():
        if spotify_meta is None:
            _sp_status.set("Spotify support isn't in this build.")
        elif spotify_meta.connected(load_settings):
            who = load_settings().get("spotify_user") or "your account"
            _sp_status.set(f"✓ Connected as {who} - song info comes from Spotify (iTunes when it isn't there).")
        else:
            _sp_status.set("Not connected - song info comes from iTunes.")

    def _sp_connect():
        if spotify_meta is None or _sp_busy[0]:
            return
        cid = _sp_id_var.get().strip()
        _sp_busy[0] = True
        _sp_status.set("Waiting for you to allow RS Studio in your browser…")

        def _work():
            try:
                who = spotify_meta.login(cid, save_settings, log=log)
                root.after(0, lambda: log(f"  [spotify] ✓ connected as {who or 'your account'}"))
                root.after(0, _sp_show_status)
            except Exception as e:
                msg = str(e)
                root.after(0, lambda m=msg: _sp_status.set(f"✗ Couldn't connect: {m}"))
                root.after(0, lambda m=msg: log(f"  [spotify] couldn't connect: {m}"))
            finally:
                _sp_busy[0] = False
        threading.Thread(target=_work, daemon=True).start()

    def _sp_disconnect():
        if spotify_meta is not None:
            spotify_meta.logout(save_settings)
        _sp_show_status()

    def _sp_help():
        win = tk.Toplevel(root)
        win.title("Set up Spotify for RS Studio")
        win.configure(bg=COL["card"])
        win.transient(root)
        styled(tk.Label(win, text=(spotify_meta.SETUP_STEPS if spotify_meta else ""),
                        font=("Segoe UI", 10), justify="left", wraplength=560),
               fg="fg", bg="card").pack(padx=18, pady=(16, 10), anchor="w")
        bf = styled(tk.Frame(win), bg="card"); bf.pack(fill="x", padx=18, pady=(0, 16))

        def _open_dash():
            import webbrowser
            webbrowser.open(spotify_meta.DASHBOARD_URL)

        def _copy_uri():
            root.clipboard_clear(); root.clipboard_append(spotify_meta.REDIRECT_URI)
            _sp_status.set("Redirect URI copied - paste it into the app's Redirect URIs on Spotify.")
        GlassButton(bf, text="Open Spotify Dashboard ↗", command=_open_dash, font=("Segoe UI", 9),
                    padx=12, pady=4, bg=COL["accent"], fg="white").pack(side="left")
        GlassButton(bf, text="Copy Redirect URI", command=_copy_uri, font=("Segoe UI", 9),
                    padx=12, pady=4, bg=COL["card2"], fg=COL["fg"]).pack(side="left", padx=(8, 0))

    GlassButton(sp_btns, text="Connect Spotify", command=_sp_connect, font=("Segoe UI Semibold", 9),
                padx=14, pady=5, bg=COL["accent"], fg="white").pack(side="left")
    GlassButton(sp_btns, text="Disconnect", command=_sp_disconnect, font=("Segoe UI", 9),
                padx=12, pady=5, bg=COL["card2"], fg=COL["fg"]).pack(side="left", padx=(8, 0))
    GlassButton(sp_btns, text="How to set it up", command=_sp_help, font=("Segoe UI", 9),
                padx=12, pady=5, bg=COL["card2"], fg=COL["fg"]).pack(side="left", padx=(8, 0))
    styled(tk.Label(sp_btns, textvariable=_sp_status, font=("Segoe UI", 9), anchor="w"),
           fg="dim", bg="card").pack(side="left", padx=(14, 0))
    _sp_show_status()

    # ══════════════════════════════════════════════════════════════════════
    # PAGE: SYNC & VERIFY
    # ══════════════════════════════════════════════════════════════════════
    # ══════════════════════════════════════════════════════════════════════
    # PAGE: SYNC & VERIFY  (tab viewer, lyrics, track select, BPM factor)
    # ══════════════════════════════════════════════════════════════════════
    sync_page = styled(tk.Frame(page_container), bg="surface")
    pages["sync"] = sync_page
    page_header(sync_page, "Sync & Verify  —  Guitar Tab Preview")

    # ── shared state ─────────────────────────────────────────────────────
    _sv = {
        "gp":           None,       # loaded GPSong object
        "track_idx":    0,
        "notes":        [],         # list of (time, string_num, fret)
        "bar_times":    [],         # (t, quarters, bpm) per bar
        "lrc":          [],         # (time, text) pairs from .lrc
        "audio_dur":    0.0,
        "n_strings":    6,
        "proc":         None,       # ffplay process
        "t0":           None,       # monotonic() at play start
        "offset":       0.0,        # seconds when paused/seeked
        "after_id":     None,
        "loading":      False,
        "track_leadins": {},        # {ti: float} per-track leadin overrides
        "vol":           70,        # ffplay volume 0-100
        "vocal_mode":    False,     # True when the 🎤 Vocals entry is selected
        "lyric_blocks":  [],        # [(x0,x1,y0,y1,line_index)] hit-test boxes
        "lrc_dur":       {},        # {line_index: display duration override}
        "track_map":     {},        # dropdown label -> gp track index (None=Vocals)
        "_vocals_label": "",        # the Vocals dropdown entry text
        "drag_li":       None,      # lyric line index being dragged
        "drag_mode":     None,      # "move" or "dur"
        "drag_dx":       0,         # grab offset within the block
    }

    def _sv_get_leadin(ti=None):
        """Return leadin for a track — per-track override if set, else global value."""
        if ti is None:
            ti = _sv["track_idx"]
        # One timeline for every track: the build uses a single bar-1 time.
        try: v = float(vars_["leadin"].get() or 0)
        except ValueError: v = 0.0
        return max(BAR1_MIN, v)

    sync_status_var = tk.StringVar(value="Load a GP file and audio on the Main tab, then switch here to verify sync.")

    def _sv_set_status(msg):
        try: sync_status_var.set(msg)
        except Exception: pass

    def _sv_elapsed():
        if _sv["t0"] is not None:
            # until ffplay reports where the audio really is, hold still: it
            # takes a moment to start (it used to run ahead after every skip)
            if not _sv.get("clock_ok", True):
                if time.monotonic() - _sv.get("play_started", 0.0) < 1.5:
                    return _sv["offset"]
                _sv["clock_ok"] = True
            return time.monotonic() - _sv["t0"] + _sv["offset"]
        return _sv["offset"]

    # ── top control bar ───────────────────────────────────────────────────
    sv_ctrl = styled(tk.Frame(sync_page), bg="surface")
    sv_ctrl.pack(fill="x", padx=28, pady=(0, 6))

    styled(tk.Label(sv_ctrl, text="Track:", font=("Segoe UI", 9)), fg="muted", bg="surface").pack(side="left")
    sv_track_var = tk.StringVar(value="(none)")
    sv_track_cb = ttk.Combobox(sv_ctrl, textvariable=sv_track_var, state="readonly", width=32, font=("Segoe UI", 9))
    sv_track_cb.pack(side="left", padx=(4, 8))

    # Leadin + BPM-scale used to live up here; they are now in the lower
    # controls (Track Offset row + BPM scale row) so the top bar stays compact
    # and the tab / fretboard views get more room. sv_leadin_var is still the
    # shared leadin display variable, shown in the Track Offset row below.
    sv_leadin_var = tk.StringVar(value="0.00")

    # ── lyrics strip ──────────────────────────────────────────────────────
    # NOTE: the full-line label used to live here, but it duplicated the karaoke
    # word-strip below. We keep the StringVar (other code reads/sets it) but no
    # longer show a second line — the karaoke strip is the single lyric display.
    sv_lyric_var = tk.StringVar(value="")

    # ── karaoke word strip (highlights the current word as the song plays) ──
    sv_kara = styled(tk.Canvas(sync_page, height=34, highlightthickness=0), bg="surface")
    sv_kara.pack(fill="x", padx=28, pady=(0, 2))

    # ── scrubber / timeline ───────────────────────────────────────────────
    sv_scrub = styled(tk.Canvas(sync_page, height=44, highlightthickness=0, cursor="hand2"), bg="card2")
    sv_scrub.pack(fill="x", padx=28, pady=(0, 2))

    def _sv_draw_scrubber():
        sv_scrub.delete("all")
        cw = sv_scrub.winfo_width() or 900
        ch = sv_scrub.winfo_height() or 44
        dur = _sv["audio_dur"]
        elapsed = max(0.0, min(_sv_elapsed(), dur)) if dur > 0 else 0.0
        ld  = _sv_get_leadin()
        PAD = 64
        MID = ch // 2          # vertical centre
        THICK = 8              # track bar height
        T0 = MID - THICK // 2
        T1 = MID + THICK // 2
        track_w = cw - PAD * 2

        # click-hint label when no audio loaded
        if dur <= 0:
            audio_set = bool(vars_["audio"].get() and os.path.isfile(vars_["audio"].get()))
            msg = ("Loading the audio…"
                   if audio_set else
                   "No audio loaded — auto-fetch audio on the Main tab first")
            sv_scrub.create_text(cw // 2, MID, text=msg,
                                 fill=COL["accent"] if audio_set else COL["dim"],
                                 font=("Segoe UI", 9), anchor="center")
            if audio_set:
                root.after(100, _sv_load)
            return

        # track background
        sv_scrub.create_rectangle(PAD, T0, cw - PAD, T1,
                                  fill=COL["border"], outline="")

        # leadin zone (dark tint on the track bar)
        if ld > 0:
            ld_x = PAD + (ld / dur) * track_w
            ld_x = max(PAD, min(ld_x, cw - PAD))
            sv_scrub.create_rectangle(PAD, T0, ld_x, T1, fill="#2a1800", outline="")
            sv_scrub.create_line(ld_x, MID - 10, ld_x, MID + 10, fill="#7a4800", width=1)

        # progress fill
        frac   = elapsed / dur
        fill_x = PAD + frac * track_w
        sv_scrub.create_rectangle(PAD, T0, fill_x, T1, fill=COL["accent"], outline="")

        # playhead dot
        DOT = 10
        sv_scrub.create_oval(fill_x - DOT, MID - DOT, fill_x + DOT, MID + DOT,
                             fill=COL["accent_hi"], outline=COL["fg"], width=1)

        def _fmt(s):
            s = max(0, int(s)); return f"{s//60}:{s%60:02d}"
        sv_scrub.create_text(PAD - 6, MID, text=_fmt(elapsed), anchor="e",
                             fill=COL["fg"], font=("Segoe UI", 9, "bold"))
        sv_scrub.create_text(cw - PAD + 6, MID, text=_fmt(dur), anchor="w",
                             fill=COL["dim"], font=("Segoe UI", 8))

    _scrub_drag = {"was_playing": False}

    def _sv_scrub_press(event):
        _scrub_drag["was_playing"] = _sv["t0"] is not None
        if _scrub_drag["was_playing"]: _sv_stop()

    def _sv_scrub_move(event):
        dur = _sv["audio_dur"]
        if dur <= 0: return
        cw  = max(sv_scrub.winfo_width(), 1)
        PAD = 64
        frac = max(0.0, min(1.0, (event.x - PAD) / max(1, cw - PAD * 2)))
        _sv["offset"] = frac * dur
        _sv_draw_scrubber()
        _sv_draw_tab()

    def _sv_scrub_release(event):
        _sv_scrub_move(event)
        if _scrub_drag["was_playing"]: root.after(60, _sv_play)

    sv_scrub.bind("<Button-1>",       _sv_scrub_press)
    sv_scrub.bind("<B1-Motion>",      _sv_scrub_move)
    sv_scrub.bind("<ButtonRelease-1>", _sv_scrub_release)
    sv_scrub.bind("<Configure>",  lambda e: _sv_draw_scrubber())

    # ── tab canvas ────────────────────────────────────────────────────────
    TAB_H    = 260
    TAB_PAD  = 22   # top/bottom padding inside canvas
    VIEW_SEC = 14.0  # seconds visible
    AHEAD    = 0.3   # fraction of canvas width = playhead position

    # Per-string colours/names indexed from the LOWEST string (index 0 = low E),
    # matching gp2rs' string indexing (tuning is stored low->high). This is the
    # Rocksmith colour scheme: E red, A yellow, D blue, G orange, B green, e purple.
    # Bass (4 strings) therefore uses only E/A/D/G — no purple/green.
    RS_STR_COLS  = ["#e0432a", "#e6c619", "#3a7bff", "#e07b1a", "#2fbf4f", "#b05cff"]
    RS_STR_NAMES = ["E", "A", "D", "G", "B", "e"]

    # The tab/timeline view absorbs all leftover vertical space (expand=True);
    # the fretboard panel below it keeps a fixed height so it always renders in
    # full and never gets squeezed/cut off when the window is short.
    sv_tab = styled(tk.Canvas(sync_page, height=TAB_H, highlightthickness=0, cursor="crosshair"), bg="card")
    sv_tab.pack(fill="both", expand=True, padx=28, pady=(0, 6))

    # ── fretboard panel (lights up the notes sounding at the playhead) ──────
    FB_FRETS = 24  # real guitars commonly go past 18; 24 covers virtually all CDLC
    FB_HEIGHT = 170
    sv_fret = styled(tk.Canvas(sync_page, height=FB_HEIGHT, highlightthickness=0), bg="panel2")
    sv_fret.pack(fill="x", expand=False, padx=28, pady=(0, 6))

    def _sv_string_ys(canvas_h=None, n=None):
        h = canvas_h or sv_tab.winfo_height() or TAB_H
        n = n or _sv["n_strings"] or 6
        pad = TAB_PAD
        span = h - pad * 2
        gap  = span / max(1, n - 1)
        return [pad + i * gap for i in range(n)]  # index 0 = high e (top)

    def _sv_draw_fretboard():
        """Fretboard view: light up the notes sounding around the playhead."""
        try:
            sv_fret.delete("all")
        except Exception:
            return
        cw = sv_fret.winfo_width() or 900
        ch = sv_fret.winfo_height() or 120
        n  = _sv["n_strings"] or 6
        pad_l, pad_r, pad_t, pad_b = 26, 10, 12, 16
        nfr = FB_FRETS

        # Real fretboards taper: each fret is closer to the next as you move up
        # the neck (12th-root-of-2 scale, same ratio every luthier uses). Frets
        # 1-12 take up half the board and 13+ get visibly skinnier, matching an
        # actual guitar instead of evenly-spaced boxes.
        _rel = [1.0 - 2.0 ** (-f / 12.0) for f in range(nfr + 1)]
        _norm = _rel[-1] or 1.0
        edges = [pad_l + (cw - pad_l - pad_r) * (r / _norm) for r in _rel]

        def _cell_x(f):  # center x of the cell just behind fret wire f (f=1..nfr)
            return (edges[f - 1] + edges[f]) / 2.0

        rows = n
        rh  = (ch - pad_t - pad_b) / max(1, rows - 1)
        ys  = [pad_t + i * rh for i in range(rows)]
        # row i = string index i (low E first); matches note s -> ys[s] mapping.
        labels = [RS_STR_NAMES[i] if i < 6 else str(i) for i in range(n)]
        # inlays (standard single-dot frets + double dots at the octave marks)
        for f in (3, 5, 7, 9, 12, 15, 17, 19, 21, 24):
            if f <= nfr:
                ix = _cell_x(f)
                dots = [0] if f not in (12, 24) else [-7, 7]
                for dy in dots:
                    cy = (pad_t + ch - pad_b) // 2 + dy
                    sv_fret.create_oval(ix - 3, cy - 3, ix + 3, cy + 3,
                                        fill="#16203a", outline="")
        # fret wires + numbers
        for f in range(nfr + 1):
            x = edges[f]
            sv_fret.create_line(x, pad_t - 4, x, ch - pad_b + 4,
                                fill="#243150", width=3 if f == 0 else 1)
            if f > 0:
                sv_fret.create_text(_cell_x(f), ch - 3, text=str(f),
                                    fill="#3a4a66", font=("Segoe UI", 7), anchor="s")
        # strings + names
        for i, y in enumerate(ys):
            sv_fret.create_line(pad_l, y, cw - pad_r, y, fill="#2a3550", width=1)
            sv_fret.create_text(10, y, text=labels[i], fill="#556688", font=("Courier", 8))
        # gather the notes sounding right now (lights up as dots)
        cur = _sv_elapsed()
        WIN = 0.13
        active = []   # (string_index, fret)
        for nd in (_sv.get("notes") or []):
            t = nd["t"]; sus = nd.get("sus", 0.0) or 0.0
            if not (t - WIN <= cur <= t + max(sus, WIN)):
                continue
            s = max(0, min(nd["s"], n - 1))
            fret = nd["fret"]
            if fret < 0:
                continue
            active.append((s, min(fret, nfr), t))

        # ── Fret-Hand Position: anchor box on the held hand shape ───────────
        # This used to recompute its own local "anchor" every frame from
        # whatever notes fell in a +/-0.6s window around the playhead — a
        # from-scratch guess that didn't match the real chart at all, since
        # the actual export uses build_anchors() over the WHOLE note stream
        # with proper forward-merging (an anchor covers as long a run of
        # notes as fits a 4-fret hand span, not just what's nearby in time).
        # That mismatch is exactly what made the box jump around and show
        # the wrong finger for a note that's actually part of one long,
        # steady hand position in the real chart. Now it just looks up the
        # anchor that's actually active at the playhead from _sv["anchors"]
        # (computed in _sv_reparse_notes with the same call the real build
        # makes), so the preview matches what you'll actually get in-game.
        anchor, a_width = None, 4
        _anchors = _sv.get("anchors") or []
        # the notes light up WIN early, so the hand box looks that far ahead too
        for _a_t, _a_fret, _a_width in _anchors:
            if _a_t <= cur + WIN:
                anchor, a_width = _a_fret, int(round(_a_width or 4))
            else:
                break
        if anchor is not None:
            bx0 = edges[max(0, anchor - 1)]
            bx1 = edges[min(nfr, anchor - 1 + max(4, a_width))]
            sv_fret.create_rectangle(bx0, pad_t - 6, bx1, ch - pad_b + 6,
                                     fill=COL["accent"], outline="", stipple="gray12")
            sv_fret.create_rectangle(bx0, pad_t - 6, bx1, ch - pad_b + 6,
                                     outline=COL["accent"], width=2)
            # label on the box's top edge, on a backing so it reads cleanly (it
            # used to sit above the box and got cut off by the canvas edge)
            _lid = sv_fret.create_text(bx0 + 6, 0, text=f"FHP {anchor}", anchor="nw",
                                       fill=COL["accent_hi"], font=("Segoe UI Semibold", 7))
            _lb = sv_fret.bbox(_lid)
            if _lb:
                _bg = sv_fret.create_rectangle(_lb[0] - 3, _lb[1], _lb[2] + 3, _lb[3],
                                               fill=sv_fret.cget("bg"), outline="")
                sv_fret.tag_raise(_lid, _bg)

        # ── draw notes with finger numbers (1-4; 0 = open string) ───────────
        _cf = _sv.get("chord_fingers") or {}
        for (s, fret, nt) in active:
            y = ys[s]
            cx = (pad_l - 9) if fret == 0 else _cell_x(fret)
            scol = RS_STR_COLS[s] if s < 6 else COL["accent"]
            r = 9
            sv_fret.create_oval(cx - r, y - r, cx + r, y + r, fill=scol, outline="#ffffff", width=1)
            sv_fret.create_text(cx, y, text=str(fret), fill="#06121f",
                                font=("Segoe UI Semibold", 8))
            # finger badge: 0 for open, else position within the FHP box
            _ms = int(round(nt * 1000))
            _chf = _cf.get((_ms, s), _cf.get((_ms - 1, s), _cf.get((_ms + 1, s))))
            if fret == 0:
                fng = "0"
            elif _chf is not None and _chf > 0:
                fng = str(_chf)                            # the chart's chord fingering
            elif anchor is not None:
                fng = str(max(1, min(4, fret - anchor + 1)))
            else:
                fng = ""
            if fng:
                if y - r - 6 >= 5:
                    fx, fy = cx, y - r - 6          # above the note
                else:
                    # top string: no room above (it used to be pushed down onto
                    # the fret number) - put it beside the note instead
                    fx, fy = cx + r + 6, y - 3
                sv_fret.create_text(fx, fy, text=fng, fill="#ffffff",
                                    font=("Segoe UI Semibold", 8))

    def _sv_word_starts(t_line, text, n):
        """Start time of each word of the lyric line at t_line, from the
        .wordtimes.json beside the lyrics file (or None)."""
        lp = vars_["lyrics"].get()
        key = (lp, id(_sv.get("lrc")))
        if _sv.get("wt_key") != key:
            _sv["wt_key"], _sv["wt"] = key, None
            try:
                wp = os.path.splitext(lp)[0] + ".wordtimes.json"
                if lp and os.path.isfile(wp) and not gp2rs.lrc_is_beat_relative(lp):
                    with open(wp, encoding="utf-8") as f:
                        _sv["wt"] = json.load(f)
            except Exception:
                _sv["wt"] = None
        wt = _sv.get("wt")
        if not wt:
            return None
        try:
            lo = float(vars_["lrc_offset"].get() or 0.0)
        except ValueError:
            lo = 0.0
        want = " ".join(text.split())
        best, bd = None, 2.0
        for e in wt:
            try:
                d = abs(float(e["t"]) - (t_line - lo))
            except Exception:
                continue
            if d < bd and " ".join(str(e.get("text", "")).split()) == want:
                best, bd = e, d
        ws = (best or {}).get("words") or []
        if len(ws) != n or not all(ws):
            return None
        return [t_line + (float(w[0]) - float(best["t"])) for w in ws]

    def _sv_draw_kara():
        """Karaoke strip: draw the current lyric line, highlighting the word being
        sung now. Word timing is the line's span split evenly, capped at 0.5s so
        words don't smear across long gaps to the next line."""
        try:
            sv_kara.delete("all")
        except Exception:
            return
        cw = sv_kara.winfo_width() or 900
        ch = sv_kara.winfo_height() or 34
        lrc = _sv.get("lrc") or []
        if not lrc:
            return
        cur = _sv_elapsed()
        idx = -1
        for i, (t, _x) in enumerate(lrc):
            if t <= cur:
                idx = i
            else:
                break
        if idx < 0:
            sv_kara.create_text(cw // 2, ch // 2, text=lrc[0][1][:80],
                                fill="#5a6a85", font=("Segoe UI", 12))
            return
        t_line, text = lrc[idx]
        t_next = lrc[idx + 1][0] if idx + 1 < len(lrc) else t_line + 4.0
        toks = text.split()
        if not toks:
            return
        starts = _sv_word_starts(t_line, text, len(toks))
        if starts:
            active = 0
            for j, st in enumerate(starts):
                if cur >= st:
                    active = j
        else:
            span = max(0.4, t_next - t_line)
            step = min(span / len(toks), 0.5)
            active = len(toks) - 1
            for j in range(len(toks)):
                if cur < t_line + (j + 1) * step:
                    active = j
                    break
        fnt = ("Segoe UI Semibold", 13)
        widths = []
        for tok in toks:
            tid = sv_kara.create_text(0, -50, text=tok, font=fnt, anchor="w")
            bb = sv_kara.bbox(tid)
            widths.append((bb[2] - bb[0]) if bb else 8 * len(tok))
            sv_kara.delete(tid)
        gap = 12
        total = sum(widths) + gap * (len(toks) - 1)
        x = max(10, (cw - total) // 2)
        for j, tok in enumerate(toks):
            col = (COL["accent"] if j == active
                   else "#9fb6e0" if j < active else "#6b7a95")
            sv_kara.create_text(x, ch // 2, text=tok, anchor="w", fill=col, font=fnt)
            x += widths[j] + gap

    def _sv_draw_lyric_blocks(cw, ch, px, cur, pps):
        """Vocals mode: draw each lyric line as a draggable block on the timeline."""
        lrc = _sv.get("lrc") or []
        _sv["lyric_blocks"] = []
        if not lrc:
            sv_tab.create_text(cw // 2, ch // 2,
                               text="No lyrics loaded — fetch lyrics or set a .lrc on the Main tab",
                               fill="#445566", font=("Segoe UI", 10))
            return
        _mid = ch // 2
        y0, y1 = _mid - 28, _mid + 28
        sv_tab.create_text(cw // 2, 14, text="drag empty space to scroll the song  ·  drag a line to move it  ·  Ctrl+Z undoes a move",
                           fill="#445566", font=("Segoe UI", 8))
        dur_map = _sv.get("lrc_dur") or {}
        for li, (t, txt) in enumerate(lrc):
            nt = lrc[li + 1][0] if li + 1 < len(lrc) else t + 3.0
            d = dur_map.get(li)
            if d is None:
                d = min(max(0.6, nt - t), 4.0)
            x0 = px + (t - cur) * pps
            x1 = max(x0 + 8, px + (t + d - cur) * pps)
            if x1 < -60 or x0 > cw + 60:
                _sv["lyric_blocks"].append((x0, x1, y0, y1, li))
                continue
            played = t <= cur
            col = COL["accent"] if not played else "#3a4a6a"
            sv_tab.create_rectangle(x0, y0, x1, y1,
                                    fill="#10243f" if not played else "#0c1526",
                                    outline=col, width=2)
            # right-edge resize handle (drag to stretch/shrink where the line ends)
            hw = 7
            sv_tab.create_rectangle(x1 - hw, y0, x1, y1, fill=col, outline="")
            gy = (y0 + y1) // 2
            for _dy in (-4, 0, 4):                       # grip lines so it reads as draggable
                sv_tab.create_line(x1 - hw + 3, gy + _dy, x1 - 2, gy + _dy,
                                   fill="#0c1526", width=1)
            sv_tab.create_text(x0 + 8, (y0 + y1) // 2, text=txt[:64], anchor="w",
                               fill="#dbe6ff" if not played else "#7a8aa5",
                               font=("Segoe UI", 10))
            _sv["lyric_blocks"].append((x0, x1, y0, y1, li))

    def _sv_draw_tab():
        sv_tab.delete("all")
        _sv["lyric_blocks"] = []
        _sv_draw_kara()
        _sv_draw_fretboard()
        cw = sv_tab.winfo_width() or 900
        ch = sv_tab.winfo_height() or TAB_H
        n  = _sv["n_strings"]
        ys = _sv_string_ys(ch, n)
        px = cw * AHEAD  # playhead x
        cur = _sv_elapsed()
        pps = cw / VIEW_SEC  # pixels per second
        t_left  = cur - px / pps
        t_right = cur + (cw - px) / pps

        # String labels + colours, indexed from the lowest string (row i = string
        # index i = low E first). Bass shows E/A/D/G only (no purple/green).
        str_labels = [RS_STR_NAMES[i] if i < 6 else str(i) for i in range(n)]
        for i, y in enumerate(ys):
            scol = RS_STR_COLS[i] if i < 6 else "#2a2a44"
            sv_tab.create_line(0, y, cw, y, fill="#23233a", width=1, tags="strings")
            sv_tab.create_text(10, y, text=str_labels[i], fill=scol,
                               font=("Courier", 8, "bold"), anchor="center", tags="strings")

        # Song-start line (right edge of leadin zone)
        ld = _sv_get_leadin()
        ld_x = px + (ld - cur) * pps
        if 0 < ld_x < cw:
            sv_tab.create_line(ld_x, 0, ld_x, ch, fill="#5a3a00", width=1, dash=(4, 3))
            sv_tab.create_text(ld_x + 3, 8, text="song start", anchor="w",
                               fill="#7a5010", font=("Segoe UI", 8))

        # Song-end line: where the AUDIO ends. Notes drawn to the right of this
        # run past the end of the song (tempo/length mismatch — use Fit-to-audio
        # or BPM scale to correct).
        _adur = _sv.get("audio_dur", 0.0) or 0.0
        if _adur > 0:
            end_x = px + (_adur - cur) * pps
            if 0 < end_x < cw:
                sv_tab.create_line(end_x, 0, end_x, ch, fill="#7a1530", width=2, dash=(3, 3))
                sv_tab.create_text(end_x - 3, 8, text="song end", anchor="e",
                                   fill="#d24a63", font=("Segoe UI", 8))

        # Playhead
        sv_tab.create_line(px, 4, px, ch-4, fill=COL["accent"], width=2)
        sv_tab.create_rectangle(px-1, 0, px+1, ch, fill=COL["accent"], outline="")

        # Vocals mode: draw lyric blocks instead of guitar notes.
        if _sv.get("vocal_mode"):
            _sv_draw_lyric_blocks(cw, ch, px, cur, pps)
            return

        # Draw notes
        notes = _sv["notes"]
        if not notes:
            sv_tab.create_text(cw//2, ch//2, text="No notes yet - load a tab on the Main page",
                               fill="#445566", font=("Segoe UI", 10))
            return

        # measure bar lines
        for _bt in _sv.get("bar_times", []):
            bt = _bt[0] if isinstance(_bt, (list, tuple)) else _bt
            if t_left <= bt <= t_right:
                bx = px + (bt - cur) * pps
                sv_tab.create_line(bx, 0, bx, ch, fill="#1c2740", width=1)

        for nd in notes:
            t = nd["t"]
            if t < t_left - 0.6 or t > t_right + 0.6:
                continue
            s = max(0, min(nd["s"], n - 1))  # clamp instead of skip
            x = px + (t - cur) * pps
            y = ys[s]
            played = t < cur
            scol = RS_STR_COLS[s] if s < 6 else COL["accent"]
            fg_col = "#3a3a5a" if played else scol
            # sustain bar
            sus = nd.get("sus", 0.0) or 0.0
            if sus > 0.05:
                x2 = px + (t + sus - cur) * pps
                sv_tab.create_line(x + 10, y, max(x + 10, x2), y, fill=fg_col, width=3)
            # note box + fret
            sv_tab.create_rectangle(x-10, y-9, x+10, y+9,
                                    fill="#0a0f20" if played else "#0d1830",
                                    outline=fg_col if not played else "#2a2a44", width=1)
            sv_tab.create_text(x, y, text=str(nd["fret"]),
                               fill=fg_col, font=("Courier", 9, "bold"))
            # technique glyphs
            if nd.get("palm"):
                sv_tab.create_text(x, y-14, text="✕", fill="#8aa0c0", font=("Segoe UI", 7, "bold"))
            if nd.get("harm"):
                sv_tab.create_text(x-12, y-10, text="◇", fill="#8aa0c0", font=("Segoe UI", 8))
            if nd.get("hammer"):
                sv_tab.create_text(x, y+15, text="H", fill="#9fb6e0", font=("Segoe UI", 7, "bold"))
            if nd.get("bend"):
                sv_tab.create_text(x+13, y-9, text="↑", fill=fg_col, font=("Segoe UI", 9, "bold"))
            if nd.get("slide"):
                sv_tab.create_line(x+8, y+7, x+17, y-7, fill=fg_col, width=2)
            if nd.get("trem"):
                sv_tab.create_text(x, y+15, text="≈", fill="#9fb6e0", font=("Segoe UI", 8))
            if nd.get("vib"):
                sv_tab.create_text(x+13, y+8, text="∿", fill="#9fb6e0", font=("Segoe UI", 8))

    def _sv_update_lyric():
        if not _sv["lrc"]:
            sv_lyric_var.set("")
            return
        cur = _sv_elapsed()
        best = ""
        for (t, txt) in _sv["lrc"]:
            if t <= cur:
                best = txt
        sv_lyric_var.set(best)

    def _sv_tick():
        if _sv["t0"] is not None:
            _sv_draw_tab()
            _sv_draw_scrubber()
            _sv_update_lyric()
            dur = _sv["audio_dur"]
            if dur > 0 and _sv_elapsed() >= dur:
                _sv["t0"] = None
                _sv["offset"] = 0.0
                _sv["proc"] = None
                try: sv_play_btn.configure(text="▶  Play")
                except Exception: pass
                _sv_draw_scrubber()
                return
            _sv["after_id"] = root.after(16, _sv_tick)   # ~60 fps

    # ── canvas events ─────────────────────────────────────────────────────
    _tab_drag = {"was_playing": False, "anchor_x": 0, "anchor_t": 0.0}

    def _sv_tab_press(event):
        if _sv.get("vocal_mode"):
            _sv["drag_li"] = None
            # Freeze playback while dragging so the moving playhead doesn't fight
            # the cursor (this was the "buggy drag"). We pin an anchor at the grab
            # point and move relative to it, independent of elapsed time.
            _sv["drag_was_playing"] = _sv["t0"] is not None
            _sv["vscrub"] = False
            _sv["drag_moved"] = False
            for (x0, x1, y0, y1, li) in _sv.get("lyric_blocks", []):
                if x0 - 6 <= event.x <= x1 + 8 and y0 <= event.y <= y1:
                    _sv["drag_li"] = li
                    _sv["drag_mode"] = "dur" if (x1 - event.x) <= 12 else "move"
                    _sv["drag_anchor_x"] = event.x
                    _sv["drag_orig_t"] = _sv["lrc"][li][0]
                    _sv["drag_orig_d"] = (_sv.get("lrc_dur", {}) or {}).get(li)
                    # one step of undo (Ctrl+Z) for the line about to move
                    _sv["lrc_undo"] = (list(_sv["lrc"]), dict(_sv.get("lrc_dur") or {}))
                    break
            if _sv["drag_was_playing"]:
                _sv_stop()
            if _sv.get("drag_li") is None:
                # not on a line: the timeline scrubs, same as the guitar view
                _sv["vscrub"] = True
                _tab_drag["was_playing"] = _sv["drag_was_playing"]
                _tab_drag["anchor_x"] = event.x
                _tab_drag["anchor_t"] = _sv_elapsed()
            return
        _tab_drag["was_playing"] = _sv["t0"] is not None
        _tab_drag["anchor_x"] = event.x
        _tab_drag["anchor_t"] = _sv_elapsed()
        if _tab_drag["was_playing"]: _sv_stop()

    def _sv_tab_move(event):
        if _sv.get("vocal_mode"):
            li = _sv.get("drag_li")
            if li is None:
                if _sv.get("vscrub"):
                    dur = _sv["audio_dur"]
                    if dur > 0:
                        cw = max(sv_tab.winfo_width(), 1)
                        t = _tab_drag["anchor_t"] + (event.x - _tab_drag["anchor_x"]) / (cw / VIEW_SEC)
                        _sv["offset"] = max(0.0, min(t, dur))
                        _sv_draw_scrubber()
                        _sv_draw_tab()
                return
            # a click is not a drag: only move a line once the mouse really moves
            if not _sv.get("drag_moved"):
                if abs(event.x - _sv.get("drag_anchor_x", event.x)) < 5:
                    return
                _sv["drag_moved"] = True
            cw  = max(sv_tab.winfo_width(), 1)
            pps = cw / VIEW_SEC
            lrc = _sv["lrc"]
            # Move relative to the pinned grab anchor — robust whether or not the
            # song is playing, and never snaps to the playhead.
            dt = (event.x - _sv.get("drag_anchor_x", event.x)) / pps
            if _sv.get("drag_mode") == "dur":
                base_d = _sv.get("drag_orig_d")
                if base_d is None:           # no explicit duration yet → default
                    nt = lrc[li + 1][0] if li + 1 < len(lrc) else lrc[li][0] + 3.0
                    base_d = min(max(0.6, nt - lrc[li][0]), 4.0)
                _sv.setdefault("lrc_dur", {})[li] = max(0.3, round(base_d + dt, 3))
            else:
                new_t = max(0.0, round(_sv.get("drag_orig_t", lrc[li][0]) + dt, 3))
                lrc[li] = (new_t, lrc[li][1])
            _sv_draw_tab()
            return
        dur = _sv["audio_dur"]
        if dur <= 0: return
        cw  = max(sv_tab.winfo_width(), 1)
        pps = cw / VIEW_SEC
        t   = _tab_drag["anchor_t"] + (event.x - _tab_drag["anchor_x"]) / pps
        t   = max(0.0, min(t, dur))
        _sv["offset"] = t
        _sv_draw_scrubber()
        _sv_draw_tab()

    def _sv_tab_release(event):
        if _sv.get("vocal_mode"):
            if _sv.get("drag_li") is not None:
                _sv_tab_move(event)
                _sv["drag_li"] = None
                if _sv.get("drag_moved"):
                    _sv_write_lrc()
                    _sv_set_status("Lyric line moved - Ctrl+Z puts it back.")
            elif _sv.get("vscrub"):
                _sv["vscrub"] = False
                _sv_tab_move(event)
            if _sv.get("drag_was_playing"):
                root.after(60, _sv_play)
            return
        _sv_tab_move(event)
        if _tab_drag["was_playing"]: root.after(60, _sv_play)

    def _sv_undo_lyric(_e=None):
        if current_page.get() != "sync" or not _sv.get("lrc_undo"):
            return
        _sv["lrc"], _sv["lrc_dur"] = _sv.pop("lrc_undo")
        _sv_write_lrc()
        _sv_draw_tab()
        _sv_set_status("Lyric line put back.")
    root.bind_all("<Control-z>", _sv_undo_lyric, add="+")

    sv_tab.bind("<Button-1>",       _sv_tab_press)
    sv_tab.bind("<B1-Motion>",      _sv_tab_move)
    sv_tab.bind("<ButtonRelease-1>", _sv_tab_release)
    sv_tab.bind("<Configure>", lambda e: _sv_draw_tab())

    # ── note/bar parsing ──────────────────────────────────────────────────
    def _sv_chart_hand(xml_text):
        """Hand positions [(time, fret, width)] and chord fingers
        {(time_ms, string): finger} from a chart's XML."""
        import xml.etree.ElementTree as _ET
        root_ = _ET.fromstring(xml_text.encode("utf-8") if xml_text.lstrip().startswith("<?xml") else xml_text)
        fingers = []
        for ct in root_.iter("chordTemplate"):
            fingers.append([int(ct.get(f"finger{i}", "-1") or -1) for i in range(6)])
        lv = None
        for _lv in root_.iter("level"):
            if lv is None or int(_lv.get("difficulty", "0")) > int(lv.get("difficulty", "0")):
                lv = _lv
        anchors, cf = [], {}
        if lv is not None:
            for a in lv.iter("anchor"):
                anchors.append((float(a.get("time")), int(a.get("fret")), float(a.get("width") or 4)))
            for c in lv.iter("chord"):
                t = float(c.get("time")); cid = int(c.get("chordId", "0"))
                if not (0 <= cid < len(fingers)):
                    continue
                for cn in c.iter("chordNote"):
                    st = int(cn.get("string", "0"))
                    if 0 <= st < 6:
                        cf[(int(round(t * 1000)), st)] = fingers[cid][st]
        # how long each note really rings in the chart: {(time_ms, string): seconds}
        sus = {}
        if lv is not None:
            for nn_ in lv.iter("note"):
                sus[(int(round(float(nn_.get("time")) * 1000)), int(nn_.get("string", "0")))] = float(nn_.get("sustain") or 0)
            for c in lv.iter("chord"):
                for cn in c.iter("chordNote"):
                    sus[(int(round(float(c.get("time")) * 1000)), int(cn.get("string", "0")))] = float(cn.get("sustain") or 0)
        _sv["chart_sus"] = sus
        anchors.sort()
        return anchors, cf

    def _sv_reparse_notes():
        gp = _sv.get("gp")
        if not gp: return
        ti    = _sv["track_idx"]
        ld    = _sv_get_leadin(ti)
        bfs   = float(vars_["bpm_factor"].get() or 1.0)
        try:
            # Use the full converter (same path as the build) so we get technique
            # flags + sustain, not just bare (time,string,fret).
            notes_rs, beats, bar_times = gp2rs.convert_track(gp, ti, ld, bpm_scale=bfs)
            notes = []
            for nn in notes_rs:
                notes.append({
                    "t": getattr(nn, "time", 0.0), "s": nn.string, "fret": nn.fret,
                    "sus": getattr(nn, "sustain", 0.0) or 0.0,
                    "palm": bool(getattr(nn, "palm", False) or getattr(nn, "mute", False)),
                    "hammer": bool(getattr(nn, "hammer", False) or getattr(nn, "pull", False)),
                    "bend": (getattr(nn, "max_bend", 0) or 0) > 0,
                    "vib": bool(getattr(nn, "vibrato", False)),
                    "slide": (getattr(nn, "slide_to", -1) or -1) > 0
                             or (getattr(nn, "uslide_to", -1) or -1) > 0,
                    "trem": bool(getattr(nn, "tremolo", False)),
                    "harm": bool(getattr(nn, "harmonic", False)),
                })
            _sv["notes"]     = notes
            _sv["bar_times"] = bar_times
            # Real fret-hand-position anchors — same computation the actual
            # build uses (group_chords + build_anchors), so the fretboard
            # preview's FHP box matches what really ends up in the chart
            # instead of a separate local guess (see _sv_draw_fretboard).
            # The preview reads its hand positions and chord fingers straight
            # out of the chart the build writes (make_arrangement), so it can't
            # drift from what you get in game (it used to redo the anchors on
            # its own - without the bass settings - and guessed chord fingers
            # from the hand position instead of the chart's chord shapes).
            _sv["chord_fingers"] = {}
            try:
                _is_bass_t = gp.track_kind(ti) == "bass"
                _xa = SimpleNamespace(arr="Bass" if _is_bass_t else "Lead", leadin=ld, title="",
                                      artist="", album="", year="", bpm_scale=bfs,
                                      audio_duration=(_sv.get("audio_dur") or None), count_in=2,
                                      cent_offset=0.0, lyric_lines=[], erb=False)
                _sv["chart_sus"] = {}
                _sv["anchors"], _sv["chord_fingers"] = _sv_chart_hand(gp2rs.make_arrangement(gp, ti, _xa)[0])
                # sustains as the chart has them (cut before the next note), not as the tab writes them
                _cs = _sv.get("chart_sus") or {}
                if _cs:
                    for _nd in notes:
                        _k = (int(round(_nd["t"] * 1000)), _nd["s"])
                        for _d in (0, -1, 1):
                            if (_k[0] + _d, _k[1]) in _cs:
                                _nd["sus"] = _cs[(_k[0] + _d, _k[1])]
                                break
            except Exception:
                try:
                    _singles, _chords, _templ, _hints = gp2rs.group_chords(notes_rs)
                    _stream = []
                    for _n in _singles:
                        _stream.append((_n.time, _n.fret if _n.fret > 0 else 0, _n.fret))
                    for _t, _cid, _grp in _chords:
                        _fr = [_gn.fret for _gn in _grp if _gn.fret > 0]
                        _stream.append((_t, min(_fr) if _fr else 0, max(_fr) if _fr else 0))
                    _stream.sort()
                    _body_end = bar_times[-1][0] if bar_times else 999.0
                    _sv["anchors"] = gp2rs.build_anchors(_stream, _body_end,
                                                         bass=gp.track_kind(ti) == "bass")
                except Exception:
                    _sv["anchors"] = []
            n_str = _sv["n_strings"]
            out_of_range = sum(1 for nd in notes if nd["s"] < 0 or nd["s"] >= n_str)
            # Routine parse info goes to the log only — the status bar under the
            # tab view is reserved for things you actually need to act on.
            log(f"  [sync] Track {ti}: {len(notes)} notes "
                f"({out_of_range} out-of-range) · n_strings={n_str} · leadin={ld:.2f}s")
            if out_of_range:
                _sv_set_status(f"⚠ {out_of_range} note(s) out of string range on this track.")
            else:
                _sv_set_status("")
            _sv_draw_tab()
        except Exception as ex:
            import traceback as _tb
            _sv_set_status(f"Parse error track {ti}: {ex} — {_tb.format_exc().splitlines()[-1]}")

    def _sv_load():
        if _sv["loading"]: return
        gp_path    = vars_["gp"].get()
        audio_path = vars_["audio"].get()
        lrc_path   = vars_["lyrics"].get()
        if not gp_path or not os.path.isfile(gp_path):
            _sv_set_status("No GP file loaded — set one on the Main tab first.")
            return
        _sv["loading"] = True
        _sv["_loaded_key"] = (gp_path, audio_path, lrc_path)
        _sv_set_status("Loading GP file…")

        def _worker():
            try:
                gp = gp2rs.GPSong(gp_path)
                track_names = gp.track_names()
                _sv["gp"] = gp
                _sv["n_strings"] = len(gp.tuning(_sv["track_idx"]))
                dur = 0.0
                if audio_path and os.path.isfile(audio_path):
                    dur = get_wav_duration(audio_path) or 0.0
                _sv["audio_dur"] = dur
                # Parse .lrc / .txt into (time, text) pairs
                lrc = []
                if lrc_path and os.path.isfile(lrc_path):
                    try:
                        import re as _re
                        with open(lrc_path, "r", encoding="utf-8") as f:
                            raw_lines = f.readlines()
                        # pdf2gp's .lrc is timed from the tab (bar 1 = 0) - place it
                        # from bar 1 like the build does, not from the audio start.
                        _beat_rel = gp2rs.lrc_is_beat_relative(lrc_path)
                        for line in raw_lines:
                            m = _re.match(r"\[(\d+):(\d+\.\d+)\](.*)", line.strip())
                            if m:
                                t = int(m.group(1)) * 60 + float(m.group(2))
                                if _beat_rel:
                                    t = t / (float(vars_["bpm_factor"].get() or 1.0) or 1.0) + _sv_get_leadin()
                                try:
                                    t += float(vars_["lrc_offset"].get() or 0.0)
                                except Exception:
                                    pass
                                lrc.append((max(0.0, t), m.group(3).strip()))
                        lrc.sort(key=lambda x: x[0])
                        # No timestamps found — spread lines evenly across the song
                        if not lrc:
                            plain = [l.strip() for l in raw_lines
                                     if l.strip() and not _re.match(r"^\[.{0,40}\]$", l.strip())]
                            _d = dur if dur > 0 else 240.0
                            try: leadin = float(vars_["leadin"].get() or 0)
                            except: leadin = 5.0
                            usable = max(10.0, _d - leadin - 5.0)
                            step = max(1.0, usable / max(1, len(plain)))
                            for i, txt in enumerate(plain):
                                lrc.append((leadin + i * step, txt))
                    except Exception: pass
                # If no external lyrics file, use lyrics embedded in the GP
                # (Official tabs) — already beat-aligned, no fetch needed.
                if not lrc:
                    try:
                        _ld_emb = float(vars_["leadin"].get() or 0)
                    except Exception:
                        _ld_emb = 5.0
                    try:
                        _emb_lines = gp2rs.gp_lyric_lines(
                            gp, _ld_emb, bpm_scale=float(vars_["bpm_factor"].get() or 1.0))
                        if _emb_lines:
                            lrc = _emb_lines
                            log(f"  [sync] using {len(lrc)} lyric lines embedded "
                                f"in the GP")
                    except Exception:
                        pass
                _sv["lrc"] = lrc
                # Auto-select: prefer track named "lead", else first guitar/bass
                lead_ti = None; first_guitar_ti = None
                for _ti in range(len(gp.tracks)):
                    k = gp.track_kind(_ti)
                    if k in ("guitar", "bass"):
                        if first_guitar_ti is None:
                            first_guitar_ti = _ti
                        if "lead" in track_names[_ti].lower() and lead_ti is None:
                            lead_ti = _ti
                best_ti = lead_ti if lead_ti is not None else (first_guitar_ti if first_guitar_ti is not None else 0)
                _sv["track_idx"] = best_ti
                _sv["n_strings"] = len(gp.tuning(best_ti))
                # Populate track dropdown — show kind tag after name
                # Only guitar/bass tracks, plus a Vocals entry for lyric dragging.
                _VOCALS_LABEL = "🎤 Vocals  (drag lyric lines)"
                display_names = []
                tmap = {}
                for i, nm in enumerate(track_names):
                    k = gp.track_kind(i)
                    if k not in ("guitar", "bass"):
                        continue
                    label = nm + {"guitar": " [guitar]", "bass": " [bass]"}.get(k, "")
                    if label in tmap:            # de-dupe identical track names
                        label = f"{label} ({i})"
                    display_names.append(label)
                    tmap[label] = i
                display_names.append(_VOCALS_LABEL)
                tmap[_VOCALS_LABEL] = None
                _sv["track_map"] = tmap
                _sv["_vocals_label"] = _VOCALS_LABEL
                _sv["_display_names"] = display_names
                cur_label = next((lb for lb, gi in tmap.items() if gi == best_ti),
                                 display_names[0] if display_names else "")
                root.after(0, lambda: sv_track_cb.configure(values=display_names))
                root.after(0, lambda lb=cur_label: sv_track_var.set(lb))
                _ld_init = _sv_get_leadin(best_ti)
                root.after(0, lambda: sv_leadin_var.set(f"{_ld_init:.2f}"))
                root.after(0, _sv_reparse_notes)
                nd = len(gp.track_beats(_sv["track_idx"],
                                        _sv_get_leadin(_sv["track_idx"]))[0])
                msg = (f"Loaded — {len(gp.masterbars)} bars · {nd} beats · "
                       f"audio={dur:.1f}s · {len(lrc)} lyric lines")
                root.after(0, lambda: _sv_set_status(msg))
                root.after(50, _sv_draw_scrubber)
            except Exception as ex:
                root.after(0, lambda ex=ex: _sv_set_status(f"Error: {ex}"))
            finally:
                _sv["loading"] = False

        threading.Thread(target=_worker, daemon=True).start()

    def _sv_on_track_change(event=None):
        sel = sv_track_var.get()
        tmap = _sv.get("track_map") or {}
        if sel == _sv.get("_vocals_label"):
            _sv["vocal_mode"] = True
            _sv_set_status("Vocals mode — drag each lyric line to where it's sung; "
                           "drag a line's right edge to stretch its duration.")
            _sv_draw_tab()
            return
        _sv["vocal_mode"] = False
        gi = tmap.get(sel)
        if gi is None:
            _sv_draw_tab(); return
        _sv["track_idx"] = gi
        gp = _sv.get("gp")
        if gp:
            _sv["n_strings"] = len(gp.tuning(gi))
        sv_leadin_var.set(f"{_sv_get_leadin(gi):.2f}")
        _sv_reparse_notes()
    sv_track_cb.bind("<<ComboboxSelected>>", _sv_on_track_change)

    # ── Bar 1 position: where the tab's first bar falls in the recording ──
    # Found automatically (_auto_align_run); these nudges change the same
    # value the build uses, so there's nothing to "apply".
    sv_nudge_row = styled(tk.Frame(sync_page), bg="surface")
    sv_nudge_row.pack(anchor="center", pady=(2, 2))

    styled(tk.Label(sv_nudge_row, text="Bar 1 at:", font=("Segoe UI", 9)),
           fg="muted", bg="surface").pack(side="left", padx=(0, 8))

    def _sv_bar_len():
        gp = _sv.get("gp")
        try:
            bt, _ = gp.bar_times(0.0, bpm_scale=float(vars_["bpm_factor"].get() or 1.0))
            return bt[0][1] * 60.0 / bt[0][2]
        except Exception:
            return 2.0

    GlassButton(sv_nudge_row, text="◀ 1 bar", font=("Segoe UI", 9), relief="flat", bd=0,
                padx=8, pady=4, cursor="hand2", bg=COL["card2"], fg=COL["fg"],
                command=lambda: _sv_nudge(-_sv_bar_len())).pack(side="left", padx=(0, 6))
    for (_d, _lbl) in [(-0.5,"◀ 0.5s"), (-0.1,"◀ 0.1s"), (-0.05,"◀ 0.05s")]:
        GlassButton(sv_nudge_row, text=_lbl, font=("Segoe UI", 9), relief="flat", bd=0,
                  padx=8, pady=4, cursor="hand2",
                  bg=COL["card"], fg=COL["fg"], activebackground=COL["card2"],
                  command=lambda d=_d: _sv_nudge(d)).pack(side="left", padx=2)

    styled(tk.Label(sv_nudge_row, textvariable=sv_leadin_var,
                    font=("Segoe UI Semibold", 11), width=7),
           fg="accent", bg="surface").pack(side="left", padx=8)

    for (_d, _lbl) in [(0.05,"0.05s ▶"), (0.1,"0.1s ▶"), (0.5,"0.5s ▶")]:
        GlassButton(sv_nudge_row, text=_lbl, font=("Segoe UI", 9), relief="flat", bd=0,
                  padx=8, pady=4, cursor="hand2",
                  bg=COL["card"], fg=COL["fg"], activebackground=COL["card2"],
                  command=lambda d=_d: _sv_nudge(d)).pack(side="left", padx=2)
    GlassButton(sv_nudge_row, text="1 bar ▶", font=("Segoe UI", 9), relief="flat", bd=0,
                padx=8, pady=4, cursor="hand2", bg=COL["card2"], fg=COL["fg"],
                command=lambda: _sv_nudge(_sv_bar_len())).pack(side="left", padx=(6, 0))

    styled(tk.Label(sync_page, textvariable=align_status_var, font=("Segoe UI", 8)),
           fg="dim", bg="surface").pack(anchor="center", pady=(0, 6))

    # ── Automatic line-up: as soon as a tab and audio are both loaded, find
    # where bar 1 is (and any small tempo difference) by matching the tab's
    # notes to the onsets heard in the recording (autosync.py). Runs once per
    # tab+audio pair; the nudges above adjust the result. ──────────────────
    _align = {"key": None, "busy": False, "done": threading.Event(), "pending": None}
    _align["done"].set()

    def _align_compute(gp_path, audio_path):
        """Runs off the UI thread. Returns (bar1_seconds, bpm_scale, strength)."""
        import autosync
        ff = _find_exe("ffmpeg")
        if not ff:
            raise RuntimeError("ffmpeg isn't installed yet")
        gp = gp2rs.GPSong(gp_path)
        tracks = [i for i in range(len(gp.tracks)) if gp.track_kind(i)]
        if not tracks:
            raise RuntimeError("no playable tracks in the tab")
        # one pass over the recording serves both: its chroma lets the line-up
        # check the tab's harmony, and the tuning check uses the line-up
        analysis = None
        try:
            import truetune
            analysis = truetune.analyze(audio_path, ff)
        except Exception as ex:
            log(f"  [tuning] analysis unavailable: {ex}")
        off, sc, conf = autosync.auto_align(audio_path, gp, tracks, gp2rs.convert_track, ff,
                                            fit_tempo=True, log=log, analysis=analysis)
        tune = None
        if analysis is not None:
            try:
                tune = truetune.detect(audio_path, gp, tracks, ff, log=log, align=(off, sc),
                                       analysis=analysis)
            except Exception as ex:
                log(f"  [tuning] check skipped: {ex}")
        return off, sc, conf, tune

    def _tune_only(off, sc):
        """patch_tunepin_v1: the tuning check for a line-up that was pinned in
        the project file (or restored) instead of worked out - the automatic
        line-up is where it normally runs. Builds wait for it like a line-up."""
        gp_path, audio = vars_["gp"].get(), vars_["audio"].get()
        if not (gp_path and os.path.isfile(gp_path) and audio and os.path.isfile(audio)):
            return
        if _align["busy"] or tune_status_var.get().startswith(("✓", "⏳")):
            return
        key = (gp_path, audio)
        _align["busy"] = True
        _align["done"].clear()
        tune_status_var.set("⏳ Checking the recording's tuning…")

        def _work():
            tune = None
            try:
                import truetune
                ff = _find_exe("ffmpeg")
                if not ff:
                    raise RuntimeError("ffmpeg isn't installed yet")
                gp = gp2rs.GPSong(gp_path)
                tracks = [i for i in range(len(gp.tracks)) if gp.track_kind(i)]
                an = truetune.analyze(audio, ff)
                tune = truetune.detect(audio, gp, tracks, ff, log=log, align=(off, sc), analysis=an)
            except Exception as ex:
                log(f"  [tuning] check skipped: {ex}")

            def _done():
                _align["busy"] = False
                _align["done"].set()
                if (vars_["gp"].get(), vars_["audio"].get()) != key:
                    return
                if tune:
                    vars_["pitch"].set(f"{tune['a4']:.2f}")
                    vars_["tune_shift"].set(str(int(tune["shift"])))
                    tune_status_var.set(_tune_text(tune))
                else:
                    tune_status_var.set("Couldn't check the tuning - the chart uses A440 and the tab's tuning.")
            root.after(0, _done)
        threading.Thread(target=_work, daemon=True).start()

    def _tune_text(tune):
        cents, a4, k = tune["cents"], tune["a4"], tune["shift"]
        if cents:
            t = f"✓ True tuning: the recording is {cents:+.0f} cents off A440, so the chart uses A = {a4:.2f} Hz."
        else:
            t = "✓ The recording is in tune with A440."
        if k:
            n = abs(k)
            t += (f" It's also {n} semitone{'s' if n > 1 else ''} {'lower' if k < 0 else 'higher'} than the tab "
                  f"is written, so the strings are tuned {'down' if k < 0 else 'up'} {n} to match (frets unchanged).")
        else:
            t += " The tab's tuning matches it."
        return t

    def _align_apply(key, off, sc, conf, tune=None):
        """UI thread: write the result straight into the build settings."""
        if (vars_["gp"].get(), vars_["audio"].get()) != key:
            return                      # a different song was loaded meanwhile
        if tune:
            vars_["pitch"].set(f"{tune['a4']:.2f}")
            vars_["tune_shift"].set(str(int(tune["shift"])))
            tune_status_var.set(_tune_text(tune))
        nv = round(max(BAR1_MIN, off), 3)
        vars_["bpm_factor"].set(f"{sc:.4f}")
        vars_["leadin"].set(f"{nv:.3f}")
        q = ("strong match" if conf >= 4 else "good match" if conf >= 2.5
             else "weak match - check it with Play on Sync & Verify")
        extra = f", tempo x{sc:.3f}" if abs(sc - 1.0) > 1e-4 else ""
        _where = (f"bar 1 at {nv:.2f}s" if nv >= 0 else
                  f"bar 1 {-nv:.2f}s before the recording starts")
        align_status_var.set(f"✓ Lined up automatically: {_where}{extra} ({q}).")
        if _notes_bg[0] is not None:
            root.after(1500, _notes_bg[0])
        # The chords in the recording vs the tab's, once lined up: on 334
        # official songs 99% score 0.30 or more; a different song scores less.
        try:
            harmony = max(float(tune.get("corr0", 1.0)), float(tune.get("shift_corr", 1.0))) if tune else None
        except Exception:
            harmony = None
        if harmony is not None and harmony < 0.30:
            align_status_var.set(
                "⚠ This recording doesn't seem to be the song in the tab - its chords don't match "
                "the tab's. Check the audio (Play on Sync & Verify) before building.")
            log(f"  [sync] ⚠ the recording's harmony doesn't match the tab ({harmony:.2f}; "
                "the right song is normally 0.30 or more) - probably the wrong audio")

    def _auto_align_tick(*_):
        if _align["pending"] is not None:
            try: root.after_cancel(_align["pending"])
            except Exception: pass
        _align["pending"] = root.after(800, _auto_align_run)

    def _auto_align_run():
        _align["pending"] = None
        gp_path, audio = vars_["gp"].get(), vars_["audio"].get()
        if not (gp_path and os.path.isfile(gp_path) and audio and os.path.isfile(audio)):
            return
        key = (gp_path, audio)
        if _align["busy"] or _align["key"] == key:
            return
        _align["key"] = key
        _align["busy"] = True
        _align["done"].clear()
        align_status_var.set("⏳ Lining the tab up with the audio…")

        def _finish():
            _align["busy"] = False
            _align["done"].set()
            _auto_align_tick()           # catch a song change made meanwhile

        def _work():
            try:
                off, sc, conf, tune = _align_compute(gp_path, audio)
            except Exception as ex:
                log(f"  [autosync] automatic line-up failed: {ex}")
                root.after(0, lambda ex=ex: align_status_var.set(
                    f"Couldn't line up automatically ({ex}) - use the nudges on Sync & Verify."))
                root.after(0, _finish)
                return
            root.after(0, lambda: (_align_apply(key, off, sc, conf, tune), _finish()))
        threading.Thread(target=_work, daemon=True).start()

    for _ak in ("gp", "audio"):
        vars_[_ak].trace_add("write", _auto_align_tick)

    # ── Automatic tones: as soon as the tab, the audio and the track list are
    # in, work out which official tone each "Auto" track gets (the build does
    # the same pick) and show it in the sidebar and on the Tone page. ───────
    _tones = {"key": None, "busy": False, "pending": None, "detail": ""}

    def _auto_tones_tick(*_):
        if _tones["pending"] is not None:
            try: root.after_cancel(_tones["pending"])
            except Exception: pass
        _tones["pending"] = root.after(900, _auto_tones_run)

    def _auto_tones_run():
        _tones["pending"] = None
        gp_path, audio = vars_["gp"].get(), vars_["audio"].get()
        if tonematch is None or not track_rows or not (gp_path and os.path.isfile(gp_path)
                                                       and audio and os.path.isfile(audio)):
            return
        specs = [{"index": r["index"], "arr": r["var_arr"].get(), "tone": r["var_tone"].get()}
                 for r in track_rows if r["var_include"].get() and r["var_arr"].get() != "Skip"]
        if not specs:
            return
        try:
            bpm = float(vars_["bpm_factor"].get() or 1.0)
        except ValueError:
            bpm = 1.0
        key = (gp_path, audio, vars_["tune_shift"].get(), round(bpm, 4),
               tuple((s["index"], s["arr"], s["tone"]) for s in specs))
        if _tones["busy"] or _tones["key"] == key:
            return
        if not any(s["tone"] == TONE_AUTO for s in specs):
            _tones["key"] = key
            _tones["detail"] = "Every track has a tone picked by hand on the Main page."
            tone_auto_var.set("✓ Tones picked by hand")
            if _tone_ctx.get("_refresh"): _tone_ctx["_refresh"]()
            return
        _tones["key"] = key
        _tones["busy"] = True
        tone_auto_var.set("⏳ Picking tones…")
        title, artist, year = vars_["title"].get(), vars_["artist"].get(), vars_["year"].get()

        def _work():
            plan, names, err = None, {}, None
            try:
                gp = gp2rs.GPSong(gp_path)
                gp.tuning_shift = int(float(key[2] or 0))
                a = SimpleNamespace(arr="Lead", leadin=10.0, title=title, artist=artist, album="",
                                    year=year, bpm_scale=bpm, audio_duration=None, count_in=2,
                                    cent_offset=0.0, lyric_lines=[])
                plan = plan_auto_tones(gp, specs, a, audio, log=lambda *_a, **_k: None)
                names = {s["index"]: " ".join((gp.tracks[s["index"]].findtext("Name") or "").split())
                         for s in specs}
            except Exception as ex:
                err = ex
            root.after(0, lambda: _done(plan, names, err))

        def _done(plan, names, err):
            _tones["busy"] = False
            if err is not None or not plan:
                _tones["detail"] = ("The automatic tone pick didn't work for this song"
                                    + (f" ({err})" if err else "") + " - the standard presets will be used.")
                tone_auto_var.set("Couldn't pick tones automatically")
            else:
                short, lines = [], []
                for s in specs:
                    nm = names.get(s["index"], "")
                    if s["tone"] != TONE_AUTO:
                        lines.append(f"• {s['arr']} ({nm}): your pick, '{s['tone']}'.")
                        continue
                    c = plan.get(s["index"])
                    if not c:
                        continue
                    lines.append(f"• {s['arr']} ({nm}): {auto_tone_note(c)}.")
                    if c["family"] != "bass":
                        short.append(tonematch.FAMILY_LABEL.get(c["family"], c["family"]))
                _tones["detail"] = ("Automatic tones (used when you build - pick a preset on the Main "
                                    "page to override one):\n" + "\n".join(lines))
                tone_auto_var.set("✓ Tones: " + (" / ".join(short) if short else "picked"))
            if _tone_ctx.get("_refresh"):
                try: _tone_ctx["_refresh"]()
                except Exception: pass
            _auto_tones_tick()          # catch a change made meanwhile

        threading.Thread(target=_work, daemon=True).start()

    for _ak in ("gp", "audio"):
        vars_[_ak].trace_add("write", _auto_tones_tick)

    # ── BPM scale (timing stretch) — relocated here from the top bar ───────
    sv_bpm_row = styled(tk.Frame(sync_page), bg="surface")
    sv_bpm_row.pack(anchor="center", pady=(0, 6))
    styled(tk.Label(sv_bpm_row, text="BPM scale:", font=("Segoe UI", 9)),
           fg="muted", bg="surface").pack(side="left")
    sv_bpm_entry = styled(tk.Entry(sv_bpm_row, textvariable=vars_["bpm_factor"],
                                   width=7, relief="flat", font=("Segoe UI", 10),
                                   bd=4, highlightthickness=0),
                          bg="field", fg="fg", insertbackground="accent_hi")
    sv_bpm_entry.pack(side="left", padx=(4, 4))
    sv_bpm_lbl = styled(tk.Label(sv_bpm_row, text="×1.000  (1.0 = no change)",
                                 font=("Segoe UI", 8)), fg="dim", bg="surface")
    sv_bpm_lbl.pack(side="left", padx=(2, 10))
    # Reentrancy guard for the slider<->variable sync below. The slider's
    # range (0.85-1.15) is intentionally narrow — it's for small drift nudges,
    # not big corrections — but Tk's Scale fires its own `command` whenever
    # .set() changes its value, INCLUDING when we call .set() ourselves just
    # to keep the slider's visual position in sync with vars_["bpm_factor"].
    # Without this guard, setting bpm_factor to something outside the
    # slider's range (e.g. 2.150 from the tempo-confirm popup, or typed
    # directly into the entry field) would get silently clamped to 1.150 by
    # the slider and written straight back over the real value — the exact
    # bug that made a typed-in "2.150" collapse to "1.150".
    _sv_bpm_sync = {"guard": False}
    def _sv_bpm_scale_cmd(v):
        if _sv_bpm_sync["guard"]:
            return
        vars_["bpm_factor"].set(f"{float(v):.3f}")
    sv_bpm_scale = ttk.Scale(sv_bpm_row, from_=0.850, to=1.150, orient="horizontal",
                             length=220, command=_sv_bpm_scale_cmd)
    sv_bpm_scale.set(1.0)
    sv_bpm_scale.pack(side="left")

    def _sv_bpm_entry_changed(*_):
        try:
            v = float(vars_["bpm_factor"].get())
            _sv_bpm_sync["guard"] = True
            try:
                sv_bpm_scale.set(v)   # clamped visually if outside 0.85-1.15; fine
            finally:
                _sv_bpm_sync["guard"] = False
            sv_bpm_lbl.configure(text=f"×{v:.3f}")
            _sv_reparse_notes()
            _sv_relyric()
        except ValueError:
            pass
    vars_["bpm_factor"].trace_add("write", _sv_bpm_entry_changed)

    def _sv_relyric():
        """Lyrics timed from the tab (embedded in the .gp, or pdf2gp's .lrc)
        move with bar 1 and the tempo stretch - they used to keep the timing
        from when the page loaded, so they drifted after the automatic line-up
        or a nudge (worst further into the song)."""
        try:
            lrc_path = vars_["lyrics"].get()
            if lrc_path and os.path.isfile(lrc_path):
                if gp2rs.lrc_is_beat_relative(lrc_path):
                    _sv_reload_lrc()
                return
            gp = _sv.get("gp")
            if gp is None:
                return
            lines = gp2rs.gp_lyric_lines(gp, _sv_get_leadin(),
                                         bpm_scale=float(vars_["bpm_factor"].get() or 1.0))
            if lines:
                _sv["lrc"] = lines
                _sv_update_lyric()
                _sv_draw_tab()
        except Exception:
            pass

    def _sv_nudge(delta):
        nv = round(max(BAR1_MIN, _sv_get_leadin() + delta), 3)
        vars_["leadin"].set(f"{nv:.3f}")      # the build reads this directly

    # Any change to bar 1 (nudge, automatic line-up, typing it on the Main
    # page) shows up here and redraws the notes.
    _ld_pending = [None]
    def _on_leadin_changed(*_):
        try: sv_leadin_var.set(f"{_sv_get_leadin():.2f}")
        except Exception: pass
        if _ld_pending[0] is not None:
            try: root.after_cancel(_ld_pending[0])
            except Exception: pass
        def _go():
            _ld_pending[0] = None
            if _sv.get("gp") is not None:
                try: _sv_reparse_notes()
                except Exception: pass
                _sv_relyric()
        _ld_pending[0] = root.after(120, _go)
    vars_["leadin"].trace_add("write", _on_leadin_changed)

    # Reload this page by itself when the tab, audio or lyrics change while
    # it's open (there's no Reload button any more).
    def _sv_auto_reload(*_):
        def _go():
            try:
                if current_page.get() != "sync":
                    return
                if _sv["loading"]:
                    root.after(800, _go); return
                _key = (vars_["gp"].get(), vars_["audio"].get(), vars_["lyrics"].get())
                if _sv.get("_loaded_key") != _key:
                    _sv_load()
            except Exception:
                pass
        root.after(500, _go)
    for _rk in ("gp", "audio", "lyrics"):
        vars_[_rk].trace_add("write", _sv_auto_reload)

    # ── lyrics offset nudge ──────────────────────────────────────────────
    sv_lrc_row = styled(tk.Frame(sync_page), bg="surface")
    sv_lrc_row.pack(anchor="center", pady=(0, 6))

    styled(tk.Label(sv_lrc_row, text="Lyrics offset:", font=("Segoe UI", 9)),
           fg="muted", bg="surface").pack(side="left", padx=(0, 8))

    def _sv_lrc_nudge(delta):
        cur = float(vars_["lrc_offset"].get() or 0.0)
        nv = round(cur + delta, 2)
        vars_["lrc_offset"].set(f"{nv:.2f}")
        sign = "+" if nv >= 0 else ""
        sv_lrc_val_var.set(f"{sign}{nv:.2f}")
        # Re-parse LRC with new offset so the preview updates immediately
        _sv_reload_lrc()

    def _sv_reload_lrc():
        """Re-read the LRC file applying current lrc_offset, refresh Sync tab display."""
        lrc_path = vars_["lyrics"].get()
        if not lrc_path or not os.path.isfile(lrc_path):
            return
        import re as _re
        lrc = []
        try:
            with open(lrc_path, "r", encoding="utf-8") as f:
                raw_lines = f.readlines()
            _beat_rel = gp2rs.lrc_is_beat_relative(lrc_path)
            for line in raw_lines:
                m = _re.match(r"\[(\d+):(\d+\.\d+)\](.*)", line.strip())
                if m:
                    t = int(m.group(1)) * 60 + float(m.group(2))
                    if _beat_rel:
                        t = t / (float(vars_["bpm_factor"].get() or 1.0) or 1.0) + _sv_get_leadin()
                    try:
                        t += float(vars_["lrc_offset"].get() or 0.0)
                    except Exception:
                        pass
                    lrc.append((max(0.0, t), m.group(3).strip()))
            lrc.sort(key=lambda x: x[0])
            # Plain-text fallback: spread lines evenly (same as main load path)
            if not lrc:
                plain = [l.strip() for l in raw_lines
                         if l.strip() and not _re.match(r"^\[.{0,40}\]$", l.strip())]
                _d = _sv["audio_dur"] if _sv["audio_dur"] > 0 else 240.0
                try: leadin = float(vars_["leadin"].get() or 0)
                except: leadin = 5.0
                lrc_off = 0.0
                try: lrc_off = float(vars_["lrc_offset"].get() or 0.0)
                except: pass
                usable = max(10.0, _d - leadin - 5.0)
                step = max(1.0, usable / max(1, len(plain)))
                for i, txt in enumerate(plain):
                    lrc.append((max(0.0, leadin + i * step + lrc_off), txt))
            if lrc:  # only overwrite if we actually parsed something
                _sv["lrc"] = lrc
            _sv_update_lyric()
        except Exception:
            pass

    for (_d, _lbl) in [(-1.0, "◀ 1s"), (-0.1, "◀ 0.1s"), (-0.05, "◀ 0.05s")]:
        GlassButton(sv_lrc_row, text=_lbl, font=("Segoe UI", 9), relief="flat", bd=0,
                  padx=8, pady=4, cursor="hand2",
                  bg=COL["card"], fg=COL["fg"], activebackground=COL["card2"],
                  command=lambda d=_d: _sv_lrc_nudge(d)).pack(side="left", padx=2)

    sv_lrc_val_var = tk.StringVar(value="+0.00")
    styled(tk.Label(sv_lrc_row, textvariable=sv_lrc_val_var,
                    font=("Segoe UI Semibold", 11), width=7),
           fg="accent", bg="surface").pack(side="left", padx=8)

    for (_d, _lbl) in [(0.05, "0.05s ▶"), (0.1, "0.1s ▶"), (1.0, "1s ▶")]:
        GlassButton(sv_lrc_row, text=_lbl, font=("Segoe UI", 9), relief="flat", bd=0,
                  padx=8, pady=4, cursor="hand2",
                  bg=COL["card"], fg=COL["fg"], activebackground=COL["card2"],
                  command=lambda d=_d: _sv_lrc_nudge(d)).pack(side="left", padx=2)

    def _sv_reset_lrc():
        vars_["lrc_offset"].set("0.00")
        sv_lrc_val_var.set("+0.00")
        _sv_reload_lrc()

    GlassButton(sv_lrc_row, text="↺ Reset", font=("Segoe UI", 9), relief="flat", bd=0,
              padx=10, pady=4, cursor="hand2",
              bg=COL["card2"], fg=COL["muted"], activebackground=COL["border_hi"],
              command=_sv_reset_lrc).pack(side="left", padx=(16, 2))

    # Lyric lines are placed by
    # switching the track selector to "🎤 Vocals" and dragging each line on the
    # timeline; drag a line's right edge to stretch/shrink where it ends.
    styled(tk.Frame(sv_lrc_row, width=1, height=20), bg="border").pack(side="left", padx=10, fill="y")
    styled(tk.Label(sv_lrc_row,
                    text="Tip: pick 🎤 Vocals above to drag lines (Ctrl+Z undoes) — drag a line's right edge to set where it ends",
                    font=("Segoe UI", 8)),
           fg="dim", bg="surface").pack(side="left", padx=(6, 0))

    def _sv_write_lrc():
        """Persist the (possibly re-dragged / tapped) lyric times to a .lrc and
        point the build at it. Resets the lyrics-offset since times are now absolute."""
        lrc_path = vars_["lyrics"].get()
        if not lrc_path:
            _sv_set_status("No lyrics file set."); return
        if not lrc_path.lower().endswith(".lrc"):
            lrc_path = os.path.splitext(lrc_path)[0] + ".lrc"
        try:
            lines = sorted(_sv.get("lrc") or [], key=lambda x: x[0])
            with open(lrc_path, "w", encoding="utf-8") as f:
                for (t, txt) in lines:
                    t2 = round(max(0.0, t), 2); m = int(t2) // 60; s = t2 - m * 60
                    f.write(f"[{m:02d}:{s:05.2f}]{txt}\n")
            _sv["lrc"] = lines
            # NOTE: intentionally NOT clearing lrc_dur here. The .lrc format only
            # stores a start time per line (no end/duration field), so a dragged
            # box-width has nowhere to be saved to disk - but wiping the in-memory
            # override on every save (which also fires on every drag-release, since
            # release calls this) instantly snapped resized boxes back to their
            # default computed width the moment you let go of the drag. Keeping it
            # in memory lets a resize persist for the rest of the session; it's
            # still lost on restart, same as before, just not immediately.
            vars_["lyrics"].set(lrc_path)
            vars_["lrc_offset"].set("0.00")
            try: sv_lrc_val_var.set("+0.00")
            except Exception: pass
            _sv_set_status(f"Saved {len(lines)} lyric lines → {os.path.basename(lrc_path)}")
        except Exception as ex:
            _sv_set_status(f"Couldn't write .lrc: {ex}")

    # ── action row ────────────────────────────────────────────────────────
    sv_act = styled(tk.Frame(sync_page), bg="surface")
    sv_act.pack(anchor="center", pady=(0, 8))

    def _sv_play():
        audio_path = vars_["audio"].get()
        if not audio_path or not os.path.isfile(audio_path):
            _sv_set_status("No audio file."); return

        # Kill any ffplay already running first — otherwise each Play/scrub/restart
        # spawns a NEW ffplay on top of the old one (orphaned, keeps playing) and
        # you get stacked, unstoppable audio.
        _old = _sv.get("proc")
        if _old is not None:
            try: subprocess.run(["taskkill", "/F", "/T", "/PID", str(_old.pid)],
                                capture_output=True, creationflags=CREATE_NO_WINDOW)
            except Exception: pass
            _sv["proc"] = None

        # Find ffplay — check PATH, then next to ffmpeg.exe, then app folder
        ffplay = _find_exe("ffplay")
        if not ffplay:
            ffmpeg_path = _find_exe("ffmpeg")
            if ffmpeg_path:
                candidate = os.path.join(os.path.dirname(ffmpeg_path), "ffplay.exe")
                if os.path.isfile(candidate):
                    ffplay = candidate
        if not ffplay:
            here = os.path.dirname(os.path.abspath(__file__))
            candidate = os.path.join(here, "ffplay.exe")
            if os.path.isfile(candidate):
                ffplay = candidate

        if not ffplay:
            _sv_set_status("⚠ ffplay not found — downloading now…")
            ensure_dependencies_then_run(_sv_play)
            return

        off = _sv["offset"]
        vol = int(_sv.get("vol", 70))
        p = subprocess.Popen(
            [ffplay, "-nodisp", "-autoexit", "-volume", str(vol), "-ss", str(off), audio_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW)
        _sv["proc"] = p
        _sv["t0"]   = time.monotonic()
        _sv["play_started"] = _sv["t0"]
        _sv["clock_ok"] = False

        # ffplay prints the audio position it's playing ("  61.23 M-A: ...")
        # a few times a second - lock the scrolling notes and lyrics to it.
        def _clock_reader(proc=p, base=off):
            import re as _re2
            buf = b""
            fd = proc.stderr.fileno()
            while True:
                try:
                    chunk = os.read(fd, 4096)
                except Exception:
                    break
                if not chunk:
                    break
                buf += chunk
                parts = _re2.split(rb"[\r\n]", buf)
                buf = parts[-1][-400:]
                for ln in parts[:-1]:
                    m = _re2.match(rb"\s*(-?\d+\.\d+)\s+[AMV]-[AMV]:", ln)
                    if not m or _sv.get("proc") is not proc:
                        continue
                    t0 = time.monotonic() - (float(m.group(1)) - base)
                    if not _sv.get("clock_ok") or abs(t0 - (_sv.get("t0") or t0)) > 0.04:
                        _sv["t0"] = t0
                    _sv["clock_ok"] = True
        threading.Thread(target=_clock_reader, daemon=True).start()
        try: sv_play_btn.configure(text="⏹  Stop")
        except Exception: pass
        _sv_tick()

    def _sv_stop():
        # Stop = pause right here: keep the playhead where the song was, so
        # Play carries on from this point (it used to jump back to wherever
        # Play was last pressed).
        if _sv["t0"] is not None:
            try:
                _here = _sv_elapsed()
                _dur = _sv.get("audio_dur") or 0
                _sv["offset"] = max(0.0, min(_here, _dur) if _dur > 0 else _here)
            except Exception:
                pass
        p = _sv.get("proc")
        if p:
            try: subprocess.run(["taskkill","/F","/T","/PID",str(p.pid)],
                                capture_output=True, creationflags=CREATE_NO_WINDOW)
            except Exception: pass
        # Safety net: also kill any stray/orphaned ffplay (-nodisp) instances that
        # got stacked from earlier. The sync player is the only ffplay on this tab.
        try: subprocess.run(["taskkill","/F","/IM","ffplay.exe"],
                            capture_output=True, creationflags=CREATE_NO_WINDOW)
        except Exception: pass
        _sv["proc"] = None
        _sv["t0"]   = None
        if _sv.get("after_id"):
            root.after_cancel(_sv["after_id"]); _sv["after_id"] = None
        try: sv_play_btn.configure(text="▶  Play")
        except Exception: pass
        try:
            _sv_draw_scrubber(); _sv_draw_tab()
        except Exception:
            pass

    def _sv_play_stop():
        if _sv["t0"] is not None: _sv_stop()
        else: _sv_play()

    def _sync_play_stop_if_running():
        if _sv["t0"] is not None: _sv_stop()

    sv_play_btn = GlassButton(sv_act, text="▶  Play", font=("Segoe UI Semibold", 10),
                            relief="flat", bd=0, padx=14, pady=8, cursor="hand2",
                            bg=COL["card"], fg=COL["fg"], activebackground=COL["card2"],
                            command=_sv_play_stop)
    sv_play_btn.pack(side="left", padx=(0, 6))


    # Volume slider
    styled(tk.Label(sv_act, text="🔊", font=("Segoe UI", 11)), bg="surface").pack(side="left", padx=(12, 2))
    _sv_vol_var = tk.IntVar(value=70)
    _vol_pending = [None]   # pending throttled-restart timer id
    def _vol_restart_now():
        _vol_pending[0] = None
        if _sv["t0"] is not None:               # only if something is playing
            off = _sv_elapsed()
            _sv_stop()
            _sv["offset"] = off
            root.after(15, _sv_play)
    def _on_vol_change(*_):
        # ffplay's volume is fixed at launch, so changing it means relaunching —
        # which stutters. So while DRAGGING we only store the value; we apply it
        # once on release (_apply_vol). No mid-drag restarts = no lag.
        _sv["vol"] = int(float(_sv_vol_var.get()))
    def _apply_vol(*_):
        # On release, apply the final value immediately (cancel any queued restart).
        if _vol_pending[0] is not None:
            try: root.after_cancel(_vol_pending[0])
            except Exception: pass
            _vol_pending[0] = None
        _vol_restart_now()
    sv_vol_scale = ttk.Scale(sv_act, from_=0, to=100, orient="horizontal",
                             variable=_sv_vol_var, length=120, command=_on_vol_change)
    sv_vol_scale.bind("<ButtonRelease-1>", _apply_vol)
    sv_vol_scale.pack(side="left", padx=(0, 12))

    btn_build_export = GlassButton(sv_act, text="✓  Build & Export PSARC",
              font=("Segoe UI Semibold", 10), relief="flat", bd=0,
              padx=14, pady=8, cursor="hand2",
              fg="white", bg=COL["accent"], activebackground=COL["accent_hi"],
              command=lambda: do_build())
    btn_build_export.pack(side="left", padx=(0, 6))

    # Status line only — it's empty unless there's something to act on (parse
    # error, out-of-range notes, etc). The old static "TIP:" reminder lived
    # here permanently as clutter; that guidance is in the Help page instead.
    styled(tk.Label(sync_page, textvariable=sync_status_var, font=("Segoe UI", 9),
                    wraplength=1100, justify="left"),
           fg="muted", bg="surface").pack(anchor="w", padx=28, pady=(0, 6))

    # PAGE: LOG
    # ══════════════════════════════════════════════════════════════════════
    log_page = styled(tk.Frame(page_container), bg="surface"); pages["log"] = log_page
    page_header(log_page, "Event Log")
    log_content = styled(tk.Frame(log_page), bg="surface"); log_content.pack(fill="both", expand=True, padx=40, pady=28)
    log_text = styled(tk.Text(log_content, wrap="word", relief="flat", padx=16, pady=16, state="disabled", font=("Consolas", 9)), bg="field", fg="muted", insertbackground="accent_hi")
    log_text.pack(fill="both", expand=True, pady=(0, 12))

    # log() is called from many worker threads (lyrics fetch, alignment, the
    # build, downloads). Touching the Text widget / update_idletasks() off the
    # main thread can hang Tk, so worker messages go through a queue that the
    # main thread drains; main-thread calls still write immediately.
    import queue as _queue
    _log_q = _queue.Queue()

    def _log_write(lines):
        log_text.configure(state="normal")
        for m in lines:
            log_text.insert("end", m + "\n")
        log_text.see("end"); log_text.configure(state="disabled")

    def log(msg):
        if threading.current_thread() is threading.main_thread():
            _log_write([str(msg)])
            root.update_idletasks()
        else:
            _log_q.put(str(msg))

    def _drain_log():
        batch = []
        try:
            while True:
                batch.append(_log_q.get_nowait())
        except _queue.Empty:
            pass
        if batch:
            try: _log_write(batch)
            except Exception: pass
        root.after(50, _drain_log)
    root.after(50, _drain_log)

    # ══════════════════════════════════════════════════════════════════════
    # PAGE: HELP
    # ══════════════════════════════════════════════════════════════════════
    # ── PAGE: TONE DESIGNER (preview / recommend / compare / import) ──────
    def _tone_get_tracks():
        gp = _gp_ref[0]
        out = []
        if not gp:
            return out
        for r in track_rows:
            try:
                idx = r["index"]
                nm = " ".join((gp.tracks[idx].findtext("Name") or f"Track {idx}").split())
                kind = gp.track_kind(idx) or "guitar"
                out.append({"name": nm, "kind": kind,
                            "arr": r["var_arr"].get(), "tone": r["var_tone"].get()})
            except Exception:
                pass
        return out

    def _tone_get_notes(is_bass):
        """Song's own phrasing from the Sync tab's parsed notes -> [(t, midi)]."""
        try:
            notes = _sv.get("notes") or []
            gp = _sv.get("gp"); ti = _sv.get("track_idx")
            if not notes or gp is None:
                return None
            tun = gp.tuning(ti)
            out = []
            for nd in notes[:64]:
                s = nd.get("s", 0); fret = nd.get("fret", 0)
                if 0 <= s < len(tun):
                    out.append((nd.get("t", 0.0), tun[s] + fret))
            return out or None
        except Exception:
            return None

    def _tone_on_import(label, preset):
        # Make imported tones selectable in future arrangement tone pickers.
        try:
            if label not in PRESET_LABELS:
                PRESET_LABELS.append(label)
            akey = ((preset.get("GearList", {}).get("Amp", {}) or {})
                    .get("Key", "")).lower()
            if "bass" in akey or label.lower().startswith("bass"):
                if label not in BASS_PRESETS:
                    BASS_PRESETS.append(label)
            else:
                if label not in GUITAR_PRESETS:
                    GUITAR_PRESETS.append(label)
        except Exception:
            pass

    tone_page = styled(tk.Frame(page_container), bg="surface"); pages["tone"] = tone_page
    if tone_designer is not None:
        try:
            _tone_ctx.update({
                "tk": tk, "ttk": ttk, "COL": COL, "TONE_PRESETS": TONE_PRESETS,
                "get_tracks": _tone_get_tracks, "get_notes": _tone_get_notes,
                "find_exe": _find_exe, "log": log, "on_import": _tone_on_import,
                "filedialog": filedialog, "messagebox": messagebox,
                "auto_tones": lambda: (_tones["detail"] or (
                    "Tones are picked automatically from the official Rocksmith songs once the "
                    "audio is loaded." if track_rows else "")),
            })
            tone_designer.build_tone_tab(tone_page, _tone_ctx)
        except Exception as _te:
            styled(tk.Label(tone_page,
                            text=f"Tone Designer failed to load:\n{_te}",
                            font=("Segoe UI", 10), justify="left"),
                   fg="fg", bg="surface").pack(padx=28, pady=28, anchor="w")
    else:
        styled(tk.Label(tone_page,
                        text="tone_designer.py not found next to the app.",
                        font=("Segoe UI", 10)),
               fg="fg", bg="surface").pack(padx=28, pady=28, anchor="w")

    # PAGE: CHART EDITOR (chart_editor.py) - what the app decided for this tab
    # (sections, automatic fixes) and where to overrule it
    editor_page = styled(tk.Frame(page_container), bg="surface"); pages["editor"] = editor_page

    def _editor_opts():
        return SimpleNamespace(
            gp_path=vars_["gp"].get(), lyrics_path=vars_["lyrics"].get(),
            leadin=float(vars_["leadin"].get() or 0), bpm_factor=float(vars_["bpm_factor"].get() or 1.0),
            lrc_offset=float(vars_["lrc_offset"].get() or 0.0),
            tune_shift=int(float(vars_["tune_shift"].get() or 0)),
            fhp_power_chords=_sv.get("fhp_power_chords", ""),
            fill_lead_rests=_sv.get("fill_lead_rests", True),
            lyric_font=bool(_sv.get("lyric_font", False)),
            section_overrides=_sv.get("sections"), fixes_off=list(_sv.get("fixes_off") or []),
            fixes_on=list(_sv.get("fixes_on") or []), audio_path=vars_["audio"].get(),
            tracks=[{"index": r["index"], "include": r["var_include"].get(), "arr": r["var_arr"].get()}
                    for r in track_rows])

    def _editor_tab_key():
        _g = vars_["gp"].get().strip()
        if not _g or not os.path.isfile(_g) or not track_rows:
            return None
        return (_g, tuple((r["index"], r["var_include"].get(), r["var_arr"].get()) for r in track_rows),
                vars_["leadin"].get(), vars_["bpm_factor"].get(), vars_["lyrics"].get())

    def _editor_note_state():
        """(state, text, button label or None) for the Editor's note-check line."""
        if notecheck is None:
            return "off", "The note check isn't part of this build of the app.", None
        _a = vars_["audio"].get().strip()
        if not _a or not os.path.isfile(_a):
            return "wait", "Notes are checked against the recording once the audio is loaded.", None
        try:
            if note_check(_editor_opts(), log, run=False) is not None:
                return "done", "The notes below were checked against the recording.", "Listen again"
            if notecheck.stems_ready(_a, _notecheck_dir()):
                return "ready", "The recording is split into instruments - ready to compare.", "Check the notes"
            _es = notecheck.engine_state()
        except Exception as _e:
            return "off", f"Note check unavailable: {_e}", None
        if _es == "ready":
            return "ready", ("Not checked against the recording yet (takes a few minutes the first "
                             "time for a song)."), "Check the notes against the recording"
        if _es == "missing":
            return "setup", ("To check the notes against the recording, RS Studio needs its listening "
                             "engine: a one-time download of about 1 GB."), "Set up the note check"
        return "off", "The note check needs Python 3.10-3.13 installed on this PC (python.org).", None

    def _editor_note_run(done):
        """Set the engine up if needed, split the recording, compare - in the
        background; done() is called on the main thread afterwards."""
        _o = _editor_opts()
        def _work():
            try:
                if notecheck.engine_state() == "missing" and not notecheck.stems_ready(_o.audio_path, _notecheck_dir()):
                    notecheck.install_engine(log)
                # "Listen again": drop the saved comparison (the split recording is kept)
                try:
                    os.remove(os.path.join(_notecheck_dir(), "check_" + notecheck.audio_key(_o.audio_path) + ".json"))
                except OSError:
                    pass
                note_check(_o, log)
            except Exception as _e:
                log(f"  [notes] check failed: {_e}")
            root.after(0, done)
        threading.Thread(target=_work, daemon=True).start()

    def _notes_bg_start():
        """After the line-up: compare in the background when it costs nothing
        to start (engine there or recording already split)."""
        if notecheck is None or not track_rows:
            return
        try:
            _o = _editor_opts()
            if not _o.audio_path or not os.path.isfile(_o.audio_path):
                return
        except Exception:
            return
        def _work():
            try:
                if note_check(_o, log, run=False) is not None:
                    return
                if notecheck.stems_ready(_o.audio_path, _notecheck_dir()) or notecheck.engine_state() == "ready":
                    note_check(_o, log)
            except Exception as _e:
                log(f"  [notes] background check skipped: {_e}")
        threading.Thread(target=_work, daemon=True).start()
    _notes_bg[0] = _notes_bg_start

    def _editor_save(sections, fixes_off, fixes_on=()):
        """Keep the Editor page's choices for this tab: in memory for the next
        build and in '<tab name>.rsstudio.json' next to the tab (other things
        in that file are left alone)."""
        _g = vars_["gp"].get().strip()
        pf = os.path.splitext(_g)[0] + ".rsstudio.json"
        d = {}
        if os.path.isfile(pf):
            with open(pf, encoding="utf-8-sig") as _f:
                d = json.load(_f)
            if not isinstance(d, dict):
                raise ValueError(f"{os.path.basename(pf)} isn't a project file")
        for _k, _v in (("sections", sections), ("fixes_off", list(fixes_off or [])),
                       ("fixes_on", list(fixes_on or []))):
            if _v:
                d[_k] = _v
            else:
                d.pop(_k, None)
        if d or os.path.isfile(pf):
            _txt = json.dumps(d, indent=2, ensure_ascii=False)
            # one section per line: [5, "verse"]
            _txt = re.sub(r'\[\s+(-?\d+),\s+("[^"\n]*")\s+\]', r'[\1, \2]', _txt)
            with open(pf, "w", encoding="utf-8") as _f:
                _f.write(_txt + "\n")
        _sv["sections"] = sections or None
        _sv["fixes_off"] = list(fixes_off or [])
        _sv["fixes_on"] = list(fixes_on or [])
        return os.path.basename(pf)

    if chart_editor is not None:
        try:
            _editor_api[0] = chart_editor.build_editor_tab(editor_page, {
                "tk": tk, "ttk": ttk, "COL": COL, "styled": styled, "make_card": make_card,
                "page_header": page_header, "GlassButton": GlassButton, "root": root, "log": log,
                "section_names": gp2rs.SECTION_NAMES, "tab_key": _editor_tab_key,
                "compute": lambda: chart_review(_editor_opts(), log),
                "save_overrides": _editor_save,
                "note_state": _editor_note_state, "note_run": _editor_note_run,
                "refresh_theme": lambda: refresh_theme(root, ttk),
            })
        except Exception as _ee:
            styled(tk.Label(editor_page, text=f"The Chart Editor failed to load:\n{_ee}",
                            font=("Segoe UI", 10), justify="left"),
                   fg="fg", bg="surface").pack(padx=28, pady=28, anchor="w")
    else:
        styled(tk.Label(editor_page, text="chart_editor.py not found next to the app.",
                        font=("Segoe UI", 10)), fg="fg", bg="surface").pack(padx=28, pady=28, anchor="w")

    help_page = styled(tk.Frame(page_container), bg="surface"); pages["help"] = help_page
    page_header(help_page, "How to Use RS Studio")

    help_scroll_outer = styled(tk.Frame(help_page), bg="surface")
    help_scroll_outer.pack(fill="both", expand=True)
    help_canvas = tk.Canvas(help_scroll_outer, highlightthickness=0, bd=0, bg=COL["surface"])
    help_vsb = ttk.Scrollbar(help_scroll_outer, orient="vertical", command=help_canvas.yview)
    help_canvas.configure(yscrollcommand=help_vsb.set)
    help_canvas.pack(side="left", fill="both", expand=True)
    help_vsb.pack(side="right", fill="y")
    help_inner = styled(tk.Frame(help_canvas), bg="surface")
    help_win = help_canvas.create_window((0, 0), window=help_inner, anchor="nw")
    help_inner.bind("<Configure>", lambda e: help_canvas.configure(
        scrollregion=(0, 0, e.width, e.height)))
    help_canvas.bind("<Configure>", lambda e: help_canvas.itemconfig(help_win, width=e.width))
    # Scroll handled by root-level _mouse_scroll which dispatches per page

    def _help_section(title, body_lines):
        sec = styled(tk.Frame(help_inner), bg="surface")
        sec.pack(fill="x", padx=48, pady=(0, 24))
        styled(tk.Label(sec, text=title, font=("Segoe UI Black", 13), anchor="w"),
               fg="accent", bg="surface").pack(fill="x", pady=(0, 6))
        styled(tk.Frame(sec, height=1), bg="border").pack(fill="x", pady=(0, 10))
        for line in body_lines:
            if line.startswith("•"):
                row = styled(tk.Frame(sec), bg="surface")
                row.pack(fill="x", pady=1)
                styled(tk.Label(row, text="•", font=("Segoe UI", 10), width=2, anchor="nw"),
                       fg="accent", bg="surface").pack(side="left", anchor="nw")
                styled(tk.Label(row, text=line[1:].strip(), font=("Segoe UI", 10),
                                wraplength=700, justify="left", anchor="nw"),
                       fg="fg", bg="surface").pack(side="left", fill="x", expand=True)
            elif line == "":
                tk.Frame(sec, height=6, bg=COL["surface"]).pack()
            else:
                styled(tk.Label(sec, text=line, font=("Segoe UI", 10),
                                wraplength=720, justify="left", anchor="w"),
                       fg="fg", bg="surface").pack(fill="x", pady=1)

    tk.Frame(help_inner, height=20, bg=COL["surface"]).pack()

    _help_section("Step 1 — Load a Guitar Pro File", [
        "RS Studio starts with a Guitar Pro (.gp) file that contains the song's notes and tempo map.",
        "",
        "• Click  + Start New Project  on the splash screen, or drag a .gp file directly onto the window.",
        "• RS Studio reads the title, artist, BPM, and track layout from the file automatically.",
        "• Non-guitar tracks (drums, saxophone, piano, etc.) are filtered out — only guitar and bass appear.",
    ])

    _help_section("Alternate Start — Import Tabs from a PDF", [
        "No Guitar Pro file for the song? RS Studio can build one for you from Ultimate Guitar's printable tab PDFs — no Guitar Pro app needed.",
        "",
        "• On Ultimate Guitar, open the tab and use its Print button to save a PDF for each part you want (bass, lead, rhythm).",
        "• Name the PDFs so the part is obvious — e.g. song-bass.pdf, song-lead.pdf, song-rhythm.pdf — RS Studio uses the filename to tell the tracks apart and order them.",
        "• Click  📄 Import PDF Tab  on the Main page and select 1-3 PDFs for the same song — that's it, no extra prompts.",
        "• RS Studio reads notes, rhythm, tempo, tuning, section labels, and lyrics straight from the PDF, builds a .gp5 file next to your PDFs, and loads it automatically — pick up at Step 2 below.",
        "• Lyrics are handled for you: if the PDF has a lyric line, pdf2gp builds a timed .lrc straight from it and RS Studio uses that — Auto-Fetch Media won't re-search or overwrite it. If the PDF had no lyrics, Auto-Fetch falls back to its normal lrclib.net / Genius / AI-timestamp search. For the cleanest spelling, drop a matching lyrics .txt (pasted from Genius or anywhere) into the same folder as your PDFs before importing — pdf2gp picks it up automatically, no need to select it.",
        "• First use installs a few extra Python packages automatically (a one-time download, a minute or two).",
        "• For the best lyric spelling and accents, install Tesseract OCR (tick Spanish under additional languages if needed): https://github.com/UB-Mannheim/tesseract/wiki — this is optional, import still works without it.",
        "• Built for Ultimate Guitar's own print-to-PDF layout. Grace notes, slides, hammer-ons/pull-offs, and strum arrows aren't captured; unusual measures may log a 'warn measure N' note on the Log page.",
        "• Check the tempo after importing: if the PDF's printed tempo mark couldn't be read, pdf2gp defaults to 120 BPM and logs a WARNING on the Log page — that default is almost never the song's real tempo. Fix it in the BPM field on the Main page - once audio is loaded, RS Studio also stretches the chart to match the recording automatically (within ±4%).",
    ])

    _help_section("Step 2 — Auto-Fetch Audio & Artwork", [
        "You need an audio file and album art to build a CDLC. RS Studio can grab both automatically.",
        "",
        "• Paste a YouTube URL into the Audio URL field and click  Auto-Fetch.",
        "• RS Studio downloads the audio, reads the video title to correct artist/song info, fetches album art from iTunes, and fetches synced lyrics — all without any extra clicks.",
        "• If the wrong video is found, paste a direct YouTube link before clicking Auto-Fetch.",
        "• You can also drag your own audio file (.wav/.ogg/.mp3) and album art image onto the fields.",
    ])

    _help_section("Step 3 — Lyrics & Timestamps", [
        "Lyrics happen by themselves - there's nothing to click.",
        "",
        "• If the tab already has lyrics in it, those are used (they're already timed to the notes).",
        "• Otherwise, once the audio is in, RS Studio looks the lyrics up online (lrclib.net, Genius, lyrics.ovh). Synced lyrics are used as-is; plain text is timed to the singer's voice automatically - word by word when demucs is installed (the vocals are separated and every word is lined up with the singing).",
        "• Lines the timing was unsure about are listed under the Lyrics box - give those a listen on Sync & Verify.",
        "• The line under the Lyrics box says what's happening. Want different lyrics? Drop your own .txt or .lrc in the Lyrics box - a .txt gets timed automatically too.",
        "• If a line still feels early or late, use the  Lyrics offset  nudges on Sync & Verify, or pick Vocals in the track list there and drag the line.",
    ])

    _help_section("Step 4 — Review Settings (Main Page)", [
        "Before building, check these key settings:",
        "",
        "• Title / Artist / Album / Year — filled automatically. Edit if anything looks wrong.",
        "• Bar 1 starts at — where the tab's first bar falls in the recording. Found automatically; the line under it says how confident the match was.",
        "• Volume — negative dB value. Default -8 dB. Lower numbers = quieter in-game.",
        "• Pitch / Tuning shift — set automatically by listening to the recording: Pitch is the true tuning (A = 440 Hz unless the recording is sharp or flat), Tuning shift lowers or raises every string when the recording is a half step (or more) away from how the tab is written. The line under them says what was found.",
        "• Arrangements — check which tracks are set to Lead, Rhythm, or Bass. Uncheck any you don't want.",
        "• Tones — 'Auto' listens to the recording and looks at how each part is played, decides clean / overdrive / distortion / acoustic, and borrows the whole tone (amp, cab, pedals, knobs) from the most alike official Rocksmith part. Lead parts with a solo also get that song's solo tone for each solo. The sidebar and the Tone page show what was picked; choose a preset to override it.",
        "• Output Folder — where project files are saved.",
    ])

    _help_section("Step 4b — Check the Chart (Editor)", [
        "RS Studio decides some things about the chart for you. The Editor page shows them and lets you overrule them:",
        "",
        "• Sections — the parts of the song (intro, verse, chorus...) and the bar each one starts on. They come from the tab's section markers; a tab without markers gets sections worked out from the music, so check those against the song. Change a name, move a bar, add or remove a section, then Save changes.",
        "• Notes — RS Studio splits the recording into instruments and listens to the bass and the guitars on their own. Where they clearly play something other than the tab (a wrong note, a note that isn't played, a note the tab left out) the chart is corrected; chords no hand can hold are fixed too. Every change is listed with a tick box - untick it to keep the tab as written. Less certain findings are listed as suggestions, off until you tick them.",
        "• The first check of a song takes a few minutes (the split is kept afterwards). It needs a one-time download of the listening engine (about 1 GB): press 'Set up the note check' on the Editor page.",
        "• Your changes are saved next to the tab ('<tab name>.rsstudio.json') and used for every build. 'Back to automatic' drops your sections again.",
        "• After a build, the Log lists what a CustomsForge reviewer would still flag ([standards] lines).",
        "• Reference charts: put .psarc files of charts you trust (contest winners, reviewers' charts) in an 'examples' folder next to your tab. Every build is compared with them and the Log lists where your chart does something they don't ([reference] lines, with example times). Add or remove charts any time - the app re-learns on the next build.",
    ])

    _help_section("Step 5 — Tune Timing (Sync & Verify)", [
        "The tab is lined up with the audio automatically as soon as both are loaded. This page is for checking it.",
        "",
        "• Press  ▶ Play  - the notes scroll against the audio in real time. Click or drag the timeline to seek.",
        "• If every note is a whole bar early or late, click  ◀ 1 bar  or  1 bar ▶ .",
        "• For small offsets use the 0.05s / 0.1s / 0.5s nudges. Changes go straight into the build - nothing to apply.",
        "• Use the  Lyrics offset  nudges to shift lyrics independently of the notes.",
        "• BPM scale stretches the chart if the tab's tempo doesn't quite match the recording (set automatically).",
    ])

    _help_section("Step 6 — Build the CDLC", [
        "Click  ✓ Build & Export PSARC  in the Sync & Verify page, or  ⚡ Build  on the Main page.",
        "",
        "• RS Studio converts audio, generates chart XML, and packages everything into a .psarc file.",
        "• Progress is shown in a popup window while the build runs.",
        "• When done, find your .psarc in the Output Folder you set on the Main page.",
    ])

    _help_section("Step 7 — Install in Rocksmith", [
        "Copy the .psarc file into your Rocksmith DLC folder.",
        "",
        "• Default Rocksmith DLC path:  Steam\\steamapps\\common\\Rocksmith2014\\dlc\\",
        "• Launch Rocksmith 2014 Remastered — the song appears in Learn a Song.",
        "• If it doesn't show up, make sure you have the CDLC enabler (D3DX9 patch) installed.",
    ])

    _help_section("Tips & Troubleshooting", [
        "• No audio after Auto-Fetch? Make sure yt-dlp.exe and ffmpeg.exe are in the same folder as the app.",
        "• Build failed? Check the Log page for the exact error. Common causes: RSDDC_Build2.exe missing (re-run auto-setup), bad audio format, or no arrangements selected.",
        "• Lyrics not showing in-game? Make sure the .lrc file path is set in the Lyrics field on the Main page.",
        "• Wrong song fetched from YouTube? Paste a direct YouTube link into Audio URL before clicking Auto-Fetch.",
        "• Volume too loud in-game? Lower the Volume field (e.g. -12 instead of -8) and rebuild.",
        "• AI timestamps require faster-whisper — RS Studio installs it automatically on first use.",
        "• Change the color theme anytime on the  ◐ Theme  tab (the same six themes as ClipVault) — it's saved between sessions.",
        "• PDF import failed or looks wrong? Check the Log page — it prints per-PDF stats (systems/measures/notes) and 'warn measure N' notes for anything approximated. Make sure the PDF is Ultimate Guitar's own print-to-PDF export, not a scan or a different site's tab.",
    ])

    tk.Frame(help_inner, height=40, bg=COL["surface"]).pack()

    # ══════════════════════════════════════════════════════════════════════
    # PAGE: THEME
    # ══════════════════════════════════════════════════════════════════════
    theme_page = styled(tk.Frame(page_container), bg="surface"); pages["theme"] = theme_page
    page_header(theme_page, "Theme & Appearance")
    th_content = styled(tk.Frame(theme_page), bg="surface"); th_content.pack(fill="both", expand=True, padx=40, pady=28)

    styled(tk.Label(th_content, text="Color theme", font=("Segoe UI Semibold", 13)), fg="fg", bg="surface").pack(anchor="w")
    styled(tk.Label(th_content, text="The same themes as ClipVault - buttons, cards and the title bar all follow it.",
                    font=("Segoe UI", 9)), fg="muted", bg="surface").pack(anchor="w", pady=(2, 12))
    theme_grid = styled(tk.Frame(th_content), bg="surface"); theme_grid.pack(fill="x")
    _theme_tiles = {}

    def _apply_theme(key, accent=None):
        apply_palette(key, accent)
        save_settings({"theme": CURRENT_THEME[0], "custom_accent": accent or ""})
        refresh_theme(root, ttk)
        for _k, _t in _theme_tiles.items():
            try: _t.select(_k == CURRENT_THEME[0])
            except Exception: pass
        _side_refresh()
        log(f"Theme set to {THEMES[CURRENT_THEME[0]][0]}" + (f" with accent {accent}." if accent else "."))

    for _i, (_k, (_lab, _a1, _a2, _bgc, _pan)) in enumerate(THEMES.items()):
        if glass_ui is not None and glass_ui.HAS_PIL:
            _t = glass_ui.ThemeCard(theme_grid, _lab, _pan, _a1, _a2, lambda k=_k: _apply_theme(k),
                                    colors=lambda c: COL.get(c, "#888888"))
        else:
            _t = tk.Button(theme_grid, text=_lab, bg=_a1, fg="#ffffff", relief="flat", height=2,
                           command=lambda k=_k: _apply_theme(k))
            _t.select = lambda on, b=_t: b.configure(relief="sunken" if on else "flat")
        _t.grid(row=_i // 3, column=_i % 3, sticky="ew", padx=(0, 10), pady=(0, 10))
        _t.select(_k == CURRENT_THEME[0])
        _theme_tiles[_k] = _t
    for _c in range(3):
        theme_grid.columnconfigure(_c, weight=1, uniform="theme")

    def _open_color_picker():
        result = colorchooser.askcolor(color=COL["accent"], title="Choose Accent Color", parent=root)
        if result and result[1]:
            _apply_theme(CURRENT_THEME[0], result[1].lower())

    _acc_row = styled(tk.Frame(th_content), bg="surface"); _acc_row.pack(anchor="w", pady=(8, 0))
    btn_custom_col = GlassButton(_acc_row, text="⊕  Custom accent color…", relief="flat", bd=0, font=("Segoe UI", 10),
                                 cursor="hand2", padx=16, pady=7, command=_open_color_picker)
    styled(btn_custom_col, bg="card2", fg="fg"); btn_custom_col.pack(side="left")
    styled(tk.Label(_acc_row, text="Keeps the theme's background and swaps the accent. Pick a theme tile to go back.",
                    font=("Segoe UI", 8)), fg="dim", bg="surface").pack(side="left", padx=(12, 0))

    # ══════════════════════════════════════════════════════════════════════
    # MEDIA INSPECTOR
    # ══════════════════════════════════════════════════════════════════════
    _inspector_ref = [None]  # track open inspector modal
    _inspector_close_ref = [None]

    # A link pasted into the Audio URL box restarts the media window with it
    # (it opens by itself on loading a tab and searches with the tab's title).
    _url_pending = [None, ""]

    def _on_audio_url(*_):
        u = vars_["audio_url"].get().strip()
        if u == _url_pending[1] or not re.match(r"^(https?://|spotify:)", u):
            return
        _url_pending[1] = u
        if _url_pending[0] is not None:
            try: root.after_cancel(_url_pending[0])
            except Exception: pass

        def _go():
            _url_pending[0] = None
            if vars_["audio_url"].get().strip() != u:
                return
            if not vars_["gp"].get().strip():
                return
            try:
                if _inspector_ref[0] is not None and _inspector_ref[0].winfo_exists() and _inspector_close_ref[0]:
                    _inspector_close_ref[0]()
            except Exception:
                pass
            log(f"  [fetch] using the pasted link: {u}")
            ensure_dependencies_then_run(_show_media_inspector)
        _url_pending[0] = root.after(700, _go)
    vars_["audio_url"].trace_add("write", _on_audio_url)

    def _show_media_inspector():
        # Prevent double-open — bring existing one to front if alive
        if _inspector_ref[0] is not None:
            try:
                if _inspector_ref[0].winfo_exists():
                    _inspector_ref[0].lift()
                    _inspector_ref[0].focus_set()
                    return
            except Exception:
                pass
            _inspector_ref[0] = None

        artist = vars_["artist"].get().strip()
        title  = vars_["title"].get().strip()
        out_dir = vars_["out"].get()
        audio_url = vars_["audio_url"].get().strip()

        if not out_dir:
            return messagebox.showerror("Missing Folder", "Please select an Output Folder first.")
        if not audio_url and (not artist or not title):
            return messagebox.showwarning("Missing Info", "Provide an Audio URL, or load a GP file to auto-search by Artist & Title.")

        # Realize root geometry before reading coords
        root.update_idletasks()
        rx = root.winfo_rootx(); ry = root.winfo_rooty()
        rw = root.winfo_width();  rh = root.winfo_height()

        # Main modal dialog — frameless like the tools-download popup
        modal = tk.Toplevel(root)
        modal.transient(root)
        modal.overrideredirect(True)
        modal.configure(bg=COL["card"],
                        highlightthickness=1, highlightbackground=COL["border_hi"])
        w, h = 840, 480
        x = rx + max(0, (rw - w) // 2)
        y = ry + max(0, (rh - h) // 2)
        modal.geometry(f"{w}x{h}+{x}+{y}")
        modal.lift()
        modal.focus_set()
        modal.grab_set()
        _inspector_ref[0] = modal

        # Windows Tk quirk: overrideredirect(True) + grab_set() can leave the app
        # frozen/unresponsive if you Alt-Tab away and back while this modal is up
        # (e.g. mid-YouTube-search) - a borderless window doesn't go through the
        # normal OS focus-restore handshake, so Tk's modal grab can get stuck out
        # of sync with real OS focus and stop taking input on return. Releasing
        # the grab on focus-out and re-asserting it on focus-in keeps the two in
        # sync instead of deadlocking.
        def _modal_focus_out(_e=None):
            try: modal.grab_release()
            except Exception: pass
        def _modal_focus_in(_e=None):
            try:
                modal.lift()
                modal.grab_set()
            except Exception: pass
        modal.bind("<FocusOut>", _modal_focus_out)
        modal.bind("<FocusIn>", _modal_focus_in)
        # Belt-and-suspenders: overrideredirect windows are unreliable about
        # firing their OWN focus events on Windows (that's the same quirk
        # causing the freeze in the first place), so also bind on root — a
        # real top-level window that reliably fires FocusOut/FocusIn when the
        # whole app loses/regains OS focus (e.g. clicking a different window
        # entirely, not just Alt-Tab). Unbound again in _close() below.
        _root_focus_out_id = root.bind("<FocusOut>", _modal_focus_out, add="+")
        _root_focus_in_id = root.bind("<FocusIn>", _modal_focus_in, add="+")

        # Keep modal centred on root when user moves/resizes the window
        _cfg_cbid = [None]
        def _reposition_inspector(_e=None):
            try:
                if not modal.winfo_exists():
                    return
                nx = root.winfo_rootx(); ny = root.winfo_rooty()
                nrw = root.winfo_width(); nrh = root.winfo_height()
                modal.geometry(f"{w}x{h}+{nx + max(0,(nrw-w)//2)}+{ny + max(0,(nrh-h)//2)}")
            except Exception: pass
        _cfg_cbid[0] = root.bind("<Configure>", _reposition_inspector, add="+")
        m_head = tk.Frame(modal, bg=COL["card2"]); m_head.pack(fill="x")
        tk.Label(m_head, text="🎬 Media Inspector", font=("Segoe UI Semibold", 13), fg=COL["fg"], bg=COL["card2"]).pack(side="left", padx=24, pady=16)

        modal_state = {"process": None, "video_url": None, "yt_meta": {}}

        def _close(_e=None):
            if modal_state["process"]:
                try:
                    if sys.platform == "win32":
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(modal_state["process"].pid)], creationflags=CREATE_NO_WINDOW)
                    else:
                        modal_state["process"].kill()
                except Exception: pass
            try:
                if _cfg_cbid[0]:
                    root.unbind("<Configure>", _cfg_cbid[0])
            except Exception: pass
            try:
                root.unbind("<FocusOut>", _root_focus_out_id)
                root.unbind("<FocusIn>", _root_focus_in_id)
            except Exception: pass
            try: modal.grab_release()
            except Exception: pass
            try: modal.destroy()
            except Exception: pass
            _inspector_ref[0] = None
            # With overrideredirect=True, focus doesn't auto-return — force it back
            try: root.focus_force()
            except Exception: pass

        # Escape key closes the inspector
        modal.bind("<Escape>", _close)
        _inspector_close_ref[0] = _close

        btn_close = GlassButton(m_head, text="✕", font=("Segoe UI", 14), cursor="hand2", command=_close,
                              relief="flat", bd=0, bg=COL["card2"], fg=COL["muted"],
                              activebackground=COL["card2"], activeforeground=COL["fg"])
        btn_close.pack(side="right", padx=20)
        modal.protocol("WM_DELETE_WINDOW", _close)

        m_body = tk.Frame(modal, bg=COL["card"]); m_body.pack(fill="both", expand=True)
        m_body.pack_propagate(False)

        loading_frame = tk.Frame(m_body, bg=COL["card"]); loading_frame.pack(expand=True)
        loading_lbl = tk.Label(loading_frame, text="Searching for best match...", font=("Segoe UI", 11), fg=COL["muted"], bg=COL["card"])
        loading_lbl.pack()

        def fetch_info():
            _sp = {}     # Spotify's info for this song, when connected
            ytdlp = _find_exe("yt-dlp")
            if not ytdlp:
                def _dl_ytdlp_then_retry():
                    root.after(0, lambda: loading_lbl.configure(text="Downloading yt-dlp…"))
                    try:
                        here = os.path.dirname(os.path.abspath(__file__))
                        urllib.request.urlretrieve(
                            "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
                            os.path.join(here, "yt-dlp.exe"))
                        root.after(0, lambda: threading.Thread(target=fetch_info, daemon=True).start())
                    except Exception as ex:
                        root.after(0, lambda ex=ex: loading_lbl.configure(
                            text=f"✗ yt-dlp download failed: {ex}", fg=COL["warn"]))
                root.after(0, lambda: loading_lbl.configure(
                    text="yt-dlp not found — downloading now…", fg=COL["accent"]))
                threading.Thread(target=_dl_ytdlp_then_retry, daemon=True).start()
                return
            target_url = audio_url
            if target_url and spotify_meta is not None and spotify_meta.track_id(target_url):
                # A Spotify link: the song comes from Spotify, the audio from
                # the same recording on YouTube (Spotify can't be downloaded)
                if not spotify_meta.connected(load_settings):
                    root.after(0, lambda: loading_lbl.configure(
                        text="✗ Spotify links work once Spotify is connected (Main page, Song Info from Spotify) "
                             "- or paste a YouTube link.", fg=COL["warn"]))
                    return
                root.after(0, lambda: loading_lbl.configure(text="Reading the Spotify link…"))
                _sp = spotify_meta.track(target_url, load_settings, save_settings, log=log)
                if not _sp:
                    root.after(0, lambda: loading_lbl.configure(
                        text="✗ Couldn't read that Spotify link (see the Log).", fg=COL["warn"]))
                    return
                _SPOTIFY_PICK.clear(); _SPOTIFY_PICK.update(_sp); _SPOTIFY_PICK["_from_link"] = True
                _d = int(_sp.get("duration") or 0)
                log(f"  [spotify] link: '{_sp.get('artist')}' — '{_sp.get('title')}' "
                    f"[{_sp.get('album')} {_sp.get('year')}], {_d // 60}:{_d % 60:02d} - finding it on YouTube")
                root.after(0, lambda v=dict(_sp): (vars_["title"].set(v["title"]), vars_["artist"].set(v["artist"]),
                                                   vars_["album"].set(v["album"] or "Single"),
                                                   vars_["year"].set(v["year"] or vars_["year"].get())))
                target_url = ""
            if not target_url:
                # With Spotify connected: search YouTube for the song's real
                # name, and pick the upload as long as the real recording
                if not _sp and spotify_meta is not None and spotify_meta.connected(load_settings):
                    root.after(0, lambda: loading_lbl.configure(text="Looking the song up on Spotify…"))
                    _sp = song_info(artist, title, log=log)
                    if _sp.get("source") != "Spotify":
                        _sp = {}
                    if _sp:
                        _d = int(_sp.get("duration") or 0)
                        log(f"  [spotify] '{_sp.get('artist')}' — '{_sp.get('title')}' "
                            f"[{_sp.get('album')} {_sp.get('year')}], {_d // 60}:{_d % 60:02d} long")
                    else:
                        log("  [spotify] song not found on Spotify - searching with the tab's title")
                cl_title = clean_title_for_api(_sp.get("title") or title)
                cl_artist = clean_title_for_api(_sp.get("artist") or artist)
                # Search cleanly for the song itself — don't force "lyric video"
                # into the query. That used to pull in an unrelated video that
                # merely happened to be *labeled* a lyric video (matching the
                # extra query words) instead of the actual requested song,
                # especially for less-popular tracks with no real lyric video.
                # Lyrics themselves come from lrclib/Genius separately, not
                # from the YouTube video, so there's no need to chase that
                # label in the search query — _pick_clean_audio() still scores
                # actual lyric-video results higher among genuine matches, and
                # now also penalizes titles that don't resemble the search.
                ytm_url = f"ytmsearch5:{cl_artist} {cl_title}"
                yt_url  = f"ytsearch10:{cl_artist} {cl_title}"
                def _try_search(url):
                    cmd = [ytdlp, "--dump-json", "--no-warnings", "--no-playlist", url]
                    try:
                        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=30, creationflags=CREATE_NO_WINDOW)
                    except subprocess.TimeoutExpired:
                        # Don't let a slow/stuck search hang the whole flow — treat it
                        # like "no results" so the caller falls through to the next
                        # strategy (or surfaces a clear error if both time out).
                        log(f"  [fetch] YouTube search timed out (30s): {url}")
                        return []
                    return [l for l in r.stdout.split('\n') if l.strip().startswith('{')]
                # This used to run unguarded — an unhandled exception here (e.g. a
                # network hiccup raising something other than TimeoutExpired) would
                # silently kill the background thread and leave the modal frozen on
                # "Searching..." forever, with no error shown. Wrap it so any failure
                # is visible instead of an invisible hang.
                try:
                    root.after(0, lambda: loading_lbl.configure(text="Searching YouTube…"))
                    lines = _try_search(yt_url)
                    if not lines:
                        root.after(0, lambda: loading_lbl.configure(text="Trying YouTube Music…"))
                        lines = _try_search(ytm_url)       # fallback: clean audio
                    target_url = yt_url  # used for webpage_url fallback
                except Exception as _se:
                    log(f"  [fetch] YouTube search failed: {_se}")
                    root.after(0, lambda e=_se: loading_lbl.configure(
                        text=f"✗ YouTube search failed: {e}", fg=COL["warn"]))
                    return
                if not lines:
                    root.after(0, lambda: loading_lbl.configure(
                        text="✗ No YouTube results found. Try pasting a direct YouTube URL instead.",
                        fg=COL["warn"]))
                    return
            else:
                root.after(0, lambda: loading_lbl.configure(text="Extracting metadata…"))
            try:
                if not target_url.startswith("ytm") and not target_url.startswith("yts"):
                    # Direct URL — run dump-json
                    cmd = [ytdlp, "--dump-json", "--no-warnings", "--no-playlist", target_url]
                    res = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=30, creationflags=CREATE_NO_WINDOW)
                    lines = [l for l in res.stdout.split('\n') if l.strip().startswith('{')]
                if not lines:
                    raise Exception("No video data found. Try pasting a direct YouTube URL.")
                # GP tab length (Songsterr tabs are timed to a specific master) —
                # used to pick the closest-length audio so the chart lines up
                # without stretching the ending.
                _gp_tab_dur = None
                try:
                    _gpp = vars_["gp"].get()
                    if _gpp and os.path.isfile(_gpp):
                        _gp_tab_dur = get_gp_content_duration(_gpp)
                except Exception:
                    _gp_tab_dur = None
                # Choose the cleanest source closest in length to the GP tab.
                _target = (_sp.get("duration") or 0) or _gp_tab_dur
                vdata = _pick_clean_audio(lines, target_dur=_target,
                                          search_title=_sp.get("title") or title,
                                          search_artist=_sp.get("artist") or artist)
                v_title = vdata.get("title", "Unknown Title")
                v_chan  = vdata.get("uploader", "Unknown Channel")
                v_dur   = vdata.get("duration_string", "0:00")
                if _sp.get("duration"):
                    try:
                        _cd = float(vdata.get("duration") or 0)
                        if _cd > 0:
                            log(f"  [audio] Spotify length {_sp['duration']:.0f}s · picked "
                                f"audio {_cd:.0f}s (Δ {abs(_cd - _sp['duration']):.0f}s)")
                    except Exception:
                        pass
                elif _gp_tab_dur:
                    try:
                        _cd = float(vdata.get("duration") or 0)
                        if _cd > 0:
                            log(f"  [audio] GP tab ≈ {_gp_tab_dur:.0f}s · picked "
                                f"audio {_cd:.0f}s (Δ {abs(_cd-_gp_tab_dur):.0f}s)")
                    except Exception:
                        pass
                # Pick highest-res thumbnail
                thumbs = vdata.get("thumbnails", [])
                v_thumb = thumbs[-1].get("url","") if thumbs else vdata.get("thumbnail","")
                modal_state["video_url"] = vdata.get("webpage_url", target_url)

                # Extract music metadata from yt-dlp (YouTube Music provides these)
                yt_album    = vdata.get("album", "") or ""
                yt_artist   = vdata.get("artist","") or vdata.get("uploader","") or ""
                yt_track    = vdata.get("track","") or ""
                yt_year_raw = vdata.get("release_year","") or ""
                if not yt_year_raw and vdata.get("release_date"):
                    yt_year_raw = str(vdata["release_date"])[:4]
                yt_year = str(yt_year_raw)[:4]

                # Try MusicBrainz for authoritative album + release year
                mb_album, mb_year = "", ""
                try:
                    root.after(0, lambda: loading_lbl.configure(text="Looking up release info…"))
                    mb_q = urllib.parse.quote(f'artist:"{artist}" recording:"{title}"')
                    mb_url = f"https://musicbrainz.org/ws/2/recording/?query={mb_q}&fmt=json&limit=5"
                    mb_req = urllib.request.Request(mb_url,
                        headers={"User-Agent": "gp2rs-studio/2.0 ( https://github.com/Ynzie/RS-Studio )"})
                    with urllib.request.urlopen(mb_req, timeout=8) as r:
                        mb_data = json.loads(r.read().decode("utf-8"))
                    for rec in mb_data.get("recordings", []):
                        releases = rec.get("releases", [])
                        # Prefer official albums over singles/compilations
                        for rel in releases:
                            rg = rel.get("release-group", {})
                            rtype = rg.get("primary-type", "")
                            if rtype == "Album":
                                mb_album = rel.get("title", "")
                                mb_year  = (rel.get("date") or "")[:4]
                                break
                        if mb_album:
                            break
                        # Fallback: any release with a date
                        if not mb_album and releases:
                            mb_album = releases[0].get("title", "")
                            mb_year  = (releases[0].get("date") or "")[:4]
                            break
                except Exception:
                    pass  # MusicBrainz unreachable — use yt-dlp data

                # Merge: MusicBrainz wins if it found something
                final_album = mb_album or yt_album
                final_year  = mb_year  or yt_year

                modal_state["yt_meta"] = {
                    "album":  final_album.strip(),
                    "artist": yt_artist.strip(),
                    "track":  yt_track.strip(),
                    "year":   final_year,
                    "title":  v_title,   # raw video title e.g. "THE PERFUME OF DECAY [OFFICIAL VIDEO]"
                }
                root.after(0, lambda: _build_inspector_ui(v_title, v_chan, v_dur, v_thumb))
            except Exception as e:
                root.after(0, lambda e=e: loading_lbl.configure(text=f"✗ {e}", fg=COL["warn"]))

        def _build_inspector_ui(v_title, v_chan, v_dur, v_thumb):
            loading_frame.pack_forget()
            content_frame = tk.Frame(m_body, bg=COL["card"])
            content_frame.pack(fill="both", expand=True, padx=30, pady=30)

            left_frame = tk.Frame(content_frame, bg=COL["card"]); left_frame.pack(side="left", fill="y", padx=(0, 30))

            vid_frame = tk.Frame(left_frame, highlightthickness=1, bg=COL["field"], highlightbackground=COL["border"], width=320, height=180)
            vid_frame.pack(anchor="n"); vid_frame.pack_propagate(False)

            thumb_lbl = tk.Label(vid_frame, text="Loading Image...", font=("Segoe UI", 10), bg=COL["field"], fg=COL["dim"])
            thumb_lbl.pack(expand=True, fill="both")

            if v_thumb and HAS_PIL:
                def _dl_thumb():
                    try:
                        req = urllib.request.Request(v_thumb, headers={"User-Agent": "Mozilla/5.0"})
                        with urllib.request.urlopen(req, timeout=10) as r: raw = r.read()
                        img = Image.open(io.BytesIO(raw))
                        iw, ih = img.size; tr = 16/9; cr = iw/ih
                        if cr > tr:
                            nw = int(tr * ih); lft = (iw - nw)//2; img = img.crop((lft, 0, lft+nw, ih))
                        elif cr < tr:
                            nh = int(iw / tr); top = (ih - nh)//2; img = img.crop((0, top, iw, top+nh))
                        img = img.resize((320, 180), Image.Resampling.LANCZOS)
                        def apply_img():
                            photo = ImageTk.PhotoImage(img)
                            thumb_lbl.configure(image=photo, text=""); thumb_lbl.image = photo
                            main_vid_state["thumb_obj"] = photo
                            # Fetch real album art from iTunes; fall back to YT thumbnail
                            if not vars_["art"].get().strip() and out_dir:
                                # song_dir was never defined in this scope, so this def
                                # raised NameError and iTunes art was never fetched here.
                                # Use the same per-song folder _trigger_automagic uses.
                                def _sfn(s): return re.sub(r"[^\w\- ]", "", s).strip().replace(" ", "_")[:40]
                                _sk = (_sv.get("song_key") or "").strip() or (
                                    _sfn(artist or "Unknown") + "_" + _sfn(title or "Unknown"))
                                song_dir = os.path.join(out_dir, _sk)
                                def _fetch_art_itunes(a=artist, t=title, d=song_dir, snap=img):
                                    def _simplify(s):
                                        return re.sub(r"[^a-z0-9]+", "", s.lower())
                                    try:
                                        os.makedirs(d, exist_ok=True)
                                    except Exception:
                                        pass
                                    try:
                                        # Spotify first when connected, then iTunes;
                                        # only a title + artist match counts
                                        _mi = song_info(a, t, log=lambda m_: root.after(0, lambda m_=m_: log(m_)))
                                        _src = _mi.get("source", "iTunes")
                                        results = ([{"trackName": t, "artistName": a, "artworkUrl100": _mi["art_url"]}]
                                                   if _mi.get("art_url") and _mi.get("match_score", 0) >= 2 else [])
                                        art_url = ""
                                        tl_n = _simplify(t); al_n = _simplify(a)
                                        for res in results:
                                            tn = _simplify(res.get("trackName",""))
                                            an = _simplify(res.get("artistName",""))
                                            if (tl_n in tn or tn in tl_n) and (al_n in an or an in al_n):
                                                art_url = res.get("artworkUrl100","")
                                                break
                                        if art_url:
                                            art_url = art_url.replace("100x100bb","600x600bb").replace("100x100","600x600")
                                            art_dest = os.path.join(d, "cover.jpg")
                                            req3 = urllib.request.Request(
                                                art_url, headers={"User-Agent": "Mozilla/5.0"})
                                            with urllib.request.urlopen(req3, timeout=10) as r3, \
                                                 open(art_dest, "wb") as f:
                                                f.write(r3.read())
                                            root.after(0, lambda p=art_dest: vars_["art"].set(p))
                                            root.after(0, lambda s_=_src: log(f"  [art] ✓ {s_} album art downloaded"))
                                            return
                                    except Exception as ex:
                                        root.after(0, lambda ex=ex: log(f"  [art] iTunes fetch failed: {ex}"))
                                    # Fallback: save YT thumbnail
                                    try:
                                        thumb_art = os.path.join(d, "cover_yt.jpg")
                                        # JPEG can't store alpha/palette (webp thumbs are often RGBA)
                                        snap.convert("RGB").save(thumb_art, "JPEG", quality=90)
                                        root.after(0, lambda p=thumb_art: vars_["art"].set(p))
                                        root.after(0, lambda: log("  [art] saved YT thumbnail (no album art found)"))
                                    except Exception: pass
                                threading.Thread(target=_fetch_art_itunes, daemon=True).start()
                        root.after(0, apply_img)
                    except Exception:
                        root.after(0, lambda: thumb_lbl.configure(text="No Image Available"))
                threading.Thread(target=_dl_thumb, daemon=True).start()

            right_frame = tk.Frame(content_frame, bg=COL["card"]); right_frame.pack(side="left", fill="both", expand=True)

            tk.Label(right_frame, text="BEST MATCH FOUND", font=("Segoe UI Semibold", 9), fg=COL["accent"], bg=COL["card"]).pack(anchor="w")
            tk.Label(right_frame, text=v_title, font=("Segoe UI Semibold", 16), wraplength=340, justify="left", fg=COL["fg"], bg=COL["card"]).pack(anchor="w", pady=(4, 16))

            meta_f = tk.Frame(right_frame, bg=COL["card"]); meta_f.pack(fill="x", anchor="w")
            tk.Label(meta_f, text="Channel: ", font=("Segoe UI Semibold", 11), fg=COL["dim"], bg=COL["card"]).grid(row=0, column=0, sticky="w")
            tk.Label(meta_f, text=v_chan, font=("Segoe UI", 11), fg=COL["muted"], bg=COL["card"]).grid(row=0, column=1, sticky="w")
            tk.Label(meta_f, text="Duration: ", font=("Segoe UI Semibold", 11), fg=COL["dim"], bg=COL["card"]).grid(row=1, column=0, sticky="w", pady=(4, 0))
            tk.Label(meta_f, text=v_dur, font=("Segoe UI", 11), fg=COL["muted"], bg=COL["card"]).grid(row=1, column=1, sticky="w", pady=(4, 0))
            ym = modal_state.get("yt_meta", {})
            if ym.get("album"):
                tk.Label(meta_f, text="Album: ", font=("Segoe UI Semibold", 11), fg=COL["dim"], bg=COL["card"]).grid(row=2, column=0, sticky="w", pady=(4,0))
                tk.Label(meta_f, text=ym["album"], font=("Segoe UI", 11), fg=COL["ok"], bg=COL["card"]).grid(row=2, column=1, sticky="w", pady=(4,0))

            ctrl_frame = tk.Frame(right_frame, bg=COL["card"]); ctrl_frame.pack(fill="x", side="bottom")

            def _toggle_play():
                if modal_state["process"]:
                    try:
                        if sys.platform == "win32":
                            subprocess.run(["taskkill", "/F", "/T", "/PID", str(modal_state["process"].pid)], creationflags=CREATE_NO_WINDOW)
                        else: modal_state["process"].kill()
                    except: pass
                    modal_state["process"] = None
                    btn_play.configure(text="▶ Play Video Preview")
                    thumb_lbl.pack(expand=True, fill="both")
                else:
                    btn_play.configure(text="Loading stream...")
                    def _play_thread():
                        try:
                            ffplay, ytdlp2 = _find_exe("ffplay"), _find_exe("yt-dlp")
                            res = subprocess.run([ytdlp2, "-f", "best[height<=480]/best", "-g", "--no-warnings", modal_state["video_url"]], capture_output=True, text=True, errors="replace", timeout=20, creationflags=CREATE_NO_WINDOW)
                            stream_url = res.stdout.strip()
                            if stream_url and ffplay:
                                vid_title = f"RS_Studio_Preview_{random.randint(10000,99999)}"
                                cmd2 = [ffplay, "-window_title", vid_title, "-noborder",
                                        "-x", "320", "-y", "180", "-left", "-9999", "-top", "-9999",
                                        "-autoexit", "-volume", "50", stream_url]
                                proc = subprocess.Popen(cmd2, creationflags=CREATE_NO_WINDOW)
                                modal_state["process"] = proc
                                if sys.platform == "win32":
                                    import ctypes
                                    hwnd = 0
                                    for _ in range(80):
                                        hwnd = ctypes.windll.user32.FindWindowW(None, vid_title)
                                        if hwnd: break
                                        time.sleep(0.05)
                                    if hwnd:
                                        GWL_STYLE = -16; WS_CHILD = 0x40000000; SWP_SHOWWINDOW = 0x0040
                                        ctypes.windll.user32.SetParent(hwnd, vid_frame.winfo_id())
                                        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_STYLE, WS_CHILD)
                                        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 320, 180, SWP_SHOWWINDOW)
                                        root.after(0, lambda: thumb_lbl.pack_forget())
                                        root.after(0, lambda: btn_play.configure(text="⏹ Stop Video"))
                                    else:
                                        root.after(0, lambda: btn_play.configure(text="⏹ Stop Video"))
                                else:
                                    root.after(0, lambda: btn_play.configure(text="⏹ Stop Video"))
                                proc.wait()
                                modal_state["process"] = None
                                root.after(0, lambda: thumb_lbl.pack(expand=True, fill="both"))
                                root.after(0, lambda: btn_play.configure(text="▶ Play Video Preview"))
                        except Exception:
                            root.after(0, lambda: btn_play.configure(text="▶ Play Video Preview"))
                    threading.Thread(target=_play_thread, daemon=True).start()

            def _confirm():
                v_url = modal_state["video_url"]
                _url_pending[1] = v_url
                vars_["audio_url"].set(v_url)
                main_vid_state["url"] = v_url
                # Apply metadata from yt-dlp — always overwrite album/year since GP files
                # don't carry this info and yt-dlp (especially YouTube Music) is authoritative.
                import datetime as _dt2
                _this_year = str(_dt2.date.today().year)
                ym = modal_state.get("yt_meta", {})
                # Always update album — fall back to "Single" rather than leaving "Single"
                vars_["album"].set(ym["album"] if ym.get("album") else "Single")
                if ym.get("year"):
                    vars_["year"].set(ym["year"])
                elif vars_["year"].get() in ("", _this_year):
                    pass  # keep current-year default rather than clearing
                # Only fill artist/title if not already set — keeps lrclib search clean
                # Derive clean artist + title from YouTube metadata.
                # YouTube Music structured fields are often wrong/truncated for regular YT videos,
                # so we also parse the raw video title and pick whichever version is longer.
                import re as _re_t
                _raw_vt   = ym.get("title", "")
                _clean_vt = _re_t.sub(r"[\[\(][^\]\)]*[\]\)]", "", _raw_vt).strip(" -|")
                _vt_artist, _vt_title = "", ""
                if " - " in _clean_vt:
                    _vt_artist, _vt_title = [p.strip() for p in _clean_vt.split(" - ", 1)]

                # Pick the LONGEST across: YouTube Music track tag, video-title parse, album-extracted title
                _ym_artist = (ym.get("artist") or "").strip()
                _ym_track  = (ym.get("track")  or "").strip()
                _ym_album  = (ym.get("album")  or "").strip()
                # Album often contains full title e.g. "The Perfume of Decay - Single" → extract it
                _album_title = _re_t.sub(
                    r'\s*[-–]\s*(Single|EP|Album|Deluxe.*|Remaster.*|Live.*|Acoustic.*)$',
                    '', _ym_album, flags=_re_t.IGNORECASE).strip()
                _yt_artist = (_ym_artist if len(_ym_artist) >= len(_vt_artist) else _vt_artist).title()
                _title_candidates = [c for c in [_ym_track, _vt_title, _album_title] if c]
                _yt_title = (max(_title_candidates, key=len) if _title_candidates else "").title()
                if not _yt_artist: _yt_artist = (_ym_artist or _vt_artist).title()
                if not _yt_title:  _yt_title  = (_ym_track  or _vt_title ).title()

                # Only fill artist/title from YouTube when the field is EMPTY.
                # GP-file metadata (set in load_gp) is the authoritative source for
                # the song title/artist; YouTube video titles are frequently parsed
                # into the wrong fields ("Official Video", channel name, etc.) which
                # then poisons the lyrics lookup. Keep the reliable GP values.
                if _yt_artist and not vars_["artist"].get().strip():
                    vars_["artist"].set(_yt_artist)
                if _yt_title and not vars_["title"].get().strip():
                    vars_["title"].set(_yt_title)

                # Cache YouTube-sourced values as a FALLBACK only (used when the UI
                # fields are blank). Lyrics lookup prefers the UI/GP fields.
                _yt_meta_cache[0] = {"artist": _yt_artist, "title": _yt_title,
                                     "raw_title": _raw_vt}

                _close()
                _trigger_automagic(v_url)

            btn_cancel = GlassButton(ctrl_frame, text="Cancel", font=("Segoe UI", 10), cursor="hand2", command=_close,
                                   relief="flat", bd=0, padx=16, pady=8, bg=COL["card2"], fg=COL["fg"], activebackground=COL["border_hi"])
            btn_cancel.pack(side="left")
            btn_confirm = GlassButton(ctrl_frame, text="✓ Download & Use Audio", font=("Segoe UI Semibold", 10),
                                    fg="white" if COL["accent"] != "#ffffff" else "black", cursor="hand2",
                                    command=_confirm, relief="flat", bd=0, padx=16, pady=10,
                                    bg=COL["accent"], activebackground=COL["accent_hi"])
            btn_confirm.pack(side="right", fill="x", expand=True, padx=(12, 0))
            btn_play = GlassButton(left_frame, text="▶ Play Video Preview", font=("Segoe UI Semibold", 10),
                                 cursor="hand2", command=_toggle_play, relief="flat", bd=0, padx=16, pady=8,
                                 bg=COL["card2"], fg=COL["fg"], activebackground=COL["border_hi"])
            btn_play.pack(fill="x", pady=(12, 0))

        threading.Thread(target=fetch_info, daemon=True).start()

    # ── AUTOMAGIC DOWNLOAD ────────────────────────────────────────────────
    def _trigger_automagic(confirmed_url):
        """Download audio from confirmed_url via yt-dlp, set vars_["audio"] and preview."""
        out_dir = vars_["out"].get()
        if not out_dir or not os.path.isdir(out_dir):
            return messagebox.showerror("Missing Folder", "Please set an Output Folder before downloading.")

        # Per-song subfolder derived from artist + title
        def _safe_fn(s): return re.sub(r'[^\w\- ]', '', s).strip().replace(' ', '_')[:40]
        # Prefer YouTube-sourced values (set by _confirm before _trigger_automagic)
        # over GP file metadata which is often truncated or wrong
        _yt_c = _yt_meta_cache[0]
        _sk_artist = (vars_["artist"].get().strip() or _yt_c.get("artist", "")).strip() or "Unknown"
        _sk_title  = (vars_["title"].get().strip()  or _yt_c.get("title",  "")).strip()  or "Unknown"
        song_key  = f"{_safe_fn(_sk_artist)}_{_safe_fn(_sk_title)}"
        _sv["song_key"] = song_key
        song_dir  = os.path.join(out_dir, song_key)
        os.makedirs(song_dir, exist_ok=True)

        # Auto-fetch album art from iTunes if not already set
        def _fetch_art():
            if vars_["art"].get() and os.path.isfile(vars_["art"].get()):
                return  # already have art
            try:
                _m = song_info(_sk_artist, _sk_title, log=log) or {}
                if _m.get("art_url") and _m.get("match_score", 0) >= 2:
                    import urllib.request
                    _art_path = os.path.join(song_dir, "cover.jpg")
                    urllib.request.urlretrieve(_m["art_url"], _art_path)
                    root.after(0, lambda p=_art_path: vars_["art"].set(p))
                    log(f"  [art] ✓ Cover art downloaded from {_m.get('source', 'iTunes')}")
                    # NOTE: title/artist/album/year are set authoritatively by the
                    # itunes_metadata() step in the download worker (runs before the
                    # lyrics lookup). This thread only handles cover art now, to
                    # avoid two threads racing to write the same fields.
            except Exception as _ae:
                log("  [art] Art fetch failed: " + str(_ae))
        threading.Thread(target=_fetch_art, daemon=True).start()

        ytdlp  = _find_exe("yt-dlp")
        ffmpeg = _find_exe("ffmpeg")
        if not ytdlp:
            return messagebox.showerror("Missing tool", "yt-dlp not found. Run Auto-Fetch again to re-download it.")

        # ── Progress card (no grab — download runs in background, user can switch windows) ──
        root.update_idletasks()
        rx = root.winfo_rootx(); ry = root.winfo_rooty()
        rw = root.winfo_width();  rh = root.winfo_height()

        dl_card = tk.Toplevel(root)
        dl_card.transient(root)
        dl_card.overrideredirect(True)
        dl_card.attributes("-topmost", True)
        dl_card.configure(bg=COL["card"], highlightthickness=1,
                          highlightbackground=COL["border_hi"])
        cw, ch = 400, 130
        dl_card.geometry(f"{cw}x{ch}+{rx+(rw-cw)//2}+{ry+(rh-ch)//2}")
        dl_card.lift()

        status_var2 = tk.StringVar(value="Starting download…")
        title_var2  = tk.StringVar(value="⬇  Downloading Audio")
        tk.Label(dl_card, textvariable=title_var2, font=("Segoe UI Semibold", 12),
                 bg=COL["card"], fg=COL["fg"]).pack(pady=(20, 6))
        tk.Label(dl_card, textvariable=status_var2, font=("Segoe UI", 9),
                 bg=COL["card"], fg=COL["muted"], wraplength=360).pack()

        def _safe_status(msg):
            """Update status only if the card still exists."""
            try:
                if dl_card.winfo_exists():
                    status_var2.set(msg)
            except Exception:
                pass

        def _close_overlay():
            try: dl_card.destroy()
            except Exception: pass

        def _dl_worker():
            try:
                dest_dir = song_dir  # already created above with correct name
                out_tmpl = os.path.join(dest_dir, f"{song_key}.%(ext)s")
                # Remove stale audio files from previous fetch of this song
                for f in os.listdir(dest_dir):
                    if f.startswith(song_key) and any(f.endswith(e) for e in (".wav",".mp3",".m4a",".webm",".opus")):
                        try: os.remove(os.path.join(dest_dir, f))
                        except Exception: pass

                _ff = _find_exe("ffmpeg")

                # Always update yt-dlp before downloading — YouTube breaks old versions frequently
                root.after(0, lambda: _safe_status("Updating yt-dlp…"))
                try:
                    subprocess.run([ytdlp, "-U"], capture_output=True,
                                   creationflags=CREATE_NO_WINDOW, timeout=90)
                except Exception:
                    pass

                def _run_ytdlp(client, fmt=None):
                    c = [ytdlp, "-x", "--no-playlist", "--no-warnings"]
                    if fmt:
                        c += ["-f", fmt]
                    if client:
                        c += ["--extractor-args", f"youtube:player_client={client}"]
                    if _ff:
                        c += ["--ffmpeg-location", os.path.dirname(_ff)]
                    c += ["-o", out_tmpl, confirmed_url]
                    return subprocess.run(c, capture_output=True,
                                          creationflags=CREATE_NO_WINDOW, timeout=300)

                # Try strategies in order until one succeeds
                # Prefer YouTube's Opus stream (full range to ~20 kHz) over the
                # 128k AAC one (cuts off ~16-17 kHz) whenever a client offers it.
                # -x keeps the downloaded codec as is (no lossy re-encode).
                _BEST_AUDIO = "bestaudio[acodec=opus]/bestaudio/best"
                _strategies = [
                    ("ios",          _BEST_AUDIO),
                    ("web",          _BEST_AUDIO),
                    ("mweb",         _BEST_AUDIO),
                    (None,           _BEST_AUDIO),
                    (None,           None),
                ]
                proc = None
                for _client, _fmt in _strategies:
                    root.after(0, lambda c=_client: _safe_status(
                        f"Downloading audio ({c or 'default'} client)…"))
                    proc = _run_ytdlp(_client, _fmt)
                    _stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace")
                    if proc.returncode == 0:
                        log(f"  [fetch] yt-dlp succeeded (client={_client}, fmt={_fmt})")
                        break
                    log(f"  [fetch] Strategy client={_client} fmt={_fmt} failed: "
                        f"{_stderr_txt[-200:]}")

                # Find the downloaded audio file. Restrict to AUDIO extensions only:
                # the song folder also holds .lrc/.txt/.dlc.xml/.dds, and a loose
                # "any song_key* file" match grabs the .lrc as if it were the audio
                # (it sorts before .opus), which then breaks the previewer and build.
                _AUD_EXTS = (".wav", ".mp3", ".m4a", ".webm", ".opus", ".ogg", ".flac", ".aac")
                raw_audio = None
                for f in sorted(os.listdir(dest_dir)):
                    if f.startswith(song_key) and f.lower().endswith(".wav"):
                        raw_audio = os.path.join(dest_dir, f); break
                if not raw_audio:
                    for f in sorted(os.listdir(dest_dir)):
                        if f.startswith(song_key) and f.lower().endswith(_AUD_EXTS):
                            raw_audio = os.path.join(dest_dir, f); break

                # Quality check on the ORIGINAL downloaded file, before any WAV
                # conversion below (which would mask the real source quality).
                if raw_audio and os.path.exists(raw_audio):
                    check_audio_quality(raw_audio, log)

                if not raw_audio or not os.path.exists(raw_audio):
                    err_detail = (proc.stderr or b"").decode("utf-8", errors="replace")[-600:]
                    log(f"  [fetch] yt-dlp stderr: {err_detail}")
                    any_audio = None
                    for f in sorted(os.listdir(dest_dir)):
                        if f.startswith(song_key) and f.lower().endswith(_AUD_EXTS):
                            any_audio = os.path.join(dest_dir, f); break
                    if any_audio and ffmpeg:
                        root.after(0, lambda: _safe_status("Converting audio to WAV..."))
                        wav_out = os.path.join(dest_dir, f"{song_key}.wav")
                        conv = subprocess.run(
                            [ffmpeg, "-y", "-i", any_audio, "-ar", "48000",
                             "-ac", "2", "-sample_fmt", "s16", wav_out],
                            capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=120)
                        if os.path.exists(wav_out):
                            raw_audio = wav_out
                            log(f"  [fetch] Converted to WAV: {wav_out}")
                        else:
                            log(f"  [fetch] ffmpeg convert stderr: {conv.stderr.decode('utf-8','replace')[-300:]}")
                    if not raw_audio or not os.path.exists(raw_audio):
                        raise Exception(f"yt-dlp finished but no audio file found.\n{err_detail}")

                # Convert to WAV if needed (Rocksmith requires PCM WAV)
                if raw_audio and not raw_audio.lower().endswith(".wav") and ffmpeg:
                    root.after(0, lambda: _safe_status("Converting to WAV…"))
                    wav_out = os.path.join(dest_dir, f"{song_key}.wav")
                    conv = subprocess.run(
                        [ffmpeg, "-y", "-i", raw_audio, "-ar", "48000",
                         "-ac", "2", "-sample_fmt", "s16", wav_out],
                        capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=120)
                    if os.path.exists(wav_out):
                        raw_audio = wav_out
                        log(f"  [fetch] Converted to WAV: {wav_out}")
                    else:
                        log(f"  [fetch] WAV conversion failed, using original: {raw_audio}")

                root.after(0, lambda: vars_["audio"].set(raw_audio))
                log(f"  [fetch] Audio saved: {raw_audio}")

                # Generate preview clip
                if ffmpeg:
                    root.after(0, lambda: _safe_status("Generating preview clip…"))
                    try:
                        prev_path = os.path.join(dest_dir, f"{song_key}_preview.wav")
                        subprocess.run(
                            [ffmpeg, "-y", "-i", raw_audio,
                             "-ss", "60", "-t", "30",
                             "-acodec", "pcm_s16le", prev_path],
                            capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=60)
                        if os.path.exists(prev_path):
                            root.after(0, lambda: vars_["preview_audio"].set(prev_path))
                            log(f"  [fetch] Preview saved: {prev_path}")
                    except Exception as pe:
                        log(f"  [fetch] Preview generation failed: {pe}")

                # ── Authoritative metadata from iTunes ─────────────────────────
                # YouTube gives us the audio; iTunes gives us the real
                # title/artist/album/year. Runs BEFORE the lyrics lookup so the
                # lyrics search uses clean data (not YouTube-parsed text).
                _meta = {}
                try:
                    _seed_artist = (vars_["artist"].get().strip()
                                    or _yt_meta_cache[0].get("artist", ""))
                    _seed_title  = (vars_["title"].get().strip()
                                    or _yt_meta_cache[0].get("title", ""))
                    root.after(0, lambda: _safe_status("Looking up song info…"))
                    _meta = song_info(_seed_artist, _seed_title, log=log) or {}
                    # Confidence guard: if iTunes returns something unrelated to the
                    # seed (wrong song entirely), don't let it clobber the fields.
                    # NOTE: the "seed" here is usually the raw heuristic YouTube-title
                    # parse, which is itself unreliable (casing, multi-artist joins,
                    # accents, "feat." clutter). A score>=2 iTunes match already means
                    # itunes_metadata() matched BOTH title and artist substrings against
                    # that same seed, so re-vetoing it with a strict text-similarity
                    # ratio was throwing away good corrections. Only weak (title-only)
                    # matches get the extra scrutiny now.
                    if _meta and _seed_title.strip() and (_meta.get("match_score", 0) < 2):
                        import difflib as _dl
                        def _nrm(s): return re.sub(r"[^a-z0-9]", "", (s or "").lower())
                        _ts = _dl.SequenceMatcher(None, _nrm(_meta.get("title")),
                                                  _nrm(_seed_title)).ratio()
                        _as = _dl.SequenceMatcher(None, _nrm(_meta.get("artist")),
                                                  _nrm(_seed_artist)).ratio()
                        if _ts < 0.45 and _as < 0.45:
                            _rej_msg = (f"iTunes match '{_meta.get('artist')} - "
                                        f"{_meta.get('title')}' looked unrelated to "
                                        f"'{_seed_artist} - {_seed_title}' — kept the "
                                        f"YouTube-parsed title/artist instead. Double-check "
                                        f"Song Info on the Main tab.")
                            log(f"  [meta] {_rej_msg}")
                            root.after(0, lambda m=_rej_msg: _safe_status(m))
                            root.after(0, lambda m="⚠ " + _rej_msg: _sv_set_status(m))
                            _meta = {}
                    if _meta:
                        if _meta.get("title"):
                            root.after(0, lambda v=_meta["title"]:  vars_["title"].set(v))
                        if _meta.get("artist"):
                            root.after(0, lambda v=_meta["artist"]: vars_["artist"].set(v))
                        if _meta.get("album"):
                            root.after(0, lambda v=_meta["album"]:  vars_["album"].set(v))
                        if _meta.get("year"):
                            root.after(0, lambda v=_meta["year"]:   vars_["year"].set(v))
                        _cur_art = vars_["art"].get()
                        _have_art = bool(_cur_art) and os.path.isfile(_cur_art)
                        _art_base = os.path.basename(_cur_art).lower() if _have_art else ""
                        # replace a missing / YouTube-thumbnail cover; replace an
                        # earlier auto cover only with a confident title+artist match
                        if _meta.get("art_url") and (
                                not _have_art or _art_base == "cover_yt.jpg"
                                or (_art_base == "cover.jpg" and _meta.get("match_score", 0) >= 2)):
                            try:
                                _ap = os.path.join(dest_dir, "cover.jpg")
                                import urllib.request as _ur2
                                with _ur2.urlopen(_ur2.Request(
                                        _meta["art_url"],
                                        headers={"User-Agent": "Mozilla/5.0"}),
                                        timeout=10) as _ir, open(_ap, "wb") as _of:
                                    shutil.copyfileobj(_ir, _of)
                                root.after(0, lambda p=_ap: vars_["art"].set(p))
                            except Exception:
                                pass
                        log(f"  [meta] {_meta.get('source', 'iTunes')}: '{_meta.get('artist')}' — "
                            f"'{_meta.get('title')}' [{_meta.get('album')} "
                            f"{_meta.get('year')}]")
                    else:
                        log("  [meta] Spotify / iTunes: no confident match — keeping current fields.")
                except Exception as _me:
                    log(f"  [meta] iTunes lookup failed: {_me}")

                # Fetch synced lyrics from lrclib.net — but not if good lyrics are
                # already sitting in vars_["lyrics"] (e.g. the .lrc pdf2gp built
                # straight from the tab's own lyric line, or anything the user
                # loaded manually). Re-fetching would silently overwrite those
                # with a generic online match instead of using what's already there.
                _existing_lyrics_ok = bool(vars_["lyrics"].get()) and os.path.exists(vars_["lyrics"].get())
                if _existing_lyrics_ok:
                    log(f"  [fetch] Lyrics already present ({os.path.basename(vars_['lyrics'].get())}) — skipping lyrics auto-fetch.")
                    synced_lrc = None
                    _saved_txt_path = None
                try:
                    if _existing_lyrics_ok:
                        raise _SkipBlock
                    # Prefer iTunes metadata, then the UI/GP fields, then the
                    # YouTube cache — so the lyrics search uses the cleanest data.
                    _yt_cache = _yt_meta_cache[0]
                    _ui_artist = vars_["artist"].get().strip()
                    _ui_title  = vars_["title"].get().strip()
                    _yt_artist = _yt_cache.get("artist", "")
                    _yt_title  = _yt_cache.get("title",  "")
                    o_artist = (_meta.get("artist") or _ui_artist or _yt_artist).strip()
                    o_title  = (_meta.get("title")  or _ui_title  or _yt_title ).strip()
                    root.after(0, lambda: _safe_status("Fetching lyrics…"))
                    log(f"  [fetch] Looking up lyrics: artist='{o_artist}' title='{o_title}'")
                    _LRCLIB_HDR = {"User-Agent": "gp2rs-studio/2.0"}
                    synced_lrc = None
                    _saved_txt_path = None   # track plain-text save so Whisper trigger is reliable

                    import difflib as _dl
                    def _fuzzy(a, b):
                        """0-1 similarity ignoring case/punctuation."""
                        def _n(s): return re.sub(r"[^a-z0-9 ]", "", s.lower())
                        return _dl.SequenceMatcher(None, _n(a), _n(b)).ratio()

                    # Version qualifiers that indicate a different recording
                    _VERSION_TAGS = re.compile(
                        r'(redux|remix|remixed|live|acoustic|demo|instrumental|'
                        r'cover|karaoke|remaster|remastered|radio.?edit|edit|'
                        r'extended|stripped|version|ver\.?)', re.IGNORECASE)

                    def _has_version_tag(s):
                        return bool(_VERSION_TAGS.search(s))

                    # the recording's real length: lyrics timed to another
                    # version (a "Redux" 11 s longer...) are off everywhere
                    _lyr_target_dur = 0.0
                    try:
                        _lyr_target_dur = float(_SPOTIFY_PICK.get("duration") or 0) or \
                            float(get_wav_duration(raw_audio) or 0)
                    except Exception:
                        pass
                    _lrclib_plain = [None]
                    _other_version = [None]   # synced lyrics of another version: its words are still right

                    def _keep_other(item):
                        t_ = re.sub(r"^\[[^\]]*\]\s*", "", item.get("syncedLyrics") or "", flags=re.M).strip()
                        if t_ and len(t_.split()) > len((_other_version[0] or "").split()):
                            _other_version[0] = t_

                    def _dur_ok(item):
                        try:
                            d_ = float(item.get("duration") or 0)
                        except Exception:
                            d_ = 0.0
                        return not (_lyr_target_dur and d_ and abs(d_ - _lyr_target_dur) > 4.0)

                    def _lrc_best_match(results, artist, title):
                        """Pick the best synced-lyrics result.
                        Name similarity is the primary key; penalize results with
                        version qualifiers (Redux, Remix, Live, etc.) not present
                        in the search title; prefer more lines on ties."""
                        search_has_tag = _has_version_tag(title)
                        best_score, best_item = 0.0, None
                        for item in results:
                            if not item.get("syncedLyrics"):
                                continue
                            track_name = item.get("trackName", "")
                            title_sc = _fuzzy(track_name, title)
                            # A near-perfect artist match (e.g. "Tigercub" == "Tigercub")
                            # can by itself push the summed score comfortably past the
                            # acceptance threshold below even when the TITLE is a
                            # completely different song by that artist ("Beauty" vs
                            # "Perfume of Decay" scored ~1.27, well past 0.3). Require
                            # the title to independently look like a real match — an
                            # exact artist can't buy its way past a wrong song.
                            if title_sc < 0.45:
                                continue
                            sc = _fuzzy(item.get("artistName",""), artist) + title_sc
                            # Penalise results that add a version qualifier the search
                            # title doesn't have — they're a different recording.
                            if (not search_has_tag and _has_version_tag(track_name)) or not _dur_ok(item):
                                # another version (Redux, Live...) / another length:
                                # its timing is wrong here, its words may not be
                                if title_sc >= 0.6:
                                    _keep_other(item)
                                continue
                            cur_lines  = len((best_item or {}).get("syncedLyrics","").splitlines()) if best_item else 0
                            this_lines = len(item["syncedLyrics"].splitlines())
                            if sc > best_score + 0.1:
                                best_score, best_item = sc, item
                            elif sc >= best_score - 0.1 and this_lines > cur_lines:
                                best_score, best_item = sc, item
                        return best_item, best_score

                    # 0) The exact recording Spotify picked: LRCLIB matches the
                    #    title, artist, album and length (within ~2 s), so these
                    #    lyrics are timed to that very version
                    _sp_lrc = False
                    try:
                        _spk = dict(_SPOTIFY_PICK)
                        if _spk.get("duration") and _spk.get("title"):
                            _q = {"track_name": _spk["title"], "artist_name": _spk.get("artist", ""),
                                  "album_name": _spk.get("album", ""), "duration": int(round(_spk["duration"]))}
                            req = urllib.request.Request("https://lrclib.net/api/get?" + urllib.parse.urlencode(_q),
                                                         headers=_LRCLIB_HDR)
                            with urllib.request.urlopen(req, timeout=10) as r:
                                d = json.loads(r.read().decode("utf-8"))
                            if d.get("syncedLyrics"):
                                synced_lrc = d["syncedLyrics"]
                                _sp_lrc = True
                                log(f"  [fetch] Lyrics for the exact Spotify recording "
                                    f"({len(synced_lrc.splitlines())} lines, {_q['duration']} s)")
                    except Exception as _e0:
                        log(f"  [fetch] no lyrics for the exact Spotify recording ({_e0}) - searching")

                    # 1) Try exact-match endpoint first
                    if not _sp_lrc:
                      try:
                          lrc_url = (
                              f"https://lrclib.net/api/get"
                              f"?artist_name={urllib.parse.quote(o_artist)}"
                              f"&track_name={urllib.parse.quote(o_title)}"
                          )
                          req = urllib.request.Request(lrc_url, headers=_LRCLIB_HDR)
                          with urllib.request.urlopen(req, timeout=10) as r:
                              d = json.loads(r.read().decode("utf-8"))
                          if d.get("plainLyrics") and _dur_ok(d):
                              _lrclib_plain[0] = d["plainLyrics"]
                          if d.get("syncedLyrics") and not _dur_ok(d):
                              log(f"  [fetch] Exact match is timed to a {d.get('duration')} s version "
                                  f"(this recording: {_lyr_target_dur:.0f} s) - not using its timing")
                          elif d.get("syncedLyrics"):
                              synced_lrc = d["syncedLyrics"]
                              _exact_lines = len(synced_lrc.splitlines())
                              log(f"  [fetch] Lyrics found via exact-match ({_exact_lines} lines)")
                          else:
                              log("  [fetch] Exact match found but no synced lyrics — trying search…")
                      except Exception as _e1:
                          log(f"  [fetch] Exact-match failed ({_e1}) — trying search…")

                    # 2) Search lrclib — always run to find the most complete version.
                    # Also try title-only when artist may be wrong (bad yt-dlp metadata).
                    _exact_lines = len(synced_lrc.splitlines()) if synced_lrc else 0
                    def _lrc_search(q):
                        url = f"https://lrclib.net/api/search?q={urllib.parse.quote(q)}"
                        req = urllib.request.Request(url, headers=_LRCLIB_HDR)
                        with urllib.request.urlopen(req, timeout=10) as r:
                            return json.loads(r.read().decode("utf-8"))

                    try:
                        # Try artist+title first
                        results = _lrc_search(f"{o_artist} {o_title}")
                        log(f"  [fetch] Search (artist+title) returned {len(results)} result(s)")
                        # If 0 results, retry with title only (artist metadata may be wrong)
                        if not results:
                            results = _lrc_search(o_title)
                            log(f"  [fetch] Search (title-only) returned {len(results)} result(s)")
                        best_item, best_score = _lrc_best_match(results, o_artist, o_title)
                        if not _lrclib_plain[0]:
                            for _it in results:
                                if (_it.get("plainLyrics") and _dur_ok(_it) and not _has_version_tag(_it.get("trackName", ""))
                                        and _fuzzy(_it.get("trackName", ""), o_title) >= 0.6):
                                    _lrclib_plain[0] = _it["plainLyrics"]
                                    break
                        if best_item and best_score >= 0.3:  # lower threshold for title-only fallback
                            _search_lines = len(best_item["syncedLyrics"].splitlines())
                            if _search_lines > _exact_lines and not _sp_lrc:
                                synced_lrc = best_item["syncedLyrics"]
                                log(f"  [fetch] Using search result ({_search_lines} lines, score={best_score:.2f}): "
                                    f"'{best_item.get('artistName','')} – {best_item.get('trackName','')}'")
                            else:
                                log(f"  [fetch] Keeping exact-match ({_exact_lines} lines ≥ search {_search_lines})")
                        else:
                            log("  [fetch] No usable match in lrclib search")
                    except Exception as _e2:
                        log(f"  [fetch] lrclib search failed: {_e2}")

                    # 3) No synced lyrics for this recording: LRCLIB's plain
                    #    lyrics, timed by RS Studio's own alignment
                    _pw = len((_lrclib_plain[0] or "").split())
                    _ow = len((_other_version[0] or "").split())
                    if not synced_lrc and _ow and _ow > max(20, _pw / 0.6):
                        # the plain lyrics for this length look incomplete; the
                        # other version's words are fuller - timed by us anyway
                        _lrclib_plain[0] = _other_version[0]
                        log("  [fetch] Using the words of the other version's lyrics (its timing doesn't fit this recording)")
                    if not synced_lrc and _lrclib_plain[0]:
                        try:
                            txt_dest = os.path.join(dest_dir, f"{song_key}.txt")
                            with open(txt_dest, "w", encoding="utf-8") as f:
                                f.write(_lrclib_plain[0].strip() + "\n")
                            _saved_txt_path = txt_dest   # remember for the alignment
                            root.after(0, lambda p_=txt_dest: vars_["lyrics"].set(p_))
                            log("  [fetch] No synced lyrics for this recording - using LRCLIB's plain lyrics; "
                                "RS Studio times them to the audio itself")
                        except Exception as _ep:
                            log(f"  [fetch] saving plain lyrics failed: {_ep}")
                            _lrclib_plain[0] = None

                    # 4) Fallback: Genius.com (plain text, no timestamps)
                    if not synced_lrc and not _lrclib_plain[0]:
                        try:
                            log("  [fetch] Trying Genius.com for plain lyrics…")
                            _GEN_HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
                            genius_q = urllib.parse.quote(f"{o_artist} {o_title}")
                            search_url = f"https://genius.com/api/search/multi?q={genius_q}&per_page=5"
                            req_g = urllib.request.Request(search_url, headers=_GEN_HDR)
                            with urllib.request.urlopen(req_g, timeout=10) as rg:
                                gdata = json.loads(rg.read().decode("utf-8"))
                            song_url = None
                            best_g_score = 0.0
                            for section in gdata.get("response", {}).get("sections", []):
                                if section.get("type") == "song":
                                    for hit in section.get("hits", []):
                                        r = hit.get("result", {})
                                        sc = (_fuzzy(r.get("primary_artist",{}).get("name",""), o_artist) +
                                              _fuzzy(r.get("title",""), o_title))
                                        if sc > best_g_score:
                                            best_g_score = sc
                                            song_url = r.get("url")
                            if song_url and best_g_score < 0.5:
                                log(f"  [fetch] Genius best match score too low ({best_g_score:.2f}), skipping")
                                song_url = None
                            if song_url:
                                log(f"  [fetch] Genius match: {song_url}")
                                req_p = urllib.request.Request(song_url, headers=_GEN_HDR)
                                with urllib.request.urlopen(req_p, timeout=15) as rp:
                                    html = rp.read().decode("utf-8", errors="replace")
                                import re as _re
                                import html as _html
                                # Extract full lyric containers by tracking div depth
                                # (simple regex stops at first nested </div>)
                                def _extract_containers(h):
                                    parts = []
                                    for m in _re.finditer(r'data-lyrics-container="true"[^>]*>', h):
                                        start = m.end(); depth = 1; i = start
                                        while i < len(h) and depth > 0:
                                            o = h.find('<div', i)
                                            c = h.find('</div>', i)
                                            if c < 0: break
                                            if 0 <= o < c:
                                                depth += 1; i = o + 4
                                            else:
                                                depth -= 1
                                                if depth == 0: parts.append(h[start:c]); break
                                                i = c + 6
                                    return parts
                                # Genius embeds non-lyric widgets (concert ticket ads,
                                # "you might also like" song suggestions, etc.) INSIDE the
                                # lyrics container itself. Genius marks every one of these
                                # with data-exclude-from-selection="true" so its own "copy
                                # lyrics" button skips them — we use that same marker to
                                # strip them out here before flattening to plain text.
                                def _strip_excluded(h):
                                    out = []
                                    i = 0
                                    while True:
                                        m = _re.search(
                                            r'<[a-zA-Z]+[^>]*\bdata-exclude-from-selection="true"[^>]*>',
                                            h[i:])
                                        if not m:
                                            out.append(h[i:]); break
                                        start = i + m.start()
                                        out.append(h[i:start])
                                        j = i + m.end(); depth = 1
                                        while j < len(h) and depth > 0:
                                            o = h.find('<div', j)
                                            c = h.find('</div>', j)
                                            if c < 0: j = len(h); break
                                            if 0 <= o < c:
                                                depth += 1; j = o + 4
                                            else:
                                                depth -= 1; j = c + 6
                                        i = j
                                    return ''.join(out)
                                # Belt-and-suspenders: known ad/widget phrasing, in case
                                # Genius ever ships one without the exclude marker.
                                _AD_LINE_RE = _re.compile(
                                    r'^(see .+ live|get tickets? as low as|you might also like)\b',
                                    _re.IGNORECASE)
                                blocks = _extract_containers(html)
                                if blocks:
                                    lines = []
                                    for block in blocks:
                                        block = _strip_excluded(block)
                                        t = _re.sub(r'<br\s*/?>', '\n', block)
                                        t = _re.sub(r'<[^>]+>', '', t)
                                        t = _html.unescape(t)
                                        for ln in t.splitlines():
                                            ln = ln.strip()
                                            if not ln or _re.match(r'^\[.{1,40}\]$', ln):
                                                continue
                                            if _re.match(r'^\d+\s+Contributor', ln):
                                                continue
                                            if _AD_LINE_RE.match(ln):
                                                continue
                                            lines.append(ln)
                                    plain = '\n'.join(lines)
                                    if plain.strip():
                                        txt_dest = os.path.join(dest_dir, f"{song_key}.txt")
                                        with open(txt_dest, "w", encoding="utf-8") as f:
                                            f.write(plain)
                                        _saved_txt_path = txt_dest   # remember for Whisper trigger
                                        root.after(0, lambda p=txt_dest: vars_["lyrics"].set(p))
                                        log(f"  [fetch] Genius plain lyrics saved: {txt_dest}")
                                    else:
                                        log("  [fetch] Genius page parsed but no lyrics text found")
                                else:
                                    log("  [fetch] Genius page structure not recognized")
                            else:
                                log("  [fetch] Genius: no song match found")
                        except Exception as _eg:
                            log(f"  [fetch] Genius fallback failed: {_eg}")

                    if synced_lrc:
                        # lrclib is crowd-sourced - some submissions were pasted
                        # straight off a lyrics site without stripping that
                        # site's own ad widgets ("See X Live" ticket ads, "you
                        # might also like" related-song teasers, "more by
                        # <artist>" carousels). Strip any LRC line matching
                        # those known patterns so they don't show up
                        # timestamped as if real lyrics.
                        _ad_re = re.compile(r'^(see .+ live|get tickets? as low as)\b', re.IGNORECASE)
                        def _norm_txt(s):
                            return re.sub(r"[^a-z0-9' ]", '', (s or '').lower()).strip()
                        _pairs = []
                        for _lrc_ln in synced_lrc.splitlines():
                            _m = re.match(r'^(\[\d+:\d+(?:\.\d+)?\])(.*)$', _lrc_ln)
                            _txt = _m.group(2).strip() if _m else _lrc_ln.strip()
                            _pairs.append((_lrc_ln, _txt))
                        _kept, _skip_next_lrc = [], False
                        for _lrc_ln, _txt in _pairs:
                            if _skip_next_lrc:
                                _skip_next_lrc = False
                                continue
                            if re.match(r'^you might also like$', _txt, re.IGNORECASE):
                                _skip_next_lrc = True
                                continue
                            if _ad_re.match(_txt):
                                continue
                            _kept.append((_lrc_ln, _txt))
                        # "More by <artist>" carousels don't always have a
                        # recognizable header - but always show the literal
                        # artist name as its own line, repeated, with other
                        # song titles interleaved. Real lyrics never do that.
                        if o_artist:
                            _artist_norm = _norm_txt(o_artist)
                            _aidx = [i for i, (_, t) in enumerate(_kept) if _norm_txt(t) == _artist_norm]
                            if len(_aidx) >= 2:
                                _drop, _run = set(), [_aidx[0]]
                                for idx in _aidx[1:]:
                                    if idx - _run[-1] <= 6:
                                        _run.append(idx)
                                    else:
                                        if len(_run) >= 2:
                                            _drop.update(range(_run[0], _run[-1] + 1))
                                        _run = [idx]
                                if len(_run) >= 2:
                                    _drop.update(range(_run[0], _run[-1] + 1))
                                _kept = [p for i, p in enumerate(_kept) if i not in _drop]
                        synced_lrc = '\n'.join(ln for ln, _ in _kept)
                        lrc_dest = os.path.join(dest_dir, f"{song_key}.lrc")
                        with open(lrc_dest, "w", encoding="utf-8") as f:
                            f.write(synced_lrc)
                        root.after(0, lambda p=lrc_dest: vars_["lyrics"].set(p))
                        log(f"  [fetch] Synced lyrics saved: {lrc_dest}")
                    else:
                        log("  [fetch] No synced lyrics found — will auto-timestamp with Whisper if plain lyrics were saved")
                except _SkipBlock:
                    pass
                except Exception as le:
                    log(f"  [fetch] Lyrics fetch failed: {le}")

                root.after(0, _update_player_ui)
                root.after(0, lambda: log("  [fetch] Auto-fetch complete."))

                # If we only got plain text lyrics, auto-run Whisper to timestamp them.
                # Determine the best txt path: prefer what Genius saved, fall back to
                # whatever is already in vars_["lyrics"] if it's a .txt.
                _existing_lyr = vars_["lyrics"].get()
                _txt_for_whisper = None
                if _saved_txt_path and os.path.isfile(_saved_txt_path):
                    _txt_for_whisper = _saved_txt_path
                elif not synced_lrc and _existing_lyr and _existing_lyr.endswith(".txt") and os.path.isfile(_existing_lyr):
                    _txt_for_whisper = _existing_lyr

                if _txt_for_whisper:
                    log("  [fetch] Plain lyrics saved - they'll be timed to the vocals automatically")
                    _twp = _txt_for_whisper
                    root.after(0, lambda: _safe_status("✓ Done! Timing the lyrics in the background…"))
                    root.after(1200, _close_overlay)
                    root.after(0, lambda: vars_["lyrics"].set(_twp))
                else:
                    root.after(0, lambda: _safe_status("✓ Done!"))
                    root.after(800, _close_overlay)
            except Exception as e:
                root.after(0, lambda e=e: _safe_status(f"✗ {e}"))
                root.after(0, lambda e=e: log(f"  [fetch] Error: {e}"))
                root.after(3000, _close_overlay)

        def _dl_guarded():
            try:
                _dl_worker()
            finally:
                _lyr_auto["media_busy"] = False
                root.after(0, _auto_lyrics_tick)
        _lyr_auto["media_busy"] = True
        threading.Thread(target=_dl_guarded, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════
    # SPOTIFY BOTTOM PLAYER BAR
    # ══════════════════════════════════════════════════════════════════════
    player_bar = styled(tk.Frame(root, height=114), bg="card2")
    player_bar.grid(row=1, column=0, columnspan=2, sticky="ew")
    player_bar.grid_remove()  # hidden until startup overlay dismissed
    player_bar.grid_propagate(False)

    # ── Timeline scrubber ──────────────────────────────────────────────────
    tl_canvas = tk.Canvas(player_bar, height=22, bg=COL["card2"],
                          highlightthickness=0, cursor="hand2")
    tl_canvas.place(x=0, y=0, relwidth=1.0, height=22)
    # thin divider line below scrubber
    tl_div = tk.Frame(player_bar, height=1, bg=COL["border"])
    tl_div.place(x=0, y=22, relwidth=1.0, height=1)

    _tl = {"dur": 0.0, "t0": None, "offset": 0.0, "kind": None, "after_id": None}

    def _tl_get_duration(path):
        ffmpeg = _find_exe("ffmpeg")
        if not ffmpeg: return 0.0
        try:
            r = subprocess.run([ffmpeg, "-i", path], capture_output=True, text=True, errors="replace",
                               timeout=10, creationflags=CREATE_NO_WINDOW)
            m = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", r.stderr)
            if m:
                h, mi, s = m.groups()
                return int(h)*3600 + int(mi)*60 + float(s)
        except Exception: pass
        return 0.0

    def _tl_fmt(secs):
        secs = max(0, int(secs))
        return f"{secs//60}:{secs%60:02d}"

    def _tl_draw():
        w = tl_canvas.winfo_width() or 1
        tl_canvas.delete("all")
        PAD = 52  # pixel room for time labels on each side
        dur = _tl["dur"]
        elapsed = 0.0
        if dur > 0:
            if _tl["t0"] is not None:
                elapsed = min(time.time() - _tl["t0"] + _tl["offset"], dur)
            else:
                elapsed = min(_tl["offset"], dur)  # show saved position when paused
        # Track background (lighter than card2 so it's visible)
        tl_canvas.create_rectangle(PAD, 8, w - PAD, 14,
                                   fill=COL["border_hi"], outline="", tags="track")
        if dur > 0:
            frac = elapsed / dur
            fill_x = PAD + frac * (w - PAD * 2)
            # Progress fill
            tl_canvas.create_rectangle(PAD, 8, fill_x, 14,
                                       fill=COL["accent"], outline="", tags="fill")
            # Playhead circle
            tl_canvas.create_oval(fill_x - 6, 5, fill_x + 6, 17,
                                  fill=COL["accent_hi"], outline="", tags="head")
        # Time labels
        tl_canvas.create_text(PAD - 4, 11, text=_tl_fmt(elapsed), anchor="e",
                              fill=COL["muted"], font=("Segoe UI", 8))
        tl_canvas.create_text(w - PAD + 4, 11, text=_tl_fmt(dur), anchor="w",
                              fill=COL["dim"], font=("Segoe UI", 8))

    def _tl_tick():
        if _tl["t0"] is not None:
            _tl_draw()
            _tl["after_id"] = root.after(250, _tl_tick)

    def _tl_seek(event):
        dur = _tl["dur"]
        if not dur: return
        w = tl_canvas.winfo_width()
        PAD = 52
        track_px = max(1, w - PAD * 2)
        frac = max(0.0, min(1.0, (event.x - PAD) / track_px))
        seek_to = frac * dur
        _tl["gen"] = _tl.get("gen", 0) + 1
        gen = _tl["gen"]
        _tl["offset"] = seek_to

        # Determine what audio file to use — fall back to audio var if kind not set
        kind = _tl.get("kind") or "audio"
        path = vars_.get(kind, tk.StringVar()).get() if kind else ""
        was_playing = bool(_media_procs.get("audio"))

        # Kill any running playback
        for key, proc in list(_media_procs.items()):
            if proc:
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   creationflags=CREATE_NO_WINDOW)
                except Exception: pass
                _media_procs[key] = None

        if was_playing and path and os.path.exists(path):
            # Was playing — restart at new position immediately
            _tl["t0"] = time.time()
            ffplay_ = _find_exe("ffplay")
            if ffplay_:
                def _rerun(fp=ffplay_, p=path, st=seek_to, g=gen):
                    cmd = [fp, "-nodisp", "-autoexit", "-ss", str(st),
                           "-volume", str(_player_vol[0]), p]
                    proc = subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW)
                    _media_procs["audio"] = proc
                    proc.wait()
                    _media_procs["audio"] = None
                    if _tl.get("gen") == g:
                        _tl["t0"] = None
                        root.after(0, _tl_draw)
                        root.after(0, lambda: btn_play_pause.configure(text="▶"))
                threading.Thread(target=_rerun, daemon=True).start()
                root.after(0, lambda: btn_play_pause.configure(text="⏸"))
        else:
            # Paused or stopped — just update the visual position, don't auto-play
            _tl["t0"] = None
        _tl_draw()

    tl_canvas.bind("<Button-1>", _tl_seek)
    # Draw empty bar once canvas is realized
    tl_canvas.bind("<Configure>", lambda e: _tl_draw())

    # NOT registered with styled() — we manage its look manually so refresh_theme
    # never overwrites the image we set in _update_player_ui
    art_lbl = tk.Label(player_bar, text="🎵", font=("Segoe UI", 24),
                       bg=COL["card2"], fg=COL["muted"])
    art_lbl.place(x=16, y=36, width=62, height=62)

    np_title = styled(tk.Label(player_bar, text="No Song Loaded", font=("Segoe UI Semibold", 11)), bg="card2", fg="fg")
    np_title.place(x=92, y=46)
    np_artist = styled(tk.Label(player_bar, text="Load a GP file to begin.", font=("Segoe UI", 9)), bg="card2", fg="muted")
    np_artist.place(x=92, y=68)

    center_frame = styled(tk.Frame(player_bar), bg="card2")
    center_frame.place(relx=0.5, y=67, anchor="center")

    # Shared media process tracker — keyed by "audio" or "video"
    _media_procs    = {"audio": None, "video": None}
    _player_vol     = [80]   # 0-100, used by all ffplay launches
    _ffplay_dl_lock = threading.Lock()  # prevents simultaneous ffplay download threads

    def _stop_audio_proc():
        """Kill just the audio ffplay process without resetting UI."""
        proc = _media_procs.get("audio")
        if proc:
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   creationflags=CREATE_NO_WINDOW)
                else:
                    proc.kill()
            except Exception: pass
            _media_procs["audio"] = None

    def _stop_all_media():
        """Kill every active ffplay process and reset UI."""
        _stop_audio_proc()
        proc = _media_procs.get("video")
        if proc:
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   creationflags=CREATE_NO_WINDOW)
                else:
                    proc.kill()
            except Exception: pass
            _media_procs["video"] = None
        _tl["t0"] = None
        _tl["offset"] = 0.0
        root.after(0, _tl_draw)
        root.after(0, lambda: btn_play_pause.configure(text="▶"))

    def _play_media(kind="audio"):
        """Play/pause toggle. kind='audio' plays the full track."""
        path = vars_[kind].get()
        if not path or not os.path.exists(path):
            return messagebox.showwarning("No Audio",
                "No audio file loaded. Load a .gp file and auto-fetch audio first.")
        ffplay = _find_exe("ffplay")
        if not ffplay:
            # ffplay missing — download silently; lock prevents parallel downloads
            def _silent_install():
                if not _ffplay_dl_lock.acquire(blocking=False):
                    root.after(0, lambda: log("  [ffplay] Download already in progress — press ▶ again when done"))
                    return
                try:
                    here = os.path.dirname(os.path.abspath(__file__))
                    zip_path = os.path.join(here, "_ffmpeg_tmp.zip")
                    root.after(0, lambda: log("  [ffplay] Downloading ffplay… (one-time, ~75 MB)"))
                    urllib.request.urlretrieve(
                        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
                        "ffmpeg-master-latest-win64-gpl.zip", zip_path)
                    root.after(0, lambda: log("  [ffplay] Extracting ffplay…"))
                    with zipfile.ZipFile(zip_path, 'r') as z:
                        for info in z.infolist():
                            if info.filename.endswith("ffmpeg.exe"):
                                with z.open(info) as zf, \
                                     open(os.path.join(here, "ffmpeg.exe"), 'wb') as f:
                                    shutil.copyfileobj(zf, f)
                            elif info.filename.endswith("ffplay.exe"):
                                with z.open(info) as zf, \
                                     open(os.path.join(here, "ffplay.exe"), 'wb') as f:
                                    shutil.copyfileobj(zf, f)
                    try: os.remove(zip_path)
                    except Exception: pass
                    root.after(0, lambda: log("  [ffplay] ✓ Installed — press ▶ to play"))
                except Exception as ex:
                    root.after(0, lambda ex=ex: log(f"  [ffplay] Download failed: {ex}"))
                finally:
                    _ffplay_dl_lock.release()
            threading.Thread(target=_silent_install, daemon=True).start()
            return

        # ── PAUSE: audio is running → freeze position, kill proc ──────────
        if _media_procs["audio"] and _tl.get("t0") is not None:
            elapsed = min(time.time() - _tl["t0"] + _tl["offset"], _tl["dur"] or 1e9)
            _tl["offset"] = elapsed
            _tl["t0"] = None
            _stop_audio_proc()
            root.after(0, lambda: btn_play_pause.configure(text="▶"))
            root.after(0, _tl_draw)
            return

        # ── PLAY / RESUME ─────────────────────────────────────────────────
        start_at = _tl["offset"] if (_tl.get("t0") is None and _tl["offset"] > 0
                                      and _tl.get("kind") == kind) else 0.0
        _stop_all_media()
        # Show loading state immediately so user knows the click registered
        root.after(0, lambda: btn_play_pause.configure(text="⌛"))
        _tl["kind"]   = kind
        _tl["offset"] = start_at
        _tl["t0"]     = time.time()
        # Bump generation so seek/volume threads don't clobber each other
        _tl["gen"] = _tl.get("gen", 0) + 1
        _run_gen = _tl["gen"]

        def _load_dur(p=path):
            d = _tl_get_duration(p)
            _tl["dur"] = d
            root.after(0, _tl_draw)
        threading.Thread(target=_load_dur, daemon=True).start()
        root.after(0, _tl_tick)

        def _run(st=start_at, p=path, g=_run_gen):
            try:
                cmd = [ffplay, "-nodisp", "-autoexit",
                       "-ss", str(st), "-volume", str(_player_vol[0]), p]
                proc = subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW)
                _media_procs["audio"] = proc
                # Process launched — audio is starting, switch to pause icon
                root.after(0, lambda: btn_play_pause.configure(text="⏸"))
                proc.wait()
            except Exception as e:
                root.after(0, lambda e=e: log(f"Playback failed: {e}"))
            finally:
                _media_procs["audio"] = None
                # Only reset UI if no newer seek/volume-restart has taken over
                if _tl.get("gen") == g:
                    _tl["t0"] = None
                    _tl["offset"] = 0.0
                    root.after(0, _tl_draw)
                    root.after(0, lambda: btn_play_pause.configure(text="▶"))
        threading.Thread(target=_run, daemon=True).start()

    # ── Player controls ───────────────────────────────────────────────────
    # highlightthickness=0 removes the focus rectangle that causes the square
    _pbkw = dict(font=("Segoe UI", 13), cursor="hand2",
                 padx=16, pady=5, bd=0, relief="flat",
                 highlightthickness=0, highlightbackground=COL["card2"],
                 highlightcolor=COL["card2"])

    btn_play_pause = GlassButton(center_frame, text="▶",
                               command=lambda: _play_media("audio"), **_pbkw)
    styled(btn_play_pause, bg="surface", fg="fg", activebackground="border_hi")
    btn_play_pause.pack(side="left", padx=4)
    # Prevent Tk from drawing focus rectangle when button receives keyboard focus
    btn_play_pause.bind("<FocusIn>",  lambda e: btn_play_pause.configure(highlightthickness=0))
    btn_play_pause.bind("<FocusOut>", lambda e: btn_play_pause.configure(highlightthickness=0))

    btn_stop_all = GlassButton(center_frame, text="■",
                             command=_stop_all_media, **_pbkw)
    styled(btn_stop_all, bg="surface", fg="fg", activebackground="border_hi")
    btn_stop_all.pack(side="left", padx=4)
    btn_stop_all.bind("<FocusIn>",  lambda e: btn_stop_all.configure(highlightthickness=0))
    btn_stop_all.bind("<FocusOut>", lambda e: btn_stop_all.configure(highlightthickness=0))

    # ── Volume slider — click anywhere to jump, release restarts if playing ─
    def _vol_restart_if_playing():
        """Restart ffplay at current position so new volume takes effect."""
        dur = _tl.get("dur", 0)
        if not dur:
            return
        kind = _tl.get("kind") or "audio"
        path = vars_.get(kind, tk.StringVar()).get() if kind else ""
        if not path or not os.path.exists(path):
            return
        # Only restart if audio is actively playing
        if not _media_procs.get("audio"):
            return
        t0 = _tl.get("t0")
        elapsed = (min(time.time() - t0 + _tl["offset"], dur)
                   if t0 is not None else _tl["offset"])
        if elapsed <= 0:
            return
        _tl["offset"] = elapsed
        _tl["gen"] = _tl.get("gen", 0) + 1
        gen = _tl["gen"]
        _tl["t0"] = time.time()
        ffplay_ = _find_exe("ffplay")
        if not ffplay_:
            return
        _stop_audio_proc()
        def _vrestart(fp=ffplay_, p=path, st=elapsed, g=gen):
            cmd = [fp, "-nodisp", "-autoexit", "-ss", str(st),
                   "-volume", str(_player_vol[0]), p]
            proc = subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW)
            _media_procs["audio"] = proc
            proc.wait()
            _media_procs["audio"] = None
            if _tl.get("gen") == g:
                _tl["t0"] = None
                _tl["offset"] = 0.0
                root.after(0, _tl_draw)
                root.after(0, lambda: btn_play_pause.configure(text="▶"))
        threading.Thread(target=_vrestart, daemon=True).start()
        root.after(0, lambda: btn_play_pause.configure(text="⏸"))

    vol_frame = styled(tk.Frame(player_bar), bg="card2")
    vol_frame.place(relx=0.86, y=67, anchor="center")
    tk.Label(vol_frame, text="🔊", font=("Segoe UI", 10),
             bg=COL["card2"], fg=COL["muted"]).pack(side="left")
    vol_slider = tk.Scale(vol_frame, from_=0, to=100, orient="horizontal",
                          length=120, showvalue=False, resolution=1,
                          highlightthickness=0, bd=0, cursor="hand2",
                          sliderrelief="flat", width=6, sliderlength=14,
                          command=lambda v: _player_vol.__setitem__(0, int(float(v))))
    styled(vol_slider, bg="accent", troughcolor="panel3", activebackground="accent_hi")
    vol_slider.set(80)
    vol_slider.pack(side="left", padx=(4, 0))

    # Click or drag anywhere on trough → jump/drag to that value immediately

    # Click or drag anywhere on trough → jump/drag to that value immediately
    def _vol_jump(e):
        pad = 8
        w = vol_slider.winfo_width() - pad * 2
        frac = max(0.0, min(1.0, (e.x - pad) / max(1, w)))
        vol_slider.set(int(frac * 100))
        # do NOT return "break" — lets Tk establish the mouse grab for dragging

    _vol_debounce_id = [None]

    def _vol_debounced_restart(e=None):
        if _vol_debounce_id[0]:
            try: root.after_cancel(_vol_debounce_id[0])
            except Exception: pass
        _vol_debounce_id[0] = root.after(280, _vol_restart_if_playing)

    vol_slider.bind("<Button-1>", _vol_jump)
    vol_slider.bind("<B1-Motion>", lambda e: (_vol_jump(e), _vol_debounced_restart(e)))
    vol_slider.bind("<ButtonRelease-1>", lambda e: _vol_debounced_restart(e))

    # status_lbl removed — no longer shown in player bar

    # ══ PLAYER UI UPDATE ════════════════════════════════════════════════════════════════════════════
    def _update_player_ui():
        """Refresh the bottom player bar based on the current audio file and metadata."""
        path = vars_["audio"].get().strip()
        if path and os.path.exists(path):
            dur = _tl_get_duration(path)
            _tl["dur"] = dur
            _tl["kind"] = "audio"
        else:
            _tl["dur"] = 0.0
            _tl["kind"] = None
        _tl["t0"] = None
        _tl["offset"] = 0.0
        _tl_draw()
        # Sync bottom bar text with current metadata
        t   = vars_["title"].get().strip()  or "No Song Loaded"
        a   = vars_["artist"].get().strip()
        alb = vars_["album"].get().strip()
        sub = " — ".join(filter(None, [a, alb])) or "Load a GP file to begin."
        np_title.configure(text=t)
        np_artist.configure(text=sub)
        # Load album art thumbnail
        art_path = vars_["art"].get().strip()
        if art_path and os.path.exists(art_path) and HAS_PIL:
            try:
                img = Image.open(art_path).convert("RGB")
                img = img.resize((62, 62), Image.Resampling.LANCZOS)
                photo = ImageTk.PhotoImage(img)
                art_lbl.configure(image=photo, text="")
                art_lbl._photo = photo  # keep reference alive
            except Exception:
                art_lbl.configure(image="", text="🎵")
        else:
            art_lbl.configure(image="", text="🎵")

    # Refresh player bar whenever art path changes (e.g. after auto-fetch)
    vars_["art"].trace_add("write", lambda *_: root.after(50, _update_player_ui))

    # ══ BPM FROM GP ═════════════════════════════════════════════════════════════════════════════════
    def _set_bpm_from_gp(path):
        """Detect BPM from GP file and set vars_['bpm']. Returns True if successful."""
        bpm = detect_gp_bpm(path)
        if bpm:
            vars_["bpm"].set(str(round(bpm, 2)))
            return True
        return False

    # ══ LOAD GP ════════════════════════════════════════════════════════════════════════════════════════
    def _maybe_convert_gp(path):
        """Old Guitar Pro formats (.gp3/.gp4/.gp5/.gpx) aren't gpif — convert them
        to a GP7-style .gp (via PyGuitarPro) so the rest of the app can read them.
        Modern GP7/8 .gp (a zip with Content/score.gpif) is returned unchanged."""
        import zipfile as _zf
        try:
            with _zf.ZipFile(path) as _z:
                if "Content/score.gpif" in _z.namelist():
                    return path
        except Exception:
            pass  # not a zip -> old binary format
        try:
            import guitarpro  # noqa: F401
        except Exception:
            if not getattr(sys, "frozen", False):
                try:
                    subprocess.run([sys.executable, "-m", "pip", "install",
                                    "--quiet", "pyguitarpro"],
                                   creationflags=CREATE_NO_WINDOW)
                except Exception:
                    pass
            try:
                import guitarpro  # noqa: F401
            except Exception:
                messagebox.showerror("Older Guitar Pro file",
                    "This is an older Guitar Pro file (.gp3/.gp4/.gp5/.gpx). To "
                    "load it, install PyGuitarPro:\n\n    pip install pyguitarpro")
                return path
        try:
            import gp_convert
            out = os.path.splitext(path)[0] + "_converted.gp"
            log(f"  [gp] converting older Guitar Pro format -> {os.path.basename(out)}")
            gp_convert.convert(path, out)
            return out
        except Exception as _ce:
            messagebox.showerror("Conversion failed",
                f"Couldn't convert that Guitar Pro file:\n{_ce}")
            return path

    def _refresh_tuning_labels(*_):
        """Arrangement rows show the tuning the chart will really use."""
        try: k = int(float(vars_["tune_shift"].get() or 0))
        except ValueError: k = 0
        for _row in track_rows:
            info, lbl = _row.get("tun_info"), _row.get("tun_lbl")
            if not info or lbl is None:
                continue
            _nm, _tn, _bass = info
            try:
                lbl.configure(text=f"{_nm}  ({gp2rs.tuning_name([p + k for p in _tn], is_bass=_bass)})")
            except Exception:
                pass
    vars_["tune_shift"].trace_add("write", _refresh_tuning_labels)

    def _reset_song_state():
        """Everything that belongs to one song. A new project / tab starts
        clean: the previous song's folder, bar 1, tempo, tuning, lyric offset
        and dragged lyric boxes used to carry over to the next song."""
        vars_["leadin"].set("0.0"); vars_["bpm_factor"].set("1.000"); vars_["lrc_offset"].set("0.0")
        vars_["pitch"].set("440.0"); vars_["tune_shift"].set("0")
        vars_["version"].set("1.0")
        try: sv_lrc_val_var.set("+0.00")
        except Exception: pass
        _sv["fhp_power_chords"] = ""
        _sv["fill_lead_rests"] = True
        _sv["lyric_font"] = False
        _sv["reference_dir"] = ""
        _sv["sections"] = None; _sv["fixes_off"] = []; _sv["fixes_on"] = []
        for _k, _v in (("song_key", ""), ("lrc_dur", {}), ("track_leadins", {}), ("offset", 0.0),
                       ("lrc", []), ("_loaded_key", None), ("wt", None), ("wt_key", None)):
            _sv[_k] = _v
        _sv.pop("lrc_undo", None)
        _yt_meta_cache[0] = {}
        _SPOTIFY_PICK.clear()
        _align["key"] = None

    def _read_project_file(gp_path):
        """A project file next to the tab - '<tab name>.rsstudio.json' - holds
        everything for that song (names, version, audio, lyrics, art), so
        loading the tab makes it ready to build without searching for
        anything. Paths can be full or relative to the project file."""
        pf = os.path.splitext(gp_path)[0] + ".rsstudio.json"
        if not os.path.isfile(pf):
            return None
        try:
            with open(pf, encoding="utf-8-sig") as _f:
                d = json.load(_f)
        except Exception as _e:
            log(f"  [project] Couldn't read {os.path.basename(pf)}: {_e}")
            return None
        if not isinstance(d, dict):
            return None
        d["_path"] = pf
        return d

    def _apply_project_timing(d):
        """A line-up pinned in the project file ("leadin": bar 1 in seconds,
        optional "bpm_factor") wins over the automatic one and over the recent
        list, and "fhp_power_chords": "index" anchors one-finger power chords
        on their own fret."""
        _sv["fhp_power_chords"] = str(d.get("fhp_power_chords", "") or "").strip().lower()
        # "fill_lead_rests": false keeps a Lead part silent where the lead guitar rests
        _sv["fill_lead_rests"] = d.get("fill_lead_rests", True) is not False
        _sv["lyric_font"] = d.get("lyric_font", False) is True
        # charts to compare with: "reference_charts": a folder (full, or next to the project file)
        _rc = str(d.get("reference_charts", "") or "").strip()
        if _rc and not os.path.isabs(_rc) and d.get("_path"):
            _rc = os.path.normpath(os.path.join(os.path.dirname(d["_path"]), _rc))
        _sv["reference_dir"] = _rc
        # Chart Editor choices: sections set by hand, automatic fixes switched off
        try:
            _secs = [[int(_b), str(_n)] for _b, _n in (d.get("sections") or [])]
        except Exception:
            _secs = []
            log("  [project] ⚠ \"sections\" should be a list of [bar, name] - using the automatic sections")
        _sv["sections"] = _secs or None
        _sv["fixes_off"] = [str(_x) for _x in (d.get("fixes_off") or []) if isinstance(_x, (str, int))]
        _sv["fixes_on"] = [str(_x) for _x in (d.get("fixes_on") or []) if isinstance(_x, (str, int))]
        if _sv["sections"]:
            log(f"  [project] {len(_sv['sections'])} sections set by hand (Editor page)")
        if d.get("leadin") in (None, ""):
            return
        try:
            ld = float(d["leadin"])
            bf = float(d.get("bpm_factor", 1.0) or 1.0)
        except (TypeError, ValueError):
            log(f"  [project] ⚠ leadin {d.get('leadin')!r} isn't a number - using the automatic line-up")
            return
        vars_["leadin"].set(f"{ld:.3f}")
        vars_["bpm_factor"].set(f"{bf:.4f}")
        _align["key"] = (vars_["gp"].get(), vars_["audio"].get())
        align_status_var.set(f"✓ Using the line-up pinned in the project file (bar 1 at {ld:.3f}s).")
        if _notes_bg[0] is not None:
            root.after(2500, _notes_bg[0])
        root.after(400, lambda: _tune_only(ld, bf))
        log(f"  [project] line-up pinned: bar 1 at {ld:.3f}s" + (f", tempo x{bf:.4f}" if abs(bf - 1) > 1e-6 else ""))

    def _apply_project_file(d):
        base = os.path.dirname(d["_path"])
        def _full(v):
            v = str(v or "").strip()
            if not v:
                return ""
            return v if os.path.isabs(v) else os.path.normpath(os.path.join(base, v))
        for k in ("title", "artist", "album", "year", "version"):
            v = str(d.get(k, "") or "").strip()
            if v and k in vars_:
                vars_[k].set(v)
        missing = []
        # audio last: setting it starts the automatic line-up
        for k in ("out", "art", "lyrics", "preview_audio", "audio"):
            v = _full(d.get(k))
            if not v or k not in vars_:
                continue
            if os.path.exists(v):
                vars_[k].set(v)
            else:
                missing.append(f"{k}: {v}")
        if str(d.get("song_folder", "") or "").strip():
            _sv["song_key"] = str(d["song_folder"]).strip()
        log(f"  [project] Loaded {os.path.basename(d['_path'])}: {vars_['artist'].get()} - "
            f"{vars_['title'].get()} ({vars_['album'].get()}, {vars_['year'].get()}), "
            f"version {vars_['version'].get()}")
        for m in missing:
            log(f"  [project] ⚠ not found, so it'll be fetched instead - {m}")
        _apply_project_timing(d)

    def load_gp(path, _keep_media=False):
        path = _maybe_convert_gp(path)
        vars_["gp"].set(path)
        startup_overlay.place_forget(); player_bar.grid()
        for w in arr_grid.winfo_children(): w.destroy()
        track_rows.clear()
        arr_hint.pack_forget()
        if not _keep_media:
            # Fresh load — clear any leftover media from a previous project
            for _k in ("audio", "audio_url", "preview_audio", "art", "lyrics"):
                vars_[_k].set("")
            # ...and its timing: bar 1, tempo stretch and lyric offset are found
            # again for the new song by the automatic line-up.
            vars_["leadin"].set("0.0"); vars_["bpm_factor"].set("1.000"); vars_["lrc_offset"].set("0.0")
            vars_["pitch"].set("440.0"); vars_["tune_shift"].set("0")
            tune_status_var.set("Tuning is checked against the recording automatically.")
            tone_auto_var.set("")
            _tones["key"] = None; _tones["detail"] = ""
            _align["key"] = None
            # a new song gets its own folder (cover art, lyrics and the build
            # used to land in the previous song's) and none of its sync edits
            _reset_song_state()
            _lyr_auto["fetch_tried"].clear(); _lyr_auto["timed"].clear(); _lyr_auto["melody_tried"].clear()
            align_status_var.set("Found automatically once the tab and audio are loaded.")
            _lyr_status_var.set("Lyrics are found and timed automatically once the audio is in.")
        try:
            gp = gp2rs.GPSong(path)
        except Exception as e:
            return messagebox.showerror("Can't read file", f"Not a valid GP7/8 .gp file:\n{e}")
        _gp_ref[0] = gp
        title2, artist2 = gp.title.strip(), gp.artist.strip()
        m = re.match(r"^(.*)\s+by\s+(.+)$", title2, re.I)
        if m: title2, artist2 = m.group(1).strip(), m.group(2).strip()
        # Normalize casing — GP files often store metadata in ALL CAPS
        if title2  == title2.upper():  title2  = title2.title()
        if artist2 == artist2.upper(): artist2 = artist2.title()
        vars_["title"].set(title2); vars_["artist"].set(artist2)
        try:
            import cf_check
            _om = cf_check.official_match(artist2, title2)
            if _om:
                log(f"  [cf] ⚠ '{_om[0]} - {_om[1]}' is an official Rocksmith song ({_om[2]}) - "
                    "CustomsForge doesn't allow CDLC of official songs (building it for yourself is fine).")
        except Exception:
            pass
        gp_album = gp.album.strip()
        vars_["album"].set(gp_album if gp_album else "Single")
        import datetime as _dt
        _cur_year = str(_dt.date.today().year)
        if not vars_["year"].get() or vars_["year"].get() == _cur_year:
            vars_["year"].set(_cur_year)
        # patch_projhist_v1: the tab's own project file wins even when the song
        # is reopened from the recent list (names, year, version, song folder)
        _pfile = _read_project_file(path)
        if _pfile:
            _apply_project_file(_pfile)
        if not _set_bpm_from_gp(path):
            if not vars_["bpm"].get().strip():
                vars_["bpm"].set("120")
            log("  [tempo] Could not auto-detect BPM — edit manually if needed")
        _save_project_to_history(
            vars_["title"].get(), vars_["artist"].get(), path,
            None, vars_["art"].get() or None)
        if not vars_["out"].get():
            vars_["out"].set(os.path.dirname(os.path.abspath(path)))
        _update_player_ui()
        _existing_audio = vars_["audio"].get().strip()
        if not _existing_audio or not os.path.exists(_existing_audio):
            root.after(300, _show_media_inspector)
        headers = ["", "Track", "Arrangement", "Tone preset (default)", "Tone changes"]
        widths   = [3, 28, 12, 22, 14]
        for ci, (h, wd) in enumerate(zip(headers, widths)):
            styled(tk.Label(arr_grid, text=h, font=("Segoe UI Semibold", 8)),
                   fg="muted", bg="card").grid(row=0, column=ci, sticky="w",
                   padx=6, pady=(0, 4), ipadx=wd)

        def _fmt_mmss(sec):
            sec = max(0.0, float(sec))
            return f"{int(sec) // 60}:{int(sec) % 60:02d}"

        def _parse_mmss(s):
            s = (s or "").strip()
            if ":" in s:
                mm, _, ss = s.partition(":")
                return max(0.0, float(mm or 0) * 60 + float(ss or 0))
            return max(0.0, float(s or 0))

        def _tc_text(row):
            n = len(row.get("tone_changes") or [])
            if n:
                return f"+{n} change" + ("s" if n != 1 else "")
            return "Automatic" if row["var_tone"].get() == TONE_AUTO else "Default only"

        def _open_tone_changes(row, tones_list, btn):
            win = tk.Toplevel(root)
            win.title("Tone Changes")
            win.configure(bg=COL["card"])
            win.geometry("420x380")
            styled(tk.Label(win,
                text=f"Default tone (plays from song start): {row['var_tone'].get()}\n"
                     "With the tone on Auto and nothing added here, a Lead part switches "
                     "to a matching solo tone for its solo sections automatically. "
                     "Add timed switches to other tones to do it yourself instead "
                     "(Rocksmith allows up to 4).",
                font=("Segoe UI", 8), wraplength=390, justify="left"),
                fg="muted", bg="card").pack(fill="x", padx=10, pady=(10, 6))

            lb = tk.Listbox(win, font=("Segoe UI", 9), height=10,
                             bg=COL["field"], fg=COL["fg"],
                             selectbackground=COL["accent"], relief="flat",
                             highlightthickness=0)
            lb.pack(fill="both", expand=True, padx=10, pady=(0, 8))

            def _refresh():
                lb.delete(0, "end")
                for ev in sorted(row["tone_changes"], key=lambda e: e["time"]):
                    lb.insert("end", f"{_fmt_mmss(ev['time'])}  →  {ev['tone_label']}")
                btn.configure(text=_tc_text(row))
            _refresh()

            add_row = styled(tk.Frame(win), bg="card")
            add_row.pack(fill="x", padx=10, pady=(0, 6))
            styled(tk.Label(add_row, text="At", font=("Segoe UI", 9)),
                   fg="muted", bg="card").pack(side="left")
            time_var = tk.StringVar(value="0:00")
            styled(tk.Entry(add_row, textvariable=time_var, width=7,
                            relief="flat", font=("Segoe UI", 9)),
                   bg="field", fg="fg", insertbackground="accent_hi").pack(side="left", padx=(4, 8))
            tone_var = tk.StringVar(value=tones_list[0] if tones_list else "")
            ttk.Combobox(add_row, textvariable=tone_var, width=18,
                         state="readonly", values=tones_list).pack(side="left")

            def _add():
                try:
                    t = _parse_mmss(time_var.get())
                except ValueError:
                    return messagebox.showerror("Bad time", "Use mm:ss or seconds, e.g. 1:23")
                row["tone_changes"].append({"time": t, "tone_label": tone_var.get()})
                _refresh()
            GlassButton(win, text="+ Add change", font=("Segoe UI", 9), relief="flat", bd=0,
                      padx=10, pady=6, cursor="hand2", bg=COL["accent"], fg="#ffffff",
                      activebackground=COL["accent_hi"], command=_add).pack(
                anchor="e", padx=10, pady=(0, 8))

            def _remove():
                sel = lb.curselection()
                if not sel: return
                items = sorted(row["tone_changes"], key=lambda e: e["time"])
                del items[sel[0]]
                row["tone_changes"] = items
                _refresh()
            btn_row = styled(tk.Frame(win), bg="card")
            btn_row.pack(fill="x", padx=10, pady=(0, 10))
            GlassButton(btn_row, text="Remove selected", font=("Segoe UI", 9), relief="flat", bd=0,
                      padx=10, pady=6, cursor="hand2", bg=COL["card2"], fg=COL["fg"],
                      activebackground=COL["border_hi"], command=_remove).pack(side="left")
            GlassButton(btn_row, text="Close", font=("Segoe UI", 9), relief="flat", bd=0,
                      padx=10, pady=6, cursor="hand2", bg=COL["card2"], fg=COL["fg"],
                      activebackground=COL["border_hi"], command=win.destroy).pack(side="right")

        guitars = 0
        for i in range(len(gp.tracks)):
            kind = gp.track_kind(i)
            if kind is None:
                continue
            name = " ".join((gp.tracks[i].findtext("Name") or f"Track {i}").split())
            _tun = gp.tuning(i)
            tuning_str = gp2rs.tuning_name(_tun, is_bass=(kind == "bass"))
            preset = auto_preset(name)
            if kind == "bass":
                arr, tones = "Bass", BASS_PRESETS
                if preset not in tones:
                    preset = "Bass - Rock"
            else:
                # 1st guitar -> Lead, 2nd -> Rhythm, any extra -> a bonus path
                # (Bonus Lead for lead-ish tracks, else Bonus Rhythm).
                # A guitar is NEVER auto-assigned to Bass.
                arr = ("Lead" if guitars == 0
                       else "Rhythm" if guitars == 1
                       else _guess_bonus_kind(name))
                tones = GUITAR_PRESETS
                if preset not in tones:
                    preset = ("Distortion - JCM800" if guitars == 0
                              else "Crunch - Orange")
                guitars += 1
            row = {"index": i, "var_include": tk.BooleanVar(value=True),
                   "var_arr": tk.StringVar(value=arr),
                   "var_tone": tk.StringVar(value=TONE_AUTO if tonematch is not None else preset),
                   "tone_changes": []}
            r = len(track_rows) + 1
            ttk.Checkbutton(arr_grid, variable=row["var_include"],
                            style="TCheckbutton").grid(row=r, column=0, padx=6, pady=3)
            row["tun_lbl"] = styled(tk.Label(arr_grid, text=f"{name}  ({tuning_str})",
                            font=("Segoe UI", 9), anchor="w"),
                   fg="fg", bg="card")
            row["tun_lbl"].grid(row=r, column=1, sticky="w", padx=6, pady=3)
            row["tun_info"] = (name, list(_tun), kind == "bass")
            ttk.Combobox(arr_grid, textvariable=row["var_arr"], width=13,
                         state="readonly",
                         values=["Lead", "Rhythm", "Bonus Lead", "Bonus Rhythm",
                                 "Bass", "Skip"]).grid(
                row=r, column=2, padx=6, pady=3)
            ttk.Combobox(arr_grid, textvariable=row["var_tone"], width=22,
                         state="readonly",
                         values=([TONE_AUTO] if tonematch is not None else []) + list(tones)).grid(
                row=r, column=3, padx=6, pady=3)
            tc_btn = GlassButton(arr_grid, text=_tc_text(row), font=("Segoe UI", 8),
                               relief="flat", bd=0, padx=8, pady=3, cursor="hand2",
                               bg=COL["card2"], fg=COL["accent"],
                               activebackground=COL["border_hi"])
            tc_btn.configure(command=lambda row=row, tones=tones, b=tc_btn:
                              _open_tone_changes(row, tones, b))
            tc_btn.grid(row=r, column=4, padx=6, pady=3)
            row["tc_btn"] = tc_btn
            row["var_tone"].trace_add("write", lambda *_a, row=row: (
                row["tc_btn"].configure(text=_tc_text(row)), _auto_tones_tick()))
            row["var_arr"].trace_add("write", lambda *_a: _auto_tones_tick())
            row["var_include"].trace_add("write", lambda *_a: _auto_tones_tick())
            track_rows.append(row)

        # Deduplicate arrangement slots, but NEVER move a guitar into the Bass
        # slot or a bass into a guitar slot. Lead/Rhythm/Bass are unique; extra
        # guitars collapse onto "Bonus Rhythm" (multiple bonus rhythms are OK).
        _used_arrs = {}
        for row in track_rows:
            a = row["var_arr"].get()
            if a == "Skip":
                continue
            is_bass  = ARR_KIND.get(a) == "bass"
            is_bonus = a in ARR_BONUS_BASE
            # Bonus paths may repeat; Lead/Rhythm/Bass must each be unique.
            if not is_bonus and a in _used_arrs:
                if is_bass:
                    # Only one Bass path; extra bass tracks -> Skip.
                    row["var_arr"].set("Skip"); continue
                # Guitar: take a free primary slot, else fall back to a bonus path.
                for _cand in ("Lead", "Rhythm"):
                    if _cand not in _used_arrs:
                        row["var_arr"].set(_cand); a = _cand; break
                else:
                    a = _guess_bonus_kind("")  # Bonus Rhythm by default
                    row["var_arr"].set(a)
            if not (a in ARR_BONUS_BASE):
                _used_arrs[a] = True

        # Auto-skip bonus guitar paths that are too sparse to be worth a separate
        # arrangement (e.g. a track with only a few chords). Compare note counts
        # against the busiest included track.
        try:
            counts = {}
            for row in track_rows:
                if row["var_arr"].get() == "Skip":
                    continue
                try:
                    counts[row["index"]] = len(gp.track_beats(row["index"], 0.0)[0])
                except Exception:
                    counts[row["index"]] = 0
            if counts:
                busiest = max(counts.values()) or 1
                for row in track_rows:
                    if row["var_arr"].get() in ARR_BONUS_BASE:
                        c = counts.get(row["index"], 0)
                        if c < max(16, 0.2 * busiest):
                            row["var_arr"].set("Skip")
                            nm = " ".join((gp.tracks[row["index"]].findtext("Name")
                                           or "track").split())
                            log(f"  [arr] '{nm}' -> Skip ({c} notes; too sparse for "
                                f"a bonus path vs {busiest} on the main track)")
        except Exception:
            pass

    # ── DO BUILD ──────────────────────────────────────────────────────────────────
    def do_build():
        if not vars_["gp"].get() or not os.path.isfile(vars_["gp"].get()):
            return messagebox.showwarning("Missing GP file", "Load a Guitar Pro file first.")
        if not vars_["audio"].get() or not os.path.isfile(vars_["audio"].get()):
            return messagebox.showwarning("Missing audio", "Load an audio file first.")

        bld_win = tk.Toplevel(root)
        bld_win.title("Building CDLC…")
        bld_win.geometry("460x130")
        bld_win.resizable(False, False)
        bld_win.configure(bg=COL["surface"])
        bld_win.grab_set()
        bld_win.transient(root)

        bld_status_var = tk.StringVar(value="Starting build…")
        styled(tk.Label(bld_win, textvariable=bld_status_var,
                        font=("Segoe UI", 10), wraplength=420, justify="left"),
               bg="surface", fg="fg").pack(expand=True, fill="both", padx=24, pady=28)

        def _close_bld():
            try:
                bld_win.grab_release()
                bld_win.destroy()
            except Exception:
                pass

        btn_build_export.configure(state="disabled", text="\u23f3  Building\u2026")

        def worker():
            try:
                _bk = (vars_["gp"].get(), vars_["audio"].get())
                if _align["busy"]:
                    _prog_pre = "Waiting for the automatic line-up to finish…"
                    root.after(0, lambda m=_prog_pre: bld_status_var.set(m))
                    _align["done"].wait(240)
                elif _align["key"] != _bk:
                    root.after(0, lambda: bld_status_var.set("Lining the tab up with the audio…"))
                    _align["key"] = _bk
                    try:
                        _ar = _align_compute(*_bk)
                        _aev = threading.Event()
                        def _ap(_ar=_ar):
                            try: _align_apply(_bk, *_ar)
                            finally: _aev.set()
                        root.after(0, _ap)
                        _aev.wait(10)
                    except Exception as _ae:
                        log(f"  [autosync] skipped: {_ae}")
                o = SimpleNamespace(
                    gp_path       = vars_["gp"].get(),
                    audio_path    = vars_["audio"].get(),
                    preview_path  = vars_["preview_audio"].get(),
                    lyrics_path   = vars_["lyrics"].get(),
                    art_path      = vars_["art"].get(),
                    out_dir       = vars_["out"].get(),
                    psarc_out     = vars_["psarc_out"].get(),
                    title         = vars_["title"].get(),
                    artist        = vars_["artist"].get(),
                    album         = vars_["album"].get(),
                    year          = vars_["year"].get(),
                    leadin        = float(vars_["leadin"].get() or 0),
                    volume        = float(vars_["volume"].get() or -8),
                    appid         = vars_["appid"].get().strip() or None,
                    scroll_speed  = float(vars_["scroll_speed"].get() or 1.4),
                    pitch         = float(vars_["pitch"].get() or 440.0),
                    tune_shift    = int(float(vars_["tune_shift"].get() or 0)),
                    bpm_factor    = float(vars_["bpm_factor"].get() or 1.0),
                    lrc_offset    = float(vars_["lrc_offset"].get() or 0.0),
                    song_folder   = _sv.get("song_key", ""),
                    fhp_power_chords = _sv.get("fhp_power_chords", ""),
                    fill_lead_rests = _sv.get("fill_lead_rests", True),
                    lyric_font = bool(_sv.get("lyric_font", False)),
                    reference_dir = _sv.get("reference_dir", ""),
                    section_overrides = _sv.get("sections"),
                    fixes_off     = list(_sv.get("fixes_off") or []),
                    fixes_on      = list(_sv.get("fixes_on") or []),
                    make_psarc    = bool(psarc_var.get()),
                    charter       = vars_["charter"].get().strip(),
                    version       = vars_["version"].get().strip() or "1.0",
                    audio_url     = vars_["audio_url"].get().strip(),
                    tracks        = [{"index":         r["index"],
                                      "include":        r["var_include"].get(),
                                      "arr":             r["var_arr"].get(),
                                      "tone_label":      r["var_tone"].get(),
                                      "tone_changes":    r.get("tone_changes", [])}
                                     for r in track_rows],
                )
                def _prog(msg):
                    root.after(0, lambda m=msg: bld_status_var.set(m))
                    root.after(0, lambda m=msg: log("  " + m))
                result = build_project(o, _prog)
                # Copy PSARC to the user-chosen output folder if set
                _psarc_src = (result or {}).get("psarc", "")
                _psarc_dest_dir = vars_["psarc_out"].get().strip() or vars_["out"].get().strip()
                if _psarc_src and os.path.isfile(_psarc_src) and _psarc_dest_dir:
                    os.makedirs(_psarc_dest_dir, exist_ok=True)
                    _psarc_dest = os.path.join(_psarc_dest_dir, os.path.basename(_psarc_src))
                    try:
                        if os.path.abspath(_psarc_src) != os.path.abspath(_psarc_dest):
                            shutil.copy2(_psarc_src, _psarc_dest)
                        root.after(0, lambda d=_psarc_dest: log(f"  [psarc] Copied to: {d}"))
                        # the copy is there: the previous version's copy goes
                        _remove_old_versions(o, [_psarc_dest_dir],
                                             lambda m: root.after(0, lambda m=m: log(m)))
                    except Exception as _ce:
                        root.after(0, lambda e=_ce: log(f"  [psarc] Copy failed: {e}"))
                _built_ver = str((result or {}).get("version") or "").strip()
                if _built_ver and _built_ver != (vars_["version"].get().strip() or "1.0"):
                    def _show_ver(v=_built_ver, g=vars_["gp"].get().strip()):
                        vars_["version"].set(v)
                        try:                      # the project file next to the tab follows
                            _pf = os.path.splitext(g)[0] + ".rsstudio.json"
                            if os.path.isfile(_pf):
                                with open(_pf, encoding="utf-8-sig") as _f:
                                    _d = json.load(_f)
                                if isinstance(_d, dict) and str(_d.get("version", "")).strip():
                                    _d["version"] = v
                                    _txt = json.dumps(_d, indent=2, ensure_ascii=False)
                                    _txt = re.sub(r'\[\s+(-?\d+),\s+("[^"\n]*")\s+\]', r'[\1, \2]', _txt)
                                    with open(_pf, "w", encoding="utf-8") as _f:
                                        _f.write(_txt + "\n")
                        except Exception as _ve:
                            log(f"  [project] couldn't write version {v} to the project file: {_ve}")
                    _ev_ver = threading.Event()
                    root.after(0, lambda: (_show_ver(), _ev_ver.set()))
                    _ev_ver.wait(5)
                _save_project_to_history(
                    vars_["title"].get(), vars_["artist"].get(), vars_["gp"].get(),
                    _psarc_src or None, vars_["art"].get() or None)
                _n_issues = len((result or {}).get("issues") or [])
                if (result or {}).get("packer_failed"):
                    # build_project still writes the XML/.rs2dlc project when the
                    # packer fails - don't report that as a clean success.
                    root.after(0, lambda: bld_status_var.set(
                        "⚠ Project built, but the PSARC failed — see the Log page"))
                    root.after(4000, _close_bld)
                elif _n_issues:
                    root.after(0, lambda n=_n_issues: bld_status_var.set(
                        f"✓ Built — but DLC Builder's checks found {n} issue(s). "
                        "CustomsForge needs them fixed before uploading; see the Log page."))
                    root.after(5000, _close_bld)
                else:
                    root.after(0, lambda: bld_status_var.set("✓ Build complete!"))
                    root.after(1500, _close_bld)
            except Exception as e:
                _tb = traceback.format_exc()
                root.after(0, lambda e=e: log("BUILD ERROR: " + str(e)))
                root.after(0, lambda: log(_tb))
                _loc = ""
                try:
                    _frames = [ln.strip() for ln in _tb.splitlines() if ln.strip().startswith("File ")]
                    if _frames: _loc = "\n\nCrash location:\n" + _frames[-1]
                except Exception:
                    pass
                root.after(0, lambda m=(str(e) + _loc): messagebox.showerror("Build failed", m))
                root.after(0, _close_bld)
            finally:
                root.after(0, lambda: btn_build_export.configure(
                    state="normal", text="✓  Build & Export PSARC"))
        threading.Thread(target=worker, daemon=True).start()

    def _on_app_close():
        procs = []
        if _sv.get("proc"): procs.append(_sv["proc"])
        for p in (_media_procs.get("audio"), _media_procs.get("video"),
                  main_vid_state.get("process")):
            if p: procs.append(p)
        for p in procs:
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                               capture_output=True, creationflags=CREATE_NO_WINDOW)
            except Exception:
                try: p.kill()
                except Exception: pass
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", _on_app_close)
    show_page("main")
    if glass_ui is not None:
        try: glass_ui.round_all(root)
        except Exception as _re: log(f"  [ui] rounded corners skipped: {_re}")
    root.after(120, _show_startup_overlay)
    root.mainloop()

if __name__ == "__main__":
    run_gui()
