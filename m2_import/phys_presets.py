"""The user's own physics presets: the tuning values of one physics bone.

Each preset is one text file in the add-on's user folder, so it survives an
add-on update and can be shared by copying the file. The file name is the preset
name. Size, position and mass are not stored: those belong to the model.
"""
import math
import os
import re

import bpy

from . import prefs

_BODY = ("unk0", "unk1", "x1c", "drag")
_JOINT = ("motor_mode", "motor_frequency_hz", "motor_damping_ratio",
          "cone_angle", "lower_twist", "upper_twist")
_SHAPE = ("friction", "restitution")

# property -> the name in the file, in the panel's order
_LABELS = {
    "unk0": "Gravity", "unk1": "Damping Angular", "motor_damping_ratio": "Damping Spring",
    "x1c": "Inertia Scale", "drag": "Drag", "motor_frequency_hz": "Stiffness",
    "friction": "Friction", "restitution": "Bounce", "motor_mode": "Motor Mode",
    "cone_angle": "Cone Angle", "lower_twist": "Twist Min", "upper_twist": "Twist Max",
}
_KEYS = {label.lower(): key for key, label in _LABELS.items()}
_EXT = ".txt"


def presets_dir() -> str:
    try:
        return bpy.utils.extension_path_user(prefs.ADDON_ID, path="physics_presets", create=True)
    except ValueError:              # not installed as an extension
        return bpy.utils.user_resource("CONFIG", path="elune_m2/physics_presets", create=True)


def file_name(name: str) -> str:
    """``name`` without the characters a file name cannot hold."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", name):
        name = "_" + name
    return name


def _path(name: str) -> str:
    return os.path.join(presets_dir(), name + _EXT)


def names() -> list:
    try:
        found = os.listdir(presets_dir())
    except OSError:
        return []
    return sorted((f[:-len(_EXT)] for f in found if f.lower().endswith(_EXT)), key=str.lower)


def load(name: str) -> dict:
    """The values of one preset. Lines it does not know are ignored, so a note
    in a shared file does no harm. Raises ``ValueError`` for a file with no
    usable value."""
    values = {}
    try:
        with open(_path(name), encoding="utf-8-sig") as fh:
            for line in fh:
                label, sep, text = line.partition("=")
                key = _KEYS.get(label.strip().lower())
                if not sep or key is None:
                    continue
                number = float(text.strip())
                if not math.isfinite(number):
                    raise ValueError("%s is not a number" % label.strip())
                values[key] = int(number) if key == "motor_mode" else number
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("cannot read preset '%s' (%s)" % (name, exc)) from exc
    if not values:
        raise ValueError("preset '%s' holds no values" % name)
    return values


def capture(body, joint) -> dict:
    """The values of a body and the shoulder joint that drives it."""
    props = body.m2_phys_body
    values = {key: getattr(props, key) for key in _BODY}
    if joint is not None and joint.m2_phys_joint.joint_type == "SHOULDER":
        values.update({key: getattr(joint.m2_phys_joint, key) for key in _JOINT})
    if len(props.shapes):
        values.update({key: getattr(props.shapes[0], key) for key in _SHAPE})
    return values


def apply(values: dict, body, joint):
    """Set the values one by one, so that each runs its own update: a running
    preview follows, and Mirror Edits copies it to the other side."""
    props = body.m2_phys_body
    for key in _BODY:
        if key in values:
            setattr(props, key, values[key])
    if joint is not None and joint.m2_phys_joint.joint_type == "SHOULDER":
        for key in _JOINT:
            if key in values:
                setattr(joint.m2_phys_joint, key, values[key])
    for shape in props.shapes:
        for key in _SHAPE:
            if key in values:
                setattr(shape, key, values[key])


def save(name: str, values: dict) -> bool:
    """Store a preset. True when it replaced one with the same name."""
    path = _path(name)
    replaced = os.path.exists(path)
    with open(path, "w", encoding="utf-8") as fh:
        for key, label in _LABELS.items():
            if key in values:
                value = values[key]
                fh.write("%s = %s\n" % (label, value if isinstance(value, int) else "%.6g" % value))
    return replaced


def remove(name: str):
    try:
        os.remove(_path(name))
    except FileNotFoundError:
        pass
