"""Sync the animations of an imported model with the Game Export Folder.

The difference is shown in three lists:

* MISSING: the export has the animation, the scene does not. Checked = add.
* EMPTY: the scene clip has no keyframes, the export has them. Checked = fill.
* EXTRA: the scene has the animation, the export does not. Checked = delete.

Animations that exist on both sides are never changed. Nothing is written to disk.
"""

import os

import bpy
from bpy.props import (BoolProperty, CollectionProperty, IntProperty,
                       StringProperty)
from bpy.types import Operator, PropertyGroup, UIList

from . import action_fp, anim_builder, anim_restore, factory, names, prefs

_TRACKS = ("translation", "rotation", "scale")
_ALIAS = 0x40
_KINDS = (
    ("MISSING", "Missing in your model (checked = add)", "ADD"),
    ("EMPTY", "Empty in your model (checked = fill)", "IMPORT"),
    ("EXTRA", "Not in the export (checked = DELETE)", "TRASH"),
)

# Export model parsed when the dialog opens, used when it is confirmed.
_pending = {}


# ---------------------------------------------------------------------------
def find_armature(context):
    """The WoW armature to sync: the active one, else the first in the scene."""
    objects = [context.active_object] + list(context.scene.objects)
    for obj in objects:
        if obj is not None and obj.type == "ARMATURE" and \
                any("m2_name_crc" in b for b in obj.data.bones):
            return obj
    return None


def export_path(source):
    """The Game Export Folder file that belongs to the imported .m2, or None."""
    root = prefs.path("game_path")
    if not source or not root:
        return None
    root = os.path.normcase(os.path.abspath(root))
    if os.path.normcase(os.path.abspath(source)).startswith(root + os.sep) \
            and os.path.isfile(source):
        return source
    return anim_restore._original_path(source)


def bone_map(model, arm):
    """Scene bone name for each bone index of ``model`` (None = not in scene)."""
    by_crc = {}
    for bone in arm.data.bones:
        crc = int(bone.get("m2_name_crc", "0"))
        if crc:
            by_crc.setdefault(crc, bone.name)
    return [by_crc.get(b.name_crc & 0xFFFFFFFF) for b in model.bones]


def _export_has_keys(model, mapped, index):
    for bone, name in zip(model.bones, mapped):
        if name is None:
            continue
        for attr in _TRACKS:
            track = getattr(bone, attr)
            if (track is not None and track.global_sequence < 0
                    and index < len(track.timelines) and track.timelines[index]):
                return True
    return False


def _fcurves(action):
    if getattr(action, "layers", None) is not None:
        for layer in action.layers:
            for strip in layer.strips:
                for bag in strip.channelbags:
                    yield from bag.fcurves
    else:
        yield from action.fcurves


def _has_curves(action):
    return any(len(fc.keyframe_points) for fc in _fcurves(action))


def scene_clips():
    """{(anim id, variation): [actions]} for every M2 sequence clip."""
    clips = {}
    for action in bpy.data.actions:
        if "m2_seq_index" in action.keys() and "m2_seq_id" in action.keys():
            key = (int(action["m2_seq_id"]), int(action.get("m2_seq_var", 0)))
            clips.setdefault(key, []).append(action)
    return clips


def compare(model, mapped):
    """[(kind, anim id, variation)] for the difference between export and scene."""
    clips = scene_clips()
    exported = {}
    for i, s in enumerate(model.sequences):
        exported.setdefault((s.id, s.variation_index), i)
    out = []
    for key, i in sorted(exported.items()):
        keyed = _export_has_keys(model, mapped, i)
        if key not in clips:
            # A clip without keys is only useful when it is an alias.
            if keyed or model.sequences[i].flags & _ALIAS:
                out.append(("MISSING",) + key)
        elif keyed and not any(_has_curves(a) for a in clips[key]):
            out.append(("EMPTY",) + key)
    out += [("EXTRA",) + key for key in sorted(clips) if key not in exported]
    return out


# ---------------------------------------------------------------------------
def _channelbag(action):
    """(fcurves) of an existing clip, created when it has none."""
    if getattr(action, "layers", None) is not None and action.layers and action.slots:
        strip = action.layers[0].strips[0]
        return strip.channelbag(action.slots[0], ensure=True).fcurves
    return anim_builder._new_action_channelbag(action)[0]


def _stamp(action, model, index):
    """The same sequence properties that the importer puts on a clip."""
    seq = model.sequences[index]
    action["m2_seq_id"] = seq.id
    action["m2_seq_var"] = seq.variation_index
    action["m2_seq_flags"] = seq.flags
    action["m2_seq_duration"] = seq.duration
    action["m2_seq_blend_time"] = int(getattr(seq, "blend_time_in", 150))
    action["m2_seq_blend_out"] = int(getattr(seq, "blend_time_out", 0))
    action["m2_seq_movespeed"] = float(getattr(seq, "movespeed", 0.0))
    if getattr(seq, "bounds", None):
        (x0, y0, z0), (x1, y1, z1), radius = seq.bounds
        action["m2_seq_bounds"] = [x0, y0, z0, x1, y1, z1, radius]
    target = int(getattr(seq, "alias_next", index))
    if target != index and 0 <= target < len(model.sequences):
        t = model.sequences[target]
        action["m2_seq_alias"] = "%d-%d" % (t.id, t.variation_index)


def _key_clip(action, model, mapped, arm, index, fps, mirror_x):
    fcurves = _channelbag(action)
    seq = model.sequences[index]
    for j, bone in enumerate(model.bones):
        if mapped[j] is None or not bone.is_animated():
            continue
        anim_builder._key_bone(
            fcurves, j, bone, mirror_x,
            lambda tr: anim_builder._keys_for_sequence(tr, index, seq, fps),
            rest=anim_builder.rest_rotation(arm, j))
    if getattr(model, "parent_skel", None):
        action["m2_seq_origin"] = getattr(seq, "origin", "own")
        action["m2_seq_parent_index"] = int(getattr(seq, "parent_index", -1))
        if action["m2_seq_origin"] == "parent":
            action["m2_seq_fingerprint"] = action_fp.fingerprint(action)


def apply(model, mapped, arm, chosen, fps, mirror_x=False):
    """Apply ``chosen`` [(kind, id, variation)]. Returns counts per kind."""
    clips = scene_clips()
    exported = {}
    for i, s in enumerate(model.sequences):
        exported.setdefault((s.id, s.variation_index), i)
    done = {kind: 0 for kind, _label, _icon in _KINDS}
    next_index = 1 + max((int(a["m2_seq_index"]) for group in clips.values()
                          for a in group), default=-1)

    saved_names = anim_builder._BONE_NAMES
    anim_builder.set_bone_names([n or "" for n in mapped])
    try:
        for pb in arm.pose.bones:
            pb.rotation_mode = "QUATERNION"
        # Add in the order of the export, so new indices keep that order.
        for kind, aid, var in sorted(
                chosen, key=lambda c: exported.get((c[1], c[2]), -1)):
            key = (aid, var)
            if kind == "EXTRA":
                for action in clips.get(key, ()):
                    bpy.data.actions.remove(action)
                done[kind] += 1
                continue
            index = exported[key]
            if kind == "MISSING":
                label = names.animation_name(aid)
                action = bpy.data.actions.new("%s_%d" % (label, var) if var else label)
                action.use_fake_user = True
                action["m2_seq_index"] = next_index
                next_index += 1
                targets = [action]
            else:
                targets = [a for a in clips.get(key, ()) if not _has_curves(a)]
            for action in targets:
                _stamp(action, model, index)
                _key_clip(action, model, mapped, arm, index, fps, mirror_x)
            done[kind] += 1
    finally:
        anim_builder.set_bone_names(saved_names)
    return done


# ---------------------------------------------------------------------------
def _select_all(kind):
    def update(self, context):
        value = getattr(self, "all_" + kind.lower())
        for item in self.items:
            if item.kind == kind:
                item.selected = value
    return update


class M2AnimSyncItem(PropertyGroup):
    kind: StringProperty()
    anim_id: IntProperty()
    variation: IntProperty()
    selected: BoolProperty(name="")


class M2_UL_anim_sync(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        row = layout.row(align=True)
        row.prop(item, "selected", text="")
        row.label(text=item.name)
        row.label(text="ID %d, variation %d" % (item.anim_id, item.variation))

    def filter_items(self, context, data, propname):
        kind = self.list_id
        flags = [self.bitflag_filter_item if i.kind == kind else 0
                 for i in getattr(data, propname)]
        return flags, []


class M2_OT_anim_sync(Operator):
    """Compare the animations with the Game Export Folder, then choose what to add, fill or delete"""
    bl_idname = "m2.anim_sync"
    bl_label = "Sync with Export"
    bl_options = {"REGISTER", "UNDO"}

    items: CollectionProperty(type=M2AnimSyncItem, options={"SKIP_SAVE"})
    active_missing: IntProperty(options={"SKIP_SAVE"})
    active_empty: IntProperty(options={"SKIP_SAVE"})
    active_extra: IntProperty(options={"SKIP_SAVE"})
    all_missing: BoolProperty(name="All", default=True, update=_select_all("MISSING"),
                              options={"SKIP_SAVE"})
    all_empty: BoolProperty(name="All", default=True, update=_select_all("EMPTY"),
                            options={"SKIP_SAVE"})
    all_extra: BoolProperty(name="All", default=False, update=_select_all("EXTRA"),
                            options={"SKIP_SAVE"})
    mirror_x: BoolProperty(name="Mirror X (same as at import)", default=False)

    def invoke(self, context, event):
        arm = find_armature(context)
        if arm is None:
            self.report({"ERROR"}, "No imported WoW armature in the scene.")
            return {"CANCELLED"}
        source = context.scene.get("m2_source_m2", "")
        path = export_path(source)
        if path is None:
            self.report({"ERROR"}, "No file for '%s' in the Game Export Folder (check "
                        "the add-on preferences)." % (os.path.basename(source) or "?"))
            return {"CANCELLED"}
        try:
            model = factory.load_model(path)
        except Exception as exc:  # noqa: BLE001
            self.report({"ERROR"}, "Could not read %s: %s" % (path, exc))
            return {"CANCELLED"}
        mapped = bone_map(model, arm)
        if sum(n is not None for n in mapped) < len(mapped) // 2:
            self.report({"ERROR"}, "The export model has a different skeleton.")
            return {"CANCELLED"}

        self.items.clear()
        for kind, aid, var in compare(model, mapped):
            item = self.items.add()
            item.kind, item.anim_id, item.variation = kind, aid, var
            item.name = names.animation_name(aid)
            item.selected = kind != "EXTRA"       # never delete unless asked
        if not len(self.items):
            self.report({"INFO"}, "The animations already match the export.")
            return {"CANCELLED"}
        _pending.clear()
        _pending.update(model=model, mapped=mapped, arm=arm.name, path=path)
        return context.window_manager.invoke_props_dialog(
            self, width=520, confirm_text="Confirm")

    def draw(self, context):
        layout = self.layout
        layout.label(text=_pending.get("path", ""), icon="FILE")
        for kind, label, icon in _KINDS:
            count = sum(i.kind == kind for i in self.items)
            if not count:
                continue
            box = layout.box()
            row = box.row()
            row.label(text="%s: %d" % (label, count), icon=icon)
            row.prop(self, "all_" + kind.lower())
            box.template_list("M2_UL_anim_sync", kind, self, "items",
                              self, "active_" + kind.lower(), rows=5)
        layout.prop(self, "mirror_x")

    def execute(self, context):
        arm = context.scene.objects.get(_pending.get("arm", ""))
        if arm is None:
            self.report({"ERROR"}, "Open the dialog again.")
            return {"CANCELLED"}
        chosen = [(i.kind, i.anim_id, i.variation) for i in self.items if i.selected]
        render = context.scene.render
        done = apply(_pending["model"], _pending["mapped"], arm, chosen,
                     render.fps / render.fps_base, self.mirror_x)
        _pending.clear()
        self.report({"INFO"}, "Added %d, filled %d, deleted %d animation(s). Export "
                    "with 'New Model' on." % (done["MISSING"], done["EMPTY"],
                                              done["EXTRA"]))
        return {"FINISHED"}


classes = (M2AnimSyncItem, M2_UL_anim_sync, M2_OT_anim_sync)
