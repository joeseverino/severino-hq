"""A line's parts joined by their dot."""

from django.test import SimpleTestCase

from ..labels import dotted_html
from ..markup_testing import select, text, with_class


class DotTests(SimpleTestCase):
    def test_a_dot_after_a_painted_box_is_drawn_off_its_paint(self):
        from hq.platform.application.status_pill import status_pill

        drawn = dotted_html(status_pill("example", chip=True), "example two")
        (chip,) = with_class(drawn, "tag")
        self.assertNotIn("·", chip.text)
        self.assertIn("example · example two", text(drawn))

    def test_a_dot_after_a_link_is_drawn_outside_it(self):
        from django.utils.safestring import mark_safe

        drawn = dotted_html(mark_safe('<a href="/example/">example</a>'), "example two")
        (dot,) = select(drawn, "aria-hidden", "true")
        self.assertNotIn("a", [ancestor.tag for ancestor in dot.ancestors])
        self.assertIn("example · example two", text(drawn))
