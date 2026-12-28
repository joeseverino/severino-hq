from contextlib import ExitStack
from datetime import timedelta
from unittest import mock

from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import declare

from .... import inbound_testing
from ....cadence import note_automation
from ....exposure import OPEN, PRIVATE
from ....findings.model import LookInto
from ....findings.steps import ByHand, Do, Why
from ....github_estate_testing import check_runs
from ....machines import Machine
from ....playbook_reach import login_profile
from ....tone import Tone
from ...procedures import commits_scanned
from ...test_app_update_approval import APPLY as APPLIER, PERSON, applies
from ...test_app_updates import RUNNING, UPDATER, arranged, moved, pull
from ...test_container_standard import KEPT, NO_PLAYBOOK, runtime
from ...test_containers import HIGH, built, estate, exposed, running
from ...test_github_estate import store as github
from ...test_upgrades import TARGET
from .. import Example, Examples, Raised, answering, on

PROXY = "example/socket-proxy"
DIGEST, OTHER = "sha256:" + "e" * 64, "sha256:" + "f" * 64
SOCKET = {"type": "bind", "source": "/var/run/docker.sock", "destination": "/var/run/docker.sock", "read_only": True}
# A system path it can write, beside each other kind of mount.
MOUNTED = [
    {"type": "bind", "source": "/etc", "destination": "/host/etc", "read_only": False},
    {"type": "bind", "source": "/srv/web/site", "destination": "/site", "read_only": False},
    {"type": "volume", "source": "0a1b2c3d" * 8, "destination": "/cache", "read_only": False},
    {"type": "volume", "source": "web_data", "destination": "/data", "read_only": True},
]
READ_ONLY = Do(
    "Set in its compose file",
    value="""services:
  web:
    volumes:
      - type: bind
        source: "/etc"
        target: "/host/etc"
        read_only: true
        bind:
          create_host_path: false
      - type: bind
        source: "/srv/web/site"
        target: "/site"
        bind:
          create_host_path: false
      - type: volume
        target: "/cache"
      - type: volume
        source: "web_data"
        target: "/data"
        read_only: true""",
    notes=(
        "Writes there fail, docker cp included.",
        "Then run docker compose up -d web in its directory.",
    ),
    label="Mount read-only",
)
# Nothing routes to it, and HQ read everything that could.
ADOPT = "infrastructure.resource.adopt"
UNROUTED = mock.patch("hq.platform.application.paths.reads_every_route", return_value=True)


def box(*, reach=None, runtimes=(), declared: dict | None = None, compose=(), raises=(), **said) -> Example:
    """example-box's containers (``test_containers.estate``): app behind a
    release, kuma behind its tag, web current; each reached as ``reach``
    says, its ``runtimes`` read, the containers ``declared`` watched, and
    the ``compose`` files a repository HQ reads holds."""

    def given():
        estate(**said)
        if runtimes:
            store("portainer.runtime", *list(runtimes))
        if compose:
            projects = [
                {"host": "example-box", "name": path.split("/")[1], "config_files": [f"/srv/apps/{path[8:]}"]}
                for path in compose
            ]
            store("portainer.compose_project", *projects)
            github(compose=list(compose), updater=UPDATER)
        for name, spec in (declared or {}).items():
            declare(
                f"example-box-{name}",
                "portainer.container",
                {"connection_ref": "example-portainer", "host": "example-box", "name": name, **spec},
            )
        return exposed(reach) if isinstance(reach, str) else reach

    return Example(given=given, raises=raises)


def started(reference: str, *digests: str, registry: dict | None = None, raises=()) -> Example:
    """proxy on example-box, started from ``reference``, its image held under ``digests``."""

    def given():
        store("portainer.container", *[running("proxy", reference)])
        image = {"connection_ref": "example-portainer", "host": "example-box", "id": DIGEST}
        user = {"container": "proxy", "reference": reference, "service": "proxy"}
        store(
            "portainer.image", *[{**image, "tags": [f"{PROXY}:1.13.1"], "digests": list(digests), "containers": [user]}]
        )
        read = registry or {"tags": ["1.13.1"]}
        store("registry.image", *[{"image": f"docker.io/{PROXY}", "read_at": timezone.now().isoformat(), **read}])

    return Example(given=given, raises=raises)


def pinned(claim: str, pin: str) -> Raised:
    said = f"proxy: {claim}"
    return Raised(said, evidence=(("Container", "proxy"), ("Machine", "example-box"), ("Pin it as", pin)))


ADVISED = "ghcr.io/example/app:v1.2.0 has 1 known vulnerability"
OWN = "the update to v1.3.0 has a known vulnerability of its own"
# The target, v1.3.0, is still affected by one; affected by the other alone.
UNFIXED = {**HIGH, "id": "GHSA-unfixed", "vulnerabilities": [["< 2.0.0", ""]]}
BROUGHT = {**HIGH, "id": "GHSA-brought", "vulnerabilities": [[">= 1.3.0", ""]]}
SET_APP = Do(
    "On example-box, set the image of app where it is defined, then start it again.",
    value="image: ghcr.io/example/app:v1.3.0",
    label="Set image",
)
COMPOSED = ["/opt/apps/kuma/compose.yaml", "/opt/apps/kuma/compose.override.yaml"]
SET_KUMA = Do(
    f"On example-box, set the image of kuma in {COMPOSED[1]}.",
    value="image: docker.io/example/kuma:2",
    label="Set image",
)
START_KUMA = ByHand.on(
    "example-box",
    "Start container",
    f"docker compose -f {COMPOSED[0]} -f {COMPOSED[1]} up -d kuma-web",
    Why.NO_COMMAND,
)
PINNED = f"ghcr.io/example/app:v1.2.1@{TARGET}"
PLANNED, LISTED = "/infrastructure/example-box-app/#upgrade", "/infrastructure/containers/"
# proxy, started from the newest tag its registry holds, by digest.
NEWEST = started(f"{PROXY}:1.13.1@{DIGEST}", f"{PROXY}@{DIGEST}")


def held(why: str, primary=("Open containers", LISTED), **said) -> Example:
    """A vulnerable app the internet reaches with no move worth making: said,
    not urged, and no step makes one."""

    steps = (Do("Move it to a release that fixes it.", label="Upgrade release"),)
    away, here = on("app", f"{ADVISED}, and {why}")
    # On the page of a container HQ declares, it is said without the container's name.
    here = here if "declared" in said else away
    return box(reach=OPEN, raises=(Raised((away, here), primary=primary, steps=steps),), **said)


BOX, EDGE = "example-box", "example-edge"
APPROVE, APPLY, OPEN_PR = "app_update.approve", "app_update.apply", "app_update.open"
KUMA = "Update kuma"
APP = "Update app"
REPOSITORY = {"compose": ["compose/app/compose.yaml"], "updater": UPDATER}
# The digest the new pin names, as its publisher attached nothing to it.
UNLISTED = {"digest": f"ghcr.io/example/app@{TARGET}", "image": "ghcr.io/example/app", "packages": [], "sbom": ""}


def applied_on(*hosts: str) -> ExitStack:
    """The one adopted playbook that applies an app update, written for
    ``hosts``, among the machines HQ knows."""

    return answering(
        {
            "app_release_runs.operation_registry": {APPLIER: applies(hosts=hosts)},
            "playbook_reach.machine_catalog": (Machine(BOX), Machine(EDGE)),
        }
    )


def update(
    *pulls,
    on: tuple[str, ...] | None = (BOX,),
    raises,
    scanned=(TARGET,),
    digests=(),
    branches=(),
    queued: bool | None = None,
    pulled: tuple[str, ...] = (),
    told: tuple[tuple[str, str, dict], ...] = (),
    silent: bool = False,
    commits: dict[str, dict[str, str]] | None = None,
    releasing: str = "",
    **held,
) -> Example:
    """example-box's app, held in example/alpha with ``pulls`` open and the
    repository's ``held`` fields, applied by a playbook written for ``on``
    (None for no playbook); its new pin's packages ``scanned``, what its
    publisher attached to each digest in ``digests``, the ``branches`` its
    last dependency run reported, and a run of that playbook waiting
    (``waiting_run``) where ``queued`` says whose, None for none, the
    apps example-box states it releases, where ``pulled`` names any,
    each event, what it is about and what it says ``told`` since the read,
    the playbook worker that applies it gone ``silent`` an hour ago, the scan
    of each of ``commits`` (``commits_scanned``), and a release at the
    commit ``releasing`` under way."""

    def given():
        arranged(*pulls, scanned=scanned, advisories=())
        for event, about, says in told:
            inbound_testing.told("example/alpha", event, about, says, at=timezone.now() + timedelta(seconds=1))
        if held:
            github(**{**REPOSITORY, **held})
        if branches:
            run = {"owner": "example", "repositories": ["example/alpha"], "outcome": "ok", "exit_code": 0}
            ran = {"started_at": timezone.now().isoformat(), "branches": list(branches)}
            store("github.dependency_run", *[{**run, **ran}])
        if digests:
            store("registry.digest", *list(digests))
        if queued is not None:
            waiting_run(own=queued)
        if pulled:
            pulled_on_box(*pulled)
        if commits:
            # The worker that applies it has reported and reaches the box.
            note_automation(login_profile(applies()))
            commits_scanned(commits, reaches=[{"machine": BOX, "profile": login_profile(applies())}])
        if releasing:
            waiting_run(own=False, revision=releasing)
        if silent:
            return worker_silent(applied_on(*on))
        return applied_on(*on) if on is not None else None

    return Example(given=given, raises=(*raises, KUMA))


def on_both(changed: Example) -> Example:
    """``changed``, its app running on example-edge too, under the same name."""

    def given():
        applied = changed.given()
        image = "ghcr.io/example/app:v1.2.0@sha256:aaa"
        apps = [running("app", image, host=host) for host in (BOX, EDGE)]
        store("portainer.container", *apps, running("kuma", "example/kuma@sha256:bbb"))
        project = {"name": "app", "config_files": ["/srv/apps/app/compose.yaml"]}
        store("portainer.compose_project", *({**project, "host": host} for host in (BOX, EDGE)))
        store("portainer.runtime", *({**runtime("app", service="app"), "host": host} for host in (BOX, EDGE)))
        return applied

    return Example(given=given, raises=changed.raises)


def held_branch(image: str, tag: str = "v1.2.1", digest: str = TARGET) -> dict:
    """Renovate's branch held until its release is old enough, moving ``image`` in app's Compose file to ``tag``."""

    upgrade = {"file": "compose/app/compose.yaml", "image": image, "tag": tag, "digest": digest}
    return {"repository": "example/alpha", "branch": f"renovate/app-{tag}", "result": "pending", "upgrades": [upgrade]}


CONFLICTS = "It conflicts with its base branch, so GitHub would refuse the merge."
# What holds it back where the playbook that applies it does not release it on its machine.
NOT_RELEASED = "The playbook that applies it does not release it on the machine it runs on."


def held_by(why: str, press: str = APPROVE) -> Raised:
    """The update, its ``press`` drawn unusable, saying ``why`` it is held back."""

    return Raised(APP, presses=(press,), steps=(), reason=why)


def waiting_run(*, own: bool, revision: str = "") -> None:
    """The update's own merge, filed as its step, or a run of the playbook
    that applies app updates waiting on example-box, in its way or, given
    ``revision``, at that commit."""

    from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND

    from ....app_update_flow import UPDATE
    from ....app_updates import app_updates
    from ....automation_runs import resource_key
    from ....resource_operations import asked_fields, enqueue

    # The worker that takes it has reported, so the run waits on nothing but its turn.
    note_automation(login_profile(applies()))
    playbook, _new = ManagedResource.objects.get_or_create(key=resource_key(APPLIER), defaults={"kind": OPERATION_KIND})
    if own:
        (found,) = app_updates()
        # The merge its approval asks, at the head reviewed.
        spec = {"repository": found.repository, "number": found.number, "head_sha": found.head}
        pull_request = declare("example-pull-request", "github.pull_request", spec)
        merge = asked_fields(PERSON, reason="", head_sha=found.head)
        enqueue("merge", lambda: (pull_request, merge), flow=UPDATE.flow(found.pull_request))
        return
    at = {"parameters": {"revision": revision}} if revision else {}
    asked = asked_fields(PERSON, reason="", operation=APPLIER, hosts=[BOX], **at)
    enqueue("run", lambda: (playbook, asked))


def worker_silent(applied: ExitStack) -> ExitStack:
    """``applied``, its playbook adopted and its worker reaching example-box,
    which last reported an hour ago, past its silence."""

    from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND

    from ....automation_runs import pinned, resource_key
    from ....derivation_testing import frozen

    with applied:
        declare(resource_key(APPLIER), OPERATION_KIND, pinned(applies()))
        profile = login_profile(applies())
        with frozen(timezone.now() - timedelta(hours=1)):
            note_automation(profile)
        applied.enter_context(answering({"playbook_reach.runner_reaches": frozenset({(BOX, profile)})}))
        return applied.pop_all()


def pulled_on_box(*apps: str) -> None:
    """The applier's last pull on example-box, which states it releases
    ``apps`` there and left each as it ran."""

    from hq.domains.control_plane.models import OperationRequest
    from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND

    from ....automation_runs import pinned, resource_key

    kept = [{"project": app, "result": "ok", "changed": False, "health": "healthy"} for app in apps]
    receipt = {"revision": "d" * 40, "last_attempt": "d" * 40, "ok": True, "releases": list(apps)}
    OperationRequest.objects.create(
        resource=declare(resource_key(APPLIER), OPERATION_KIND, pinned(applies())),
        action=OperationRequest.Action.RUN,
        state=OperationRequest.State.SUCCEEDED,
        completed_at=timezone.now(),
        requested_actor=PERSON.actor,
        requested_interface=PERSON.interface,
        idempotency_key="example-last-pull",
        input={"operation": APPLIER, "hosts": [BOX], "parameters": {"revision": "d" * 40}},
        result={"stated": {"readings": {BOX: {"apps.pull": kept, "apps.receipt": [receipt]}}}},
    )


def facts(pulled, *brings) -> tuple[tuple[str, str], ...]:
    return (("Container", "app"), ("Machine", BOX), *pulled, *brings)


# The pull request; what it fixes of what runs is said only where it fixes something.
PULLED = (("Pull request", "example/alpha#7"),)
# One that moves a pin says the move among its facts too, which only a row's line, naming it, leaves out (`decisions._facts`).
REPINNED = (*PULLED, ("Pin", "v1.2.0 to v1.2.1"))


def local(*pulls) -> Example:
    """thumb, built on example-box from example/alpha's Compose files, with ``pulls`` open."""

    def given():
        built(updater=UPDATER, pull_requests=list(pulls))
        return applied_on(BOX)

    return Example(given=given, raises=(*((LOCAL,) if pulls else ()),))


# thumb's update: what moves is built on the host, so nothing scanned what it brings.
LOCAL = Raised(
    "Update thumb",
    presses=(APPROVE,),
    evidence=(
        ("Container", "thumb"),
        ("Machine", BOX),
        *PULLED,
        ("New vulnerabilities", "Not checked. It rebuilds on the host."),
    ),
)


def ahead(*held: str, raises=None) -> Example:
    """app, its image deployed by example/app, whose default branch (at
    ``abc``) is past what production runs, and no newer release published;
    GitHub holds a run of each commit of ``held`` for a reviewer."""

    def given():
        estate(app_tags=("v1.2.0",))
        waiting = [{"id": index, "environments": ["production"], "sha": sha} for index, sha in enumerate(held)]
        github(
            repository="example/app",
            deployments=[{"environment": "production", "sha": "def", "state": "success"}],
            waiting=waiting,
        )

    return Example(given=given, raises=(AHEAD, KUMA) if raises is None else raises)


# Its release deploys it, which no press of HQ's does.
AHEAD = Raised(
    "Update app",
    steps=(Do("Deploy main from example/app.", label="Deploy it through its release"),),
)


# The one check on the update's head, failed, as GitHub's check run says it.
GATES = {
    "name": "Gates",
    "status": "completed",
    "conclusion": "failure",
    "url": "https://github.com/example/alpha/actions/runs/5/job/6",
}


# What an image scan states as it refuses a new pin, digest and all.
SCAN_REFUSED = (
    "ghcr.io/example/app:2.0@sha256:" + "0" * 64 + " adds fixable HIGH or CRITICAL findings its old pin lacked: "
    "CVE-2026-0001 in libexample, CVE-2026-0002 in libexample."
)


def failing(*runs: dict, **failure) -> dict:
    """The update's pull request, its Gates check failing as ``failure`` says
    and its check runs ``runs``."""

    failures = {"Gates": {"step": "Validate", **failure}} if failure else {}
    checks = list(runs) or check_runs(Gates="failure")
    return {**pull(moves=[moved()]), "failures": failures, "check_runs": checks}


def unpassed(*evidence: tuple[str, str]) -> Raised:
    """The update, its approval held while its checks fail, naming the failing
    check once, with what it said among its ``evidence`` where it said anything."""

    return Raised(
        APP,
        gist="Checks failed at Gates.",
        evidence=(*facts(REPINNED), *evidence) if evidence else None,
        presses=(APPROVE,),
        steps=(),
        reason="Its checks are not passing. Approve it once they pass.",
        primary=("Open workflow", "/jobs/workflows/app_update:example/alpha%237/"),
    )


# The app's files at the commit example-box last released it at (``pulled_on_box``), and with a setting moved.
RELEASED = {"compose/app/compose.yaml": "a", "compose/app/README.md": "a"}
SETTING = {**RELEASED, "compose/app/compose.yaml": "b"}


def settled(files: dict[str, str] | None) -> dict:
    """The app released at one commit and changed by the next, which holds
    ``files``; None where no scan of that one is stored."""

    history = [{"sha": "abc", "subject": "Change app", "parents": ["d" * 40], "apps": ["app"]}]
    return {
        "pulled": ("app",),
        "history": [*history, {"sha": "d" * 40, "subject": "Add app", "parents": [], "apps": ["app"]}],
        "commits": {"d" * 40: RELEASED, **({"abc": files} if files is not None else {})},
    }


# An app a repository holds, in each state its update can stand in.
STATES = (
    # An open pull request is approved in one press, which merges and applies it.
    update(
        pull(moves=[moved()]),
        raises=(Raised(APP, presses=(APPROVE,), evidence=facts(REPINNED)),),
    ),
    # Its new pin not checked yet, or never checkable: its publisher attached no package list.
    update(
        pull(moves=[moved()]),
        scanned=(),
        raises=(
            Raised(
                APP,
                presses=(APPROVE,),
                evidence=facts(
                    REPINNED, ("New vulnerabilities", "Not checked yet. Its new image's packages are not read yet.")
                ),
            ),
        ),
    ),
    update(
        pull(moves=[moved()]),
        scanned=(),
        digests=(UNLISTED,),
        raises=(
            Raised(
                APP,
                presses=(APPROVE,),
                evidence=facts(
                    REPINNED, ("New vulnerabilities", "Can't check. example/app publishes no package list.")
                ),
            ),
        ),
    ),
    # Its build inputs alone change: it rebuilds on the host, from files no scan reads.
    update(
        pull(),
        raises=(
            Raised(
                APP,
                presses=(APPROVE,),
                evidence=facts(PULLED, ("New vulnerabilities", "Not checked. It rebuilds on the host.")),
            ),
        ),
    ),
    # A hardening fix HQ proposed edits its Compose file alone: it brings nothing new.
    update(
        pull() | {"branch": "hq/harden/app-app-not-root"},
        raises=(
            Raised(
                APP,
                presses=(APPROVE,),
                evidence=facts(PULLED),
            ),
        ),
    ),
    # Its press held back where no playbook applies it, or where the one that does never runs where
    # it runs: what holds it back is said beside it.
    update(pull(moves=[moved()]), on=None, raises=(held_by(NO_PLAYBOOK),)),
    # Its image scan refused a new image that brings fixable vulnerabilities: nothing is anyone's
    # here until its publisher builds a fixed one, so nothing is raised.
    update(failing(GATES, annotations=[{"level": "failure", "message": SCAN_REFUSED}]), raises=()),
    # Its checks failing: it names the failing check once, with what that said among its facts, and
    # leads to its workflow, whose Checks step opens what failed.
    update(
        failing(GATES, annotations=[{"level": "failure", "message": "compose/app/compose.yaml: no such image"}]),
        raises=(
            unpassed(
                ("Checks", "Failed at Gates."),
                ("Checks", "compose/app/compose.yaml: no such image"),
            ),
        ),
    ),
    update(failing(), raises=(unpassed(),)),
    # GitHub would refuse its merge: it conflicts with its base, a rule blocks it, or it is a draft.
    # One merely behind its base, or whose optional checks fail, GitHub merges.
    *(
        update(pull(moves=[moved()]) | stands, raises=(held_by(why),))
        for stands, why in (
            ({"mergeable_state": "dirty"}, CONFLICTS),
            # GitHub runs no check of one it cannot merge.
            ({"mergeable_state": "dirty", "check_runs": []}, CONFLICTS),
            ({"mergeable_state": "blocked"}, "A rule of its repository blocks its merge on GitHub."),
            (
                {"mergeable_state": "blocked", "review_state": "review_required"},
                "GitHub merges it only with an approving review.",
            ),
            ({"mergeable_state": "blocked", "draft": True}, "It is a draft, which GitHub does not merge."),
        )
    ),
    *(
        update(
            pull(moves=[moved()]) | {"mergeable_state": state},
            raises=(Raised(APP, gist="v1.2.0 to v1.2.1", presses=(APPROVE,)),),
        )
        for state in ("behind", "unstable", "has_hooks", "unknown")
    ),
    update(
        pull(moves=[moved()]),
        on=(EDGE,),
        raises=(held_by("The playbook that applies it does not run on every machine the app runs on."),),
    ),
    on_both(
        update(
            pull(moves=[moved()]),
            on=(BOX, EDGE),
            raises=(
                Raised(
                    APP,
                    presses=(APPROVE,),
                    evidence=(
                        ("Container", "example-box\xa0· app"),
                        ("Container", "example-edge\xa0· app"),
                        ("Machine", "example-box"),
                        ("Machine", "example-edge"),
                        *REPINNED,
                    ),
                ),
            ),
        )
    ),
    # Its machine states the apps the playbook releases there, and not this one, which
    # another playbook releases: neither its approval nor its apply is offered.
    update(pull(moves=[moved()]), pulled=("kuma",), raises=(held_by(NOT_RELEASED),)),
    update(
        compose_images=[{"path": "compose/app/compose.yaml", "service": "app", "image": PINNED}],
        pulled=("kuma",),
        raises=(held_by(NOT_RELEASED, APPLY),),
    ),
    # Its own work under way, which a person set going: its workflow instance's row speaks of it, so nothing is raised here.
    update(pull(moves=[moved()]), queued=True, raises=()),
    # The worker that would run its apply has gone silent: its press is held back for as long as it stays so.
    update(
        pull(moves=[moved()]),
        silent=True,
        raises=(held_by("Cannot run: 1\xa0hour since a playbook worker last reported."),),
    ),
    # Another run holds its playbook: its press is held back, beside that run and when it was asked.
    update(pull(moves=[moved()]), queued=False, raises=(Raised(APP, gist="v1.2.0 to v1.2.1", presses=(APPROVE,)),)),
    # Merged on the default branch and not applied: one press applies it at that head.
    update(
        compose_images=[{"path": "compose/app/compose.yaml", "service": "app", "image": PINNED}],
        raises=(
            Raised(
                APP,
                gist="v1.2.0 to v1.2.1\xa0· Merged in example/alpha, not applied.",
                presses=(APPLY,),
                look_into=LookInto(revision="abc"),
            ),
        ),
    ),
    # Its default branch changed a file its release reads since the box last released it, the
    # image as it runs: one press applies it, said by its commits since no version moves.
    update(
        **settled(SETTING),
        raises=(
            Raised(
                APP,
                gist="Settings changed\xa0· applies 1 commit\xa0· Merged in example/alpha, not applied.",
                presses=(APPLY,),
                look_into=LookInto(revision="abc"),
            ),
        ),
    ),
    # One that changed only its words, or that HQ has not scanned yet, brings nothing; and one a
    # release under way applies already is that run's.
    update(**settled({**RELEASED, "compose/app/README.md": "b"}), raises=()),
    update(**settled(None), raises=()),
    update(**settled(SETTING), releasing="abc", raises=()),
    # Renovate holds its branch for the image: one press has it open the pull request.
    update(
        compose=["compose/app/compose.yaml"],
        branches=[held_branch("ghcr.io/example/app")],
        raises=(Raised(APP, presses=(OPEN_PR,)),),
    ),
    # Where it holds a branch for the major release too, the card offers the smaller step.
    update(
        compose=["compose/app/compose.yaml"],
        branches=[held_branch("ghcr.io/example/app", "v2.0.0"), held_branch("ghcr.io/example/app")],
        raises=(Raised(APP, presses=(OPEN_PR,)),),
    ),
    # A release Renovate offers nothing for, or holds a branch of another image for, is no update,
    # and a file under another of Compose's own names is still the one the app runs from.
    update(compose=["compose/app/docker-compose.yml"], raises=()),
    update(compose=["compose/app/compose.yaml"], branches=[held_branch("ghcr.io/example/cache")], raises=()),
    # Its pull request closed since the read, as its event says: nothing offers it.
    update(
        pull(moves=[moved()]), told=(("pull_request.closed", "f" * 40, {"number": 7, "state": "closed"}),), raises=()
    ),
    # A move to the release it runs is applied, though GitHub's read or Renovate's last run still names it.
    update(pull(moves=[moved(before=f"ghcr.io/example/app:v1.1.0@{OTHER}", after=RUNNING)]), raises=()),
    update(
        compose=["compose/app/compose.yaml"],
        branches=[{**held_branch("ghcr.io/example/app", "v1.2.0", ""), "result": "pr-created", "pull_request": 7}],
        raises=(),
    ),
    # Where HQ can't match the repository's files to what runs, it says so.
    update(
        compose=["compose/app/compose.box.yaml"],
        raises=(
            Raised(
                APP,
                steps=(
                    Do(
                        f"It holds compose/app/compose.box.yaml, and {BOX} runs it from /srv/apps/app/compose.yaml.",
                        label="Match its Compose files",
                    ),
                ),
            ),
        ),
    ),
)


EXAMPLES = (
    Examples(
        "container-image-advisory",
        fires=(
            # Only where the release that fixes it brings its own; many advisories are one finding.
            held(
                OWN,
                ("Upgrade plan", PLANNED),
                advisories=[HIGH, BROUGHT],
                declared={"app": {}},
            ),
            box(
                advisories=[HIGH, {**HIGH, "id": "GHSA-high-2"}, BROUGHT],
                reach=OPEN,
                raises=(f"app: ghcr.io/example/app:v1.2.0 has 2 known vulnerabilities, and {OWN}",),
            ),
        ),
        # What no release fixes is said, never raised, wherever it is reached;
        # one a move fixes, as its update.
        quiet=(
            box(),
            box(advisories=[HIGH], app_tags=("v1.2.0",), reach=OPEN),
            box(advisories=[UNFIXED], reach=OPEN),
            box(advisories=[HIGH], reach=OPEN),
        ),
    ),
    Examples(
        "container-image-update",
        fires=(
            # No repository holds them: a person moves each by hand, and a major move says so where the card leads.
            box(
                raises=(
                    Raised(
                        APP,
                        gist="v1.2.0 to v1.3.0\xa0· No connected repository has its Compose files.",
                        steps=(SET_APP,),
                    ),
                    Raised(KUMA, primary=("Upgrade to 2 (major)", LISTED)),
                )
            ),
            # The vulnerability a move fixes is a fact of the move, which is as urgent as what reaches it,
            # where HQ does not know what reaches it as if anyone may, and never less than a move.
            # A watched one leads with the move on its page, and says how to make it; its title opens
            # its page, and an unwatched one's its machine's.
            box(
                advisories=[HIGH],
                declared={"app": {}},
                raises=(
                    Raised(
                        APP,
                        severity=Tone.SERIOUS,
                        opens="/infrastructure/example-box-app/",
                        primary=("Upgrade to v1.3.0 (fixes 1)", PLANNED),
                        steps=(SET_APP,),
                        evidence=(
                            ("Container", "app"),
                            ("Machine", BOX),
                            ("Fixes", "1 known vulnerability"),
                            ("Worst severity", "High"),
                            ("Exposure", "Reach not checked."),
                        ),
                    ),
                    Raised(KUMA, opens="/infrastructure/machines/example-box/"),
                ),
            ),
            # Where its project was read, the file that sets its image is named, and the command that starts it again.
            Example(
                given=lambda: (
                    estate(),
                    store("portainer.runtime", {"host": BOX, "container": "kuma", "service": "kuma-web"}),
                    store("portainer.compose_project", {"host": BOX, "name": "kuma", "config_files": COMPOSED}),
                ),
                raises=(APP, Raised(KUMA, steps=(SET_KUMA, *START_KUMA))),
            ),
            box(advisories=[HIGH], reach=OPEN, raises=(Raised(APP, severity=Tone.SERIOUS), KUMA)),
            box(advisories=[HIGH], reach=PRIVATE, raises=(APP, KUMA)),
            box(advisories=[HIGH], reach=UNROUTED, raises=(APP, KUMA)),
            # A newer release that brings a vulnerability is no update to make.
            box(advisories=[BROUGHT], raises=(KUMA,)),
            *STATES,
            # An image its host builds is moved by the pull request that changes what it is built from.
            local(pull(app="thumb")),
            ahead(),
            # A run of an older commit held for a reviewer leaves the newer one to say.
            ahead("0ld"),
            # The run held for the commit it deploys is its approval's to say, with the one decision.
            ahead("abc", raises=(KUMA,)),
        ),
        # With none open, it is current: no registry says otherwise.
        quiet=(NEWEST, local()),
        # The release is out whatever its project, its repository or its
        # vulnerabilities would say; unable to match its Compose files, it says
        # HQ has not read them.
        unread=frozenset({"github.repository", "portainer.compose_project", "registry.upstream"}),
    ),
    Examples(
        "container-image-unpinned",
        fires=(
            started(
                f"{PROXY}:1.13.1",
                f"{PROXY}@{DIGEST}",
                raises=(pinned(f"{PROXY}:1.13.1 runs by tag alone", f"{PROXY}:1.13.1@{DIGEST}"),),
            ),
            # Docker Hub's short name and its full one are the same image.
            started(
                f"docker.io/{PROXY}:1.13.1",
                f"example/other@{OTHER}",
                f"{PROXY}@{DIGEST}",
                raises=(pinned(f"docker.io/{PROXY}:1.13.1 runs by tag alone", f"docker.io/{PROXY}:1.13.1@{DIGEST}"),),
            ),
        ),
        quiet=(
            NEWEST,
            # Pulled under another name, there is nothing to pin to.
            started(f"{PROXY}:1.13.1", f"example/other@{OTHER}"),
            # A registry that does not answer for it is never asked to pin it.
            started(f"{PROXY}:1.13.1", f"{PROXY}@{DIGEST}", registry={"unread": "the registry returned HTTP 401."}),
        ),
    ),
    Examples(
        "container-hardening",
        fires=(
            # One finding per container, of its serious checks alone, each
            # marked intended where the container is watched, else adopted.
            box(
                runtimes=(runtime("web", privileged=True, user=""), runtime("kuma", privileged=True, user="")),
                declared={"web": {}},
                raises=(
                    Raised("kuma: Runs privileged", presses=(ADOPT,)),
                    Raised(on("web", "Runs privileged"), presses=("infrastructure.resource.update",)),
                ),
            ),
            # Its Compose file held by a repository HQ reads, its fix is opened there as a pull request.
            box(
                runtimes=(runtime("web", privileged=True, user=""),),
                declared={"web": {}},
                compose=("compose/web/compose.yaml",),
                raises=(
                    Raised(
                        on("web", "Runs privileged"),
                        presses=("container.hardening.apply", "infrastructure.resource.update"),
                    ),
                ),
            ),
            # Failing several, its row's one press opens the container's page,
            # where each check offers its own.
            box(
                runtimes=(runtime("web", privileged=True, user="", mounts=[SOCKET]),),
                declared={"web": {}},
                raises=(
                    Raised(
                        on("web", "Runs privileged, holds the Docker socket"),
                        presses=("Open container",),
                        reason="",
                    ),
                ),
            ),
            # Its other mounts are kept, and no bind makes the folder it is missing.
            box(
                runtimes=(runtime("web", **{**KEPT, "mounts": MOUNTED}),),
                declared={"web": {}},
                raises=(
                    Raised(
                        on("web", "Can write a system path"),
                        presses=("infrastructure.resource.update",),
                        steps=(READ_ONLY,),
                    ),
                ),
            ),
            # The socket is marked where the container is watched, else adopted.
            box(
                runtimes=(
                    runtime("web", **{**KEPT, "mounts": [SOCKET]}),
                    runtime("kuma", **{**KEPT, "mounts": [SOCKET]}),
                ),
                declared={"web": {}},
                raises=(
                    Raised("kuma: Holds the Docker socket", presses=(ADOPT,)),
                    Raised(
                        on("web", "Holds the Docker socket"),
                        presses=("infrastructure.resource.update",),
                        opens="/infrastructure/example-box-web/",
                    ),
                ),
            ),
        ),
        # One declared to hold the socket.
        quiet=(
            box(),
            box(
                runtimes=(runtime("web", **{**KEPT, "mounts": [SOCKET]}),),
                declared={"web": {"by_design": {"no-docker-socket": "Its job is Docker."}}},
            ),
        ),
    ),
)
