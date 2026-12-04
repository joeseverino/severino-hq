"""A Worker answering at a Cloudflare-hosted address beside a custom domain
(its workers.dev address or its Preview URLs): a second public address,
outside the zone's rules, whose name says the account's workers.dev
subdomain."""

from django.utils.text import get_text_list

from hq.domains.control_plane.observations.cloudflare import WORKER_KIND, WorkerRecord

from .findings.model import Finding, FindingEstate, FindingRule
from .findings.steps import Do
from .references import Kind
from .tone import Tone
lazy from . import workers

ON_WORKERS_DEV = "worker-on-workers-dev"
# Cloudflare's own ways to close a workers.dev address: turn it off, in the
# Wrangler configuration since the dashboard's switch comes back on at the
# next deploy (developers.cloudflare.com/workers/configuration/routing/workers-dev/),
# or require a sign-in with Access (developers.cloudflare.com/workers/configuration/previews/).
CLOSE = (
    "Set workers_dev and preview_urls to false in the Worker's Wrangler configuration and deploy it,"
    " or put its workers.dev addresses behind Cloudflare Access."
)


def _subject(estate: FindingEstate, worker: WorkerRecord) -> str:
    """The service page of its first custom domain HQ draws, else its
    connection's, else none."""

    nodes = {node.id for node in estate.nodes()}
    service = next((node for node in (Kind.SERVICE.of(domain) for domain in worker.domains) if node in nodes), "")
    return service or estate.connections.get(worker.connection_ref, "")


def _hosted(worker: WorkerRecord) -> tuple[str, ...]:
    """The Cloudflare-hosted addresses it answers at, as their facts say them."""

    return (
        *((worker.workers_dev,) if worker.workers_dev else ()),
        *((f"Preview URLs under {worker.subdomain}.workers.dev",) if worker.previews else ()),
    )


def _on_workers_dev(estate: FindingEstate) -> tuple[Finding, ...]:
    return tuple(
        Finding(
            rule=ON_WORKERS_DEV,
            subject=_subject(estate, worker),
            part=worker.name,
            part_label=f"Worker {worker.name}",
            claim="Also answers on workers.dev",
            severity=Tone.ATTENTION,
            explanation=(
                f"What {worker.domains[0]} serves also answers at {get_text_list(list(hosted), 'and')},"
                " past the zone's rules, under the account's workers.dev subdomain."
            ),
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
        operator_action=Do(CLOSE, label="Turn off workers.dev"),
        no_help_reason="HQ reads Workers and holds no credential that changes one.",
        bars={Tone.ATTENTION: "a Worker with a custom domain also answers at its workers.dev address or Preview URLs"},
        clears="the Worker answers only at its custom domains",
    ),
)
