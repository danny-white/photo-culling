"""Phone -> Lightroom -> phone, end to end: the review server records decisions and sends them,
the real AI Cull plugin (SyncAICull.lua on the fake SDK, under lua5.1) applies them and writes a
receipt, and the server reads the receipt back. Uses the real trial.db (read-only), a temp
annotations.db and a temp inbox. PeopleRoundTrip does the same for people: names given through the
routes reach the plugin as people.tsv and come out as People > name keywords (a made-up library, no
trial.db needed). Run from the repo root:
    ./venv/bin/python -m unittest discover -s review/tests -t .
"""
import contextlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "review"))
sys.path.insert(0, str(ROOT))
TRIAL_DB = ROOT / "trial_out" / "trial.db"
DAY = "2026/2026-10-01"
MAC_DIR = "/Volumes/Passport/Pictures/2026/2026-10-01/"
H = {"X-Culling-Bay": "1"}
from review.tests.helpers import anno_connection  # noqa: E402


def run_lightroom(tmp: Path, photos: dict, pick) -> dict:
    """Run the plugin once on the fake SDK (lightroom-plugin/tests/run_sync.lua) and pick `pick` in its dialog.
    photos: {path in Lightroom: (pickStatus, rating, caption[, keywords, peopleSet])} as the catalog holds them;
    keywords are full names joined by `|` ("Family|People > Pat"). Returns {file name: [pickStatus, rating,
    caption, keywords, peopleSet]} as the catalog holds them afterwards."""
    spec = tmp / "photos.tsv"
    spec.write_text("".join(f"{path}\t" + "\t".join(str(v) for v in values) + "\n" for path, values in photos.items()))
    out = subprocess.run(["lua5.1", "lightroom-plugin/tests/run_sync.lua", str(spec), str(pick)],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return {parts[0]: parts[1:] for parts in (line.split("\t") for line in out.splitlines())}


@unittest.skipUnless(TRIAL_DB.exists() and shutil.which("lua5.1"), "needs trial.db and lua5.1")
class RoundTrip(unittest.TestCase):
    def setUp(self):
        from flask import Flask
        import mobile
        import photo_cull as pc
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.inbox = tmp / "inbox"
        self.inbox.mkdir()

        def db_ro():
            con = sqlite3.connect(f"file:{TRIAL_DB}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            return con

        def anno():
            return anno_connection(tmp / "annotations.db")

        app = Flask(__name__)
        self.bp = mobile.make_blueprint(
            db_ro=db_ro, anno=anno, pc=pc, cache_dir=tmp, static_dir=tmp, state_dir=tmp / "state",
            inbox=self.inbox, check_mount=False)
        app.register_blueprint(self.bp)
        self.c = app.test_client()
        self.anno = anno

    def tearDown(self):
        self.tmp.cleanup()

    def ids(self):
        body = self.c.get(f"/m/api/day/{DAY}").get_json()
        return {f["file"]: f for s in body["stacks"] for f in s["frames"]}

    def decide(self, action_id, changes):
        r = self.c.post("/m/api/decide", json={"action_id": action_id, "day": DAY, "label": action_id,
                                                "changes": changes}, headers=H)
        self.assertTrue(r.get_json()["ok"], r.get_json())

    def lightroom(self, photos, pick):
        """Run the plugin; photos: {file: (pickStatus, rating, caption)} as they are in Lightroom."""
        return run_lightroom(Path(self.tmp.name), {f"{MAC_DIR}{f}": v for f, v in photos.items()}, pick)

    def poll(self):
        self.bp.ingest_lightroom_reports()
        self.bp.ingest_lightroom_reports()

    def states(self):
        fr = self.ids()
        return {f: (fr[f]["decision"] or {}).get("state") for f in fr}

    def test_phone_to_lightroom_and_back(self):
        fr = self.ids()
        note = "Burst reject · kept DSC05039"
        self.decide("keep-39", [{"id": fr["DSC05039.ARW"]["id"], "flag": "pick", "via": "card"}] + [
            {"id": fr[f]["id"], "flag": "reject", "note": note, "via": "card"}
            for f in ("DSC05036.ARW", "DSC05037.ARW", "DSC05038.ARW")])
        self.decide("hero-61", [{"id": fr["DSC05061.ARW"]["id"], "flag": "pick", "stars": 5, "via": "card"}])
        self.decide("rej-62", [{"id": fr["DSC05062.ARW"]["id"], "flag": "reject", "via": "sweep"}])

        sent = self.c.post(f"/m/api/day/{DAY}/send", json={}, headers=H).get_json()
        self.assertEqual(sent["queued"], 6)
        lines = (self.inbox / "cull-decisions.tsv").read_text().splitlines()
        self.assertEqual(lines[0], "#cull-decisions v1")
        self.assertIn(f"2026-10-01\tDSC05036.ARW\treject\t\t{note}", lines)
        self.assertIn("2026-10-01\tDSC05061.ARW\tpick\t5\t", lines)
        self.assertEqual(set(self.states().values()) - {None}, {"queued"})

        # Lightroom: you had picked DSC05038 by hand; DSC05062 isn't in the selection
        lr = self.lightroom({
            "DSC05036.ARW": (0, 0, ""), "DSC05037.ARW": (0, 0, ""), "DSC05038.ARW": (1, 0, ""),
            "DSC05039.ARW": (0, 0, ""), "DSC05061.ARW": (0, 0, "")}, self.inbox / "cull-decisions.tsv")
        self.assertEqual(lr["DSC05036.ARW"][:2], ["-1", "0"])
        self.assertEqual(lr["DSC05036.ARW"][2], note)
        self.assertIn("Cull > Burst reject", lr["DSC05036.ARW"][3])
        self.assertEqual(lr["DSC05038.ARW"][:3], ["1", "0", ""])     # your pick, no note
        self.assertEqual(lr["DSC05039.ARW"][0], "1")
        self.assertEqual(lr["DSC05061.ARW"][:2], ["1", "5"])
        self.assertFalse((self.inbox / "cull-decisions.tsv").exists())  # moved to applied/

        self.poll()
        st = self.states()
        self.assertEqual(st["DSC05036.ARW"], "landed")
        self.assertEqual(st["DSC05039.ARW"], "landed")
        self.assertEqual(st["DSC05061.ARW"], "landed")
        self.assertEqual(st["DSC05038.ARW"], "conflict")
        self.assertEqual(st["DSC05062.ARW"], "missing")
        self.assertEqual(self.ids()["DSC05038.ARW"]["decision"]["outcome"], "you picked it")

        # the plugin's catalog file: what Lightroom now holds, and who set it
        fr = self.ids()
        self.assertEqual(fr["DSC05038.ARW"]["lr"], {"pick": 1, "rating": 0, "by": "you", "stars_by": ""})
        self.assertEqual(fr["DSC05036.ARW"]["lr"]["by"], "phone")
        self.assertEqual(fr["DSC05061.ARW"]["lr"], {"pick": 1, "rating": 5, "by": "phone", "stars_by": "phone"})
        self.assertIsNone(fr["DSC05062.ARW"]["lr"])                     # not in the Lightroom selection

        # Send again: only the missing one goes; landed and conflict rows stay put
        again = self.c.post(f"/m/api/day/{DAY}/send", json={}, headers=H).get_json()
        self.assertEqual(again["queued"], 1)
        self.assertEqual([l.split("\t")[1] for l in (self.inbox / "cull-decisions.tsv").read_text().splitlines() if not l.startswith("#")],
                         ["DSC05062.ARW"])
        days = {d["day"]: d for d in self.c.get("/m/api/days").get_json()["days"]}
        self.assertEqual((days[DAY]["landed"], days[DAY]["conflicts"]), (4, 1))
        self.assertEqual(days[DAY]["lr_done"], 1)                       # the burst you picked from by hand

    def test_lost_rows_are_written_again(self):
        fr = self.ids()
        self.decide("rej-61", [{"id": fr["DSC05061.ARW"]["id"], "flag": "reject", "via": "card"}])
        self.c.post(f"/m/api/day/{DAY}/send", json={}, headers=H)
        con = self.anno()
        con.execute("UPDATE cull_decisions SET sent_at='2026-10-10T11:00:00'")   # sent well before the receipt
        con.commit(); con.close()
        (self.inbox / "cull-decisions.tsv").unlink()                            # deleted with an earlier file
        (self.inbox / "applied").mkdir()
        (self.inbox / "applied" / "20261010-120000-receipt.tsv").write_text("#cull-receipt v1\n")
        self.poll()
        self.assertEqual(self.states()["DSC05061.ARW"], "queued")
        self.assertIn("DSC05061.ARW", (self.inbox / "cull-decisions.tsv").read_text())

    def test_caption_repairs_do_not_acknowledge_phone_decisions(self):
        frames = self.ids()
        self.decide("two-picks", [{"id": frames[file]["id"], "flag": "pick", "via": "card"}
                                 for file in ("DSC05036.ARW", "DSC05061.ARW")])
        self.c.post(f"/m/api/day/{DAY}/send", json={}, headers=H)
        con = self.anno()
        con.execute("UPDATE cull_decisions SET sent_at='2026-10-10T11:00:00', send_version=NULL")
        con.commit(); con.close()
        pending = self.inbox / "cull-decisions.tsv"
        pending.unlink()
        applied = self.inbox / "applied"
        applied.mkdir()
        repaired = "2026-10-01\tDSC05036.ARW\tcaption_repaired\trestored AI sentence\n"
        left = "2026-10-01\tDSC05061.ARW\tcaption_repair_left\tcaption no longer matches the junk text\n"
        header = "#cull-receipt v1\n"
        (applied / "20261010-120000-receipt.tsv").write_text(header + repaired + left)
        self.poll()
        self.assertEqual(self.states()["DSC05036.ARW"], "queued")
        self.assertEqual(self.states()["DSC05061.ARW"], "queued")
        self.assertFalse(pending.exists())

        (applied / "20261010-120001-receipt.tsv").write_text(
            header + repaired + left + "2026-10-01\tDSC05061.ARW\tapplied\tpick\n")
        self.poll()
        self.assertEqual(self.states()["DSC05036.ARW"], "queued")
        self.assertEqual(self.states()["DSC05061.ARW"], "landed")
        self.assertIn("DSC05036.ARW", pending.read_text())
        self.assertNotIn("DSC05061.ARW", pending.read_text())

    def test_reset_a_day(self):
        fr = self.ids()
        self.decide("rej-61", [{"id": fr["DSC05061.ARW"]["id"], "flag": "reject", "via": "sweep"}])
        self.decide("rej-62", [{"id": fr["DSC05062.ARW"]["id"], "flag": "reject", "via": "sweep"}])
        self.c.put(f"/m/api/day/{DAY}/progress", json={"pass": 2, "cursor": 3}, headers=H)
        self.c.post(f"/m/api/day/{DAY}/send", json={}, headers=H)                  # queued, not yet synced
        (self.inbox / "cull-decisions.tsv").write_text(                              # another day's row shares the file
            (self.inbox / "cull-decisions.tsv").read_text() + "2026-09-29\tDSC04001.ARW\treject\t\t\n")
        r = self.c.post(f"/m/api/day/{DAY}/reset", json={}, headers=H).get_json()
        self.assertEqual((r["cleared"], r["withdrawn"]), (2, 2))
        self.assertEqual((self.inbox / "cull-decisions.tsv").read_text().splitlines()[1:],
                         ["2026-09-29\tDSC04001.ARW\treject\t\t"])                # the other day stays
        body = self.c.get(f"/m/api/day/{DAY}").get_json()
        self.assertIsNone(body["progress"])
        self.assertTrue(all(f["decision"] is None for s in body["stacks"] for f in s["frames"]))

    def test_reset_refused_once_in_lightroom(self):
        fr = self.ids()
        self.decide("rej-61", [{"id": fr["DSC05061.ARW"]["id"], "flag": "reject", "via": "sweep"}])
        con = self.anno()
        con.execute("UPDATE cull_decisions SET state='landed'")
        con.commit(); con.close()
        r = self.c.post(f"/m/api/day/{DAY}/reset", json={}, headers=H)
        self.assertEqual(r.status_code, 409)
        self.assertIn("already in Lightroom", r.get_json()["error"])

    def test_send_refuses_without_the_inbox_mount(self):
        import mobile
        from flask import Flask
        app = Flask(__name__)
        tmp = Path(self.tmp.name)
        con = self.anno()
        con.executescript(mobile.SCHEMA)
        con.execute("INSERT INTO cull_days(day) VALUES (?)", (DAY,))  # a known day, without reading the library
        con.commit()
        con.close()
        app.register_blueprint(mobile.make_blueprint(
            db_ro=lambda: None, anno=self.anno, pc=None, cache_dir=tmp, static_dir=tmp, state_dir=tmp / "s2",
            inbox=tmp / "not-a-mount", check_mount=True))
        r = app.test_client().post(f"/m/api/day/{DAY}/send", json={}, headers=H)
        self.assertEqual(r.status_code, 503)
        self.assertIn("not mounted", r.get_json()["error"])


class ReceiptPolling(unittest.TestCase):
    def setUp(self):
        from review.tests.people_world import World
        self.w = World(days={})
        self.addCleanup(self.w.close)
        self.row, self.path = self.w.photo(DAY)
        self.other_row, self.other_path = self.w.photo(DAY)
        self.w.commit()
        self.c = self.w.client()
        self.inbox = self.w.dir / "inbox"
        self.applied = self.inbox / "applied"
        self.applied.mkdir(parents=True)
        self.pending = self.inbox / "cull-decisions.tsv"
        self.file = Path(self.path).name

    def poll(self):
        self.w.bp.ingest_lightroom_reports()

    def decision(self):
        return self.w.labels("cull_decisions")[0]

    def post(self, path, body):
        response = self.c.post(f"/m/api/{path}", json=body, headers=H)
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def send(self, stars, note):
        self.post("decide", {"day": DAY, "action_id": note, "changes": [
            {"id": self.row, "flag": "pick", "stars": stars, "via": "card", "note": note}]})
        self.assertEqual(self.post(f"day/{DAY}/send", {})["queued"], 1)
        return self.decision()["send_version"]

    def write_receipt(self, stamp, token=None):
        suffix = f"\t{token}" if token else ""
        return (self.applied / f"{stamp}-receipt.tsv").write_text(
            f"#cull-receipt v1\n2026-10-01\t{self.file}\tapplied\tpick{suffix}\n")

    def test_resending_same_flag_requires_the_new_version(self):
        old = self.send(1, "first note")
        current = self.send(5, "second note")
        self.assertNotEqual(old, current)
        self.write_receipt("20261010-120000", old)
        self.poll()
        self.poll()
        self.assertEqual(self.decision()["state"], "queued")
        self.assertIn("second note", self.pending.read_text())
        self.write_receipt("20261010-120001", current)
        self.poll()
        self.assertEqual(self.decision()["state"], "queued")
        self.poll()
        self.assertEqual(self.decision()["state"], "landed")

    @unittest.skipUnless(shutil.which("lua5.1"), "needs lua5.1")
    def test_versionless_receipt_recovers_on_next_plugin_sync(self):
        token = self.send(5, "new version")
        with contextlib.closing(self.w.anno()) as con, con:
            con.execute("UPDATE cull_decisions SET sent_at='2026-10-10T11:00:00'")
        self.pending.unlink()  # an older plugin archived the versioned batch without echoing its token
        self.write_receipt("20261010-120000")
        self.poll()
        self.poll()
        self.assertEqual(self.decision()["state"], "queued")
        self.assertIn(f"#version\t2026-10-01\t{self.file}\t{token}", self.pending.read_text())
        catalog = {f"{MAC_DIR}{self.file}": (0, 0, "")}
        photos = run_lightroom(self.w.dir, catalog, self.pending)
        self.assertEqual(photos[self.file][:3], ["1", "5", "new version"])
        self.assertFalse(self.pending.exists())
        self.poll()
        self.poll()
        self.assertEqual(self.decision()["state"], "landed")

    def test_changing_and_malformed_catalogs_and_transient_io(self):
        from unittest.mock import patch
        catalog = self.applied / "20261010-120000-catalog.tsv"
        bad_stamp = self.applied / "20269999-990000-receipt.tsv"
        bad_encoding = self.applied / "20261011-120000-receipt.tsv"
        first = f"#cull-catalog v1\n2026-10-01\t{self.file}\t1\t4\tyou\tyou\n"
        second = f"2026-10-01\t{Path(self.other_path).name}\t-1\t0\tyou\t\n"
        bad_stamp.write_text("#cull-receipt v1\n")
        bad_encoding.write_bytes(b"\xff")
        catalog.write_text(first)
        self.poll()
        catalog.write_text(first + second)
        with self.assertLogs("mobile", "WARNING") as messages:
            self.poll()
        self.assertIn(bad_stamp.name, "\n".join(messages.output))
        self.assertIn(bad_encoding.name, "\n".join(messages.output))
        self.assertEqual(self.w.labels("lr_state"), [])
        original = Path.read_bytes

        def read_bytes(path):
            if path == catalog:
                raise OSError("temporary SMB failure")
            return original(path)

        with patch.object(Path, "read_bytes", read_bytes), self.assertLogs("mobile", "WARNING"):
            self.poll()
        self.assertEqual(self.w.labels("lr_state"), [])
        self.poll()
        self.assertEqual({r["path"] for r in self.w.labels("lr_state")}, {self.path, self.other_path})
        self.assertEqual({r["name"]: r["rows"] for r in self.w.labels("cull_receipts")},
                         {catalog.name: 2, bad_stamp.name: -1, bad_encoding.name: -1})

        # A legacy writer can pause for several polls at a row boundary and resume later.
        catalog.write_text(first)
        self.poll()
        self.poll()
        self.assertEqual(next(r["rows"] for r in self.w.labels("cull_receipts") if r["name"] == catalog.name), 1)
        catalog.write_text(first + second)
        self.poll()
        self.poll()
        self.assertEqual(next(r["rows"] for r in self.w.labels("cull_receipts") if r["name"] == catalog.name), 2)

    def test_stalled_report_scan_does_not_block_decide_or_day(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        entered, release = Event(), Event()
        iterdir = Path.iterdir

        def stall(path):
            if path == self.applied:
                entered.set()
                release.wait(5)
            return iterdir(path)

        with patch.object(Path, "iterdir", stall), ThreadPoolExecutor(max_workers=2) as pool:
            scanning = pool.submit(self.poll)
            try:
                self.assertTrue(entered.wait(2))
                reading = pool.submit(lambda: self.w.app.test_client().get(f"/m/api/day/{DAY}"))
                self.assertEqual(reading.result(timeout=2).status_code, 200)
                writing = pool.submit(lambda: self.w.app.test_client().post("/m/api/decide", headers=H, json={
                    "day": DAY, "action_id": "offline-report-scan", "changes": [
                        {"id": self.row, "flag": "pick", "via": "card"}]}))
                self.assertEqual(writing.result(timeout=2).status_code, 200)
            finally:
                release.set()
            scanning.result(timeout=2)


@unittest.skipUnless(shutil.which("lua5.1"), "needs lua5.1")
class PeopleRoundTrip(unittest.TestCase):
    """Danny names people in Culling Bay; the server writes people.tsv; the plugin turns it into People > name
    keywords in the catalog, and takes only its own off again."""

    def setUp(self):
        from review.tests.people_world import World
        self.w = World()
        self.addCleanup(self.w.close)
        self.inbox = self.w.dir / "inbox"
        self.inbox.mkdir()
        self.w.write_groups({min(self.w.ids(p)): self.w.ids(p) for p in ("alex", "sam", "robin")})
        self.c = self.w.client(people_feed_s=0.05)
        self.feed = self.w.bp.people_feed
        self.addCleanup(self.feed.close)
        self.assertTrue(self.feed.wait(5))              # the start-up write
        # what Lightroom holds: every photo of the made-up library, under its Mac path
        self.files = {}                                 # person -> [file names]
        self.mac = {}                                   # file name -> path in Lightroom
        for f in self.w.faces:
            name = Path(f["path"]).name
            self.mac[name] = f"/Volumes/Passport/Pictures/2026/{Path(f['path']).parent.name}/{name}"
            self.files.setdefault(f["person"], []).append(name)
        self.catalog = {n: [0, 0, "", "", ""] for n in self.mac}      # pickStatus, rating, caption, keywords, peopleSet

    def name_group(self, name, person):
        r = self.c.post("/m/api/people", json={"name": name, "group": min(self.w.ids(person))}, headers=H)
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertTrue(self.feed.wait(5))
        return r.get_json()["id"]

    def sync(self):
        """Pick people.tsv in the plugin's dialog on every photo, carrying the catalog's state between runs."""
        out = run_lightroom(self.w.dir, {self.mac[n]: tuple(v) for n, v in self.catalog.items()},
                            self.inbox / "people.tsv")
        self.catalog = {n: list(v) for n, v in out.items()}
        return self.catalog

    def keywords(self, name):
        return set(filter(None, self.catalog[name][3].split("|")))

    def test_names_arrive_and_go_and_your_own_keywords_stay(self):
        alex_files, sam_files, robin_files = self.files["alex"], self.files["sam"], self.files["robin"]
        self.catalog[alex_files[0]][3] = "People > Pat"          # keywords you added by hand
        self.catalog[robin_files[0]][3] = "Family|People > Pat"
        alex = self.name_group("Alex", "alex")
        sam = self.name_group("Sam", "sam")
        header = (self.inbox / "people.tsv").read_text().splitlines()[0]
        self.assertEqual(header, "#people v1")

        self.sync()
        for n in alex_files:
            self.assertIn("People > Alex", self.keywords(n), n)
            self.assertEqual(self.catalog[n][4], "Alex")
        for n in sam_files:
            self.assertIn("People > Sam", self.keywords(n), n)
        self.assertEqual(self.keywords(alex_files[0]), {"People > Alex", "People > Pat"})
        self.assertEqual(self.keywords(robin_files[0]), {"Family", "People > Pat"})     # no row, not touched
        self.assertEqual(self.keywords(robin_files[1]), set())
        self.assertTrue((self.inbox / "people.tsv").exists())                              # left for the next sync

        # Danny takes Alex off everything, and renames Sam
        self.assertEqual(self.c.post(f"/m/api/people/{alex}/delete", json={}, headers=H).status_code, 200)
        r = self.c.post(f"/m/api/people/{sam}", json={"name": "Samantha"}, headers=H)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(self.feed.wait(5))
        rows = [line.split("\t") for line in (self.inbox / "people.tsv").read_text().splitlines()[1:]]
        self.assertTrue(all(len(r) == 3 for r in rows))
        self.assertEqual({r[2] for r in rows if r[1] in alex_files}, {""})                # Alex's photos keep an empty row

        self.sync()
        for n in alex_files:
            self.assertNotIn("People > Alex", self.keywords(n), n)
            self.assertEqual(self.catalog[n][4], "", n)
        self.assertEqual(self.keywords(alex_files[0]), {"People > Pat"})                  # yours is still there
        for n in sam_files:
            self.assertEqual(self.keywords(n), {"People > Samantha"}, n)
            self.assertEqual(self.catalog[n][4], "Samantha")
        self.assertEqual(self.keywords(robin_files[0]), {"Family", "People > Pat"})

    def test_a_second_sync_with_nothing_new_changes_nothing(self):
        self.name_group("Alex", "alex")
        first = {n: list(v) for n, v in self.sync().items()}
        self.assertEqual(self.sync(), first)


if __name__ == "__main__":
    unittest.main()
