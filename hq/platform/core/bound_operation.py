"""The operation code runs inside, held apart from what binds it (``bindings``)
so the database backend can name a write lock's holder without importing the
attribution core. lint:imports lets only the binding's own importers reach it.
"""

from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .attribution import OperationContext

OPERATION: ContextVar[OperationContext | None] = ContextVar("hq_operation_context", default=None)
