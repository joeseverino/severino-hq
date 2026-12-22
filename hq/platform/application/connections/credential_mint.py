"""What a connection's credential lacks, and the one command that replaces it.

HQ holds no credential that can create tokens, so it never mints. It derives
what the credential needs (``control_plane.credential_reads``), what it lacks,
when it expires, and the command an operator runs on their own machine to mint
a replacement into the connection's 1Password item, built from references only
(the task, an account id, ``op://`` references) so no secret can reach it.
"""

import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cache
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from hq.domains.control_plane.connection_kinds import CONNECTION_KINDS, projections
from hq.domains.control_plane.credential_reads import credential_permissions
from hq.domains.control_plane.credential_spec import Extender, Granted, Minter, OperatorTask
from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.provider_spec import expiry_phrase

from ..findings.steps import ByHand, Do, Why, told
from ..moments import moment
from ..projection import projected
from ..ui import ended
lazy from ..facts import records_for_connection, snapshots_of
lazy from .credential_sight import sight_by_connection
lazy from .rows import connection_rows

# How far ahead of expiry a credential is replaced.
RENEWAL_WINDOW = timedelta(days=30)

_ITEM_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NAME = re.compile(r"^[^\x00-\x1f\x7f/]{1,200}$")
_BOOTSTRAP = re.compile(r"^op://([^\x00-\x1f\x7f/]{1,200})/([^\x00-\x1f\x7f/]{1,200})$")
_ACCOUNT = re.compile(r"^[A-Za-z0-9]{1,64}$")
_TAG = re.compile(r"^tag:[A-Za-z0-9-]{1,64}$")


def store_references(raw: Any) -> dict[str, str]:
    """The ``vault``, ``item`` and ``bootstrap`` references a controller reported.

    Anything else is dropped, and so is a value that is not a reference: this
    field carries names, never values.
    """

    if not isinstance(raw, Mapping):
        return {}
    vault = str(raw.get("vault") or "").strip()
    item = str(raw.get("item") or "").strip()
    bootstrap = str(raw.get("bootstrap") or "").strip()
    found: dict[str, str] = {}
    if _NAME.match(vault) and _ITEM_ID.match(item):
        found.update(vault=vault, item=item)
    match = _BOOTSTRAP.match(bootstrap)
    # A bootstrap the controller's own vault holds is one the controller reads.
    # 1Password resolves a vault name without regard to case.
    if match and match.group(1).strip().casefold() != vault.casefold():
        found["bootstrap"] = bootstrap
    return found


def parse_expiry(raw: Any) -> datetime | None:
    """A reported expiry as an aware datetime, or None."""

    return moment(raw, naive="refuse")


@cache
def _projections() -> dict[str, dict[str, Any]]:
    return projections()


@cache
def projection_field(variable: str) -> str:
    """The item field a projection variable is rendered from, the same in every
    projection that has it."""

    fields = {
        entry.get("id") or entry.get("label")
        for projection in _projections().values()
        for name, entry in projection.items()
        if name == variable and entry.get("source") == "field"
    }
    if len(fields) != 1:
        raise ImproperlyConfigured(
            f"{variable} is rendered from {len(fields)} different fields; a stored credential needs exactly one."
        )
    return fields.pop()


# The variable a connection's address is rendered into.
ADDRESS_VARIABLE = "URL"


@cache
def address_fields() -> str:
    """Where a connection item holds its address, in words, from the projections:
    the field it is rendered from, or the item's own URL, naming the projections
    when they differ."""

    sources: dict[str, list[str]] = {}
    for name, projection in sorted(_projections().items()):
        entry = projection.get(ADDRESS_VARIABLE)
        if not entry:
            continue
        if entry.get("source") == "field":
            where = f"its {projection_field(ADDRESS_VARIABLE)} field"
        else:
            where = "its first URL" if not entry.get("index") else "one of its URLs"
        sources.setdefault(where, []).append(name)
    if len(sources) == 1:
        return next(iter(sources))
    return " or ".join(f"{where} ({', '.join(names)} items)" for where, names in sources.items())


# A step a command needs taken first, as its label and its sentence.
type Prerequisite = tuple[str, str]


@dataclass(frozen=True, slots=True)
class CredentialFix:
    """One connection's credential: what it lacks, and how it is replaced."""

    connection_ref: str
    provider: str
    # Permissions the provider refused while the credential itself is valid.
    missing: tuple[str, ...] = ()
    # What those permissions would let HQ see.
    unseen: tuple[str, ...] = ()
    # The provider's words when it refused the credential outright.
    refused: str = ""
    expires_at: datetime | None = None
    # Every permission the replacement is minted with.
    permissions: tuple[str, ...] = ()
    # The operator command, or "" when a part of it is not known yet.
    command: str = ""
    # What the reader sets up before the command runs as shown, each its
    # label and its sentence (``Prerequisite``).
    before: tuple[Prerequisite, ...] = ()
    # The operator command that adds what it is missing to the credential it has.
    adds: str = ""
    # Why there is no command, each as a sentence.
    gaps: tuple[str, ...] = ()
    by_hand: str = ""
    # The provider's pages its step by hand is taken on, each its words and address.
    pages: tuple[tuple[str, str], ...] = ()
    # Whether the provider states every permission the credential holds (its grants' records).
    stated: bool = False
    # Each write permission its grants give that HQ does not ask for, as the provider names it.
    surplus: tuple[str, ...] = ()

    @property
    def expiring(self) -> bool:
        return self.expires_at is not None and self.expires_at - timezone.now() <= RENEWAL_WINDOW

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= timezone.now()

    @property
    def needed(self) -> bool:
        return bool(self.missing or self.surplus or self.refused or self.expiring)

    @property
    def held(self) -> tuple[str, ...] | None:
        """Each permission it is issued with that its provider states it holds,
        or None where nothing states them."""

        return tuple(name for name in self.permissions if name not in self.missing) if self.stated else None

    @property
    def expiry(self) -> str:
        return expiry_phrase(self.expires_at) if self.expires_at else ""

    @property
    def steps(self) -> tuple[Any, ...]:
        return fix_steps(self)

    @property
    def words(self) -> str:
        """What the fix says on one line: the permissions it lacks, else its
        steps; "" when it has nothing to say, so nothing draws it."""

        return ", ".join(self.missing or tuple(step.label for step in self.steps))


def _accounts(provider: str) -> tuple[str, ...]:
    """Every account id the provider's readings name."""

    return tuple(
        sorted(
            {
                str(record.get("account_id"))
                for kind, spec in OBSERVATIONS.items()
                if spec.provider == provider
                for snapshot in snapshots_of(kind)
                for record in snapshot.records or ()
                if isinstance(record, dict) and _ACCOUNT.match(str(record.get("account_id") or ""))
            }
        )
    )


def _reference(vault: str, item: str, variable: str) -> str:
    return f"op://{vault}/{item}/{projection_field(variable)}"


def mint_command(
    minter: Minter, provider: str, store: Mapping[str, str], held: Sequence[Mapping[str, Any]] = ()
) -> tuple[str, tuple[Prerequisite, ...], tuple[str, ...]]:
    """The operator command, what is set up before it runs as shown, and why
    there is none.

    A missing account or item leaves no command: guessing either would mint a
    credential for the wrong place. A value HQ has not read and the reader
    holds (a bootstrap item's credential, the tag a credential ``held`` names
    none of) the command reads from the environment, set by a step before it.
    """

    blocking: list[str] = []
    before: list[Prerequisite] = []
    arguments = list(minter.invocation)
    if minter.account_flag:
        accounts = _accounts(provider)
        if len(accounts) == 1:
            arguments += [minter.account_flag, accounts[0]]
        else:
            blocking.append(
                "HQ has not read the account id yet."
                if not accounts
                else f"HQ has read {len(accounts)} accounts and cannot tell which one this is."
            )
    vault, item = store.get("vault", ""), store.get("item", "")
    if vault and item:
        for flag, variable in minter.stores:
            arguments += [flag, _reference(vault, item, variable)]
    else:
        blocking.append("The controller has not reported which 1Password item holds this token. Update the controller.")
    words = [shlex.quote(part) for part in arguments]
    if minter.tag_flag:
        tags = sorted({str(tag) for record in held for tag in record.get("tags") or () if _TAG.match(str(tag))})
        words += [shlex.quote(part) for tag in tags for part in (minter.tag_flag, tag)]
        if not tags:
            variable = f"{minter.task.removeprefix('mint:').upper()}_TAG"
            words += [minter.tag_flag, f'"${variable}"']
            before.append(("Set tag", f"Set {variable} to the tag the devices it adds take, such as tag:server."))
    if blocking:
        return "", (), tuple(blocking)
    command, bootstrap = _bootstrapped(minter, store, words)
    return command, (*bootstrap, *before), ()


def extend_command(extender: Extender, store: Mapping[str, str], identifier: str) -> str:
    """The operator command that grants a credential what it lacks in place;
    "" for an id HQ would not put in a command, or where the item names no
    bootstrap it could read, so the provider's own step stands instead."""

    if not _ITEM_ID.match(identifier):
        return ""
    words = [shlex.quote(part) for part in (*extender.invocation, extender.id_flag, identifier, extender.act_flag)]
    command, before = _bootstrapped(extender, store, words)
    return "" if before else command


def _bootstrapped(
    task: OperatorTask, store: Mapping[str, str], words: Sequence[str]
) -> tuple[str, tuple[Prerequisite, ...]]:
    """``words``, each already shell words, as one command reading ``task``'s
    bootstrap through ``op run`` from the item the store names, or from the
    environment, set by a step before it."""

    bootstrap = _BOOTSTRAP.match(store.get("bootstrap", ""))
    line = " ".join(words)
    if bootstrap:
        prefix = [
            f"{name}={shlex.quote(_reference(bootstrap[1], bootstrap[2], variable))}"
            for name, variable in task.bootstrap
        ]
        return " ".join([*prefix, "op", "run", "--", line]), ()
    names = " and ".join(name for name, _ in task.bootstrap)
    step = (
        f"Set {names} to the credential that makes this one, or add a bootstrap field to the connection's "
        "1Password item with the 1Password reference of the item that holds them."
    )
    return line, (("Set bootstrap", step),)


@dataclass(frozen=True, slots=True)
class _Ungranted:
    """What a credential lacks, the provider's step that grants it, and the grants read."""

    missing: tuple[Any, ...] = ()
    granted: Granted | None = None
    # Whether every grant read states what it grants.
    stated: bool = False
    records: tuple[Mapping[str, Any], ...] = ()
    surplus: tuple[str, ...] = ()

    @property
    def step(self) -> str:
        return self.granted.step if self.granted else ""

    @property
    def pages(self) -> tuple[tuple[str, str], ...]:
        return self.granted.pages if self.granted else ()


def _ungranted(
    kind: Any, connection_ref: str, asked: tuple[Any, ...], refused: tuple[Any, ...], proven: tuple[Any, ...]
) -> _Ungranted:
    """What a credential lacks of ``asked``: what its service ``refused``
    and, where its provider states its grants, what they state it lacks
    (``ConnectionKind.grants``), or, for a grant read without its details,
    what reading them needs, which their absence proves missing; and the
    writes they give beyond ``asked``. A permission a read through it has
    ``proven`` is never lacked, whatever its grants state."""

    grants = kind.grants if kind else None
    if grants is None:
        return _Ungranted(refused)
    records = tuple(records_for_connection(grants.kind, connection_ref))
    shorts = [grants.short(record, asked) for record in records]
    unread = tuple(name for name in OBSERVATIONS[grants.kind].requires if name in asked) if None in shorts else ()
    lacked = (name for short in shorts for name in short or () if name not in proven)
    missing = tuple(dict.fromkeys((*refused, *unread, *lacked)))
    stated = bool(records) and None not in shorts
    surplus = tuple(dict.fromkeys(name for record in records for name in grants.surplus(record, asked)))
    if not (missing or surplus) or grants.grant is None:
        return _Ungranted(missing, stated=stated, records=records, surplus=surplus)
    registered = tuple(records_for_connection(grants.registration, connection_ref)) if grants.registration else ()
    return _Ungranted(missing, grants.grant(records, registered, missing, surplus), stated, records, surplus)


def _fix(row: Any, sight: Any) -> CredentialFix:
    kind = CONNECTION_KINDS.get(row.provider)
    minter = kind.minter if kind else None
    permissions = credential_permissions(row.provider)
    ungranted = _ungranted(
        kind, row.connection_ref, permissions, sight.missing if sight else (), sight.granted if sight else ()
    )
    fix = CredentialFix(
        connection_ref=row.connection_ref,
        provider=row.provider,
        missing=ungranted.missing,
        unseen=sight.unseen if sight else (),
        refused=sight.credential_refusal if sight else "",
        expires_at=row.expires_at,
        permissions=permissions,
        by_hand=ungranted.step,
        pages=ungranted.pages,
        stated=ungranted.stated,
        surplus=ungranted.surplus,
    )
    # A permission its provider grants on the credential it has is added
    # there, and a write HQ does not use taken back, by its task where one
    # edits it; only a credential refused or expiring, or one whose provider
    # edits nothing in place, is minted anew.
    extender = kind.grants.extender if kind and kind.grants else None
    ids = {str(record.get("id") or "") for record in ungranted.records}
    off = fix.missing or fix.surplus
    if extender and off and not (fix.refused or fix.expiring) and len(ids) == 1:
        adds = extend_command(extender, store_references(row.store), ids.pop())
        if adds:
            return replace(fix, adds=adds, by_hand="", pages=())
    if kind is None or minter is None or not (fix.refused or fix.expiring or (off and not ungranted.step)):
        return fix
    command, before, gaps = mint_command(minter, row.provider, store_references(row.store), ungranted.records)
    # Where to create it by hand instead: the provider's own declaration says.
    return replace(fix, command=command, before=before, gaps=gaps, by_hand=kind.create)


@projected
def credential_fixes() -> dict[str, CredentialFix]:
    """Each reported connection's credential fix, by connection ref."""

    sights, _ = sight_by_connection()
    return {row.connection_ref: _fix(row, sights.get(row.connection_ref)) for row in connection_rows()}


# What a credential's edit in place does, by whether it lacks a permission
# and whether it holds a write HQ does not use.
_EDITS = {
    (True, False): "Add permissions",
    (False, True): "Remove unused writes",
    (True, True): "Fix permissions",
    (False, False): "Add permissions",
}


def operator_steps(
    command: str,
    notes: tuple[str, ...],
    by_hand: str,
    missing: tuple[str, ...],
    adds: str = "",
    surplus: tuple[str, ...] = (),
    before: tuple[Prerequisite, ...] = (),
) -> tuple[ByHand | Do, ...]:
    """The step that adds what one credential lacks to it and takes back the
    writes HQ does not use, else its mint step after each it needs taken
    first, the step by hand alone for one no task mints, or none when there
    is nothing to offer. ``notes`` say why there is no command, so they are
    never said beside one."""

    edit = _EDITS[bool(missing), bool(surplus)]
    if adds:
        return (told(f"{edit} on your Mac", adds, Why.TOUCH_ID, notes),)
    if not command and not notes:
        return (Do(by_hand, label=edit if surplus else "Grant permissions"),) if by_hand else ()
    if by_hand:
        notes += (
            ended(f"Or by hand: {by_hand.removesuffix('.')}" + (f", adding {', '.join(missing)}" if missing else "")),
        )
    first = tuple(Do(text, label=label) for label, text in before)
    return (
        *first,
        told("Make a new token on your Mac" if command else "Make a new token", command, Why.TOUCH_ID, notes),
    )


def fix_steps(fix: Any) -> tuple[ByHand | Do, ...]:
    """The mint step a ``CredentialFix`` offers, for a page that holds the fix."""

    if fix is None or not fix.needed:
        return ()
    return operator_steps(fix.command, fix.gaps, fix.by_hand, fix.missing, fix.adds, fix.surplus, fix.before)
