"""Read saved Wowhead 'Transmog Sets' list pages and write tools/wowhead_sets.json.

Usage: python tools/build_wowhead_sets.py [pages_dir] [out_json]

The pages are saved by hand in a browser (Ctrl+S, one file per page of the list at
https://www.wowhead.com/transmog-sets); nothing is fetched. Each list row holds a set's id and
name, a category label ("Classic World Set", "Dungeon Set", ...) and links to its items. Wowhead
groups items that share one look into sets of its own, many of which are not in the game's
TransmogSet table, so these names are used by build_outfit_names.py ahead of the game's.

Output: {"sets": [{"id": 1127, "name": "Mageweave Regalia", "cat": "Classic World Set",
                   "items": [9998, 9999, ...]}, ...]}
"""
import glob
import html
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PAGES = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", ".docs", "TransmogSets")
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "wowhead_sets.json")

ROW = re.compile(r'<tr class="listview-row">(.*?)</tr>', re.S)
SET = re.compile(r'href="[^"]*?transmog-set=(\d+)[^"]*"[^>]*>([^<]+)</a>')
CAT = re.compile(r'<div class="small">([^<]*)</div>')
ITEM = re.compile(r'href="[^"]*?item=(\d+)')


def parse(text):
    for row in ROW.findall(text):
        m = SET.search(row)
        if not m:
            continue
        cat = CAT.search(row)
        items = []
        for i in ITEM.findall(row):
            if int(i) not in items:
                items.append(int(i))
        yield {"id": int(m.group(1)), "name": html.unescape(m.group(2)).strip(),
               "cat": html.unescape(cat.group(1)).strip() if cat else "", "items": items}


def main():
    files = sorted(glob.glob(os.path.join(PAGES, "*.htm*")))
    if not files:
        sys.exit("no .htm files in %s" % PAGES)
    sets, seen = [], {}
    for path in files:
        with open(path, encoding="utf8", errors="replace") as f:
            rows = list(parse(f.read()))
        print("%-32s %3d sets" % (os.path.basename(path), len(rows)))
        for r in rows:
            if r["id"] in seen:
                continue
            seen[r["id"]] = r
            sets.append(r)
    with open(OUT, "w", encoding="utf8") as f:
        json.dump({"sets": sets}, f, ensure_ascii=False, indent=0, separators=(",", ":"))
    print("total", len(sets), "sets,", sum(len(s["items"]) for s in sets), "item links ->", OUT)


main()
