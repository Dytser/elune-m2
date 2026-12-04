"""Fill animations that an earlier export wrote as embedded but empty.

Such a model has no AFID chunk and no pointers into ``.anim`` files, so the
keyframes come from the original model at the same path in the Game Export Folder.
"""

import os

from . import prefs

_TRACKS = ("translation", "rotation", "scale")


def _has_keys(model, index):
    for bone in model.bones:
        for name in _TRACKS:
            track = getattr(bone, name)
            if (track is not None and track.global_sequence < 0
                    and index < len(track.timelines) and track.timelines[index]):
                return True
    return False


def _original_path(m2_path):
    """The Game Export Folder file with the longest matching relative path."""
    root = prefs.path("game_path")
    if not root:
        return None
    parts = os.path.abspath(m2_path).split(os.sep)
    # Keep at least one folder, so a bare file name never matches by accident.
    for start in range(1, len(parts) - 1):
        path = os.path.join(root, *parts[start:])
        if os.path.isfile(path):
            same = os.path.normcase(os.path.abspath(path)) == os.path.normcase(
                os.path.abspath(m2_path))
            return None if same else path
    return None


def restore(model, m2_path, load):
    """Copy the missing keyframes into ``model``. ``load`` parses an .m2 path."""
    if not model.bones or "AFID" in (model.aux_chunks or {}):
        return
    empty = [i for i, s in enumerate(model.sequences)
             if s.flags & 0x20 and not _has_keys(model, i)]
    if not empty:
        return
    path = _original_path(m2_path)
    if not path:
        return
    original = load(path)
    by_key = {(s.id, s.variation_index): i for i, s in enumerate(original.sequences)}
    wanted = []                              # (model index, original index)
    for i in empty:
        s = model.sequences[i]
        j = by_key.get((s.id, s.variation_index))
        # Only sequences that the original keeps in .anim files.
        if j is not None and not original.sequences[j].flags & 0x20 \
                and _has_keys(original, j):
            wanted.append((i, j))
    if not wanted:
        return

    # Match bones by name CRC: an edited model can have added bones.
    source = {}
    for bone in original.bones:
        source.setdefault(bone.name_crc, bone)
    pairs = [(b, source[b.name_crc]) for b in model.bones
             if b.name_crc and b.name_crc in source]
    if len(pairs) < len(original.bones) // 2:
        print("[M2] %s has a different skeleton: animations not restored" % path)
        return

    count = len(model.sequences)
    for bone, other in pairs:
        for name in _TRACKS:
            track, src = getattr(bone, name), getattr(other, name)
            if src is None or track is None or src.global_sequence >= 0 \
                    or track.global_sequence >= 0:
                continue
            for i, j in wanted:
                if j >= len(src.timelines) or not src.timelines[j]:
                    continue
                while len(track.timelines) < count:
                    track.timelines.append([])
                track.timelines[i] = list(src.timelines[j])
                track.interpolation_type = src.interpolation_type
    print("[M2] restored %d empty animation(s) from %s" % (len(wanted), path))
