"""Every table of the control plane, as its first 140 migrations left it, each after the tables it refers to.

What those moved or dropped were rows of an older release, which a new database has none of.
"""

import uuid

import django.db.models.deletion
import django.db.models.fields.json
import django.db.models.functions.comparison
import django.db.models.functions.text
import django.db.models.lookups
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

import hq.domains.control_plane.models
import hq.domains.control_plane.provider_inventory
import hq.platform.core.attribution
import hq_sdk.rules


class Migration(migrations.Migration):
    replaces = [
        ("control_plane", "0001_initial"),
        ("control_plane", "0002_operation_leases_and_active_constraint"),
        ("control_plane", "0003_topologysnapshot"),
        ("control_plane", "0004_managedresource_declaration_source"),
        ("control_plane", "0005_managedresource_desired_fingerprint"),
        ("control_plane", "0006_hq_owns_managed_resources"),
        ("control_plane", "0007_provider_inventory"),
        ("control_plane", "0008_certificate_material"),
        ("control_plane", "0009_certificate_material_domains"),
        ("control_plane", "0010_providerconnection"),
        ("control_plane", "0011_alter_operationrequest_action"),
        ("control_plane", "0012_hq_owns_the_topology"),
        ("control_plane", "0013_addressreading"),
        ("control_plane", "0014_alter_operationrequest_action"),
        ("control_plane", "0015_tailnet_device_keys_say_what_they_are"),
        ("control_plane", "0016_machines_stop_authoring_the_tailnet_reading"),
        ("control_plane", "0017_dashboard_observations"),
        ("control_plane", "0018_dashboard_supports_multiple_machines"),
        ("control_plane", "0019_a_change_a_credential_asks_for_waits_for_a_person"),
        ("control_plane", "0020_providerconnection_failing_steps"),
        ("control_plane", "0021_capability_rule"),
        ("control_plane", "0022_machine_telemetry_is_a_reading"),
        ("control_plane", "0023_provider_inventory_connected"),
        ("control_plane", "0024_provider_inventory_refusal"),
        ("control_plane", "0025_connection_manages"),
        ("control_plane", "0026_not_managed"),
        ("control_plane", "0027_connection_credential_store"),
        ("control_plane", "0028_connection_reported_at"),
        ("control_plane", "0029_connection_failure"),
        ("control_plane", "0030_inventory_refused_parts"),
        ("control_plane", "0031_read_request"),
        ("control_plane", "0032_rules"),
        ("control_plane", "0033_derived_references"),
        ("control_plane", "0034_connection_unreported_at"),
        ("control_plane", "0035_operation_words"),
        ("control_plane", "0036_choices_read_on_first_use"),
        ("control_plane", "0037_sealed_secrets"),
        ("control_plane", "0038_approval_key_names_its_asker"),
        ("control_plane", "0039_capability_names_follow_the_pattern"),
        ("control_plane", "0040_contact_submission_list_retired"),
        ("control_plane", "0041_refused_report"),
        ("control_plane", "0042_reconcile_label"),
        ("control_plane", "0043_inventory_read_moment_only_answered"),
        ("control_plane", "0044_capability_rule_per_agent"),
        ("control_plane", "0045_approval_and_operation_record_the_device"),
        ("control_plane", "0046_approval_records_the_person"),
        ("control_plane", "0047_capability_rule_subject_names_a_person"),
        ("control_plane", "0048_one_pending_approval_per_asker_and_person"),
        ("control_plane", "0049_rules_follow_each_person_row"),
        ("control_plane", "0050_acronym_names"),
        ("control_plane", "0051_operation_records_the_person"),
        ("control_plane", "0052_operation_runs_a_procedure"),
        ("control_plane", "0053_operation_names_its_claim_attempt"),
        ("control_plane", "0054_a_run_names_its_hosts"),
        ("control_plane", "0055_a_refresh_proposes_procedures"),
        ("control_plane", "0056_a_person_adopts_the_procedures"),
        ("control_plane", "0057_a_scan_says_what_the_worker_reaches"),
        ("control_plane", "0058_an_approval_state_reads_as_a_state"),
        ("control_plane", "0059_an_asker_withdraws_its_request"),
        ("control_plane", "0060_a_person_rejects_a_scan"),
        ("control_plane", "0061_each_playbook_is_adopted_on_its_own"),
        ("control_plane", "0062_weather_is_an_upstream_reading"),
        ("control_plane", "0063_an_address_reading_is_an_upstream_reading"),
        ("control_plane", "0064_who_asked_for_an_operation_is_its_audit_event"),
        ("control_plane", "0065_a_rule_is_called_as_the_policy_page_calls_it"),
        ("control_plane", "0066_an_operation_always_names_its_person"),
        ("control_plane", "0067_decisions_read_from_audit"),
        ("control_plane", "0068_a_panel_refresh_says_who_waits"),
        ("control_plane", "0069_a_pull_request_can_be_merged"),
        ("control_plane", "0070_adopted_procedures_drop_compose_updates"),
        ("control_plane", "0071_queued_work_carries_its_chain"),
        ("control_plane", "0072_read_requests_carry_their_chain"),
        ("control_plane", "0073_inbound_events"),
        ("control_plane", "0074_a_scan_names_its_repository"),
        ("control_plane", "0075_digests_name_their_main_modules"),
        ("control_plane", "0076_proxy_hosts_hold_their_body_limit"),
        ("control_plane", "0077_unit_lifecycle_actions"),
        ("control_plane", "0078_read_requests_name_their_subject"),
        ("control_plane", "0079_inbound_events_hold_their_fact"),
        ("control_plane", "0080_run_events_list_their_warnings"),
        ("control_plane", "0081_runs_hold_their_outcome"),
        ("control_plane", "0082_inventory_keeps_the_cause_apart"),
        ("control_plane", "0083_swept_status_is_what_its_sweep_read"),
        ("control_plane", "0084_reads_are_judged_by_when_they_were_read"),
        ("control_plane", "0085_adopted_procedures_drop_settled_by"),
        ("control_plane", "0086_dashboard_boxes_retired"),
        ("control_plane", "0087_held_runs_are_not_read"),
        ("control_plane", "0088_rehearsal_read_again"),
        ("control_plane", "0089_operations_are_filed_under_their_workflows"),
        ("control_plane", "0090_inbound_event_traceparent"),
        ("control_plane", "0091_a_try_of_the_logins_is_its_own_action"),
        ("control_plane", "0092_cancelled_is_its_own_state"),
        ("control_plane", "0093_an_operation_outlives_its_record"),
        ("control_plane", "0094_every_refused_part_says_its_detail"),
        ("control_plane", "0095_a_run_keeps_each_machine_s_preview"),
        ("control_plane", "0096_an_operation_keys_its_approval"),
        ("control_plane", "0097_a_fact_is_stored_apart_from_its_event"),
        ("control_plane", "0098_pocket_id_s_api_is_written_by_its_manager_client"),
        ("control_plane", "0099_a_reported_status_lists_nothing_as_empty"),
        ("control_plane", "0100_pocket_id_s_addresses_end_without_a_slash"),
        ("control_plane", "0101_a_pocket_id_secret_says_when_it_was_made"),
        ("control_plane", "0102_a_domain_is_served_by_the_connection_that_reads_it"),
        ("control_plane", "0103_an_event_may_come_from_the_host_s_own_worker"),
        ("control_plane", "0104_a_compose_edit_can_be_proposed"),
        ("control_plane", "0105_a_rehearsal_runs_no_setup_check"),
        ("control_plane", "0106_runs_are_read_newest_first_by_index"),
        ("control_plane", "0107_what_was_told_is_read_by_subject"),
        ("control_plane", "0108_a_connection_of_a_retired_provider_is_dropped"),
        ("control_plane", "0109_a_commit_is_named_by_its_author"),
        ("control_plane", "0110_the_webhook_reading_is_read_again"),
        ("control_plane", "0111_a_held_request_is_filed_under_its_workflow"),
        ("control_plane", "0112_audit_leaves_hqs_own_fields_out"),
        ("control_plane", "0113_a_deploy_environment_says_its_branches_in_a_word"),
        ("control_plane", "0114_a_workflow_instance_is_a_row"),
        ("control_plane", "0115_a_run_keeps_the_name_it_was_asked_under"),
        ("control_plane", "0116_a_certificates_status_is_what_an_apply_reported"),
        ("control_plane", "0117_what_a_step_hands_on_is_its_instances"),
        ("control_plane", "0118_a_held_request_keeps_the_keys_it_was_asked_under"),
        ("control_plane", "0119_what_a_read_left_is_hqs_own"),
        ("control_plane", "0120_a_request_waiting_needs_approval"),
        ("control_plane", "0121_work_hq_asked_for_that_changed_nothing_is_routine"),
        ("control_plane", "0122_a_tailnet_device_is_told_apart_by_its_id"),
        ("control_plane", "0123_a_reading_says_when_it_is_next_due"),
        ("control_plane", "0124_a_swept_reading_says_when_it_is_next_due"),
        ("control_plane", "0125_runs_of_one_playbook_wait_side_by_side"),
        ("control_plane", "0126_a_run_holds_the_machines_it_delegates_to"),
        ("control_plane", "0127_an_open_workflow_is_named_live"),
        ("control_plane", "0128_a_read_hq_asked_itself"),
        ("control_plane", "0129_a_run_is_found_by_the_workflow_it_is_a_step_of"),
        ("control_plane", "0130_a_delivery_follows_the_pin_on_main"),
        ("control_plane", "0131_a_claims_lease_is_a_row_of_its_own"),
        ("control_plane", "0132_a_read_asked_for_is_its_row"),
        ("control_plane", "0133_a_previewed_playbook_binds_what_the_worker_reads"),
        ("control_plane", "0134_a_site_is_published"),
        ("control_plane", "0135_caddy_alone_serves_hqs_names"),
        ("control_plane", "0136_an_ended_workflow_says_how"),
        ("control_plane", "0137_a_container_says_only_what_nothing_reads"),
        ("control_plane", "0138_one_declaration_holds_a_record"),
        ("control_plane", "0139_a_rewrite_is_its_name_and_family"),
        ("control_plane", "0140_a_firewalls_path_is_saved"),
    ]

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="WorkflowInstance",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("workflow", models.CharField(max_length=64)),
                ("key", models.CharField(max_length=253)),
                ("title", models.TextField(blank=True)),
                ("asked_by", models.CharField(blank=True, max_length=200)),
                ("finding", models.CharField(blank=True, max_length=300)),
                ("carries", models.JSONField(blank=True, default=dict)),
                ("opened_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
                ("steps", models.JSONField(blank=True, default=list)),
                (
                    "ended_as",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("done", "Done"),
                            ("failed", "Failed"),
                            ("lost", "Stopped early"),
                            ("cancelled", "Cancelled"),
                            ("superseded", "Superseded"),
                        ],
                        editable=False,
                        max_length=16,
                        null=True,
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(fields=["workflow", "key", "opened_at"], name="wf_instance_by_key"),
                    models.Index(fields=["ended_at"], name="wf_instance_by_end"),
                    models.Index(
                        models.ExpressionWrapper(
                            models.Q(("ended_at__isnull", True)), output_field=models.BooleanField()
                        ),
                        models.F("opened_at"),
                        models.F("id"),
                        name="wf_instance_open_first",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("ended_at__isnull", True)),
                        fields=("workflow", "key"),
                        name="one_open_instance_per_workflow_and_key",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("ended_at__isnull", False), ("steps", []), _connector="OR"),
                        field="steps",
                        name="open_instance_keeps_no_steps",
                        violation_error_message="An open instance's steps are read live, never stored.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            models.Q(("ended_as__isnull", True), ("ended_at__isnull", True)),
                            models.Q(("ended_as__isnull", False), ("ended_at__isnull", False)),
                            _connector="OR",
                        ),
                        field="ended_as",
                        name="ended_instance_says_how",
                        violation_error_message="An instance says how it ended once it has, never before.",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="CapabilityRule",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("capability", models.CharField(max_length=64)),
                (
                    "rule",
                    models.CharField(
                        choices=[("allow", "On"), ("approve", "Ask me first"), ("deny", "Off")], max_length=16
                    ),
                ),
                ("changed_at", models.DateTimeField(default=django.utils.timezone.now)),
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
                ("subject", models.CharField(max_length=255)),
            ],
            options={
                "ordering": ("subject", "capability"),
                "constraints": [
                    models.UniqueConstraint(fields=("subject", "capability"), name="unique_capability_rule")
                ],
            },
        ),
        migrations.CreateModel(
            name="DashboardConfiguration",
            fields=[
                (
                    "id",
                    models.PositiveSmallIntegerField(
                        default=1, editable=False, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("infrastructure_label", models.CharField(default="Homelab", max_length=40)),
                ("weather_point", models.CharField(blank=True, max_length=64)),
                ("weather_label", models.CharField(default="Weather", max_length=40)),
            ],
            options={
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(("id", 1)),
                        name="dashboard_configuration_is_one_row",
                        violation_error_message="There is one of these, with id 1.",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ManagedResource",
            fields=[
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("key", models.SlugField(max_length=180, unique=True)),
                ("kind", models.CharField(max_length=64)),
                ("spec", models.JSONField(default=dict)),
                ("enabled", models.BooleanField(default=True)),
                ("generation", models.PositiveIntegerField(default=1, editable=False)),
                ("observed_generation", models.PositiveIntegerField(default=0, editable=False)),
                ("status", models.JSONField(blank=True, default=dict, editable=False)),
                ("conditions", models.JSONField(blank=True, default=list, editable=False)),
                ("last_observed_at", models.DateTimeField(blank=True, editable=False, null=True)),
                ("desired_fingerprint", models.CharField(blank=True, default="", editable=False, max_length=64)),
                (
                    "connection_ref",
                    models.GeneratedField(
                        db_persist=True,
                        expression=django.db.models.functions.text.Trim(
                            django.db.models.functions.comparison.Coalesce(
                                django.db.models.functions.comparison.NullIf(
                                    django.db.models.fields.json.KeyTextTransform("connection_ref", "spec"),
                                    models.Value("null"),
                                ),
                                models.Value(""),
                                output_field=models.TextField(),
                            )
                        ),
                        output_field=models.CharField(max_length=160),
                    ),
                ),
                (
                    "zone",
                    models.GeneratedField(
                        db_persist=True,
                        expression=models.Func(
                            django.db.models.functions.text.Lower(
                                django.db.models.functions.text.Trim(
                                    django.db.models.functions.comparison.Coalesce(
                                        django.db.models.functions.comparison.NullIf(
                                            django.db.models.fields.json.KeyTextTransform("zone", "spec"),
                                            models.Value("null"),
                                        ),
                                        models.Value(""),
                                        output_field=models.TextField(),
                                    )
                                )
                            ),
                            models.Value("."),
                            function="RTRIM",
                            output_field=models.TextField(),
                        ),
                        output_field=models.CharField(max_length=253),
                    ),
                ),
                ("identity", models.JSONField(editable=False, null=True)),
            ],
            options={
                "ordering": ("kind", "key"),
                "indexes": [
                    models.Index(fields=["kind", "enabled"], name="control_pla_kind_54bde2_idx"),
                    models.Index(fields=["last_observed_at"], name="control_pla_last_ob_c9b7d3_idx"),
                    models.Index(fields=["zone"], name="resource_zone"),
                    models.Index(fields=["connection_ref"], name="resource_connection_ref"),
                ],
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(("generation__gte", 1)),
                        field="generation",
                        name="resource_generation_starts_at_one",
                        violation_error_message="A generation starts at 1.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("observed_generation__lte", models.F("generation"))),
                        field="observed_generation",
                        name="resource_observed_no_later_than_declared",
                        violation_error_message="A resource is observed at a generation it has reached.",
                    ),
                    hq_sdk.rules.UniqueRule(
                        fields=("kind", "identity"),
                        name="resource_one_per_provider_record",
                        violation_error_message="HQ already manages that record.",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="InboundEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("provider", models.CharField(max_length=64)),
                ("event", models.CharField(max_length=120)),
                ("subject", models.CharField(blank=True, max_length=255)),
                ("delivery_id", models.CharField(max_length=128, verbose_name="delivery ID")),
                (
                    "source",
                    models.CharField(
                        choices=[("worker", "Event listener"), ("local", "Local event listener"), ("host", "Host")],
                        max_length=16,
                    ),
                ),
                ("received_at", models.DateTimeField()),
                ("applied_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("outcome", models.CharField(choices=[("applied", "Applied"), ("ignored", "Ignored")], max_length=16)),
                ("reads", models.JSONField(blank=True, default=list)),
                (
                    "traceparent",
                    models.CharField(
                        blank=True, default=hq.platform.core.attribution.queued_in, editable=False, max_length=55
                    ),
                ),
            ],
            options={
                "ordering": ("-applied_at",),
                "constraints": [
                    models.UniqueConstraint(fields=("provider", "delivery_id"), name="one_inbound_event_per_delivery"),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("outcome__in", ["applied", "ignored"])),
                        field="outcome",
                        name="inbound_outcome_is_declared",
                        violation_error_message="Must be one of: applied, ignored.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            django.db.models.lookups.GreaterThan(
                                django.db.models.functions.text.Length(
                                    django.db.models.functions.comparison.Cast(
                                        django.db.models.functions.text.Trim("provider"), models.BinaryField()
                                    )
                                ),
                                0,
                            )
                        ),
                        field="provider",
                        name="inbound_event_names_its_provider",
                        pattern="[^ ]",
                        violation_error_message="An event names its provider.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            django.db.models.lookups.GreaterThan(
                                django.db.models.functions.text.Length(
                                    django.db.models.functions.comparison.Cast(
                                        django.db.models.functions.text.Trim("event"), models.BinaryField()
                                    )
                                ),
                                0,
                            )
                        ),
                        field="event",
                        name="inbound_event_is_named",
                        pattern="[^ ]",
                        violation_error_message="An event is named.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            django.db.models.lookups.GreaterThan(
                                django.db.models.functions.text.Length(
                                    django.db.models.functions.comparison.Cast(
                                        django.db.models.functions.text.Trim("delivery_id"), models.BinaryField()
                                    )
                                ),
                                0,
                            )
                        ),
                        field="delivery_id",
                        name="inbound_event_names_its_delivery",
                        pattern="[^ ]",
                        violation_error_message="An event names its delivery.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("source__in", ["worker", "local", "host"])),
                        field="source",
                        name="inbound_source_is_declared",
                        violation_error_message="Must be one of: worker, local, host.",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="NotManaged",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("kind", models.CharField(max_length=64)),
                ("token", models.CharField(max_length=16)),
                ("label", models.CharField(blank=True, max_length=300)),
                ("actor", models.CharField(blank=True, max_length=160)),
            ],
            options={
                "ordering": ("kind", "label"),
                "constraints": [
                    models.UniqueConstraint(fields=("kind", "token"), name="one_not_managed_row_per_record")
                ],
            },
        ),
        migrations.CreateModel(
            name="OperationLease",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("expires_at", models.DateTimeField()),
                ("events", models.JSONField(default=list)),
                ("status", models.JSONField(default=dict)),
            ],
        ),
        migrations.CreateModel(
            name="ProviderConnection",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("connection_ref", models.CharField(max_length=160)),
                ("controller_id", models.CharField(blank=True, max_length=160, verbose_name="controller ID")),
                ("provider", models.CharField(blank=True, max_length=64)),
                ("endpoint", models.CharField(blank=True, max_length=500)),
                ("reaches", models.JSONField(blank=True, default=list)),
                ("reachable", models.BooleanField(default=True)),
                ("probed", models.BooleanField(default=True)),
                ("detail", models.CharField(blank=True, max_length=500)),
                ("observed_at", models.DateTimeField()),
                ("failing_steps", models.JSONField(blank=True, default=list)),
                ("manages", models.BooleanField(default=False)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("store", models.JSONField(blank=True, default=dict)),
                ("reported_at", models.DateTimeField(blank=True, null=True)),
                (
                    "failure",
                    models.CharField(
                        blank=True, choices=hq.domains.control_plane.models.failure_choices, max_length=16
                    ),
                ),
                ("unreported_at", models.DateTimeField(blank=True, null=True)),
                ("cause", models.CharField(blank=True, max_length=500)),
            ],
            options={
                "ordering": ("provider", "connection_ref"),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("controller_id", "connection_ref"), name="one_row_per_connection_per_controller"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ProviderInventory",
            fields=[
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("kind", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("records", models.JSONField(blank=True, default=list)),
                ("reachable", models.BooleanField(default=True)),
                ("error", models.CharField(blank=True, max_length=500)),
                ("observed_at", models.DateTimeField(blank=True, null=True)),
                ("controller_id", models.CharField(blank=True, max_length=160, verbose_name="controller ID")),
                ("connected", models.BooleanField(default=True)),
                (
                    "refusal",
                    models.CharField(
                        blank=True, choices=hq.domains.control_plane.provider_inventory.refusal_choices, max_length=16
                    ),
                ),
                ("refused_parts", models.JSONField(blank=True, default=list)),
                ("detail", models.CharField(blank=True, max_length=500)),
                ("read_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "verbose_name_plural": "provider inventories",
                "ordering": ("kind",),
            },
        ),
        migrations.CreateModel(
            name="ReadingDue",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(max_length=64)),
                ("subject", models.CharField(blank=True, max_length=512)),
                ("due_at", models.DateTimeField(blank=True, null=True)),
                ("tried_at", models.DateTimeField(blank=True, null=True)),
                ("asked_at", models.DateTimeField(blank=True, null=True)),
                ("soon_at", models.DateTimeField(blank=True, null=True)),
                ("traceparent", models.CharField(blank=True, editable=False, max_length=55)),
                ("failing_since", models.DateTimeField(blank=True, null=True)),
                ("awaited", models.BooleanField(default=False)),
            ],
            options={
                "verbose_name_plural": "readings due",
                "indexes": [models.Index(fields=["kind", "due_at"], name="reading_due_by_kind")],
                "constraints": [
                    models.UniqueConstraint(fields=("kind", "subject"), name="one_reading_due_per_subject"),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            django.db.models.lookups.GreaterThan(
                                django.db.models.functions.text.Length(
                                    django.db.models.functions.comparison.Cast(
                                        django.db.models.functions.text.Trim("kind"), models.BinaryField()
                                    )
                                ),
                                0,
                            )
                        ),
                        field="kind",
                        name="reading_due_names_its_kind",
                        pattern="[^ ]",
                        violation_error_message="Name the kind of reading.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("asked_at", None), ("due_at__isnull", False), _connector="OR"),
                        field="due_at",
                        name="an_asked_reading_is_due",
                        violation_error_message="A reading that was asked for is due.",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="RefusedReport",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("action", models.CharField(max_length=64)),
                ("controller_id", models.CharField(blank=True, max_length=160, verbose_name="controller ID")),
                ("status", models.PositiveSmallIntegerField()),
                ("detail", models.CharField(max_length=500)),
                ("refused_at", models.DateTimeField()),
            ],
            options={
                "ordering": ("action", "controller_id"),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("action", "controller_id"), name="one_refused_report_per_action_controller"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ApprovalRequest",
            fields=[
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("capability", models.CharField(max_length=64)),
                ("target", models.CharField(blank=True, max_length=200)),
                ("payload", models.JSONField(blank=True, default=dict)),
                ("resource_kind", models.CharField(blank=True, max_length=64)),
                ("resource_key", models.CharField(blank=True, max_length=180)),
                ("baseline", models.JSONField(blank=True, default=dict)),
                ("content_fingerprint", models.CharField(editable=False, max_length=64)),
                ("requested_actor", models.CharField(max_length=160)),
                ("requested_interface", models.CharField(max_length=32)),
                ("reason", models.CharField(blank=True, max_length=300)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("pending", "Needs approval"),
                            ("approved", "Approved"),
                            ("rejected", "Rejected"),
                            ("expired", "Expired"),
                            ("stale", "Superseded"),
                            ("withdrawn", "Withdrawn"),
                        ],
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("expires_at", models.DateTimeField()),
                ("decided_at", models.DateTimeField(blank=True, null=True)),
                ("decision_note", models.CharField(blank=True, max_length=300)),
                ("result", models.JSONField(blank=True, default=dict)),
                ("requested_device", models.CharField(blank=True, max_length=64)),
                ("requested_person_key", models.CharField(blank=True, max_length=100)),
                (
                    "instance",
                    models.ForeignKey(
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="approvals",
                        to="control_plane.workflowinstance",
                    ),
                ),
                ("asked_under", models.JSONField(blank=True, default=dict, editable=False)),
            ],
            options={
                "ordering": ("-created_at",),
                "indexes": [
                    models.Index(fields=["state", "expires_at"], name="control_pla_state_c1b192_idx"),
                    models.Index(fields=["resource_key", "state"], name="control_pla_resourc_b4b669_idx"),
                ],
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            models.Q(("decided_at__isnull", True), ("state", "pending")),
                            models.Q(models.Q(("state", "pending"), _negated=True), ("decided_at__isnull", False)),
                            _connector="OR",
                        ),
                        field="state",
                        name="approval_settled_says_when",
                        violation_error_message="A request has a decision time exactly when it is no longer pending.",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("state", "pending")),
                        fields=(
                            "capability",
                            "target",
                            "content_fingerprint",
                            "requested_actor",
                            "requested_interface",
                            "requested_person_key",
                        ),
                        name="one_pending_approval_per_requested_change",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            ("state__in", ["pending", "approved", "rejected", "expired", "stale", "withdrawn"])
                        ),
                        field="state",
                        name="approval_state_is_declared",
                        violation_error_message="Must be one of: pending, approved, rejected, expired, stale, withdrawn.",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="DashboardMachine",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("position", models.PositiveSmallIntegerField(default=0)),
                (
                    "machine",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="dashboard_placement",
                        to="control_plane.managedresource",
                    ),
                ),
            ],
            options={
                "ordering": ("position", "pk"),
            },
        ),
        migrations.CreateModel(
            name="SealedSecret",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("slot", models.CharField(max_length=200)),
                ("sealed", models.TextField()),
                ("version", models.PositiveIntegerField(default=1)),
                ("set_at", models.DateTimeField()),
                ("set_by", models.CharField(max_length=160)),
                (
                    "resource",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="sealed_secrets",
                        to="control_plane.managedresource",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("resource", "slot"), name="one_sealed_secret_per_slot")
                ],
            },
        ),
        migrations.CreateModel(
            name="InboundFact",
            fields=[
                (
                    "inbound_event",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="said",
                        serialize=False,
                        to="control_plane.inboundevent",
                    ),
                ),
                ("provider", models.CharField(max_length=64)),
                ("event", models.CharField(max_length=120)),
                ("subject", models.CharField(blank=True, max_length=255)),
                ("about", models.CharField(max_length=255)),
                ("said_at", models.DateTimeField()),
                ("fact", models.JSONField()),
            ],
            options={
                "indexes": [models.Index(fields=["subject", "said_at"], name="control_pla_subject_09011f_idx")],
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            django.db.models.lookups.GreaterThan(
                                django.db.models.functions.text.Length(
                                    django.db.models.functions.comparison.Cast(
                                        django.db.models.functions.text.Trim("about"), models.BinaryField()
                                    )
                                ),
                                0,
                            )
                        ),
                        field="about",
                        name="inbound_fact_says_what_it_is_about",
                        pattern="[^ ]",
                        violation_error_message="A fact says what it is about.",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="OperationRequest",
            fields=[
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "action",
                    models.CharField(
                        choices=[
                            ("reconcile", "Apply HQ's config"),
                            ("renew", "Renew certificate"),
                            ("delete", "Remove"),
                            ("restart", "Restart"),
                            ("start", "Start"),
                            ("stop", "Stop"),
                            ("reset-failed", "Clear failure"),
                            ("enable", "Enable"),
                            ("approve-routes", "Approve routes"),
                            ("run", "Run"),
                            ("scan", "Scan playbooks"),
                            ("try-logins", "Check logins"),
                            ("merge", "Merge"),
                            ("propose", "Propose"),
                            ("publish", "Publish"),
                            ("save", "Change"),
                        ],
                        max_length=20,
                    ),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("queued", "Waiting"),
                            ("claimed", "Running"),
                            ("succeeded", "Done"),
                            ("failed", "Failed"),
                            ("cancelled", "Cancelled"),
                        ],
                        default="queued",
                        max_length=20,
                    ),
                ),
                ("requested_actor", models.CharField(max_length=160)),
                ("requested_interface", models.CharField(max_length=32)),
                ("reason", models.CharField(blank=True, max_length=300)),
                ("idempotency_key", models.CharField(editable=False, max_length=200, unique=True)),
                ("input", models.JSONField(blank=True, default=dict)),
                ("result", models.JSONField(blank=True, default=dict)),
                ("claimed_by", models.CharField(blank=True, max_length=160)),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "resource",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="operations",
                        to="control_plane.managedresource",
                    ),
                ),
                ("attempt_count", models.PositiveIntegerField(default=0, editable=False)),
                ("requested_device", models.CharField(blank=True, max_length=64)),
                ("requested_person_key", models.CharField(blank=True, max_length=100)),
                ("claim_attempt", models.CharField(blank=True, default="", editable=False, max_length=64)),
                (
                    "traceparent",
                    models.CharField(
                        blank=True, default=hq.platform.core.attribution.queued_in, editable=False, max_length=55
                    ),
                ),
                (
                    "approval",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="operations",
                        to="control_plane.approvalrequest",
                    ),
                ),
                (
                    "instance",
                    models.ForeignKey(
                        db_index=False,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="operations",
                        to="control_plane.workflowinstance",
                    ),
                ),
                ("title", models.TextField(blank=True, db_collation="NOCASE", editable=False)),
                ("routine", models.BooleanField(default=False, editable=False)),
                (
                    "lease",
                    models.OneToOneField(
                        blank=True,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="operation",
                        to="control_plane.operationlease",
                    ),
                ),
            ],
            options={
                "ordering": ("-created_at",),
                "indexes": [
                    models.Index(fields=["state", "created_at"], name="control_pla_state_203acd_idx"),
                    models.Index(fields=["resource", "action", "state"], name="control_pla_resourc_b8fd21_idx"),
                    models.Index(fields=["resource", "action", "created_at"], name="control_pla_resourc_831519_idx"),
                    models.Index(fields=["created_at", "id"], name="control_pla_created_0c0071_idx"),
                    models.Index(
                        condition=models.Q(("instance__isnull", False)),
                        fields=["instance"],
                        name="operation_by_instance",
                    ),
                ],
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(("state__in", ["queued", "claimed", "succeeded", "failed", "cancelled"])),
                        field="state",
                        name="operation_state_is_declared",
                        violation_error_message="Must be one of: queued, claimed, succeeded, failed, cancelled.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            models.Q(
                                ("completed_at__isnull", False), ("state__in", ("succeeded", "failed", "cancelled"))
                            ),
                            models.Q(("completed_at__isnull", True), ("state__in", ("queued", "claimed"))),
                            _connector="OR",
                        ),
                        field="state",
                        name="operation_finished_says_when",
                        violation_error_message="An operation has a completion time exactly when it has finished.",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(
                            ("state", "claimed"),
                            models.Q(("state", "queued"), models.Q(("action", "run"), _negated=True)),
                            _connector="OR",
                        ),
                        fields=("resource", "action"),
                        name="one_active_operation_per_resource_action",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            models.Q(
                                ("lease__isnull", False),
                                ("state", "claimed"),
                                models.Q(("claimed_by", ""), _negated=True),
                            ),
                            models.Q(models.Q(("state", "claimed"), _negated=True), ("lease__isnull", True)),
                            _connector="OR",
                        ),
                        field="state",
                        name="operation_claimed_holds_its_lease",
                        violation_error_message="An operation names its controller and holds a lease exactly while it is claimed.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            models.Q(("state", "queued"), _negated=True),
                            models.Q(("claimed_at__isnull", True), ("claimed_by", "")),
                            _connector="OR",
                        ),
                        field="state",
                        name="operation_queued_has_no_claim",
                        violation_error_message="A queued operation has no claim.",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="OperationHost",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("host", models.CharField(max_length=253)),
                (
                    "operation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="hosts",
                        to="control_plane.operationrequest",
                    ),
                ),
                ("preview", models.TextField(blank=True)),
                ("delegated", models.BooleanField(default=False)),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("host", "operation"), name="one_row_per_run_and_host")],
            },
        ),
        migrations.CreateModel(
            name="SourceProposal",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("branch", models.CharField(max_length=200)),
                ("revision", models.CharField(max_length=40)),
                ("verified", models.BooleanField()),
                ("verification_reason", models.CharField(max_length=40)),
                ("author", models.CharField(blank=True, max_length=39)),
                ("procedures", models.JSONField(default=list)),
                ("files", models.JSONField(default=list)),
                ("unpinned", models.JSONField(default=list)),
                (
                    "operation",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="proposal",
                        to="control_plane.operationrequest",
                    ),
                ),
                ("reaches", models.JSONField(default=list)),
                ("rejected_at", models.DateTimeField(blank=True, null=True)),
                ("rejected_playbooks", models.JSONField(blank=True, default=list)),
                ("repository", models.CharField(max_length=140)),
            ],
            options={
                "ordering": ("-created_at",),
            },
        ),
        migrations.CreateModel(
            name="AdoptedCatalog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("branch", models.CharField(max_length=200)),
                ("revision", models.CharField(max_length=40)),
                ("author", models.CharField(blank=True, max_length=39)),
                ("procedures", models.JSONField(default=list)),
                ("digest", models.CharField(editable=False, max_length=64)),
                (
                    "proposal",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="adoptions",
                        to="control_plane.sourceproposal",
                    ),
                ),
            ],
            options={
                "ordering": ("-id",),
            },
        ),
    ]
