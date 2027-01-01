"""DAN-568: a Gallery tile stands for a whole stack. It says how many frames that is and what they were merged
into, shows the right one of them, and the viewer can list them. Made-up library (temp trial.db, annotations.db).
    ./venv/bin/python -m unittest discover -s review/tests -t . -k gallery_stacks
"""
import contextlib
import unittest

from review.tests.people_world import LIB, World

DAY = "2026/2026-10-01"
T0 = 1_700_000_000
URL = "/m/api/gallery/day/" + DAY


class GalleryStacks(unittest.TestCase):
    def setUp(self):
        self.w = World(days={})
        self.addCleanup(self.w.close)
        self.single = self.add("IMG_0001.ARW", T0)
        # the middle frame is the sharpest, so it leads
        self.burst = [self.add(f"IMG_000{2 + k}.ARW", T0 + 600 + k, drive="continuous", seq=k + 1, sharp=s)
                      for k, s in enumerate((50, 90, 60))]
        self.sources = [self.add(f"IMG_001{k}.ARW", T0 + 1200 + k, drive="bracket", seq=k + 1, caption="a lighthouse")
                        for k in range(3)]
        self.hdr = self.add("IMG_0010-HDR.dng", T0 + 1320, caption="a tower")
        self.w.commit()
        self.c = self.w.client()
        self.c.get("/m/api/days")           # makes the annotations tables

    def add(self, name, ts, drive=None, seq=None, sharp=80, caption="a photo"):
        return self.w.con.execute(
            "INSERT INTO images(path, filename, status, capture_ts, camera, drive, seq, sharpness, caption, processed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (f"{LIB}/{DAY}/{name}", name, "ok", ts, "cam", drive, seq, sharp, caption, "2026-01-01T00:00:00+00:00")).lastrowid

    def pick(self, rowid):
        path = self.w.con.execute("SELECT path FROM images WHERE rowid=?", (rowid,)).fetchone()[0]
        with contextlib.closing(self.w.anno()) as con, con:
            con.execute("INSERT OR REPLACE INTO lr_state(path, day, pick, rating, flag_by, stars_by, seen_at) "
                        "VALUES (?,?,1,0,'you','','2026-10-02T10:00:00')", (path, DAY))

    def photos(self, url=URL):
        r = self.c.get(url)
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()["photos"]

    def test_each_tile_says_what_it_stands_for(self):
        self.assertEqual([(p["id"], p["stack"]) for p in self.photos()],
                         [(self.single, None), (self.burst[1], {"count": 3, "merged": None}),
                          (self.hdr, {"count": 4, "merged": "hdr"})])

    def test_every_frame_listed_stands_for_itself(self):
        photos = self.photos(URL + "?bursts=0")
        self.assertEqual(len(photos), 8)
        self.assertTrue(all(p["stack"] is None for p in photos))

    def test_the_frames_of_a_stack(self):
        for rowid in self.burst:            # any frame finds its stack
            self.assertEqual([p["id"] for p in self.photos(f"{URL}?stack={rowid}")], self.burst)
        self.assertEqual([p["id"] for p in self.photos(f"{URL}?stack={self.sources[1]}&best=1")],
                         [self.hdr, *self.sources])
        self.assertEqual([p["id"] for p in self.photos(f"{URL}?stack={self.single}")], [self.single])
        self.assertEqual(self.c.get(f"{URL}?stack=999").status_code, 404)

    def test_best_keeps_a_burst_whose_pick_is_not_the_sharpest(self):
        self.pick(self.burst[2])
        best = self.photos(URL + "?best=1")
        self.assertEqual([(p["id"], p["stack"]["count"]) for p in best], [(self.burst[2], 3)])
        self.pick(self.burst[1])            # the sharpest leads again once it is one of the best
        self.assertEqual([p["id"] for p in self.photos(URL + "?best=1")], [self.burst[1]])

    def test_a_search_that_matches_a_source_shows_the_merge(self):
        url = "/m/api/gallery/search?q=lighthouse"
        self.assertEqual([(p["id"], p["stack"]["merged"]) for p in self.photos(url)], [(self.hdr, "hdr")])
        self.assertEqual({p["id"] for p in self.photos(url + "&bursts=0")}, set(self.sources))
        self.pick(self.sources[0])          # only the source is one of the best, so Best shows it
        self.assertEqual([p["id"] for p in self.photos(url + "&best=1")], [self.sources[0]])


if __name__ == "__main__":
    unittest.main()


class RawCopies(GalleryStacks):
    """A RAW that is on disk twice is one photo everywhere, and it is the copy Lightroom has."""
    def setUp(self):
        super().setUp()
        self.kept, self.copy = (self.add(n, T0 + 300, caption="a purple cap") for n in ("DSC_0188-2.NEF", "DSC_0188.NEF"))
        self.w.con.execute("UPDATE images SET size=5533712, phash='ae49b695c94a63b4' WHERE rowid IN (?,?)", (self.kept, self.copy))
        self.w.commit()
        self.pick(self.kept)                # Lightroom has the "-2"
        self.c = self.w.client()            # a server started with the copies there

    def test_each_tile_says_what_it_stands_for(self):
        photos = self.photos()
        self.assertEqual([p["id"] for p in photos], [self.single, self.kept, self.burst[1], self.hdr])
        self.assertIsNone(photos[1]["stack"])

    def test_every_frame_listed_stands_for_itself(self):
        ids = [p["id"] for p in self.photos(URL + "?bursts=0")]
        self.assertEqual(len(ids), 9)
        self.assertNotIn(self.copy, ids)

    def test_a_search_finds_it_once(self):
        for more in ("", "&bursts=0", "&best=1"):
            self.assertEqual([p["id"] for p in self.photos("/m/api/gallery/search?q=purple" + more)], [self.kept], more)

    def test_the_hidden_copy_still_finds_the_photo(self):
        self.assertEqual([p["id"] for p in self.photos(f"{URL}?stack={self.copy}")], [self.kept])

    def test_best_keeps_a_burst_whose_pick_is_not_the_sharpest(self):
        self.pick(self.burst[2])
        self.assertEqual([p["id"] for p in self.photos(URL + "?best=1")], [self.kept, self.burst[2]])

    def test_the_cull_tab_counts_it_once(self):
        frames = [f for s in self.c.get("/m/api/day/" + DAY).get_json()["stacks"] for f in s["frames"]]
        self.assertIn(self.kept, [f["id"] for f in frames])
        self.assertNotIn(self.copy, [i for f in frames for i in (f["id"], *f["partner_ids"])])
        day = self.c.get("/m/api/days").get_json()["days"][0]
        self.assertEqual(day["frames"], 9)
