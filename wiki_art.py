"""Album art from Wikipedia - CustomsForge asks for the artwork link
"preferably sourced from Wikipedia" (HTTPS). Finds the album's (or, for a
single, the song's) Wikipedia article - checked against its short
description, e.g. "2003 studio album by Anthony Hamilton" - and returns the
cover in its infobox: (image_url, article_url) or (None, None)."""
import json
import re
import urllib.parse
import urllib.request

API = "https://en.wikipedia.org/w/api.php"
UA = {"User-Agent": "RS-Studio/2.0 (Rocksmith CDLC tool; album cover lookup)"}


def _get(params, timeout=10):
    import time
    import urllib.error
    params = dict(params, format="json")
    req = urllib.request.Request(API + "?" + urllib.parse.urlencode(params), headers=UA)
    for wait in (1.5, 4.0, None):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code != 429 or wait is None:       # Wikipedia asks to slow down
                raise
            time.sleep(wait)


def _n(s):
    s = re.sub(r"\s*[(\[][^)\]]*[)\]]", "", s or "")
    return re.sub(r"[^a-z0-9]", "", s.lower().replace("&", "and"))


def cover(artist, album="", title=""):
    artist = (artist or "").strip()
    album = (album or "").strip()
    title = (title or "").strip()
    if not artist or not (album or title):
        return None, None
    wants = []
    if album and album.lower() not in ("single", "unknown"):
        wants.append((album, ("album", "ep", "soundtrack", "compilation", "mixtape")))
    if title:
        wants.append((title, ("song", "single")))
    a_n = _n(artist)
    for name, kinds in wants:
        try:
            res = _get({"action": "query", "list": "search", "srlimit": 5,
                        "srsearch": f"{name} {artist} {kinds[0]}"})
            titles = [r["title"] for r in res.get("query", {}).get("search", [])]
            titles = [t for t in titles if _n(t).startswith(_n(name)) or _n(name) in _n(t)]
            if not titles:
                continue
            info = _get({"action": "query", "prop": "pageprops", "redirects": 1,
                         "titles": "|".join(titles[:5])})
            pages = sorted(info.get("query", {}).get("pages", {}).values(),
                           key=lambda p: titles.index(p.get("title")) if p.get("title") in titles else 99)
            for pg in pages:
                pp = pg.get("pageprops") or {}
                desc = (pp.get("wikibase-shortdesc") or "").lower()
                img = pp.get("page_image") or pp.get("page_image_free")
                if not img or a_n not in _n(desc) or not any(k in desc for k in kinds):
                    continue
                if img.lower().endswith(".svg"):
                    continue
                ii = _get({"action": "query", "titles": "File:" + img, "prop": "imageinfo", "iiprop": "url"})
                for fp in ii.get("query", {}).get("pages", {}).values():
                    url = ((fp.get("imageinfo") or [{}])[0]).get("url", "")
                    if url.startswith("https://"):
                        page = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(pg["title"].replace(" ", "_"))
                        return url.split("?")[0], page
        except Exception:
            continue
    return None, None
