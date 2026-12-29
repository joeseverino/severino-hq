"""A certificate's declaration no longer says how early it renews, which its authority decides.

Its shape refuses the field, so each stored declaration and each held request
that carries it is rewritten.
"""

from django.db import migrations

from hq.platform.application.approval_subjects import fingerprint

FIELD = "renewal_window_days"


def _without(value):
    if isinstance(value, dict):
        return {key: _without(each) for key, each in value.items() if key != FIELD}
    return [_without(each) for each in value] if isinstance(value, list) else value


def drop_window(apps, _schema_editor):
    for row in apps.get_model("control_plane", "ManagedResource").objects.filter(kind="tls.certificate"):
        # Without a fingerprint HQ takes the new one as it stands, so nothing reads as a change to apply.
        row.spec, row.desired_fingerprint = _without(row.spec), ""
        row.save(update_fields=["spec", "desired_fingerprint"])
    for asked in apps.get_model("control_plane", "ApprovalRequest").objects.filter(state="pending"):
        payload, baseline = _without(asked.payload), _without(asked.baseline)
        if (payload, baseline) != (asked.payload, asked.baseline):
            asked.payload, asked.baseline = payload, baseline
            asked.content_fingerprint = fingerprint(asked.capability, asked.target, payload, baseline)
            asked.save(update_fields=["payload", "baseline", "content_fingerprint"])


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0145_a_rehearsal_asks_no_provider")]

    operations = [migrations.RunPython(drop_window, migrations.RunPython.noop)]
