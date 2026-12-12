"""A Worker answering at a Cloudflare-hosted address beside a custom domain
(its workers.dev address or its Preview URLs) that no Access application
covers: a second public address, outside the zone's rules, whose name says the
account's workers.dev subdomain."""

from django.utils.text import get_text_list

from hq.domains.control_plane.observations.cloudflare import (
    ACCESS_APP_KIND,
    WORKER_KIND,
    WorkerRecord,
    workers_dev_address,
)

from .findings.model import Finding, FindingEstate, FindingRule
from .findings.steps import Do, Runs, Yours
from .references import Kind
from .tone import Tone
from .ui import ended
lazy from . import exposure, workers
lazy from .facts import inventory_records

ON_WORKERS_DEV = "worker-on-workers-dev"
# Cloudflare's own ways to close a workers.dev address: turn it off, in the
# Wrangler configuration since the dashboard's switch comes back on at the
# next deploy (developers.cloudflare.com/workers/configuration/routing/workers-dev/),
# or require a sign-in with Access (developers.cloudflare.com/workers/configuration/previews/).
CLOSE = (
    "Set workers_dev and preview_urls to false in the Worker's Wrangler configuration and deploy it,"
    " or put its workers.dev addresses behind Cloudflare Access."
)



def _worker_of(finding: Finding, _node: object) -> str:
    return finding.part


def _subject(estate: FindingEstate, worker: WorkerRecord) -> str:
    """The service page of its first custom domain HQ draws, else its
    connection's, else none."""

    nodes = {node.id for node in estate.nodes()}
    service = next((node for node in (Kind.SERVICE.of(domain) for domain in worker.domains) if node in nodes), "")
    return service or estate.connections.get(worker.connection_ref, "")


def _hosted(worker: WorkerRecord) -> tuple[str, ...]:
    """The Cloudflare-hosted addresses it answers at that no Access application
    stands in front of, as their facts say them."""

    # Its Preview URLs as one pattern: each is <version or alias>-<worker> under the subdomain.
    previews = workers_dev_address(f"*-{worker.name}", worker.subdomain, on=worker.previews)
    addresses = (
        (worker.workers_dev, worker.workers_dev),
        (previews, f"Preview URLs under {worker.subdomain}.workers.dev"),
    )
    return tuple(said for address, said in addresses if address and not _behind_access(address))


def _behind_access(address: str) -> bool:
    """Whether an Access application's scope covers all of ``address``."""

    return any(exposure.gated_paths(record, address) == () for _read, record in inventory_records(ACCESS_APP_KIND))


def _on_workers_dev(estate: FindingEstate) -> tuple[Finding, ...]:
    return tuple(
        Finding(
            rule=ON_WORKERS_DEV,
            subject=_subject(estate, worker),
            part=worker.name,
            part_label=f"Worker {worker.name}",
            claim="Also reachable on workers.dev",
            severity=Tone.ATTENTION,
            gist=ended(f"{worker.domains[0]} also answers at {get_text_list(list(hosted), 'and')}"),
            evidence=(
                ("Custom domains", get_text_list(list(worker.domains), "and")),
                ("workers.dev", get_text_list(list(hosted), "and")),
            ),
            fixes=(Do(CLOSE, value='"workers_dev": false, "preview_urls": false', label="Turn off workers.dev"),),
            reads=WORKER_KIND,
        )
        for worker in workers.workers()
        if worker.domains and (hosted := _hosted(worker))
    )


RULES: tuple[FindingRule, ...] = (
    FindingRule(
        ON_WORKERS_DEV,
        "Worker also on workers.dev",
        Tone.ATTENTION,
        _on_workers_dev,
        gathered=True,
        remedy=Runs(
            "infrastructure.worker.workers_dev.close",
            target_of=_worker_of,
            intent="Turn off workers.dev",
            otherwise=Yours(Do(CLOSE, label="Turn off workers.dev"), "Closing it is held for an operator who may."),
        ),
        bars={
            Tone.ATTENTION: "a Worker with a custom domain is also reachable at its workers.dev address or Preview URLs"
        },
        clears="the Worker is reachable only at its custom domains",
        unserved_names=True,
    ),
)
