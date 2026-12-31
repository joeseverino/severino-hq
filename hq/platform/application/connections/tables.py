"""What the connection page says: who asks, the link, the path to HQ, HQ's
standard, the addresses on each side and the headers each way."""

from typing import Any

from ..action_links import Press
from ..asks import FAILED
from ..github_account import CONNECT, DISCONNECT, PROVIDER, Connected
from ..labels import Listed
from ..page_body import Asked, Body, Checks, Empty, Notice, Part, Section, Way
from ..page_reads import Remedy, here
from ..pages import PageAction
from ..pieces import Partial
from ..security_checks import guide
from ..tables import Cell, DataTable, Fact, Field, Piece, Row
from .guides import docs_url


def addresses(label: str, found: Any, side: str, *, known: bool) -> DataTable:
    """Each address on ``side`` (``yours`` or ``hq``) and its network, with
    where HQ knows it from where it is ``known``."""

    columns = (
        Field("Address", kind="identifier", value=lambda address: Cell(address.value, readout=True)),
        Field("Network", kind="status", value=lambda address: Cell.toned(address.label, address.tone)),
        *((Field("Known from", value=lambda address: Cell(address.source)),) if known else ()),
    )
    return DataTable.of(label, columns, found, data={"addresses": side})


def _header(header: Any) -> Cell:
    return Cell(f"{header.name}: {header.value}", readout=True)


def headers_read(path: Any) -> DataTable:
    """The headers HQ read, and what each is read for."""

    columns = (
        Field("Header", value=_header),
        Field("HQ", kind="status", value=lambda header: Cell.state(header.state)),
        Field("For", drop=1, value=lambda header: Cell(header.purpose, role="prose")),
    )
    used = (header for header in path.headers if header.used)
    return DataTable.of("Headers HQ read", columns, used, data={"request-headers": "read"})


def headers_unread(path: Any) -> DataTable:
    """The headers HQ declined or ignored, and why."""

    columns = (
        Field("Header", value=_header),
        Field("HQ", kind="status", drop=2, value=lambda header: Cell.state(header.state)),
        Field("Reason", drop=1, value=lambda header: Cell(header.declined, role="prose")),
    )
    return DataTable.of("Unread headers", columns, path.unread_headers, data={"request-headers": "unread"})


def _sent(check: Any) -> Row:
    """One thing the browser reads back, which connection.js fills in."""

    def piece(words: str = check.name, **side: bool) -> Cell:
        return Cell(piece=Piece(Partial.RESPONSE_CHECK, {"check": check, **side}, words=words))

    # The value the script reads is about as long as what is said of it.
    name_and_value = check.name if check.directive else f"{check.name}: {check.purpose}"
    data = {"response-check": check.name, **({"response-directive": ""} if check.directive else {})}
    return Row((piece(name_and_value, value=True), piece(value=False), Cell(check.purpose)), data=data)


def headers_sent(path: Any) -> DataTable:
    """What HQ sends back, each row read from a real response once its fold opens."""

    columns = (Field("Header"), Field("HQ", kind="status"), Field("For", drop=1))
    rows = tuple(_sent(check) for check in path.response_checks)
    return DataTable("Headers HQ sent", columns, rows, data={"response-headers": ""})


def _vouched(connection: Any) -> Notice | Cell:
    """Whether the tailnet account and the sign-in are one person's, on an install with a tailnet."""

    identity = connection.identity
    if identity.corroborated:
        return Cell()
    if identity.conflicted:
        return Notice("", "Your tailnet account and your sign-in belong to different people.")
    if identity.tailnet_user:
        return Notice("", "Your tailnet account and your sign-in are not linked.")
    return Notice("", "Only your sign-in identifies you.") if connection.facts.tailnet_here else Cell()


def contradicted(path: Any) -> tuple[Piece, ...]:
    """What the request contradicts, each step as a notification row."""

    rows = {"items": path.finding_rows, "grouped": True, "here": True}
    return (Piece(Partial.NOTIFICATIONS, rows, ""),) if path.findings else ()


def github(account: Connected) -> Section:
    """The person's own GitHub account: how it stands with HQ, and what moves it."""

    asked = account.asked
    doing = "Connecting" if account.wants == "connect" else "Disconnecting"
    known = (
        Fact("Account", Cell(f"@{account.login}", url=f"https://github.com/{account.login}", external=True))
        if account.login
        else None,
        Fact("Connected", account.since) if account.holds else None,
        Fact(doing, Cell.state(asked.mark)) if asked.live and asked.mark else None,
    )
    said: Body
    if asked.live or account.holds:
        said = Cell()
    elif asked.state == FAILED:
        said = Notice("", asked.note)
    elif account.login:
        said = Notice("", "Access ended on GitHub.")
    elif not account.missing:
        said = Empty("Not connected.")
    else:
        said = Empty(account.missing, remedy=Remedy("Set it up", docs_url("Single-Sign-On.md", "your-github-account")))
    presses = (
        *((Press(CONNECT),) if not account.holds and not account.missing else ()),
        *((Press(DISCONNECT),) if account.login else ()),
    )
    return Section(
        "GitHub",
        (tuple(fact for fact in known if fact), said),
        presses=() if asked.live else tuple(map(PageAction.of, presses)),
        follows="estate" if asked.live else "",
    )


def panel(path: Any, checks: Any, account: Connected, address: Asked) -> tuple[Part, ...]:
    """The connection panel, for its page and the header's dialog; ``address``
    is what HQ holds of the public one its link crosses from, asked once opened."""

    connection = path.connection
    read_at = connection.tailnet_observed_at
    read = Listed(Cell("Tailnet"), Cell.reading(at=read_at)) if read_at else None
    heading = "Advanced security checks" if checks and checks.enforced else "Security checks"
    checked_by = guide()
    return (
        Piece(Partial.EXAMPLE_CONNECTION, {"notice": True}, ""),
        # What the request contradicts is said under the page's own title.
        Section("Your connection", contradicted(path)),
        Piece(Partial.PEERING, {"connection": connection, "security_checks": checks}, ""),
        Section(
            "Identity",
            (
                connection.identity_facts,
                _vouched(connection),
                *((github(account),) if here((PROVIDER,)) else ()),
            ),
        ),
        Section(
            "The link",
            (
                # A reading older than the panel asks again for is what HQ last saw: the rows below are as of then.
                Cell(muted=True, data={"last-seen": ""}, parts=read)
                if read and not connection.tailnet_current
                else Cell(),
                connection.link_facts,
                Section(f"About {connection.peering.address}", address, folded=True, id="about-address")
                if connection.peering and connection.peering.public
                else Cell(),
                # The keys the rows above rest on, wanted only when the claim is doubted.
                Section(
                    "Both node keys",
                    (connection.key_facts, Cell(quoted="Compare with `tailscale status`.", muted=True)),
                    folded=True,
                )
                if connection.peer_keys
                else Cell(),
            ),
        ),
        Section("Path to HQ", Way(path.route), aside=path.proof),
        *(
            (
                Section(
                    heading,
                    Checks(checks.results),
                    id="security-checks",
                    aside=Listed(
                        Cell.toned("Enabled", "", icon="lock", ink="context") if checks.enforced else None,
                        checks.count_line,
                        Cell("Checks guide", url=checked_by, external=True) if checked_by else None,
                    ),
                ),
            )
            if checks
            else ()
        ),
        Section(
            "Addresses",
            (
                Section("Your addresses", addresses("Your addresses", path.addresses, "yours", known=True), aside=read),
                Section("HQ answers at", addresses("HQ answers at", path.hq_addresses, "hq", known=False)),
            ),
        ),
        # Folded: the response is read back only once somebody opens it.
        Section(
            "Headers",
            (
                Section("Request", (headers_read(path), Section("Not read", headers_unread(path), folded=True))),
                Section("Response", (headers_sent(path), Piece(Partial.RESPONSE_CHECK, {"failure": True}, ""))),
            ),
            folded=True,
            aside=f"Yours {len(path.headers)}",
            hook="connection_protocol",
        ),
    )
