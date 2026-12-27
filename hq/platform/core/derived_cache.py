"""The table derived answers are stored in (``application.derived_store``)."""

import pickle
from base64 import b64encode
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from django.core.cache.backends.db import DatabaseCache
from django.db import connection
from django.utils import timezone

# The cache holding derived facts, keyed by the revisions they were derived at.
CACHE_ALIAS = "derived"


class DerivedDatabaseCache(DatabaseCache):
    """Django's database cache, which a read never writes, and which
    deletes only what has expired, when the keeper's pass asks (``drop_expired``).

    An answer stands until a write it reads moves it or its own moment
    passes, so nothing else may delete it. Django's own store counts the table
    each time and, past ``MAX_ENTRIES``, deletes standing answers too
    (``DatabaseCache._base_set`` and ``_cull``), so ``keep`` is the one way
    in; its read deletes each expired row it meets (``_base_delete_many``),
    which here is a miss alone. The table is then bounded by the cache's ``TIMEOUT``: one entry per
    derivation and variant stored within it, whichever code stored it.
    """

    def __init__(self, table: str, params: dict[str, Any]) -> None:
        super().__init__(table, params)
        self.table, self.lasts = table, timedelta(seconds=params["TIMEOUT"])

    def keep(self, answers: Mapping[str, Any]) -> None:
        """Store each answer by its key, over the one there."""

        expires = self._at(timezone.now() + self.lasts)
        rows = [
            (self.make_and_validate_key(key), b64encode(pickle.dumps(answer, self.pickle_protocol)).decode(), expires)
            for key, answer in answers.items()
        ]
        with connection.cursor() as cursor:
            cursor.executemany(
                f"INSERT INTO {self.table} (cache_key, value, expires) VALUES (%s, %s, %s) "  # noqa: S608 - the table settings name
                "ON CONFLICT (cache_key) DO UPDATE SET value = excluded.value, expires = excluded.expires",
                rows,
            )

    def drop_expired(self) -> None:
        with connection.cursor() as cursor:
            cursor.execute(f"DELETE FROM {self.table} WHERE expires < %s", [self._at(timezone.now())])  # noqa: S608 - see above

    @staticmethod
    def _at(moment: datetime) -> Any:
        return connection.ops.adapt_datetimefield_value(moment)

    def _base_set(self, mode, key, value, timeout=None):
        raise NotImplementedError("A derived answer is stored by keep.")

    def _base_delete_many(self, keys):
        return False
