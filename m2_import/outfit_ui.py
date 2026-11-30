"""Outfit Textures panel: pick armor (Type > Source > Expansion > Armor > Colour, or search), merge it into two paintable atlases (Garments and Extras), split them back out."""

import os

import bpy
import numpy as np
from bpy.app.handlers import persistent
from bpy.props import (BoolProperty, EnumProperty, IntProperty, PointerProperty, StringProperty)
from bpy.types import Operator, Panel, PropertyGroup

from . import outfit, outfit_index, prefs, uvs

# per section of outfit.SECTIONS: the atlas image, its file and its material node labels
ATLAS_NAMES = ("M2_Outfit_Atlas", "M2_Outfit_Extras")
ATLAS_FILES = ("outfit_atlas.png", "outfit_extras.png")
NODE_LABELS = ("Outfit Atlas", "Outfit Extras")
MIX_LABELS = ("Outfit Over Skin", "Outfit Extras Over")
SHOW_LABELS = ("Outfit Show Garments", "Outfit Show Extras")
SHOW_PROPS = ("show_garments", "show_extras")
BLANK_NAME = "M2_Outfit_Blank"


def _abs(path):
    return bpy.path.abspath(path) if path else ""


def _find_dir(root, *parts):
    """``root``/part/part... matched case-insensitively, or '' if any step is missing."""
    cur = root
    for part in parts:
        if not (cur and os.path.isdir(cur)):
            return ""
        hit = outfit._listing(cur).get(part.lower())
        cur = os.path.join(cur, hit) if hit else ""
    return cur if cur and os.path.isdir(cur) else ""


def _components(p):
    """The armour components folder: the explicit override, else Item/TextureComponents of the
    game export folder."""
    explicit = prefs.path("components_path")
    if explicit:
        return explicit
    return _find_dir(prefs.path("game_path"), "Item", "TextureComponents")


def mod_folder(p):
    """The folder of the mod's texture components. The Mod Folder is the mod's own folder
    (e.g. 'Cleavage For Days'); its components are found under Item/TextureComponents (also
    spelled Items / ItemComponents). A folder that already holds the region folders directly
    is used as it is. '' if nothing is set."""
    base = _abs(p.mod_path)
    if not (base and os.path.isdir(base)):
        return ""
    for item in ("Item", "Items"):
        for comp in ("TextureComponents", "ItemComponents"):
            hit = _find_dir(base, item, comp)
            if hit:
                return hit
    return base


def skin_tones(p):
    """{tone number: file} of the loaded race's body skins in the game export folder."""
    key = p.skin_key
    game = prefs.path("game_path")
    if not (key and game):
        return {}
    race, gender = key.split("/")
    folder = _find_dir(game, "Character", race, gender)
    if not folder:
        return {}
    import re
    fam = (race + gender).lower()
    pat = re.compile(r"skin00_(\d+)(?:_[a-z0-9]+)*$")      # Skin00_08, Skin00_08_hd
    out = {}
    for low, name in outfit._listing(folder).items():
        base, ext = os.path.splitext(low)
        m = pat.search(base)
        if (not m or ext not in (".png", ".blp") or "naked" in base or "extra" in base
                or not base.replace("_", "").startswith(fam)):
            continue
        n = int(m.group(1))
        if n not in out or ext == ".png":
            out[n] = os.path.join(folder, name)
    return out


def skin_file(p):
    """The skin texture to lay the outfit over: the chosen skin tone of the loaded race."""
    tones = skin_tones(p)
    if not tones:
        return ""
    return tones.get(p.skin_tone) or tones[min(tones)]


def race_gender(root, game):
    """('nightelf', 'female') as the game folders spell them, for an imported character."""
    import re
    objs = [root, *_all_children(root)]
    for o in objs:
        for slot in getattr(o, "material_slots", ()):
            mat = slot.material
            fn = str(mat.get("m2_texture_filename", "")) if mat else ""
            m = re.search(r"character[\\/]+([^\\/]+)[\\/]+(male|female)[\\/]", fn, re.I)
            if m:
                return m.group(1), m.group(2).capitalize()
    # fall back on the object name ("nightelffemale") against the Character folder's races
    chars = _find_dir(game, "Character")
    name = root.name.lower().replace("_", "")
    gender = "Female" if "female" in name else "Male" if "male" in name else ""
    races = [d for d in (os.listdir(chars) if chars else []) if d.lower() in name]
    if gender and races:
        return max(races, key=len), gender
    return "", ""


def _all_children(ob):
    for c in ob.children:
        yield c
        yield from _all_children(c)


def _on_skin(self, context):
    """A new skin tone: swap the image under the outfit on the body material."""
    body = self.lib_body
    mat = body.active_material if body else None
    path = skin_file(self)
    if mat is None or not mat.node_tree or not path:
        return
    img = skin_image(self)
    node = next((n for n in mat.node_tree.nodes if n.label == "Outfit Skin"), None)
    if node is not None and img is not None:
        node.image = img


# ---------------------------------------------------------------------------
# Armor browser: Type -> Source -> Expansion -> Armor -> Colour (plus a search box)
# ---------------------------------------------------------------------------
_items = {}     # enum item lists must stay referenced or Blender shows garbage
_busy = [False]
_NONE = [("NONE", "(none)", "")]


def _on_path(self, context):
    outfit.clear_cache()
    outfit_index.clear_cache()
    _items.clear()


def export_dir(p):
    """Where exports go: this scene's Export Folder override if set, else the preference."""
    return _abs(p.export_override) if p.export_override.strip() else prefs.path("export_path")


def mod_name(p):
    """Library name of the mod folder: the Mod Name field, else the folder's own name (skipping
    the generic 'Item/TextureComponents' levels)."""
    if p.mod_name.strip():
        return p.mod_name.strip()
    parts = [x for x in _abs(p.mod_path).replace("\\", "/").split("/") if x]
    generic = {"texturecomponents", "components", "item"}
    parts = [x for x in parts if x.lower() not in generic]
    return parts[-1] if parts else "Mod"


# An outfit belongs to one "library": the base game ("") or one mod (its Mod Name). It is
# built, switched, rendered and exported from that library's textures only: the base game from
# the game files alone, a mod from its Mod Folder over the game files.
def roots_for(p, lib):
    """Texture folders of a library in priority order; None if ``lib`` is a mod and the Mod
    Folder is not that mod's."""
    mod = mod_folder(p) if lib else ""
    if lib and not (mod and mod_name(p) == lib):
        return None
    return tuple(r for r in (mod, _components(p)) if r and os.path.isdir(r))


def mod_problem(p, lib):
    """Why the textures of a library can't be used now, or ''."""
    if roots_for(p, lib) is not None:
        return ""
    return ("This outfit belongs to the mod '%s'. Set the Mod Folder (or Mod Name) to that mod "
            "first." % lib)


def selection_lib(p, gid):
    """The library of an outfit picked in the panel: the mod's if the Mod Folder has a texture
    of it, else the base game."""
    idx = _index(p) if mod_folder(p) else None
    return mod_name(p) if idx and idx.groups.get(gid, {}).get("modded") else ""


def current_lib(p):
    """The library of what is in the atlases now."""
    for section in linked_sections():
        meta = outfit.read_meta(linked_path(section))
        if meta is not None:
            return meta.get("mod", "")
    return p.built_lib if p.built_gid else selection_lib(p, p.color)


def _kept_lib(p):
    """The library to rebuild the atlases from if the same outfit stays selected, else None."""
    if p.built_gid and p.built_gid == p.color and roots_for(p, p.built_lib) is not None:
        return p.built_lib
    return None


def lib_index(p, lib):
    """The outfit index of one library, without the browser's filters; None if no folder is set."""
    base = _components(p)
    base = base if os.path.isdir(base) else ""
    mod = mod_folder(p) if lib else ""
    return outfit_index.get_index(base, mod) if base or mod else None


def _index(p):
    base, mod = _components(p), mod_folder(p)
    base = base if os.path.isdir(base) else ""
    if not (base or mod):
        return None
    idx = outfit_index.get_index(base, mod)
    idx.only_mod = bool(p.mod_only and mod)
    idx.gender = p.gender
    return idx


def _cached(key, build):
    if key not in _items:
        _items[key] = build() or _NONE
    return _items[key]


def _kind_items(self, context):
    root = _components(self)
    return _cached(("kind", root), lambda: (
        _index(self).kinds() if _index(self) else [("NONE", "Set the Components folder", "")]))


def _source_items(self, context):
    root, kind = _components(self), self.armor_type
    return _cached(("source", root, kind), lambda: _index(self).sources(kind) if _index(self) else [])


def _tier_items(self, context):
    root, kind, src = _components(self), self.armor_type, self.source
    return _cached(("tier", root, kind, src), lambda: _index(self).tiers(src, kind) if _index(self) else [])


def _armor_items(self, context):
    root, kind, src, tier = _components(self), self.armor_type, self.source, self.tier
    return _cached(("armor", root, kind, src, tier),
                   lambda: _index(self).armors(src, tier, kind) if _index(self) else [])


def _color_items(self, context):
    root, src, tier, armor = _components(self), self.source, self.tier, self.armor
    return _cached(("color", root, src, tier, armor),
                   lambda: _index(self).colors(src, tier, armor) if _index(self) else [])


def _first(items_fn, owner):
    return items_fn(owner, bpy.context)[0][0]


def _prop(section, key):
    """Panel property holding the texture that is on in a section's region."""
    return ("x_" if section else "") + key


def _slots(p, section):
    """{region key: texture that is on} of one section."""
    return {k: getattr(p, _prop(section, k)) for k in outfit.SECTIONS[section][1]}


def _apply(p, force=False, atlas=None, lib=None, extras=None):
    """Fill the ticked regions from the chosen armor, with each section's default texture on.
    Does nothing while there is unsaved paint (unless ``force``), so the regions keep naming
    what is actually in the atlases. ``lib``: the outfit's library, else the one a panel pick
    stands for."""
    if lib is None:
        lib = selection_lib(p, p.color)
    idx = lib_index(p, lib)
    if idx is None or (atlas_has_paint() and not force):
        return
    found = idx.regions(p.color)
    g = idx.groups.get(p.color, {})
    robe = g.get("robe", g.get("kind") == "robe")
    was, _busy[0] = _busy[0], True        # one rebuild at the end, not one per region field
    try:
        for key, *_ in outfit.REGIONS:
            if not getattr(p, "use_" + key):
                continue
            names = [n for n in found.get(key, "").split(outfit.LAYER_SEP) if n]
            setattr(p, "cand_" + key, outfit.LAYER_SEP.join(names))
            for section, choices in enumerate(outfit.split_sections(key, names, robe)):
                if key in outfit.SECTIONS[section][1]:
                    setattr(p, _prop(section, key), choices[0] if choices else "")
    finally:
        _busy[0] = was
    _autobuild(p, force, atlas, lib, extras)


def select_outfit(p, gid, gender=None, atlas=None, lib=None, extras=None):
    """Point the browser at outfit ``gid`` and build its atlas, locked or not. False if unknown.
    ``atlas`` / ``extras``: the library atlas files to open for it. ``lib``: the library it comes from (""
    base game, else a mod's name); None: as if picked in the panel."""
    idx = _index(p)
    g = idx.groups.get(gid) if idx else None
    if g is None:
        return False
    was, _busy[0] = _busy[0], True
    try:
        if gender in ("m", "f"):
            p.gender = gender
        p.armor_type, p.source, p.tier = g["kind"], g["source"], g["tier"]
        p.armor, p.color = g["gkey"], gid
    except TypeError:       # not listed under the current filters (e.g. Mod Outfits Only)
        return False
    finally:
        _busy[0] = was
    _apply(p, force=True, atlas=atlas, lib=lib, extras=extras)
    return True


def _library_atlas(p, lib, section):
    """A section's atlas file of the panel's current outfit in one library, or ''. The one
    already open wins; another library's file is never opened."""
    path = linked_path(section)
    meta = outfit.read_meta(path) if path else None
    if (meta and os.path.isfile(path)
            and (meta.get("gid"), meta.get("gender"), meta.get("mod", ""))
            == (p.color, p.gender, lib)):
        return path
    return outfit.find_atlas(prefs.path("lib_path"), p.color, p.gender, lib, section)


def _autobuild(p, force=False, atlas=None, lib=None, extras=None):
    """Rebuild both atlases whenever the armor / gender change. Unsaved paint is never
    overwritten unless ``force`` (the Discard Paint & Rebuild button). An outfit that has a
    library atlas file for a section gets that file opened as the atlas; it is only read."""
    if _busy[0] or (atlas_has_paint() and not force):
        return
    if lib is None:
        lib = selection_lib(p, p.color)
    root = roots_for(p, lib)
    slots = [{k: v for k, v in _slots(p, s).items() if v} for s in range(len(outfit.SECTIONS))]
    if not (root and any(slots)):
        return
    msgs = []
    opened = [given or _library_atlas(p, lib, s) for s, given in enumerate((atlas, extras))]
    p.built_lib, p.built_gid = lib, p.color
    for section, chosen in enumerate(slots):
        file = opened[section]
        if file:
            problem = link_atlas(p, file, section)
            if problem:
                msgs.append(problem)
            if linked_path(section) == file:
                continue
        rgba, _used = outfit.build_atlas(root, chosen, outfit.ATLAS_SIZE, p.gender,
                                         log=msgs.append)
        img = _write_atlas(section, rgba)
        _built[section] = rgba
        _saved[section] = rgba.copy()
        for key in outfit.SECTIONS[section][1]:
            _built_names[section, key] = chosen.get(key, "")
        _store(section, img, msgs)
    _built_gender[:] = [p.gender]
    _add_missing_layers()
    for m in msgs:
        print("[Elune M2] outfit:", m)


def _add_missing_layers():
    """Materials set up with the single atlas get the Extras layer, or it would not show."""
    for mat in bpy.data.materials:
        if mat.library is not None or not mat.node_tree:
            continue
        labels = {n.label for n in mat.node_tree.nodes}
        if NODE_LABELS[0] in labels and NODE_LABELS[1] not in labels:
            assign_atlas(mat)


def _store(section, img, msgs):
    """Keep a rebuilt atlas with the file: saved to the export folder, else packed."""
    folder = prefs.path("export_path")
    if folder:
        try:
            _save_atlas(section, img, folder)
        except (OSError, RuntimeError) as exc:
            msgs.append("could not save atlas: %s" % exc)
    else:
        img.pack()


def _on_gender(self, context):
    if _busy[0]:
        return
    if _built_gender and self.gender != _built_gender[0] and atlas_has_paint():
        _busy[0] = True         # export names files by gender: it has to match the paint
        try:
            self.gender = _built_gender[0]
        finally:
            _busy[0] = False
        return
    lib = _kept_lib(self)
    if lib is None:
        _apply(self)        # the Mod Folder changed since: take the textures of the new pick
    else:
        _autobuild(self, lib=lib)


def _on_slot(p, section, key):
    """Another texture was switched on (or off) in one region: rebuild just that region, so
    paint elsewhere is kept. With unsaved paint in the region the switch is undone."""
    if _busy[0]:
        return
    prop = _prop(section, key)
    name = getattr(p, prop)
    if name == _built_names.get((section, key)):
        return
    linked = bool(linked_path(section))
    if switch_blocker(section, key):
        if (section, key) in _built_names:
            _busy[0] = True
            try:
                setattr(p, prop, _built_names[section, key])
            finally:
                _busy[0] = False
        return
    root = roots_for(p, current_lib(p))
    if not root:
        return
    msgs = []
    other_paint = section_has_paint(section)
    rgba = _read_atlas(ensure_atlas(section))
    atlas = outfit.nominal_width(rgba)
    new, _used = outfit.build_atlas(root, {key: name}, atlas, p.gender, log=msgs.append)
    x, y, w, h = outfit.region_rect(key, atlas)
    part = (slice(y, y + h), slice(x, x + w))
    rgba[part] = new[part]
    if linked:          # an untouched region of a library atlas: write it to the file
        path = linked_path(section)
        meta = outfit.read_meta(path)
        meta["slots"][key] = name
        meta["original"][key] = outfit.region_hashes(new)[key]
        try:
            outfit.write_meta(path, meta)
            save_linked(rgba, section)
        except OSError as exc:
            msgs.append("could not save atlas: %s" % exc)
        _built_names[section, key] = name
        _busy[0] = True         # a reload on the way may have put the old name back
        try:
            setattr(p, prop, name)
        finally:
            _busy[0] = False
        for m in msgs:
            print("[Elune M2] outfit:", m)
        return
    img = _write_atlas(section, rgba)
    for state in (_built, _saved):
        if section in state:
            state[section][part] = new[part]
    _built_names[section, key] = name
    if not other_paint:         # saving would make unsaved paint elsewhere look saved
        _store(section, img, msgs)
    for m in msgs:
        print("[Elune M2] outfit:", m)


def _cascade(p, *levels):
    """Reset each lower level to its first entry, then refill the regions."""
    if _busy[0]:
        return
    _busy[0] = True
    try:
        fns = {"source": _source_items, "tier": _tier_items, "armor": _armor_items,
               "color": _color_items}
        for name in levels:
            setattr(p, name, _first(fns[name], p))
    finally:
        _busy[0] = False
    _apply(p)


def _on_kind(self, context):
    _cascade(self, "source", "tier", "armor", "color")


def _on_source(self, context):
    _cascade(self, "tier", "armor", "color")


def _on_tier(self, context):
    _cascade(self, "armor", "color")


def _on_armor(self, context):
    _cascade(self, "color")


def _on_color(self, context):
    if not _busy[0]:
        _apply(self)


_found = {}     # search result text -> armor id


def _find_search(self, context, edit_text):
    idx = _index(self)
    hits = idx.search(edit_text, self.armor_type, self.source, self.tier) if idx and edit_text.strip() else []
    _found.clear()
    _found.update({text: gid for gid, text in hits})
    return [text for _, text in hits]


def _on_find(self, context):
    gid = _found.get(self.find)
    if _busy[0] or not gid:
        return
    idx = _index(self)
    if idx is None or gid not in idx.groups:
        return
    _busy[0] = True
    try:
        self.armor = idx.groups[gid]["gkey"]       # results already respect the filters above
        self.color = gid
        self.find = ""
    finally:
        _busy[0] = False
    _apply(self)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def _slot_search(key):
    def search(self, context, edit_text):
        lib = current_lib(self)
        root = roots_for(self, lib)
        names = outfit.component_names(root, key) if root else []
        idx = lib_index(self, lib) if root else None
        return (idx.match_bases(names, edit_text) if idx else
                [n for n in names if edit_text.lower() in n.lower()])[:500]
    return search


def _slot_prop(section, key, label):
    return StringProperty(
        name=label,
        description="%s texture that is on for the %s region; empty: none"
                    % (outfit.SECTIONS[section][0], label.lower()),
        search=_slot_search(key), search_options={"SORT"},
        update=lambda self, context: _on_slot(self, section, key),
    )


def _on_show(self, context):
    """Show / hide a section on the model. Only the view changes, never the paint."""
    for mat in bpy.data.materials:
        if mat.library is None and mat.node_tree:
            _set_show(mat, [getattr(self, prop) for prop in SHOW_PROPS])


def _set_show(mat, shown):
    for node in mat.node_tree.nodes:
        if node.label in SHOW_LABELS:
            node.inputs[1].default_value = float(shown[SHOW_LABELS.index(node.label)])


class M2OutfitProps(PropertyGroup):
    # the outfit and library the atlases were last built from; saved with the .blend
    built_gid: StringProperty(options={"HIDDEN"})
    built_lib: StringProperty(options={"HIDDEN"})
    skin_key: StringProperty(
        name="Race", default="",
        description="Race/gender folder of the character the library was set up for")
    skin_tone: IntProperty(
        name="Skin Tone", default=0, min=0, max=99, update=_on_skin,
        description="Which of the race's body skins (Skin00_NN) to lay the outfit over")
    mod_path: StringProperty(
        name="Mod Folder", subtype="DIR_PATH", update=_on_path,
        description="The mod's own folder (e.g. 'Cleavage For Days'). Its Item/TextureComponents "
                    "folder is found automatically. Its files replace the base game's of the "
                    "same name; everything it lacks is taken from the base game")
    mod_name: StringProperty(
        name="Mod Name", default="",
        description="Name of this mod in the asset library (World of Warcraft > <name>). Empty: "
                    "taken from the mod folder's name")
    mod_only: BoolProperty(
        name="Mod Outfits Only", default=False, update=_on_path,
        description="Only list outfits that have at least one texture in the mod folder")
    armor_type: EnumProperty(
        name="Type", items=_kind_items, update=_on_kind,
        description="Filter by armor class: cloth, leather, mail, plate, ...")
    color: EnumProperty(
        name="Colour", items=_color_items, update=_on_color,
        description="Colour variant of the chosen armor (each is named after its own item)")
    source: EnumProperty(
        name="Source", items=_source_items, update=_on_source,
        description="Where the armor comes from: raid, dungeon, other sets, ...")
    tier: EnumProperty(
        name="Expansion", items=_tier_items, update=_on_tier,
        description="Expansion the armor belongs to")
    find: StringProperty(
        name="Search", update=_on_find, search=_find_search, search_options={"SORT"},
        description="Search every armor by set, item, instance, expansion or type "
                    "(e.g. 'plate sunwell'). Picking a result selects it below")
    armor: EnumProperty(
        name="Armor", items=_armor_items, update=_on_armor,
        description="An armor set. Picking one fills the ticked regions with its pieces")
    gender: EnumProperty(
        name="Gender", default="f", update=_on_gender,
        items=[("m", "Male", "Prefer _m components, then unisex"),
               ("f", "Female", "Prefer _f components, then unisex")])
    lib_body: PointerProperty(
        name="Model", type=bpy.types.Object, poll=lambda self, ob: ob.type == "MESH",
        description="The body mesh the outfits are shown on. Its active material (the skin) gets the atlas")
    lib_robe: PointerProperty(
        name="Robe", type=bpy.types.Object, poll=lambda self, ob: ob.type == "MESH",
        description="The robe skirt mesh (geoset 1302), shown in renders of Robe outfits only")
    lib_legs: PointerProperty(
        name="Legs", type=bpy.types.Object, poll=lambda self, ob: ob.type == "MESH",
        description="The legs mesh (geoset 1301), hidden in renders of robe outfits")
    lib_full: BoolProperty(
        name="Garments", default=True,
        description="Render Library and Add Selected Armor also save each armor's Garments "
                    "atlas as a 32-bit TGA you can edit (about 4 MB each). Existing atlas files "
                    "are never overwritten")
    lib_extras: BoolProperty(
        name="Extras", default=False,
        description="Render Library and Add Selected Armor also save each armor's Extras atlas "
                    "(gloves, boots, belt, buckle, bracers) as a 32-bit TGA you can edit "
                    "(about 4 MB each). Existing atlas files are never overwritten")
    lib_size: IntProperty(
        name="Render Size", default=256, min=64, max=2048,
        description="Square size in pixels of each rendered thumbnail")
    export_all: BoolProperty(
        name="Export Unchanged Regions", default=False,
        description="Also write regions that are identical to what the tool built (taken from "
                    "the base game or already in the mod folder). Off: only edited regions "
                    "are exported")
    export_override: StringProperty(
        name="Export Folder", subtype="DIR_PATH", default="",
        description="Write the exported textures here instead of the Outfit Export Folder from "
                    "the add-on preferences, e.g. a mod's folder. Empty: use the preference")
    write_blp: BoolProperty(name="BLP", default=True)
    write_png: BoolProperty(name="PNG", default=True)
    show_garments: BoolProperty(
        name="Show Garments", default=True, update=_on_show,
        description="Show the Garments atlas (chest, sleeves, pants, robe) on the model")
    show_extras: BoolProperty(
        name="Show Extras", default=True, update=_on_show,
        description="Show the Extras atlas (gloves, boots, belt, bracers) on the model. Hide it "
                    "to paint the garments underneath")

    __annotations__.update({
        ("x_" if s else "") + k: _slot_prop(s, k, outfit.REGION_BY_KEY[k][1])
        for s, (_, keys) in enumerate(outfit.SECTIONS) for k in keys})
    __annotations__.update({"cand_" + k: StringProperty() for k, *_ in outfit.REGIONS})
    __annotations__.update({
        "use_" + k: BoolProperty(
            name=label, default=True,
            description="Picking an armor fills the %s region" % label.lower())
        for k, label, *_ in outfit.REGIONS})


# ---------------------------------------------------------------------------
# Atlas images
# ---------------------------------------------------------------------------
_built = {}          # section -> atlas as built from the texture files (export compares to it)
_saved = {}          # section -> atlas as last built or exported (what "unsaved paint" means)
_built_names = {}    # (section, region key) -> texture in the atlas
_built_gender = []


@persistent
def _on_load(*_):
    """Another file: drop what is known about the previous one's atlases and take this one's,
    as stored, as the starting point for telling new paint apart. How they were originally
    built is unknown, so the next export writes every region that has a texture on."""
    for state in (_built, _saved, _built_names, _built_gender):
        state.clear()
    p = getattr(bpy.context.scene, "m2_outfit", None)
    _disk.clear()
    for section, (_, keys) in enumerate(outfit.SECTIONS):
        img = _get_atlas(section)
        if p is not None and linked_path(section):
            if os.path.isfile(linked_path(section)):
                reload_linked(p, section)   # the file may have been edited since
                _built_gender[:] = [p.gender]
            else:
                print("[Elune M2] outfit: the atlas file is gone:", linked_path(section))
            continue
        if p is None or img is None or img.is_dirty or not img.size[0]:
            continue
        _saved[section] = _read_atlas(img)
        for key in keys:
            _built_names[section, key] = getattr(p, _prop(section, key))
        _built_gender[:] = [p.gender]


def _get_atlas(section=0):
    return bpy.data.images.get(ATLAS_NAMES[section])


def ensure_atlas(section=0, size=outfit.ATLAS_SIZE):
    """A section's atlas image, created fully transparent (size/2 square) if none exists yet,
    so an atlas node never lacks an image: a missing image draws opaque pink over the skin."""
    img = _get_atlas(section)
    if img is None:
        img = _write_atlas(section, np.zeros((size // 2, size // 2, 4), np.uint8))
        img.pack()
    return img


def _blank_image():
    """A transparent image for the Extras node while a flattened outfit image is shown."""
    img = bpy.data.images.get(BLANK_NAME)
    if img is None:
        img = bpy.data.images.new(BLANK_NAME, 4, 4, alpha=True)
        img.pixels.foreach_set(np.zeros(64, np.float32))
        img.pack()
    return img


def _read_atlas(img):
    w, h = img.size
    buf = np.empty(w * h * 4, np.float32)
    img.pixels.foreach_get(buf)
    arr = np.rint(np.clip(buf, 0, 1).reshape(h, w, 4) * 255).astype(np.uint8)
    return np.ascontiguousarray(arr[::-1])


def _write_atlas(section, rgba):
    h, size = rgba.shape[:2]
    img = _get_atlas(section)
    if img is not None and "m2_linked" in img:
        # never put other pixels into an image that saves to a library file
        new = bpy.data.images.new("M2_Outfit_New", size, h, alpha=True)
        new.alpha_mode = "STRAIGHT"
        img.user_remap(new)
        bpy.data.images.remove(img)
        new.name = ATLAS_NAMES[section]
        img = new
    if img is not None and tuple(img.size) != (size, h):
        bpy.data.images.remove(img)
        img = None
    if img is None:
        img = bpy.data.images.new(ATLAS_NAMES[section], size, h, alpha=True)
        img.alpha_mode = "STRAIGHT"
    _set_pixels(img, rgba)
    return img


def _set_pixels(img, rgba):
    img.pixels.foreach_set((rgba[::-1].astype(np.float32) / 255.0).reshape(-1))
    img.update()


# ---------------------------------------------------------------------------
# Atlases opened from library files
# ---------------------------------------------------------------------------
_disk = {}          # path -> file stamp when it was last read or written


def linked_path(section=0):
    """The library TGA a section's atlas belongs to, or '' (built from the game files)."""
    img = _get_atlas(section)
    return str(img.get("m2_linked", "")) if img is not None else ""


def linked_sections():
    return [s for s in range(len(outfit.SECTIONS)) if linked_path(s)]


def link_atlas(p, path, section=0):
    """Open the library atlas ``path`` as a section's atlas. Returns a problem to tell the
    user about, or ''."""
    if not os.path.isfile(path):
        return "The atlas file is gone: %s" % path
    try:
        new = bpy.data.images.load(path, check_existing=False)
    except RuntimeError as exc:
        return "Could not open %s: %s" % (path, exc)
    old = _get_atlas(section)
    if old is not None:
        old.user_remap(new)
        bpy.data.images.remove(old)
    new.name = ATLAS_NAMES[section]
    new["m2_linked"] = path
    reload_linked(p, section)
    _add_missing_layers()
    return outfit.atlas_problem(path)


def reload_linked(p, section=0):
    """Read the linked file again, dropping unsaved paint, with the textures it was made of."""
    img, path = _get_atlas(section), linked_path(section)
    img.alpha_mode = "STRAIGHT"
    img.reload()
    _saved[section] = _read_atlas(img)
    _built.pop(section, None)
    _disk[path] = outfit.file_stamp(path)
    meta = outfit.read_meta(path)
    was, _busy[0] = _busy[0], True
    try:
        for key in outfit.SECTIONS[section][1]:
            if meta is not None:
                setattr(p, _prop(section, key), meta["slots"].get(key, ""))
            _built_names[section, key] = getattr(p, _prop(section, key))
    finally:
        _busy[0] = was


def changed_on_disk(section=0):
    """True if a linked file was written by something else since it was last read."""
    path = linked_path(section)
    return bool(path) and outfit.file_stamp(path) != _disk.get(path)


def sync_linked(p, section=0):
    """Bring a linked atlas up to date with its file. Returns why it can't be used, or ''."""
    path = linked_path(section)
    if not path:
        return ""
    if not os.path.isfile(path):
        return "The atlas file is gone: %s" % path
    if changed_on_disk(section):
        if section_has_paint(section):
            return ("The atlas file changed on disk and there is also unsaved paint in Blender. "
                    "Use Reload from Disk (keeps the file) or Save Atlas (keeps the paint).")
        reload_linked(p, section)
    return outfit.atlas_problem(path)


def save_linked(rgba=None, section=0):
    """Write a section's atlas to its library file."""
    img, path = _get_atlas(section), linked_path(section)
    if rgba is None:
        rgba = _read_atlas(img)
    outfit.write_tga(path, rgba)
    img.reload()                # same pixels; clears Blender's unsaved flag
    _saved[section] = rgba.copy()
    _disk[path] = outfit.file_stamp(path)


def switch_blocker(section, key):
    """Why the texture of a region can't be switched now, or ''."""
    p = bpy.context.scene.m2_outfit
    problem = mod_problem(p, current_lib(p))
    if problem:
        return problem
    if not linked_path(section):
        if region_unsaved(section, key):
            return ("This region has unsaved paint. Export it (or Discard Paint & Rebuild) "
                    "before switching its texture.")
        return ""
    if section_has_paint(section):
        return "Save Atlas (or Reload from Disk) before switching a texture."
    if changed_on_disk(section):    # nothing to lose: look at what is in the file now
        reload_linked(p, section)
    path = linked_path(section)
    problem = outfit.atlas_problem(path)
    if problem:
        return problem
    meta = outfit.read_meta(path)
    if meta is None:
        return "The atlas has no .json file beside it, so edits in it can't be told apart."
    if outfit.region_hashes(_read_atlas(_get_atlas(section)))[key] != meta["original"].get(key):
        return ("This region of the atlas file has been edited; switching would overwrite it. "
                "(To start this outfit over, delete its .tga and render it again.)")
    return ""


def section_has_paint(section):
    """True if the user has painted on a section's atlas since it was built or exported.

    Blender marks the image dirty for any pixel write, including our own rebuilds, so
    ``is_dirty`` alone can't be used.
    """
    img = _get_atlas(section)
    if img is None or not img.is_dirty:
        return False
    saved = _saved.get(section)
    if saved is None:
        return True
    cur = _read_atlas(img)
    return cur.shape != saved.shape or not np.array_equal(cur, saved)


def atlas_has_paint():
    return any(section_has_paint(s) for s in range(len(outfit.SECTIONS)))


def region_unsaved(section, key):
    """``section_has_paint`` for one region."""
    img = _get_atlas(section)
    if img is None or not img.is_dirty:
        return False
    saved = _saved.get(section)
    if saved is None:
        return True
    cur = _read_atlas(img)
    return cur.shape != saved.shape or key in differing_regions(cur, saved)


def differing_regions(a, b):
    """Region keys whose pixels differ between two atlas arrays of one size."""
    atlas = outfit.nominal_width(a)
    out = set()
    for key, *_ in outfit.REGIONS:
        x, y, w, h = outfit.region_rect(key, atlas)
        if not np.array_equal(a[y:y + h, x:x + w], b[y:y + h, x:x + w]):
            out.add(key)
    return out


def changed_regions(rgba, built, slots, export_all=False):
    """(region keys to export or None for all, how many unchanged regions are left out,
    painted region keys that have no texture to be written to).

    A region is unchanged when it matches what the tool built into the atlas, i.e. it was
    not painted on: it came from the base game (or is already in the mod folder), so exporting
    it would only add files the mod doesn't need. Without a build to compare against, or with
    ``export_all``, every selected region is exported."""
    keys = {k for k, v in slots.items() if v}
    if built is None or built.shape != rgba.shape:
        # a region with no texture on is built empty, so anything there is paint
        return None, 0, differing_regions(rgba, np.zeros_like(rgba)) - keys
    painted = differing_regions(rgba, built)
    stray = painted - keys
    if export_all:
        return None, 0, stray
    return painted & keys, len(keys - painted), stray


def memory_image(name, rgba):
    """A temporary image holding ``rgba``, apart from the shared atlases; never saved."""
    h, w = rgba.shape[:2]
    img = bpy.data.images.new(name, w, h, alpha=True)
    img.alpha_mode = "STRAIGHT"
    _set_pixels(img, rgba)
    return img


def edited_regions(rgba, meta, slots, export_all=False):
    """``changed_regions`` for a library atlas: compared to the hashes taken when the file was
    generated, so edits are still known after a restart."""
    keys = {k for k, v in slots.items() if v}
    if meta is None:
        return changed_regions(rgba, None, slots, export_all)
    now = outfit.region_hashes(rgba)
    painted = {k for k in now if now[k] != meta["original"].get(k)}
    stray = painted - keys
    if export_all:
        return None, 0, stray
    return painted & keys, len(keys - painted), stray


def _save_atlas(section, img, folder):
    """Write the atlas PNG into ``folder`` and make the image file-backed."""
    os.makedirs(folder, exist_ok=True)
    img.filepath_raw = os.path.join(folder, ATLAS_FILES[section])
    img.file_format = "PNG"
    img.save()
    if img.packed_file is not None:
        img.unpack(method="REMOVE")


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------
class M2_OT_outfit_rescan(Operator):
    bl_idname = "m2.outfit_rescan"
    bl_label = "Rescan Components"
    bl_description = "Re-read the components folder (after adding or removing files)"

    def execute(self, context):
        _on_path(context.scene.m2_outfit, context)
        return {"FINISHED"}


def skin_image(p):
    """The skin of the loaded race as a Blender image (BLP converted to PNG), or None."""
    path = skin_file(p)
    if not os.path.isfile(path):
        return None
    try:
        if path.lower().endswith(".blp"):
            png = os.path.join(bpy.app.tempdir, os.path.basename(path) + ".png")
            outfit.textures.blp_to_png(path, png)
            path = png
        return bpy.data.images.load(path, check_existing=True)
    except (OSError, RuntimeError, outfit.textures.BLPError):
        return None


class M2_OT_outfit_rebuild(Operator):
    bl_idname = "m2.outfit_rebuild"
    bl_label = "Discard Paint & Rebuild"
    bl_description = ("Throw away the unsaved paint on both atlases and load the chosen armor "
                      "again. Library atlas files are only read, never overwritten")

    def execute(self, context):
        p = context.scene.m2_outfit
        _apply(p, force=True, lib=_kept_lib(p))
        return {"FINISHED"}


def ensure_atlas_uv(mesh):
    """Give ``mesh`` the atlas UV map and make it the active one (the one texture painting
    uses); the original stays the render map so the skin underlay keeps its own coordinates."""
    if mesh.library is None and uvs.add_atlas_uv(mesh):
        mesh.uv_layers[uvs.ATLAS_UV].active = True


def assign_atlas(mat, skin=None, atlas=None, extras=None):
    """Lay the atlases over ``mat``'s existing base colour (``skin`` is used if it has none):
    skin, then Garments, then Extras. ``atlas`` (and ``extras``) are one outfit's own images,
    shown instead of the two shared atlases."""
    mat.use_nodes = True
    nt = mat.node_tree

    def find(label):
        return next((n for n in nt.nodes if n.label == label), None)

    def new(kind, label, location):
        node = nt.nodes.new(kind)
        node.label = label
        node.location = location
        return node

    uvn = find("Outfit Atlas UV") or new("ShaderNodeUVMap", "Outfit Atlas UV", (-900, 0))
    uvn.uv_map = uvs.ATLAS_UV
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        out = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None) \
            or nt.nodes.new("ShaderNodeOutputMaterial")
        nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    scene_props = getattr(bpy.context.scene, "m2_outfit", None)
    nodes = []
    for section, label in enumerate(NODE_LABELS):
        y = -320 * section
        node = find(label)
        if node is None:
            node = new("ShaderNodeTexImage", label, (-700, y))
            nt.links.new(uvn.outputs["UV"], node.inputs["Vector"])
        if atlas is None:
            node.image = ensure_atlas(section)
        else:
            node.image = atlas if section == 0 else extras or _blank_image()
        node.extension = "CLIP"             # the head area beyond the square shows plain skin
        nodes.append(node)
        show = find(SHOW_LABELS[section])
        if show is None:
            show = new("ShaderNodeMath", SHOW_LABELS[section], (-400, y - 100))
            show.operation = "MULTIPLY"
            nt.links.new(node.outputs["Alpha"], show.inputs[0])
        mix = find(MIX_LABELS[section])
        if mix is None:
            # Lay the section over whatever already feeds the colour (the main skin, then
            # the section below), leaving that setup untouched underneath.
            under = bsdf.inputs["Base Color"].links
            under = under[0].from_socket if under else None
            if under is None and skin is not None:
                sn = new("ShaderNodeTexImage", "Outfit Skin", (-700, 320))
                sn.image = skin
                under = sn.outputs["Color"]
            mix = new("ShaderNodeMix", MIX_LABELS[section], (-220 + 180 * section, 150))
            mix.data_type = "RGBA"
            if under is not None:
                nt.links.new(under, mix.inputs[6])
            nt.links.new(node.outputs["Color"], mix.inputs[7])
            nt.links.new(mix.outputs[2], bsdf.inputs["Base Color"])
        nt.links.new(show.outputs[0], mix.inputs[0])
    # an outfit's own images are always shown whole; the shared atlases follow the panel
    _set_show(mat, [atlas is not None or scene_props is None or getattr(scene_props, prop)
                    for prop in SHOW_PROPS])
    for ob in bpy.data.objects:
        if ob.type == "MESH" and any(s.material is mat for s in ob.material_slots):
            ensure_atlas_uv(ob.data)
    nt.nodes.active = nodes[0]


class M2_OT_outfit_toggle(Operator):
    bl_idname = "m2.outfit_toggle"
    bl_label = "Toggle Outfit Texture"
    bl_description = ("Switch this texture on or off. One texture per region can be on in each "
                      "section; it is the file your paint there is exported to")

    section: IntProperty()
    region: StringProperty()
    texture: StringProperty()

    def execute(self, context):
        p = context.scene.m2_outfit
        prop = _prop(self.section, self.region)
        blocker = switch_blocker(self.section, self.region)
        if blocker:
            self.report({"ERROR"}, blocker)
            return {"CANCELLED"}
        setattr(p, prop, "" if getattr(p, prop) == self.texture else self.texture)
        return {"FINISHED"}


class M2_OT_outfit_paint_section(Operator):
    bl_idname = "m2.outfit_paint_section"
    bl_label = "Paint This Section"
    bl_description = "Show this section and make its atlas the one texture painting draws on"

    section: IntProperty()

    def execute(self, context):
        p = context.scene.m2_outfit
        setattr(p, SHOW_PROPS[self.section], True)
        img = ensure_atlas(self.section)
        for mat in bpy.data.materials:
            if mat.library is not None or not mat.node_tree:
                continue
            nt = mat.node_tree
            node = next((n for n in nt.nodes if n.label == NODE_LABELS[self.section]), None)
            if node is None:
                continue
            nt.nodes.active = node
            slots = list(mat.texture_paint_images)
            if img in slots:
                mat.paint_active_slot = slots.index(img)
        context.scene.tool_settings.image_paint.canvas = img
        return {"FINISHED"}


def _linked_conflicts():
    """Open sections whose file changed on disk while there is unsaved paint on them."""
    return [s for s in linked_sections() if changed_on_disk(s) and section_has_paint(s)]


class M2_OT_outfit_save_atlas(Operator):
    bl_idname = "m2.outfit_save_atlas"
    bl_label = "Save Atlas"
    bl_description = "Save the paint on the open atlases into their TGA files"

    @classmethod
    def poll(cls, context):
        return bool(linked_sections())

    def invoke(self, context, event):
        if _linked_conflicts():
            # saving would replace what the other program wrote
            return context.window_manager.invoke_confirm(
                self, event, title="Overwrite the file changed on disk?",
                confirm_text="Overwrite", icon="ERROR")
        return self.execute(context)

    def execute(self, context):
        painted = [s for s in linked_sections() if section_has_paint(s)]
        if not painted:
            self.report({"INFO"}, "No unsaved paint on the open atlas files.")
            return {"CANCELLED"}
        try:
            for section in painted:
                save_linked(section=section)
        except OSError as exc:
            self.report({"ERROR"}, "Could not save (is the file open elsewhere?): %s" % exc)
            return {"CANCELLED"}
        self.report({"INFO"}, "Saved %s" % ", ".join(
            os.path.basename(linked_path(s)) for s in painted))
        return {"FINISHED"}


class M2_OT_outfit_reload_atlas(Operator):
    bl_idname = "m2.outfit_reload_atlas"
    bl_label = "Reload from Disk"
    bl_description = "Read the open atlas files again, e.g. after saving them in Photoshop"

    @classmethod
    def poll(cls, context):
        return bool(linked_sections())

    def invoke(self, context, event):
        if any(section_has_paint(s) for s in linked_sections()):
            return context.window_manager.invoke_confirm(
                self, event, title="Discard the unsaved paint in Blender?",
                confirm_text="Reload", icon="ERROR")
        return self.execute(context)

    def execute(self, context):
        done, problems = [], []
        for section in linked_sections():
            path = linked_path(section)
            if not os.path.isfile(path):
                problems.append("The atlas file is gone: %s" % path)
                continue
            reload_linked(context.scene.m2_outfit, section)
            problem = outfit.atlas_problem(path)
            if problem:
                problems.append(problem)
            else:
                done.append(os.path.basename(path))
        if problems:
            self.report({"ERROR"}, " ".join(problems))
            return {"FINISHED"} if done else {"CANCELLED"}
        self.report({"INFO"}, "Reloaded %s" % ", ".join(done))
        return {"FINISHED"}


class M2_OT_outfit_export(Operator):
    bl_idname = "m2.outfit_export"
    bl_label = "Export Outfit Textures"
    bl_description = "Split the edited atlas back into its regions and save them as PNG/BLP"

    @classmethod
    def poll(cls, context):
        return any(_get_atlas(s) is not None for s in range(len(outfit.SECTIONS)))

    def execute(self, context):
        p = context.scene.m2_outfit
        lib = current_lib(p)
        root = roots_for(p, lib)
        out_dir = export_dir(p)
        if not out_dir:
            self.report({"ERROR"}, "Set an Export Folder here or the Outfit Export Folder in "
                                   "the add-on preferences first.")
            return {"CANCELLED"}
        if root is None:
            self.report({"ERROR"}, mod_problem(p, lib))
            return {"CANCELLED"}
        if not (p.write_blp or p.write_png):
            self.report({"ERROR"}, "Enable BLP and/or PNG output.")
            return {"CANCELLED"}
        sections = [{k: v for k, v in _slots(p, s).items() if v}
                    for s in range(len(outfit.SECTIONS))]
        if not any(sections):
            self.report({"ERROR"}, "No armour components selected.")
            return {"CANCELLED"}
        if any(outfit.LAYER_SEP in v for slots in sections for v in slots.values()):
            self.report({"ERROR"}, "This file was set up with the single atlas: pick the armor "
                                   "again first.")
            return {"CANCELLED"}
        # pick up edits made in another program
        problem = next(filter(None, (sync_linked(p, s) for s in linked_sections())), "")
        if problem:
            self.report({"ERROR"}, problem)
            return {"CANCELLED"}
        sections = [{k: v for k, v in _slots(p, s).items() if v}
                    for s in range(len(outfit.SECTIONS))]
        msgs, written, skipped, lost = [], [], 0, []
        try:
            for section, slots in enumerate(sections):
                img = _get_atlas(section)
                if img is None:
                    continue
                rgba = _read_atlas(img)
                linked = linked_path(section)
                if linked:
                    only, left_out, stray = edited_regions(
                        rgba, outfit.read_meta(linked), slots, p.export_all)
                else:
                    only, left_out, stray = changed_regions(
                        rgba, _built.get(section), slots, p.export_all)
                skipped += left_out
                written += outfit.split_atlas(
                    rgba, root, slots, out_dir, p.gender, only=only,
                    native_size=True, write_png=p.write_png,
                    write_blp=p.write_blp, log=msgs.append)
                lost += ["%s %s" % (outfit.SECTIONS[section][0],
                                    outfit.REGION_BY_KEY[k][1]) for k in sorted(stray)]
                if linked:
                    if section_has_paint(section):
                        save_linked(rgba, section)
                elif not stray:     # else left unsaved, so it isn't silently overwritten
                    _save_atlas(section, img, out_dir)
                    _saved[section] = rgba
        except OSError as exc:
            self.report({"ERROR"}, "Export failed: %s" % exc)
            return {"CANCELLED"}
        finally:
            outfit.clear_cache()        # the export may have added files to the mod folder
        for m in msgs:
            print("[Elune M2] outfit:", m)
        text = "Wrote %d file(s) to %s%s" % (
            len(written), out_dir,
            "; left out %d unchanged region(s)" % skipped if skipped else "")
        if lost:
            self.report({"WARNING"}, "NOT exported, painted where no texture is on: %s. %s"
                        % (", ".join(lost), text))
        else:
            self.report({"INFO"}, text)
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Panels
# ---------------------------------------------------------------------------
class _OutfitPanel:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "M2"


class VIEW3D_PT_m2_outfit(_OutfitPanel, Panel):
    bl_idname = "VIEW3D_PT_m2_outfit"
    bl_label = "M2 Outfit Textures"

    def draw(self, context):
        layout = self.layout
        p = context.scene.m2_outfit
        col = layout.column(align=True)
        col.operator("m2.open_preferences", icon="PREFERENCES")
        if not prefs.path("game_path") and not prefs.path("components_path"):
            col.label(text="Set the Game Export Folder in the add-on preferences", icon="ERROR")
        col.prop(p, "mod_path")
        if p.mod_path:
            col.prop(p, "mod_name", placeholder=mod_name(p))
            col.prop(p, "mod_only")
        row = layout.row(align=True)
        row.prop(p, "gender", expand=True)

        box = layout.box()
        row = box.row()
        row.label(text="Armor", icon="MATCLOTH")
        row.operator("m2.outfit_rescan", text="", icon="FILE_REFRESH")
        box.prop(p, "find", icon="VIEWZOOM")
        box.prop(p, "armor_type")
        box.prop(p, "source")
        box.prop(p, "tier")
        box.prop(p, "armor", text="")
        box.prop(p, "color", text="")
        opened = linked_sections()
        if opened:
            file = layout.box()
            for section in opened:
                file.label(text=os.path.basename(linked_path(section)), icon="FILE_IMAGE")
                if changed_on_disk(section):
                    file.label(text="Changed on disk: reload it", icon="ERROR")
            path = linked_path(opened[0])
            row = file.row(align=True)
            row.operator("m2.outfit_save_atlas", text="Save", icon="FILE_TICK")
            row.operator("m2.outfit_reload_atlas", text="Reload", icon="FILE_REFRESH")
            row.operator("wm.path_open", text="Folder",
                         icon="FILE_FOLDER").filepath = os.path.dirname(path)
            file.operator("m2.outfit_rerender", icon="RENDER_STILL")
        if atlas_has_paint():
            warn = layout.box()
            warn.label(text="There is unsaved paint. Picking other armor", icon="BRUSH_DATA")
            warn.label(text="won't overwrite it; export it or discard it.")
            warn.operator("m2.outfit_rebuild", icon="TRASH")


class VIEW3D_PT_m2_outfit_regions(_OutfitPanel, Panel):
    bl_idname = "VIEW3D_PT_m2_outfit_regions"
    bl_label = "Textures"
    bl_parent_id = "VIEW3D_PT_m2_outfit"

    def draw(self, context):
        p = context.scene.m2_outfit
        for section, (title, keys) in enumerate(outfit.SECTIONS):
            box = self.layout.box()
            row = box.row(align=True)
            row.label(text="%d: %s" % (section + 1, title))
            shown = getattr(p, SHOW_PROPS[section])
            row.prop(p, SHOW_PROPS[section], text="", icon="HIDE_OFF" if shown else "HIDE_ON")
            op = row.operator("m2.outfit_paint_section", text="Paint", icon="BRUSH_DATA")
            op.section = section
            col = box.column(align=True)
            for key in keys:
                on = getattr(p, _prop(section, key))
                cands = getattr(p, "cand_" + key).split(outfit.LAYER_SEP)
                names = outfit.split_sections(key, [n for n in cands if n])[section]
                if on and on not in names:
                    names.insert(0, on)
                if not names:
                    continue
                col.label(text=outfit.REGION_BY_KEY[key][1])
                for name in names:
                    op = col.operator("m2.outfit_toggle", text=name, depress=name == on,
                                      icon="CHECKBOX_HLT" if name == on else "CHECKBOX_DEHLT")
                    op.section, op.region, op.texture = section, key, name
                col.separator(factor=0.3)


class VIEW3D_PT_m2_outfit_fill(_OutfitPanel, Panel):
    bl_idname = "VIEW3D_PT_m2_outfit_fill"
    bl_label = "Regions to Fill"
    bl_parent_id = "VIEW3D_PT_m2_outfit"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        p = context.scene.m2_outfit
        self.layout.label(text="Picking an armor fills the ticked regions", icon="INFO")
        grid = self.layout.grid_flow(columns=2, align=True)
        for key, *_ in outfit.REGIONS:
            grid.prop(p, "use_" + key)


class VIEW3D_PT_m2_outfit_export(_OutfitPanel, Panel):
    bl_idname = "VIEW3D_PT_m2_outfit_export"
    bl_label = "Export"
    bl_parent_id = "VIEW3D_PT_m2_outfit"

    def draw(self, context):
        p = context.scene.m2_outfit
        box = self.layout
        row = box.row(align=True)
        row.prop(p, "write_blp", toggle=True)
        row.prop(p, "write_png", toggle=True)
        box.prop(p, "export_all")
        box.prop(p, "export_override", placeholder=prefs.path("export_path") or "Preferences > Outfit Export Folder")
        row = box.row()
        row.scale_y = 1.4
        row.operator("m2.outfit_export", icon="EXPORT")


_classes = (
    M2OutfitProps,
    M2_OT_outfit_rescan,
    M2_OT_outfit_rebuild,
    M2_OT_outfit_toggle,
    M2_OT_outfit_paint_section,
    M2_OT_outfit_save_atlas,
    M2_OT_outfit_reload_atlas,
    M2_OT_outfit_export,
    VIEW3D_PT_m2_outfit,
    VIEW3D_PT_m2_outfit_regions,
    VIEW3D_PT_m2_outfit_fill,
    VIEW3D_PT_m2_outfit_export,
)


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.m2_outfit = PointerProperty(type=M2OutfitProps)
    bpy.app.handlers.load_post.append(_on_load)
    from . import outfit_library, outfit_drop
    outfit_library.register()
    outfit_drop.register()


def unregister():
    from . import outfit_library, outfit_drop
    outfit_drop.unregister()
    outfit_library.unregister()
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    del bpy.types.Scene.m2_outfit
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
