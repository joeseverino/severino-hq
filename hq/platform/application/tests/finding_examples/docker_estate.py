from unittest import mock

from hq.platform.core.testing import connection, declare

from ...findings.steps import ByHand, Do, Why
from ..test_github_estate import store as github
from . import Example, Examples, Raised, Says, on

ON_LAB = {"connection_ref": "example-portainer", "environment_id": 1, "host": "lab-1", "host_address": "192.0.2.10"}
OLD, NEW, LOOSE = "sha256:" + "a" * 64, "sha256:" + "b" * 64, "sha256:" + "c" * 64


def lab() -> None:
    """lab-1, whose containers example-portainer reads, and which HQ manages through it."""

    connection("portainer", "example-portainer", manages=True)
    declare("lab-1", "machine", {"name": "lab-1", "addresses": ["192.0.2.10"]})


def container(name: str, stack: str = "") -> dict:
    return {"name": name, "host": "lab-1", "connection_ref": "example-portainer", "stack": stack}


def image(id_: str, *tags: str, running: str = "", reference: str = "") -> dict:
    containers = [{"container": running, "reference": reference, "service": running}] if running else []
    return {**ON_LAB, "id": id_, "tags": list(tags), "containers": containers}


def images(*records: dict, raises: tuple[Says, ...] = ()) -> Example:
    return Example(readings={"portainer.image": records}, given=lab, raises=raises)


# The worker's image, which the release pins and nothing runs between its runs.
WORKER = {**image(LOOSE), "digests": [f"ghcr.io/example/worker@{LOOSE}"], "size": 1_000_000}


def kept(*records: dict, raises: tuple[Says, ...] = ()) -> Example:
    """``records`` on lab-1, with the worker's image one HQ keeps."""

    def given():
        lab()
        return mock.patch(
            "hq.platform.application.docker_estate.release_pins", return_value=(f"ghcr.io/example/worker@{LOOSE}",)
        )

    return Example(readings={"portainer.image": records}, given=given, raises=raises)


# a-web, which a connected repository's Compose file declares, beside a-stray, started by hand.
BESIDE = {
    "portainer.container": (container("a-web", "a-project"), container("a-stray")),
    "portainer.compose_project": (
        {"host": "lab-1", "name": "a-project", "config_files": ["/srv/apps/a-project/compose.yaml"]},
    ),
}


def held_in_git() -> None:
    lab()
    github(compose=["compose/a-project/compose.yaml"])


def ours() -> object:
    held_in_git()
    return mock.patch("hq.platform.application.docker_estate.is_own", lambda *at: at == ("lab-1", "a-stray"))


# web runs the image example/web:1 named before the last pull; job runs one no tag names.
BEHIND = (image(OLD, running="web", reference="example/web:1"), image(NEW, "example/web:1"))
UNTAGGED = (image(LOOSE, running="job", reference=LOOSE),)
IN_USE = image(NEW, "example/web:1", running="web", reference="example/web:1")
CURRENT = images(IN_USE)

EXAMPLES = (
    Examples(
        "unrecognized-container",
        # The container its compose project declares is not reported.
        fires=(
            Example(
                readings=BESIDE,
                given=held_in_git,
                raises=(
                    Raised(
                        on("lab-1", "Unrecognized container a-stray"),
                        presses=("infrastructure.resource.adopt",),
                        steps=(
                            ByHand(
                                "Remove container", 'ssh lab-1 "sudo docker rm -f a-stray"', Why.NO_COMMAND, "lab-1"
                            ),
                        ),
                    ),
                ),
            ),
        ),
        # Nor is one where no repository says what belongs there, nor HQ's own.
        quiet=(Example(readings=BESIDE, given=lab), Example(readings=BESIDE, given=ours)),
    ),
    Examples(
        "container-image-behind",
        fires=(
            images(
                *BEHIND,
                *UNTAGGED,
                raises=(
                    Raised(
                        "web: Runs an older example/web:1",
                        steps=(Do("Recreate web from its compose project on lab-1.", label="Recreate container"),),
                    ),
                ),
            ),
            # Its command names its machine and the file that defines it, where that is read.
            Example(
                readings={
                    "portainer.image": BEHIND,
                    "portainer.container": (container("web", "shop"),),
                    "portainer.compose_project": (
                        {"host": "lab-1", "name": "shop", "config_files": ["/srv/shop/compose.yaml"]},
                    ),
                },
                given=lab,
                raises=(
                    Raised(
                        "web: Runs an older example/web:1",
                        steps=ByHand.on(
                            "lab-1",
                            "Recreate container",
                            "docker compose -f /srv/shop/compose.yaml up -d --force-recreate web",
                            Why.NO_COMMAND,
                        ),
                    ),
                ),
            ),
        ),
        quiet=(CURRENT,),
    ),
    Examples(
        "container-image-untagged",
        fires=(images(*BEHIND, *UNTAGGED, raises=("job: Runs an untagged image",)),),
        quiet=(CURRENT,),
    ),
    Examples(
        "container-images-unused",
        # Removed by name, so the step leaves what HQ keeps and what runs.
        fires=(
            kept(
                IN_USE,
                WORKER,
                {**image(OLD, "example/web:0"), "size": 2_000_000},
                raises=(Raised(on("lab-1", "1 unused image"), evidence=(("Image", "example/web:0"),)),),
            ),
        ),
        quiet=(CURRENT, kept(IN_USE, WORKER)),
    ),
)
