"""Whether the web can sign anyone in through an identity provider, asked before
it has to: ``python -m hq.platform.core.provider_asked ISSUER``.

``hq-host`` runs it where the web runs (``controller/host/provider.go``), with
the client a sign-in uses, so what fails here fails there. It needs no
settings and prints what failed as JSON, blank where nothing did.
"""

import json
import ssl
import sys

import requests

TIMEOUT = 10

# OpenSSL's codes for a certificate whose authority is not among the roots
# (openssl-verification-options(1)): unable to get the issuer, self-signed,
# self-signed in the chain, and unable to verify the first certificate.
UNKNOWN_AUTHORITY = {2, 18, 19, 20, 21}


def _refusal(exc: BaseException | None) -> ssl.SSLCertVerificationError | None:
    """The certificate's own refusal, which each client wraps in an error of its own."""

    while exc is not None:
        for said in (exc, *exc.args):
            if isinstance(said, ssl.SSLCertVerificationError):
                return said
        exc = exc.__cause__ or exc.__context__
    return None


def asked(issuer: str) -> dict[str, object]:
    """What keeps a sign-in through ``issuer`` from working, and whether that
    is its certificate's authority, which this server does not trust."""

    if not issuer:
        return {"failed": "SEVERINO_OIDC_ISSUER is not set"}
    try:
        answer = requests.get(f"{issuer}/.well-known/openid-configuration", timeout=TIMEOUT, allow_redirects=False)
    except requests.exceptions.SSLError as exc:
        refusal = _refusal(exc)
        why = refusal.verify_message.rstrip(".") if refusal else "no secure connection was made"
        unknown = refusal is not None and refusal.verify_code in UNKNOWN_AUTHORITY
        return {"failed": f"HQ refuses the certificate of {issuer} ({why})", "untrusted": unknown}
    except requests.exceptions.RequestException:
        return {"failed": f"nothing answers HQ at {issuer}, or its name does not resolve on this server"}
    try:
        says = str(answer.json()["issuer"]).rstrip("/")
    except ValueError, LookupError, TypeError:
        return {"failed": f"what answers at {issuer} is not Pocket ID (HTTP {answer.status_code})"}
    if says != issuer:
        return {"failed": f"Pocket ID says its address is {says}, and SEVERINO_OIDC_ISSUER is {issuer}"}
    return {}


if __name__ == "__main__":
    json.dump(asked(sys.argv[1].rstrip("/")), sys.stdout)
