"""For what an extension can do: declare its capabilities and their commands, and run a write.

A command is a frozen dataclass or a TypedDict: HQ closes it to the fields it names.
A field's rule is ``Checked`` with a ``Reason``, the one way a value is refused, which the
refusal of any other validator names, so it stays exported with no extension importing it.
A field that is a file, or a list's items that are, carries ``Upload``.
"""

from hq.platform.application.approval_subjects import every_call
from hq.platform.application.capabilities import (
    CapabilitySpec,
    command_spec,
    describe_capabilities,
    execute_capability,
)
from hq.platform.application.checks import Need, Reading
from hq.platform.application.command_fields import (
    Checked,
    Choices,
    Describe,
    Names,
    NonEmpty,
    Reason,
    RequiredText,
    Summary,
    Upload,
    checked,
)
from hq.platform.application.command_target import Target, stored
from hq.platform.application.contracts import Effect
from hq.platform.application.integration_specs import Kept
from hq.platform.application.record_errors import InputError, RecordNotFound
from hq.platform.application.records.commands import KEPT
from hq.platform.application.records.fields import RecordId
from hq.platform.application.records.saves import as_sent, written
from hq.platform.application.security import (
    AuthorizationError,
    Capability,
    Principal,
    cli_principal,
    mcp_principal,
    web_principal,
)
from hq.platform.application.web_writes import execute_posted
from hq.platform.core.models import free_slug

__all__ = [
    "KEPT",
    "AuthorizationError",
    "Capability",
    "CapabilitySpec",
    "Checked",
    "Choices",
    "Describe",
    "Effect",
    "InputError",
    "Kept",
    "Names",
    "Need",
    "NonEmpty",
    "Principal",
    "Reading",
    "Reason",
    "RecordId",
    "RecordNotFound",
    "RequiredText",
    "Summary",
    "Target",
    "Upload",
    "as_sent",
    "checked",
    "cli_principal",
    "command_spec",
    "describe_capabilities",
    "every_call",
    "execute_capability",
    "execute_posted",
    "free_slug",
    "mcp_principal",
    "stored",
    "web_principal",
    "written",
]
