"""HQ's own address, as the deployment declares it, for a reader outside HQ.

A leaf, so anything that addresses HQ (a link it hands out, the issuer of an
assertion it signs) reads it without reaching what ``hq_self`` derives.
"""

from django.conf import settings


def site_url(path: str) -> str:
    """The address of one of HQ's own pages, for a reader outside it, such as an agent's client.

    Built from the declared site host over HTTPS, never from the request:
    HQ is served behind a TLS proxy that it does not take forwarded headers
    from, so the scheme a request arrives with is the proxy's, not the reader's.
    With no site host declared it is the path alone, which still names the
    page, where an address with no host would name none.
    """

    host = settings.SEVERINO_SITE_HOST
    return f"https://{host}{path}" if host else path
