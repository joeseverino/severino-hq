from . import Example, Examples

WORKER = "cloudflare.worker"
ALSO = "Worker example-site: Also answers on workers.dev"


def worker(*domains: str, workers_dev: str = "") -> Example:
    """The Worker example-site on ``domains``, answering at ``workers_dev``
    too where it is given."""

    record = {
        "connection_ref": "example-cloudflare",
        "account_id": "0123abcd",
        "name": "example-site",
        "domains": list(domains),
        "workers_dev": workers_dev,
    }
    raises = (ALSO,) if domains and workers_dev else ()
    # The zone holding them, so the domain is a service HQ draws.
    zone = {"connection_ref": "example-cloudflare", "zone": "example.com"}
    return Example(readings={WORKER: [record], "cloudflare.zone": [zone]}, raises=raises)


EXAMPLES = (
    Examples(
        "worker-on-workers-dev",
        # On its custom domain and its workers.dev address.
        fires=(worker("site.example.com", workers_dev="example-site.example-account.workers.dev"),),
        # On its custom domain alone; on workers.dev alone, which is then its only address.
        quiet=(worker("site.example.com"), worker(workers_dev="example-site.example-account.workers.dev")),
    ),
)
