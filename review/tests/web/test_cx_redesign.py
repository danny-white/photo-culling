"""Browser E2E tests for Culling Bay CX redesign (DAN-517, DAN-518, DAN-519, DAN-520, DAN-521, DAN-522, DAN-524)."""
import unittest

from webharness import DAY, BrowserCase


class StudioBarAndSyncPopover(BrowserCase):
    def test_unified_studio_bar_and_sync_popover_across_modules(self):
        for path, mod in (("/m/", "cull"), ("/m/gallery.html", "gallery"), ("/m/practice.html", "practice")):
            self.open(path)
            self.page.wait_for_selector(".cb-studio-bar")
            active = self.page.get_attribute('.cb-studio-mods a[aria-current="page"]', "data-mod")
            self.assertEqual(active, mod)

        self.open("/m/")
        self.page.wait_for_selector(".cb-sync-btn")
        self.page.click(".cb-sync-btn")
        self.page.wait_for_selector(".cb-sync-pop:not([hidden])")
        pop_text = self.text(".cb-sync-pop")
        self.assertIn("Unsent culls", pop_text)
        self.assertIn("Lightroom sync", pop_text)
        self.assertIn("Failed / refused merges", pop_text)
        self.key("Escape")
        self.assertTrue(self.page.is_hidden(".cb-sync-pop"))


class DarkroomProTools(BrowserCase):
    def test_histogram_blinkies_hud_compare_and_survey(self):
        self.open_day()
        self.page.wait_for_selector("#rail-hist")
        self.page.wait_for_function("() => (document.querySelector('#rail-clip-stat')?.textContent || '').includes('Hi ')")
        self.assertIn("Sh ", self.text("#rail-clip-stat"))

        # No redundant on-photo merge pill on desktop
        self.assertIsNone(self.page.query_selector(".merge-pill.on-photo"))

        # J toggles clipping blinkies canvas on any RAW
        self.key("j")
        self.page.wait_for_selector(".card .photo .blinkies-ov")
        self.key("j")
        self.assertIsNone(self.page.query_selector(".card .photo .blinkies-ov"))

        # Shift+I cycles Loupe HUD (compact -> full -> off -> compact); plain I still opens Details drawer
        self.assertTrue(self.page.is_visible("#loupe-hud"))
        self.page.keyboard.press("Shift+I")  # full
        self.assertTrue(self.page.is_visible("#loupe-hud"))
        self.page.keyboard.press("Shift+I")  # off
        self.assertTrue(self.page.is_hidden("#loupe-hud"))
        self.page.keyboard.press("Shift+I")  # back to compact
        self.assertTrue(self.page.is_visible("#loupe-hud"))

        # Jump to stack 1 (3-frame burst) and exercise Compare (C) & Survey (N)
        self.page.click('.film-thumb[data-stack="1"]')
        self.key("c")
        self.page.wait_for_selector(".cs-modal")
        self.page.fill(".cs-zrange", "180")
        self.assertEqual(self.text(".cs-zlbl"), "180%")
        self.page.click('[data-c="swap"]')
        self.page.click('[data-c="close"]')
        self.page.wait_for_selector(".cs-modal", state="detached")

        # Survey (N): dismiss one frame and commit keeping the rest
        self.key("n")
        self.page.wait_for_selector(".cs-survey")
        before = len(self.page.query_selector_all(".sv-card"))
        self.assertGreaterEqual(before, 2)
        self.page.click(".sv-x")
        after = len(self.page.query_selector_all(".sv-card"))
        self.assertEqual(after, before - 1)
        self.assertIn(f"Keep {after} · Reject 1", self.text('[data-sv="commit"]'))
        self.page.click('[data-sv="commit"]')
        self.drain()
        flags = self.flags()[1]
        self.assertEqual(flags.count("pick"), after)
        self.assertEqual(flags.count("reject"), 1)

    def test_focus_burst_stepping_and_review_unflagged_return(self):
        self.open_day()
        # Stack 1 is a 3-frame burst: open Focus and step frames with ArrowRight
        self.page.click('.film-thumb[data-stack="1"]')
        self.key("z")
        self.wait_screen("focus")
        first_title = self.text(".top .t")
        self.assertIn("Frame 3 of 3", first_title)
        self.key("ArrowLeft")
        self.assertIn("Frame 2 of 3", self.text(".top .t"))
        self.key("Escape")
        self.wait_screen("cull")

        # Decide first 14 stacks, leave last stack unflagged, go to Review and open the unflagged frame
        self.server.reject_all(DAY, stacks=14, finish=False)
        self.open_day()
        # Step to summary via right arrow from the last stack
        self.page.click('.film-thumb[data-stack="15"]')
        self.key("ArrowRight")
        self.wait_screen("summary")

        # Compact desktop footer buttons (not 700 px stretched phone pills)
        foot_w = self.page.eval_on_selector('#view[data-screen="summary"] > .foot .pb2', "b => b.getBoundingClientRect().width")
        self.assertLessEqual(foot_w, 260, f"desktop review footer button should be compact, got {foot_w}px")

        # Unflagged grid opens the unflagged photo and shows Back to Review
        self.page.wait_for_selector('[data-act="review-open"]')
        self.page.click('[data-act="review-open"]')
        self.wait_screen("cull")
        self.assertEqual(self.text(".top [data-act=back-review]"), "Review")
        self.page.click('[data-act="back-review"]')
        self.wait_screen("summary")


if __name__ == "__main__":
    unittest.main()
