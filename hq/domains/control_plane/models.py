"""Desired state and operation queue; credentials live only in the controller."""

import uuid
from datetime import datetime, timedelta
from typing import Any, override

from django.conf import settings
from django.db import models
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, Lower, NullIf, Trim
from django.utils import timezone
from django.utils.functional import cached_property

from hq.domains.jobs.models import JobState
from hq.platform.application.private_fields import IDENTIFIER, NAME, Kind, private
from hq.platform.application.routes import reverse
from hq.platform.application.tone import Tone, Toned, TonedChoices
from hq.platform.application.url_query import with_query
from hq.platform.core.attribution import queued_chain
from hq.platform.core.lapses import Lapse
from hq.platform.core.rules import Rule, has_text, one_of, singleton
from hq.platform.core.stored_json import StoredJSONField
from hq.platform.core.timestamped import TimestampedModel
lazy from hq.domains.control_plane.provider_adapters import INBOUND
lazy from hq.domains.control_plane.provider_adapters.contracts import FAILURES
lazy from hq.platform.application.approval_review import title as approval_title
lazy from hq.platform.application.capabilities import capability_title, private_in_command
lazy from hq.platform.application.finding_flow import said_of
lazy from hq.platform.application.findings.model import rule_of
lazy from hq.platform.application.findings.rules import rule_for
lazy from hq.platform.application.glance_refresh import _panel_names
lazy from hq.platform.application.resource_capabilities import kind_converges
lazy from hq.platform.application.security import subject_parts
lazy from hq.platform.application.work_runs import operation_name

lazy from .observations.contract import ObservationRecord
lazy from .providers import registry_label, resource_home


# Choices as callables, which Django reads on first use: the contracts live in
# the provider package, whose import loads every provider. Migrations name
# them, so they keep their names.
def failure_choices() -> list[tuple[str, str]]:
    return [(value, value) for value in FAILURES]


def _named(key: str) -> models.Expression:
    """The text a declaration's ``spec`` holds under ``key``, or "" when none.

    ``KT`` spells a JSON null as the text ``null``; that is no name either.
    """

    return Coalesce(
        NullIf(KT(f"spec__{key}"), models.Value("null")),
        models.Value(""),
        output_field=models.TextField(),
    )


# The keys of ``spec`` that point one declaration at another thing, each a
# column of the same name the database derives. They mean the same thing in
# every kind that has them: the domain a record is in, and the connection a
# record is read and changed through.
REFERENCE_COLUMNS = ("zone", "connection_ref")


class Applied(Toned):
    """Whether a record's last change is applied, said of a kind HQ applies its config to."""

    CHECKED = "Applied and checked", Tone.GOOD
    BEHIND = "Your last change is not applied yet", Tone.ATTENTION


class ManagedResource(TimestampedModel):
    """Desired state HQ authors, and the last thing a controller observed of it.

    There is no field recording who declared this: HQ is the only author, and a
    column with one reachable value is a question the model appears to answer
    and does not.
    """

    id = models.UUIDField("ID", primary_key=True, default=uuid.uuid4, editable=False)
    key = models.SlugField(max_length=180, unique=True)
    kind = models.CharField(max_length=64)
    # Read through its kind's provider, as every write holds it.
    spec = StoredJSONField(default=dict, load="hq.domains.control_plane.providers.stored_spec")
    enabled = models.BooleanField(default=True)
    desired_fingerprint = models.CharField(max_length=64, blank=True, default="", editable=False)
    generation = models.PositiveIntegerField(default=1, editable=False)
    observed_generation = models.PositiveIntegerField(default=0, editable=False)
    # What its kind's one observer last saw (``observed_by_sweep``): for a
    # swept kind, what its sweep keeps of the live record
    # (``providers.observation``); for any other, its reconcile's report.
    status = StoredJSONField(
        default=dict, blank=True, load="hq.domains.control_plane.providers.stored_status", editable=False
    )
    conditions = models.JSONField(default=list, blank=True, editable=False)
    last_observed_at = models.DateTimeField(null=True, blank=True, editable=False)
    # What this declaration points at, derived by the database from ``spec``
    # (``REFERENCE_COLUMNS``): a link to filter and join on that cannot differ
    # from the spec it is read from. Nothing refuses a row whose link names
    # nothing, because a declaration may name what HQ only reads; the
    # ``names-nothing`` finding reports one that names nothing at all.
    #
    # The domain is one spelling of a DNS name, as ``names.normalized_hostname``
    # gives it: lowercase, trimmed, no trailing dot.
    zone = models.GeneratedField(
        expression=models.Func(
            Lower(Trim(_named("zone"))),
            models.Value("."),
            function="RTRIM",
            output_field=models.TextField(),
        ),
        output_field=models.CharField(max_length=253),
        db_persist=True,
    )
    connection_ref = models.GeneratedField(
        expression=Trim(_named("connection_ref")),
        output_field=models.CharField(max_length=160),
        db_persist=True,
    )

    class Meta:
        ordering = ("kind", "key")
        indexes = [
            models.Index(fields=("kind", "enabled")),
            models.Index(fields=("last_observed_at",)),
            models.Index(fields=("zone",), name="resource_zone"),
            models.Index(fields=("connection_ref",), name="resource_connection_ref"),
        ]
        constraints = [
            Rule(
                condition=models.Q(generation__gte=1),
                name="resource_generation_starts_at_one",
                violation_error_message="A generation starts at 1.",
                field="generation",
            ),
            Rule(
                condition=models.Q(observed_generation__lte=models.F("generation")),
                name="resource_observed_no_later_than_declared",
                violation_error_message="A resource is observed at a generation it has reached.",
                field="observed_generation",
            ),
        ]

    @override
    def __str__(self) -> str:
        return self.key

    def get_absolute_url(self) -> str:
        return resource_home(self)

    @property
    def kind_label(self) -> str:
        return registry_label(self.kind)

    @property
    def applied(self) -> Applied | None:
        """Whether its last change is applied: the one rule every page,
        finding, API answer and the controller's schedule reads."""

        return self.applied_at(self.observed_generation)

    def applied_at(self, generation: int) -> Applied | None:
        """Whether applying ``generation`` leaves its last change applied; None
        for a kind nothing applies, whose generations nothing confirms."""

        if kind_converges(self.kind) is None:
            return None
        return Applied.CHECKED if generation == self.generation else Applied.BEHIND


class ProviderConnection(TimestampedModel):
    """One endpoint a controller can reach, as that controller last found it.

    HQ holds no credential: the 1Password item is where a connection is made,
    and this row is what the controller reports of it (that it exists, what it
    opens, what it said when asked), so a page of connections cannot drift from
    the vault.
    """

    connection_ref = models.CharField(max_length=160)
    controller_id = models.CharField("controller ID", max_length=160, blank=True)
    provider = models.CharField(max_length=64, blank=True)
    endpoint = models.CharField(max_length=500, blank=True)
    # What the credential can act on (the machines behind a Portainer, the zones a
    # Cloudflare token may edit), which nothing else in HQ can know: every menu that asks
    # "which machine" or "which domain" offers this.
    reaches = models.JSONField(default=list, blank=True)
    reachable = models.BooleanField(default=True)
    # Whether anything was asked at all. An unprobed connection is not a broken
    # one, and showing the two the same way would make a working SSH transport
    # look like an outage every time the page loaded.
    probed = models.BooleanField(default=True)
    detail = models.CharField(max_length=500, blank=True)
    # A failed probe's cause in its own text, kept apart from ``detail``.
    cause = models.CharField(max_length=500, blank=True)
    # Why the last probe failed: a refusal, the address answering as something
    # other than the API, or no answer. Blank when it answered or the cause is
    # unknown.
    failure = models.CharField(max_length=16, blank=True, choices=failure_choices)
    # Whether the connection's item declares that HQ manages through it. False
    # means it only observes, and nothing it reads is adopted.
    manages = models.BooleanField(default=False)
    # Work that went through this connection and could not finish, as the last
    # pass found it. A probe asks whether the credential still opens the door;
    # this is what happened to the things that walked through it, and the two
    # disagree exactly when something is wrong in a way a probe cannot see. A
    # connection can answer every probe and refuse every operation.
    #
    # Written by its own report at the end of a pass rather than with the probe
    # at the start, because most work happens after the sweep and a failure
    # recorded before it ran would describe the pass before.
    failing_steps = models.JSONField(default=list, blank=True)
    # When the credential stops working, where the provider says so.
    expires_at = models.DateTimeField(null=True, blank=True)
    # Where the credential is kept, as references: ``vault`` and ``item`` it
    # was rendered from, and the ``bootstrap`` item that may mint a replacement.
    # Never a value; ``application.connections.credential_mint`` builds the fix from these.
    store = models.JSONField(default=dict, blank=True)
    # When it was last probed. An SSH connection is probed on its own slower
    # clock and carried between probes, so this can trail ``reported_at``.
    observed_at = models.DateTimeField()
    # When a controller last reported it, carried or probed.
    reported_at = models.DateTimeField(null=True, blank=True)
    # When its controller first sent a report that left it out. The row is kept,
    # because a credential lost from the vault looks exactly like one never
    # added, and the row is the only record that there was one. A report that
    # carries it clears this; a person who removed it on purpose forgets it.
    unreported_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("provider", "connection_ref")
        constraints = [
            # Keyed by controller too: two controllers render two vaults, and a ref means
            # what its own vault says.
            models.UniqueConstraint(
                fields=("controller_id", "connection_ref"),
                name="one_row_per_connection_per_controller",
            )
        ]

    @override
    def __str__(self) -> str:
        return self.connection_ref


class NotManaged(TimestampedModel):
    """A record an operator said HQ does not manage.

    Written when a declaration HQ adopted is forgotten, and read by adoption,
    which skips the record until an operator manages it again. Keyed by kind and
    the record's token (``inventory.record_token``).
    """

    kind = models.CharField(max_length=64)
    token = models.CharField(max_length=16)
    label = models.CharField(max_length=300, blank=True)
    actor = models.CharField(max_length=160, blank=True)

    class Meta:
        ordering = ("kind", "label")
        constraints = [models.UniqueConstraint(fields=("kind", "token"), name="one_not_managed_row_per_record")]

    @override
    def __str__(self) -> str:
        return f"{registry_label(self.kind)} {self.label or self.token}"


class RefusedReport(models.Model):
    """A controller call the bridge refused, kept until that call is next accepted.

    The only record that a controller's work stopped landing
    (``application.refused_reports``). It holds the refusal's detail, struck of
    secrets, never the payload. One row per action and controller.
    """

    action = models.CharField(max_length=64)
    controller_id = models.CharField("controller ID", max_length=160, blank=True)
    status = models.PositiveSmallIntegerField()
    detail = models.CharField(max_length=500)
    refused_at = models.DateTimeField()

    class Meta:
        ordering = ("action", "controller_id")
        constraints = [
            models.UniqueConstraint(fields=("action", "controller_id"), name="one_refused_report_per_action_controller")
        ]

    @override
    def __str__(self) -> str:
        return f"{self.action} refused for {self.controller_id or 'a controller'}"


class DashboardRefreshRequest(TimestampedModel):
    """A credential-free request the controller may claim by panel id."""

    panel_id = models.SlugField("panel ID", max_length=80, unique=True)
    requested_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)
    # A person pressed for it and waits on it, so its panel says it is under
    # way; one HQ asked for itself shows nothing until it lands.
    awaited = models.BooleanField(default=False)

    @override
    def __str__(self) -> str:
        # Its panel by the name the panel's head shows.
        return f"A fresh reading of the {_panel_names([self.panel_id])[0]} panel"


class ReadRequest(TimestampedModel):
    """Somebody, or an event, asking for one connection, one kind, or
    everything read now, of one ``subject`` where the event names one (a
    repository).

    Blank ``connection_ref`` and ``kind`` is every connection. Answered once
    every reading it forces was read after it; see
    ``application.read_requests``.
    """

    connection_ref = models.CharField(max_length=160, blank=True)
    kind = models.CharField(max_length=64, blank=True)
    # What of the kind is to be read, as the provider names it; blank is all of it.
    subject = models.CharField(max_length=255, blank=True)
    requested_at = models.DateTimeField(default=timezone.now)
    # HQ asked it of itself and nobody has since: work the audit log keeps no
    # row of, from the asking to its answer.
    by_hq = models.BooleanField("asked by HQ", default=False, db_default=False, editable=False)
    # The chain of its latest ask, which the sweep that answers it continues
    # (``sweep.record_sweep``).
    traceparent = queued_chain()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("connection_ref", "kind", "subject"), name="one_read_request_per_subject")
        ]

    @override
    def __str__(self) -> str:
        return f"Read {self.connection_ref or self.kind or 'every connection'} now"


class InboundSource(models.TextChoices):
    """Who told HQ an event happened: the listener on the socket of
    Cloudflare's Worker or of the one on HQ's own host, or HQ's own host jobs.
    Each label is what every page calls the channel."""

    WORKER = "worker", "Event listener"
    LOCAL = "local", "Local event listener"
    HOST = "host", "Host"


class InboundOutcome(TonedChoices):
    """What an event made due: the readings it names, or nothing, for one HQ
    does not take. Both are HQ's handling, never news of what the event
    reports, whose words carry its tone (``InboundSpec.named``)."""

    APPLIED = "applied", Tone.NEUTRAL, "Applied"
    IGNORED = "ignored", Tone.NEUTRAL, "Ignored"


def told_fact(told: InboundFact) -> ObservationRecord | None:
    """What ``told``'s body said, as the partial its event's declaration
    reads it as, or None for an event no declaration gives a fact."""

    spec = INBOUND.get(told.provider)
    declared = spec.facts.get(spec.declared(told.event)) if spec else None
    return declared.told(told.fact, told.about) if declared and told.fact else None


class InboundEvent(TimestampedModel):
    """One event a provider or HQ's host said happened, once per delivery.

    It holds the event's names and never its body: what changed is read again
    with HQ's own credentials (``application.inbound``). What the body of an
    event its declaration gives a fact said is its ``InboundFact``.
    """

    provider = models.CharField(max_length=64)
    event = models.CharField(max_length=120)
    # What it is about, as the provider names it (a repository's full name).
    subject = models.CharField(max_length=255, blank=True)
    delivery_id = models.CharField("delivery ID", max_length=128)
    source = models.CharField(max_length=16, choices=InboundSource.choices)
    # The sender's clock, shown and never trusted: HQ orders and prunes by
    # its own.
    received_at = models.DateTimeField()
    applied_at = models.DateTimeField(default=timezone.now, db_index=True)
    outcome = models.CharField(max_length=16, choices=InboundOutcome.choices)
    # The reading kinds it made due.
    reads = models.JSONField(default=list, blank=True)
    # The chain it arrived in, which the reads it asked join, as a W3C ``traceparent``.
    traceparent = queued_chain()

    class Meta:
        ordering = ("-applied_at",)
        constraints = [
            # A delivery the sender repeats is the one event.
            models.UniqueConstraint(fields=("provider", "delivery_id"), name="one_inbound_event_per_delivery"),
            one_of("source", InboundSource, "inbound_source_is_declared"),
            one_of("outcome", InboundOutcome, "inbound_outcome_is_declared"),
            has_text("provider", "inbound_event_names_its_provider", "An event names its provider."),
            has_text("event", "inbound_event_is_named", "An event is named."),
            has_text("delivery_id", "inbound_event_names_its_delivery", "An event names its delivery."),
        ]

    @override
    def __str__(self) -> str:
        return f"{self.provider} {self.event}" + (f" on {self.subject}" if self.subject else "")

    def get_absolute_url(self) -> str:
        """An event is read on Events, searched by its delivery."""

        return with_query(reverse("control_plane:events"), {"delivery": self.delivery_id})

    def told(self, *, about: str, said_at: datetime, fact: dict[str, Any]) -> InboundFact:
        """What its body said, as its ``InboundFact``, unsaved."""

        return InboundFact(
            inbound_event=self,
            provider=self.provider,
            event=self.event,
            subject=self.subject,
            about=about,
            said_at=said_at,
            fact=fact,
        )


class InboundFact(models.Model):
    """What the body of an event its declaration gives a fact said, which a
    page shows as told until the next read of what it is about
    (``inbound_events.told``).

    A table apart from its event, carrying the names it is read by, so what
    is derived from what was told is keyed on this table alone and stands
    when an event that tells nothing arrives (docs/Architecture.md, Derived
    once per change).
    """

    inbound_event = models.OneToOneField(InboundEvent, on_delete=models.CASCADE, primary_key=True, related_name="said")
    provider = models.CharField(max_length=64)
    event = models.CharField(max_length=120)
    subject = models.CharField(max_length=255, blank=True)
    # What it is about (the commit a check ran on), when its signed body says
    # it was said, and each value, read through its declaration's shape.
    about = models.CharField(max_length=255)
    said_at = models.DateTimeField()
    fact = StoredJSONField(load="hq.domains.control_plane.models.told_fact")

    class Meta:
        # What each subject was told since its read, one seek per subject.
        indexes = [models.Index(fields=("subject", "said_at"))]
        constraints = [
            has_text("about", "inbound_fact_says_what_it_is_about", "A fact says what it is about."),
        ]

    @override
    def __str__(self) -> str:
        return f"{self.provider} {self.event} about {self.about}"


class DashboardConfiguration(TimestampedModel):
    """Operator-managed sources for the shared dashboard glance."""

    id = models.PositiveSmallIntegerField("ID", primary_key=True, default=1, editable=False)
    infrastructure_label = models.CharField(max_length=40, default="Homelab")
    # Where the operator is, as coordinates and as they say it.
    weather_point = private(models.CharField(max_length=64, blank=True), IDENTIFIER)
    weather_label = private(models.CharField(max_length=40, default="Weather"), NAME)

    class Meta:
        constraints = [singleton("dashboard_configuration_is_one_row")]

    @override
    def __str__(self) -> str:
        return "Dashboard settings"

    def get_absolute_url(self) -> str:
        """The settings are read on the dashboard they arrange."""

        return reverse("dashboard")


class DashboardMachine(TimestampedModel):
    """A machine selected for the dashboard, ordered independently of its state."""

    machine = models.OneToOneField(
        ManagedResource,
        on_delete=models.CASCADE,
        related_name="dashboard_placement",
    )
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ("position", "pk")

    @override
    def __str__(self) -> str:
        return f"{self.machine.key} on the dashboard"


class CertificateMaterial(TimestampedModel):
    """A certificate an operator generated elsewhere, held so it can be reused.

    The one secret HQ keeps on purpose: an internally signed certificate comes from
    an air-gapped machine, and without this reaches a proxy by copy and paste into
    a provider's web form, with another trip to the offline CA for each new place.
    """

    resource = models.OneToOneField(ManagedResource, on_delete=models.CASCADE, related_name="material")
    # The certificate and its chain, which every client of the service is sent.
    # Its private key is a SealedSecret on the same resource.
    fullchain = models.TextField()
    # Held in the clear because they are printed, not protected: an operator has
    # to see which certificate this is and when it stops working, and both are
    # readable by anyone who can already connect to the service it secures.
    fingerprint_sha256 = models.CharField(max_length=95, blank=True)
    # The names the certificate actually carries, read out of it at upload. The
    # deploy path needs them to know which proxy hosts to rebind, and the
    # service view needs them to know what this covers: neither is declared,
    # both are facts about the artifact.
    domains = models.JSONField(default=list, blank=True)
    not_after = models.DateTimeField(null=True, blank=True)
    subject = models.CharField(max_length=500, blank=True)

    @override
    def __str__(self) -> str:
        return f"The certificate for {self.resource.key}"


class SealedSecret(models.Model):
    """A secret an operator handed HQ for one resource, sealed to the controller.

    HQ holds only the controller's public key, so the web writes this and never
    reads it back: the controller is given ``sealed`` over the bridge and opens
    it itself. Sealing binds the value to its resource and slot, so a value
    copied to another row does not open. ``sealed_secrets.set_secret`` is its
    one writer.
    """

    resource = models.ForeignKey(ManagedResource, on_delete=models.CASCADE, related_name="sealed_secrets")
    # Where the value goes on the resource, such as "certificate:private_key".
    slot = models.CharField(max_length=200)
    sealed = models.TextField()
    # How many times the slot has been set, so a replacement is told apart.
    version = models.PositiveIntegerField(default=1)
    set_at = models.DateTimeField()
    set_by = models.CharField(max_length=160)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("resource", "slot"), name="one_sealed_secret_per_slot")]

    @override
    def __str__(self) -> str:
        return f"A secret for {self.resource.key}"


class OperationState(models.TextChoices):
    """An operation's state: a job's, where a controller's claim is what running is."""

    QUEUED = JobState.QUEUED.value, JobState.QUEUED.label
    CLAIMED = "claimed", JobState.RUNNING.label
    SUCCEEDED = JobState.SUCCEEDED.value, JobState.SUCCEEDED.label
    FAILED = JobState.FAILED.value, JobState.FAILED.label
    CANCELLED = JobState.CANCELLED.value, JobState.CANCELLED.label


# A claimed operation whose lease has run out is nobody's: the next claim
# puts it back or ends it (``controller.release_lapsed``), and until then it
# reads as stopped early.
OPERATION_LAPSE = Lapse(((OperationState.CLAIMED, "lease__expires_at", timedelta(0)),))
# The states of an operation that has yet to end: waiting its turn or claimed.
UNENDED = frozenset({OperationState.QUEUED, OperationState.CLAIMED})


class OperationLease(models.Model):
    """What a claimed operation's worker says while it works: until when it
    holds the operation, and a run's tasks so far (each a ``RunEvent``).

    A row of its own, as Kubernetes keeps a node's heartbeat in a ``Lease``
    beside the node: a renewal writes this table alone, so an answer drawn
    from the runs is derived again when one is claimed or ends, never as its
    worker says it is still there. Made by the claim, written by its renewals
    and deleted as the claim ends, when a run's tasks go to its ``result``.
    """

    expires_at = models.DateTimeField()
    events = models.JSONField(default=list)

    @override
    def __str__(self) -> str:
        return f"A claim held until {self.expires_at:%Y-%m-%d %H:%M}"


class OperationRequest(TimestampedModel):
    class Action(models.TextChoices):
        """Each action in the words of the button that asks for it, which a
        capability that queues one says too."""

        RECONCILE = "reconcile", "Apply HQ's config"
        RENEW = "renew", "Renew certificate"
        DELETE = "delete", "Remove"
        # Lifecycle, not convergence. Restarting a container does not move the
        # world toward a declaration: it is a thing an operator asks for once,
        # about something already exactly as declared, which is why none of
        # these is ever scheduled automatically.
        RESTART = "restart", "Restart"
        START = "start", "Start"
        STOP = "stop", "Stop"
        # A unit's own lifecycle: clearing what systemd holds against a
        # failed one, and having it start at boot.
        RESET_FAILED = "reset-failed", "Clear failure"
        ENABLE = "enable", "Enable"
        # Consent, not convergence. A route a machine advertises is inert until
        # the tailnet approves it, and approving is a decision about trusting
        # that machine to carry that traffic, so it is asked for once, by an
        # operator, about a route the machine is already offering.
        APPROVE_ROUTES = "approve-routes", "Approve routes"
        # A reviewed automation procedure, run once on the hosts it names. The
        # automation worker claims it, never the controller, which has no
        # handler for it (``provider_adapters.automation``).
        RUN = "run", "Run"
        # A read of the automation source's repository for the procedures it
        # declares, claimed by the automation worker. HQ asks for one when the
        # repository's default branch moves past the newest scan's commit
        # (``automation_sources.scan_when_due``), never on a timer.
        SCAN = "scan", "Scan playbooks"
        # A try of the logins a playbook's runs play as, asked on one of its
        # records so only the worker lent that profile's keys claims it
        # (``automation_logins.ask_logins``).
        TRY_LOGINS = "try-logins", "Check logins"
        # A pull request merged once, at the head a person approved, by the
        # controller through HQ's GitHub App (``provider_adapters.github``).
        MERGE = "merge", "Merge"
        # A Compose file edit opened as a pull request from a branch of HQ's
        # own, by the controller through HQ's GitHub App (``provider_adapters.github``).
        PROPOSE = "propose", "Propose"

    # Declared above the model so a rule in ``Meta`` can name its values.
    State = OperationState

    id = models.UUIDField("ID", primary_key=True, default=uuid.uuid4, editable=False)
    # Set null when its record goes, so the work done outlives what it was done to.
    resource = models.ForeignKey(
        ManagedResource, on_delete=models.SET_NULL, null=True, blank=True, related_name="operations"
    )
    action = models.CharField(max_length=20, choices=Action.choices)
    # What it is called on every page, in the words it was asked under
    # (``work_runs.operation_name``). Case-blind, so a list sorts by it as it reads.
    title = models.TextField(blank=True, editable=False, db_collation="NOCASE")
    state = models.CharField(max_length=20, choices=State.choices, default=State.QUEUED)
    # The held change whose approval queued it (``Principal.approval``), so an
    # approval knows its work by key; null for work nobody held.
    approval = models.ForeignKey(
        "ApprovalRequest", on_delete=models.SET_NULL, null=True, blank=True, related_name="operations"
    )
    # The time through a workflow it is work of, null for none. HQ writes it,
    # never an asker: it is what HQ finds offering the call (``instances.filed_for``), and it grants nothing.
    instance = models.ForeignKey(
        "WorkflowInstance",
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="operations",
        db_index=False,
    )
    requested_actor = models.CharField(max_length=160)
    requested_interface = models.CharField(max_length=32)
    # The tailnet device the asker called from (``Principal.device``), so a
    # block on that device holds what it asked for (``agent_access.held_askers``).
    requested_device = models.CharField(max_length=64, blank=True)
    # The sign-in key of the person a token asked for, so a block on that
    # person holds it; blank for a machine's token.
    requested_person_key = models.CharField(max_length=100, blank=True)
    reason = models.CharField(max_length=300, blank=True)
    idempotency_key = models.CharField(max_length=200, unique=True, editable=False)
    input = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    claimed_by = models.CharField(max_length=160, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    # Its claim's lease, held exactly while it is claimed.
    lease = models.OneToOneField(
        OperationLease, on_delete=models.PROTECT, null=True, blank=True, editable=False, related_name="operation"
    )
    # The claimant's name for the claim that leased it, so a claim retried
    # with the same name is answered this operation again
    # (``controller.claim_next_operation``). A run HQ ended as its lease ran
    # out keeps it while its worker's own report may still come.
    claim_attempt = models.CharField(max_length=64, blank=True, default="", editable=False)
    attempt_count = models.PositiveIntegerField(default=0, editable=False)
    completed_at = models.DateTimeField(null=True, blank=True)
    # HQ's own upkeep, as its end decides (``controller._end``): asked by HQ
    # itself, and ended well with nothing changed and no problem found.
    routine = models.BooleanField(default=False, editable=False)
    # The chain it was queued in, as a W3C ``traceparent``, taken from the
    # binding wherever it is made: what its claim and report continue
    # (``attribution.own_operation``).
    traceparent = queued_chain()

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("state", "created_at")),
            models.Index(fields=("resource", "action", "state")),
            # The latest of an action on a record, and a list newest first, read by index.
            models.Index(fields=("resource", "action", "created_at")),
            models.Index(fields=("created_at", "id")),
            # Most work is a step of no workflow, and SQLite counts null as one more value: with those in it,
            # an instance looks to hold hundreds and its work is found by reading every run.
            models.Index(
                fields=("instance",), name="operation_by_instance", condition=models.Q(instance__isnull=False)
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("resource", "action"),
                # Runs of one playbook wait side by side, each for its turn (``automation_verdict.waits_its_turn``).
                condition=models.Q(state="claimed") | (models.Q(state="queued") & ~models.Q(action="run")),
                name="one_active_operation_per_resource_action",
            ),
            one_of("state", OperationState, "operation_state_is_declared"),
            Rule(
                # Leased exactly while it is claimed.
                condition=(models.Q(state="claimed", lease__isnull=False) & ~models.Q(claimed_by=""))
                | (~models.Q(state="claimed") & models.Q(lease__isnull=True)),
                name="operation_claimed_holds_its_lease",
                violation_error_message="An operation names its controller and holds a lease exactly while it is claimed.",
                field="state",
            ),
            Rule(
                condition=~models.Q(state="queued") | models.Q(claimed_by="", claimed_at__isnull=True),
                name="operation_queued_has_no_claim",
                violation_error_message="A queued operation has no claim.",
                field="state",
            ),
            Rule(
                # Finished exactly when it says when.
                condition=models.Q(state__in=("succeeded", "failed", "cancelled"), completed_at__isnull=False)
                | models.Q(state__in=("queued", "claimed"), completed_at__isnull=True),
                name="operation_finished_says_when",
                violation_error_message="An operation has a completion time exactly when it has finished.",
                field="state",
            ),
        ]

    @override
    def __str__(self) -> str:
        return self.title

    @override
    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and not self.title:
            self.title = operation_name(self)
        super().save(*args, **kwargs)


class OperationHost(models.Model):
    """One machine a run acts on, as a row, so "the runs on this machine" is an
    indexed query rather than a read of every run's ``input``.

    ``host`` is the machine's canonical name, as ``playbook_reach.resolved_hosts``
    gives it: machines are a projection of many readings rather than rows, so
    there is no row to point at. Written with the run, in its transaction, by
    ``automation_runs.request_run``, its one writer. A ``delegated`` one is a
    machine only a delegated task acts on: the run holds it as it does the
    others (``automation_verdict.waits_its_turn``), and is no run "on" it.

    ``preview`` is what the run's playbook wrote of what it changes there, or
    would change in check mode, as the worker handed it over
    (``controller._settle_run``): a run's whole output, kept beside its record
    as AWX keeps a job's stdout, so listing runs never reads it.
    """

    operation = models.ForeignKey(OperationRequest, on_delete=models.CASCADE, related_name="hosts")
    host = models.CharField(max_length=253)
    delegated = models.BooleanField(default=False)
    preview = models.TextField(blank=True)

    class Meta:
        constraints = [
            # Leads with the host, so it is also the index a machine's runs are found by.
            models.UniqueConstraint(fields=("host", "operation"), name="one_row_per_run_and_host"),
        ]

    @override
    def __str__(self) -> str:
        return self.host


class Retold(Kind):
    """An instance's title, said again from the held call or the finding it was opened for."""

    @override
    def stand_in(self, record: Any, real: Any, key: str) -> Any:
        held = next(iter(record.requests), None)
        if held is not None and private_in_command(held.capability):
            return approval_title(held)
        if not record.finding:
            return real
        rule = rule_for(rule_of(record.finding))
        return said_of(record.finding) or (rule.title if rule is not None else record.workflow)


class WorkflowInstance(models.Model):
    """One time through a workflow, opened as the first work is filed in it
    and ended once its own steps end (``instance_rows``, its one writer).

    While it is open its name and its steps are read live from the records
    that hold them, and nothing about them is stored; as it ends they are kept
    as they were last said, so its page reads the same for good. A matter that comes
    back once it ended is another instance under the same key.
    """

    id = models.UUIDField("ID", primary_key=True, default=uuid.uuid4, editable=False)
    # The workflow by its name, and what it is of there (an update's pull request, a finding's key).
    workflow = models.CharField(max_length=64)
    key = models.CharField(max_length=253)
    # The finding it was started from, as it was said then, and what it was last called
    # once it ended; "" while its way alone names it (``SequenceSpec.live``).
    title = private(models.TextField(blank=True), Retold("retold"))
    # The person or agent who first asked in it, by name; "" while only HQ has.
    asked_by = models.CharField(max_length=200, blank=True)
    # The key of the finding its work was started from, "" for none.
    finding = models.CharField(max_length=300, blank=True)
    # What it was opened with that a later reading may no longer say.
    carries = StoredJSONField(default=dict, blank=True, load="hq.platform.application.instance_rows.carried")
    opened_at = models.DateTimeField(default=timezone.now, editable=False)
    # When its work ended; null while it is open.
    ended_at = models.DateTimeField(null=True, blank=True)
    # Its steps as last said, once it ended.
    steps = StoredJSONField(default=list, blank=True, load="hq.platform.application.instance_rows.steps_said")

    class Meta:
        indexes = [
            models.Index(fields=("workflow", "key", "opened_at"), name="wf_instance_by_key"),
            models.Index(fields=("ended_at",), name="wf_instance_by_end"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("workflow", "key"),
                condition=models.Q(ended_at__isnull=True),
                name="one_open_instance_per_workflow_and_key",
            ),
            Rule(
                condition=models.Q(ended_at__isnull=False) | models.Q(steps=[]),
                name="open_instance_keeps_no_steps",
                violation_error_message="An open instance's steps are read live, never stored.",
                field="steps",
            ),
        ]

    @override
    def __str__(self) -> str:
        return self.name

    @property
    def name(self) -> str:
        return f"{self.workflow}:{self.key}"

    @cached_property
    def runs(self) -> tuple[OperationRequest, ...]:
        """The operations filed in it, newest first."""

        return tuple(sorted(self.operations.all(), key=lambda each: each.created_at, reverse=True))

    @cached_property
    def requests(self) -> tuple[ApprovalRequest, ...]:
        """The held requests filed in it, newest first."""

        return tuple(sorted(self.approvals.all(), key=lambda each: each.created_at, reverse=True))


class ApprovalState(TonedChoices):
    """Where a held request stands, in the words and the tone every page says
    it in: one a person said no to, or nobody decided, is news, never a failure."""

    PENDING = "pending", Tone.ATTENTION, "Needs approval"
    APPROVED = "approved", Tone.GOOD, "Approved"
    REJECTED = "rejected", Tone.NEUTRAL, "Rejected"
    EXPIRED = "expired", Tone.NEUTRAL, "Expired"
    # Decided by nobody: the thing it described changed underneath it, so
    # the approval that was asked for no longer covers what would happen.
    STALE = "stale", Tone.NEUTRAL, "Superseded"
    # Taken back by whoever asked, before anybody decided it.
    WITHDRAWN = "withdrawn", Tone.NEUTRAL, "Withdrawn"


# A request nobody decided by its expiry has lapsed, whether or not the
# sweep has marked it (``approvals.lapse_expired``).
APPROVAL_LAPSE = Lapse(((ApprovalState.PENDING, "expires_at", timedelta(0)),))


class Sent(Kind):
    """A held call's values, or what its record held as it was asked: each one
    private where the command's record keeps it as private."""

    @override
    def stand_in(self, record: Any, real: Any, key: str) -> Any:
        if (kind_of := private_in_command(record.capability)) is None:
            return real
        held = vars(record)["baseline"]

        def shown(name: str, value: Any) -> Any:
            if isinstance(value, dict):
                return {inner: shown(inner, each) for inner, each in value.items()}
            if isinstance(value, list):
                return [shown(name, each) for each in value]
            if not value or (kind := kind_of(name)) is None:
                return value
            # What the call leaves as it was stays the same beside it.
            side = "held" if held.get(name) == value else "sent"
            return type(value)(kind.stand_in(record, value, f"{record._meta.label}/{record.pk}/{side}/{name}"))

        return shown("", real)


SENT = Sent("sent")


class ApprovalRequest(TimestampedModel):
    """A change something other than a person asked for, held until one agrees.

    The caller already holds the capability; what is stored is the call it made,
    replayed unchanged on approval, and nothing about the estate moves until
    then: no declaration is written and no operation queued, so an unapproved
    request is inert by construction.
    """

    # Declared above the model so a rule in ``Meta`` can name its values.
    State = ApprovalState

    id = models.UUIDField("ID", primary_key=True, default=uuid.uuid4, editable=False)
    capability = models.CharField(max_length=64)
    target = models.CharField(max_length=200, blank=True)
    payload = private(models.JSONField(default=dict, blank=True), SENT)
    # The kind is why this was held at all, and the key is what it is about.
    # Stored rather than re-derived: the declaration may be gone by the time a
    # person reads the queue, and "which resource was this" still has an answer.
    resource_kind = models.CharField(max_length=64, blank=True)
    resource_key = models.CharField(max_length=180, blank=True)
    # What the requested change was measured against, as it stood when asked.
    # The diff a person is shown is rendered from this, so the page cannot show
    # one comparison and the fingerprint cover another.
    baseline = private(models.JSONField(default=dict, blank=True), SENT)
    # Covers the requested call and the baseline, so a declaration that moves
    # before the decision invalidates the approval instead of widening it.
    content_fingerprint = models.CharField(max_length=64, editable=False)
    requested_actor = models.CharField(max_length=160)
    requested_interface = models.CharField(max_length=32)
    # The tailnet device the asker called from (``Principal.device``), so a
    # block on that device holds what it asked for (``agent_access.held_askers``).
    requested_device = models.CharField(max_length=64, blank=True)
    # The sign-in key of the person a token asked for (``Principal.person_key``),
    # so an approved personal write replays as that person's; blank for a
    # machine's token.
    requested_person_key = models.CharField(max_length=100, blank=True)
    reason = models.CharField(max_length=300, blank=True)
    state = models.CharField(max_length=20, choices=State.choices, default=State.PENDING)
    # A request nobody answers lapses, so a click weeks later applies nothing.
    expires_at = models.DateTimeField()
    # Who decided is the audit row of the save that settled it.
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    # What the replayed call answered, so the queue can say what approving it
    # actually did without the reader having to go and find the operation.
    result = models.JSONField(default=dict, blank=True)
    # Each retry key it was asked under and the request that key named, so a
    # retry once its call ran is answered as it ran (``idempotency.keep``).
    asked_under = models.JSONField(default=dict, blank=True, editable=False)
    # The time through a workflow it is work of, null for none. HQ writes it,
    # never an asker: it is what HQ finds offering the call (``instances.filed_for``), and it grants nothing.
    instance = models.ForeignKey(
        "WorkflowInstance", on_delete=models.SET_NULL, null=True, editable=False, related_name="approvals"
    )

    @property
    def queued(self) -> OperationRequest | None:
        """The work its approved call queued first; None where it queued none."""

        return self.operations.select_related("resource").order_by("created_at").first()

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("state", "expires_at")),
            models.Index(fields=("resource_key", "state")),
        ]
        constraints = [
            # One row per identical outstanding request from one caller. A
            # caller that asks the same thing fifty times is told about the one
            # request fifty times; it does not fill a person's queue with fifty
            # decisions that are all the same decision. The asker is in the key
            # because a request is its asker's: another caller asking the same
            # change gets its own, approved as itself, and a client is one asker
            # per person who signed it in.
            models.UniqueConstraint(
                fields=(
                    "capability",
                    "target",
                    "content_fingerprint",
                    "requested_actor",
                    "requested_interface",
                    "requested_person_key",
                ),
                condition=models.Q(state="pending"),
                name="one_pending_approval_per_requested_change",
            ),
            one_of("state", ApprovalState, "approval_state_is_declared"),
            Rule(
                # Pending exactly while nothing has settled it.
                condition=models.Q(state="pending", decided_at__isnull=True)
                | (~models.Q(state="pending") & models.Q(decided_at__isnull=False)),
                name="approval_settled_says_when",
                violation_error_message="A request has a decision time exactly when it is no longer pending.",
                field="state",
            ),
        ]

    @override
    def __str__(self) -> str:
        # Who asked and who decided are the row's Who, never its title.
        return approval_title(self)


class CapabilityRule(models.Model):
    """An operator's rule for one capability and one agent, named by its subject.

    No row means the default.
    """

    class Rule(TonedChoices):
        """Each rule as the policy page and its audit rows call it, beside
        "Default", which is neutral, and the tone its setting is drawn in."""

        ALLOW = "allow", Tone.GOOD, "On"
        APPROVE = "approve", Tone.ATTENTION, "Ask me first"
        DENY = "deny", Tone.SERIOUS, "Off"

    # An agent subject (``security.agent_subject``): a client id of up to 160 and its person's key.
    subject = models.CharField(max_length=255)
    capability = models.CharField(max_length=64)
    rule = models.CharField(max_length=16, choices=Rule.choices)
    # Read by nothing: both go in the release after this one.
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("subject", "capability"), name="unique_capability_rule")]
        ordering = ("subject", "capability")

    @override
    def __str__(self) -> str:
        # The rule itself is the audit row's change, from one to the other.
        return f"“{capability_title(self.capability)}” for {subject_parts(self.subject)[0]}"
