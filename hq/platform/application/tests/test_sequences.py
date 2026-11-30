"""Every declared workflow walked through its examples (``sequences.SequenceSpec.examples``)."""

from itertools import groupby

from django.db import connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media

from ..projection import MAX_PAGE_SIZE, projection_scope
from ..sequence_reads import list_sequences
from ..sequences import declared


class SequenceExampleTests(TestCase):
    def test_each_example_stands_at_its_step(self):
        """Each seed leaves its subject at the step its example names, in its state."""

        for spec in declared():
            by_seed = groupby(sorted(spec.examples.items(), key=lambda each: each[1].seed), lambda each: each[1].seed)
            for seed, examples in by_seed:
                with self.subTest(spec.name, seed=seed), transaction.atomic():
                    with throwaway_media(), seeds.built(seed), projection_scope():
                        for name, example in examples:
                            sequence = spec.read(example.key)
                            at = sequence.at
                            self.assertEqual(
                                (at.title, at.standing.state) if at else ("", ""),
                                (example.at.title if example.at else "", example.state),
                                f"{name}: {[(step.title, step.standing.label) for step in sequence.steps]}",
                            )
                    transaction.set_rollback(True)

    def test_every_subject_is_read_together(self):
        """Each subject past the first costs less than a query of its own, in every workflow together."""

        for seed in sorted({example.seed for spec in declared() for example in spec.examples.values()}):
            with self.subTest(seed=seed), transaction.atomic():
                with throwaway_media(), seeds.built(seed):
                    with CaptureQueriesContext(connection) as one:
                        list_sequences(limit=1)
                    with CaptureQueriesContext(connection) as every:
                        count = len(list_sequences(limit=MAX_PAGE_SIZE)["items"])
                    if count > 1:
                        self.assertLess(len(every) - len(one), count - 1, f"{count} subjects")
                transaction.set_rollback(True)
