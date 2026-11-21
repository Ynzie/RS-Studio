"""Optional song info from Spotify for RS Studio.

When you connect your own Spotify account (it needs Premium, plus a free
"app" you make on developer.spotify.com - see SETUP_STEPS), RS Studio asks
Spotify for a song's real title, artist, album, year, cover and length.
Spotify's catalogue is more complete than Apple's, and the official length
lets the YouTube search pick the upload that is really that recording.

Nothing secret ships with RS Studio: each person pastes their own Client ID,
logs in once in their browser (the "PKCE" login, which needs no password or
secret in the app), and the login is kept in their own settings file
(%APPDATA%/RS Studio/settings.json) - never in the .exe or the repo.

Audio still comes from YouTube: Spotify doesn't allow downloading songs.
"""
import base64
import hashlib
import http.server
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

REDIRECT_PORT = 43821
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback"
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_URL = "https://api.spotify.com/v1"
DASHBOARD_URL = "https://developer.spotify.com/dashboard"

SETUP_STEPS = (
    "1. Open developer.spotify.com/dashboard and log in with your Spotify account "
    "(it has to be Premium for Spotify to allow this).\n"
    "2. Create app: any name and description (e.g. \"RS Studio\").\n"
    f"3. Redirect URI: {REDIRECT_URI}   (exactly this - press Add).\n"
    "4. Tick \"Web API\", agree to the terms and Save.\n"
    "5. Open the app's Settings, copy its Client ID, paste it into RS Studio and "
    "press Connect. Your browser asks you to allow it once.\n"
    "The key and login stay on this PC (your RS Studio settings), never in the app "
    "or on GitHub. Nobody else can use them: each person sets up their own."
)

# settings.json keys
K_CLIENT = "spotify_client_id"
K_REFRESH = "spotify_refresh_token"
K_USER = "spotify_user"


class SpotifyError(Exception):
    pass


_tok = {"access": None, "expires": 0.0, "client": None}
_lock = threading.Lock()


# ── HTTP helpers ────────────────────────────────────────────────────────────
def _post_form(url, data, timeout=15):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            info = json.loads(e.read().decode("utf-8"))
            msg = info.get("error_description") or info.get("error") or str(e)
        except Exception:
            msg = str(e)
        raise SpotifyError(msg)
    except Exception as e:
        raise SpotifyError(f"couldn't reach Spotify ({e})")


def _get_json(path, token, params=None, timeout=15, _retry=True):
    url = API_URL + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429 and _retry:                  # rate limited: wait as told, once
            try:
                wait = min(10.0, float(e.headers.get("Retry-After", "2")))
            except Exception:
                wait = 2.0
            time.sleep(wait)
            return _get_json(path, token, params, timeout, _retry=False)
        if e.code == 401:
            raise SpotifyError("login expired")
        if e.code == 403:
            raise SpotifyError("Spotify refused (403) - the account that owns the app "
                               "needs Premium, and your account must be allowed in the app")
        raise SpotifyError(f"Spotify error {e.code}")
    except SpotifyError:
        raise
    except Exception as e:
        raise SpotifyError(f"couldn't reach Spotify ({e})")


# ── login (Authorization Code with PKCE) ────────────────────────────────────
def _pkce_pair():
    verifier = secrets.token_urlsafe(72)[:96]           # 43-128 characters
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


_PAGE = ("<html><head><meta charset='utf-8'><title>RS Studio</title></head>"
         "<body style='font-family:Segoe UI,sans-serif;background:#16141c;color:#eee;"
         "text-align:center;padding-top:80px'><h2>{msg}</h2>"
         "<p>You can close this tab and go back to RS Studio.</p></body></html>")


def login(client_id, save_settings, open_browser=None, timeout=180, log=print):
    """Open Spotify's login page; wait for the answer on 127.0.0.1; keep the
    login. Returns the Spotify display name. Raises SpotifyError."""
    client_id = (client_id or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", client_id):
        raise SpotifyError("that doesn't look like a Client ID (32 letters/numbers from the app's Settings)")
    if open_browser is None:
        import webbrowser
        open_browser = webbrowser.open
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)
    got = {}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path != "/callback":
                self.send_response(404); self.end_headers(); return
            q = urllib.parse.parse_qs(u.query)
            got["code"] = (q.get("code") or [None])[0]
            got["error"] = (q.get("error") or [None])[0]
            got["state"] = (q.get("state") or [None])[0]
            ok = got["code"] and not got["error"]
            page = _PAGE.format(msg="Spotify is connected to RS Studio." if ok
                                else "Spotify wasn't connected.").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *a):
            pass

    try:
        srv = http.server.HTTPServer(("127.0.0.1", REDIRECT_PORT), _Handler)
    except OSError as e:
        raise SpotifyError(f"port {REDIRECT_PORT} on this PC is busy ({e}) - close whatever uses it and try again")
    srv.timeout = 0.5
    try:
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": client_id, "response_type": "code", "redirect_uri": REDIRECT_URI,
            "code_challenge_method": "S256", "code_challenge": challenge, "state": state})
        log("  [spotify] waiting for you to allow RS Studio in the browser…")
        open_browser(url)
        end = time.time() + timeout
        while "state" not in got and time.time() < end:
            srv.handle_request()
    finally:
        srv.server_close()
    if "state" not in got:
        raise SpotifyError("no answer from the Spotify login page (timed out)")
    if got.get("error"):
        raise SpotifyError("Spotify said: " + str(got["error"]).replace("_", " "))
    if got.get("state") != state or not got.get("code"):
        raise SpotifyError("the login answer didn't match - try again")
    tok = _post_form(TOKEN_URL, {"grant_type": "authorization_code", "code": got["code"],
                                 "redirect_uri": REDIRECT_URI, "client_id": client_id,
                                 "code_verifier": verifier})
    _keep(tok, client_id, save_settings)
    name = ""
    try:
        me = _get_json("/me", _tok["access"])
        name = me.get("display_name") or me.get("id") or ""
    except SpotifyError:
        pass
    save_settings({K_CLIENT: client_id, K_USER: name})
    return name


def _keep(tok, client_id, save_settings):
    if not tok.get("access_token"):
        raise SpotifyError("Spotify didn't send a login token")
    with _lock:
        _tok["access"] = tok["access_token"]
        _tok["expires"] = time.time() + float(tok.get("expires_in", 3600)) - 60
        _tok["client"] = client_id
    upd = {K_CLIENT: client_id}
    if tok.get("refresh_token"):
        upd[K_REFRESH] = tok["refresh_token"]
    save_settings(upd)


def logout(save_settings):
    with _lock:
        _tok.update(access=None, expires=0.0, client=None)
    save_settings({K_REFRESH: "", K_USER: ""})


def connected(load_settings):
    st = load_settings()
    return bool(st.get(K_CLIENT) and st.get(K_REFRESH))


def access_token(load_settings, save_settings):
    """A working access token, refreshing the saved login when needed; None
    when Spotify isn't connected."""
    st = load_settings()
    cid, rt = st.get(K_CLIENT), st.get(K_REFRESH)
    if not cid or not rt:
        return None
    with _lock:
        if _tok["access"] and _tok["client"] == cid and time.time() < _tok["expires"]:
            return _tok["access"]
    tok = _post_form(TOKEN_URL, {"grant_type": "refresh_token", "refresh_token": rt, "client_id": cid})
    _keep(tok, cid, save_settings)
    return _tok["access"]


# ── song lookup ─────────────────────────────────────────────────────────────
_VERSION = re.compile(r"\s*[-(\[]\s*(\d{4}\s+)?(remaster(ed)?|re-?master|mono|stereo|single version|"
                      r"album version|radio edit|original mix|deluxe|bonus track)[^)\]]*[)\]]?\s*$", re.I)
_FEAT = re.compile(r"\s*[(\[]\s*(feat\.?|ft\.?|featuring|with)\s[^)\]]*[)\]]", re.I)
_ODD = ("live", "remix", "acoustic", "demo", "instrumental", "karaoke", "cover", "sped up",
        "slowed", "re-recorded", "rerecorded", "commentary")


def _norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def clean_title(s):
    """Spotify's track name without '- 2011 Remaster', '(feat. X)'..."""
    s = _FEAT.sub("", s or "")
    for _ in range(2):
        s = _VERSION.sub("", s)
    return s.strip()


def _core(s):
    """The title without brackets / '- suffix' parts, letters and digits only."""
    s = re.sub(r"\s*[(\[][^)\]]*[)\]]", "", clean_title(s))
    return _norm(re.split(r"\s+[-\u2013]\s+", s)[0]) or _norm(s)


def title_matches(a, b):
    """Same song title? Exact once brackets and '- Remaster' parts are gone, or
    one contains the other and they're of similar length ("Love" isn't
    "Love Me Do")."""
    x, y = _core(a), _core(b)
    if not x or not y:
        return False
    if x == y:
        return True
    return (x in y or y in x) and min(len(x), len(y)) >= 0.6 * max(len(x), len(y))


def _score(item, title, artist):
    name = item.get("name") or ""
    tn, tl = _core(name), _core(title)
    if not tl or not tn or not title_matches(name, title):
        return None                                   # the title has to match
    al = _norm(artist)
    names = [a.get("name", "") for a in item.get("artists") or []]
    artist_ok = bool(al) and any(_norm(n) and (_norm(n) in al or al in _norm(n)) for n in names)
    sc = 2.0 if artist_ok else 1.0
    if tl == tn:
        sc += 0.3
    low = name.lower()
    if any(w in low and w not in title.lower() for w in _ODD):
        sc -= 0.6                                     # live / remix / ... unless asked for
    at = ((item.get("album") or {}).get("album_type") or "").lower()
    sc += {"album": 0.2, "single": 0.1}.get(at, 0.0)
    return sc


def lookup(artist, title, load_settings, save_settings, log=print):
    """{title, artist, album, year, art_url, duration, isrc, url, match_score,
    source} for the best Spotify match, or {} (not connected / no match).
    match_score is 2 when title and artist match, 1 for the title only."""
    artist, title = (artist or "").strip(), (title or "").strip()
    if not title:
        return {}
    try:
        token = access_token(load_settings, save_settings)
    except SpotifyError as e:
        log(f"  [spotify] not used this time: {e}")
        return {}
    if not token:
        return {}
    qt = title.replace('"', " ")
    qa = artist.replace('"', " ")
    queries = [f'track:"{qt}" artist:"{qa}"' if qa else f'track:"{qt}"', f"{qa} {qt}".strip()]
    best = None
    for q in queries:
        try:
            res = _get_json("/search", token, {"q": q, "type": "track", "limit": 10})
        except SpotifyError as e:
            log(f"  [spotify] search failed: {e}")
            return {}
        for item in (res.get("tracks") or {}).get("items") or []:
            sc = _score(item, title, artist)
            if sc is not None and (best is None or sc > best[0]):
                best = (sc, item)
        if best and best[0] >= 2:
            break
    if not best:
        log(f"  [spotify] no match for '{artist} - {title}'")
        return {}
    sc, it = best
    return _info(it, 2 if sc >= 2 else 1)


def track_id(url):
    """The track id in an open.spotify.com/track/... link or spotify:track:... uri."""
    m = re.search(r"(?:open\.spotify\.com/(?:intl-[a-z]+/)?track/|spotify:track:)([A-Za-z0-9]{22})", url or "")
    return m.group(1) if m else None


def track(url, load_settings, save_settings, log=print):
    """Song info for a pasted Spotify track link ({} if not connected / failed)."""
    tid = track_id(url)
    if not tid:
        return {}
    try:
        token = access_token(load_settings, save_settings)
        if not token:
            return {}
        return _info(_get_json(f"/tracks/{tid}", token), 2)
    except SpotifyError as e:
        log(f"  [spotify] couldn't read that link: {e}")
        return {}


def _info(it, score):
    alb = it.get("album") or {}
    imgs = sorted(alb.get("images") or [], key=lambda i: -(i.get("width") or 0))
    album = clean_title(alb.get("name") or "")
    album = re.sub(r"\s*[-(]\s*(Single|EP)\s*\)?\s*$", "", album, flags=re.I).strip()
    return {
        "title": clean_title(it.get("name") or ""),
        "artist": ", ".join(a.get("name", "") for a in (it.get("artists") or [])[:1]),
        "album": album,
        "year": (alb.get("release_date") or "")[:4],
        "art_url": imgs[0]["url"] if imgs else "",
        "duration": (it.get("duration_ms") or 0) / 1000.0,
        "isrc": ((it.get("external_ids") or {}).get("isrc") or ""),
        "url": ((it.get("external_urls") or {}).get("spotify") or ""),
        "match_score": score,
        "source": "Spotify",
    }
