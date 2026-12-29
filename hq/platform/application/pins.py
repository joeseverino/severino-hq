"""What an operator wants at the top, and nothing else about it.

A pin is an ordering preference, so it is read as a set of keys and applied
where things are listed. It never reaches a spec, a generation or the
controller: the world does not change because somebody starred a domain.
"""

from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypedDict

from django.core.exceptions import ValidationError
from django.db import transaction
from pydantic import Field
lazy from django.db.models import Max

from hq.domains.control_plane.names import normalized_hostname
from hq.platform.core.audit import record_operation
from hq.platform.core.models import Pin

from .command_fields import Choices, Describe
from .projection import read_once
from .security import Principal, person
lazy from .outward_links import offered_links

# What a pin is called on a page, wherever one is set or listed.
FAVORITE = "favorite"
FAVORITES = "favorites"

DOMAIN = "domain"
# A service, kept at the top of the list that shows every hostname HQ knows.
# Most of that list is infrastructure an operator reads once a quarter, and
# mixing the handful they open daily into it makes the page a search rather
# than a dashboard.
SERVICE = "service"
# A link on the dashboard's outward panel. Everything HQ can reach is offered
# there and most of it is not what an operator wants a shortcut to, so the panel
# shows what has been chosen and falls back to everything when nothing has.
DASHBOARD_LINK = "dashboard_link"
KINDS = (DOMAIN, SERVICE, DASHBOARD_LINK)
_KIND_NAMES = {DOMAIN: "Domain", SERVICE: "Service", DASHBOARD_LINK: "Dashboard link"}
# The type of thing a pin is of, which a command refuses any other value for.
_KIND = Annotated[str, Choices((kind, _KIND_NAMES[kind]) for kind in KINDS), Field(title="Type")]
# A key as long as its pin's column holds.
_KEY_LENGTH = Pin._meta.get_field("target_key").max_length
_KEY = Field(max_length=_KEY_LENGTH)
# A key with something in it: a blank one names nothing to pin.
_NAMED = Field(pattern=r"\S", max_length=_KEY_LENGTH)

# The capabilities a person keeps their pins through.
PIN = "pin.toggle"
MOVE = "pin.move"
CHOOSE = "pin.choose"
AUDIT_LABEL = "Pin"


@dataclass(frozen=True, slots=True)
class PinCommand:
    kind: Annotated[_KIND, Describe(api="What type of thing to pin.")]
    key: Annotated[str, _NAMED, Describe(api="The one to pin or unpin.")]


@dataclass(frozen=True, slots=True)
class MoveCommand:
    kind: Annotated[_KIND, Describe(api="What type of pin to move.")]
    key: Annotated[str, _NAMED, Describe(api="Which pin.")]
    up: Annotated[bool, Describe("Off moves it down.", api="Move it up.")] = False


@dataclass(frozen=True, slots=True)
class ChooseCommand:
    kind: Annotated[_KIND, Describe(api="What type of pins to set.")]
    keys: Annotated[
        list[Annotated[str, _KEY]], Field(title="Pinned"), Describe(api="Every pin of that type, in order.")
    ] = field(default_factory=list)


def _key(target_kind: str, key: Any) -> str:
    """A pin's key in its one spelling: a domain or a service as its DNS name."""

    return normalized_hostname(key) if target_kind in (DOMAIN, SERVICE) else str(key).strip().lower()


def ordered(user, target_kind: str) -> tuple[str, ...]:
    """Pinned keys in the order the operator put them, lowercased.

    A tuple rather than a set, because the order is the answer. `pinned` stays
    a set for the far more common question of whether one key is in there.
    """

    if user is None or not user.is_authenticated:
        return ()
    return read_once(
        f"pins:{user.pk}:{target_kind}",
        lambda: tuple(
            key.lower()
            for key in Pin.objects.filter(user=user, target_kind=target_kind).values_list("target_key", flat=True)
        ),
    )


def pinned(user, target_kind: str) -> frozenset[str]:
    """Keys this operator has pinned, derived from the canonical ordered read."""

    return frozenset(ordered(user, target_kind))


def outward_links(user=None) -> tuple[list[dict[str, str]], bool]:
    """Everything HQ can open, and whether the operator has chosen a subset.

    Chosen rather than configured: which of these is worth a shortcut is a
    preference, and a preference belongs with the operator rather than in the
    deployment's environment. Nothing chosen means everything, because a panel
    that starts empty teaches nobody that it can be filled.
    """

    offered = offered_links()
    chosen = pinned(user, DASHBOARD_LINK)
    if not chosen:
        return offered, False
    return [item for item in offered if item["href"].lower() in chosen] or offered, True


def link_choices(user=None) -> list[tuple[dict[str, str], bool]]:
    """Every outward link, each with whether it has been chosen.

    The same list the panel shows, so the chooser cannot offer something the
    panel would not render or miss something it would.
    """

    chosen = pinned(user, DASHBOARD_LINK)
    offered = offered_links()
    return [(item, item["href"].lower() in chosen) for item in offered]


def toggle(user, target_kind: str, target_key: str) -> bool:
    """Pin or unpin, returning whether it is pinned afterwards.

    A new pin lands at the end. Anywhere else and pinning something would
    silently move everything the operator had already arranged.
    """

    key = _key(target_kind, target_key)
    if not key:
        return False
    existing = Pin.objects.filter(user=user, target_kind=target_kind, target_key=key)
    if existing.exists():
        existing.delete()
        return False
    Pin.objects.create(
        user=user,
        target_kind=target_kind,
        target_key=key,
        position=_next_position(user, target_kind),
    )
    return True


def _next_position(user, target_kind: str) -> int:
    highest = Pin.objects.filter(user=user, target_kind=target_kind).aggregate(highest=Max("position"))["highest"]
    return 0 if highest is None else highest + 1


def move(user, target_kind: str, target_key: str, delta: int) -> None:
    """Swap one pin with its neighbor, ``delta`` -1 for up and 1 for down."""

    keys = list(ordered(user, target_kind))
    key = _key(target_kind, target_key)
    if key not in keys:
        return
    index = keys.index(key)
    swap = index + delta
    if not 0 <= swap < len(keys):
        return
    keys[index], keys[swap] = keys[swap], keys[index]
    reorder(user, target_kind, keys)


def reorder(user, target_kind: str, keys) -> None:
    """Renumber the pins of one kind into the given order.

    Only keys already pinned are honored: an order is a statement about what
    is pinned, and letting it create pins would make reordering a way to pin
    things without meaning to.
    """

    known = set(ordered(user, target_kind))
    wanted = [key for key in (_key(target_kind, item) for item in keys) if key in known]
    rows = {row.target_key.lower(): row for row in Pin.objects.filter(user=user, target_kind=target_kind)}
    changed = []
    for position, key in enumerate(wanted):
        row = rows.get(key)
        if row is not None and row.position != position:
            row.position = position
            changed.append(row)
    if changed:
        Pin.objects.bulk_update(changed, ["position"])


def replace(user, target_kind: str, keys) -> None:
    """Set exactly which keys are pinned for one kind.

    A chooser answers with the whole set, so applying it as toggles would depend
    on what was already stored and drift the moment two tabs disagree.
    """

    wanted = {_key(target_kind, key) for key in keys} - {""}
    Pin.objects.filter(user=user, target_kind=target_kind).exclude(target_key__in=wanted).delete()
    existing = pinned(user, target_kind)
    start = _next_position(user, target_kind)
    Pin.objects.bulk_create(
        Pin(user=user, target_kind=target_kind, target_key=key, position=start + offset)
        for offset, key in enumerate(sorted(wanted - existing))
    )


def follow(name: str, to: str) -> None:
    """Everyone's pins of the service ``name``, and of its site on their
    dashboard, are of ``to`` from now on, in the place they had."""

    for kind, key in ((SERVICE, "{}"), (DASHBOARD_LINK, "https://{}")):
        there = Pin.objects.filter(target_kind=kind, target_key=key.format(to))
        pins = Pin.objects.filter(target_kind=kind, target_key=key.format(name))
        pins.exclude(user__in=there.values("user")).update(target_key=key.format(to))


def _audit(user, message: str, **metadata: Any) -> None:
    record_operation(AUDIT_LABEL, message, metadata=metadata, user=user)


@transaction.atomic
def pin(command: PinCommand, *, principal: Principal) -> PinToggled:
    """Pin or unpin one thing for the person asking: the ``pin.toggle`` capability."""

    kind, key = command.kind, command.key
    user = person(principal)
    pinned_now = toggle(user, kind, key)
    _audit(user, "Pinned." if pinned_now else "Unpinned.", kind=kind, key=key, pinned=pinned_now)
    return {"ok": True, "kind": kind, "key": key, "pinned": pinned_now}


@transaction.atomic
def move_pin(command: MoveCommand, *, principal: Principal) -> PinsChanged:
    """Move one of the person's pins past its neighbor: the ``pin.move`` capability."""

    kind, key = command.kind, command.key
    user = person(principal)
    move(user, kind, key, -1 if command.up else 1)
    _audit(user, "Moved a pin.", kind=kind, key=key, up=command.up)
    return {"ok": True, "kind": kind}


type PinKind = Annotated[str, Describe("The type of thing whose pins changed, such as `project`.")]


class PinsChanged(TypedDict):
    """Which type of thing the call changed your pins of."""

    ok: Literal[True]
    kind: PinKind


class PinToggled(PinsChanged):
    """One thing pinned or unpinned for the person."""

    key: Annotated[str, Describe("The thing pinned or unpinned, by its key.")]
    pinned: Annotated[bool, Describe("Whether it is pinned now.")]


@transaction.atomic
def choose(command: ChooseCommand, *, principal: Principal) -> PinsChanged:
    """Set exactly which things of a kind the person pins: the ``pin.choose`` capability."""

    kind = command.kind
    user = person(principal)
    if kind == DASHBOARD_LINK:
        # The dashboard shows only links it offers, so a key it never offered
        # would be stored as a shortcut to nothing.
        offered = {item["href"].lower() for item in offered_links()}
        if unknown := sorted({_key(kind, key) for key in command.keys} - {""} - offered):
            raise ValidationError(
                {"keys": ValidationError(f"Not a link HQ offers: {', '.join(unknown)}.", code="invalid_choice")}
            )
    replace(user, kind, command.keys)
    _audit(user, "Chose what to pin.", kind=kind, count=len(command.keys))
    return {"ok": True, "kind": kind}
