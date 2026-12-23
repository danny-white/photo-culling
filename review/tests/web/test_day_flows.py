"""Day flows that ui_smoke.py (headless Firefox, retired) used to check, on the desktop app: what
Lightroom already did, brackets and the budget, the day grid, Send from the review, Start over,
Practice in detail, and the keys sheet, focus zoom and Enter on a focused button."""
import unittest

from webharness import DAY, BrowserCase

OTHER = "2019/2019-08-13"


def frame_count(day):
    # The reference day has 32 originals plus any newly merged DNGs.
    return 32 + sum(bool(s.get("merged")) for s in day["stacks"])


# what the plug-in would report from a sync: two stacks picked by hand in Lightroom, one rated
CATALOG = ("2026-10-01\tDSC05062.ARW\t1\t0\tyou\t", "2026-10-01\tDSC05066.ARW\t1\t3\tyou\tyou",
           "2026-10-01\tDSC05063.ARW\t0\t4\t\tyou")


class Lightroom(BrowserCase):
    def test_stacks_done_in_lightroom_are_skipped_and_counted(self):
        self.server.lightroom(*CATALOG)
        self.open_day()
        self.assertIn("13 stacks to go", self.text(".top .t"))
        self.assertEqual(self.text("#budget"), "Kept 3 of 5")
        self.assertIn("st-keep", self.page.get_attribute('.film-thumb[data-stack="10"]', "class"))
        self.page.click('.film-thumb[data-stack="10"]')
        self.assertIn("Picked in Lightroom", self.text(".detail-rail .stline"))

    def test_brackets_and_the_budget(self):
        # Exercise unmerged brackets even after the ingest worker has staged their HDRs.
        def unmerged(route):
            body = route.fetch().json()
            for stack in body["stacks"][3:5]:
                if stack.get("merged"):
                    stack["frames"] = [f for f in stack["frames"] if not f.get("is_merged")]
                    stack["lead"] = stack["merged"]["hdr_value"]["base_id"]
                    stack["merged"] = None
            route.fulfill(json=body)

        self.page.route("**/m/api/day/" + DAY, unmerged)
        self.server.lightroom(*CATALOG)
        self.open_day()
        self.key("p")                                   # stack 0 kept: 4 of 5
        self.wait_toast("Kept DSC05036")
        # Stack 2 may already have its HDR. Stacks 3 and 4 are unmerged brackets.
        self.page.click('.film-thumb[data-stack="3"]')
        self.assertTrue(self.page.query_selector(".detail-rail .pb-all.sugg"), "a bracket suggests Keep all")
        self.assertIn("Looks like a bracket", self.text(".detail-rail .badges"))
        self.key("a")
        self.wait_toast("Kept all 3 · bracket")
        self.assertEqual(self.text("#budget"), "Kept 5 of 5")
        self.key("a")                                   # stack 4, the sixth keep
        self.wait_toast("1 over this shoot’s 5")
        self.assertEqual(self.text("#budget"), "Kept 6 · 1 over 5")
        self.assertIn("over", self.page.get_attribute("#budget", "class"))


class Grid(BrowserCase):
    def test_the_day_grid(self):
        self.open_day()
        self.key("x")                                   # stack 0 rejected
        self.wait_toast("Rejected")
        self.key("a")                                   # stack 1, a burst: all kept
        self.wait_toast("Kept all 3")
        self.key("g")
        self.wait_screen("grid")
        self.assertEqual(self.page.eval_on_selector_all(".gv-t", "t => t.length"),
                         frame_count(self.server.get("/m/api/day/" + DAY)))
        self.assertIn("3 picked · 1 rejected", self.text(".top .t"))
        self.assertIn("grayscale", self.page.eval_on_selector(".gv-t.m-reject img", "i => getComputedStyle(i).filter"))
        self.page.click('[data-act=grid-filter][data-f="picks"]')
        self.assertEqual(self.page.eval_on_selector_all(".gv-t", "t => t.every(x => x.classList.contains('m-pick'))"), True)
        self.assertEqual(self.page.eval_on_selector_all(".gv-t", "t => t.length"), 3)
        self.page.click('[data-act=grid-filter][data-f="all"]')
        self.page.click('.gv-t[data-stack="0"]')
        self.wait_screen("cull")
        self.assertEqual(self.cursor(), 0)
        self.assertIn("st-reject", self.page.get_attribute(".card", "class"))
        self.assertTrue(self.page.query_selector(".detail-rail .pb-rej.on"), "the button that decided shows pressed")


class SendAndStartOver(BrowserCase):
    def test_send_from_the_review(self):
        total = frame_count(self.server.reject_all(DAY, stacks=15, finish=False))
        self.open_day()
        self.key("x")
        self.wait_screen("summary")
        self.drain()
        self.assertEqual(self.text("[data-act=send]"), f"Send {total} to Lightroom")
        self.page.click("[data-act=send]")
        self.wait_toast(f"Queued {total} for Lightroom. On the Mac: Sync AI Cull Data.")
        rows = (self.server.inbox / "cull-decisions.tsv").read_text().splitlines()
        self.assertEqual(rows[0], "#cull-decisions v1")
        self.assertGreaterEqual(sum(not row.startswith('#') for row in rows), total)
        self.assertTrue(self.page.is_disabled("[data-act=send]"))
        self.assertEqual(self.text("[data-act=send]"), "Waiting for Lightroom")

    def test_overdue_receipt_is_resendable_in_days_and_review(self):
        total = frame_count(self.server.reject_all(DAY))
        self.assertEqual(self.server.write("POST", f"/m/api/day/{DAY}/send", {})[0], 200)
        self.server.sql("UPDATE cull_decisions SET sent_at=? WHERE path LIKE ?",
                        "2000-01-01T00:00:00", "%/DSC05036.ARW")
        self.open()
        day = self.page.locator(f'.day[data-day="{DAY}"]')
        self.assertIn("1 unsent", day.inner_text())
        self.page.click("[data-act=send-all]")
        self.assertIn("1 decision", self.text(f'.sa-row[data-day="{DAY}"]'))
        self.page.click("#sheet [data-act=close-sheet]")
        day.click()
        self.wait_screen("summary")
        self.assertIn("1 Lightroom receipt overdue", self.text(".scroll"))
        self.assertIn(f"{total - 1} waiting for the next Sync AI Cull Data", self.text(".scroll"))
        self.assertEqual(self.text("[data-act=send]"), "Send 1 to Lightroom")
        self.page.click("[data-act=send]")
        self.wait_toast("Queued 1 for Lightroom")
        self.assertEqual(self.text("[data-act=send]"), "Waiting for Lightroom")
        self.assertNotIn("receipt overdue", self.text(".scroll"))
        self.assertIn(f"{total} waiting for the next Sync AI Cull Data", self.text(".scroll"))

    def finished_day(self):
        """Fifteen stacks rejected through the API, the last one on the page: the day is finished."""
        total = frame_count(self.server.reject_all(DAY, stacks=15, finish=False))
        self.open_day()
        self.key("x")
        self.wait_screen("summary")
        self.page.wait_for_timeout(700)
        self.drain()
        self.page.click('.foot [data-act="days"]')
        day = self.page.locator(f'.day[data-day="{DAY}"]')
        day.get_by_text("Finished, not sent").wait_for()
        return total, day

    def test_undo_that_leaves_a_stack_open_reopens_a_finished_day_in_the_desktop_list(self):
        total, day = self.finished_day()
        day.click()
        self.wait_screen("summary")
        self.key("Control+z")
        self.wait_toast("Undone:")
        self.drain()
        self.wait_toast("Day reopened: 1 stack needs a decision")      # the PC's answer, with the reason
        self.page.click('.top [data-act="days"]')
        day.get_by_text(f"{total - 1} unsent").wait_for()
        day.get_by_text("Finished, not sent").wait_for(state="hidden")
        day.get_by_text("1 stack needs a decision").wait_for()           # and the list says it too
        self.assertEqual(self.server.sql("SELECT finished_at FROM cull_days WHERE day=?", DAY), [(None,)])
        self.page.click("[data-act=send-all]")
        self.assertIn("1 stack needs a decision", self.text(f'.sa-row[data-day="{DAY}"]'))
        self.assertIn("Not finished yet", self.text("#sheet"))

    def test_undo_that_leaves_every_stack_decided_keeps_a_finished_day_finished(self):
        total, day = self.finished_day()
        day.click()
        self.wait_screen("summary")
        self.key("g")                                   # decide the first stack again, then take that back
        self.wait_screen("grid")
        self.page.click('.gv-t[data-stack="0"]')
        self.wait_screen("cull")
        self.key("p")
        self.wait_toast("Kept")
        self.key("Control+z")
        self.wait_toast("Undone:")
        self.drain()
        self.page.wait_for_timeout(300)
        self.assertNotIn("Day reopened", self.toast())
        self.page.click('.top [data-act="days"]')
        day.get_by_text("Finished, not sent").wait_for()
        self.assertIsNotNone(self.server.sql("SELECT finished_at FROM cull_days WHERE day=?", DAY)[0][0])
        self.assertNotIn("need a decision", day.inner_text())

    def test_start_over_is_refused_once_a_decision_is_in_lightroom(self):
        self.server.reject_all(DAY, stacks=1, finish=False)
        self.assertEqual(self.server.write("POST", f"/m/api/day/{DAY}/send", {})[0], 200)
        self.server.receipt("2026-10-01\tDSC05036.ARW\tapplied\t")
        self.open_day()
        self.key("g")
        self.wait_screen("grid")
        self.page.click(".link[data-act=reset-ask]")
        self.page.wait_for_selector("#sheet:not([hidden])")
        self.assertIn("Already in Lightroom", self.text("#sheet"))
        self.assertFalse(self.page.query_selector("[data-act=reset-do]"))

    def test_start_over_clears_the_day(self):
        self.server.reject_all(OTHER, stacks=2, finish=False)
        self.open_day(OTHER)
        self.key("ArrowRight")                          # a position save
        self.page.wait_for_timeout(700)
        self.drain()
        self.key("g")
        self.wait_screen("grid")
        self.page.click(".link[data-act=reset-ask]")
        self.page.click("[data-act=reset-do]")
        self.wait_toast("Started over: cleared 2")
        self.page.wait_for_timeout(1000)                # a stale position save would land in this window
        self.assertEqual(self.server.sql("SELECT COUNT(*) FROM cull_decisions WHERE day=?", OTHER)[0][0], 0)
        self.assertEqual(self.server.sql("SELECT COUNT(*) FROM cull_days WHERE day=?", OTHER)[0][0], 0)
        self.assertEqual(self.cursor(), 0)
        self.assertTrue(self.page.is_disabled(".detail-rail [data-act=undo]"), "Undo went with the taps")


class PracticeInDetail(BrowserCase):
    def test_a_challenge_is_done_with_a_note(self):
        page = self.page
        self.open("/m/practice.html#web-lantern")
        page.wait_for_selector(".p-download")
        page.click(".p-hints summary")
        self.assertTrue(page.eval_on_selector(".p-hints", "d => d.open"))
        page.fill("#practice-note", "Warm light worked.")
        page.click("[data-action=done]")
        page.wait_for_selector(".p-done")
        self.assertEqual(self.server.sql("SELECT status, note FROM practice_state WHERE id='web-lantern'"),
                         [("done", "Warm light worked.")])

    def test_needs_desktop_and_its_companion(self):
        page = self.page
        self.open("/m/practice.html")
        page.wait_for_selector(".challenge-group .companion-row")
        self.assertIn("On the go", self.text(".challenge-group"))
        self.assertEqual(page.eval_on_selector_all(".challenge-card .p-tag-desktop", "t => t.length"), 1)
        page.click(".challenge-group .challenge-card")
        page.wait_for_selector(".p-desktop-box")
        self.assertFalse(page.query_selector(".p-download"))
        box = self.text(".p-desktop-box")
        self.assertIn("Do this one on the Mac in Lightroom Classic", box)
        self.assertIn(DAY, box)
        self.assertIn("Enhance › Denoise", self.text(".p-kind"))
        page.click(".p-companion-link")
        page.wait_for_selector(".p-download")
        self.assertEqual(page.get_attribute(".p-kind .p-pair-link", "href"), "#web-aurora")


class DesktopDetails(BrowserCase):
    def test_keys_sheet_focus_zoom_and_enter_on_a_button(self):
        page = self.page
        self.open_day()
        self.key("?")
        page.wait_for_selector(".key-sheet")
        self.assertIn("Keyboard shortcuts", self.text(".key-sheet"))
        self.key("Escape")
        page.wait_for_selector("#sheet", state="hidden")
        self.key("z")
        self.wait_screen("focus")
        page.wait_for_function("document.querySelector('#fz img').naturalWidth > 0")
        box = page.query_selector("#fz").bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.wheel(0, -300)
        self.assertFalse(page.eval_on_selector("#fz img", "i => i.style.transform.endsWith('scale(1)')"), "the wheel zooms")
        self.key("Escape")
        self.wait_screen("cull")
        page.focus(".top [data-act=grid]")              # Enter activates only the focused button
        self.key("Enter")
        self.wait_screen("grid")
        self.assertEqual(self.queued(), [])
        last = 15
        self.key("Escape")
        self.wait_screen("cull")
        page.click(f'.film-thumb[data-stack="{last}"]')
        self.assertTrue(page.evaluate("""() => { const s = document.querySelector('.day-filmstrip').getBoundingClientRect(),
            c = document.querySelector('.film-thumb.cur').getBoundingClientRect(); return c.left >= s.left && c.right <= s.right; }"""),
            "the current thumbnail stays in view")


if __name__ == "__main__":
    unittest.main()
