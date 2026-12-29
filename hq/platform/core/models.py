"""Core models: AuditLog and shared mixins."""

import contextlib
import functools
import itertools
import re
from collections.abc import Iterable
from typing import Any, override

from django.conf import settings
from django.db import DatabaseError, models
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, Length
from django.db.models.lookups import Exact
from django.utils import timezone
lazy from django.apps import apps
lazy from django.utils.text import Truncator, slugify

from hq.platform.application.role_choices import Role
from hq.platform.application.tone import Tone, TonedChoices
from hq.platform.core.columns import longest
lazy from hq.platform.application.labels import capfirst, dotted, short_commit
lazy from hq.platform.application.routes import reverse

from .rules import Rule, one_of, singleton
from .stored_json import StoredJSONField
lazy from . import log_lines
lazy from .tracing import NO_TRACE, trace_id


@functools.cache
def _model_labels() -> dict[str, str]:
    return {model.__name__: capfirst(str(model._meta.verbose_name)) for model in reversed(apps.get_models())}


def object_type_label(stored: str) -> str:
    """An audit row's object type as a person reads it.

    Rows store whatever their writer passed: a model's class name by default
    ("DocumentationRecord"), or a label ("Managed resource", "example.record").
    The stored value stays as written, because queries and migrations match on
    it; this is the one place it is turned into words.
    """
    if not stored:
        return ""
    label = _model_labels().get(stored)
    if label:
        return label
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", stored).replace(".", " ").replace("_", " ")
    if words != stored:
        # Split from an identifier, so its later words are not proper nouns.
        words = words.lower()
    return capfirst(words)


def free_slug(rows: models.Manager[Any], column: str, text: str, fallback: str) -> str:
    """The first slug none of ``rows`` holds in ``column``: ``text``
    slugified (``fallback`` when nothing of it survives), then ``-2``, ``-3``.

    One query for every slug that could collide, so a crowded name costs the
    same as a fresh one; the column's uniqueness still decides a race.
    """

    base = (slugify(text) or fallback)[: longest(rows.model, column) - 4].rstrip("-") or fallback
    taken = set(rows.filter(**{f"{column}__startswith": base}).values_list(column, flat=True))
    if base not in taken:
        return base
    return next(slug for n in itertools.count(2) if (slug := f"{base}-{n}") not in taken)


def named_in(column: str, values: Iterable[str]) -> models.Q:
    """The audit rows whose ``column`` is one of ``values``. Few rows name a
    record, a device or a connection, and each one's index holds those alone
    (``AuditLog.Meta``), which SQLite takes only for a query that leaves the
    blanks out in the index's own words."""

    return models.Q(**{f"{column}__in": list(values)}) & ~models.Q(**{column: ""})


class AuditLog(models.Model):
    """A single record of something a user (or the system) did."""

    class Action(TonedChoices):
        """Each act, in the tone its row's pill takes: what comes is good
        news and what goes is serious, as a change's rows say it."""

        CREATED = "created", Tone.GOOD, "Created"
        UPDATED = "updated", Tone.NEUTRAL, "Updated"
        DELETED = "deleted", Tone.SERIOUS, "Deleted"
        LOGIN = "login", Tone.NEUTRAL, "Login"
        LOGOUT = "logout", Tone.NEUTRAL, "Logout"
        LOGIN_FAILED = "login_failed", Tone.SERIOUS, "Login failed"
        UPLOADED = "uploaded", Tone.GOOD, "Uploaded"
        EXPORTED = "exported", Tone.NEUTRAL, "Exported"
        IMPORTED = "imported", Tone.NEUTRAL, "Imported"
        # A run of work that finished and changed something: its outcome.
        DONE = "done", Tone.GOOD, "Done"
        FAILED = "failed", Tone.SERIOUS, "Failed"
        SETTINGS_CHANGED = "settings_changed", Tone.NEUTRAL, "Settings changed"
        VIEWED = "viewed", Tone.NEUTRAL, "Viewed"
        DENIED = "denied", Tone.SERIOUS, "Denied"
        # HQ looking through a connection: a probe or a routine read.
        OBSERVED = "observed", Tone.NEUTRAL, "Checked"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_events",
    )
    action = models.CharField(max_length=32, choices=Action.choices)
    object_type = models.CharField(max_length=64, blank=True)
    object_id = models.CharField("object ID", max_length=64, blank=True)
    # What a person called the object when the row was written: a record
    # stored by its key by the name it stands for (``register_audit``'s
    # ``named``, ``record_event``'s ``name``); else its own name.
    object_repr = models.CharField(max_length=200, blank=True)
    # Stable application-operation identity. Domain status tables may retain
    # this value without importing or foreign-keying the host audit model, and
    # operators can follow one action across web/API/MCP adapters directly.
    operation_id = models.CharField("operation ID", max_length=128, blank=True, db_index=True)
    # The connection the work went through, by connection_ref, or blank.
    connection = models.CharField(max_length=160, blank=True)
    message = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    # Who acted and through which door, read out of the metadata `record_event`
    # wrote, so a deleted user's rows still say who it was and a read by actor
    # is served from an index. Blank when the metadata names none: a column
    # that may be empty would be added in place, which SQLite refuses for a
    # stored one, where a blank one is added by rebuilding the table.
    actor = models.GeneratedField(
        expression=Coalesce(KeyTextTransform("actor", "metadata"), models.Value("", output_field=models.TextField())),
        output_field=models.CharField(max_length=200),
        db_persist=True,
    )
    interface = models.GeneratedField(
        expression=Coalesce(
            KeyTextTransform("interface", "metadata"), models.Value("", output_field=models.TextField())
        ),
        output_field=models.CharField(max_length=32),
        db_persist=True,
    )
    # The tailnet device an agent's call came from, by Tailscale's stable id
    # (``AgentDevice.node_id``); blank where HQ could not place the call.
    device = models.GeneratedField(
        expression=Coalesce(KeyTextTransform("device", "metadata"), models.Value("", output_field=models.TextField())),
        output_field=models.CharField(max_length=64),
        db_persist=True,
    )
    # The key of the record the row is about (``register_audit``'s
    # ``subject``), so one indexed read is that record's story; blank for a row
    # about no record, and for every row written before rows named one.
    subject = models.GeneratedField(
        expression=Coalesce(KeyTextTransform("subject", "metadata"), models.Value("", output_field=models.TextField())),
        output_field=models.CharField(max_length=200),
        db_persist=True,
    )
    # The operation that started this row's operation (``OperationContext.cause``),
    # so a chain of operations is followed from either end; blank for one that
    # started itself.
    cause = models.GeneratedField(
        expression=Coalesce(KeyTextTransform("cause", "metadata"), models.Value("", output_field=models.TextField())),
        output_field=models.CharField(max_length=128),
        db_persist=True,
    )
    # The chain the row's operation is part of: the trace id of its root
    # operation (``OperationContext.chain``), so a press and every step it set
    # going read as one; a row written before rows named one is its own
    # operation's.
    trace = models.GeneratedField(
        expression=Coalesce(KeyTextTransform("trace", "metadata"), "operation_id"),
        output_field=models.CharField(max_length=128),
        db_persist=True,
    )
    # Defaults to now, and a seed or test may pass the moment it records.
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ("-created_at",)
        # Ascending: SQLite scans an index either way and keeps the rowid as
        # its last key, so read backwards it is a list's newest first with its
        # id tie-break (sqlite.org/queryplanner.html#_sorting_by_index).
        # One of a column most rows leave blank holds the rest (``named_in``).
        indexes = [
            models.Index(fields=("created_at",)),
            models.Index(fields=("object_type", "object_id")),
            models.Index(fields=("action",)),
            models.Index(
                fields=("connection", "created_at"), name="audit_named_connection", condition=~models.Q(connection="")
            ),
            models.Index(fields=("actor", "created_at")),
            models.Index(fields=("device", "created_at"), name="audit_named_device", condition=~models.Q(device="")),
            models.Index(fields=("subject", "created_at"), name="audit_named_subject", condition=~models.Q(subject="")),
            models.Index(fields=("trace", "created_at")),
        ]

    @override
    def __str__(self) -> str:
        who = self.actor_label
        subject = self.object_repr or self.type_label
        target = f" {subject}" if subject else ""
        return f"[{self.created_at:%Y-%m-%d %H:%M}] {who} {self.action}{target}"

    def get_absolute_url(self) -> str:
        return reverse("core:audit_detail", kwargs={"pk": self.pk})

    @property
    def type_label(self) -> str:
        return object_type_label(self.object_type)

    @property
    def actor_label(self) -> str:
        """The operator, else the recorded machine actor, else an unauthenticated source."""

        if (user := self.user) is not None:
            return user.get_username()
        metadata = self.metadata or {}
        if actor := metadata.get("actor"):
            return str(actor)
        if source := metadata.get("source"):
            return str(dotted("unauthenticated", source))
        return "system"


class Pin(models.Model):
    """Something an operator wants to see first.

    Not a field on the thing pinned: a declaration is what HQ asks the
    controller to make true, and stored there a preference about ordering would
    bump the generation and queue a reconcile. A pin is a generic (kind, key)
    pair, so anything that wants the same affordance uses this table.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="pins")
    target_kind = models.CharField(max_length=64)
    target_key = models.CharField(max_length=255)
    # Where the operator wants it, among the others they pinned. Alphabetical
    # is an ordering nobody chose: the whole point of pinning is that these few
    # matter more than the rest, and which of them matters most is the same
    # kind of preference as pinning them at all.
    position = models.IntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("user", "target_kind", "target_key"), name="unique_pin")]
        indexes = [models.Index(fields=("user", "target_kind"))]
        # Position first, then the key, so pins that predate an ordering (all
        # of them share position 0) still come out stable rather than shuffling
        # between requests.
        ordering = ("position", "target_key")

    @override
    def __str__(self) -> str:
        return f"{self.target_key}, pinned by {self.user.get_username()}"


class AgentAccess(models.Model):
    """The operator's switch pausing every agent. One row at pk=1; no row means not paused."""

    paused = models.BooleanField(default=False)
    # Read by nothing: both go in the release after this one.
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    changed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [singleton("agent_access_is_one_row")]

    @override
    def __str__(self) -> str:
        return "agents paused" if self.paused else "agents allowed"


class SectionChoice(models.Model):
    """Whether a menu group's optional sections are on, for everyone. No row means off."""

    section = models.CharField(max_length=40, primary_key=True)
    on = models.BooleanField(default=False)

    @override
    def __str__(self) -> str:
        return f"{self.section} {'on' if self.on else 'off'}"


class AgentSignIn(models.TextChoices):
    """How an agent's token was signed in."""

    # A client-credentials token, its subject the client itself.
    MACHINE = "machine", "As itself"
    # A token a person signed in for (an authorization code or device grant).
    PERSON = "person", "Through an operator's sign-in"


class AgentIdentity(models.Model):
    """One client as one person, or a machine's client alone, that has presented
    a verified token, and its grant as of the latest one.

    The row is the unit HQ answers for (``security.agent_subject``): a rule,
    a block and a device approval are its own, never shared with another
    person who signed the same client in.
    """

    client_id = models.CharField("client ID", max_length=160)
    # The sign-in key (``linked_accounts.sign_in_subject``) of the person whose
    # sign-in its tokens come through; blank for a machine's own token.
    person_key = models.CharField(max_length=64, blank=True, default="")
    interfaces = models.JSONField(default=list)
    granted = models.JSONField(default=list)
    first_seen = models.DateTimeField(default=timezone.now, editable=False)
    last_seen = models.DateTimeField(default=timezone.now)
    # Read by nothing: it goes, with its rule and ``AgentSignIn``, in the release after this one.
    signs_in = models.CharField(max_length=16, choices=AgentSignIn.choices, blank=True, default="")
    # A person's stop on this one client, asked on its every call
    # (``agent_access.refusal``): blocked while ``blocked_at`` is set.
    blocked_at = models.DateTimeField(null=True, blank=True)
    blocked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # The person whose sign-in its latest token came from; none for a machine's own token.
    person = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ("client_id", "person_key")
        constraints = [
            models.UniqueConstraint(
                fields=("client_id", "person_key"), name="agent_identity_one_per_client_and_person"
            ),
            # Whoever set a block, it says when; a person deleted since leaves the block standing.
            Rule(
                condition=models.Q(blocked_by__isnull=True) | models.Q(blocked_at__isnull=False),
                name="agent_identity_block_is_dated",
                violation_error_message="A block needs the time it was set.",
                field="blocked_at",
            ),
            Rule(
                condition=models.Q(signs_in__in=["", *AgentSignIn.values]),
                name="agent_identity_signs_in_a_known_way",
                violation_error_message=f"Must be blank or one of: {', '.join(AgentSignIn.values)}.",
                field="signs_in",
            ),
        ]

    @override
    def __str__(self) -> str:
        return self.client_id if self.person is None else f"{self.client_id} for {self.person.get_username()}"


class AgentDevice(models.Model):
    """A tailnet device one agent's client has called HQ from, for one person.

    Keyed by Tailscale's stable id, which no rename or re-authentication
    changes. A call from it does nothing until it is approved: by its person,
    or at once where its tailnet owner is that person (``agent_devices.observe``).
    """

    identity = models.ForeignKey(AgentIdentity, on_delete=models.CASCADE, related_name="devices")
    # The person whose sign-in the calls came through; none for a machine's
    # own token. Deleting them deletes their approvals with them rather than
    # leaving one standing as a machine's.
    person = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    node_id = models.CharField("node ID", max_length=64)
    # As the tailnet named it at the latest call, for a person to recognize.
    name = models.CharField(max_length=200, blank=True)
    os = models.CharField(max_length=64, blank=True)
    # The tailnet login that owns the device, or blank for a tagged one.
    owner = models.CharField(max_length=200, blank=True)
    first_seen = models.DateTimeField(default=timezone.now, editable=False)
    last_seen = models.DateTimeField(default=timezone.now)
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    blocked_at = models.DateTimeField(null=True, blank=True)
    blocked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        ordering = ("identity", "name", "node_id")
        constraints = [
            models.UniqueConstraint(
                fields=("identity", "person", "node_id"),
                condition=models.Q(person__isnull=False),
                name="unique_agent_device_per_person",
            ),
            # A unique constraint treats every null person as distinct, so a
            # machine's own devices are held unique on their own.
            models.UniqueConstraint(
                fields=("identity", "node_id"),
                condition=models.Q(person__isnull=True),
                name="unique_agent_device_per_machine",
            ),
            Rule(
                condition=models.Q(approved_by__isnull=True) | models.Q(approved_at__isnull=False),
                name="agent_device_approval_is_dated",
                violation_error_message="An approval needs the time it was given.",
                field="approved_at",
            ),
            Rule(
                condition=models.Q(blocked_by__isnull=True) | models.Q(blocked_at__isnull=False),
                name="agent_device_block_is_dated",
                violation_error_message="A block needs the time it was set.",
                field="blocked_at",
            ),
        ]

    @override
    def __str__(self) -> str:
        return f"{self.identity} from {self.name or self.node_id}"


class SessionGrant(models.Model):
    """What a session signed in through the identity provider renews with (``core.oidc``).

    A row of its own, since Django writes a session whole: a request side by
    side with a renewal would put back a refresh token already spent. It goes
    with its session.
    """

    session = models.OneToOneField("sessions.Session", on_delete=models.CASCADE, primary_key=True, related_name="+")
    # Never shown, logged or answered. Good only beside HQ's own client key.
    refresh_token = models.TextField()
    renew_at = models.DateTimeField()
    # When the provider last said the session stands.
    confirmed_at = models.DateTimeField()

    @override
    def __str__(self) -> str:
        return "What a session renews with"


class DismissedNotification(models.Model):
    """A notification a person dismissed: which one, and which revision of it."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    key = models.CharField(max_length=200)
    revision = models.CharField(max_length=16, default="")
    read_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("user", "key"), name="unique_dismissed_notification")]

    @override
    def __str__(self) -> str:
        return f"{self.key}, dismissed by {self.user.get_username()}"


class LinkedAccount(models.Model):
    """An account elsewhere that is a person's (``application.linked_accounts``).

    A tailnet login and a sign-in subject come from a verified ID token, so
    each is what the identity provider asserts. A GitHub account is one GitHub
    itself proved is theirs, so it alone has an ``account_id``.
    """

    class Provider(models.TextChoices):
        GITHUB = "github", "GitHub"
        # The tailnet login a person's provider signs as theirs, where their tailnet
        # and their sign-in name them differently (docs/Security.md).
        TAILNET = "tailscale", "Tailscale"
        # The identity provider's own subject for the person: the one claim that names
        # them and never changes. Kept as a digest of issuer and subject, which fits the
        # column whatever length the provider's subjects are.
        SIGN_IN = "oidc", "single sign-on"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="linked_accounts")
    provider = models.CharField(max_length=40)
    login = models.CharField(max_length=100)
    # The account's own number there, for one its provider proved is theirs: a
    # login can change hands, and this never does.
    account_id = models.CharField("account ID", max_length=40, blank=True, default="", db_default="")
    # What lets HQ act there as the person, sealed to the controller, which
    # alone opens it (``application.github_account``); "" for an account that
    # gives nothing, or whose grant its provider ended.
    grant = models.TextField(blank=True, default="", db_default="")
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("user", "provider"), name="unique_linked_account_per_provider"),
            # One account elsewhere is one person's, so a sign-in subject finds one user.
            # One its provider numbers is told by that number, and its login may be another's old one.
            models.UniqueConstraint(
                fields=("provider", "login"), condition=models.Q(account_id=""), name="unique_linked_account_login"
            ),
            models.UniqueConstraint(
                fields=("provider", "account_id"), condition=~models.Q(account_id=""), name="unique_linked_account_id"
            ),
        ]

    @override
    def __str__(self) -> str:
        return f"{self.user.get_username()}'s {self.Provider(self.provider).label} account"

    @property
    def named(self) -> str:
        """The account as a sentence names it: by its login, but for a sign-in's, which is a digest."""

        label = self.Provider(self.provider).label
        return (
            f"your {label} account" if self.provider == self.Provider.SIGN_IN else f"the {label} account {self.login}"
        )


class PersonRole(models.Model):
    """The role a person holds in HQ, as their identity provider's groups resolved it.

    Written at each sign-in and renewal (``core.oidc``); a person with no row
    holds nothing (``application.roles``), as one whose groups now give no role
    does, whose blank row is newer than any token minted before.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="person_role")
    role = models.CharField(max_length=16, choices=Role.choices, blank=True)
    resolved_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [one_of("role", Role, "person_role_is_a_known_role", blank=True)]

    @override
    def __str__(self) -> str:
        return f"{self.user.get_username()} as {self.get_role_display()}"


class UpstreamReading(models.Model):
    """A value HQ keeps of its own, and when it was true: a heartbeat, or a
    note HQ made of itself (``hq.platform.application.readings``).
    """

    # Room for a kind and a machine's whole key (``ManagedResource.key``).
    key = models.CharField(max_length=255, primary_key=True)
    value = models.JSONField()
    observed_at = models.DateTimeField()

    @override
    def __str__(self) -> str:
        return f"{self.key} as last read"


class Arrival(models.Model):
    """The last request to HQ from one source, how it came, and how many came
    in its window (``hq.platform.application.arrivals``). It has no field for
    anything else a request carries: no path, query, header value, body or
    user agent.
    """

    # The key of the tailnet device it came from, else its address.
    source = models.CharField(max_length=255, primary_key=True)
    # The address HQ judged the caller by.
    address = models.CharField(max_length=64)
    # tailnet, network, loopback, opaque or elsewhere: ``connection.Channel.id``.
    channel = models.CharField(max_length=16)
    # direct, relayed or negotiating, as the tailnet reading said at the time.
    carried = models.CharField(max_length=16, blank=True)
    # The trusted proxy's address when one forwarded the request.
    forwarded_by = models.CharField(max_length=64, blank=True)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    # Requests counted since ``window_start``.
    count = models.PositiveIntegerField()
    window_start = models.DateTimeField()

    @override
    def __str__(self) -> str:
        return f"{self.source} as it last reached HQ"


class IdempotencyRecord(models.Model):
    """A command's retry key and the answer it was given, so a retry replays it across restarts.

    Every transport keeps one (``hq.platform.application.idempotency``), a
    browser's command and an agent's alike, so it is platform state rather
    than the machine API's.
    """

    actor = models.CharField(max_length=255)
    # The hash of ``actor``, which answers a key kept while ``actor`` was cut
    # to its first 255 characters. It goes in the release after this one, its
    # rule moving to ``actor``.
    actor_sha256 = models.CharField(max_length=64)
    key = models.CharField(max_length=128)
    request_sha256 = models.CharField(max_length=64)
    response = models.JSONField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        # The name hq_api's 0001 migration creates it under, so no migration renames the table.
        db_table = "hq_api_idempotencyrecord"
        constraints = [
            models.UniqueConstraint(
                fields=("actor_sha256", "key"),
                name="unique_api_idempotency_key_per_actor",
            )
        ]
        ordering = ("-created_at",)

    @override
    def __str__(self) -> str:
        return f"A retry key of {self.actor}"


# The most of an error's message kept; its traceback holds it whole.
_MESSAGE_CHARS = 2000


def exception_class(exception: str) -> str:
    """An exception by its class alone, as a row names it; its page says the module."""

    return exception.rpartition(".")[2]


class ServerError(models.Model):
    """One unhandled error HQ logged while serving a request, kept so the request id its 500 page
    prints reads the error in HQ (``core.server_errors``). Never a frame's locals."""

    # What its page is addressed by: a request's first error goes by the
    # request's id, so the id a 500 page prints opens it.
    error_id = models.CharField("error ID", max_length=64, unique=True)
    request_id = models.CharField("request ID", max_length=64, db_index=True)
    occurred_at = models.DateTimeField(default=timezone.now)
    method = models.CharField(max_length=16, blank=True)
    # The path alone: a query string can carry what the caller sent.
    path = models.CharField(max_length=512, blank=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # The agent or door the request was bound to, where it names one (``attribution.bound``).
    actor = models.CharField(max_length=200, blank=True)
    interface = models.CharField(max_length=32, blank=True)
    exception = models.CharField(max_length=255)
    message = models.TextField(blank=True)
    traceback = models.TextField()

    class Meta:
        ordering = ("-occurred_at", "-pk")
        # One row per failure of a request: the same one logged again is retold.
        constraints = (
            models.UniqueConstraint(fields=("request_id", "exception", "message"), name="core_server_error_once"),
        )

    @override
    def __str__(self) -> str:
        return f"{self.exception} at {self.path or 'HQ'}"

    def get_absolute_url(self) -> str:
        return reverse("errors:detail", args=[self.error_id])

    @classmethod
    def told(cls, exc: BaseException) -> dict[str, str]:
        """What tells ``exc`` apart from a request's other errors: its class and what it said."""

        kind = type(exc)
        named = kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"
        return {
            "exception": named[-longest(cls, "exception") :],
            "message": Truncator(str(log_lines.logged_failure(exc))).chars(_MESSAGE_CHARS),
        }

    @classmethod
    def kept(cls, exc: BaseException) -> ServerError:
        """``exc`` as this request keeps it, or unsaved where it keeps none."""

        said, request_id = cls.told(exc), trace_id()
        found = None
        if request_id != NO_TRACE:
            # The failure may be the database's, which then keeps nothing.
            with contextlib.suppress(DatabaseError):
                found = cls.objects.filter(request_id=request_id, **said).first()
        return found if found is not None else cls(**said)

    @property
    def said(self) -> str:
        """What was raised, by its class alone, and what it said."""

        short = exception_class(self.exception)
        return f"{short}: {self.message}" if self.message else short


class Revision(models.Model):
    """How many times one table has been written.

    The database keeps the count: a trigger on each table moves its row inside
    the writing statement's own transaction (``hq.platform.core.revisions``), so
    a count can never disagree with the rows it counts.
    """

    name = models.CharField(max_length=160, primary_key=True)
    value = models.PositiveBigIntegerField(default=0)

    @override
    def __str__(self) -> str:
        return f"{self.name}, written {self.value} times"


class Appearance(models.Model):
    """How one person wants HQ drawn. No row means follow the operating system.

    Kept on the person rather than in the session, because a session ends every
    twelve hours and a choice of theme should not quietly revert with it.
    """

    class Theme(models.TextChoices):
        SYSTEM = "system", "System"
        LIGHT = "light", "Light"
        DARK = "dark", "Dark"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="appearance")
    theme = models.CharField(max_length=8, choices=Theme.choices, default=Theme.SYSTEM)
    # Read by nothing: it goes in the release after this one.
    changed_at = models.DateTimeField(default=timezone.now)

    @override
    def __str__(self) -> str:
        return f"{self.user.get_username()}'s theme"


class Avatar(models.Model):
    """A person's picture, as their identity provider last gave it.

    Kept here rather than loaded from the provider by the browser. A page that
    drew it from there would need the content policy opened to another origin,
    would show nothing whenever sign-on was unreachable, and would tell the
    provider every time somebody looked at a page.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="avatar")
    content_type = models.CharField(max_length=32)
    image = models.BinaryField()
    # What a page puts in the image's address, so a new picture is a new address
    # and the old one can be cached for as long as a browser likes.
    digest = models.CharField(max_length=64, editable=False)
    source = models.CharField(max_length=500)
    fetched_at = models.DateTimeField(default=timezone.now)

    @override
    def __str__(self) -> str:
        return f"{self.user.get_username()}'s picture"


class ReleaseSnapshot(models.Model):
    """What HQ kept of a release of it, by the release's commit: each of its
    ended deployments, and what HQ read of itself once it went live. What
    both were taken from is replaced on every read
    (``hq.platform.application.release_snapshots``)."""

    commit = models.CharField(max_length=40, primary_key=True)
    taken_at = models.DateTimeField(default=timezone.now)
    readings = StoredJSONField(default=dict, load="hq.platform.application.release_snapshots.loaded")
    deployments = StoredJSONField(
        default=list, blank=True, load="hq.platform.application.release_snapshots.deployments"
    )
    # With a default of the database's own, so the release before writes a row without naming it.
    unsettled = StoredJSONField(
        default=dict,
        db_default=models.Value({}, models.JSONField()),
        blank=True,
        load="hq.platform.application.release_snapshots.unsettled",
    )

    class Meta:
        ordering = ("-taken_at",)
        constraints = [
            Rule(
                condition=models.Q(Exact(Length("commit"), 40)),
                name="release_snapshot_names_a_commit",
                violation_error_message="A release is named by its whole commit id, 40 characters.",
                field="commit",
            )
        ]

    @override
    def __str__(self) -> str:
        return f"Release snapshot {short_commit(self.commit)}"
