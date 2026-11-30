"""Run by a background Blender on one outfit library .blend, to change that file only.

    blender -b <library.blend> --python outfit_preview_worker.py -- update <pixels.npy> <gid>
            <gender> <mod> <Garments path> <Extras path>   (relative to the library, or '')
    blender -b <library.blend> --python outfit_preview_worker.py -- add <asset.blend>

``update`` replaces an outfit's thumbnail; ``add`` appends the assets of ``asset.blend``. The
file is saved only if something changed; everything else in it stays as it is.
"""

import sys

import bpy
import numpy as np


def update(pixels, gid, gender, mod, rel, extra_rel):
    small = np.load(pixels)
    h, w, _ = small.shape
    found = [m for m in bpy.data.materials
             if m.asset_data is not None and m.get("m2_outfit_id") == gid
             and m.get("m2_gender") == gender and str(m.get("m2_mod", "")) == mod]
    for m in found:
        m["m2_atlas"] = rel
        m["m2_extras"] = extra_rel
        preview = m.preview_ensure()
        for kind in ("image", "icon"):
            setattr(preview, kind + "_size", (w, h))
            getattr(preview, kind + "_pixels_float").foreach_set(small.ravel())
    return len(found)


def add(source):
    with bpy.data.libraries.load(source) as (src, dst):
        dst.materials = list(src.materials)
    for m in dst.materials:
        m.use_fake_user = True
    return len(dst.materials)


mode, *args = sys.argv[sys.argv.index("--") + 1:]
changed = {"update": update, "add": add}[mode](*args)
if changed:
    bpy.ops.wm.save_mainfile(compress=True)
print("M2_UPDATED", changed)
