"""Locate a model's external ``.anim`` files.

Lookup order (first hit wins):

1. ``<model>NNNN-NN.anim``, or ``<FileDataID>.anim``, next to the model.
2. The path that the listfile gives for the FileDataID (from the AFID chunk),
   below the Game Export Folder.
3. A file with one of the names from step 1 anywhere in the Game Export Folder.
"""

import os
import struct

from . import prefs, textures

_index_cache = {}     # export folder -> {lower-case file name: [paths]}


def clear_cache():
    """Forget the folder scans. Files can change between two imports."""
    _index_cache.clear()


def parse_afid(raw):
    """AFID chunk body -> {(anim id, variation): FileDataID}."""
    out = {}
    for pos in range(0, len(raw or b"") - 7, 8):
        anim_id, variation, fid = struct.unpack_from("<HHI", raw, pos)
        if fid:
            out[(anim_id, variation)] = fid
    return out


def _index(root):
    if root not in _index_cache:
        found = {}
        for folder, _dirs, files in os.walk(root):
            for name in files:
                low = name.lower()
                if low.endswith(".anim"):
                    found.setdefault(low, []).append(os.path.join(folder, name))
        _index_cache[root] = found
    return _index_cache[root]


def _shared_folders(path, other):
    """How many trailing folder names two file paths have in common."""
    a = os.path.dirname(os.path.abspath(path)).lower().split(os.sep)
    b = os.path.dirname(os.path.abspath(other)).lower().split(os.sep)
    n = 0
    while n < min(len(a), len(b)) and a[-1 - n] == b[-1 - n]:
        n += 1
    return n


class AnimFinder:
    """Find the ``.anim`` file of each sequence of one model or skeleton."""

    def __init__(self, name_base, afid=None):
        self.name_base = name_base
        self.afid = afid or {}
        self._listed = None

    def _listfile_paths(self):
        if self._listed is None:
            self._listed = textures._read_listfile(
                prefs.path("listfile"), set(self.afid.values()))
        return self._listed

    def find(self, seq):
        """Path of the ``.anim`` file for ``seq``, or None."""
        suffix = "%04d-%02d.anim" % (seq.id, seq.variation_index)
        fid = self.afid.get((seq.id, seq.variation_index))
        folder = os.path.dirname(self.name_base)
        names = [os.path.basename(self.name_base) + suffix]
        if fid:
            names.append("%d.anim" % fid)

        for name in names:
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                return path

        root = prefs.path("game_path")
        if not root or not os.path.isdir(root):
            return None
        rel = self._listfile_paths().get(fid) if fid else None
        if rel:
            path = os.path.join(root, rel.replace("/", os.sep))
            if os.path.isfile(path):
                return path

        index = _index(root)
        for name in names:
            hits = index.get(name.lower())
            if hits:
                # Two races or genders can share a name: take the closest folder.
                return max(hits, key=lambda p: _shared_folders(p, self.name_base))
        return None
