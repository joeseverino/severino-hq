"""What the served font is cut to is read from the stylesheets."""

from django.test import SimpleTestCase

from tools.fonts.subset import stylesheet_features


class StylesheetFeatureTests(SimpleTestCase):
    def test_a_feature_is_read_from_settings_and_variants(self):
        css = '/* font-variant-numeric: oldstyle-nums */ a { font-feature-settings: "cv11", "ss01" 1; } b { font-variant-numeric: tabular-nums slashed-zero; }'
        self.assertEqual(stylesheet_features(css), {"cv11", "ss01", "tnum", "zero"})
        # One with no known feature fails rather than going without.
        with self.assertRaises(ValueError):
            stylesheet_features("a { font-variant-east-asian: jis78; }")
