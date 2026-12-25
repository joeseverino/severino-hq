"""A few years of one operator's records, for measuring what a page costs.

An empty database hides every cost that grows with data, so ``seed`` fills one
with a deterministic, synthetic estate (``example.*`` names, documentation
addresses): the ledger, the registries, a swept infrastructure and its history.
``mise run perf --seed scale`` times pages over it and the query-budget tests
pin counts against it at a smaller ``scale``.
"""

import json
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import batched
from typing import Any

from django.contrib.auth import get_user_model
from django.utils import timezone

from hq.domains.analytics.models import AnalyticsCoverage, AnalyticsSite, RumDaily, VitalsDaily
from hq.domains.assets.models import Asset
from hq.domains.calendars.models import Entry
from hq.domains.content.models import ContentItem
from hq.domains.control_plane.models import (
    ApprovalRequest,
    InboundEvent,
    InboundOutcome,
    InboundSource,
    ManagedResource,
    OperationRequest,
    ProviderConnection,
)
from hq.domains.control_plane.observations.github import Deployment
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.expenses.models import Expense
from hq.domains.jobs.models import Job
from hq.domains.projects.models import Project
from hq.domains.receipts.models import Receipt
from hq.platform.application.conditions import READY
from hq.platform.application.github_estate_testing import check_runs
from hq.platform.application.references import Kind
from hq.platform.application.report_testing import certificate_served
from hq.platform.application.security import (
    API_INTERFACE,
    CONTROLLER_INTERFACE,
    WEB_INTERFACE,
    Principal,
    web_principal,
)
from hq.platform.core.example_estate import automation, doors, rehearsals
from hq.platform.core.example_estate.names import UPDATER, hexed
from hq.platform.core.models import AuditLog, ServerError
from hq.platform.search_index.services import reproject
lazy from hq.domains.control_plane.bridge_actions import ACTIONS
lazy from hq.domains.jobs.runner import SCHEDULER
lazy from hq.platform.application import release_snapshots
lazy from hq.platform.application.approvals import REQUEST
lazy from hq.platform.application.facts import every_snapshot
lazy from hq.platform.application.instance_rows import close_ended
lazy from hq.platform.application.instances import file_in
lazy from hq.platform.application.inventory import READING_AUDIT_TYPE
lazy from hq.platform.application.outbound_work import job_names
lazy from hq.platform.core.attribution import own_operation
lazy from hq.platform.core.audit import CONNECTION_AUDIT_TYPE, READ_REQUEST_AUDIT_TYPE
lazy from hq.platform.core.database import optimize
lazy from hq.platform.core.example_estate.work import release_readings

VENDORS = (
    "Example Hosting",
    "Example Registrar",
    "Example Cloud",
    "Example Hardware",
    "Example Software",
    "Example Office",
    "Example Networks",
    "Example Books",
    "Example Telecom",
    "Example Tools",
    "Example Power",
    "Example Storage",
)
ZONES = ("example.com", "example.net", "example.org")
EDGE_ADDRESS = "198.51.100.20"
CONTROLLER = "example-controller"


@dataclass(frozen=True, slots=True)
class Seeded:
    """One of each record, for the pages that show a single one."""

    user: Any
    project: Project
    asset: Asset
    expense: Expense
    receipt: Receipt
    documentation: DocumentationRecord
    content: ContentItem
    entry: Entry
    resource: ManagedResource
    audit: AuditLog
    job: Job
    approval: ApprovalRequest


def unchanged_sweep() -> None:
    """What the controller reports when nothing changed.

    The bridge's own ``inventory`` and ``connections`` actions, each through
    the controller's door whatever runs it (a bench command's shell), given
    what the estate already holds: every row is written again and none says
    anything new. The first sweep of a seeded estate adopts what it finds;
    every one after it changes nothing but when it was read.
    """

    by_name = {action.name: action for action in ACTIONS}
    inventory = {row.kind: {"ok": True, "records": row.records} for row in every_snapshot()}
    connections = [
        {
            "connection_ref": row.connection_ref,
            "provider": row.provider,
            "endpoint": row.endpoint,
            "reaches": row.reaches,
            "ok": row.reachable,
            "probed": row.probed,
            "detail": row.detail,
            "manages": row.manages,
        }
        for row in ProviderConnection.objects.all()
    ]
    for name, payload in (("inventory", inventory), ("connections", connections)):
        with doors.controller(name):
            by_name[name].run({"controller-id": CONTROLLER}, payload)


def _count(scale: float, full: int) -> int:
    return max(2, round(full * scale))


def _choices(model, field: str) -> list[str]:
    return [value for value, _ in model._meta.get_field(field).choices if value]


def _create(model, rows: list[Any]) -> list[Any]:
    model.objects.bulk_create(rows, batch_size=500)
    # SQLite returns no keys for a bulk insert of an explicit-key-less model on
    # every version, so read them back in insertion order.
    return list(model.objects.order_by("pk"))


def _link(model, rows: list[Any], **sets: list[Any]) -> None:
    """Link each row to none, one or two of each named set, the next ones on from its own place.

    Written through each relation's own table in bulk, since a ``set`` per row
    would cost the seed a query per row.
    """

    for field, targets in sets.items():
        relation = getattr(model, field)
        through = relation.through
        own, other = (
            f"{name}_id" for name in (relation.field.m2m_field_name(), relation.field.m2m_reverse_field_name())
        )
        through.objects.bulk_create(
            [
                through(**{own: row.pk, other: targets[(index + step) % len(targets)].pk})
                for index, row in enumerate(rows)
                for step in range(index % 3)
            ],
            batch_size=500,
        )


def _spread(model, field: str, rows: list[Any], days: int) -> None:
    """Date rows across ``days``, oldest key first, as years of use would have.

    The fields are stamped on insert, which would put the whole history in the
    seed's own second and every row of it in one month of any calendar.
    """

    now = timezone.now()
    step = timedelta(days=days) / max(len(rows), 1)
    for index, row in enumerate(rows):
        setattr(row, field, now - step * (len(rows) - index))
    model.objects.bulk_update(rows, [field], batch_size=500)


def _projects(scale: float) -> list[Project]:
    categories = _choices(Project, "category")
    statuses = _choices(Project, "status")
    return _create(
        Project,
        [
            Project(
                name=f"Example project {index}",
                slug=f"example-project-{index}",
                category=categories[index % len(categories)],
                status=statuses[index % len(statuses)],
                description="A project in the bench estate.",
                technologies_used="Django, SQLite, Go",
                repository_url=f"https://example.com/repos/example-project-{index}",
            )
            for index in range(_count(scale, 40))
        ],
    )


def _assets(rng: random.Random, scale: float, today: date, projects: list[Project]) -> list[Asset]:
    categories = _choices(Asset, "category")
    statuses = _choices(Asset, "status")
    assets = _create(
        Asset,
        [
            Asset(
                item_name=f"Example asset {index}",
                slug=f"example-asset-{index}",
                vendor=rng.choice(VENDORS),
                category=categories[index % len(categories)],
                purchase_date=today - timedelta(days=rng.randrange(1500)),
                total_cost=Decimal(rng.randrange(1000, 250000)) / 100,
                business_use_percentage=rng.choice((25, 50, 100)),
                serial_number=f"SN-{index:05d}",
                warranty_date=today + timedelta(days=rng.randrange(-200, 700)),
                status=statuses[0] if index % 5 else statuses[index % len(statuses)],
            )
            for index in range(_count(scale, 300))
        ],
    )
    _link(Asset, assets, related_projects=projects)
    return assets


def _documentation(scale: float, today: date, projects, assets) -> list[DocumentationRecord]:
    doc_types = _choices(DocumentationRecord, "doc_type")
    environments = _choices(DocumentationRecord, "environment")
    statuses = _choices(DocumentationRecord, "status")
    sensitivities = _choices(DocumentationRecord, "sensitivity")
    records = _create(
        DocumentationRecord,
        [
            DocumentationRecord(
                doc_id=f"example-doc-{index}",
                title=f"Example runbook {index}",
                doc_type=doc_types[index % len(doc_types)],
                system_service=f"example-service-{index % 12}",
                environment=environments[index % len(environments)],
                status=statuses[index % len(statuses)],
                sensitivity=sensitivities[index % len(sensitivities)],
                obsidian_path=f"example/Example runbook {index}.md",
                last_reviewed=today - timedelta(days=index % 400),
            )
            for index in range(_count(scale, 150))
        ],
    )
    _link(DocumentationRecord, records, related_projects=projects, related_assets=assets)
    return records


def _content(scale: float, today: date, projects, records) -> list[ContentItem]:
    types = _choices(ContentItem, "content_type")
    statuses = _choices(ContentItem, "status")
    items = _create(
        ContentItem,
        [
            ContentItem(
                title=f"Example writeup {index}",
                slug=f"example-writeup-{index}",
                content_type=types[index % len(types)],
                status=statuses[index % len(statuses)],
                topic="Operations",
                tags="example, bench",
                published_url=f"https://example.com/writeups/example-writeup-{index}/",
                published_at=today - timedelta(days=index * 9),
            )
            for index in range(_count(scale, 80))
        ],
    )
    _link(ContentItem, items, related_projects=projects, related_documentation=records)
    return items


def _expenses(rng, scale, today, projects, assets, content, records) -> list[Expense]:
    categories = _choices(Expense, "category")
    methods = _choices(Expense, "payment_method")

    def related(index: int, every: int, targets: list[Any]):
        return targets[index % len(targets)] if index % every == 0 else None

    rows = []
    for index in range(_count(scale, 4000)):
        cost = Decimal(rng.randrange(500, 90000)) / 100
        share = rng.choice((50, 100, 100, 100))
        rows.append(
            Expense(
                date=today - timedelta(days=rng.randrange(4 * 365)),
                vendor=rng.choice(VENDORS),
                item=f"Example purchase {index}",
                category=categories[index % len(categories)],
                total_cost=cost,
                business_use_percentage=share,
                payment_method=methods[index % len(methods)],
                business_purpose="Operating the example estate",
                related_project=related(index, 2, projects),
                related_asset=related(index, 5, assets),
                related_content=related(index, 11, content),
                related_documentation=related(index, 13, records),
            )
        )
    return _create(Expense, rows)


def _receipts(rng, scale, expenses: list[Expense], assets: list[Asset]) -> list[Receipt]:
    rows = []
    for index in range(_count(scale, 3000)):
        expense = expenses[index % len(expenses)] if index % 10 else None
        rows.append(
            Receipt(
                file=f"receipts/example/receipt-{index}.pdf",
                original_filename=f"receipt-{index}.pdf",
                content_type="application/pdf",
                size_bytes=rng.randrange(20_000, 900_000),
                vendor=expense.vendor if expense else rng.choice(VENDORS),
                date=expense.date if expense else None,
                amount=expense.total_cost if expense else Decimal("12.00"),
                related_expense=expense,
                related_asset=assets[index % len(assets)] if index % 7 == 0 else None,
            )
        )
    receipts = _create(Receipt, rows)
    _spread(Receipt, "uploaded_at", receipts, 4 * 365)
    return receipts


def _entries(scale: float, today: date) -> list[Entry]:
    repeats = ("", "", "", "weekly", "monthly", "yearly")
    return _create(
        Entry,
        [
            Entry(
                title=f"Example appointment {index}",
                starts_on=today + timedelta(days=index % 240 - 120),
                location="Example office" if index % 4 == 0 else "",
                repeat=repeats[index % len(repeats)],
            )
            for index in range(_count(scale, 300))
        ],
    )


def _references(assets, expenses, entries) -> None:
    """The sampled records name each other, so their pages list what names them."""

    asset, machine = assets[0], "machine:lab-1"
    Asset.objects.filter(pk=asset.pk).update(infrastructure=machine, infrastructure_name="lab-1")
    Expense.objects.filter(pk__in=[expense.pk for expense in expenses[::25]]).update(about=machine, about_name="lab-1")
    about_asset = [entry.pk for entry in entries[::10]]
    Entry.objects.filter(pk__in=about_asset).update(about=Kind.ASSET.of(asset.slug), about_name=asset.item_name)
    Entry.objects.filter(pk=entries[1].pk).update(about=machine, about_name="lab-1")


def _history(scale, user, expenses, assets) -> list[AuditLog]:
    actions = ("created", "updated", "updated", "viewed", "exported", "observed")
    subjects = [("expense", expense.pk, str(expense)) for expense in expenses[:200]]
    subjects += [("asset", asset.pk, str(asset)) for asset in assets[:100]]
    rows = []
    count = _count(scale, 6000)
    # Dated as `_spread` dates the other records, but as each is written: the
    # log is append-only.
    now, step = timezone.now(), timedelta(days=4 * 365) / max(count, 1)
    for index in range(count):
        kind, key, label = subjects[index % len(subjects)]
        rows.append(
            AuditLog(
                user=user if index % 6 else None,
                action=actions[index % len(actions)],
                object_type=kind,
                object_id=str(key),
                object_repr=label[:200],
                operation_id=f"example-operation-{index}",
                connection="example-ssh" if index % 9 == 0 else "",
                message="Recorded by the bench seed.",
                metadata={"changes": {"notes": ["", "example"]}} if index % 3 == 0 else {},
                created_at=now - step * (count - index),
            )
        )
    return _create(AuditLog, rows)


def _jobs(scale: float, user) -> list[Job]:
    now = timezone.now()
    states = ("succeeded", "succeeded", "succeeded", "failed", "lost")
    Job.objects.bulk_create(
        [
            Job(
                kind=f"example.job.{index % 6}",
                label=f"Example job {index}",
                state=states[index % len(states)],
                percent=100,
                actor="bench",
                requested_by=user,
                result={"imported": index},
                started_at=now - timedelta(hours=index),
                finished_at=now - timedelta(hours=index) + timedelta(seconds=30),
            )
            for index in range(_count(scale, 200))
        ],
        batch_size=500,
    )
    jobs = list(Job.objects.all())
    _spread(Job, "created_at", jobs, 365)
    return jobs


def _events(scale: float) -> None:
    """Events of both channels and both outcomes, one an hour back: more than
    the page holds at every size, so each size draws a page and its next."""

    now = timezone.now()
    sources, outcomes = tuple(InboundSource), tuple(InboundOutcome)
    InboundEvent.objects.bulk_create(
        [
            InboundEvent(
                provider="example",
                event=f"example.event.{index % 4}",
                subject=f"example/repo-{index}",
                delivery_id=f"delivery-{index}",
                source=sources[index % len(sources)],
                received_at=now - timedelta(hours=index),
                outcome=outcomes[index % len(outcomes)],
                reads=[],
            )
            for index in range(_count(scale, 1200))
        ],
        batch_size=500,
    )


def _analytics(rng, scale, today: date) -> None:
    now = timezone.now()
    dimensions = {
        "path": [f"/writeups/example-writeup-{index}/" for index in range(12)],
        "referrer": ["example.org", "example.net", "search.example.com"],
        "country": ["US", "CA", "DE", "GB"],
        "device": ["desktop", "mobile"],
        "browser": ["Firefox", "Safari", "Chrome"],
        "os": ["macOS", "iOS", "Linux"],
    }
    for host in ZONES[:2]:
        site = AnalyticsSite.objects.create(
            site_tag=f"tag-{host}",
            host=host,
            connection_ref="example-cloudflare_api",
            first_seen_at=now - timedelta(days=400),
            observed_at=now,
        )
        days = [today - timedelta(days=offset) for offset in range(_count(scale, 90))]
        AnalyticsCoverage.objects.bulk_create([AnalyticsCoverage(site=site, date=day) for day in days])
        RumDaily.objects.bulk_create(
            [
                RumDaily(
                    site=site,
                    date=day,
                    dimension=dimension,
                    value=value,
                    pageviews=rng.randrange(1, 400),
                    visits=rng.randrange(1, 200),
                    sample_interval=1,
                    observed_at=now,
                )
                for day in days
                for dimension, values in dimensions.items()
                for value in values
            ],
            batch_size=500,
        )
        VitalsDaily.objects.bulk_create(
            [
                VitalsDaily(
                    site=site,
                    date=day,
                    largest_contentful_paint_ms=1800,
                    interaction_to_next_paint_ms=120,
                    first_contentful_paint_ms=900,
                    time_to_first_byte_ms=200,
                    cumulative_layout_shift=Decimal("0.05"),
                    lcp_good=90,
                    inp_good=95,
                    cls_good=97,
                    sample_interval=1,
                    observed_at=now,
                )
                for day in days
            ]
        )


def _store(kind: str, records: list[dict[str, Any]]) -> None:
    ProviderInventory.objects.create(
        kind=kind,
        records=records,
        reachable=True,
        connected=True,
        observed_at=timezone.now(),
        controller_id=CONTROLLER,
    )


def _resource(kind: str, key: str, spec: dict[str, Any], now: datetime, **fields: Any) -> ManagedResource:
    return ManagedResource(
        key=key,
        kind=kind,
        spec=spec,
        observed_generation=1,
        last_observed_at=now,
        conditions=[{"type": READY, "status": True}],
        **fields,
    )


def _device_spec(name: str) -> dict[str, str]:
    return {"node_id": f"n-{name}", "name": name, "connection_ref": "example-tailscale"}


def _machines(now: datetime, scale: float) -> tuple[list[ManagedResource], list[dict[str, Any]]]:
    hosts = [(f"lab-{index}", f"192.0.2.{10 + index}") for index in range(1, 7 + _count(scale, 24))]
    hosts.append(("edge-1", EDGE_ADDRESS))
    resources = [_resource("machine", name, {"name": name, "addresses": [address]}, now) for name, address in hosts]
    resources += [_resource("tailscale.device", f"device-{name}", _device_spec(name), now) for name, _ in hosts]
    resources += [
        _resource("network", f"network-{index}", {"name": f"lan-{index}", "cidr": f"192.0.2.{index * 64}/26"}, now)
        for index in range(3)
    ]
    resources.append(_resource("tailscale.policy", "tailnet-policy", {"document": json.dumps({"grants": []})}, now))
    devices = [
        {
            "node_id": f"n-{name}",
            "name": name,
            "online": index % 4 != 0,
            "tags": ["tag:server"],
            "addresses": [address],
            "last_seen": (now - timedelta(hours=index)).isoformat(),
            "key_expires": (now + timedelta(days=60 + index)).isoformat(),
        }
        for index, (name, address) in enumerate(hosts + [(f"phone-{n}", f"192.0.2.{200 + n}") for n in range(5)])
    ]
    return resources, devices


def _names(scale: float) -> list[tuple[str, str]]:
    return [(f"app{index}.{ZONES[index % len(ZONES)]}", f"lab-{index % 6 + 1}") for index in range(_count(scale, 120))]


_ADDRESS = {f"lab-{index}": f"192.0.2.{10 + index}" for index in range(1, 7)}


def _releases(scale: float) -> None:
    """Every release HQ kept readings of, two a day, each its whole walk of the
    pages, so what reads them all shows what it costs."""

    changes = (rehearsals.LIGHTER, rehearsals.ROWS, rehearsals.FEWER, rehearsals.QUERIES)
    with doors.controller("sweep"):
        for at in range(_count(scale, 64)):
            release = rehearsals.Release(
                f"bench-{at}",
                f"Example change {at}",
                None,
                0.5 + at / 2,
                memory_mb=70 + at % 9,
                changes=((at % 30, changes[at % len(changes)]),),
            )
            kept = release_readings(release, at)
            deployment = Deployment(
                environment="production",
                sha=release.sha,
                subject=release.subject,
                image=release.image,
                state="inactive" if at else "success",
                outcome=release.outcome,
                created_at=kept.went_live_at,
                ended_at=kept.went_live_at,
            )
            release_snapshots.keep(release.sha, kept, (deployment,))


def _errors(scale: float) -> None:
    """Requests HQ failed, one an hour back."""

    now = timezone.now()
    ServerError.objects.bulk_create(
        ServerError(
            error_id=f"bench-{at}",
            request_id=f"bench-{at}",
            occurred_at=now - timedelta(hours=at),
            method="GET",
            path=f"/example/{at}/",
            exception="ValueError",
            message=f"Example failure {at}",
            traceback="Traceback (most recent call last):\nValueError",
        )
        for at in range(_count(scale, 64))
    )


def _hosts(scale: float) -> list[ManagedResource]:
    """The machines, their devices and the connections that reach them."""

    now = timezone.now()
    resources, devices = _machines(now, scale)
    ManagedResource.objects.bulk_create(resources)
    _store("tailscale.device", devices)
    _connections(now, scale)
    return resources


def _playbooks_read() -> dict[str, Any]:
    """The playbooks' repository, its waiting commit further past the adopted
    one than a playbook's row names commits, so each row links the scan's entry."""

    commits = (
        automation.WIDENED_REVISION,
        *(hexed("playbooks", at, length=40) for at in range(4)),
        automation.REVISION,
    )
    return {
        "connection_ref": "example-github",
        "repository": automation.SOURCE_REPOSITORY,
        "url": f"https://github.com/{automation.SOURCE_REPOSITORY}",
        "default_branch": "main",
        "head": {"sha": commits[0]},
        "history": [
            {"sha": sha, "subject": f"Change a playbook (#{at})", "parents": list(commits[at + 1 : at + 2])}
            for at, sha in enumerate(commits)
        ],
    }


def _infrastructure(scale: float, hosts: list[ManagedResource]) -> list[ManagedResource]:
    """Every declaration but the runs' own, ``hosts`` among them, in the
    model's order."""

    now = timezone.now()
    resources: list[ManagedResource] = []
    names = _names(scale)
    records, proxies, rewrites, routes, containers = [], [], [], [], []
    for index, (name, host) in enumerate(names):
        zone = name.split(".", 1)[1]
        record = {
            "zone": zone,
            "name": name,
            "record_type": "A",
            "content": EDGE_ADDRESS,
            "proxied": index % 2 == 0,
            "ttl": 1,
        }
        records.append({**record, "connection_ref": "example-cloudflare_api"})
        if index % 4 == 2:
            # Held at the provider and declared by none, so the zone page offers to adopt it.
            records.append({**record, "name": f"www.{name}", "connection_ref": "example-cloudflare_api"})
        resources.append(_resource("cloudflare.dns_record", f"record-{index}", record, now))
        container = {
            "host": host,
            "name": f"app{index}",
            "stack": f"app{index}",
            "image": f"example-app{index}:local",
            "ports": [8000 + index],
            "state": "running",
            "connection_ref": "example-portainer",
        }
        containers.append(container)
        if index % 4 == 0:
            proxy = {
                "domain_names": [name],
                "forward_scheme": "http",
                "forward_host": _ADDRESS[host],
                "forward_port": 8000 + index,
            }
            proxies.append({**proxy, "connection_ref": "example-npm"})
            resources.append(_resource("npm.proxy_host", f"proxy-{index}", proxy, now))
            rewrite = {"domain": name, "answer": _ADDRESS[host]}
            rewrites.append({**rewrite, "connection_ref": "example-adguard"})
            resources.append(_resource("adguard.rewrite", f"rewrite-{index}", rewrite, now))
        if index % 8 == 1:
            route = {"connection_ref": "example-edge", "domain": name, "upstream": f"{_ADDRESS[host]}:{8000 + index}"}
            routes.append(route)
            resources.append(_resource("caddy.route", f"route-{index}", route, now))
        if index % 3 == 0:
            resources.append(
                _resource(
                    "portainer.container",
                    f"container-{index}",
                    {"connection_ref": "example-portainer", "host": host, "name": f"app{index}"},
                    now,
                )
            )
    # Records that send no traffic, enough that the list of every declaration is
    # past one page of the API's in a larger estate.
    for index in range(_count(scale, 320)):
        zone = ZONES[index % len(ZONES)]
        note = {
            "zone": zone,
            "name": f"note-{index}.{zone}",
            "record_type": "TXT",
            "content": f"example-note={index}",
            "ttl": 1,
        }
        records.append({**note, "proxied": False, "connection_ref": "example-cloudflare_api"})
        resources.append(_resource("cloudflare.dns_record", f"note-{index}", note, now))
    for index, zone in enumerate(ZONES):
        resources.append(
            _resource(
                "cloudflare.zone",
                zone.replace(".", "-"),
                {"zone": zone},
                now,
            )
        )
        resources.append(
            _resource(
                "tls.certificate",
                f"certificate-{index}",
                {"certificate_name": f"example-cert-{index}", "domains": [f"*.{zone}"], "install_on": ["example-npm"]},
                now,
                status=certificate_served(not_after=(now + timedelta(days=20 + 30 * index)).isoformat()),
            )
        )
    ManagedResource.objects.bulk_create(resources, batch_size=500)
    _store("cloudflare.dns_record", records)
    _store(
        "cloudflare.zone",
        [
            {
                "zone": zone,
                "connection_ref": "example-cloudflare_api",
                "registration": {"expires_at": (now + timedelta(days=200)).isoformat(), "auto_renew": True},
            }
            for zone in ZONES
        ],
    )
    _store(
        "cloudflare.edge_certificate",
        [
            {
                "connection_ref": "example-cloudflare_api",
                "zone": zone,
                "id": f"edge-{zone}",
                "hosts": [zone, f"*.{zone}"],
                "status": "active",
                "expires_on": (now + timedelta(days=60)).isoformat(),
            }
            for zone in ZONES
        ],
    )
    _store("npm.proxy_host", proxies)
    _store("adguard.rewrite", rewrites)
    _store("caddy.route", routes)
    _store("portainer.container", containers)
    # Each app's image is built on its machine from Compose files the one
    # repository holds, so a machine runs several apps built there.
    on_machine = [{"connection_ref": "example-portainer", "host": each["host"]} for each in containers]
    _store(
        "portainer.compose_project",
        [
            {**where, "name": each["name"], "config_files": [f"/opt/apps/{each['name']}/compose.yaml"]}
            for where, each in zip(on_machine, containers, strict=True)
        ],
    )
    _store(
        "portainer.image",
        [
            {
                **where,
                "id": f"sha256:{index:064x}",
                "tags": [each["image"]],
                "containers": [{"container": each["name"], "reference": each["image"], "service": each["name"]}],
            }
            for index, (where, each) in enumerate(zip(on_machine, containers, strict=True))
        ],
    )
    # The repositories the GitHub App reads, which the estate lays its events
    # over, each holding a few apps' Compose files, and an update open for each app.
    repositories = [(f"example/repo-{index}", apps) for index, apps in enumerate(batched(containers, 4, strict=False))]
    _store(
        "github.repository",
        [
            {
                "connection_ref": "example-github",
                "repository": repository,
                "default_branch": "main",
                "compose": [f"compose/{each['name']}/compose.yaml" for each in apps],
                "compose_images": [
                    {
                        "path": f"compose/{each['name']}/compose.yaml",
                        "service": each["name"],
                        "image": each["image"],
                        "build": True,
                    }
                    for each in apps
                ],
                "history": [{"sha": f"{each['ports'][0]:040x}", "apps": [each["name"]]} for each in apps],
            }
            for repository, apps in repositories
        ]
        + [_playbooks_read()],
    )
    _store(
        "github.open_pull_request",
        [
            {
                "connection_ref": "example-github",
                "repository": repository,
                "number": each["ports"][0],
                "title": f"Update {each['image']} Docker tag",
                "url": f"https://github.com/{repository}/pull/{each['ports'][0]}",
                "author": UPDATER,
                "head": f"{each['ports'][0]:040x}",
                "head_repository": repository,
                "branch": f"renovate/{each['name']}",
                "base_branch": "main",
                "check_runs": check_runs(scan="success"),
                "files": [{"path": f"compose/{each['name']}/compose.yaml", "app": each["name"]}],
                "changed_files": 1,
                "apps": [{"app": each["name"], "read": True, "images": []}],
            }
            for repository, apps in repositories
            for each in apps
        ],
    )
    return sorted([*hosts, *resources], key=lambda resource: (resource.kind, resource.key))


def _connections(now: datetime, scale: float) -> None:
    """The connections the declarations name, and portainers on the machines,
    a few more at each scale."""

    endpoints: list[tuple[str, str, str, list[str]]] = [
        ("example-cloudflare_api", "cloudflare_api", "https://api.example.com", []),
        ("example-tailscale", "tailscale", "https://api.example.net", []),
        ("example-npm", "npm", "https://npm.example.com", []),
        ("example-adguard", "adguard", "https://adguard.example.com", []),
        ("example-portainer", "portainer", "https://portainer.example.com", []),
        ("example-edge", "ssh", f"{EDGE_ADDRESS}:22", []),
    ]
    endpoints += [(name, "ssh", f"{host}:22", []) for name, host in _ADDRESS.items()]
    endpoints += [
        (f"example-portainer-{index}", "portainer", f"https://portainer-{index}.example.com", [f"lab-{index % 6 + 1}"])
        for index in range(_count(scale, 16))
    ]
    ProviderConnection.objects.bulk_create(
        [
            ProviderConnection(
                connection_ref=ref,
                controller_id=CONTROLLER,
                provider=provider,
                endpoint=endpoint,
                reaches=reaches,
                reachable=True,
                probed=True,
                manages=True,
                observed_at=now,
                reported_at=now,
            )
            for ref, provider, endpoint, reaches in endpoints
        ]
    )


# The approvals that wait, more in a larger estate and never more than HQ
# holds from one caller (``MAX_PENDING_PER_ACTOR``), and the estate's agent
# asks for more runs after these.
_WAITING = (1, 4, 7)


def _operations(scale: float, resources: list[ManagedResource]) -> None:
    """Applies over a year, a few failed: each third the controller's own, every
    other one of those changing nothing, so Runs leaves it out as routine; and
    more that wait in a larger estate."""

    now = timezone.now()
    operations = OperationRequest.objects.bulk_create(
        [
            OperationRequest(
                resource=resources[index % len(resources)],
                action="reconcile",
                title=f"Apply HQ's config: {resources[index % len(resources)].key}",
                state="succeeded" if index % 9 else "failed",
                requested_actor="example-controller" if index % 3 == 0 else "bench",
                requested_interface=CONTROLLER_INTERFACE if index % 3 == 0 else WEB_INTERFACE,
                idempotency_key=f"example-operation-{index}",
                result={"changed": index % 2 == 1},
                # A few ended as their asker looks, so the queue still lists each.
                completed_at=now - (timedelta(minutes=1) if index % 8 == 1 else timedelta(hours=index)),
            )
            for index in range(_count(scale, 300))
        ],
        batch_size=500,
    )
    _spread(OperationRequest, "created_at", operations, 365)
    # Applies still waiting for the controller, each offering its own cancel.
    operations += OperationRequest.objects.bulk_create(
        OperationRequest(
            resource=resource,
            action="reconcile",
            title=f"Apply HQ's config: {resource.key}",
            state="queued",
            requested_actor="bench",
            requested_interface=WEB_INTERFACE,
            idempotency_key=f"example-waiting-{resource.key}",
        )
        for resource in resources[-_count(scale, 32) :]
    )
    held = [
        ApprovalRequest(
            capability="example.change",
            target=resources[index % len(resources)].key,
            resource_kind=resources[index % len(resources)].kind,
            resource_key=resources[index % len(resources)].key,
            content_fingerprint=f"{index:064x}",
            requested_actor="example-agent",
            requested_interface=API_INTERFACE,
            expires_at=now + timedelta(days=1),
            **({"state": "pending"} if index in _WAITING else {"state": "approved", "decided_at": now}),
        )
        for index in range(_count(scale, 40))
    ]
    ApprovalRequest.objects.bulk_create(each for each in held if each.state != "pending")
    # One that waits is saved as it is asked: its row says who asked, which is the audit log's to say.
    asker = Principal("example-agent", API_INTERFACE, frozenset())
    for each in held:
        if each.state == "pending":
            with own_operation(each, operation=REQUEST, principal=asker):
                each.save(force_insert=True)
    filed: tuple[OperationRequest | ApprovalRequest, ...] = (*operations, *held)
    for work in filed:
        file_in(work, None)
    # Everything that ended is closed as a sweep closes it, so only what waits stays open.
    close_ended()


def _runs(scale: float, user) -> None:
    """Automation runs on ``lab-1`` in each state, as the example estate's server has
    (``example_estate.automation``), of the example procedures it adopts."""

    automation.adopted(web_principal(user))
    automation.logins()
    automation.unsettled(user, server="lab-1", read_on="lab-2", waiting_on="lab-3", past=_count(scale, 120))


def seed(scale: float = 1.0, owner: Any = None) -> Seeded:
    """Fill the current database; ``scale`` multiplies every count. Its
    operator is ``owner``, or a superuser it signs up when none is given."""

    rng = random.Random(20261004)  # noqa: S311 - a seeded, repeatable fill, no secret
    today = timezone.localdate()
    user = owner or get_user_model().objects.create_superuser("bench", "bench@example.com")
    projects = _projects(scale)
    assets = _assets(rng, scale, today, projects)
    records = _documentation(scale, today, projects, assets)
    content = _content(scale, today, projects, records)
    expenses = _expenses(rng, scale, today, projects, assets, content, records)
    receipts = _receipts(rng, scale, expenses, assets)
    entries = _entries(scale, today)
    history = _history(scale, user, expenses, assets)
    jobs = _jobs(scale, user)
    _events(scale)
    _analytics(rng, scale, today)
    _releases(scale)
    _errors(scale)
    hosts = _hosts(scale)
    # Before the records that grow with scale: each run reads every declaration
    # as it is asked, claimed and reported, so they would make the seed's time
    # grow with the square of its scale.
    _runs(scale, user)
    resources = _infrastructure(scale, hosts)
    shown = next(resource for resource in resources if resource.kind == "npm.proxy_host")
    # The record whose page is measured holds runs at every size.
    _operations(scale, [shown, *resources])
    _references(assets, expenses, entries)
    reproject()
    return Seeded(
        user=user,
        project=projects[0],
        asset=assets[0],
        expense=expenses[0],
        receipt=receipts[1],
        documentation=records[0],
        content=content[0],
        entry=entries[0],
        resource=shown,
        audit=history[0],
        job=jobs[0],
        approval=ApprovalRequest.objects.filter(state="approved").order_by("pk")[0],
    )


def busy(scale: float = 1.0, owner: Any = None) -> Seeded:
    """``seed``, with the log, the jobs and the runs a year of busy use
    leaves: the work HQ does on its own (reads asked and landed, scheduled
    jobs, connection checks) far outnumbers what a person does, and every row
    carries the chain and the operation it was written in."""

    seeded = seed(scale, owner=owner)
    _busy_log(seeded.user, _count(scale, 900))
    _busy_jobs(seeded.user, _count(scale, 4200))
    _busy_runs(_count(scale, 3000))
    # The planner's statistics, as the daily upkeep leaves them in production.
    optimize()
    return seeded


def _busy_log(user, cycles: int) -> None:
    """``cycles`` rounds of what the log holds, 135 rows each, back over a
    year: reads asked and landed, scheduled and connection checks, a reading
    that found a change, and presses whose runs the controller reports."""

    now, rows, ids = timezone.now(), [], iter(range(10**9))
    step = timedelta(days=365) / cycles
    reading, read_request = READING_AUDIT_TYPE, READ_REQUEST_AUDIT_TYPE

    def row(at, action, object_type, operation, trace, *, cause="", actor="controller", by=None, **metadata):
        rows.append(
            AuditLog(
                user=by,
                action=action,
                object_type=object_type,
                object_id=f"{next(ids):032x}",
                operation_id=operation,
                metadata={
                    "actor": actor,
                    "interface": "web" if by else "controller",
                    "operation": "bench.example",
                    "trace": trace,
                    **({"cause": cause} if cause else {}),
                    **metadata,
                },
                created_at=at,
            )
        )

    for cycle in range(cycles):
        start = now - step * (cycles - cycle)
        for group in range(20):
            at = start + step * group / 20
            first, second, third = (f"{next(ids):032x}" for _ in range(3))
            if group < 9:
                for action, operation, trace, late in (
                    ("created", first, first, 0),
                    ("updated", second, second, 2),
                    ("deleted", third, second, 4),
                ):
                    for read in range(4):
                        row(at + timedelta(seconds=late, milliseconds=read), action, read_request, operation, trace)
            elif group < 13:
                row(at, "observed", "Background job", first, first, actor=SCHEDULER)
            elif group < 15:
                row(at, "observed", CONNECTION_AUDIT_TYPE, first, first)
            elif group == 15:
                row(at, "observed", reading, first, first, changes={"answer": ["192.0.2.1", "192.0.2.2"]})
            else:
                subject = {"subject": f"automation-example-{group}"}
                row(at, "created", "Infrastructure operation", first, first, actor="operator", by=user, **subject)
                for action, late in (("updated", 2), ("updated", 3), ("done", 9)):
                    row(at + timedelta(seconds=late), action, "Infrastructure operation", second, first, cause=first)
                row(at + timedelta(seconds=10), "updated", "Managed resource", second, first, cause=first, **subject)
    AuditLog.objects.bulk_create(rows, batch_size=2000)


def _busy_jobs(user, count: int) -> None:
    """Jobs of every declared kind, most of them the schedule's quiet runs
    of a few kinds, some failed."""

    kinds = sorted(job_names())
    jobs = Job.objects.bulk_create(
        [
            Job(
                kind=kinds[0 if index % 2 else index % len(kinds)],
                label="",
                state="failed" if index % 23 == 0 else "succeeded",
                percent=100,
                actor=SCHEDULER if index % 4 else "operator",
                requested_by=None if index % 4 else user,
                note="" if index % 4 else "Example note.",
                routine=bool(index % 4 and index % 23),
            )
            for index in range(count)
        ],
        batch_size=1000,
    )
    _spread(Job, "created_at", jobs, 365)


def _busy_runs(count: int) -> None:
    """Runs and applies like those already queued, asked again over a year, a few failed."""

    shapes = list(OperationRequest.objects.values_list("resource_id", "action", "title", "input", "requested_actor"))
    now = timezone.now()
    operations = OperationRequest.objects.bulk_create(
        [
            OperationRequest(
                resource_id=resource,
                action=action,
                title=title,
                input=asked,
                state="failed" if index % 17 == 0 else "succeeded",
                requested_actor=actor,
                requested_interface=WEB_INTERFACE,
                idempotency_key=f"example-busy-{index}",
                result={"changed": False},
                completed_at=now,
            )
            for index, (resource, action, title, asked, actor) in enumerate(
                shapes[index % len(shapes)] for index in range(count)
            )
        ],
        batch_size=1000,
    )
    _spread(OperationRequest, "created_at", operations, 365)
