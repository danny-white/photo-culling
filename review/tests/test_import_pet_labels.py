"""review/import_pet_labels.py: the one-off import of the pet spike's labels into annotations.db. A temp trial.db
with a few pet faces, a hand-made labels.json and (for the `wrong` sightings) a tiny stand-in for the spike's
label_server.py. The pets are "Pet A", "Pet B" and "Pet C": no real animal appears here. Run from the repo root:
    ./venv/bin/python -m unittest discover -s review/tests -t .
"""
import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "review"))
import import_pet_labels as ipl  # noqa: E402
import people  # noqa: E402
import photo_cull as pc  # noqa: E402

LIB = "/lib/2026-01-01"
BOXES = {  # photo name -> the pet faces in it, as fractions
    "p1.jpg": [(0.10, 0.10, 0.50, 0.60)],
    "p2.jpg": [(0.20, 0.20, 0.60, 0.70), (0.65, 0.20, 0.95, 0.70)],
    "p3.jpg": [(0.30, 0.30, 0.70, 0.80)],
    "p4.jpg": [(0.10, 0.10, 0.40, 0.40)],
    "p5.jpg": [(0.10, 0.10, 0.40, 0.40)],
    "p6.jpg": [(0.10, 0.10, 0.40, 0.40)],
}


def shifted(box, d=0.02):
    return [round(v + d, 4) for v in box]


# what the stand-in spike has: detections by id and the groups they were in
SPIKE_LABEL_SERVER = """
DETS = [{"id": 20, "path": "%(lib)s/p5.jpg", "box": [0.1, 0.1, 0.4, 0.4]},
        {"id": 21, "path": "%(lib)s/p6.jpg", "box": [0.1, 0.1, 0.4, 0.4]}]
GROUPS = [{"key": "g1", "ids": [20]}, {"key": "g2", "ids": [21]}]
""" % {"lib": LIB}


class Importer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db, self.anno = self.dir / "trial.db", self.dir / "annotations.db"
        self.labels_path = self.dir / "labels.json"
        con = pc.connect(self.db)
        self.face = {}                      # (photo, k) -> face id
        for photo, boxes in BOXES.items():
            con.execute("INSERT INTO images(path, filename, status) VALUES(?,?, 'ok')", (f"{LIB}/{photo}", photo))
            for k, box in enumerate(boxes):
                cur = con.execute("INSERT INTO faces(path, face_version, x0, y0, x1, y1) VALUES(?,?,?,?,?,?)",
                                  (f"{LIB}/{photo}", pc.PET_VERSION, *box))
                self.face[(photo, k)] = cur.lastrowid
        # a person's face at the same place as a pet's: never a match
        con.execute("INSERT INTO faces(path, face_version, x0, y0, x1, y1) VALUES(?,?,?,?,?,?)",
                    (f"{LIB}/p1.jpg", pc.FACE_VERSION, 0.10, 0.10, 0.50, 0.60))
        con.commit()
        con.close()
        self.write_labels()
        a = sqlite3.connect(self.anno)
        a.executescript(people.SCHEMA)
        a.commit()
        a.close()

    def sighting(self, sid, photo, k, label, d=0.02):
        return {"id": sid, "path": f"{LIB}/{photo}", "box": shifted(BOXES[photo][k], d), "label": label}

    def write_labels(self, **over):
        labels = {
            "sightings": [
                self.sighting(1, "p1.jpg", 0, "Pet A"),
                self.sighting(2, "p2.jpg", 0, "Pet A"),
                self.sighting(3, "p2.jpg", 1, "Pet B"),
                self.sighting(4, "p3.jpg", 0, "Mixed"),
                self.sighting(5, "p4.jpg", 0, "Not an animal"),
                {"id": 6, "path": f"{LIB}/p3.jpg", "box": [0.0, 0.0, 0.1, 0.1], "label": "Pet A"},   # no face there
                self.sighting(7, "p3.jpg", 0, "Other animal"),
            ],
            "group": {"g1": "Pet A", "g2": "Mixed"},
            "wrong": [20, 21],
            "crop": {},
        }
        labels.update(over)
        self.labels_path.write_text(json.dumps(labels))

    def spike_dir(self):
        d = self.dir / "spike"
        d.mkdir(exist_ok=True)
        (d / "label_server.py").write_text(SPIKE_LABEL_SERVER)
        self.addCleanup(sys.modules.pop, "label_server", None)
        return d

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = ipl.main(["--labels", str(self.labels_path), "--db", str(self.db), "--anno", str(self.anno),
                                 *[str(a) for a in argv]])
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def table(self, name):
        con = sqlite3.connect(self.anno)
        try:
            return con.execute(f"SELECT * FROM {name} ORDER BY 1, 2").fetchall()
        finally:
            con.close()

    def everything(self):
        return {t: self.table(t) for t in ("people", "face_yes", "face_no", "face_ignored")}

    def person(self, name):
        con = sqlite3.connect(self.anno)
        try:
            return con.execute("SELECT id FROM people WHERE name=? COLLATE NOCASE", (name,)).fetchone()
        finally:
            con.close()

    # ------------------------------------------------------------------ dry run
    def test_a_dry_run_changes_nothing_and_says_what_it_would_do(self):
        before = self.everything()
        code, out, err = self.run_cli()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.everything(), before)
        self.assertIn("Dry run: nothing was changed", out)
        self.assertIn("to write: 3 face_yes, 0 face_no, 1 face_ignored; 2 new people", out)
        self.assertIn("matched to a pet face: 4; no matching face: 1", out)       # the sighting with no face there
        self.assertIn("skipped: 2 labelled mixed or other animal", out)
        self.assertIn("skipped: 2 wrong, groups unknown (no --spike-dir)", out)

    def test_a_dry_run_does_not_even_create_the_annotations_file(self):
        self.anno.unlink()
        code, out, err = self.run_cli()
        self.assertEqual(code, 0, err)
        self.assertFalse(self.anno.exists())
        self.assertIn("3 face_yes", out)

    # ------------------------------------------------------------------ apply
    def test_apply_makes_the_people_and_the_labels(self):
        code, out, err = self.run_cli("--apply")
        self.assertEqual(code, 0, err)
        names = {r[1] for r in self.table("people")}
        self.assertEqual(names, {"Pet A", "Pet B"})
        a, b = self.person("Pet A")[0], self.person("Pet B")[0]
        yes = {r[0]: (r[1], r[2]) for r in self.table("face_yes")}
        self.assertEqual(yes, {self.face[("p1.jpg", 0)]: (a, "named"), self.face[("p2.jpg", 0)]: (a, "named"),
                               self.face[("p2.jpg", 1)]: (b, "named")})
        self.assertEqual([r[0] for r in self.table("face_ignored")], [self.face[("p4.jpg", 0)]])
        self.assertEqual(self.table("face_no"), [])
        self.assertIn("Applied: 1 face_ignored, 3 face_yes, 2 people.", out)

    def test_it_matches_pet_faces_only_and_by_overlap(self):
        self.run_cli("--apply")
        yes_faces = {r[0] for r in self.table("face_yes")}
        con = sqlite3.connect(self.db)
        try:
            versions = {r[0] for r in con.execute("SELECT face_version FROM faces WHERE id IN (%s)" %
                                                  ",".join(map(str, yes_faces)))}
        finally:
            con.close()
        self.assertEqual(versions, {pc.PET_VERSION})
        self.assertEqual(ipl.iou([0, 0, 1, 1], [0.5, 0, 1.5, 1]), 1 / 3)
        self.assertEqual(ipl.iou([0, 0, 1, 1], [2, 2, 3, 3]), 0.0)

    def test_a_second_apply_adds_nothing(self):
        self.run_cli("--apply")
        before = self.everything()
        code, out, err = self.run_cli("--apply")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.everything(), before)

    def test_wrong_sightings_become_face_no_for_the_name_their_group_had(self):
        code, out, err = self.run_cli("--apply", "--spike-dir", self.spike_dir())
        self.assertEqual(code, 0, err)
        a = self.person("Pet A")[0]
        self.assertEqual([r[:2] for r in self.table("face_no")], [(self.face[("p5.jpg", 0)], a)])   # g2 was Mixed: nothing

    def test_the_summary_counts_the_wrong_sightings_whose_group_was_not_a_name(self):
        code, out, err = self.run_cli("--spike-dir", self.spike_dir())
        self.assertEqual(code, 0, err)
        self.assertIn("skipped: 1 wrong, but its group was not a name", out)
        self.assertIn("1 face_no", out)

    def test_a_wrong_sighting_with_its_own_label_is_that_label_and_not_a_face_no(self):
        self.write_labels(crop={"20": "Pet B"}, sightings=[self.sighting(20, "p5.jpg", 0, "Pet B")], wrong=[20])
        self.run_cli("--apply", "--spike-dir", self.spike_dir())
        self.assertEqual(self.table("face_no"), [])
        self.assertEqual([r[0] for r in self.table("face_yes")], [self.face[("p5.jpg", 0)]])

    # ------------------------------------------------------------------ never overwrite, never merge
    def test_existing_labels_on_a_face_are_left_alone(self):
        con = sqlite3.connect(self.anno)
        con.execute("INSERT INTO people(id, name, created_at, updated_at) VALUES(50, 'Pet C', 't', 't')")
        con.execute("INSERT INTO face_yes(face_id, person_id, how, at) VALUES(?, 50, 'confirmed', 't')",
                    (self.face[("p1.jpg", 0)],))
        con.execute("INSERT INTO face_ignored(face_id, at) VALUES(?, 't')", (self.face[("p2.jpg", 0)],))
        con.commit()
        con.close()
        code, out, err = self.run_cli("--apply")
        self.assertEqual(code, 0, err)
        yes = {r[0]: r[1:3] for r in self.table("face_yes")}
        self.assertEqual(yes[self.face[("p1.jpg", 0)]], (50, "confirmed"))                # still hers, not Pet A
        self.assertNotIn(self.face[("p2.jpg", 0)], yes)                                   # it was ignored: stays so
        self.assertEqual(set(yes), {self.face[("p1.jpg", 0)], self.face[("p2.jpg", 1)]})
        self.assertIn("left as they are: 2", out)

    def test_a_name_that_already_has_a_person_refuses_the_apply_and_writes_nothing(self):
        con = sqlite3.connect(self.anno)
        con.execute("INSERT INTO people(id, name, created_at, updated_at) VALUES(7, 'pet a', 't', 't')")
        con.commit()
        con.close()
        before = self.everything()
        code, out, err = self.run_cli("--apply")
        self.assertEqual(code, 2)
        self.assertIn("Refusing to apply", err)
        self.assertIn("Pet A  (REFUSED)", out)
        self.assertEqual(self.everything(), before)                                        # not even Pet B

    def test_the_dry_run_lists_the_clashes_too(self):
        con = sqlite3.connect(self.anno)
        con.execute("INSERT INTO people(id, name, created_at, updated_at) VALUES(7, 'PET A', 't', 't')")
        con.commit()
        con.close()
        code, out, err = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("names that already belong to a person", out)
        self.assertIn("(REFUSED)", out)
        self.assertIn("--apply would refuse", out)

    def test_allow_existing_adds_to_that_person_without_making_another(self):
        con = sqlite3.connect(self.anno)
        con.execute("INSERT INTO people(id, name, created_at, updated_at) VALUES(7, 'pet a', 't', 't')")
        con.commit()
        con.close()
        code, out, err = self.run_cli("--apply", "--allow-existing", "PET A")
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(r[1] for r in self.table("people")), ["Pet B", "pet a"])   # Pet B is new, Pet A is not doubled
        self.assertEqual({r[1] for r in self.table("face_yes") if r[0] == self.face[("p1.jpg", 0)]}, {7})
        self.assertIn("(allowed)", out)

    def test_it_is_one_transaction(self):
        con = sqlite3.connect(self.anno)
        con.execute("CREATE TRIGGER no_ignoring BEFORE INSERT ON face_ignored BEGIN SELECT RAISE(ABORT, 'boom'); END")
        con.commit()
        con.close()
        with self.assertRaises(sqlite3.DatabaseError):
            self.run_cli("--apply")
        self.assertEqual((self.table("people"), self.table("face_yes")), ([], []))        # the people and yeses rolled back

    def test_missing_files_exit_with_a_message(self):
        self.labels_path.unlink()
        code, out, err = self.run_cli()
        self.assertEqual(code, 1)

    def test_the_default_annotations_file_sits_next_to_the_database(self):
        out, code = io.StringIO(), 0
        with contextlib.redirect_stdout(out):
            code = ipl.main(["--labels", str(self.labels_path), "--db", str(self.db)])
        self.assertEqual(code, 0)
        self.assertIn("1 face_ignored", out.getvalue())     # it found the (empty) annotations.db beside trial.db


if __name__ == "__main__":
    unittest.main()
