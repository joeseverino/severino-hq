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
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid5, uuid7

from django.apps import apps
from django.conf import settings
from django.db import transaction
lazy from django.contrib.auth.base_user import AbstractBaseUser
lazy from django.test import override_settings

lazy from hq.config import sandbox
lazy from hq.domains.content.models import ContentItem
lazy from hq.platform.application import automation_adoption
lazy from hq.platform.application.action_items import set_aside
lazy from hq.platform.application.app_update_flow import UPDATE as UPDATE_FLOW
lazy from hq.platform.application.dashboard import readable_queue
lazy from hq.platform.application.plugins import installed_integrations
lazy from hq.platform.application.projection import projection_scope
lazy from hq.platform.application.security import web_principal
lazy from hq.platform.core import bench, example_estate
lazy from hq.platform.core.attribution import outside_every_door
lazy from hq.platform.core.audit import stamped
lazy from hq.platform.core.example_estate import fix_steps, new_records, small, update_steps
lazy from hq.platform.core.middleware import request_operation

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
    database, or onto the example estate where ``on_estate``. Each setting is
    read from the environment variable of its name, so a server takes them as
    its environment and a test as settings."""

    plant: Callable[[Any], object]
    settings: Mapping[str, str | tuple[str, ...]] = frozendict()
    # Writes the set with every count multiplied by a scale, for a set that has one.
    at_scale: Callable[[Any, float], object] | None = None
    # Written after the example estate, so sets that differ only in what they
    # write onto it share one build of it (``each_built``).
    on_estate: bool = False
    # What a reader's request for its pages arrives with, by WSGI name.
    request: Callable[[], Mapping[str, Any]] = lambda: example_estate.REQUEST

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


def _read_empty(owner: AbstractBaseUser) -> None:
    """The example estate the moment its Docker environment answered a read
    with no containers, so the claim HQ makes about that is drawn."""

    example_estate.docker.read_empty()
    example_estate.infra.glance_failed()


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


def _images_left(owner: AbstractBaseUser) -> None:
    """The example estate with images nothing runs on its machine, so the
    finding about those HQ can remove, and its silence about those it keeps,
    are drawn."""

    example_estate.docker.images_left()


def _shell_free(owner: AbstractBaseUser) -> None:
    """The example estate with a container whose image holds no shell and
    runs no health check, so what HQ says Docker cannot check is drawn."""

    example_estate.docker.shell_free()


def _advised(owner: AbstractBaseUser) -> None:
    """The example estate with advisories against what runs and newer
    releases, so each upgrade a card can offer, or say is not worth making,
    is drawn."""

    example_estate.docker.advised()


def _rescanned(owner: AbstractBaseUser) -> None:
    """The example estate once a later scan found the commit adopted, so
    the procedures page has nothing to adopt."""

    example_estate.automation.rescanned()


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

    example_estate.automation.unattended()


def _unreached(owner: AbstractBaseUser) -> None:
    """The example estate with a machine the playbook worker has no login
    to, and a second shell connection whose sweep reads no Caddy route."""

    example_estate.infra.unreached()


def _fix_from_finding(owner: AbstractBaseUser) -> None:
    """The example estate once a playbook that fixes a finding ran from it, and left it standing."""

    example_estate.automation.fixed_from_finding(owner)


def _asked_from_finding(owner: AbstractBaseUser) -> None:
    """The example estate with the machine's restart waiting and none
    scheduled, and the agent's run of the playbook that restarts it, asked
    from that finding, waiting for the owner."""

    example_estate.infra.restart_unscheduled()
    example_estate.automation.asked_from_finding(owner)


def _held_run_moved(owner: AbstractBaseUser) -> None:
    """The example estate once the newest commit was adopted past the runs
    an agent asked for, so each held run says it changed and offers no
    Approve."""

    example_estate.automation.moved_since_asked(owner)


def _held_run_approved(ended: str) -> Callable[[Any], None]:
    """The example estate with an agent's held run waiting for the owner, or
    approved by them with its run left as ``ended`` says (``example_estate.automation.approved_held``)."""

    def seed(owner: AbstractBaseUser) -> None:
        example_estate.automation.approved_held(owner, ended)

    return seed


def _worker_image_missing(owner: AbstractBaseUser) -> None:
    """The example estate once a release stopped short on HQ's machine: the
    playbook worker's image is not there, so its unit failed and it stopped
    reporting, and the journal's mount never started."""

    _short_release()


def _short_release() -> None:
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


def _posture_short(owner: AbstractBaseUser) -> None:
    """The example estate with a repository short of the rules it is held
    to, so Repo rules draws a count under its total and the rules it fails."""

    example_estate.work.posture_short()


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


def _connection_aged(owner: AbstractBaseUser) -> None:
    """The example estate with a connection nobody read for weeks, its token
    run out, so the connections page draws a row out of date and an expiry
    past."""

    example_estate.infra.connection_aged()


def _connections_unused(owner: AbstractBaseUser) -> None:
    """The example estate before HQ used its ACME account or its events
    socket, so each is drawn not tested."""

    example_estate.infra.connections_unused()


def _certificate(days: int) -> Callable[[Any], None]:
    """The example estate with its certificate ``days`` from expiring."""

    def seed(owner: AbstractBaseUser) -> None:
        example_estate.infra.certificate_expires_in(days)

    return seed


def _renewal(ended: str) -> Callable[[Any], None]:
    """The example estate with its certificate's renewal left as ``ended`` says (``example_estate.infra.certificate_renewal``)."""

    def seed(owner: AbstractBaseUser) -> None:
        example_estate.infra.certificate_renewal(ended)

    return seed


def _pocket_id(state: example_estate.agents.PocketIDState) -> Callable[[Any], None]:
    """The example estate with HQ's manager client in Pocket ID not registered
    yet, refused after Pocket ID took its key, with a key the host's TPM no
    longer loads, registered with nothing set yet, or registered with what was
    right changed (``example_estate.agents.pocket_id_manager``); the estate
    itself holds it registered with every reading right."""

    def seed(owner: AbstractBaseUser) -> None:
        example_estate.agents.pocket_id_manager(state)

    return seed


def _not_saved(owner: AbstractBaseUser) -> None:
    example_estate.infra.certificate_not_saved()


def _retired(owner: AbstractBaseUser) -> None:
    """The example estate with an on-demand container stopped and another
    removed, each still proxied by name, so the machine's page and its
    containers are drawn with only what is listed there placed."""

    example_estate.infra.retired(web_principal(owner))


def _short_named(owner: AbstractBaseUser) -> None:
    """The example estate with the machine's tailnet device named as the LAN
    names a service, so the machine's page is drawn beside a DNS name
    spelled as one of its own names."""

    example_estate.network.short_named()


def _token_short(*, unread: bool) -> Callable[[AbstractBaseUser], None]:
    """The example estate with the Cloudflare token short of a permission, or
    with its grants not read, so the finding and the connections page draw
    the command that adds it."""

    return lambda _owner: example_estate.network.token_short(unread=unread)


def _tailnet_clients(owner: AbstractBaseUser) -> None:
    """The example estate with a client that updates itself, one only its
    owner updates and one the adopted playbook that updates Tailscale does,
    so who a Tailscale update is asked of is drawn."""

    example_estate.network.clients_updating()
    example_estate.automation.updates_tailscale(web_principal(owner))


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
    stands, and two acts that send no value, on a domain left to drift, so
    what each changes is told on the page it is approved from."""

    _neglected_domain(owner)
    example_estate.agents.asks_to_keep_and_raise(owner)
    example_estate.agents.asks_to_edit_the_server_s_record(owner)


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
        queue = readable_queue(web_principal(owner))
    set_aside(owner, [item["key"] for item in queue if item["notice"]], aside=True, current=queue)
    ContentItem.objects.create(title="A second example draft", slug="example-second-draft")


def _restart_asks_time(owner: AbstractBaseUser) -> None:
    """The example estate with the machine's restart waiting and none
    scheduled, and the adopted playbook that settles it asking the time, so
    the machine's page offers its press, whose form asks when."""

    example_estate.infra.restart_unscheduled()
    example_estate.automation.schedules_restarts(web_principal(owner))


def _restarting(stand: str) -> Callable[[Any], None]:
    """The example estate with the machine's restart waiting and none
    scheduled, the playbooks that check and schedule it adopted, and the
    restart standing as ``stand`` says (``example_estate.automation.restarting``)."""

    def seed(owner: AbstractBaseUser) -> None:
        example_estate.infra.restart_unscheduled()
        example_estate.automation.restarting(owner, stand)

    return seed


def _restart_waits(owner: AbstractBaseUser) -> None:
    """The example estate with the machine's restart waiting and none
    scheduled, a playbook that restarts it adopted, and the first item its
    owner may dismiss dismissed, so Needs you draws the restart's press, a
    machine offered a Tailscale update it already runs, and its Dismissed fold."""

    example_estate.infra.restart_unscheduled()
    example_estate.automation.restarts(web_principal(owner))
    with projection_scope():
        queue = readable_queue(web_principal(owner))
    dismissed = next(item for item in queue if not item.get("held") and not item["notice"])
    set_aside(owner, [dismissed["key"]], aside=True, current=queue)


def _approved(ended: str, *, paired: bool = False, built: bool = False) -> Callable[[Any], None]:
    """The example estate with the playbook that applies app updates
    adopted, and its app update approved and ended as ``ended`` says, so its
    container's Upgrade card draws that standing; given ``paired``, its pull
    request moves a second app too; given ``built``, it is the update of the
    app whose image its host builds."""

    def seed(owner: AbstractBaseUser) -> None:
        if built:
            _updates(owner)
        else:
            example_estate.automation.applies_updates(web_principal(owner), (example_estate.names.MACHINE,))
        update_steps.approval(owner, ended, paired=paired, built=built)

    return seed


# What ``_applied_and_dismissed`` dismisses beside the update it applied: an open problem of a container and of a machine.
DISMISSED = ("container-image-update", "unit-restarting")


def _applied_and_dismissed(owner: AbstractBaseUser) -> None:
    """The app update applied (``_approved``), and its row and each problem
    of ``DISMISSED`` dismissed, so the pages of what each is about and Needs
    you draw what is left of it."""

    _approved("applied")(owner)
    with projection_scope():
        queue = readable_queue(web_principal(owner))
    rules = (UPDATE_FLOW.name, *DISMISSED)
    set_aside(owner, [item["key"] for item in queue if item["rule"] in rules], aside=True, current=queue)


def _unlisted(owner: AbstractBaseUser) -> None:
    example_estate.work.unlisted()


def _deploying(state: str) -> Callable[[Any], None]:
    """The example estate with HQ's deploy at the controller's stage ``state``
    (``example_estate.work.deploying``), or live given ""."""

    def seed(owner: AbstractBaseUser) -> None:
        example_estate.work.deploying(state)

    return seed


def _rehearsal_refused(owner: AbstractBaseUser) -> None:
    example_estate.work.rehearsal_refused()


def _unsigned(owner: AbstractBaseUser) -> None:
    example_estate.work.unsigned()


def _deploying_next(owner: AbstractBaseUser) -> None:
    example_estate.work.deploying_next()


def _updates_out(_owner: AbstractBaseUser | None = None) -> None:
    """The example estate with an update of each app in a state of its own
    (``example_estate.work.update_states``): one open, one merged, one held."""

    example_estate.docker.updates_out()
    example_estate.work.update_states(example_estate.docker.OFFERED)


def _updates(owner: AbstractBaseUser, on: str = "") -> None:
    """The updates (``_updates_out``) applied by a playbook written for its
    machine, the agent's approval of the DNS server's update waiting for a
    person; or, given ``on``, applied only for that other machine, where
    every approval is refused, so none is held."""

    _updates_out()
    example_estate.automation.applies_updates(web_principal(owner), (on or example_estate.names.MACHINE,))
    if not on:
        update = example_estate.work.resolver_update(example_estate.docker.OFFERED)
        example_estate.automation.asks_to_approve(update, f"example/{example_estate.work.APPS}")


def _released_elsewhere(owner: AbstractBaseUser) -> None:
    """The updates (``_updates``), the merged app's released on its machine
    by another playbook, as the applier's last pull there says."""

    _updates(owner)
    example_estate.automation.released_elsewhere(web_principal(owner), example_estate.work.MERGED_APP)


def _updates_elsewhere(owner: AbstractBaseUser) -> None:
    """The updates (``_updates``) applied only by a playbook written for the edge machine."""

    _updates(owner, example_estate.names.EDGE)


def _opening(at: str) -> Callable[[Any], None]:
    """The update of each app (``_updates``), the one Renovate holds asked to
    open and left as ``at`` says (``update_steps.opening``)."""

    def seed(owner: AbstractBaseUser) -> None:
        _updates(owner)
        update_steps.opening(owner, at)

    return seed


def _login_refused(owner: AbstractBaseUser) -> None:
    """The update of each app (``_updates``), on a machine that refused the
    login its apply plays as when the worker last tried it."""

    _updates(owner)
    example_estate.automation.logins(refused=example_estate.names.MACHINE)


def _checks_running(owner: AbstractBaseUser) -> None:
    _updates(owner)
    update_steps.checks_running()


def _approve_held(owner: AbstractBaseUser) -> None:
    _updates(owner)
    example_estate.automation.in_the_way(web_principal(owner))


def _source_update(owner: AbstractBaseUser) -> None:
    _updates(owner)
    example_estate.work.source_update()


def _fixing(at: str) -> Callable[[Any], None]:
    """The update of each app (``_updates``), and the thumbnailer's Fix
    pressed and left as ``at`` says (``fix_steps.fixing``)."""

    def seed(owner: AbstractBaseUser) -> None:
        _updates(owner)
        fix_steps.fixing(owner, at)

    return seed


def _checks_failed(*, refused: bool = False) -> Callable[[Any], None]:
    def seed(owner: AbstractBaseUser) -> None:
        _updates(owner)
        update_steps.checks_failed(refused=refused)

    return seed


def _small(owner: AbstractBaseUser) -> None:
    """A set-up install without most of the tools HQ reads: no tailnet, no containers, no public DNS, no repositories."""

    small.seed(owner)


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
        request_operation(path, operation_id=uuid7().hex),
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


def _on_estate(plant: Callable[[Any], object], **settings: str) -> Seed:
    """The set ``plant`` writes onto the example estate, set up, with ``settings`` besides."""

    return Seed(plant, frozendict({**_SET_UP, **settings}), on_estate=True)


SEEDS: dict[str, Seed] = {
    "showcase": _on_estate(lambda _owner: None, SEVERINO_POSTURE="advanced"),
    # With an app update open and one merged, so a walk over it pays what an update row costs.
    "standard": _on_estate(_updates_out),
    "reading": _on_estate(_reading),
    "read-empty": _on_estate(_read_empty),
    "advised": _on_estate(_advised),
    "shell-free": _on_estate(_shell_free),
    "images-left": _on_estate(_images_left),
    "hq-as-run": _on_estate(_hq_as_run),
    "rescanned": _on_estate(_rescanned),
    "unadoptable": _on_estate(_unadoptable),
    "partly-adoptable": _on_estate(_partly_adoptable),
    "unattended": _on_estate(_unattended),
    "unreached": _on_estate(_unreached),
    # A fresh install whose playbook worker stopped reporting: the one serious
    # item, so the dashboard's Needs you card holds it alone, with its actions.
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
    # The same on a fresh install, so the dashboard's Needs you card holds what it raises.
    "worker-image-missing-alone": Seed(lambda _owner: _short_release()),
    "policy-change": _on_estate(_policy_change),
    "record-change": _on_estate(_record_change),
    "records-asked": _on_estate(_records_asked),
    "readings-aged": _on_estate(_readings_aged),
    "reading-awaits-adoption": _on_estate(_reading_awaits_adoption),
    "read-changed": _on_estate(_read_changed),
    "posture-short": _on_estate(_posture_short),
    "connection-aged": _on_estate(_connection_aged),
    "connections-unused": _on_estate(_connections_unused),
    # HQ's manager client in Pocket ID before the operator registers it, and
    # each way a registered one goes wrong.
    "pocket-id-unregistered": _on_estate(_pocket_id("unregistered")),
    "pocket-id-refused": _on_estate(_pocket_id("refused")),
    "pocket-id-unusable": _on_estate(_pocket_id("unusable")),
    "pocket-id-unset": _on_estate(_pocket_id("unset")),
    "pocket-id-drifted": _on_estate(_pocket_id("drifted")),
    "events-unread": _on_estate(_events_unread),
    "short-named": _on_estate(_short_named),
    "loopback-granted": _on_estate(_loopback_granted),
    "tailnet-clients": _on_estate(_tailnet_clients),
    "token-short": _on_estate(_token_short(unread=False)),
    "token-unread": _on_estate(_token_short(unread=True)),
    "retired": _on_estate(_retired),
    # The certificate before its renewal window opens, inside a week of expiry with its renewal not run, and past it.
    **{
        f"certificate-{at}": _on_estate(_certificate(days))
        for at, days in (("waiting", 60), ("overdue", 5), ("lapsed", -27))
    },
    # Its renewal not run with 5 days left, through a connection that only reads.
    "certificate-overdue-reading": _on_estate(_overdue_reading),
    # The certificate's renewal, queued by the controller inside its window,
    # under way, under way with 5 days left, failed or done.
    **{
        f"certificate-{ended}": _on_estate(_renewal(ended))
        for ended in ("renewing", "renewal-stuck", "renewal-failed", "renewed")
    },
    # The certificate whose last pass could not write its facts to its vault item.
    "certificate-not-saved": _on_estate(_not_saved),
    **{f"start-{ended}": _on_estate(_started(ended)) for ended in ("queued", "running", "done", "failed")},
    "neglected-domain": _on_estate(_neglected_domain),
    "mail-saved": _on_estate(_mail_saved),
    "mail-unset": _on_estate(_mail_unset),
    "mail-doubled": _on_estate(_mail_doubled),
    "mail-elsewhere": _on_estate(_mail_elsewhere),
    "glance-aged": _on_estate(_glance_aged),
    "glance-asked": _on_estate(_glance_asked),
    "glance-unanswered": _on_estate(_glance_unanswered),
    "refreshes-asked": _on_estate(_refreshes_asked),
    "stop-held": _on_estate(_stop_held),
    "restart-waits": _on_estate(_restart_waits),
    "restart-asks-time": _on_estate(_restart_asks_time),
    # A restart from HQ's check before it to HQ's check after it (``restart_flow``).
    **{f"restart-{stand}": _on_estate(_restarting(stand)) for stand in RESTART_STANDS},
    **{
        f"update-{ended}": _on_estate(_approved(ended))
        for ended in (
            "merging",
            "not-applied",
            "not-applied-merged-since",
            "applying",
            "applied",
            "applied-unread",
            "applied-behind",
            "applying-beside-stale",
            "apply-queued",
        )
    },
    "update-applied-dismissed": _on_estate(_applied_and_dismissed),
    # One pull request moving two apps, applying: its run a step of each app's update.
    "update-applying-paired": _on_estate(_approved("applying", paired=True)),
    # An update of the sources a built image comes from, which pins none, past the commit its merge made.
    **{f"update-built-{ended}": _on_estate(_approved(ended, built=True)) for ended in ("applying", "applied")},
    # The open app update's new image, whose publisher attaches no package list.
    "update-unlisted": _on_estate(_unlisted),
    # The open app update on a machine that refuses the login its playbook runs as.
    "update-login-refused": _on_estate(_login_refused),
    "app-updates": _on_estate(_updates),
    # HQ's preview of each head failed, then a person's preview of the newest passed.
    "head-superseded": _on_estate(lambda owner: example_estate.automation.head_superseded(web_principal(owner))),
    # A head whose change to its playbook waits for a person, which HQ has not previewed.
    "head-change-waits": _on_estate(lambda owner: example_estate.automation.head_change_waits(web_principal(owner))),
    # A person's passed preview of a head whose change to its playbook was adopted since, and HQ's preview after it.
    "head-previewed-then-adopted": _on_estate(
        lambda owner: example_estate.automation.head_previewed_then_adopted(web_principal(owner))
    ),
    **{
        f"deploy-{at}": _on_estate(_deploying(state))
        for at, state in (("running", "running"), ("failed", "failed"), ("live", ""))
    },
    # HQ's newest deploy refused by its rehearsal on production's copy.
    "deploy-rehearsal-failed": _on_estate(_rehearsal_refused),
    # HQ's newest deploy refused by root's hq-host: its image not signed by the compose workflow.
    "deploy-unsigned": _on_estate(_unsigned),
    # HQ's next release deploying a minute after the running one went live.
    "deploy-next": _on_estate(_deploying_next),
    # HQ's next release approved after waiting on its reviewer longer than a deploy may run, its deploy just begun.
    "deploy-approved-late": _on_estate(lambda _owner: example_estate.work.approved_late()),
    **{f"app-update-{at}": _on_estate(_opening(at)) for at in ("asked", "running", "failed", "opened")},
    # The open app update's checks under way.
    "app-update-checks-running": _on_estate(_checks_running),
    # The open app update's checks failed, with nothing that says why.
    "app-update-checks-failed": _on_estate(_checks_failed()),
    # The open app update refused by its image scan: its new image brings a fixable vulnerability.
    "app-update-scan-refused": _on_estate(_checks_failed(refused=True)),
    # GitHub's events of example/homelab since its read: a push, a run under way and a pull request opened.
    "github-told": _on_estate(lambda _owner: example_estate.events.github_told()),
    # The open app update's approval held by another run working on its machine.
    "update-approve-held": _on_estate(_approve_held),
    # An open update of the sources the built app's image is built from, checks passing.
    "app-update-source": _on_estate(_source_update),
    # The thumbnailer's Fix pressed: its checks running, one failed, or passed and applied.
    **{f"fix-{at}": _on_estate(_fixing(at)) for at in ("checking", "checks-failed", "applied")},
    # Applied only by a playbook written for another machine.
    "app-updates-elsewhere": _on_estate(_updates_elsewhere),
    # The merged app released on its machine by another playbook than the one that applies updates.
    "app-update-released-elsewhere": _on_estate(_released_elsewhere),
    # A fresh install: its one signed-up user, and nothing else.
    "empty": Seed(lambda _owner: None),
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


def _write(seed: Seed, owner: AbstractBaseUser) -> None:
    with example_estate.automation.numbered(_PLANTED):
        seed.plant(owner)
    example_estate.automation.date_instances()


def plant(name: str, owner: AbstractBaseUser, scale: float | None = None) -> None:
    """The named set written into this database, owned by ``owner``, at
    ``scale`` where given; refused whole, before anything is written, by a
    database that holds a record or a scale the set does not have."""

    seed = get(name)
    _refuse_held()
    if scale is None:
        if seed.on_estate:
            _estate(owner)
        _write(seed, owner)
    elif seed.at_scale is None:
        raise SeedRefused(f"The {name} set has no scale, so nothing was seeded.")
    else:
        seed.at_scale(owner, scale)
        example_estate.automation.date_instances()


def each_built(names: Iterable[str]) -> Iterator[tuple[str, Any]]:
    """Each named set in turn in this database, with the example owner it
    yields and its settings in force, rolled back before the next.

    Sets written on the estate under the same settings share one build of it,
    inside a savepoint, and each writes onto it inside a savepoint of its own:
    what a set holds is the estate and its own writes, as ``built`` gives it.
    A test's clock ticks only as the walk reads it (``isolation_testing``),
    so a set planted long after the estate it shares was built stands as it
    would the moment after.
    """

    groups: dict[tuple[bool, frozendict[str, str | tuple[str, ...]]], list[str]] = {}
    for name in names:
        seed = get(name)
        groups.setdefault((seed.on_estate, frozendict(seed.settings)), []).append(name)
    for (on_estate, held), members in groups.items():
        with override_settings(**held), transaction.atomic():
            owner = example_estate.example_owner()
            if on_estate:
                _refuse_held()
                _estate(owner)
            for name in members:
                with transaction.atomic():
                    if on_estate:
                        _write(get(name), owner)
                    else:
                        plant(name, owner)
                    # The catalog it adopted, not the set before's, which its rollback left this process holding.
                    automation_adoption.catch_up()
                    yield name, owner
                    transaction.set_rollback(True)
            transaction.set_rollback(True)


@contextmanager
def built(name: str) -> Iterator[Any]:
    """The named set in this database, owned by the example owner it yields,
    with its settings in force: a page rendered in the block is the one a
    server on that set answers."""

    with override_settings(**get(name).settings):
        owner = example_estate.example_owner()
        plant(name, owner)
        yield owner
