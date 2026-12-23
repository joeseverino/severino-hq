"""For a model's stamps: when a record was made and when it last changed.

A command on a record of either base is refused when its caller's
``expected_updated_at`` is not the record's ``updated_at``. How: docs/Plugins.md.
"""

from hq.platform.core.timestamped import TimestampedModel, UpdatedModel

__all__ = ["TimestampedModel", "UpdatedModel"]
