"""Each command that names what its record must meet, shown at work: a record
it runs on, and what breaks each thing it needs.

Walked by ``test_command_needs``, which a command with no example here fails.
"""

import json
from collections.abc import Mapping
from contextlib import AbstractContextManager
from copy import copy
from datetime import timedelta
from functools import partial
from typing import Any
from unittest import mock
from uuid import uuid4

from django.contrib.auth.models import User
from django.db.models import Model
from django.test import override_settings
from django.utils import timezone

from hq.domains.calendars.feeds import ADD as SUBSCRIBE, SUBSCRIPTION_KIND, SUBSCRIPTIONS
from hq.domains.contacts import inbox
from hq.domains.contacts.services import CONTACT_CHANGES_LIMIT, REVIEW
from hq.domains.contacts.tests.test_contacts import ACCOUNT, REF, _read, _row
from hq.domains.control_plane.models import (
    ApprovalRequest,
    CapabilityRule,
    ManagedResource,
    OperationRequest,
    ProviderConnection,
    WorkflowInstance,
)
from hq.domains.control_plane.observations.cloudflare import ACCESS_APP_KIND, WORKER_KIND
from hq.domains.control_plane.observations.host import UNIT_KIND
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.playbook_models import SourceProposal
from hq.domains.control_plane.provider_adapters.cloudflare import DNS_RECORD_KIND
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import PROVIDERS, validate_spec
from hq.domains.projects.models import Project
from hq.platform.core.example_estate import site_steps
from hq.platform.core.example_estate.names import FIREWALL, FORMS, MACHINE
from hq.platform.core.models import AgentIdentity, LinkedAccount, UpstreamReading
from hq.platform.core.testing import claimed, connection, declare, managing_everything, operator

from ..adoption import Unmanaged, unmanaged
from ..agent_access import AgentAccessCommand, set_agents_paused
from ..automation_adoption import operation_registry
from ..automation_heads import HEAD as HEAD_WAY
from ..capabilities import execute_capability
from ..cloudflare_fixes import CLOSE_WORKERS_DEV, REMOVE_ACCESS_NAME
from ..command_testing import ALREADY, MISSING, Broke, CommandExample
from ..firewall_change import REMOVE as REMOVE_PATH, SET as SET_PATH
from ..github_account import CONNECT as CONNECT_GITHUB, DISCONNECT as DISCONNECT_GITHUB
from ..github_estate_testing import check_runs
from ..head_moves import PREVIEW
from ..head_moves_testing import branch_read, move, ran_at
from ..infrastructure import DECLARABLE
from ..inventory_testing import store
from ..report_testing import certificate_served
from ..repository_forms import SEND
from ..resource_operations import ACTION_CAPABILITY
from ..security import Capability, Principal, agent_subject, mcp_principal, web_principal
from ..site_loads import APPROVE, LOAD
from ..site_publish import PUBLISH, REMOVE
from ..tailnet import POLICY_KIND
from ..zone_fixes import CLEAR_CHALLENGES, RAISE_TLS
from .finding_examples.connections.findings import TAILNET
from .finding_examples.site_flow import REPOSITORY, site_server
from .finding_examples.tailnet_findings import PROXY, a_machine, bound, loopback
from .procedures import (
    APP,
    AT_REVISION,
    RESTART_RUN,
    SOURCE,
    adopted,
    catalog,
    manifest,
    procedure,
    reported,
    run_payload,
    scan_found,
)
from .test_app_update_approval import APP as UPDATED, HEAD
from .test_app_updates import PINNED, UPDATER, arranged, moved, pull
from .test_approvals import POLICY_KEY, declare_policy
from .test_cloudflare_fixes import APPLICATION, every_answer_read, worker
from .test_container_standard import KEPT, runtime
from .test_dependency_updates import HELD, ran
from .test_github_estate import store as github
from .test_paths import record as dns_record
from .test_zone_fixes import renewing
from .writers import keyed

KEY = "example-record"
RESTART_CONTAINER = ACTION_CAPABILITY[OperationRequest.Action.RESTART]
DNS = {
    "zone": "example.com",
    "name": "app.example.com",
    "record_type": "A",
    "content": "192.0.2.10",
}
MOVED = {**DNS, "content": "192.0.2.20"}
# Changed from its own page alone, and written by its source alone.
# One a page lists: a record that stands only for its own work is on none.
WITHHELD = next(kind for kind, provider in PROVIDERS.items() if provider.withheld and not provider.ends_with)
SOURCED = next(kind for kind in DECLARABLE if PROVIDERS[kind].sourced is not None)

public_dns = partial(override_settings, SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=False)


def record(kind: str, spec: Mapping[str, Any], **fields: Any) -> str:
    managing_everything(("cloudflare_api", "example-dns"))
    declare(KEY, kind, validate_spec(kind, dict(spec)), **fields)
    return KEY


def changed(model: type[Model], **fields: Any) -> Broke:
    """The one record stored, as something else changed it."""

    return partial(model.objects.update, **fields)


def gone(model: type[Model]) -> Broke:
    return lambda: model.objects.all().delete()


def only_read() -> None:
    ProviderConnection.objects.update(manages=False)


def being_removed() -> None:
    OperationRequest.objects.create(
        resource=ManagedResource.objects.get(key=KEY), action=OperationRequest.Action.DELETE
    )


def container(**running: Any) -> None:
    store(CONTAINER_KIND, {"name": "example-web", "host": "example-edge", "state": "running", "ports": [], **running})


def example_container() -> str:
    container()
    return record(
        CONTAINER_KIND, {"connection_ref": "example-portainer", "host": "example-edge", "name": "example-web"}
    )


def example_worker() -> str:
    managing_everything(("cloudflare_api", "example-dns"))
    store(WORKER_KIND, worker(on=True))
    return "example-worker"


def a_person() -> Principal:
    return Principal("example-owner", "web", frozenset(Capability))


# A person's own decision, which no agent's call of it waits for.
person_decides = partial(CommandExample, alone=a_person)


def held_request(asker: Principal | None = None) -> dict[str, str]:
    """A restart an agent asked for, which waits for a person."""

    asker = asker or mcp_principal()
    CapabilityRule.objects.create(
        subject=agent_subject(asker), capability=RESTART_CONTAINER, rule=CapabilityRule.Rule.APPROVE
    )
    asked = execute_capability(RESTART_CONTAINER, keyed(), principal=asker, target=example_container())
    return {"approval_id": asked["approval"]["id"]}


def agents_paused() -> None:
    set_agents_paused(AgentAccessCommand(paused=True), principal=web_principal(operator()))


def waiting_run() -> dict[str, str]:
    """Work an agent asked for that no worker has claimed."""

    record(DNS_RECORD_KIND, DNS)
    asker = mcp_principal()
    operation = OperationRequest.objects.create(
        resource=ManagedResource.objects.get(key=KEY),
        action=OperationRequest.Action.RECONCILE,
        requested_actor=asker.actor,
        requested_interface=asker.interface,
        requested_person_key=asker.person_key,
    )
    return {"operation_id": str(operation.pk)}


PASSED = {"state": OperationRequest.State.SUCCEEDED, "completed_at": timezone.now()}


in_sync = {
    "stated": {"readings": {APP: {"host.recap": [{"host": APP, "ok": 9, "changed": 0, "unreachable": 0, "failed": 0}]}}}
}


def passed_preview() -> dict[str, str]:
    asked = execute_capability(RESTART_RUN, keyed(run_payload(check=True)), principal=a_person())
    OperationRequest.objects.update(**PASSED)
    return {"operation_id": asked["operation"]["id"]}


def preview_decided(command: str, **asked: str) -> Broke:
    """The one preview, as a person's press of ``command`` left it."""

    def broke() -> None:
        sent = keyed({"operation_id": str(OperationRequest.objects.get().pk), **asked})
        assert execute_capability(command, sent, principal=a_person())["ok"], command

    return broke


def previewed_at(revision: str) -> Broke:
    def broke() -> None:
        for operation in OperationRequest.objects.all():
            operation.input = {**operation.input, "revision": revision}
            operation.save(update_fields=["input"])

    return broke


def previewed_since() -> None:
    """The playbook previewed at a newer head, whose preview is the one its way stands on."""

    first = OperationRequest.objects.get()
    for number, preview in enumerate((first, copy(first))):
        preview.instance = WorkflowInstance.objects.create(workflow=HEAD_WAY.name, key=f"example@{number}")
        preview.pk = first.pk if number == 0 else uuid4()
        preview.idempotency_key = f"example-preview-{number}"
        preview.save()


def worker_silent() -> None:
    UpstreamReading.objects.update(observed_at=timezone.now() - timedelta(days=1))


no_login = partial(mock.patch, "hq.platform.application.playbook_reach.runner_reaches", return_value=frozenset())


def scanned() -> dict[str, int]:
    """A scan of the playbooks that found one HQ has not adopted."""

    return {"proposal": scan_found(catalog(procedure("logs"))).pk}


def waiting_head() -> dict[str, str]:
    """The head of the playbooks' branch, pushed there since the previewed playbook last ran."""

    previewed = manifest(id="example.host_apply", inputs=AT_REVISION, hosts=(APP,), previews_head=True)
    adopted(*operation_registry().values(), previewed)
    ran_at(previewed.id, "0" * 40)
    branch_read(SOURCE, HEAD, [move("0" * 40, HEAD, how="push")])
    scan_found(catalog(*map(reported, operation_registry().values()), revision=HEAD))
    return {"operation": previewed.id, "revision": HEAD}


def scan_of_the_adopted() -> None:
    found = [reported(each) for each in operation_registry().values()]
    SourceProposal.objects.update(procedures=found, files=[])


def example_agent() -> str:
    AgentIdentity.objects.create(client_id="example-agent", interfaces=["mcp"], granted=["read"])
    return "example-agent"


def github_connected() -> str:
    LinkedAccount.objects.create(
        user=User.objects.get(), provider="github", login="example", account_id="42", grant="example-grant"
    )
    return ""


def lost_connection() -> str:
    connection("cloudflare_api", REF, reachable=False, unreported_at=timezone.now())
    return REF


def message() -> int:
    connection("cloudflare_api", REF, manages=True)
    _read(_row(1))
    return 1


def full_backlog() -> None:
    others = range(2, 2 + CONTACT_CHANGES_LIMIT)
    _read(*map(_row, (1, *others)))
    declare(
        inbox.DECLARATION_KEY,
        inbox.DECLARATION,
        {
            "connection_ref": REF,
            "account_id": ACCOUNT,
            "database_id": "uuid-1",
            "database": "contacts",
            "reviews": [
                {"id": at, "status": "read", "assigned_to": "", "admin_notes": "", "updated_at": "2026-07-19 12:00:00"}
                for at in others
            ],
        },
    )


no_seal = partial(override_settings, SEVERINO_SEAL_PUBLIC_KEY="")


def every_calendar() -> None:
    for at in range(SUBSCRIPTIONS):
        declare(f"example-calendar-{at}", SUBSCRIPTION_KIND, {"name": f"Example {at}"})


def opted_in() -> str:
    Project.objects.create(
        name="Example", slug="example", repository_url="https://github.com/example/app", dependency_updates=True
    )
    return ""


def found_live(kind: str = DNS_RECORD_KIND, *, manages: bool = True) -> Unmanaged:
    managing_everything(("cloudflare_api", "example-dns"))
    store("cloudflare.zone", {"zone": "example.com", "connection_ref": "example-dns"})
    store(DNS_RECORD_KIND, dns_record("app.example.com", "A", "192.0.2.10"))
    return next(item for item in unmanaged() if item.kind == kind)


def one_found() -> dict[str, str]:
    found = found_live()
    return {"kind": found.kind, "hostname": found.hostname, "token": found.token}


def domain_found() -> dict[str, str]:
    found = found_live("cloudflare.zone")
    return {"zone": "example.com", "token": found.token}


def service_found() -> dict[str, str]:
    return {"hostname": found_live().hostname}


def not_taken_on() -> AbstractContextManager[Any]:
    """The type of record as HQ is before it manages it."""

    return mock.patch.object(type(PROVIDERS[DNS_RECORD_KIND]), "adoption_gap", "Example gap.")


FOUND_LIVE: Mapping[str, Broke] = {
    "kind-taken-on": not_taken_on,
    "read-to-manage": only_read,
    MISSING: gone(ProviderInventory),
}


def changed_live() -> str:
    store("tailscale.device", {"name": "a-box", "key_expires": "", "tags": []})
    return record(
        "tailscale.device", {"connection_ref": "", "node_id": "a-box", "name": "a-box", "key_expiry_disabled": False}
    )


def tls_settings(mine: str, other: str) -> None:
    """The encryption mode of the domain and of another, as the sweep read them."""

    store(
        "cloudflare.zone",
        *(
            {"connection_ref": "example-dns", "zone": zone, "posture": {"ssl": mode, "min_tls_version": "1.2"}}
            for zone, mode in (("example.com", mine), ("example.net", other))
        ),
    )


def domain() -> str:
    managing_everything(("cloudflare_api", "example-dns"))
    tls_settings("full", "strict")
    store(DNS_RECORD_KIND, dns_record("_acme-challenge.example.com", "TXT", '"example-token"', proxied=False))
    declare(KEY, "cloudflare.zone", {"zone": "example.com"})
    return KEY


# A wildcard's names are not HQ's to say, and neither is a name in a domain it does not read.
NO_ONE_NAME = ("*.gone.example.com", "login.example.net")


def gone_name() -> str:
    managing_everything(("cloudflare_api", "example-dns"))
    store(ACCESS_APP_KIND, {**APPLICATION, "destinations": [*APPLICATION["destinations"], *NO_ONE_NAME]})
    every_answer_read()
    return "gone.example.com"


def answered_again() -> None:
    store(DNS_RECORD_KIND, dns_record("*.example.com", "A", "198.51.100.20"))


def one_refused(kind: str) -> Broke:
    """``kind`` read through one connection and refused to another, whose records HQ never held."""

    refused = {"part": "", "refusal": "", "reason": "unreachable", "scope": "", "connection_ref": "example-other"}
    return lambda: store(kind, *ProviderInventory.objects.get(kind=kind).records, refused_parts=[refused])


def offers_route(**said: Any) -> str:
    managing_everything()
    device = {"node_id": "nROUTER", "name": "example-router"}
    routes = {"advertised_routes": ["198.51.100.0/24"], "enabled_routes": []}
    store(TAILNET_KIND, {**device, "key_expires": "", **routes, **said})
    return record(TAILNET_KIND, device) if not said else KEY


def tailnet_policy(**parts: Any) -> str:
    managing_everything()
    written = {
        "groups": {"group:empty": []},
        "grants": [{"src": ["group:empty"], "dst": ["tag:server"], "ip": ["tcp:22"]}],
        **parts,
    }
    declare_policy(json.dumps(written))
    return POLICY_KEY


DRIFTED = [{"type": "Drifted", "status": True, "reason": "Drifted", "message": "differs"}]


def drifted() -> None:
    ManagedResource.objects.filter(key=POLICY_KEY).update(conditions=DRIFTED)


def policy_reads(document: Mapping[str, Any]) -> Broke:
    return lambda: ManagedResource.objects.filter(key=POLICY_KEY).update(spec={"document": json.dumps(document)})


def loopback_grant() -> str:
    """A grant to a port its machine binds to loopback alone."""

    granted = {"src": ["example-mac"], "dst": ["example-host"], "ip": ["tcp:443", "tcp:5432"]}
    readings = loopback(PROXY, ("example-db", bound("127.0.0.1")), grants=(granted,)).readings
    (read,) = readings[POLICY_KIND]
    managing_everything()
    declare_policy(read["document"])
    a_machine()
    for kind, records in readings.items():
        store(kind, *records)
    return POLICY_KEY


def shut_path() -> str:
    tailnet_policy()
    connection("tailscale", "example-tailnet")
    for kind, devices in TAILNET.items():
        store(kind, *devices)
    consumer = {"domain": "app.example.com", "endpoint": "100.64.0.2", "port": "443"}
    declare(KEY, CERTIFICATE_KIND, status=certificate_served(unreachable=[consumer]))
    return KEY


def site_served() -> dict[str, str]:
    """A site there that a line in git holds."""

    site_server(sites=[{"name": site_steps.SITE, "snippet": "app", "upstream": "3001", "note": ""}])
    return {"hostname": site_steps.SITE}


# The commit that changed it brings a setup, which waits to be applied (``setup_of``).
a_setup_waits = partial(mock.patch, "hq.platform.application.site_loads.setup_of")


def caddyfile_waits() -> dict[str, str]:
    """A site published there, whose server waits on the Caddyfile merged with it."""

    site_server()
    site_steps.publishing(operator(username="publisher"), site_steps.WAITS)
    return {"repository": REPOSITORY, "caddyfiles": site_steps.CADDYFILE}


def files_refused() -> None:
    """The server refused what git holds, naming the file that is why."""

    site_steps.stands(operator(username="loader"), site_steps.LOAD_REFUSED)


def firewall_listed() -> dict[str, Any]:
    """A machine whose firewall's paths a repository lists, one as it stands."""

    managing_everything()
    declare("example-host", "machine", {"name": MACHINE, "addresses": ["192.0.2.10"]})
    github(firewalls=[FIREWALL])
    path = next(each for each in FIREWALL["paths"] if not each["fixed"])
    said = {"source": path["source"]["name"], "target": path["target"]["name"], "reason": path["reason"]}
    return {"server": MACHINE, "name": path["name"], "protocols": path["protocols"], **said}


def path_listed() -> dict[str, str]:
    """That path alone, by what names it."""

    said = firewall_listed()
    return {"server": said["server"], "name": said["name"]}


def form_offered() -> dict[str, str]:
    """The form a repository HQ may change offers, by what names it."""

    managing_everything()
    url = "https://github.com/example/alpha"
    Project.objects.create(name="Example", slug="example", repository_url=url, dependency_updates=True)
    github(forms=FORMS)
    return {"repository": "example/alpha", "form": "new-app"}


def update_open(**changed: Any) -> dict[str, Any]:
    """The open pull request of an app's update, by the fields that name it."""

    managing_everything()
    arranged({**pull(moves=[moved()]), **changed})
    return {"repository": "example/alpha", "number": 7}


def update_merged() -> dict[str, Any]:
    """An app that runs a pin from before the one its default branch holds."""

    managing_everything()
    arranged()
    path = "compose/app/compose.yaml"
    head = {"head": {"sha": HEAD}, "compose_images": [{"path": path, "service": "app", "image": PINNED}]}
    github(compose=[path], updater=UPDATER, **head)
    return {"repository": "example/alpha", "app": "app"}


def update_held() -> dict[str, Any]:
    """An app whose update Renovate holds a branch for."""

    Project.objects.create(
        name="Example", slug="example", repository_url="https://github.com/example/alpha", dependency_updates=True
    )
    managing_everything()
    arranged()
    github(compose=["compose/app/compose.yaml"])
    ran(HELD)
    return {"repository": "example/alpha", "app": "app"}


def runs_as_root(user: str = "") -> dict[str, Any]:
    """A container that fails a hardening check, whose Compose file is in a repository HQ reads."""

    managing_everything()
    arranged()
    store("portainer.runtime", runtime("app", service="app", **{**KEPT, "user": user}))
    github(compose=["compose/app/compose.yaml"], updater=UPDATER)
    return {"address": f"{UPDATED}:app", "check": "not-root"}


OUTSIDE = {"path": ".github/workflows/ci.yml", "app": ""}


EXAMPLES = (
    CommandExample(
        command="infrastructure.resource.update",
        kept=partial(record, DNS_RECORD_KIND, DNS),
        payload={"key": KEY, "kind": DNS_RECORD_KIND, "spec": MOVED},
        breaks={
            "edited-here": changed(ManagedResource, kind=WITHHELD),
            "public-dns": public_dns,
            "connection-writes": only_read,
            "of-its-source": changed(ManagedResource, kind=SOURCED),
            ALREADY: changed(ManagedResource, spec=validate_spec(DNS_RECORD_KIND, MOVED)),
        },
        sent=frozenset({"public-dns", "connection-writes", "of-its-source", ALREADY}),
    ),
    CommandExample(
        command=ACTION_CAPABILITY[OperationRequest.Action.RECONCILE],
        kept=partial(record, DNS_RECORD_KIND, DNS),
        breaks={
            "stays": being_removed,
            "switched-on": changed(ManagedResource, enabled=False),
            "connection-writes": only_read,
            "public-dns": public_dns,
            "takes-verb": changed(ManagedResource, kind="cloudflare.zone"),
        },
    ),
    CommandExample(
        command=RESTART_CONTAINER,
        kept=example_container,
        breaks={"unit-in-reach": partial(container, unit="example-web.service")},
    ),
    CommandExample(
        command=CLOSE_WORKERS_DEV,
        kept=example_worker,
        breaks={
            "worker-account": partial(store, WORKER_KIND, {**worker(on=True), "account_id": ""}),
            "worker-custom-domain": partial(store, WORKER_KIND, worker(on=True, domains=())),
            "public-dns": public_dns,
            ALREADY: partial(store, WORKER_KIND, worker(on=False)),
        },
    ),
    CommandExample(
        command="infrastructure.resource.remove",
        kept=partial(record, DNS_RECORD_KIND, DNS),
        breaks={
            "takes-verb": changed(ManagedResource, kind=CERTIFICATE_KIND),
            "hqs-to-write": changed(ManagedResource, kind=UNIT_KIND),
        },
    ),
    CommandExample(
        command="infrastructure.resource.stop",
        kept=partial(record, CONTAINER_KIND, {"connection_ref": "example-portainer", "host": "edge", "name": "app"}),
        breaks={},
    ),
    CommandExample(
        command="infrastructure.resource.accept_observed",
        kept=changed_live,
        breaks={"nothing seen": gone(ProviderInventory)},
    ),
    CommandExample(command="infrastructure.resource.adopt", kept=one_found, breaks=FOUND_LIVE),
    CommandExample(command="infrastructure.zone.adopt", kept=domain_found, breaks={MISSING: gone(ProviderInventory)}),
    CommandExample(
        command="infrastructure.service.adopt",
        kept=service_found,
        breaks={"service-managed": only_read, MISSING: gone(ProviderInventory)},
    ),
    CommandExample(command=RAISE_TLS, kept=domain, breaks={"none stronger": partial(tls_settings, "strict", "full")}),
    CommandExample(command=CLEAR_CHALLENGES, kept=domain, breaks={"being issued": renewing}),
    CommandExample(
        command=REMOVE_ACCESS_NAME,
        kept=gone_name,
        breaks={
            "name-unanswered": answered_again,
            "DNS unread": lambda: ProviderInventory.objects.filter(kind=DNS_RECORD_KIND).update(reachable=False),
            "one connection's DNS unread": one_refused(DNS_RECORD_KIND),
        },
        never=NO_ONE_NAME,
    ),
    CommandExample(
        command="tailnet.routes.approve",
        kept=offers_route,
        breaks={
            "routes-waiting": partial(offers_route, enabled_routes=["198.51.100.0/24"]),
            "routes unread": partial(offers_route, advertised_routes=None),
            "device unread": gone(ProviderInventory),
        },
    ),
    CommandExample(
        command="tailnet.policy.remove_empty_groups",
        kept=tailnet_policy,
        breaks={"drifted": drifted, "no empty group": policy_reads({"grants": []})},
    ),
    CommandExample(
        command="tailnet.policy.loopback_ports.remove",
        kept=loopback_grant,
        breaks={"no such port": policy_reads({"grants": []})},
    ),
    CommandExample(command="tailnet.reach.allow", kept=shut_path, breaks={"drifted": drifted}),
    person_decides(
        command="approval.approve",
        kept=held_request,
        breaks={
            "request-undecided": changed(
                ApprovalRequest, state=ApprovalRequest.State.REJECTED, decided_at=timezone.now()
            ),
            "asker-unstopped": agents_paused,
            MISSING: gone(ApprovalRequest),
        },
    ),
    CommandExample(
        command="approval.withdraw", kept=held_request, breaks={MISSING: gone(ApprovalRequest)}, alone=mcp_principal
    ),
    CommandExample(
        command="automation.run.cancel",
        kept=waiting_run,
        breaks={
            "run-unclaimed": lambda: OperationRequest.objects.update(**claimed()),
            "run-unended": changed(OperationRequest, **PASSED),
            MISSING: gone(OperationRequest),
        },
    ),
    CommandExample(
        command=RESTART_RUN,
        kept=str,
        payload=run_payload(),
        breaks=(
            asks := {
                "no login": no_login,
                "disabled": changed(ManagedResource, enabled=False),
                "worker silent": worker_silent,
            }
        ),
        # Each is of the machines its form names.
        sent=frozenset(asks),
    ),
    CommandExample(
        command="automation.run.apply",
        kept=passed_preview,
        breaks={
            "preview-ended": changed(OperationRequest, state=OperationRequest.State.QUEUED),
            "preview-passed": changed(OperationRequest, state=OperationRequest.State.FAILED),
            "preview-current": previewed_at("1" * 40),
            "preview-newest": previewed_since,
            "preview-changes": changed(OperationRequest, result=in_sync),
            "preview-unrejected": preview_decided("automation.run.reject", reason="Not on a Friday"),
            "disabled": changed(ManagedResource, enabled=False),
            MISSING: gone(OperationRequest),
        },
    ),
    CommandExample(command=PREVIEW, kept=waiting_head, breaks={MISSING: lambda: branch_read(SOURCE, "1" * 40, [])}),
    CommandExample(
        command="automation.run.reject",
        kept=passed_preview,
        payload={"reason": "Not on a Friday"},
        breaks={
            "preview-ended": changed(OperationRequest, state=OperationRequest.State.QUEUED),
            "preview-passed": changed(OperationRequest, state=OperationRequest.State.FAILED),
            "preview-unapplied": preview_decided("automation.run.apply"),
            MISSING: gone(OperationRequest),
        },
    ),
    person_decides(
        command="automation.source.adopt",
        kept=scanned,
        breaks={"change-adoptable": changed(SourceProposal, verified=False), MISSING: gone(SourceProposal)},
    ),
    person_decides(
        command="automation.source.reject",
        kept=scanned,
        breaks={"change-waits": scan_of_the_adopted},
    ),
    # Their own account, which no agent connects or ends.
    CommandExample(
        command=CONNECT_GITHUB,
        kept=str,
        payload={"code": "example-code", "verifier": "example-verifier", "redirect_uri": "https://hq.example.com/"},
        alone=lambda: web_principal(operator()),
        breaks={},
    ),
    CommandExample(
        command=DISCONNECT_GITHUB, kept=github_connected, alone=lambda: web_principal(operator()), breaks={}
    ),
    person_decides(
        command="agent.remove",
        kept=example_agent,
        alone=lambda: web_principal(operator()),
        breaks={},
    ),
    CommandExample(
        command="infrastructure.connection.remove",
        kept=lost_connection,
        breaks={"connection-gone": changed(ProviderConnection, unreported_at=None)},
    ),
    person_decides(
        command="agent.grant.set",
        kept=example_agent,
        payload={"machine": ["read"]},
        breaks={"api-declared": partial(override_settings, OIDC_ISSUER="")},
    ),
    CommandExample(
        command=REVIEW,
        kept=message,
        payload={"status": "read"},
        breaks={"inbox-writes": only_read, "backlog-room": full_backlog},
    ),
    CommandExample(
        command=SUBSCRIBE,
        kept=lambda: "",
        payload={"name": "Example school", "address": "https://feeds.example.com/user/42.ics"},
        breaks={"seals": no_seal, "subscription-room": every_calendar},
    ),
    CommandExample(
        command=PUBLISH,
        kept=site_server,
        payload={"hostname": site_steps.SITE, "upstream": "3001"},
        breaks={"site-server": gone(Project)},
    ),
    CommandExample(command=REMOVE, kept=site_served, breaks={}),
    CommandExample(command=SET_PATH, kept=firewall_listed, payload={"ports": [2284]}, breaks={}),
    CommandExample(
        command=REMOVE_PATH,
        kept=path_listed,
        breaks={},
        never=({"server": MACHINE, "name": "web"},),
    ),
    CommandExample(
        command=SEND,
        kept=form_offered,
        payload={
            "values": [
                {"name": "name", "value": "notes"},
                {"name": "image", "value": "ghcr.io/example/notes:1.4.0"},
                {"name": "port", "value": "8090"},
                {"name": "size", "value": "small"},
            ]
        },
        breaks={MISSING: gone(Project)},
    ),
    CommandExample(
        command=LOAD,
        kept=site_server,
        breaks={MISSING: gone(Project), "site-files-loadable": files_refused},
    ),
    CommandExample(
        command=APPROVE,
        kept=caddyfile_waits,
        breaks={"caddyfile-by-itself": a_setup_waits, MISSING: gone(OperationRequest)},
    ),
    CommandExample(
        command="app_update.approve",
        kept=update_open,
        payload={"head_sha": HEAD},
        breaks={
            MISSING: arranged,
            "checks failed": lambda: update_open(check_runs=check_runs(test="failure")),
            "another login's": lambda: update_open(author="example-writer"),
            "from a fork": lambda: update_open(head_repository="example-fork/alpha"),
            "onto another branch": lambda: update_open(base_branch="release"),
            "more files than read": lambda: update_open(changed_files=101),
            "files unread": lambda: update_open(files=None, changed_files=0),
            "a file outside its apps": lambda: update_open(files=[OUTSIDE], changed_files=1),
            "playbook disabled": changed(ManagedResource, enabled=False),
        },
    ),
    CommandExample(
        command="app_update.apply",
        kept=update_merged,
        payload={"head_sha": HEAD},
        breaks={
            MISSING: lambda: github(compose=["compose/app/compose.yaml"], updater=UPDATER),
        },
    ),
    CommandExample(
        command="app_update.open",
        kept=update_held,
        breaks={
            MISSING: ran,
            "opted-in": changed(Project, dependency_updates=False),
        },
    ),
    CommandExample(
        command="container.hardening.apply",
        kept=runs_as_root,
        breaks={MISSING: gone(ProviderInventory), "met already": lambda: runs_as_root("1000")},
    ),
    CommandExample(
        command="project.dependency_updates.run",
        kept=opted_in,
        breaks={"any-opted-in": changed(Project, dependency_updates=False)},
    ),
    CommandExample(
        command="project.dependency_updates.set",
        kept=lambda: opted_in() or "example",
        payload={"dependency_updates": False},
        breaks={
            "names-repository": changed(Project, repository_url=""),
            ALREADY: changed(Project, dependency_updates=False),
        },
        sent=frozenset({ALREADY}),
    ),
)
