"""What is asked of the bench estate (``core.bench``): each page HQ serves,
and each action that asks for work outside its request.

The page and action budgets, the prefetch walk and ``manage.py
bench_contention`` read it, so a page added to HQ is walked without being
listed.
"""

import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.db import transaction
from django.http import QueryDict
from django.test import Client, override_settings
from django.urls import URLPattern
from django.utils import timezone
from jwt.algorithms import RSAAlgorithm

from hq.domains.projects.services import REFRESH
from hq.platform.application.automation_runs import capability_name
from hq.platform.application.outbound_work import SUBJECT_FIELD
from hq.platform.application.routes import RoutedView, reverse, routed
from hq.platform.application.security import host_capabilities
from hq.platform.application.tokens import KEYS
from hq.platform.application.url_query import with_query
from hq.platform.application.web_writes import RETRY_KEY_FIELD, new_key
from hq.platform.core import page_costs
from hq.platform.core.bench import ZONES, Seeded
from hq.platform.core.example_estate import automation
lazy from hq.domains.jobs.testing import held_jobs
lazy from hq.platform.core.models import LinkedAccount

# Who the bench's machine client says signed its token, and for which API.
BENCH_ISSUER = "https://sso.example.com"
BENCH_RESOURCE = "https://hq.example.com"
BENCH_KID = "bench"

# Routes that are not a page an operator loads. Named, with the reason.
SKIPPED = {
    "health_live": "probe",
    "health_ready": "probe",
    "csp_report": "browser report sink",
    "speculation_rules": "the browser's rule document",
    "login": "signed out",
    "logout": "signed out",
    "oidc_authentication_callback": "identity provider handshake",
    "oidc_authentication_init": "identity provider handshake",
    "oidc_logout": "identity provider handshake",
    "oidc_backchannel_logout": "the identity provider's server posts it",
    "avatar": "image bytes",
    "receipts:file": "file bytes, none are stored by the seed",
    "receipts:picture": "image bytes, none are stored by the seed",
    "control_plane:certificate_download": "file bytes",
    "control_plane:upload_certificate": "the seed uploads no certificate",
    "contacts:detail": "read from Cloudflare D1, not this database",
    "hq_api:execute": "write",
    "hq_api:resource-list": "a resource's own cost",
    "hq_api:resource-detail": "a resource's own cost",
}

# The seeded record each argument-taking route is requested with.
SAMPLES: dict[str, Callable[[Seeded], dict[str, Any]]] = {
    "projects:detail": lambda s: {"slug": s.project.slug},
    "projects:edit": lambda s: {"slug": s.project.slug},
    "projects:delete": lambda s: {"slug": s.project.slug},
    "docs_index:detail": lambda s: {"doc_id": s.documentation.doc_id},
    "docs_index:edit": lambda s: {"doc_id": s.documentation.doc_id},
    "docs_index:delete": lambda s: {"doc_id": s.documentation.doc_id},
    "content:detail": lambda s: {"slug": s.content.slug},
    "content:edit": lambda s: {"slug": s.content.slug},
    "content:delete": lambda s: {"slug": s.content.slug},
    "expenses:detail": lambda s: {"pk": s.expense.pk},
    "expenses:edit": lambda s: {"pk": s.expense.pk},
    "expenses:delete": lambda s: {"pk": s.expense.pk},
    "receipts:detail": lambda s: {"pk": s.receipt.pk},
    "receipts:edit": lambda s: {"pk": s.receipt.pk},
    "receipts:match": lambda s: {"pk": s.receipt.pk},
    "receipts:delete": lambda s: {"pk": s.receipt.pk},
    "assets:detail": lambda s: {"slug": s.asset.slug},
    "assets:edit": lambda s: {"slug": s.asset.slug},
    "assets:delete": lambda s: {"slug": s.asset.slug},
    "calendar:entry": lambda s: {"uid": s.entry.uid},
    "calendar:entry_edit": lambda s: {"uid": s.entry.uid},
    "calendar:entry_delete": lambda s: {"uid": s.entry.uid},
    "zones:detail": lambda _s: {"zone": ZONES[0]},
    "zones:mail": lambda _s: {"zone": ZONES[0]},
    "control_plane:machine": lambda _s: {"name": "lab-1"},
    "control_plane:service": lambda s: {"hostname": s.resource.spec["domain_names"][0]},
    "control_plane:detail": lambda s: {"key": s.resource.key},
    "control_plane:edit": lambda s: {"key": s.resource.key},
    "control_plane:remove": lambda s: {"key": s.resource.key},
    "control_plane:report_download": lambda s: {"key": s.resource.key},
    "core:audit_detail": lambda s: {"pk": s.audit.pk},
    "approvals:request": lambda s: {"approval_id": s.approval.pk},
    "command": lambda _s: {"name": "expense.create"},
}

# The same page asked a narrower question: searched, filtered, sorted, paged.
VARIANTS: dict[str, tuple[str, ...]] = {
    "search": ("q=example", "q=purchase"),
    "expenses:list": ("q=hosting", "category=hosting&year=2025", "sort=vendor", "page=40", "no_receipts=1"),
    "receipts:list": ("q=hosting", "page=30"),
    "assets:list": ("q=asset", "sort=item_name"),
    "core:audit_list": ("q=expense", "page=50"),
    "control_plane:list": ("q=app1",),
    "control_plane:topology_node": ("id=machine:lab-1",),
    "jobs:list": ("q=example", "state=failed", "host=lab-1", "sort=-created_at", "page=3"),
}


def _run_command(_seeded: Seeded) -> dict[str, Any] | None:
    """The command the bench's runs on lab-1 are asked through."""

    supplied = automation.procedures()
    return {"name": capability_name(supplied[0].id)} if supplied else None


# A route asked again of another record, under a name of its own: (route, its
# arguments, or None where the bench holds no such record).
ALSO: dict[str, tuple[str, Callable[[Seeded], dict[str, Any] | None]]] = {
    # A procedure's command, whose page lists its runs.
    "command:run": ("command", _run_command),
}


@dataclass(frozen=True, slots=True)
class PostedAction:
    """What one action is posted: its route arguments, its form, and what must
    exist first (made inside the same rolled-back transaction)."""

    kwargs: Callable[[Seeded], dict[str, Any]] = lambda _seeded: {}
    data: Callable[[Seeded], dict[str, Any]] = lambda _seeded: {}
    prepare: Callable[[Seeded], None] = lambda _seeded: None


def _link_github(seeded: Seeded) -> None:
    LinkedAccount.objects.create(user=seeded.user, provider="github", login="example-user")


# The actions that ask for work outside the request.
ACTIONS: dict[str, PostedAction] = {
    "watching_refresh": PostedAction(prepare=_link_github),
    "jobs:ask": PostedAction(kwargs=lambda _s: {"name": REFRESH}, data=lambda s: {SUBJECT_FIELD: s.project.slug}),
    "control_plane:read_now": PostedAction(data=lambda s: {"kind": s.resource.kind}),
    "control_plane:visit": PostedAction(data=lambda _s: {"subject": "machine", "name": "lab-1"}),
}


def _answers_get(pattern: URLPattern) -> bool:
    view = getattr(pattern.callback, "view_class", None)
    return view is None or hasattr(view, "get")


def page_routes() -> dict[str, RoutedView]:
    """The route of each page an operator loads, by its name."""

    return {
        route.name: route
        for route in routed()
        if route.name
        and route.name not in SKIPPED
        and not any(mount.namespace == "djdt" for mount in route.mounts)
        and _answers_get(route.pattern)
    }


def pages(seeded: Seeded) -> dict[str, str]:
    """The address of each page an operator loads, by its route's name; one
    whose route takes arguments ``SAMPLES`` gives none for is left out."""

    found: dict[str, str] = {}
    for name, route in page_routes().items():
        if route.pattern.pattern.converters and name not in SAMPLES:
            continue
        found[name] = url = reverse(name, kwargs=SAMPLES[name](seeded) if name in SAMPLES else None)
        # A variant is named as its address reads.
        # ast-grep-ignore: query-added-by-with-query
        found |= {f"{name}?{query}": with_query(url, QueryDict(query)) for query in VARIANTS.get(name, ())}
    for name, (route, sample) in ALSO.items():
        if (kwargs := sample(seeded)) is not None:
            found[name] = reverse(route, kwargs=kwargs)
    return found


def actions(seeded: Seeded) -> dict[str, tuple[str, PostedAction]]:
    """Each action's address and what it is posted, by its route's name."""

    return {name: (reverse(name, kwargs=action.kwargs(seeded) or None), action) for name, action in ACTIONS.items()}


@contextmanager
def held_outside() -> Iterator[None]:
    """Hold what an action does outside the database: the doorbells it rings
    are in a throwaway directory, and a job's work is recorded, not run."""

    with (
        tempfile.TemporaryDirectory(prefix="severino-bench-") as directory,
        override_settings(SEVERINO_CONTROLLER_DOORBELL=str(Path(directory) / "controller-doorbell")),
        held_jobs(),
    ):
        yield


def post(client: Client, url: str, action: PostedAction, seeded: Seeded) -> tuple[Any, Counter[str]]:
    """One post of an action over the seeded estate, undone afterwards, and
    the statements it sent."""

    # Posted with the key the page's form draws fresh, and rolled back, so the
    # estate a later post sees is the seeded one.
    with transaction.atomic():
        action.prepare(seeded)
        with page_costs.sending() as sent:
            response = client.post(url, {**action.data(seeded), RETRY_KEY_FIELD: new_key()})
        transaction.set_rollback(True)
    return response, sent


@contextmanager
def machine_client() -> Iterator[dict[str, str]]:
    """Headers the API accepts as a client granted everything an operator holds.

    The token is signed by a key made for the run and held as the key thread
    holds the identity provider's, so each request pays the signature check a
    served one does.
    """

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = timezone.now()
    claims = {
        "iss": BENCH_ISSUER,
        "aud": BENCH_RESOURCE,
        "client_id": "bench",
        "scope": " ".join(sorted(map(str, host_capabilities()))),
        "iat": now,
        "exp": now + timedelta(days=1),
    }
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": BENCH_KID, "typ": "at+jwt"})
    published = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    held = KEYS.held
    KEYS.held = {BENCH_KID: jwt.PyJWK({**published, "kid": BENCH_KID, "use": "sig", "alg": "RS256"})}
    try:
        with override_settings(
            OIDC_ISSUER=BENCH_ISSUER,
            OIDC_RP_SIGN_ALGO="RS256",
            SEVERINO_API_RESOURCE=BENCH_RESOURCE,
            # Not ``setup_test_environment``: it instruments every template render
            # to keep a copy of its context, which a served page never pays for.
            ALLOWED_HOSTS=["testserver"],
        ):
            yield {"Authorization": f"Bearer {token}"}
    finally:
        KEYS.held = held
