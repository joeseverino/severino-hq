"""What a connection's credential lacks, and the one command that replaces it.

HQ holds no credential that can create tokens, so it never mints. It derives
what the credential needs (``control_plane.credential_reads``), what it lacks,
when it expires, and the command an operator runs on their own machine to mint
a replacement into the connection's 1Password item, built from references only
(the task, an account id, ``op://`` references) so no secret can reach it. A
connection its machine keeps has no item to mint into: it is made by hand and
connected again.
"""

import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cache
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from hq.domains.control_plane.connection_kinds import connection_kinds, projections
from hq.domains.control_plane.credential_reads import credential_permissions, permissions_with, reads_alone, without
from hq.domains.control_plane.credential_spec import Extender, Granted, Minter, OperatorTask
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.contract import ObservationRecord
from hq.domains.control_plane.providers import KIND_OF_RECORD
lazy from hq.domains.control_plane.provider_spec import expiry_phrase

from ..answer_clock import reached
from ..findings.steps import ByHand, Do, Why, told
from ..projection import projected
from ..switched_on import EVERY
from ..ui import ended
lazy from ..facts import records_for_connection, snapshots_of
lazy from .credential_sight import sight_by_connection
lazy from .rows import BOOTSTRAP, ITEM_ID, connection_rows, from_vault, store_references
lazy from .setup import CONNECTION_REF, MANAGES_FIELD, connect_command

# How far ahead of expiry a credential is replaced.
RENEWAL_WINDOW = timedelta(days=30)

_ACCOUNT = re.compile(r"^[A-Za-z0-9]{1,64}$")
_TAG = re.compile(r"^tag:[A-Za-z0-9-]{1,64}$")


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


# What a credential's edit in place does, by whether it lacks a permission
# and whether it holds a write HQ does not use.
_EDITS = {
    (True, False): "Add permissions",
    (False, True): "Remove unused writes",
    (True, True): "Fix permissions",
    (False, False): "Add permissions",
}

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
    # Whether its machine keeps it, so the command connects it again there.
    kept: bool = False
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
        return self.expires_at is not None and reached(self.expires_at - RENEWAL_WINDOW)

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and reached(self.expires_at)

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

    def connect(self, said: Mapping[str, str], *, label: str = "Connect it again", keeps_key: bool = True) -> ByHand:
        """The step that gives its machine each setting of ``said`` again,
        which keeps every other. It names the connection, as the command asks
        of whoever changes one."""

        named = {CONNECTION_REF: self.connection_ref, **said}
        command = connect_command(self.provider, named, keeps_key=keeps_key)
        return ByHand(f"{label} on HQ's machine", command, Why.SUDO)

    @property
    def reconnect(self) -> ByHand:
        """The step that gives its machine a new credential, with what is not
        secret of it (a client's ID, a login's name)."""

        settings = connection_kinds()[self.provider].shape.settings
        said = {each.name.lower(): each.name for each in settings if each.item_field and not each.secret}
        return self.connect(said, keeps_key=False)

    @property
    def allow_changes(self) -> ByHand | Do:
        """The step that lets HQ make changes through it."""

        if self.kept:
            return self.connect({MANAGES_FIELD: "yes"}, label="Allow changes")
        return Do(f"Set {MANAGES_FIELD} to 1 on the connection's 1Password item.", label="Allow changes")

    @property
    def steps(self) -> tuple[ByHand | Do, ...]:
        """The step that adds what it lacks to it and takes back the writes HQ
        does not use, else its mint step after each it needs taken first, the
        step by hand alone for one no task mints, or none when there is
        nothing to offer."""

        if not self.needed:
            return ()
        edit, notes = _EDITS[bool(self.missing), bool(self.surplus)], self.gaps
        if self.adds:
            return (told(f"{edit} on your Mac", self.adds, Why.TOUCH_ID, notes),)
        if not self.command and not notes:
            label = edit if self.surplus else "Grant permissions"
            return (Do(self.by_hand, label=label),) if self.by_hand else ()
        adding = f", adding {', '.join(self.missing)}" if self.missing else ""
        made = ended(f"{self.by_hand.removesuffix('.')}{adding}")
        if self.kept:
            return (Do(made, label="Make a new token"), self.reconnect)
        if self.by_hand:
            notes += (f"Or by hand: {made}",)
        title = "Make a new token on your Mac" if self.command else "Make a new token"
        return (
            *(Do(text, label=label) for label, text in self.before),
            told(title, self.command, Why.TOUCH_ID, notes),
        )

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
                record.in_account
                for kind, spec in OBSERVATIONS.items()
                if spec.provider == provider
                for snapshot in snapshots_of(kind)
                for record in snapshot.loaded
                if _ACCOUNT.match(record.in_account)
            }
        )
    )


def _reference(vault: str, item: str, variable: str) -> str:
    return f"op://{vault}/{item}/{projection_field(variable)}"


def _asking(provider: str, *, manages: bool) -> tuple[str, ...]:
    """The flags that have a mint task ask for what a connection needs now."""

    return (*(("--manages",) if manages else ()), *without(provider, manages=manages))


def mint_command(
    minter: Minter, provider: str, store: Mapping[str, str], held: Iterable[str] = (), *, manages: bool
) -> tuple[str, tuple[Prerequisite, ...], tuple[str, ...]]:
    """The operator command, what is set up before it runs as shown, and why
    there is none.

    A missing account or item leaves no command: guessing either would mint a
    credential for the wrong place. A value HQ has not read and the reader
    holds (a bootstrap item's credential, a tag where the credential ``held``
    none) the command reads from the environment, set by a step before it.
    """

    blocking: list[str] = []
    before: list[Prerequisite] = []
    arguments = [*minter.invocation, *_asking(provider, manages=manages)]
    if minter.account_flag:
        accounts = _accounts(provider)
        if len(accounts) == 1:
            arguments += [minter.account_flag, accounts[0]]
        else:
            blocking.append(
                "The account id is not read yet."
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
        tags = sorted({tag for tag in held if _TAG.match(tag)})
        words += [shlex.quote(part) for tag in tags for part in (minter.tag_flag, tag)]
        if not tags:
            variable = f"{minter.task.removeprefix('mint:').upper()}_TAG"
            words += [minter.tag_flag, f'"${variable}"']
            before.append(("Set tag", f"Set {variable} to the tag the devices it adds take, such as tag:server."))
    if blocking:
        return "", (), tuple(blocking)
    command, bootstrap = _bootstrapped(minter, store, words)
    return command, (*bootstrap, *before), ()


def extend_command(
    extender: Extender, provider: str, store: Mapping[str, str], identifier: str, *, manages: bool
) -> str:
    """The operator command that grants a credential what it lacks in place;
    "" for an id HQ would not put in a command, or where the item names no
    bootstrap it could read, so the provider's own step stands instead."""

    if not ITEM_ID.match(identifier):
        return ""
    asked = (*extender.invocation, *_asking(provider, manages=manages), extender.id_flag, identifier, extender.act_flag)
    words = [shlex.quote(part) for part in asked]
    command, before = _bootstrapped(extender, store, words)
    return "" if before else command


def _bootstrapped(
    task: OperatorTask, store: Mapping[str, str], words: Sequence[str]
) -> tuple[str, tuple[Prerequisite, ...]]:
    """``words``, each already shell words, as one command reading ``task``'s
    bootstrap through ``op run`` from the item the store names, or from the
    environment, set by a step before it."""

    bootstrap = BOOTSTRAP.match(store.get("bootstrap", ""))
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
    records: tuple[ObservationRecord, ...] = ()
    surplus: tuple[str, ...] = ()

    @property
    def step(self) -> str:
        return self.granted.step if self.granted else ""

    @property
    def pages(self) -> tuple[tuple[str, str], ...]:
        return self.granted.pages if self.granted else ()


def _ungranted(
    kind: Any,
    row: Any,
    asked: tuple[Any, ...],
    refused: tuple[Any, ...],
    proven: tuple[Any, ...],
) -> _Ungranted:
    """What a credential lacks of ``asked``: what its service ``refused``
    and, where its provider states its grants, what they state it lacks
    (``ConnectionKind.grants``), or, for a grant read without its details,
    what reading them needs, which their absence proves missing; and the
    writes they give beyond what every section of HQ uses, so disabling one
    asks nobody to take back what enabling it would ask for again. A permission a read through it has
    ``proven`` is never lacked, whatever its grants state."""

    grants = kind.grants if kind else None
    if grants is None:
        return _Ungranted(refused)
    records = records_for_connection(grants.record, row.connection_ref)
    shorts = [grants.short(record, asked) for record in records]
    unread = (
        tuple(name for name in OBSERVATIONS[KIND_OF_RECORD[grants.record]].requires if name in asked)
        if None in shorts
        else ()
    )
    lacked = (name for short in shorts for name in short or () if name not in proven)
    missing = tuple(dict.fromkeys((*refused, *unread, *lacked)))
    stated = bool(records) and None not in shorts
    used = permissions_with(EVERY, row.provider, manages=row.manages)
    surplus = tuple(dict.fromkeys(name for record in records for name in grants.surplus(record, used)))
    if not (missing or surplus) or grants.grant is None:
        return _Ungranted(missing, stated=stated, records=records, surplus=surplus)
    registered = records_for_connection(grants.registration, row.connection_ref) if grants.registration else ()
    return _Ungranted(missing, grants.grant(records, registered, missing, surplus), stated, records, surplus)


def _fix(row: Any, sight: Any) -> CredentialFix:
    kind = connection_kinds().get(row.provider)
    minter = kind.minter if kind else None
    permissions = credential_permissions(row.provider, manages=row.manages)
    refused = sight.missing if sight else ()
    ungranted = _ungranted(
        kind,
        row,
        permissions,
        refused if row.manages else reads_alone(refused),
        sight.granted if sight else (),
    )
    fix = CredentialFix(
        kept=row.controller_id not in from_vault(),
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
    grants = kind.grants if kind else None
    extender = grants.extender if grants else None
    ids = {grants.identifier(record) for record in ungranted.records} if grants and extender else set()
    off = fix.missing or fix.surplus
    if extender and off and not (fix.refused or fix.expiring) and len(ids) == 1:
        adds = extend_command(extender, row.provider, store_references(row.store), ids.pop(), manages=row.manages)
        if adds:
            return replace(fix, adds=adds, by_hand="", pages=())
    if kind is None or not (fix.refused or fix.expiring or (off and not ungranted.step)):
        return fix
    if fix.kept:
        return replace(fix, command=fix.reconnect.command, by_hand=kind.create)
    if minter is None:
        return fix
    tags = [tag for record in ungranted.records for tag in grants.tags(record) or ()] if grants else []
    command, before, gaps = mint_command(minter, row.provider, store_references(row.store), tags, manages=row.manages)
    # Where to create it by hand instead: the provider's own declaration says.
    return replace(fix, command=command, before=before, gaps=gaps, by_hand=kind.create)


@projected
def credential_fixes() -> dict[str, CredentialFix]:
    """Each reported connection's credential fix, by connection ref."""

    sights = sight_by_connection()
    return {row.connection_ref: _fix(row, sights.get(row.connection_ref)) for row in connection_rows()}
