"""Drag-and-drop for the outfit asset library.

The library's Material assets are placeholders that only carry an outfit id. When one is dropped
on a model, Blender puts it in the object's material slot. This handler notices that, puts the
slot's previous material back, selects the outfit in the Outfit panel (opening its
library atlas file, if it has one, else building the atlas from the user's own game files) and
lays the atlases over the material. If the game files aren't available, the atlas file is shown
for preview only.

Undo: the result is pushed as its own undo step, and undo / redo step straight over the state in
between (placeholder in the slot). Materials are remembered by name only: a stored bpy reference
dangles after undo, and writing it into a slot crashes Blender.
"""

import os

import bpy
from bpy.app.handlers import persistent

_prev = {}          # (object name, slot index) -> key of the last real (non-outfit) material
_pending = set()    # object names with a drop waiting for the timer
_busy = [False]
_skip = [None]      # "undo" / "redo" while stepping over a placeholder state


def _is_outfit(mat):
    return mat is not None and "m2_outfit_id" in mat.keys()


def _seed(ob):
    for i, slot in enumerate(ob.material_slots):
        mat = slot.material
        if mat is not None and not _is_outfit(mat):
            mat = mat.original      # never the depsgraph's temporary copy
            _prev[(ob.name, i)] = (mat.name, mat.library.filepath if mat.library else None)


def _seed_all():
    for ob in bpy.data.objects:
        if ob.type == "MESH":
            _seed(ob)


def _has_placeholder():
    return any(_is_outfit(s.material) for ob in bpy.data.objects if ob.type == "MESH"
               for s in ob.material_slots)


def _history_op(name, **kwargs):
    """Run ``bpy.ops.ed.<name>`` from a timer, which has no window of its own. False if it
    could not run."""
    windows = bpy.context.window_manager.windows
    if not windows:             # background mode: there is no undo history to keep
        return False
    with bpy.context.temp_override(window=windows[0]):
        op = getattr(bpy.ops.ed, name)
        return op.poll() and "FINISHED" in op(**kwargs)


def _message(text, icon="INFO"):
    def draw(self, context):
        self.layout.label(text=text)
    bpy.context.window_manager.popup_menu(draw, title="Outfit", icon=icon)
    print("[Elune M2] outfit drop:", text)


def _library_file(mat, prop="m2_atlas"):
    """An atlas file the library stored for this outfit, or '' (none was made, or the file was
    deleted: that atlas is then built from the game files)."""
    rel = mat.get(prop)
    if not rel:
        return ""
    from . import prefs
    folders = [prefs.path("lib_path")]
    if mat.library is not None:
        folders.append(os.path.dirname(bpy.path.abspath(mat.library.filepath)))
    for folder in folders:
        path = os.path.join(folder, *rel.split("/")) if folder else ""
        if os.path.isfile(path):
            return path
    return ""


def _handle(ob_name):
    """Undo the material swap of one object and apply the dropped outfit."""
    from . import outfit, outfit_ui
    ob = bpy.data.objects.get(ob_name)
    if ob is None:
        return
    p = bpy.context.scene.m2_outfit
    dropped = None
    for i, slot in enumerate(ob.material_slots):
        mat = slot.material
        if not _is_outfit(mat):
            continue
        dropped = mat
        key = _prev.get((ob.name, i))
        keep = bpy.data.materials.get(key) if key else None
        if keep is None and p.lib_body is not None:
            keep = p.lib_body.active_material      # model material chosen in the library panel
        slot.material = keep
        target = keep
        break
    if dropped is None:
        return
    gid, gender = dropped["m2_outfit_id"], dropped.get("m2_gender")
    name = dropped.name
    lib = str(dropped.get("m2_mod", ""))        # base game or mod: the asset's, not the panel's
    file = _library_file(dropped)
    extra = _library_file(dropped, "m2_extras")
    try:
        if dropped.users == 0 and dropped.library is None:
            bpy.data.materials.remove(dropped)
    except (ReferenceError, RuntimeError):
        pass
    if target is None:
        _message("'%s' has no material to put the outfit on." % ob.name, "ERROR")
        return
    if outfit_ui.atlas_has_paint():
        _message("The outfit atlas has unsaved paint; export or discard it first.", "ERROR")
        return
    # the dropped outfit becomes the panel's current one, so painting and export act on it
    editable = file if file.lower().endswith(".tga") else None    # older libraries stored PNGs
    extra = extra if extra.lower().endswith(".tga") else None
    wrong_mod = outfit_ui.mod_problem(p, lib)
    if (not wrong_mod
            and outfit_ui.select_outfit(p, gid, gender, atlas=editable, lib=lib, extras=extra)
            and outfit_ui._get_atlas() is not None):
        outfit_ui.assign_atlas(target, outfit_ui.skin_image(p))
        problem = " ".join(filter(None, (outfit.atlas_problem(x)
                                         for x in (editable, extra) if x)))
        if problem:
            _message(problem, "ERROR")
    elif file:
        # its game files aren't available: show the library's image, which export can't split
        atlas = bpy.data.images.load(file, check_existing=False)
        atlas.alpha_mode = "STRAIGHT"
        outfit_ui.assign_atlas(target, outfit_ui.skin_image(p), atlas=atlas)
        _message("'%s' is shown for preview only, so Export still targets the previous outfit. %s"
                 % (name, wrong_mod or "It is not in the current Components / Mod folders."),
                 "ERROR")
    else:
        _message(wrong_mod or
                 "Outfit not found in the current Components / Mod folders: %s" % name, "ERROR")
        return
    _seed(ob)


def _run():
    _busy[0] = True
    handled = bool(_pending)
    try:
        for name in list(_pending):
            _pending.discard(name)
            try:
                _handle(name)
            except Exception as exc:         # never let a timer error spam the console forever
                print("[Elune M2] outfit drop failed:", exc)
        if handled:
            _history_op("undo_push", message="Apply Outfit")
    finally:
        _busy[0] = False
    return None


@persistent
def _on_depsgraph(scene, depsgraph):
    if _busy[0] or _skip[0]:
        return
    for u in depsgraph.updates:
        idb = u.id.original
        # A drop onto a data-linked slot changes the Mesh, so the update arrives for the mesh
        # (and sometimes only for it), not for the object.
        if isinstance(idb, bpy.types.Object):
            obs = [idb]
        elif isinstance(idb, bpy.types.Mesh):
            obs = [o for o in bpy.data.objects if o.data is idb]
        else:
            continue
        for ob in obs:
            if ob.type != "MESH":
                continue
            if any(_is_outfit(s.material) for s in ob.material_slots):
                if not _pending:
                    bpy.app.timers.register(_run, first_interval=0.0)
                _pending.add(ob.name)
            else:
                _seed(ob)


def _step_over():
    # the undo / redo fires _on_history again, which clears _skip once off the placeholder
    if _skip[0] and _history_op(_skip[0]) and _skip[0]:
        return 0.0
    _skip[0] = None
    return None


def _on_history(direction):
    _pending.clear()
    if _has_placeholder():
        _skip[0] = direction
        if not bpy.app.timers.is_registered(_step_over):
            bpy.app.timers.register(_step_over, first_interval=0.0)
    else:
        _skip[0] = None
        _seed_all()


@persistent
def _on_undo(*_):
    _on_history("undo")


@persistent
def _on_redo(*_):
    _on_history("redo")


@persistent
def _on_load(*_):
    _prev.clear()
    _pending.clear()
    _skip[0] = None
    _seed_all()


def _handlers():
    h = bpy.app.handlers
    return ((h.depsgraph_update_post, _on_depsgraph), (h.load_post, _on_load),
            (h.undo_post, _on_undo), (h.redo_post, _on_redo))


def register():
    for lst, fn in _handlers():
        if fn not in lst:
            lst.append(fn)
    try:
        _seed_all()
    except AttributeError:      # bpy.data is restricted while the add-on registers
        pass


def unregister():
    for lst, fn in _handlers():
        if fn in lst:
            lst.remove(fn)
    _prev.clear()
    _pending.clear()
    _skip[0] = None
