"""photo_cull's `pets` step: the projection maths, `cmd_pets` with a fake `Pets` (no torch, no model files),
the way photo_cull imports without torch, and one run of the real models on a synthetic picture when torch,
ultralytics and timm are installed (venv-pets). A temp DB and small synthetic pictures: the library on the
NAS is never read. The animals are "Pet A" and "Pet B": no real animal appears in these tests. Run from the repo root:
    ./venv/bin/python -m unittest discover -s review/tests -t .
"""
import contextlib
import io
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import photo_cull as pc  # noqa: E402


class Projection(unittest.TestCase):
    def test_it_is_the_centred_projection_made_unit(self):
        rng = np.random.default_rng(1)
        mean = rng.normal(size=1024).astype(np.float32)
        comps = rng.normal(size=(512, 1024)).astype(np.float32)
        v = rng.normal(size=(3, 1024)).astype(np.float32)
        v /= np.linalg.norm(v, axis=1, keepdims=True)
        out = pc.pet_project(v, mean, comps)
        want = (v.astype(np.float64) - mean) @ comps.T.astype(np.float64)
        want /= np.linalg.norm(want, axis=1, keepdims=True)
        self.assertEqual((out.shape, out.dtype), ((3, 512), np.float32))
        np.testing.assert_allclose(out, want, atol=1e-5)
        np.testing.assert_allclose(np.linalg.norm(out, axis=1), 1.0, atol=1e-5)

    def test_a_fixed_vector_gives_a_fixed_answer(self):
        mean = np.zeros(1024, np.float32)
        mean[0] = 1.0
        comps = np.zeros((512, 1024), np.float32)
        comps[0, 0], comps[1, 1] = 1.0, 1.0       # the first two dimensions, the rest dropped
        v = np.zeros(1024, np.float32)
        v[1] = 3.0
        v[0] = 1.0 + 4.0                          # (5 - 1, 3) -> (4, 3) -> (0.8, 0.6)
        out = pc.pet_project(v, mean, comps)
        np.testing.assert_allclose(out[:2], [0.8, 0.6], atol=1e-6)
        self.assertEqual(float(np.abs(out[2:]).sum()), 0.0)

    def test_the_stored_projection_file_has_the_shapes_the_step_needs(self):
        f = pc.PET_DIR / "projection.npz"
        if not f.exists():
            self.skipTest(f"needs {f}")
        z = np.load(f)
        self.assertEqual((z["mean"].shape, z["components"].shape), ((1024,), (512, 1024)))
        self.assertEqual((z["mean"].dtype, z["components"].dtype), (np.float32, np.float32))

    def test_the_square_pads_with_the_mean_colour_and_centres(self):
        sq = pc.pet_square(Image.new("RGB", (100, 50), (10, 20, 30)))
        self.assertEqual(sq.size, (224, 224))
        self.assertEqual(sq.getpixel((112, 112)), (10, 20, 30))
        self.assertEqual(sq.getpixel((112, 2)), pc.PET_FILL)


class WithoutTorch(unittest.TestCase):
    def test_photo_cull_imports_and_builds_its_commands_without_loading_the_heavy_libraries(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import photo_cull as pc; pc.build_parser(); "
                "pc.Pets(); assert not any(m in sys.modules for m in ('torch', 'ultralytics', 'timm')), 'loaded'")
        r = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)


# Where the fake detector finds animals, by picture size: (box in pixels, score). (200, 100) has two, (160, 120) none.
ANIMALS = {(200, 100): [((20, 10, 80, 70), 0.9), ((100, 10, 190, 90), 0.6)], (160, 120): [], (120, 160): [((30, 40, 90, 110), 0.8)]}
SIZES = {"a.jpg": (200, 100), "b.jpg": (160, 120), "c.jpg": (120, 160)}


class FakePets:
    """Stands in for photo_cull.Pets: finds ANIMALS in a picture of the size it is, with the vector `hot` lights up."""
    hot = 0
    device_asked = None
    import_error = None
    during = None

    def __init__(self, device="auto", model_dir=None):
        FakePets.device_asked = device

    def load(self):
        if FakePets.import_error:
            raise FakePets.import_error
        return "cpu"

    def find(self, im):
        if FakePets.during:
            FakePets.during(im.info["name"])
        w, h = im.size
        out = []
        for i, ((x0, y0, x1, y1), score) in enumerate(ANIMALS[im.size]):
            v = np.zeros(512, np.float32)
            v[(FakePets.hot + i) % 512] = 1.0
            out.append({"box": [x0 / w, y0 / h, x1 / w, y1 / h], "kps": None, "score": score, "sharp": 12.5,
                        "eye_px": None, "box_px": float(x1 - x0), "vector": v, "species": "dog"})
        return out


class PetsCommand(unittest.TestCase):
    """cmd_pets on a temp DB of three photos, with the models faked: a.jpg has two animals, b.jpg none, c.jpg one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db = self.root / "t.db"
        self.day1, self.day2 = self.root / "lib" / "2026-01-01", self.root / "lib" / "2026-01-02"
        self.loaded, self.load_errors = [], {}
        models = self.root / "models"
        models.mkdir()
        for f in (pc.PET_DET_FILE, "projection.npz"):
            (models / f).write_bytes(b"")
        FakePets.hot, FakePets.device_asked, FakePets.import_error, FakePets.during = 0, None, None, None
        conn = pc.connect(self.db)
        for day in (self.day1, self.day2):
            for name in SIZES:
                conn.execute("INSERT INTO images(path, filename, status) VALUES(?,?, 'ok')", (str(day / name), name))
        conn.execute("INSERT INTO images(path, filename, status) VALUES(?,?, 'error')", (str(self.day1 / "broken.jpg"), "broken.jpg"))
        conn.commit()
        conn.close()
        test = self

        def fake_load(path):
            test.loaded.append(str(path))
            if path.name in test.load_errors:
                raise test.load_errors[path.name]
            im = Image.new("RGB", SIZES[path.name], (120, 120, 120))
            im.info["name"] = path.name
            return im

        for p in (mock.patch.object(pc, "load_source", fake_load), mock.patch.object(pc, "PET_DIR", models),
                  mock.patch.object(pc, "Pets", FakePets)):
            p.start()
            self.addCleanup(p.stop)

    def rows(self, version=pc.PET_VERSION):
        conn = pc.connect(self.db)
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM faces WHERE face_version=? ORDER BY id", (version,))]
        finally:
            conn.close()

    def checked(self):
        conn = pc.connect(self.db)
        try:
            return {(Path(r["path"]).parent.name, Path(r["path"]).name, r["face_version"]): r["faces"]
                    for r in conn.execute("SELECT * FROM faces_checked")}
        finally:
            conn.close()

    def cli(self, *argv):
        out, code = io.StringIO(), 0
        with contextlib.redirect_stdout(out):
            try:
                args = pc.build_parser().parse_args(["pets", "--db", str(self.db), *[str(a) for a in argv]])
                args.func(args)
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
                if isinstance(e.code, str):
                    out.write(e.code)
        return code, out.getvalue()

    def test_a_run_writes_the_animals_as_faces_at_the_pet_version(self):
        code, out = self.cli("--folder", self.day1)
        self.assertEqual(code, 0, out)
        rows = self.rows()
        self.assertEqual([Path(r["path"]).name for r in rows], ["c.jpg", "a.jpg", "a.jpg"])   # newest first
        c, a1, a2 = rows
        self.assertEqual((c["x0"], c["y0"], c["x1"], c["y1"]), (30 / 120, 40 / 160, 90 / 120, 110 / 160))
        self.assertEqual((a1["x0"], a1["x1"], a1["score"], a1["box_px"]), (20 / 200, 80 / 200, 0.9, 60.0))
        self.assertEqual(a2["score"], 0.6)
        for r in rows:
            self.assertEqual(r["face_version"], pc.PET_VERSION)
            self.assertIsNone(r["kps"])
            self.assertIsNone(r["eye_px"])
            self.assertEqual(r["sharp"], 12.5)
            self.assertTrue(r["created_at"])
            v = pc.unpack_vector(r["vector"])
            self.assertEqual(v.shape, (512,))
            self.assertAlmostEqual(float(np.linalg.norm(v)), 1.0, places=5)
        self.assertEqual(self.rows(pc.FACE_VERSION), [])                # nothing at the people's version
        self.assertEqual(sorted({Path(p).parent.name for p in self.loaded}), ["2026-01-01"])   # --folder limits the run

    def test_a_photo_without_animals_is_checked_too(self):
        self.cli("--folder", self.day1)
        self.assertEqual(self.checked(), {("2026-01-01", "a.jpg", pc.PET_VERSION): 2,
                                          ("2026-01-01", "b.jpg", pc.PET_VERSION): 0,
                                          ("2026-01-01", "c.jpg", pc.PET_VERSION): 1})

    def test_the_faces_step_and_the_pets_step_do_not_see_each_others_checks(self):
        with contextlib.closing(pc.connect(self.db)) as con:
            con.execute("INSERT INTO faces_checked VALUES(?, ?, 0, 'now')", (str(self.day1 / "a.jpg"), pc.FACE_VERSION))
            con.commit()
        self.cli("--folder", self.day1)
        self.assertEqual(self.checked()[("2026-01-01", "a.jpg", pc.PET_VERSION)], 2)

    def test_a_second_run_does_nothing_and_a_killed_run_resumes(self):
        self.cli("--limit", "2")
        self.assertEqual(len(self.checked()), 2)
        self.loaded.clear()
        self.cli()
        self.assertEqual((len(self.checked()), len(self.loaded), len(self.rows())), (6, 4, 6))
        before = self.rows()
        self.loaded.clear()
        code, out = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("Nothing to check", out)
        self.assertEqual((self.loaded, self.rows()), ([], before))      # not opened, same rows and ids

    def test_force_replaces_the_pet_rows_of_the_photo_and_only_those(self):
        self.cli("--folder", self.day1)
        with contextlib.closing(pc.connect(self.db)) as con:
            con.execute("INSERT INTO faces(path, face_version, x0, y0, x1, y1) VALUES(?, ?, 0, 0, 1, 1)",
                        (str(self.day1 / "a.jpg"), pc.FACE_VERSION))
            con.commit()
        old = self.rows()
        FakePets.hot = 100
        code, out = self.cli("--folder", self.day1, "--force")
        self.assertEqual(code, 0, out)
        rows = self.rows()
        self.assertEqual(len(rows), len(old))                           # replaced, not doubled
        self.assertEqual(sorted(int(np.argmax(pc.unpack_vector(r["vector"]))) for r in rows), [100, 100, 101])
        self.assertEqual(len(self.rows(pc.FACE_VERSION)), 1)           # a person's face row is not touched
        self.assertEqual(len([k for k in self.checked() if k[2] == pc.PET_VERSION]), 3)

    def test_a_photo_that_cannot_be_read_is_not_checked_and_the_run_fails(self):
        self.load_errors["b.jpg"] = pc.LoadError("Input/output error")
        code, out = self.cli("--folder", self.day1)
        self.assertEqual(code, 1)
        self.assertIn("ERROR Input/output error", out)
        self.assertEqual(sorted(k[1] for k in self.checked()), ["a.jpg", "c.jpg"])
        self.load_errors.clear()
        self.loaded.clear()
        code, out = self.cli("--folder", self.day1)
        self.assertEqual(code, 0, out)
        self.assertEqual([Path(p).name for p in self.loaded], ["b.jpg"])

    def test_a_model_error_is_counted_like_a_read_error(self):
        def boom(name):
            if name == "c.jpg":
                raise RuntimeError("cuda out of memory")
        FakePets.during = boom
        code, out = self.cli("--folder", self.day1)
        self.assertEqual(code, 1)
        self.assertIn("cuda out of memory", out)
        self.assertEqual(sorted(k[1] for k in self.checked()), ["a.jpg", "b.jpg"])

    def test_it_says_which_device_it_runs_on_and_passes_the_choice_on(self):
        code, out = self.cli("--folder", self.day1, "--device", "cuda")
        self.assertEqual(FakePets.device_asked, "cuda")
        self.assertIn("on cpu", out)               # what the (fake) models say they run on, not what was asked
        self.cli("--folder", self.day2)
        self.assertEqual(FakePets.device_asked, "auto")

    def test_missing_libraries_say_to_use_the_pets_venv(self):
        FakePets.import_error = ImportError("No module named 'torch'")
        code, out = self.cli()
        self.assertEqual(code, 1)
        self.assertIn("venv-pets/bin/python", out)
        self.assertEqual((self.loaded, self.rows()), ([], []))

    def test_missing_model_files_exit_before_anything_is_read(self):
        with tempfile.TemporaryDirectory() as empty, mock.patch.object(pc, "PET_DIR", Path(empty)):
            code, out = self.cli()
        self.assertEqual(code, 1)
        self.assertIn("projection.npz", out)
        self.assertEqual(self.loaded, [])

    def test_a_missing_database_exits(self):
        self.db.unlink()
        code, out = self.cli()
        self.assertEqual(code, 1)
        self.assertIn("No database", out)

    def test_progress_line_and_the_done_line(self):
        code, out = self.cli("--folder", self.day1)
        self.assertRegex(out, r"\[3/3\] checked  \(\d+ms/photo, 3 animals so far, ETA \d+m\d\ds\)")
        self.assertIn("Done: 3 ok / 0 error, 3 animals", out)

    def test_the_default_database_step_is_in_the_parser(self):
        args = pc.build_parser().parse_args(["pets"])
        self.assertEqual((args.device, args.force, args.workers), ("auto", False, 4))
        self.assertIs(args.func, pc.cmd_pets)


try:
    import timm  # noqa: F401
    import torch  # noqa: F401
    import ultralytics  # noqa: F401
    HAVE_TORCH = (pc.PET_DIR / pc.PET_DET_FILE).exists() and (pc.PET_DIR / "projection.npz").exists()
except ImportError:
    HAVE_TORCH = False


@unittest.skipUnless(HAVE_TORCH, "needs torch, ultralytics and timm (venv-pets) and the files in models/pets")
class RealModels(unittest.TestCase):
    def test_a_picture_without_animals_finds_none_and_the_models_load_once(self):
        pets = pc.Pets(device="cpu")
        self.assertEqual(pets.load(), "cpu")
        det = pets._det
        self.assertEqual(pets.find(Image.new("RGB", (400, 300), (90, 120, 60))), [])
        pets.load()
        self.assertIs(pets._det, det)

    def test_embed_gives_unit_512_d_rows_and_one_batch_equals_one_at_a_time(self):
        pets = pc.Pets(device="cpu")
        pets.load()
        rng = np.random.default_rng(2)
        crops = [Image.fromarray(rng.integers(0, 255, (224, 224, 3), dtype=np.uint8)) for _ in range(2)]
        both = pets.embed(crops)
        self.assertEqual(both.shape, (2, 512))
        np.testing.assert_allclose(np.linalg.norm(both, axis=1), 1.0, atol=1e-5)
        np.testing.assert_allclose(pets.embed(crops[1:])[0], both[1], atol=1e-4)
        self.assertEqual(pets.embed([]).shape, (0, 512))

    def test_the_device_choice_is_made_once_and_loading_is_thread_safe(self):
        pets = pc.Pets(device="cpu")
        found = []
        ts = [threading.Thread(target=lambda: found.append(pets.load())) for _ in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(found, ["cpu"] * 3)


if __name__ == "__main__":
    unittest.main()
