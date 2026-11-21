"""CustomsForge posting guidelines that RS Studio can check for you:

 * official songs: CDLC of official Rocksmith songs (on-disc, DLC or the
   Rocksmith 1 import) isn't allowed - official_songs.json lists the ones in
   your Rocksmith 2014 folder;
 * song title: no extras that aren't in the real title - "(feat. X)",
   "(Charter's Version)", "(Multitrack)", "(Multipitch)", "(X's Cover)" -
   CustomsForge has tags / a Features field for those;
 * version: numbers only, one period (1.0, 2.0, 5.3);
 * the details the upload page asks for (year, duration, YouTube preview link,
   capo, whammy bar, 5/6-string bass, tunings, DD) - written to
   "CustomsForge upload info.txt" next to the build.
"""
import json
import os
import re
import sys

_OFFICIAL = None


def _norm(s):
    s = (s or "").lower().replace("&", "and")
    s = re.sub(r"\s*[(\[][^)\]]*[)\]]", "", s)          # (feat. x), [Live] ...
    s = re.sub(r"^the\s+", "", s.strip())
    return re.sub(r"[^a-z0-9]+", "", s)


def _official():
    global _OFFICIAL
    if _OFFICIAL is None:
        _OFFICIAL = {}
        here = os.path.dirname(os.path.abspath(__file__))
        for d in (here, getattr(sys, "_MEIPASS", None)):
            p = os.path.join(d, "official_songs.json") if d else None
            if p and os.path.isfile(p):
                try:
                    with open(p, encoding="utf-8") as f:
                        for a, t, src in json.load(f).get("songs", []):
                            _OFFICIAL[(_norm(a), _norm(t))] = (a, t, src)
                except Exception:
                    pass
                break
    return _OFFICIAL


def official_match(artist, title):
    """(artist, title, 'DLC' / 'on-disc' / 'Rocksmith 1') when this is an
    official Rocksmith song, else None."""
    a, t = _norm(artist), _norm(title)
    if not a or not t:
        return None
    return _official().get((a, t))


_EXTRAS = [
    (r"\s*[(\[]\s*(?:feat\.?|ft\.?|featuring)\s+([^)\]]+)[)\]]", "featured artist"),
    (r"\s+(?:feat\.?|ft\.?|featuring)\s+(.+)$", "featured artist"),
    (r"\s*[(\[]\s*charter'?s\s+version\s*[)\]]", "charter's version"),
    (r"\s*[(\[]\s*multi-?tracks?\s*[)\]]", "multitrack"),
    (r"\s*[(\[]\s*multi-?pitch\s*[)\]]", "multipitch"),
    (r"\s*[(\[]\s*[^)\]]*'s\s+cover\s*[)\]]", "cover"),
    (r"\s*[(\[]\s*(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?\s*[)\]]", "remaster tag"),
    (r"\s+-\s+(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?$", "remaster tag"),
]


def clean_title(title):
    """(title without CustomsForge-disallowed extras, [what was removed],
    featured artist or "")."""
    t = (title or "").strip()
    removed, feat = [], ""
    for rx, what in _EXTRAS:
        m = re.search(rx, t, flags=re.I)
        if m:
            if what == "featured artist" and m.groups():
                feat = m.group(1).strip()
            removed.append(m.group(0).strip())
            t = (t[:m.start()] + t[m.end():]).strip()
    return t, removed, feat


def clean_version(v):
    """'1.0' style version (numbers, one period); None if it can't be made one."""
    v = (str(v or "").strip().lstrip("vV").strip()) or "1.0"
    if re.fullmatch(r"\d+", v):
        return v + ".0"
    if re.fullmatch(r"\d+\.\d+", v):
        return v
    return None


def _mmss(sec):
    sec = int(round(sec or 0))
    return f"{sec // 60}:{sec % 60:02d}"


def upload_info(o, gp, result, audio_seconds=None, features="", official=None, tuning_names=None,
                capo=0, whammy=False, five_six_bass=False, art_link=""):
    """Text for CustomsForge's upload page, gathered from the build."""
    L = []
    if official:
        L += [f"!! OFFICIAL ROCKSMITH SONG ({official[2]}): {official[0]} - {official[1]}",
              "!! CustomsForge doesn't allow CDLC of official songs - keep this one for yourself.", ""]
    L += ["CustomsForge upload info", "========================",
          f"Artist:    {o.artist}", f"Title:     {o.title}"]
    if features:
        L.append(f"Features:  {features}   (put this in the Features field, not in the title)")
    L += [f"Album:     {o.album}", f"Year:      {o.year}"]
    if audio_seconds:
        L.append(f"Duration:  {_mmss(audio_seconds)}")
    L.append(f"Version:   {getattr(o, 'version', '1.0')}")
    L.append(f"Album artwork link: {art_link}" if art_link else
             "Album artwork link: (not found on Wikipedia - add an HTTPS link)")
    url = (getattr(o, "audio_url", "") or "").strip()
    if "youtu" in url:
        L.append(f"YouTube song preview link: {url}")
    else:
        L.append("YouTube song preview link: (add one on the upload page)")
    L += ["", "Arrangements (all with Dynamic Difficulty):"]
    for line in tuning_names or []:
        L.append(f"  {line}")
    L += ["", f"Capo:              {'yes - fret ' + str(capo) if capo else 'no'}",
          f"Whammy bar:        {'yes' if whammy else 'no'}",
          f"5/6-string bass:   {'yes' if five_six_bass else 'no'}", "", "Files:"]
    for k in ("psarc", "psarc_mac"):
        p = result.get(k)
        if p:
            L.append(f"  {os.path.basename(p)}")
    if result.get("rs2dlc"):
        L.append(f"  {os.path.basename(result['rs2dlc'])}   <- the DLC Builder project file: creators with 10 or "
                 "fewer releases upload it with every submission (CustomsForge fills in and locks the page's "
                 "fields from it - fix problems in DLC Builder and import it again)")
    L += ["", "Reminders from the CustomsForge posting guidelines:",
          "  - one online folder per song (PC + Mac files in it), no RAR/ZIP links",
          "  - hosts: Google Drive, OneDrive, MediaFire, Mega, pCloud, Dropbox (no download limits / sign-up)",
          "  - the version on CustomsForge has to match the file version",
          "  - check title / artist / album spelling against Spotify or Apple Music",
          "  - the charter name in RS Studio is the author CustomsForge reads from the project file",
          "  - test it in game before uploading"]
    return "\n".join(L) + "\n"
