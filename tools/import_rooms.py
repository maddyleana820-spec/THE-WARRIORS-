"""Turn the campus "Class Room and Lab Details" spreadsheet into static/campus_locations.json.

    py tools/import_rooms.py "Class_Room_and_Lab_Details_A_C_Block_V2.xlsx"

Reads every "Old Class Room No. | Modified Room No." column pair and uses the MODIFIED
room number and name. Run it again whenever the spreadsheet changes, then reload the app.
"""
import json
import os
import re
import sys

import openpyxl

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(BASE, "static", "campus_locations.json")
FLOORS = {"0": "Ground floor", "1": "First floor", "2": "Second floor", "3": "Third floor", "4": "Fourth floor", "5": "Fifth floor"}


def kind_of(name):
    n = name.lower()
    if "water doctor" in n:
        return "water"
    if "rest room" in n or "toilet" in n or "wash room" in n:
        return "restroom"
    if "lab" in n or "laborator" in n or "workshop" in n or "studio" in n:
        return "lab"
    if "class room" in n:
        return "classroom"
    if "seminar" in n or "theatre" in n or "hall" in n or "hub" in n or "lounge" in n or "library" in n:
        return "hall"
    if "office" in n or "faculty" in n or "staff" in n or "principal" in n or "controller" in n or "hr" in n or "iqac" in n:
        return "office"
    if "store" in n or "pantry" in n or "house keeping" in n or "housekeeping" in n or "power house" in n:
        return "facility"
    return "other"


def parse(path):
    ws = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    rooms, seen, sections = [], set(), {}        # section heading per column pair
    for r in rows:
        cells = [("" if v is None else str(v).strip()) for v in r]
        for i in range(1, len(cells) - 1, 2):
            old, new = cells[i], cells[i + 1]
            if not new or new.lower().startswith("modified"):
                continue
            if not old and new.isupper():                       # section titles such as OUTSIDE AREAS / NEXTGEN
                sections[i] = new
                if new == "RESEARCH HUB":
                    rooms.append({"code": "RH", "name": "Research Hub", "block": "Research Hub", "floor": "", "kind": "hall"})
                continue
            m = re.match(r"^([A-Z]\d*[A-Za-z]*\d*)\s*-\s*(.+)$", new)
            if m:
                code, name = m.group(1), m.group(2).strip()
            elif re.match(r"^[A-Z]\d", old) or re.match(r"^\d+$", old):
                code, name = old, new
            else:
                continue
            section = sections.get(i, "")
            if section == "NEXTGEN" or re.match(r"^\d+$", code):  # NextGen building floors (201, 301)
                floor = name[:1].upper() + name[1:].lower()
                block, code, name = "NextGen", "NG" + code, "NextGen building, " + floor.lower()
            elif section == "OUTSIDE AREAS":
                block, floor = "Outside areas", ""
            else:
                block = "%s Block" % code[0]
                floor = FLOORS.get(code[1], "") if len(code) > 1 else ""
            if name.lower() == "water doctor":
                name = "Water Doctor (drinking water point)"
            key = (code, name)
            if key in seen:
                continue
            seen.add(key)
            rooms.append({"code": code, "name": name, "block": block, "floor": floor, "kind": kind_of(name)})
    for r in rooms:
        r["label"] = "%s - %s" % (r["code"], r["name"]) if r["code"] not in ("RH",) else r["name"]
    order = {"A Block": 0, "B Block": 1, "C Block": 2, "Outside areas": 3, "NextGen": 4, "Research Hub": 5}
    rooms.sort(key=lambda r: (order.get(r["block"], 9), r["floor"] != "Ground floor", list(FLOORS.values()).index(r["floor"]) if r["floor"] in FLOORS.values() else 9, r["code"]))
    return rooms


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    rooms = parse(sys.argv[1])
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"source": os.path.basename(sys.argv[1]), "rooms": rooms}, f, ensure_ascii=False, indent=1)
    print("Wrote %d rooms to %s" % (len(rooms), OUT))
