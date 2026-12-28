"""Every table of core, as its first 55 migrations left it.

What those moved or dropped were rows of an older release, which a new database has none of.
"""

import django.db.models.deletion
import django.db.models.fields.json
import django.db.models.functions.comparison
import django.db.models.functions.text
import django.db.models.lookups
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

import hq_sdk.rules


class Migration(migrations.Migration):
    # hq_api made the retry keys' table and handed it over, so its two are replaced here too.
    replaces = [
        ("hq_api", "0001_initial"),
        ("hq_api", "0002_idempotency_record_is_cores"),
        ("core", "0001_initial"),
        ("core", "0002_auditlog_operation_id"),
        ("core", "0003_pin"),
        ("core", "0004_alter_pin_options_pin_position"),
        ("core", "0005_agent_access"),
        ("core", "0006_audit_denied_action"),
        ("core", "0007_agent_identity"),
        ("core", "0008_action_item_read"),
        ("core", "0009_upstream_reading"),
        ("core", "0010_action_item_read_by_identity"),
        ("core", "0011_audit_connection"),
        ("core", "0012_linked_account"),
        ("core", "0013_appearance"),
        ("core", "0014_avatar"),
        ("core", "0015_revision"),
        ("core", "0016_rules"),
        ("core", "0017_forget_the_admin"),
        ("core", "0018_forget_the_contact_copy"),
        ("core", "0019_agent_block"),
        ("core", "0020_agent_block_is_dated"),
        ("core", "0021_own_device"),
        ("core", "0022_agent_sign_in"),
        ("core", "0023_agent_signs_in_a_known_way"),
        ("core", "0024_person_role"),
        ("core", "0025_existing_people_operate"),
        ("core", "0026_agent_identity_person"),
        ("core", "0027_linked_account_login_is_one_persons"),
        ("core", "0028_idempotency_record"),
        ("core", "0029_audit_actor_and_interface"),
        ("core", "0030_audit_done_action"),
        ("core", "0031_idempotency_record_drop_status_code"),
        ("core", "0032_agent_devices"),
        ("core", "0033_agent_identity_per_person"),
        ("core", "0034_agent_identity_one_per_client_and_person"),
        ("core", "0035_acronym_names"),
        ("core", "0036_audit_checked_label"),
        ("core", "0037_audit_subject_and_cause"),
        ("core", "0038_dated_rule_messages"),
        ("core", "0039_a_reading_key_holds_a_machine_key"),
        ("core", "0040_agent_sign_in_words"),
        ("core", "0041_server_error"),
        ("core", "0042_audit_trace"),
        ("core", "0043_readings_are_observations"),
        ("core", "0044_release_snapshot"),
        ("core", "0045_release_measurements"),
        ("core", "0046_audit_rows_name_their_records"),
        ("core", "0047_server_error_per_failure"),
        ("core", "0048_delete_owndevice"),
        ("core", "0049_audit_indexes_read_both_ways"),
        ("core", "0050_audit_leaves_hqs_own_fields_out"),
        ("core", "0051_session_grant"),
        ("core", "0052_release_deployments"),
        ("core", "0053_audit_indexes_hold_what_rows_name"),
        ("core", "0054_unsettled_pages"),
        ("core", "0055_an_arrival_is_a_row"),
    ]

    initial = True

    dependencies = [
        ("sessions", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionItemRead",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("read_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="+", to=settings.AUTH_USER_MODEL
                    ),
                ),
                ("revision", models.CharField(default="", max_length=16)),
                ("key", models.CharField(max_length=200)),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("user", "key"), name="unique_action_item_read")],
            },
        ),
        migrations.CreateModel(
            name="AgentAccess",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("paused", models.BooleanField(default=False)),
                ("changed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "changed_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(("id", 1)),
                        name="agent_access_is_one_row",
                        violation_error_message="There is one of these, with id 1.",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="AgentIdentity",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("client_id", models.CharField(max_length=160, verbose_name="client ID")),
                ("interfaces", models.JSONField(default=list)),
                ("granted", models.JSONField(default=list)),
                ("first_seen", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("last_seen", models.DateTimeField(default=django.utils.timezone.now)),
                ("blocked_at", models.DateTimeField(blank=True, null=True)),
                (
                    "blocked_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "signs_in",
                    models.CharField(
                        blank=True,
                        choices=[("machine", "As itself"), ("person", "Through an operator's sign-in")],
                        default="",
                        max_length=16,
                    ),
                ),
                (
                    "person",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                ("person_key", models.CharField(blank=True, default="", max_length=64)),
            ],
            options={
                "ordering": ("client_id", "person_key"),
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            ("blocked_by__isnull", True), ("blocked_at__isnull", False), _connector="OR"
                        ),
                        field="blocked_at",
                        name="agent_identity_block_is_dated",
                        violation_error_message="A block needs the time it was set.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("signs_in__in", ["", "machine", "person"])),
                        field="signs_in",
                        name="agent_identity_signs_in_a_known_way",
                        violation_error_message="Must be blank or one of: machine, person.",
                    ),
                    models.UniqueConstraint(
                        fields=("client_id", "person_key"), name="agent_identity_one_per_client_and_person"
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="Appearance",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "theme",
                    models.CharField(
                        choices=[("system", "System"), ("light", "Light"), ("dark", "Dark")],
                        default="system",
                        max_length=8,
                    ),
                ),
                ("changed_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="appearance",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="Arrival",
            fields=[
                ("source", models.CharField(max_length=255, primary_key=True, serialize=False)),
                ("address", models.CharField(max_length=64)),
                ("channel", models.CharField(max_length=16)),
                ("carried", models.CharField(blank=True, max_length=16)),
                ("forwarded_by", models.CharField(blank=True, max_length=64)),
                ("first_seen", models.DateTimeField()),
                ("last_seen", models.DateTimeField()),
                ("count", models.PositiveIntegerField()),
                ("window_start", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="AuditLog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "action",
                    models.CharField(
                        choices=[
                            ("created", "Created"),
                            ("updated", "Updated"),
                            ("deleted", "Deleted"),
                            ("login", "Login"),
                            ("logout", "Logout"),
                            ("login_failed", "Login failed"),
                            ("uploaded", "Uploaded"),
                            ("exported", "Exported"),
                            ("imported", "Imported"),
                            ("done", "Done"),
                            ("failed", "Failed"),
                            ("settings_changed", "Settings changed"),
                            ("viewed", "Viewed"),
                            ("denied", "Denied"),
                            ("observed", "Checked"),
                        ],
                        max_length=32,
                    ),
                ),
                ("object_type", models.CharField(blank=True, max_length=64)),
                ("object_id", models.CharField(blank=True, max_length=64, verbose_name="object ID")),
                ("object_repr", models.CharField(blank=True, max_length=200)),
                ("message", models.TextField(blank=True)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="audit_events",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "operation_id",
                    models.CharField(blank=True, db_index=True, max_length=128, verbose_name="operation ID"),
                ),
                ("connection", models.CharField(blank=True, max_length=160)),
                (
                    "actor",
                    models.GeneratedField(
                        db_persist=True,
                        expression=django.db.models.functions.comparison.Coalesce(
                            django.db.models.fields.json.KeyTextTransform("actor", "metadata"),
                            models.Value("", output_field=models.TextField()),
                        ),
                        output_field=models.CharField(max_length=200),
                    ),
                ),
                (
                    "interface",
                    models.GeneratedField(
                        db_persist=True,
                        expression=django.db.models.functions.comparison.Coalesce(
                            django.db.models.fields.json.KeyTextTransform("interface", "metadata"),
                            models.Value("", output_field=models.TextField()),
                        ),
                        output_field=models.CharField(max_length=32),
                    ),
                ),
                (
                    "device",
                    models.GeneratedField(
                        db_persist=True,
                        expression=django.db.models.functions.comparison.Coalesce(
                            django.db.models.fields.json.KeyTextTransform("device", "metadata"),
                            models.Value("", output_field=models.TextField()),
                        ),
                        output_field=models.CharField(max_length=64),
                    ),
                ),
                (
                    "cause",
                    models.GeneratedField(
                        db_persist=True,
                        expression=django.db.models.functions.comparison.Coalesce(
                            django.db.models.fields.json.KeyTextTransform("cause", "metadata"),
                            models.Value("", output_field=models.TextField()),
                        ),
                        output_field=models.CharField(max_length=128),
                    ),
                ),
                (
                    "subject",
                    models.GeneratedField(
                        db_persist=True,
                        expression=django.db.models.functions.comparison.Coalesce(
                            django.db.models.fields.json.KeyTextTransform("subject", "metadata"),
                            models.Value("", output_field=models.TextField()),
                        ),
                        output_field=models.CharField(max_length=200),
                    ),
                ),
                (
                    "trace",
                    models.GeneratedField(
                        db_persist=True,
                        expression=django.db.models.functions.comparison.Coalesce(
                            django.db.models.fields.json.KeyTextTransform("trace", "metadata"), "operation_id"
                        ),
                        output_field=models.CharField(max_length=128),
                    ),
                ),
            ],
            options={
                "ordering": ("-created_at",),
                "indexes": [
                    models.Index(fields=["object_type", "object_id"], name="core_auditl_object__42e4a9_idx"),
                    models.Index(fields=["action"], name="core_auditl_action_d9fb24_idx"),
                    models.Index(fields=["trace", "created_at"], name="core_auditl_trace_045b56_idx"),
                    models.Index(fields=["created_at"], name="core_auditl_created_dc23ea_idx"),
                    models.Index(fields=["actor", "created_at"], name="core_auditl_actor_ddaabd_idx"),
                    models.Index(
                        condition=models.Q(("connection", ""), _negated=True),
                        fields=["connection", "created_at"],
                        name="audit_named_connection",
                    ),
                    models.Index(
                        condition=models.Q(("device", ""), _negated=True),
                        fields=["device", "created_at"],
                        name="audit_named_device",
                    ),
                    models.Index(
                        condition=models.Q(("subject", ""), _negated=True),
                        fields=["subject", "created_at"],
                        name="audit_named_subject",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="Avatar",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("content_type", models.CharField(max_length=32)),
                ("image", models.BinaryField()),
                ("digest", models.CharField(editable=False, max_length=64)),
                ("source", models.CharField(max_length=500)),
                ("fetched_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE, related_name="avatar", to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="IdempotencyRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("actor", models.CharField(max_length=255)),
                ("actor_sha256", models.CharField(max_length=64)),
                ("key", models.CharField(max_length=128)),
                ("request_sha256", models.CharField(max_length=64)),
                ("response", models.JSONField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField(db_index=True)),
            ],
            options={
                "db_table": "hq_api_idempotencyrecord",
                "ordering": ("-created_at",),
                "constraints": [
                    models.UniqueConstraint(fields=("actor_sha256", "key"), name="unique_api_idempotency_key_per_actor")
                ],
            },
        ),
        migrations.CreateModel(
            name="LinkedAccount",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("provider", models.CharField(max_length=40)),
                ("login", models.CharField(max_length=100)),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="linked_accounts",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("user", "provider"), name="unique_linked_account_per_provider"),
                    models.UniqueConstraint(fields=("provider", "login"), name="unique_linked_account_login"),
                ],
            },
        ),
        migrations.CreateModel(
            name="PersonRole",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("role", models.CharField(choices=[("viewer", "Viewer"), ("operator", "Operator")], max_length=16)),
                ("resolved_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="person_role",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(("role__in", ["viewer", "operator"])),
                        field="role",
                        name="person_role_is_a_known_role",
                        violation_error_message="Must be one of: viewer, operator.",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="Pin",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("target_kind", models.CharField(max_length=64)),
                ("target_key", models.CharField(max_length=255)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="pins", to=settings.AUTH_USER_MODEL
                    ),
                ),
                ("position", models.IntegerField(default=0)),
            ],
            options={
                "ordering": ("position", "target_key"),
                "indexes": [models.Index(fields=["user", "target_kind"], name="core_pin_user_id_a7fbef_idx")],
                "constraints": [
                    models.UniqueConstraint(fields=("user", "target_kind", "target_key"), name="unique_pin")
                ],
            },
        ),
        migrations.CreateModel(
            name="ReleaseSnapshot",
            fields=[
                ("commit", models.CharField(max_length=40, primary_key=True, serialize=False)),
                ("taken_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("readings", models.JSONField(default=dict)),
                ("deployments", models.JSONField(blank=True, default=list)),
                (
                    "unsettled",
                    models.JSONField(blank=True, db_default=models.Value({}, models.JSONField()), default=dict),
                ),
            ],
            options={
                "ordering": ("-taken_at",),
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            django.db.models.lookups.Exact(django.db.models.functions.text.Length("commit"), 40)
                        ),
                        field="commit",
                        name="release_snapshot_names_a_commit",
                        violation_error_message="A release is named by its whole commit id, 40 characters.",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="Revision",
            fields=[
                ("name", models.CharField(max_length=160, primary_key=True, serialize=False)),
                ("value", models.PositiveBigIntegerField(default=0)),
            ],
        ),
        migrations.CreateModel(
            name="ServerError",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("request_id", models.CharField(db_index=True, max_length=64, verbose_name="request ID")),
                ("occurred_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("method", models.CharField(blank=True, max_length=16)),
                ("path", models.CharField(blank=True, max_length=512)),
                ("actor", models.CharField(blank=True, max_length=200)),
                ("interface", models.CharField(blank=True, max_length=32)),
                ("exception", models.CharField(max_length=255)),
                ("message", models.TextField(blank=True)),
                ("traceback", models.TextField()),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                ("error_id", models.CharField(max_length=64, unique=True, verbose_name="error ID")),
            ],
            options={
                "ordering": ("-occurred_at", "-pk"),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("request_id", "exception", "message"), name="core_server_error_once"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="SessionGrant",
            fields=[
                (
                    "session",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="+",
                        serialize=False,
                        to="sessions.session",
                    ),
                ),
                ("refresh_token", models.TextField()),
                ("renew_at", models.DateTimeField()),
                ("confirmed_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="UpstreamReading",
            fields=[
                ("value", models.JSONField()),
                ("observed_at", models.DateTimeField()),
                ("key", models.CharField(max_length=255, primary_key=True, serialize=False)),
            ],
        ),
        migrations.CreateModel(
            name="AgentDevice",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("node_id", models.CharField(max_length=64, verbose_name="node ID")),
                ("name", models.CharField(blank=True, max_length=200)),
                ("os", models.CharField(blank=True, max_length=64)),
                ("owner", models.CharField(blank=True, max_length=200)),
                ("first_seen", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("last_seen", models.DateTimeField(default=django.utils.timezone.now)),
                ("approved_at", models.DateTimeField(blank=True, null=True)),
                ("blocked_at", models.DateTimeField(blank=True, null=True)),
                (
                    "approved_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "blocked_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "identity",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name="devices", to="core.agentidentity"
                    ),
                ),
                (
                    "person",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ("identity", "name", "node_id"),
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("person__isnull", False)),
                        fields=("identity", "person", "node_id"),
                        name="unique_agent_device_per_person",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("person__isnull", True)),
                        fields=("identity", "node_id"),
                        name="unique_agent_device_per_machine",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            ("approved_by__isnull", True), ("approved_at__isnull", False), _connector="OR"
                        ),
                        field="approved_at",
                        name="agent_device_approval_is_dated",
                        violation_error_message="An approval needs the time it was given.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            ("blocked_by__isnull", True), ("blocked_at__isnull", False), _connector="OR"
                        ),
                        field="blocked_at",
                        name="agent_device_block_is_dated",
                        violation_error_message="A block needs the time it was set.",
                    ),
                ],
            },
        ),
    ]
