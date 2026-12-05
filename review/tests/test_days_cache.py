"""Exercise day-cache publication through the same HTTP routes used by the app."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from review.tests.people_world import World

import mobile
import stacks


class DaysCache(unittest.TestCase):
    day = "2026/2026-01-02"

    def setUp(self):
        self.world = World(days={self.day: {"alex": 2}})
        self.addCleanup(self.world.close)
        self.client = self.world.client()

    def test_single_rebuild_across_readers_and_unchanged_checks(self):
        def get_days(_):
            with self.world.app.test_client() as client:
                return client.get("/m/api/days").get_json()["days"]

        with patch.object(stacks, "build_stacks", wraps=stacks.build_stacks) as build, patch.object(mobile, "DAYS_TTL_S", 0):
            with ThreadPoolExecutor(max_workers=4) as pool:
                pages = list(pool.map(get_days, range(4)))
            self.assertTrue(all(page == pages[0] for page in pages))
            self.assertEqual(build.call_count, 1)
            self.world.photo(self.day)
            self.world.commit()
            self.assertEqual(get_days(None)[0]["frames"], 3)
            self.assertEqual(build.call_count, 2)

    def test_open_day_keeps_private_stack_data_and_picks_up_library_edits(self):
        url = "/m/api/day/" + self.day
        with patch.object(stacks, "build_stacks", wraps=stacks.build_stacks) as build:
            first = self.client.get(url).get_json()
            self.assertEqual(self.client.get(url).get_json(), first)
            self.assertNotIn("path", first["stacks"][0]["frames"][0])
            self.assertEqual(build.call_count, 1)
            self.world.photo(self.day)
            self.world.commit()
            second = self.client.get(url).get_json()
            self.assertEqual(len(second["stacks"]), 3)
            self.assertEqual(build.call_count, 2)

    def test_gallery_all_frames_does_not_build_library_stacks(self):
        with patch.object(stacks, "build_stacks", wraps=stacks.build_stacks) as build:
            result = self.client.get("/m/api/gallery/day/" + self.day + "?bursts=0").get_json()
            self.assertEqual(len(result["photos"]), 2)
            build.assert_not_called()
