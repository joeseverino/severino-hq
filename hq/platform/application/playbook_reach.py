"""Where a playbook can run now: the machines it is written for that the
automation worker has a login to as its profile, and that let that login in
when the worker last tried it (``automation_logins``).

The one answer every surface asks, the run's own check among them, as
Kubernetes' SelfSubjectAccessReview answers a UI from the authorizer the
action meets: a page offers a run, or names a machine one runs on, only where
``reached`` would let it through.
"""

from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING

from hq.domains.control_plane.names import normalized_hostname
lazy from hq.domains.control_plane.connection_shapes import READ_PROFILE
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND

from .automation_manifest import ProcedureTerms
from .projection import projected
from .record_errors import PolicyError, RecordNotFound
lazy from .automation_adoption import scan_result
lazy from .automation_logins import LOGIN_REFUSED, refused_details, refused_logins
lazy from .machines import machine_catalog

if TYPE_CHECKING:
    from .refusal_pointers import MissingConnection


def login_profile(terms: ProcedureTerms) -> str:
    """The profile of the login a run goes through: its privilege, or the
    read login's for one that names none."""

    return terms.privilege or READ_PROFILE


@projected
def runner_reaches() -> frozenset[tuple[str, str]]:
    """Each machine and profile the worker has a login for, as its newest scan said."""

    newest = scan_result()
    return (
        frozenset((normalized_hostname(found["machine"]), found["profile"]) for found in newest.reaches)
        if newest
        else frozenset()
    )


@projected
def _machines() -> dict[str, tuple[str, ...]]:
    """Each machine HQ knows, by its name in HQ, to every name it is known by."""

    return {
        normalized_hostname(machine.name): tuple(normalized_hostname(name) for name in (machine.name, *machine.aliases))
        for machine in machine_catalog()
    }


def _known() -> dict[str, str]:
    """Each name a machine is known by, to its name in HQ."""

    known: dict[str, str] = {}
    for canonical, names in _machines().items():
        for name in names:
            known.setdefault(name, canonical)
    return known


def known_machines(names: Iterable[str]) -> tuple[str, ...]:
    """Each of ``names`` that is a machine HQ knows, by its name in HQ, A to Z."""

    known = _known()
    return tuple(sorted({known[name] for name in map(normalized_hostname, names) if name in known}))


def _unreached(terms: ProcedureTerms, hosts: tuple[str, ...]) -> list[str]:
    """Of ``hosts``, each the worker has no login to as the run's profile, by
    any name the machine is known by, or whose login the machine refused."""

    profile, reaches, machines = login_profile(terms), runner_reaches(), _machines()
    refused = refused_logins(profile)
    return [
        host
        for host in hosts
        if not any((name, profile) in reaches and name not in refused for name in machines.get(host, (host,)))
    ]


def logged_in(machine: str) -> bool:
    """Whether the worker has a login to ``machine``, by any name it is known
    by, as any profile: a machine HQ runs playbooks on, as a person's own
    laptop or phone never is."""

    names = _machines().get(machine, (machine,))
    return any(name in names for name, _profile in runner_reaches())


def logins(terms: ProcedureTerms) -> tuple[str, ...]:
    """Each machine a run of it logs in to, by the name the worker's login
    names it, A to Z: those it is written for and those it delegates tasks
    to, where the worker has a login to it as the run's profile."""

    profile, reaches, machines = login_profile(terms), runner_reaches(), _machines()
    admitted = tuple(host for host in machines if terms.admits(MACHINE_KIND, host))
    named = (name for host in (*admitted, *terms.delegates_to) for name in machines.get(host, (host,)))
    return tuple(sorted({name for name in named if (name, profile) in reaches}))


def reachable(terms: ProcedureTerms) -> tuple[str, ...]:
    """The machines a run can be asked on now, each by its name in HQ, A to Z:
    those it is written for that the worker has a login to as its profile, and
    none while it lacks one to a machine the playbook delegates to."""

    if _unreached(terms, terms.delegates_to):
        return ()
    admitted = tuple(host for host in _machines() if terms.admits(MACHINE_KIND, host))
    unreached = _unreached(terms, admitted)
    return tuple(sorted(host for host in admitted if host not in unreached))


def resolved_hosts(terms: ProcedureTerms, hosts: tuple[str, ...]) -> tuple[str, ...]:
    """Each host named, as the machine HQ knows it by, held to what the playbook admits.

    A machine is found by its name or any name it is also known by, so a run
    asked by an alias binds to the one machine it is, and two runs naming one
    machine two ways are seen to share it.
    """

    known = _known()
    unknown = [host for host in hosts if host not in known]
    if unknown:
        raise RecordNotFound(
            "A host this names is no machine HQ knows; details.unknown lists them.", details={"unknown": unknown}
        )
    resolved = tuple(sorted({known[host] for host in hosts}))
    refused = [host for host in resolved if not terms.admits(MACHINE_KIND, host)]
    if refused:
        raise PolicyError(
            "This playbook is not written for a machine this names; details.refused lists them, and "
            "details.admits what it is written for.",
            details={
                "refused": refused,
                "admits": {"target_kinds": list(terms.target_kinds), "hosts": list(terms.hosts)},
            },
        )
    return resolved


def delegated_hosts(terms: ProcedureTerms, hosts: Collection[str]) -> tuple[str, ...]:
    """The machines a run on ``hosts`` acts on only through a delegated task,
    each as the machine HQ knows it by."""

    known = _known()
    return tuple(sorted({known.get(host, host) for host in terms.delegates_to}.difference(hosts)))


class LoginRefused(PolicyError):
    """A machine a run logs in to refused that login: authorizing it there clears it."""


def reached(terms: ProcedureTerms, hosts: tuple[str, ...]) -> None:
    """Refuse a run on a machine ``reachable`` does not name: one whose login
    the machine refused when the worker last tried it, the machines it
    delegates to among them, before one the worker has no login to.

    The worker's own word, so it can make this check wrong and nothing more:
    the worker refuses at the claim a machine it cannot reach as the profile.
    """

    profile, machines = login_profile(terms), _machines()
    refused = refused_logins(profile)
    named = dict.fromkeys(name for host in (*hosts, *terms.delegates_to) for name in machines.get(host, (host,)))
    if rows := tuple(refused[name] for name in named if name in refused):
        raise LoginRefused(LOGIN_REFUSED, details={"refused": refused_details(rows)})
    missing: list[MissingConnection] = [
        {"machine": host, "profile": profile} for host in _unreached(terms, (*hosts, *terms.delegates_to))
    ]
    if missing:
        raise PolicyError(
            "HQ has no runner connection to a machine this names, as this playbook's profile; "
            "details.missing lists each. A connection added since the last scan shows once a scan reads it.",
            details={"missing": missing},
        )
