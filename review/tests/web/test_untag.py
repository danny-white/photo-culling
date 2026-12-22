"""A second press of the decision a stack already has takes it back."""
import unittest

from webharness import BrowserCase


class Untag(BrowserCase):
    def back_to_first(self):
        self.page.click('.film-thumb[data-stack="0"]')

    def card_class(self):
        return self.page.get_attribute("#stage .card", "class")

    def test_keep_twice_and_reject_twice_untag(self):
        self.open_day()
        for act in ("keep", "reject"):
            self.page.click('.detail-rail [data-act="%s"]' % act)
            self.back_to_first()
            self.assertIn("st-", self.card_class())
            self.page.click('.detail-rail [data-act="%s"]' % act)
            self.wait_toast("Untagged DSC05036")
            self.assertNotIn("st-", self.card_class())

    def test_the_other_button_still_changes_the_decision(self):
        self.open_day()
        self.key("p")
        self.back_to_first()
        self.key("x")
        self.wait_toast("Rejected DSC05036")


if __name__ == "__main__":
    unittest.main()
