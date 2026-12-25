"""Merged cards and their source tray. Only the day shape is simulated. Decision and undo
requests go to the harness server with real frame IDs and throwaway annotations."""
import unittest

from webharness import BrowserCase, DAY


class MergeCase(BrowserCase):
    def open_merge(self, kind="hdr", inspection=False):
        name, count = ("HDR", 3) if kind == "hdr" else ("Pano", 16)
        self.actions = []
        self.page.on("request", lambda r: r.url.endswith("/api/decide") and self.actions.append(r.post_data_json))

        def day(route):
            body = route.fetch().json()
            frames = [f for s in body["stacks"] for f in s["frames"]]
            merged = frames[:count + 1]
            self.ids = [f["id"] for f in merged]
            for i, f in enumerate(merged):
                f["is_merged"] = i == 0
            merged[0]["file"] = f"DSC05040-{name}.dng"
            meta = dict(id=self.ids[0], file=merged[0]["file"], kind=kind, staged=True,
                        status="ok", source_count=count)
            if inspection:
                meta["pano"] = dict(width=10000, height=3600, revision="r1", job="idle", full=False,
                                    weak=[self.ids[11]], included=self.ids[1:], retry=True, used=count,
                                    crop=[.05, .1, .9, .8], seams=[[[.2, .05], [.24, .95]]])
            body["stacks"] = [dict(id=0, kind="bracket" if kind == "hdr" else "pano",
                                   lead=self.ids[0], merged=meta, frames=merged)]
            body["stacks"].extend(dict(id=i, kind="single", lead=f["id"], merged=None, frames=[f])
                                  for i, f in enumerate(frames[count + 1:], 1))
            route.fulfill(json=body)

        self.page.route("**/m/api/day/" + DAY, day)
        self.open("/m/#/day/" + DAY)
        self.page.wait_for_selector(".pano-actions" if inspection else ".detail-rail .merge-pill, .card .merge-pill")

    def check_action(self, flags, number=1):
        self.drain()
        self.assertEqual(len(self.actions), number)
        changes = self.actions[-1]["changes"]
        self.assertEqual([c["id"] for c in changes], self.ids)
        self.assertEqual([c["flag"] for c in changes], flags)
        self.assertEqual([f for stack in self.flags() for f in stack][:len(flags)], flags)
        return changes

    def selection(self):
        return self.page.eval_on_selector_all(".pk-th:has(b)", "els => els.map(b => +b.dataset.i)")


class MergedDesktop(MergeCase):
    def test_unsupported_focus_crop_uses_the_dng_preview(self):
        self.open_merge()
        self.expect_errors("415")
        self.page.route(f"**/m/api/crop/{self.ids[0]}?*", lambda route: route.fulfill(status=415))
        self.key("z")
        self.page.wait_for_selector(".fz-load", state="hidden")
        self.assertIn("full resolution unavailable", self.text(".top small"))
        self.assertTrue(self.page.is_visible(".fz img"))
        self.key("p")
        self.check_action(["pick"] + ["none"] * 3)

    def test_keep_and_undo(self):
        self.open_merge()
        self.assertEqual(self.text(".detail-rail .merge-pill"), "HDR · 3 RAWs ▸")
        self.assertEqual(self.text(".film-thumb.cur span"), "HDR · 3")
        self.assertEqual(self.text(".pb-sources"), "Sources (3)")
        self.assertFalse(self.page.query_selector("[data-act=keep-all], [data-act=choose]"))
        self.assertNotIn("sharpest", self.text(".detail-rail"))
        self.page.click(".pb-keep")
        self.assertEqual(self.cursor(), 1)
        self.assertEqual(self.toast(), "Kept HDR · 3 source RAWs saved")
        changes = self.check_action(["pick"] + ["none"] * 3)
        self.assertEqual([c["note"] for c in changes], [""] + ["Merged into DSC05040-HDR.dng"] * 3)
        self.page.click(".film-thumb.st-keep")
        self.assertEqual(self.text(".stline.keep span"), "Kept HDR · 3 source RAWs saved")
        self.page.click(".pb-undo")
        self.drain()
        self.assertEqual(self.cursor(), 0)
        self.assertFalse(self.page.query_selector(".stline"))
        self.assertTrue(all(f is None for stack in self.flags() for f in stack))

    def test_panorama_inspection_and_retry(self):
        page = self.page
        requests = []
        page.on("request", lambda r: "/api/crop/" in r.url and requests.append(r.url))
        self.open_merge("pano", inspection=True)
        self.assertIn("Saves 16 source RAWs, unflagged", self.text(".pano-note"))
        page.click("[data-act=pano-crop]")
        self.assertEqual(self.text("[data-act=pano-crop]"), "Show crop")
        page.click("[data-act=weak-source]")
        self.assertEqual(page.get_attribute(".pk-th.cur", "data-i"), "11")
        self.assertIn("RAW 11 of 16", self.text(".pk-id"))
        self.key("Escape")
        page.click("[data-act=pano-inspect]")
        page.wait_for_selector(".pano-plane img:nth-child(2)")
        before = set(requests)
        page.click("[data-tool=next]")
        self.assertTrue(page.is_visible(".pano-plane svg.visible"), "Next seam should auto-enable seam guides")
        self.assertIn("Seam 1 / 1", self.text("[data-tool=next]"))
        page.wait_for_timeout(300)
        self.assertTrue(set(requests) - before)
        page.mouse.move(1100, 250)
        page.mouse.down()
        page.mouse.move(30, 250, steps=6)
        page.mouse.up()
        box = page.locator(".pano-plane").bounding_box()
        self.assertLessEqual(box["x"], 0)
        self.assertGreaterEqual(box["x"] + box["width"], 1280)
        self.key("Escape")
        render = []
        def queued(route):
            render.append(route.request.post_data_json)
            route.fulfill(status=202, json={"state":"queued"})
        page.route("**/m/api/pano/*", queued)
        page.click("[data-act=pano-render]")
        page.locator(".pano-retry section input").last.uncheck()
        page.check(".pano-retry [name=full]")
        page.click(".pano-retry .submit")
        page.wait_for_selector("[data-act=pano-render]:disabled")
        self.assertEqual(render, [dict(revision="r1", included=self.ids[1:-1], full=True)])
        self.assertEqual(self.actions, [])

    def test_pano_keep_both_survives_rerating(self):
        self.open_merge("pano")
        self.page.click(".pb-sources")
        self.page.click("[data-act=both]")
        self.key("ArrowRight")
        self.key("3")
        self.key("Enter")
        self.check_action(["pick"] * 17)
        self.key("ArrowLeft")
        self.key("5")
        changes = self.check_action(["pick"] * 17, 2)
        self.assertEqual((changes[0]["stars"], changes[1]["stars"]), (5, 3))

    def test_panorama_keys_and_stars(self):
        self.open_merge("pano")
        self.assertEqual(self.text(".film-thumb.cur span"), "Pano · 16")
        for i, key in enumerate(("p", "k", "ArrowUp", "4", "5", "x", "ArrowDown"), 1):
            with self.subTest(key=key):
                self.key(key)
                self.assertEqual(self.cursor(), 1)
                reject = key in ("x", "ArrowDown")
                stars = int(key) if key.isdigit() else None
                rating = " " + "★" * stars if stars else ""
                self.assertEqual(self.toast(), "Rejected Pano + 16 RAWs" if reject else
                                 f"Kept Pano{rating} · 16 source RAWs saved")
                changes = self.check_action(["reject"] * 17 if reject else ["pick"] + ["none"] * 16, i)
                self.assertEqual(changes[0].get("stars"), stars)
                self.key("ArrowLeft")
                if reject:
                    self.assertTrue(self.page.is_visible(".film-thumb.cur.st-reject"))
                    self.assertTrue(self.page.is_visible(".card.st-reject"))
                    self.assertEqual(self.text(".stline span"), "Rejected · merged + 16 source RAWs")
                    self.assertTrue(all(not c["note"] for c in changes))
                else:
                    self.assertTrue(self.page.is_visible(".card.st-keep"))
                    self.assertEqual(self.text(".stline span"), "Kept Pano · 16 source RAWs saved")
                    self.assertEqual(self.text(".stline em"), rating.strip())
                self.key("Backspace")
                self.drain()

    def test_source_override_and_reopen(self):
        self.open_merge()
        self.page.click(".detail-rail .merge-pill")
        self.assertEqual(self.text(".pk-merged.cur .pk-tag"), "HDR")
        self.assertTrue(self.page.is_visible(".pk-merged + .pk-div + .pk-th"))
        self.assertEqual(self.selection(), [0])
        self.assertEqual(self.text("[data-act=pk-keep]"), "Keep merged · save 3 sources")
        self.key("Space")
        self.assertEqual(self.text("[data-act=pk-keep]"), "Reject all 4")
        self.key("ArrowRight")
        self.page.click(".pk-tick")
        self.assertEqual(self.text("[data-act=pk-keep]"), "Keep 1 RAW · reject merged")
        self.key("3")
        self.key("Enter")
        changes = self.check_action(["reject", "pick", "reject", "reject"])
        self.assertEqual(changes[0]["note"], "Merged rejected · kept source RAW(s)")
        self.assertEqual(changes[1]["stars"], 3)
        self.key("ArrowLeft")
        self.assertEqual(self.text(".stline span"), "Custom · kept 1 of 4 frames")
        self.assertEqual(self.page.get_attribute(".card img", "alt"), "DSC05040-HDR.dng")
        self.key("b")
        self.assertEqual(self.selection(), [1])
        self.page.click(".pk-tick")
        self.assertEqual(self.text("[data-act=pk-keep]"), "Keep merged + 1 RAW")
        self.key("Enter")
        self.check_action(["pick", "pick", "none", "none"], 2)
        self.key("Backspace")
        self.assertEqual(self.text(".stline span"), "Custom · kept 1 of 4 frames")

    def test_presets_and_empty_save(self):
        self.open_merge("pano")
        self.page.click(".pb-sources")
        self.assertEqual(self.text("[data-act=raws-only]"), "Keep all 16 RAWs (manual LR)")
        self.page.click("[data-act=raws-only]")
        self.assertEqual(self.selection(), list(range(1, 17)))
        self.assertEqual(self.text("[data-act=pk-keep]"), "Keep 16 RAWs · reject merged")
        self.page.click("[data-act=merged-only]")
        self.assertEqual(self.selection(), [0])
        self.assertEqual(self.actions, [])
        self.page.click("[data-act=pk-keep]")
        changes = self.check_action(["pick"] + ["none"] * 16)
        self.assertEqual({c["note"] for c in changes[1:]}, {"Merged into DSC05040-Pano.dng"})
        self.key("Backspace")
        self.key("Enter")
        self.key("Space")
        self.key("Enter")
        self.check_action(["reject"] * 17, 2)
        self.key("ArrowLeft")
        self.key("b")
        self.assertEqual(self.selection(), [])


class MergedPhone(MergeCase):
    device = "iPhone 15"

    def test_phone_card_and_tray(self):
        self.open_merge()
        self.assertEqual(self.text(".card .merge-pill"), "HDR · 3 RAWs ▸")
        self.assertEqual(self.page.get_attribute(".shoot-app-link", "href"),
                         "co.dannywhite.cullingbay://shoot/" + DAY)
        self.assertGreater(self.page.locator(".card .photo").bounding_box()["width"], 200)
        self.page.tap(".merge-pill")
        self.assertEqual(self.selection(), [0])
        self.page.tap("[data-act=raws-only]")
        self.assertEqual(self.selection(), [1, 2, 3])
        self.page.tap("[data-act=pk-keep]")
        self.check_action(["reject", "pick", "pick", "pick"])
        self.page.tap(".pb-undo")
        self.page.tap('.stars [data-n="4"]')
        changes = self.check_action(["pick", "none", "none", "none"], 2)
        self.assertEqual(changes[0]["stars"], 4)
        self.page.tap(".pb-undo")
        self.page.tap(".pb-rej")
        self.check_action(["reject"] * 4, 3)


if __name__ == "__main__":
    unittest.main()
