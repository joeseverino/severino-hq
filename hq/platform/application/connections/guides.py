"""How to connect each provider, derived from what HQ already declares.

A connection is kept by its machine, as ``hq-host connect`` writes it, or is a
1Password item (docs/Secrets.md, "Connections"). What to create at the provider
and its minting script (``ConnectionKind``), the permissions it is issued with
(``credential_permissions``) and its credential's settings
(``ConnectionShape``) meet once here, for the Connections page and the
reference doc: neither says what the code does not.
"""

import shlex
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

lazy from django.conf import settings

from hq.domains.control_plane.connection_kinds import connection_kinds
from hq.domains.control_plane.credential_reads import credential_permissions, for_sections, without
from hq.domains.control_plane.permissions import Permission
from hq.domains.control_plane.provider_spec import ConnectionKind, ConnectionShape, Setting

from .contracts import ConnectionSpec
lazy from ..labels import prose
lazy from ..page_reads import need
lazy from ..web_addresses import web_url
lazy from .credential_sight import credential_sight

# 1Password's own names for the built-in fields a setting can come from.
# The item's field that lets HQ make changes through a connection, not only read.
MANAGES_FIELD = "manages"
# What names a connection, on its item and to the command.
CONNECTION_REF = "connection_ref"
_BUILT_IN = {"credential": "credential", "password": "password", "username": "username"}


@dataclass(frozen=True, slots=True)
class ItemField:
    """One field on the 1Password item, or one setting ``hq-host connect``
    takes: its name, what to put in it, and why."""

    name: str
    value: str
    note: str = ""
    secret: bool = False


@dataclass(frozen=True, slots=True)
class ProviderSetup:
    provider: str
    label: str
    # "scoped": the provider grants narrow permissions; "coarse": the
    # credential is the whole account.
    credential: str
    create: str
    create_url: str
    # Every permission its reads take, each at its level, but one a change
    # includes, and beside them those only a connection that manages takes.
    permissions: tuple[Permission, ...]
    changes: tuple[Permission, ...]
    # What the credential reaches, where no permission narrows it.
    reaches: str
    guide: tuple[str, str, str] | None
    mint: str
    item_type: str
    fields: tuple[ItemField, ...]
    # What the command that keeps it on a machine takes and asks for.
    settings: tuple[ItemField, ...]
    sees: tuple[str, ...]
    manages: tuple[str, ...]
    # What connecting it gives, in the owner's words (``ConnectionKind.gives``).
    gives: str = ""

    @property
    def item(self) -> str:
        """The item to store it as, said as a phrase: "a Login item"."""

        if self.item_type == "any item type":
            return "an item of any type"
        return f"{'an' if self.item_type[0] in 'AEIOU' else 'a'} {self.item_type} item"

    @property
    def asked(self) -> tuple[tuple[str, tuple[Permission, ...]], ...]:
        """The permissions its credential takes and no others, those that only read apart from those that change."""

        return tuple(
            (heading, names) for heading, names in ((READS, self.permissions), (CHANGES, self.changes)) if names
        )

    @property
    def guide_url(self) -> str:
        return docs_url(*self.guide[1:]) if self.guide else ""

    @property
    def connect(self) -> str:
        """The command that keeps the first connection to it on HQ's machine."""

        return connect_command(self.provider, self._said)

    @property
    def connect_another(self) -> str:
        """The same for one beside those it has, whose name keeps it from replacing them."""

        return connect_command(self.provider, {CONNECTION_REF: "NAME", **self._said})

    @property
    def _said(self) -> dict[str, str]:
        return {setting.name: setting.value for setting in self.settings if setting.value}


def connect_command(provider: str, said: Mapping[str, str], *, keeps_key: bool = False) -> str:
    """The command that keeps a connection to ``provider`` on the machine it
    is run on, saying each setting of ``said``. It asks for the secret, or
    reads a private key from its file, which one that ``keeps_key`` leaves out.
    A name to put a value over (HOST_KEY) is quoted, whatever that value holds."""

    key = not keeps_key and any(setting.names_key for setting in connection_kinds()[provider].shape.settings)
    given = (f"{name}='{value}'" if value.isupper() else f"{name}={shlex.quote(value)}" for name, value in said.items())
    return " ".join(("sudo hq-host connect", provider, *given, *(("< KEY_FILE",) if key else ())))


def docs_url(page: str, anchor: str = "") -> str:
    """One of HQ's own docs, in the source it names; blank when it names none."""

    source = web_url(settings.SEVERINO_HQ_SOURCE)
    return f"{source}/blob/main/docs/{page}" + (f"#{anchor}" if anchor else "") if source else ""


# Where connections are written down.
GUIDE = ("Secrets.md", "connections")


def documentation(spec: ConnectionSpec) -> str:
    """Where a connection family is written down; blank for nowhere."""

    declared = spec.documentation_url
    return docs_url(*declared) if isinstance(declared, tuple) else declared


def setups(exclude: frozenset[str] = frozenset()) -> tuple[ProviderSetup, ...]:
    """Every provider HQ can connect to, but those in ``exclude``, in the order
    to connect them: what the dashboard reads first, then what the most pages
    read (``page_reads.need``), then by name."""

    sight = {found.provider: found for found in credential_sight(inventory={})}
    needed = need()

    def order(setup: ProviderSetup) -> tuple[bool, int, str]:
        dashboard, pages = needed.get(setup.provider, (False, 0))
        return (not dashboard, -pages, setup.label)

    return tuple(
        sorted(
            (_setup(provider, sight.get(provider)) for provider in connection_kinds() if provider not in exclude),
            key=order,
        )
    )


def _setup(provider: str, sight) -> ProviderSetup:
    kind = connection_kinds()[provider]
    minter = kind.minter
    asked = credential_permissions(provider, manages=True) if kind.credential == "scoped" else ()
    changes = tuple(name for name in asked if not name.reads(name.api))
    included = {name.reading for name in changes}
    return ProviderSetup(
        provider=provider,
        label=kind.label,
        credential=kind.credential,
        create=kind.create,
        create_url=kind.create_url,
        permissions=tuple(name for name in asked if name not in included and name not in changes),
        changes=changes,
        reaches=_reaches(kind) if kind.credential == "coarse" else kind.shape.reaches,
        guide=kind.shape.guide,
        mint=shlex.join((*minter.invocation, *without(provider, manages=True))) if minter else "",
        item_type=_item_type(kind.shape),
        fields=_fields(provider, kind),
        settings=_settings(provider, kind),
        sees=tuple(dict.fromkeys(seen.label for seen in sight.sights)) if sight else (),
        manages=sight.manages if sight else (),
        gives=kind.gives,
    )


def _reaches(kind: ConnectionKind) -> str:
    return kind.shape.reaches or "Reaches the whole account."


def _item_type(shape: ConnectionShape) -> str:
    """The 1Password item type whose built-in fields the shape reads."""

    built_in = {setting.item_field for setting in shape.settings if setting.item_field}
    if "credential" in built_in:
        return "API Credential"
    if built_in & {"username", "password"}:
        return "Login"
    return "any item type"


def _fields(provider: str, kind: ConnectionKind) -> tuple[ItemField, ...]:
    """The item's fields: the two that make it a connection, the
    credential's, and the one that lets HQ make changes."""

    return (
        ItemField(CONNECTION_REF, provider.replace("_", "-"), "Unique among connections."),
        ItemField("provider", provider, ""),
        *(_field(setting, kind) for setting in kind.shape.settings),
        ItemField(MANAGES_FIELD, "1", _changes(kind)),
    )


def _changes(kind: ConnectionKind) -> str:
    """What letting HQ make changes through a connection does."""

    return f"{kind.shape.manages} Lets HQ make changes."


def _holds(setting: Setting, kind: ConnectionKind) -> str:
    """What a setting holds: its shape's words, or its provider's for an address each connection states."""

    return setting.holds or ("" if setting.name != "URL" or kind.address else kind.address_is)


def _settings(provider: str, kind: ConnectionKind) -> tuple[ItemField, ...]:
    """What ``hq-host connect`` takes for ``provider``, by the names it takes
    them by: each it requires holding its own name to put a value over, and
    each it asks for or can do without holding none."""

    found = []
    for setting in kind.stated:
        name, said = setting.name.lower(), _holds(setting, kind)
        if setting.names_key:
            found.append(ItemField("KEY_FILE", "", "The file holding the private key, which has no passphrase.", True))
            continue
        if setting.secret:
            how = (
                "Optional. To add it, run the command again without < KEY_FILE."
                if setting.optional
                else "Typed when asked. Not shown."
            )
            found.append(ItemField(name, "", prose(said, how), True))
            continue
        if setting.optional:
            said = prose(said, "Optional.")
        found.append(ItemField(name, "" if setting.optional else setting.name, said))
    named = f"Optional. Its name in HQ, {provider} by default. Give a second one its own name."
    return (*found, ItemField(CONNECTION_REF, "", named), ItemField(f"{MANAGES_FIELD}=yes", "", _changes(kind)))


def _field(setting: Setting, kind: ConnectionKind) -> ItemField:
    optional = "Optional." if setting.optional else ""
    if setting.item_field:
        name = _BUILT_IN.get(setting.item_field, setting.item_field)
        return ItemField(name, "", optional, setting.secret)
    value = kind.address if setting.name == "URL" else ""
    return ItemField(setting.label or "website", value, prose(_holds(setting, kind), optional), setting.secret)


# What each half of a credential's permissions is for, as the page and the reference head it.
READS = "Only to read:"
CHANGES = f"To let HQ make changes ({MANAGES_FIELD}=yes). Without that, read access is enough:"


REFERENCE_HEADER = f"""# Connections

What to create for each service HQ connects to, in the order to connect them,
and how to give HQ its credential. The Connections page shows the same, for each
one not yet connected. Written by `mise run fix` from what HQ expects of each.

A host keeps its connections itself, given to it by the command shown for each,
or reads them from a 1Password vault where its `host.json` names `connect`
([Secrets](Secrets.md#connections)). Each table names a setting as the command
takes it and as the vault's item holds it. Every connection also takes these:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `{CONNECTION_REF}` | `{CONNECTION_REF}` | Its name in HQ, unique among connections. The command uses the provider's unless given one, so a second connection needs it. |
| | `provider` | The name after `connect` in its command. |
| `{MANAGES_FIELD}=yes` | `{MANAGES_FIELD}`, set to `1` | Lets HQ make changes. Optional, except where a table says it is needed. |

Some permissions serve only one of HQ's optional sections, named beside them.
HQ asks for each while that section is enabled.
"""


def reference_markdown() -> str:
    """docs/Connections.md: every provider's setup, as the page shows it."""

    return REFERENCE_HEADER + "".join(_reference_section(setup) for setup in setups())


def _only_for(provider: str, name: Permission) -> str:
    """The section ``name`` is asked for, and what is enough without it."""

    group = for_sections(provider, manages=True).get(name)
    if group is None:
        return ""
    return f" for {group}" + (f"; without it, `{name.reading}`" if name.reading not in (None, name) else "")


def _reference_rows(setup: ProviderSetup) -> Iterator[tuple[str, str, str]]:
    """Each setting by the command's name for it and by its item's field, blank
    where one of them does not take it, and what it is. What every connection
    takes is the header's to say, but a ``manages`` one of them needs."""

    kind = connection_kinds()[setup.provider]
    noted = {each.name: each.note for each in setup.settings}
    for setting in kind.shape.settings:
        name, field = setting.name.lower(), _field(setting, kind)
        if name in noted:
            yield name, field.name, noted[name]
            continue
        if setting.names_key:
            yield "KEY_FILE", "", noted["KEY_FILE"]
        yield "", field.name, f"`{field.value}`" if field.value else field.note
    if kind.shape.manages != "Optional.":
        yield f"{MANAGES_FIELD}=yes", MANAGES_FIELD, kind.shape.manages


def _reference_section(setup: ProviderSetup) -> str:
    lines = ["", f"## {setup.label}", "", setup.gives, "", f"{setup.create} [Setup page]({setup.create_url})", ""]
    if setup.asked:
        lines += ["Give it these permissions, and no others.", ""]
    for heading, names in setup.asked:
        lines += [heading, "", *(f"- `{name}`{_only_for(setup.provider, name)}" for name in names), ""]
    if setup.reaches:
        lines += [setup.reaches, ""]
    if setup.guide:
        label, page, section = setup.guide
        lines += [f"[{label}]({page}#{section})", ""]
    lines += ["```sh", setup.connect, "```", "", f"In the 1Password vault, as {setup.item}:", ""]
    lines += ["| Setting | 1Password field | What it is |", "| --- | --- | --- |"]
    lines += [
        "| " + " | ".join((*(f"`{name}`" if name else "" for name in names), note)) + " |"
        for *names, note in _reference_rows(setup)
    ]
    if setup.mint:
        lines += [
            "",
            f"`{setup.mint}` issues one to read into that item, and with `--manages` one that also makes changes.",
        ]
    return "\n".join(lines) + "\n"
