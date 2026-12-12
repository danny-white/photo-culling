"""One-off: import the pet spike's labels into annotations.db, as People labels on the pet faces
`photo_cull.py pets` found.

    ./venv/bin/python review/import_pet_labels.py --labels labels.json --db trial_out/trial.db \\
        [--anno trial_out/annotations.db] [--spike-dir DIR] [--allow-existing NAME ...] [--apply]

The spike's labels.json has `sightings` [{id, path, box, label}], `group` {group key: label}, `wrong`
[sighting index] and `crop` {index: label}. Each sighting is matched to the `faces` row at PET_VERSION with
the same path and the best box overlap (IoU of at least MATCH_IOU), then:

  label "Mixed" or "Other animal"   nothing
  label "Not an animal"             face_ignored
  any other label                   a pet's name: the person is made if no person has that name (any
                                    case), and the face is face_yes for them, how = named
  `wrong` sighting with no label    face_no for the name its group had, if the group was named (the
                                    groups come from the spike's label_server.py in --spike-dir)

A face that already has a face_yes or face_ignored row, or a face_no row for the same person, is left as it
is: nothing is overwritten. If a person with a name already exists, it is NOT merged into: the clashes are
listed, and --apply refuses unless --allow-existing NAME is given for each. Without --apply it is a dry run
that prints the counts and what it would do, and changes nothing. The writes are one transaction. Run it
while the review server is quiet: the People index reads labels at its next grouping run or label write.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import people  # noqa: E402
import photo_cull as pc  # noqa: E402

MATCH_IOU = 0.5
NO_LABEL = ("Mixed", "Other animal")     # sightings that get nothing
IGNORE_LABEL = "Not an animal"


def iou(a, b) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


def spike_groups(spike_dir: Path):
    """(detections {id: {path, box, ...}}, groups {sighting id: group key}) from the spike's label_server.py,
    imported from `spike_dir`."""
    sys.path.insert(0, str(spike_dir))
    try:
        import label_server
    finally:
        sys.path.remove(str(spike_dir))
    return ({d["id"]: d for d in label_server.DETS},
            {i: g["key"] for g in label_server.GROUPS for i in g["ids"]})


def targets(labels: dict, spike=None):
    """(actions, skipped): actions are (sighting id, path, box, kind, name) with kind "yes", "no" or "ignore"
    (name is None for ignore); skipped counts what is left out and why. `spike` is spike_groups()'s answer,
    or None when the groups of the `wrong` sightings are not known."""
    skipped = Counter()
    out = []
    seen = set()
    for s in labels.get("sightings", []):
        seen.add(s["id"])
        label = (s.get("label") or "").strip()
        if not label or label in NO_LABEL:
            skipped["labelled mixed or other animal"] += 1
        elif label == IGNORE_LABEL:
            out.append((s["id"], s["path"], s["box"], "ignore", None))
        else:
            out.append((s["id"], s["path"], s["box"], "yes", label))
    wrong = [i for i in labels.get("wrong", []) if i not in seen and str(i) not in labels.get("crop", {})]
    if wrong and spike is None:
        skipped["wrong, groups unknown (no --spike-dir)"] += len(wrong)
    elif wrong:
        dets, group_of = spike
        for i in wrong:
            name = (labels.get("group", {}).get(group_of.get(i), "") or "").strip()
            if i not in dets or not name or name in NO_LABEL or name == IGNORE_LABEL:
                skipped["wrong, but its group was not a name"] += 1
            else:
                out.append((i, dets[i]["path"], dets[i]["box"], "no", name))
    return out, skipped


def match(con: sqlite3.Connection, actions) -> tuple[list, int, int]:
    """([(face id, kind, name, sighting id)], unmatched, repeated): each action matched to the face row at
    PET_VERSION with the same path and the best IoU of at least MATCH_IOU. A face wanted twice keeps the first
    (`repeated` counts the others)."""
    rows: dict[str, list] = {}
    for path in {a[1] for a in actions}:
        rows[path] = con.execute("SELECT id, x0, y0, x1, y1 FROM faces WHERE path=? AND face_version=?",
                                 (path, pc.PET_VERSION)).fetchall()
    matched, taken, unmatched, repeated = [], set(), 0, 0
    for sid, path, box, kind, name in actions:
        best = max(((iou(box, r[1:5]), r[0]) for r in rows[path]), default=(0.0, None))
        if best[0] < MATCH_IOU:
            unmatched += 1
        elif best[1] in taken:
            repeated += 1
        else:
            taken.add(best[1])
            matched.append((best[1], kind, name, sid))
    return matched, unmatched, repeated


def existing_labels(anno: sqlite3.Connection | None):
    """(people {lower name: id}, yes faces, ignored faces, no pairs) already in annotations.db."""
    if anno is None:
        return {}, set(), set(), set()

    def rows(sql):
        try:
            return anno.execute(sql).fetchall()
        except sqlite3.OperationalError:     # the tables aren't there yet
            return []
    return ({r[1].lower(): r[0] for r in rows("SELECT id, name FROM people")},
            {r[0] for r in rows("SELECT face_id FROM face_yes")},
            {r[0] for r in rows("SELECT face_id FROM face_ignored")},
            {(r[0], r[1]) for r in rows("SELECT face_id, person_id FROM face_no")})


def plan(matched, have):
    """(todo, clashes, kept): `todo` the label rows to write, `clashes` the names a person already has
    (lower case -> name as given), `kept` how many faces already had a label that stands."""
    by_name, yes, ignored, no = have
    todo, clashes, kept = [], {}, 0
    for fid, kind, name, _ in matched:
        pid = by_name.get(name.lower()) if name else None
        if fid in yes or fid in ignored or (kind == "no" and pid is not None and (fid, pid) in no) \
                or (kind == "yes" and pid is not None and (fid, pid) in no):
            kept += 1
            continue
        if name and pid is not None:
            clashes.setdefault(name.lower(), name)
        todo.append((fid, kind, name))
    return todo, clashes, kept


def apply(anno: sqlite3.Connection, todo) -> Counter:
    """Write `todo` in one transaction; returns what was made."""
    made = Counter()
    anno.executescript(people.SCHEMA)
    at = people.now_iso()
    with anno:
        pid_of = {r[1].lower(): r[0] for r in anno.execute("SELECT id, name FROM people")}
        for fid, kind, name in todo:
            if kind == "ignore":
                anno.execute("INSERT OR IGNORE INTO face_ignored(face_id, at) VALUES(?,?)", (fid, at))
                made["face_ignored"] += 1
                continue
            if name.lower() not in pid_of:
                pid_of[name.lower()] = anno.execute(
                    "INSERT INTO people(name, cover_face, created_at, updated_at) VALUES(?,NULL,?,?)",
                    (name, at, at)).lastrowid
                made["people"] += 1
            pid = pid_of[name.lower()]
            if kind == "yes":
                anno.execute("INSERT OR IGNORE INTO face_yes(face_id, person_id, how, at) VALUES(?,?,'named',?)",
                             (fid, pid, at))
                made["face_yes"] += 1
            else:
                anno.execute("INSERT OR IGNORE INTO face_no(face_id, person_id, at) VALUES(?,?,?)", (fid, pid, at))
                made["face_no"] += 1
    return made


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--labels", type=Path, required=True, help="the spike's labels.json")
    ap.add_argument("--db", type=Path, required=True, help="trial.db, with the faces `photo_cull.py pets` wrote")
    ap.add_argument("--anno", type=Path, help="annotations.db (default: annotations.db next to --db, where the "
                    "review server's --annotations points)")
    ap.add_argument("--spike-dir", type=Path, help="the spike's directory with label_server.py, for the groups of "
                    "the `wrong` sightings (without it they are skipped)")
    ap.add_argument("--allow-existing", action="append", default=[], metavar="NAME",
                    help="a person with this name already exists: add the labels to them (repeat per name)")
    ap.add_argument("--apply", action="store_true", help="write the labels (default: a dry run)")
    a = ap.parse_args(argv)
    anno_path = a.anno or a.db.with_name("annotations.db")
    for p in (a.labels, a.db):
        if not p.exists():
            sys.exit(f"No such file: {p}")
    if a.apply and not anno_path.exists():
        sys.exit(f"No annotations database at {anno_path} (--anno).")

    labels = json.loads(a.labels.read_text())
    actions, skipped = targets(labels, spike_groups(a.spike_dir) if a.spike_dir else None)
    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    try:
        matched, unmatched, repeated = match(con, actions)
    finally:
        con.close()
    ro = sqlite3.connect(f"file:{anno_path}?mode=ro", uri=True) if anno_path.exists() else None
    try:
        todo, clashes, kept = plan(matched, existing_labels(ro))
    finally:
        if ro is not None:
            ro.close()

    allowed = {n.strip().lower() for n in a.allow_existing}
    refused = {k: v for k, v in clashes.items() if k not in allowed}
    kinds = Counter(k for _, k, _ in todo)
    print(f"{len(labels.get('sightings', []))} labelled sightings; {len(actions)} to import "
          f"({sum(1 for x in actions if x[3] == 'yes')} named, {sum(1 for x in actions if x[3] == 'ignore')} not an animal, "
          f"{sum(1 for x in actions if x[3] == 'no')} wrong).")
    print(f"matched to a pet face: {len(matched)}; no matching face: {unmatched}; "
          f"two sightings on one face: {repeated}; already labelled, left as they are: {kept}")
    for why, n in sorted(skipped.items()):
        print(f"skipped: {n} {why}")
    new = {n.lower() for _, _, n in todo if n} - set(clashes)
    print(f"to write: {kinds['yes']} face_yes, {kinds['no']} face_no, {kinds['ignore']} face_ignored; "
          f"{len(new)} new people, {len(clashes)} names that already belong to a person")
    if clashes:
        print("names that already belong to a person (never merged unless --allow-existing NAME):")
        for name in sorted(clashes.values()):
            print(f"  {name}" + ("  (allowed)" if name.lower() in allowed else "  (REFUSED)"))
    if not a.apply:
        print("Dry run: nothing was changed." + (" --apply would refuse until the clashes are allowed." if refused else ""))
        return 0
    if refused:
        print("Refusing to apply: pass --allow-existing NAME for each name above.", file=sys.stderr)
        return 2
    anno = sqlite3.connect(str(anno_path), timeout=5.0)
    try:
        anno.execute("PRAGMA busy_timeout=5000")
        anno.execute("PRAGMA journal_mode=WAL")
        made = apply(anno, todo)
    finally:
        anno.close()
    print("Applied: " + ", ".join(f"{n} {k}" for k, n in sorted(made.items())) + ".")
    return 0


if __name__ == "__main__":
    sys.exit(main())
