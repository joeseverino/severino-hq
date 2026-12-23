"""The service page's band for who Nginx Proxy Manager lets in.

Read from the access list reading joined to the service's names, so the band
and the relation graph say the same thing.
"""

from hq.domains.control_plane.observations.npm import ACCESS_LIST_KIND, AccessListRecord

from .facts import Subject, readings
from .page_body import Section, listed
from .tables import Cell
from .ui import counted


def _satisfy(record: AccessListRecord) -> str:
    """How a client gets in: every rule, or any one of them."""

    if not record.logins:
        return "Address rules"
    return "Address or login" if record.satisfy_any else "Address and login"


def access(service, project) -> Section | None:
    """Each access list guarding one of the service's names, and whom it admits."""

    del project
    names = (service.hostname, *service.aliases)
    subject = Subject.of(hostnames=names)
    if not subject:
        return None
    rows = []
    for record in readings().records(AccessListRecord, subject):
        rules, logins = [f"{rule.directive} {rule.address}" for rule in record.clients], record.logins
        rows.append(
            (
                Cell(record.name or str(record.id)),
                Cell(_satisfy(record)),
                Cell("; ".join(rules)) if rules else Cell("any address", muted=True),
                Cell(f"{counted(len(logins), 'login')}: {', '.join(logins)}") if logins else Cell("none", muted=True),
            )
        )
    if not rows:
        return None
    table = listed(("Access list", "Admits by", "Addresses", "Logins"), rows)
    return Section("Access", table, renders=(ACCESS_LIST_KIND,))
