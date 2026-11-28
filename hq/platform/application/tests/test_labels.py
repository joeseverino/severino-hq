"""A line's parts joined by their dot."""

from django.test import SimpleTestCase

from ..labels import dotted_html
from ..markup_testing import text, with_class


class DotTests(SimpleTestCase):
    def test_a_dot_after_a_painted_box_is_drawn_off_its_paint(self):
        from hq.platform.core.templatetags.status_tags import status_pill

        drawn = dotted_html(status_pill("example", chip=True), "example two")
        (chip,) = with_class(drawn, "tag")
        self.assertNotIn("·", chip.text)
        self.assertIn("example · example two", text(drawn))
