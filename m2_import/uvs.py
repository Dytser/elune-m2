"""UV maps of imported meshes: the extra one the outfit atlas uses, and the one export writes."""

import numpy as np

ATLAS_UV = "Outfit Atlas UV"
SKIN_TEXTURE = "1"      # M2 texture type 1: the composited character skin; creatures don't use it


def uses_character_skin(mesh):
    """True for a player character mesh: one of its materials draws the character skin."""
    return any(m is not None
               and str(m.get("m2_texture_types", "")).split(",")[0] == SKIN_TEXTURE
               for m in mesh.materials)


def export_uv_layer(mesh):
    """The UV map export writes: the active one, except that the outfit atlas map is only for
    painting, so then it is 'UVMap' (else the render map, else any other)."""
    layers = mesh.uv_layers
    active = layers.active
    if active is None or active.name != ATLAS_UV:
        return active
    others = [l for l in layers if l.name != ATLAS_UV]
    return (layers.get("UVMap")
            or next((l for l in others if l.active_render), None)
            or (others[0] if others else None))


def add_atlas_uv(mesh):
    """Give ``mesh`` the UV map for the body-only atlas: the skin UVs stretched 2x in U, so the
    body half of the skin fills the square atlas. The head's UVs land outside the image, where
    nothing can be painted. The active and render maps stay as they were. Returns False if the
    mesh has no UV map to make it from."""
    layers = mesh.uv_layers
    if ATLAS_UV in layers:
        return True
    src = export_uv_layer(mesh)
    if src is None:
        return False
    src_name = src.name
    active = layers.active.name
    render = next((l.name for l in layers if l.active_render), src_name)
    buf = np.empty(len(mesh.loops) * 2, np.float32)
    src.uv.foreach_get("vector", buf)
    buf[0::2] *= 2.0
    new = layers.new(name=ATLAS_UV)
    if new is None:                 # Blender allows 8 UV maps
        return False
    new.uv.foreach_set("vector", buf)
    layers[active].active = True
    layers[render].active_render = True
    return True
