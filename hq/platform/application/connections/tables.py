"""The connection page's tables: the addresses on each side and the headers
each way."""

from typing import Any

from ..pieces import Partial
from ..tables import Cell, DataTable, Field, Piece, Row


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

    def piece(**side: bool) -> Cell:
        return Cell(piece=Piece(Partial.RESPONSE_CHECK, {"check": check, **side}, words=check.name))

    data = {"response-check": check.name, **({"response-directive": ""} if check.directive else {})}
    return Row((piece(value=True), piece(value=False), Cell(check.purpose)), data=data)


def headers_sent(path: Any) -> DataTable:
    """What HQ sends back, each row read from a real response once its fold opens."""

    columns = (Field("Header"), Field("HQ", kind="status"), Field("For", drop=1))
    rows = tuple(_sent(check) for check in path.response_checks)
    return DataTable("Headers HQ sent", columns, rows, data={"response-headers": ""})


def panel(path: Any) -> dict[str, DataTable]:
    """Every table of the connection panel but a hop's, which its hop draws."""

    return {
        "yours": addresses("Your addresses", path.addresses, "yours", known=True),
        "hq": addresses("HQ answers at", path.hq_addresses, "hq", known=False),
        "read": headers_read(path),
        "declined": headers_unread(path),
        "sent": headers_sent(path),
    }
