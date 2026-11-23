"""Convert old Guitar Pro formats (.gp3/.gp4/.gp5/.gpx) to a GP7/8 .gp (gpif zip)
that gp2rs can read, using PyGuitarPro."""
import zipfile, html

_NV = {1:"Whole",2:"Half",4:"Quarter",8:"Eighth",16:"16th",32:"32nd",64:"64th",128:"128th"}

def _esc(s): return html.escape(str(s), quote=True)

def convert_song(song, out_path):
    ids = {"bar":0,"voice":0,"beat":0,"note":0,"rhythm":0}
    def nid(k):
        ids[k]+=1; return ids[k]

    tracks_xml=[]; masterbars=[]; bars=[]; voices=[]; beats=[]; notes=[]; rhythms=[]
    nmeasures = max((len(t.measures) for t in song.tracks), default=0)

    # per (track, measure) -> bar id
    bar_grid = {}
    for ti, tr in enumerate(song.tracks):
        for mi in range(nmeasures):
            bar_grid[(ti,mi)] = nid("bar")

    # build bars/voices/beats/notes
    for ti, tr in enumerate(song.tracks):
        hopo_open = set()   # (voice, string) whose next note is hammered / pulled
        for mi in range(nmeasures):
            bid = bar_grid[(ti,mi)]
            meas = tr.measures[mi] if mi < len(tr.measures) else None
            vids=[]
            vlist = meas.voices if meas else []
            any_voice=False
            for vi, vc in enumerate(vlist):
                if not vc.beats:
                    continue
                any_voice=True
                vid=nid("voice"); vids.append(vid)
                beids=[]
                for be in vc.beats:
                    beid=nid("beat")
                    # rhythm
                    d=be.duration
                    nv=_NV.get(d.value,"Quarter")
                    dots=""
                    if getattr(d,"isDoubleDotted",False): dots='<AugmentationDot count="2"/>'
                    elif getattr(d,"isDotted",False): dots='<AugmentationDot count="1"/>'
                    tup=""
                    tp=getattr(d,"tuplet",None)
                    if tp and getattr(tp,"enters",1)!=getattr(tp,"times",1):
                        tup='<PrimaryTuplet num="%d" den="%d"/>'%(tp.enters,tp.times)
                    rid=nid("rhythm")
                    rhythms.append('<Rhythm id="%d"><NoteValue>%s</NoteValue>%s%s</Rhythm>'%(rid,nv,dots,tup))
                    # notes
                    nids=[]
                    nstrings=len(tr.strings)
                    # tapping / slap / pop are beat-wide in .gp5
                    _slap=getattr(getattr(be,"effect",None),"slapEffect",None)
                    _slapn=getattr(_slap,"name","") if _slap is not None else ""
                    _beat_vib=bool(getattr(getattr(be,"effect",None),"vibrato",False))
                    _trem=False
                    for nt in (be.notes or []):
                        gpif_string = nstrings - nt.string  # 0 = lowest
                        props=['<Property name="String"><String>%d</String></Property>'%gpif_string,
                               '<Property name="Fret"><Fret>%d</Fret></Property>'%nt.value]
                        eff=getattr(nt,"effect",None)
                        extra=""
                        if eff is not None:
                            if getattr(eff,"palmMute",False): props.append('<Property name="PalmMuted"><Enable/></Property>')
                            if (vi,gpif_string) in hopo_open:
                                props.append('<Property name="HopoDestination"><Enable/></Property>')
                                hopo_open.discard((vi,gpif_string))
                            if getattr(eff,"hammer",False):
                                props.append('<Property name="HopoOrigin"><Enable/></Property>')
                                hopo_open.add((vi,gpif_string))
                            if getattr(eff,"vibrato",False) or _beat_vib: extra+='<Vibrato>Slight</Vibrato>'
                            if _slapn=="tapping": props.append('<Property name="Tapped"><Enable/></Property>')
                            if getattr(eff,"tremoloPicking",None) is not None: _trem=True
                            h=getattr(eff,"harmonic",None)
                            if h is not None and getattr(h,"type",0):
                                ht="Natural" if h.__class__.__name__=="NaturalHarmonic" else "Pinch"
                                props.append('<Property name="HarmonicType"><HType>%s</HType></Property>'%ht)
                            sl=getattr(eff,"slides",None)
                            if sl:
                                flags=0
                                for s in sl:
                                    sn=s.name if hasattr(s,"name") else str(s)
                                    if "shiftSlideTo" in sn: flags|=0b01
                                    elif "legatoSlideTo" in sn: flags|=0b10
                                    elif "outDownwards" in sn: flags|=0b0100
                                    elif "outUpwards" in sn: flags|=0b1000
                                if flags: props.append('<Property name="Slide"><Flags>%d</Flags></Property>'%flags)
                            b_=getattr(eff,"bend",None)
                            if b_ is not None and getattr(b_,"points",None):
                                # PyGuitarPro: position 0..12, value in quarter-tones
                                # (4 = full step). gpif: offset 0..100, value 100 = full
                                # step. The old code wrote the raw quarter-tone count
                                # (e.g. 4) as the gpif value, which gp2rs read as
                                # 0.08 semitones and rounded away - every bend from a
                                # .gp3/.gp4/.gp5 was silently dropped.
                                pts=sorted(b_.points, key=lambda q: q.position)
                                if any(q.value for q in pts):
                                    def _o(q): return q.position*100.0/12
                                    def _v(q): return q.value*25.0
                                    peak=max(q.value for q in pts)
                                    pk=[q for q in pts if q.value==peak]
                                    props.append('<Property name="Bended"><Enable/></Property>')
                                    for nm,val in (("BendOriginOffset",_o(pts[0])),("BendOriginValue",_v(pts[0])),
                                                   ("BendMiddleOffset1",_o(pk[0])),("BendMiddleOffset2",_o(pk[-1])),
                                                   ("BendMiddleValue",_v(pk[0])),
                                                   ("BendDestinationOffset",_o(pts[-1])),("BendDestinationValue",_v(pts[-1]))):
                                        props.append('<Property name="%s"><Float>%g</Float></Property>'%(nm,val))
                            if getattr(eff,"accentuatedNote",False) or getattr(eff,"heavyAccentuatedNote",False):
                                extra+='<Accent>8</Accent>'
                        nty=getattr(nt,"type",None)
                        tyname=nty.name if nty is not None and hasattr(nty,"name") else ""
                        if tyname=="dead": props.append('<Property name="Muted"><Enable/></Property>')
                        tie='<Tie destination="true"/>' if tyname=="tie" else ""
                        nidv=nid("note")
                        notes.append('<Note id="%d"><Properties>%s</Properties>%s%s</Note>'%(nidv,"".join(props),tie,extra))
                        nids.append(str(nidv))
                    bprops=""
                    if _slapn=="slapping": bprops='<Properties><Property name="Slapped"><Enable/></Property></Properties>'
                    elif _slapn=="popping": bprops='<Properties><Property name="Popped"><Enable/></Property></Properties>'
                    btrem='<Tremolo>1/8</Tremolo>' if _trem else ""
                    beats.append('<Beat id="%d"><Rhythm ref="%d"/>%s<Notes>%s</Notes>%s</Beat>'%(beid,rid,btrem," ".join(nids),bprops))
                    beids.append(str(beid))
                voices.append('<Voice id="%d"><Beats>%s</Beats></Voice>'%(vid," ".join(beids)))
            if not any_voice:
                vid=nid("voice"); vids.append(vid)
                voices.append('<Voice id="%d"><Beats></Beats></Voice>'%vid)
            bars.append('<Bar id="%d"><Voices>%s</Voices></Bar>'%(bid," ".join(str(v) for v in vids)))

    # masterbars (time sig + section markers from track 0)
    t0 = song.tracks[0]
    for mi in range(nmeasures):
        hdr = t0.measures[mi].header if mi < len(t0.measures) else None
        ts = "4/4"
        sect=""
        if hdr is not None:
            ts="%d/%d"%(hdr.timeSignature.numerator, hdr.timeSignature.denominator.value)
            mk=getattr(hdr,"marker",None)
            if mk and getattr(mk,"title",None): sect='<Section><Text>%s</Text></Section>'%_esc(mk.title)
            # repeat signs, 1st/2nd endings and D.C./D.S./coda/fine marks,
            # so the converter plays the song in the right order
            rc=getattr(hdr,"repeatClose",-1)
            if getattr(hdr,"isRepeatOpen",False) or rc>-1:
                sect+='<Repeat start="%s" end="%s" count="%d"/>'%(
                    "true" if hdr.isRepeatOpen else "false",
                    "true" if rc>-1 else "false", rc+1 if rc>-1 else 0)
            alt=getattr(hdr,"repeatAlternative",0) or 0
            if alt:
                sect+='<AlternateEndings>%s</AlternateEndings>'%" ".join(str(k+1) for k in range(8) if alt>>k&1)
            dirs=""
            for attr,tag in (("direction","Target"),("fromDirection","Jump")):
                sign=getattr(hdr,attr,None)
                if sign is not None and getattr(sign,"name",""):
                    dirs+='<%s>%s</%s>'%(tag,sign.name.title().replace(" ",""),tag)
            if dirs: sect+='<Directions>%s</Directions>'%dirs
        ref=" ".join(str(bar_grid[(ti,mi)]) for ti in range(len(song.tracks)))
        masterbars.append('<MasterBar><Time>%s</Time>%s<Bars>%s</Bars></MasterBar>'%(ts,sect,ref))

    # tracks
    for ti, tr in enumerate(song.tracks):
        pitches=" ".join(str(s.value) for s in reversed(tr.strings))
        cap=getattr(tr,"capo",0) or 0
        # the Guitar Pro instrument (e.g. 27 clean / 29 overdrive / 30 distortion
        # guitar) - a hint for the automatic tone - and the drum channel
        try:
            prog = int(tr.channel.instrument)
        except Exception:
            prog = -1
        midi = ('<GeneralMidi><Program>%d</Program></GeneralMidi>' % prog) if prog >= 0 else ''
        if getattr(tr, "isPercussionTrack", False):
            midi += '<MidiConnection><Channel>9</Channel></MidiConnection>'
        tracks_xml.append(
            '<Track id="%d"><Name>%s</Name>%s<Properties>'
            '<Property name="Tuning"><Pitches>%s</Pitches></Property>'
            '<Property name="CapoFret"><Fret>%d</Fret></Property>'
            '</Properties></Track>'%(ti,_esc(tr.name or "Track %d"%ti),midi,pitches,cap))

    # tempo - a source .gp/.gp5 can carry MID-SONG tempo changes as a
    # mixTableChange on individual beats (this is how pdf2gp records a
    # ritardando/tempo bump it read off a printed tab, and how Guitar Pro
    # itself stores any tempo automation). Previously this only ever wrote a
    # single flat tempo at bar 0 using song.tempo, silently dropping every
    # later tempo change - which threw off duration and lyric-sync timing
    # for any song with more than one tempo. Now every change is walked and
    # carried through as its own Automation entry, keyed to the bar it
    # starts on.
    tempo_changes = {}   # bar index -> bpm
    for ti, tr in enumerate(song.tracks):
        for mi in range(nmeasures):
            meas = tr.measures[mi] if mi < len(tr.measures) else None
            if meas is None:
                continue
            for vc in meas.voices:
                for be in vc.beats:
                    mtc = getattr(be.effect, "mixTableChange", None)
                    if mtc is not None and getattr(mtc, "tempo", None) is not None:
                        bpm = getattr(mtc.tempo, "value", None)
                        if bpm:
                            tempo_changes.setdefault(mi, bpm)
    base_tempo = int(getattr(song, "tempo", 120) or 120)
    tempo_changes.setdefault(0, base_tempo)
    automations = "".join(
        '<Automation><Type>Tempo</Type><Bar>%d</Bar><Position>0</Position>'
        '<Value>%d 2</Value></Automation>' % (bar, int(bpm))
        for bar, bpm in sorted(tempo_changes.items()))
    gpif=('<?xml version="1.0" encoding="UTF-8"?><GPIF>'
        '<Score><Title>%s</Title><Artist>%s</Artist><Album>%s</Album></Score>'
        '<MasterTrack><Automations>%s</Automations></MasterTrack>'
        '<Tracks>%s</Tracks><MasterBars>%s</MasterBars><Bars>%s</Bars>'
        '<Voices>%s</Voices><Beats>%s</Beats><Notes>%s</Notes><Rhythms>%s</Rhythms>'
        '</GPIF>'%(_esc(song.title),_esc(song.artist),_esc(getattr(song,"album","") or ""),
                  automations,"".join(tracks_xml),"".join(masterbars),"".join(bars),
                  "".join(voices),"".join(beats),"".join(notes),"".join(rhythms)))

    with zipfile.ZipFile(out_path,"w",zipfile.ZIP_DEFLATED) as z:
        z.writestr("Content/score.gpif", gpif)
    return out_path

def convert(old_path, out_path):
    import guitarpro
    return convert_song(guitarpro.parse(old_path), out_path)
