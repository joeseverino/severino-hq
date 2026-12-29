"""A proposed change names the mounts it makes read-only by their targets alone.

One stored before wrote each mount whole among the keys it sets, which its shape refuses.
"""

import re

from django.db import migrations

READ_ONLY = re.compile(r'\n    target: "([^"\n]+)"\n    read_only: true')


def name_targets(apps, _schema_editor):
    for row in apps.get_model("control_plane", "ManagedResource").objects.filter(kind="github.proposal"):
        written = row.spec.get("set", "")
        mounts = written.startswith("volumes:")
        row.spec = {
            **row.spec,
            "set": "" if mounts else written,
            "read_only": READ_ONLY.findall(written) if mounts else [],
        }
        # Without a fingerprint HQ takes the new one as it stands, so nothing reads as a change to apply.
        row.desired_fingerprint = ""
        row.save(update_fields=["spec", "desired_fingerprint"])


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0146_a_certificate_names_no_renewal_window")]

    operations = [migrations.RunPython(name_targets, migrations.RunPython.noop)]
