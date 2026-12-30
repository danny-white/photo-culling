"""What the web app shares with the iPhone app beyond culling: the details drawer (camera details, Find
in Lightroom, the people in a photo), the save sheet's options, import status, and People.
People runs on the real server code and the library's unnamed groups, with invented names in the
throwaway annotations.db."""
import json
import re
import unittest
from urllib.parse import parse_qs, urlsplit

from webharness import DAY, BrowserCase


def answer(code=200, **body):
    return lambda route: route.fulfill(status=code, body=json.dumps(body), headers={"Content-Type": "application/json"})


INFO = dict(file="DSC05036.ARW", format="ARW", bytes=43_100_000, width=8000, height=5320, megapixels=42.6,
            camera="Test Camera", lens="24-70mm", iso=12800, shutter_s=0.004, aperture=2.8, focal_mm=70, focal_35mm=70,
            ev=-1, program="Aperture-priority AE", metering=None, flash=None, white_balance=None, focus_mode=None,
            taken="2026:10:01 09:16:04", offset="-07:00", gps=[10.5, -20.25], place="Testville")
FOUND = dict(match="exact", status="in_picked", next_steps=["check_sync"], hint=None, candidates=[], cloud="unconfirmed",
             photo={}, query={"text": "DSC05036.ARW", "file": "DSC05036.ARW", "date": "2026-10-01", "time": "09:16:04"},
             freshness={"state": "fresh", "age_s": 120, "generated_at": None},
             lightroom={"catalog": "in", "pick": 1, "rating": 4, "in_smart": True, "in_picked": True, "virtual_copies": [{}]})
IDLE = dict(state="idle", folder=None, step=None, done=None, total=None, last=None)


class Details(BrowserCase):
    def setUp(self):
        super().setUp()
        self.context.route("**/m/api/info/*", answer(**INFO))
        self.context.route("**/m/api/find-in-lightroom*", answer(**FOUND))
        self.context.route("**/m/api/photo/*/faces", answer(faces=[]))

    def test_cull(self):
        page = self.page
        self.open_day()
        self.key("i")
        page.wait_for_selector(".cb-drawer .cb-sum")
        text = self.text(".cb-drawer")
        for part in ("1/250 s · f/2.8 · ISO 12,800 · 70 mm", "9:16:04", "UTC−7", "−1 EV", "10.50000, −20.25000", "Testville",
                     "In your Picked album", "1 virtual copy", "2 min ago"):
            self.assertIn(part, text)
        self.assertNotIn("★", text, "ratings stay in Lightroom")
        self.assertNotIn("Metering", text, "what the file lacks isn't listed")
        self.assertFalse(page.is_visible("[data-people]"), "no faces, no People section")
        before = self.cursor()
        for k in ("ArrowRight", "p", "x"):   # the cards behind the drawer hear nothing
            self.key(k)
        self.assertEqual(self.cursor(), before)
        self.assertEqual(self.queued(), [])
        self.key("Escape")
        page.wait_for_selector(".cb-drawer", state="detached")
        self.assertEqual(self.screen(), "cull")
        page.click(".detail-rail [data-act=details]")
        page.wait_for_selector(".cb-drawer")

    def test_copy_works_without_the_clipboard_api(self):
        page = self.page
        page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value: undefined});"
                             "document.addEventListener('copy', () => { window.copied = document.activeElement.value; });")
        self.open_day()
        self.key("i")
        page.click(".cb-drawer [data-cb=copy]")
        self.assertEqual(page.evaluate("window.copied"), "DSC05036.ARW")
        self.assertIn("Copied", self.text(".cb-drawer [data-cb=copy]"))

    def test_failures_still_give_the_name_to_search_for(self):
        self.expect_errors()
        self.context.route("**/m/api/info/*", answer(503, error="photo storage unavailable"))
        self.context.route("**/m/api/find-in-lightroom*", answer(500, error="broken"))
        self.open_day()
        self.key("i")
        self.page.wait_for_selector(".cb-drawer .cb-find")
        self.page.wait_for_selector("[data-part=info] .cb-warn")
        self.assertIn("photo storage unavailable", self.text(".cb-drawer"))
        self.assertRegex(self.text(".cb-find code"), r"\.(ARW|dng)$")

    def test_gallery_steps_with_the_drawer_open(self):
        page = self.page
        self.open("/m/gallery.html#/day/" + DAY)
        page.click(".tile")
        page.click("#v-info")
        page.wait_for_selector(".cb-drawer .cb-sum")
        first = self.text(".cb-drawer h2")
        self.key("ArrowRight")
        page.wait_for_function("t => document.querySelector('.cb-drawer h2').textContent !== t", arg=first)
        self.assertTrue(self.text("#v-count").startswith("2 /"))
        self.key("Escape")
        page.wait_for_selector(".cb-drawer", state="detached")
        self.assertTrue(page.is_visible("#viewer"), "Esc closes the drawer, not the photo behind it")

    def test_practice(self):
        self.open("/m/practice.html#web-lantern")
        self.page.click("[data-action=details]")
        self.page.wait_for_selector(".cb-drawer .cb-sum")
        self.assertEqual(self.text(".cb-drawer h2"), "DSC05036.ARW")


class SaveOptions(BrowserCase):
    def setUp(self):
        super().setUp()
        self.asked, self.prepared, self.removed = [], [], True

        def export(route):
            url = urlsplit(route.request.url)
            if url.path.endswith("/prepare"):
                self.prepared.append(route.request.post_data_json)
                return answer(202, queued=1)(route)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            self.asked.append(q)
            headers = {"Content-Type": "image/jpeg", "Content-Disposition": 'attachment; filename="photo.jpg"'}
            if q.get("gps") == "0" and self.removed:
                headers["X-Culling-Bay-Location"] = "removed"
            route.fulfill(status=200, body=b"jpeg", headers=headers)
        self.context.route("**/m/api/export/**", export)
        self.open("/m/gallery.html#/day/" + DAY)
        self.page.wait_for_selector(".tile")

    def test_auto_look_and_location(self):
        page = self.page
        page.click(".tile")
        page.click("#v-save")
        self.assertTrue(page.is_checked("#opt-auto"), "on, as in the iPhone app")
        self.assertFalse(page.is_checked("#opt-gps"))
        self.assertIn("Download RAW", self.text("#sheet-list"))
        with page.expect_download() as d:
            page.click("[data-jpeg]")
        self.assertEqual(d.value.suggested_filename, "photo.jpg")
        self.assertEqual(self.asked.pop(), {"s": "full", "dl": "1", "look": "auto"})
        self.assertEqual((self.prepared[0]["s"], self.prepared[0]["look"], len(self.prepared[0]["ids"])), ("full", "auto", 1))
        page.uncheck("#opt-auto")
        page.check("#opt-gps")
        self.assertNotIn("Download RAW", self.text("#sheet-list"), "a RAW can't be sent without its location")
        with page.expect_download():
            page.click("[data-jpeg]")
        self.assertEqual(self.asked.pop(), {"s": "full", "dl": "1", "gps": "0"})
        page.click("#sheet-close")
        page.click("#v-save")
        self.assertFalse(page.is_checked("#opt-auto"), "remembered")
        self.assertFalse(page.is_checked("#opt-gps"), "asked for each time")
        self.assertEqual(len(self.prepared), 1, "nothing to prepare without Auto look")

    def test_a_file_that_kept_its_location_is_not_saved(self):
        page, self.removed = self.page, False
        got = []
        page.on("download", lambda d: got.append(d))
        page.click(".tile")
        page.click("#v-save")
        page.check("#opt-gps")
        page.click("[data-jpeg]")
        page.wait_for_selector(".dl-state.failed")
        self.assertIn("location wasn’t removed", self.text(".dl-state"))
        self.assertEqual(got, [])

    def test_download_all_says_what_failed(self):
        self.expect_errors()
        page = self.page
        page.click("#f-select")
        for i in range(3):
            page.click(".tile >> nth=%d" % i)
        bad = page.evaluate("document.querySelectorAll('.tile img')[1].src").split("/")[-1].split("?")[0]
        self.context.route("**/m/api/export/%s?*" % bad, answer(415, error="cannot decode this file"))
        page.click("#sel-save")
        page.click("#save-all-go")
        page.wait_for_function("document.querySelector('#save-all-n').textContent.startsWith('2 of 3')")
        self.assertIn("cannot decode this file", self.text(".dl-state.failed"))
        self.assertFalse(page.is_disabled("#opt-auto"))


class ImportStatus(BrowserCase):
    def status(self, **changes):
        self.context.route("**/m/api/ingest-status", answer(**dict(IDLE, **changes)))

    def test_running_and_last(self):
        self.status(state="running", folder="2026-10-04", step="faces", done=3, total=40,
                    last={"folder": "2026-10-01", "finished_at": "2026-10-02T12:00:00+00:00", "photo_count": 5})
        for path in ("/m/", "/m/gallery.html", "/m/practice.html"):
            with self.subTest(path=path):
                self.open(path)
                self.page.wait_for_selector(".cb-import", state="visible")
                self.assertEqual(self.text(".cb-import"), "Importing 4 Oct · faces · 3/40")
        self.open("/m/")
        self.page.wait_for_selector(".last-import:not(:empty)")
        self.assertIn("Last import: 1 Oct shoot, finished 2 Oct", self.text(".last-import"))

    def test_stalled_warns_and_idle_is_quiet(self):
        self.status(state="stalled", folder="2026-10-04", step="faces")
        self.open("/m/")
        self.page.wait_for_selector(".cb-import.warn", state="visible")
        self.assertIn("said nothing for 20 minutes", self.text(".cb-import"))
        self.status()
        with self.page.expect_response("**/m/api/ingest-status"):
            self.page.reload()
        self.page.wait_for_selector(".day")
        self.assertFalse(self.page.is_visible(".cb-import"))


class People(BrowserCase):
    def setUp(self):
        super().setUp()
        self.context.route("**/m/api/face/*", lambda r: r.fulfill(status=200, body=b"", headers={"Content-Type": "image/jpeg"}))
        for p in self.api("/people")["people"]:
            self.api("/people/%d/delete" % p["id"], {})
        # Small groups, so a test can go through every photo.
        self.groups = [g for g in self.api("/people")["groups"] if 5 <= g["photos"] <= 15][:3]
        if len(self.groups) < 3:
            self.skipTest("the photo index has no small groups of faces")

    def api(self, path, body=None):
        if body is None:
            return self.server.get("/m/api" + path)
        status, out = self.server.write("POST", "/m/api" + path, body)
        self.assertLess(status, 300, out)
        return out

    def person(self, name, group):
        return self.api("/people", {"name": name, "group": self.groups[group]["key"]})

    def faces(self, person):
        """The ids of the faces filed under a person now. Naming one face can bring others with it, so
        the tests follow the faces they moved rather than count them."""
        return {f["id"] for f in self.api("/people/%d/faces?limit=500" % person["id"])["faces"]}

    def people(self):
        return {p["name"]: p for p in self.api("/people")["people"]}

    def said(self, part):
        self.page.wait_for_function("t => (document.querySelector('.cb-toast') || {}).textContent?.includes(t)", arg=part)

    def test_name_a_group_then_rename_it(self):
        page, key = self.page, self.groups[0]["key"]
        self.open("/m/")
        page.click(".people-link")
        page.click('.p-card[href="#/group/%d"]' % key)
        page.wait_for_selector(".tile")
        page.click("[data-p=group-name]")
        page.fill(".cb-pick input", "Testy <b>McTest</b>")
        page.wait_for_selector("[data-new]")
        self.key("Enter")
        page.wait_for_function("location.hash.startsWith('#/person/')")
        page.wait_for_selector("[data-p=rename]")
        self.assertIn("Testy <b>McTest</b>", self.text("#title"), "a name is text, never markup")
        page.click("[data-p=rename]")
        page.fill(".cb-ask input", "Testy")
        self.key("Enter")
        page.wait_for_function("document.querySelector('#title').textContent.startsWith('Testy') && !document.querySelector('#title').textContent.includes('Mc')")
        self.assertEqual(list(self.people()), ["Testy"])
        page.click("#back")
        page.wait_for_selector(".p-card b:text-is('Testy')")
        page.fill(".p-filter", "nobody")
        self.assertIn("No one is called that", self.text("#p-home"))

    def test_a_taken_name_offers_to_merge(self):
        self.expect_errors(r"409")
        page, a = self.page, self.person("Alpha Test", 0)
        b = self.person("Beta Test", 1)
        both = self.faces(a) | self.faces(b)
        self.open("/m/gallery.html#/person/%d" % a["id"])
        page.click("[data-p=rename]")
        page.fill(".cb-ask input", "beta test")
        self.key("Enter")
        page.wait_for_selector(".cb-ask h2:has-text('already someone')")
        page.click(".cb-ask [data-cb=no]")
        self.assertEqual(len(self.people()), 2, "nothing happens without the second yes")
        page.click("[data-p=merge]")
        page.click('.cb-list [data-id="%d"]' % b["id"])
        page.click(".cb-ask [data-cb=yes]")
        page.wait_for_function("id => location.hash === '#/person/' + id", arg=b["id"])
        self.said("Merged Alpha Test into Beta Test")
        self.assertEqual(list(self.people()), ["Beta Test"])
        self.assertLessEqual(both, self.faces(b))

    def test_remove_a_name_and_hide_a_group(self):
        page, a = self.page, self.person("Alpha Test", 0)
        self.open("/m/gallery.html#/person/%d" % a["id"])
        page.click("[data-p=unname]")
        page.click(".cb-ask [data-cb=yes]")
        page.wait_for_function("location.hash === '#/people'")
        self.assertEqual(self.people(), {})
        # Not a real hide: that would outlast this test.
        self.context.route("**/m/api/people/group/*/hide", answer(ok=True))
        self.open("/m/gallery.html#/group/%d" % self.groups[1]["key"])
        page.click("[data-p=group-hide]")
        with page.expect_request("**/hide"):
            page.click(".cb-ask [data-cb=yes]")
        page.wait_for_function("location.hash === '#/people'")

    def test_manage_faces_select_move_and_undo(self):
        page, a = self.page, self.person("Alpha Test", 0)
        self.open("/m/gallery.html#/faces/%d" % a["id"])
        page.wait_for_selector(".p-face")
        self.assertFalse(page.is_visible(".p-bar"))
        page.click(".p-face >> nth=0")
        self.assertTrue(page.is_visible("[data-p=cover]"))
        moved = {int(page.get_attribute(".p-face >> nth=%d" % i, "data-id")) for i in range(3)}
        page.click(".p-face >> nth=2", modifiers=["Shift"])
        self.assertEqual(self.text("#p-n"), "3 selected")
        self.assertFalse(page.is_visible("[data-p=cover]"), "one cover at a time")
        page.click("[data-p=move]")
        page.fill(".cb-pick input", "Gamma Test")
        page.click("[data-new]")
        self.said("Moved 3 faces to Gamma Test")
        self.assertLessEqual(moved, self.faces(self.people()["Gamma Test"]))
        self.assertFalse(moved & self.faces(a))
        page.click(".cb-toast button")
        self.said("Put back")
        self.assertLessEqual(moved, self.faces(a))

    def test_not_them_from_the_viewer_goes_to_the_next_photo(self):
        page, a = self.page, self.person("Alpha Test", 0)
        page.add_init_script("localStorage.setItem('gallery.bursts', '0')")
        self.open("/m/gallery.html#/person/%d" % a["id"])
        page.click(".tile")
        first, before = self.text("#v-count") + self.text(".gallery-details"), self.faces(a)
        self.assertEqual(self.text("#v-not span"), "Not Alpha")
        page.click("#v-not")
        self.said("Removed Alpha from 1 photo")
        self.assertTrue(page.is_visible("#viewer"))
        self.assertNotEqual(self.text("#v-count") + self.text(".gallery-details"), first)
        gone = before - self.faces(a)
        self.assertTrue(gone)
        page.click(".cb-toast button")
        self.said("Put back")
        self.assertLessEqual(gone, self.faces(a))

    def test_not_them_for_a_selection_takes_the_rest_of_the_bursts(self):
        page, a = self.page, self.person("Alpha Test", 0)
        self.open("/m/gallery.html#/person/%d" % a["id"])
        page.wait_for_selector(".tile")
        self.assertFalse(page.is_visible("#sel-not"))
        before, tiles = self.faces(a), len(self.api("/people/%d?bursts=1" % a["id"])["photos"])
        page.click("#f-select")
        for i in range(tiles):
            page.click(".tile >> nth=%d" % i)
        page.click("#sel-not")
        self.said("Removed Alpha from %d photos" % a["photos"])
        self.assertFalse(before & self.faces(a))
        self.assertEqual(self.text("#f-select"), "Select", "done selecting")

    def test_review_a_batch_with_the_keyboard(self):
        page, a = self.page, self.person("Alpha Test", 0)
        faces = [f["id"] for f in self.api("/people/%d/faces" % a["id"])["faces"][:3]]
        batches = [[{"id": f, "photo": 1, "sim": .5} for f in faces], []]
        self.context.route("**/m/api/people/*/suggestions", lambda r: answer(faces=batches[0], groups=[])(r))
        sent = []

        def review(route):
            sent.append(route.request.post_data_json)
            batches.pop(0)
            answer(**dict(a, suggestions=0))(route)
        self.context.route("**/m/api/people/*/review", review)
        self.open("/m/gallery.html#/review/%d" % a["id"])
        page.wait_for_selector(".p-face")
        self.assertEqual(self.text("[data-p=confirm]"), "Confirm 3 as Alpha")
        page.click("[data-p=all-no]")
        self.assertEqual(self.text("[data-p=confirm]"), "Confirm 3 as not Alpha")
        page.click("[data-p=all-no]")
        page.focus(".p-face >> nth=1")
        self.key("Space")
        self.assertEqual(self.text("[data-p=confirm]"), "Confirm 2 as Alpha, 1 not")
        self.key("Enter")
        page.wait_for_selector("text=All checked")
        self.assertEqual(sent, [{"yes": [faces[0], faces[2]], "no": [faces[1]]}])
        self.assertIn("2 confirmed as Alpha Test, 1 not", self.text("#main"))

    def test_the_drawer_names_a_face(self):
        page, a = self.page, self.person("Alpha Test", 0)
        self.context.route("**/m/api/info/*", answer(**INFO))
        page.add_init_script("localStorage.setItem('gallery.bursts', '0')")
        self.open("/m/gallery.html#/person/%d" % a["id"])
        page.click(".tile")
        self.key("i")
        page.click(".cb-faces li:has(a:text-is('Alpha Test')) [data-cb=who]")
        page.fill(".cb-pick input", "Delta Test")
        page.click("[data-new]")
        page.wait_for_selector(".cb-faces a:text-is('Delta Test')")
        self.assertIn("Delta Test", self.people())

    def test_a_failed_write_says_so_and_keeps_the_page(self):
        self.expect_errors()
        page, a = self.page, self.person("Alpha Test", 0)
        self.open("/m/gallery.html#/faces/%d" % a["id"])
        page.click(".p-face")
        self.context.route("**/m/api/faces", lambda r: r.abort())
        page.click("[data-p=not]")
        self.said("the PC can’t be reached")
        self.assertEqual(self.text("#p-n"), "1 selected")

    def test_where_people_is_not_served(self):
        self.expect_errors()
        self.context.route(re.compile("/m/api/people"), answer(404, error="not found"))
        self.open("/m/gallery.html#/people")
        self.page.wait_for_selector("text=People isn’t available at this address")


if __name__ == "__main__":
    unittest.main()
