"""Pets in People: dogs and cats are faces of another kind (face_version PET_VERSION). `faces-group` groups them
apart from people, and the People index keeps the two kinds in separate halves of its vectors, so a pet and a
person never score against each other. A made-up library (review/tests/people_world.py); the pets are "Pet A"
and "Pet B", and no real animal or person appears here. Run from the repo root:
    ./venv/bin/python -m unittest discover -s review/tests -t .
"""
import sqlite3
import sys
import unittest
from io import BytesIO
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "review"))
import people  # noqa: E402
import photo_cull as pc  # noqa: E402
from review.tests import test_people as tp  # noqa: E402
from review.tests.people_world import D, World, unit  # noqa: E402

PET = pc.PET_VERSION
HALF = people.VEC_DIM // 2
FACE_K, PET_K = people.KIND_FACE, people.KIND_PET


def add_pets(w: World, plan=None) -> dict:
    """Pets "Pet A" and "Pet B" photographed on the days of `plan` {name: {folder: count}}. Returns {name: face ids}."""
    plan = plan or {"Pet A": {"2026/2026-01-01": 5, "2026/2026-01-02": 5, "2026/2026-01-03": 4},
                    "Pet B": {"2026/2026-01-02": 4, "2026/2026-01-03": 4}}
    out = {}
    for name, days in plan.items():
        out[name] = [w.add_face(name, folder, version=PET) for folder, n in days.items() for _ in range(n)]
    w.commit()
    return out


def stored(w: World, face_id: int):
    con = sqlite3.connect(w.db)
    try:
        return con.execute("SELECT face_version FROM faces WHERE id=?", (face_id,)).fetchone()[0]
    finally:
        con.close()


# ======================================================================= faces-group
class PetGroups(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.humans = [f["id"] for f in self.w.faces]

    def meta(self):
        con = sqlite3.connect(self.w.db)
        try:
            return dict(con.execute("SELECT k, v FROM face_groups_meta").fetchall())
        finally:
            con.close()

    def groups(self, ids):
        return {i: self.w.group_of(i) for i in ids}

    def test_people_group_exactly_as_they_do_without_any_pet(self):
        alone = World()
        self.addCleanup(alone.close)
        self.assertEqual(alone.group()[0], 0)
        add_pets(self.w)
        code, out = self.w.group()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.groups(self.humans), alone_groups(alone, self.humans))

    def test_people_are_grouped_by_the_same_function_on_the_same_input(self):
        """What faces-group wrote for people is group_faces() on the people's own rows, nothing else."""
        add_pets(self.w)
        self.w.group()
        con = sqlite3.connect(self.w.db)
        rows = con.execute("SELECT id, path, score, sharp, vector FROM faces WHERE face_version=? ORDER BY id",
                           (pc.FACE_VERSION,)).fetchall()
        con.close()
        folders = {}
        fol = np.array([folders.setdefault(r[1].rsplit("/", 1)[0], len(folders)) for r in rows])
        vecs = np.stack([pc.unpack_vector(r[4]) for r in rows])
        good = np.array([r[2] >= pc.FACE_GOOD_SCORE and r[3] >= pc.FACE_GOOD_SHARP for r in rows])
        grp, _ = pc.group_faces(vecs, fol, good, np.array([r[0] for r in rows]))
        self.assertEqual([self.w.group_of(r[0]) for r in rows], [None if g < 0 else int(g) for g in grp])

    def test_pets_are_grouped_on_their_own_and_never_with_people(self):
        pets = add_pets(self.w)
        self.w.group()
        a, b = pets["Pet A"], pets["Pet B"]
        ga, gb = {self.w.group_of(i) for i in a}, {self.w.group_of(i) for i in b}
        self.assertEqual((len(ga), len(gb)), (1, 1))
        self.assertNotEqual(ga, gb)
        every_pet = set(a) | set(b)
        self.assertTrue(ga <= every_pet and gb <= every_pet)                     # a pet group's key is a pet's face id
        self.assertEqual(ga, {min(a)})
        human_groups = {g for g in self.groups(self.humans).values() if g is not None}
        self.assertTrue(human_groups.isdisjoint(every_pet))

    def test_a_pet_with_a_persons_exact_vector_still_groups_with_pets_only(self):
        pets = add_pets(self.w)
        twin = self.w.add_face("Pet A", "2026/2026-01-04", version=PET, vector=self.w.vector(self.w.ids("alex")[0]))
        human_twin = self.w.add_face("alex", "2026/2026-01-04", vector=self.w.vector(pets["Pet A"][0]))
        self.w.commit()
        self.w.group()
        pet_ids = {i for v in pets.values() for i in v} | {twin}
        self.assertTrue(self.w.group_of(twin) is None or self.w.group_of(twin) in pet_ids)             # never a person's group
        self.assertTrue(self.w.group_of(human_twin) is None or self.w.group_of(human_twin) not in pet_ids)

    def test_a_pet_needs_a_good_sighting_to_make_a_group_and_its_rule_is_score_and_size(self):
        w = World(days={})
        self.addCleanup(w.close)
        for day in ("2026/2026-01-01", "2026/2026-01-02"):
            for _ in range(3):
                w.add_face("Pet A", day, version=PET, score=0.9, sharp=1.0, box_px=120.0)       # sharp does not matter
        w.commit()
        w.group()
        self.assertEqual({w.group_of(f["id"]) for f in w.faces}, {w.faces[0]["id"]})
        small = World(days={})
        self.addCleanup(small.close)
        for day in ("2026/2026-01-01", "2026/2026-01-02"):
            for _ in range(3):
                small.add_face("Pet A", day, version=PET, score=0.9, sharp=200.0, box_px=80.0)  # under PET_GOOD_PX
        small.commit()
        small.group()
        self.assertEqual({small.group_of(f["id"]) for f in small.faces}, {None})
        faint = World(days={})
        self.addCleanup(faint.close)
        for day in ("2026/2026-01-01", "2026/2026-01-02"):
            for _ in range(3):
                faint.add_face("Pet A", day, version=PET, score=0.45, sharp=200.0, box_px=300.0)   # under PET_GOOD_SCORE
        faint.commit()
        faint.group()
        self.assertEqual({faint.group_of(f["id"]) for f in faint.faces}, {None})

    def test_the_meta_counts_pets_and_a_new_pet_runs_the_grouping_again(self):
        self.w.group()
        self.assertEqual((self.meta()["pets_count"], self.meta()["pets_max_id"]), ("0", "0"))
        self.assertIn("Nothing to do", self.w.group()[1])
        pets = add_pets(self.w)
        code, out = self.w.group()
        self.assertEqual(code, 0, out)
        self.assertIn("Done:", out)
        m = self.meta()
        self.assertEqual((m["pets_count"], m["pets_max_id"], m["faces_count"], m["version"]),
                         (str(sum(map(len, pets.values()))), str(max(max(v) for v in pets.values())),
                          str(len(self.humans)), pc.FACE_GROUP_VERSION))
        self.assertIn("Nothing to do", self.w.group()[1])
        before = m["computed_at"]
        self.w.add_face("Pet B", "2026/2026-01-04", version=PET)
        self.assertIn("Done:", self.w.group()[1])
        self.assertNotEqual(self.meta()["computed_at"], before)
        self.assertEqual(self.meta()["pets_count"], str(sum(map(len, pets.values())) + 1))

    def test_pets_only_and_no_people_at_all(self):
        w = World(days={})
        self.addCleanup(w.close)
        add_pets(w)
        code, out = w.group()
        self.assertEqual(code, 0, out)
        self.assertIn("pet groups", out)
        con = sqlite3.connect(w.db)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM face_groups").fetchone()[0], len(w.faces))
        m = dict(con.execute("SELECT k, v FROM face_groups_meta").fetchall())
        con.close()
        self.assertEqual((m["faces_count"], m["faces_max_id"]), ("0", "0"))

    def test_the_grouping_version_is_g2(self):
        self.assertEqual(pc.FACE_GROUP_VERSION, "g2")

    def test_progress_for_people_reads_as_before_and_pets_have_their_own_lines(self):
        add_pets(self.w)
        code, out = self.w.group()
        self.assertIn(f"Loading {len(self.humans)} faces", out)
        self.assertRegex(out, r"Loading \d+ pets \.\.\.")
        self.assertRegex(out, r"pets \[1/3\] per day: 3 folders")
        self.assertRegex(out, r"Done: 3 groups \(3 with 3 or more faces\), 38 of 39 faces grouped, in \d+m\d\ds\.")
        self.assertRegex(out, r"Done: 2 pet groups \(2 with 3 or more faces\), 22 of 22 pets grouped")


def alone_groups(w, ids):
    return {i: w.group_of(i) for i in ids}


# ======================================================================= the rules, on arrays
def halves(person_vecs, pet_vecs):
    """Index vectors, 1024 wide: people in the first half, pets in the second."""
    person_vecs, pet_vecs = np.asarray(person_vecs, np.float32), np.asarray(pet_vecs, np.float32)
    out = np.zeros((len(person_vecs) + len(pet_vecs), people.VEC_DIM), np.float32)
    out[:len(person_vecs), :HALF] = person_vecs
    out[len(person_vecs):, HALF:] = pet_vecs
    return out


class KindsNeverMeet(unittest.TestCase):
    def setUp(self):
        e = tp.basis(4)
        self.e = e
        # faces 1-4 are people, 5-8 pets, with the very same values: e0 four times each, and then e1 once each
        self.vecs = halves([e[0], e[0], e[0], e[1]], [e[0], e[0], e[0], e[1]])
        self.kind = [FACE_K] * 4 + [PET_K] * 4

    def state(self, yes):
        return tp.make_state(self.vecs, kind=self.kind, yes=yes)

    def test_a_pet_never_scores_against_a_person_even_with_identical_values(self):
        st = self.state([(1, 1), (2, 1), (3, 1)])           # a person, confirmed on three faces
        self.assertTrue(np.all(st.scores[1][4:] == 0.0))    # the pets' scores for her are exactly zero
        self.assertAlmostEqual(float(st.scores[1][3]), 0.0, places=6)      # e1: nothing like e0
        np.testing.assert_allclose(st.scores[1][:3], 1.0, atol=1e-6)
        self.assertEqual(st.res.pid.tolist(), [1, 1, 1, -1, -1, -1, -1, -1])
        self.assertEqual(st.res.sug.tolist(), [-1] * 8)

    def test_a_person_is_never_filed_or_suggested_as_a_pet(self):
        st = self.state([(5, 2), (6, 2), (7, 2)])           # a pet, confirmed on three faces
        self.assertTrue(np.all(st.scores[2][:4] == 0.0))
        self.assertEqual(st.res.pid.tolist(), [-1, -1, -1, -1, 2, 2, 2, -1])
        self.assertEqual(st.res.sug.tolist(), [-1] * 8)

    def test_both_at_once_each_keeps_to_its_own_kind(self):
        st = self.state([(1, 1), (2, 1), (3, 1), (5, 2), (6, 2), (7, 2)])
        self.assertEqual(st.res.pid.tolist(), [1, 1, 1, -1, 2, 2, 2, -1])
        self.assertEqual({int(p) for p in st.res.pid[:4]} - {1, -1}, set())
        self.assertEqual({int(p) for p in st.res.pid[4:]} - {2, -1}, set())

    def test_a_suggestion_band_face_is_suggested_only_to_its_own_kind(self):
        like = tp.like(self.e, {0: 0.45, "rest": 3})        # 0.45 alike to e0, in the suggestion band
        vecs = np.concatenate([self.vecs, halves([like], [like])])
        st = tp.make_state(vecs, kind=self.kind + [FACE_K, PET_K], yes=[(1, 1), (2, 1), (3, 1), (5, 2), (6, 2), (7, 2)])
        self.assertEqual((int(st.res.sug[8]), int(st.res.sug[9])), (1, 2))      # each is offered its own kind's person

    def test_a_pet_group_is_never_a_maybe_for_a_person_and_lists_like_any_group(self):
        e = tp.basis(12)
        people_refs = [e[0]] * 3
        near = [tp.like(e, {0: 0.45 + 0.02 * i, "rest": 5 + i}) for i in range(3)]       # alike to the person's faces
        vecs = halves(people_refs + near, near)
        kind = [FACE_K] * 6 + [PET_K] * 3
        st = tp.make_state(vecs, kind=kind, grp=[-1] * 3 + [1] * 3 + [2] * 3, folder=[9] * 3 + [1, 2, 3] + [4, 5, 6],
                           yes=[(1, 1), (2, 1), (3, 1)])
        by_key = {g["key"]: g for g in st.groups}
        self.assertEqual(set(by_key), {1, 2})                                       # the pet group is listed like a group
        self.assertEqual(by_key[1]["maybe"]["id"], 1)                               # the people group may be that person
        self.assertNotIn("maybe", by_key[2])                                        # the pet group, with the same values, is not
        self.assertEqual(set(by_key[2]), {"key", "faces", "photos", "days", "cover"})
        self.assertEqual((by_key[2]["faces"], by_key[2]["days"]), (3, 3))
        self.assertEqual(by_key[2]["cover"], 7)                                     # first of its faces: equal quality


class PetGroupRule(unittest.TestCase):
    """Look-alike pets share a group, so a pet group files its members only when every confirmed pet in it
    is one pet (PET_GROUP_SHARE); a people group keeps GROUP_SHARE (2/3)."""

    def state(self, kind, yes):
        e = tp.basis(8)                               # orthogonal: only the group can make a face anybody's
        none = np.zeros((0, len(e[0])))
        vecs = halves(e, none) if kind == FACE_K else halves(none, e)
        return tp.make_state(vecs, kind=[kind] * 8, grp=[5, 5, 5, 5, 5, 5, -1, 5], yes=yes)

    def test_a_pet_group_with_two_pets_confirmed_in_it_files_nobody_else(self):
        st = self.state(PET_K, [(1, 1), (2, 1), (3, 1), (4, 2)])            # 3 of 4: enough for people
        self.assertEqual(st.res.pid.tolist(), [1, 1, 1, 2, -1, -1, -1, -1])

    def test_a_pet_group_with_one_pet_confirmed_files_the_rest_as_that_pet(self):
        st = self.state(PET_K, [(1, 1), (2, 1)])
        self.assertEqual(st.res.pid.tolist(), [1, 1, 1, 1, 1, 1, -1, 1])
        self.assertEqual(people.PET_GROUP_SHARE, 1.0)

    def test_a_people_group_still_takes_two_thirds(self):
        st = self.state(FACE_K, [(1, 1), (2, 1), (3, 1), (4, 2)])
        self.assertEqual(st.res.pid.tolist(), [1, 1, 1, 2, 1, 1, -1, 1])


class JunkDirection(unittest.TestCase):
    def test_pets_with_low_scores_do_not_feed_it(self):
        e = tp.basis(4)
        people_low, pets_low = [e[0]] * 4, [e[1]] * 6
        vecs = halves(people_low + [e[2]], pets_low)
        score = [0.3] * 4 + [0.9] + [0.2] * 6
        kind = [FACE_K] * 5 + [PET_K] * 6
        with mock.patch.object(people, "JUNK_MIN_LOW", 3):
            base = tp.make_state(vecs, score=score, kind=kind).base
        want = np.zeros(people.VEC_DIM, np.float32)
        want[:HALF] = e[0]
        np.testing.assert_allclose(base.junk_dir, want, atol=1e-6)                  # people's low faces only
        self.assertEqual(float(np.abs(base.junk_dir[HALF:]).sum()), 0.0)

    def test_only_low_pets_give_no_direction_at_all(self):
        e = tp.basis(4)
        vecs = halves([e[2]], [e[1]] * 6)
        with mock.patch.object(people, "JUNK_MIN_LOW", 3):
            base = tp.make_state(vecs, score=[0.9] + [0.2] * 6, kind=[FACE_K] + [PET_K] * 6).base
        self.assertIsNone(base.junk_dir)

    def test_a_pet_group_is_judged_against_a_junk_direction_by_nothing_but_zero(self):
        e = tp.basis(8)
        low = [e[0]] * 4
        pet_group = [e[1]] * 4
        vecs = halves(low + [e[2]] * 3, pet_group)
        score = [0.3] * 4 + [0.9] * 3 + [0.9] * 4
        kind = [FACE_K] * 7 + [PET_K] * 4
        with mock.patch.object(people, "JUNK_MIN_LOW", 3):
            st = tp.make_state(vecs, score=score, kind=kind, grp=[1] * 4 + [-1] * 3 + [2] * 4, folder=[0, 1, 2, 3] + [0] * 3 + [0, 1, 2, 3])
        self.assertEqual([g["key"] for g in st.groups], [2])                        # the junk people group is hidden, the pets' is not


class PersonScore(unittest.TestCase):
    @staticmethod
    def full(vecs, confirmed):
        """person_score the long way: every column, whatever the reference is."""
        ref = vecs[confirmed[people.spread(len(confirmed))]]
        sims = vecs @ ref.T
        k = min(people.TOP_K, len(ref))
        return np.sort(sims, axis=1)[:, -k:].mean(axis=1)

    def library(self):
        rng = np.random.default_rng(4)
        e = unit(rng.normal(size=(30, D)))
        return halves(e[:15], e[10:30])        # people 0..14, pets 15..34 (some pets share a person's values)

    def test_the_half_it_computes_over_gives_the_full_answer(self):
        vecs = self.library()
        for confirmed in (np.arange(0, 8), np.arange(15, 30), np.array([2]), np.array([16, 17])):
            np.testing.assert_allclose(people.person_score(vecs, confirmed), self.full(vecs, confirmed), atol=1e-6,
                                       err_msg=str(confirmed))

    def test_references_of_both_kinds_use_every_column(self):
        vecs = self.library()
        confirmed = np.array([1, 2, 3, 16, 17, 18])
        np.testing.assert_allclose(people.person_score(vecs, confirmed), self.full(vecs, confirmed), atol=1e-6)

    def test_the_other_kinds_faces_score_exactly_zero(self):
        vecs = self.library()
        s = people.person_score(vecs, np.arange(0, 8))
        self.assertTrue(np.all(s[15:] == 0.0))
        s = people.person_score(vecs, np.arange(15, 25))
        self.assertTrue(np.all(s[:15] == 0.0))

    def test_vectors_that_are_not_index_wide_are_scored_as_they_always_were(self):
        rng = np.random.default_rng(5)
        v = unit(rng.normal(size=(12, 16)))
        np.testing.assert_allclose(people.person_score(v, np.arange(5)), self.full(v, np.arange(5)), atol=1e-6)


# ======================================================================= the index over a real database
class PetIndex(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.pets = add_pets(self.w)
        self.w.group()
        self.ix = self.w.index()
        self.st = self.ix.state()

    def test_people_fill_the_first_half_of_each_vector_and_pets_the_second(self):
        b = self.st.base
        self.assertEqual(b.vecs.shape, (len(self.w.faces), people.VEC_DIM))
        for f in self.w.faces:
            i = b.idx_of[f["id"]]
            pet = f["version"] == PET
            self.assertEqual(int(b.kind[i]), PET_K if pet else FACE_K)
            lo, other = (HALF, 0) if pet else (0, HALF)
            np.testing.assert_array_equal(b.vecs[i, lo:lo + HALF], self.w.vector(f["id"]))
            self.assertEqual(float(np.abs(b.vecs[i, other:other + HALF]).sum()), 0.0)

    def test_naming_a_pet_group_files_pets_and_no_person_under_it(self):
        pa, _ = self.ix.create("Pet A", group=min(self.pets["Pet A"]))
        al, _ = self.ix.create("Alex", group=min(self.w.ids("alex")))
        st = self.ix.state()
        b = st.base
        for f in self.w.faces:
            who = int(st.res.pid[b.idx_of[f["id"]]])
            if f["version"] == PET:
                self.assertIn(who, (pa, -1))
            else:
                self.assertIn(who, (al, -1))
        self.assertEqual(set(st.faces[pa].tolist()), {b.idx_of[i] for i in self.pets["Pet A"]})
        self.assertNotIn(al, set(st.res.sug.tolist()) & {pa})

    def test_a_pet_and_a_person_with_one_vector_are_still_two_things(self):
        w = self.w
        twin_pet = w.add_face("Pet A", "2026/2026-01-04", version=PET, vector=w.vector(w.ids("alex")[0]))
        twin_human = w.add_face("alex", "2026/2026-01-04", vector=w.vector(self.pets["Pet A"][0]))
        w.commit()
        pa, _ = self.ix.create("Pet A", group=min(self.pets["Pet A"]))
        al, _ = self.ix.create("Alex", group=min(w.ids("alex")))
        w.group()
        st = self.ix.state()
        i_pet, i_human = st.base.idx_of[twin_pet], st.base.idx_of[twin_human]
        self.assertEqual((float(st.scores[al][i_pet]), float(st.scores[pa][i_human])), (0.0, 0.0))
        self.assertNotEqual(int(st.res.pid[i_pet]), al)
        self.assertNotEqual(int(st.res.pid[i_human]), pa)
        self.assertNotIn(int(st.res.sug[i_pet]), (al,))
        self.assertNotIn(int(st.res.sug[i_human]), (pa,))

    def test_unnamed_pet_groups_are_listed_like_people_groups(self):
        keys = {g["key"]: g for g in self.st.groups}
        a, b = min(self.pets["Pet A"]), min(self.pets["Pet B"])
        self.assertIn(a, keys)
        self.assertIn(b, keys)
        self.assertEqual((keys[a]["faces"], keys[a]["days"]), (len(self.pets["Pet A"]), 3))
        self.assertIn(keys[a]["cover"], self.pets["Pet A"])
        self.assertEqual(set(keys[a]), {"key", "faces", "photos", "days", "cover"})

    def test_a_pets_cover_goes_by_score_and_size_not_sharpness(self):
        w = World(days={})
        self.addCleanup(w.close)
        sure_big = w.add_face("Pet A", "2026/2026-01-01", version=PET, score=0.9, sharp=1.0, box_px=500.0)
        sharp_small = w.add_face("Pet A", "2026/2026-01-02", version=PET, score=0.95, sharp=900.0, box_px=150.0)
        faint = w.add_face("Pet A", "2026/2026-01-03", version=PET, score=0.5, sharp=900.0, box_px=400.0)
        person = w.add_face("alex", "2026/2026-01-01", score=0.9, sharp=1.0, box_px=500.0)    # a person's, same numbers
        w.commit()
        w.write_groups({sure_big: [sure_big, sharp_small, faint]})
        ix = w.index()
        pid, st = ix.create("Pet A", group=sure_big)
        b = st.base
        q = {f: float(b.quality[b.idx_of[f]]) for f in (sure_big, sharp_small, faint, person)}
        self.assertAlmostEqual(q[sure_big], 0.9, places=5)                              # score * min(500, 400) / 400
        self.assertAlmostEqual(q[sharp_small], 0.95 * 150 / 400, places=5)
        self.assertAlmostEqual(q[faint], 0.5, places=5)
        self.assertAlmostEqual(q[person], 0.9 * 1.0 / 200, places=6)                    # a person's still has sharpness in it
        self.assertEqual(st.cover[pid], sure_big)

    def test_good_for_a_pet_is_score_and_box_width_and_not_sharpness(self):
        w = World(days={})
        self.addCleanup(w.close)
        fid = {
            "good": w.add_face("Pet A", "2026/2026-01-01", version=PET, score=0.5, sharp=0.0, box_px=96.0),
            "small": w.add_face("Pet A", "2026/2026-01-01", version=PET, score=0.9, sharp=500.0, box_px=95.0),
            "faint": w.add_face("Pet A", "2026/2026-01-01", version=PET, score=0.49, sharp=500.0, box_px=500.0),
            "person": w.add_face("alex", "2026/2026-01-01", score=0.9, sharp=39.0, box_px=500.0),
        }
        w.commit()
        w.write_groups({fid["good"]: list(fid.values())})
        b = w.index().state().base
        self.assertEqual({k: bool(b.good[b.idx_of[v]]) for k, v in fid.items()},
                         {"good": True, "small": False, "faint": False, "person": False})

    def test_the_faces_in_a_photo_say_which_are_pets(self):
        w = self.w
        photo, ids = w.together("2026/2026-01-01", ["alex"])
        pet = w.add_face("Pet A", "2026/2026-01-01", version=PET, photo=(photo, w.faces[-1]["path"]),
                         box=(0.6, 0.3, 0.9, 0.7))
        w.commit()
        w.group()
        got = {d["id"]: d for d in self.ix.photo_faces(self.ix.state(), photo)}
        self.assertIs(got[pet]["pet"], True)
        self.assertNotIn("pet", got[ids[0]])

    def test_a_database_with_no_pets_is_what_it_was(self):
        w = World()
        self.addCleanup(w.close)
        w.group()
        st = w.index().state()
        self.assertEqual(int(st.base.kind.sum()), 0)
        self.assertEqual(st.base.vecs.shape[1], people.VEC_DIM)
        self.assertEqual(people.Base.empty().vecs.shape, (0, people.VEC_DIM))


class PetRoutes(tp.RoutesCase):
    def jpeg(self, url):
        r = self.c.get("/m/api" + url)
        self.assertEqual((r.status_code, r.mimetype), (200, "image/jpeg"), url)
        try:
            with Image.open(BytesIO(r.data)) as im:
                return im.size
        finally:
            r.close()

    def test_a_pets_square_is_served_like_a_faces(self):
        pet = self.w.add_face("Pet A", "2026/2026-01-01", version=PET)
        self.w.commit()
        self.assertEqual(self.jpeg(f"/face/{pet}?s=small"), (160, 160))
        self.assertEqual(self.jpeg(f"/face/{pet}?s=large"), (480, 480))
        self.assertEqual(self.jpeg(f"/face/{self.w.ids('alex')[0]}"), (160, 160))        # people still are

    def test_a_face_of_an_old_model_is_still_not_found(self):
        old = self.w.add_face("alex", "2026/2026-01-01", version="old-model")
        self.w.commit()
        self.assertEqual(self.c.get(f"/m/api/face/{old}").status_code, 404)

    def test_pets_come_through_the_people_api_as_faces_and_groups(self):
        pets = add_pets(self.w)
        self.w.group()
        status, body = self.get("/people")
        self.assertEqual(status, 200)
        keys = {g["key"] for g in body["groups"]}
        self.assertTrue({min(pets["Pet A"]), min(pets["Pet B"])} <= keys)
        status, named = self.post("/people", {"name": "Pet A", "group": min(pets["Pet A"])})
        self.assertEqual(status, 201, named)
        self.assertEqual((named["name"], named["faces"]), ("Pet A", len(pets["Pet A"])))
        status, faces = self.get(f"/people/{named['id']}/faces")
        self.assertEqual({f["id"] for f in faces["faces"]}, set(pets["Pet A"]))


if __name__ == "__main__":
    unittest.main()
