"""glass_ui.py - ClipVault's look for RS Studio's tkinter UI.

* GlassButton - a drop-in replacement for tk.Button that paints ClipVault's
  "glass" buttons: a light sheen on the top half, a brighter top edge, rounded
  corners, and accent-coloured buttons as translucent accent glass. Tk can't do
  gradients, so each look is rendered with Pillow and shown as the button's
  image (text stays real Tk text). Same recipe as ClipVault/ui/theme.py.
* GlassNav - a sidebar item whose selected state is the same glass pill.
* RoundCorners / round_all() - rounded corners and a lit top edge for the
  app's bordered frames (cards, input fields), like ClipVault's cards.
* ThemeCard - a tile of the theme picker (ClipVault's Appearance page).
* style_title_bar() - paints the Windows title bar in the app's own colours so
  it blends into the window ("seamless" top bar, Windows 11; Windows 10 gets
  the dark title bar).

If Pillow is missing everything falls back to plain Tk widgets.
"""
import sys
import weakref
import tkinter as tk
import tkinter.font as tkfont

try:
    from PIL import Image, ImageDraw, ImageTk
    HAS_PIL = True
except Exception:  # pragma: no cover - Pillow is auto-installed by the app
    HAS_PIL = False

# The app points this at its live colour dict (COL) so buttons follow the theme.
palette = lambda: {}  # noqa: E731

WHITE, BLACK = (255, 255, 255), (0, 0, 0)


# ── colour helpers ───────────────────────────────────────────────────────────
def _mix(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _lum(c):
    return (0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]) / 255


def _sat(c):
    hi, lo = max(c), min(c)
    return 0.0 if hi == 0 else (hi - lo) / hi


def _hexstr(c):
    return "#%02x%02x%02x" % c


def _rgb(widget, color, default=(40, 40, 40)):
    """Any Tk colour (name, #rgb, #rrggbb, #rrggbbaa) -> (r, g, b)."""
    if not color:
        return default
    if isinstance(color, str) and color.startswith("#") and len(color) == 9:
        color = color[:7]  # "#1db95433"-style alpha suffix
    try:
        return tuple(v // 257 for v in widget.winfo_rgb(color))
    except Exception:
        return default


# Colours passed in as COL["card2"], COL["accent"]… are remembered by key, so a
# button follows dark/light mode and accent changes instead of keeping the
# colour it was created with.
_BASE_KEYS = ("accent", "accent_hi", "accent2", "ok", "warn", "danger", "card2", "card", "field",
              "surface", "bg", "side", "border_hi", "border", "panel3", "panel2", "panel")
_FG_KEYS = ("fg", "muted", "dim", "accent_hi", "accent", "accent2", "ok", "warn", "danger")


def _key_for(value, keys):
    if not isinstance(value, str):
        return None
    try:
        pal = palette()
    except Exception:
        return None
    v = value.lower()
    for k in keys:
        c = pal.get(k)
        if isinstance(c, str) and c.lower() == v:
            return k
    return None


def _pal(key, fallback):
    try:
        return palette().get(key, fallback)
    except Exception:
        return fallback


# ── rendering ────────────────────────────────────────────────────────────────
def _sheen_stops(base, k=1.0):
    """Neutral glass: the top half catches light, a faint lift at the bottom."""
    return [(0.0, _mix(base, WHITE, .16 * k)), (0.46, _mix(base, WHITE, .06 * k)),
            (0.54, _mix(base, WHITE, .01 * k)), (1.0, _mix(base, WHITE, .035 * k))]


def _accent_stops(base, top=.30):
    """Accent glass: a strong white sheen fading out just past the middle."""
    return [(0.0, _mix(base, WHITE, top)), (0.46, _mix(base, WHITE, top * .27)),
            (0.54, base), (1.0, base)]


def _grad(stops, f):
    for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
        if f <= p1:
            return _mix(c0, c1, 0 if p1 == p0 else (f - p0) / (p1 - p0))
    return stops[-1][1]


_CACHE = {}


def render(w, h, base, page, accent, kind="neutral", state="normal",
           radius=10, scale=3):
    """Return an RGBA PIL image of one glass button (w x h pixels).
    base/page/accent are (r,g,b); kind is "neutral" or "accent"."""
    key = (w, h, base, page, accent, kind, state, radius)
    img = _CACHE.get(key)
    if img is not None:
        return img
    light = _lum(page) > 0.6
    if kind == "accent":
        pri = _mix(page, base, .74)
        stops, edge, top = {
            "normal":   (_accent_stops(pri), .24, .42),
            "hover":    (_accent_stops(_mix(pri, WHITE, .08), .36), .28, .46),
            "pressed":  (_accent_stops(_mix(pri, BLACK, .08), .22), .20, .30),
            "disabled": (_accent_stops(_mix(page, base, .30), .12), .10, .16),
        }[state]
    else:
        sec = _mix(base, accent, .12)
        stops, edge, top = {
            "normal":   (_sheen_stops(sec), .13, .28),
            "hover":    (_sheen_stops(_mix(sec, WHITE, .07), 1.3), .18, .34),
            "pressed":  (_sheen_stops(_mix(sec, BLACK, .10), .6), .13, .20),
            "disabled": (_sheen_stops(_mix(base, WHITE, .03), .4), .06, .08),
        }[state]
    s = scale
    W, H = max(1, w * s), max(1, h * s)
    r = min(radius, h / 2, w / 2) * s
    col = Image.new("RGB", (1, H))
    for y in range(H):
        col.putpixel((0, y), _grad(stops, y / max(1, H - 1)))
    body = col.resize((W, H)).convert("RGBA")
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, W - 1, H - 1), r, fill=255)
    body.putalpha(mask)
    # 1px edge all round, brighter along the top (ClipVault: border-top-color)
    edge_rgb = BLACK if light else WHITE
    if light:
        edge = .16 if state != "disabled" else .08
    ring = Image.new("L", (W, H), 0)
    ImageDraw.Draw(ring).rounded_rectangle((0, 0, W - 1, H - 1), r, outline=255, width=s)
    out = Image.alpha_composite(
        body, Image.merge("RGBA", (*Image.new("RGB", (W, H), edge_rgb).split(),
                                   ring.point(lambda v: int(v * edge)))))
    ramp = Image.linear_gradient("L").resize((W, H)).point(
        lambda v: max(0, 255 - int(v * 2.6)))  # 1 at the top -> 0 by ~40% height
    top_a = Image.composite(ring, Image.new("L", (W, H), 0), ramp).point(lambda v: int(v * top))
    if not light:
        out = Image.alpha_composite(
            out, Image.merge("RGBA", (*Image.new("RGB", (W, H), WHITE).split(), top_a)))
    else:  # light theme: a white inner highlight reads as the same "lit top edge"
        inner = Image.new("L", (W, H), 0)
        ImageDraw.Draw(inner).rounded_rectangle((s, s, W - 1 - s, H - 1 - s), max(0, r - s),
                                                outline=255, width=s)
        inner = Image.composite(inner, Image.new("L", (W, H), 0), ramp).point(lambda v: int(v * .9))
        out = Image.alpha_composite(
            out, Image.merge("RGBA", (*Image.new("RGB", (W, H), WHITE).split(), inner)))
    img = out.resize((w, h), Image.LANCZOS)
    if len(_CACHE) > 600:
        _CACHE.clear()
    _CACHE[key] = img
    return img


_FONTS = {}


def _font(widget, spec):
    key = str(spec)
    f = _FONTS.get(key)
    if f is None:
        try:
            f = tkfont.Font(root=widget, font=spec)
        except Exception:
            f = tkfont.nametofont("TkDefaultFont")
        _FONTS[key] = f
    return f


# ── GlassButton ──────────────────────────────────────────────────────────────
class GlassButton(tk.Button):
    """tk.Button with ClipVault glass. Takes the usual tk.Button options;
    `bg` is the glass colour (a saturated colour such as the accent becomes an
    accent-glass button), `fg` the text colour, padx/pady the padding."""

    _live = weakref.WeakSet()
    _IGNORED = ("relief", "bd", "borderwidth", "highlightthickness", "overrelief",
                "activebackground", "activeforeground", "disabledforeground",
                "highlightbackground", "highlightcolor", "compound")

    def __init__(self, master=None, cnf=None, **kw):
        kw = {**(cnf or {}), **kw}
        self._glass = HAS_PIL and not kw.get("image") and not kw.get("bitmap")
        if not self._glass:
            super().__init__(master, **kw)
            return
        g = self._g = {
            "base": kw.pop("bg", kw.pop("background", None)),
            "fg": kw.pop("fg", kw.pop("foreground", None)),
            "padx": kw.pop("padx", 10), "pady": kw.pop("pady", 5),
            "width": kw.pop("width", None), "height": kw.pop("height", None),
            "state": str(kw.pop("state", "normal")), "command": kw.pop("command", None),
            "cursor": kw.pop("cursor", "hand2"),
        }
        for k in self._IGNORED:
            kw.pop(k, None)
        super().__init__(master, relief="flat", bd=0, highlightthickness=0,
                         padx=0, pady=0, compound="center", command=self._run_command,
                         cursor=g["cursor"] if g["state"] != "disabled" else "arrow", **kw)
        self._hover = self._pressed = False
        self._size = None          # size the current image was rendered at
        self._photos = {}
        self._tv = None
        self._tv_trace = None
        self._watch_var(kw.get("textvariable"))
        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")
        self.bind("<ButtonPress-1>", self._on_press, add="+")
        self.bind("<ButtonRelease-1>", self._on_release, add="+")
        self.bind("<Configure>", self._on_configure, add="+")
        self.bind("<Destroy>", self._on_destroy, add="+")
        g["base_key"] = _key_for(g["base"], _BASE_KEYS)
        g["fg_key"] = _key_for(g["fg"], _FG_KEYS)
        GlassButton._live.add(self)
        g["natural"] = None
        self._resize()

    # -- option handling (keeps the tk.Button API working) --------------------
    def configure(self, cnf=None, **kw):
        if not getattr(self, "_glass", False):
            return super().configure(cnf, **kw)
        if cnf is None and not kw:
            return super().configure()
        if isinstance(cnf, str) and not kw:
            return super().configure(cnf)
        kw = {**(cnf or {}), **kw}
        g = self._g
        resize = restyle = False
        if "bg" in kw or "background" in kw:
            g["base"] = kw.pop("bg", kw.pop("background", None)); restyle = True
            g["base_key"] = _key_for(g["base"], _BASE_KEYS)
        if "fg" in kw or "foreground" in kw:
            g["fg"] = kw.pop("fg", kw.pop("foreground", None)); restyle = True
            g["fg_key"] = _key_for(g["fg"], _FG_KEYS)
        for k in ("padx", "pady", "width", "height"):
            if k in kw:
                g[k] = kw.pop(k); resize = True
        for k in self._IGNORED:
            kw.pop(k, None)
        if "textvariable" in kw:
            self._watch_var(kw["textvariable"])
        if "text" in kw or "font" in kw or "textvariable" in kw:
            resize = True
        if "state" in kw:
            g["state"] = str(kw.pop("state")); restyle = True
            self._hover = self._pressed = False
            kw["cursor"] = g["cursor"] if g["state"] != "disabled" else "arrow"
            super().configure(state="normal")  # clear Tk's own "active" look
        if "cursor" in kw and "state" not in kw:
            g["cursor"] = kw["cursor"]
            if g["state"] == "disabled":
                kw["cursor"] = "arrow"
        if "command" in kw:
            g["command"] = kw.pop("command")
        if kw:
            super().configure(**kw)
        if resize:
            self._resize()
        elif restyle:
            self._paint()

    config = configure

    def __setitem__(self, key, value):
        self.configure({key: value})

    def cget(self, key):
        if getattr(self, "_glass", False):
            if key in ("bg", "background"):
                return self._g["base"] or _pal("card2", "#282828")
            if key in ("fg", "foreground") and self._g["fg"]:
                return self._g["fg"]
            if key in ("padx", "pady", "state"):
                return self._g[key]
        return super().cget(key)

    __getitem__ = cget

    def _run_command(self):
        if self._g["state"] != "disabled" and callable(self._g["command"]):
            return self._g["command"]()

    def invoke(self):
        if not getattr(self, "_glass", False):
            return super().invoke()
        return self._run_command()

    # -- internals -------------------------------------------------------------
    def _watch_var(self, var):
        if self._tv is not None and self._tv_trace:
            try: self._tv.trace_remove("write", self._tv_trace)
            except Exception: pass
        self._tv = self._tv_trace = None
        if isinstance(var, tk.Variable):
            self._tv = var
            self._tv_trace = var.trace_add("write", lambda *_: self.after_idle(self._resize))

    def _on_destroy(self, e):
        if e.widget is self:
            self._watch_var(None)
            self._photos.clear()

    def _text(self):
        if self._tv is not None:
            try: return str(self._tv.get())
            except Exception: pass
        return str(super().cget("text"))

    def _page_rgb(self):
        try:
            return _rgb(self, self.master.cget("bg"))
        except Exception:
            return _rgb(self, _pal("surface", "#121212"))

    def _colors(self):
        g = self._g
        page = self._page_rgb()
        base_c = _pal(g["base_key"], g["base"]) if g.get("base_key") else g["base"]
        base = _rgb(self, base_c or _pal("card2", "#282828"))
        accent = _rgb(self, _pal("accent", "#1db954"))
        kind = "accent" if (_sat(base) > .35 and max(base) > 90) else "neutral"
        fg = (_pal(g["fg_key"], g["fg"]) if g.get("fg_key") else g["fg"]) or _pal("fg", "#ffffff")
        if kind == "accent" and _rgb(self, fg) == WHITE and _lum(base) > .72:
            fg = "#0b0b10"  # very bright accents (lime, toxic green…) get dark text - ClipVault's on_accent rule
        return page, base, accent, kind, fg

    def _resize(self):
        if not self.winfo_exists():
            return
        g = self._g
        f = _font(self, super().cget("font"))
        lines = self._text().split("\n") or [""]
        tw = max(f.measure(l) for l in lines)
        if g["width"]:
            try: tw = max(tw, int(g["width"]) * f.measure("0"))
            except Exception: pass
        th = f.metrics("linespace") * max(1, len(lines))
        if g["height"]:
            try: th = max(th, int(g["height"]) * f.metrics("linespace"))
            except Exception: pass
        try: px, py = int(float(g["padx"])), int(float(g["pady"]))
        except Exception: px, py = 10, 5
        w, h = tw + 2 * px + 6, th + 2 * py + 4
        g["natural"] = (w, h)
        super().configure(width=w, height=h)
        self._paint()

    def _state(self):
        if self._g["state"] == "disabled":
            return "disabled"
        if self._pressed:
            return "pressed"
        return "hover" if self._hover else "normal"

    def _paint(self, size=None):
        if not self.winfo_exists():
            return
        if size is None:
            aw, ah = self.winfo_width(), self.winfo_height()
            size = (aw, ah) if (aw > 1 and ah > 1 and self.winfo_ismapped()) else self._g["natural"]
        if not size:
            return
        page, base, accent, kind, fg = self._colors()
        state = self._state()
        key = (size, page, base, accent, kind, state)
        photo = self._photos.get(key)
        if photo is None:
            if len(self._photos) > 8:
                self._photos.clear()
            photo = ImageTk.PhotoImage(render(size[0], size[1], base, page, accent, kind, state),
                                       master=self)
            self._photos[key] = photo
        self._size = size
        page_hex = _hexstr(page)
        if state == "disabled":  # ClipVault's "faint" text, whatever the button's own colour
            fg = _hexstr(_mix(_rgb(self, _pal("fg", "#ffffff")), page, .6))
        super().configure(image=photo, bg=page_hex, activebackground=page_hex,
                          fg=fg, activeforeground=fg)

    def _on_configure(self, e):
        if (e.width, e.height) != self._size and e.width > 1 and e.height > 1:
            self._paint((e.width, e.height))

    # Returning "break" while disabled stops Tk's own hover/press handling.
    def _on_enter(self, _e=None):
        if self._g["state"] == "disabled":
            return "break"
        self._hover = True; self._paint()

    def _on_leave(self, _e=None):
        self._hover = self._pressed = False; self._paint()
        if self._g["state"] == "disabled":
            return "break"

    def _on_press(self, _e=None):
        if self._g["state"] == "disabled":
            return "break"
        self._pressed = True; self._paint()

    def _on_release(self, _e=None):
        self._pressed = False; self._paint()
        if self._g["state"] == "disabled":
            return "break"

    @classmethod
    def refresh_all(cls):
        """Re-render every button (after a theme / accent change)."""
        for b in list(cls._live):
            try:
                if b.winfo_exists():
                    b._photos.clear(); b._paint()
            except Exception:
                pass


# ── GlassNav: sidebar item with a glass "selected" pill ──────────────────────
class GlassNav(tk.Canvas):
    """Sidebar entry: icon + label. Hover = soft fill, selected = glass pill
    (ClipVault's QPushButton#nav:checked)."""

    _live = weakref.WeakSet()

    def __init__(self, master, icon, text, command, height=36, colors=None):
        self._c = colors or (lambda key: _pal(key, "#888888"))
        super().__init__(master, height=height, highlightthickness=0, bd=0,
                         cursor="hand2", bg=self._c("bg"))
        self._icon, self._label, self._cmd = icon, text, command
        self._selected = self._hover = False
        self._photo = None
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", lambda e: self._set(hover=True))
        self.bind("<Leave>", lambda e: self._set(hover=False))
        self.bind("<Button-1>", lambda e: self._cmd())
        GlassNav._live.add(self)

    def _set(self, hover=None, selected=None):
        if hover is not None: self._hover = hover
        if selected is not None: self._selected = selected
        self._draw()

    def select(self, on=True):
        self._set(selected=bool(on))

    def _draw(self):
        if not self.winfo_exists():
            return
        self.delete("all")
        bg = self._c("bg")
        self.configure(bg=bg)
        w, h = self.winfo_width(), self.winfo_height()
        if w <= 1:
            return
        page = _rgb(self, bg)
        if self._selected and HAS_PIL:
            base = _mix(page, _rgb(self, self._c("accent")), .16)
            img = render(w, h - 2, base, page, _rgb(self, self._c("accent")), "neutral", "normal", radius=9)
            self._photo = ImageTk.PhotoImage(img, master=self)
            self.create_image(0, 1, image=self._photo, anchor="nw")
        elif self._selected or self._hover:
            fill = self._c("card2") if self._selected else self._c("card")
            self.create_rectangle(0, 1, w, h - 1, fill=fill, outline="")
        fg = self._c("fg") if (self._selected or self._hover) else self._c("muted")
        self.create_text(14, h // 2, text=self._icon, anchor="w", fill=self._c("accent_hi"),
                         font=("Segoe UI", 12))
        self.create_text(44, h // 2, text=self._label, anchor="w", fill=fg,
                         font=("Segoe UI Semibold", 10))

    @classmethod
    def refresh_all(cls):
        for n in list(cls._live):
            try: n._draw()
            except Exception: pass


# ── Rounded corners for plain Tk frames ──────────────────────────────────────
def _corner_images(radius, outside, fill, border, top, scale=4):
    """The four anti-aliased radius x radius corners (tl, tr, bl, br) of a
    rounded box: `outside` beyond the curve, `fill` inside, and a 1px ring that
    is `border` coloured, brightening to `top` along the top edge (ClipVault's
    lit top border)."""
    key = ("corners", radius, outside, fill, border, top)
    hit = _CACHE.get(key)
    if hit is not None:
        return hit
    r, s = radius, scale
    W = 2 * r * s
    img = Image.new("RGB", (W, W), outside)
    body = Image.new("L", (W, W), 0)
    ImageDraw.Draw(body).rounded_rectangle((0, 0, W - 1, W - 1), r * s, fill=255)
    img.paste(Image.new("RGB", (W, W), fill), (0, 0), body)
    ring = Image.new("L", (W, W), 0)
    ImageDraw.Draw(ring).rounded_rectangle((0, 0, W - 1, W - 1), r * s, outline=255, width=s)
    col = Image.new("RGB", (1, W))
    for y in range(W):
        col.putpixel((0, y), _mix(top, border, min(1.0, y / (W * 0.5))))
    img.paste(col.resize((W, W)), (0, 0), ring)
    img = img.resize((2 * r, 2 * r), Image.LANCZOS)
    out = (img.crop((0, 0, r, r)), img.crop((r, 0, 2 * r, r)),
           img.crop((0, r, r, 2 * r)), img.crop((r, r, 2 * r, 2 * r)))
    if len(_CACHE) > 600:
        _CACHE.clear()
    _CACHE[key] = out
    return out


class RoundCorners:
    """Rounds a plain tk.Frame that uses highlightthickness=1 as its border:
    four small anti-aliased corner images are laid over its corners, plus a
    brighter 1px top edge (ClipVault's cards and fields). Colours are read from
    the frame itself - its bg, its highlightbackground and its parent's bg - so
    after restyling call refresh(), or RoundCorners.refresh_all() after a theme
    change."""

    _live = weakref.WeakSet()

    def __init__(self, frame, radius=12, top_edge=True):
        self.f, self.r = frame, int(radius)
        self.labels, self._photos = [], []
        spots = (dict(x=0, y=0, anchor="nw"), dict(relx=1.0, y=0, anchor="ne"),
                 dict(rely=1.0, x=0, anchor="sw"), dict(relx=1.0, rely=1.0, anchor="se"))
        for spot in spots:
            lab = tk.Label(frame, bd=0, highlightthickness=0, padx=0, pady=0)
            lab.place(bordermode="outside", width=self.r, height=self.r, **spot)
            self.labels.append(lab)
        self.top = None
        if top_edge and int(frame.cget("highlightthickness") or 0) > 0:
            self.top = tk.Frame(frame, height=1, bd=0, highlightthickness=0)
            self.top.place(bordermode="outside", x=self.r, y=0, relwidth=1.0,
                           width=-2 * self.r, height=1)
        frame._round = self
        RoundCorners._live.add(self)
        frame.bind("<Map>", lambda e: self._raise(), add="+")
        self.refresh()

    def _raise(self):
        try:
            for lab in self.labels:
                lab.lift()
            if self.top is not None:
                self.top.lift()
            # buttons tucked into a field's corner stay on top of the overlay
            for c in self.f.winfo_children():
                if isinstance(c, GlassButton):
                    c.lift()
        except Exception:
            pass

    def refresh(self):
        f = self.f
        try:
            if not f.winfo_exists():
                return
            outside = _rgb(f, f.master.cget("bg"))
            fill = _rgb(f, f.cget("bg"))
            border = _rgb(f, f.cget("highlightbackground"))
        except Exception:
            return
        top = _mix(border, BLACK if _lum(outside) > .6 else WHITE, .14)
        if HAS_PIL:
            self._photos = [ImageTk.PhotoImage(i, master=f)
                            for i in _corner_images(self.r, outside, fill, border, top)]
            for lab, ph in zip(self.labels, self._photos):
                lab.configure(image=ph, bg=_hexstr(outside))
        else:
            for lab in self.labels:
                lab.place_forget()
        if self.top is not None:
            self.top.configure(bg=_hexstr(top))
        self._raise()

    @classmethod
    def refresh_all(cls):
        for rc in list(cls._live):
            try: rc.refresh()
            except Exception: pass


def round_corners(frame, radius=12, top_edge=True):
    """Round `frame`'s corners once (no-op if it already is)."""
    rc = getattr(frame, "_round", None)
    if rc is None:
        rc = RoundCorners(frame, radius, top_edge)
    return rc


def round_all(widget, small=9, large=12):
    """Round every bordered frame (highlightthickness=1) under `widget`:
    fields get the small radius, cards and panels the large one."""
    stack = [widget]
    while stack:
        w = stack.pop()
        try:
            kids = w.winfo_children()
        except Exception:
            continue
        stack.extend(kids)
        try:
            if (w.winfo_class() == "Frame" and int(w.cget("highlightthickness") or 0) == 1
                    and getattr(w, "_round", None) is None):
                big = max(w.winfo_reqheight(), int(w.cget("height") or 0)) > 60
                round_corners(w, large if big else small)
        except Exception:
            pass


# ── Theme picker tile ────────────────────────────────────────────────────────
def _theme_tile(w, h, page, panel, a1, a2, ring, scale=3):
    """ClipVault's theme button: the theme's panel colour with diagonal accent
    and accent2 bands on the right, rounded, with a 2px ring."""
    s = scale
    W, H = w * s, h * s
    img = Image.new("RGB", (W, H), panel)
    d = ImageDraw.Draw(img)
    # ClipVault's diagonal gradient (0,0)->(1,1) in box-relative units, so a
    # stop at t covers x/W + y/H >= 2t: a triangle in the bottom-right corner.
    for t0, c in ((.555, a1), (.785, a2)):
        f = 2 * t0 - 1
        d.polygon([(f * W, H), (W, f * H), (W, H)], fill=c)
    out = Image.new("RGB", (W, H), page)
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, W - 1, H - 1), 12 * s, fill=255)
    out.paste(img, (0, 0), mask)
    rmask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(rmask).rounded_rectangle((0, 0, W - 1, H - 1), 12 * s, outline=255, width=2 * s)
    out.paste(Image.new("RGB", (W, H), ring), (0, 0), rmask)
    return out.resize((w, h), Image.LANCZOS)


class ThemeCard(tk.Canvas):
    """One tile of the theme picker. colors(key) gives the app palette (for the
    page colour and the unselected ring)."""

    _live = weakref.WeakSet()

    def __init__(self, master, label, panel, a1, a2, command, colors, height=64):
        super().__init__(master, height=height, highlightthickness=0, bd=0, cursor="hand2")
        self._label, self._c3 = label, (panel, a1, a2)
        self._cmd, self._colors = command, colors
        self._sel = self._hover = False
        self._photo = None
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", lambda e: self._set(hover=True))
        self.bind("<Leave>", lambda e: self._set(hover=False))
        self.bind("<Button-1>", lambda e: self._cmd())
        ThemeCard._live.add(self)

    def _set(self, hover=None):
        if hover is not None:
            self._hover = hover
        self._draw()

    def select(self, on=True):
        self._sel = bool(on)
        self._draw()

    def _draw(self):
        if not self.winfo_exists():
            return
        page = self._colors("surface")
        self.configure(bg=page)
        w, h = self.winfo_width(), self.winfo_height()
        if w <= 1 or not HAS_PIL:
            return
        border = _rgb(self, self._colors("border"))
        ring = WHITE if self._sel else (_mix(border, WHITE, .25) if self._hover else border)
        panel, a1, a2 = (_rgb(self, c) for c in self._c3)
        self._photo = ImageTk.PhotoImage(
            _theme_tile(w, h, _rgb(self, page), panel, a1, a2, ring), master=self)
        self.delete("all")
        self.create_image(0, 0, image=self._photo, anchor="nw")
        self.create_text(16, h // 2, text=self._label, anchor="w", fill="#ffffff",
                         font=("Segoe UI Semibold", 10))

    @classmethod
    def refresh_all(cls):
        for t in list(cls._live):
            try: t._draw()
            except Exception: pass


# ── ttk widgets: ClipVault's slider knob, check boxes, thin scrollbars ───────
def _aa(draw_fn, w, h, scale=4):
    """Draw at `scale`x with draw_fn(ImageDraw, s) on a transparent RGBA
    canvas and shrink it - cheap anti-aliasing for the small ttk images."""
    big = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(big), scale)
    return big.resize((w, h), Image.LANCZOS)


def _ttk_images(col):
    """PIL images for the themed ttk elements, keyed by element/state."""
    def C(k, d="#808080"):
        return _rgb_hex(col.get(k, d))
    panel, panel3, accent = C("panel", "#14141c"), C("panel3", "#24242c"), C("accent", "#ff7ac8")
    accent2 = C("accent2", "#7fd6ff")
    imgs = {}

    def knob(c_hi, c_lo):
        """Round knob lit from the top-left (ClipVault's radial-gradient knob)."""
        def d(dr, s):
            R, cx = 7 * s, 8 * s
            fx, fy = cx - 2 * s, cx - 2.5 * s
            n = 28
            for i in range(n, 0, -1):
                t = i / n
                r = R * t
                ccx, ccy = fx + (cx - fx) * t, fy + (cx - fy) * t
                dr.ellipse((ccx - r, ccy - r, ccx + r, ccy + r), fill=(*_mix(c_hi, c_lo, t), 255))
            dr.ellipse((cx - R, cx - R, cx + R, cx + R), outline=(0, 0, 0, 64), width=s)
        return _aa(d, 16, 16)
    imgs["knob"] = knob((255, 255, 255), (201, 201, 212))
    imgs["knob_hot"] = knob(_mix(accent2, WHITE, .55), accent2)

    def groove(horizontal):
        w, h = (24, 16) if horizontal else (16, 24)

        def d(dr, s):
            if horizontal:
                dr.rounded_rectangle((0, 6 * s, w * s - 1, 10 * s - 1), 2 * s, fill=(*panel3, 255))
            else:
                dr.rounded_rectangle((6 * s, 0, 10 * s - 1, h * s - 1), 2 * s, fill=(*panel3, 255))
        return _aa(d, w, h)
    imgs["groove_h"], imgs["groove_v"] = groove(True), groove(False)

    def box(checked, hot=False):
        """16px glass check box (accent glass + tick when checked), with an 8px
        clear gap on the right so the label doesn't touch it."""
        def d(dr, s):
            if checked:
                top, bot = _mix(accent, WHITE, .38 if hot else .30), accent
            else:
                base = _mix(panel, WHITE, .10 if hot else .06)
                top, bot = _mix(base, WHITE, .11), base
            sq = Image.new("RGBA", (16 * s, 16 * s))
            sd = ImageDraw.Draw(sq)
            for y in range(16 * s):                  # glass: the top half catches light
                f = y / (16 * s)
                c = top if f < .46 else bot if f > .54 else _mix(top, bot, (f - .46) / .08)
                sd.line((0, y, 16 * s, y), fill=(*c, 255))
            m = Image.new("L", (16 * s, 16 * s), 0)
            ImageDraw.Draw(m).rounded_rectangle((0, 0, 16 * s - 1, 16 * s - 1), 5 * s, fill=255)
            sq.putalpha(m)
            dr._image.paste(sq, (0, 0), sq)
            dr.rounded_rectangle((0, 0, 16 * s - 1, 16 * s - 1), 5 * s,
                                 outline=(255, 255, 255, 70 if checked else 36), width=s)
            if checked:
                tick = (11, 11, 16) if _lum(accent) > .72 else (255, 255, 255)
                dr.line([(4 * s, 8 * s), (7 * s, 11 * s), (12 * s, 5 * s)], fill=(*tick, 255),
                        width=max(1, int(1.8 * s)), joint="curve")
        return _aa(d, 24, 16)
    imgs["check_off"], imgs["check_on"] = box(False), box(True)
    imgs["check_off_hot"], imgs["check_on_hot"] = box(False, True), box(True, True)

    def thumb(vertical, c):
        w, h = (10, 24) if vertical else (24, 10)

        def d(dr, s):
            if vertical:
                dr.rounded_rectangle((2 * s, 0, 8 * s - 1, h * s - 1), 3 * s, fill=(*c, 255))
            else:
                dr.rounded_rectangle((0, 2 * s, w * s - 1, 8 * s - 1), 3 * s, fill=(*c, 255))
        return _aa(d, w, h)
    hot = _mix(panel3, WHITE, .12)
    imgs["thumb_v"], imgs["thumb_v_hot"] = thumb(True, panel3), thumb(True, hot)
    imgs["thumb_h"], imgs["thumb_h_hot"] = thumb(False, panel3), thumb(False, hot)
    return imgs


def _rgb_hex(c):
    c = c.lstrip("#")[:6]
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def style_ttk(root, style, col):
    """Give ttk's sliders, check boxes, scrollbars and combo boxes ClipVault's
    look (thin groove + round knob, glass check box, slim rounded scrollbar).
    Safe to call again after a theme change: the images are updated in place."""
    if not HAS_PIL:
        return
    try:
        imgs = _ttk_images(col)
    except Exception:
        return
    store = getattr(root, "_glass_ttk", None)
    if store is not None:                      # theme change: repaint in place
        for k, ph in store.items():
            try: ph.paste(imgs[k])
            except Exception: pass
    else:
        store = root._glass_ttk = {k: ImageTk.PhotoImage(v, master=root) for k, v in imgs.items()}
        try:
            E = style.element_create
            E("Glass.Horizontal.Scale.trough", "image", store["groove_h"], border=(6, 0), sticky="ew")
            E("Glass.Vertical.Scale.trough", "image", store["groove_v"], border=(0, 6), sticky="ns")
            for o in ("Horizontal", "Vertical"):
                E(f"Glass.{o}.Scale.slider", "image", store["knob"],
                  ("active", store["knob_hot"]), ("pressed", store["knob_hot"]))
            E("Glass.Checkbutton.indicator", "image", store["check_off"],
              ("selected active", store["check_on_hot"]), ("selected", store["check_on"]),
              ("active", store["check_off_hot"]))
            E("Glass.Vertical.Scrollbar.thumb", "image", store["thumb_v"],
              ("active", store["thumb_v_hot"]), ("pressed", store["thumb_v_hot"]),
              border=(0, 5), sticky="nswe")
            E("Glass.Horizontal.Scrollbar.thumb", "image", store["thumb_h"],
              ("active", store["thumb_h_hot"]), ("pressed", store["thumb_h_hot"]),
              border=(5, 0), sticky="nswe")
            style.layout("Horizontal.TScale", [("Glass.Horizontal.Scale.trough", {
                "sticky": "ew", "children": [("Glass.Horizontal.Scale.slider", {"side": "left", "sticky": ""})]})])
            style.layout("Vertical.TScale", [("Glass.Vertical.Scale.trough", {
                "sticky": "ns", "children": [("Glass.Vertical.Scale.slider", {"side": "top", "sticky": ""})]})])
            style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
                ("Glass.Checkbutton.indicator", {"side": "left", "sticky": ""}),
                ("Checkbutton.focus", {"side": "left", "sticky": "w",
                                       "children": [("Checkbutton.label", {"sticky": "nswe"})]})]})])
            style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {
                "sticky": "ns", "children": [("Glass.Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
            style.layout("Horizontal.TScrollbar", [("Horizontal.Scrollbar.trough", {
                "sticky": "ew", "children": [("Glass.Horizontal.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        except Exception:
            pass                                  # keep the plain clam look
    bg = col.get("surface", "#0b0b10")
    field, border = col.get("field", "#1b1b23"), col.get("border", "#25252d")
    for o in ("Vertical", "Horizontal"):
        style.configure(f"{o}.TScrollbar", troughcolor=bg, background=bg, bordercolor=bg,
                        lightcolor=bg, darkcolor=bg, gripcount=0)
        # the slider's groove image is transparent around the line: show the page
        style.configure(f"{o}.TScale", background=bg, troughcolor=bg, lightcolor=bg, darkcolor=bg,
                        bordercolor=bg)
        style.map(f"{o}.TScale", background=[("active", bg), ("disabled", bg)])
    style.configure("TCombobox", fieldbackground=field, background=field, foreground=col.get("fg"),
                    bordercolor=border, lightcolor=field, darkcolor=field,
                    arrowcolor=col.get("muted"), padding=(8, 4))
    style.map("TCombobox", fieldbackground=[("readonly", field)], background=[("active", field)],
              bordercolor=[("focus", col.get("accent")), ("hover", _hexstr(_mix(
                  _rgb_hex(border), WHITE, .12)))],
              selectbackground=[("readonly", field)], selectforeground=[("readonly", col.get("fg"))],
              arrowcolor=[("active", col.get("fg"))])


# ── seamless title bar ───────────────────────────────────────────────────────
def style_title_bar(win, bg, fg):
    """Paint the native Windows title bar of a Tk/Toplevel window in the app's
    colours (Windows 11). Windows 10 gets the dark/light title bar only."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        hwnd = ctypes.c_void_p(hwnd)
        dwm = ctypes.windll.dwmapi
        bg_rgb, fg_rgb = _rgb(win, bg, BLACK), _rgb(win, fg, WHITE)

        def colorref(c):
            return c[0] | (c[1] << 8) | (c[2] << 16)
        dark = ctypes.c_int(1 if _lum(bg_rgb) < 0.5 else 0)
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE (19 on Windows 10 before 20H1)
        if dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), 4) != 0:
            dwm.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(dark), 4)
        # 35 = caption colour, 34 = border colour, 36 = caption text (Windows 11)
        for attr, c in ((35, bg_rgb), (34, bg_rgb), (36, fg_rgb)):
            v = ctypes.c_uint(colorref(c))
            dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), 4)
        # make Windows repaint the frame now instead of on the next resize
        ctypes.windll.user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020)
    except Exception:
        pass


def style_all_windows(root, bg, fg):
    """Theme the root window's title bar now, and every Toplevel the moment it
    first appears (call again after a theme change to restyle open windows)."""
    def _style(w):
        try:
            if not w.wm_overrideredirect():
                style_title_bar(w, bg(), fg())
        except Exception:
            pass

    def _on_map(e):
        w = e.widget
        if isinstance(w, (tk.Tk, tk.Toplevel)) and not getattr(w, "_glass_titled", False):
            w._glass_titled = True
            _style(w)
    if not getattr(root, "_glass_bound", False):
        root._glass_bound = True
        root.bind_class("Toplevel", "<Map>", _on_map, add="+")
    _style(root)
    for w in root.winfo_children():
        if isinstance(w, tk.Toplevel):
            _style(w)
