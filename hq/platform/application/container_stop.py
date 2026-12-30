"""What stopping a container takes with it, said before the press, on its page
and on the approval of a stop someone else asked for."""

import shlex
from collections.abc import Iterator

from django.utils.text import get_text_list

from hq.domains.control_plane.models import ManagedResource

from .approval_subjects import Change, ToRun
from .approvals import baseline_of
from .containers.standard import docker_carriers
from .entity_links import entity_link
from .findings.steps import ByHand, Why
from .hq_self import WEB_UNITS, hq_hostnames, is_own, kept_by_systemd, sign_in_hostname
from .machines import RESOLVES, ROUTES, SIGNS_IN, Serving, connections_inside, served_by, supervision
from .references import Kind

START_AGAIN = "To start it again, run:"


def stopping(_command: object, resource: ManagedResource) -> Change:
    """A stop of the container ``resource`` declares, and what goes with it."""

    return Change(
        kind=resource.kind, key=resource.key, read=baseline_of(resource), warnings=tuple(_takes_with_it(resource))
    )


def _takes_with_it(resource: ManagedResource) -> Iterator[str | ToRun]:
    """The worst of what HQ and whoever uses it lose, then how it comes back,
    where HQ could not start it again: HQ down, unreachable, or cut off from Docker."""

    at = host, name = resource.spec.get("host", ""), resource.spec.get("name", "")
    if is_own(*at) and kept_by_systemd():
        yield "HQ stops, then systemd starts it again."
        for said, verb in (("To keep it stopped, run:", "stop"), (START_AGAIN, "start")):
            yield from _by_hand(host, said, f"systemctl {verb} {' '.join(WEB_UNITS)}")
        return
    held, ours = served_by().get(at, Serving()), {*hq_hostnames()}
    does = dict(held.through)
    routes = {*does.get(ROUTES, ()), *does.get(SIGNS_IN, ())}
    if is_own(*at) or ours & routes:
        yield "HQ goes offline."
    elif sign_in_hostname() in {*held.names, *routes}:
        yield "Nobody can sign in to HQ until it starts."
    elif ours & {*does.get(RESOLVES, ())}:
        yield "Devices can't find HQ until it starts."
    elif machines := docker_carriers().get(at, ()):
        yield f"HQ can't manage containers on {get_text_list([*machines], 'and')} until it starts."
    elif cut := connections_inside().get(at, ()):
        lost = [entity_link(Kind.CONNECTION, row.connection_ref).label for row in cut]
        yield f"HQ loses {get_text_list(lost, 'and')} until it starts."
        return
    else:
        return
    unit = supervision(resource)
    start = f"systemctl start {shlex.quote(unit.unit)}" if unit else f"docker start {shlex.quote(name)}"
    yield from _by_hand(host, START_AGAIN, start)


def _by_hand(host: str, said: str, command: str) -> Iterator[ToRun]:
    for step in ByHand.on(host, said, command, Why.CHANNEL):
        yield ToRun(said, step.command)
