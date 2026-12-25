"""The parts a kind is read in, and a refused part as a sweep stores it.

A read can succeed while one part of it is refused: a zone's redirect rules
while its page rules read. Each part is declared with the permissions it needs.
A refused part is stored beside the kind's records as structure (which part,
why, and on what), never as a record or a field of one, so a record count, a
credential's sight, a subject's facts and a request path all see one refusal.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from ipaddress import ip_address
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, TypedDict

from pydantic import TypeAdapter

from hq.platform.application.describe import Describe, listed
lazy from hq.platform.application.ui import counted

from .names import in_zone, normalized_hostname
from .observations import OBSERVATIONS, ReadingPart
from .provider_adapters.contracts import (
    CREDENTIAL_REFUSAL,
    FAILURES,
    PERMISSION_REFUSAL,
    REFUSALS,
    UNOFFERED,
)
lazy from .providers import PROVIDERS

if TYPE_CHECKING:
    from .provider_inventory import ProviderInventory

# The whole kind on one scope: a zone whose certificate packs are refused
# while other zones read.
WHOLE = ""

_REASON_LENGTH = 300
_SCOPE_LENGTH = 253
_REF_LENGTH = 160


def parts_of(kind: str) -> Mapping[str, ReadingPart]:
    """Every part of ``kind`` by name, ``WHOLE`` first."""

    spec = OBSERVATIONS.get(kind)
    if spec is not None:
        whole = ReadingPart(WHOLE, spec.label, tuple(spec.requires))
        declared = spec.parts
    else:
        provider = PROVIDERS.get(kind)
        whole = ReadingPart(WHOLE, provider.label if provider else kind)
        declared = provider.parts if provider else ()
    return frozendict({WHOLE: whole, **{part.name: part for part in declared}})


@dataclass(frozen=True, slots=True)
class RefusedPart:
    """One part of one kind that a sweep could not read, and on what."""

    kind: Annotated[str, Describe("The type the refused part belongs to.")]
    part: ReadingPart
    refusal: Annotated[str, Describe(f"How it was refused, {listed(FAILURES)}; empty when the cause is unknown.")]
    reason: Annotated[str, Describe("HQ's words for the refusal; empty for none.")] = ""
    detail: Annotated[str, Describe("The cause's own text behind the reason; empty for none.")] = ""
    scope: Annotated[
        str, Describe("What it was refused on, such as a zone, a hostname or a machine; empty for all of it.")
    ] = ""
    connection_ref: Annotated[str, Describe("The connection it was refused to; empty for none.")] = ""
    address: Annotated[str, Describe("The machine's address, when it was refused on a machine; else empty.")] = ""

    @property
    def unoffered(self) -> bool:
        """Whether the service does not offer the part there, a plan's or a
        setting's fact that hides nothing, rather than a read that failed."""

        return self.refusal == UNOFFERED

    @property
    def passing(self) -> bool:
        """Whether the next read may answer what this one did not: it failed,
        rather than being refused a permission or not offered."""

        return bool(self.reason) and self.refusal not in (*REFUSALS, UNOFFERED)

    @property
    def missing(self) -> tuple[str, ...]:
        """The permissions to add, when a permission was refused."""

        return self.part.requires if self.refusal == PERMISSION_REFUSAL else ()

    @property
    def said(self) -> str:
        """Why it was not read, in the words the controller reported."""

        return (self.reason or "the read failed").rstrip(".")

    @property
    def phrase(self) -> str:
        """ "<part> not read: missing <permissions>", or why it was not read."""

        if self.missing:
            return f"{self.part.label} not read: missing {', '.join(self.missing)}"
        return f"{self.part.label} not read: {self.said}"

    def covers(self, hostname: str) -> bool:
        """Whether this refusal hides something about ``hostname``."""

        name = normalized_hostname(hostname)
        return not self.scope or name == self.scope or in_zone(name, self.scope)

    def holds(self, addresses: Iterable[str]) -> bool:
        """Whether this refusal is scoped to a machine at one of ``addresses``."""

        return bool(self.address) and self.address in addresses


class StoredPart(TypedDict):
    """A refused part as ``clean_refused_parts`` stores it, the one shape ``refused_parts`` reads."""

    part: str
    refusal: str
    reason: str
    detail: str
    scope: str
    connection_ref: str
    address: NotRequired[str]
    # When what HQ still holds of it was read, for one refused whole
    # (``ProviderInventory.read_of``).
    read_at: NotRequired[str]


STORED = TypeAdapter(list[StoredPart])


def clean_refused_parts(kind: str, reported: Iterable[Mapping[str, Any]] | None) -> list[StoredPart]:
    """The contract's ``RefusedPart``s a controller reported, as stored: the
    parts this kind declares, with bounded text. A part it does not declare is
    dropped."""

    parts = parts_of(kind)
    found: list[StoredPart] = []
    for entry in reported or ():
        if entry["part"] not in parts:
            continue
        cleaned: StoredPart = {
            "part": entry["part"],
            "refusal": entry["refusal"],
            "reason": entry["reason"][:_REASON_LENGTH],
            "detail": entry.get("detail", "")[:_REASON_LENGTH],
            "scope": entry["scope"].strip().lower()[:_SCOPE_LENGTH],
            "connection_ref": entry["connection_ref"][:_REF_LENGTH],
        }
        address = _address(entry.get("address"))
        if address:
            cleaned["address"] = address
        found.append(cleaned)
    return found


def refused_connections(stored: Iterable[StoredPart]) -> dict[str, StoredPart]:
    """Each connection the whole kind was refused to, with its refusal: what
    HQ last read through it still stands, and the failure is no other's."""

    return {
        part["connection_ref"]: part
        for part in stored
        if part["part"] == WHOLE and not part["scope"] and part["connection_ref"]
    }


def _address(value: Any) -> str:
    """An IP address as stored, or "" for anything else."""

    try:
        return str(ip_address(str(value or "").strip()))
    except ValueError:
        return ""


def refused_parts(snapshot: ProviderInventory) -> tuple[RefusedPart, ...]:
    """The parts a stored snapshot says were refused, its column's one read.

    A credential that read the rest of the kind is valid, so its refusal of a
    part it reads itself is a missing permission. A part another provider's
    credential reads keeps its own refusal. A part the kind no longer
    declares is left out. A record its kind's schema refuses is unread too.
    """

    parts = parts_of(snapshot.kind)
    found = []
    if misfits := snapshot.misfits:
        reason = counted(
            misfits, "stored record is not the shape HQ reads", "stored records are not the shape HQ reads"
        )
        found.append(RefusedPart(snapshot.kind, parts[WHOLE], "", reason=reason))
    for entry in STORED.validate_python(snapshot.refused_parts):
        part = parts.get(entry["part"])
        if part is None:
            continue
        refusal = entry["refusal"]
        if refusal == CREDENTIAL_REFUSAL and snapshot.reachable and not part.provider:
            refusal = PERMISSION_REFUSAL
        found.append(
            RefusedPart(
                snapshot.kind,
                part,
                refusal,
                reason=entry["reason"],
                detail=entry["detail"],
                scope=entry["scope"],
                connection_ref=entry["connection_ref"],
                address=entry.get("address", ""),
            )
        )
    return tuple(found)
