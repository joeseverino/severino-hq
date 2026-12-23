"""The shared pieces a view is built from: a field of several files, and a part of a page asked for again."""

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, SimpleTestCase

from .. import fragments
from ..forms import MultipleFileField


class MultipleFileFieldTests(SimpleTestCase):
    def test_several_files_are_several_and_one_over_the_size_or_count_is_refused_in_the_inputs_words(self):
        """Django's FileField binds one upload; pointed at a multiple input it keeps
        whichever the widget returned and drops the rest silently."""

        field = MultipleFileField(max_bytes=8, max_files=2)
        attrs = field.widget.attrs
        a, b, c = (SimpleUploadedFile(f"{name}.csv", b"x" * 8) for name in "abc")
        for files, said in (
            ([], [field.error_messages["required"]]),
            ([SimpleUploadedFile("big.csv", b"x" * 9)], [f"big.csv {attrs['data-too-large']}"]),
            ([a, b, c], [attrs["data-too-many"]]),
        ):
            with self.subTest(files), self.assertRaises(ValidationError) as refused:
                field.clean(files)
            self.assertEqual(refused.exception.messages, said)
        self.assertEqual(field.clean([a, b]), [a, b])
        self.assertEqual(MultipleFileField(max_bytes=8, max_files=2, required=False).clean([]), [])


class UnchangedPartTests(SimpleTestCase):
    def test_a_part_past_its_moment_or_of_an_unknown_input_is_never_unchanged(self):
        request = RequestFactory().get("/", headers={"If-None-Match": f'"{"a" * 64}-1"'})

        self.assertIsNone(fragments.presented(request, "a" * 64))
        self.assertIsNone(fragments.presented(request, None))
        self.assertIsNone(fragments.base(request, None))
        self.assertIsNone(fragments.standing(None))
