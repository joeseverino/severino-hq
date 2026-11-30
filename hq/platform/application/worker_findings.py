"""A Worker answering on workers.dev beside a custom domain: a second public
address, outside the zone's rules and Access, whose name says the account's
workers.dev subdomain."""

from hq.domains.control_plane.observations.cloudflare import WORKER_KIND, WorkerRecord

from .findings.model import Finding, FindingEstate, FindingRule
from .findings.steps import Do
from .references import Kind
from .tone import Tone
lazy from . import workers

ON_WORKERS_DEV = "worker-on-workers-dev"


def _subject(estate: FindingEstate, worker: WorkerRecord) -> str:
    """The service page of its first custom domain HQ draws, else its
    connection's, else none."""

    nodes = {node.id: node for node in estate.nodes()}
    services = (Kind.SERVICE.of(domain) for domain in worker.domains)
    connections = (
        node.id for node in nodes.values() if node.kind == "connection" and node.connection_ref == worker.connection_ref
    )
    return next((node for node in (*services, *connections) if node in nodes), "")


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
                f"{worker.workers_dev} serves what {worker.domains[0]} serves, past the zone's rules,"
                " and names the account's workers.dev subdomain."
            ),
            evidence=(("Custom domains", ", ".join(worker.domains)), ("workers.dev", worker.workers_dev)),
            fixes=(
                # The dashboard's switch alone comes back on at the next
                # Wrangler deploy (developers.cloudflare.com/workers/configuration/routing/workers-dev/).
                Do(
                    f"Set workers_dev to false in {worker.name}'s Wrangler configuration, then deploy it.",
                    value='"workers_dev": false',
                ),
            ),
            reads=WORKER_KIND,
        )
        for worker in workers.workers()
        if worker.workers_dev and worker.domains
    )


RULES: tuple[FindingRule, ...] = (
    FindingRule(
        ON_WORKERS_DEV,
        "Worker also on workers.dev",
        Tone.ATTENTION,
        _on_workers_dev,
        gathered=True,
        operator_action="Set workers_dev to false in the Worker's Wrangler configuration and deploy it.",
        no_help_reason="HQ reads Workers and holds no credential that changes one.",
        bars={Tone.ATTENTION: "a Worker with a custom domain also answers at its workers.dev address"},
        clears="the Worker answers only at its custom domains",
    ),
)
