"""Scored desktop days. Use real stacks, frame IDs, Decide and Undo with controlled scene boundaries."""
import unittest

from webharness import BrowserCase, DAY


class Precull(BrowserCase):
    def fixture(self, scored=True):
        body = self.server.get('/m/api/day/' + DAY)
        body['precull'].update(scored=scored, flagged=4)
        for i, stack in enumerate(body['stacks']):
            stack.update(scene=0 if i < 7 else i - 6 if i < 10 else 4,
                         rank=1 if i == 14 else i + 2, likely_reject=i in (1, 6, 9, 10),
                         suggested=i == 0, closest={0: 5, 1: 10, 6: 5, 9: 0}.get(i))
        self.page.route('**/m/api/day/' + DAY, lambda r: r.fulfill(json=body))
        self.writes = []
        self.page.on('request', lambda r: r.url.endswith('/decide') and self.writes.append(r.post_data_json))
        self.open_day()
        return body['stacks']

    def click(self, act, suffix=''):
        self.page.click('[data-act=' + act + ']' + suffix)

    def fits(self):
        self.assertEqual(self.page.evaluate("""() => ['html','#app','#view','.pc-grid','.pc-trio','.pc-dialog','.detail-rail']
            .flatMap(sel => [...document.querySelectorAll(sel)].filter(el => el.scrollWidth > el.clientWidth).map(el => sel))"""), [])

    def test_grid_scoped_undo_and_picker(self):
        stacks = self.fixture()
        self.click('pre-grid')
        self.fits()
        rows = self.page.locator('.pc-row')
        self.assertEqual(rows.count(), 3)
        self.assertIn('Unrelated shots', rows.nth(1).inner_text())
        row = rows.first
        self.assertEqual(row.locator('.pc-gap').inner_text(), '+2')
        self.assertIn('Show all 7', row.inner_text())
        row.locator('.pc-gap').click()
        self.assertEqual(row.locator('[data-act=pre-mark]').count(), 7)
        row.get_by_text('Show less').click()
        self.assertEqual(row.locator('.outside [data-act=pre-mark]').count(), 0)
        row.locator('.outside button').click()
        self.page.wait_for_selector('dialog[open]')
        self.key('Escape')
        self.click('pre-picker', '[data-id="1"]')
        self.wait_screen('picker')
        self.assertEqual(self.page.locator('.pk-th.cur img').get_attribute('data-fid'), str(stacks[1]['lead']))
        self.key('ArrowRight')
        self.key('Escape')
        self.wait_screen('pre-grid')
        self.assertFalse(self.writes)
        self.click('pre-mark', '[data-id="6"]')
        row.get_by_text('Reject 1').click()
        rows.nth(1).get_by_text('Reject 1').click()
        self.drain()
        self.assertEqual([c['id'] for c in self.writes[0]['changes']], [f['id'] for f in stacks[1]['frames']])
        self.assertTrue(all(c['via'] == 'precull' for w in self.writes for c in w['changes']))
        self.assertEqual(self.flags()[1], ['reject'] * 3)
        row.get_by_text('Undo').click()
        self.drain()
        flags = self.flags()
        self.assertEqual(flags[1], [None] * 3)
        self.assertEqual(flags[9], ['reject'])
        self.assertTrue(all(not any(ds) for i, ds in enumerate(flags) if i != 9))
        self.click('pre-exit')
        self.assertEqual(self.page.locator('.film-thumb').count(), 16)
        self.assertLess(float(self.page.locator('.film-thumb.st-reject img').evaluate('e => getComputedStyle(e).opacity')), 1)

    def test_one_action_per_row_and_newer_edits_take_priority(self):
        stacks = self.fixture()
        self.key('g')
        self.click('pre-grid')
        self.click('pre-reject-row', '[data-row="0"]')
        self.drain()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual([c['id'] for c in self.writes[0]['changes']],
                         [f['id'] for i in (1, 6) for f in stacks[i]['frames']])
        self.click('pre-exit')
        self.click('film-jump', '[data-stack="6"]')
        self.key('p')
        self.click('pre-grid')
        self.assertFalse(self.page.query_selector('[data-act=pre-undo][data-row="0"]'))
        self.drain()
        self.assertEqual(self.flags()[6], ['pick'])

    def test_already_kept_and_rejected_stacks_are_protected(self):
        original = self.server.get('/m/api/day/' + DAY)['stacks']
        self.server.decide(DAY, [{'id': original[i]['lead'], 'flag': flag, 'via': 'card'}
                                 for i, flag in [(1, 'pick'), (6, 'reject')]])
        self.fixture()
        self.click('pre-grid')
        row = self.page.locator('.pc-row').first
        self.assertTrue(row.locator('[data-act=pre-reject-row]').is_disabled())
        self.assertEqual(row.locator('[data-act=pre-mark][data-id="1"]').count(), 0)
        self.click('pre-cards')
        self.assertIn('Closest look-alike', self.text('.pc-trio'))
        self.click('pre-reject')
        self.drain()
        flags = self.flags()
        self.assertIn('pick', flags[1])
        self.assertEqual(flags[6], ['reject'])
        self.assertEqual(flags[9], ['reject'])

    def walkthrough(self):
        self.fixture()
        self.fits()
        self.assertIn('Suggested', self.text('.pc-suggest'))
        self.click('compare-near')
        self.assertEqual(self.page.locator('dialog img').count(), 2)
        self.fits()
        self.key('Escape')
        self.click('best-order')
        ids = self.page.locator('.film-thumb img').evaluate_all('els => els.map(el => el.dataset.fid)')
        self.assertEqual(self.cursor(), 0)
        self.click('shot-order')
        original = self.page.locator('.film-thumb img').evaluate_all('els => els.map(el => el.dataset.fid)')
        self.assertEqual(ids, original[10:] + original[:10])
        self.click('pre-grid')
        self.fits()
        self.click('pre-cards')
        self.fits()
        self.assertEqual(self.page.locator('.pc-trio figure').count(), 4)
        self.key('ArrowRight')
        self.assertEqual(self.page.locator('.pc-trio figure').count(), 3)
        self.key('ArrowLeft')
        self.click('pre-skip')
        self.assertEqual(self.writes, [])
        self.click('undo', ':visible')
        self.assertEqual(self.page.locator('.pc-trio figure').count(), 4)
        self.click('pre-keep')
        self.wait_screen('picker')
        self.fits()
        self.key('p')
        self.key('Enter')
        self.wait_screen('pre-card')
        self.drain()
        self.assertEqual(sorted(self.flags()[1]), ['pick', 'reject', 'reject'])
        self.key('Control+z')
        self.click('pre-skip')
        self.click('pre-keep')
        self.click('pre-reject')
        self.drain()
        self.assertTrue(all(c['via'] == 'precull' for w in self.writes for c in w['changes']))
        flags = self.flags()
        self.assertEqual(flags[1], [None] * 3)
        self.assertEqual(flags[6], ['pick'])
        self.assertEqual(flags[9], ['reject'])
        self.click('pre-skip')
        self.wait_screen('pre-grid')
        self.assertIn('No likely rejects left', self.text('.pc-grid'))
        self.click('pre-exit')
        self.wait_screen('cull')
        self.key('ArrowRight')
        self.assertEqual(self.cursor(), 1)
        self.fits()

    def test_desktop(self):
        self.walkthrough()

    def test_mobile_width(self):
        self.page.set_viewport_size({'width': 390, 'height': 844})
        self.walkthrough()

    def test_partial_day(self):
        self.fixture(False)
        self.assertFalse(self.page.query_selector('.pc-tools,.pc-suggest,.pc-star,[data-act=compare-near]'))
        self.key('x')
        self.drain()
        self.assertEqual(self.writes[0]['changes'][0]['via'], 'card')
        self.assertEqual(self.cursor(), 1)


if __name__ == '__main__':
    unittest.main()
