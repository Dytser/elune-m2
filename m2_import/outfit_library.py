"""Outfit asset library: render every outfit in the current filter on the user's own model.

For each outfit matching the Type / Source / Expansion filters the atlases are built, laid over
the model's skin, rendered with the scene camera and pose, and stored as a Material asset
(preview = the render, outfit id in the ``m2_outfit_id`` custom property) in a .blend that
Blender's Asset Browser can index. A single armor can also be added on its own. Optionally
each outfit's Garments and Extras atlases are saved as editable 32-bit TGAs (``m2_atlas``,
``m2_extras``); an existing one is never overwritten, and the thumbnail is rendered from it.
An atlas without a file is built from the user's own game files.
"""

import os
import re
import subprocess
import uuid

import bpy
import numpy as np
from bpy.types import Operator, Panel

from . import outfit, outfit_index, outfit_ui, prefs

# Camera rig + lighting shipped with the add-on (tools/AssetLibrary-Setup.blend).
DEFAULT_RIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "tools", "AssetLibrary-Setup.blend")
PREVIEW = 256       # asset thumbnail size
WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "outfit_preview_worker.py")


def _shrink(arr, size):
    """(h, w, 4) float image -> at most ``size`` px high/wide by whole-factor box averaging."""
    h, w, _ = arr.shape
    f = max(1, min(w, h) // size)
    while f > 1 and (h % f or w % f):
        f -= 1
    if f > 1:
        arr = arr.reshape(h // f, f, w // f, f, 4).mean((1, 3))
    return np.ascontiguousarray(arr, dtype=np.float32)


def _thumbnail(path):
    """A rendered PNG as the (h, w, 4) float pixels of an asset thumbnail."""
    img = bpy.data.images.load(path)
    try:
        w, h = img.size
        buf = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(buf)
        return _shrink(buf.reshape(h, w, 4), PREVIEW)
    finally:
        bpy.data.images.remove(img)


def library_blends(lib, mod=""):
    """The library .blend files that can hold an outfit of the base game or of ``mod``."""
    mod_head = "Outfits - Mod "
    head = mod_head + outfit.safe_name(mod) + " - " if mod else "Outfits - "
    return [os.path.join(lib, n) for n in sorted(os.listdir(lib))
            if n.startswith(head) and n.endswith(".blend")
            and (mod or not n.startswith(mod_head))]


def library_assets(blends):
    """``{(outfit id, gender): asset name}`` of what library files hold. They are read apart
    from the open file, which gets nothing from them. Raises OSError for an unreadable one."""
    found = {}
    for blend in blends:
        with bpy.data.temp_data() as temp:
            with temp.libraries.load(blend, assets_only=True) as (src, dst):
                dst.materials = list(src.materials)
            for m in dst.materials:
                if m is not None and "m2_outfit_id" in m.keys():
                    found[m["m2_outfit_id"], m.get("m2_gender")] = m.name
    return found


def _save_assets(blend, mats, append):
    """Write assets as a library file, or with ``append`` add them to an existing one, leaving
    what it holds as it is. False if that failed."""
    if not (append and os.path.isfile(blend)):
        bpy.data.libraries.write(blend, set(mats), fake_user=True, compress=True)
        return True
    source = os.path.join(bpy.app.tempdir, "m2_asset.blend")
    bpy.data.libraries.write(source, set(mats), fake_user=True)
    return _run_worker(blend, "add", source) == len(mats)


CATS_FILE = "blender_assets.cats.txt"
_CATS_HEAD = """# This is an Asset Catalog Definition file for Blender.
#
# Empty lines and lines starting with `#` will be ignored.
# The first non-ignored line should be the version indicator.
# Other lines are of the format "UUID:catalog/path/for/assets:simple catalog name"

VERSION 1

"""


def _cat_part(text):
    return re.sub(r"[:/\\]+", " ", text).strip() or "Other"


ROOT_CAT = "World of Warcraft"
BASE_CAT = "Base"


def catalog_path(g, mod=""):
    """Catalog of an outfit: World of Warcraft / Base / Type / Source / Expansion.

    A mod's outfits go in their own catalog, World of Warcraft / <mod> / Type / Source (no
    expansion level), so base-game and modded outfits never mix."""
    parts = (_cat_part(dict(outfit_index.TYPES).get(g["kind"], g["kind"])),
             _cat_part(outfit_index.SOURCE_LABEL[g["source"]].split(" (")[0]))
    if not mod:         # expansions sort the base game; a mod's outfits aren't organised by them
        parts += (_cat_part(g["tier"]),)
    head = (ROOT_CAT, _cat_part(mod) if mod else BASE_CAT)
    return "/".join(head + parts)


def write_catalogs(folder, paths):
    """Make sure every catalog path (and its parents) is in the library's catalog file.

    Existing entries, including ones made by hand in Blender, are kept. Ids are derived from
    the path, so re-running never creates duplicates. Returns ``{path: uuid string}``.
    """
    file = os.path.join(folder, CATS_FILE)
    known, lines = {}, []
    try:
        with open(file, encoding="utf8") as f:
            for line in f:
                line = line.rstrip("\n")
                lines.append(line)
                parts = line.split(":", 2)
                if len(parts) == 3 and not line.startswith("#"):
                    known[parts[1]] = parts[0]
    except OSError:
        lines = _CATS_HEAD.split("\n")[:-1]
    ids, added = {}, []
    for path in sorted(paths):
        bits = path.split("/")
        for n in range(1, len(bits) + 1):
            sub = "/".join(bits[:n])
            if sub not in known:
                known[sub] = str(uuid.uuid5(uuid.NAMESPACE_URL, "elune-m2/catalog/" + sub))
                added.append("%s:%s:%s" % (known[sub], sub, sub.replace("/", "-")))
        ids[path] = known[path]
    if added:
        while lines and not lines[-1].strip():
            lines.pop()
        os.makedirs(folder, exist_ok=True)
        with open(file, "w", encoding="utf8", newline="\n") as f:
            f.write("\n".join(lines + added) + "\n")
    return ids


def _is_skin_mesh(ob):
    """An imported geoset drawn only with the client-composited character skin (type 1)."""
    if ob.type != "MESH" or "m2_skin_section_id" not in ob.keys() or not ob.material_slots:
        return False
    return all(s.material is not None
               and str(s.material.get("m2_texture_types", "")).split(",")[0] == "1"
               for s in ob.material_slots)


def _descendants(ob):
    for c in ob.children:
        yield c
        yield from _descendants(c)


class M2_OT_outfit_setup_scene(Operator):
    bl_idname = "m2.outfit_setup_scene"
    bl_label = "Set Up Library Scene"
    bl_description = ("From the selected imported character: join the skin geosets in its "
                      "'Core Model' collection (body, feet, hands, ...) into one 'Body' mesh with a single skin material, "
                      "use the Skin texture on it, keep the robe skirt (geoset 1302) for Robe outfits, "
                      "use the shoe feet (geoset 2002) instead of the bare ones (2001), play the Stand animation, bring in the camera rig and lighting from the "
                      "library rig file and set the render to Eevee at the Render Size with a transparent film background. The importer's hidden collections (variant geosets, helpers) "
                      "are deleted; the original core geosets stay, hidden")

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.mode == "OBJECT"

    def execute(self, context):
        p = context.scene.m2_outfit
        root = context.active_object
        while root.parent is not None:
            root = root.parent
        # only the default pieces the importer put in "Core Model": never the variant geosets
        # (other gloves, boots, robes, ...) that sit in the Geoset_* collections
        def in_core(o):
            return any(c.name.split(".")[0] == "Core Model" for c in o.users_collection)
        parts = [o for o in _descendants(root) if _is_skin_mesh(o) and in_core(o)]
        if root.type == "MESH" and _is_skin_mesh(root) and in_core(root):
            parts.append(root)
        # Feet: the Core Model holds 2001 (bare feet); the shoe version is 2002, which the
        # importer files under the variant geosets. Use that one in the Body.
        shoes = next((o for o in _descendants(root) if o.type == "MESH"
                      and int(o.get("m2_skin_section_id", -1)) == 2002 and o.material_slots), None)
        if shoes is not None:
            parts = [o for o in parts if int(o.get("m2_skin_section_id", -1)) != 2001]
            if shoes not in parts:
                parts.append(shoes)
        # Group 13 (importer name "Robe") is never joined into the Body: 1301 is the legs, kept
        # as its own mesh for armor without a robe, and 1302 is the robe skirt, kept for robe
        # armor (see _keep_robe). Both are looked for in every collection, not just Core Model.
        def section(o):
            return int(o.get("m2_skin_section_id", -1))

        def find(sid):
            cands = [o for o in _descendants(root) if o.type == "MESH" and section(o) == sid
                     and o.material_slots]
            if root.type == "MESH" and section(root) == sid:
                cands.append(root)
            return cands[0] if cands else None

        legs_src = find(1301)
        parts = [o for o in parts if section(o) // 100 != 13]
        if not parts:
            self.report({"ERROR"}, "No skin geosets in a 'Core Model' collection under the "
                                   "selected character (import it with 'split geosets' on).")
            return {"CANCELLED"}
        # work on copies so the imported model stays as it was
        coll = bpy.data.collections.new("Outfit Library Scene")
        context.scene.collection.children.link(coll)
        copies = []
        for o in parts:
            c = o.copy()
            c.data = o.data.copy()
            coll.objects.link(c)
            copies.append(c)
            o.hide_set(True)
            o.hide_render = True
        for o in context.view_layer.objects:
            o.select_set(False)
        for c in copies:
            c.select_set(True)
        context.view_layer.objects.active = copies[0]
        with context.temp_override(active_object=copies[0], object=copies[0],
                                   selected_objects=copies, selected_editable_objects=copies):
            bpy.ops.object.join()
        body = context.view_layer.objects.active
        body.name = body.data.name = "Body"
        # one skin material for the whole joined mesh: the atlas goes on it
        mesh = body.data
        counts = {}
        for poly in mesh.polygons:
            counts[poly.material_index] = counts.get(poly.material_index, 0) + 1
        best = max(counts, key=counts.get) if counts else 0
        src = mesh.materials[best] if best < len(mesh.materials) else None
        skin = src.copy() if src is not None else bpy.data.materials.new("Outfit Skin")
        skin.name = "Outfit Skin"
        mesh.polygons.foreach_set("material_index", [0] * len(mesh.polygons))
        mesh.materials.clear()
        mesh.materials.append(skin)
        mesh.update()
        race, gender = outfit_ui.race_gender(root, prefs.path("game_path"))
        p.skin_key = "%s/%s" % (race, gender) if race else ""
        if gender:
            p.gender = "f" if gender == "Female" else "m"
        outfit_ui.assign_atlas(skin, outfit_ui.skin_image(p))
        p.lib_body = body
        legs = self._keep_legs(context, legs_src, coll, skin)
        p.lib_legs = legs
        robe = self._keep_robe(context, root, coll, skin)
        p.lib_robe = robe
        for ob in (legs, robe):                 # same atlas UV map as the Body
            if ob is not None:
                outfit_ui.ensure_atlas_uv(ob.data)
        arm = self._armature(root)
        removed = self._remove_hidden_collections(context, root, [o for o in (body, legs, robe) if o is not None])
        stand = self._play_stand(context, root)
        rig = self._append_rig(context, arm)
        self._render_settings(context, p)
        if not rig:
            self._camera_and_light(context, body)
        msg = "Body ready (%d geosets joined%s%s)." % (
            len(parts), ", legs kept apart" if legs else "", ", robe kept" if robe else "")
        msg += " Removed %d hidden collection(s) (%d objects)." % removed
        msg += " Stand: %s." % ("playing" if stand else "not found, pose unchanged")
        msg += " Camera rig and lights: %s." % (
            "loaded" if rig else "rig file not found, used a basic camera and light")
        if not outfit_ui.skin_file(p):
            msg += (" No separate skin found for %s: set the Game Export Folder (it needs "
                    "Character/<Race>/<Gender>)." % (p.skin_key or "this race"))
        else:
            msg += " Skin: %s." % os.path.basename(outfit_ui.skin_file(p))
        if not rig:
            self.report({"WARNING"}, "Camera rig NOT loaded: set 'Library Rig File' in the add-on "
                                     "preferences (Asset Paths) to the .blend with the 'Render' "
                                     "collection. A basic camera and one light were added instead. "
                                     + msg)
        else:
            self.report({"INFO"}, msg)
        return {"FINISHED"}

    @staticmethod
    def _keep_legs(context, src, coll, skin):
        """A copy of the legs geoset (1301) as its own mesh on the shared skin material, so
        robe outfits can hide it. None if the model has no such geoset."""
        if src is None:
            return None
        legs = src.copy()
        legs.data = src.data.copy()
        coll.objects.link(legs)
        legs.name = legs.data.name = "Legs"
        mesh = legs.data
        mesh.polygons.foreach_set("material_index", [0] * len(mesh.polygons))
        mesh.materials.clear()
        mesh.materials.append(skin)
        mesh.update()
        src.hide_set(True)
        src.hide_render = True
        return legs

    @staticmethod
    def _keep_robe(context, root, coll, skin):
        """Move the robe skirt (geoset 1302) into the library scene collection, on the shared
        skin material, hidden until a Robe outfit is rendered. None if there is no such geoset."""
        src = next((o for o in _descendants(root)
                    if o.type == "MESH" and int(o.get("m2_skin_section_id", -1)) == 1302
                    and _is_skin_mesh(o)), None)
        if src is None:
            return None
        for c in list(src.users_collection):
            c.objects.unlink(src)
        coll.objects.link(src)
        src.name = "Robe"
        mesh = src.data
        mesh.polygons.foreach_set("material_index", [0] * len(mesh.polygons))
        mesh.materials.clear()
        mesh.materials.append(skin)
        mesh.update()
        src.hide_render = True
        src.hide_set(True)
        return src

    @staticmethod
    def _remove_hidden_collections(context, root, keep_objects):
        """Delete the collections the importer left hidden (variant geosets, helpers, ...) with
        everything in them. Returns (collections, objects) removed."""
        ours = {o for o in _descendants(root)}
        keep = set(keep_objects) | {root}

        def hidden(lc, out):
            for child in lc.children:
                if child.exclude or child.hide_viewport or child.collection.hide_viewport:
                    out.append(child.collection)
                else:
                    hidden(child, out)
            return out

        cols = []
        for c in hidden(context.view_layer.layer_collection, []):
            cols.append(c)
            cols.extend(c.children_recursive)
        # only collections that hold the character's own objects; never the library scene
        cols = [c for c in cols if any(o in ours for o in c.all_objects)]
        doomed = {o for c in cols for o in c.all_objects if o not in keep}
        n_obj = 0
        meshes = []
        for o in doomed:
            if o.data is not None and o.type == "MESH":
                meshes.append(o.data)
            bpy.data.objects.remove(o)
            n_obj += 1
        for c in cols:
            if c.name in bpy.data.collections and not c.all_objects:
                bpy.data.collections.remove(c)
        for m in meshes:
            if m.users == 0:
                bpy.data.meshes.remove(m)
        return len(cols), n_obj

    @staticmethod
    def _render_settings(context, p):
        """Thumbnail renders: Eevee, a small square image (the Render Size setting)."""
        r = context.scene.render
        try:
            r.engine = "BLENDER_EEVEE"
        except TypeError:       # older Blender spelled it BLENDER_EEVEE_NEXT
            r.engine = "BLENDER_EEVEE_NEXT"
        r.resolution_x = r.resolution_y = p.lib_size
        r.resolution_percentage = 100
        r.film_transparent = True       # Film > Transparent: thumbnails keep an alpha background

    @staticmethod
    def _armature(root):
        return root if root.type == "ARMATURE" else next(
            (o for o in _descendants(root) if o.type == "ARMATURE"), None)

    @staticmethod
    def _play_stand(context, root):
        """Make the armature play its Stand clip (sequence 0, variation 0) from frame 0."""
        arm = M2_OT_outfit_setup_scene._armature(root)
        if arm is None:
            return False
        acts = [a for a in bpy.data.actions
                if a.get("m2_seq_id") == 0 and a.get("m2_seq_var", 0) == 0]
        if not acts:
            return False
        act = next((a for a in acts if a.name.startswith(arm.name) or a.name.startswith(root.name)),
                   acts[0])
        ad = arm.animation_data_create()
        ad.action = act
        try:
            if act.slots:
                ad.action_slot = act.slots[0]
        except Exception:  # noqa: BLE001 - slot API differs between versions
            pass
        sc = context.scene
        lo, hi = act.frame_range
        sc.frame_start, sc.frame_end = int(lo), max(int(hi), int(lo) + 1)
        sc.frame_set(int(lo))
        return True

    # rig bone -> (character bone to follow, axes followed)
    _FOLLOW = {"Aim": ("Spine_02", (True, True, True)), "Camera": ("Spine_03", (False, False, True))}

    @staticmethod
    def _retarget(rig, arm):
        """Attach the rig to ``arm``: the Aim bone follows Spine_02 (X, Y, Z) and the Camera
        bone follows Spine_03 (Z only). Existing Copy Location constraints are re-aimed (and
        any other constraint pointing at a stand-in armature); missing ones are added, ahead of
        Track To so the aim is computed from the final position."""
        n = 0
        for ob in rig.all_objects:
            cons = list(ob.constraints)
            if ob.pose is not None:
                for pb in ob.pose.bones:
                    cons += list(pb.constraints)
            for c in cons:
                t = getattr(c, "target", None)
                if t is not None and t.type == "ARMATURE" and t is not ob and t is not arm:
                    c.target = arm
                    n += 1
        drive = next((o for o in rig.all_objects if o.type == "ARMATURE"), None)
        if drive is None:
            return n
        for bone, (follow, axes) in M2_OT_outfit_setup_scene._FOLLOW.items():
            pb = drive.pose.bones.get(bone)
            if pb is None:
                continue
            con = next((c for c in pb.constraints if c.type == "COPY_LOCATION"
                        and c.target is not None and c.target.type == "ARMATURE"
                        and c.target is not drive), None)
            if con is None:
                con = pb.constraints.new("COPY_LOCATION")
                pb.constraints.move(len(pb.constraints) - 1, 0)
                n += 1
            con.name = "Follow %s" % follow
            con.target, con.subtarget = arm, follow
            con.use_x, con.use_y, con.use_z = axes
            con.target_space = con.owner_space = "WORLD"
        return n

    @staticmethod
    def _append_rig(context, arm=None):
        """Append the 'Render' collection (camera rig, lights) from the rig file, attach its
        constraints to ``arm`` and make its camera the scene camera."""
        sc = context.scene
        rig = next((c for c in bpy.data.collections if c.get("m2_library_rig")), None)
        if rig is not None:
            if arm is not None:
                M2_OT_outfit_setup_scene._retarget(rig, arm)
            return True
        path = prefs.path("rig_file") or DEFAULT_RIG
        if not os.path.isfile(path):
            return False
        before = (set(bpy.data.worlds), set(bpy.data.objects), set(bpy.data.armatures),
                  set(bpy.data.actions))
        with bpy.data.libraries.load(path, link=False) as (src, dst):
            if "Render" not in src.collections:
                return False
            dst.collections = ["Render"]
            dst.worlds = list(src.worlds)
        rig = next((c for c in dst.collections if c is not None), None)
        if rig is None:
            return False
        rig["m2_library_rig"] = True
        sc.collection.children.link(rig)
        # Appending also pulled in whatever the constraints pointed at (a stand-in armature).
        # Re-aim them at the real character, then drop the stand-in and its leftovers.
        if arm is not None:
            M2_OT_outfit_setup_scene._retarget(rig, arm)
        keep = set(rig.all_objects)
        for o in [o for o in bpy.data.objects if o not in before[1] and o not in keep]:
            data = o.data
            bpy.data.objects.remove(o)
            if isinstance(data, bpy.types.Armature) and data.users == 0:
                bpy.data.armatures.remove(data)
        for act in [a for a in bpy.data.actions if a not in before[3]]:
            if act.users == 0 or (act.users == 1 and act.use_fake_user):
                bpy.data.actions.remove(act)
        for c in (rig, *rig.children_recursive):
            if c.name.split(".")[0].startswith("Widgets"):
                for o in c.objects:
                    o.hide_render = True
        cam = next((o for o in rig.all_objects if o.type == "CAMERA"), None)
        if cam is not None:
            sc.camera = cam
        new_worlds = [w for w in bpy.data.worlds if w not in before[0]]
        if new_worlds and sc.world is None:
            sc.world = new_worlds[0]
        return True

    @staticmethod
    def _camera_and_light(context, body):
        from mathutils import Vector
        import math
        sc = context.scene
        pts = [body.matrix_world @ Vector(c) for c in body.bound_box]
        lo = Vector((min(v.x for v in pts), min(v.y for v in pts), min(v.z for v in pts)))
        hi = Vector((max(v.x for v in pts), max(v.y for v in pts), max(v.z for v in pts)))
        mid, height = (lo + hi) / 2, max(hi.z - lo.z, 0.1)
        if sc.camera is None:
            cam = bpy.data.objects.new("Outfit Camera", bpy.data.cameras.new("Outfit Camera"))
            cam.data.lens, cam.data.sensor_width = 50, 36
            # imported models face -Y, so the front view looks along +Y
            dist = height * 0.6 / (18 / 50)
            cam.location = (mid.x, lo.y - dist, mid.z)
            cam.rotation_euler = (math.pi / 2, 0, 0)
            sc.collection.objects.link(cam)
            sc.camera = cam
        if not any(o.type == "LIGHT" for o in sc.objects):
            lamp = bpy.data.objects.new("Outfit Light", bpy.data.lights.new("Outfit Light", "SUN"))
            lamp.data.energy = 3
            lamp.rotation_euler = (math.radians(55), 0, math.radians(-25))
            lamp.location = (mid.x, lo.y - height, hi.z + height)
            sc.collection.objects.link(lamp)


def library_objects(p):
    """(body, legs, robe) of the library scene. They are remembered on the panel by the scene
    setup; if that was lost (a reloaded file, a renamed pointer) they are found again by name
    in the 'Outfit Library Scene' collection."""
    coll = bpy.data.collections.get("Outfit Library Scene")
    for prop, name in (("lib_body", "Body"), ("lib_legs", "Legs"), ("lib_robe", "Robe")):
        if getattr(p, prop) is None and coll is not None and coll.objects.get(name) is not None:
            setattr(p, prop, coll.objects[name])
    return p.lib_body, p.lib_legs, p.lib_robe


def _save_render(r):
    return (r.resolution_x, r.resolution_y, r.resolution_percentage, r.filepath,
            r.image_settings.file_format, r.image_settings.color_mode)


def _restore_render(r, saved):
    (r.resolution_x, r.resolution_y, r.resolution_percentage, r.filepath,
     r.image_settings.file_format, r.image_settings.color_mode) = saved


def _thumbnail_settings(r, size):
    r.resolution_x = r.resolution_y = size
    r.resolution_percentage = 100
    r.image_settings.file_format = "PNG"
    r.image_settings.color_mode = "RGBA"


def _scene_problem(p, body):
    """Why the library scene or folders aren't ready to render into the library, or ''."""
    mat = body.active_material if body is not None else None
    return (
        "Set the Game Export Folder (or Components Override) in the add-on preferences first."
        if not os.path.isdir(outfit_ui._components(p)) else
        "Set the Outfit Library Folder in the add-on preferences first."
        if not prefs.path("lib_path") else
        "Run 'Set Up Library Scene' on a character first (no Body mesh found)." if body is None else
        "The Body mesh has no active material to lay the outfit on." if mat is None else "")


def _has_library_scene(context):
    return context.scene.camera is not None and (
        context.scene.m2_outfit.lib_body is not None
        or bpy.data.collections.get("Outfit Library Scene") is not None)


def _run_worker(blend, *args):
    """Let another Blender edit a library file, so nothing in it is lost. Returns how many
    assets it changed or added, or None if it failed."""
    run = subprocess.run(
        [bpy.app.binary_path, "-b", "--factory-startup", blend,
         "--python-exit-code", "1", "--python", WORKER, "--", *args],
        capture_output=True, text=True, errors="replace", timeout=300)
    count = re.search(r"M2_UPDATED (\d+)", run.stdout)
    if run.returncode or not count:
        print("[Elune M2] library update failed:", run.stdout[-2000:], run.stderr[-2000:])
        return None
    return int(count.group(1))


def _update_thumbnails(blends, pixels, gid, gender, mod, rel, extra_rel):
    """Replace an outfit's thumbnail in every library file that holds it. Returns the names of
    the files (updated, failed)."""
    npy = os.path.join(bpy.app.tempdir, "m2_thumbnail.npy")
    np.save(npy, pixels)
    updated, failed = [], []
    for blend in blends:
        count = _run_worker(blend, "update", npy, gid, gender, mod, rel, extra_rel)
        if count is None:
            failed.append(os.path.basename(blend))
        elif count:
            updated.append(os.path.basename(blend))
    return updated, failed


class _Renderer:
    """Rendering one outfit and turning it into a library asset."""

    def _render_one(self, context, gid):
        g = self._idx.groups[gid]
        robe = g.get("robe", g["kind"] == "robe")
        garments, extras = outfit.default_slots(self._idx.regions(gid), robe)

        def build(slots):
            return outfit.build_atlas(self._root, slots, self._atlas, self._gender,
                                      log=lambda m: None)

        slots = (garments, extras)
        paths = [outfit.find_atlas(self._lib, gid, self._gender, self._mod, s) for s in (0, 1)]
        built = [(None, {}) if paths[s] else build(slots[s]) for s in (0, 1)]
        if not any(paths[s] or built[s][1] for s in (0, 1)):
            self._skipped += 1          # nothing of this armor for the chosen gender
            return
        name = "%s - %s" % (g["label"], dict(outfit_index.TYPES).get(g["kind"], g["kind"]))
        if name in self._names:
            name += " " + gid.split("/")[1]
        self._names.add(name)
        for s, (rgba, used) in enumerate(built):
            if paths[s]:
                self._kept += 1         # possibly edited: used as it is, never written
            elif self._full[s] and used:
                paths[s] = self._write_atlas(gid, name, slots[s], rgba, s)
                self._made += 1
        images = []
        thumb = os.path.join(self._prev, "%04d %s.png" % (self._i, outfit.safe_name(name)))
        try:
            for s, label in enumerate(("M2_Render_Garments", "M2_Render_Extras")):
                if paths[s]:
                    img = bpy.data.images.load(paths[s], check_existing=False)
                    img.alpha_mode = "STRAIGHT"
                else:
                    img = outfit_ui.memory_image(label, built[s][0])
                images.append(img)
            outfit_ui.assign_atlas(self._mat, atlas=images[0], extras=images[1])
            self._show_robe(robe)
            context.scene.render.filepath = thumb
            bpy.ops.render.render(write_still=True)
        finally:
            outfit_ui.assign_atlas(self._mat)       # off the outfit images so they can be freed
            for img in images:
                bpy.data.images.remove(img)
        rels = [os.path.relpath(x, self._lib).replace("\\", "/") if x else "" for x in paths]
        self._done.append((gid, name, thumb, *rels))

    def _write_atlas(self, gid, name, slots, rgba, section=0):
        """Save a new editable atlas and what it was made from. Returns its path."""
        folder = os.path.join(self._lib, *outfit.atlas_folder(self._mod, gid).split("/"))
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "%s_%s%s" % (
            outfit.safe_name(name), outfit.atlas_key(gid, self._gender, self._mod),
            outfit.ATLAS_SUFFIXES[section]))
        # the .json first: an atlas without one can't tell its edited regions apart
        outfit.write_meta(path, {"gid": gid, "gender": self._gender, "mod": self._mod,
                                 "slots": slots, "original": outfit.region_hashes(rgba)})
        outfit.write_tga(path, rgba)
        return path

    def _show_robe(self, robe):
        """Robe outfits show the robe skirt (1302) instead of the legs (1301)."""
        if self._robe is not None:
            self._robe.hide_render = not robe
        if self._legs is not None:
            self._legs.hide_render = bool(robe and self._robe is not None)

    def _make_asset(self, gid, name, path, rel, extra_rel=""):
        g = self._idx.groups[gid]
        m = bpy.data.materials.new(name)
        m["m2_outfit_id"] = gid
        m["m2_gender"] = self._gender
        if rel:
            m["m2_atlas"] = rel             # the editable atlas TGAs, relative to the library
        if extra_rel:
            m["m2_extras"] = extra_rel
        if self._mod:
            m["m2_mod"] = self._mod
        m.asset_mark()
        ad = m.asset_data
        ad.description = g["tip"][:500]
        cat = self._cats.get(catalog_path(g, self._mod))
        if cat:
            ad.catalog_id = cat
        for tag in (dict(outfit_index.TYPES).get(g["kind"], g["kind"]),
                    outfit_index.SOURCE_LABEL[g["source"]].split(" (")[0], g["tier"],
                    *((self._mod,) if self._mod else ())):
            ad.tags.new(tag[:63], skip_if_exists=True)
        small = _thumbnail(path)
        sh, sw, _ = small.shape
        pv = m.preview_ensure()
        for kind in ("image", "icon"):
            setattr(pv, kind + "_size", (sw, sh))
            getattr(pv, kind + "_pixels_float").foreach_set(small.ravel())
        return m


class M2_OT_outfit_library(_Renderer, Operator):
    bl_idname = "m2.outfit_library"
    bl_label = "Render Outfit Library"
    bl_description = ("Render a thumbnail of every armor matching the Type / Source / Expansion filters "
                      "on the chosen model (its pose and the scene camera) and store them as a "
                      "Material asset library, optionally with an editable atlas file per outfit. "
                      "Existing atlas files are kept. Esc cancels")

    missing: bpy.props.BoolProperty(
        name="Only Missing", default=False, options={"SKIP_SAVE"},
        description="Render only the matching armor that no library file holds yet, and add it "
                    "to the library file of these filters without rewriting what is there")

    modded: bpy.props.BoolProperty(
        name="Modded", default=False, options={"SKIP_SAVE"},
        description="Render only the outfits the Mod Folder changes, into their own "
                    "own catalog and atlas folder; otherwise the base game only")
    _timer = None

    @classmethod
    def description(cls, context, properties):
        if properties.missing:
            return ("Render only the matching armor that isn't in the asset library yet (for "
                    "this gender) and add it; existing thumbnails are not rendered again. "
                    "Esc cancels and keeps what was rendered")
        return cls.bl_description

    @classmethod
    def poll(cls, context):
        return _has_library_scene(context)

    # --- setup ----------------------------------------------------------------
    def invoke(self, context, event):
        p = context.scene.m2_outfit
        out = prefs.path("lib_path")
        body, legs, robe = library_objects(p)
        mat = body.active_material if body is not None else None
        base = outfit_ui._components(p)
        mod = outfit_ui.mod_folder(p)
        problem = _scene_problem(p, body) or (
            "Set a Mod Folder first (Outfit Textures panel)." if self.modded and not mod else "")
        if problem:
            self.report({"ERROR"}, problem)
            return {"CANCELLED"}
        # Base game: the Components folder alone, so a mod can never leak into it.
        # Modded: the mod over the base, restricted to outfits the mod touches.
        if self.modded:
            idx = outfit_index.get_index(base, mod)
            was, idx.only_mod = idx.only_mod, True
            root = (mod, base)
        else:
            idx, was, root = outfit_index.get_index(base, ""), None, (base,)
        idx.gender = p.gender
        try:
            self._gids = idx.variants(p.source, p.tier, p.armor_type)
        finally:
            if was is not None:
                idx.only_mod = was
        if not self._gids:
            self.report({"ERROR"}, "No outfits match the current filters"
                        + (" (none of them has a texture in the mod folder)." if self.modded else "."))
            return {"CANCELLED"}
        self._mod = outfit_ui.mod_name(p) if self.modded else ""
        names = set()
        if self.missing and os.path.isdir(out):
            try:
                have = library_assets(library_blends(out, self._mod))
            except (OSError, RuntimeError) as exc:      # it could hold what looks missing
                self.report({"ERROR"}, "A library file could not be read: %s" % exc)
                return {"CANCELLED"}
            self._gids = [g for g in self._gids if (g, p.gender) not in have]
            names = set(have.values())
            if not self._gids:
                self.report({"INFO"}, "Nothing is missing for these filters.")
                return {"CANCELLED"}
        self._idx, self._root, self._mat = idx, root, mat
        self._lib = out
        self._robe, self._legs = robe, legs
        self._gender, self._atlas = p.gender, outfit.ATLAS_SIZE
        self._full = (p.lib_full, p.lib_extras)
        tag = " - ".join(outfit.safe_name(x) for x in (p.armor_type, p.source, p.tier))
        if self._mod:
            tag = "Mod %s - %s" % (outfit.safe_name(self._mod), tag)
        self._blend = os.path.join(out, "Outfits - %s.blend" % tag)
        self._prev = os.path.join(out, "previews", tag)
        os.makedirs(self._prev, exist_ok=True)
        r = context.scene.render
        self._saved = _save_render(r)
        _thumbnail_settings(r, p.lib_size)
        self._i, self._done, self._skipped, self._names = 0, [], 0, names
        self._made = self._kept = 0
        if self.missing:        # leave the earlier run's preview images alone
            self._prev += " (missing)"
            os.makedirs(self._prev, exist_ok=True)
        wm = context.window_manager
        wm.progress_begin(0, len(self._gids))
        self._timer = wm.event_timer_add(0.05, window=context.window)
        wm.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    # --- one outfit per tick --------------------------------------------------
    def modal(self, context, event):
        if event.type == "ESC":
            return self._finish(context, cancelled=True)
        if event.type != "TIMER":
            return {"PASS_THROUGH"}
        if self._i >= len(self._gids):
            return self._finish(context)
        try:
            self._render_one(context, self._gids[self._i])
        except (OSError, RuntimeError) as exc:      # disk full, file locked, ...
            self.report({"ERROR"}, "Stopped: %s" % exc)
            return self._finish(context, cancelled=True)
        self._i += 1
        context.window_manager.progress_update(self._i)
        context.workspace.status_text_set(
            "Rendering outfits %d / %d  (Esc to cancel)" % (self._i, len(self._gids)))
        return {"RUNNING_MODAL"}

    # --- write the library ----------------------------------------------------
    def _finish(self, context, cancelled=False):
        wm = context.window_manager
        wm.event_timer_remove(self._timer)
        wm.progress_end()
        context.workspace.status_text_set(None)
        _restore_render(context.scene.render, self._saved)
        self._show_robe(False)
        outfit_ui.assign_atlas(self._mat)           # back to the shared scratch atlases
        self._cats = write_catalogs(
            os.path.dirname(self._blend),
            {catalog_path(self._idx.groups[gid], self._mod)
             for gid, *_ in self._done}) if self._done else {}
        mats = [self._make_asset(*job) for job in self._done]
        if mats:
            try:
                saved = _save_assets(self._blend, mats, self.missing)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                print("[Elune M2] library update failed:", exc)
                saved = False
            for m in mats:
                bpy.data.materials.remove(m)
            if not saved:
                self.report({"ERROR"}, "Could not write %s (see the console)" % self._blend)
                return {"CANCELLED"}
        _refresh_browsers(context)
        self.report({"WARNING" if cancelled else "INFO"},
                    "%s: %d outfit(s) in %s; %d atlas file(s) created, %d existing kept%s" % (
                        "Cancelled" if cancelled else "Done", len(mats), self._blend,
                        self._made, self._kept,
                        "; %d skipped (nothing for this gender)" % self._skipped
                        if self._skipped else ""))
        return {"CANCELLED" if cancelled else "FINISHED"}


class M2_OT_outfit_rerender(Operator):
    bl_idname = "m2.outfit_rerender"
    bl_label = "Re-render Thumbnail"
    bl_description = ("Render the open outfit again, as saved in its atlas file, with the scene "
                      "camera and pose, and replace its thumbnail in the asset library")

    @classmethod
    def poll(cls, context):
        return bool(outfit_ui.linked_sections()) and context.scene.camera is not None

    def execute(self, context):
        p = context.scene.m2_outfit
        lib = prefs.path("lib_path")
        body, legs, robe_ob = library_objects(p)
        mat = body.active_material if body is not None else None
        if mat is None or not os.path.isdir(lib):
            self.report({"ERROR"}, "This needs the library scene (Set Up Library Scene) and the "
                                   "Outfit Library Folder from the add-on preferences.")
            return {"CANCELLED"}
        opened = outfit_ui.linked_sections()
        if any(outfit_ui.section_has_paint(s) for s in opened):
            self.report({"ERROR"}, "Save Atlas first (or Reload from Disk).")
            return {"CANCELLED"}
        problem = next(filter(None, (outfit_ui.sync_linked(p, s) for s in opened)), "")
        metas = [outfit.read_meta(outfit_ui.linked_path(s)) for s in opened]
        if problem or None in metas:
            self.report({"ERROR"}, problem or "An atlas has no .json file beside it.")
            return {"CANCELLED"}
        meta = metas[0]
        gid, gender, mod = meta["gid"], meta["gender"], meta.get("mod", "")
        problem = outfit_ui.mod_problem(p, mod)
        if problem:
            self.report({"ERROR"}, problem)
            return {"CANCELLED"}
        if (p.color, p.gender) != (gid, gender):
            # an atlas without a file belongs to the selected outfit
            self.report({"ERROR"}, "The selected armor is not the open atlas: pick it again.")
            return {"CANCELLED"}
        paths = [outfit_ui.linked_path(s) or outfit.find_atlas(lib, gid, gender, mod, s)
                 for s in (0, 1)]
        rels = [os.path.relpath(x, lib).replace("\\", "/") if x else "" for x in paths]
        blends = library_blends(lib, mod)
        if not blends:
            self.report({"ERROR"}, "No library .blend for this outfit in %s" % lib)
            return {"CANCELLED"}
        idx = outfit_ui.lib_index(p, mod)
        g = idx.groups.get(gid, {}) if idx else {}
        robe = g.get("robe", g.get("kind") == "robe"
                     or any(outfit.piece(n) == "robe"
                            for each in metas for n in each["slots"].values()))

        thumb = os.path.join(bpy.app.tempdir, "m2_thumbnail.png")
        pixels = self._render(context, p, mat, robe_ob, legs, robe, thumb)
        updated, failed = _update_thumbnails(blends, pixels, gid, gender, mod, *rels)
        _refresh_browsers(context)
        if failed:
            self.report({"ERROR"}, "Could not update %s (see the console)" % ", ".join(failed))
            return {"CANCELLED"}
        if not updated:
            self.report({"WARNING"}, "This outfit is in no library yet: use Add Selected Armor.")
            return {"CANCELLED"}
        self.report({"INFO"}, "New thumbnail in %s" % ", ".join(updated))
        return {"FINISHED"}

    @staticmethod
    def _render(context, p, mat, robe_ob, legs, robe, thumb):
        """Thumbnail pixels of the outfit as the panel has it; the scene is put back after."""
        r = context.scene.render
        saved = _save_render(r)
        meshes = [o for o in (robe_ob, legs) if o is not None]
        hidden = [o.hide_render for o in meshes]
        try:
            _thumbnail_settings(r, p.lib_size)
            r.filepath = thumb
            outfit_ui.assign_atlas(mat, atlas=outfit_ui.ensure_atlas(0),
                                   extras=outfit_ui.ensure_atlas(1))
            if robe_ob is not None:
                robe_ob.hide_render = not robe
            if legs is not None:
                legs.hide_render = bool(robe and robe_ob is not None)
            bpy.ops.render.render(write_still=True)
        finally:
            _restore_render(r, saved)
            for o, was in zip(meshes, hidden):
                o.hide_render = was
            outfit_ui.assign_atlas(mat)
        return _thumbnail(thumb)


def _refresh_browsers(context):
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "FILE_BROWSER" and area.ui_type == "ASSETS":
                with context.temp_override(window=window, area=area):
                    if bpy.ops.asset.library_refresh.poll():
                        bpy.ops.asset.library_refresh()


class M2_OT_outfit_add(_Renderer, Operator):
    bl_idname = "m2.outfit_add"
    bl_label = "Add Selected Armor"
    bl_description = ("Render only the armor selected in the Outfit panel and add it to the asset "
                      "library of the base game or its mod, with the editable atlas files that "
                      "are ticked. If it is already in the library, its "
                      "thumbnail is replaced. Existing atlas files are kept")

    @classmethod
    def poll(cls, context):
        return bool(context.scene.m2_outfit.color) and _has_library_scene(context)

    def execute(self, context):
        p = context.scene.m2_outfit
        out = prefs.path("lib_path")
        body, legs, robe = library_objects(p)
        gid, gender = p.color, p.gender
        mod = p.built_lib if p.built_gid == gid else outfit_ui.selection_lib(p, gid)
        problem = _scene_problem(p, body) or outfit_ui.mod_problem(p, mod)
        idx = None if problem else outfit_ui.lib_index(p, mod)
        if not problem and (idx is None or gid not in idx.groups):
            problem = "The selected armor was not found in the texture folders: pick it again."
        if not problem:
            if any(outfit_ui.section_has_paint(s) and outfit_ui.linked_path(s)
                   == outfit.find_atlas(out, gid, gender, mod, s)
                   for s in outfit_ui.linked_sections()):
                problem = "Save Atlas first (or Reload from Disk)."
        if problem:
            self.report({"ERROR"}, problem)
            return {"CANCELLED"}
        idx.gender = gender
        self._idx, self._root = idx, outfit_ui.roots_for(p, mod)
        self._mat, self._robe, self._legs = body.active_material, robe, legs
        self._mod, self._lib, self._gender = mod, out, gender
        self._atlas, self._full = outfit.ATLAS_SIZE, (p.lib_full, p.lib_extras)
        self._prev = os.path.join(out, "previews", "Added")
        self._i, self._done, self._skipped, self._names = 0, [], 0, set()
        self._made = self._kept = 0
        r = context.scene.render
        saved = _save_render(r)
        try:
            os.makedirs(self._prev, exist_ok=True)
            _thumbnail_settings(r, p.lib_size)
            self._render_one(context, gid)
            if not self._done:
                self.report({"WARNING"}, "This armor has no textures for this gender.")
                return {"CANCELLED"}
            message = self._store()
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.report({"ERROR"}, "Not added: %s" % exc)
            return {"CANCELLED"}
        finally:
            _restore_render(r, saved)
            self._show_robe(False)
        if message is None:
            self.report({"ERROR"}, "Could not write the library file (see the console)")
            return {"CANCELLED"}
        if self._made and not outfit_ui.atlas_has_paint():
            outfit_ui._apply(p, force=True, lib=mod)       # open the new file for painting
        _refresh_browsers(context)
        if self._made:
            message += "; atlas file created"
        elif self._kept:
            message += "; existing atlas file kept"
        self.report({"INFO"}, message)
        return {"FINISHED"}

    def _store(self):
        """Put the rendered outfit in the library: replace its thumbnail where it already is,
        else add it to the library's 'Added' file. Returns what was done, or None."""
        gid, name, thumb, rel, extra_rel = self._done[0]
        blends = library_blends(self._lib, self._mod)
        if blends:
            updated, failed = _update_thumbnails(blends, _thumbnail(thumb), gid, self._gender,
                                                 self._mod, rel, extra_rel)
            if failed:          # it may be in that file: adding it could make a duplicate
                return None
            if updated:
                return "Already in %s: thumbnail replaced" % ", ".join(updated)
        tag = "Mod %s - Added" % outfit.safe_name(self._mod) if self._mod else "Added"
        blend = os.path.join(self._lib, "Outfits - %s.blend" % tag)
        self._cats = write_catalogs(self._lib,
                                    {catalog_path(self._idx.groups[gid], self._mod)})
        asset = self._make_asset(*self._done[0])
        try:
            if not _save_assets(blend, [asset], True):
                return None
        finally:
            bpy.data.materials.remove(asset)
        return "Added to %s" % os.path.basename(blend)


class VIEW3D_PT_m2_outfit_library(outfit_ui._OutfitPanel, Panel):
    bl_idname = "VIEW3D_PT_m2_outfit_library"
    bl_label = "Outfit Library"
    bl_parent_id = "VIEW3D_PT_m2_outfit"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        p = context.scene.m2_outfit
        col = self.layout.column(align=True)
        col.operator("m2.outfit_setup_scene", icon="MOD_ARMATURE")
        if p.skin_key:
            tones = outfit_ui.skin_tones(p)
            col.label(text="Race: %s" % p.skin_key.replace("/", " "), icon="USER")
            if tones:
                col.prop(p, "skin_tone")
            else:
                col.label(text="No skin found in the Game Export Folder", icon="ERROR")
        col.separator()
        if p.lib_body is None:
            col.label(text="Run Set Up Library Scene first", icon="INFO")
        col.prop(p, "lib_size")
        col.label(text="Create editable atlas files:")
        row = col.row(align=True)
        row.prop(p, "lib_full")
        row.prop(p, "lib_extras")
        idx = outfit_ui._index(p)
        n = len(idx.variants(p.source, p.tier, p.armor_type)) if idx else 0
        col = self.layout.column()
        col.label(text="%d outfits match the Type / Source / Expansion filters" % n, icon="INFO")
        col.label(text="Uses the scene camera and the model's current pose")
        ticked = p.lib_full + p.lib_extras
        if ticked:
            col.label(text="New atlas files take up to %.1f GB" % (n * ticked * 4.0 / 1024),
                      icon="DISK_DRIVE")
        row = col.row()
        row.scale_y = 1.4
        op = row.operator("m2.outfit_library", text="Render Library", icon="RENDER_STILL")
        op.modded, op.missing = False, False
        op = row.operator("m2.outfit_library", text="Render Missing", icon="ADD")
        op.modded, op.missing = False, True
        if p.mod_path:
            row = col.row()
            row.scale_y = 1.4
            op = row.operator("m2.outfit_library", icon="RENDER_STILL",
                              text="Create Mod Library: %s" % outfit_ui.mod_name(p))
            op.modded, op.missing = True, False
            op = row.operator("m2.outfit_library", text="Render Missing", icon="ADD")
            op.modded, op.missing = True, True
        else:
            col.label(text="Set a Mod Folder to render modded outfits separately")
        col.separator()
        row = col.row()
        row.scale_y = 1.4
        row.operator("m2.outfit_add", icon="ADD")


_classes = (M2_OT_outfit_setup_scene, M2_OT_outfit_library, M2_OT_outfit_rerender,
            M2_OT_outfit_add, VIEW3D_PT_m2_outfit_library)


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
