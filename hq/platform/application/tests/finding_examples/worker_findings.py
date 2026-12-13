from . import Example, Examples, Raised

WORKER = "cloudflare.worker"
ALSO = "Worker example-site: Also reachable on workers.dev"


def worker(*domains: str, on: bool = False, previews: bool = False) -> Example:
    """The Worker example-site on ``domains``, answering at its workers.dev
    address (``on``) or its Preview URLs there too where it is given."""

    record = {
        "connection_ref": "example-cloudflare",
        "account_id": "0123abcd",
        "name": "example-site",
        "domains": list(domains),
        "on_workers_dev": on,
        "previews": previews,
        "subdomain": "example-account" if on or previews else "",
    }
    raises = (
        (Raised(ALSO, presses=("infrastructure.worker.workers_dev.close",)),) if domains and (on or previews) else ()
    )
    # The zone holding them, so the domain is a service HQ draws.
    zone = {"connection_ref": "example-cloudflare", "zone": "example.com"}
    return Example(readings={WORKER: [record], "cloudflare.zone": [zone]}, raises=raises)


EXAMPLES = (
    Examples(
        "worker-on-workers-dev",
        # On its custom domain and its workers.dev address, or its Preview URLs alone.
        fires=(worker("site.example.com", on=True), worker("site.example.com", previews=True)),
        # On its custom domain alone; on workers.dev alone, which is then its only address.
        quiet=(worker("site.example.com"), worker(on=True, previews=True)),
    ),
)
