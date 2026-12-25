"""Reading an image's tags, labels and attestations from its registry, anonymously.

The OCI distribution API is the same on Docker Hub, GitHub's registry and Quay,
and a public repository hands out an anonymous pull token, so no credential
exists to hold and HQ reads it itself (``application.public_registry``) rather
than a controller. Every host here is named by someone else, so each request is
checked before it is made (docs/Derived-Facts.md#containers-and-images).
"""

import json
import re
import urllib.parse
from base64 import b64decode
from typing import Any

import httpx2

from hq.platform.core.errors import UpstreamUnavailable

from .images import DOCKER_HUB, ImageRef
from .outside_service import Answer, OutsideService
from .reach import public_host
from .url_query import with_query
lazy from .web_addresses import https_url

TIMEOUT_SECONDS = 10
# Docker Hub serves its registry API from a different host than its name.
_API_HOST = {DOCKER_HUB: "registry-1.docker.io"}
PAGE_SIZE = 1000
# Enough for any repository's recent history; nginx alone has thousands.
MAX_PAGES = 5
_CHALLENGE = re.compile(r'(\w+)="([^"]*)"')


# A tag list or a manifest is kilobytes; anything near this is not one.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class RegistryReadError(UpstreamUnavailable):
    """The registry could not be read, in words a person can act on."""


class RegistryPrivate(RegistryReadError):
    """The registry will not hand an anonymous reader this image: an answer
    about the image, not an outage, so it is kept as the image's reading
    rather than retried as a failure."""

    @classmethod
    def of(cls, image: ImageRef) -> RegistryPrivate:
        # The fact alone: the refusal's status adds nothing a reader acts on.
        return cls(f"The registry keeps {image.name} private")


REGISTRY = OutsideService("the registry", RegistryReadError)


def _checked(request: httpx2.Request) -> None:
    """Every request, the first and each redirect to a registry's CDN, checked
    before it is made. httpx2 leaves the registry's token behind once a
    redirect changes origin."""

    if not https_url(str(request.url)):
        raise RegistryReadError("A registry pointed somewhere other than an HTTPS address.")
    if not public_host(request.url.host):
        raise RegistryReadError(f"HQ does not read {request.url.host}, which is not a public address.")


def tags(image: ImageRef) -> list[str]:
    """Every tag the registry lists for ``image``'s repository."""

    host = _API_HOST.get(image.registry, image.registry)
    path = with_query(f"/v2/{image.repository}/tags/list", {"n": PAGE_SIZE})
    token = ""
    found: list[str] = []
    for _page in range(MAX_PAGES):
        body, response, token = _get(host, path, image, token)
        found.extend(str(tag) for tag in (body.get("tags") or ()) if tag)
        path = response.links.get("next", {}).get("url", "")
        if not path:
            break
        # The next page is on the same registry, whatever host the link names.
        path = urllib.parse.urlsplit(path)._replace(scheme="", netloc="").geturl()
    return found


# A multi-platform image is an index of per-platform manifests; either answers.
_MANIFESTS = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
PLATFORM = ("linux", "amd64")


def _platform(manifests: list[dict[str, Any]]) -> dict[str, Any]:
    """The linux/amd64 entry of an index, or its first."""

    return next(
        (
            item
            for item in manifests
            if (item.get("platform") or {}).get("os") == PLATFORM[0]
            and (item.get("platform") or {}).get("architecture") == PLATFORM[1]
        ),
        manifests[0],
    )


def labels(image: ImageRef) -> dict[str, str]:
    """The labels the image was built with, for the digest or tag it names.

    From the image's own config, so the repository it says it is built from
    is the image's word, not a guess from its name.
    """

    host = _API_HOST.get(image.registry, image.registry)
    reference = image.digest or image.tag or "latest"
    manifest, _response, token = _get(host, f"/v2/{image.repository}/manifests/{reference}", image, "", _MANIFESTS)
    if manifest.get("manifests"):
        chosen = _platform(manifest["manifests"])
        manifest, _response, token = _get(
            host, f"/v2/{image.repository}/manifests/{chosen.get('digest', '')}", image, token, _MANIFESTS
        )
    config = (manifest.get("config") or {}).get("digest", "")
    if not config:
        return {}
    body, _response, _token = _get(host, f"/v2/{image.repository}/blobs/{config}", image, token)
    found = (body.get("config") or {}).get("Labels") or {}
    return {str(key): str(value) for key, value in found.items()}


# Where BuildKit attaches an image's SBOM and provenance: a manifest beside the
# platform's in the index, one in-toto statement per layer.
_ATTESTATION = "attestation-manifest"
SBOM_PREDICATES = ("https://spdx.dev/Document", "https://cyclonedx.org/bom")
PROVENANCE_PREDICATES = ("https://slsa.dev/provenance/v0.2", "https://slsa.dev/provenance/v1")
# An SBOM names every package in the image; a large one is a few megabytes.
MAX_STATEMENT_BYTES = 32 * 1024 * 1024


def attestations(image: ImageRef, digest: str) -> dict[str, Any]:
    """What the publisher attached to ``digest``: ``{platform_digest,
    statements: [(predicate type, predicate)]}``, SBOM and provenance only,
    whether BuildKit put it in the image's index or cosign beside it.

    Metadata beside the image, read like its manifest: no layer of the image
    itself is fetched, and nothing is run.
    """

    host = _API_HOST.get(image.registry, image.registry)
    index, _response, token = _get(host, f"/v2/{image.repository}/manifests/{digest}", image, "", _MANIFESTS)
    platform, statements = _in_index(host, image, digest, index, token)
    if not any(predicate in SBOM_PREDICATES for predicate, _stated in statements):
        statements += _in_bundles(host, image, digest, token)
    return {"platform_digest": platform, "statements": statements}


# How cosign attaches an attestation (``cosign attest``, 3.0 on): a Sigstore
# bundle whose DSSE envelope holds the in-toto statement, in a manifest that
# refers to the image (sigstore/cosign specs/BUNDLE_SPEC.md).
_BUNDLE = "application/vnd.dev.sigstore.bundle.v0.3+json"
_BUNDLE_PREDICATE = "dev.sigstore.bundle.predicateType"


def _in_bundles(host: str, image: ImageRef, digest: str, token: str) -> list[tuple[str, dict[str, Any]]]:
    """The newest SBOM cosign attached to ``digest``, by the referrers tag its
    referrers are listed under where a registry has no referrers API, which
    GHCR does not (OCI distribution spec, "Referrers Tag Schema").

    The bundle's signature is not checked: it is read as the publisher's word,
    as BuildKit's unsigned statements are, and only where it says it is about
    ``digest``."""

    listed = f"/v2/{image.repository}/manifests/{digest.replace(':', '-')}"
    index, _response, token = _get(host, listed, image, token, _MANIFESTS, missing_ok=True)
    boms = [
        item
        for item in index.get("manifests") or ()
        if item.get("artifactType") == _BUNDLE
        and (item.get("annotations") or {}).get(_BUNDLE_PREDICATE) in SBOM_PREDICATES
    ]
    if not boms:
        return []
    newest = max(boms, key=lambda item: str(item["annotations"].get("org.opencontainers.image.created", "")))
    path = f"/v2/{image.repository}/manifests/{newest.get('digest', '')}"
    manifest, _response, token = _get(host, path, image, token, _MANIFESTS)
    bundle, _token = _blob(host, image, next(iter(manifest.get("layers") or ()), {}), token)
    try:
        statement = json.loads(b64decode(bundle["dsseEnvelope"]["payload"]))
        about = {each["digest"].get("sha256") for each in statement["subject"]}
        stated = [(str(statement["predicateType"]), dict(statement["predicate"]))]
    except KeyError, TypeError, ValueError:
        # No statement in it: nothing the publisher said of the image.
        return []
    return stated if digest.removeprefix("sha256:") in about else []


def _blob(host: str, image: ImageRef, layer: dict[str, Any], token: str) -> tuple[dict[str, Any], str]:
    """The document an attestation's ``layer`` holds."""

    if int(layer.get("size") or 0) > MAX_STATEMENT_BYTES:
        raise RegistryReadError(f"An attestation of {image.name} is larger than HQ reads.")
    body, _response, token = _get(
        host, f"/v2/{image.repository}/blobs/{layer.get('digest', '')}", image, token, limit=MAX_STATEMENT_BYTES
    )
    return body, token


def _in_index(
    host: str, image: ImageRef, digest: str, index: dict[str, Any], token: str
) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
    """The platform's digest, and the statements BuildKit put beside it."""

    manifests = [item for item in index.get("manifests") or () if isinstance(item, dict)]
    runnable = [
        item for item in manifests if (item.get("annotations") or {}).get("vnd.docker.reference.type") != _ATTESTATION
    ]
    if not runnable:
        return digest, []
    platform = str(_platform(runnable).get("digest", ""))
    attached = next(
        (
            item
            for item in manifests
            if (item.get("annotations") or {}).get("vnd.docker.reference.type") == _ATTESTATION
            and (item.get("annotations") or {}).get("vnd.docker.reference.digest") == platform
        ),
        None,
    )
    if attached is None:
        return platform, []
    manifest, _response, token = _get(
        host, f"/v2/{image.repository}/manifests/{attached.get('digest', '')}", image, token, _MANIFESTS
    )
    statements = []
    for layer in manifest.get("layers") or ():
        predicate = str((layer.get("annotations") or {}).get("in-toto.io/predicate-type", ""))
        if predicate not in SBOM_PREDICATES + PROVENANCE_PREDICATES:
            continue
        body, token = _blob(host, image, layer, token)
        statements.append((predicate, body.get("predicate") or {}))
    return platform, statements


def digest_of(image: ImageRef, tag: str) -> str:
    """The digest ``tag`` names now (``sha256:…``), from a ``HEAD`` of its manifest.

    ``HEAD`` because Docker Hub counts a manifest ``GET`` against its anonymous
    pull limit and does not count this.
    """

    host = _API_HOST.get(image.registry, image.registry)
    _body, response, _token = _get(
        host, f"/v2/{image.repository}/manifests/{tag}", image, "", _MANIFESTS, method="HEAD"
    )
    found = str(response.headers.get("Docker-Content-Digest", "") or "")
    return found if re.fullmatch(r"sha256:[0-9a-f]{64}", found) else ""


def _get(
    host: str,
    path: str,
    image: ImageRef,
    token: str,
    accept: str = "application/json",
    method: str = "GET",
    limit: int = MAX_RESPONSE_BYTES,
    *,
    missing_ok: bool = False,
) -> tuple[dict[str, Any], httpx2.Response, str]:
    answer = _request(f"https://{host}{path}", token, accept, method, limit)
    challenge = answer.response.headers.get("WWW-Authenticate", "") or ""
    if answer.response.status_code == 401 and not token and challenge.lower().startswith("bearer"):
        token = _anonymous_token(challenge, image)
        answer = _request(f"https://{host}{path}", token, accept, method, limit)
    if missing_ok and answer.response.status_code == 404:
        return {}, answer.response, token
    if not answer.response.is_success:
        raise RegistryReadError(
            f"The registry returned HTTP {answer.response.status_code} for {image.name}.", retry_at=answer.retry_at
        )
    return ({} if method == "HEAD" else answer.json_object()), answer.response, token


def _request(
    url: str, token: str, accept: str = "application/json", method: str = "GET", limit: int = MAX_RESPONSE_BYTES
) -> Answer:
    headers = {"Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return REGISTRY.ask(
        url,
        method=method,
        headers=headers,
        timeout=TIMEOUT_SECONDS,
        limit=limit,
        follow_redirects=True,
        on_request=(_checked,),
    )


def _anonymous_token(challenge: str, image: ImageRef) -> str:
    fields = dict(_CHALLENGE.findall(challenge))
    realm = fields.get("realm", "")
    if not https_url(realm):
        raise RegistryReadError(f"The registry offers no anonymous access to {image.name}.")
    query = {"service": fields.get("service", ""), "scope": f"repository:{image.repository}:pull"}
    url = with_query(realm, {key: value for key, value in query.items() if value})
    answer = _request(url, "")
    if not answer.response.is_success:
        raise RegistryPrivate.of(image)
    body = answer.json_object()
    token = str(body.get("token") or body.get("access_token") or "")
    if not token:
        raise RegistryReadError(f"The registry gave no anonymous token for {image.name}.")
    return token
