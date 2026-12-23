"""Give each stored tailnet device its Tailscale id, from the last reading.

A declaration, and each request's source remembered, named its device by the
hostname it reports. One whose hostname the reading does not hold, or holds
more than once, keeps that hostname where the id goes, which no device's id is.
"""

from collections import Counter

from django.db import migrations

DEVICE = "tailscale.device"
ARRIVALS = "hq.request_path"
LOCK = "host.tailnet_lock"


def forwards(apps, schema_editor):
    Resource = apps.get_model("control_plane", "ManagedResource")
    Inventory = apps.get_model("control_plane", "ProviderInventory")

    reading = Inventory.objects.filter(kind=DEVICE).first()
    held = [record for record in (reading.records if reading else ()) if record.get("name")]
    sharing = Counter(record["name"] for record in held)
    alone = {record["name"]: record for record in held if sharing[record["name"]] == 1}

    def told_apart(name):
        """The id and the words of the device that reported ``name``."""

        record = alone.get(name) or {}
        label = str(record.get("dns_name") or "").partition(".")[0]
        return str(record.get("node_id") or name), label or name

    for resource in Resource.objects.filter(kind=DEVICE):
        name = str(resource.spec.get("name") or resource.key)
        node_id, label = told_apart(name)
        resource.spec = {**resource.spec, "node_id": node_id, "name": label}
        # What was last observed of it is of the same device, where one reports the name.
        if resource.status and name in alone:
            resource.status = {**resource.status, "node_id": node_id, "name": label}
        # Taken anew without moving the generation: it asks for nothing new.
        resource.desired_fingerprint = ""
        resource.save(update_fields=["spec", "status", "desired_fingerprint"])

    for row in Inventory.objects.filter(kind=ARRIVALS):
        row.records = [
            {**record, "device": told_apart(record["device"])[0]} if record.get("device") else record
            for record in row.records
        ]
        row.save(update_fields=["records"])

    # The names of the devices lock filters out, which no reading gives an id:
    # the next one carries both.
    for row in Inventory.objects.filter(kind=LOCK):
        row.records = [
            {**record, "locked_out": [{"node_id": name, "dns_name": name} for name in record.get("locked_out") or ()]}
            for record in row.records
        ]
        row.save(update_fields=["records"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0121_work_hq_asked_for_that_changed_nothing_is_routine"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
