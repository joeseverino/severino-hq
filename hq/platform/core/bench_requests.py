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
from django.test import Client, override_settings
from django.urls import URLPattern
from django.utils import timezone
from jwt.algorithms import RSAAlgorithm

from hq.platform.application.automation_runs import capability_name
from hq.platform.application.routes import RoutedView, reverse, routed
from hq.platform.application.security import host_capabilities
from hq.platform.application.tokens import KEYS
from hq.platform.application.url_query import with_query
from hq.platform.application.web_writes import RETRY_KEY_FIELD, new_key
from hq.platform.core import page_costs
from hq.platform.core.bench import LISTED_PATH, ZONES, Seeded
from hq.platform.core.example_estate import automation
from hq.platform.core.models import ReleaseSnapshot
lazy from hq.domains.jobs.testing import held_jobs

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
    "calendar:feed": "a calendar app reads it, by its own token",
    "contacts:detail": "read from Cloudflare D1, not this database",
    "contacts:delete": "read from Cloudflare D1, not this database",
    "design": "drawn from examples, no record of the estate",
    **dict.fromkeys(
        (f"control_plane:{action}" for action in ("reconcile", "renew", "restart", "start", "approve_routes")),
        "only stop asks first, on a page",
    ),
    "hq_api:execute": "write",
    "hq_api:resource-list": "a resource's own cost",
    "hq_api:resource-detail": "a resource's own cost",
}

# The seeded record each argument-taking route of the host's is requested with: one named
# neither here nor above fails the walk that asks for it.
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
    "control_plane:topology_node": lambda _s: {"node": "machine:lab-1"},
    "control_plane:service": lambda s: {"hostname": s.resource.spec["domain"]},
    "control_plane:detail": lambda s: {"key": s.resource.key},
    "control_plane:edit": lambda s: {"key": s.resource.key},
    "control_plane:remove": lambda s: {"key": s.resource.key},
    "control_plane:report_download": lambda s: {"key": s.resource.key},
    "control_plane:stop": lambda _s: {"key": "container-0"},
    "control_plane:caddyfile_approve": lambda _s: {"server": "lab-1", "caddyfile": "a" * 40},
    "control_plane:firewall_add": lambda _s: {"server": "lab-1"},
    "control_plane:firewall_path": lambda _s: LISTED_PATH,
    "control_plane:firewall_remove": lambda _s: LISTED_PATH,
    "core:audit_detail": lambda s: {"pk": s.audit.pk},
    "approvals:request": lambda s: {"approval_id": s.approval.pk},
    "command": lambda _s: {"name": "expense.create"},
    "errors:detail": lambda _s: {"error_id": "bench-0"},
    "jobs:run": lambda s: {"pk": s.resource.operations.earliest("created_at").pk},
    "jobs:workflow": lambda _s: {"key": "app_update:example/repo-0#8000"},
    "releases:detail": lambda _s: {"commit": ReleaseSnapshot.objects.earliest("pk").commit},
}

# A page asked again another way, under a name of its own.
ALSO: dict[str, Callable[[], str]] = {
    # A procedure's command, whose page lists its runs.
    "command:run": lambda: reverse("command", kwargs={"name": capability_name(automation.CACHE_FLUSH)}),
    "search?q=example": lambda: with_query(reverse("search"), {"q": "example"}),
}


@dataclass(frozen=True, slots=True)
class PostedAction:
    """What one action is posted: its form."""

    data: Callable[[Seeded], dict[str, Any]] = lambda _seeded: {}


# The actions that ask for work outside the request.
ACTIONS: dict[str, PostedAction] = {
    "control_plane:read_now": PostedAction(data=lambda s: {"kind": s.resource.kind}),
    "control_plane:visit": PostedAction(data=lambda _s: {"subject": "machine", "name": "lab-1"}),
}


def _answers_get(pattern: URLPattern) -> bool:
    view = getattr(pattern.callback, "view_class", None)
    return view is None or ("get" in view.http_method_names and hasattr(view, "get"))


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
    """The address of each page an operator loads, by its route's name. An
    extension's page of one record is left out, since the bench holds none."""

    found = {
        name: reverse(name, kwargs=SAMPLES[name](seeded) if route.pattern.pattern.converters else None)
        for name, route in page_routes().items()
        if not route.pattern.pattern.converters or route.view.__module__.startswith("hq.")
    }
    return found | {name: address() for name, address in ALSO.items()}


def actions(seeded: Seeded) -> dict[str, tuple[str, PostedAction]]:
    """Each action's address and what it is posted, by its route's name."""

    return {name: (reverse(name), action) for name, action in ACTIONS.items()}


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
