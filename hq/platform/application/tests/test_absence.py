"""An absent value says why it is absent, and a total over some says how many it counts."""

from decimal import Decimal

from django.test import SimpleTestCase


class AbsenceTests(SimpleTestCase):
    def test_a_total_over_absent_values_says_how_many_it_counts(self):
        from ..absence import NotRead, summed

        total = summed((Decimal("10.50"), NotRead("Example"), 5))

        self.assertEqual(total.total, Decimal("15.50"))
        self.assertEqual(total.said("card"), "2 of 3 cards")
        self.assertEqual(summed((1, 2)).said("card"), "")

    def test_an_absence_without_its_reason_is_refused(self):
        from ..absence import Absent, NoneHeld, Unreadable

        for build in (Absent, lambda: Unreadable(" "), lambda: NoneHeld("")):
            with self.subTest(build=build), self.assertRaises((TypeError, ValueError)):
                build()
