"""Readings a controller takes of the machine it runs on and the servers it can see."""

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import timedelta
from typing import Annotated, Any, Literal, get_args

from pydantic import ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from hq.platform.application.reasons import Checked
from hq.platform.application.tone import Phrase, Tone
lazy from hq.platform.application.labels import capfirst, human_bytes, short_commit
lazy from hq.platform.application.ui import counted

from ..provider_spec import SharedValue
from .contract import ObservationRecord, ObservationSpec, Stamp
from .join_keys import Address, MachineName, PublicKey
from .portainer import (
    CONTAINER_KIND,
    ENVIRONMENT_KIND,
    IMAGE_KIND,
    NETWORK_KIND,
    RUNTIME_KIND,
    STACK_KIND,
    VOLUME_KIND,
)


class HostFirewallRecord(ObservationRecord):
    record: str
    interface: str = ""
    accept_requires_interface: bool = False
    foreign_interface_dropped: bool = False
    read_at: Stamp = None


# A tailnet lock public key as the lock commands take it: "tlpub:" and the
# key's hex.
LOCK_KEY = r"^tlpub:[0-9a-f]{1,128}$"


class TailnetLockSigner(ObservationRecord):
    """One key tailnet lock trusts to sign: the public half a device holds,
    the kind of key it is, its votes and the labels it was added with."""

    key: PublicKey = Field(pattern=LOCK_KEY)
    kind: str = Field(default="", max_length=32)
    votes: int = Field(default=0, ge=0)
    metadata: dict[str, str] = Field(default={}, max_length=16)


class LockedOutDevice(ObservationRecord):
    """A device tailnet lock filters out of the tailnet."""

    # Tailscale's stable id, as the device reading carries it.
    node_id: str
    dns_name: str = ""

    @property
    def label(self) -> str:
        return self.dns_name.partition(".")[0] or self.node_id


class HostTailnetLockRecord(ObservationRecord):
    """Tailnet lock as the controller's own machine sees it: `tailscale lock
    status`, with each key it trusts to sign."""

    record: str
    enabled: bool = False
    node_key_signed: bool = False
    signers: tuple[TailnetLockSigner, ...] = Field(default=(), max_length=64)
    locked_out: tuple[LockedOutDevice, ...] = ()


class HostPerimeterRecord(ObservationRecord):
    record: str
    connection_ref: str
    firewall_unit: str = "unknown"
    public_addresses: tuple[Address, ...] = ()
    ports_checked: tuple[int, ...] = ()
    answered_publicly: tuple[int, ...] = ()
    read_at: Stamp = None


# The only strings a secret renderer's status document carries besides its
# times: one short word each, as the renderer restricts them when it writes
# (``WordPattern`` in controller/secretstatus). A string that is not one is
# stored as ``UNREADABLE_WORD``, never as what it said.
# The machine HQ runs its work on, as the source of what it tells HQ of itself.
PROVIDER = "host"
STATUS_WORD = r"^[A-Za-z0-9_.+-]{1,64}$"
UNREADABLE_WORD = "unreadable"
# A renderer's name is a fixed word, never a path.
RENDERER_NAME = r"^[a-z][a-z0-9-]{0,31}$"
# The units of HQ's host a finding tells an operator to start or read, or a
# release keeps the last run of, as deploy/systemd names them, and each secret
# renderer the launcher names, by the unit that runs it. The host's layout
# takes them from the contract.
CONTROLLER_UNIT = "severino-hq-controller.service"
SECRETS_UNIT = "severino-hq-secrets.service"
GLANCE_UNIT = "severino-hq-glance.service"
DRIFT_UNIT = "severino-hq-script-drift.service"
RENDERER_UNITS = {"hq": SECRETS_UNIT}
# Every word a renderer files a failed run under (``Class`` in
# controller/secrets, whose constants are generated from the contract), and
# what each means.
UNKNOWN_FAILURE = "an error HQ does not recognize"
FAILURE_CLASSES = {
    "config": "the job's configuration was refused",
    "host": "a folder, mount, lock file or destination on the machine is not as it should be",
    "busy": "another refresh was already running",
    "connect_unavailable": "1Password Connect did not answer in time, or the vault kept changing",
    "connect_denied": "1Password Connect refused the token",
    "connect_response": "1Password Connect gave an answer HQ could not use",
    "content": "a connection or setting it read was refused, so it kept the old ones; fix the last one you changed",
    "web_unhealthy": "the web container did not come back after its settings changed",
    "internal": UNKNOWN_FAILURE,
}
# What a record says of the read itself, and why a document could not be read.
RenderState = Literal["read", "unreadable"]
RENDER_READ, RENDER_UNREADABLE = get_args(RenderState)
RenderReason = Literal["", "missing", "unreadable", "oversized", "invalid"]
# The longest a renderer whose vault is unchanged goes without reading it in full.
FULL_READ_EVERY = timedelta(hours=24)

_STATUS_WORD = re.compile(STATUS_WORD)


def _word(value: Any) -> str:
    return value if isinstance(value, str) and _STATUS_WORD.fullmatch(value) else UNREADABLE_WORD


Word = Annotated[str, Checked(_word, mode="before")]


class SecretRenderAttempt(ObservationRecord):
    at: Stamp = None
    outcome: Word = UNREADABLE_WORD
    # None for a run that did not fail.
    failure: Word | None = None


class SecretRenderCounts(ObservationRecord):
    items_read: int = 0
    connections: int = 0
    app_variables: int = 0
    identities: int = 0
    signing_keys: int = 0


class SecretRenderSuccess(ObservationRecord):
    at: Stamp = None
    rendered_at: Stamp = None
    content_version: int | None = None
    attribute_version: int | None = None
    counts: SecretRenderCounts = SecretRenderCounts()


class SecretRenderDependency(ObservationRecord):
    service: Word
    status: Word


class SecretRenderConnect(ObservationRecord):
    read_at: Stamp = None
    version: Word = UNREADABLE_WORD
    dependencies: tuple[SecretRenderDependency, ...] = Field(default=(), max_length=16)


class SecretRenderStatus(ObservationRecord):
    """The renderer's status document, as ``secretstatus.Status`` declares it."""

    last_attempt: SecretRenderAttempt
    last_success: SecretRenderSuccess | None = None
    connect: SecretRenderConnect | None = None


class HostRenderStatusRecord(ObservationRecord):
    """One secret renderer's account of its own runs, or why it has none.

    It holds no secret, no vault or item name and no connection ref: times,
    versions, counts and short words.
    """

    renderer: str = Field(pattern=RENDERER_NAME)
    state: RenderState
    reason: RenderReason = ""
    status: SecretRenderStatus | None = None


# A unit's name, one of systemd's state words, an instant in UTC and the
# title its unit file gives it. A title is the one field of words, written by
# the repository for a unit it ships and by another package for a service read
# because it restarts, so it is admitted only as printable ASCII on one line,
# without a slash or an equals sign, so no path or assignment can stand in it.
# A status is the other: what a unit's program says as it fails, kept for the
# units the repository ships and those the machine's operator wrote.
# The controller reads each pattern from this record's schema in the bridge
# contract and checks it first. A name may carry systemd's \xNN escape, which
# a unit named for a path uses for a dash in it (run-a\x2db.mount).
UNIT_NAME = r"^(?:[A-Za-z0-9:_.@-]|\\x[0-9a-f]{2})+\.(?:service|socket|mount|automount|swap|target|path|timer|slice)$"
UNIT_WORD = r"^[a-z][a-z0-9-]{0,31}$"
UNIT_INSTANT = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
UNIT_NAME_LENGTH = 255
UNIT_TEXT = r"^[ -.0-<>-~]+$"
UNIT_TEXT_LENGTH = 120
# What a unit's program said as it failed (sd_notify STATUS=): one line of
# printable ASCII, which may name the image or directory it found missing
# and never assigns a value. The controller keeps it only for a unit the
# repository ships or one whose file is the operator's own (``operators`` in
# controller/host/unitstate.go).
UNIT_STATUS = r"^[ -<>-~]+$"
UNIT_STATUS_LENGTH = 400
# The most units one unit can require that HQ keeps.
UNIT_REQUIRES = 32


_ESCAPE = re.compile(rb"\\x([0-9a-f]{2})")


class SystemdName(str):
    """A unit's name as systemd has it, which whatever addresses the unit
    (a command, a match) uses, read once from its record. ``said`` is the name
    as a person reads it, as ``systemd-escape --unescape`` gives it: each
    ``\\xNN`` its byte."""

    __slots__ = ()

    @property
    def said(self) -> str:
        return _ESCAPE.sub(lambda escape: bytes([int(escape[1], 16)]), self.encode()).decode(errors="replace")

    @property
    def instance(self) -> str:
        """What the unit is an instance of its template for, the part between
        ``@`` and its type (systemd.unit(5)); "" for a unit of its own file."""

        stem = self.rpartition(".")[0]
        return stem.partition("@")[2]


def _or_blank(pattern: str) -> str:
    """``pattern``, or nothing: a property systemd leaves unset."""

    return rf"^(?:|{pattern[1:-1]})$"


UnitName = Annotated[str, Field(pattern=UNIT_NAME, max_length=UNIT_NAME_LENGTH)]
UnitWord = Annotated[str, Field(pattern=UNIT_WORD)]
UnitInstant = Annotated[str, Field(pattern=UNIT_INSTANT)]
OptionalUnitName = Annotated[str, Field(pattern=_or_blank(UNIT_NAME), max_length=UNIT_NAME_LENGTH)]
OptionalUnitWord = Annotated[str, Field(pattern=_or_blank(UNIT_WORD))]
OptionalUnitInstant = Annotated[str, Field(pattern=_or_blank(UNIT_INSTANT))]
OptionalUnitText = Annotated[str, Field(pattern=_or_blank(UNIT_TEXT), max_length=UNIT_TEXT_LENGTH)]
OptionalUnitStatus = Annotated[str, Field(pattern=_or_blank(UNIT_STATUS), max_length=UNIT_STATUS_LENGTH)]


class HostUnitRecord(ObservationRecord):
    """One systemd unit on the controller's machine, as `systemctl show` states
    it: the host.unit reading's record. The launcher asks systemd for exactly
    these properties of the units the repository ships and of each other
    service systemd has restarted, and the controller reports no other. Each string is a unit name, one of systemd's state words,
    an instant in UTC, the unit file's own title for a person to read, or
    what the program of a unit HQ ships or the operator wrote said of it; none is a
    command line or an environment, and only that last may name a path.
    """

    # The controller sends these members and no other; HQ drops one it does
    # not name, so nothing a unit runs, is given or reads has a field to keep.
    model_config = ConfigDict(extra="ignore", frozen=True, json_schema_extra={"additionalProperties": False})

    unit: UnitName = Field(description="Id: the unit's name.")
    title: OptionalUnitText = Field(
        default="",
        description="Description: what the unit is, in the words of the unit file the repository ships. Its name when the file has none.",
    )
    load: UnitWord = Field(
        description="LoadState: loaded, or why systemd holds no configuration for it (not-found, masked, error, bad-setting)."
    )
    file_state: OptionalUnitWord = Field(
        default="",
        description="UnitFileState: whether the unit file is enabled, static or disabled. Absent for a unit with no file.",
    )
    active: UnitWord = Field(
        description="ActiveState: active, inactive, activating, deactivating, failed and the like."
    )
    sub: UnitWord = Field(
        description="SubState: the unit type's own word for the same state, such as waiting or elapsed for a timer."
    )
    result: OptionalUnitWord = Field(
        default="", description="Result: success, or why the last run failed (exit-code, signal, timeout and the like)."
    )
    main_code: int = Field(
        default=0,
        ge=0,
        description="ExecMainCode: how the last run's main process ended, as the kernel's code (1 exited, 2 killed, 3 dumped).",
    )
    main_status: int = Field(
        default=0,
        ge=0,
        description="ExecMainStatus: the exit status or signal of the last run's main process.",
    )
    started_at: OptionalUnitInstant = Field(
        default="", description="InactiveExitTimestamp: when the last start began, on this boot."
    )
    ended_at: OptionalUnitInstant = Field(
        default="", description="InactiveEnterTimestamp: when the unit last became inactive or failed, on this boot."
    )
    condition: OptionalUnitWord = Field(
        default="",
        description="ConditionResult: yes or no, whether the unit's conditions held when last checked. A start whose conditions do not hold is skipped without failing.",
    )
    condition_at: OptionalUnitInstant = Field(
        default="", description="ConditionTimestamp: when the conditions were last checked."
    )
    last_trigger_at: OptionalUnitInstant = Field(
        default="", description="LastTriggerUSec: when a timer last started its unit."
    )
    next_elapse_at: OptionalUnitInstant = Field(
        default="",
        description="When a timer next elapses: the earlier of NextElapseUSecRealtime, a calendar schedule's, and "
        "NextElapseUSecMonotonic, a schedule counted from a boot or a run, as the wall clock reads it.",
    )
    activates: OptionalUnitName = Field(default="", description="Unit: the unit a timer or path starts.")
    restarts: int = Field(
        default=0,
        ge=0,
        description="NRestarts: how often systemd restarted the service on its own since it was last started deliberately or reset.",
    )
    active_at: OptionalUnitInstant = Field(
        default="", description="ActiveEnterTimestamp: when the unit last became active, on this boot."
    )
    requires: tuple[UnitName, ...] = Field(
        default=(),
        max_length=UNIT_REQUIRES,
        description=(
            "Requires, and the mount unit of each path in RequiresMountsFor: the units this one cannot start without."
        ),
    )
    status: OptionalUnitStatus = Field(
        default="",
        description=(
            "StatusText: what a unit the repository ships, or one the machine's operator wrote, last told systemd "
            "of itself, such as why its run failed. Left out for any other. "
            "systemd keeps it until the unit next starts."
        ),
    )
    foreign: bool = Field(
        default=False,
        description="A service the repository does not ship, read because systemd has restarted it on its own.",
    )
    read_at: UnitInstant = Field(description="When the launcher asked systemd.")


# A mount point as the kernel's mount table spells it, its escapes undone:
# printable ASCII from a slash, without the bar HQ's fact rows keep between
# fields. The controller reads the pattern from this record's schema in the
# bridge contract and passes over a mount it does not admit.
FILESYSTEM_MOUNT = r"^/[ -{}~]*$"
FILESYSTEM_MOUNT_LENGTH = 255


class HostFilesystemRecord(ObservationRecord):
    """One real filesystem on the controller's machine, as statfs(2) states
    it: the host.filesystem reading's record. Root reads each ext4, xfs, btrfs
    or zfs mount the machine shows, one per device, and sends where it is
    mounted and its space; no device, option or file name.
    """

    model_config = ConfigDict(extra="ignore", frozen=True, json_schema_extra={"additionalProperties": False})

    mount: str = Field(
        pattern=FILESYSTEM_MOUNT,
        max_length=FILESYSTEM_MOUNT_LENGTH,
        description="Where the filesystem is mounted, the name you find it by.",
    )
    free_bytes: int = Field(ge=0, description="f_bavail: the bytes a process that is not root can still write.")
    total_bytes: int = Field(ge=0, description="f_blocks: the filesystem's size in bytes.")
    read_at: UnitInstant = Field(description="When root asked the kernel.")


# A package as dpkg names one (Debian Policy 5.6.1): lowercase letters,
# digits, plus, minus and dots, two or more, from a letter or digit. The
# controller reads the pattern and the count from this record's schema in the
# bridge contract and passes over a name it does not admit.
REBOOT_PACKAGE = r"^[a-z0-9][a-z0-9+.-]{1,99}$"
REBOOT_PACKAGES = 64


class HostRebootRecord(ObservationRecord):
    """Whether the controller's machine waits on a restart: the
    host.reboot reading's one record. Root reads the flag the packaging
    system leaves in /run/reboot-required and the packages it lists beside it,
    and asks logind for the shutdown scheduled, if one is; no other file or
    property.
    """

    model_config = ConfigDict(extra="ignore", frozen=True, json_schema_extra={"additionalProperties": False})

    pending: bool = Field(description="Whether /run/reboot-required is there: an update waits on a restart.")
    since: OptionalUnitInstant = Field(
        default="", description="When the flag was first written, when one is there; empty when none is."
    )
    packages: tuple[Annotated[str, Field(pattern=REBOOT_PACKAGE)], ...] = Field(
        default=(),
        max_length=REBOOT_PACKAGES,
        description="The packages /run/reboot-required.pkgs names as waiting on it, each once.",
    )
    scheduled_action: OptionalUnitWord = Field(
        default="",
        description="What logind's ScheduledShutdown will do (reboot, poweroff, halt); empty when nothing is scheduled.",
    )
    scheduled_at: OptionalUnitInstant = Field(
        default="", description="When logind will do it; empty when nothing is scheduled."
    )
    read_at: UnitInstant = Field(description="When root read the flag and asked logind.")


class HostEdgeRebootRecord(HostRebootRecord):
    """Whether another server waits on a restart: the host.edge_reboot reading's
    record for each server but the controller's own, read the same way by its receiver's reboot
    operation and handed over its SSH transport.
    """

    connection_ref: str = Field(description="The server's SSH transport, which names the machine it reads.")


# A file under /etc/apt/sources.list.d by its name alone, as run-parts names one.
SOURCE_FILE = r"^[A-Za-z0-9_.+-]{1,255}$"
# The most failed units, disabled sources and units with journal errors a record keeps.
HEALTH_ITEMS = 64


class HostHealthRecord(ObservationRecord):
    """What the host health playbook read of one machine, as its last task
    states it: the host.health reading's record. Every field a run states is
    required, so a record a read left short is refused whole and never read
    as a zero. It holds counts, unit and file names, and no text a program
    logged."""

    model_config = ConfigDict(extra="ignore", frozen=True, json_schema_extra={"additionalProperties": False})

    machine: MachineName = Field(max_length=253, description="The machine, by its name in the run's inventory.")
    journal_errors: int = Field(ge=0, description="Error-level journal entries in the last hour.")
    journal_errors_by_unit: dict[Annotated[str, Field(max_length=UNIT_NAME_LENGTH)], Annotated[int, Field(ge=0)]] = (
        Field(max_length=HEALTH_ITEMS, description="Those entries, by the unit or container that wrote them.")
    )
    units_failed: tuple[UnitName, ...] = Field(
        max_length=HEALTH_ITEMS, description="Each unit systemd holds as failed."
    )
    upgrades_waiting: int = Field(ge=0, description="The upgrades apt would install.")
    security_upgrades: int = Field(ge=0, description="Those from a security pocket.")
    sources_disabled: tuple[Annotated[str, Field(pattern=SOURCE_FILE)], ...] = Field(
        max_length=HEALTH_ITEMS, description="Each package source a release upgrade disabled, by its file's name."
    )
    clock_synchronized: bool = Field(description="Whether timedated says the clock is synchronized.")
    ntp_enabled: bool = Field(description="Whether NTP is on.")
    uptime_seconds: int = Field(ge=0, description="Seconds since the machine started.")
    read_at: Stamp = None
    # When security upgrades were first stated waiting, in a run of readings
    # that each stated some: HQ's, set as it keeps the record
    # (``security_waiting_since``), so no run states it.
    security_since: SkipJsonSchema[str | None] = None


class HostBootRecord(ObservationRecord):
    """Whether a machine came back from its last start, as a playbook that
    checks a restart states it: the host.boot reading's record. Every field
    a run states is required, so a record a read left short is refused whole."""

    model_config = ConfigDict(extra="ignore", frozen=True, json_schema_extra={"additionalProperties": False})

    machine: MachineName = Field(max_length=253, description="The machine, by its name in the run's inventory.")
    system_state: UnitWord = Field(description="What systemctl is-system-running answered, such as running.")
    came_back: bool = Field(description="Whether systemd finished starting it with nothing failed.")
    units_failed: tuple[UnitName, ...] = Field(max_length=HEALTH_ITEMS, description="Each unit systemd holds failed.")
    uptime_seconds: int = Field(ge=0, description="Seconds since the machine started.")
    oom_kills: int = Field(ge=0, description="The processes the kernel killed for memory since it started.")
    read_at: Stamp = None


def _wrong(well: str, *wrong: str) -> Phrase:
    """``well`` in a good tone, or each thing ``wrong`` there is to act on."""

    said = ", ".join(filter(None, wrong))
    return Phrase(capfirst(said), Tone.ATTENTION) if said else Phrase(well, Tone.GOOD)


def _failed(units: Sequence[str]) -> str:
    if len(units) == 1:
        return f"unit {SystemdName(units[0]).said} failed"
    return f"{counted(len(units), 'unit')} failed" if units else ""


def _health(record: HostHealthRecord) -> Phrase:
    disabled = len(record.sources_disabled)
    return _wrong(
        "Healthy",
        _failed(record.units_failed),
        f"{counted(disabled, 'package source', 'package sources')} disabled" if disabled else "",
        "" if record.clock_synchronized else "clock not synchronized",
    )


def _boot(record: HostBootRecord) -> Phrase:
    said = "" if record.came_back else f"systemd says {record.system_state}"
    return _wrong("Came back healthy", said, _failed(record.units_failed))


def skipped_before_boot(before: Iterable[Mapping[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``records``, each unit systemd has checked no condition of since its
    machine started as it was last skipped before that: a restart sets nothing up."""

    skipped = {
        each["unit"]: each["condition_at"]
        for each in before
        if each.get("condition") == "no" and each.get("condition_at")
    }
    return [
        {**each, "condition": "no", "condition_at": skipped[each["unit"]]}
        if each["unit"] in skipped and not each.get("condition_at")
        else each
        for each in records
    ]


def security_waiting_since(last: Iterable[Mapping[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each health record with when its security upgrades were first stated
    waiting, from the same machine's record kept last."""

    earlier = {record.get("machine"): record for record in last}
    for record in records:
        before = earlier.get(record.get("machine")) or {}
        waited = before.get("security_since") if before.get("security_upgrades") else None
        record["security_since"] = (waited or record.get("read_at")) if record.get("security_upgrades") else None
    return records


# A page as the rehearsal's walk names one: its path in printable ASCII. A
# release is its whole commit. A walk that read nothing says why in a short
# line of printable ASCII. The controller reads each from this record's schema
# in the bridge contract and refuses a document that breaks one.
REHEARSAL_PAGE = r"^/[!-~]*$"
REHEARSAL_PAGE_LENGTH = 255
REHEARSAL_PAGES = 400
REHEARSAL_REVISION = r"^[0-9a-f]{40}$"
REHEARSAL_UNREAD = r"^[ -~]*$"
REHEARSAL_UNREAD_LENGTH = 200
# An extension the rehearsed image composed, by its id and version, each a
# short word of printable ASCII.
REHEARSAL_NAME = r"^[!-~]+$"
REHEARSAL_NAME_LENGTH = 100
REHEARSAL_EXTENSIONS = 100
# The image a rehearsal ran, digest-pinned, as its deployment's payload names it.
REHEARSAL_IMAGE = r"^[!-~]+@sha256:[0-9a-f]{64}$"
REHEARSAL_IMAGE_LENGTH = 255
# Each check a stored rehearsal names, in the order they run, and what one
# found: a short word of printable ASCII, as the Deploy job's log line gives it.
RehearsalCheckName = Literal[
    "env",
    "copy",
    "migrate",
    "ready",
    "socket",
    "integrity",
    "stored",
    "jobs",
    "memory",
    "pages",
    "live",
    "sandbox",
]
REHEARSAL_OUTCOME_LENGTH = 200
# How a rehearsal stands: under way, or ended with every check it ran held or not.
RehearsalResult = Literal["running", "pass", "fail"]
REHEARSAL_RUNNING, REHEARSAL_PASSED, REHEARSAL_FAILED = get_args(RehearsalResult)


class RehearsedPage(ObservationRecord):
    """What one page cost to draw in a release's rehearsal, as
    ``manage.py page_costs`` measured it (``hq.platform.core.page_costs``)."""

    model_config = ConfigDict(extra="ignore", frozen=True, json_schema_extra={"additionalProperties": False})

    page: str = Field(pattern=REHEARSAL_PAGE, max_length=REHEARSAL_PAGE_LENGTH, description="The page's path.")
    status: int = Field(ge=100, le=599, description="The HTTP status it answered.")
    queries: int = Field(ge=0, description="Every SQL statement it sent.")
    repeated_queries: int = Field(ge=0, description="Each repeat of a statement it had already sent.")
    rows: int = Field(ge=0, description="The records its tables drew.")
    html_bytes: int = Field(ge=0, description="The bytes of HTML it answered.")
    row_html_bytes: int = Field(ge=0, description="The bytes of HTML its records' rows took.")
    unsettled: str = Field(
        default="",
        description="The derivation that kept running, so its queries are compared with nothing; empty where it settled.",
    )
    moved: str = Field(
        default="",
        description="What moved that derivation, the tables something else wrote; empty where nothing did, so the"
        " release never keeps its answer.",
    )


class ComposedExtension(ObservationRecord):
    """An extension a release's image composed, as its manifest names it."""

    model_config = ConfigDict(extra="ignore", frozen=True, json_schema_extra={"additionalProperties": False})

    id: str = Field(pattern=REHEARSAL_NAME, max_length=REHEARSAL_NAME_LENGTH, description="Its id.")
    version: str = Field(pattern=REHEARSAL_NAME, max_length=REHEARSAL_NAME_LENGTH, description="Its version.")


class RehearsedCheck(ObservationRecord):
    """One check a release's rehearsal ran, and what it found."""

    model_config = ConfigDict(extra="ignore", frozen=True, json_schema_extra={"additionalProperties": False})

    name: RehearsalCheckName = Field(description="The check, as the Deploy job's log line names it.")
    outcome: str = Field(
        pattern=REHEARSAL_NAME, max_length=REHEARSAL_OUTCOME_LENGTH, description="What it found, such as `ok`."
    )
    held: bool = Field(description="Whether what it found lets the release through.")


class HostRehearsalRecord(ObservationRecord):
    """A release's rehearsal on a copy of production's data: how it stands,
    each check it ran and what every page cost. Root keeps the last one's for
    itself (``controller/host/rehearse.go``), beside that of the release
    production runs, which one that is never approved leaves as it was, adds
    what the approved deploy checks to it, and prints each job's verdict line
    from it. The launcher gives the controller a copy."""

    model_config = ConfigDict(extra="ignore", frozen=True, json_schema_extra={"additionalProperties": False})

    revision: str = Field(pattern=REHEARSAL_REVISION, description="The release's commit.")
    image: str = Field(
        pattern=REHEARSAL_IMAGE, max_length=REHEARSAL_IMAGE_LENGTH, description="The digest-pinned image it rehearsed."
    )
    result: RehearsalResult = Field(description="Whether it is under way, passed or failed.")
    checks: tuple[RehearsedCheck, ...] = Field(
        default=(),
        max_length=len(get_args(RehearsalCheckName)),
        description="Each check it ran, in the order it ran them.",
    )
    reason: str = Field(
        default="",
        pattern=REHEARSAL_UNREAD,
        max_length=REHEARSAL_UNREAD_LENGTH,
        description="Why the walk measured no page; empty when it measured them.",
    )
    pages: tuple[RehearsedPage, ...] = Field(
        default=(), max_length=REHEARSAL_PAGES, description="Each page it walked, by path."
    )
    extensions: tuple[ComposedExtension, ...] = Field(
        default=(), max_length=REHEARSAL_EXTENSIONS, description="Each extension its image composed."
    )
    memory_anon: int | None = Field(
        default=None, ge=0, description="Its web container's cgroup `anon` once its first visits ended, in bytes."
    )
    memory_file: int | None = Field(
        default=None, ge=0, description="Its web container's cgroup `file` once its first visits ended, in bytes."
    )
    memory_peak: int | None = Field(
        default=None, ge=0, description="Its web container's cgroup memory.peak after the walk, in bytes."
    )
    ready_ms: int | None = Field(
        default=None, ge=0, description="Milliseconds from its web container's start to its first ready answer."
    )
    ready_cpu_us: int | None = Field(
        default=None, ge=0, description="Microseconds of CPU its web container used by its first ready answer."
    )


FIREWALL_KIND = "host.firewall"
PERIMETER_KIND = "host.perimeter"
RENDER_STATUS_KIND = "host.render_status"
UNIT_KIND = "host.unit"
TAILNET_LOCK_KIND = "host.tailnet_lock"
FILESYSTEM_KIND = "host.filesystem"
REBOOT_KIND = "host.reboot"
EDGE_REBOOT_KIND = "host.edge_reboot"
REHEARSAL_KIND = "host.rehearsal"
HEALTH_KIND = "host.health"
BOOT_KIND = "host.boot"

OBSERVATIONS = (
    ObservationSpec(
        FIREWALL_KIND,
        PROVIDER,
        "Host firewall",
        HostFirewallRecord,
        title=lambda record: record.interface,
        relation="Firewall",
        credential="none",
    ),
    ObservationSpec(
        PERIMETER_KIND,
        "ssh",
        "Open-port test",
        HostPerimeterRecord,
        title=lambda record: record.connection_ref,
        relation="Open-port test",
    ),
    ObservationSpec(
        RENDER_STATUS_KIND,
        PROVIDER,
        "Credentials refresh",
        HostRenderStatusRecord,
        title=lambda record: record.renderer,
        relation="Credentials refresh",
        credential="none",
    ),
    ObservationSpec(
        UNIT_KIND,
        PROVIDER,
        "HQ units",
        HostUnitRecord,
        title=lambda record: str(record.title or SystemdName(record.unit).said),
        relation="HQ units",
        credential="none",
        from_last=skipped_before_boot,
    ),
    ObservationSpec(
        TAILNET_LOCK_KIND,
        PROVIDER,
        "Tailnet lock",
        HostTailnetLockRecord,
        title=lambda record: "On" if record.enabled else "Off",
        relation="Tailnet lock",
        relations=frozendict({"keys": "Signs for tailnet lock"}),
        credential="none",
    ),
    ObservationSpec(
        FILESYSTEM_KIND,
        PROVIDER,
        "Disk space",
        HostFilesystemRecord,
        title=lambda record: record.mount,
        describe=lambda record: f"{human_bytes(record.free_bytes)} free of {human_bytes(record.total_bytes)}",
        relation="Disk space",
        credential="none",
    ),
    ObservationSpec(
        REBOOT_KIND,
        PROVIDER,
        "Pending restart of HQ's machine",
        HostRebootRecord,
        title=lambda record: "Needs a restart" if record.pending else "No restart needed",
        relation="Restart",
        credential="none",
    ),
    ObservationSpec(
        EDGE_REBOOT_KIND,
        "ssh",
        "Pending restart of other servers",
        HostEdgeRebootRecord,
        title=lambda record: "Needs a restart" if record.pending else "No restart needed",
        relation="Restart",
    ),
    ObservationSpec(
        REHEARSAL_KIND,
        PROVIDER,
        "Release rehearsal",
        HostRehearsalRecord,
        title=lambda record: short_commit(record.revision),
        relation="Release rehearsal",
        credential="none",
    ),
    ObservationSpec(
        HEALTH_KIND,
        # Read by a run, through the playbook worker's own login, never an HQ connection's credential.
        None,
        "Host health",
        HostHealthRecord,
        title=lambda record: (
            f"{counted(record.upgrades_waiting, 'upgrade')} waiting" if record.upgrades_waiting else "Up to date"
        ),
        describe=lambda record: f"{record.security_upgrades:,} security" if record.security_upgrades else "",
        verdict=_health,
        relation="Updates",
        read_by="run",
        # A playbook whose sidecar names it states it, and HQ runs that playbook each day (``automation_runs.READS``).
        every=timedelta(days=1),
        from_last=security_waiting_since,
    ),
    ObservationSpec(
        BOOT_KIND,
        # Read by a run, as host.health is: HQ asks for it once a restart's machine is back (``restart_flow``).
        None,
        "Restart check",
        HostBootRecord,
        title=lambda record: "Came back" if record.came_back else record.system_state,
        verdict=_boot,
        relation="Restart check",
        read_by="run",
        every=timedelta(days=1),
        on_open="after a restart",
    ),
)

# The unit types that start another unit on their own. A socket is active
# while it listens ("listening") or while its service holds the connection
# ("running"); inactive, nothing answers it.
STARTERS = (".timer", ".path", ".socket")
# The unit types that do their work only while active: each starter, and a
# mount, whose files are not there while it is inactive.
KEPT_ACTIVE = (*STARTERS, ".mount")

# What severino-hq-events.service hears on HQ's host: a job systemd ended,
# with its result after a dot, and a container that changed, with Docker's
# action after a dot.
UNIT_JOB = "unit.job"
# What a container's change on a machine makes due: every reading of what a
# machine's Docker holds, since a container comes with its networks, its
# volumes and its project. Beside the list and each one's inspect the last
# three cost two requests a machine and one for the projects.
CONTAINER_CHANGED = (ENVIRONMENT_KIND, CONTAINER_KIND, RUNTIME_KIND, IMAGE_KIND, NETWORK_KIND, VOLUME_KIND, STACK_KIND)
DOCKER_CONTAINER = "docker.container"
# A job of the dependency run's unit that ended, told apart from any other so
# its end reads the run's outcome at once (``controller/host/renovate.go``).
DEPENDENCY_RUN = "dependency_run"
# A job of HQ's own pass or run that did not end done, told apart from any
# other so it is stored and asks nothing: the read it would ask rings the
# controller, and a pass that failed would ask the next. The next timed pass
# reads its unit.
OWN_RUN = "own_run"
# A job of the probe of a client's key in the host's TPM that ended, told
# apart by its client so the key HQ shows for it is read again once proved: a
# key provisioned or renewed starts the probe (severino-hq-sign-probe@.path),
# as a boot and an install do.
SIGN_IN_KEY = "sign_in_key"
MANAGER_KEY = "manager_key"
# The machine has started and no job of its start is left. A watcher that
# began after systemd said so tells HQ it reconnected, which asks the same.
MACHINE_STARTED = "machine.started"
# The sign-in key as the web holds it (``core.sign_in_key``), which the web
# reads again itself (``host_work``) when its probe ends.
SIGN_IN_KEY_KIND = "sign_in.key"
# Each end of a job HQ is told of, as said after what ended, in the tone
# of what it reports. Each reads the units again, but one that ended done
# only where HQ holds its unit running or failed, which the read clears, or the
# unit works only while active (``KEPT_ACTIVE``), which the job started or stopped;
# the next sweep reads any other run's times.
_ENDED = {
    "done": Phrase("done"),
    "failed": Phrase("failed", Tone.SERIOUS),
    "timeout": Phrase("timed out", Tone.SERIOUS),
    "canceled": Phrase("canceled", Tone.ATTENTION),
}
JOB_ENDS = tuple(_ENDED)
WENT_WRONG = tuple(result for result in JOB_ENDS if result != "done")


def ended(what: str, result: str) -> Phrase:
    return Phrase(f"{what} {_ENDED[result]}", _ENDED[result].tone)


# The events severino-hq-events.service tells, and the ends of a job it tells,
# which the controller spells from the contract.
SHARED = (
    SharedValue(
        "HostEvent",
        (UNIT_JOB, DEPENDENCY_RUN, OWN_RUN, SIGN_IN_KEY, MANAGER_KEY, MACHINE_STARTED, DOCKER_CONTAINER),
        "An event HQ's own host tells it of from the controller.",
    ),
    SharedValue("HostJobResult", JOB_ENDS, "How a job HQ's host tells it of ended, as systemd says it."),
    SharedValue(
        "HostKeptActive",
        KEPT_ACTIVE,
        "The suffix of a unit that does its work only while active, so each job of HQ's own that ended is told.",
        varnames=("KeptTimer", "KeptPath", "KeptSocket", "KeptMount"),
    ),
    SharedValue(
        "StatusWord",
        Annotated[str, Field(pattern=STATUS_WORD)],
        "Every string a secret renderer's status document carries besides its times.",
    ),
    SharedValue(
        "HostService",
        (CONTROLLER_UNIT, SECRETS_UNIT, GLANCE_UNIT, DRIFT_UNIT),
        "A unit of HQ's host that HQ tells an operator to start or read, or keeps the last run of for a release.",
        varnames=("ControllerUnit", "SecretsUnit", "GlanceUnit", "DriftUnit"),
    ),
    SharedValue("SecretRenderer", tuple(RENDERER_UNITS), "A secret renderer the host's launcher names."),
    SharedValue("RenderFailure", tuple(FAILURE_CLASSES), "A word a secret renderer files a failed run under."),
    SharedValue(
        "RenderFullReadSeconds",
        Annotated[int, Field(default=int(FULL_READ_EVERY.total_seconds()))],
        "The longest, in seconds, a secret renderer whose vault is unchanged goes without reading it in full.",
    ),
)
