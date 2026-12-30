from datetime import timedelta

from hq.platform.core.testing import connection, declare

from ....findings.steps import ByHand, Do, Why
from ....tone import Tone
from .. import NOW, Example, Examples, Raised, Says, Stored, ago, on, stored
from ..restart_flow import KIND as REBOOT_KIND, OUT_OF_DATE, edge
from .health import EDGE, KIND as HEALTH, health, on_edge
from .render_status import KIND as RENDERED, read

KIND = "host.unit"
SERVICE = "severino-hq-example.service"
TIMER = "severino-hq-example.timer"
FOREIGN = "example-upload.service"
SECRETS = "severino-hq-secrets.service"
OTHER = "severino-hq-example-other.service"
OTHER_OFF = "severino-hq-example-other-off.timer"
# One run of another package's template, named for the commit it applied.
PULL = "example-apps-pull@3a0c140475e4f1a5bbb4c472afd3d06de8b28394.service"
APPLY = "Apply example-apps at commit 3a0c140475e4f1a5bbb4c472afd3d06de8b28394 to example-controller"
# Each one as a title names it, its commit in short; its evidence holds it whole.
PULL_SAID = "example-apps-pull@3a0c140.service"
APPLY_SAID = "Apply example-apps at commit 3a0c140 to example-controller"


def service(unit: str = SERVICE, **said) -> dict:
    """A oneshot that last ran well, as the controller reports it."""

    return {
        "unit": unit,
        "load": "loaded",
        "file_state": "static",
        "active": "inactive",
        "sub": "dead",
        "result": "success",
        "main_code": 1,
        "started_at": ago(minutes=31),
        "ended_at": ago(minutes=30),
        "condition": "yes",
        "condition_at": ago(minutes=31),
        "read_at": NOW,
        **said,
    }


def timer(unit: str = TIMER, activates: str = SERVICE, **said) -> dict:
    """A calendar timer waiting for its next elapse."""

    return {
        "unit": unit,
        "load": "loaded",
        "file_state": "enabled",
        "active": "active",
        "sub": "waiting",
        "result": "success",
        "last_trigger_at": ago(minutes=31),
        "next_elapse_at": ago(hours=-23),
        "activates": activates,
        "read_at": NOW,
        **said,
    }


def socket(unit: str, activates: str = SERVICE, **said) -> dict:
    """A unit that does its work while active, a socket listening by default."""

    return {
        "unit": unit,
        "load": "loaded",
        "file_state": "enabled",
        "active": "active",
        "sub": "listening",
        "activates": activates,
        "read_at": NOW,
        **said,
    }


def failed(unit: str = SERVICE, **said) -> dict:
    return service(unit, **{"active": "failed", "sub": "failed", "result": "exit-code", "main_status": 3, **said})


def looping(unit: str = FOREIGN, **said) -> dict:
    """A service HQ does not ship that systemd keeps restarting, waiting out its RestartSec."""

    return {
        "unit": unit,
        "title": "Example upload",
        "load": "loaded",
        "file_state": "disabled",
        "active": "activating",
        "sub": "auto-restart",
        "result": "exit-code",
        "main_code": 1,
        "main_status": 1,
        "restarts": 4127,
        "active_at": ago(minutes=1),
        "ended_at": ago(seconds=30),
        "foreign": True,
        "read_at": NOW,
        **said,
    }


def units(*records: dict) -> Example:
    return Example(readings={KIND: records})


def raising(*records: dict, raises: tuple[Says, ...], **fields) -> Example:
    return Example(readings={KIND: stored(*records, **fields) if fields else records}, raises=raises)


def on_host(claim: str = "") -> tuple[str, str]:
    return on("example-controller", claim)


FAILED = on_host(f"{SERVICE} failed")
READ_RUN = Do("Read the run's log on the machine, then clear its failure.", label="Read run log")
CLEAR = "infrastructure.resource.reset_failed"
START = "infrastructure.resource.start"
READ_JOB = Do("Read the job's log on the machine, then fix what stops it.", label="Read job log")


def cleared(machine: str) -> tuple[ByHand, ...]:
    """The failure of ``PULL``'s run cleared by hand, as no declaration of it lets HQ."""

    return ByHand.on(machine, "Clear failure", f"systemctl reset-failed {PULL}", Why.NOT_GRANTED)


def declared(unit: str, *records: dict, raises: tuple[Says, ...]) -> Example:
    """``records`` read while HQ declares ``unit``, so it runs its verbs."""

    return Example(readings={KIND: records}, given=lambda: declare("example-unit", KIND, {"unit": unit}), raises=raises)


STALLED = on_host(f"{TIMER} is not starting its job")
LOOPING = on_host("“Example upload” keeps restarting")
UNREAD = on_host()


def lapsed(age: timedelta) -> Stored:
    """The machine's restart reading, last answered ``age`` ago and failed since."""

    return stored({"pending": False, "read_at": NOW}, age=age, reachable=False, error="unreachable")


# Units that run: a job, its timer, a template's instance, the controller
# always starting as its own run reads it, and a unit not run on this boot.
RUNNING = units(
    service(),
    timer(),
    service("severino-hq-example-job@example.work.service"),
    service("severino-hq-example-controller.service", active="activating", sub="start", started_at=NOW),
    timer(
        "severino-hq-example-controller.timer",
        "severino-hq-example-controller.service",
        sub="running",
        next_elapse_at="",
    ),
    service("severino-hq-example-later.service", started_at="", ended_at="", condition=""),
)
# A listening or held socket and a mounted mount.
ACTIVE = units(
    service(),
    socket("severino-hq-example.socket", sub="listening"),
    socket("severino-hq-example-held.socket", sub="running"),
    socket("run-example.mount", activates="", sub="mounted"),
)
# A machine that reports no units.
NONE = units()
# Due an hour after it was read, and read a day ago: on time when systemd was asked.
READ_A_DAY_AGO = units(service(read_at=ago(days=1)), timer(read_at=ago(days=1), next_elapse_at=ago(hours=23)))
QUIET = (RUNNING, ACTIVE, NONE, READ_A_DAY_AGO)


def off(activates: str) -> dict:
    """The timer that starts ``activates``, switched off on the machine."""

    return timer(activates=activates, file_state="disabled", active="inactive", sub="dead")


# A mount a deploy never started, and a job of HQ's that requires it failed.
SHORT_DEPLOY = raising(
    failed(requires=["run-example.mount"]),
    socket("run-example.mount", activates="", active="inactive", sub="dead"),
    raises=(Raised(on("example-controller", "run-example.mount is not set up"), beneath=(FAILED[0],)),),
)

EXAMPLES = (
    Examples(
        "unit-failed",
        fires=(
            # A failed service nothing starts again is serious, and says how it ended.
            raising(failed(ended_at=ago(hours=5)), raises=(FAILED,)),
            # A machine that keeps its own credentials, though another controller's reads a vault, has one that does not
            # open, which a start does not repair.
            Example(
                readings={KIND: (failed(SECRETS),)},
                given=lambda: connection(
                    "adguard", controller_id="example-second", store={"vault": "Example Vault", "item": "exampleitem01"}
                ),
                raises=(
                    Raised(
                        on_host(f"{SECRETS} failed"),
                        steps=(
                            ByHand(
                                "Check the connections HQ's machine keeps",
                                "sudo hq-host connect",
                                Why.SUDO,
                                notes=(
                                    "It names each connection that does not open, and the command that repairs it.",
                                ),
                            ),
                            *ByHand.on("example-controller", "Start", f"systemctl start {SECRETS}", Why.NOT_GRANTED),
                        ),
                    ),
                ),
            ),
            # Two it declares are each their own, titled by the unit with its own start.
            Example(
                readings={KIND: (failed(), failed(OTHER))},
                given=lambda: (
                    declare("example-unit", KIND, {"unit": SERVICE}),
                    declare("example-other", KIND, {"unit": OTHER}),
                ),
                raises=(
                    Raised(on_host(f"{OTHER} failed"), presses=("infrastructure.resource.start",), reason=""),
                    Raised(FAILED, presses=("infrastructure.resource.start",), reason=""),
                ),
            ),
            # A failed job its timer starts again is attention.
            raising(failed(), timer(), raises=(Raised((FAILED[0], FAILED[1]), severity=Tone.ATTENTION),)),
            # One service among scheduled jobs makes it serious.
            raising(
                failed(),
                timer(),
                failed("severino-hq-example-web.service"),
                raises=(
                    on_host("severino-hq-example-web.service failed"),
                    Raised(FAILED, severity=Tone.ATTENTION),
                ),
            ),
            # Each failed unit on a machine is a finding of its own.
            raising(
                failed(),
                failed(TIMER, result="resources"),
                failed("severino-hq-example-job@example.work.service"),
                raises=(
                    on_host("severino-hq-example-job@example.work.service failed"),
                    FAILED,
                    on_host(f"{TIMER} failed"),
                ),
            ),
            # A unit's title, however long, names it in the claim and never
            # on the control that starts it, which says its command's words.
            raising(
                failed(title=APPLY),
                raises=(
                    Raised(
                        on_host(f"“{APPLY_SAID}” failed"),
                        steps=ByHand.on("example-controller", "Start", f"systemctl start {SERVICE}", Why.NOT_GRANTED),
                    ),
                ),
            ),
            # A title holds whatever its unit file says, a "|" included.
            raising(
                failed(title="Example | nightly"), raises=(on("example-controller", "“Example | nightly” failed"),)
            ),
            # A record the schema refused leaves the units that were read judged.
            raising(failed(), error="1 record did not match the reading's schema", raises=(FAILED,)),
            # A renderer that says why it failed is what its unit's failure follows from.
            Example(
                readings={KIND: (failed(SECRETS), failed()), RENDERED: (read(outcome="failed", failure="host"),)},
                raises=(FAILED, on_host(f"{SECRETS} failed")),
            ),
            # Where a deploy left a unit it requires not set up, it is that unit's item.
            Example(readings=SHORT_DEPLOY.readings, raises=(FAILED,)),
            # What HQ's own program told systemd as it failed is why.
            raising(
                failed(status="the example image is not on this host: `hq-host deploy` pulls it"),
                raises=(
                    Raised(
                        (FAILED[0], FAILED[1]),
                        gist="The example image is not on this host: `hq-host deploy` pulls it.",
                    ),
                ),
            ),
            # A unit the machine's operator wrote says why in its own words too.
            raising(
                failed(FOREIGN, foreign=True, status="the upload to example.com was refused"),
                raises=(Raised(on_host(f"{FOREIGN} failed"), gist="The upload to example.com was refused."),),
            ),
            # One that failed before it could say so is its unit's to report.
            Example(readings={KIND: (failed(SECRETS),), RENDERED: (read(),)}, raises=(on_host(f"{SECRETS} failed"),)),
            # A service another package installs that failed is started again
            # by hand where HQ is not granted it, and serious.
            Example(
                readings={KIND: (looping(active="failed", sub="failed", result="start-limit-hit"),)},
                raises=(
                    Raised(
                        on_host("“Example upload” failed"),
                        steps=ByHand.on("example-controller", "Start", f"systemctl start {FOREIGN}", Why.NOT_GRANTED),
                    ),
                ),
            ),
            # One run of a template another package installs, named for its
            # input, is no service to start: it is read, and waits on nothing urgent.
            raising(
                failed(PULL, foreign=True),
                raises=(
                    Raised(
                        on_host(f"{PULL_SAID} failed"),
                        severity=Tone.ATTENTION,
                        steps=(READ_RUN, *cleared("example-controller")),
                        evidence=(
                            ("Job", PULL),
                            ("Exit status", "exit-code, status 3"),
                            ("Failed", "30\N{NO-BREAK SPACE}minutes ago"),
                        ),
                    ),
                ),
            ),
            # One HQ declares has its failure cleared by a press.
            declared(
                PULL,
                failed(PULL, foreign=True),
                raises=(
                    Raised(
                        on_host(f"{PULL_SAID} failed"), severity=Tone.ATTENTION, presses=(CLEAR,), steps=(READ_RUN,)
                    ),
                ),
            ),
            # A machine no controller reads, by the names the host health
            # playbook found failed: a service it restarts, said found failed
            # as of the run that read it, since the names say nothing of when.
            on_edge(
                health(units_failed=["example-agent-update.service"], read_at=ago(minutes=27)),
                raises=(
                    Raised(
                        on(EDGE, "example-agent-update.service failed"),
                        gist="Last read 27\N{NO-BREAK SPACE}minutes ago.",
                        steps=ByHand.on(
                            EDGE, "Restart", "systemctl restart example-agent-update.service", Why.NOT_GRANTED
                        ),
                    ),
                ),
            ),
            # One run of a template there offers no restart, and is not urgent.
            on_edge(
                health(units_failed=[PULL]),
                raises=(
                    Raised(
                        on(EDGE, f"{PULL_SAID} failed"),
                        severity=Tone.ATTENTION,
                        gist="",
                        steps=(READ_RUN, *cleared(EDGE)),
                    ),
                ),
            ),
            on_edge(
                health(units_failed=["example-agent-update.service", "logrotate.service"]),
                raises=(on(EDGE, "2 units failed"),),
            ),
        ),
        quiet=(
            *QUIET,
            # A unit whose file is gone is only systemd's memory of a run, with nothing to start.
            units(failed(PULL, foreign=True, load="not-found")),
            # Where the controller reads the machine's units, its reading alone is judged.
            Example(
                readings={
                    KIND: stored(service(), controller_id=EDGE),
                    HEALTH: (health(units_failed=["example-agent-update.service"]),),
                },
                given=edge,
            ),
        ),
        # systemd's own word, which the renderer's status says in its place when
        # read, and the health playbook's, which stands until the controller
        # reads the machine's units itself.
        unread=frozenset({KIND}),
    ),
    Examples(
        "unit-not-installed",
        fires=(
            # Each way a shipped unit is not running is said: those installing
            # HQ's release sets up as the machine's one, each other as its own.
            raising(
                service(),
                {
                    "unit": "severino-hq-example-gone.service",
                    "load": "not-found",
                    "active": "inactive",
                    "sub": "dead",
                    "read_at": NOW,
                },
                service("severino-hq-example-masked.service", load="masked", file_state="masked"),
                timer("severino-hq-example-off.timer", file_state="disabled", active="inactive", sub="dead"),
                timer("severino-hq-example-idle.timer", active="inactive", sub="dead"),
                {**timer("severino-hq-example-idle.path"), "sub": "waiting", "active": "inactive"},
                timer(),
                raises=(
                    on("example-controller", "2 HQ units are not set up"),
                    on("example-controller", "severino-hq-example-idle.path is not set up"),
                    on("example-controller", "severino-hq-example-idle.timer is not set up"),
                    on("example-controller", "severino-hq-example-off.timer is not set up"),
                ),
            ),
            # Two it declares switched off are each their own, with their own presses.
            Example(
                readings={
                    KIND: (
                        timer("severino-hq-example-off.timer", file_state="disabled", active="inactive", sub="dead"),
                        timer(OTHER_OFF, file_state="disabled", active="inactive", sub="dead"),
                    )
                },
                given=lambda: (
                    declare("example-off-timer", KIND, {"unit": "severino-hq-example-off.timer"}),
                    declare("example-other-off-timer", KIND, {"unit": OTHER_OFF}),
                ),
                raises=(
                    Raised(
                        on("example-controller", "severino-hq-example-off.timer is not set up"),
                        presses=("infrastructure.resource.enable", "infrastructure.resource.start"),
                        reason="",
                    ),
                    Raised(
                        on("example-controller", f"{OTHER_OFF} is not set up"),
                        presses=("infrastructure.resource.enable", "infrastructure.resource.start"),
                        reason="",
                    ),
                ),
            ),
            # A socket not listening and a mount not mounted are not started.
            raising(
                service(),
                socket("severino-hq-example.socket", active="inactive", sub="dead"),
                socket("run-example.mount", activates="", active="inactive", sub="dead"),
                raises=(
                    on("example-controller", "run-example.mount is not set up"),
                    on("example-controller", "severino-hq-example.socket is not set up"),
                ),
            ),
            # A failed job of HQ's follows from a deploy that stopped short of it.
            SHORT_DEPLOY,
            # One that fails without requiring it is a matter of its own.
            raising(
                failed(),
                socket("run-example.mount", activates="", active="inactive", sub="dead"),
                raises=(on("example-controller", "run-example.mount is not set up"),),
            ),
            # A shipped service switched off is said even while it runs.
            raising(
                looping(SERVICE, foreign=False, active="active", sub="running", active_at=ago(days=3)),
                raises=(on("example-controller", "“Example upload” is not set up"),),
            ),
        ),
        quiet=(
            *QUIET,
            # A service that is not running now is not absent.
            units(service(), service("severino-hq-example-other.service", file_state="")),
            # A failed timer is failed, and not also absent.
            units(failed(TIMER, file_state="enabled")),
            # A disabled service HQ does not ship is not called not set up.
            units(looping(active="active", sub="running", active_at=ago(days=3))),
        ),
    ),
    Examples(
        "timer-stalled",
        fires=(
            declared(
                SERVICE,
                service(),
                timer(sub="elapsed", next_elapse_at=""),
                raises=(Raised(STALLED, presses=(START,), steps=(READ_JOB,)),),
            ),
            # Behind its own next elapse when it was read.
            raising(service(), timer(next_elapse_at=ago(hours=2, minutes=1)), raises=(STALLED,)),
            # Neither a condition that was not met nor a run that never ends is answered by a start.
            declared(
                SERVICE,
                service(condition="no", started_at="", ended_at=""),
                timer(),
                raises=(Raised(STALLED, steps=(READ_JOB,)),),
            ),
            declared(
                SERVICE,
                service(active="activating", sub="start", started_at=ago(hours=3)),
                timer(sub="running", next_elapse_at=""),
                raises=(Raised(STALLED, steps=(READ_JOB,)),),
            ),
        ),
        quiet=(
            *QUIET,
            # Within its grace of its next elapse.
            units(service(), timer(next_elapse_at=ago(hours=1, minutes=59))),
            # A unit not started since boot was not skipped: systemd says no with no time.
            units(
                service(condition="no", condition_at="", started_at="", ended_at="", main_code=0),
                timer(last_trigger_at=""),
            ),
            # HQ's backup is skipped until it is set up, which Get started asks for.
            units(
                service("severino-hq-backup.service", condition="no", started_at="", ended_at=""),
                timer("severino-hq-backup.timer", activates="severino-hq-backup.service"),
            ),
            # A monotonic schedule has no next elapse and is not late.
            units(service(), timer(next_elapse_at=""), timer("example-b.timer", sub="running", next_elapse_at="")),
            # A run an hour into its start.
            units(
                service(active="activating", sub="start", started_at=ago(hours=1)),
                timer(sub="running", next_elapse_at=""),
            ),
            # A timer switched off or not started is not set up, not stalled.
            units(
                timer("severino-hq-example-off.timer", file_state="disabled", active="inactive", sub="dead"),
                timer("severino-hq-example-idle.timer", active="inactive", sub="dead"),
            ),
        ),
    ),
    Examples(
        "unit-restarting",
        fires=(
            raising(service(), looping(), raises=(LOOPING,)),
            # One HQ ships and declares has its restart count cleared, pressed.
            declared(
                SERVICE,
                looping(SERVICE, foreign=False, file_state="enabled"),
                raises=(Raised(LOOPING, presses=(CLEAR,)),),
            ),
            # Up only minutes since its last restart, it is still looping.
            raising(looping(active="active", sub="running", active_at=ago(minutes=2)), raises=(LOOPING,)),
            # Up minutes is measured from the reading, not from now.
            raising(
                looping(active="active", sub="running", active_at=ago(minutes=62), read_at=ago(hours=1)),
                raises=(LOOPING,),
            ),
        ),
        quiet=(
            *QUIET,
            # Restarted, then stayed up.
            units(looping(active="active", sub="running", active_at=ago(days=3))),
            # A shipped service restarted a few times is not a loop.
            units(looping(SERVICE, restarts=3, foreign=False)),
            # A looping service that failed is a failed one.
            units(looping(active="failed", sub="failed", result="start-limit-hit")),
        ),
    ),
    Examples(
        "unit-state-unread",
        fires=(
            # A reading the controller could not take, said never in its words.
            Example(readings={KIND: stored(reachable=False, error="no unit state was mounted")}, raises=(UNREAD,)),
            # A record the schema refused is said beside the units that were read.
            raising(failed(), error="1 record did not match the reading's schema", raises=(UNREAD,)),
            # Another reading of the machine, failed until its last answer was out of date.
            Example(
                readings={REBOOT_KIND: lapsed(OUT_OF_DATE)},
                raises=(
                    Raised(
                        on_host("Pending restart of HQ's machine could not be read"),
                        presses=("infrastructure.controller.refresh",),
                    ),
                ),
            ),
        ),
        # One that failed lately is judged by its last answer.
        quiet=(*QUIET, Example(readings={REBOOT_KIND: lapsed(timedelta(hours=1))})),
    ),
)
