"""An action as an answer carries it."""

from typing import Annotated, Any

from .json_schemas import Written
from .workflow_contracts import ActionLink

# An action as an answer carries it.
WrittenAction = Annotated[dict[str, Any], Written(ActionLink)]
