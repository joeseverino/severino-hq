"""The data sets HQ's tools run on, each by one name: what it writes, and the settings it is shown under.

Every set is written through ``plant``, which writes only into a database
holding no host record, and writes an extension's demo only in a development or
sandboxed process, so production never takes one.
"""

import os
from base64 import b64encode
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Self
from uuid import NAMESPACE_URL, UUID, uuid5

from django.apps import apps
from django.conf import settings
lazy from django.contrib.auth.base_user import AbstractBaseUser
lazy from django.test import override_settings

from hq.platform.core import seeded_updates
lazy from hq.config import sandbox
lazy from hq.domains.content.models import ContentItem
lazy from hq.platform.application import automation_adoption, section_choice, switched_on
lazy from hq.platform.application.dashboard import readable_notifications
lazy from hq.platform.application.notifications import asking, set_dismissed
lazy from hq.platform.application.plugins import installed_integrations
lazy from hq.platform.application.projection import projection_scope
lazy from hq.platform.application.security import web_principal
lazy from hq.platform.core import bench, example_estate
lazy from hq.platform.core.attribution import outside_every_door
lazy from hq.platform.core.audit import stamped
lazy from hq.platform.core.example_estate import doors, loopback, new_records, small
lazy from hq.platform.core.models import SectionChoice
lazy from hq.platform.core.testing import thrown_away

# Where a site published at the edge machine is left, and where that machine stands to its folder in git.
_SETUPS = ("setup-lands", "setup-waits", "setup-releasing", "setup-refused")
_SITES = ("going", "waits", "taken-back", "put-back", "done", "moves", "left", "unwritten", "led", "untrusted")
_SERVERS = ("load-waits", "load-again", "load-refused", "load-retried", "unreadable", "loads-wait")
_FIREWALLS = (
    *("done", "added", "removed", "agent-asked", "agent-done", "undone", "rejected", "waits", "waiting"),
    *("two-paths", "unapproved", "not-told", "other-machine", "behind", "other-file", "git-moved", "taken-back"),
)
_FORMS = ("asked", "writing", "refused", "removing", "checks-failed")
# The owner of the set whose extension demo is being written, set only while one is.
_DEMO_OWNER: ContextVar[Any] = ContextVar("hq_seed_demo_owner", default=None)

# Records are what HQ's domains keep. Users, sessions and the platform's own
# bookkeeping are not.
_DOMAINS = "hq.domains."
# The namespaces the extensions' demos and a set's own writes draw their ids
# from (``example_estate.automation.numbered``), apart from the estate's.
_DEMOS = uuid5(NAMESPACE_URL, "https://example.com/demos")
_PLANTED = uuid5(NAMESPACE_URL, "https://example.com/planted")


class SeedRefused(Exception):
    """A set this database or this process does not take, and why; nothing was written."""


@dataclass(frozen=True)
class Seed:
    """``plant`` writes the set, owned by the user it is given: into an empty
    database, or onto the set it starts from where ``onto`` names one. Each setting is
    read from the environment variable of its name, so a server takes them as
    its environment and a test as settings."""

    plant: Callable[[Any], object]
    settings: Mapping[str, str | tuple[str, ...]] = frozendict()
    # Writes the set with every count multiplied by a scale, for a set that has one.
    at_scale: Callable[[Any, float], object] | None = None
    # The set this one is written onto, so sets that start alike share one build of it (``each_built``).
    onto: Seed | None = None
    # What a reader's request for its pages arrives with, by WSGI name.
    request: Callable[[], Mapping[str, Any]] = lambda: example_estate.REQUEST

    @property
    def starts(self) -> tuple[Seed, ...]:
        """What the set is written onto, in the order it is written."""

        return (*self.onto.starts, self.onto) if self.onto is not None else ()

    @property
    def environment(self) -> dict[str, str]:
        """``settings`` as a server's environment holds them, a list's items parted by commas."""

        return {name: held if isinstance(held, str) else ",".join(held) for name, held in self.settings.items()}


def records_held() -> dict[str, int]:
    """Each domain model that holds rows, by its label, with how many."""

    held = {}
    for model in apps.get_models():
        if model.__module__.startswith(_DOMAINS) and not model._meta.proxy:
            count = model._default_manager.count()
            if count:
                held[model._meta.label] = count
    return held


def counted(held: dict[str, int]) -> str:
    return ", ".join(f"{label} ({count})" for label, count in sorted(held.items()))


def _sandboxed() -> bool:
    """Whether this process writes to a development database or a run's own, never a deployment's."""

    return settings.DEBUG or sandbox.RUN in os.environ


def _demos() -> list[Callable[[Any], object]]:
    """Each installed extension's demo seed, asked before anything is written,
    so a process that may not write one is refused with the database untouched."""

    found = [integration.demo_seed for _, integration in installed_integrations() if integration.demo_seed]
    if found and not _sandboxed():
        raise SeedRefused(
            "An extension's demo is written only by a development server or a test run, so nothing was seeded: "
            "set DJANGO_DEBUG=1 for a database of its own."
        )
    return found


def demo_pages() -> list[str]:
    """A record's page of each kind the installed extensions' demos write, by address."""

    return [
        address
        for _, integration in installed_integrations()
        if integration.demo_pages is not None
        for address in integration.demo_pages()
    ]


def _estate(owner: AbstractBaseUser) -> None:
    """The example estate, and each installed extension's demo beside it."""

    demos = _demos()
    example_estate.build(owner)
    with example_estate.automation.numbered(_DEMOS):
        for demo in demos:
            with _DEMO_OWNER.set(owner), outside_every_door():
                demo(owner)


ESTATE = Seed(_estate)


def _reading(owner: AbstractBaseUser) -> None:
    """The example estate with every connection only reading, as an HQ whose
    credentials may not make changes runs: each page that offers a change
    says what it needs instead."""

    apps.get_model("control_plane", "ProviderConnection").objects.update(manages=False)


def _overdue_reading(owner: AbstractBaseUser) -> None:
    """The certificate 5 days from expiring, its renewal not run, through a
    connection that only reads."""

    _certificate(5)(owner)
    _reading(owner)


def _hq_as_run(owner: AbstractBaseUser) -> None:
    """The example estate with HQ as production runs it (``work.hq_as_run``),
    so its release and how it is run say what that leaves HQ to read."""

    example_estate.work.hq_as_run()


def _shell_free(owner: AbstractBaseUser) -> None:
    """The example estate with three containers that run no health check: an
    image with no shell, one HQ cannot tell of, and one HQ writes a check for."""

    example_estate.docker.shell_free()


def _advised(owner: AbstractBaseUser) -> None:
    """The example estate with advisories against what runs and newer
    releases, so each upgrade a card can offer, or say is not worth making,
    is drawn."""

    example_estate.docker.advised()


def _unadoptable(owner: AbstractBaseUser) -> None:
    """The example estate once a later scan read a commit HQ can't adopt,
    so the Playbooks page says why for the commit and each playbook."""

    example_estate.automation.unadoptable()


def _partly_adoptable(owner: AbstractBaseUser) -> None:
    """The example estate once a later scan read a commit HQ can adopt all
    but one playbook of, so the Playbooks page offers adopting the rest."""

    example_estate.automation.partly_adoptable()


def _unattended(owner: AbstractBaseUser) -> None:
    """The example estate once its playbook worker stopped reporting, so the
    Playbooks page and the run that waits say what is missing."""

    example_estate.automation.waiting(owner)
    example_estate.automation.unattended()


def _unreached(owner: AbstractBaseUser) -> None:
    """The example estate with a machine the playbook worker has no login
    to, and a second shell connection whose sweep reads no Caddy route."""

    example_estate.infra.unreached()


def _fix_from_finding(owner: AbstractBaseUser) -> None:
    """The example estate once a playbook that fixes a finding ran from it, and left it standing."""

    example_estate.infra.root_filled()
    example_estate.automation.fixed_from_finding(owner)
    example_estate.looked()


def _asked_from_finding(owner: AbstractBaseUser) -> None:
    """The example estate with the machine's restart waiting and none
    scheduled, and the agent's run of the playbook that restarts it, asked
    from that finding, waiting for the owner."""

    example_estate.infra.restart_waiting()
    example_estate.automation.asked_from_finding(owner)


def _held_run_moved(owner: AbstractBaseUser) -> None:
    """The example estate once the newest commit was adopted past the runs
    an agent asked for, so each held run says it changed and offers no
    Approve."""

    example_estate.automation.moved_since_asked(owner)


def _held_run_approved(ended: str) -> Callable[[Any], None]:
    """The example estate with an agent's held run waiting for the owner, or
    approved by them with its run left as ``ended`` says (``example_estate.automation.approved_held``)."""

    return lambda owner: example_estate.automation.approved_held(owner, ended)


def _worker_image_missing(owner: AbstractBaseUser) -> None:
    """The example estate once a release stopped short on HQ's machine: the
    playbook worker's image is not there, so its unit failed and it stopped
    reporting, and the journal's mount never started."""

    example_estate.automation.unattended()
    example_estate.work.worker_image_missing()


def _started(ended: str) -> Callable[[Any], None]:
    """The stopped on-demand container (``_retired``) asked to start from
    its finding, and left as ``ended`` says (``example_estate.infra.started``)."""

    def seed(owner: AbstractBaseUser) -> None:
        _retired(owner)
        example_estate.infra.started(owner, ended)

    return seed


def _neglected_domain(owner: AbstractBaseUser) -> None:
    """The example estate with its domain left to drift, so each finding
    about a domain is drawn on its page and its Email page."""

    example_estate.infra.observe(example_estate.network.neglected())


def _mail_saved(owner: AbstractBaseUser) -> None:
    """The neglected domain once its DMARC policy was saved, and a sweep read
    the record before the change applied, so its Email page draws the policy
    as saved and the domain holds one DMARC declaration."""

    _neglected_domain(owner)
    example_estate.network.mail_saved()


def _mail_unset(owner: AbstractBaseUser) -> None:
    """The example estate with its domain publishing no SPF and no DMARC, so
    its Email page draws each policy's form with no record to rewrite."""

    example_estate.network.mail_unset()


def _mail_doubled(owner: AbstractBaseUser) -> None:
    """The example estate with its domain publishing two SPF and two DMARC
    records, so its Email page, its form and every check of its mail count
    the records where no one policy applies."""

    example_estate.network.mail_doubled()


def _mail_elsewhere(owner: AbstractBaseUser) -> None:
    """The domain publishing no SPF and no DMARC of its own beside a subdomain
    publishing all its mail records, so the domain's Email page draws each
    policy unset, the subdomain's under its own names, and a save creates the
    domain's record."""

    _mail_unset(owner)
    example_estate.network.subdomain_mail()


def _rules_short(owner: AbstractBaseUser) -> None:
    """The example estate with a repository short of the rules it is held
    to, so Repo rules draws a count under its total and the rules it fails."""

    example_estate.work.rules_short()


def _readings_aged(owner: AbstractBaseUser) -> None:
    """The example estate with a reading out of date, one failing and one
    read with a part refused, so each standing the Controller page lists a
    reading in is drawn, the images' readings out of date, and the tailnet's
    devices as its daemon alone gives them."""

    example_estate.work.readings_aged()
    example_estate.network.tailnet_api_refused()


def _reading_awaits_adoption(owner: AbstractBaseUser) -> None:
    """The example estate with host health out of date and stated by no
    playbook adopted now, while the scan that waits states it, so its row
    points at that scan."""

    example_estate.work.health_late()
    example_estate.automation.health_unread_until_adopted(web_principal(owner))


def _read_changed(owner: AbstractBaseUser) -> None:
    """The example estate once the owner adopted a commit that changes how a
    mount's use is read, so that read waits on each machine it reaches,
    asked by the owner's adoption."""

    example_estate.automation.read_changed(web_principal(owner))


def _events_unread(owner: AbstractBaseUser) -> None:
    """The example estate with an event whose read is still to come and one
    whose read never came, so each way an event stands in is drawn."""

    example_estate.events.unread()


def _connections_unused(owner: AbstractBaseUser) -> None:
    """The example estate before HQ used its ACME account or its events
    socket, so each is drawn not tested."""

    example_estate.infra.connections_unused()


def _certificate(days: int) -> Callable[[Any], None]:
    """The example estate with its certificate ``days`` from expiring."""

    return lambda _owner: example_estate.infra.certificate_expires_in(days)


def _renewal(ended: str) -> Callable[[Any], None]:
    """The example estate with its certificate's renewal left as ``ended`` says (``example_estate.infra.certificate_renewal``)."""

    return lambda _owner: example_estate.infra.certificate_renewal(ended)


def _pocket_id(state: example_estate.agents.PocketIDState) -> Callable[[Any], None]:
    """The example estate with HQ's manager client in Pocket ID not registered
    yet, refused after Pocket ID took its key, with a key the host's TPM no
    longer loads, or registered with nothing set yet
    (``example_estate.agents.pocket_id_manager``); the estate itself holds it
    registered with every reading right."""

    return lambda _owner: example_estate.agents.pocket_id_manager(state)


def _github_account(state: example_estate.work.GitHubAccountState) -> Callable[[Any], None]:
    """The example estate with its owner's GitHub account not connected
    (``example_estate.work.github_account``); the estate itself holds it."""

    return lambda owner: example_estate.work.github_account(owner, state)


def _as_app(at: str) -> Callable[[Any], None]:
    """A firewall's path left as ``at`` says (``seeded_updates.path_changed``) by a person HQ cannot act on GitHub as."""

    def seed(owner: Any) -> None:
        example_estate.work.github_account(owner, "ended")
        seeded_updates.path_changed(at)(owner)

    return seed


def _retired(owner: AbstractBaseUser) -> None:
    """The example estate with an on-demand container stopped and another
    removed, each still proxied by name, so the machine's page and its
    containers are drawn with only what is listed there placed."""

    example_estate.infra.retired(web_principal(owner))


def _host_network(owner: AbstractBaseUser) -> None:
    """The example estate with each machine's Caddy on the machine's own
    network, forwarding to loopback, where Docker says no port of it
    (``example_estate.loopback``): what serves each name, which container
    answers it and whether that runs, each as one page says it and every other."""

    loopback.behind_loopback()


def _short_named(owner: AbstractBaseUser) -> None:
    """The example estate with the machine's tailnet device named as the LAN
    names a service, so the machine's page is drawn beside a DNS name
    spelled as one of its own names."""

    example_estate.network.short_named()


def _firewall_newer(owner: AbstractBaseUser) -> None:
    """The example estate with a firewall's list changed since it was last applied."""

    example_estate.automation.head_applying(web_principal(owner), "released")
    example_estate.network.firewall_newer()


def _loopback_granted(owner: AbstractBaseUser) -> None:
    """The example estate with the tailnet grant opening the proxy's admin
    port, which the proxy binds only to loopback, so the machine's page, the
    policy page and the finding draw a port that reaches nothing, and the
    agent's ask to remove it is held."""

    example_estate.network.loopback_granted()
    example_estate.agents.asks_to_remove_loopback_ports()


def _glance_aged(owner: AbstractBaseUser) -> None:
    """The example estate as the dashboard finds it after nobody looked for a
    while: the machine's reading due again, nothing asked yet."""

    example_estate.infra.glance_aged()


def _glance_unanswered(owner: AbstractBaseUser) -> None:
    """The example estate with the dashboard's ask for the machine's reading
    left unanswered, so the reading is out of date."""

    example_estate.infra.glance_unanswered()


def _glance_asked(owner: AbstractBaseUser) -> None:
    """The example estate as the dashboard opens on it cold: the machine's
    reading a day old and the forecast never read, each asked for by the
    dashboard itself and still under way."""

    example_estate.infra.glance_asked()


def _refreshes_asked(owner: AbstractBaseUser) -> None:
    """The example estate with refreshes asked of the controller and not
    yet answered beside the changes queued for it."""

    example_estate.infra.refreshes_asked()


def _stop_held(owner: AbstractBaseUser) -> None:
    """The example estate with a container stop an agent queued, held from
    the controller because the owner then paused every agent."""

    example_estate.agents.stop_held_by_the_pause(owner)


def _policy_change(owner: AbstractBaseUser) -> None:
    """The example estate with an agent's change to the tailnet policy held,
    one that opens a port and drops the test that kept it shut, so the
    approval says so first."""

    example_estate.agents.asks_to_open_the_policy()


def _record_change(owner: AbstractBaseUser) -> None:
    """The example estate with an agent's edit of a record held, one that
    renames it, clears a field, sets a figure to zero and sends one as it
    stands, two acts that send no value, on a domain left to drift, and an
    approval of a device's routes, so what each changes is told on the page
    it is approved from."""

    _neglected_domain(owner)
    example_estate.agents.asks_to_keep_and_raise(owner)
    example_estate.agents.asks_to_edit_the_server_s_record(owner)
    example_estate.agents.asks_to_approve_routes(owner)


def _records_asked(owner: AbstractBaseUser) -> None:
    """The example estate with an agent asking for one new record of each
    kind it may, so what each would make is told on its row and its page."""

    new_records.asked(owner)


def _told_again(owner: AbstractBaseUser) -> None:
    """A fresh install with one problem, its playbook worker stopped, and a
    notice of a draft its owner dismissed, which a newer draft has since told
    again."""

    example_estate.automation.unattended()
    ContentItem.objects.create(title="An example draft", slug="example-draft")
    with projection_scope():
        notified = readable_notifications(web_principal(owner))
    set_dismissed(owner, [item["key"] for item in notified if item["notice"]], dismissed=True, current=notified)
    ContentItem.objects.create(title="A second example draft", slug="example-second-draft")


def _head_applying(stand: str) -> Callable[[Any], None]:
    """The example estate with a head's apply standing as ``stand`` says (``example_estate.automation.head_applying``)."""

    return lambda owner: example_estate.automation.head_applying(web_principal(owner), stand)


def _head_held(by: str) -> Callable[[Any], None]:
    """The example estate with a head that waits for its preview to be asked, held ``by`` (``example_estate.automation.HELD``)."""

    return lambda _owner: example_estate.automation.head_held(by)


def _restarting(stand: str) -> Callable[[Any], None]:
    """The example estate with the machine's restart waiting and none
    scheduled, the playbooks that check and schedule it adopted, and the
    restart standing as ``stand`` says (``example_estate.automation.restarting``)."""

    def seed(owner: AbstractBaseUser) -> None:
        example_estate.infra.restart_waiting()
        example_estate.automation.restarting(owner, stand)

    return seed


def _two_wait(owner: AbstractBaseUser) -> None:
    """The example estate with every item its owner may dismiss dismissed but
    one, so two wait on them: an agent's held change and that one."""

    with projection_scope():
        notified = readable_notifications(web_principal(owner))
    others = [item for item in asking(notified) if not item["held"]][:-1]
    set_dismissed(owner, [item["key"] for item in others], dismissed=True, current=notified)


def _restart_waits(owner: AbstractBaseUser) -> None:
    """The example estate with the machine's restart waiting and none
    scheduled, a playbook that restarts it adopted, and the first item its
    owner may dismiss dismissed, so Notifications draws the restart's press, a
    machine offered a Tailscale update it already runs, and its Dismissed fold."""

    example_estate.infra.restart_waiting()
    example_estate.automation.restarts(web_principal(owner))
    with projection_scope():
        notified = readable_notifications(web_principal(owner))
    dismissed = next(item for item in notified if not item.get("held") and not item["notice"])
    set_dismissed(owner, [dismissed["key"]], dismissed=True, current=notified)


def _small(owner: AbstractBaseUser) -> None:
    """A set-up install without most of the tools HQ reads: no tailnet, no containers, no public DNS, no repositories."""

    small.seed(owner)


def _sections_off(_owner: AbstractBaseUser) -> None:
    """Every optional section off, whatever records they hold."""

    SectionChoice.objects.update(on=False)
    switched_on.catch_up()


@contextmanager
def seeded_by_hand(path: str, *, at: datetime) -> Iterator[None]:
    """Each audit event the block records, written as the set's owner made it
    by hand: in the browser, one request for ``path``, at ``at``.

    Writing an event as somebody, in the past, is refused anywhere but inside a
    demo the showcase or standard set is writing.
    """

    owner = _DEMO_OWNER.get()
    if owner is None:
        raise SeedRefused(
            "Only an extension's demo, while the showcase or standard set writes it, records events made by hand."
        )
    with (
        doors.request(path),
        stamped(lambda _record, _action, _object_type: {"user": owner, "created_at": at}),
    ):
        yield


# Each place a restart stands in that a set leaves it at.
RESTART_STANDS = (
    "unread",
    "ready",
    "unread-since",
    "blocked",
    "asked",
    "cleared",
    "refused",
    "scheduled",
    "cancelled",
    "verifying",
    "verified",
)
# Each builder is reached through a function, so reading the registry imports none.
# The example estate is a set-up HQ on a tailnet, so public DNS changes are on,
# its agents' calls are placed on their devices, and HQ holds its controller's
# key to seal to, as its installer sets them. The key is X25519's base point
# beside a zero ML-KEM one, which no controller holds.
_SET_UP = frozendict(
    {
        "SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS": "1",
        "SEVERINO_TAILSCALED_SOCKET": "/var/run/tailscale/tailscaled.sock",
        "SEVERINO_SEAL_PUBLIC_KEY": b64encode(bytes(1184) + b"\x09" + bytes(31)).decode(),
    }
)


def _on_estate(plant: Callable[[Any], object], *, onto: Seed = ESTATE, **settings: str) -> Seed:
    """The set ``plant`` writes onto the example estate, or a start ``onto`` it, set up, with ``settings`` besides."""

    return Seed(plant, frozendict({**_SET_UP, **settings}), onto=onto)


def _as_started(_owner: AbstractBaseUser) -> None:
    """Nothing: the set is its start."""


def _heads(ended: Callable[[], Any], **landed: Any) -> Seed:
    """The start where HQ's preview of each head ended as ``ended`` says (``example_estate.automation.heads_previewed``)."""

    def seed(owner: AbstractBaseUser) -> None:
        example_estate.automation.heads_previewed(web_principal(owner), ended(), **landed)

    return Seed(seed, onto=ESTATE)


# What several sets start from: each head in sync, changing the machines and their apps, failed,
# or changing HQ's own playbooks too; an app update opened, or each app's; and what each names.
_IN_SYNC, _CHANGES = (
    _heads(lambda: example_estate.automation.HOST_IN_SYNC),
    _heads(lambda: example_estate.automation.HOST_CHANGES, releases=True),
)
_PREVIEW_FAILED, _ADOPTS = (
    _heads(lambda: example_estate.automation.HOST_PREVIEW_FAILED),
    _heads(lambda: example_estate.automation.HOST_CHANGES, releases=True, adopts=True),
)
_OPENED, _UPDATES = Seed(seeded_updates.opened, onto=ESTATE), Seed(seeded_updates.updates, onto=ESTATE)
_AHEAD, _SETTINGS = Seed(seeded_updates.ahead_of_setup, onto=ESTATE), Seed(seeded_updates.settings_changed, onto=ESTATE)


SEEDS: dict[str, Seed] = {
    "showcase": _on_estate(lambda _owner: None, SEVERINO_POSTURE="advanced"),
    # With an app update open and one merged, so a walk over it pays what an update row costs.
    "standard": _on_estate(seeded_updates.updates_out),
    "reading": _on_estate(_reading),
    # The machine's reading failed, as the dashboard draws it.
    "glance-failed": _on_estate(lambda _owner: example_estate.infra.glance_failed()),
    # The containers' connection does not answer, so each is said as last read.
    "containers-unread": _on_estate(lambda _owner: example_estate.infra.unread(example_estate.names.PORTAINER)),
    # The tailnet's does not, so no device is said to be online or off.
    "tailnet-unread": _on_estate(lambda _owner: example_estate.infra.unread(example_estate.names.TAILSCALE)),
    "advised": _on_estate(_advised),
    "shell-free": _on_estate(_shell_free),
    "hq-as-run": _on_estate(_hq_as_run),
    "unadoptable": _on_estate(_unadoptable),
    "partly-adoptable": _on_estate(_partly_adoptable),
    "unattended": _on_estate(_unattended),
    "unreached": _on_estate(_unreached),
    # A fresh install whose playbook worker stopped reporting: the one serious
    # item, so the dashboard's Notifications card holds it alone, with its actions.
    "playbooks-stopped": Seed(lambda _owner: example_estate.automation.unattended()),
    "told-again": Seed(_told_again),
    "worker-image-missing": _on_estate(_worker_image_missing),
    "fix-from-finding": _on_estate(_fix_from_finding),
    # The agent's restart of the machine asked from its finding, held for a person.
    "finding-asked": _on_estate(_asked_from_finding),
    "held-run-moved": _on_estate(_held_run_moved),
    **{
        f"held-run-{ended}": _on_estate(_held_run_approved(ended))
        for ended in ("asked", "running", "failed", "done", "done-earlier")
    },
    "policy-change": _on_estate(_policy_change),
    "record-change": _on_estate(_record_change),
    "records-asked": _on_estate(_records_asked),
    "readings-aged": _on_estate(_readings_aged),
    "reading-awaits-adoption": _on_estate(_reading_awaits_adoption),
    "read-changed": _on_estate(_read_changed),
    "repo-rules-short": _on_estate(_rules_short),
    "security-check-unmet": _on_estate(lambda _owner: example_estate.network.lock_off(), SEVERINO_POSTURE="advanced"),
    "connections-unused": _on_estate(_connections_unused),
    # HQ's manager client in Pocket ID before the operator registers it, and
    # each way a registered one goes wrong.
    "pocket-id-unregistered": _on_estate(_pocket_id("unregistered")),
    "pocket-id-refused": _on_estate(_pocket_id("refused")),
    "pocket-id-unusable": _on_estate(_pocket_id("unusable")),
    "pocket-id-unset": _on_estate(_pocket_id("unset")),
    # The Connection page's GitHub section short of connected; the estate's viewer has yet to connect.
    "github-account-unset": _on_estate(_github_account("unset")),
    "github-account-connecting": _on_estate(_github_account("connecting")),
    "github-account-ended": _on_estate(_github_account("ended")),
    "github-account-refused": _on_estate(_github_account("refused")),
    "events-unread": _on_estate(_events_unread),
    "short-named": _on_estate(_short_named),
    "loopback-granted": _on_estate(_loopback_granted),
    "firewall-unread": _on_estate(lambda _owner: example_estate.network.firewall_unread()),
    "firewall-newer": _on_estate(_firewall_newer, onto=_CHANGES),
    "retired": _on_estate(_retired),
    "host-network": _on_estate(_host_network),
    # The certificate inside its renewal window, inside a week of expiry with its renewal not run, and past it.
    **{
        f"certificate-{at}": _on_estate(_certificate(days))
        for at, days in (("due", 24), ("overdue", 5), ("lapsed", -27))
    },
    # Its renewal not run with 5 days left, through a connection that only reads.
    "certificate-overdue-reading": _on_estate(_overdue_reading),
    # The certificate's renewal, queued by the controller inside its window,
    # under way, under way with 5 days left, failed or done.
    **{
        f"certificate-{ended}": _on_estate(_renewal(ended))
        for ended in ("renewing", "renewal-stuck", "renewal-failed", "renewed")
    },
    **{f"start-{ended}": _on_estate(_started(ended)) for ended in ("queued", "running", "done", "failed")},
    "mail-saved": _on_estate(_mail_saved),
    "mail-unset": _on_estate(_mail_unset),
    "mail-doubled": _on_estate(_mail_doubled),
    "mail-elsewhere": _on_estate(_mail_elsewhere),
    "glance-aged": _on_estate(_glance_aged),
    "glance-asked": _on_estate(_glance_asked),
    "glance-unanswered": _on_estate(_glance_unanswered),
    "refreshes-asked": _on_estate(_refreshes_asked),
    "stop-held": _on_estate(_stop_held),
    # Two notifications, one of them an approval.
    "two-wait": _on_estate(_two_wait),
    "restart-waits": _on_estate(_restart_waits),
    # A restart from HQ's check before it to HQ's check after it (``restart_flow``).
    **{f"restart-{stand}": _on_estate(_restarting(stand)) for stand in RESTART_STANDS},
    **{
        f"update-{ended}": _on_estate(seeded_updates.approved(ended), onto=_OPENED)
        for ended in (
            "merging",
            "not-applied",
            "not-applied-merged-since",
            "applying",
            "applied",
            "applied-unread",
            "applied-behind",
            "unit-failed",
            "applying-beside-stale",
            "apply-queued",
        )
    },
    "update-applied-dismissed": _on_estate(seeded_updates.applied_and_dismissed, onto=_OPENED),
    # One pull request moving two apps, applying: its run a step of each app's update.
    "update-applying-paired": _on_estate(seeded_updates.approved("applying", paired=True), onto=_OPENED),
    # An update of the sources a built image comes from, which pins none, past the commit its merge made.
    **{
        f"update-built-{ended}": _on_estate(seeded_updates.approved(ended, built=True), onto=_UPDATES)
        for ended in ("applying", "applied", "partly-released")
    },
    # The open app update's new image, whose publisher attaches no package list.
    "update-unlisted": _on_estate(seeded_updates.unlisted),
    # The open app update on a machine that refuses the login its playbook runs as.
    "update-login-refused": _on_estate(seeded_updates.login_refused, onto=_UPDATES),
    "app-updates": _on_estate(_as_started, onto=_UPDATES),
    # HQ's preview of each head failed, then a person's preview of the newest passed.
    "head-superseded": _on_estate(
        lambda owner: example_estate.automation.head_superseded(web_principal(owner)), onto=_PREVIEW_FAILED
    ),
    # HQ's preview of the newest head runs, failed, or waits for a person to ask.
    **{f"head-held{by}": _on_estate(_head_held(by), onto=_IN_SYNC) for by in ("", "-unknown", "-pushed", "-unread")},
    "head-previewing": _on_estate(lambda _owner: example_estate.automation.head_previewing(), onto=_IN_SYNC),
    "head-preview-failed": _on_estate(_as_started, onto=_PREVIEW_FAILED),
    # HQ's preview of the newest head passed, what it stated left out of its report.
    "head-untold": _on_estate(_as_started, onto=_heads(lambda: example_estate.automation.HOST_UNTOLD)),
    # HQ's preview of the newest head ended, and the apply a person pressed from it runs, failed, or is
    # done and went on to release the apps the head changes, refused where something moved meanwhile.
    **{
        f"head-{at}": _on_estate(
            _head_applying(at),
            onto=_CHANGES if at != "applying" else _heads(lambda: example_estate.automation.HOST_CHANGES),
        )
        for at in (
            "applying",
            "apply-failed",
            "releasing",
            "released",
            "release-failed",
            "release-settled",
            "release-reapplied",
            "release-replaced",
            "release-readopted",
            "release-unnamed",
        )
    },
    # An agent's apply approved and done, the agent barred from releasing apps meanwhile.
    "head-release-barred": _on_estate(
        lambda owner: example_estate.automation.head_barred(web_principal(owner)), onto=_CHANGES
    ),
    # A passed preview of a head whose release holds an app HQ knows no release of.
    "head-release-unread": _on_estate(
        _as_started, onto=_heads(lambda: example_estate.automation.HOST_CHANGES, releases=True, unread=True)
    ),
    # HQ's preview of the newest head passed with changes, and an agent asks to apply it.
    "head-asked": _on_estate(lambda owner: example_estate.automation.head_asked(web_principal(owner)), onto=_CHANGES),
    # A previewed head that changes the machines and HQ's own playbooks: one approval for both.
    "head-change-waits": _on_estate(_as_started, onto=_ADOPTS),
    # A previewed head that changes the machines and a variables file every playbook reads.
    "head-varies": _on_estate(
        _as_started, onto=_heads(lambda: example_estate.automation.HOST_CHANGES, releases=True, varies=True)
    ),
    # That head's preview turned down, and why.
    "head-rejected": _on_estate(
        lambda owner: example_estate.automation.reject_preview(
            web_principal(owner), "Restarts the resolver before its standby is up."
        ),
        onto=_ADOPTS,
    ),
    # A previewed head that changes HQ's own playbooks alone, which a person adopts.
    "head-adoption-waits": _on_estate(
        _as_started, onto=_heads(lambda: example_estate.automation.HOST_IN_SYNC, adopts=True)
    ),
    # HQ's passed preview of a head whose change to its playbook was adopted on its own since, and its preview after it.
    "head-previewed-then-adopted": _on_estate(
        lambda owner: example_estate.automation.head_previewed_then_adopted(web_principal(owner)),
        onto=_heads(lambda: example_estate.automation.HOST_CHANGES, adopts=True),
    ),
    **{
        f"deploy-{at}": _on_estate(seeded_updates.deploying(state))
        for at, state in (("running", "running"), ("failed", "failed"), ("live", ""))
    },
    # HQ's next release waiting on production's reviewer.
    "deploy-held": _on_estate(lambda _owner: example_estate.work.awaiting_deploy()),
    # HQ's newest deploy refused by its rehearsal on production's copy.
    "deploy-rehearsal-failed": _on_estate(seeded_updates.rehearsal_refused),
    # HQ's newest deploy refused by root's hq-host: its image not signed by the compose workflow.
    "deploy-unsigned": _on_estate(seeded_updates.unsigned),
    # Two repositories failing on main: one in five jobs, one in a single job whose cause is a long line.
    "checks-failing": _on_estate(lambda _owner: example_estate.work.checks_failing()),
    # HQ's next release deploying a minute after the running one went live.
    "deploy-next": _on_estate(seeded_updates.deploying_next),
    # HQ's next release approved after waiting on its reviewer longer than a deploy may run, its deploy just begun.
    "deploy-approved-late": _on_estate(lambda _owner: example_estate.work.approved_late()),
    # HQ running its next release, main's newest commit, before GitHub records that deploy as ended.
    "deploy-restarted": _on_estate(lambda _owner: example_estate.work.restarted()),
    **{
        f"app-update-{at}": _on_estate(seeded_updates.opening(at), onto=_UPDATES)
        for at in ("asked", "running", "failed", "opened")
    },
    # The open app update's checks under way.
    "app-update-checks-running": _on_estate(seeded_updates.checks_running, onto=_UPDATES),
    # The open app update's checks failed, with nothing that says why.
    "app-update-checks-failed": _on_estate(seeded_updates.checks_failed(), onto=_UPDATES),
    # The open app update refused by its image scan: its new image brings a fixable vulnerability.
    "app-update-scan-refused": _on_estate(seeded_updates.checks_failed(refused=True), onto=_UPDATES),
    # The open app update in conflict with its base, which GitHub would refuse to merge.
    "app-update-conflicted": _on_estate(seeded_updates.conflicted, onto=_UPDATES),
    # App updates on two machines whose setup, one run for both, waits to be applied, failed or was turned down.
    "app-update-ahead-of-setup": _on_estate(_as_started, onto=_AHEAD),
    "app-update-setup-failed": _on_estate(
        lambda owner: example_estate.automation.apply_failed(web_principal(owner)), onto=_AHEAD
    ),
    "app-update-setup-rejected": _on_estate(
        lambda owner: example_estate.automation.reject_preview(
            web_principal(owner), "The journal keeps its size for now."
        ),
        onto=_AHEAD,
    ),
    # An open update that changes its machine's setup, which its release follows, its approval held.
    "app-update-changes-setup": _on_estate(seeded_updates.setup_changing, onto=_SETTINGS),
    # An app whose default branch changed a setting its release reads, and no image.
    "app-update-settings": _on_estate(_as_started, onto=_SETTINGS),
    # GitHub's events of example/homelab since its read: a push, a run under way and a pull request opened.
    "github-told": _on_estate(lambda _owner: example_estate.events.github_told()),
    # An open update of the sources the built app's image is built from, checks passing.
    "app-update-source": _on_estate(seeded_updates.source_update, onto=_UPDATES),
    # The thumbnailer's Fix pressed: its checks running, one failed, or passed and applied.
    **{
        f"fix-{at}": _on_estate(seeded_updates.fixing(at), onto=_UPDATES)
        for at in ("checking", "checks-failed", "applied")
    },
    # A site published at the edge machine, and that machine behind its folder in git, in each state either can be in.
    **{f"site-{at}": _on_estate(seeded_updates.site_left(at)) for at in (*_SITES, *_SERVERS)},
    **{f"site-{at}": _on_estate(seeded_updates.site_left(at), onto=_CHANGES) for at in _SETUPS},
    # An app's form sent from Services or the app's own page, in each state its change can be in.
    **{f"form-{at}": _on_estate(seeded_updates.form_sent(at)) for at in _FORMS},
    **{f"form-{at}": _on_estate(seeded_updates.form_sent(at), onto=_IN_SYNC) for at in ("waits", "done")},
    # A path of the machine's firewall changed from its page: its preview says more than that, or that alone.
    **{f"firewall-{at}": _on_estate(seeded_updates.path_changed(at), onto=_IN_SYNC) for at in _FIREWALLS},
    # The same asked by the agent, where its approver's access to GitHub ended: merged as HQ's App.
    **{f"firewall-{at}-as-app": _on_estate(_as_app(at), onto=_IN_SYNC) for at in ("agent-asked", "agent-done")},
    # Applied only by a playbook written for another machine.
    "app-updates-elsewhere": _on_estate(seeded_updates.updates_elsewhere),
    # The merged app released on its machine by another playbook than the one that applies updates.
    "app-update-released-elsewhere": _on_estate(seeded_updates.released_elsewhere, onto=_UPDATES),
    # A fresh install: its one signed-up user, and nothing else.
    # The estate with its optional sections off: what a page draws of them is a defect.
    "sections-off": _on_estate(_sections_off),
    # A new install: nothing recorded, and its optional sections yet to be enabled.
    "empty": Seed(_sections_off),
    "small": Seed(
        _small,
        frozendict(
            SEVERINO_SEAL_PUBLIC_KEY=_SET_UP["SEVERINO_SEAL_PUBLIC_KEY"],
            SEVERINO_TRUSTED_NETWORKS=("127.0.0.0/8", "::1/128", "10.0.0.0/8"),
            SEVERINO_TRUSTED_PROXIES=("127.0.0.0/8", "::1/128"),
        ),
        request=lambda: small.REQUEST,
    ),
    # Years of records, to measure pages at the size they grow to.
    "scale": Seed(lambda owner: bench.seed(owner=owner), at_scale=lambda owner, scale: bench.seed(scale, owner=owner)),
    # Those years, with the log, jobs and runs a busy year leaves: the lists of history at their size.
    "busy": Seed(lambda owner: bench.busy(owner=owner), at_scale=lambda owner, scale: bench.busy(scale, owner=owner)),
}


def register(name: str, seed: Seed) -> None:
    if name in SEEDS:
        raise ValueError(f"A data set is already named {name!r}.")
    SEEDS[name] = seed


def get(name: str) -> Seed:
    if name not in SEEDS:
        raise LookupError(f"No data set is named {name!r}; the known ones are {', '.join(SEEDS)}.")
    return SEEDS[name]


def _refuse_held() -> None:
    # Merging example rows into real ones would leave a database that is
    # neither, so one that already holds a record is refused and left as it was.
    if held := records_held():
        raise SeedRefused(
            f"This database already holds records, so nothing was seeded: {counted(held)}. "
            "seed fills an empty database and never merges, so a new database takes this set."
        )


def _begin(seed: Seed, owner: AbstractBaseUser) -> Shared:
    """What every set starts from in a database that holds none: every section enabled, and nothing written yet."""

    _refuse_held()
    every_section_on()
    return Shared(seed.settings, (), owner)


def every_section_on() -> None:
    """Enable every optional section, as nobody's act: how the set's install began."""

    SectionChoice.objects.bulk_create(
        (SectionChoice(section=group, on=True) for group in section_choice.GROUPS), ignore_conflicts=True
    )
    switched_on.catch_up()


def _write(seed: Seed, owner: AbstractBaseUser, namespace: UUID = _PLANTED) -> None:
    with example_estate.automation.numbered(namespace):
        seed.plant(owner)
    example_estate.automation.date_instances()


def plant(name: str, owner: AbstractBaseUser, scale: float | None = None) -> None:
    """The named set written into this database, owned by ``owner``, at
    ``scale`` where given; refused whole, before anything is written, by a
    database that holds a record or a scale the set does not have."""

    seed = get(name)
    if scale is not None and seed.at_scale is None:
        raise SeedRefused(f"The {name} set has no scale, so nothing was seeded.")
    begun = _begin(seed, owner).begun(name)
    if scale is None:
        begun._write(name)
    elif seed.at_scale is not None:
        seed.at_scale(owner, scale)
        example_estate.automation.date_instances()


@dataclass(frozen=True)
class Shared:
    """One build of the starts ``written`` so far, which every set written onto them under ``settings`` shares, and
    the example owner of all of them."""

    settings: Mapping[str, str | tuple[str, ...]]
    written: tuple[Seed, ...]
    owner: Any

    def _left(self, name: str) -> tuple[Seed, ...]:
        """The starts of the named set yet to be written."""

        seed = get(name)
        at = len(self.written)
        if seed.settings != self.settings or seed.starts[:at] != self.written:
            raise LookupError(f"The {name} set is written onto another start, or shown under other settings.")
        return seed.starts[at:]

    def onto(self, *starts: Seed) -> Self:
        """This build with each of ``starts`` written on it, which draws ids of its own by how deep it is."""

        for start in starts:
            _write(start, self.owner, uuid5(_PLANTED, str(len(start.starts))))
        return replace(self, written=(*self.written, *starts))

    def begun(self, name: str) -> Self:
        """This build with every start of the named set written."""

        return self.onto(*self._left(name))

    def _write(self, name: str) -> None:
        self.begun(name)
        _write(get(name), self.owner)
        # The catalog it adopted, not the set before's, which its rollback left this process holding.
        automation_adoption.catch_up()

    @contextmanager
    def holding(self, name: str) -> Iterator[Any]:
        """The named set, its writes undone as the block ends; the owner is yielded.

        A test's clock ticks only as it is read (``isolation_testing``), so a
        set written long after its base was built stands as it would the
        moment after.
        """

        with thrown_away():
            self._write(name)
            yield self.owner

    def each(self, names: Iterable[str]) -> Iterator[tuple[str, Any]]:
        """Each named set held in turn, those that start alike on one build of that start."""

        onward: dict[tuple[Seed, ...], list[str]] = {}
        for name in names:
            onward.setdefault(self._left(name)[:1], []).append(name)
        for name in onward.pop((), ()):
            with self.holding(name) as owner:
                yield name, owner
        for start, members in onward.items():
            with thrown_away():
                yield from self.onto(*start).each(members)


@contextmanager
def shared(name: str) -> Iterator[Shared]:
    """What the named set is written onto, in this database with the set's
    settings in force: a class of tests that each write a set builds it once,
    in ``setUpTestData``, and each test holds its own (``Shared.holding``)."""

    seed = get(name)
    with override_settings(**seed.settings):
        owner = example_estate.example_owner()
        yield _begin(seed, owner).begun(name)


def each_built(names: Iterable[str]) -> Iterator[tuple[str, Any]]:
    """Each named set in turn in this database, with the example owner it
    yields and its settings in force, undone before the next (``Shared.each``)."""

    groups: dict[Any, list[str]] = {}
    for name in names:
        groups.setdefault(frozendict(get(name).settings), []).append(name)
    for settings_of, members in groups.items():
        with thrown_away(), override_settings(**settings_of):
            yield from _begin(get(members[0]), example_estate.example_owner()).each(members)


@contextmanager
def built(name: str) -> Iterator[Any]:
    """The one set a test or a class of them reads, in this database, owned by
    the example owner it yields, with its settings in force: a page rendered
    in the block is the one a server on that set answers."""

    with shared(name) as base:
        base._write(name)
        yield base.owner
