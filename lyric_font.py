#!/usr/bin/env python3
"""
lyric_font.py — generate a custom glyph atlas (.dds) + GlyphDefinitions (.glyphs.xml)
for NON-LATIN lyrics, replicating what DLC Builder's external "Font Generator"
tool produces.

Why: Rocksmith's built-in lyrics font (assets/ui/lyrics/lyrics.dds) only covers
Latin characters. Japanese/Cyrillic/Greek/etc. render as blanks unless the CDLC
ships its own glyph atlas. DLC Builder packs a custom font when a Vocals
arrangement has CustomFont set: it loads "<name>.glyphs.xml" (via
Path.ChangeExtension on the .dds) and the matching ".dds", then writes the SNG
SymbolsTextures / SymbolDefinitions from them (see PackageBuilder.getFontOption +
ConvertVocals.xmlToSng).

So we emit exactly:
  <base>.dds          — 32-bit BGRA uncompressed atlas, white glyphs on alpha
  <base>.glyphs.xml   — <GlyphDefinitions TextureWidth TextureHeight> with one
                        <GlyphDefinition Symbol Inner*/Outer*> per character,
                        coordinates normalised 0..1 over the texture.
Then set the Vocals arrangement's CustomFont to "<base>.dds" (Japanese=true).

NOTE: the DDS pixel format / V-orientation should be confirmed in-game once; if
glyphs appear vertically flipped, set FLIP_V = True below.
"""
import os
import struct

FLIP_V = False  # set True if lyrics render upside-down in game

# Default lyrics.dds covers ASCII + Latin-1 + Latin Extended-A/B. Anything past
# Latin Extended-B (U+024F) needs a custom font.
_LATIN_MAX = 0x024F


def needs_custom_font(text):
    """True if the text contains characters the default lyric font can't render.
    Checked against DLC Builder's exact built-in charset - it is NOT all of
    Latin-1 (no ã, õ, Í, ý, £, `, ©...), so a code-point range test missed
    letters that then showed as blanks in game."""
    try:
        from gp2rs import LYRICS_CHARSET as _cs
    except Exception:
        _cs = None
    for ch in text:
        if ch in "\r\n\t ":
            continue
        if _cs is not None:
            if ch not in _cs:
                return True
        elif ord(ch) > _LATIN_MAX:
            return True
    return False


# Broad-coverage Windows fonts, CJK-capable first, then general Unicode.
_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\YuGothM.ttc", r"C:\Windows\Fonts\YuGothR.ttc",
    r"C:\Windows\Fonts\meiryo.ttc",  r"C:\Windows\Fonts\msgothic.ttc",
    r"C:\Windows\Fonts\malgun.ttf",  r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simsun.ttc",  r"C:\Windows\Fonts\seguisym.ttf",
    r"C:\Windows\Fonts\arialuni.ttf", r"C:\Windows\Fonts\arial.ttf",
]


def _find_font(font_hint=None):
    for f in ([font_hint] if font_hint else []) + _FONT_CANDIDATES:
        if f and os.path.isfile(f):
            return f
    return None


def _po2(n):
    p = 1
    while p < n:
        p <<= 1
    return p


def _write_dds_bgra8(path, width, height, pixels):
    """Write an uncompressed 32-bit BGRA DDS (A8R8G8B8)."""
    DDSD_CAPS, DDSD_HEIGHT, DDSD_WIDTH, DDSD_PIXELFORMAT, DDSD_PITCH = 0x1, 0x2, 0x4, 0x1000, 0x8
    flags = DDSD_CAPS | DDSD_HEIGHT | DDSD_WIDTH | DDSD_PIXELFORMAT | DDSD_PITCH
    DDPF_ALPHAPIXELS, DDPF_RGB = 0x1, 0x40
    hdr = b"DDS " + struct.pack("<I", 124)
    hdr += struct.pack("<IIIII", flags, height, width, width * 4, 0)  # pitch, depth
    hdr += b"\x00" * 44                                               # 11 reserved dwords
    hdr += struct.pack("<IIIIIIII", 32, DDPF_ALPHAPIXELS | DDPF_RGB, 0, 32,
                       0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)  # pixelformat
    hdr += struct.pack("<IIIII", 0x1000, 0, 0, 0, 0)                  # caps (TEXTURE)
    with open(path, "wb") as f:
        f.write(hdr)
        f.write(pixels)


# Bold fonts for plain (Latin) lyrics, then the broad-coverage ones.
_LATIN_FONTS = [
    r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\tahomabd.ttf", r"C:\Windows\Fonts\verdanab.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]

# The layout of DLC Builder's Font Generator (iminashi/RocksmithFontGenerator):
GLYPH_HEIGHT = 52          # every glyph cell is this tall
GLYPH_MARGIN = 8           # empty space left and right of a glyph in its cell
FONT_SIZE = 31             # pixels
SHADOW_DEPTH, SHADOW_DIR, SHADOW_BLUR = 4.0, 310.0, 2.0


def generate(lyric_lines, out_dir, base_name, log=print, font_hint=None,
             cell=None, tex_w=None):
    """Render a lyric font the way DLC Builder's Font Generator does: glyphs on
    one baseline in cells 52 px tall, red with a blue drop shadow, each with a
    tight inner box (what Rocksmith spaces letters by) and an outer box 8 px
    wider on both sides.
    Returns {"dds":path, "glyphs":path, "chars":n} or None on failure."""
    import math
    try:
        from PIL import Image, ImageFont, ImageDraw, ImageFilter, ImageChops
    except Exception as e:
        log(f"  [font] Pillow not available: {e}")
        return None

    seen = set()
    for line in lyric_lines:
        for ch in line:
            if ch not in "\r\n\t":
                seen.add(ch)
    seen.add(" ")
    chars = sorted(seen)

    latin = all(ord(c) <= _LATIN_MAX for c in chars)
    font_path = None
    for f in ([font_hint] if font_hint else []) + (_LATIN_FONTS if latin else []) + _FONT_CANDIDATES + _LATIN_FONTS:
        if f and os.path.isfile(f):
            font_path = f
            break
    if not font_path:
        log("  [font] no usable font found on this system - cannot build the lyric font.")
        return None
    fnt = ImageFont.truetype(font_path, FONT_SIZE)
    ascent, descent = fnt.getmetrics()
    line_h = ascent + descent
    gh = max(GLYPH_HEIGHT, line_h + 8)
    top_pad = (gh - line_h) / 2.0
    dx = SHADOW_DEPTH * math.cos(math.radians(SHADOW_DIR))
    dy = -SHADOW_DEPTH * math.sin(math.radians(SHADOW_DIR))

    def layout(tw, th):
        x = y = 0
        cells = []
        for ch in chars:
            adv = int(math.ceil(fnt.getlength(ch)))
            w = adv + 2 * GLYPH_MARGIN
            if x + w > tw:
                x, y = 0, y + gh
            if y + gh >= th:
                return None
            cells.append((ch, x, y, w, adv))
            x += w
        return cells

    cells = None
    for tw, th in ((512, 512), (512, 1024), (1024, 1024), (2048, 2048)):
        cells = layout(tw, th)
        if cells is not None:
            break
    if cells is None:
        log("  [font] too many different characters for one lyric font.")
        return None

    glyph_a = Image.new("L", (tw, th), 0)       # the letters
    shadow_a = Image.new("L", (tw, th), 0)      # their drop shadows
    inner, outer = {}, {}
    for ch, x, y, w, adv in cells:
        if ch.isspace():
            r = (x + GLYPH_MARGIN, y + top_pad, x + GLYPH_MARGIN + adv, y + top_pad + line_h)
            inner[ch] = outer[ch] = r
            continue
        g = Image.new("L", (w, gh), 0)
        ImageDraw.Draw(g).text((GLYPH_MARGIN, top_pad + ascent), ch, font=fnt, fill=255, anchor="ls")
        sh = ImageChops.offset(g, int(round(dx)), int(round(dy)))
        # nothing wraps round: clear what the offset pushed in from the far edge
        if int(round(dx)) > 0:
            sh.paste(0, (0, 0, int(round(dx)), gh))
        if int(round(dy)) > 0:
            sh.paste(0, (0, 0, w, int(round(dy))))
        sh = sh.filter(ImageFilter.GaussianBlur(SHADOW_BLUR / 2.0))
        both = ImageChops.lighter(g, sh).point(lambda v: 255 if v > 0 else 0)
        bb = both.getbbox()
        glyph_a.paste(g, (x, y))
        shadow_a.paste(sh, (x, y))
        if bb is None:
            inner[ch] = outer[ch] = (x, y, x + w, y + gh)
            continue
        ir = (x + bb[0], y + bb[1], x + bb[2], min(y + gh, y + bb[3] + 1))
        inner[ch] = ir
        outer[ch] = (max(0, ir[0] - GLYPH_MARGIN), y, min(tw, ir[2] + GLYPH_MARGIN), y + gh)

    # red letters over blue shadows, straight alpha
    ga, sa = glyph_a.tobytes(), shadow_a.tobytes()
    px = bytearray(tw * th * 4)
    for k in range(tw * th):
        g, s_ = ga[k], sa[k]
        if not (g or s_):
            continue
        sb = s_ * (255 - g) // 255
        a = g + sb
        px[4 * k] = min(255, sb * 255 // a)          # B
        px[4 * k + 2] = min(255, g * 255 // a)       # R
        px[4 * k + 3] = a
    img = Image.frombytes("RGBA", (tw, th), bytes(px), "raw", "BGRA")

    dds_path = os.path.join(out_dir, base_name + ".dds")
    try:
        img.save(dds_path, format="DDS", pixel_format="DXT5")     # what the Font Generator writes
        with open(dds_path, "rb") as _f:
            if _f.read(4) != b"DDS ":
                raise ValueError("not a DDS")
    except Exception:
        _write_dds_bgra8(dds_path, tw, th, bytes(px))

    def _esc(c):
        return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}.get(c, c)

    xml = ['<?xml version="1.0" encoding="utf-8"?>',
           f'<GlyphDefinitions TextureWidth="{tw}" TextureHeight="{th}">']
    for ch in chars:
        (ix0, iy0, ix1, iy1), (ox0, oy0, ox1, oy1) = inner[ch], outer[ch]
        xml.append(
            f'  <GlyphDefinition Symbol="{_esc(ch)}" '
            f'InnerYMin="{iy0 / th:.6f}" InnerYMax="{iy1 / th:.6f}" '
            f'InnerXMin="{ix0 / tw:.6f}" InnerXMax="{ix1 / tw:.6f}" '
            f'OuterYMin="{oy0 / th:.6f}" OuterYMax="{oy1 / th:.6f}" '
            f'OuterXMin="{ox0 / tw:.6f}" OuterXMax="{ox1 / tw:.6f}"/>')
    xml.append("</GlyphDefinitions>")
    glyphs_path = os.path.join(out_dir, base_name + ".glyphs.xml")
    with open(glyphs_path, "w", encoding="utf-8") as f:
        f.write("\n".join(xml))

    log(f"  [font] custom lyric font: {len(chars)} glyphs, {tw}x{th} "
        f"({os.path.basename(font_path)})")
    return {"dds": dds_path, "glyphs": glyphs_path, "chars": len(chars)}
