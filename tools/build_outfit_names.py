"""Build m2_import/outfit_names.json from Wago DB2 CSV exports + the community listfile.

Usage: python tools/build_outfit_names.py [lists_dir] [out_json]

Chain: item -> ItemModifiedAppearance -> ItemAppearance -> ItemDisplayInfo
       -> ItemDisplayInfoMaterialRes -> TextureFileData -> listfile path -> component base name.
Category: raid/dungeon via JournalEncounterItem -> JournalEncounter -> JournalInstance -> Map.
Output maps each component base name (no extension, no _m/_f/_u) to the best-matching item.
"""
import csv, glob, json, os, re, sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
LISTS = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", ".docs", "Lists")
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "..", "m2_import", "outfit_names.json")
MAX_ITEMS = 40      # items kept per texture (best-ranked first)
ARMOR = {1: "cloth", 2: "leather", 3: "mail", 4: "plate"}
EXPANSIONS = ["Classic", "Burning Crusade", "Wrath of the Lich King", "Cataclysm", "Mists of Pandaria",
              "Warlords of Draenor", "Legion", "Battle for Azeroth", "Shadowlands", "Dragonflight",
              "The War Within", "Midnight"]


def rows(table, build):
    hits = [p for p in glob.glob(os.path.join(LISTS, "%s.%s.*.csv" % (table, build)))
            if not re.search(r"-\d+\.csv$", p)]
    if not hits:
        return []
    with open(hits[0], encoding="utf8", newline="") as f:
        return list(csv.DictReader(f))


def component_bases():
    out = {}
    with open(os.path.join(LISTS, "community-listfile.csv"), encoding="utf8") as f:
        for line in f:
            fid, _, path = line.rstrip("\n").partition(";")
            if path.startswith("item/texturecomponents/") and path.endswith(".blp"):
                b = path.rsplit("/", 1)[1][:-4]
                if b[-2:-1] == "_" and b[-1] in "mfu":
                    b = b[:-2]
                out[int(fid)] = b
    return out


def wowhead_items():
    """{item id: (set name, source)} from tools/wowhead_sets.json (see build_wowhead_sets.py).
    Wowhead's sets group items by look and name outfits the game's tables don't. Empty if the
    file is missing."""
    path = os.path.join(HERE, "wowhead_sets.json")
    try:
        with open(path, encoding="utf8") as f:
            sets = json.load(f)["sets"]
    except (OSError, ValueError):
        return {}
    out = {}
    for s in sets:
        cat = s["cat"].lower()
        src = "raid" if "raid" in cat else "dungeon" if "dungeon" in cat else "other"
        for it in s["items"]:
            out.setdefault(str(it), (s["name"], src))
    return out


def main():
    bases = component_bases()
    wh = wowhead_items()
    # retail-only journal data
    tiers = {r["ID"]: r["Name_lang"] for r in rows("JournalTier", "12.1.7")}
    inst_tier = {r["JournalInstanceID"]: tiers.get(r["JournalTierID"], "") for r in rows("JournalTierXInstance", "12.1.7")}
    maptype = {r["ID"]: int(r["InstanceType"]) for r in rows("Map", "12.1.7")}
    inst = {}
    for r in rows("JournalInstance", "12.1.7"):
        kind = {1: "dungeon", 2: "raid"}.get(maptype.get(r["MapID"]), "other")
        inst[r["ID"]] = (r["Name_lang"], kind, inst_tier.get(r["ID"], ""))
    enc_inst = {r["ID"]: r["JournalInstanceID"] for r in rows("JournalEncounter", "12.1.7")}
    enc_name = {r["ID"]: r["Name_lang"] for r in rows("JournalEncounter", "12.1.7")}
    item_src = {}
    for r in rows("JournalEncounterItem", "12.1.7"):
        i = enc_inst.get(r["JournalEncounterID"])
        if i in inst:
            item_src.setdefault(r["ItemID"], (inst[i], enc_name.get(r["JournalEncounterID"], "")))

    cands = defaultdict(dict)   # base -> {item name: (score, entry)}: every item using the texture
    for build, full in (("1.60", "classic"), ("12.1.7", "retail")):
        tf = defaultdict(list)
        for r in rows("TextureFileData", build):
            tf[r["MaterialResourcesID"]].append(int(r["FileDataID"]))
        di = defaultdict(list)
        for r in rows("ItemDisplayInfoMaterialRes", build):
            di[r["ItemDisplayInfoID"]].append(r["MaterialResourcesID"])
        ap = {r["ID"]: r["ItemDisplayInfoID"] for r in rows("ItemAppearance", build)}
        ima_item = {}
        item_aps = defaultdict(set)
        for r in rows("ItemModifiedAppearance", build):
            item_aps[r["ItemID"]].add(r["ItemAppearanceID"])
            ima_item[r["ID"]] = r["ItemID"]
        sparse = rows("ItemSparse", build)
        name = {r["ID"]: r["Display_lang"] for r in sparse}
        xpac = {r["ID"]: int(r["ExpansionID"]) for r in sparse}
        robe = {r["ID"] for r in sparse if r.get("InventoryType") == "20"}   # robes show the robe geoset
        set_names = {r["ID"]: r["Name_lang"] for r in rows("ItemSet", build)}
        sparse_set = {r["ID"]: set_names.get(r["ItemSet"], "") for r in sparse if r["ItemSet"] != "0"}
        sub = {r["ID"]: (int(r["ClassID"]), int(r["SubclassID"])) for r in rows("Item", build)}
        item_set = {}
        for r in rows("ItemSet", build):
            for k in range(17):
                it = r.get("ItemID_%d" % k)
                if it and it != "0":
                    item_set.setdefault(it, r["Name_lang"])
        for it, nm in sparse_set.items():
            if nm:
                item_set.setdefault(it, nm)
        # Wowhead-style transmog sets (TransmogSet DB2) win over the old ItemSet names.
        # One item can be in several sets: prefer a top-level set, then the lowest UiOrder.
        desc = {r["ID"]: r["Description_lang"] for r in rows("ItemNameDescription", build)}
        all_ts = {r["ID"]: r for r in rows("TransmogSet", build)}
        tsets = {i: r for i, r in all_ts.items() if r["Name_lang"]}

        def root_of(r):
            """The top-level set a recolour belongs to (itself if it has no parent)."""
            seen = set()
            while r["ParentTransmogSetID"] != "0" and r["ID"] not in seen:
                seen.add(r["ID"])
                up = all_ts.get(r["ParentTransmogSetID"])
                if up is None or not up["Name_lang"]:
                    break
                r = up
            return r

        def variant(r, root):
            """Recolour label: the game's own (Purple, Heroic, Combatant I), else the words
            the recolour's name adds to its parent's ('Lavender')."""
            if desc.get(r["ItemNameDescriptionID"]):
                return desc[r["ItemNameDescriptionID"]]
            have = set(root["Name_lang"].lower().split())
            return " ".join(w for w in r["Name_lang"].split() if w.lower() not in have)
        best = {}   # item -> (rank, set name, variant label)
        for r in rows("TransmogSetItem", build):
            it = ima_item.get(r["ItemModifiedAppearanceID"])
            ts = tsets.get(r["TransmogSetID"])
            if not it or not ts:
                continue
            rank = (ts["ParentTransmogSetID"] != "0", int(ts["UiOrder"] or 0))
            if it not in best or rank < best[it][0]:
                root = root_of(ts)
                best[it] = (rank, root["Name_lang"], variant(ts, root))
        tm_set = {it: (v[1], v[2]) for it, v in best.items()}
        for it, nm in sparse_set.items():
            if nm and it not in tm_set:
                tm_set[it] = (nm, "")
        for it, nm in item_set.items():
            if it not in tm_set:
                tm_set[it] = (nm, "")
        for item, aps in item_aps.items():
            if not name.get(item):
                continue
            cls, sc = sub.get(item, (0, 0))
            src = item_src.get(item)
            entry = {"n": name[item], "a": ARMOR.get(sc) if cls == 4 else "",
                     "s": tm_set.get(item, ("", ""))[0], "v": tm_set.get(item, ("", ""))[1],
                     "c": src[0][1] if src else "other",
                     "i": src[0][0] if src else "",
                     "t": src[0][2] if src else EXPANSIONS[xpac[item]] if 0 <= xpac.get(item, -1) < len(EXPANSIONS) else "",
                     "b": src[1] if src else ""}
            if item in robe:
                entry["r"] = 1
            if item in wh:
                # a Wowhead set: its name, its category as the source, no instance/boss
                entry.update(s=wh[item][0], v="", c=wh[item][1], i="", b="", w=1)
            score = ((2 if src else 0) + (1 if entry["s"] else 0) + (0.5 if full == "retail" else 0)
                     + (10 if item in wh else 0))
            for a in aps:
                for m in di.get(ap.get(a), ()):
                    for f in tf.get(m, ()):
                        b = bases.get(f)
                        if b and (name[item] not in cands[b] or score > cands[b][name[item]][0]):
                            cands[b][name[item]] = (score, entry)
    # dedupe entries
    table, index, tex = [], {}, {}
    for b, users in sorted(cands.items()):
        ids = []
        # best-ranked first; the index picks, per outfit, the item that covers most pieces
        for _, e in sorted(users.values(), key=lambda x: -x[0])[:MAX_ITEMS]:
            key = json.dumps(e, sort_keys=True)
            if key not in index:
                index[key] = len(table)
                table.append(e)
            ids.append(index[key])
        tex[b] = ids
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf8") as f:
        json.dump({"entries": table, "tex": tex}, f, separators=(",", ":"), ensure_ascii=False)
    from collections import Counter
    print("wowhead set items matched to a texture:",
          len({it for b in tex for i in tex[b] for it in [table[i]["n"]] if table[i].get("w")}))
    print("component bases in listfile:", len(set(bases.values())), "named:", len(tex), "entries:", len(table))
    print("by category (best item per texture):", Counter(table[i[0]]["c"] for i in tex.values()))
    print("size KB:", os.path.getsize(OUT) // 1024)


main()
