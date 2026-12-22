"""What a step hands the next is held by the instance it is a step of, by the
work that hands it, and an operation's input holds what its own work needs.

The approval of a merge under way, and of a fix whose checks still run, is
moved whole, so each goes on with the playbook and machines it fixed.
"""

from django.db import migrations

_HANDED = ("operation", "revision", "hosts", "path")


def _hand_on(apps, _schema_editor):
    Operation = apps.get_model("control_plane", "OperationRequest")
    for work in Operation.objects.filter(input__has_key="then").select_related("instance").order_by("created_at"):
        then, row = work.input.pop("then") or {}, work.instance
        # Another operation of the same instance may have moved its own since this one was read.
        if row is not None and then:
            row.refresh_from_db(fields=["carries"])
            named = {name: then[name] for name in ("repository", "branch") if then.get(name)}
            row.carries["names"] = named | row.carries.get("names", {})
            if hands := {name: then[name] for name in _HANDED if then.get(name)}:
                row.carries.setdefault("hands", {})[str(work.pk)] = hands
            row.save(update_fields=["carries"])
        work.save(update_fields=["input"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0116_a_certificates_status_is_what_an_apply_reported"),
    ]

    operations = [migrations.RunPython(_hand_on, migrations.RunPython.noop)]
