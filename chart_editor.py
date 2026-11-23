"""Chart Editor page for RS Studio.

RS Studio makes a number of choices for a tab on its own - where the song's
sections are and what they're called, and how to correct mistakes in the tab
that would make the chart unplayable. This page lists those choices for the
loaded tab and is the place to overrule them:

  * Sections: change a name, move a section to another bar, add or remove
    one. Saved as "sections": [[bar, name], ...] in the tab's project file
    ('<tab name>.rsstudio.json'); "Back to automatic" drops them again.
  * Notes: every correction made to the tab - what the note check heard in
    the recording (notecheck.py) and chords no hand can hold - with a tick
    box. Unticked changes are saved as "fixes_off": [id, ...]; suggestions
    (less certain, off until ticked) as "fixes_on": [id, ...].

build_editor_tab(page, ctx) builds the page (same pattern as
tone_designer.build_tone_tab) and returns an object with refresh() and
scroll(delta) for the app to call.
"""
import threading
from types import SimpleNamespace


def _mmss(t):
    try:
        t = max(0.0, float(t))
    except (TypeError, ValueError):
        return "-"
    return f"{int(t) // 60}:{int(t) % 60:02d}"


def build_editor_tab(page, ctx):
    tk, ttk, COL, styled = ctx["tk"], ctx["ttk"], ctx["COL"], ctx["styled"]
    make_card, page_header, Button = ctx["make_card"], ctx["page_header"], ctx["GlassButton"]
    root = ctx["root"]
    names = list(ctx["section_names"])
    log = ctx.get("log") or (lambda *_a: None)

    page_header(page, "Chart Editor")
    wrap = styled(tk.Frame(page), bg="surface")
    wrap.pack(fill="both", expand=True)
    canvas = styled(tk.Canvas(wrap, highlightthickness=0, bd=0), bg="surface")
    vsb = ttk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=vsb.set)
    canvas.pack(side="left", fill="both", expand=True)
    vsb.pack(side="right", fill="y")
    inner = styled(tk.Frame(canvas), bg="surface")
    win = canvas.create_window((0, 0), window=inner, anchor="nw")
    inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=(0, 0, e.width, e.height)))
    canvas.bind("<Configure>", lambda e: canvas.itemconfig(win, width=e.width))
    body = styled(tk.Frame(inner), bg="surface")
    body.pack(fill="both", expand=True, padx=40, pady=24)

    styled(tk.Label(body, justify="left", anchor="w", wraplength=900, font=("Segoe UI", 10),
                    text="RS Studio works these out for you. Anything you change here is used for every "
                         "build of this tab and is saved next to it, so it's still there next time."),
           fg="muted", bg="surface").pack(fill="x", pady=(0, 14))

    st = {"rows": [], "bars": 0, "bar_starts": [], "pad": 0.0, "fixes": [], "auto": None, "by_hand": False,
          "key": None, "busy": False, "dirty": False, "loading": False}
    status_var = tk.StringVar(value="Load a tab on the Main page to see its sections.")

    # ── top bar: status + save ────────────────────────────────────────────
    bar = styled(tk.Frame(body), bg="surface")
    bar.pack(fill="x", pady=(0, 14))
    status_lbl = styled(tk.Label(bar, textvariable=status_var, anchor="w", justify="left", wraplength=560,
                                 font=("Segoe UI", 10)), fg="fg", bg="surface")
    status_lbl.pack(side="left", fill="x", expand=True)
    btn_save = Button(bar, text="Save changes", font=("Segoe UI Semibold", 10), padx=16, pady=6,
                      command=lambda: _save(), bg=COL["accent"], fg=COL.get("on_accent", "#ffffff"))
    btn_save.pack(side="right")
    btn_reload = Button(bar, text="Reload", font=("Segoe UI", 10), padx=14, pady=6,
                        command=lambda: _reload(force=True), bg=COL["card2"], fg=COL["fg"])
    btn_reload.pack(side="right", padx=(0, 8))

    # ── sections ──────────────────────────────────────────────────────────
    sec = make_card(body, "Sections",
                    "The parts of the song (Rocksmith's Riff Repeater and section list). "
                    "The bar is the bar number in Guitar Pro; the time is where it falls in the audio.")
    src_var = tk.StringVar(value="")
    styled(tk.Label(sec, textvariable=src_var, anchor="w", justify="left", wraplength=860,
                    font=("Segoe UI", 9)), fg="accent_hi", bg="card").pack(fill="x", pady=(2, 8))
    head = styled(tk.Frame(sec), bg="card")
    head.pack(fill="x")
    for txt, w, px in (("Bar", 9, 14), ("Time in song", 11, 14), ("Section", 18, 0)):
        styled(tk.Label(head, text=txt, width=w, anchor="w", font=("Segoe UI Semibold", 9)),
               fg="dim", bg="card").pack(side="left", padx=(0, px))
    table = styled(tk.Frame(sec), bg="card")
    table.pack(fill="x", pady=(4, 8))
    sec_btns = styled(tk.Frame(sec), bg="card")
    sec_btns.pack(fill="x")
    Button(sec_btns, text="+  Add section", font=("Segoe UI", 9), padx=12, pady=4,
           command=lambda: _add_row(), bg=COL["card2"], fg=COL["fg"]).pack(side="left")
    Button(sec_btns, text="Back to automatic", font=("Segoe UI", 9), padx=12, pady=4,
           command=lambda: _back_to_auto(), bg=COL["card2"], fg=COL["fg"]).pack(side="left", padx=8)
    styled(tk.Label(sec, justify="left", anchor="w", wraplength=860, font=("Segoe UI", 9),
                    text="Each part still gets its own extras on top of this list: a solo on the lead part is "
                         "cut into a section every 2 measures, and bars a part doesn't play become \"noguitar\"."),
           fg="muted", bg="card").pack(fill="x", pady=(10, 0))

    # ── automatic fixes ───────────────────────────────────────────────────
    fx = make_card(body, "Notes", "The tab checked against the recording.")
    styled(tk.Label(fx, justify="left", anchor="w", wraplength=860, font=("Segoe UI", 9),
                    text="RS Studio listens to the bass and the guitars in the recording on their own and corrects "
                         "the tab where they clearly play something else. Untick a change to keep the tab as "
                         "written; tick a suggestion to use it."),
           fg="muted", bg="card").pack(fill="x", pady=(0, 6))
    note_row = styled(tk.Frame(fx), bg="card")
    note_row.pack(fill="x", pady=(2, 8))
    note_var = tk.StringVar(value="")
    styled(tk.Label(note_row, textvariable=note_var, anchor="w", justify="left", wraplength=560,
                    font=("Segoe UI", 9)), fg="accent_hi", bg="card").pack(side="left", fill="x", expand=True)
    note_btn = Button(note_row, text="Check the notes", font=("Segoe UI", 9), padx=12, pady=4,
                      command=lambda: _note_go(), bg=COL["card2"], fg=COL["fg"])
    fix_box = styled(tk.Frame(fx), bg="card")
    fix_box.pack(fill="x", pady=(4, 0))

    # ── helpers ───────────────────────────────────────────────────────────
    def _mark_dirty(*_a):
        if st["loading"]:
            return
        st["dirty"] = True
        status_var.set("You have changes that aren't saved yet.")

    def _bar_time(b):
        bs = st["bar_starts"]
        return _mmss(bs[b - 1] - st["pad"]) if 1 <= b <= len(bs) else "-"

    def _row_bar(r):
        try:
            return int(str(r["bar"].get()).strip())
        except (TypeError, ValueError):
            return None

    def _row_changed(r):
        b = _row_bar(r)
        ok = b is not None and 1 <= b <= max(1, st["bars"])
        r["time"].configure(text=_bar_time(b) if ok else "?")
        _mark_dirty()

    def _make_row(bar_no, name):
        f = styled(tk.Frame(table), bg="card")
        f.pack(fill="x", pady=1)
        r = {"frame": f, "bar": tk.StringVar(value=str(bar_no)), "name": tk.StringVar(value=name)}
        e = styled(tk.Entry(f, textvariable=r["bar"], width=7, relief="flat", bd=4, highlightthickness=1,
                            font=("Segoe UI", 10)), bg="field", fg="fg", insertbackground="accent_hi",
                   highlightbackground="border")
        e.pack(side="left", padx=(0, 14))
        r["time"] = styled(tk.Label(f, text=_bar_time(bar_no), width=9, anchor="w", font=("Segoe UI", 10)),
                           fg="muted", bg="card")
        r["time"].pack(side="left", padx=(0, 14))
        cb = ttk.Combobox(f, textvariable=r["name"], values=names, state="readonly", width=18,
                          font=("Segoe UI", 10))
        cb.pack(side="left")
        cb.bind("<MouseWheel>", lambda _e: "break")     # scrolling the page mustn't change a name
        Button(f, text="✕", font=("Segoe UI", 8), padx=7, pady=1, command=lambda: _del_row(r),
               bg=COL["card2"], fg=COL["fg"]).pack(side="left", padx=10)
        r["bar"].trace_add("write", lambda *_a: _row_changed(r))
        r["name"].trace_add("write", _mark_dirty)
        st["rows"].append(r)
        return r

    def _del_row(r):
        if len(st["rows"]) <= 1:
            return
        st["rows"].remove(r)
        r["frame"].destroy()
        _mark_dirty()

    def _add_row():
        if not st["bars"]:
            return
        last = max([b for b in (_row_bar(r) for r in st["rows"]) if b] or [1])
        _make_row(min(st["bars"], last + 4), "verse")
        _mark_dirty()
        root.after(50, lambda: canvas.yview_moveto(1.0) if not st["fixes"] else None)

    def _current_sections():
        """([(bar, name)] sorted, error text or None)"""
        out = {}
        for r in st["rows"]:
            b = _row_bar(r)
            if b is None or not (1 <= b <= st["bars"]):
                return None, f"A bar number must be between 1 and {st['bars']}."
            if b in out:
                return None, f"Bar {b} is listed twice."
            out[b] = r["name"].get().strip().lower() or "riff"
        return sorted(out.items()), None

    def _fill(data):
        st["loading"] = True
        try:
            for r in st["rows"]:
                r["frame"].destroy()
            st["rows"] = []
            for w in fix_box.winfo_children():
                w.destroy()
            st["bars"] = int(data.get("bars") or 0)
            st["bar_starts"] = list(data.get("bar_starts") or [])
            st["pad"] = float(data.get("pad") or 0.0)
            st["by_hand"] = bool(data.get("by_hand"))
            st["notes"] = data.get("notes")
            secs = [(int(b), str(n)) for b, _t, n in data.get("sections") or []]
            seen = set()
            for b, n in secs:
                if b in seen:
                    continue
                seen.add(b)
                _make_row(b, n)
            st["auto"] = None if st["by_hand"] else sorted((b, n) for b, n in secs if True)
            mk = int(data.get("markers") or 0)
            if st["by_hand"]:
                src_var.set("Set by you. \"Back to automatic\" drops your sections and lets RS Studio decide again.")
            elif mk >= 3:
                src_var.set(f"From the tab's {mk} section markers. Long sections are cut into practice-size "
                            "pieces with the same name.")
            else:
                src_var.set("Worked out from the music, because this tab has no section markers. Check them "
                            "against the song - this is the first thing a CustomsForge reviewer looks at.")
            st["fixes"] = []
            fixes = sorted(data.get("fixes") or [], key=lambda f: (not f.get("sure", True), f.get("time") or 0.0))
            if not fixes:
                styled(tk.Label(fix_box, text="Nothing in this tab needed changing.", anchor="w",
                                font=("Segoe UI", 10)), fg="muted", bg="card").pack(fill="x")
            shown_head = set()
            for f in fixes:
                sure = bool(f.get("sure", True))
                if sure not in shown_head:
                    shown_head.add(sure)
                    n_kind = sum(1 for x in fixes if bool(x.get("sure", True)) == sure)
                    styled(tk.Label(fix_box, anchor="w", font=("Segoe UI Semibold", 9),
                                    text=(f"CHANGES MADE ({n_kind})" if sure else
                                          f"SUGGESTIONS ({n_kind}) - likely, but check them by ear before ticking")),
                           fg="dim", bg="card").pack(fill="x", pady=((0 if len(shown_head) == 1 else 12), 4))
                v = tk.BooleanVar(value=bool(f.get("on", sure)))
                row = styled(tk.Frame(fix_box), bg="card")
                row.pack(fill="x", pady=2)
                ttk.Checkbutton(row, variable=v, style="TCheckbutton", command=_mark_dirty).pack(side="left", anchor="n")
                styled(tk.Label(row, justify="left", anchor="w", wraplength=800, font=("Segoe UI", 10),
                                text=f"{f.get('part', '')}, bar {f.get('bar', '?')} ({_mmss((f.get('time') or 0.0) - st['pad'])}): "
                                     f"{f.get('text', '')}"),
                       fg="fg", bg="card").pack(side="left", fill="x", expand=True, padx=(6, 0))
                st["fixes"].append((f.get("id"), v, sure))
            _note_line()
            st["dirty"] = False
        finally:
            st["loading"] = False
        try:
            ctx["refresh_theme"]()
        except Exception:
            pass

    def _reload(force=False):
        key = ctx["tab_key"]()
        if not key:
            status_var.set("Load a tab on the Main page to see its sections.")
            return
        if st["busy"]:
            return
        if st["dirty"] and not force and key == st["key"]:
            return
        st["busy"] = True
        status_var.set("Reading the tab…")

        def work():
            try:
                data = ctx["compute"]()
                err = None
            except Exception as e:                      # noqa: BLE001
                data, err = None, str(e)

            def done():
                st["busy"] = False
                if err or not data:
                    status_var.set(f"Couldn't read the tab: {err or 'no parts to chart'}")
                    return
                st["key"] = key
                _fill(data)
                n_fix = sum(1 for _i, v, _s in st["fixes"] if v.get())
                status_var.set(f"{len(st['rows'])} sections, {n_fix} automatic "
                               f"fix{'es' if n_fix != 1 else ''} in use.")
            root.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    def _save():
        if st["busy"] or not st["key"]:
            return
        secs, err = _current_sections()
        if err:
            status_var.set(err)
            return
        # sections nobody changed stay automatic, so they keep following the tab
        if not st["by_hand"] and st["auto"] is not None and secs == st["auto"]:
            secs = None
        off = [i for i, v, sure in st["fixes"] if i and sure and not v.get()]
        on = [i for i, v, sure in st["fixes"] if i and not sure and v.get()]
        try:
            where = ctx["save_overrides"]([[b, n] for b, n in secs] if secs is not None else None, off, on)
        except Exception as e:                          # noqa: BLE001
            status_var.set(f"Couldn't save: {e}")
            return
        st["dirty"] = False
        log(f"  [editor] saved to {where}: " + (f"{len(secs)} sections set by hand" if secs is not None
                                                 else "automatic sections")
            + (f", {len(off)} automatic fix(es) switched off" if off else ""))
        _reload(force=True)

    def _back_to_auto():
        if st["busy"] or not st["key"]:
            return
        off = [i for i, v, sure in st["fixes"] if i and sure and not v.get()]
        on = [i for i, v, sure in st["fixes"] if i and not sure and v.get()]
        try:
            ctx["save_overrides"](None, off, on)
        except Exception as e:                          # noqa: BLE001
            status_var.set(f"Couldn't save: {e}")
            return
        st["dirty"] = False
        _reload(force=True)

    def _note_line():
        """The note check's state and its button."""
        try:
            state, text, label = ctx["note_state"]()
        except Exception as e:                          # noqa: BLE001
            state, text, label = "off", f"Note check unavailable: {e}", None
        if st.get("note_busy"):
            return
        note_var.set(text)
        if label:
            note_btn.configure(text=label)
            if not note_btn.winfo_ismapped():
                note_btn.pack(side="right")
        elif note_btn.winfo_ismapped():
            note_btn.pack_forget()

    def _note_go():
        if st.get("note_busy") or st["busy"]:
            return
        st["note_busy"] = True
        note_var.set("Listening to the recording… the first time for a song takes a few minutes "
                     "(progress is on the Log page). You can keep working.")
        if note_btn.winfo_ismapped():
            note_btn.pack_forget()

        def done():
            st["note_busy"] = False
            _reload(force=True)
        ctx["note_run"](done)

    def refresh():
        """Called when the page is shown."""
        key = ctx["tab_key"]()
        if key != st["key"] or not st["rows"] or (st.get("notes") != "done" and not st["dirty"]):
            st["dirty"] = False
            _reload(force=True)
        else:
            _note_line()

    def scroll(delta):
        try:
            if canvas.yview() == (0.0, 1.0):
                return
            canvas.yview_scroll(int(-1 * (delta / 120)), "units")
        except Exception:
            pass

    return SimpleNamespace(refresh=refresh, scroll=scroll, reload=lambda: _reload(force=True), state=st,
                           save=_save, listen=_note_go)
