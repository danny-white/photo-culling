"""Unit tests for photo-culling & photo-review GPU scheduler integration (DAN-385)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from PIL import Image

REPO = Path(__file__).resolve().parents[2]
SCHEDULER_ROOT = Path(os.environ.get("GPU_SCHEDULER_ROOT", "~/gpu-scheduler")).expanduser().resolve()
for _p in (str(REPO / "review"), str(REPO), str(SCHEDULER_ROOT), str(SCHEDULER_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gpu_queue  # noqa: E402
import photo_cull as pc  # noqa: E402
from review import gpu_export, search  # noqa: E402

import gpu_scheduler.client as gs_client  # noqa: E402
from gpu_scheduler.client import Client, ConflictError, LeaseLostError, TransportError  # noqa: E402


def _load_scheduler_fakes():
    spec = importlib.util.spec_from_file_location(
        "gpu_scheduler_test_fakes", SCHEDULER_ROOT / "tests" / "fakes.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


_fakes = _load_scheduler_fakes()
HTTPFixture = _fakes.HTTPFixture
MemoryNetwork = _fakes.MemoryNetwork


def _make_vlm_json():
    return json.dumps({
        "caption": "A sunny park.",
        "subject": "dog",
        "scene": "park",
        "activity": "playing",
        "indoor_outdoor": "outdoor",
        "time_of_day": "day",
        "animals": "dog",
        "content_type": "photo",
        "people_count": 0,
        "eyes_closed": False,
        "aesthetic": 4,
        "keep_hint": True,
        "tags": ["dog", "park"],
        "issues": [],
        "visible_text": "",
    })


class ConfigAndOffModeTests(unittest.TestCase):
    def tearDown(self):
        gpu_queue.set_client_factory(None)

    def test_off_mode_is_noop_and_keeps_legacy_keep_alive(self):
        with mock.patch.dict(os.environ, {"PHOTO_CULL_GPU_QUEUE": "off"}):
            self.assertFalse(gpu_queue.is_enabled())
            self.assertEqual(gpu_queue.ollama_keep_alive("60m"), "60m")
            with gpu_queue.lease("photo-ingest", "photo-caption9.v1", priority="background") as lease:
                self.assertFalse(lease.scheduled)
                self.assertFalse(lease.skipped)
                lease.check_active()
                lease.progress("run", 0)
                lease.finish("ok", "response_end", 1)

    def test_invalid_mode_fails_closed(self):
        with mock.patch.dict(os.environ, {"PHOTO_CULL_GPU_QUEUE": "maybe"}):
            with self.assertRaises(RuntimeError):
                gpu_queue.is_enabled()


class ScheduledPhotoCullingTests(HTTPFixture, unittest.TestCase):
    def setUp(self):
        self.enterContext(MemoryNetwork().installed())
        super().setUp()
        self.clock.advance(5000)
        catalog = json.loads((SCHEDULER_ROOT / "config" / "profiles.json").read_text())
        self.store.load_catalog(catalog)
        self.store.set_mode("queue", actor="test")
        self.registry.create("photo-ingest", "app")
        self.registry.create("photo-review", "app")
        self.url = f"http://127.0.0.1:{self.server.server_port}"

        def make_client(app: str):
            return Client(self.url, self.registry.directory / f"{app}.token", mode="queue")

        gpu_queue.set_client_factory(make_client)
        self.addCleanup(lambda: gpu_queue.set_client_factory(None))
        self.enterContext(mock.patch.dict(os.environ, {"PHOTO_CULL_GPU_QUEUE": "on"}))

    def _jobs(self):
        with sqlite3.connect(self.store.path) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(
                "SELECT id, app, kind, profile, class, state, parent, done, total FROM jobs ORDER BY created_ms"
            ).fetchall()]

    def _leases(self):
        with sqlite3.connect(self.store.path) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(
                "SELECT sample_profile, outcome, proof, end_done FROM leases ORDER BY fence"
            ).fetchall()]

    def test_analyze_vlm_leases_caption9_with_the_model_kept_loaded_and_oom_downshifts_on_9b(self):
        calls = []

        class FakeOllama:
            def chat(self, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    raise RuntimeError("CUDA out of memory")
                return {"message": {"content": _make_vlm_json()}}

        img = Image.new("RGB", (2000, 1000), (120, 140, 160))
        fields, model_used = pc.analyze_vlm(FakeOllama(), img, fast=False)
        self.assertEqual(model_used, pc.MODEL_PRIMARY)
        self.assertEqual(pc.MODEL_FALLBACK, pc.MODEL_PRIMARY)
        self.assertEqual(fields["subject"], "dog")
        self.assertEqual([c["model"] for c in calls], [pc.MODEL_PRIMARY, pc.MODEL_PRIMARY])
        self.assertEqual([c["keep_alive"] for c in calls], ["5m", "5m"])
        edges = [max(Image.open(io.BytesIO(c["messages"][0]["images"][0])).size) for c in calls]
        self.assertEqual(edges, [2000, pc.MAX_EDGE_OOM])

        leases = self._leases()
        self.assertEqual([l["sample_profile"] for l in leases],
                         ["photo-caption9.v1", "photo-caption9.v1"])
        self.assertEqual([l["outcome"] for l in leases], ["oom", "ok"])
        self.assertEqual([l["proof"] for l in leases], ["response_end", "response_end"])

    def test_analyze_vlm_fast_uses_installed_9b_at_smaller_edge(self):
        calls = []

        class FakeOllama:
            def chat(self, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    raise RuntimeError("CUDA out of memory")
                return {"message": {"content": _make_vlm_json()}}

        img = Image.new("RGB", (2000, 1000), (120, 140, 160))
        fields, model_used = pc.analyze_vlm(FakeOllama(), img, fast=True)
        self.assertEqual(model_used, pc.MODEL_PRIMARY)
        self.assertEqual(fields["subject"], "dog")
        self.assertEqual([c["model"] for c in calls], [pc.MODEL_PRIMARY, pc.MODEL_PRIMARY])
        edges = [max(Image.open(io.BytesIO(c["messages"][0]["images"][0])).size) for c in calls]
        self.assertEqual(edges, [pc.MAX_EDGE_OOM, pc.MAX_EDGE_OOM_MIN])

        leases = self._leases()
        self.assertEqual([l["sample_profile"] for l in leases], ["photo-caption9.v1", "photo-caption9.v1"])
        self.assertEqual([l["outcome"] for l in leases], ["oom", "ok"])

    def test_a_caption_that_runs_out_its_turn_is_a_lost_turn_and_is_not_tried_twice(self):
        chats = []

        class FakeOllama:
            def chat(self, **kwargs):
                chats.append(kwargs)
                raise httpx.ReadTimeout("timed out")

        with tempfile.NamedTemporaryFile(suffix=".jpg") as photo, mock.patch.object(pc.time, "sleep"):
            Image.new("RGB", (64, 64), (120, 140, 160)).save(photo, "JPEG")
            photo.flush()
            with self.assertRaises(pc.GpuTurnLost):
                pc.process_one(FakeOllama(), Path(photo.name), False)
        self.assertEqual(len(chats), 1)

    def test_scheduler_errors_are_told_apart_from_the_work_itself(self):
        for err in (ConflictError("stale_fence", status=409), TransportError("request_deadline"),
                    LeaseLostError("lease_lost")):
            self.assertTrue(gpu_queue.is_scheduler_error(err), err)
        self.assertFalse(gpu_queue.is_scheduler_error(ValueError("not JSON")))
        with mock.patch.dict(os.environ, {"PHOTO_CULL_GPU_QUEUE": "off"}):
            self.assertFalse(gpu_queue.is_scheduler_error(LeaseLostError("lease_lost")))

    def test_infer_daysum_acquires_summary_lease_and_keeps_the_model_loaded(self):
        seen_body = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({
                    "message": {"content": json.dumps({"day": "Park walk", "highlights": "Sunny afternoon"})}
                }).encode()

        def fake_urlopen(req, timeout=300):
            seen_body.update(json.loads(req.data.decode()))
            return FakeResp()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            out = pc.infer_daysum("http://127.0.0.1:11434", "qwen3.5:9b", "2 photos")

        self.assertIn("Park walk", out)
        self.assertEqual(seen_body.get("keep_alive"), "5m")
        leases = self._leases()
        self.assertEqual(len(leases), 1)
        self.assertEqual(leases[0]["sample_profile"], "photo-summary9.v1")
        self.assertEqual(leases[0]["outcome"], "ok")
        self.assertEqual(leases[0]["proof"], "response_end")

    def test_cmd_embed_runs_under_workflow_and_leases_photo_embed(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            conn = pc.connect(db_path)
            conn.execute(
                "INSERT INTO images(path, filename, status, caption) VALUES(?,?,?,?)",
                ("/tmp/a.jpg", "a.jpg", "ok", "A red fox"),
            )
            conn.execute(
                "INSERT INTO images(path, filename, status, caption) VALUES(?,?,?,?)",
                ("/tmp/b.jpg", "b.jpg", "ok", "A blue bird"),
            )
            conn.commit()
            conn.close()

            args = SimpleNamespace(
                db=db_path, folder=None, api_key=None, force=False, limit=None,
                base_url="http://localhost:11434/v1",
            )
            with mock.patch.object(pc, "infer_embed", return_value=[0.1, 0.2, 0.3]):
                pc.cmd_embed(args)

            jobs = self._jobs()
            workflows = [j for j in jobs if j["kind"] == "workflow"]
            steps = [j for j in jobs if j["kind"] == "step"]
            self.assertEqual(len(workflows), 1)
            self.assertEqual(workflows[0]["state"], "succeeded")
            self.assertEqual(workflows[0]["done"], 2)
            self.assertEqual(len(steps), 1)
            self.assertEqual(steps[0]["profile"], "photo-embed.v1")
            self.assertEqual(steps[0]["parent"], workflows[0]["id"])
            self.assertEqual(steps[0]["state"], "succeeded")

    def _run_embed_mid_batch_pause_test(self, *, pause_target: str):
        self.registry.create("op", "operator")
        op = Client(self.url, self.registry.directory / "op.token", mode="queue")
        orig_sleep = time.sleep
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            conn = pc.connect(db_path)
            for i in range(5):
                conn.execute(
                    "INSERT INTO images(path, filename, status, caption) VALUES(?,?,?,?)",
                    (f"/tmp/p{i}.jpg", f"p{i}.jpg", "ok", f"Caption number {i}"),
                )
            conn.commit()
            conn.close()

            seen_texts = []
            saw_paused = threading.Event()
            resumer_err = []

            def resume_once_paused(target_id: str, expect_step_id: str):
                try:
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        jobs = {j["id"]: j for j in self._jobs()}
                        target = jobs.get(target_id)
                        step = jobs.get(expect_step_id)
                        if target and step and target["state"] == "paused" and step["state"] == "paused" and step["done"] == 2:
                            saw_paused.set()
                            st = op.status(target_id)
                            op.control(target_id, st["rev"], "resume")
                            return
                        orig_sleep(0.02)
                    resumer_err.append(f"Timed out waiting for paused state: {self._jobs()}")
                except Exception as exc:  # noqa: BLE001
                    resumer_err.append(repr(exc))

            resumer_thread = None

            def fake_embed(base_url, api_key, model, text):
                nonlocal resumer_thread
                seen_texts.append(text)
                if len(seen_texts) == 2:
                    jobs = self._jobs()
                    wf = next(j for j in jobs if j["kind"] == "workflow")
                    step = next(j for j in jobs if j["kind"] == "step")
                    target_id = wf["id"] if pause_target == "workflow" else step["id"]
                    st = op.status(target_id)
                    op.control(target_id, st["rev"], "pause")
                    # Wait long enough for the fast heartbeat to receive pause_requested.
                    orig_sleep(0.15)
                    resumer_thread = threading.Thread(
                        target=resume_once_paused, args=(target_id, step["id"]), daemon=True
                    )
                    resumer_thread.start()
                return [0.1, 0.2, 0.3]

            args = SimpleNamespace(
                db=db_path, folder=None, api_key=None, force=False, limit=None,
                base_url="http://localhost:11434/v1",
            )
            with mock.patch.object(gs_client, "HEARTBEAT_INTERVAL", 0.03), \
                 mock.patch.object(gpu_queue.time, "sleep", side_effect=lambda s: orig_sleep(min(s, 0.02))), \
                 mock.patch.object(pc, "infer_embed", side_effect=fake_embed):
                pc.cmd_embed(args)

            if resumer_thread is not None:
                resumer_thread.join(timeout=5.0)
            self.assertEqual(resumer_err, [])
            self.assertTrue(saw_paused.is_set(), f"Never observed paused checkpoint: {self._jobs()}")
            self.assertEqual(len(seen_texts), 5)

            conn = pc.connect(db_path)
            embedded_count = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
            conn.close()
            self.assertEqual(embedded_count, 5)

            jobs = self._jobs()
            workflows = [j for j in jobs if j["kind"] == "workflow"]
            steps = [j for j in jobs if j["kind"] == "step"]
            self.assertEqual(len(workflows), 1)
            self.assertEqual(workflows[0]["state"], "succeeded")
            self.assertEqual(workflows[0]["done"], 5)
            self.assertEqual(len(steps), 1, f"Expected single resumed step, got {steps}")
            self.assertEqual(steps[0]["state"], "succeeded")
            self.assertEqual(steps[0]["done"], 5)
            self.assertEqual(steps[0]["total"], 5)
            self.assertEqual([j for j in steps if j["state"] in ("queued", "paused")], [])

            leases = self._leases()
            self.assertEqual([l["outcome"] for l in leases], ["checkpoint", "ok"])
            self.assertEqual([l["end_done"] for l in leases], [2, 5])

    def test_cmd_embed_pause_and_resume_workflow_mid_batch_finishes_cleanly(self):
        self._run_embed_mid_batch_pause_test(pause_target="workflow")

    def test_cmd_embed_pause_and_resume_step_mid_batch_finishes_cleanly(self):
        self._run_embed_mid_batch_pause_test(pause_target="step")

    def test_cmd_pets_spawns_bounded_child_with_queue_off_and_child_exit_proof(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            conn = pc.connect(db_path)
            conn.execute(
                "INSERT INTO images(path, filename, status) VALUES(?,?,?)",
                ("/tmp/p1.jpg", "p1.jpg", "ok"),
            )
            conn.commit()
            conn.close()

            pet_dir = Path(td) / "pets"
            pet_dir.mkdir()
            (pet_dir / pc.PET_DET_FILE).write_bytes(b"x")
            (pet_dir / "projection.npz").write_bytes(b"x")

            seen = {}

            def fake_run(cmd, env=None, check=False):
                seen["cmd"] = cmd
                seen["env"] = env
                return SimpleNamespace(returncode=0)

            args = SimpleNamespace(
                db=db_path, folder=None, limit=None, workers=2, device="auto", force=False,
            )
            with mock.patch.object(pc, "PET_DIR", pet_dir), \
                 mock.patch.object(pc.subprocess, "run", side_effect=fake_run):
                pc.cmd_pets(args)

            self.assertEqual(seen["env"]["PHOTO_CULL_GPU_QUEUE"], "off")
            self.assertIn("--_chunk-paths", seen["cmd"])
            leases = self._leases()
            self.assertEqual(len(leases), 1)
            self.assertEqual(leases[0]["sample_profile"], "photo-pets.v1")
            self.assertEqual(leases[0]["outcome"], "ok")
            self.assertEqual(leases[0]["proof"], "child_exit")

    def test_search_ollama_embed_leases_nomic_query_and_bypasses_on_outage(self):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"embeddings": [[1.0, 0.0, 0.0]]}).encode()

        s = search.Search(
            db_ro=lambda: None, pc=pc, day_of=lambda p: "", day_date=lambda d: "",
            ollama_url="http://127.0.0.1:11434", library_root="/tmp",
        )
        with mock.patch("urllib.request.urlopen", return_value=FakeResp()):
            vec = s._ollama_embed("sunset", priority="interactive")
            self.assertEqual(vec, [1.0, 0.0, 0.0])
            vec_bg = s._ollama_embed("warm up", priority="background")
            self.assertEqual(vec_bg, [1.0, 0.0, 0.0])

        jobs = self._jobs()
        self.assertEqual([j["profile"] for j in jobs], ["nomic-query.v1", "nomic-query.v1"])
        self.assertEqual([j["class"] for j in jobs], ["interactive", "background"])

        # Outage bypass: broken client factory should still let search succeed directly
        gpu_queue.set_client_factory(lambda app: (_ for _ in ()).throw(RuntimeError("controller down")))
        with mock.patch("urllib.request.urlopen", return_value=FakeResp()):
            vec2 = s._ollama_embed("sunset", priority="interactive")
            self.assertEqual(vec2, [1.0, 0.0, 0.0])

    def test_gpu_export_gate_leases_photo_export_and_falls_back_to_cpu_when_busy(self):
        fake_torch = SimpleNamespace(
            device=lambda name: SimpleNamespace(type=name),
            cuda=SimpleNamespace(
                is_available=lambda: True,
                mem_get_info=lambda dev: (4 * 1024**3, 8 * 1024**3),
                empty_cache=lambda: None,
            ),
        )
        gate = gpu_export.GpuGate(timeout=0.5)
        info = {}
        with mock.patch.dict(sys.modules, {"torch": fake_torch}):
            with gate.acquire(info) as dev:
                self.assertEqual(dev.type, "cuda")
                self.assertEqual(info["gpu"], "yes")

        leases = self._leases()
        self.assertEqual(len(leases), 1)
        self.assertEqual(leases[0]["sample_profile"], "photo-export.v1")
        self.assertEqual(leases[0]["outcome"], "ok")

        # When scheduler is unavailable, GpuGate falls back cleanly to CPU (yields None)
        gpu_queue.set_client_factory(lambda app: (_ for _ in ()).throw(RuntimeError("controller down")))
        info2 = {}
        with mock.patch.dict(sys.modules, {"torch": fake_torch}):
            with gate.acquire(info2) as dev:
                self.assertIsNone(dev)
                self.assertEqual(info2["gpu"], "busy")

    def test_gpu_export_checks_memory_only_once_it_holds_the_lease(self):
        # Somebody else's model fills the card until the lease starts, and the scheduler unloads it then.
        free = {"mib": 500}
        seen = []

        def mem_get_info(dev):
            seen.append([lease["outcome"] for lease in self._leases()])
            return free["mib"] * 1024**2, 8 * 1024**3

        fake_torch = SimpleNamespace(
            device=lambda name: SimpleNamespace(type=name),
            cuda=SimpleNamespace(is_available=lambda: True, mem_get_info=mem_get_info, empty_cache=lambda: None),
        )
        gate = gpu_export.GpuGate(timeout=0.5)
        with mock.patch.dict(sys.modules, {"torch": fake_torch}):
            info = {}
            with gate.acquire(info) as dev:
                self.assertIsNone(dev)
            self.assertEqual(info["gpu"], "busy")
            free["mib"] = 6000
            info = {}
            with gate.acquire(info) as dev:
                self.assertEqual(dev.type, "cuda")
            self.assertEqual(info["gpu"], "yes")
        self.assertEqual(seen, [[None], ["cancelled", None]])
        self.assertEqual([lease["outcome"] for lease in self._leases()], ["cancelled", "ok"])

    def test_interactive_search_jumps_ahead_of_queued_background_ingest(self):
        # Hold the single GPU slot with one active photo-caption9 lease, then queue a
        # background caption and an interactive nomic-query; release the holder and verify
        # interactive wins next.
        order = []
        holder_acquired = threading.Event()
        release_holder = threading.Event()
        bg_submitted = threading.Event()

        def holder():
            with gpu_queue.lease("photo-ingest", "photo-caption9.v1", priority="background", timeout=10) as l:
                holder_acquired.set()
                release_holder.wait(timeout=10)
                l.finish("ok", "response_end", 1)

        def bg_waiter():
            bg_submitted.set()
            with gpu_queue.lease("photo-ingest", "photo-caption9.v1", priority="background", timeout=10) as l:
                order.append("background")
                l.finish("ok", "response_end", 1)

        def fg_waiter():
            with gpu_queue.lease("photo-review", "nomic-query.v1", priority="interactive", timeout=10) as l:
                order.append("interactive")
                l.finish("ok", "response_end", 1)

        t_hold = threading.Thread(target=holder)
        t_hold.start()
        self.assertTrue(holder_acquired.wait(timeout=5))

        t_bg = threading.Thread(target=bg_waiter)
        t_bg.start()
        bg_submitted.wait(timeout=2)
        # Wait until background job is actually queued in the store
        for _ in range(50):
            if len(self._jobs()) >= 2:
                break
            threading.Event().wait(0.05)

        t_fg = threading.Thread(target=fg_waiter)
        t_fg.start()
        for _ in range(50):
            if len(self._jobs()) >= 3:
                break
            threading.Event().wait(0.05)

        release_holder.set()
        t_hold.join(timeout=10)
        t_fg.join(timeout=10)
        t_bg.join(timeout=10)

        self.assertEqual(order, ["interactive", "background"])


if __name__ == "__main__":
    unittest.main()
