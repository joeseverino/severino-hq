import django.db.models.deletion
from django.db import migrations, models

import hq.platform.core.rules

EVENTS = "events"


def _give_each_claim_its_lease(apps, _schema_editor):
    """Move what each run claimed as this deploys holds, its lease and its
    tasks so far, to the row its worker's next renewal writes."""

    Operation = apps.get_model("control_plane", "OperationRequest")
    Lease = apps.get_model("control_plane", "OperationLease")
    for operation in Operation.objects.filter(state="claimed"):
        result = operation.result or {}
        lease = Lease.objects.create(expires_at=operation.lease_expires_at, events=result.get(EVENTS) or [])
        kept = {name: value for name, value in result.items() if name != EVENTS}
        Operation.objects.filter(pk=operation.pk).update(lease=lease, result=kept)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0130_a_delivery_follows_the_pin_on_main"),
    ]

    operations = [
        migrations.CreateModel(
            name="OperationLease",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("expires_at", models.DateTimeField()),
                ("events", models.JSONField(default=list)),
            ],
        ),
        migrations.AddField(
            model_name="operationrequest",
            name="lease",
            field=models.OneToOneField(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="operation",
                to="control_plane.operationlease",
            ),
        ),
        migrations.RunPython(_give_each_claim_its_lease, migrations.RunPython.noop),
        migrations.RemoveConstraint(model_name="operationrequest", name="operation_claimed_names_its_claim"),
        migrations.RemoveConstraint(model_name="operationrequest", name="operation_queued_has_no_claim"),
        migrations.RemoveField(model_name="operationrequest", name="lease_expires_at"),
        migrations.AddConstraint(
            model_name="operationrequest",
            constraint=hq.platform.core.rules.Rule(
                condition=models.Q(
                    models.Q(
                        ("lease__isnull", False), ("state", "claimed"), models.Q(("claimed_by", ""), _negated=True)
                    ),
                    models.Q(models.Q(("state", "claimed"), _negated=True), ("lease__isnull", True)),
                    _connector="OR",
                ),
                field="state",
                name="operation_claimed_holds_its_lease",
                violation_error_message="An operation names its controller and holds a lease exactly while it is claimed.",
            ),
        ),
        migrations.AddConstraint(
            model_name="operationrequest",
            constraint=hq.platform.core.rules.Rule(
                condition=models.Q(
                    models.Q(("state", "queued"), _negated=True),
                    models.Q(("claimed_at__isnull", True), ("claimed_by", "")),
                    _connector="OR",
                ),
                field="state",
                name="operation_queued_has_no_claim",
                violation_error_message="A queued operation has no claim.",
            ),
        ),
    ]
