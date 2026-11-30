"""Every declared workflow walked through its examples (``sequences.SequenceSpec.examples``)."""

from django.test import TestCase

from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media

from ..projection import projection_scope
from ..sequences import declared


class SequenceExampleTests(TestCase):
    def test_each_example_stands_at_its_step(self):
        """Each seed leaves its subject at the step its example names, in its state."""

        at_seed: dict[str, list] = {}
        for spec in declared():
            for name, example in spec.examples.items():
                at_seed.setdefault(example.seed, []).append((spec, name, example))
        with throwaway_media():
            for seed, _owner in seeds.each_built(sorted(at_seed)):
                for spec, name, example in at_seed[seed]:
                    with self.subTest(spec.name, seed=seed, example=name), projection_scope():
                        sequence = spec.read(example.key)
                        at = sequence.at
                        self.assertEqual(
                            (at.title, at.standing.state) if at else ("", ""),
                            (example.at.title if example.at else "", example.state),
                            f"{name}: {[(step.title, step.standing.label) for step in sequence.steps]}",
                        )
