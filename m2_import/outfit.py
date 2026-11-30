"""Outfit texture atlas: merge armour texture components, split them back out.

Character armour is stored as small per-region textures (``ArmUpperTexture``,
``TorsoLowerTexture`` ...). The game composites them onto one body atlas; here
they are pasted onto the same atlas so the whole outfit can be painted at once,
then each region is cut back out and written as PNG/BLP.

The atlas is the character skin: 2:1 (1024x512 at 1x). Only its left half holds the
body (arms/hands, then torso/legs/feet, 256px each); the right half is the face and
is left empty and untouched. Rectangles below are for 1024 wide and scale with it.
Everything here works without Blender (images are numpy RGBA, top row first).
"""

import hashlib
import json
import os
import re
import struct
import zlib

import numpy as np

from . import blp_encode, textures

# key, label, folder on disk, filename code, (x, y, w, h) on a 1024x512 atlas
REGIONS = (
    ("arm_upper",   "Arm Upper",   "ArmUpperTexture",   "au", (0,   0,   256, 128)),
    ("arm_lower",   "Arm Lower",   "ArmLowerTexture",   "al", (0,   128, 256, 128)),
    ("hand",        "Hand",        "HandTexture",       "ha", (0,   256, 256, 64)),
    ("torso_upper", "Torso Upper", "TorsoUpperTexture", "tu", (256, 0,   256, 128)),
    ("torso_lower", "Torso Lower", "TorsoLowerTexture", "tl", (256, 128, 256, 64)),
    ("leg_upper",   "Leg Upper",   "LegUpperTexture",   "lu", (256, 192, 256, 128)),
    ("leg_lower",   "Leg Lower",   "LegLowerTexture",   "ll", (256, 320, 256, 128)),
    ("foot",        "Foot",        "FootTexture",       "fo", (256, 448, 256, 64)),
)
REGION_BY_KEY = {r[0]: r for r in REGIONS}
# piece words in component file names
PIECES = frozenset({"sleeve", "glove", "gloves", "chest", "pant", "pants", "boot", "boots", "belt",
                    "bracer", "robe", "buckle", "tabard", "dress", "shirt", "combo"})
# The paintable outfit is two atlases, so items that cover each other in game keep their own
# pixels and files: (name, region keys). Hands and feet are only ever Extras.
SECTIONS = (
    ("Garments", ("arm_upper", "arm_lower", "torso_upper", "torso_lower",
                  "leg_upper", "leg_lower")),
    ("Extras", tuple(r[0] for r in REGIONS)),
)
_EXTRAS = ("glove", "gloves", "boot", "boots", "belt", "buckle", "bracer")  # preferred first
_MAIN_GARMENT = {"arm_upper": ("sleeve",), "arm_lower": ("sleeve",), "torso_upper": ("chest",),
                 "torso_lower": ("chest",), "leg_upper": ("pant", "pants"),
                 "leg_lower": ("pant", "pants")}
# Nominal atlas width used by the add-on: a 1024x1024 body atlas, which holds the HD
# (512 px wide) components at their own size.
ATLAS_SIZE = 2048
_EXTS = (".png", ".blp")
# Never fall back to the other gender: if a region has no female file the game draws nothing there.
_GENDER_ORDER = {"m": ("m", "u"), "f": ("f", "u")}


def piece(name):
    """The piece word of a component name ('boot', 'pant', ...), the last one if there are
    several ('robe_a_01_pants_lu' is pants); '' if it has none."""
    return next((t for t in reversed(name.lower().split("_")) if t in PIECES), "")


def split_sections(key, names, robe=False):
    """A region's textures as ``[garments, extras]``, each best default first: one texture per
    section can be on at a time. Gloves go before bracers, pants before a robe (the other way
    round for a ``robe`` outfit)."""
    out = [[], []]
    for name in names:
        extra = piece(name) in _EXTRAS or key not in SECTIONS[0][1]
        out[extra].append(name)
    main = _MAIN_GARMENT.get(key, ())
    first = ("robe",) if robe and "pant" in main else main
    out[0].sort(key=lambda n: 0 if piece(n) in first else 2 if piece(n) == "robe" else 1)
    out[1].sort(key=lambda n: _EXTRAS.index(piece(n)) if piece(n) in _EXTRAS else len(_EXTRAS))
    return out


def default_slots(found, robe=False):
    """``[{region: texture on}]`` per section, from ``{region: "a+b+c"}`` of one outfit."""
    out = [{} for _ in SECTIONS]
    for key, *_ in REGIONS:
        names = [n for n in found.get(key, "").split(LAYER_SEP) if n]
        for section, choices in enumerate(split_sections(key, names, robe)):
            if choices and key in SECTIONS[section][1]:
                out[section][key] = choices[0]
    return out


def region_rect(key, atlas):
    """Pixel rect (x, y, w, h), top-left origin, of a region. ``atlas`` is the nominal width of
    the full 2:1 skin (1024 -> regions scaled 1:1); the stored atlas image is only its left,
    body half, a square ``atlas // 2`` px on a side (see ``nominal_width``)."""
    s = atlas / 1024.0
    x, y, w, h = REGION_BY_KEY[key][4]
    return int(x * s), int(y * s), int(w * s), int(h * s)


def nominal_width(rgba):
    """The ``atlas`` value of a stored (square, body-only) atlas array."""
    return rgba.shape[1] * 2


# ---------------------------------------------------------------------------
# Reading images
# ---------------------------------------------------------------------------
class PNGError(Exception):
    pass


def read_png(path):
    """Decode a non-interlaced PNG -> uint8 RGBA (h,w,4)."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise PNGError("not a PNG")
    pos, idat, pal, trns, hdr = 8, [], None, None, None
    while pos + 8 <= len(data):
        ln, tag = struct.unpack_from(">I4s", data, pos)
        body = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if tag == b"IHDR":
            hdr = struct.unpack(">IIBBBBB", body)
        elif tag == b"PLTE":
            pal = np.frombuffer(body, np.uint8).reshape(-1, 3)
        elif tag == b"tRNS":
            trns = np.frombuffer(body, np.uint8)
        elif tag == b"IDAT":
            idat.append(body)
        elif tag == b"IEND":
            break
    if hdr is None:
        raise PNGError("missing IHDR")
    w, h, depth, ctype, _c, _f, interlace = hdr
    if interlace:
        raise PNGError("interlaced PNG not supported")
    chans = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if chans is None or depth not in (8, 16) or (ctype == 3 and depth != 8):
        raise PNGError("unsupported PNG format (type %d, %d-bit)" % (ctype, depth))
    bpp = chans * depth // 8
    stride = w * bpp
    raw = np.frombuffer(zlib.decompress(b"".join(idat)), np.uint8).reshape(h, stride + 1)
    out = np.zeros((h, stride), np.uint8)
    prev = np.zeros(stride, np.uint8)
    for y in range(h):
        ft, line = raw[y, 0], raw[y, 1:].copy()
        if ft == 1:                                   # Sub
            line = np.cumsum(line.reshape(-1, bpp), 0, dtype=np.uint8).reshape(-1)
        elif ft == 2:                                 # Up
            line = line + prev
        elif ft == 3:                                 # Average
            for i in range(stride):
                a = int(line[i - bpp]) if i >= bpp else 0
                line[i] = (int(line[i]) + ((a + int(prev[i])) >> 1)) & 255
        elif ft == 4:                                 # Paeth
            for i in range(stride):
                a = int(line[i - bpp]) if i >= bpp else 0
                b = int(prev[i])
                c = int(prev[i - bpp]) if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (int(line[i]) + pr) & 255
        elif ft != 0:
            raise PNGError("bad filter type %d" % ft)
        out[y] = line
        prev = line
    px = out.reshape(h, w, chans * (depth // 8))
    if depth == 16:
        px = px[..., 0::2]
    rgba = np.empty((h, w, 4), np.uint8)
    if ctype == 3:
        if pal is None:
            raise PNGError("missing PLTE")
        rgba[..., :3] = pal[np.minimum(px[..., 0], len(pal) - 1)]
        rgba[..., 3] = 255
        if trns is not None:
            lut = np.full(256, 255, np.uint8)
            lut[:len(trns)] = trns
            rgba[..., 3] = lut[px[..., 0]]
    elif ctype == 0:
        rgba[..., :3] = px[..., :1]
        rgba[..., 3] = 255
    elif ctype == 4:
        rgba[..., :3] = px[..., :1]
        rgba[..., 3] = px[..., 1]
    elif ctype == 2:
        rgba[..., :3] = px
        rgba[..., 3] = 255
    else:
        rgba[:] = px
    return rgba


def read_image(path):
    """PNG or BLP file -> uint8 RGBA (h,w,4)."""
    if path.lower().endswith(".blp"):
        with open(path, "rb") as f:
            return textures.decode_blp(f.read())[2]
    return read_png(path)


def resize(rgba, w, h):
    """Resize by pixel repeat (up) / box average (down) for whole factors, else nearest."""
    sh, sw, _ = rgba.shape
    if (sw, sh) == (w, h):
        return rgba
    if w % sw == 0 and h % sh == 0:
        return np.repeat(np.repeat(rgba, h // sh, 0), w // sw, 1)
    if sw % w == 0 and sh % h == 0:
        ky, kx = sh // h, sw // w
        f = rgba.reshape(h, ky, w, kx, 4).astype(np.float32).mean((1, 3))
        return np.rint(f).astype(np.uint8)
    return rgba[(np.arange(h) * sh // h)][:, (np.arange(w) * sw // w)]


# ---------------------------------------------------------------------------
# Finding components
# ---------------------------------------------------------------------------
_list_cache = {}


def _listing(folder):
    """{lowercase filename: real filename} for a folder, cached."""
    if folder not in _list_cache:
        try:
            _list_cache[folder] = {n.lower(): n for n in os.listdir(folder)}
        except OSError:
            _list_cache[folder] = {}
    return _list_cache[folder]


def clear_cache():
    _list_cache.clear()


def _roots(root):
    """``root`` is one folder or a tuple of folders in priority order (first wins)."""
    return (root,) if isinstance(root, str) else tuple(r for r in root if r)


def region_folders(root, key):
    """The on-disk folders for a region, one per root that has it (case-insensitive)."""
    out = []
    for r in _roots(root):
        name = _listing(r).get(REGION_BY_KEY[key][2].lower())
        if name:
            out.append(os.path.join(r, name))
    return out


def component_names(root, key):
    """Sorted base names (no extension, no _m/_f/_u) available for a region."""
    out = set()
    for folder in region_folders(root, key):
        for low in _listing(folder):
            stem, ext = os.path.splitext(low)
            if ext in _EXTS:
                out.add(stem[:-2] if stem[-2:-1] == "_" and stem[-1:] in "mfu" else stem)
    return sorted(out)


def component_genders(root, key):
    """{base name: set of genders ('m', 'f', 'u') it has a file for} for a region."""
    out = {}
    for folder in region_folders(root, key):
        for low in _listing(folder):
            stem, ext = os.path.splitext(low)
            if ext in _EXTS:
                g = stem[-1] if stem[-2:-1] == "_" and stem[-1:] in "mfu" else "u"
                out.setdefault(stem[:-2] if g != "u" or stem[-2:] == "_u" else stem, set()).add(g)
    return out


def find_component(root, key, name, gender="m"):
    """Resolve ``name`` to ``(path, gender_suffix)``. Prefers ``gender``, then unisex."""
    folders = region_folders(root, key)
    if not (folders and name):
        return None
    # the right gender beats the right folder; within a gender the first folder (a mod) wins
    for g in _GENDER_ORDER.get(gender, _GENDER_ORDER["m"]) + ("",):
        for folder in folders:
            files = _listing(folder)
            for ext in _EXTS:
                hit = files.get("%s%s%s" % (name, "_" + g if g else "", ext))
                if hit:
                    return os.path.join(folder, hit), g
    return None


# ---------------------------------------------------------------------------
# Atlas build / split
# ---------------------------------------------------------------------------
LAYER_SEP = "+"     # a region value "pant_ll+boot_ll" = several items layered on one region


def _over(dst, src):
    """Alpha-composite straight-alpha RGBA ``src`` over ``dst`` (both uint8, same shape)."""
    a = src[..., 3:4].astype(np.float32) / 255.0
    b = dst[..., 3:4].astype(np.float32) / 255.0
    out_a = a + b * (1 - a)
    rgb = (src[..., :3] * a + dst[..., :3] * b * (1 - a)) / np.maximum(out_a, 1e-6)
    return np.concatenate([np.rint(rgb), np.rint(out_a * 255)], -1).astype(np.uint8)


def resolve(root, key, name, gender="m"):
    """First layer of ``name`` that exists for ``gender``: ``(hit, layer name)``, else ``(None, first layer)``."""
    parts = [n for n in name.split(LAYER_SEP) if n]
    for n in parts:
        hit = find_component(root, key, n, gender)
        if hit:
            return hit, n
    return None, parts[0] if parts else ""


def build_atlas(root, slots, atlas, gender="m", log=print):
    """Paste each ``{region key: component name}`` onto a blank atlas.

    Returns ``(rgba, used)`` where ``used`` maps region key -> path pasted.
    """
    img = np.zeros((atlas // 2, atlas // 2, 4), np.uint8)
    used = {}
    for key, name in slots.items():
        if not name:
            continue
        x, y, w, h = region_rect(key, atlas)
        canvas = np.zeros((h, w, 4), np.uint8)
        for part in (n for n in name.split(LAYER_SEP) if n):
            hit = find_component(root, key, part, gender)
            if hit is None:
                continue
            try:
                src = read_image(hit[0])
            except (OSError, PNGError, textures.BLPError, zlib.error) as exc:
                log("could not read %s: %s" % (hit[0], exc))
                continue
            canvas = _over(canvas, resize(src, w, h)) if key in used else resize(src, w, h)
            used[key] = hit[0]
        if key not in used:
            log("component not found: %s (%s)" % (name, REGION_BY_KEY[key][1]))
            continue
        img[y:y + h, x:x + w] = canvas
    return img, used


def split_atlas(rgba, root, slots, out_dir, gender="m", only=None,
                native_size=False, write_png=True, write_blp=True, log=print):
    """Cut the selected regions out of ``rgba`` and save them under ``out_dir``.

    Files go to ``out_dir/Item/TextureComponents/<Region>Texture/<name>_<g>.blp``
    (the game's own layout). ``only``: region keys to write (None = all selected). Returns the
    list of written paths.
    """
    atlas = nominal_width(rgba)
    written = []
    for key, name in slots.items():
        if not name or (only is not None and key not in only):
            continue
        hit, name = resolve(root, key, name, gender)    # layered regions export to the first layer found
        g = hit[1] if hit else ("u" if gender not in ("m", "f") else gender)
        x, y, w, h = region_rect(key, atlas)
        piece = rgba[y:y + h, x:x + w]
        if hit is None and not piece[..., 3].any():
            continue        # nothing to replace and nothing painted: don't write an empty file
        if native_size and hit:
            try:
                sh, sw, _ = read_image(hit[0]).shape
                piece = resize(piece, sw, sh)
            except (OSError, PNGError, textures.BLPError, zlib.error):
                pass
        folder = os.path.join(out_dir, "Item", "TextureComponents", REGION_BY_KEY[key][2])
        os.makedirs(folder, exist_ok=True)
        base = os.path.join(folder, "%s%s" % (name, "_" + g if g else ""))
        if write_png:
            textures.write_png(base + ".png", piece)
            written.append(base + ".png")
        if write_blp:
            with open(base + ".blp", "wb") as f:
                f.write(blp_encode.encode_blp(piece))
            written.append(base + ".blp")
    return written


# ---------------------------------------------------------------------------
# Library atlas files: an editable 32-bit TGA per outfit and section, a .json beside each
# ---------------------------------------------------------------------------
ATLAS_SUFFIXES = ("_garments.tga", "_extras.tga")     # one per entry of SECTIONS


def safe_name(text):
    """``text`` as a file or folder name."""
    return re.sub(r"[^\w\- ]+", "", text).strip()[:80] or "outfit"


def atlas_folder(mod="", gid=""):
    """Library-relative folder of the atlas files: base game and each mod are kept apart. With
    an outfit id (``kind/set/colour``), its armor type's folder ('Plate') inside that."""
    folder = "atlases/" + ("Mods/" + safe_name(mod) if mod else "World of Warcraft")
    return folder + "/" + safe_name(gid.split("/")[0].title()) if gid else folder


def atlas_key(gid, gender, mod=""):
    """What identifies an outfit's atlas file. Deliberately not its textures, which change when
    a mod folder gains files: an edited atlas must still be found afterwards."""
    return hashlib.md5(("%s|%s|%s" % (gid, gender, mod)).encode()).hexdigest()[:8]


def find_atlas(lib, gid, gender, mod="", section=0):
    """A section's atlas TGA of the outfit in the library folder, or ''. Also looks outside the
    armor type folder, where atlases were first saved."""
    tail = "_%s%s" % (atlas_key(gid, gender, mod), ATLAS_SUFFIXES[section])
    for rel in (atlas_folder(mod, gid), atlas_folder(mod)):
        folder = os.path.join(lib, *rel.split("/")) if lib else ""
        if not os.path.isdir(folder):
            continue
        hits = sorted(n for n in os.listdir(folder) if n.lower().endswith(tail))
        if hits:
            return os.path.join(folder, hits[0])
    return ""


def _replace_file(path, data):
    """Write a file in one step, so a failure never leaves a half-written one behind."""
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def write_tga(path, rgba):
    """uint8 RGBA (h,w,4), top row first -> uncompressed 32-bit TGA. Colour is kept exactly,
    also where alpha is 0."""
    h, w = rgba.shape[:2]
    # true colour, 32 bit of which 8 alpha, bottom-left origin, BGRA
    head = struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, w, h, 32, 8)
    _replace_file(path, head + np.ascontiguousarray(rgba[::-1][..., [2, 1, 0, 3]]).tobytes())


def atlas_problem(path):
    """Why an atlas TGA can't be split back into textures, or ''."""
    try:
        with open(path, "rb") as f:
            head = f.read(18)
    except OSError:
        return "The atlas file can't be read: %s" % path
    if len(head) < 18:
        return "The atlas file is incomplete: %s" % path
    w, h, bits = struct.unpack_from("<HHB", head, 12)
    if bits != 32:
        return ("%s was saved as %d-bit, so it has no alpha. Save it again as a 32-bit TGA."
                % (os.path.basename(path), bits))
    if w != h:
        return "%s is %dx%d; the atlas must stay square." % (os.path.basename(path), w, h)
    return ""


def file_stamp(path):
    """Changes whenever the file is written; None if it is gone."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def region_hashes(rgba):
    """{region key: hash of its pixels}."""
    atlas = nominal_width(rgba)
    out = {}
    for key, *_ in REGIONS:
        x, y, w, h = region_rect(key, atlas)
        out[key] = hashlib.md5(np.ascontiguousarray(rgba[y:y + h, x:x + w]).tobytes()).hexdigest()
    return out


def _meta_path(atlas_path):
    return os.path.splitext(atlas_path)[0] + ".json"


def write_meta(atlas_path, meta):
    """``meta``: gid, gender, mod, slots {region: texture on} and original {region: hash of the
    pixels as generated}, which is how edited regions are told apart later."""
    _replace_file(_meta_path(atlas_path), json.dumps(meta, indent=1).encode("utf8"))


def read_meta(atlas_path):
    try:
        with open(_meta_path(atlas_path), encoding="utf8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) and "slots" in meta and "original" in meta else None
