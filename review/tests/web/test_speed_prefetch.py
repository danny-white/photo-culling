"""Browser tests for DAN-513 instant card flips: warm-ahead, bidirectional prefetch, and thumb fallback."""
import re
import unittest

import webharness
from webharness import DAY, BrowserCase


class InstantCardFlips(BrowserCase):
    def test_cull_prefetches_with_matching_warm_zero_urls_and_warms_upcoming(self):
        seen_img = []
        seen_warm = []

        def on_request(req):
            if "/m/api/img/" in req.url:
                seen_img.append(req.url)
            elif "/m/api/warm" in req.url:
                seen_warm.append(req.url)

        self.page.on("request", on_request)
        self.open_day()
        self.page.wait_for_timeout(300)

        card_src = self.page.get_attribute(".card .photo img", "src")
        self.assertIn("s=view", card_src)
        self.assertIn("warm=0", card_src)

        # Upcoming stack views should be prefetched using the exact warm=0 URL shape
        view_reqs = [u for u in seen_img if "s=view" in u]
        self.assertGreaterEqual(len(view_reqs), 3, f"expected prefetched view requests, got {view_reqs}")
        self.assertTrue(all("warm=0" in u for u in view_reqs), f"all view requests should carry warm=0: {view_reqs}")

        # Desktop should ask /m/api/warm for the current and immediate next non-merged stacks
        self.assertTrue(seen_warm, "expected /m/api/warm request when opening cull day")
        self.assertRegex(seen_warm[-1], r"/m/api/warm\?ids=\d+")

    def test_progressive_thumb_background_clears_once_view_loads(self):
        pending = []
        delayed_id = None

        def handle_pictures(route):
            url = route.request.url
            if "/m/api/img/" in url and "s=view" in url and delayed_id and f"/img/{delayed_id}?" in url:
                pending.append(route)
                return
            route.fulfill(status=200, body=webharness.STUB, headers={"Content-Type": "image/jpeg", "Cache-Control": "max-age=60"})

        self.open_day()
        day_data = self.server.get("/m/api/day/" + DAY)
        # Jump to a far stack (stack 12) not yet in the prefetch window and hold its view fetch
        target_stack = day_data["stacks"][12]
        delayed_id = target_stack["lead"]

        self.page.route(re.compile(r"/m/api/(img|crop|export)/"), handle_pictures)

        self.page.click('.film-thumb[data-stack="12"]')
        self.page.wait_for_selector(f'.card .photo[data-fid="{delayed_id}"]')
        bg_while_loading = self.page.eval_on_selector(".card .photo", "el => el.style.backgroundImage")
        self.assertIn(f"/m/api/img/{delayed_id}?s=thumb", bg_while_loading)

        self.assertTrue(pending, "expected view request to be held")
        for route in pending:
            route.fulfill(status=200, body=webharness.STUB, headers={"Content-Type": "image/jpeg", "Cache-Control": "max-age=60"})
        self.page.wait_for_function("() => !document.querySelector('.card .photo').style.backgroundImage", timeout=5000)


if __name__ == "__main__":
    unittest.main()
