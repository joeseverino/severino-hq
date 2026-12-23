"""An image read from its registry, anonymously, and never from an address
inside: every host here is named by someone else, so none is trusted."""

from contextlib import contextmanager

from django.test import SimpleTestCase

from ..images import ImageRef
from ..oci_registry import (
    MAX_RESPONSE_BYTES,
    MAX_STATEMENT_BYTES,
    RegistryReadError,
    attestations,
    digest_of,
    labels,
    tags,
)
from .network import PUBLIC, Response, answering, moved, resolving

# The made-up hosts a registry, its token service and its CDN answer at, and one inside.
NAMES = dict.fromkeys(("registry.example", "auth.example", "cdn.example"), PUBLIC) | {"inside.example": "10.0.0.7"}
IMAGE = ImageRef.parse("registry.example/team/app:1.0.0")
PLATFORM = ImageRef.parse("registry.example/team/app@sha256:platform")
# The digest a tag resolves to.
DIGEST = "sha256:" + "f" * 64
SOURCE = {"org.opencontainers.image.source": "https://github.com/team/app"}
SPDX, SLSA = "https://spdx.dev/Document", "https://slsa.dev/provenance/v1"
INDEX = {
    "manifests": [
        {"digest": "sha256:other", "platform": {"os": "linux", "architecture": "arm64"}},
        {"digest": "sha256:platform", "platform": {"os": "linux", "architecture": "amd64"}},
        {
            "digest": "sha256:attached",
            "platform": {"os": "unknown", "architecture": "unknown"},
            "annotations": {
                "vnd.docker.reference.type": "attestation-manifest",
                "vnd.docker.reference.digest": "sha256:platform",
            },
        },
    ]
}


class Registry:
    """A public registry: an anonymous token first, then what it holds, each
    path answered as ``changed`` says where it names one."""

    def __init__(self, changed=None, *, realm="https://auth.example/token"):
        self.realm, self.asked = realm, []
        self.paths = {
            "/token": Response({"token": "anonymous"}),
            "/v2/team/app/manifests/1.0.0": Response(INDEX, {"Docker-Content-Digest": DIGEST}),
            "/v2/team/app/manifests/sha256:index": Response(INDEX),
            "/v2/team/app/manifests/sha256:platform": Response({"config": {"digest": "sha256:config"}}),
            "/v2/team/app/blobs/sha256:config": Response({"config": {"Labels": SOURCE}}),
            "/blob": Response({"config": {"Labels": {"example": "label"}}}),
            **(changed or {}),
        }

    def __call__(self, request):
        url, bearer = request.url, request.headers.get("Authorization")
        self.asked.append((request.method, str(url), bearer))
        if url.host == "registry.example" and bearer != "Bearer anonymous":
            challenge = f'Bearer realm="{self.realm}",service="registry.example"'
            return Response({}, {"WWW-Authenticate": challenge}, status=401)
        if url.path == "/v2/team/app/tags/list":
            if "last" in url.params:
                return self.paths.get(url.path) or Response({"tags": ["2.0.0"]})
            after = {"Link": '</v2/team/app/tags/list?last=1.1.0&n=1000>; rel="next"'}
            return self.paths.get(url.path) or Response({"tags": ["1.0.0", "1.1.0"]}, after)
        return self.paths[url.path]


@contextmanager
def reads(registry):
    """``registry`` answering, at made-up hosts that resolve to the internet but for the one inside."""

    with resolving(NAMES), answering(registry):
        yield registry


class RegistryTests(SimpleTestCase):
    def test_an_image_is_read_anonymously_from_the_platform_the_machines_run(self):
        with reads(Registry()) as registry:
            self.assertEqual(tags(IMAGE), ["1.0.0", "1.1.0", "2.0.0"])
            self.assertTrue(any("scope=repository%3Ateam%2Fapp%3Apull" in url for _method, url, _ in registry.asked))
            self.assertEqual(labels(IMAGE), SOURCE)
            registry.asked.clear()
            self.assertEqual(digest_of(IMAGE, "1.0.0"), DIGEST)
            # Its digest alone, which no pull is counted for.
            self.assertNotIn("GET", [method for method, url, _ in registry.asked if "/manifests/" in url])

    def test_the_statements_beside_the_platform_are_read_but_for_one_too_large_to_be_one(self):
        def attached(size):
            layers = [
                {"digest": f"sha256:{name}", "size": size, "annotations": {"in-toto.io/predicate-type": kind}}
                for name, kind in (("sbom", SPDX), ("provenance", SLSA), ("other", "https://example.test/unknown"))
            ]
            blobs = {
                f"/v2/team/app/blobs/sha256:{name}": Response({"predicate": {}}) for name in ("sbom", "provenance")
            }
            return Registry({"/v2/team/app/manifests/sha256:attached": Response({"layers": layers}), **blobs})

        with reads(attached(10)):
            found = attestations(PLATFORM, "sha256:index")
        self.assertEqual(found["platform_digest"], "sha256:platform")
        self.assertEqual([kind for kind, _predicate in found["statements"]], [SPDX, SLSA])

        too_large = self.assertRaisesMessage(RegistryReadError, "larger than HQ reads")
        with reads(attached(MAX_STATEMENT_BYTES + 1)) as registry, too_large:
            attestations(PLATFORM, "sha256:index")
        self.assertFalse([url for _method, url, _ in registry.asked if "/blobs/" in url])

    def test_a_private_or_oversized_answer_is_refused_in_its_own_words(self):
        for case, changed, said in (
            ("private", {"/token": Response({"errors": [{"code": "UNAUTHORIZED"}]}, status=401)}, "private"),
            (
                "oversized",
                {"/v2/team/app/tags/list": Response(content=b"x" * (MAX_RESPONSE_BYTES + 1))},
                "too large",
            ),
        ):
            with self.subTest(case), reads(Registry(changed)), self.assertRaisesMessage(RegistryReadError, said):
                tags(IMAGE)

    def test_no_address_inside_or_over_plain_http_is_ever_asked_whoever_names_it(self):
        def elsewhere(location):
            return Registry({"/v2/team/app/blobs/sha256:config": moved(location, 307)})

        def read_tags(name):
            return lambda: tags(ImageRef.parse(f"{name}/team/app:1"))

        for case, registry, read, asked in (
            ("a registry by its name here", Registry(), read_tags("localhost:5000"), 0),
            ("a registry on this machine", Registry(), read_tags("127.0.0.1:5000"), 0),
            ("a registry inside", Registry(), read_tags("10.0.0.5:5000"), 0),
            ("a token service", Registry(realm="https://inside.example/token"), read_tags("registry.example"), 1),
            *(
                (f"a move to {location}", elsewhere(location), lambda: labels(PLATFORM), None)
                for location in ("http://cdn.example/blob", "https://inside.example/blob", "https://10.0.0.5/blob")
            ),
        ):
            with self.subTest(case), reads(registry):
                with self.assertRaises(RegistryReadError):
                    read()
                hosts = {url.split("/")[2] for _method, url, _ in registry.asked}
                self.assertLessEqual(hosts, {"registry.example", "auth.example"})
                if asked is not None:
                    self.assertEqual(len(registry.asked), asked)

    def test_a_move_to_a_public_cdn_is_followed_without_the_registrys_token(self):
        with reads(Registry({"/v2/team/app/blobs/sha256:config": moved("https://cdn.example/blob", 307)})) as registry:
            self.assertEqual(labels(PLATFORM), {"example": "label"})
        self.assertEqual(registry.asked[-1], ("GET", "https://cdn.example/blob", None))
